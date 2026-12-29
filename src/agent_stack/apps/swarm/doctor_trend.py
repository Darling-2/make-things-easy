"""swarm doctor 历史趋势汇总与趋势告警（自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_diff import _LEVEL_RANK
from agent_stack.apps.swarm.doctor_history import list_history
from agent_stack.apps.swarm.doctor_snapshot import (
    _PERF_FACES, _SNAPSHOT_LEVELS, schema_compatibility,
    validate_snapshot,
)

TREND_SCHEMA_VERSION = 1
TREND_DEFAULT_LIMIT = 100
_TREND_CODE_CAP = 50
# doctor 趋势告警（第五十八批）：连续 worsened 默认 ≥1 步
# （ok→warn 即触发；设 2 则须 ok→warn→error），新 error
# code 持续默认 ≥3 份相邻存档。阈值是口径选择非实测标定，
# 部署方按存档频率调（存档越密，持续份数应越大）。
TREND_ALERT_DEFAULT_WORSENED_STEPS = 1
TREND_ALERT_DEFAULT_ERROR_STREAK = 3


# doctor 历史趋势（第五十七批）：多份存档的只读趋势摘要。
# 坏存档逐份跳过并明说原因——一份坏档不拖垮整份趋势，也不
# 冒充正常样本混进统计。legacy 遗留形状尽力读 level/
# warnings；performance 缺席时慢面为 null 未知，不写 0 冒充
# 「不慢」。耗时是各次运行的墙钟实测，受负载影响，趋势只
# 作定位慢面/状态走向的证据，不作性能结论。
_HISTORY_STAMP = re.compile(
    r"^snapshot-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})"
    r"\.(\d{6})Z(?:-\d{4})?\.json$")


def _history_stamp(name: str) -> str | None:
    m = _HISTORY_STAMP.match(name)
    if not m:
        return None
    y, mo, d, h, mi, sec, micro = m.groups()
    return f"{y}-{mo}-{d}T{h}:{mi}:{sec}.{micro}Z"


def _trend_number(value) -> float | None:
    if isinstance(value, bool) \
            or not isinstance(value, (int, float)):
        return None
    return float(value)


def _trend_median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[mid], 3)
    return round((ordered[mid - 1] + ordered[mid]) / 2, 3)


def _trend_warning_counts(warnings: list):
    """统计警告的 warn/error/畸形行数与按 code 聚合的等级集合。"""
    by_code: dict[str, dict] = {}
    warn_count = error_count = malformed = 0
    for w in warnings:
        if not isinstance(w, dict) \
                or not isinstance(w.get("code"), str) \
                or w.get("level") not in ("warn", "error"):
            malformed += 1
            continue
        if w["level"] == "error":
            error_count += 1
        else:
            warn_count += 1
        row = by_code.setdefault(
            w["code"], {"count": 0, "levels": set()})
        row["count"] += 1
        row["levels"].add(w["level"])
    return warn_count, error_count, malformed, by_code


def _trend_perf_point(perf):
    """抽取性能面：慢面板列表、最慢面、总耗时与阈值；返回 (point, rows)。"""
    if not isinstance(perf, dict):
        return None, []
    face_rows: list[dict] = []
    for row in perf.get("faces") or []:
        if isinstance(row, dict) \
                and isinstance(row.get("name"), str):
            face_rows.append({
                "name": row["name"],
                "elapsed_ms": _trend_number(row.get("elapsed_ms")),
                "slow": row.get("slow") is True})
    slow_faces = perf.get("slow_faces")
    if isinstance(slow_faces, list) and all(
            isinstance(x, str) for x in slow_faces):
        slow_list = list(slow_faces)
    else:
        slow_list = [r["name"] for r in face_rows if r["slow"]]
    slowest = perf.get("slowest_face")
    point = {
        "slow_faces": slow_list,
        "slowest_face": slowest if isinstance(slowest, str) else None,
        "total_ms": _trend_number(perf.get("total_ms")),
        "warn_threshold_ms": _trend_number(
            perf.get("warn_threshold_ms"))}
    return point, face_rows


def _trend_point(index: int, path: Path, snap: dict,
                 compat: dict) -> tuple[dict | None, str | None]:
    """一份存档 → 趋势样本点；读不出核心面返回跳过原因。"""
    level = snap.get("level")
    if level not in _SNAPSHOT_LEVELS:
        return None, f"level 非法（{level!r}）"
    warnings = snap.get("warnings")
    if not isinstance(warnings, list):
        return None, "warnings 缺失或不是 list"
    warn_count, error_count, malformed, by_code = \
        _trend_warning_counts(warnings)
    perf_point, face_rows = _trend_perf_point(snap.get("performance"))
    point = {
        "index": index, "name": path.name,
        "timestamp": _history_stamp(path.name),
        "schema_version": compat["schema_version"],
        "compatibility": compat["status"],
        "level": level,
        "warnings": {
            "total": warn_count + error_count,
            "warn": warn_count, "error": error_count,
            "malformed": malformed,
            "codes": {code: {"count": row["count"],
                             "levels": sorted(row["levels"])}
                      for code, row in sorted(by_code.items())}},
        "performance": perf_point}
    return {"point": point, "face_rows": face_rows}, None


def _trend_level_summary(points: list[dict]) -> dict:
    counts = {level: 0 for level in _SNAPSHOT_LEVELS}
    for p in points:
        counts[p["level"]] += 1
    if not points:
        return {"counts": counts, "first": None, "latest": None,
                "worst": None, "direction": "insufficient_data",
                "latest_step": None, "latest_streak": 0,
                "transitions": []}
    transitions = []
    for prev, cur in zip(points, points[1:]):
        if prev["level"] == cur["level"]:
            continue
        rank_b = _LEVEL_RANK[prev["level"]]
        rank_a = _LEVEL_RANK[cur["level"]]
        transitions.append({
            "from_level": prev["level"], "to_level": cur["level"],
            "direction": "worsened" if rank_a > rank_b
            else "improved",
            "at": cur["name"], "timestamp": cur["timestamp"],
            # 中间跳过的坏存档数：>0 时这步跨了未知样本，
            # 明说不假装相邻两次运行的直接变化。
            "skipped_between": cur["index"] - prev["index"] - 1})
    streak = 1
    for prev, cur in zip(reversed(points[:-1]),
                         reversed(points[1:])):
        if prev["level"] != points[-1]["level"] \
                or cur["index"] - prev["index"] != 1:
            break
        streak += 1
    first, latest = points[0]["level"], points[-1]["level"]
    if len(points) < 2:
        direction = "insufficient_data"
    elif _LEVEL_RANK[latest] > _LEVEL_RANK[first]:
        direction = "worsened"
    elif _LEVEL_RANK[latest] < _LEVEL_RANK[first]:
        direction = "improved"
    else:
        direction = "same_level"
    latest_step = None
    if len(points) >= 2:
        rank_b = _LEVEL_RANK[points[-2]["level"]]
        rank_a = _LEVEL_RANK[latest]
        latest_step = "worsened" if rank_a > rank_b else \
            "improved" if rank_a < rank_b else "same"
    worst = max((p["level"] for p in points),
                key=lambda lv: _LEVEL_RANK[lv])
    return {"counts": counts, "first": first, "latest": latest,
            "worst": worst, "direction": direction,
            "latest_step": latest_step, "latest_streak": streak,
            "transitions": transitions}


def _trend_warning_summary(points: list[dict]) -> dict:
    codes: dict[str, dict] = {}
    for pos, p in enumerate(points):
        for code, row in p["warnings"]["codes"].items():
            agg = codes.setdefault(code, {
                "code": code, "appearances": 0, "occurrences": 0,
                "first_seen": None, "last_seen": None,
                "max_count": 0, "levels": set(),
                "_last_pos": -1})
            agg["appearances"] += 1
            agg["occurrences"] += row["count"]
            agg["max_count"] = max(agg["max_count"], row["count"])
            agg["levels"].update(row["levels"])
            seen = {"name": p["name"],
                    "timestamp": p["timestamp"]}
            if agg["first_seen"] is None:
                agg["first_seen"] = seen
                agg["_first_pos"] = pos
            agg["last_seen"] = seen
            agg["_last_pos"] = pos
    latest_pos = len(points) - 1
    rows = []
    for agg in codes.values():
        latest_count = 0
        if points and agg["_last_pos"] == latest_pos:
            latest_count = points[-1]["warnings"]["codes"][
                agg["code"]]["count"]
        rows.append({
            "code": agg["code"],
            "appearances": agg["appearances"],
            "occurrences": agg["occurrences"],
            "first_seen": agg["first_seen"],
            "last_seen": agg["last_seen"],
            "latest_count": latest_count,
            "max_count": agg["max_count"],
            "levels": sorted(agg["levels"]),
            "status": "active_latest" if latest_count
            else "resolved",
            "new_in_latest": len(points) > 1
            and agg["_first_pos"] == latest_pos,
            "persistent_all": bool(points)
            and agg["appearances"] == len(points)})
    rows.sort(key=lambda r: (r["latest_count"] == 0,
                             -r["appearances"], -r["occurrences"],
                             r["code"]))
    return {
        "codes": rows[:_TREND_CODE_CAP],
        "codes_total": len(rows),
        "codes_omitted": max(0, len(rows) - _TREND_CODE_CAP),
        "active_latest": [r["code"] for r in rows
                          if r["latest_count"]],
        "new_in_latest": [r["code"] for r in rows
                          if r["new_in_latest"]],
        "resolved": [r["code"] for r in rows
                     if not r["latest_count"]],
        "persistent_all": [r["code"] for r in rows
                           if r["persistent_all"]]}


def _new_face_agg(name: str, label: str) -> dict:
    """单个慢面的聚合累加器。"""
    return {"face": name, "label": label, "samples": 0,
            "slow_count": 0, "_elapsed": [],
            "latest_slow": None, "latest_elapsed_ms": None}


def _accumulate_face_row(agg: dict, row: dict, is_last: bool,
                         slow_set: set) -> None:
    """把一条 face 行计入聚合；末样本同时记录最新耗时/慢标记。"""
    agg["samples"] += 1
    is_slow = row["slow"] or row["name"] in slow_set
    if is_slow:
        agg["slow_count"] += 1
    if row["elapsed_ms"] is not None:
        agg["_elapsed"].append(row["elapsed_ms"])
    if is_last:
        agg["latest_slow"] = bool(is_slow)
        agg["latest_elapsed_ms"] = row["elapsed_ms"]


def _accumulate_missing_slow(name: str, faces: dict, labels: dict,
                             is_last: bool) -> None:
    """slow_faces 声明但 face_rows 缺席的面：慢次数照记、不冒充耗时。"""
    agg = faces.setdefault(name, _new_face_agg(
        name, labels.get(name, name)))
    agg["slow_count"] += 1
    if is_last:
        agg["latest_slow"] = True


def _finalize_face_row(agg: dict) -> dict:
    """弹出内部耗时列表，补 slow_rate/中位数/最大值后输出。"""
    elapsed = agg.pop("_elapsed")
    return {**agg,
            "slow_rate": round(
                agg["slow_count"] / agg["samples"], 3)
            if agg["samples"] else None,
            "median_elapsed_ms": _trend_median(elapsed),
            "max_elapsed_ms": round(max(elapsed), 3)
            if elapsed else None}


def _trend_slow_summary(samples: list[dict]) -> dict:
    labels = {name: label for name, label, _r in _PERF_FACES}
    faces: dict[str, dict] = {}
    totals: list[float] = []
    thresholds: set[float] = set()
    perf_samples = 0
    latest_total = None
    for pos, sample in enumerate(samples):
        perf = sample["point"]["performance"]
        if perf is None:
            continue
        perf_samples += 1
        is_last = pos == len(samples) - 1
        if perf["total_ms"] is not None:
            totals.append(perf["total_ms"])
            if is_last:
                latest_total = perf["total_ms"]
        if perf["warn_threshold_ms"] is not None:
            thresholds.add(perf["warn_threshold_ms"])
        slow_set = set(perf["slow_faces"])
        seen = set()
        for row in sample["face_rows"]:
            agg = faces.setdefault(
                row["name"],
                _new_face_agg(row["name"],
                              labels.get(row["name"], row["name"])))
            _accumulate_face_row(agg, row, is_last, slow_set)
            seen.add(row["name"])
        for name in slow_set - seen:
            _accumulate_missing_slow(name, faces, labels, is_last)
    rows = [_finalize_face_row(agg) for agg in faces.values()]
    rows.sort(key=lambda r: (-r["slow_count"],
                             -(r["max_elapsed_ms"] or -1),
                             r["face"]))
    return {"faces": rows, "performance_samples": perf_samples,
            "latest_total_ms": latest_total,
            "median_total_ms": _trend_median(totals),
            "max_total_ms": round(max(totals), 3) if totals
            else None,
            "warn_thresholds_ms": sorted(thresholds)}


def _trend_skipped(path: Path, code: str, reason: str,
                   schema_version=None) -> dict:
    """坏存档跳过条目：稳定 code 供消费方（控制台历史面
    第五十八批）按类渲染，reason 给人看，两者同源不另判。"""
    return {"name": path.name,
            "timestamp": _history_stamp(path.name),
            "code": code, "reason": reason,
            "schema_version": schema_version}


def _trend_alert_threshold_errors(worsened_steps, error_code_streak):
    errors = []
    for name, value in (("worsened_steps", worsened_steps),
                        ("error_code_streak", error_code_streak)):
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 1:
            errors.append(f"{name} 须为 ≥1 的整数（{value!r}）")
    return errors


def _trend_worsened_rule(pts: list[dict], worsened_steps: int) -> dict:
    steps = []
    broken_by_skipped = False
    for prev, cur in zip(reversed(pts[:-1]), reversed(pts[1:])):
        if _LEVEL_RANK[cur["level"]] <= _LEVEL_RANK[prev["level"]]:
            break
        if cur["index"] - prev["index"] != 1:
            # 升档步跨了跳过的坏存档：中间状态未知，不算连续。
            broken_by_skipped = True
            break
        steps.append({"from_level": prev["level"],
                      "to_level": cur["level"],
                      "at": cur.get("name"),
                      "timestamp": cur.get("timestamp")})
    steps.reverse()
    return {
        "rule": "consecutive_worsened",
        "triggered": len(steps) >= worsened_steps,
        "observed_steps": len(steps),
        "threshold": worsened_steps,
        "steps": steps,
        "broken_by_skipped": broken_by_skipped,
        "note": "level 只有 ok/warn/error 三档，连续 worsened "
                "最多 2 步；error 饱和持续不算 worsened"
                + ("；阈值 >2 永不触发" if worsened_steps > 2
                   else "")}


def _trend_error_code_row(code: str, pts: list[dict],
                          latest_codes: dict, error_code_streak: int,
                          omitted_older: int) -> dict:
    streak = 0
    for pos in range(len(pts) - 1, -1, -1):
        row = pts[pos].get("warnings", {}).get(
            "codes", {}).get(code)
        if row is None or "error" not in row.get(
                "levels", []):
            break
        if pos < len(pts) - 1 and \
                pts[pos + 1]["index"] \
                - pts[pos]["index"] != 1:
            break
        streak += 1
    first_error_pos = next(
        pos for pos, p in enumerate(pts)
        if "error" in p.get("warnings", {}).get(
            "codes", {}).get(code, {}).get("levels", []))
    is_new = first_error_pos > 0
    return {
        "code": code,
        "streak": streak,
        "threshold": error_code_streak,
        "is_new_error": is_new,
        "new_unknown_due_truncation":
            not is_new and omitted_older > 0,
        "streak_is_lower_bound":
            streak == len(pts) and omitted_older > 0,
        "previously_seen_as_warn": any(
            "warn" in p.get("warnings", {}).get(
                "codes", {}).get(code, {}).get(
                "levels", [])
            for p in pts[:first_error_pos]),
        "first_error_seen": {
            "name": pts[first_error_pos].get("name"),
            "timestamp": pts[first_error_pos].get(
                "timestamp")},
        "latest_count": latest_codes[code].get("count"),
        "triggered": is_new
        and streak >= error_code_streak}


def _trend_error_code_rows(pts: list[dict], error_code_streak: int,
                           omitted_older: int) -> list[dict]:
    code_rows = []
    if not pts:
        return code_rows
    latest_codes = pts[-1].get("warnings", {}).get(
        "codes", {})
    for code in sorted(latest_codes):
        if "error" not in latest_codes[code].get("levels", []):
            continue
        code_rows.append(_trend_error_code_row(
            code, pts, latest_codes, error_code_streak, omitted_older))
    return code_rows


def _trend_error_rule(code_rows: list[dict],
                      error_code_streak: int) -> dict:
    return {
        "rule": "new_error_code_persistent",
        "triggered": any(r["triggered"] for r in code_rows),
        "threshold": error_code_streak,
        "codes": code_rows[:_TREND_CODE_CAP],
        "codes_total": len(code_rows),
        "codes_omitted": max(0, len(code_rows)
                             - _TREND_CODE_CAP),
        "note": "窗口首份已是 error 的 code 不算新；持续份数"
                "只数相邻存档，中间跳过坏档或 code 缺席即断"}


def trend_alerts(points: list[dict], *,
                 worsened_steps: int =
                 TREND_ALERT_DEFAULT_WORSENED_STEPS,
                 error_code_streak: int =
                 TREND_ALERT_DEFAULT_ERROR_STREAK,
                 omitted_older: int = 0) -> dict:
    """趋势告警判定（第五十八批，纯函数只读 points）。

    两条规则（任一触发即 triggered）：
    - consecutive_worsened：从最新一份往回，相邻存档（index
      连续、中间无跳过坏档）level 逐份升档的步数 ≥ 阈值。
      level 三档封顶，步数最多 2；error→error 是饱和持续
      不是 worsened，步数归零（持续面由另一条规则与最新
      level=error 退出码口径覆盖）。
    - new_error_code_persistent：某 warning code 在窗口内
      首次以 error 出现（此前缺席或只有 warn），且从某份起
      到最新一份连续相邻存档都以 error 在场，持续份数 ≥
      阈值。窗口首份已是 error 的 code 不算新；omitted_older
      >0 时其新旧未知、持续份数只是下限，明说不冒充。
    阈值非法进 errors 且不触发——调用方（CLI 闸门）须把
    errors 当不可判处理，不静默放行。
    """
    errors = _trend_alert_threshold_errors(
        worsened_steps, error_code_streak)
    base = {"triggered": False,
            "thresholds": {"worsened_steps": worsened_steps,
                           "error_code_streak": error_code_streak},
            "errors": errors, "reasons": [], "rules": []}
    if errors:
        return base
    pts = [p for p in points if isinstance(p, dict)
           and p.get("level") in _LEVEL_RANK
           and isinstance(p.get("index"), int)]
    if len(pts) != len(points):
        base["errors"].append(
            "points 含形状非法的样本点，告警不可判")
        return base

    # 规则一：连续 worsened 步数（最新往回，相邻 index）。
    worsened_rule = _trend_worsened_rule(pts, worsened_steps)
    base["rules"].append(worsened_rule)
    if worsened_rule["triggered"]:
        steps = worsened_rule["steps"]
        base["reasons"].append(
            f"连续 worsened {len(steps)} 步 ≥ 阈值 "
            f"{worsened_steps}（"
            + " → ".join([steps[0]["from_level"]]
                         + [st["to_level"] for st in steps])
            + "）")

    # 规则二：新 error code 持续份数（只看最新仍 error 在场）。
    code_rows = _trend_error_code_rows(
        pts, error_code_streak, omitted_older)
    code_rows.sort(key=lambda r: (not r["triggered"],
                                  -r["streak"], r["code"]))
    error_rule = _trend_error_rule(code_rows, error_code_streak)
    base["rules"].append(error_rule)
    for row in code_rows:
        if row["triggered"]:
            base["reasons"].append(
                f"新 error code {row['code']} 持续 "
                f"{row['streak']} 份 ≥ 阈值 {error_code_streak}"
                f"（首次 error @ "
                f"{row['first_error_seen']['timestamp']}）")
    base["triggered"] = bool(base["reasons"])
    return base


def _trend_archive_sample(path: Path, index: int):
    """读一份历史存档并契约校验。

    成功返回 (sample, None)；失败返回 (None, (code, reason, schema_version))，
    code 取 unreadable/bad_json/newer_schema/invalid_schema/
    contract_invalid/bad_shape。
    """
    try:
        snap = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return None, ("unreadable", f"读不到：{exc.strerror or exc}", None)
    except ValueError as exc:
        return None, ("bad_json", f"不是合法 JSON：{exc}", None)
    compat = schema_compatibility(snap)
    if compat["status"] == "current":
        errors = validate_snapshot(snap)
        if errors:
            return None, ("contract_invalid",
                          "契约校验失败：" + "；".join(errors),
                          compat["schema_version"])
    elif compat["status"] != "legacy_unversioned":
        code = ("newer_schema" if compat["status"] == "newer"
                else "invalid_schema")
        return None, (code, f"{compat['status']}：{compat['note']}",
                      compat["schema_version"])
    sample, reason = _trend_point(index, path, snap, compat)
    if sample is None:
        return None, ("bad_shape", reason, compat["schema_version"])
    return sample, None


def history_trend(history_dir: Path | str,
                  limit: int = TREND_DEFAULT_LIMIT, *,
                  alert_worsened_steps: int =
                  TREND_ALERT_DEFAULT_WORSENED_STEPS,
                  alert_error_streak: int =
                  TREND_ALERT_DEFAULT_ERROR_STREAK) -> dict:
    """多份历史存档的趋势摘要（只读，不生成新 snapshot）。

    最近 limit 份严格命名存档逐份读：current 严查契约、
    legacy 尽力读核心面，坏 JSON/newer/invalid/契约不过
    逐份进 skipped 明说原因（带稳定 code：unreadable/
    bad_json/newer_schema/invalid_schema/contract_invalid/
    bad_shape，第五十八批控制台历史面同口径消费）。目录
    不存在 = 无存档（included 0 明说，不建目录）；目录读
    不出进 errors，不冒充空历史。
    """
    base = {"trend_schema_version": TREND_SCHEMA_VERSION,
            "dir": str(history_dir), "limit": limit,
            "archives_total": 0, "considered": 0,
            "omitted_older": 0, "included": 0, "legacy_count": 0,
            "skipped": [], "errors": [], "points": [],
            "range": None, "level": _trend_level_summary([]),
            "warnings": _trend_warning_summary([]),
            "slow_faces": _trend_slow_summary([]),
            "alerts": trend_alerts(
                [], worsened_steps=alert_worsened_steps,
                error_code_streak=alert_error_streak),
            "notes": ["耗时为各次运行墙钟实测，受机器负载影响，"
                      "只作定位慢面证据，不作性能结论",
                      "坏存档逐份跳过并明说，不进统计也不冒充"
                      "正常样本"]}
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or limit < 1:
        base["errors"].append(
            f"limit 须为 ≥1 的整数（{limit!r}）")
        return base
    if base["alerts"]["errors"]:
        base["errors"].extend(base["alerts"]["errors"])
        return base
    try:
        entries = list_history(history_dir)
    except OSError as exc:
        base["errors"].append(
            f"列历史存档失败（{history_dir}）："
            f"{exc.strerror or exc}")
        return base
    base["archives_total"] = len(entries)
    considered = entries[-limit:]
    base["considered"] = len(considered)
    base["omitted_older"] = len(entries) - len(considered)
    if base["omitted_older"]:
        base["notes"].append(
            f"只读最近 {limit} 份，更早 {base['omitted_older']} "
            "份未纳入趋势")
    samples: list[dict] = []
    offset = base["omitted_older"]
    for pos, path in enumerate(considered):
        sample, skip = _trend_archive_sample(path, offset + pos)
        if skip is not None:
            code, reason, version = skip
            base["skipped"].append(
                _trend_skipped(path, code, reason, version))
            continue
        samples.append(sample)
    points = [s["point"] for s in samples]
    base["points"] = points
    base["included"] = len(points)
    base["legacy_count"] = sum(
        1 for p in points
        if p["compatibility"] == "legacy_unversioned")
    if base["legacy_count"]:
        base["notes"].append(
            f"{base['legacy_count']} 份 legacy 遗留形状尽力读"
            " level/warnings，performance 缺席时慢面未知")
    if points:
        base["range"] = {
            "first": {"name": points[0]["name"],
                      "timestamp": points[0]["timestamp"]},
            "latest": {"name": points[-1]["name"],
                       "timestamp": points[-1]["timestamp"]}}
    base["level"] = _trend_level_summary(points)
    base["warnings"] = _trend_warning_summary(points)
    base["slow_faces"] = _trend_slow_summary(samples)
    base["alerts"] = trend_alerts(
        points, worsened_steps=alert_worsened_steps,
        error_code_streak=alert_error_streak,
        omitted_older=base["omitted_older"])
    return base












def render_trend_text(trend: dict) -> str:
    """history_trend 结果的文本形态（坏存档跳过明说）。"""
    lines = [_render_trend_header(trend)]
    for err in trend["errors"]:
        lines.append(f"  错误：{err}")
    if not trend["points"]:
        lines.append("  无可用存档，趋势不可判（先用 "
                     "--archive-dir/--diff-latest 存档）")
    else:
        lines.extend(_render_trend_level_lines(trend))
        lines.extend(_render_trend_warnings_lines(trend))
        lines.extend(_render_trend_slow_lines(trend))
    lines.extend(_render_trend_alert_lines(trend.get("alerts")))
    for skipped in trend["skipped"]:
        lines.append(f"  跳过坏存档 {skipped['name']}："
                     f"{skipped['reason']}")
    for note in trend["notes"]:
        lines.append(f"  注：{note}")
    return "\n".join(lines)
