"""swarm doctor snapshot 历史存档与 --diff-latest 辅助（自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_diff import diff_snapshots
from agent_stack.apps.swarm.doctor_snapshot import validate_snapshot

HISTORY_DIR_ENV = "AGENT_STACK_DOCTOR_HISTORY_DIR"
HISTORY_KEEP_ENV = "AGENT_STACK_DOCTOR_HISTORY_KEEP"
HISTORY_KEEP_DEFAULT = 20


_HISTORY_NAME = re.compile(
    r"^snapshot-\d{8}T\d{6}\.\d{6}Z(-\d{4})?\.json$")



# snapshot 历史存档（第五十六批）：显式 opt-in 写盘。存档内容
# 就是 snapshot 原文（可直接喂 --diff），文件名带 UTC 时间戳
# 定序（不靠 mtime，拷贝/恢复不乱序）。原子落盘：先写同目录
# 临时文件 fsync，再 os.link 到唯一终名（已存在则换序号，
# 永不覆盖旧存档），最后删临时名。轮转只删严格命名存档，
# 外来文件永不碰。并发两进程同存：唯一命名不互覆，轮转
# 删已不存在文件忽略；不另加锁，与账本轮转纪律一致。


def list_history(history_dir: Path | str) -> list[Path]:
    """存档目录里严格命名的存档，旧→新（文件名时间序）。

    目录不存在返回空（还没存过档）；目录是文件/读不出抛
    OSError 由调用方明说，不冒充空历史。
    """
    root = Path(history_dir)
    if not root.exists():
        return []
    return sorted(
        (p for p in root.iterdir()
         if p.is_file() and _HISTORY_NAME.match(p.name)),
        key=lambda p: p.name)


def _keep_value(value, source: str,
                floor_note: str) -> tuple[int | None, str | None]:
    try:
        keep = int(str(value).strip())
    except (TypeError, ValueError):
        return None, f"{source} 不是整数（{value!r}）"
    if keep < 1:
        return None, f"{source} 须 ≥1（{keep}）；{floor_note}"
    return keep, None


def _history_keep(value, source: str) -> tuple[int | None, str | None]:
    return _keep_value(
        value, source, "至少保留最新一份给 --diff-latest 作上一份")


def archive_snapshot(snap, history_dir: Path | str,
                     keep: int = HISTORY_KEEP_DEFAULT,
                     now: datetime | None = None) -> dict:
    """把 snapshot 存进历史目录并轮转保留最近 keep 份。

    返回报告 dict（archived/name/pruned/kept/errors）；契约
    校验不过不存档（坏 snapshot 不进历史当基线）。写盘失败
    errors 明说、archived=False；轮转删失败不回滚已存档，
    errors 明说哪份没删掉。
    """
    result = {"archived": False, "name": None, "pruned": [],
              "kept": None, "keep": keep, "errors": []}
    keep_ok, err = _history_keep(keep, "keep")
    if err is not None:
        result["errors"].append(err)
        return result
    errors = validate_snapshot(snap)
    if errors:
        result["errors"].append(
            "snapshot 契约校验失败，不存档：" + "；".join(errors))
        return result
    root = Path(history_dir)
    stamp = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise NotADirectoryError(f"{root} 不是目录")
        payload = json.dumps(snap, ensure_ascii=False, indent=2)
        tmp = root / f".snapshot-{stamp}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            name = None
            for seq in range(10000):
                candidate = (f"snapshot-{stamp}.json" if seq == 0
                             else f"snapshot-{stamp}-{seq:04d}.json")
                try:
                    os.link(tmp, root / candidate)
                except FileExistsError:  # noqa: swallow（同名存档已在，换序号重试，永不覆盖）
                    continue
                name = candidate
                break
            if name is None:
                raise OSError("同时间戳存档序号耗尽，未存档")
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:  # noqa: swallow（临时名已被清理，存档本体已落盘）
                pass
    except OSError as exc:
        result["errors"].append(
            f"存档失败（{root}）：{exc.strerror or exc}")
        return result
    result["archived"] = True
    result["name"] = name
    try:
        entries = list_history(root)
    except OSError as exc:
        result["errors"].append(
            f"已存档 {name}，但列历史失败未轮转："
            f"{exc.strerror or exc}")
        return result
    excess = entries[:-keep] if len(entries) > keep else []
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
    return result


def diff_latest(snap, history_dir: Path | str,
                keep: int = HISTORY_KEEP_DEFAULT,
                now: datetime | None = None) -> dict:
    """新 snapshot 与存档中最新一份比，对比成立才存档新一份。

    返回 {"diff": diff|None, "history": {...}}：无上一份时
    diff=None、history.first=True 并存档作基线；上一份坏
    JSON/不可比时不存档（不把坏证据埋掉），history.errors
    明说、archived=False。变差照常存档（真实状态要留痕）。
    """
    history = {"dir": str(history_dir), "previous": None,
               "first": False, "archived": False, "name": None,
               "pruned": [], "kept": None, "keep": keep,
               "errors": []}
    keep_ok, err = _history_keep(keep, "keep")
    if err is not None:
        history["errors"].append(err)
        return {"diff": None, "history": history}
    try:
        entries = list_history(history_dir)
    except OSError as exc:
        history["errors"].append(
            f"列历史存档失败（{history_dir}）："
            f"{exc.strerror or exc}")
        return {"diff": None, "history": history}
    if not entries:
        history["first"] = True
        archived = archive_snapshot(snap, history_dir, keep, now)
        history.update({k: archived[k] for k in
                        ("archived", "name", "pruned", "kept")})
        history["errors"].extend(archived["errors"])
        return {"diff": None, "history": history}
    previous = entries[-1]
    history["previous"] = previous.name
    before, load_err = _load_snapshot_file(str(previous))
    if load_err is not None:
        history["errors"].append(
            f"上一份存档 {previous.name} 读不出，未存档新一份"
            f"（先人工处置坏存档）：{load_err}")
        return {"diff": None, "history": history}
    diff = diff_snapshots(before, snap)
    if not diff["comparable"]:
        history["errors"].append(
            f"上一份存档 {previous.name} 与新 snapshot 不可比"
            "（见 diff notes），未存档新一份，先人工处置")
        return {"diff": diff, "history": history}
    archived = archive_snapshot(snap, history_dir, keep, now)
    history.update({k: archived[k] for k in
                    ("archived", "name", "pruned", "kept")})
    history["errors"].extend(archived["errors"])
    return {"diff": diff, "history": history}




def _load_snapshot_file(path: str) -> tuple[object, str | None]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"读不到 {path}：{exc.strerror or exc}"
    try:
        return json.loads(text), None
    except ValueError as exc:
        return None, f"{path} 不是合法 JSON：{exc}"
