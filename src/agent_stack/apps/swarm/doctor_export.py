"""swarm doctor 趋势导出（CSV/JSONL、原子落盘与周期轮转，自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_diff import _diff_text
from agent_stack.apps.swarm.doctor_history import _keep_value

TREND_EXPORT_SCHEMA_VERSION = 1
TREND_EXPORT_FORMATS = ("csv", "jsonl")
# doctor 趋势导出周期轮转（第六十二批）：目录显式 opt-in
# （flag 或 env）才创建/写盘；保留份数默认 20 同历史存档，
# 须 ≥1（至少留最新一份导出）。轮转按格式分开计：csv 与
# jsonl 各留 keep 份，互不挤占。
EXPORT_DIR_ENV = "AGENT_STACK_DOCTOR_EXPORT_DIR"
EXPORT_KEEP_ENV = "AGENT_STACK_DOCTOR_EXPORT_KEEP"
EXPORT_KEEP_DEFAULT = 20
_TREND_EXPORT_NAME = re.compile(
    r"^trend-export-\d{8}T\d{6}\.\d{6}Z-\d{4}\.(csv|jsonl)$")
_TREND_EXPORT_LIST_CAP = 50
_TREND_EXPORT_COLUMNS = (
    "export_schema_version", "kind", "index", "name",
    "timestamp", "schema_version", "compatibility", "level",
    "warnings_total", "warnings_warn", "warnings_error",
    "warnings_malformed", "warning_codes", "error_codes",
    "slow_faces", "slowest_face", "total_ms",
    "warn_threshold_ms", "skipped_code", "skipped_reason",
    "archives_total", "included", "skipped_count",
    "omitted_older", "legacy_count", "direction",
    "latest_level", "alerts_triggered", "alert_reasons",
    "errors")


def _export_text(value) -> str | None:
    """导出自由文本脱敏：同 diff 口径（密钥打码/路径末段/截断）。"""
    if value is None:
        return None
    return _diff_text(str(value))


def _export_join(values) -> str | None:
    """清单压成 ; 分隔一格：逐项脱敏、封顶省略明说。

    None（未知）与空清单（真无）分开：前者写 null，后者写
    空串，CSV 里同为空格、JSONL 里可分辨。
    """
    if values is None:
        return None
    items = [_diff_text(str(v)) for v in values]
    if len(items) > _TREND_EXPORT_LIST_CAP:
        omitted = len(items) - _TREND_EXPORT_LIST_CAP
        items = items[:_TREND_EXPORT_LIST_CAP] \
            + [f"…(+{omitted} omitted)"]
    return ";".join(items)




def _export_row(kind: str, **fields) -> dict:
    row = {col: None for col in _TREND_EXPORT_COLUMNS}
    row["export_schema_version"] = TREND_EXPORT_SCHEMA_VERSION
    row["kind"] = kind
    row.update(fields)
    return row


def _trend_export_alert_fields(alerts):
    if alerts is None or alerts.get("errors"):
        # 无 alerts 面（旧形状）或告警不可判：触发写未知，
        # 不写 False 冒充未触发。
        return None, None
    return (alerts.get("triggered") is True,
            _export_join(alerts.get("reasons") or []))


def _trend_export_summary_row(trend: dict, skipped: list,
                              level: dict, alerts) -> dict:
    triggered, reasons = _trend_export_alert_fields(alerts)
    errors = trend.get("errors")
    return _export_row(
        "summary",
        archives_total=_export_number(trend.get("archives_total")),
        included=_export_number(trend.get("included")),
        skipped_count=len(skipped),
        omitted_older=_export_number(trend.get("omitted_older")),
        legacy_count=_export_number(trend.get("legacy_count")),
        direction=_export_text(level.get("direction")),
        latest_level=_export_text(level.get("latest")),
        alerts_triggered=triggered,
        alert_reasons=reasons,
        errors=_export_join(errors)
        if isinstance(errors, list) else None)


def _trend_export_point_row(p: dict) -> dict:
    warnings = p.get("warnings") \
        if isinstance(p.get("warnings"), dict) else {}
    codes = warnings.get("codes") \
        if isinstance(warnings.get("codes"), dict) else None
    perf = p.get("performance") \
        if isinstance(p.get("performance"), dict) else None
    return _export_row(
        "point",
        index=_export_number(p.get("index")),
        name=_export_text(p.get("name")),
        timestamp=_export_text(p.get("timestamp")),
        schema_version=_export_number(p.get("schema_version")),
        compatibility=_export_text(p.get("compatibility")),
        level=_export_text(p.get("level")),
        warnings_total=_export_number(warnings.get("total")),
        warnings_warn=_export_number(warnings.get("warn")),
        warnings_error=_export_number(warnings.get("error")),
        warnings_malformed=_export_number(
            warnings.get("malformed")),
        warning_codes=_export_join(sorted(codes))
        if codes is not None else None,
        error_codes=_export_join(sorted(
            code for code, row in codes.items()
            if isinstance(row, dict)
            and "error" in (row.get("levels") or [])))
        if codes is not None else None,
        slow_faces=_export_join(perf.get("slow_faces"))
        if perf is not None
        and isinstance(perf.get("slow_faces"), list) else None,
        slowest_face=_export_text(perf.get("slowest_face"))
        if perf is not None else None,
        total_ms=_export_number(perf.get("total_ms"))
        if perf is not None else None,
        warn_threshold_ms=_export_number(
            perf.get("warn_threshold_ms"))
        if perf is not None else None)


def _trend_export_skipped_row(x: dict) -> dict:
    return _export_row(
        "skipped",
        name=_export_text(x.get("name")),
        timestamp=_export_text(x.get("timestamp")),
        schema_version=_export_number(x.get("schema_version")),
        skipped_code=_export_text(x.get("code")),
        skipped_reason=_export_text(x.get("reason")))


def trend_export_rows(trend: dict) -> list[dict]:
    """趋势 → 同列摘要行（第五十九批，纯函数只读 trend）。

    首行 summary，其后 point/skipped 按存档名定序合并——坏
    存档也占一行（skipped_code/reason 明说），时间轴不假装
    连续。存档目录路径（trend["dir"]）不进导出；未知写
    None 不写 0（performance 缺席的慢面、旧形状无 alerts 的
    告警触发、skipped 的 index/level 计数）。旧形状 trend
    缺面尽力导出，不冒充当前契约（缺的计数写 null）。
    """
    if not isinstance(trend, dict):
        raise ValueError(
            f"trend 须为 dict（{type(trend).__name__}）")
    points = [p for p in trend.get("points") or []
              if isinstance(p, dict)]
    skipped = [x for x in trend.get("skipped") or []
               if isinstance(x, dict)]
    level = trend.get("level") \
        if isinstance(trend.get("level"), dict) else {}
    alerts = trend.get("alerts") \
        if isinstance(trend.get("alerts"), dict) else None
    rows = [_trend_export_summary_row(trend, skipped, level, alerts)]
    merged = [_trend_export_point_row(p) for p in points]
    merged.extend(_trend_export_skipped_row(x) for x in skipped)
    merged.sort(key=lambda r: (r["name"] or "",
                               0 if r["kind"] == "point" else 1))
    return rows + merged




def render_trend_export(trend: dict, fmt: str = "csv") -> str:
    """趋势导出文本（第五十九批）：csv 带表头 / jsonl 逐行。

    两形态同行同列（trend_export_rows 单一事实源）；fmt
    非法抛 ValueError 不静默猜。CSV null 写空、bool 写
    true/false、公式起头单元格加单引号前缀；JSONL 保留
    null/bool 原值、每行一个 JSON 对象。
    """
    if fmt not in TREND_EXPORT_FORMATS:
        raise ValueError(
            f"导出格式须为 {'/'.join(TREND_EXPORT_FORMATS)}"
            f"（{fmt!r}）")
    rows = trend_export_rows(trend)
    if fmt == "jsonl":
        return "".join(
            json.dumps(row, ensure_ascii=False) + "\n"
            for row in rows)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_TREND_EXPORT_COLUMNS)
    for row in rows:
        writer.writerow([_export_csv_cell(row[col])
                         for col in _TREND_EXPORT_COLUMNS])
    return buf.getvalue()


def _export_preflight(trend: dict, fmt: str, path, result: dict):
    """渲染并校验路径/已存在/父目录；失败已写 result.errors，返回 None。

    成功返回 (target, text)，并回填 name/rows。
    """
    try:
        text = render_trend_export(trend, fmt)
    except ValueError as exc:
        result["errors"].append(str(exc))
        return None
    if not str(path).strip():
        result["errors"].append("导出文件路径不能为空")
        return None
    target = Path(path)
    result["name"] = target.name
    result["rows"] = len(trend_export_rows(trend))
    if os.path.lexists(target):
        result["errors"].append(
            f"导出文件已存在，不覆盖：{target.name}")
        return None
    parent = target.parent
    if not parent.is_dir():
        result["errors"].append(
            f"导出文件父目录不存在，不创建：{parent.name or parent}")
        return None
    return target, text


def _open_export_tmp(parent: Path, target: Path):
    """在父目录创建 0600 独占临时文件，撞名换序号；耗尽抛 OSError。"""
    fd = None
    tmp = None
    for seq in range(100):
        candidate = parent / (
            f".{target.name}.{os.getpid()}.{seq}.tmp")
        try:
            fd = os.open(candidate,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600)
        except FileExistsError:  # noqa: swallow（临时名撞车，换序号重试）
            continue
        tmp = candidate
        break
    if fd is None:
        raise OSError("导出临时文件序号耗尽，未落盘")
    return fd, tmp


def _fsync_export_dir(parent: Path) -> None:
    """POSIX 下 fsync 父目录，保证终名目录项耐久；Windows 跳过。"""
    if os.name != "posix":
        return
    dir_fd = os.open(parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _unlink_export_tmp(tmp, result: dict) -> None:
    """清理临时文件；已被清理视为正常，其他清理错误入账。"""
    if tmp is None:
        return
    try:
        tmp.unlink()
    except FileNotFoundError:  # noqa: swallow（临时名已被清理，终名已落盘或已放弃）
        pass
    except OSError as exc:
        result["errors"].append(
            f"导出临时文件清理失败（{tmp.name}）："
            f"{exc.strerror or exc}")


def write_trend_export_file(trend: dict, fmt: str,
                            path: Path | str) -> dict:
    """趋势导出原子落文件（第六十一批），返回报告 dict。

    同目录临时文件 0600 写满、flush+fsync 后 os.link 到
    终名：终名已存在（普通文件/目录/符号链接含断链）时
    link 原子失败，绝不覆盖、不跟随链接，并发同写也只有
    一份能落。父目录不存在不创建（路径写错不静默落别
    处）；fmt 非法/trend 非 dict 在动文件系统前就失败。
    报告只带文件名不带完整路径（同导出脱敏纪律）；目录
    fsync 失败时 written=True 但 errors 明说耐久性未确认，
    不冒充已耐久。临时文件任何结局都清理。
    """
    result = {"written": False, "name": None, "format": fmt,
              "bytes": None, "rows": None, "errors": []}
    checked = _export_preflight(trend, fmt, path, result)
    if checked is None:
        return result
    target, text = checked
    parent = target.parent
    payload = text.encode("utf-8")
    tmp = None
    try:
        fd, tmp = _open_export_tmp(parent, target)
        with os.fdopen(fd, "wb") as fh:
            # umask 可能再削权限位，显式钉回 0600。Windows 无
            # fchmod 也无 POSIX 权限位（ACL 口径），跳过不崩。
            if os.name == "posix":
                os.fchmod(fh.fileno(), 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            result["errors"].append(
                f"导出文件已存在，不覆盖：{target.name}")
            return result
        result["written"] = True
        result["bytes"] = len(payload)
        # 终名目录项耐久：文件 fsync 只保内容，link 的
        # 目录项要靠父目录 fsync（Windows 无此口径）。
        _fsync_export_dir(parent)
    except OSError as exc:
        if result["written"]:
            result["errors"].append(
                "导出已落盘但目录 fsync 失败，耐久性未确认："
                f"{exc.strerror or exc}")
        else:
            result["errors"].append(
                f"导出落文件失败（{target.name}）："
                f"{exc.strerror or exc}")
    finally:
        _unlink_export_tmp(tmp, result)
    return result


def list_trend_exports(export_dir: Path | str,
                       fmt: str | None = None) -> list[Path]:
    """导出目录里严格命名的趋势导出，旧→新（文件名时间序）。

    fmt 给定时只列该格式（轮转按格式分开保留）；目录不存在
    返回空（还没导出过）；符号链接不算导出（轮转永不删
    链接，链接占名时落盘换序号）；目录是文件/读不出抛
    OSError 由调用方明说，不冒充空目录。
    """
    if fmt is not None and fmt not in TREND_EXPORT_FORMATS:
        raise ValueError(
            f"导出格式须为 {'/'.join(TREND_EXPORT_FORMATS)}"
            f"（{fmt!r}）")
    root = Path(export_dir)
    if not root.exists():
        return []
    return sorted(
        (p for p in root.iterdir()
         if p.is_file() and not p.is_symlink()
         and _TREND_EXPORT_NAME.match(p.name)
         and (fmt is None or p.name.endswith(f".{fmt}"))),
        key=lambda p: p.name)


def _rotate_validate_inputs(result: dict, trend: dict, fmt: str,
                            export_dir, keep) -> int | None:
    keep_ok, err = _keep_value(
        keep, "keep", "至少保留最新一份导出")
    if err is not None:
        result["errors"].append(err)
        return None
    try:
        render_trend_export(trend, fmt)
    except ValueError as exc:
        result["errors"].append(str(exc))
        return None
    if not str(export_dir).strip():
        result["errors"].append("导出目录不能为空")
        return None
    return keep_ok


def _rotate_prepare_dir(result: dict, root: Path) -> bool:
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise NotADirectoryError(f"{root.name} 不是目录")
    except OSError as exc:
        result["errors"].append(
            f"导出目录不可用（{root.name or root}）："
            f"{exc.strerror or exc}")
        return False
    return True


def _rotate_write_candidate(trend: dict, fmt: str, root: Path,
                            stamp: str):
    outcome = None
    for seq in range(10000):
        candidate = f"trend-export-{stamp}-{seq:04d}.{fmt}"
        if os.path.lexists(root / candidate):
            continue
        outcome = write_trend_export_file(
            trend, fmt, root / candidate)
        if outcome["written"]:
            break
        if any("已存在，不覆盖" in e
               for e in outcome["errors"]):
            continue  # noqa: swallow（并发同名刚落，换序号重试）
        break
    return outcome


def _rotate_write_failure(result: dict, outcome) -> None:
    if outcome is not None and outcome["errors"] and not any(
            "已存在，不覆盖" in e
            for e in outcome["errors"]):
        result["errors"].extend(outcome["errors"])
    else:
        result["errors"].append(
            "同时间戳导出序号耗尽，未落盘")


def _rotate_prune(result: dict, root: Path, fmt: str,
                  keep_ok: int) -> None:
    try:
        entries = list_trend_exports(root, fmt)
    except OSError as exc:
        result["errors"].append(
            f"已落导出 {result['name']}，但列导出目录失败"
            f"未轮转：{exc.strerror or exc}")
        return
    excess = entries[:-keep_ok] if len(entries) > keep_ok else []
    for old in excess:
        try:
            old.unlink()
            result["pruned"].append(old.name)
        except FileNotFoundError:  # noqa: swallow（并发轮转已删，保留目的已达）
            pass
        except OSError as exc:
            result["errors"].append(
                f"轮转删 {old.name} 失败：{exc.strerror or exc}")
    result["kept"] = len(entries) - len(result["pruned"])


def rotate_trend_export(trend: dict, fmt: str,
                        export_dir: Path | str,
                        keep: int = EXPORT_KEEP_DEFAULT,
                        now: datetime | None = None) -> dict:
    """趋势导出周期轮转落目录（第六十二批），返回报告 dict。

    目录显式 opt-in（调用本函数即 opt-in）才创建；文件名
    trend-export-<UTC时间戳>-<序号>.<fmt> 恒带序号——无
    序号名与序号名混排时 '-' < '.' 会让序号份排到无序号
    份前面，文件名序就不是时间序。落盘复用
    write_trend_export_file 原子写（0600/fsync/不覆盖/
    不跟随链接），同名（含外来文件/链接占名）换序号。
    写成功后轮转：同格式严格命名导出只留最近 keep 份，
    外来文件、另一格式、符号链接永不删；轮转删失败不
    回滚已落导出，errors 明说。fmt 非法/trend 非 dict/
    keep 非法在动文件系统前失败，不建目录。报告只带文件
    名不带完整路径（同导出脱敏纪律）。
    """
    result = {"written": False, "name": None, "format": fmt,
              "bytes": None, "rows": None, "pruned": [],
              "kept": None, "keep": keep, "errors": []}
    keep_ok = _rotate_validate_inputs(
        result, trend, fmt, export_dir, keep)
    if keep_ok is None:
        return result
    root = Path(export_dir)
    stamp = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    if not _rotate_prepare_dir(result, root):
        return result
    outcome = _rotate_write_candidate(trend, fmt, root, stamp)
    if outcome is None or not outcome["written"]:
        _rotate_write_failure(result, outcome)
        return result
    result.update({"written": True, "name": outcome["name"],
                   "bytes": outcome["bytes"],
                   "rows": outcome["rows"]})
    result["errors"].extend(outcome["errors"])
    _rotate_prune(result, root, fmt, keep_ok)
    return result
