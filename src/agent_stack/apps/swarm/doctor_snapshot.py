"""swarm doctor 告警汇总、耗时剖面与 snapshot 契约校验（自 doctor.py 拆出）。"""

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

def _warnings_switches(sw: dict, cfg: dict, dep: dict, warn) -> None:
    """开关与依赖错配告警。"""
    _warnings_switch_config(sw, cfg, warn)
    _warnings_otel(sw, dep, warn)
    _warnings_orca_hermes(dep, warn)
    _warnings_misc_switches(sw, dep, warn)








def _warnings_denial_trend(row: dict, warn) -> None:
    trend = row.get("trend") or {}
    cats = trend.get("categories") or {}
    for cat in trend.get("triggered_categories") or []:
        c = cats.get(cat) or {}
        warn(f"denial_category_surge:{cat}",
             f"通信拒绝分类 {cat} 激增：近 "
             f"{trend.get('window_minutes')} 分钟 "
             f"{c.get('recent')} 次（基线每小时均值 "
             f"{c.get('baseline_per_hour')}，"
             f"{c.get('reason')}；锚点 "
             f"{trend.get('anchor_at')}，阈值未实测"
             "标定）",
             "查发送方是否越权试探或矩阵声明漏边："
             "控制台 handoff 面拒绝真账 recent/pairs，"
             "确认后调 AGENT_STACK_COMM_FLOWS 或"
             "AGENT_STACK_DENIAL_TREND_* 阈值")
    if trend.get("status") == "config_error":
        warn("denial_trend_config_error",
             "拒绝趋势阈值配置错误，激增判定未知："
             + "；".join(trend.get("errors") or []),
             "修正 AGENT_STACK_DENIAL_TREND_* env")


def _warnings_ledger_rows(ledgers: dict, out: list, warn) -> None:
    for row in ledgers.get("ledgers") or []:
        # decision/audit/denial 账本无其它面代报：读不出/
        # 坏行在本面直接进 warnings（trigger/push 已由
        # 各自面报，不重复）。
        if row["name"] in ("decision", "audit", "denial") \
                and row.get("error"):
            tail = _warnings_ledger_error_tail(row["name"])
            out.append({
                "code": f"{row['name']}_ledger_unreadable",
                "level": "error",
                "message": f"{row['label']}读不出来："
                           f"{row['error']}{tail}",
                "remedy": f"查 {row.get('path')} 权限/形状"})
        elif row["name"] in ("decision", "audit", "denial") \
                and (row.get("bad_rows") or 0) > 0:
            warn(f"{row['name']}_ledger_bad_rows",
                 f"{row['label']}有 {row['bad_rows']} 行"
                 "坏账（计数跳过，未静默当没发生）",
                 f"看 {row.get('path')} 坏行处置")
        if row["name"] == "denial":
            _warnings_denial_trend(row, warn)
        for issue in row["issues"]:
            if issue["code"] in ("ledger_size_over_threshold",
                                 "ledger_lines_over_threshold"):
                out.append({
                    "code": f"{issue['code']}:{row['name']}",
                    "level": issue["level"],
                    "message": issue["message"],
                    "remedy": issue["remedy"]})


def _warnings_triggers_ledgers(triggers: dict | None, ledgers: dict | None,
                               out: list, warn) -> None:
    """触发源与各账本可读性/坏账/拒绝趋势告警。"""
    if triggers:
        _warnings_trigger_sources(triggers, out, warn)
    if ledgers:
        _warnings_ledger_rows(ledgers, out, warn)


def _warnings(switches: list[dict], configs: list[dict],
              deps: list[dict], a2a: dict | None = None,
              triggers: dict | None = None,
              ledgers: dict | None = None,
              session: dict | None = None,
              gateway: dict | None = None) -> list[dict]:
    """开关与配置/依赖错配：开了没配、配了没装、半开。"""
    sw = {s["name"]: s for s in switches}
    cfg = {c["name"]: c for c in configs}
    dep = {d["name"]: d for d in deps}
    out = []

    def warn(code: str, message: str, remedy: str) -> None:
        out.append({"code": code, "level": "warn",
                    "message": message, "remedy": remedy})

    _warnings_switches(sw, cfg, dep, warn)
    if a2a:
        _warnings_a2a(sw, a2a, out, warn)
    if triggers or ledgers:
        _warnings_triggers_ledgers(triggers, ledgers, out, warn)
    if session:
        for issue in session.get("issues") or []:
            if issue["level"] in ("warn", "error"):
                out.append({"code": issue["code"],
                            "level": issue["level"],
                            "message": issue["message"],
                            "remedy": issue["remedy"]})
    if gateway:
        for issue in gateway.get("issues") or []:
            if issue["level"] in ("warn", "error"):
                scope = issue.get("scope") or ""
                out.append({
                    "code": f"model_gateway_{issue['code']}"
                            + (f":{scope}" if scope else ""),
                    "level": issue["level"],
                    "message": issue["message"],
                    "remedy": issue["remedy"]})
    for c in configs:
        if c["level"] == "error":
            out.append({"code": f"config_error:{c['name']}",
                        "level": "error",
                        "message": f"{c['name']} 配置校验失败：{c['error']}",
                        "remedy": f"修 {c['path']}（loader 当场报错口径）"})
    return out

# 九面耗时剖面的面名/中文名与慢面 remedy（第五十二批）：面名与
# snapshot 键同名，定位时对得上；remedy 只指本面最常见的慢因，
# 不替人下结论。
_PERF_FACES = (
    ("switches", "开关面",
     "纯 env 解析，慢说明机器负载异常，先看系统负载再怀疑本面"),
    ("configs", "配置面",
     "三份可选配置 loader 校验，慢看配置体积与文件系统延迟"),
    ("dependencies", "可选依赖面",
     "含 Orca/Hermes --version 子进程等待（各 10 秒超时上限），"
     "慢多半是 CLI 启动慢/卡住，手工跑 --version 核对"),
    ("ledger", "账本隔离面",
     "topic/unit 隔离扫描（有界），慢看 topic 数与 store 所在"
     "文件系统"),
    ("a2a", "A2A/OAuth 面",
     "delegate 配置校验 + push 账本窗口扫描，慢看账本大小与"
     "轮转状态（账本文件面）"),
    ("triggers", "triggers 面",
     "触发源配置校验 + 受理账本窗口扫描，慢看账本大小与轮转"
     "状态（账本文件面）"),
    ("ledgers", "账本文件面",
     "五本账文件扫描（decision 全保留段），慢看各账大小/段数，"
     "轮转未生效先修轮转（本面 issues 有归因）"),
    ("session_items", "session_items 库面",
     "SQLite 聚合计数，慢看库大小/session 数，存量库可跑"
     " scripts/session-vacuum.py 维护入口"),
    ("model_gateway", "模型 gateway/magpie 面",
     "四处配置只读互核不联网，慢看配置体积与密钥文件读取延迟"),
)


def _perf_threshold(env: dict | None) -> tuple[float, str, str | None]:
    """慢面阈值：env 覆盖 > 默认；写错回默认并带错误说明。"""
    e = dict(os.environ) if env is None else dict(env)
    raw = _raw(e, "AGENT_STACK_DOCTOR_PERF_WARN_MS")
    if not raw:
        return PERF_WARN_MS, "default", None
    try:
        value = float(raw)
    except ValueError:
        return PERF_WARN_MS, "default_after_config_error", \
            f"AGENT_STACK_DOCTOR_PERF_WARN_MS={raw!r} 不是数字"
    if not 0 < value <= _PERF_WARN_MS_MAX:
        return PERF_WARN_MS, "default_after_config_error", \
            (f"AGENT_STACK_DOCTOR_PERF_WARN_MS={raw!r} 不在"
             f" (0, {_PERF_WARN_MS_MAX:g}] ms 内")
    return value, "env", None


def _timed_face(rows: list[dict], name: str, label: str,
                threshold_ms: float, fn):
    """跑一面并记墙钟耗时；面内异常照旧上抛，不吞不改语义。"""
    start = time.perf_counter()
    result = fn()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    rows.append({"name": name, "label": label,
                 "elapsed_ms": round(elapsed_ms, 3),
                 "slow": elapsed_ms > threshold_ms})
    return result


def _performance_profile(rows: list[dict], total_ms: float,
                         threshold_ms: float, threshold_source: str,
                         threshold_error: str | None) -> dict:
    slowest = max(rows, key=lambda r: r["elapsed_ms"]) if rows \
        else None
    return {
        "faces": rows,
        "total_ms": round(total_ms, 3),
        "faces_total_ms": round(
            sum(r["elapsed_ms"] for r in rows), 3),
        "slowest_face": slowest["name"] if slowest else None,
        "slowest_ms": slowest["elapsed_ms"] if slowest else None,
        "warn_threshold_ms": threshold_ms,
        "threshold_source": threshold_source,
        "threshold_error": threshold_error,
        "slow_faces": [r["name"] for r in rows if r["slow"]],
        "note": "单次运行墙钟实测（含子进程 --version 等待），"
                "受机器负载影响，只作定位慢面的证据；"
                "total_ms 含 warnings 汇总，faces_total_ms "
                "为九面之和",
    }


def _perf_warnings(profile: dict) -> list[dict]:
    out = []
    if profile["threshold_error"]:
        out.append({
            "code": "doctor_perf_threshold_config_error",
            "level": "warn",
            "message": f"慢面阈值配置错误：{profile['threshold_error']}，"
                       f"已回默认 {PERF_WARN_MS:g} ms",
            "remedy": "把 AGENT_STACK_DOCTOR_PERF_WARN_MS 设为"
                      "正数毫秒或撤掉用默认"})
    remedies = {name: remedy for name, _label, remedy in _PERF_FACES}
    for row in profile["faces"]:
        if row["slow"]:
            out.append({
                "code": f"doctor_slow_face:{row['name']}",
                "level": "warn",
                "message": f"doctor {row['label']}耗时 "
                           f"{row['elapsed_ms']:g} ms，超慢面阈值 "
                           f"{profile['warn_threshold_ms']:g} ms",
                "remedy": remedies.get(
                    row["name"],
                    "看 performance 剖面定位慢面；慢机/大账本可调"
                    " AGENT_STACK_DOCTOR_PERF_WARN_MS 放宽")})
    return out


def snapshot(store: TopicStore | None = None,
             env: dict | None = None,
             config_dir: Path | str | None = None) -> dict:
    """九面汇总 + warnings + performance 剖面 + schema_version。只读。"""
    _doctor = sys.modules.get("agent_stack.apps.swarm.doctor") \
        or sys.modules.get("agent_stack.apps.swarm_doctor")
    if _doctor is None:
        import importlib
        _doctor = importlib.import_module(
            "agent_stack.apps.swarm.doctor")
    switch_states = _doctor.switch_states
    config_states = _doctor.config_states
    dependency_states = _doctor.dependency_states
    ledger_isolation = _doctor.ledger_isolation
    a2a_states = _doctor.a2a_states
    trigger_states = _doctor.trigger_states
    ledger_states = _doctor.ledger_states
    session_states = _doctor.session_states
    gateway_states = _doctor.gateway_states
    total_start = time.perf_counter()
    threshold_ms, threshold_source, threshold_error = \
        _perf_threshold(env)
    rows: list[dict] = []
    labels = {name: label for name, label, _r in _PERF_FACES}

    def timed(name, fn):
        return _timed_face(rows, name, labels[name],
                           threshold_ms, fn)

    switches = timed("switches", lambda: switch_states(env))
    configs = timed("configs",
                    lambda: config_states(env, config_dir))
    deps = timed("dependencies",
                 lambda: dependency_states(env,
                                           config_dir=config_dir))
    ledger = timed("ledger", lambda: ledger_isolation(store))
    a2a = timed("a2a", lambda: a2a_states(env, config_dir))
    triggers = timed("triggers",
                     lambda: trigger_states(env, config_dir))
    ledgers = timed("ledgers",
                    lambda: ledger_states(env, a2a=a2a,
                                          triggers=triggers))
    session = timed("session_items", lambda: session_states(env))
    gateway = timed("model_gateway",
                    lambda: gateway_states(env, config_dir))
    warnings = _warnings(switches, configs, deps, a2a, triggers,
                         ledgers, session, gateway)
    if (ledger.get("corrupt_topics") or 0) > 0 \
            or (ledger.get("corrupt_units") or 0) > 0:
        warnings.append({
            "code": "ledger_isolation_nonempty", "level": "warn",
            "message": f"隔离清单非空：坏 topic {ledger['corrupt_topics']}、"
                       f"坏 unit {ledger['corrupt_units']}"
                       f"（扫描 {ledger['topics_scanned']} topic）",
            "remedy": "看 store corrupt_topics/corrupt_units 清单逐个处置"})
    profile = _performance_profile(
        rows, (time.perf_counter() - total_start) * 1000.0,
        threshold_ms, threshold_source, threshold_error)
    warnings.extend(_perf_warnings(profile))
    level = "error" if any(w["level"] == "error" for w in warnings) \
        else "warn" if warnings else "ok"
    return {"schema_version": SNAPSHOT_SCHEMA_VERSION,
            "level": level, "switches": switches, "configs": configs,
            "dependencies": deps, "ledger": ledger, "a2a": a2a,
            "triggers": triggers, "ledgers": ledgers,
            "session_items": session, "model_gateway": gateway,
            "performance": profile,
            "warnings": warnings}


# snapshot 契约的顶层形状（第五十三批）：list 面与 dict 面分开
# 钉类型；未知新键允许（同版本加法演进，消费方忽略不认识的
# 键），已有键缺失/改类型是契约破坏，校验当场报。
_SNAPSHOT_LIST_KEYS = ("switches", "configs", "dependencies",
                       "warnings")
_SNAPSHOT_DICT_KEYS = ("ledger", "a2a", "triggers", "ledgers",
                       "session_items", "model_gateway",
                       "performance")
_SNAPSHOT_LEVELS = ("ok", "warn", "error")


def _snapshot_version_error(version, allow_legacy: bool):
    """返回 schema_version 错误串；legacy 且允许时返回 None。"""
    if version is None:
        if allow_legacy:
            return None
        return ("缺 schema_version（版本化前遗留形状，"
                "不能假装当前契约；尽力读核心键用 allow_legacy）")
    if isinstance(version, bool) or not isinstance(version, int):
        return f"schema_version 不是整数（{version!r}）"
    if version < 1:
        return f"schema_version 非法（{version}）"
    if version > SNAPSHOT_SCHEMA_VERSION:
        return (f"schema_version={version} 高于本模块支持的 "
                f"{SNAPSHOT_SCHEMA_VERSION}，先升级消费方再读")
    return None


def _validate_snapshot_keys(snap: dict, errors: list) -> None:
    """level 枚举与 list/dict 核心键形状校验。"""
    if snap.get("level") not in _SNAPSHOT_LEVELS:
        errors.append(f"level 非法（{snap.get('level')!r}，"
                      f"应在 {_SNAPSHOT_LEVELS} 内）")
    for key in _SNAPSHOT_LIST_KEYS:
        if not isinstance(snap.get(key), list):
            errors.append(f"{key} 缺失或不是 list")
    for key in _SNAPSHOT_DICT_KEYS:
        if not isinstance(snap.get(key), dict):
            errors.append(f"{key} 缺失或不是 dict")


def _validate_snapshot_warnings(warnings, errors: list) -> None:
    """逐条校验 warning 的必填字符串字段与 level 枚举。"""
    if not isinstance(warnings, list):
        return
    for i, w in enumerate(warnings):
        if not isinstance(w, dict) or any(
                not isinstance(w.get(k), str)
                for k in ("code", "level", "message", "remedy")):
            errors.append(
                f"warnings[{i}] 形状坏（须含字符串 "
                "code/level/message/remedy）")
        elif w["level"] not in ("warn", "error"):
            errors.append(f"warnings[{i}].level 非法"
                          f"（{w['level']!r}）")


def _validate_perf_faces(perf, errors: list) -> None:
    """performance 存在时 faces 必须是 list。"""
    if isinstance(perf, dict) and not isinstance(
            perf.get("faces"), list):
        errors.append("performance.faces 缺失或不是 list")


def validate_snapshot(snap, *, allow_legacy: bool = False) -> list:
    """校验 snapshot 是否符合当前 JSON 契约，返回错误清单（空=过）。

    allow_legacy=True 时无 schema_version 的版本化前遗留形状
    不因缺版本报错（核心键仍全查）；默认严格，缺版本即报错。
    高于支持版本的 snapshot 明确报错不硬读——新契约可能已
    改语义，消费方须先升级。JSON 不可序列化同样是契约破坏
    （--json 发不出去），一并报。
    """
    errors: list[str] = []
    if not isinstance(snap, dict):
        return [f"snapshot 不是 dict（{type(snap).__name__}）"]
    version_error = _snapshot_version_error(
        snap.get("schema_version"), allow_legacy)
    if version_error:
        errors.append(version_error)
    _validate_snapshot_keys(snap, errors)
    _validate_snapshot_warnings(snap.get("warnings"), errors)
    _validate_perf_faces(snap.get("performance"), errors)
    try:
        json.dumps(snap, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"JSON 不可序列化：{exc}")
    return errors


def schema_compatibility(snap) -> dict:
    """消费方判 snapshot 契约状态：current/legacy/newer/invalid。

    只判版本面不查全形状（全查用 validate_snapshot）；legacy
    是无 schema_version 但带核心键的版本化前遗留形状，只能
    尽力读、不能假装当前契约。
    """
    base = {"supported_schema_version": SNAPSHOT_SCHEMA_VERSION}
    if not isinstance(snap, dict):
        return {**base, "status": "invalid", "schema_version": None,
                "note": "snapshot 不是 dict"}
    version = snap.get("schema_version")
    if version is None:
        core = ("level", "switches", "configs", "dependencies",
                "ledger", "warnings")
        if all(k in snap for k in core):
            return {**base, "status": "legacy_unversioned",
                    "schema_version": None,
                    "note": "版本化前遗留形状，只能尽力读核心键，"
                            "新面/新键可能缺席"}
        return {**base, "status": "invalid", "schema_version": None,
                "note": "缺 schema_version 且核心键不全"}
    if isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        return {**base, "status": "invalid",
                "schema_version": version,
                "note": "schema_version 不是正整数"}
    if version > SNAPSHOT_SCHEMA_VERSION:
        return {**base, "status": "newer",
                "schema_version": version,
                "note": "高于本模块支持版本，先升级消费方再读，"
                        "不硬读新契约"}
    return {**base, "status": "current", "schema_version": version,
            "note": "当前契约；同版本只做加法，未知键忽略"}
