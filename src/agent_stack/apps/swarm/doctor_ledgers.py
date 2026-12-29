"""swarm doctor 账本文件/审计/决策/session_items 自检面（自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_a2a import (
    _trigger_issue, a2a_states, trigger_states,
)

_DECISION_STATUSES = ("pending", "resolved", "cancelled", "expired")
# 审计账本词表（第四十二批）：写入方只有 human_actions 四动作
# 与 decision_gate 七个 gate 动作，result 为两边 _finish 的
# ok/already/error + gate_expire_rotation 的 expired +
# gate_orca_pushback 收据的 pushed/failed/unsupported
# （skipped 非 Orca 来源不落账，不在词表）。词表外值计
# unknown 并列原值明示，不静默并入已知类。
AUDIT_ACTIONS = ("resolve", "snooze", "retry", "recover",
                 "gate_create", "gate_message", "gate_resolve",
                 "gate_cancel", "gate_escalate",
                 "gate_expire_rotation", "gate_orca_pushback")
AUDIT_RESULTS = ("ok", "already", "error", "expired",
                 "pushed", "failed", "unsupported")
_AUDIT_UNKNOWN_CAP = 20  # 词表外原值清单封顶，超了明说截断
AUDIT_WHO_TARGET_CAP = 20  # who/target 分布清单封顶（第四十四批）




def _doctor_module():
    _doctor = sys.modules.get("agent_stack.apps.swarm.doctor") \
        or sys.modules.get("agent_stack.apps.swarm_doctor")
    if _doctor is None:
        import importlib
        _doctor = importlib.import_module(
            "agent_stack.apps.swarm.doctor")
    return _doctor


def _ledger_scan_window():
    return _doctor_module().LEDGER_SCAN_WINDOW


def _ledger_warn_bytes():
    return _doctor_module().LEDGER_WARN_BYTES


def _ledger_warn_lines():
    return _doctor_module().LEDGER_WARN_LINES
def _audit_label(value, limit: int) -> str:
    """who/target 分布标签：脱敏截断后的展示形（共用口径）。

    缺失/空字符串写 <missing> 不编造身份；非字符串写 JSON
    形状明示坏账；字符串过 obslog.redact 密钥打码再截断
    （who 60/target 120，同控制台最近行口径）。计数按展示
    形聚合：仅截断后同前缀的长值会并入同一标签，distinct
    数的是展示形个数，不是原文个数——明说不冒充。
    """
    from agent_stack.ports.obslog import redact
    if value is None or (isinstance(value, str)
                         and not value.strip()):
        return "<missing>"
    shown = value if isinstance(value, str) else \
        json.dumps(value, ensure_ascii=False)
    return redact(shown)[:limit]


def audit_who_target_counts(rows) -> dict:
    """审计 who/target 分布（第四十四批，doctor/控制台共用）。

    rows 是窗口内 valid 审计行（dict 迭代）。who/target 是
    自由文本无词表：按 _audit_label 脱敏截断形计数，清单
    按计数降序、标签升序封顶 AUDIT_WHO_TARGET_CAP，
    *_truncated 明说封顶、*_other_count 是封顶外合计数、
    *_distinct 是窗口内展示形真数——封顶清单 + other 之和
    = 窗口 valid 行数，不把抽样说全量。空 rows 给空清单
    与真零（数过为零）；读不出来由调用方写 null，不在此
    冒充。
    """
    rows = list(rows)
    out: dict = {}
    for field, limit in (("who", 60), ("target", 120)):
        counts: dict[str, int] = {}
        for row in rows:
            label = _audit_label(row.get(field), limit)
            counts[label] = counts.get(label, 0) + 1
        items = sorted(counts.items(),
                       key=lambda kv: (-kv[1], kv[0]))
        out[f"{field}_counts"] = \
            dict(items[:AUDIT_WHO_TARGET_CAP])
        out[f"{field}_distinct"] = len(counts)
        out[f"{field}_truncated"] = \
            len(items) > AUDIT_WHO_TARGET_CAP
        out[f"{field}_other_count"] = \
            sum(v for _, v in items[AUDIT_WHO_TARGET_CAP:])
    return out


def _life_dir(env: dict, *, env_injected: bool) -> Path | None:
    """life 目录定位：AGENT_STACK_LIFE_DIR > AGENT_STACK_HOME/
    life > HOME/life（同 runtime.paths.life_dir 与 decision_gate/
    human_actions 的落点口径），但读注入 env 而非 os.environ
    ——doctor 注入 env 时不许偷读真账本；注入 env 又没给
    上述任一时返回 None，计数写 null 不猜路径。"""
    life_raw = _raw(env, "AGENT_STACK_LIFE_DIR")
    if life_raw:
        return Path(life_raw).expanduser()
    home = _raw(env, "AGENT_STACK_HOME") or _raw(env, "HOME")
    if not home and not env_injected:
        home = str(Path.home())
    if not home:
        return None
    return Path(home).expanduser() / "life"


def _decision_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """decision gate 账本计数（第三十九批，全保留段扫描）。

    路径口径同 decision_gate._gates_path（life 目录下
    decision-gates.jsonl），但读注入 env 而非 os.environ——
    doctor 注入 env 时不许偷读真账本；注入 env 又没给
    AGENT_STACK_LIFE_DIR/AGENT_STACK_HOME/HOME 时计数写
    null，不猜路径。不走 decision_gate.list_gates：它持锁
    读会落 .lock 文件（doctor 只读不落文件）且轮转配置读
    os.environ 与注入 env 对不上；此处用 ledger_rotation
    共用跨段读面无锁快照（段写是原子 replace，轮转改名
    交错时读不出来明说 error，不拿部分冒充全量）。

    状态账本口径：同 gate_id 最新段胜出（expired 墓碑胜出、
    原 pending 不复活），gate_counts 是去重后最新状态计数；
    total/valid/bad 是保留段原始行数（valid = 可解析且带
    gate_id 的行，坏 JSON/非对象/缺 gate_id 计 bad 不静默
    跳过），superseded_rows = 被更新段同 id 行覆盖的旧行数。
    status 缺失按 decision_gate.from_dict 口径算 pending；
    词表外 status 计 unknown 明示（这类 gate 既不阻塞也
    不在 pending 清单，须人看）。pending 可能在任一保留段，
    故全段扫描、truncated 恒 False（scan_window null）。
    """
    from agent_stack.gateways.external import ledger_rotation as ROT
    life = _life_dir(env, env_injected=env_injected)
    if life is None:
        return {"path": None, "exists": None, "total_lines": None,
                "valid_rows": None, "bad_rows": None,
                "truncated": None, "segments": None,
                "archive_segments": None, "gate_count": None,
                "gate_counts": None, "pending_count": None,
                "expired_count": None, "superseded_rows": None,
                "error": None,
                "note": "注入 env 未给 AGENT_STACK_LIFE_DIR/"
                        "AGENT_STACK_HOME/HOME，账本路径无从"
                        "定位，计数 null"}
    path = life / "decision-gates.jsonl"
    out: dict = {"path": str(path), "error": None}
    try:
        scan = ROT.read_ledger_lines(path)
    except OSError as exc:  # noqa: swallow（账本读不出来是报告内容，不冒充空账本）
        out.update({"exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "gate_count": None,
                    "gate_counts": None, "pending_count": None,
                    "expired_count": None, "superseded_rows": None,
                    "error": str(exc)})
        return out
    latest: dict[str, dict] = {}
    valid = 0
    for line in scan["lines"]:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行计数明示，不因一行丢整账）
            continue
        if not isinstance(row, dict) or not row.get("gate_id"):
            continue
        valid += 1
        latest[str(row["gate_id"])] = row
    counts = {status: 0 for status in (*_DECISION_STATUSES, "unknown")}
    for row in latest.values():
        status = str(row.get("status") or "pending")
        counts[status if status in counts else "unknown"] += 1
    out.update({
        "exists": scan["exists"],
        "total_lines": len(scan["lines"]), "valid_rows": valid,
        "bad_rows": len(scan["lines"]) - valid, "truncated": False,
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "gate_count": len(latest), "gate_counts": counts,
        "pending_count": counts["pending"],
        "expired_count": counts["expired"],
        "superseded_rows": valid - len(latest),
        "note": "全保留段扫描，同 gate 最新段胜出；"
                "pending 在归档段照常计数"
        if scan["exists"] else "从未建过 gate"})
    return out


def _audit_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """human-actions 审计账本计数（第四十一批，尾部窗口扫描）。

    路径口径同 human_actions.audit_path（life 目录下
    human-actions.jsonl），但读注入 env 而非 os.environ——
    doctor 注入 env 时不许偷读真账本；注入 env 又没给
    AGENT_STACK_LIFE_DIR/AGENT_STACK_HOME/HOME 时计数写
    null，不猜路径。不走 human_actions.read_audit_rows：
    它读不出返回空表、坏行静默跳过（幂等判定口径），doctor
    要坏行计数与读不出明说；此处用 ledger_rotation 共用
    跨段读面无锁快照（段写是原子 replace，轮转改名交错时
    读不出来明说 error，不拿部分冒充全量）。

    只追加账口径同 trigger/push：total_lines 是保留段内
    总行数，valid/bad 是尾部 _ledger_scan_window() 窗口内
    真数（valid = 可解析的 JSON 对象行，坏 JSON/非对象计
    bad 不静默跳过），truncated 明说窗口外还有。审计历史
    超保留窗口即被轮转清理，total 不是历史全量。

    action/result 分布（第四十二批）同窗口口径：只数窗口内
    valid 行，action_counts/result_counts 按 AUDIT_ACTIONS/
    AUDIT_RESULTS 词表补零（零是数过为零），另加 unknown
    桶；词表外原值在 unknown_actions/unknown_results 列出
    计数（缺失/非字符串写 <missing>/JSON 形状，清单封顶
    _AUDIT_UNKNOWN_CAP、超了 unknown_*_truncated 明说，
    unknown 总数仍是窗口真数）。action_result_counts 是
    非零交叉分布。坏行不进分布（已计 bad_rows）；分布三数
    之和 = valid_rows。路径无从定位/读不出来分布写 null，
    不写零分布冒充没发生过动作。who/target 分布（第四十四
    批）同窗口同 valid 行，口径见 audit_who_target_counts
    （脱敏截断、封顶明说、other/distinct 真数），控制台
    审计面共用同一函数不漂移。
    """
    from agent_stack.gateways.external import ledger_rotation as ROT
    life = _life_dir(env, env_injected=env_injected)
    if life is None:
        return {"path": None, "exists": None, "total_lines": None,
                "valid_rows": None, "bad_rows": None,
                "truncated": None, "segments": None,
                "archive_segments": None, "error": None,
                "action_counts": None, "result_counts": None,
                "action_result_counts": None,
                "unknown_actions": None, "unknown_results": None,
                "unknown_actions_truncated": None,
                "unknown_results_truncated": None,
                "who_counts": None, "who_distinct": None,
                "who_truncated": None, "who_other_count": None,
                "target_counts": None, "target_distinct": None,
                "target_truncated": None,
                "target_other_count": None,
                "note": "注入 env 未给 AGENT_STACK_LIFE_DIR/"
                        "AGENT_STACK_HOME/HOME，账本路径无从"
                        "定位，计数 null"}
    path = life / "human-actions.jsonl"
    out: dict = {"path": str(path), "error": None}
    try:
        scan = ROT.read_ledger_lines(path)
    except OSError as exc:  # noqa: swallow（账本读不出来是报告内容，不冒充空账本）
        out.update({"exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "error": str(exc),
                    "action_counts": None, "result_counts": None,
                    "action_result_counts": None,
                    "unknown_actions": None,
                    "unknown_results": None,
                    "unknown_actions_truncated": None,
                    "unknown_results_truncated": None,
                    "who_counts": None, "who_distinct": None,
                    "who_truncated": None,
                    "who_other_count": None,
                    "target_counts": None,
                    "target_distinct": None,
                    "target_truncated": None,
                    "target_other_count": None})
        return out
    window = scan["lines"][-_ledger_scan_window():]
    valid = 0
    action_counts = {a: 0 for a in (*AUDIT_ACTIONS, "unknown")}
    result_counts = {r: 0 for r in (*AUDIT_RESULTS, "unknown")}
    cross: dict[str, dict[str, int]] = {}
    unknown_actions: dict[str, int] = {}
    unknown_results: dict[str, int] = {}
    valid_rows_list: list[dict] = []

    def _bucket(value, vocab, unknown: dict) -> str:
        if isinstance(value, str) and value in vocab:
            return value
        shown = "<missing>" if value is None else \
            value if isinstance(value, str) else \
            json.dumps(value, ensure_ascii=False)
        unknown[shown[:80]] = unknown.get(shown[:80], 0) + 1
        return "unknown"

    for line in window:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行计数明示，不因一行丢整账）
            continue
        if isinstance(row, dict):
            valid += 1
            valid_rows_list.append(row)
            action = _bucket(row.get("action"), AUDIT_ACTIONS,
                             unknown_actions)
            result = _bucket(row.get("result"), AUDIT_RESULTS,
                             unknown_results)
            action_counts[action] += 1
            result_counts[result] += 1
            cross.setdefault(action, {})[result] = \
                cross.setdefault(action, {}).get(result, 0) + 1

    def _capped(unknown: dict) -> tuple[dict, bool]:
        items = sorted(unknown.items(),
                       key=lambda kv: (-kv[1], kv[0]))
        return (dict(items[:_AUDIT_UNKNOWN_CAP]),
                len(items) > _AUDIT_UNKNOWN_CAP)

    ua, ua_trunc = _capped(unknown_actions)
    ur, ur_trunc = _capped(unknown_results)
    out.update({
        "exists": scan["exists"],
        "total_lines": len(scan["lines"]), "valid_rows": valid,
        "bad_rows": len(window) - valid,
        "truncated": len(scan["lines"]) > _ledger_scan_window(),
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "action_counts": action_counts,
        "result_counts": result_counts,
        "action_result_counts": cross,
        "unknown_actions": ua, "unknown_results": ur,
        "unknown_actions_truncated": ua_trunc,
        "unknown_results_truncated": ur_trunc,
        **audit_who_target_counts(valid_rows_list),
        "note": "尾部窗口计数，保留段跨段读；超保留窗口的"
                "审计历史已被轮转清理"
        if scan["exists"] else "从未落过审计"})
    return out


def _rotation_block(env: dict, path: Path | None) -> dict:
    """轮转状态块：内置真值 + env 配置 + 段数（只 stat/列目录）。

    配置口径取 ledger_rotation.rotation_config（单一事实源）；
    path 为 None（无从定位）段数 null 不写 0，配置照常报。
    """
    from agent_stack.gateways.external import ledger_rotation as ROT
    state = ROT.rotation_state(path, env)
    return {"built_in_rotation": True,
            "enabled": state["enabled"],
            "max_lines": state["max_lines"],
            "max_bytes": state["max_bytes"],
            "keep_segments": state["keep_segments"],
            "config_error": state["error"] or None,
            "segments": state["segments"],
            "archive_segments": state["archive_segments"]}


def _ledger_archives(path: Path, env: dict) -> dict:
    """同目录归档探测：只 stat 不读取内容。

    内置轮转段（.<14位时间戳>.<6位微秒>[-序号]）与部署层
    手工归档（.1/.1.gz/.gz/.2026-12-22*）都认、分开计数；
    无关同名前缀文件不算。目录读不出来时计数 null 明示，
    不写 0 冒充从未轮转；轮转配置照常报。
    """
    out: dict = {**_rotation_block(env, path),
                 "archive_count": None, "archive_bytes": None,
                 "built_in_archive_count": None,
                 "manual_archive_count": None, "archives": None,
                 "note": "内置轮转写前归档、读面跨保留段计数；"
                         "手工归档只探测计数、不进读面"}
    if out["config_error"]:
        out["note"] += f"；轮转配置错误：{out['config_error']}"
    elif not out["enabled"]:
        out["note"] += "；轮转已被 env 关闭，只追加"
    try:
        siblings = list(path.parent.iterdir())
    except OSError as exc:  # noqa: swallow（目录读不出来是报告内容）
        out["note"] += f"；归档探测失败：{exc}"
        return out
    found = []
    total = 0
    unreadable = 0
    for sib in siblings:
        if sib.name == path.name or not sib.name.startswith(path.name):
            continue
        suffix = sib.name[len(path.name):]
        if not _ARCHIVE_SUFFIX.fullmatch(suffix):
            continue
        try:
            size = sib.stat().st_size
        except OSError:  # noqa: swallow（单个归档 stat 失败计数明示）
            unreadable += 1
            continue
        found.append({"name": sib.name, "size_bytes": size,
                      "built_in": bool(
                          _BUILTIN_ARCHIVE_SUFFIX.fullmatch(suffix))})
        total += size
    found.sort(key=lambda r: r["name"])
    built_in = sum(1 for r in found if r["built_in"])
    out.update({"archive_count": len(found), "archive_bytes": total,
                "built_in_archive_count": built_in,
                "manual_archive_count": len(found) - built_in,
                "archives": found})
    if unreadable:
        out["note"] += f"；{unreadable} 个归档 stat 失败未计入"
    return out


def _ledger_issue(row: dict, code: str, level: str,
                  message: str, remedy: str) -> None:
    _trigger_issue(row, code, level, message, remedy)


def _ledger_missing_rotation(env: dict) -> dict:
    return {**_rotation_block(env, None),
            "archive_count": None, "archive_bytes": None,
            "built_in_archive_count": None,
            "manual_archive_count": None,
            "archives": None,
            "note": "路径无从定位，未探测归档；"
                    "内置轮转配置照常报"}


def _apply_ledger_file_size(row: dict, label: str, path: str,
                            target: Path, error) -> None:
    if row["exists"] is None and not error:
        # 关闭态汇总不报 exists；文件面按路径实探（只 stat）。
        row["exists"] = target.exists()
    if row["exists"]:
        try:
            row["size_bytes"] = target.stat().st_size
        except FileNotFoundError:  # noqa: swallow（只有归档段、现役段还没写：现役大小真零）
            row["size_bytes"] = 0
        except OSError as exc:  # noqa: swallow（stat 失败大小写 null 明示）
            _ledger_issue(row, "ledger_stat_failed", "info",
                          f"{label} stat 失败，大小未知：{exc}",
                          f"查 {path} 权限/形状")
    elif row["exists"] is False:
        row["size_bytes"] = 0


def _ledger_row_extra_issues(row: dict, label: str, path: str,
                             scan_window, truncated) -> None:
    gate_counts = row.get("gate_counts") or {}
    if gate_counts.get("unknown"):
        _ledger_issue(row, "decision_gate_unknown_status", "info",
                      f"{label}有 {gate_counts['unknown']} 个 gate 状态不在"
                      " pending/resolved/cancelled/expired 词表内"
                      "（既不阻塞也不在 pending 清单）",
                      f"看 {path} 这些 gate 行处置")
    for field, label_zh in (("action_counts", "action"),
                            ("result_counts", "result")):
        counts = row.get(field) or {}
        if counts.get("unknown"):
            shown = row.get(f"unknown_{label_zh}s") or {}
            _ledger_issue(row, f"audit_unknown_{label_zh}", "info",
                          f"{label}窗口内 {counts['unknown']} 行 {label_zh} "
                          f"不在词表内（原值 {shown}）",
                          f"看 {path} 这些行是新写入方还是坏账")
    if truncated:
        _ledger_issue(row, "ledger_scan_truncated", "info",
                      f"{label}保留段总行数 {row['total_lines']} 超扫描窗口 "
                      f"{scan_window}，有效/坏行计数只覆盖尾部窗口",
                      "窗口口径为设计；旧段由轮转保留策略清理，"
                      "需要全量计数时调调用方 scan_limit")


def _ledger_not_rotating_cause(rot: dict, dim: str, threshold: int,
                               warn_threshold: int) -> tuple[str, str]:
    """超警告阈的归因与 remedy：警告阈高于轮转阈，
    超阈只可能是轮转未生效，逐因明说不猜。"""
    if rot["config_error"]:
        return (f"轮转配置错误未生效（{rot['config_error']}）",
                "修 AGENT_STACK_LEDGER_* env 后下次落账"
                "自动轮转；急需瘦身可停写窗口内手工改名归档")
    if not rot["enabled"]:
        return ("轮转已被 AGENT_STACK_LEDGER_ROTATION 关闭、"
                "只追加会继续涨",
                "恢复轮转（删关闭 env）后下次落账自动归档；"
                "或停写窗口内手工改名归档并确认可接受")
    if threshold == 0 or threshold >= warn_threshold:
        shown = "0（该维不触发）" if threshold == 0 \
            else f"{threshold}（不低于警告阈值）"
        return (f"轮转{dim}阈值 {shown}，轮转不会在警告前触发",
                f"调小轮转{dim}阈值 env 到警告阈值以下，"
                "或确认大账本可接受")
    return ("轮转阈值低于警告阈值却仍超阈，轮转可能失败"
            "（现役段符号链接/改名权限）或单行过大/手工塞入",
            "查现役段是否符号链接、目录写权限与落账返回的 "
            "rotation_error；急需瘦身可停写窗口内手工改名归档")


def _ledger_threshold_issues(row: dict, label: str, rot: dict,
                             total_lines, scan_window) -> None:
    if row["size_bytes"] is not None \
            and row["size_bytes"] >= _ledger_warn_bytes():
        cause, remedy = _ledger_not_rotating_cause(
            rot, "字节", rot["max_bytes"], _ledger_warn_bytes())
        _ledger_issue(row, "ledger_size_over_threshold", "warn",
                      f"{label}现役段大小 {row['size_bytes']} 字节 ≥ 警告"
                      f"阈值 {_ledger_warn_bytes()} 字节（10 MiB），{cause}",
                      remedy)
    if total_lines is None or total_lines < _ledger_warn_lines():
        return
    # 总行数是保留段合计：轮转正常时上限约
    # (keep+1)×max_lines，超警告阈同样按未生效归因，
    # 但保留段多/阈值大时合计可合法超阈，文案明说口径。
    if rot["enabled"] and not rot["config_error"] \
            and rot["max_lines"] \
            and (rot["keep_segments"] + 1) * rot["max_lines"] \
            >= _ledger_warn_lines():
        cause = (f"保留 {rot['keep_segments']} 段 × "
                 f"{rot['max_lines']} 行的合计上限本就可超"
                 "警告阈值，轮转未必失效")
        remedy = ("确认保留段数/行数阈值与磁盘预算匹配；"
                  "想压总行数调小 "
                  "AGENT_STACK_LEDGER_KEEP_SEGMENTS 或 "
                  "_MAX_LINES")
    else:
        cause, remedy = _ledger_not_rotating_cause(
            rot, "行数", rot["max_lines"], _ledger_warn_lines())
    scan_desc = (f"扫描只覆盖尾部 {scan_window} 行窗口"
                 if scan_window else "全保留段扫描")
    _ledger_issue(row, "ledger_lines_over_threshold", "warn",
                  f"{label}保留段总行数 {total_lines} ≥ 警告阈值 "
                  f"{_ledger_warn_lines()} 行（{scan_desc}），{cause}",
                  remedy)


def _ledger_file_row(name: str, label: str, *, env: dict,
                     path: str | None,
                     disabled: bool, exists, total_lines,
                     valid_rows, bad_rows, truncated,
                     error, segments=None,
                     archive_segments=None,
                     scan_window=LEDGER_SCAN_WINDOW,
                     extra: dict | None = None) -> dict:
    """一本账的文件面：大小/行数/坏行/截断/轮转 + 阈值 issues。

    计数口径：total_lines 是保留段内非空行（跨段读，见
    ledger_rotation），valid/bad 默认是尾部 _ledger_scan_window()
    窗口内真数，truncated 明说窗口外还有；scan_window=None
    表示全保留段扫描（decision 状态账本，pending 可能在任一
    段），valid/bad 即全量真数。extra 是该账专属计数面
    （decision 的 gate 状态计数）原样并入行。读不到/路径无从
    定位/已关闭时大小与计数写 null，不写 0。坏行与读不出
    的 warn/error 已由第五/六面进 warnings，此处只记 info
    不重复造；大小/行数超警告阈是本面新增 warn——警告阈
    高于轮转阈，超阈即轮转未生效，文案按因明说。
    """
    row: dict = {
        "name": name, "label": label, "path": path,
        "disabled": disabled, "exists": exists,
        "size_bytes": None, "total_lines": total_lines,
        "valid_rows": valid_rows, "bad_rows": bad_rows,
        "scan_window": scan_window, "truncated": truncated,
        "segments": segments, "archive_segments": archive_segments,
        "error": error or None, "rotation": None, "issues": [],
        **(extra or {}),
    }

    if disabled:
        _ledger_issue(row, "ledger_disabled", "info",
                      f"{label}已关闭，不再落账（历史文件大小照常报）",
                      "确认关闭是有意的；恢复删关闭 env")
    if path is None:
        row["rotation"] = _ledger_missing_rotation(env)
        return row
    target = Path(path)
    _apply_ledger_file_size(row, label, path, target, error)
    row["rotation"] = _ledger_archives(target, env)
    if row["segments"] is None:
        row["segments"] = row["rotation"]["segments"]
    if row["archive_segments"] is None:
        row["archive_segments"] = row["rotation"]["archive_segments"]
    if (bad_rows or 0) > 0:
        _ledger_issue(row, "ledger_bad_rows", "info",
                      f"{label}窗口内坏行 {bad_rows}（warnings 面已报）",
                      f"看 {path} 坏行处置")
    _ledger_row_extra_issues(row, label, path, scan_window, truncated)
    rot = row["rotation"]
    _ledger_threshold_issues(row, label, rot, total_lines, scan_window)
    return row


def _default_trigger_path(e: dict, env_injected: bool, tled: dict):
    """trigger 账本关闭且无 path 时，按默认家目录口径补历史文件路径。

    注入 env 又没有 home 时不猜，返回 None（不偷读真家目录）。
    """
    tpath = tled.get("path")
    if tpath is not None or not tled.get("disabled"):
        return tpath
    home = _raw(e, "AGENT_STACK_HOME") or _raw(e, "HOME")
    if not home and not env_injected:
        home = str(Path.home())
    if not home:
        return None
    return str(Path(home) / "life" / "trigger-dispatch-events.jsonl")


def _default_denial_path(e: dict, env_injected: bool, denial: dict,
                         ledger_name: str):
    """denial 账本关闭且无 path 时，按队列根/家目录默认口径定位。"""
    dpath = denial.get("path")
    if dpath is not None or not denial.get("disabled"):
        return dpath
    qroot = _raw(e, "AGENT_STACK_QUEUE")
    home = _raw(e, "AGENT_STACK_HOME") or _raw(e, "HOME")
    if not home and not env_injected:
        home = str(Path.home())
    if qroot:
        return str(Path(qroot) / ledger_name)
    if home:
        return str(Path(home) / ".hermes" / "autonomous"
                   / "message_queue" / ledger_name)
    return None


def _denial_note(denial: dict) -> str:
    """denial 行尾注：关闭/未配置/正常计数下限三态。"""
    if denial.get("disabled"):
        return "拒绝账本已关闭，历史拒绝不落账"
    if denial.get("unconfigured"):
        return "注入 env 未给队列根/家目录，计数 null"
    return ("尾部窗口计数，保留段跨段读；落账失败/"
            "关闭期间的拒绝不在账上，计数是下限")


def ledger_states(env: dict | None = None, *,
                  a2a: dict | None = None,
                  triggers: dict | None = None) -> dict:
    """账本文件面：trigger/push/decision/audit/denial 五本账大小/行数/轮转。

    复用 a2a_states/trigger_states 已算的账本汇总（snapshot
    传入时不重复扫描）；单独调用时自算。decision 行另带
    gate 状态计数（pending/expired 等，全保留段扫描、同
    gate 最新段胜出）；audit 行是 human-actions 审计账本
    （只追加，尾部窗口计数同 trigger/push）；denial 行是
    通信拒绝账本（第六十八批，与队列同根、尾部窗口计数，
    拒绝分类分布随行；注入 env 无队列根/家目录计数 null
    不偷读真队列）。只读：stat +
    同目录归档探测 + decision/audit 跨段读行计数，不建
    目录、不搬文件、不落 lock 文件。
    """
    e = dict(os.environ) if env is None else dict(env)
    env_injected = env is not None
    if a2a is None:
        a2a = a2a_states(e)
    if triggers is None:
        triggers = trigger_states(e)
    push = a2a.get("push_ledger") or {}
    tled = triggers.get("ledger") or {}
    # trigger 账本关闭时汇总 path=None；文件面仍要报历史文件
    # 大小，按默认口径定位（注入 env 无 home 则 null 不偷读）。
    tpath = _default_trigger_path(e, env_injected, tled)
    rows = [
        _ledger_file_row(
            "trigger", "trigger 受理账本", env=e, path=tpath,
            disabled=bool(tled.get("disabled")),
            exists=tled.get("exists"),
            total_lines=tled.get("total_lines"),
            valid_rows=tled.get("count"),
            bad_rows=tled.get("bad_rows"),
            truncated=tled.get("truncated"),
            error=tled.get("error"),
            segments=tled.get("segments"),
            archive_segments=tled.get("archive_segments")),
        _ledger_file_row(
            "push", "A2A push 回调账本", env=e, path=push.get("path"),
            disabled=False, exists=push.get("exists"),
            total_lines=push.get("total_lines"),
            valid_rows=push.get("valid_rows"),
            bad_rows=push.get("bad_rows"),
            truncated=push.get("truncated"),
            error=push.get("error"),
            segments=push.get("segments"),
            archive_segments=push.get("archive_segments")),
    ]
    decision = _decision_ledger_state(e, env_injected=env_injected)
    rows.append(_ledger_file_row(
        "decision", "decision gate 账本", env=e,
        path=decision.get("path"), disabled=False,
        exists=decision.get("exists"),
        total_lines=decision.get("total_lines"),
        valid_rows=decision.get("valid_rows"),
        bad_rows=decision.get("bad_rows"),
        truncated=decision.get("truncated"),
        error=decision.get("error"),
        segments=decision.get("segments"),
        archive_segments=decision.get("archive_segments"),
        scan_window=None,
        extra={"gate_count": decision.get("gate_count"),
               "gate_counts": decision.get("gate_counts"),
               "pending_count": decision.get("pending_count"),
               "expired_count": decision.get("expired_count"),
               "superseded_rows": decision.get("superseded_rows"),
               "note": decision.get("note") or ""}))
    audit = _audit_ledger_state(e, env_injected=env_injected)
    rows.append(_ledger_file_row(
        "audit", "human-actions 审计账本", env=e,
        path=audit.get("path"), disabled=False,
        exists=audit.get("exists"),
        total_lines=audit.get("total_lines"),
        valid_rows=audit.get("valid_rows"),
        bad_rows=audit.get("bad_rows"),
        truncated=audit.get("truncated"),
        error=audit.get("error"),
        segments=audit.get("segments"),
        archive_segments=audit.get("archive_segments"),
        extra={"action_counts": audit.get("action_counts"),
               "result_counts": audit.get("result_counts"),
               "action_result_counts":
                   audit.get("action_result_counts"),
               "unknown_actions": audit.get("unknown_actions"),
               "unknown_results": audit.get("unknown_results"),
               "unknown_actions_truncated":
                   audit.get("unknown_actions_truncated"),
               "unknown_results_truncated":
                   audit.get("unknown_results_truncated"),
               "who_counts": audit.get("who_counts"),
               "who_distinct": audit.get("who_distinct"),
               "who_truncated": audit.get("who_truncated"),
               "who_other_count": audit.get("who_other_count"),
               "target_counts": audit.get("target_counts"),
               "target_distinct": audit.get("target_distinct"),
               "target_truncated": audit.get("target_truncated"),
               "target_other_count":
                   audit.get("target_other_count"),
               "note": audit.get("note") or ""}))
    from agent_stack.gateways.message import denial_ledger as DLEDGER
    denial = DLEDGER.denial_summary(
        env=e, scan_limit=_ledger_scan_window())
    # 关闭时汇总 path=None；文件面仍要报历史文件大小，按
    # 队列根默认口径定位（注入 env 无队列根/家目录则 null）。
    dpath = _default_denial_path(
        e, env_injected, denial, DLEDGER.LEDGER_NAME)
    rows.append(_ledger_file_row(
        "denial", "通信拒绝账本", env=e, path=dpath,
        disabled=bool(denial.get("disabled")),
        exists=denial.get("exists"),
        total_lines=denial.get("total_lines"),
        valid_rows=denial.get("count"),
        bad_rows=denial.get("bad_rows"),
        truncated=denial.get("truncated"),
        error=denial.get("error") or None,
        segments=denial.get("segments"),
        archive_segments=denial.get("archive_segments"),
        extra={"by_category": denial.get("by_category"),
               "directions": denial.get("directions"),
               "unconfigured": denial.get("unconfigured"),
               "latest_at": denial.get("latest_at"),
               "trend": denial.get("trend"),
               "note": _denial_note(denial)}))
    from agent_stack.gateways.external import ledger_rotation as ROT
    return {
        "ledgers": rows,
        "thresholds": {"warn_bytes": _ledger_warn_bytes(),
                       "warn_lines": _ledger_warn_lines(),
                       "scan_window": _ledger_scan_window(),
                       "rotation": ROT.rotation_config(e)},
        "note": "五本账共用内置轮转（trigger/push/audit/denial 写前、"
                "decision 创建时归档，保留段跨段读）；"
                "超警告阈说明轮转未生效，doctor 只读不搬文件",
    }


def _session_items_path(env: dict, *,
                        env_injected: bool) -> tuple[Path | None, str]:
    """session_items 库定位：AGENT_STACK_SESSION_ITEMS_DB >
    HOME/.agent-stack/session-items.db（同 session_history
    ._default_path 口径），但读注入 env 而非 os.environ——
    doctor 注入 env 时不许偷读真库；注入 env 又没给 DB 路径
    与 HOME 时返回 None，计数写 null 不猜路径。`~` 按注入
    HOME 展开（expanduser 会读真 HOME，注入时不能用）。"""
    home_raw = _raw(env, "HOME")
    if not home_raw and not env_injected:
        home_raw = str(Path.home())
    raw = _raw(env, "AGENT_STACK_SESSION_ITEMS_DB")
    if raw:
        if raw == "~" or raw.startswith("~/"):
            if not home_raw:
                return None, "env"
            return Path(home_raw) / raw[2:], "env"
        return Path(raw), "env"
    if not home_raw:
        return None, "default"
    return Path(home_raw) / ".agent-stack" / "session-items.db", \
        "default"


def _session_file_sizes(path, out: dict) -> dict:
    sizes: dict[str, int | None] = {}
    for key, suffix in (("size_bytes", ""), ("wal_bytes", "-wal"),
                        ("shm_bytes", "-shm"),
                        ("journal_bytes", "-journal")):
        try:
            sizes[key] = Path(str(path) + suffix).stat().st_size
        except FileNotFoundError:  # noqa: swallow（侧文件不存在是正常态，大小真零）
            sizes[key] = 0
        except OSError as exc:  # noqa: swallow（stat 失败大小写 null 明示）
            sizes[key] = None
            out["error"] = f"stat {path}{suffix} 失败：{exc}"
    return sizes


def _session_precheck(out: dict, path, sizes: dict, issue) -> bool:
    out.update(sizes)
    if all(sizes[k] is not None
           for k in ("size_bytes", "wal_bytes", "shm_bytes")):
        out["db_file_bytes"] = (sizes["size_bytes"] + sizes["wal_bytes"]
                                + sizes["shm_bytes"])
    out["exists"] = path.exists()
    if out["error"]:
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}"
              "（session 数/条数未知）",
              f"查 {path} 权限/形状")
        return True
    if not out["exists"]:
        if sizes["wal_bytes"] or sizes["shm_bytes"] \
                or sizes["journal_bytes"]:
            out["error"] = ("主库不存在但有 -wal/-shm/-journal "
                            "侧文件残留，计数未知")
            issue("session_items_unreadable", "error",
                  f"session_items 库读不出来：{out['error']}",
                  f"查 {path} 是否被误删/搬走，侧文件勿单独删")
            return True
        out.update({"sessions": 0, "total_items": 0,
                    "total_payload_bytes": 0,
                    "max_items_per_session": 0,
                    "max_payload_bytes_per_session": 0,
                    "sessions_over_default_max_items": 0,
                    "sessions_over_default_max_bytes": 0,
                    "bad_shape_rows": 0,
                    **{key: 0 for key in SESSION_COUNTER_KEYS},
                    "meta_table_exists": False,
                    "note": "库不存在（从未启用 session_items "
                            "或路径不对），计数真零"})
        return True
    if path.is_dir():
        out["error"] = "路径是目录不是 SQLite 库"
        out["size_bytes"] = None
        out["db_file_bytes"] = None
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}"
              "（session 数/条数未知）",
              f"查 {path} 形状，AGENT_STACK_SESSION_ITEMS_DB "
              "应指向 db 文件")
        return True
    wal, shm, journal = (sizes["wal_bytes"], sizes["shm_bytes"],
                         sizes["journal_bytes"])
    if journal:
        out["error"] = ("有非空 -journal 热日志，只读打开会"
                        "恢复/改写、immutable 会漏读，计数未知")
    elif wal and not Path(str(path) + "-shm").exists():
        out["error"] = ("有非空 -wal 但缺 -shm，只读打开会新建 "
                        "-shm、immutable 会漏读 WAL 数据，"
                        "计数未知")
    elif shm and not Path(str(path) + "-wal").exists():
        out["error"] = ("有 -shm 但缺 -wal，只读打开可能新建 "
                        "-wal，计数未知")
    if out["error"]:
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}",
              "先经正常 session 路径打开一次让 SQLite "
              "checkpoint/恢复，再跑 doctor；侧文件勿单独删")
        return True
    return False


def _session_db_query(path, read_mode: str, caps: dict) -> tuple[bool, dict]:
    header_wal = False
    try:
        with path.open("rb") as fh:
            header_wal = fh.read(20)[18:20] == b"\x02\x02"
    except OSError:  # noqa: swallow（头读不到后续 sqlite 打开会明说 error）
        pass
    uri = path.absolute().as_uri() + "?mode=ro" + (
        "&immutable=1" if read_mode == "immutable" else "")
    try:
        db = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=1000")
            db.execute("BEGIN")
            cols = [str(r[1]) for r in db.execute(
                "PRAGMA table_info(session_items)").fetchall()]
            required = {"session_id", "seq", "payload", "sha256",
                        "created_at"}
            if not required.issubset(cols):
                raise sqlite3.DatabaseError(
                    "缺 session_items 表或列不全"
                    f"（现有列 {cols or '无'}）")
            total = db.execute(
                "SELECT COUNT(*), COUNT(DISTINCT session_id),"
                " COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0),"
                " COALESCE(SUM(CASE WHEN"
                "  typeof(session_id) != 'text'"
                "  OR session_id = ''"
                "  OR typeof(seq) != 'integer'"
                "  OR typeof(payload) != 'text'"
                "  OR typeof(sha256) != 'text'"
                "  OR typeof(created_at) != 'text'"
                "  THEN 1 ELSE 0 END), 0),"
                " MIN(CASE WHEN typeof(created_at) = 'text'"
                "     THEN created_at END),"
                " MAX(CASE WHEN typeof(created_at) = 'text'"
                "     THEN created_at END)"
                " FROM session_items").fetchone()
            per = db.execute(
                "SELECT COALESCE(MAX(n), 0), COALESCE(MAX(b), 0),"
                " COALESCE(SUM(n > ?), 0),"
                " COALESCE(SUM(b > ?), 0) FROM ("
                " SELECT COUNT(*) AS n,"
                "  COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0)"
                "   AS b FROM session_items GROUP BY session_id)",
                (caps["max_items"], caps["max_bytes"])).fetchone()
            meta_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='session_items_meta'").fetchone()
            meta = {}
            if meta_exists:
                meta = {str(k): v for k, v in db.execute(
                    "SELECT key, value FROM session_items_meta"
                ).fetchall()}
            pragmas = {}
            for name in ("journal_mode", "page_size", "page_count",
                         "freelist_count", "auto_vacuum"):
                row = db.execute(f"PRAGMA {name}").fetchone()
                pragmas[name] = row[0] if row else None
            db.execute("ROLLBACK")
        finally:
            db.close()
    except sqlite3.Error as exc:  # noqa: swallow（库读不出来是报告内容，不冒充空库）
        return False, {"error": str(exc)}
    return True, {"total": total, "per": per, "meta_exists": meta_exists,
                  "meta": meta, "pragmas": pragmas,
                  "header_wal": header_wal}


def _session_apply_meta(out: dict, path, meta: dict, meta_exists,
                        issue) -> None:
    out["meta_table_exists"] = bool(meta_exists)
    if not meta_exists:
        issue("session_items_counters_not_migrated", "info",
              "session_items 库无 meta 表（淘汰/裁剪计数未迁移），"
              "累计淘汰/裁剪数未知（不冒充 0）",
              "下次经正常 session 路径打开自动迁移建表，"
              "计数从迁移时点起算")
        return
    bad_counters = []
    for key in SESSION_COUNTER_KEYS:
        raw = meta.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) \
                and raw >= 0:
            out[key] = raw
        elif isinstance(raw, str) and raw.isdigit():
            out[key] = int(raw)
        else:
            bad_counters.append(key)
    since = meta.get("counters_since")
    out["counters_since"] = since if isinstance(since, str) \
        and since else None
    if bad_counters:
        issue("session_items_counter_bad_shape", "warn",
              "session_items meta 计数缺失/形状坏："
              + "、".join(bad_counters)
              + "（该计数写 null，不冒充 0）",
              f"看 {path} 的 session_items_meta 表处置，"
              "勿直接改库伪造计数")


def _session_cap_issues(out: dict, caps: dict, issue) -> None:
    over = []
    if out["sessions"] > caps["max_sessions"]:
        over.append(f"session 数 {out['sessions']} > 默认 "
                    f"{caps['max_sessions']}")
    if out["sessions_over_default_max_items"]:
        over.append(f"{out['sessions_over_default_max_items']} 个 "
                    f"session 条数 > 默认 {caps['max_items']}"
                    f"（最大 {out['max_items_per_session']} 条）")
    if out["sessions_over_default_max_bytes"]:
        over.append(f"{out['sessions_over_default_max_bytes']} 个 "
                    f"session payload > 默认 {caps['max_bytes']} "
                    f"字节（最大 "
                    f"{out['max_payload_bytes_per_session']} 字节）")
    if over:
        issue("session_items_over_default_caps", "warn",
              "session_items 超默认上限：" + "；".join(over)
              + "（per-driver opts 可覆盖/关闭，也可能是上限"
                "落地前存量，doctor 无从核实际值）",
              "确认驱动 opts 的 session_items_max_* 与预期一致；"
              "无覆盖时下次 add 会裁剪/淘汰")
        return
    near = []
    for label, value, cap in (
            ("session 数", out["sessions"], caps["max_sessions"]),
            ("单 session 最大条数",
             out["max_items_per_session"], caps["max_items"]),
            ("单 session 最大 payload",
             out["max_payload_bytes_per_session"],
             caps["max_bytes"])):
        if value >= cap * 0.9:
            near.append(f"{label} {value}/{cap}")
    if near:
        issue("session_items_near_default_caps", "info",
              "session_items 接近默认上限：" + "；".join(near)
              + "（per-driver opts 可覆盖/关闭）",
              "确认保留窗口预期；超限后 add 裁最旧/淘汰"
              "最久未更新 session")


def _session_pragma_issues(out: dict, issue) -> None:
    if out["auto_vacuum"] in (0, 1):
        issue("session_items_auto_vacuum_not_incremental", "info",
              f"session_items 存量库 auto_vacuum="
              f"{out['auto_vacuum']}（0=none/1=full），裁剪/淘汰"
              "删行后 incremental_vacuum 空转、文件只涨不缩",
              "停写窗口内跑 scripts/session-vacuum.py --yes "
              "显式迁移（先 dry-run 报告；默认备份+前后核对，"
              "系统不自动 VACUUM）")
    if (out["freelist_bytes"] or 0) >= _ledger_warn_bytes():
        issue("session_items_freelist_large", "info",
              f"session_items 库空闲页 {out['freelist_bytes']} "
              f"字节（auto_vacuum={out['auto_vacuum']}，"
              "2=incremental 才自动回收）",
              "存量库停写窗口内跑 scripts/session-vacuum.py "
              "--yes 迁移启用增量回收")
    if (out["wal_bytes"] or 0) >= _ledger_warn_bytes():
        issue("session_items_wal_large", "info",
              f"session_items 库 WAL {out['wal_bytes']} 字节未 "
              "checkpoint",
              "长连接未关/读事务未结束会挡 checkpoint，"
              "确认无僵尸进程")


def session_states(env: dict | None = None) -> dict:
    """session_items 库面（第四十三/四十四批）：大小/session 数/
    条数/上限 + meta 表累计淘汰/裁剪计数（无表未迁移写 null）。

    只读不落文件：不走 SessionItems 构造器（它建目录、建库、
    开 WAL、chmod）；直接 sqlite 只读打开。已 checkpoint
    （无非空 -wal/-journal）用 immutable=1 真只读——普通
    mode=ro 打开 WAL 模式库会新建 -wal/-shm；活跃 WAL
    （-wal/-shm 齐备）用 mode=ro 不新建文件（SQLite 可能
    更新 -shm 读标记，不改主库/WAL 内容）；非空 -wal 缺
    -shm（崩溃残留）时 mode=ro 会新建 -shm、immutable 会
    漏读 WAL 数据，两条路都违只读/真数，计数写 null 明说
    未知，大小照常报。

    上限口径：default_caps 是存储层默认（500 条/8 MiB/
    1000 session），per-driver opts 可覆盖或显式 None 关闭，
    doctor 无从核某个驱动的实际值；超默认上限只明说可能
    覆盖/opt-out/上限落地前存量，不冒充违规。不读 payload
    内容、不验 sha256（完整性由续跑读面逐条校验），
    bad_shape_rows 只数列类型形状不对的行（聚合 SQL，
    payload 不进 Python）。session 数是库内有行的 session
    数（空 session 无行不计数，同 SessionItems.stats 口径）。
    """
    e = dict(os.environ) if env is None else dict(env)
    env_injected = env is not None
    path, source = _session_items_path(e, env_injected=env_injected)
    caps = {"max_items": DEFAULT_MAX_ITEMS,
            "max_bytes": DEFAULT_MAX_BYTES,
            "max_sessions": DEFAULT_MAX_SESSIONS}
    out: dict = {
        "name": "session_items", "label": "session_items 库",
        "path": str(path) if path is not None else None,
        "path_source": source, "exists": None,
        "size_bytes": None, "wal_bytes": None, "shm_bytes": None,
        "journal_bytes": None, "db_file_bytes": None,
        "sessions": None, "total_items": None,
        "total_payload_bytes": None,
        "max_items_per_session": None,
        "max_payload_bytes_per_session": None,
        "sessions_over_default_max_items": None,
        "sessions_over_default_max_bytes": None,
        "bad_shape_rows": None,
        **{key: None for key in SESSION_COUNTER_KEYS},
        "counters_since": None, "meta_table_exists": None,
        "oldest_created_at": None, "latest_created_at": None,
        "journal_mode": None, "page_size": None,
        "page_count": None, "freelist_count": None,
        "freelist_bytes": None, "allocated_bytes": None,
        "auto_vacuum": None, "read_mode": None,
        "default_caps": caps,
        "caps_note": "默认上限口径；per-driver opts 可覆盖或"
                     "显式关闭，doctor 无从核实际值",
        "integrity_verified": False,
        "error": None, "issues": [], "note": "",
    }

    def issue(code: str, level: str, message: str, remedy: str) -> None:
        out["issues"].append({"code": code, "level": level,
                              "message": message, "remedy": remedy})

    if path is None:
        out["note"] = ("注入 env 未给 AGENT_STACK_SESSION_ITEMS_DB"
                       "/HOME，库路径无从定位，计数 null")
        issue("session_items_path_unknown", "info",
              "session_items 库路径无从定位，大小/session 数/"
              "条数未知",
              "给 AGENT_STACK_SESSION_ITEMS_DB 或 HOME")
        return out
    sizes = _session_file_sizes(path, out)
    if _session_precheck(out, path, sizes, issue):
        return out
    # 只按 -wal 是否真有字节决定打开方式：部分平台（macOS 实测）关闭最后
    # 一个连接后会留下 0 字节的 -wal/-shm 残留，拿 -shm 存在当"活跃 WAL"
    # 会误走 ro 并改写 -shm 读标记，破坏"只读字节不变"。wal 为 0 字节时
    # 没有帧可漏，immutable 直接读主库就是全量真数。
    out["read_mode"] = "ro" if sizes["wal_bytes"] else "immutable"
    ok, data = _session_db_query(path, out["read_mode"], caps)
    if not ok:
        out["error"] = data["error"]
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}"
              "（session 数/条数未知）",
              f"查 {path} 权限/形状/是否被独占锁定")
        return out
    total, per = data["total"], data["per"]
    pragmas = data["pragmas"]
    out.update({
        "total_items": int(total[0]), "sessions": int(total[1]),
        "total_payload_bytes": int(total[2]),
        "bad_shape_rows": int(total[3]),
        "oldest_created_at": total[4],
        "latest_created_at": total[5],
        "max_items_per_session": int(per[0]),
        "max_payload_bytes_per_session": int(per[1]),
        "sessions_over_default_max_items": int(per[2]),
        "sessions_over_default_max_bytes": int(per[3]),
        "journal_mode": ("wal" if data["header_wal"]
                         else pragmas["journal_mode"]),
        "page_size": pragmas["page_size"],
        "page_count": pragmas["page_count"],
        "freelist_count": pragmas["freelist_count"],
        "auto_vacuum": pragmas["auto_vacuum"],
        "note": "聚合计数真数；未读 payload 内容、未验 sha256"
                "（完整性由续跑读面逐条校验）",
    })
    _session_apply_meta(out, path, data["meta"], data["meta_exists"], issue)
    if isinstance(out["page_size"], int) \
            and isinstance(out["page_count"], int):
        out["allocated_bytes"] = out["page_size"] * out["page_count"]
    if isinstance(out["page_size"], int) \
            and isinstance(out["freelist_count"], int):
        out["freelist_bytes"] = out["page_size"] \
            * out["freelist_count"]
    if out["bad_shape_rows"]:
        issue("session_items_bad_shape_rows", "warn",
              f"session_items 库有 {out['bad_shape_rows']} 行列"
              "类型形状不对（续跑读到会明确失败）",
              f"看 {path} 这些行处置，勿直接改库伪造历史")
    _session_cap_issues(out, caps, issue)
    _session_pragma_issues(out, issue)
    return out
