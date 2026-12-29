"""diagnostics_common —— 体检模块共享的常量、只读小工具与检查登记。"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import TERMINAL_PHASES, TopicPhase
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import home

MAX_TOPICS = 80
MAX_UNITS = 600
MAX_EVENT_BYTES = 2 * 1024 * 1024
MAX_EVENT_LINES = 2000
MAX_TRANSCRIPT_LINES = 800
MAX_UNIT_EVENT_BYTES = 512 * 1024
MAX_UNIT_EVENT_LINES = 600
MAX_EVIDENCE = 8
MAX_SAMPLES = 3
MAX_LIST = 50
STALE_TOPIC_WARN_S = 6 * 3600
STALE_TOPIC_ERROR_S = 24 * 3600
STATE_STALE_WARN_S = 900
STATE_STALE_ERROR_S = 3600
DELIVERY_HASH_FILES = 80
DELIVERY_HASH_FILE_BYTES = 8 * 1024 * 1024
DELIVERY_HASH_TOTAL_BYTES = 32 * 1024 * 1024
LEVELS = ("ok", "warn", "error", "unknown")
SEVERITY = {"error": 3, "warn": 2, "unknown": 1, "ok": 0}
#: 主题列表里"还在推进"的阶段（与 `TopicStore.open_topics` 的排除口径一致）。
OPEN_PHASES = {p.value for p in TopicPhase} - set(TERMINAL_PHASES)
AREAS = (
    ("engine", "推进器"),
    ("services", "服务"),
    ("store", "账本"),
    ("dag", "依赖树"),
    ("transcripts", "转录"),
    ("delivery", "交付与回执"),
    ("state", "待处理状态"),
    ("capacity", "资源与准入"),
    ("config", "配置"),
)
AREA_LABEL = dict(AREAS)


# ── 小工具 ──────────────────────────────────────────────────
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _age_s(ts: str, now: float | None = None) -> float | None:
    """'YYYY-mm-dd HH:MM:SS' → 距今秒数；解析不了返回 None（不写 0）。"""
    if not ts:
        return None
    try:
        stamp = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None
    return max(0.0, (time.time() if now is None else now) - stamp)


def _rel(path: Path, home_dir: Path | None = None) -> str:
    """把绝对路径压成 ~/...，证据里短一点，且不泄漏无关的上级目录名。"""
    try:
        p = Path(path)
        # 默认基准与构造侧同一推导（paths.home）：隔离家下构造的路径
        # 才能压成 ~/...；裸 Path.home() 会对不上、漏出临时家全路径。
        h = Path(home_dir) if home_dir else home()
        return "~/" + p.resolve().relative_to(h.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def _text(value, limit: int = 160) -> str:
    return str(value if value is not None else "")[:limit]


def _read_json(path: Path) -> tuple[dict | None, str]:
    """读 JSON 对象。返回 (对象, 错误)；文件不存在时错误为 'missing'。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"invalid JSON: {_text(exc, 120)}"
    if not isinstance(data, dict):
        return None, f"expected json object, got {type(data).__name__}"
    return data, ""


def _scan_jsonl(path: Path, *, ts_keys: tuple[str, ...] = ("ts", "at"),
                schema_keys: tuple[str, ...] = (),
                max_bytes: int = MAX_EVENT_BYTES,
                max_lines: int = MAX_EVENT_LINES) -> dict:
    """扫一个 JSONL 文件的尾部窗口：行数、坏行、结构漂移、时间跨度。

    `partial=True` 表示文件超过窗口、更早的行没有参与统计。**计数只对窗口
    负责**——这一条写在返回值里，前端不会把它读成全量。
    """
    out = {"exists": False, "bytes": 0, "lines": 0, "bad": 0, "schema": 0,
           "last_ts": "", "first_ts": "", "partial": False,
           "samples": [], "error": ""}
    try:
        st = path.stat()
    except OSError:
        return out
    if not path.is_file():
        return out
    out["exists"] = True
    out["bytes"] = st.st_size
    try:
        with path.open("rb") as fh:
            if st.st_size > max_bytes:
                fh.seek(st.st_size - max_bytes)
                raw = fh.read()
                out["partial"] = True
            else:
                raw = fh.read()
    except OSError as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    lines = raw.decode("utf-8", "replace").splitlines()
    if out["partial"] and lines:
        lines = lines[1:]          # 第一行多半被截断，丢掉并计入 partial
    lines = [ln for ln in lines if ln.strip()][-max_lines:]
    stamps: list[str] = []
    for ln in lines:
        out["lines"] += 1
        try:
            row = json.loads(ln)
        except ValueError:
            out["bad"] += 1
            if len(out["samples"]) < MAX_SAMPLES:
                out["samples"].append(_text(ln.strip(), 120))
            continue
        if not isinstance(row, dict):
            out["bad"] += 1
            continue
        if schema_keys and not any(k in row for k in schema_keys):
            out["schema"] += 1
        for key in ts_keys:
            value = row.get(key)
            if value:
                stamps.append(_text(value, 32))
                break
    stamps.sort()
    if stamps:
        out["first_ts"], out["last_ts"] = stamps[0], stamps[-1]
    return out


def _probe_lock(path: Path) -> bool | None:
    """探测一个锁文件此刻是否被持有。None = 判不了。

    锁在进程退出时由内核释放，所以"拿不到锁"几乎等价于"有活着的写者"。
    只用 `r+` 打开（不创建文件），拿不到就立刻放回——观测不该留下锁竞争。
    POSIX 走 flock；Windows 走 LockFileEx 非阻塞共享锁探测（不改写文件内容）。
    文件不存在/打不开/后端异常时返回 None（判不了）。
    """
    if not path.is_file():
        return None
    try:
        fh = path.open("r+")
    except OSError:
        return None
    try:
        try:
            FILELOCK.lock(fh, exclusive=False, blocking=False)
        except OSError:
            return True
        FILELOCK.unlock(fh)
        return False
    except OSError:  # noqa: swallow（锁后端不支持该文件类型=判不了，写 None）
        return None
    finally:
        fh.close()


def _find_cycle(graph: dict[str, list[str]]) -> list[str]:
    """有向图里找一条环（只找一条，够定位了）。返回 [] = 无环。"""
    color: dict[str, int] = {node: 0 for node in graph}
    stack: list[str] = []

    def dfs(node: str) -> list[str]:
        color[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in color:
                continue
            if color[nxt] == 1:
                return stack[stack.index(nxt):] + [nxt]
            if color[nxt] == 0:
                found = dfs(nxt)
                if found:
                    return found
        stack.pop()
        color[node] = 2
        return []

    for node in graph:
        if color[node] == 0:
            found = dfs(node)
            if found:
                return found
    return []


# ── 检查项 ──────────────────────────────────────────────────
def _check(checks: list[dict], cid: str, area: str, title: str, level: str,
           summary: str, *, evidence: list[dict] | None = None,
           paths: list[str] | None = None, topics: list[str] | None = None,
           remedy: str = "", source: str = "") -> None:
    """登记一条检查。level 只允许四态；unknown 不是 ok。"""
    if level not in LEVELS:
        raise ValueError(f"未知检查等级：{level}")
    if level in ("error", "warn") and not remedy:
        # 自查：会红的检查必须告诉人下一步去哪，否则等于只喊"坏了"。
        raise ValueError(f"检查 {cid} 报 {level} 却没写 remedy")
    checks.append({
        "id": cid, "area": area, "area_label": AREA_LABEL.get(area, area),
        "title": title, "level": level, "summary": _text(summary, 300),
        "evidence": (evidence or [])[:MAX_EVIDENCE],
        "paths": (paths or [])[:MAX_EVIDENCE],
        "topics": (topics or [])[:MAX_EVIDENCE],
        "remedy": remedy, "source": source,
    })


def _ev(label: str, value) -> dict:
    return {"k": _text(label, 40), "v": _text(value, 180)}


