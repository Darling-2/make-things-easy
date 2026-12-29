"""swarm doctor A2A/OAuth 与 triggers 配置/账本自检面（自 doctor.py 拆出）。"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit

from agent_stack.runtime.paths import config_dir as _paths_config_dir
from agent_stack.store.session_items import (
    DEFAULT_MAX_BYTES, DEFAULT_MAX_ITEMS, DEFAULT_MAX_SESSIONS,
    SESSION_COUNTER_KEYS)
from agent_stack.store.topic import TopicStore
from agent_stack.apps.swarm.doctor_support import (
    _warnings_switch_config, _warnings_otel, _warnings_orca_hermes,
    _warnings_misc_switches, _warnings_a2a, _warnings_trigger_sources,
    _warnings_ledger_error_tail, _endpoint_desc, _credential_desc,
    _dep_otel_desc, _render_a2a, _render_trigger_row,
    _render_trigger_ledger_line, _ledger_rotation_desc, _dist_text,
    _ledger_decision_extra, _ledger_denial_trend_extra, _ledger_arch_desc,
    _render_session_items, _render_performance, _render_history_lines,
    _render_trend_header, _render_trend_level_lines,
    _render_trend_warnings_lines, _render_trend_slow_lines,
    _render_trend_alert_lines, _export_number, _export_csv_cell,
)

from agent_stack.apps.swarm.doctor_shared import (
    _TRUTHY, _PANEL_MODES, _MAX_TOPICS_SCAN, LEDGER_SCAN_WINDOW, LEDGER_WARN_BYTES, LEDGER_WARN_LINES, PERF_WARN_MS, _PERF_WARN_MS_MAX, SNAPSHOT_SCHEMA_VERSION, _BUILTIN_ARCHIVE_SUFFIX, _ARCHIVE_SUFFIX, _raw, _truthy, _config_path,
)



def _env_presence(env: dict, name: str) -> dict:
    """环境变量存在性：只报设置与否，值永不进报告。"""
    return {"env": name, "set": bool(_raw(env, name))}


def _delegate_oauth_rows(env: dict, config_dir: Path | None) -> dict:
    """delegate 配置的 oauth/token 字段与凭据 env 存在性。

    显式点名的 env 缺失 = 意图明确但凭据没到位（远端 card 若声明
    oauth2，联网前必失败）；未点名走缺省 env，只报存在性不判错
    ——远端 card 是否声明 oauth2 doctor 不联网无从知道，行内明示。
    """
    from agent_stack.gateways.external.a2a_client import (
        OAUTH_CLIENT_ID_ENV, OAUTH_CLIENT_SECRET_ENV)
    path = _config_path(env, "AGENT_STACK_A2A_DELEGATES_CONFIG",
                        "a2a-delegates.json", config_dir)
    out: dict = {"config_path": str(path), "config_exists": path.exists(),
                 "delegates": None, "error": None,
                 "default_oauth_env": {
                     "client_id": _env_presence(env, OAUTH_CLIENT_ID_ENV),
                     "client_secret": _env_presence(
                         env, OAUTH_CLIENT_SECRET_ENV)},
                 "note": "远端 card securitySchemes 不联网核；"
                         "oauth 是否真走取决于远端声明"}
    if not path.exists():
        out["delegates"] = []
        return out
    try:
        from agent_stack.flow.a2a_delegate import load_delegates
        delegates = load_delegates(path)
    except Exception as exc:  # noqa: swallow（坏配置是报告内容；config 面已报 error，此处不重复造警告）
        out["error"] = str(exc)
        return out
    rows = []
    for cfg in delegates:
        id_env = cfg.oauth_client_id_env or OAUTH_CLIENT_ID_ENV
        secret_env = cfg.oauth_client_secret_env or OAUTH_CLIENT_SECRET_ENV
        declared = bool(cfg.oauth_client_id_env
                        or cfg.oauth_client_secret_env or cfg.oauth_scope)
        row = {
            "name": cfg.name,
            "oauth_declared": declared,
            "oauth_client_id": {
                **_env_presence(env, id_env),
                "named_in_config": bool(cfg.oauth_client_id_env)},
            "oauth_client_secret": {
                **_env_presence(env, secret_env),
                "named_in_config": bool(cfg.oauth_client_secret_env)},
            "oauth_scope_set": bool(cfg.oauth_scope),
            "token_env": ({**_env_presence(env, cfg.token_env),
                           "named_in_config": True}
                          if cfg.token_env else None),
            "issues": [],
        }
        row["oauth_ready"] = bool(row["oauth_client_id"]["set"]
                                  and row["oauth_client_secret"]["set"])
        if declared and not row["oauth_ready"]:
            missing = [r["env"] for r in (row["oauth_client_id"],
                                          row["oauth_client_secret"])
                       if not r["set"]]
            row["issues"].append({
                "code": "oauth_env_missing", "level": "warn",
                "message": f"delegate {cfg.name} 声明了 oauth 字段但"
                           f"凭据环境变量未设置：{', '.join(missing)}"
                           "（远端 card 声明 oauth2 时联网前必失败）",
                "remedy": "设置上述环境变量，或撤 oauth 字段声明"})
        if bool(cfg.oauth_client_id_env) != bool(cfg.oauth_client_secret_env):
            row["issues"].append({
                "code": "oauth_half_named", "level": "info",
                "message": f"delegate {cfg.name} oauth 凭据只点名一侧，"
                           "另一侧走缺省环境变量",
                "remedy": "确认是刻意共用缺省凭据，否则两侧都点名"})
        if cfg.token_env and not row["token_env"]["set"]:
            row["issues"].append({
                "code": "token_env_missing", "level": "warn",
                "message": f"delegate {cfg.name} token_env 点名的"
                           f"环境变量 {cfg.token_env} 未设置"
                           "（拉 card 前必失败）",
                "remedy": "设置该环境变量，或撤 token_env"})
        if cfg.token_env and declared:
            row["issues"].append({
                "code": "token_and_oauth", "level": "info",
                "message": f"delegate {cfg.name} 同时声明 token_env 与"
                           " oauth 字段：远端声明 oauth2 时任务面走"
                           " OAuth，token 只用于拉 card",
                "remedy": "确认双声明是有意的"})
        rows.append(row)
    out["delegates"] = rows
    return out


def _card_declaration(CARD, env: dict, out: dict):
    """读取本机 security 声明；解析失败时写 out 并返回 None。"""
    fn = getattr(CARD, "security_declaration_from_env", None)
    if fn is None:
        return None
    try:
        return fn(env)
    except Exception as exc:  # noqa: swallow（声明形状错是报告内容）
        out["valid"] = False
        out["error"] = str(exc)
        out["issues"].append({
            "code": "card_security_declaration_invalid",
            "level": "error",
            "message": f"card security 声明无效：{exc}",
            "remedy": "修 AGENT_STACK_CARD_SECURITY* 配置"})
        return None


def _build_system_card(CARD, env: dict, desc, url, declaration, out: dict):
    """构造 system_card；旧版无 security 参数时回退；异常写 out。

    返回 (card, missing)；构造抛错时返回 (None, None) 且 out.valid=False。
    """
    name = _raw(env, "AGENT_STACK_CARD_NAME") or "agent-stack"
    try:
        return CARD.system_card(
            [], name=name, description=desc, url=url, security=declaration)
    except TypeError:  # system_card 尚无 security 参数（整合顺序差）
        return CARD.system_card(
            [], name=name, description=desc, url=url)
    except Exception as exc:  # noqa: swallow（声明建不出 schemes 是报告内容）
        out["valid"] = False
        out["error"] = str(exc)
        out["issues"].append({
            "code": "card_security_declaration_invalid", "level": "error",
            "message": f"card security 声明建不出 schemes：{exc}",
            "remedy": "修 AGENT_STACK_CARD_SECURITY* 配置"})
        return None, None


def _append_card_consistency(CARD, env: dict, declaration, out: dict) -> None:
    """把 gateway 同源 security 一致性问题逐条加入 out。"""
    consistency = getattr(CARD, "security_consistency_problems", None)
    if consistency is None or not declaration:
        return
    external = getattr(CARD, "external_auth_attested", None)
    external_auth = bool(external(env)) if external else False
    for problem in consistency(
            declaration,
            gateway_token_configured=bool(
                _raw(env, "AGENT_STACK_GATEWAY_TOKEN")),
            external_auth=external_auth):
        out["issues"].append({
            "code": "card_security_inconsistent", "level": "error",
            "message": problem,
            "remedy": "配 gateway token、撤声明，或显式声明前置层终止鉴权"})


def _validate_own_card(card, url: str, out: dict) -> bool:
    """用 client 校验器验自己发出的 card，并回填安全字段/告警。"""
    try:
        from agent_stack.gateways.external.a2a_client import validate_card
        parsed = validate_card(card)
    except Exception as exc:  # noqa: swallow（自己发出的 card 过不了自家校验器=报告内容）
        out["valid"] = False
        out["error"] = str(exc)
        out["issues"].append({
            "code": "own_card_invalid", "level": "error",
            "message": f"本机 agent-card 过不了 client 校验器：{exc}",
            "remedy": "修 AGENT_STACK_CARD_* 配置（多半是 URL 形状）"})
        return False
    out["valid"] = True
    out["security_schemes"] = sorted(parsed.security_schemes)
    out["security_requirements"] = len(parsed.security)
    out["declares_oauth"] = parsed.declares_oauth
    out["supports_push"] = parsed.supports_push
    out["supports_streaming"] = parsed.supports_streaming
    if not parsed.security_schemes and not parsed.security:
        out["issues"].append({
            "code": "card_no_security_declaration", "level": "warn",
            "message": "本机 card 未声明 securitySchemes/security，"
                       "但 gateway 路由同鉴权（token/回环）：远端 "
                       "client 读 card 会以为免鉴权",
            "remedy": "对外开放前给 card 补 security 声明，"
                      "或明确只作回环内发现面"})
    if url.lower().startswith("http://") and not any(
            h in url.lower() for h in ("127.0.0.1", "localhost", "[::1]")):
        out["issues"].append({
            "code": "card_url_plain_http", "level": "warn",
            "message": "AGENT_STACK_CARD_URL 是非回环 http 明文地址",
            "remedy": "对外 card 地址走 https"})
    return True


def _own_card_state(env: dict) -> dict:
    """本机 agent-card 的 security 声明一致性。

    用 client 侧 validate_card 验 gateway 将发出的 card（空描述符
    投影，形状面一致）：card 声明什么、gateway 实际要求什么
    （同鉴权 token/回环）、任务协议实现到哪，三者对不上就明说，
    不让远端 client 读 card 以为免鉴权。
    """
    from agent_stack.gateways.external import agent_card as CARD
    desc = _raw(env, "AGENT_STACK_CARD_DESCRIPTION")
    url = _raw(env, "AGENT_STACK_CARD_URL")
    out: dict = {"configured": bool(desc and url),
                 "partial": bool(desc) != bool(url),
                 "valid": None, "error": None,
                 "security_schemes": None, "security_requirements": None,
                 "declares_oauth": None, "supports_push": None,
                 "security_declared": [],
                 "supports_streaming": None, "issues": []}
    if not out["configured"]:
        out["note"] = "card 未配置完整，well-known 路由回 503（开关面已报）"
        return out
    # security 声明与 gateway 同源读 env（第二十二批并行面）；
    # 声明写错/oauth2 缺 token_url 当场报，不静默当未声明。
    declaration = _card_declaration(CARD, env, out)
    if out["valid"] is False:
        return out
    out["security_declared"] = sorted(declaration) if declaration else []
    card, missing = _build_system_card(
        CARD, env, desc, url, declaration, out)
    if out["valid"] is False:
        return out
    _append_card_consistency(CARD, env, declaration, out)
    if card is None:  # desc/url 都在时不应发生；发生了如实报
        out["valid"] = False
        out["error"] = f"system_card 缺 {missing}"
        return out
    if not _validate_own_card(card, url, out):
        return out
    return out


def _push_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """push 回调账本计数（有界扫描，坏行计数不冒充没发生）。

    路径口径同 a2a_push.ledger_path，但读注入 env 而非 os.environ
    ——doctor 注入 env 时不许偷读真账本。注入 env 又没给 home 时
    计数写 null，不猜路径。
    """
    from agent_stack.gateways.external import a2a_push as PUSH
    raw = _raw(env, PUSH.LEDGER_ENV)
    if raw:
        path = Path(raw).expanduser()
    else:
        home = _raw(env, "AGENT_STACK_HOME") or _raw(env, "HOME")
        if not home and not env_injected:
            home = str(Path.home())
        if not home:
            return {"path": None, "exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "final_rows": None,
                    "distinct_tasks": None, "latest_state": None,
                    "latest_received_at": None, "error": None,
                    "note": "注入 env 未给 HOME/AGENT_STACK_HOME，"
                            "账本路径无从定位，计数 null"}
        path = Path(home) / "life" / "a2a-push-events.jsonl"
    out: dict = {"path": str(path), "error": None}
    try:
        scan = PUSH.scan_push_ledger(path=path)
    except OSError as exc:  # noqa: swallow（账本读不出来是报告内容，不冒充空账本）
        out.update({"exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "final_rows": None,
                    "distinct_tasks": None, "latest_state": None,
                    "latest_received_at": None, "error": str(exc)})
        return out
    rows = scan["rows"]
    out.update({
        "exists": scan["exists"], "total_lines": scan["total_lines"],
        "valid_rows": len(rows), "bad_rows": scan["bad_rows"],
        "truncated": scan["truncated"],
        "segments": scan.get("segments"),
        "archive_segments": scan.get("archive_segments"),
        "final_rows": sum(1 for r in rows if r.get("final") is True),
        "distinct_tasks": len({str(r.get("task_id") or "")
                                for r in rows}),
        "latest_state": (str(rows[-1].get("state") or "") or None)
        if rows else None,
        "latest_received_at": (str(rows[-1].get("received_at") or "")
                               or None) if rows else None,
        "note": "扫描尾部有界，truncated 时计数只覆盖窗口"
        if scan["truncated"] else "从未收到回调" if not scan["exists"]
        else ""})
    return out


def a2a_states(env: dict | None = None,
               config_dir: Path | str | None = None) -> dict:
    """A2A/OAuth 面：delegate oauth 字段+env 存在性、本机 card
    security 一致性、push 账本计数。只读、不联网、不回显凭据值。"""
    e = dict(os.environ) if env is None else dict(env)
    cdir = Path(config_dir) if config_dir else None
    return {
        "delegates": _delegate_oauth_rows(e, cdir),
        "own_card": _own_card_state(e),
        "push_ledger": _push_ledger_state(e, env_injected=env is not None),
        "push_hints_enabled": _truthy(e, "AGENT_STACK_A2A_PUSH_HINTS"),
    }


def _trigger_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """受理账本计数（第三十四批，有界扫描，坏行计数不冒充）。

    路径口径同 trigger_ledger.ledger_path，但读注入 env 而非
    os.environ——doctor 注入 env 时不许偷读真账本；注入 env
    又没给 home 且未点名路径时计数写 null，不猜路径。
    env=off 是显式关闭：disabled 明示、计数 null，不写 0
    冒充没 dispatch 过。
    """
    from agent_stack.gateways.external import trigger_ledger as TLEDGER
    raw = _raw(env, TLEDGER.LEDGER_ENV)
    if raw.lower() in ("off", "none", "disabled"):
        summary = TLEDGER.ledger_summary(env=env)
        summary["note"] = "AGENT_STACK_TRIGGER_LEDGER=off，账本已关闭"
        return summary
    if raw:
        return TLEDGER.ledger_summary(path=Path(raw).expanduser())
    home = _raw(env, "AGENT_STACK_HOME") or _raw(env, "HOME")
    if not home and not env_injected:
        home = str(Path.home())
    if not home:
        return {"disabled": False, "path": None, "exists": None,
                "count": None, "bad_rows": None, "total_lines": None,
                "truncated": None, "segments": None,
                "archive_segments": None, "by_outcome": None,
                "by_entry_outcome": None, "entry_count": None,
                "dispatch_count": None,
                "by_reason_code": None, "by_trigger": None,
                "by_trigger_truncated": None, "recent": None,
                "latest_at": None, "error": None,
                "note": "注入 env 未给 HOME/AGENT_STACK_HOME，"
                        "账本路径无从定位，计数 null",
                "source": "trigger-dispatch-events.jsonl 受理账本"}
    summary = TLEDGER.ledger_summary(
        path=Path(home) / "life" / "trigger-dispatch-events.jsonl")
    summary["note"] = ("扫描尾部有界，truncated 时计数只覆盖窗口"
                       if summary.get("truncated")
                       else "从未 dispatch" if summary.get("exists")
                       is False else "")
    return summary


def _slack_trigger_fields(cfg, TR, active: bool) -> dict:
    """Slack 事件/斜杠命令开关；非 slack 源一律 None（该面不适用）。"""
    if not active:
        return {"slack_events": None, "slack_events_disabled": None,
                "slack_slash_commands": None, "slack_slash_enabled": None}
    return {
        "slack_events": list(cfg.slack_events),
        "slack_events_disabled": [ev for ev in TR.SLACK_EVENT_TYPES
                                 if ev not in cfg.slack_events],
        "slack_slash_commands": list(cfg.slack_slash_commands),
        # slash 默认关：空白名单 = 未开启，明示不靠缺席猜。
        "slack_slash_enabled": bool(cfg.slack_slash_commands),
    }


def _linear_trigger_fields(cfg, TR, active: bool) -> dict:
    """Linear 事件开启集/未开启集/默认关集合；非 linear 写 None。"""
    if not active:
        return {"linear_events": None, "linear_events_disabled": None,
                "linear_default_off_events": None}
    return {
        "linear_events": list(cfg.linear_events),
        "linear_events_disabled": [
            ev for ev in TR.LINEAR_EVENT_TYPES
            if ev not in cfg.linear_events],
        # 默认关类型没开是明示事实不是缺席。
        "linear_default_off_events": [
            ev for ev in TR.LINEAR_EVENT_TYPES
            if ev not in TR.LINEAR_DEFAULT_EVENTS],
    }


def _github_trigger_fields(cfg, TR, active: bool) -> dict:
    """GitHub webhook 事件开关三列；非 github-webhook 写 None。"""
    if not active:
        return {"github_events": None, "github_events_disabled": None,
                "github_default_off_events": None}
    return {
        "github_events": list(cfg.github_events),
        "github_events_disabled": [
            ev for ev in TR.GITHUB_EVENT_TYPES
            if ev not in cfg.github_events],
        "github_default_off_events": [
            ev for ev in TR.GITHUB_EVENT_TYPES
            if ev not in TR.GITHUB_DEFAULT_EVENTS],
    }


def _github_issue_trigger_fields(cfg, TR) -> dict:
    """github_issue kind 的 actions/labels；其他 kind 写 None。"""
    active = cfg.kind == TR.GITHUB_ISSUE
    return {
        "actions": list(cfg.actions) if active else None,
        "labels": list(cfg.labels) if active else None,
    }


def _trigger_platform_fields(cfg, scheme: str, TR) -> dict:
    github_webhook = cfg.kind == TR.WEBHOOK and scheme == "github"
    out: dict = {}
    out.update(_slack_trigger_fields(cfg, TR, scheme == "slack"))
    out.update(_linear_trigger_fields(cfg, TR, scheme == "linear"))
    out.update(_github_trigger_fields(cfg, TR, github_webhook))
    out.update(_github_issue_trigger_fields(cfg, TR))
    return out


def _trigger_row(cfg, e: dict, TR, payload_shapes: dict) -> dict:
    scheme = cfg.signature_scheme
    http_kind = cfg.kind in (TR.WEBHOOK, TR.GITHUB_ISSUE)
    return {
        "name": cfg.name,
        "kind": cfg.kind,
        "signature_scheme": scheme,
        "signature_scheme_label": scheme or "generic",
        "signature_headers": list(TR.SIGNATURE_HEADERS[scheme])
        if http_kind else [],
        "signature_required": bool(cfg.secret_env or scheme),
        "payload_shape": payload_shapes.get(
            (cfg.kind, scheme), "unknown"),
        "secret": ({**_env_presence(e, cfg.secret_env),
                    "named_in_config": True}
                   if cfg.secret_env else None),
        **_trigger_platform_fields(cfg, scheme, TR),
        "issues": [],
    }


def _trigger_issue(row: dict, code: str, level: str, message: str,
                   remedy: str) -> None:
    row["issues"].append({"code": code, "level": level,
                          "message": message, "remedy": remedy})


def _trigger_signature_checks(cfg, row: dict, scheme: str,
                              http_kind: bool, TR) -> None:
    if cfg.secret_env and not row["secret"]["set"]:
        _trigger_issue(row, "secret_env_missing", "warn",
                       f"触发源 {cfg.name} secret_env 点名的环境变量 "
                       f"{cfg.secret_env} 未设置（验签 fail-closed，"
                       "事件进来必被拒）",
                       "设置该环境变量（值与平台后台 secret 一致），"
                       "或撤 secret_env/signature_scheme 声明")
    if http_kind and not cfg.secret_env and not scheme:
        _trigger_issue(row, "unsigned_http_trigger", "warn",
                       f"触发源 {cfg.name} 是 {cfg.kind} 但未配 "
                       "secret_env/signature_scheme，不验签：知道地址"
                       "的人都能投事件建 topic",
                       "配 secret_env（平台源再声明 signature_scheme）；"
                       "确属回环内自用则确认 gateway 只绑回环")
    if not http_kind and cfg.secret_env:
        _trigger_issue(row, "secret_env_ignored", "warn",
                       f"触发源 {cfg.name} kind={cfg.kind} 不走 HTTP "
                       "签名，secret_env 声明不会生效（拒绝假装生效）",
                       "撤 secret_env，或改 kind 为 webhook/github_issue")
    if cfg.kind == TR.GITHUB_ISSUE and not scheme \
            and cfg.secret_env:
        _trigger_issue(row, "github_issue_generic_signature", "info",
                       f"触发源 {cfg.name} github_issue 走通用 HMAC"
                       "（认 sha256= 与裸 hex）；声明 "
                       "signature_scheme=github 可收紧为 GitHub 头形状",
                       "确认通用口径是有意的，或补 scheme 声明")
    if scheme == "slack" and "message" in cfg.slack_events:
        _trigger_issue(row, "slack_message_enabled", "info",
                       f"触发源 {cfg.name} slack_events 含 message："
                       "频道每条真人消息都会建 topic（bot/编辑类已过滤）",
                       "只想 @ 才受理时设 slack_events=[\"app_mention\"]")
    if scheme == "slack" and cfg.slack_slash_commands:
        _trigger_issue(row, "slack_slash_enabled", "info",
                       f"触发源 {cfg.name} slack slash 白名单已开启 "
                       f"{list(cfg.slack_slash_commands)}：白名单命令"
                       "每次调用建 topic（ephemeral 应答，"
                       "response_url 不回发）",
                       "确认白名单只含指到本端点的命令；"
                       "全关撤 slack_slash_commands")


def _trigger_platform_checks(cfg, row: dict, scheme: str, TR) -> None:
    if scheme == "linear":
        extra = [ev for ev in cfg.linear_events
                 if ev not in TR.LINEAR_DEFAULT_EVENTS]
        if extra:
            _trigger_issue(row, "linear_default_off_events_enabled", "info",
                           f"触发源 {cfg.name} linear_events 开启了"
                           f"默认关类型 {extra}：comment 每条新建评论"
                           "建 topic、project/cycle/document 变更"
                           "建 topic（cycle 只受理新建与已完成、"
                           "document 只受理新建），噪音高于 issue",
                           "确认是部署有意开启；收紧改 linear_events"
                           "（默认只 issue）")
    if cfg.kind == TR.WEBHOOK and scheme == "github":
        extra = [ev for ev in cfg.github_events
                 if ev not in TR.GITHUB_DEFAULT_EVENTS]
        if extra:
            _trigger_issue(row, "github_default_off_events_enabled", "info",
                           f"触发源 {cfg.name} github_events 开启了"
                           f"默认关类型 {extra}：这类事件配置开启才"
                           "受理（workflow_run 只受理 completed+"
                           "失败结论，CI 变红建 topic），事件频次高"
                           "时 topic 量随之涨",
                           "确认是部署有意开启；收紧改 github_events"
                           "（默认 issues/pull_request/push）")
    if cfg.kind == TR.SCHEDULE:
        row["interval_minutes"] = cfg.interval_minutes
        row["cron_set"] = bool(cfg.cron.strip())
        if cfg.interval_minutes <= 0 and not cfg.cron.strip():
            _trigger_issue(row, "schedule_no_slot", "warn",
                           f"触发源 {cfg.name} schedule 未配 "
                           "interval_minutes/cron，泵永不派发",
                           "配 interval_minutes 或五字段 cron")
        elif cfg.interval_minutes > 0 and cfg.cron.strip():
            _trigger_issue(row, "schedule_interval_and_cron", "info",
                           f"触发源 {cfg.name} interval 与 cron 都配了，"
                           "泵按 interval 优先、cron 不生效",
                           "确认是有意的，或撤其一")
    if cfg.kind == TR.FILE_DROP:
        directory = Path(cfg.directory).expanduser()
        row["directory"] = str(directory)
        row["directory_exists"] = directory.is_dir()
        if not row["directory_exists"]:
            _trigger_issue(row, "file_drop_directory_missing", "info",
                           f"触发源 {cfg.name} 投递目录 {directory} "
                           "不存在，扫描恒为空（部署层未建目录不是错误）",
                           "确认路径，或建目录后投递")


def _trigger_apply_checks(cfg, row: dict, scheme: str, http_kind: bool,
                          TR) -> None:
    _trigger_signature_checks(cfg, row, scheme, http_kind, TR)
    _trigger_platform_checks(cfg, row, scheme, TR)


def trigger_states(env: dict | None = None,
                   config_dir: Path | str | None = None) -> dict:
    """triggers 面：逐 enabled 源的签名/事件开关/平台形状一致性。

    真调 load_triggers 校验（配置期口径与生产一致：scheme 与
    kind 对不上、事件开关非法、非对应平台源声明事件开关/slash
    白名单等坏配置在此报 error，config 面已报的不重复造警告）。
    新增事件类型默认关明示：linear/github 行列开启集、未开启
    集与默认关集合，slack 行列 slash 白名单与开启标记；开启
    默认关类型记 info 噪音提示，不进 warnings。secret 只报
    env 名与设置与否，值永不回显。doctor 不联网：平台侧
    webhook 是否真指向本机、secret 是否与平台后台一致，无从
    核，行内明示。
    """
    from agent_stack.gateways.external import triggers as TR
    e = dict(os.environ) if env is None else dict(env)
    cdir = Path(config_dir) if config_dir else None
    path = _config_path(e, "AGENT_STACK_TRIGGERS_CONFIG",
                        "triggers.json", cdir)
    out: dict = {"config_path": str(path), "config_exists": path.exists(),
                 "sources": None, "error": None,
                 # 受理账本计数与配置无关：配置不存在/坏掉时
                 # 历史流水照常报，不因当前配置状态被藏起来。
                 "ledger": _trigger_ledger_state(
                     e, env_injected=env is not None),
                 "note": "只列 enabled 源（load_triggers 口径）；"
                         "平台侧投递地址与 secret 是否与后台一致"
                         "不联网核"}
    if not path.exists():
        out["sources"] = []
        return out
    try:
        configs = TR.load_triggers(path)
    except Exception as exc:  # noqa: swallow（坏配置是报告内容；config 面已报 error，此处不重复造警告）
        out["error"] = str(exc)
        return out
    payload_shapes = {
        ("webhook", "slack"): "slack_events_api",
        ("webhook", "linear"): "linear_issue",
        ("webhook", "github"): "github_webhook",
        ("webhook", ""): "generic",
        ("github_issue", "github"): "github_issue",
        ("github_issue", ""): "github_issue",
        ("schedule", ""): "schedule",
        ("file_drop", ""): "file_drop",
    }
    rows = []
    for cfg in configs:
        scheme = cfg.signature_scheme
        http_kind = cfg.kind in (TR.WEBHOOK, TR.GITHUB_ISSUE)
        row = _trigger_row(cfg, e, TR, payload_shapes)
        _trigger_apply_checks(cfg, row, scheme, http_kind, TR)
        rows.append(row)
    out["sources"] = rows
    return out
