"""diagnostics —— 全系统体检：把"哪里坏了、凭什么说、下一步查哪"落成数据。

为什么单独一个模块
------------------
控制台已经有"总览""运行逻辑"：它们回答**正在发生什么**。这个模块回答
另一个问题——**账本、转录、依赖树、交付包是不是还自洽**。两者的失败模式
不同：前者读不到就少一格，后者读不到会被误读成"一切正常"。所以这里的
每条结论都必须带三样东西：

    level      ok / warn / error / unknown（unknown = 判不了，不是好）
    evidence   具体到文件、主题、Unit、行号或计数
    remedy     人下一步该看哪里（路径或命令），而不是"请检查系统"

三条纪律（沿用 `apps/console` 的输出纪律）
------------------------------------------
1. **读不到写 unknown，不写 0、不写 ok。** 0 会被读成"零个坏文件"。
2. **只读。** 不建目录、不改账本、不启动/停止进程。锁探测也只用只读句柄。
3. **结论强度不超过证据。** 例如"长时间无账本更新"只报"可能停住"，不报
   "已卡死"——后者需要引擎状态，而这里只看得见账本。

覆盖面（八组）
--------------
engine     推进器判定、租约、状态心跳、部署新鲜度（跑的是不是新代码）
services   systemd 单元（无总线时 unknown，不猜）
store      meta/events/workstreams/sessions 可解析性、孤儿目录、残留 .tmp
dag        依赖环、隐式父等子死锁、缺失子节点/父节点、不可达 Unit
transcripts 转录坏行与结构漂移、会话账与转录的覆盖关系
delivery   交付 manifest、文件存在性/字节数/sha256、回执箱积压与死信
capacity   内存/CPU/磁盘、会话槽与等待者、API 压力
config     limits.json 可解析性（坏配置会让下一轮直接读出厂值）

扫描预算
--------
控制台每 8 秒可能拉一次。默认只深扫 **80 个最相关主题**（在跑优先，
其次按更新时间），每个事件/转录文件最多读 2MB 尾部并标记 `partial`。
被截断时说清是"扫描窗口内"的计数——不把抽样结果说成全量。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import TERMINAL_PHASES, TopicPhase
from agent_stack.core.hash import sha256_file
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import home, topics_dir
from agent_stack.store.topic import META_FILE, TopicStore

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

    flock 在进程退出时由内核释放，所以"拿不到锁"几乎等价于"有活着的写者"。
    只用 `r+` 打开（不创建文件），拿不到就立刻放回——观测不该留下锁竞争。
    非 POSIX 平台不探：Windows 的 msvcrt 探测会改写文件内容。
    """
    if os.name == "nt" or not path.is_file():
        return None
    try:
        fh = path.open("r+")
    except OSError:
        return None
    try:
        try:
            FILELOCK.lock(fh, blocking=False)
        except OSError:
            return True
        FILELOCK.unlock(fh)
        return False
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


# ── 主题扫描 ────────────────────────────────────────────────
def _read_unit_record(d: Path, out: dict):
    unit_json = d / "unit.json"
    if not unit_json.is_file() or unit_json.is_symlink():
        out["missing_unit_json"].append(d.name)
        return None
    rec, err = _read_json(unit_json)
    if err:
        out["bad"].append({"unit": d.name, "error": err})
        return None
    uid = _text(rec.get("unit_id"), 80)
    if uid != d.name:
        out["id_mismatch"].append(f"{d.name}→{uid or '?'}")
    key = uid or d.name
    info = {
        "phase": _text(rec.get("phase"), 40) or "?",
        "parent": rec.get("parent_id") or "",
        "children": [str(x) for x in (rec.get("children_ids") or [])],
        "deps": [str(x) for x in (rec.get("depends_on") or [])],
    }
    return key, info


def _scan_unit_logs(d: Path, key: str, out: dict, limits: dict) -> None:
    ev = _scan_jsonl(d / "events.jsonl", ts_keys=("ts",),
                     schema_keys=("event",),
                     max_bytes=MAX_UNIT_EVENT_BYTES,
                     max_lines=MAX_UNIT_EVENT_LINES)
    limits["unit_event_lines"] += ev["lines"]
    out["events"]["lines"] += ev["lines"]
    out["events"]["bad"] += ev["bad"]
    out["events"]["partial"] = out["events"]["partial"] or ev["partial"]
    if ev["last_ts"] > out["events"]["last_ts"]:
        out["events"]["last_ts"] = ev["last_ts"]
    try:
        requests = sorted((d / "interventions").glob("*/request.json"))
    except OSError:  # noqa: swallow（介入目录读不到：本 Unit 少一项计数，其余照扫）
        requests = []
    for req_path in requests:
        req, err = _read_json(req_path)
        if err:
            out["bad"].append({"unit": key, "error": f"interventions/{req_path.parent.name}: {err}"})
            continue
        out["interventions"] += 1
        if str(req.get("status") or "") not in {"resumed", "cancelled", "superseded"}:
            out["open_interventions"] += 1
    try:
        escalations = sorted((d / "escalations").glob("*.json"))
    except OSError:  # noqa: swallow（升级目录读不到：本 Unit 少一项计数）
        escalations = []
    for esc_path in escalations:
        esc, err = _read_json(esc_path)
        if err:
            out["bad"].append({"unit": key, "error": f"escalations/{esc_path.name}: {err}"})
            continue
        out["escalations"] += 1
        if str(esc.get("status") or "") == "open":
            out["open_escalations"] += 1


def _collect_unit_link_problems(units: dict, known: set,
                                out: dict) -> dict:
    dep_graph: dict[str, list[str]] = {}
    for uid, u in units.items():
        for dep in u["deps"]:
            if dep == uid:
                out["self_deps"].append(uid)
                continue
            if dep not in known:
                out["unknown_deps"].append(f"{uid}→{dep}")
                continue
            dep_graph.setdefault(uid, []).append(dep)
        for child in u["children"]:
            if child not in known:
                out["children_missing"].append(f"{uid}→{child}")
        parent = str(u["parent"] or "")
        if parent and parent not in known:
            out["parents_missing"].append(f"{uid}→{parent}")
    out["dep_cycles"] = _find_cycle(dep_graph)
    return dep_graph


def _scan_implicit_cycles_and_reach(units: dict, known: set,
                                    dep_graph: dict, out: dict) -> None:
    # 隐式等待边：父等子（完成聚合）+ 显式 depends_on。两者合并后仍有环，
    # 就是设计时说的"父等子、子等叔、叔等父"死锁——单看 depends_on 会漏掉。
    wait_graph: dict[str, list[str]] = {
        uid: list(deps) for uid, deps in dep_graph.items()}
    for uid, u in units.items():
        for child in u["children"]:
            if child in known:
                wait_graph.setdefault(uid, []).append(child)
        wait_graph.setdefault(uid, [])
    out["implicit_cycles"] = _find_cycle(wait_graph)
    roots = [uid for uid, u in units.items() if not str(u["parent"] or "")]
    seen: set[str] = set()
    queue = list(roots)
    while queue:
        uid = queue.pop()
        if uid in seen:
            continue
        seen.add(uid)
        queue.extend(c for c in units[uid]["children"] if c in known)
    out["unreachable"] = sorted(known - seen)


def _finalize_unit_scan(out: dict) -> None:
    out["complete"] = not out["truncated"]
    if out["truncated"]:
        # 超出预算时，"未知依赖 / 缺失子节点 / 不可达"都可能是没扫到而不是真坏。
        # 宁可不下结论，也不能把没读到的 Unit 说成缺失。
        out["unknown_deps"] = []
        out["children_missing"] = []
        out["parents_missing"] = []
        out["unreachable"] = []
    # 每类问题的真实条数先记下来，再把明细截断到响应预算内——
    # 否则界面上"50 处"会看起来像全部，而实际可能是 500 处。
    keys = ("bad", "missing_unit_json", "id_mismatch", "unknown_deps",
            "self_deps", "children_missing", "parents_missing", "unreachable")
    out["counts"] = {k: len(out[k]) for k in keys}
    for k in keys:
        out[k] = out[k][:MAX_LIST]


def _scan_units(topic_dir: Path, limits: dict) -> dict:
    """扫 nodes/：Unit 形态、事件、介入、升级、依赖与树完整性。"""
    out = {
        "present": False, "dirs": 0, "total": 0, "by_phase": {},
        "bad": [], "missing_unit_json": [], "id_mismatch": [],
        "events": {"lines": 0, "bad": 0, "last_ts": "", "partial": False},
        "unknown_deps": [], "self_deps": [], "dep_cycles": [],
        "implicit_cycles": [], "children_missing": [], "parents_missing": [],
        "unreachable": [], "open_interventions": 0, "interventions": 0,
        "open_escalations": 0, "escalations": 0, "truncated": False,
    }
    root = topic_dir / "nodes"
    out["present"] = root.is_dir() and not root.is_symlink()
    if not out["present"]:
        return out
    units: dict[str, dict] = {}
    try:
        dirs = sorted(p for p in root.iterdir()
                      if p.is_dir() and not p.is_symlink())
    except OSError as exc:
        out["bad"].append({"unit": "nodes", "error": f"{type(exc).__name__}: {exc}"})
        return out
    for d in dirs:
        if d.name.startswith("."):
            continue
        out["dirs"] += 1
        if limits["units"] >= MAX_UNITS:
            out["truncated"] = True
            continue
        limits["units"] += 1
        rec = _read_unit_record(d, out)
        if rec is None:
            continue
        key, info = rec
        units[key] = info
        out["total"] += 1
        phase = info["phase"]
        out["by_phase"][phase] = out["by_phase"].get(phase, 0) + 1
        _scan_unit_logs(d, key, out, limits)
    known = set(units)
    dep_graph = _collect_unit_link_problems(units, known, out)
    _scan_implicit_cycles_and_reach(units, known, dep_graph, out)
    _finalize_unit_scan(out)
    return out

def _scan_transcripts(topic_dir: Path, limits: dict) -> dict:
    out = {"present": False, "files": 0, "lines": 0, "bad": 0, "schema": 0,
           "last_ts": "", "bytes": 0, "partial": False, "samples": []}
    root = topic_dir / "transcripts"
    out["present"] = root.is_dir() and not root.is_symlink()
    if not out["present"]:
        return out
    try:
        files = sorted(p for p in root.glob("*.jsonl")
                       if p.is_file() and not p.is_symlink())
    except OSError:  # noqa: swallow（转录目录读不到：本主题少一项计数，其余照扫）
        return out
    for path in files:
        if limits["transcript_lines"] >= MAX_TRANSCRIPT_LINES * 4:
            out["partial"] = True
            break
        rest = MAX_TRANSCRIPT_LINES * 4 - limits["transcript_lines"]
        scan = _scan_jsonl(path, ts_keys=("at",), schema_keys=("kind", "role"),
                           max_bytes=512 * 1024,
                           max_lines=min(MAX_TRANSCRIPT_LINES, rest))
        limits["transcript_lines"] += scan["lines"]
        out["files"] += 1
        out["lines"] += scan["lines"]
        out["bad"] += scan["bad"]
        out["schema"] += scan["schema"]
        out["bytes"] += scan["bytes"]
        out["partial"] = out["partial"] or scan["partial"]
        out["samples"].extend(scan["samples"][:max(0, MAX_SAMPLES - len(out["samples"]))])
        if scan["last_ts"] > out["last_ts"]:
            out["last_ts"] = scan["last_ts"]
    return out


def _scan_topic(store: TopicStore, d: Path, limits: dict) -> dict:
    """一个主题的完整审计行。读不到的字段写 None / error，不写 0。"""
    name = d.name
    meta, meta_err = _read_json(d / META_FILE)
    phase = _text((meta or {}).get("phase"), 40) or (TopicPhase.LEGACY.value if meta else "?")
    open_ = phase in OPEN_PHASES
    wf, wf_err = _read_json(d / "workstreams.json")
    sf, sf_err = _read_json(d / "sessions.json")
    events = _scan_jsonl(d / "events.jsonl", schema_keys=("event",))
    units = _scan_units(d, limits)
    transcripts = _scan_transcripts(d, limits)
    locks = {
        "meta": _probe_lock(Path(str(d / META_FILE) + ".lock")),
        "quad": _probe_lock(d / "nodes" / ".lock"),
    }
    created = _text((meta or {}).get("created_at"), 32)
    updated = _text((meta or {}).get("updated_at"), 32)
    stamps = [x for x in (updated, events["last_ts"],
                          units["events"]["last_ts"],
                          transcripts["last_ts"]) if x]
    last_seen = max(stamps) if stamps else ""
    return {
        "name": name,
        "goal": _text((meta or {}).get("goal"), 160),
        "phase": phase,
        "open": open_,
        "engine_version": _text((meta or {}).get("engine_version"), 40),
        "priority": (meta or {}).get("priority"),
        "origin": _text(((meta or {}).get("tag") or {}).get("origin"), 24),
        "created_at": created,
        "updated_at": updated,
        "last_seen_at": last_seen,
        "last_seen_age_s": _age_s(last_seen),
        "meta_error": "" if meta_err == "missing" else meta_err,
        "workstreams_error": "" if wf_err in ("", "missing") else wf_err,
        "sessions_error": "" if sf_err in ("", "missing") else sf_err,
        "workstreams": len((wf or {}).get("workstreams") or []) if isinstance((wf or {}).get("workstreams"), list) else None,
        "session_slots": len((sf or {}).get("sessions") or {}) if isinstance((sf or {}).get("sessions"), dict) else None,
        "events": events,
        "transcripts": transcripts,
        "units": units,
        "locks": locks,
    }


def _scan_topics(store: TopicStore) -> tuple[list[dict], dict]:
    """扫主题目录；返回 (审计行, 扫描范围)。异常主题不让整页失败。"""
    root = store.root
    limits = {"unit_event_lines": 0, "transcript_lines": 0, "units": 0}
    scope = {"root": _rel(root), "root_path": str(root), "total": 0, "scanned": 0,
             "skipped": 0, "truncated": False, "errors": []}
    if not root.is_dir() or root.is_symlink():
        scope["errors"].append("topics 根目录不存在或不可读")
        return [], scope
    # 内部桶不是主题：`_adhoc` 是 transcripts/sessions 给"不属于任何主题的
    # 临时会话"留的目录（store/transcripts.py）。不排除它，扫描范围会写
    # "0/1 个主题"、store.orphan_dirs 常年多一条假警告——那是展示层说谎。
    internal = {"_adhoc"}
    try:
        dirs = [p for p in root.iterdir()
                if p.is_dir() and not p.is_symlink() and p.name not in internal]
    except OSError as exc:
        scope["errors"].append(f"{type(exc).__name__}: {exc}")
        return [], scope
    with_meta = [p for p in dirs if (p / META_FILE).is_file()]
    no_meta = [p.name for p in dirs if not (p / META_FILE).is_file()]
    scope["total"] = len(with_meta) + len(no_meta)
    scope["no_meta"] = sorted(no_meta)[:MAX_EVIDENCE]
    scope["no_meta_count"] = len(no_meta)

    def sort_key(p: Path) -> tuple:
        meta, _ = _read_json(p / META_FILE)
        phase = str((meta or {}).get("phase") or "")
        updated = str((meta or {}).get("updated_at") or "")
        return (0 if phase in OPEN_PHASES else 1, _neg_ts(updated), p.name)

    with_meta.sort(key=sort_key)
    out: list[dict] = []
    for p in with_meta[:MAX_TOPICS]:
        try:
            out.append(_scan_topic(store, p, limits))
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（单主题扫描崩了：该行记为错误，其余主题照扫）
            out.append({"name": p.name, "phase": "?", "open": False,
                        "goal": "", "scan_error": f"{type(exc).__name__}: {exc}"})
        scope["scanned"] += 1
    scope["skipped"] = max(0, len(with_meta) - scope["scanned"])
    scope["truncated"] = scope["skipped"] > 0
    scope["scanned_scope"] = "尾部窗口" if limits["unit_event_lines"] else "全量小文件"
    return out, scope


def _neg_ts(ts: str) -> float:
    """把时间戳变成"越新越小"的排序键；坏时间戳排最后。"""
    try:
        return -datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return float("inf")


# ── 各组检查 ────────────────────────────────────────────────
def _engine_checks(checks: list[dict], topics: list[dict]) -> None:
    from agent_stack.ops import engine as EN

    open_topics = [t for t in topics if t.get("open")]
    resolved = {}
    try:
        resolved = EN.resolve()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（引擎判定读不到：检查项记 unknown，不猜是谁在开车）
        _check(checks, "engine.driver", "engine", "推进器判定", "unknown",
               f"读不到引擎判定：{type(exc).__name__}: {exc}",
               remedy="在目标机器执行 `agent-stack doctor`，确认 systemd 用户总线可用",
               source="ops/engine.resolve()")
        return
    level = "error" if resolved.get("degraded") and "同时在跑" in str(resolved.get("why")) else (
        "warn" if resolved.get("degraded") else "ok")
    if resolved.get("running") is None and "无 systemd" in str(resolved.get("why")):
        # 没有用户总线的机器（开发机/容器）不是"引擎坏了"，是判不了。
        level = "unknown"
    _check(checks, "engine.driver", "engine", "推进器唯一", level,
           f"engine={resolved.get('engine')} unit={resolved.get('unit')} "
           f"running={resolved.get('running')}",
           evidence=[_ev("理由", resolved.get("why") or "无异常")],
           remedy="只保留一个启用的推进器：`systemctl --user disable --now` 另一个",
           source="ops/engine.resolve()")

    lease_record = {}
    try:
        lease_record = EN.holder() or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（记录不可读不证明无人持锁）
        lease_record = {}
    running = resolved.get("running")
    lease_level = "ok"
    lease_summary = "当前没有未完成主题需要持有推进器租约"
    if running is not True:
        lease_level = "unknown"
        lease_summary = "推进器未运行或无法判定，租约状态不适用（不代表没有别的进程在写）"
    elif lease_record and lease_record.get("loop") not in (
            None, "", resolved.get("engine")):
        lease_level = "warn"
        lease_summary = (f"租约文件记录为 {lease_record.get('loop')}，"
                         f"但判定的推进器是 {resolved.get('engine')}；"
                         "文件记录不证明当前持锁")
    elif lease_record:
        lease_level = "unknown"
        lease_summary = ("读到匹配的租约文件记录，但无法据此确认内核 flock "
                         "当前仍由该推进器持有")
    elif open_topics:
        lease_level = "warn"
        lease_summary = f"有 {len(open_topics)} 个在跑主题，但没有读到租约文件记录"
    _check(checks, "engine.lease", "engine", "推进器租约", lease_level, lease_summary,
           evidence=[_ev("lease_file_record",
                         json.dumps(lease_record, ensure_ascii=False)[:180]
                         if lease_record else "空")],
           paths=[_rel(EN.lease_path())],
           remedy="核对推进器进程及 claim() 结果；loop.lease 文件记录不等价于 flock 状态",
           source="ops/engine.holder() [lease-file record only]")

    state_file = Path(EN.state_file())
    age = None
    try:
        age = time.time() - state_file.stat().st_mtime
    except OSError:  # noqa: swallow（状态文件还没写=推进器没跑过一轮，下面按 unknown 处理）
        age = None
    heartbeat_age = None
    try:
        heartbeat_age = time.time() - (EN.home() / "heartbeat.json").stat().st_mtime
    except OSError:  # noqa: swallow（心跳文件是可选的，没有就只看状态文件）
        heartbeat_age = None
    if EN.halted().exists():
        _check(checks, "engine.progress", "engine", "推进器心跳", "warn",
               "系统处于急停（HALTED 文件存在），推进器不会继续",
               evidence=[_ev("状态文件", _rel(state_file))],
               paths=[_rel(EN.halted())],
               remedy="确认现场后删除 `~/life/HALTED`；不要在原因不明时恢复",
               source="ops/engine.halted()")
    elif age is None and heartbeat_age is None:
        _check(checks, "engine.progress", "engine", "推进器心跳", "unknown",
               "还没读到状态文件或心跳文件（可能从未启动过一轮）",
               paths=[_rel(state_file)],
               remedy="启动 `systemctl --user start agent-flow` 后观察该文件是否出现",
               source="ops/engine.state_file()")
    elif not open_topics:
        _check(checks, "engine.progress", "engine", "推进器心跳", "ok",
               f"当前没有在跑主题（最近状态写入 {int(age or heartbeat_age or 0)}s 前）",
               source="ops/engine.state_file()")
    else:
        worst = min(x for x in (age, heartbeat_age) if x is not None)
        level = ("error" if worst >= STATE_STALE_ERROR_S else
                 "warn" if worst >= STATE_STALE_WARN_S else "ok")
        _check(checks, "engine.progress", "engine", "推进器心跳", level,
               f"有 {len(open_topics)} 个在跑主题，最近状态写入 {int(worst)}s 前",
               evidence=[_ev("state_file_age_s", None if age is None else int(age)),
                         _ev("heartbeat_age_s", None if heartbeat_age is None else int(heartbeat_age))],
               paths=[_rel(state_file)],
               remedy="看 `journalctl --user -u agent-flow -n 120` 是否在推进；"
                      "若进程已死先看退出码，不要直接重启掩盖原因",
               source="ops/engine.state_file() + ~/life/heartbeat.json")

    _deploy_check(checks, EN, resolved)


def _deploy_check(checks: list[dict], EN, resolved: dict) -> None:
    """跑着的进程是不是新代码——"部署 ≠ 生效"的唯一证据。"""
    units = [resolved.get("unit") or "", "agent-dashboard.service"]
    rows, worst, compared = [], "ok", False
    for unit in [u for u in units if u]:
        try:
            row = EN.running_stale(unit)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（单测/非 systemd 环境：该单元记 unknown）
            rows.append(_ev(unit, f"读不到：{type(exc).__name__}"))
            worst = max(worst, "unknown", key=lambda x: SEVERITY[x])
            continue
        state = str(row.get("state") or "unknown")
        rows.append(_ev(unit, f"{state}｜{row.get('msg') or ''}"))
        if state in ("current", "stale"):
            compared = True
        if state == "stale":
            worst = "warn"
        elif state == "unknown" and worst == "ok":
            worst = "unknown"
    if worst == "ok" and not compared:
        worst = "unknown"
    _check(checks, "engine.deploy", "engine", "部署新鲜度", worst,
           "运行中的进程与磁盘代码一致" if worst == "ok" else
           ("磁盘代码比进程新，跑的是旧代码" if worst == "warn" else
            ("没有可作为 systemd 服务比较的进程（不等于部署是新的）" if not compared
             else "无法判定进程代码新旧")),
           evidence=rows,
           remedy="`systemctl --user restart agent-flow agent-dashboard` 后复查 doctor 的 running_stale",
           source="ops/engine.running_stale()")


def _service_checks(checks: list[dict], topics: list[dict]) -> None:
    from agent_stack.ops import engine as EN

    if not EN.has_bus():
        _check(checks, "services.loop", "services", "推进器服务", "unknown",
               "没有 systemd 用户总线：无法判定服务存活（不代表没在跑）",
               remedy="在目标机（Linux/Pi）上执行 `systemctl --user is-active agent-flow`",
               source="systemctl --user")
        return
    open_topics = [t for t in topics if t.get("open")]
    expected = EN.loop_unit()
    states = {}
    for unit in (*EN.LOOP_UNITS, "agent-supervisor.service", "agent-dashboard.service"):
        try:
            states[unit] = EN.is_active(unit)
        except Exception:  # noqa: BLE001  # noqa: swallow（单个单元查不到=unknown，不把它算成 inactive）
            states[unit] = None
    want = states.get(expected)
    level = "ok" if want is True else ("warn" if want is False and not open_topics else
                                        "error" if want is False else "unknown")
    _check(checks, "services.loop", "services", "推进器服务", level,
           f"{expected} = {'active' if want is True else 'inactive' if want is False else 'unknown'}"
           + (f"（{len(open_topics)} 个在跑主题）" if open_topics else ""),
           evidence=[_ev(u.removesuffix(".service"), s) for u, s in states.items()],
           remedy=f"`systemctl --user start {expected}`；先看 journalctl 的退出原因",
           source="ops/engine.is_active()")
    support = {u: states.get(u) for u in ("agent-supervisor.service", "agent-dashboard.service")}
    bad = [u for u, v in support.items() if v is False]
    unknown = [u for u, v in support.items() if v is None]
    level = "warn" if bad else ("unknown" if unknown and len(unknown) == len(support) else "ok")
    _check(checks, "services.support", "services", "看门狗与控制台", level,
           ("全部在跑" if not bad else "未运行：" + "、".join(u.removesuffix('.service') for u in bad)),
           evidence=[_ev(u.removesuffix(".service"), v) for u, v in support.items()],
           remedy="`systemctl --user restart agent-supervisor`（看门狗）或 `agent-dashboard`（本页）",
           source="ops/engine.is_active()")


def _store_root_check(checks: list[dict], scope: dict) -> None:
    _check(checks, "store.root", "store", "账本根目录", "ok",
           f"{scope.get('total')} 个主题目录（本次深扫 {scope.get('scanned')} 个"
           + (f"，省略 {scope.get('skipped')} 个更早主题" if scope.get("skipped") else "")
           + "）",
           paths=[scope.get("root") or "~/topics"],
           source="TopicStore.root")


def _store_meta_checks(checks: list[dict], topics: list[dict],
                       scope: dict) -> None:
    bad_meta = [t for t in topics if t.get("meta_error")]
    if bad_meta:
        _check(checks, "store.meta", "store", "主题 meta.json", "error",
               f"{len(bad_meta)} 个主题的 meta.json 读不出来",
               evidence=[_ev(t["name"], t["meta_error"]) for t in bad_meta],
               topics=[t["name"] for t in bad_meta],
               remedy="从备份恢复该文件；meta.json 坏了，这条主题的阶段与优先级都不可信",
               source="~/topics/*/meta.json")
    else:
        _check(checks, "store.meta", "store", "主题 meta.json", "ok",
               f"{len(topics)} 个主题账本可解析",
               source="~/topics/*/meta.json")

    no_meta = scope.get("no_meta_count") or 0
    if no_meta:
        _check(checks, "store.orphan_dirs", "store", "无账本的目录", "warn",
               f"{no_meta} 个目录没有 meta.json（可能是创建中断/手工目录）",
               evidence=[_ev("目录", n) for n in (scope.get("no_meta") or [])],
               remedy="确认后移到归档；不要让引擎把它们当成主题",
               source="~/topics/*")
    else:
        _check(checks, "store.orphan_dirs", "store", "无账本的目录", "ok",
               "没有缺 meta.json 的主题目录", source="~/topics/*")


def _store_event_check(checks: list[dict], topics: list[dict]) -> None:
    bad_events = [(t["name"], t["events"]) for t in topics
                  if (t.get("events") or {}).get("bad")]
    schema_events = [(t["name"], t["events"]) for t in topics
                     if (t.get("events") or {}).get("schema")]
    if bad_events:
        _check(checks, "store.events", "store", "主题事件账", "warn",
               f"{len(bad_events)} 个主题有坏事件行（扫描窗口内）",
               evidence=[_ev(t, f"坏行 {e['bad']} / {e['lines']}　样例 {e.get('samples') or ''}") for t, e in bad_events],
               topics=[t for t, _ in bad_events],
               remedy="坏行意味着那一步在审计里不存在；对照 backups 找最后一条完整事件",
               source="~/topics/*/events.jsonl")
    elif schema_events:
        _check(checks, "store.events", "store", "主题事件账", "warn",
               f"{len(schema_events)} 个主题的事件缺少 event 键（结构漂移）",
               evidence=[_ev(t, f"漂移 {e['schema']} / {e['lines']}") for t, e in schema_events],
               topics=[t for t, _ in schema_events],
               remedy="查写入方是否改了事件名口径；事件名是回放与统计的唯一键",
               source="~/topics/*/events.jsonl")
    else:
        total_lines = sum((t.get("events") or {}).get("lines") or 0 for t in topics)
        _check(checks, "store.events", "store", "主题事件账", "ok",
               f"扫描 {total_lines} 行事件，未发现坏行"
               + ("（尾部窗口）" if any((t.get("events") or {}).get("partial") for t in topics) else ""),
               source="~/topics/*/events.jsonl")


def _store_file_check(checks: list[dict], topics: list[dict]) -> None:
    bad_wf = [t for t in topics if t.get("workstreams_error")]
    bad_sf = [t for t in topics if t.get("sessions_error")]
    if bad_wf or bad_sf:
        rows = [_ev(t["name"], f"workstreams: {t['workstreams_error']}") for t in bad_wf]
        rows += [_ev(t["name"], f"sessions: {t['sessions_error']}") for t in bad_sf]
        _check(checks, "store.files", "store", "工作流/会话账", "warn",
               f"{len(bad_wf) + len(bad_sf)} 个账本文件读不出来",
               evidence=rows,
               topics=[t["name"] for t in (*bad_wf, *bad_sf)],
               remedy="坏 JSON 会让该主题的工作流/会话列表变成空；从备份恢复后再推进",
               source="~/topics/*/{workstreams,sessions}.json")
    else:
        _check(checks, "store.files", "store", "工作流/会话账", "ok",
               "全部可解析", source="~/topics/*/{workstreams,sessions}.json")


def _store_basic_checks(checks: list[dict], topics: list[dict],
                        scope: dict) -> None:
    _store_root_check(checks, scope)
    _store_meta_checks(checks, topics, scope)
    _store_event_check(checks, topics)
    _store_file_check(checks, topics)

def _store_tmp_check(checks: list[dict], topics: list[dict], scope: dict) -> None:
    leftovers: list[str] = []
    now = time.time()
    for top in topics:
        if not top.get("name"):
            continue
        d = Path(scope.get("root_path") or topics_dir()) / top["name"]
        try:
            candidates = list(d.glob("*.tmp")) + list((d / "nodes").glob("*.tmp"))
        except OSError:  # noqa: swallow（目录读不到，跳过这个主题）
            continue
        for p in candidates[:20]:
            try:
                if now - p.stat().st_mtime > 300:
                    leftovers.append(_rel(p))
            except OSError:  # noqa: swallow（临时文件刚被删，跳过）
                continue
    if leftovers:
        _check(checks, "store.tmp", "store", "写入残留", "warn",
               f"{len(leftovers)} 个超过 5 分钟的 .tmp 文件（原子写中断）",
               evidence=[_ev("文件", p) for p in leftovers],
               remedy="确认对应 JSON 是否能打开；不能就从备份恢复，再删残留 tmp",
               source="~/topics/*/*.tmp")
    else:
        _check(checks, "store.tmp", "store", "写入残留", "ok",
               "没有陈旧的 .tmp 残留", source="~/topics/*/*.tmp")


def _store_backup_check(checks: list[dict]) -> None:
    backup = home() / "backups" / "auto"
    if not backup.is_dir():
        _check(checks, "store.backup", "store", "本地备份", "warn",
               "还没有自动备份目录：账本坏了没有可回退的版本",
               paths=[_rel(backup)],
               remedy="运行 `python3 scripts/backup.py --once`（或等定时任务）后复查",
               source="~/backups/auto")
        return
    backup_error = False
    try:
        subs = sorted((p for p in backup.iterdir()
                       if p.is_dir() and not p.is_symlink()), reverse=True)
    except OSError as exc:  # noqa: swallow（备份目录读不到：检查项报 unknown，不写"有备份"）
        subs = []
        backup_error = True
        _check(checks, "store.backup", "store", "本地备份", "unknown",
               f"备份目录读不到：{type(exc).__name__}", paths=[_rel(backup)],
               remedy="核对目录权限", source="~/backups/auto")
    if subs:
        try:
            age_h = (time.time() - subs[0].stat().st_mtime) / 3600
        except OSError:  # noqa: swallow（最新备份刚被删：按"读不到年龄"处理）
            age_h = None
        if age_h is None:
            _check(checks, "store.backup", "store", "本地备份", "unknown",
                   f"读到 {len(subs)} 份备份，但读不出最新一份的时间",
                   paths=[_rel(subs[0])],
                   remedy="核对备份目录权限与时间戳", source="~/backups/auto")
        elif age_h >= 24 * 30:
            _check(checks, "store.backup", "store", "本地备份", "error",
                   f"最新备份已是 {age_h / 24:.0f} 天前",
                   evidence=[_ev("最新", subs[0].name)],
                   paths=[_rel(subs[0])],
                   remedy="先跑一次备份并检查定时任务；一个月没备份等于没有回退点",
                   source="~/backups/auto")
        elif age_h >= 24 * 7:
            _check(checks, "store.backup", "store", "本地备份", "warn",
                   f"最新备份已是 {age_h / 24:.1f} 天前",
                   evidence=[_ev("最新", subs[0].name)],
                   paths=[_rel(subs[0])],
                   remedy="检查备份定时任务是否还在跑",
                   source="~/backups/auto")
        else:
            _check(checks, "store.backup", "store", "本地备份", "ok",
                   f"{len(subs)} 份，最新 {subs[0].name}（{age_h:.1f}h 前）",
                   paths=[_rel(subs[0])], source="~/backups/auto")
    elif not backup_error:
        _check(checks, "store.backup", "store", "本地备份", "warn",
               "备份目录存在但还没有任何备份",
               paths=[_rel(backup)],
               remedy="运行一次备份脚本，确认它能真的产出目录",
               source="~/backups/auto")


def _store_stale_check(checks: list[dict], topics: list[dict]) -> None:
    stale = []
    for t in topics:
        age = t.get("last_seen_age_s")
        if not t.get("open") or age is None:
            continue
        if age >= STALE_TOPIC_WARN_S:
            stale.append((t, age))
    if stale:
        level = "error" if any(a >= STALE_TOPIC_ERROR_S for _, a in stale) else "warn"
        _check(checks, "store.stale_topics", "store", "长时间无账本更新", level,
               f"{len(stale)} 个在跑主题超过 6 小时没有任何新账本（不代表已卡死）",
               evidence=[_ev(t["name"], f"最后活动 {t.get('last_seen_at') or '?'}（{int(a // 3600)}h 前）")
                         for t, a in stale],
               topics=[t["name"] for t, _ in stale],
               remedy="打开「项目追踪」看它最后一个事件，再决定介入/暂停/隔离",
               source="meta.updated_at + events.jsonl + nodes/*/events.jsonl")


def _store_checks(checks: list[dict], topics: list[dict], scope: dict) -> None:
    if scope.get("errors"):
        _check(checks, "store.root", "store", "账本根目录", "error",
               "；".join(scope["errors"]),
               paths=[scope.get("root") or "~/topics"],
               remedy="确认 AGENT_STACK_TOPICS / 磁盘挂载；账本根不存在时所有统计都不可信",
               source="TopicStore.root")
        return
    _store_basic_checks(checks, topics, scope)
    _store_tmp_check(checks, topics, scope)
    _store_backup_check(checks)
    _store_stale_check(checks, topics)


def _dag_scope_unknown_checks(checks: list[dict], scanned: list,
                              scope_note: str) -> None:
    _check(checks, "dag.tree", "dag", "Unit 依赖树", "unknown",
           f"{len(scanned)} 个主题都超出深扫预算，本次不判定树结构{scope_note}",
           remedy="缩小 scope（只保留在跑主题）或调大 MAX_UNITS 后重检",
           source="~/topics/*/nodes/*/unit.json")
    _check(checks, "dag.dependencies", "dag", "依赖合法性", "unknown",
           f"Unit 未全部读取，无法判定依赖是否合法{scope_note}",
           remedy="同上：先缩小扫描范围再判定", source="QuadUnit.depends_on")
    _check(checks, "dag.reachable", "dag", "Unit 可达性", "unknown",
           f"Unit 未全部读取，无法判定可达性{scope_note}",
           remedy="同上：先缩小扫描范围再判定", source="nodes/<root>/children_ids")
    _check_dag_cycles(checks, scanned)


def _dag_tree_check(checks: list[dict], complete: list,
                    scope_note: str) -> None:
    problems = []
    problem_count = 0
    for t in complete:
        u = t["units"]
        cnt = u.get("counts") or {}
        for key, label in (("bad", "unit.json 坏"),
                           ("missing_unit_json", "缺 unit.json"),
                           ("id_mismatch", "unit_id 与目录不一致"),
                           ("children_missing", "子节点缺失"),
                           ("parents_missing", "父节点缺失")):
            problem_count += int(cnt.get(key) or len(u.get(key) or []))
            for item in u.get(key) or []:
                problems.append(_ev(
                    f"{t['name']} {label}",
                    item if isinstance(item, str)
                    else json.dumps(item, ensure_ascii=False)))
    if problem_count:
        _check(checks, "dag.tree", "dag", "Unit 依赖树", "error",
               f"{problem_count} 处 Unit 树结构不一致{scope_note}",
               evidence=problems,
               remedy="不要继续推进这条主题；先核对 nodes/<unit>/unit.json 与父级 children_ids",
               source="~/topics/*/nodes/*/unit.json")
    else:
        _check(checks, "dag.tree", "dag", "Unit 依赖树", "ok",
               f"{sum(sum((t['units'].get('by_phase') or {}).values()) for t in complete)} 个 Unit "
               f"（{sum(len(t['units'].get('by_phase') or {}) for t in complete)} 种相位）结构自洽"
               + scope_note,
               source="~/topics/*/nodes/*/unit.json")


def _dag_dependency_check(checks: list[dict], complete: list,
                          scope_note: str) -> None:
    unknown = []
    selfdeps = []
    unknown_n = selfdep_n = 0
    for t in complete:
        u = t["units"]
        cnt = u.get("counts") or {}
        unknown_n += int(cnt.get("unknown_deps")
                         or len(u.get("unknown_deps") or []))
        selfdep_n += int(cnt.get("self_deps") or len(u.get("self_deps") or []))
        for item in u.get("unknown_deps") or []:
            unknown.append(f"{t['name']}: {item}")
        for item in u.get("self_deps") or []:
            selfdeps.append(f"{t['name']}: {item}")
    if unknown_n or selfdep_n:
        _check(checks, "dag.dependencies", "dag", "依赖合法性", "error",
               f"未知依赖 {unknown_n} 条，自依赖 {selfdep_n} 条{scope_note}",
               evidence=[_ev("依赖", x) for x in (*unknown, *selfdeps)],
               remedy="引擎本应 fail-closed 拒绝；说明账本被外部改写，需人工核对 nodes/*/unit.json",
               source="QuadUnit.depends_on")
    else:
        _check(checks, "dag.dependencies", "dag", "依赖合法性", "ok",
               "没有未知 ID、自依赖" + scope_note, source="QuadUnit.depends_on")


def _dag_reachable_check(checks: list[dict], complete: list,
                         scope_note: str) -> None:
    unreachable = [(t["name"], t["units"].get("unreachable") or [])
                   for t in complete if t["units"].get("unreachable")]
    if unreachable:
        n = sum(int((t["units"].get("counts") or {}).get("unreachable")
                    or len(t["units"].get("unreachable") or []))
                for t, _ in unreachable)
        _check(checks, "dag.reachable", "dag", "Unit 可达性", "warn",
               f"{len(unreachable)} 个主题共 {n} 个从根走不到的 Unit{scope_note}",
               evidence=[_ev(t, "、".join(units)) for t, units in unreachable],
               topics=[t for t, _ in unreachable],
               remedy="它们不会被聚合进父级；确认是退役残留还是父级 children_ids 漏写",
               source="nodes/<root>/children_ids")
    else:
        _check(checks, "dag.reachable", "dag", "Unit 可达性", "ok",
               "所有 Unit 都能从根节点到达" + scope_note,
               source="nodes/<root>/children_ids")


def _dag_checks(checks: list[dict], topics: list[dict]) -> None:
    scanned = [t for t in topics if (t.get("units") or {}).get("present")]
    if not scanned:
        _check(checks, "dag.tree", "dag", "Unit 依赖树", "ok",
               "当前扫描范围内没有 Quad Unit 账本", source="~/topics/*/nodes")
        return
    complete = [t for t in scanned
                if (t.get("units") or {}).get("complete") is not False]
    partial_n = len(scanned) - len(complete)
    scope_note = (f"（另有 {partial_n} 个主题超出深扫预算，"
                  "未对这些结论下判断）") if partial_n else ""
    if not complete:
        _dag_scope_unknown_checks(checks, scanned, scope_note)
        return
    _dag_tree_check(checks, complete, scope_note)
    _dag_dependency_check(checks, complete, scope_note)
    _check_dag_cycles(checks, scanned)
    _dag_reachable_check(checks, complete, scope_note)

def _check_dag_cycles(checks: list[dict], scanned: list[dict]) -> None:
    """显式环与隐式等待环。环是**已读到的边**构成的，截断也不会造假。"""
    dep_cycles = [(t["name"], t["units"].get("dep_cycles") or []) for t in scanned
                  if t["units"].get("dep_cycles")]
    implicit = [(t["name"], t["units"].get("implicit_cycles") or []) for t in scanned
                if t["units"].get("implicit_cycles")]
    if implicit:
        _check(checks, "dag.cycles", "dag", "依赖环与隐式死锁", "error",
               f"{len(implicit)} 个主题存在等待环（含父等子）",
               evidence=[_ev(t, " → ".join(cycle)) for t, cycle in implicit],
               topics=[t for t, _ in implicit],
               remedy="环上的 Unit 永远等不到唤醒；人工确认后退役其中一条依赖或父级收尾",
               source="depends_on + parent→children 合并图")
    elif dep_cycles:
        _check(checks, "dag.cycles", "dag", "依赖环与隐式死锁", "error",
               f"{len(dep_cycles)} 个主题存在显式依赖环",
               evidence=[_ev(t, " → ".join(cycle)) for t, cycle in dep_cycles],
               topics=[t for t, _ in dep_cycles],
               remedy="环上的 Unit 永远不会被唤醒；核对 depends_on 后人工修正",
               source="QuadUnit.depends_on")
    else:
        _check(checks, "dag.cycles", "dag", "依赖环与隐式死锁", "ok",
               "没有显式或隐式等待环", source="depends_on + parent→children")


def _transcript_checks(checks: list[dict], topics: list[dict]) -> None:
    bad = [t for t in topics if (t.get("transcripts") or {}).get("bad")]
    drift = [t for t in topics if (t.get("transcripts") or {}).get("schema")]
    if bad:
        _check(checks, "transcripts.integrity", "transcripts", "转录完整性", "warn",
               f"{len(bad)} 个主题有坏转录行（扫描窗口内）",
               evidence=[_ev(t["name"], f"坏行 {t['transcripts']['bad']} / {t['transcripts']['lines']}"
                                       f"　样例 {t['transcripts'].get('samples') or ''}") for t in bad],
               topics=[t["name"] for t in bad],
               remedy="坏行说明那一轮对话丢了；对照 captures 与 provider 账本核对",
               source="~/topics/*/transcripts/*.jsonl")
    elif drift:
        _check(checks, "transcripts.integrity", "transcripts", "转录完整性", "warn",
               f"{len(drift)} 个主题的转录行缺少 kind/role（结构漂移）",
               evidence=[_ev(t["name"], f"漂移 {t['transcripts']['schema']} / {t['transcripts']['lines']}")
                         for t in drift],
               topics=[t["name"] for t in drift],
               remedy="查 transcripts.record() 的调用方是否绕过了统一入口",
               source="~/topics/*/transcripts/*.jsonl")
    else:
        files = sum((t.get("transcripts") or {}).get("files") or 0 for t in topics)
        lines = sum((t.get("transcripts") or {}).get("lines") or 0 for t in topics)
        partial = any((t.get("transcripts") or {}).get("partial") for t in topics)
        _check(checks, "transcripts.integrity", "transcripts", "转录完整性", "ok",
               f"{files} 个转录文件、{lines} 行可解析"
               + ("（尾部窗口，更早的行未参与统计）" if partial else ""),
               source="~/topics/*/transcripts/*.jsonl")

    # 会话账存在但完全没有转录：可能全是薄调用，也可能转录写入失败。
    # 两者都不下结论，只把"对不上"摆出来。
    mismatch = []
    for t in topics:
        slots = t.get("session_slots")
        files = (t.get("transcripts") or {}).get("files")
        if slots and files == 0:
            mismatch.append(t["name"])
    if mismatch:
        _check(checks, "transcripts.coverage", "transcripts", "会话账与转录覆盖", "warn",
               f"{len(mismatch)} 个主题有会话槽但没有任何转录文件",
               evidence=[_ev("主题", n) for n in mismatch],
               topics=mismatch,
               remedy="可能是薄调用（正常）或转录写入失败；打开项目追踪核对最后一轮会话",
               source="sessions.json ↔ transcripts/*.jsonl")
    else:
        _check(checks, "transcripts.coverage", "transcripts", "会话账与转录覆盖", "ok",
               "没有『有会话无转录』的主题", source="sessions.json ↔ transcripts/*.jsonl")


def _delivery_manifest_check(checks: list[dict], root, DLV) -> list:
    manifests: list[tuple[str, dict]] = []
    bad_manifests: list[tuple[str, str]] = []
    if root.is_dir():
        try:
            dirs = sorted(p for p in root.iterdir()
                          if p.is_dir() and not p.is_symlink())
        except OSError as exc:  # noqa: swallow（交付根读不到：下面按"没有交付包"之外的错误报）
            dirs = []
            bad_manifests.append(("<root>", f"{type(exc).__name__}: {exc}"))
        for d in dirs:
            path = d / DLV.MANIFEST
            if not path.is_file():
                continue
            man, err = _read_json(path)
            if err:
                bad_manifests.append((d.name, err))
            elif man:
                manifests.append((d.name, man))
    if bad_manifests:
        _check(checks, "delivery.manifest", "delivery", "交付清单", "error",
               f"{len(bad_manifests)} 份 manifest 读不出来",
               evidence=[_ev(n, e) for n, e in bad_manifests],
               remedy="manifest 是交付包的索引；坏了交付页会误报『没有产物』",
               source="~/deliverables/*/manifest.json")
    elif manifests:
        _check(checks, "delivery.manifest", "delivery", "交付清单", "ok",
               f"{len(manifests)} 份 manifest 可解析",
               source="~/deliverables/*/manifest.json")
    else:
        _check(checks, "delivery.manifest", "delivery", "交付清单", "ok",
               "还没有交付包（不是错误）", source="~/deliverables/*/manifest.json")
    return manifests


def _delivery_file_scan(root, manifests: list) -> tuple:
    missing: list[str] = []
    size_bad: list[str] = []
    hash_bad: list[str] = []
    checked = 0
    skipped = 0
    total_bytes = 0
    for name, man in manifests:
        base = root / name
        rows = man.get("files") if isinstance(man.get("files"), list) else []
        for item in rows:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("path") or "")
            if not rel:
                continue
            path = base / rel
            try:
                st = path.stat()
            except OSError:
                missing.append(f"{name}/{rel}")
                continue
            declared = item.get("bytes")
            if isinstance(declared, int) and declared != st.st_size:
                size_bad.append(
                    f"{name}/{rel}（清单 {declared}，磁盘 {st.st_size}）")
                continue
            if checked >= DELIVERY_HASH_FILES:
                skipped += 1
                continue
            if st.st_size > DELIVERY_HASH_FILE_BYTES \
                    or total_bytes + st.st_size > DELIVERY_HASH_TOTAL_BYTES:
                skipped += 1
                continue
            want = str(item.get("sha256") or "")
            if not want:
                skipped += 1
                continue
            try:
                got = sha256_file(path)
            except OSError as exc:  # noqa: swallow（读到一半文件消失：按缺失报）
                missing.append(f"{name}/{rel}（{type(exc).__name__}）")
                continue
            checked += 1
            total_bytes += st.st_size
            if got != want:
                hash_bad.append(f"{name}/{rel}")
    return missing, size_bad, hash_bad, checked, skipped, total_bytes


def _delivery_files_check(checks: list[dict], root, manifests: list) -> None:
    missing, size_bad, hash_bad, checked, skipped, total_bytes = \
        _delivery_file_scan(root, manifests)
    if missing or size_bad or hash_bad:
        _check(checks, "delivery.files", "delivery", "交付文件校验", "error",
               f"缺失 {len(missing)}、字节不符 {len(size_bad)}、哈希不符 {len(hash_bad)}"
               f"（已校验 {checked} 个文件）",
               evidence=[_ev("缺失", x) for x in missing[:3]]
                        + [_ev("字节不符", x) for x in size_bad[:2]]
                        + [_ev("哈希不符", x) for x in hash_bad[:3]],
               remedy="交付包被改动或没拷全；不要发给外部，重新跑 collect 并复核",
               source="~/deliverables/*/manifest.json + 磁盘文件")
    else:
        _check(checks, "delivery.files", "delivery", "交付文件校验", "ok",
               f"{len(manifests)} 个交付包；本次校验 {checked} 个文件"
               + (f"，{skipped} 个超出预算未校验" if skipped else ""),
               evidence=[_ev("校验字节", f"{total_bytes} B")] if checked else [],
               source="~/deliverables/*/manifest.json + 磁盘文件")


def _delivery_outbox_check(checks: list[dict], OUT) -> None:
    try:
        stats = OUT.stats()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（回执箱读不到：检查项 unknown，不写 0）
        _check(checks, "delivery.outbox", "delivery", "外部回执箱", "unknown",
               f"回执箱读不到：{type(exc).__name__}: {exc}",
               remedy="核对 AGENT_STACK_HOME 与 ~/delivery-outbox/rows 的权限",
               source="store/delivery_outbox.stats()")
        return
    dead = int(stats.get("dead") or 0)
    queued = int(stats.get("queued") or 0)
    sending = int(stats.get("sending") or 0)
    oldest = str(stats.get("oldest_queued_at") or "")
    oldest_age = _age_s(oldest)
    rows = []
    try:
        rows = OUT.list(state=OUT.DEAD, limit=5)
    except Exception:  # noqa: BLE001  # noqa: swallow（死信明细读不到：计数仍然可用）
        rows = []
    if dead:
        _check(checks, "delivery.outbox", "delivery", "外部回执箱", "error",
               f"{dead} 条回执已判死（重试耗尽）",
               evidence=[_ev(r.get("topic") or "?", r.get("last_error") or "无错误信息") for r in rows],
               paths=[_rel(OUT.root())],
               remedy="修好收件端后用 CLI 重投或手工 ack；不要直接删死信",
               source="store/delivery_outbox.stats()")
    elif (queued or sending) and oldest_age is not None and oldest_age >= 1800:
        _check(checks, "delivery.outbox", "delivery", "外部回执箱", "warn",
               f"{queued + sending} 条回执排队/发送中超过 {int(oldest_age // 60)} 分钟",
               evidence=[_ev("最早入队", oldest),
                         _ev("queued", queued), _ev("sending", sending)],
               paths=[_rel(OUT.root())],
               remedy="检查投递进程是否在跑（agent-bridge / due dispatch）与 reply_to 是否可达",
               source="store/delivery_outbox.stats()")
    else:
        _check(checks, "delivery.outbox", "delivery", "外部回执箱", "ok",
               f"queued={queued} sending={sending} delivered={stats.get('delivered')} acked={stats.get('acked')}",
               source="store/delivery_outbox.stats()")


def _delivery_checks(checks: list[dict], topics: list[dict]) -> None:
    from agent_stack.flow import deliverables as DLV
    from agent_stack.store import delivery_outbox as OUT

    root = DLV.root()
    manifests = _delivery_manifest_check(checks, root, DLV)
    _delivery_files_check(checks, root, manifests)
    _delivery_outbox_check(checks, OUT)

def _state_checks(checks: list[dict], topics: list[dict]) -> None:
    open_iv = [(t["name"], (t.get("units") or {}).get("open_interventions") or 0)
               for t in topics
               if (t.get("units") or {}).get("open_interventions")]
    if open_iv:
        _check(checks, "state.interventions", "state", "待处理人工介入", "warn",
               f"{sum(n for _, n in open_iv)} 条介入请求尚未完成",
               evidence=[_ev(t, f"{n} 条") for t, n in open_iv],
               topics=[t for t, _ in open_iv],
               remedy="在项目页打开对应 Unit 的介入抽屉，确认是刚提交还是卡在恢复阶段",
               source="nodes/*/interventions/*/request.json")
    else:
        _check(checks, "state.interventions", "state", "待处理人工介入", "ok",
               "没有未完成的介入请求", source="nodes/*/interventions/*/request.json")

    open_esc = [(t["name"], (t.get("units") or {}).get("open_escalations") or 0)
                for t in topics
                if (t.get("units") or {}).get("open_escalations")]
    if open_esc:
        _check(checks, "state.escalations", "state", "未决升级", "warn",
               f"{sum(n for _, n in open_esc)} 条升级等待裁决",
               evidence=[_ev(t, f"{n} 条") for t, n in open_esc],
               topics=[t for t, _ in open_esc],
               remedy="在项目页的升级面板选择重开或保持失败；放着会一直占着该支",
               source="nodes/*/escalations/*.json")
    else:
        _check(checks, "state.escalations", "state", "未决升级", "ok",
               "没有未决升级", source="nodes/*/escalations/*.json")

    try:
        from agent_stack.apps.needs_human import needs_human
        nh = needs_human(limit=5)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（待人工账读不到：检查项 unknown，不写 0）
        _check(checks, "state.needs_human", "state", "待人工清单", "unknown",
               f"读不到 ~/life/needs-human.jsonl：{type(exc).__name__}: {exc}",
               remedy="核对 life 目录权限", source="~/life/needs-human.jsonl")
        return
    count = nh.get("count")
    items = nh.get("items") or []
    if count is None:
        _check(checks, "state.needs_human", "state", "待人工清单", "unknown",
               f"待人工账读不出来：{nh.get('unreadable') or '未知原因'}",
               paths=[_rel(home() / "life" / "needs-human.jsonl")],
               remedy="核对文件权限与 JSON 行",
               source="~/life/needs-human.jsonl")
    elif count > 0:
        _check(checks, "state.needs_human", "state", "待人工清单", "warn",
               f"{count} 条待人工（系统在等人出手）",
               evidence=[_ev(x.get("topic") or x.get("kind") or "?",
                             f"{x.get('problem') or ''} {x.get('needs') or ''}") for x in items],
               paths=[_rel(home() / "life" / "needs-human.jsonl")],
               remedy="在总览页逐条处理；处理后账本会写 resolved，计数应下降",
               source="~/life/needs-human.jsonl")
    else:
        _check(checks, "state.needs_human", "state", "待人工清单", "ok",
               "没有待人工项", source="~/life/needs-human.jsonl")


def _resources(store: TopicStore) -> dict:
    """设备与会话槽。任何一项读不到写 None。"""
    from agent_stack.runtime import capacity as CAP

    mem_total = mem_avail = None
    mem_source = "platform_resources"
    mem_unknown_reason = ""
    try:
        mem = CAP.mem_available_mb()
        mem_source = mem.source
        mem_unknown_reason = mem.reason
        if mem.known:
            mem_total = mem.total_mb
            mem_avail = mem.avail_mb
    except Exception as exc:  # noqa: BLE001（读数失败：内存留 None，不虚构）
        mem_unknown_reason = f"{type(exc).__name__}: {exc}"
    cpu = None
    cpu_source = "platform_resources"
    cpu_unknown_reason = ""
    try:
        reading = CAP.cpu_percent(0.05)
        cpu_source = reading.source
        cpu_unknown_reason = reading.reason
        if reading.known:
            cpu = round(float(reading), 1)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（CPU 采样失败：留 None，不写 0 冒充空闲）
        cpu_unknown_reason = f"{type(exc).__name__}: {exc}"
    disk = {"root": _rel(store.root), "total_gb": None, "free_gb": None}
    try:
        du = shutil.disk_usage(store.root if store.root.is_dir() else home())
        disk["total_gb"] = round(du.total / 1024 ** 3, 1)
        disk["free_gb"] = round(du.free / 1024 ** 3, 1)
    except OSError:  # noqa: swallow（挂载点消失：磁盘留 None）
        pass
    snap = {}
    try:
        snap = CAP.admission_snapshot()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（准入快照读不到：resource 里带 error，不编数字）
        snap = {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "mem_total_mb": mem_total,
        "mem_avail_mb": mem_avail,
        "mem_used_pct": (round((mem_total - mem_avail) / mem_total * 100, 1)
                         if mem_total and mem_avail is not None else None),
        "cpu_pct": cpu,
        "mem_source": mem_source,
        "mem_unknown_reason": mem_unknown_reason,
        "cpu_source": cpu_source,
        "cpu_unknown_reason": cpu_unknown_reason,
        "cores": os.cpu_count(),
        "disk": disk,
        "sessions": snap,
    }


def _capacity_checks(checks: list[dict], resources: dict) -> None:
    from agent_stack.runtime import capacity as CAP

    avail = resources.get("mem_avail_mb")
    mem_source = str(resources.get("mem_source") or "platform_resources")
    if avail is None:
        reason = str(resources.get("mem_unknown_reason") or "平台未返回可用内存")
        _check(checks, "capacity.memory", "capacity", "可用内存", "unknown",
               f"内存遥测不可用：{reason}；容量层按保守 1 路处理",
               remedy="检查平台资源接口；本页不拿 0 冒充实测，也不按内存充足放行",
               source=mem_source)
    elif avail <= CAP.MEM_RESERVE_MB:
        _check(checks, "capacity.memory", "capacity", "可用内存", "error",
               f"可用 {avail}MB ≤ 保留线 {CAP.MEM_RESERVE_MB}MB，准入会拒绝新会话",
               remedy="先停掉最重的会话/服务；不要调低保留线来绕过内存闸",
               source=mem_source)
    elif avail <= CAP.MEM_RESERVE_MB * 2:
        _check(checks, "capacity.memory", "capacity", "可用内存", "warn",
               f"可用 {avail}MB，接近保留线 {CAP.MEM_RESERVE_MB}MB",
               remedy="观察是否有会话泄漏；必要时暂停低优先级主题",
               source=mem_source)
    else:
        _check(checks, "capacity.memory", "capacity", "可用内存", "ok",
               f"可用 {avail}MB / 共 {resources.get('mem_total_mb')}MB",
               source=mem_source)

    snap = resources.get("sessions") or {}
    if snap.get("error"):
        _check(checks, "capacity.slots", "capacity", "会话槽", "unknown",
               f"准入快照读不到：{snap['error']}",
               remedy="确认 runtime.capacity 已加载；准入失败会让引擎停摆",
               source="runtime/capacity.admission_snapshot()")
    else:
        active = snap.get("active")
        budget = snap.get("budget")
        waiters = snap.get("waiters")
        if waiters:
            level = "warn"
        elif budget == 0:
            level = "warn"
        else:
            level = "ok"
        _check(checks, "capacity.slots", "capacity", "会话槽", level,
               f"活跃 {active} / 槽总量 {budget}｜等待 {waiters}｜"
               f"单会话 {snap.get('session_mb')}MB（{snap.get('session_why')}）",
               evidence=[_ev("设计上限", f"{snap.get('design_budget_mb')}MB"),
                         _ev("硬件额度", f"{snap.get('hardware_allowance_mb')}MB"),
                         _ev("保险丝", snap.get("configured_ceiling")),
                         _ev("API", f"{snap.get('api', {}).get('state')} "
                                    f"{snap.get('api', {}).get('reason') or ''}")],
               remedy="等待者不为 0 说明槽被占满；看活跃会话是否真的在干活，别急着调高上限",
               source="runtime/capacity.admission_snapshot()")

    disk = resources.get("disk") or {}
    free = disk.get("free_gb")
    if free is None:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "unknown",
               "读不到磁盘用量", remedy="在目标机执行 `df -h`", source="shutil.disk_usage")
    elif free < 0.2:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "error",
               f"{disk.get('root')} 仅剩 {free}GB",
               remedy="先清 __pycache__/旧 releases/日志；磁盘满会让所有账本写入失败",
               source="shutil.disk_usage")
    elif free < 1:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "warn",
               f"{disk.get('root')} 剩余 {free}GB",
               remedy="安排清理备份与旧发布包", source="shutil.disk_usage")
    else:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "ok",
               f"{disk.get('root')} 剩余 {free}GB / {disk.get('total_gb')}GB",
               source="shutil.disk_usage")

    api = snap.get("api") or {}
    state = str(api.get("state") or "unknown")
    if state == "saturated":
        _check(checks, "capacity.api", "capacity", "模型 API 压力", "warn",
               f"API 饱和（score={api.get('score')}）：准入不放新槽",
               evidence=[_ev("理由", api.get("reason") or "")],
               remedy="看网关路由/额度；已有会话继续，恢复后自动回填",
               source="capacity.api_pressure()")
    elif state == "clear":
        _check(checks, "capacity.api", "capacity", "模型 API 压力", "ok",
               "API 未饱和", source="capacity.api_pressure()")
    else:
        _check(checks, "capacity.api", "capacity", "模型 API 压力", "unknown",
               f"API 压力判不了（{api.get('reason') or '未接入观测'}）",
               remedy="确认 gateways.model 已把 api_pressure 读者接入 runtime",
               source="capacity.api_pressure()")

    cpu = resources.get("cpu_pct")
    cpu_source = str(resources.get("cpu_source") or "platform_resources")
    if cpu is None:
        reason = str(resources.get("cpu_unknown_reason") or "平台未返回 CPU 计数")
        _check(checks, "capacity.cpu", "capacity", "整机 CPU", "unknown",
               f"CPU 遥测不可用：{reason}；容量层按保守 1 路处理",
               remedy="检查平台资源接口；Linux 可执行 `top -bn1 | head`，"
                      "Windows 可检查 GetSystemTimes 调用",
               source=cpu_source)
    elif cpu >= CAP.CPU_LIMIT_PCT:
        _check(checks, "capacity.cpu", "capacity", "整机 CPU", "warn",
               f"CPU {cpu}% ≥ {CAP.CPU_LIMIT_PCT:.0f}%，不再新增会话",
               remedy="等 CPU 回落；不要为了看起来在跑强行加并发",
               source=cpu_source)
    else:
        _check(checks, "capacity.cpu", "capacity", "整机 CPU", "ok",
               f"CPU {cpu}%", source=cpu_source)

    llm_dir = home() / ".hermes" / "state" / "llm"
    if not (llm_dir / "calls.jsonl").is_file() and not (llm_dir / "calls.1.jsonl").is_file():
        # 账本文件不存在时不要去调 usage.today()：它的 STORE.path() 会顺手
        # 建出 ~/.hermes/state/llm，而诊断承诺只读。没有账本就是"还没调用"。
        _check(checks, "capacity.model", "capacity", "今日模型调用", "ok",
               "还没有调用账本（今天尚无模型调用）",
               paths=[_rel(llm_dir)], source="~/.hermes/state/llm/calls.jsonl")
        return
    try:
        from agent_stack.gateways.model import usage as U
        today = U.today()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（调用账本读不到：检查项 unknown，不写"今天没调用"）
        _check(checks, "capacity.model", "capacity", "今日模型调用", "unknown",
               f"调用账本读不到：{type(exc).__name__}: {exc}",
               remedy="核对 ~/.hermes/state/llm/calls.jsonl 与权限",
               source="gateways/model/usage.today()")
        return
    calls = today.get("calls")
    fail = today.get("fail")
    if calls is None:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "unknown",
               "调用账本还没有可读数据",
               remedy="确认模型网关会把每次调用写入 calls.jsonl",
               source="gateways/model/usage.today()")
    elif not calls:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "ok",
               "今天还没有模型调用", source="gateways/model/usage.today()")
    elif isinstance(fail, int) and fail / calls >= 0.3:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "warn",
               f"今日 {calls} 次调用，失败 {fail} 次（{fail / calls:.0%}）",
               remedy="看网关路由与额度；失败率高时上游多半在限流或不可用",
               source="gateways/model/usage.today()")
    else:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "ok",
               f"今日 {calls} 次，失败 {fail}", source="gateways/model/usage.today()")


def _config_checks(checks: list[dict]) -> None:
    try:
        from agent_stack import limits as L
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（配置层 import 失败：检查项 unknown，不编"配置正常"）
        _check(checks, "config.limits", "config", "面板配置", "unknown",
               f"limits 模块不可用：{type(exc).__name__}: {exc}",
               remedy="确认安装完整（src/agent_stack/limits.py 存在）",
               source="agent_stack.limits")
        return
    path = Path(L.LIMITS_FILE)
    if not path.is_file():
        _check(checks, "config.limits", "config", "面板配置", "unknown",
               "config/limits.json 尚未生成：下一轮会用出厂默认值",
               paths=[_rel(path)],
               remedy="在设置页保存一次生成（仓库内 config/limits.json 是出厂基线，无 example 副本）",
               source="config/limits.json")
        return
    data, err = _read_json(path)
    if err:
        _check(checks, "config.limits", "config", "面板配置", "error",
               f"limits.json 读不出来：{err}",
               paths=[_rel(path)],
               remedy="恢复上一版 limits.json；坏配置会被静默退回出厂值，看起来却没生效",
               source="config/limits.json")
        return
    _check(checks, "config.limits", "config", "面板配置", "ok",
           f"mode={data.get('mode') or '?'} saved_at={data.get('_saved_at') or '?'}",
           paths=[_rel(path)],
           source="config/limits.json")


# ── 汇总 ────────────────────────────────────────────────────
def _ledger_summary(topics: list[dict], scope: dict) -> dict:
    by_phase: dict[str, int] = {}
    by_unit_phase: dict[str, int] = {}
    for t in topics:
        phase = str(t.get("phase") or "?")
        by_phase[phase] = by_phase.get(phase, 0) + 1
        for phase_u, n in ((t.get("units") or {}).get("by_phase") or {}).items():
            by_unit_phase[phase_u] = by_unit_phase.get(phase_u, 0) + int(n)
    return {
        "topics": int(scope.get("total") or len(topics)),
        "scanned_topics": len(topics),
        "open": sum(1 for t in topics if t.get("open")),
        "by_phase": by_phase,
        "units": sum(int(n) for n in by_unit_phase.values()),
        "units_by_phase": by_unit_phase,
        "event_lines": sum((t.get("events") or {}).get("lines") or 0 for t in topics),
        "event_bad": sum((t.get("events") or {}).get("bad") or 0 for t in topics),
        "transcript_files": sum((t.get("transcripts") or {}).get("files") or 0 for t in topics),
        "transcript_lines": sum((t.get("transcripts") or {}).get("lines") or 0 for t in topics),
        "transcript_bad": sum((t.get("transcripts") or {}).get("bad") or 0 for t in topics),
        "scan": scope,
    }


def snapshot(store: TopicStore | None = None) -> dict:
    """全系统体检快照。只读；任何单点异常都不让整页失败。"""
    store = store or TopicStore()
    started = time.monotonic()
    checks: list[dict] = []
    topics, scope = _scan_topics(store)
    resources = _resources(store)
    _engine_checks(checks, topics)
    _service_checks(checks, topics)
    _store_checks(checks, topics, scope)
    _dag_checks(checks, topics)
    _transcript_checks(checks, topics)
    _delivery_checks(checks, topics)
    _state_checks(checks, topics)
    _capacity_checks(checks, resources)
    _config_checks(checks)
    counts = {level: 0 for level in LEVELS}
    for c in checks:
        counts[c["level"]] += 1
    if counts["error"]:
        verdict = "error"
    elif counts["warn"]:
        verdict = "warn"
    elif counts["unknown"]:
        # 只要还有判不了的项，就不说"全部通过"——那正是这张页面要防的事。
        verdict = "unknown"
    elif counts["ok"]:
        verdict = "ok"
    else:
        verdict = "unknown"
    return {
        "ok": True,
        "at": _now(),
        "verdict": verdict,
        "counts": counts,
        "checks": checks,
        "areas": [{"id": i, "label": label,
                   "count": sum(1 for c in checks if c["area"] == i),
                   "worst": _worst([c["level"] for c in checks if c["area"] == i])}
                  for i, label in AREAS],
        "resources": resources,
        "ledger": _ledger_summary(topics, scope),
        "topics": topics,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def _worst(levels: list[str]) -> str:
    if not levels:
        return "ok"
    return max(levels, key=lambda x: SEVERITY.get(x, 0))


__all__ = ["snapshot", "AREAS", "LEVELS"]
