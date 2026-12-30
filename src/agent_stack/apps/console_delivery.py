"""控制台 topic/交付详情与动作只读数据层（自 apps/console.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/console.py 显式 re-export，
外部调用与测试不感知拆分。只读纪律沿用 console.py 原口径。
"""
from __future__ import annotations

import ast
import json
import os
import re
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

from agent_stack.apps.console_core import (
    _TTL,
    _cached,
    _stack,
    ENTRYPOINTS,
    LAYERS,
    LAYER_DESC,
    ROLE_FILE,
    SERVICE_FILE,
)
from agent_stack import __version__ as _VERSION
from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.runtime.paths import hermes_dir, home, life_dir, stack_root
from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore
from agent_stack.apps.needs_human import needs_human as _needs_human
from agent_stack.apps.console_blackboard import blackboard_state
from agent_stack.apps.console_sessions import decorate_sessions, live_agents, session_card


# ── topic ───────────────────────────────────────────────────
def _last_event(store: TopicStore, name: str) -> dict:
    p = store.dir(name) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-1:]
    except OSError:
        return {}
    for ln in lines:
        try:
            return json.loads(ln)
        except ValueError:  # noqa: swallow（最后一行只可能是崩溃时写了一半，这一条读不到就退回"没有最近事件"）
            continue
    return {}


def topics(store: TopicStore | None = None, *, limit: int = 200) -> list[dict]:
    """主题总账。HTTP 轮询路径（不传 store）走 6s TTL 缓存——每轮询一次
    会对全部 topic 各读 meta/workstreams/interventions/事件尾，是树莓派
    SD 卡 IO 的大头；缓存命中期账本最多旧 6s，与 5s 轮询同量级，且任何
    写动作（action）都会立刻失效缓存。显式传 store 的调用方（测试、内部
    对账）拿实时账本，天然绕开缓存。"""
    if store is not None:
        return _topics_uncached(store, limit=limit)
    return _cached("topics", 6.0,
                   lambda: _topics_uncached(TopicStore(), limit=limit))


def _auto_retry_fields(t) -> dict:
    from agent_stack import limits as L

    retries = int(getattr(t, "auto_retries", 0) or 0)
    backoff = int(getattr(t, "auto_backoff_s", 0) or 0)
    retry_at = None
    if retries or backoff:
        cooldown = int(L.get("autonomy.auto_retry_cooldown_s", 1800) or 0)
        try:
            started = datetime.strptime(
                str(t.updated_at), "%Y-%m-%d %H:%M:%S").timestamp()
        except (TypeError, ValueError):
            started = None
        if started is not None:
            retry_at = started + max(cooldown, backoff)
    return {"auto_retries": retries, "auto_backoff_s": backoff,
            "auto_retry_at_ts": retry_at}


def _topics_uncached(store: TopicStore, *, limit: int = 200) -> list[dict]:
    from agent_stack.flow import intervention as IV

    store = store or TopicStore()
    out = []
    for t in store.list():
        wss = store.load_workstreams(t.name)
        ivs = IV.summary(store, t.name)
        out.append({
            "name": t.name,
            "goal": t.goal,
            "phase": t.phase,
            "origin": t.tag.origin,
            "priority": t.priority,
            "submitted_by": t.tag.submitted_by,
            "created_at": t.created_at,
            "updated_at": t.updated_at,
            "rounds": t.rounds,
            "paused_by": t.paused_by,
            "paused_at_phase": t.paused_at_phase,
            "closed_reason": t.closed_reason,
            "failed_at_phase": t.failed_at_phase,
            "quarantine_reason": t.quarantine_reason,
            **_auto_retry_fields(t),
            # 递归三角单元（B0b）：主题表只挑三个一目了然的字段；默认值
            # 前端不渲染（默认零渲染契约，与 project_tree 一致）。
            "depth": int(t.depth or 0),
            "control_state": t.control_state,
            "terminal_outcome": t.terminal_outcome,
            "workstreams": {
                "total": len(wss),
                "succeeded": sum(1 for w in wss if w.ok),
                "running": sum(1 for w in wss
                               if w.state == "running"),
                "pending": sum(1 for w in wss if w.state == "pending"),
                "blocked": sum(1 for w in wss
                               if w.state in ("blocked", "stalled")),
            },
            "interventions": {"pending": ivs["pending"],
                              "delivered": ivs["delivered"],
                              "rejected": ivs["rejected"]},
            "last_event": _last_event(store, t.name),
        })
    out.sort(key=lambda x: (x["priority"], x["created_at"] or ""), reverse=False)
    return out[:limit]


def sessions(store: TopicStore, name: str) -> list[dict]:
    """这个 topic 的会话账本，并把每条会话映射到"介入作用域"。

    映射规则是**控制台能提供"改这条会话"的前提**：人点的那条会话属于
    哪个部分，介入就该打回哪个部分。映射错了，人的意见会落到别的工作流上，
    而界面上看不出来。
    """
    d = read_json(store.dir(name) / "sessions.json", {}) or {}
    rows = d.get("sessions") if isinstance(d.get("sessions"), dict) else {}
    out = []
    for key, items in rows.items():
        role, _, rest = str(key).partition(":")
        if role == "planner":
            scope, target = "plan", ""
        elif role == "assembler":
            scope, target = "assembly", ""
        elif role == "checker" and rest == "final":
            scope, target = "final", ""
        elif role in ("explorer", "executor", "scribe") and rest:
            scope, target = "workstream", rest
        else:
            scope, target = "topic", ""
        items = [x for x in (items or []) if isinstance(x, dict)]
        out.append({
            "key": key, "role": role, "scope": scope, "target": target,
            "count": len(items),
            "current": (items[-1] if items else {}),
            "history": items[-8:],
        })
    out.sort(key=lambda x: (x["role"], x["key"]))
    return out


def _tail_lines(path: Path, limit: int, *, max_bytes: int = 4 * 1024 * 1024) -> list[str]:
    if limit <= 0:
        return []
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        start = max(0, size - max_bytes)
        boundary = start == 0
        if start:
            fh.seek(start - 1)
            boundary = fh.read(1) == b"\n"
        fh.seek(start)
        data = fh.read()
    lines = data.splitlines()
    if not boundary and lines:
        lines = lines[1:]
    return [line.decode("utf-8", "replace") for line in lines[-limit:]]

def events(store: TopicStore, name: str = "", *, limit: int = 120) -> list[dict]:
    """事件流。`name` 为空时合并全部 topic + 自主流水 + 限额审计。"""
    rows: list[dict] = []
    names = [name] if name else [t.name for t in store.list()]
    for n in names:
        p = store.dir(n) / "events.jsonl"
        try:
            lines = _tail_lines(p, limit)
        except OSError:  # noqa: swallow（这个 topic 还没有事件文件：刚建的、或还没轮到它跑）
            continue
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过——同一文件里其他事件照样读得到）
                continue
            rows.append({**e, "topic": n, "source": "topic"})
    for fn, src in (("autonomy.jsonl", "autonomy"),
                    ("limits-audit.jsonl", "limits")):
        p = life_dir() / fn
        try:
            lines = _tail_lines(p, limit)
        except OSError:  # noqa: swallow（~/life 里的自主/限额流水是后加的，没有就是没有）
            continue
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（自主流水写到一半的坏行跳过：面板事件列表少一条，不改判任何状态）
                continue
            rows.append({**e, "source": src, "topic": e.get("topic", "")})
    rows.sort(key=lambda x: str(x.get("ts") or ""))
    return rows[-limit:]


def _tree(root: Path, *, limit: int = 60) -> list[dict]:
    out = []
    if not root.is_dir():
        return out
    try:
        for p in sorted(root.rglob("*")):
            if p.is_dir() or ".git" in p.parts:
                continue
            rel = p.relative_to(root).as_posix()
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            out.append({"path": rel, "bytes": size})
            if len(out) >= limit:
                break
    except OSError as exc:
        # 走到一半目录被删/没权限：已列出的那部分照样有用，但必须让人看出
        # "这不是全部"——静默返回半截列表会被读成"workspace 里就这些文件"。
        out.append({"path": "（列表读取中断）", "bytes": 0,
                    "error": f"{type(exc).__name__}: {exc}"})
    return out


# ── 交付物（每个项目一个文件夹）──────────────────────────────
def _dlv():
    from agent_stack.flow import deliverables as DLV
    return DLV


def _dlv_files(manifest: dict) -> list[dict]:
    """manifest 的 files 归一成 [{path, bytes, sha256, source, workstream}]。

    兼容 v1（files 是字符串列表）——回填/升级中间态不该让面板整块读不出。
    """
    out = []
    for x in (manifest.get("files") or []):
        if isinstance(x, dict):
            out.append(x)
        elif str(x).strip():
            out.append({"path": f"files/{str(x).lstrip('/')}", "source": str(x),
                        "bytes": None})
    return out


def _dlv_weak_acceptance(verify: dict) -> list[str]:
    acc = verify.get("acceptance")
    if not isinstance(acc, dict):
        return []
    return sorted(k for k, v in acc.items() if v in ("existence", "none", "mixed"))


def _delivery_file_stats(files: list, wss: list) -> tuple[int, int, int, int]:
    """单包的叶子产物数、总字节、工作流总数与成功数。"""
    leaf_out = sum(1 for f in files if f.get("source") == "leaf_worktree")
    total_bytes = sum(int(f.get("bytes") or 0) for f in files)
    succeeded = sum(1 for w in wss
                    if str(w.get("state") or "") == "succeeded")
    return leaf_out, total_bytes, len(wss), succeeded


def _delivery_manifest_item(m: dict, dlv) -> dict:
    """把单个交付 manifest 整理成「交付物」列表行（键形状不变）。"""
    files = _dlv_files(m)
    wss = m.get("workstreams") or []
    verify = m.get("verify") or {}
    leaf_out, total_bytes, ws_total, ws_ok = _delivery_file_stats(files, wss)
    weak = _dlv_weak_acceptance(verify)
    topic = str(m.get("topic") or "")
    return {
        "topic": topic,
        "goal": str(m.get("goal") or "")[:400],
        "closed_at": str(m.get("closed_at") or ""),
        "closed_reason": str(m.get("closed_reason") or ""),
        "audit": m.get("audit"),
        "verify": verify,
        "completeness": m.get("completeness") or {"status": "unknown"},
        "missing": m.get("missing") or [],
        "weak_acceptance": weak,
        "leaf_output_files": leaf_out,
        "source_epic": str(m.get("source_epic") or ""),
        "origin": str(m.get("origin") or ""),
        "count": len(files),
        "bytes": total_bytes,
        "generated_at": str(m.get("collected_at") or ""),
        "dir": str(dlv.delivery_dir(topic)),
        "workstreams": {"total": ws_total, "succeeded": ws_ok},
    }


def deliveries(store: TopicStore | None = None, *, limit: int = 400) -> dict:
    """全部交付包的一览（网页「交付物」页）。

    直接扫 manifest，不依赖 index.json 是否最新——索引是给人看的快照，
    面板要的是"此刻磁盘上真的有什么"。`store` 参数只为调用方形状统一，
    这里不需要账本：交付包本身已经是自足的。
    """
    dlv = _dlv()
    items = [_delivery_manifest_item(m, dlv) for m in dlv.load_all()]
    return {"ok": True, "root": str(dlv.root()), "count": len(items),
            "items": items[:max(1, limit)]}


def delivery(store: TopicStore, name: str, *, preview_limit: int = 12000) -> dict:
    """一个项目的交付包：说明/报告/文件清单。读不到就诚实报"没有"。"""
    t = store.load(name)
    dlv = _dlv()
    dest = dlv.delivery_dir(name)
    m = dlv.load_manifest(name)
    mm = m or {}
    files = _dlv_files(mm)
    total = sum(int(f.get("bytes") or 0) for f in files)
    readme = ""
    report = ""
    if m:
        readme = _read_text(dest / dlv.README, preview_limit)
        report = _read_text(dest / dlv.REPORT_COPY, preview_limit)
    return {
        "ok": True,
        "ready": bool(m),
        "phase": t.phase,
        "topic": name,
        "dir": str(dest),
        "generated_at": str(mm.get("collected_at") or ""),
        "closed_at": str(mm.get("closed_at") or t.updated_at or ""),
        "closed_reason": str(mm.get("closed_reason") or t.closed_reason or ""),
        "audit": mm.get("audit"),
        "verify": mm.get("verify"),
        "completeness": mm.get("completeness") or {"status": "unknown"},
        "count": len(files),
        "bytes": total,
        "files": files,
        "missing": mm.get("missing") or [],
        "source_epic": str(mm.get("source_epic") or ""),
        "result": mm.get("result"),
        "brief": mm.get("brief"),
        "brief_file": mm.get("brief_file"),
        "scorecard": mm.get("scorecard"),
        "readme": readme,
        "report": report,
        "why": "" if m else ("项目还没交付" if t.phase != "closed"
                             else "尚未收集（回填任务会在系统空闲时补）"),
    }


def _read_text(path: Path, limit: int = 0) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit) if limit > 0 else fh.read()
    except OSError:
        return ""


def _delivery_brief(store: TopicStore, name: str) -> dict:
    """topic_detail 里的紧凑交付摘要（不读 README/报告全文）。"""
    dlv = _dlv()
    m = dlv.load_manifest(name) or {}
    files = _dlv_files(m)
    verify = m.get("verify") or {}
    leaf_out = sum(1 for f in files if f.get("source") == "leaf_worktree")
    return {
        "ready": bool(m),
        "dir": str(dlv.delivery_dir(name)),
        "generated_at": str(m.get("collected_at") or ""),
        "count": len(files),
        "bytes": sum(int(f.get("bytes") or 0) for f in files),
        "audit": m.get("audit"),
        "verify": verify,
        "leaf_output_files": leaf_out,
        "result_ready": bool(m.get("result")),
        "brief_ready": bool(m.get("brief_file")),
        "scorecard_status": (m.get("scorecard") or {}).get("status") or "",
        "why": "" if m else "尚未收集",
    }


def delivery_file(store: TopicStore, name: str, rel: str) -> dict:
    """读交付包里的一个文件。越界/不存在返回 `{ok:False}`。

    **一律当纯文本/附件送前端**：交付物是模型生成的 HTML/SVG，按原
    content-type 内联会在看板同源里执行脚本（令牌 cookie 就在同源）。
    """
    if not store.exists(name):
        return {"ok": False, "why": "topic 不存在"}
    p = _dlv().resolve_file(name, rel)
    if p is None:
        return {"ok": False, "why": "文件不存在或路径越界"}
    suffix = p.suffix.lower()
    try:
        data = p.read_bytes()
    except OSError as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
    image = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp"}
    if suffix in image:
        return {"ok": True, "bytes": data, "ctype": image[suffix],
                "name": p.name}
    if suffix in (".md", ".txt", ".json", ".jsonl", ".py", ".sh", ".toml",
                  ".yaml", ".yml", ".csv", ".html", ".css", ".js", ".xml",
                  ".ini", ".cfg", ".log") or p.name == "README":
        return {"ok": True, "bytes": data,
                "ctype": "text/plain; charset=utf-8", "name": p.name}
    return {"ok": True, "bytes": data, "ctype": "application/octet-stream",
            "name": p.name}


def topic_detail(store: TopicStore, name: str) -> dict:
    from agent_stack.flow import delivery_standard as DS
    from agent_stack.flow import intervention as IV
    from agent_stack.flow import task_brief as TB

    t = store.load(name)
    brief_info = TB.summary(store, name)
    scorecard_info = DS.load_scorecard(store, name)
    wss = store.load_workstreams(name)
    ws_dir = store.dir(name) / "workspace"
    report = ""
    try:
        report = (store.dir(name) / "report.md").read_text(encoding="utf-8")[:12000]
    except OSError:  # noqa: swallow（report.md 只有汇总跑完才有，前几个阶段本来就没有）
        pass
    quad_tree = None
    if t.engine_version == "quad_step_v1":
        from agent_stack.store.quad import QuadStore

        try:
            quad_tree = QuadStore(store, name).tree_view(t.unit_id)
        except Exception as exc:  # noqa: swallow（Unit 账本读不到：详情页带错误继续出，不拖垮整页）
            quad_tree = {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "name": t.name,
        "goal": t.goal,
        "phase": t.phase,
        "engine_version": t.engine_version,
        "quad_tree": quad_tree,
        "origin": t.tag.origin,
        "priority": t.priority,
        "tag": t.tag.to_dict(),
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "rounds": t.rounds,
        "paused_by": t.paused_by,
        "paused_at_phase": t.paused_at_phase,
        "closed_reason": t.closed_reason,
        "failed_at_phase": t.failed_at_phase,
        "quarantine_reason": t.quarantine_reason,
        **_auto_retry_fields(t),
        "assembly_model": t.assembly_model,
        "human_feedback": t.human_feedback,
        # 递归三角单元字段（B0b）：默认值语义 = "无单元行为"，前端按需渲染。
        "unit_id": t.unit_id, "depth": int(t.depth or 0),
        "unit_kind": t.unit_kind, "children": list(t.children or []),
        "control_state": t.control_state,
        "terminal_outcome": t.terminal_outcome,
        "resume_phase": t.resume_phase,
        "planner_phase": t.planner_phase,
        "escalation_round": int(t.escalation_round or 0),
        "repair_round": int(t.repair_round or 0),
        "skeleton_version": int(t.skeleton_version or 0),
        "budget_state": t.budget_state, "budget": dict(t.budget or {}),
        "total_units": int(t.total_units or 0),
        "degraded": list(t.degraded or []),
        "roster": list(t.roster or []),
        "suspend_ts": float(t.suspend_ts or 0),
        "workstreams": [w.to_dict() for w in wss],
        "sessions": decorate_sessions(store, name, sessions(store, name)),
        "live_agents": live_agents(store, name),
        "interventions": IV.summary(store, name),
        "events": events(store, name, limit=60),
        "report": report,
        "files": _tree(ws_dir),
        "delivery": _delivery_brief(store, name),
        # 任务书（系统如何理解目标）与交付标准评分卡（确定性检查）。
        # 只读已落盘文件：不在详情页重算哈希，避免拖慢控制台。
        "brief": brief_info,
        "scorecard": scorecard_info,
    }


def _unit_session_info(key: str, unit_id: str) -> dict | None:
    """会话槽键 → `{role, task_id}`；只认当前 Unit 的槽。

    兼容两种键形状：
      · 新（跨 epoch 延续）：`<root>:<unit>:<role>[:task:<task_id>]`
      · 旧（历史账本）：    `<root>:<unit>:e<N>:<role>[:task:<task_id>]`
    旧键不能因为改了格式就从 Unit 详情里消失——历史会话仍要能点进去看。
    """
    parts = str(key or "").split(":")
    if len(parts) < 3 or parts[1] != str(unit_id):
        return None
    idx = 2
    if idx < len(parts) and parts[idx].startswith("e") \
            and parts[idx][1:].isdigit():
        idx += 1
    if idx >= len(parts) or not parts[idx]:
        return None
    role = parts[idx]
    rest = parts[idx + 1:]
    task_id = ""
    if len(rest) >= 2 and rest[0] == "task":
        task_id = ":".join(rest[1:])
    return {"role": role, "task_id": task_id}


def _unit_feedback_rows(root: Path, json_file, read_errors: list[str]
                        ) -> tuple[list[dict], bool]:
    feedback: list[dict] = []
    feedback_dir = root / "task_feedback"
    feedback_truncated = False
    try:
        feedback_files = sorted(feedback_dir.glob("*.json"))
        feedback_truncated = len(feedback_files) > 100
        for path in feedback_files[-100:]:
            if path.is_symlink() or not path.is_file():
                continue
            data = json_file(path.relative_to(root).as_posix(), limit=256 * 1024)
            if isinstance(data, dict):
                feedback.append({"file": path.name, **data})
    except OSError as exc:
        read_errors.append(f"task_feedback: {type(exc).__name__}")
    return feedback, feedback_truncated


def _unit_events(root: Path, unit_id: str, read_errors: list[str]
                 ) -> tuple[list[dict], bool]:
    events: list[dict] = []
    events_truncated = False
    event_path = root / "events.jsonl"
    try:
        raw_events = event_path.read_bytes()
        if len(raw_events) > 256 * 1024:
            raw_events = raw_events[-256 * 1024:]
            events_truncated = True
        for line in raw_events.decode("utf-8", "replace").splitlines()[-200:]:
            try:
                event = json.loads(line)
            except ValueError:  # noqa: swallow（损坏的单行事件跳过，其余事件仍可读）
                continue
            if isinstance(event, dict):
                events.append({"unit_id": unit_id, **event})
    except FileNotFoundError:  # noqa: swallow（刚创建的 Unit 尚无事件文件是合法空态）
        pass
    except OSError as exc:
        read_errors.append(f"events.jsonl: {type(exc).__name__}")
    return events, events_truncated


def _unit_interventions(root: Path, unit_id: str, read_errors: list[str]
                        ) -> tuple[list[dict], bool]:
    interventions: list[dict] = []
    iv_dir = root / "interventions"
    interventions_truncated = False
    try:
        intervention_files = sorted(iv_dir.glob("*/request.json"))
        interventions_truncated = len(intervention_files) > 100
        for path in intervention_files[-100:]:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                request = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # noqa: swallow（记录不可读路径后跳过该介入请求）
                read_errors.append(f"interventions/{path.parent.name}/request.json: unreadable")
                continue
            if (isinstance(request, dict)
                    and (request.get("unit_id") == unit_id
                         or unit_id in (request.get("affected_unit_ids") or []))):
                interventions.append(request)
    except OSError as exc:
        read_errors.append(f"interventions: {type(exc).__name__}")
    return interventions, interventions_truncated


def _unit_session_rows(session_file, unit_id: str, unit) -> list[dict]:
    unit_sessions: list[dict] = []
    usage = unit.session_usage or {}
    session_rows = session_file.get("sessions") if isinstance(session_file, dict) else {}
    for key, history in (session_rows or {}).items():
        key = str(key)
        info = _unit_session_info(key, unit_id)
        if info is None:
            continue
        history = [item for item in (history or []) if isinstance(item, dict)]
        unit_sessions.append({
            "key": key,
            "role": info["role"],
            "task_id": info["task_id"],
            "count": len(history),
            "current": history[-1] if history else {},
            "history": [{**h, "usage": usage.get(str(h.get("id") or ""), {})}
                        for h in history],
        })
    return unit_sessions


def quad_unit_detail(store: TopicStore | None = None, name: str = "",
                     unit_id: str = "") -> dict:
    """Read one Quad Unit's plan, task receipts, events, interventions and sessions."""
    from agent_stack.store.quad import QuadStore

    store = store or TopicStore()
    try:
        topic = store.load(name)
    except KeyError:
        return {"ok": False, "why": "topic not found"}
    if topic.engine_version != "quad_step_v1":
        return {"ok": False, "why": "topic is not a Quad workflow"}
    qs = QuadStore(store, name)
    try:
        unit = qs.load(unit_id)
    except (KeyError, ValueError):
        return {"ok": False, "why": "unit not found"}

    root = qs.root / unit_id
    read_errors: list[str] = []

    def json_file(filename: str, limit: int = 1024 * 1024):
        path = root / filename
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            read_errors.append(f"{filename}: {type(exc).__name__}")
            return None
        if len(raw) > limit:
            read_errors.append(f"{filename}: exceeds {limit} bytes")
            return None
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            read_errors.append(f"{filename}: invalid JSON")
            return None
        return value

    def text_file(path: Path, limit: int):
        try:
            with path.open("rb") as fh:
                raw = fh.read(limit + 1)
        except FileNotFoundError:
            return {"text": "", "truncated": False}
        except OSError as exc:
            read_errors.append(f"{path.name}: {type(exc).__name__}")
            return {"text": "", "truncated": False}
        truncated = len(raw) > limit
        return {"text": raw[:limit].decode("utf-8", "replace"),
                "truncated": truncated}

    plan = json_file("phase1_plan.json")
    subdivision = json_file("phase4_subdivision.json")
    runs = json_file("task_runs.json") or {"tasks": {}}
    if not isinstance(runs, dict) or not isinstance(runs.get("tasks"), dict):
        read_errors.append("task_runs.json: invalid task map")
        runs = {"tasks": {}}

    feedback, feedback_truncated = _unit_feedback_rows(root, json_file, read_errors)
    events, events_truncated = _unit_events(root, unit_id, read_errors)
    interventions, interventions_truncated = _unit_interventions(
        root, unit_id, read_errors)
    session_file = read_json(store.dir(name) / "sessions.json", {}) or {}
    unit_sessions = decorate_sessions(
        store, name, _unit_session_rows(session_file, unit_id, unit))

    phase_feedback_files = sorted(root.glob("*_feedback.txt"))
    return {
        "ok": True,
        "unit": unit.to_dict(),
        "plan": plan if isinstance(plan, dict) else None,
        # C4 项目结构树决策：children + aspects 覆盖矩阵，供控制台/外部投影审计。
        "subdivision": subdivision if isinstance(subdivision, dict) else None,
        "task_runs": runs.get("tasks", {}),
        "task_feedback": feedback,
        "task_feedback_truncated": feedback_truncated,
        "phase_feedback": {
            path.name: text_file(path, 12000)
            for path in phase_feedback_files[:20]
            if not path.is_symlink() and path.is_file()
        },
        "phase_feedback_truncated": len(phase_feedback_files) > 20,
        "knowledge": text_file(root / "phase1_knowledge.md", 12000),
        "deliverable": text_file(root / "phase2_deliverable.md", 24000),
        "events": events,
        "events_truncated": events_truncated,
        "interventions": interventions,
        "interventions_truncated": interventions_truncated,
        # 未决议升级（open）供控制台决议按钮：expected_rev/epoch 取
        # unit 本体（to_dict），这里只给决议所需的 id/cause/status。
        "escalations": qs.list_escalations(unit_id),
        "sessions": unit_sessions,
        "read_errors": read_errors,
    }


# ── 按主题的真实拓扑与会话记录 ──────────────────────────────
_TOPIC_PHASE_ORDER = (
    "received", "tagged", "discovering", "planning", "dispatched",
    "running", "assembling", "merging", "final_review", "closed")


def _tg_phase_path(t, order: dict) -> list:
    """按轮次计数与当前相位推导真实走过的阶段路径，并补失败相位。"""
    path = [p for p in sorted(order, key=order.get)
            if int((t.rounds or {}).get(p, 0)) > 0 or p == t.phase]
    if t.failed_at_phase and t.failed_at_phase not in path:
        path.append(t.failed_at_phase)
    return path


def _tg_merge_agents(wss) -> dict:
    """同一 agent 角色的多个部分归并成一个节点（parts/states/rounds/model）。"""
    agents: dict[str, dict] = {}
    for w in wss:
        a = agents.setdefault(w.agent, {
            "agent": w.agent, "parts": [], "states": {}, "rounds": 0,
            "model": ""})
        a["parts"].append(w.id)
        a["states"][w.id] = w.state
        a["rounds"] += int(w.rounds or 0)
        a["model"] = a["model"] or (w.model or "")
    return agents


def _tg_reviews(store: TopicStore, name: str) -> dict:
    """从 events.jsonl 汇总每个 gate 的审查次数、结局与最近缺陷。"""
    reviews: dict[str, dict] = {}
    p = store.dir(name) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:  # noqa: swallow（写了一半的坏行跳过：同文件其余事件照读；丢一条事件只影响拓扑页的一格显示，不判任何状态）
            continue
        ev = str(e.get("event") or "")
        if not ev.endswith(".review"):
            continue
        gate = ev[:-len(".review")]
        r = reviews.setdefault(gate, {"gate": gate, "count": 0,
                                    "last_outcome": "", "last_defects": []})
        r["count"] += 1
        r["last_outcome"] = str(e.get("outcome") or "")
        r["last_defects"] = [str(x)[:80]
                             for x in (e.get("defects") or [])[:2]]
    return reviews


def topic_graph(store: TopicStore, name: str) -> dict:
    """一条 topic 的**真实运行拓扑**——它实际经过了什么、谁在干活。

    用户要求拓扑"是活的、真实的、按 topic 的"：搜索型任务可能根本没有
    执行者（workstream 全是 explorer），有的部分被打回过三次。这些只能
    从账本重建，不能画预设流程图：
      · 阶段路径 = rounds 里有计数的阶段（真的跑过）+ 当前阶段；
      · agent    = workstreams.json 里真实的角色与状态；
      · 审查环   = events 里真实发生的 {gate}.review（审了几轮、结局）；
      · 会话     = sessions.json 的真实会话槽。
    """
    from agent_stack.flow import intervention as IV

    t = store.load(name)
    wss = store.load_workstreams(name)
    order = {p: i for i, p in enumerate(_TOPIC_PHASE_ORDER)}
    path = _tg_phase_path(t, order)
    agents = _tg_merge_agents(wss)
    reviews = _tg_reviews(store, name)

    return {
        "name": name, "goal": t.goal, "phase": t.phase,
        "origin": t.tag.origin, "priority": t.priority,
        "queue_boost": t.queue_boost,
        "path": path, "agents": list(agents.values()),
        "workstreams": [w.to_dict() for w in wss],
        "reviews": list(reviews.values()),
        "sessions": decorate_sessions(store, name, sessions(store, name)),
        "interventions": IV.summary(store, name),
    }


def _transcript_reply(store: TopicStore, name: str, key: str, *,
                      limit: int, offset: int,
                      session_id: str = "", seq: int = 0,
                      total: int = 0) -> dict | None:
    """Hermes 会话库读不到时的回退：系统自己的转录账本。

    HTTP / mailbox 驱动没有 Hermes state.db；CLI 换引擎后也可能没有。
    转录层与运行时无关，控制台必须能从这里读到同一段对话，而不是空白。
    `session_id` 非空时只取该会话的轮次（槽位里换过人就按选中那条会话过滤）。
    """
    from agent_stack.store import transcripts as TR
    rows = TR.messages(store.root, name, key,
                       session_id=session_id or None)
    if not rows:
        return None
    hard = max(1, min(int(limit or 80), 2000))
    offset = max(0, int(offset or 0))
    end = max(0, len(rows) - offset)
    start = max(0, end - hard)
    shown = rows[start:end]
    return {"ok": True, "source": "transcript", "key": key,
            "session_id": session_id, "seq": seq,
            "total": total or 1,
            "count": len(rows), "returned": len(shown),
            "truncated": start > 0, "has_more": start > 0,
            "next_offset": offset + len(shown), "offset": offset,
            "content_truncated": 0, "messages": shown}


def _sm_query_db(db: str, sid: str, cap: int, hard: int, offset: int):
    """只读查询一个会话库的计数与当前分页。

    返回 (found, rows, total, content_truncated, offset)；库打不开或查询
    失败时 found=False 且保留已取得的计数（与原逐库兜底行为一致）。
    """
    import sqlite3

    total = 0
    content_truncated = 0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:  # noqa: swallow（这个库打不开换下一个）
        return False, [], total, content_truncated, offset
    try:
        counted = con.execute(
            "select count(*), coalesce(sum(case when length(coalesce(content,'')) > ?"
            " then 1 else 0 end),0) from messages where session_id = ?",
            (cap, sid)).fetchone()
        total = int(counted[0] or 0)
        content_truncated = int(counted[1] or 0)
        if not total:
            return False, [], total, content_truncated, offset
        offset = min(offset, total)
        end = total - offset
        start = max(0, end - hard)
        got = con.execute(
            "select role, coalesce(tool_name,''), substr(coalesce(content,''),1,?),"
            " timestamp, case when length(coalesce(content,'')) > ? then 1 else 0 end"
            " from messages where session_id = ? order by timestamp"
            " limit ? offset ?", (cap, cap, sid, end - start, start)).fetchall()
        rows = [{"role": r[0], "tool": r[1], "content": str(r[2]),
                 "ts": r[3], **({"content_truncated": True} if r[4] else {})}
                for r in got]
        return True, rows, total, content_truncated, offset
    except sqlite3.Error:  # noqa: swallow（schema 不合/被锁：换下一个库）
        return False, [], total, content_truncated, offset
    finally:
        con.close()


def _session_messages_core(store: TopicStore, name: str, key: str,
                           seq: int = -1, limit: int = 80,
                           full: bool = False, offset: int = 0) -> dict:
    """某条会话槽的**具体对话记录**（读 Hermes 会话库，只读）。

    "点进去能看到具体会话记录"落在这一格：sessions.json 只记 id 与条数，
    这里按槽位取会话 id，再从 messages 表把角色/工具/内容读成结构化行。
    seq=-1 取当前会话；库读不到返回 error，不编内容。

    `full=True` 供项目树的会话抽屉使用：不按默认 80 条截尾，正文上限放宽到
    16000 字符；SQL 只取当前分页窗口，避免把整个会话库先读进内存。返回里带
    `returned / count / truncated / content_truncated`，界面必须如实说出来。
    """
    import sqlite3

    from agent_stack.ports import session as PSESSION

    hist = PSESSION.as_session_store(store).history(name, key)
    if not hist:
        fallback = _transcript_reply(store, name, key, limit=limit,
                                     offset=offset)
        if fallback is not None:
            return fallback
        return {"ok": False, "why": "该槽位还没有会话"}
    idx = len(hist) - 1 if seq < 0 else max(0, min(int(seq), len(hist) - 1))
    entry = hist[idx]
    sid = str(entry.get("id") or "")
    if not sid:
        return {"ok": False, "why": "会话 id 缺失"}
    cap = 16000 if full else 4000
    hard = max(1, min(int(limit or 80), 2000))
    offset = max(0, int(offset or 0))
    rows: list[dict] = []
    total = 0
    content_truncated = 0
    found = False
    for db in PSESSION.default_dbs():
        found, rows, total, content_truncated, offset = _sm_query_db(
            db, sid, cap, hard, offset)
        if found:
            break
    if not found:
        fallback = _transcript_reply(store, name, key, limit=limit,
                                     offset=offset, session_id=sid, seq=idx,
                                     total=len(hist))
        if fallback is not None:
            return fallback
        return {"ok": False, "why": f"会话 {sid} 在会话库里读不到（可能被清理）"}
    shown = rows
    return {"ok": True, "key": key, "session_id": sid, "seq": idx,
            "total": len(hist), "count": total, "returned": len(shown),
            "truncated": offset + len(shown) < total, "has_more": offset + len(shown) < total,
            "next_offset": offset + len(shown), "offset": offset,
            "content_truncated": content_truncated,
            "messages": shown}


def session_messages(store: TopicStore, name: str, key: str,
                     seq: int = -1, limit: int = 80,
                     full: bool = False, offset: int = 0) -> dict:
    """会话消息 + 这条会话的 agent 卡片（状态/标题/摘要，界面页头用）。"""
    res = _session_messages_core(store, name, key, seq=seq, limit=limit,
                                 full=full, offset=offset)
    if isinstance(res, dict) and res.get("ok"):
        try:
            card = session_card(store, name, key,
                                session_id=str(res.get("session_id") or ""))
        except Exception:  # noqa: BLE001  # noqa: swallow（卡片只是页头装饰：派生失败不带 card，消息本身照常返回）
            card = None
        if card:
            res = {**res, "card": card}
    return res


# ── 架构 ────────────────────────────────────────────────────
def _arch_layer(d: str, src: Path) -> dict:
    """扫描单个架构层目录：文件数、行数、跳过数与行数最多的模块。"""
    p = src / d
    files = sorted(p.rglob("*.py")) if p.is_dir() else []
    loc = 0
    skipped = 0
    mods = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            # 单个文件读不到就跳过它，但要把数量报出来：`files` 统计的
            # 是存在的文件，`lines` 只算读到的部分，两者差多少这里看得见。
            skipped += 1
            continue
        loc += text.count("\n") + 1
        mods.append({"name": f.stem, "rel": f.relative_to(src).as_posix(),
                     "lines": text.count("\n") + 1})
    return {
        "name": d, "desc": LAYER_DESC.get(d, ""),
        "files": len(files), "lines": loc, "skipped": skipped,
        "modules": sorted(mods, key=lambda x: -x["lines"])[:24],
    }


def _arch_edges(src: Path):
    """解析全部源码的真实 import，统计跨层依赖边与解析失败文件数。"""
    edges: dict[str, int] = {}
    parse_failed = 0
    for f in src.rglob("*.py"):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            # 解析不了的文件跳过：架构边给人看全貌，不是编译器；
            # 但计数要留着——边少了一整层往往就是这个文件出问题了。
            parse_failed += 1
            continue
        me = f.relative_to(src).parts[0]
        for n in ast.walk(tree):
            mod = ""
            if isinstance(n, ast.ImportFrom) and n.module:
                mod = n.module
            elif isinstance(n, ast.Import):
                mod = n.names[0].name if n.names else ""
            if not mod.startswith("agent_stack."):
                continue
            other = mod.split(".")[1]
            if other in LAYERS and other != me:
                key = f"{me}→{other}"
                edges[key] = edges.get(key, 0) + 1
    return edges, parse_failed


def _arch_roles() -> list:
    """列出 roles/ 下真正可派的 agent（ROLE_FILE 键），跳过机制角色。"""
    roles = []
    rdir = _stack() / "roles"
    if rdir.is_dir():
        for f in sorted(rdir.glob("*.md")):
            # 只列**真正的 agent**（ROLE_FILE 的键）。handoff / scribe
            # 仍是 roles/*.md 文件，但它们是程序机制/历史角色，不是
            # 可派 agent；放进架构角色区会让用户以为系统有 8 个 agent
            # 在项目里并行。
            if f.stem not in ROLE_FILE:
                continue
            roles.append({"role": f.stem,
                          "desc": ROLE_FILE.get(f.stem, ""),
                          "lines": f.read_text(
                              encoding="utf-8", errors="replace").count("\n") + 1})
    return roles


def _load_architecture() -> dict:
    """汇总分层规模、真实 import 边、角色、服务与入口点。"""
    src = _stack() / "src" / "agent_stack"
    layers = [_arch_layer(d, src) for d in LAYERS]
    edges, parse_failed = _arch_edges(src)
    roles = _arch_roles()
    return {
        "layers": layers, "edges": edges, "roles": roles,
        "services": [{"role": k, "desc": v}
                     for k, v in SERVICE_FILE.items()],
        "parse_failed": parse_failed,
        "entrypoints": [{"path": p, "desc": d} for p, d in ENTRYPOINTS],
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def architecture(*, refresh: bool = False) -> dict:
    if refresh:
        _TTL.pop("arch", None)
    return _cached("arch", 120.0, _load_architecture)


# ── 设置 ────────────────────────────────────────────────────
def settings() -> dict:
    from agent_stack import limits as L
    audit = []
    audit_error = ""
    try:
        for ln in L.AUDIT_LOG.read_text(encoding="utf-8").splitlines()[-12:]:
            try:
                audit.append(json.loads(ln))
            except ValueError:  # noqa: swallow（坏行跳过，其余审计照样列出来）
                continue
    except FileNotFoundError:  # noqa: swallow（从没改过限额：文件不存在 = 空审计，不是读失败）
        # 从没改过限额：确实没有这个文件 = 空审计，不是读失败（设置页显示
        # "还没有改动"，不该在全新机器上挂一条红字）。
        pass
    except OSError as exc:
        # 文件在但读不了（权限、盘坏、路径被目录占用）：空列表和读失败必须
        # 分得开——否则设置页会说"没有改动记录"，而真相是"打不开"。
        audit_error = f"{type(exc).__name__}: {exc}"
    return {
        "ok": True,
        "mode": L.load().get("mode", "?"),
        "saved_at": L.load().get("_saved_at", ""),
        "schema": L.schema_for_ui(),
        "presets": {k: v.get("desc", "") for k, v in L.PRESETS.items()},
        "audit": audit,
        "audit_error": audit_error,
    }
