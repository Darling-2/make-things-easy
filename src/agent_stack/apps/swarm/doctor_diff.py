"""swarm doctor snapshot diff（自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_snapshot import (
    _PERF_FACES, schema_compatibility, validate_snapshot,
)

DIFF_SCHEMA_VERSION = 1
# snapshot 历史存档（第五十六批）：显式 opt-in 才写盘，默认
# 只读不变。保留份数默认 20，须 ≥1（至少留最新一份给

_DIFF_FACES = tuple(name for name, _label, _r in _PERF_FACES) \
    + ("performance",)
_DIFF_FACE_LABELS = {name: label for name, label, _r in _PERF_FACES}
_DIFF_FACE_LABELS["performance"] = "耗时剖面"
# 墙钟抖动键：单次实测噪声，进 diff 只会每次全红，排除并明说。
_DIFF_VOLATILE_KEYS = frozenset(
    ("elapsed_ms", "total_ms", "faces_total_ms", "slowest_ms"))
_DIFF_ENTRY_CAP = 200
_DIFF_VALUE_LIMIT = 120
_DIFF_SENSITIVE_KEY = re.compile(
    r"secret|token|password|passwd|credential|api[_-]?key"
    r"|authorization|private[_-]?key", re.IGNORECASE)
_DIFF_PATH = re.compile(r"(?:~|/[\w.\-]+)(?:/[\w.\-]+)+/?")
# Windows/UNC 绝对路径（旧版只认 POSIX 形，C:\Users\<名>\… 原样进 diff）。
_DIFF_WIN_PATH = re.compile(
    r"[A-Za-z]:(?:\\[\w.\-\[\]]+)+\\?"
    r"|\\\\[\w.\-]+(?:\\[\w.\-]+)+\\?")
_LEVEL_RANK = {"ok": 0, "warn": 1, "error": 2}


def _diff_text(value: str) -> str:
    """diff 自由文本脱敏：密钥打码 + 绝对路径只留末段 + 截断。"""
    from agent_stack.ports.obslog import redact
    out = redact(str(value))
    out = _DIFF_WIN_PATH.sub(
        lambda m: "…\\" + m.group(0).rstrip("\\").rsplit("\\", 1)[-1],
        out)
    out = _DIFF_PATH.sub(
        lambda m: "…/" + m.group(0).rstrip("/").rsplit("/", 1)[-1],
        out)
    if len(out) > _DIFF_VALUE_LIMIT:
        out = out[:_DIFF_VALUE_LIMIT] + "…[截断]"
    return out


def _diff_value(key: str, value):
    """diff 条目里的值：标量脱敏后给，容器只报形状不回显。"""
    if isinstance(value, bool) or value is None \
            or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if _DIFF_SENSITIVE_KEY.search(key):
            # *_env/*_name 豁免只认「值确实是变量名/标识符」：值若是
            # 密钥本身（长随机串/带符号）仍脱敏，不按后缀无条件放行。
            if key.endswith("_env") and re.fullmatch(
                    r"[A-Z][A-Z0-9_]{0,63}", value):
                return _diff_text(value)
            if key.endswith("_name") and re.fullmatch(
                    r"[\w.\-]{1,64}", value):
                return _diff_text(value)
            return "[已脱敏]"
        return _diff_text(value)
    if isinstance(value, dict):
        return {"type": "dict", "keys": len(value)}
    if isinstance(value, list):
        return {"type": "list", "items": len(value)}
    return _diff_text(str(value))


def _diff_equal(before, after) -> bool:
    # bool 是 int 子类：1 与 True 不是同一状态，类型不同即变化。
    if isinstance(before, bool) != isinstance(after, bool):
        return False
    return before == after


def _diff_walk(path: str, key: str, before, after,
               entries: list, state: dict) -> None:
    if _diff_equal(before, after):
        return
    if len(entries) >= _DIFF_ENTRY_CAP:
        state["omitted"] += 1
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for k in sorted(set(before) | set(after), key=str):
            if k in _DIFF_VOLATILE_KEYS:
                continue
            child = f"{path}.{k}" if path else str(k)
            if k not in before:
                _diff_entry(entries, state, child, "added",
                            None, _diff_value(str(k), after[k]))
            elif k not in after:
                _diff_entry(entries, state, child, "removed",
                            _diff_value(str(k), before[k]), None)
            else:
                _diff_walk(child, str(k), before[k], after[k],
                           entries, state)
        return
    if isinstance(before, list) and isinstance(after, list):
        keyed_b = _diff_keyed_rows(before)
        keyed_a = _diff_keyed_rows(after)
        if keyed_b is not None and keyed_a is not None:
            for name in sorted(set(keyed_b) | set(keyed_a)):
                child = f"{path}[{_diff_text(name)}]"
                if name not in keyed_b:
                    _diff_entry(entries, state, child, "added",
                                None, _diff_value(key, keyed_a[name]))
                elif name not in keyed_a:
                    _diff_entry(entries, state, child, "removed",
                                _diff_value(key, keyed_b[name]), None)
                else:
                    _diff_walk(child, key, keyed_b[name],
                               keyed_a[name], entries, state)
            return
        if len(before) == len(after):
            for i, (b, a) in enumerate(zip(before, after)):
                _diff_walk(f"{path}[{i}]", key, b, a, entries, state)
            return
    _diff_entry(entries, state, path, "changed",
                _diff_value(key, before), _diff_value(key, after))


def _diff_entry(entries: list, state: dict, path: str, kind: str,
                before, after) -> None:
    if len(entries) >= _DIFF_ENTRY_CAP:
        state["omitted"] += 1
        return
    entries.append({"path": path, "kind": kind,
                    "before": before, "after": after})


def _diff_keyed_rows(rows: list) -> dict | None:
    """list 行全带唯一字符串 name 时按 name 键匹配，否则 None。"""
    if not rows:
        return {}
    out = {}
    for row in rows:
        if not isinstance(row, dict) \
                or not isinstance(row.get("name"), str) \
                or row["name"] in out:
            return None
        out[row["name"]] = row
    return out


def _diff_warnings(before: list, after: list) -> dict:
    def group(rows):
        out: dict[str, list] = {}
        for w in rows:
            if isinstance(w, dict) and isinstance(w.get("code"), str):
                out.setdefault(w["code"], []).append(w)
        return out

    gb, ga = group(before), group(after)
    added, resolved, persisting = [], [], []
    for code in sorted(set(gb) | set(ga)):
        rows_b, rows_a = gb.get(code, []), ga.get(code, [])
        levels_b = sorted(str(w.get("level")) for w in rows_b)
        levels_a = sorted(str(w.get("level")) for w in rows_a)
        if not rows_b:
            added.append({
                "code": code, "count": len(rows_a),
                "levels": levels_a,
                "message": _diff_text(
                    str(rows_a[0].get("message") or ""))})
        elif not rows_a:
            resolved.append({
                "code": code, "count": len(rows_b),
                "levels": levels_b,
                "message": _diff_text(
                    str(rows_b[0].get("message") or ""))})
        else:
            persisting.append({
                "code": code,
                "count_before": len(rows_b),
                "count_after": len(rows_a),
                "levels_before": levels_b,
                "levels_after": levels_a,
                "level_changed": levels_b != levels_a})
    return {"added": added, "resolved": resolved,
            "persisting": persisting}


def _diff_side(snap) -> tuple[dict, list]:
    """一侧可比性：current 严查契约，legacy 尽力，余者不可比。"""
    compat = schema_compatibility(snap)
    side = {"schema_version": compat["schema_version"],
            "compatibility": compat["status"],
            "level": snap.get("level") if isinstance(snap, dict)
            else None}
    if compat["status"] == "current":
        return side, validate_snapshot(snap)
    if compat["status"] == "legacy_unversioned":
        return side, []
    return side, [f"{compat['status']}：{compat['note']}"]


def _diff_base(side_b: dict, side_a: dict, errors: list) -> dict:
    notes = ["performance 墙钟耗时键（elapsed/total 等）不进 "
             "diff：单次实测噪声；slow_faces/阈值变化照报",
             "自由文本已脱敏（密钥打码、路径只留末段、敏感键"
             "整值脱敏），容器只报形状"]
    for tag, side in (("before", side_b), ("after", side_a)):
        if side["compatibility"] == "legacy_unversioned":
            notes.append(f"{tag} 是未版本化遗留形状：尽力比核心"
                         "键，缺席面按新增报")
    return {"diff_schema_version": DIFF_SCHEMA_VERSION,
            "before": side_b, "after": side_a,
            "comparable": not errors, "errors": errors,
            "notes": notes}


def _diff_direction(before, after) -> str:
    rank_b = _LEVEL_RANK.get(before.get("level"), 0)
    rank_a = _LEVEL_RANK.get(after.get("level"), 0)
    if rank_a > rank_b:
        return "worsened"
    if rank_a < rank_b:
        return "improved"
    return "same"


def _diff_has_new_error(warnings: dict) -> bool:
    return any("error" in w["levels"]
               for w in warnings["added"]) or any(
        w["level_changed"] and "error" in w["levels_after"]
        and "error" not in w["levels_before"]
        for w in warnings["persisting"])


def _diff_face_entries(face: str, before, after,
                       state: dict) -> list:
    entries: list = []
    if face not in before or face not in after:
        kind = "added" if face in after else "removed"
        present = after.get(face) if face in after \
            else before.get(face)
        _diff_entry(entries, state, face, kind,
                    None if kind == "added"
                    else _diff_value(face, present),
                    _diff_value(face, present)
                    if kind == "added" else None)
        return entries
    _diff_walk(face, face, before[face], after[face],
               entries, state)
    return entries


def _diff_faces(before, after):
    faces: dict[str, dict] = {}
    state = {"omitted": 0}
    entries_total = 0
    for face in _DIFF_FACES:
        omitted_before = state["omitted"]
        if face not in before and face not in after:
            faces[face] = {"label": _DIFF_FACE_LABELS[face],
                           "changed": False, "entries": [],
                           "omitted": 0, "absent_both": True}
            continue
        entries = _diff_face_entries(face, before, after, state)
        entries_total += len(entries)
        faces[face] = {"label": _DIFF_FACE_LABELS[face],
                       "changed": bool(entries)
                       or state["omitted"] > omitted_before,
                       "entries": entries,
                       "omitted": state["omitted"] - omitted_before}
    faces_changed = [f for f in _DIFF_FACES if faces[f]["changed"]]
    return faces, entries_total, state["omitted"], faces_changed


def _diff_verdict(direction: str, new_error: bool,
                  faces_changed: list, warnings: dict) -> str:
    if direction == "worsened" or new_error:
        return "worsened"
    if direction == "improved":
        return "improved"
    if faces_changed or warnings["added"] or warnings["resolved"]:
        return "changed"
    return "unchanged"


def diff_snapshots(before, after) -> dict:
    """对比两份 doctor snapshot，返回脱敏变化摘要（只读纯函数）。

    comparable=False 时 errors 明说原因、faces/warnings 不
    硬比（空面不冒充无变化）。verdict：worsened（level 升档
    或新增/升级 error 警告）/ improved / changed（面有变化
    但 level 与 error 面未变差）/ unchanged / incomparable。
    """
    side_b, errors_b = _diff_side(before)
    side_a, errors_a = _diff_side(after)
    errors = [f"before {e}" for e in errors_b] \
        + [f"after {e}" for e in errors_a]
    base = _diff_base(side_b, side_a, errors)
    if errors:
        return {**base, "level": None, "warnings": None,
                "faces": {}, "summary": {"verdict": "incomparable",
                                         "faces_changed": [],
                                         "entries_total": 0,
                                         "omitted_total": 0}}
    direction = _diff_direction(before, after)
    warnings = _diff_warnings(before.get("warnings") or [],
                               after.get("warnings") or [])
    new_error = _diff_has_new_error(warnings)
    faces, entries_total, omitted_total, faces_changed = \
        _diff_faces(before, after)
    verdict = _diff_verdict(direction, new_error, faces_changed,
                            warnings)
    return {**base,
            "level": {"before": before.get("level"),
                      "after": after.get("level"),
                      "direction": direction},
            "warnings": warnings, "faces": faces,
            "summary": {"verdict": verdict,
                        "faces_changed": faces_changed,
                        "entries_total": entries_total,
                        "omitted_total": omitted_total,
                        "entry_cap": _DIFF_ENTRY_CAP}}


def _diff_fmt(value) -> str:
    if isinstance(value, dict) and set(value) == {"type", "keys"}:
        return f"<dict {value['keys']} 键>"
    if isinstance(value, dict) and set(value) == {"type", "items"}:
        return f"<list {value['items']} 项>"
    return json.dumps(value, ensure_ascii=False)


def render_diff_text(diff: dict) -> str:
    """diff_snapshots 结果的文本形态（已脱敏，可直接贴报告）。"""
    if not diff.get("comparable"):
        lines = ["swarm doctor diff: 不可比"]
        lines += [f"  - {e}" for e in diff.get("errors") or []]
        return "\n".join(lines)
    level = diff["level"]
    lines = [f"swarm doctor diff: {diff['summary']['verdict']}"
             f"（level {level['before']} → {level['after']}，"
             f"{level['direction']}）"]
    warnings = diff["warnings"]
    for tag, rows in (("新增警告", warnings["added"]),
                      ("消失警告", warnings["resolved"])):
        for w in rows:
            lines.append(f"  {tag} [{','.join(w['levels'])}] "
                         f"{w['code']} ×{w['count']}：{w['message']}")
    for w in warnings["persisting"]:
        if w["level_changed"] or w["count_before"] != w["count_after"]:
            lines.append(
                f"  持续警告 {w['code']}：×{w['count_before']}→"
                f"×{w['count_after']}，等级 "
                f"{','.join(w['levels_before'])}→"
                f"{','.join(w['levels_after'])}")
    for face in diff["summary"]["faces_changed"]:
        block = diff["faces"][face]
        lines.append(f"{block['label']}（{face}）:")
        for e in block["entries"]:
            if e["kind"] == "added":
                lines.append(f"  + {e['path']}: "
                             f"{_diff_fmt(e['after'])}")
            elif e["kind"] == "removed":
                lines.append(f"  - {e['path']}: "
                             f"{_diff_fmt(e['before'])}")
            else:
                lines.append(f"  ~ {e['path']}: "
                             f"{_diff_fmt(e['before'])} → "
                             f"{_diff_fmt(e['after'])}")
        if block["omitted"]:
            lines.append(f"  …另有 {block['omitted']} 条变化因"
                         "条目封顶省略")
    if diff["summary"]["verdict"] == "unchanged":
        lines.append("  无变化（墙钟耗时抖动不计）")
    return "\n".join(lines)
