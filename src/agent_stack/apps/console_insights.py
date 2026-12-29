"""控制台时间线 / 追踪 / 指标数据层（自 apps/console.py 拆出）。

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
    _cached,
    _device,
    _stack,
    units,
)
from agent_stack.apps.console_delivery import (
    _dlv,
    _tail_lines,
    events,
    sessions,
    topic_detail,
    topic_graph,
    topics,
)
from agent_stack import __version__ as _VERSION
from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.runtime.paths import hermes_dir, home, life_dir, stack_root
from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore
from agent_stack.apps.needs_human import needs_human as _needs_human
from agent_stack.apps.console_blackboard import blackboard_state


#: 事件人话标题（2026-11-22 网页端适配）：容器链新增机制的账本事件在
#: 时间线上出中文，不再让人读原始事件名。不在表里的事件按原名透出
#: （新机制上线即自动可见，映射是锦上添花不是门槛）。
EVENT_TITLES = {
    "unit.deliverable.collected": "交付包已收集",
    "unit.deliverable.collect_failed": "交付包收集失败",
    "unit.iteration.directed": "人工迭代指令（再调一轮）",
    "unit.iteration.read_failed": "迭代指令读取失败",
    "unit.rework.rebuttal": "申辩提交",
    "unit.rework.rebuttal.accepted": "申辩成立（缺陷撤回）",
    "unit.rework.forced": "僵局强制裁决",
    "unit.acceptance.strength": "验收强度分级",
    "unit.expand.depth_capped": "深度到顶，超深子容器被裁",
    "unit.route.conflict": "路由重入冲突",
    "unit.route.error": "容器路由异常",
    "research.worktree.infra": "探索工作树基建异常",
    "unit.quarantined": "容器隔离",
    "unit.supplement.dispatch": "补充研究派发",
    "unit.supplement.check.rejected": "补充研究被拒",
    "unit.supplement.re-explore": "补充研究重探",
    "unit.ws.rescued": "叶子抢救（重置为直接执行）",
    "unit.ws.blocked": "叶子阻塞",
    "unit.research.promoted": "探索结论晋升",
    "unit.explorer.rejected": "探索结论被拒",
    "unit.explorer.run_failed": "探索会话失败",
    "unit.explorer.cancelled": "探索明示取消",
    "acceptance.strength": "规划验收强度分级",
    "intervention.injected": "人工意见注入",
    "unit.intervention.requested": "Quad 人工暂停请求",
    "unit.intervention.paused": "Quad Unit 已到安全点暂停",
    "unit.intervention.resumed": "Quad Unit 已恢复",
    "unit.intervention.retired": "Quad 旧子树已退休",
    "unit.intervention.error": "Quad 人工干预失败",
    # Quad 主循环里每一轮都会写的事件（此前在追踪页只能看到原始事件名）。
    "unit.phase": "Unit 相位切换",
    "unit.step": "Unit 推进一轮",
    "unit.task.completed": "task 完成",
    "unit.task.failed": "task 失败",
    "unit.task.infra": "task 基建失败",
    "unit.children": "拆出子 Unit",
    "unit.children.integrated": "子交付已集成",
    "unit.completed": "Unit 完成",
    "unit.failed": "Unit 失败",
    "unit.wakeup": "Unit 被唤醒",
    "unit.handoff": "上下文交接",
    "unit.budget.reserve": "预算预留",
    "unit.budget.suspended": "预算暂停",
    "unit.infra": "基建连续失败",
    "unit.infra.suspended": "基建熔断暂停",
    "unit.error": "Unit 异常",
    "unit.dependency.failed": "依赖的 Unit 失败",
    "unit.child.failed": "子 Unit 失败",
    "unit.rework.scheduled": "安排返工",
    "unit.rework.targeted": "F1 定向重开子 Unit",
    "unit.rework.target_rejected": "F1 定向目标不安全，未自动重开",
    "unit.rework.target_conflict": "定向返工 CAS 冲突",
    "unit.rework.commit_conflict": "定向返工部分提交冲突，需人工核对",
    "unit.rework.abandoned": "定向返工计划作废（尚无 Unit 提交）",
    "unit.rework.recovery_error": "定向返工恢复异常",
    "unit.plan.corrupt": "计划损坏",
    "unit.capacity.probe_fallback": "准入探活回退",
    "unit.escalation.recovery_error": "升级恢复异常",
}


def _event_title(event: str) -> str:
    return EVENT_TITLES.get(str(event), str(event))


def _event_detail(e: dict) -> str:
    """事件 payload 的紧凑人话 detail（挑有信息量的键，不倒 JSON）。"""
    keys = ("why", "reason", "outcome", "note", "issue", "round", "files",
            "dir", "unit", "ws", "by", "count", "from", "to", "violations",
            "failed", "weak", "prompt", "scope", "target", "task_id",
            "phase", "gate", "status", "mode", "streak", "target_unit")
    parts = []
    for k in keys:
        v = e.get(k)
        if v in (None, "", [], {}):
            continue
        parts.append(f"{k}={str(v)[:80]}")
    return "；".join(parts)[:200]


def _tl_event_row(e: dict) -> dict:
    """事件账的一条时间线行。"""
    ev = str(e.get("event") or e.get("kind") or "")
    return {"ts": str(e.get("ts") or ""), "kind": "event",
            "title": _event_title(ev),
            "detail": _event_detail(e) or ev}


def _tl_session_row(x: dict) -> dict:
    """会话账的一条时间线行。"""
    return {"ts": str(x.get("started_at") or x.get("at") or ""),
            "kind": "session",
            "title": f"会话：{x.get('role', '?')}（{x.get('key') or ''}）",
            "detail": f"model={x.get('model') or '?'} "
                      f"state={x.get('state') or '?'}"}


def _tl_intervene_row(x: dict) -> dict:
    """人工介入流水的一条时间线行。"""
    return {"ts": str(x.get("created_at") or ""), "kind": "intervene",
            "title": f"人工介入（{x.get('scope', '?')}）",
            "detail": str(x.get("prompt") or "")[:160]}


def _tl_report_rows(name: str) -> list:
    """life/reports 下该 topic 的交付报告文件行（按 mtime 排序由外层统一做）。"""
    import time as _time

    rp = life_dir() / "reports"
    rows = []
    if rp.exists():
        for f in sorted(rp.glob(f"{name}-*.md")):
            rows.append({"ts": _time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime)),
                "kind": "report", "title": "交付报告", "detail": f.name})
    return rows


def topic_timeline(store: TopicStore, name: str, *, limit: int = 400) -> dict:
    """这条 topic 从立项到此刻干过的每一件事（四路账本合并，只读）。

    事件账 events.jsonl（每一步）、会话账 sessions.json（谁跑了多久）、
    介入流水 interventions/*.json（人说过什么、送到没有）、交付报告
    ~/life/reports/<topic>-*.md；挂在 Epic 下的再把切片立项行并入。
    按 ts 升序，每条 {ts, kind, title, detail}——kind 决定前端图标。
    事件标题走 EVENT_TITLES 人话映射（2026-11-22 网页端适配）。
    """
    rows: list[dict] = []
    rows.extend(_tl_event_row(e) for e in events(store, name, limit=600))
    rows.extend(_tl_session_row(x) for x in sessions(store, name))
    iv = (topic_detail(store, name).get("interventions") or {}).get("items") or []
    rows.extend(_tl_intervene_row(x) for x in iv)
    rows.extend(_tl_report_rows(name))
    rows = [r for r in rows if r["ts"]]
    rows.sort(key=lambda x: x["ts"])
    return {"topic": name, "count": len(rows), "timeline": rows[-limit:]}


class _TraceCollector:
    """用于 topic_trace 的账本收集器，把各来源收集逻辑从主函数拆出。"""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.seen: set[tuple] = set()

    def add(self, ts, source: str, unit_id: str, kind: str, title: str,
            detail: str) -> None:
        stamp = str(ts or "")[:32]
        if not stamp:
            return
        row = {"ts": stamp, "source": source, "unit_id": str(unit_id or "")[:80],
               "kind": str(kind or "")[:80], "title": str(title or "")[:160],
               "detail": str(detail or "")[:320]}
        key = (row["ts"], row["source"], row["unit_id"], row["title"], row["detail"])
        if key in self.seen:
            return
        self.seen.add(key)
        self.rows.append(row)

    def add_topic_events(self, store: TopicStore, name: str) -> None:
        for e in events(store, name, limit=4000):
            ev = str(e.get("event") or e.get("kind") or "")
            self.add(e.get("ts"), "topic",
                     str(e.get("unit") or e.get("unit_id") or ""),
                     ev, _event_title(ev), _event_detail(e) or ev)

    def add_unit_events(self, unit_dirs: list) -> None:
        for d in unit_dirs:
            if d.name.startswith("."):
                continue
            try:
                lines = _tail_lines(d / "events.jsonl", 500)
            except OSError:  # noqa: swallow（该 Unit 还没事件文件：正常空态）
                continue
            for ln in lines:
                try:
                    e = json.loads(ln)
                except ValueError:  # noqa: swallow（坏行跳过：同文件其它事件照读）
                    continue
                if not isinstance(e, dict):
                    continue
                ev = str(e.get("event") or "")
                self.add(e.get("ts"), "unit", d.name, ev, _event_title(ev),
                         _event_detail(e) or ev)

    def add_sessions(self, store: TopicStore, name: str) -> None:
        sf = read_json(store.dir(name) / "sessions.json", {}) or {}
        slots = sf.get("sessions") if isinstance(sf.get("sessions"), dict) else {}
        for key, hist in slots.items():
            key = str(key)
            parts = key.split(":")
            unit_id = (parts[1] if len(parts) >= 3
                       and parts[0] not in ("planner", "checker", "assembler")
                       else "")
            for h in [x for x in (hist or []) if isinstance(x, dict)][-40:]:
                self.add(h.get("at"), "session", unit_id, "session",
                         f"会话：{parts[-1] or parts[0]}",
                         f"key={key} model={h.get('model') or '?'} "
                         f"note={h.get('note') or '?'}")

    def add_interventions(self, store: TopicStore, name: str,
                          nodes, unit_dirs: list) -> None:
        iv_dir = store.dir(name) / "interventions"
        try:
            iv_files = sorted(iv_dir.glob("*.json")) if iv_dir.is_dir() else []
        except OSError:  # noqa: swallow（介入目录读不到：追踪少一类来源）
            iv_files = []
        for p in iv_files:
            req = read_json(p, {}) or {}
            self.add(req.get("created_at") or req.get("at"), "human", "",
                     "intervention",
                     f"人工介入（{req.get('scope') or 'topic'}）",
                     str(req.get("prompt") or req.get("instruction") or "")[:200])
        if nodes.is_dir() and not nodes.is_symlink():
            for d in unit_dirs:
                try:
                    reqs = sorted((d / "interventions").glob("*/request.json"))
                except OSError:  # noqa: swallow（该 Unit 介入目录读不到，跳过）
                    continue
                for p in reqs:
                    req = read_json(p, {}) or {}
                    self.add(req.get("created_at"), "human", d.name,
                             "intervention",
                             f"Quad 介入：{req.get('status') or 'open'}",
                             str(req.get("instruction") or "")[:200])

    def add_transcripts(self, store: TopicStore, name: str) -> None:
        tr = store.dir(name) / "transcripts"
        try:
            tr_files = sorted(tr.glob("*.jsonl")) if tr.is_dir() else []
        except OSError:  # noqa: swallow（转录目录读不到：追踪少一类来源）
            tr_files = []
        for p in tr_files[:80]:
            try:
                tail = _tail_lines(p, 1)
            except OSError:  # noqa: swallow（转录文件刚被删/没权限：跳过这一个槽）
                continue
            if not tail:
                continue
            try:
                row = json.loads(tail[0])
            except ValueError:  # noqa: swallow（最后一行写了一半：这条转录不参与追踪）
                continue
            if not isinstance(row, dict):
                continue
            self.add(row.get("at"), "transcript", "", "transcript",
                     f"转录：{row.get('role') or p.stem}",
                     f"model={row.get('model') or '?'} rc={row.get('rc')} "
                     f"driver={row.get('driver') or '?'}")

    def add_delivery(self, name: str) -> None:
        try:
            from agent_stack.store import delivery_outbox as OUT
            for row in OUT.list(topic=name, limit=200):
                self.add(row.get("created_at"), "delivery", "", "outbox",
                         f"外部回执：{row.get('state') or '?'}",
                         f"outcome={row.get('outcome') or '?'} "
                         f"attempts={row.get('attempts')} "
                         f"{row.get('last_error') or ''}")
        except Exception:  # noqa: BLE001  # noqa: swallow（回执箱读不到：追踪少一类来源，不影响其它时间轴）
            pass
        try:
            man = _dlv().load_manifest(name)
        except Exception:  # noqa: BLE001  # noqa: swallow（交付清单读不到：跳过收口行）
            man = None
        if isinstance(man, dict):
            self.add(man.get("collected_at"), "delivery", "", "collected",
                     "交付包已收集",
                     f"{len(man.get('files') or [])} 个文件 → {man.get('dir') or ''}")


def topic_trace(store: TopicStore, name: str, *, limit: int = 1200) -> dict:
    """一条主题的深度追踪：把所有账本按时间合并成一条可排查时间轴。

    与 `topic_timeline` 的分工：timeline 是"做过什么"的摘要（事件 + 会话 +
    介入 + 报告）；trace 是排障用的全来源合并，额外并进 Quad Unit 自己的
    `nodes/*/events.jsonl`、每轮转录的最后一条、外部回执与交付收口。
    前端按 source 过滤，点一行就能看到具体账本；这里不推断、不补写，
    没有时间戳的行直接不要。
    """
    if not store.exists(name):
        return {"ok": False, "why": "topic not found"}
    t = store.load(name)
    collector = _TraceCollector()
    nodes = store.dir(name) / "nodes"
    unit_dirs: list = []
    if nodes.is_dir() and not nodes.is_symlink():
        try:
            unit_dirs = sorted(p for p in nodes.iterdir()
                               if p.is_dir() and not p.is_symlink())
        except OSError:  # noqa: swallow（nodes 目录读不到：追踪少 Unit 事件，主题事件照常）
            unit_dirs = []
    collector.add_topic_events(store, name)
    collector.add_unit_events(unit_dirs)
    collector.add_sessions(store, name)
    collector.add_interventions(store, name, nodes, unit_dirs)
    collector.add_transcripts(store, name)
    collector.add_delivery(name)
    rows = collector.rows
    rows.sort(key=lambda r: (r["ts"], r["source"], r["unit_id"]))
    total = len(rows)
    kept = rows[-max(1, int(limit)):]
    sources: dict[str, int] = {}
    for r in kept:
        sources[r["source"]] = sources.get(r["source"], 0) + 1
    return {"ok": True, "topic": name, "goal": t.goal, "phase": t.phase,
            "engine_version": t.engine_version, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total": total, "count": len(kept), "truncated": total > len(kept),
            "sources": sources, "rows": kept}


def topic_topology(store: TopicStore, name: str) -> dict:
    """工作流拓扑：阶段路径 + 依赖分波（节点=工作流，边=depends_on）+ Epic 切片链。

    分波复用 plan_check.schedule 的同一套判定（同波写集不相交、依赖严格早于
    本波）——页面画的就是引擎真用的排序，不是另编一份。
    """
    g = topic_graph(store, name)
    wss = store.load_workstreams(name)
    tasks = [w.to_dict() for w in wss]
    try:
        from agent_stack.flow import plan_check
        waves = plan_check.schedule([dict(t) for t in tasks])
        wave_of = {w["id"]: i for i, wave in enumerate(waves) for w in wave}
    except Exception:  # noqa: swallow（分波失败退回单波：拓扑少分层，不改任何状态）
        wave_of = {w["id"]: 0 for w in tasks}
    edges = [{"src": str(d), "dst": w["id"]}
             for w in tasks for d in (w.get("depends_on") or [])]
    epic = None  # epic 已退役（2026-11-19）：键位保留，恒空。
    # 统一任务图的根节点与祖先链（v6.2 口径：分解前后同图）。回放区与
    # 拓扑 tab 共用这一份形状——两处各算一遍迟早给出不一致的说法。
    anc: list[dict] = []
    # epic 已退役（2026-11-19）：祖先链恒空（anc 由容器链自己填）。
    # 每个工作流的检查者小循环（execute.review target=<id>）：判过几次、
    # 最近结局。节点上的徽标数据——"检查者通过后才交给下一棒"是引擎的
    # 依赖闸语义（passed，不是 done），图上把这个循环画出来。
    rev_of: dict[str, dict] = {}
    for e in events(store, name, limit=800):
        ev = str(e.get("event") or "")
        if not ev.endswith(".review"):
            continue
        tgt = str(e.get("target") or "")
        if not tgt:
            continue
        r = rev_of.setdefault(tgt, {"count": 0, "last": ""})
        r["count"] += 1
        r["last"] = str(e.get("outcome") or "")
    return {"name": name, "phase": g.get("phase"), "path": g.get("path"),
            "waves": wave_of, "edges": edges, "epic": epic,
            "root": _task_root(store, name), "ancestors": anc,
            "nodes": [{"id": w["id"], "label": w["part"], "agent": w["agent"],
                       "state": w["state"], "wave": wave_of.get(w["id"], 0),
                       "rounds": w.get("rounds", 0),
                       "depends_on": list(w.get("depends_on") or []),
                       "model": w.get("model") or "",
                       "rev": rev_of.get(w["id"])}
                      for w in tasks]}


def _task_progress(wss) -> dict:
    """工作流的总数与各状态计数。"""
    return {
        "total": len(wss),
        "succeeded": sum(1 for w in wss if w.ok),
        "running": sum(1 for w in wss if w.state == "running"),
        "pending": sum(1 for w in wss if w.state == "pending"),
        "blocked": sum(1 for w in wss if w.state in ("blocked", "stalled")),
    }


def _task_root_tfields(t) -> dict:
    """根节点的 topic 标量字段；t 缺失时给全 None/空默认。"""
    if t is None:
        return {
            "goal": "", "phase": None, "origin": None, "priority": 0,
            "updated_at": None, "rounds": {}, "paused_by": None,
            "failed_at_phase": None, "closed_reason": None}
    return {
        "goal": t.goal[:120],
        "phase": t.phase,
        "origin": t.tag.origin,
        "priority": t.priority,
        "updated_at": t.updated_at,
        "rounds": t.rounds,
        "paused_by": t.paused_by,
        "failed_at_phase": t.failed_at_phase,
        "closed_reason": t.closed_reason,
    }


def _task_root(store: TopicStore, name: str) -> dict:
    """一张任务拓扑的根节点：目标、阶段、真实进度。全部来自账本。"""
    from agent_stack.flow import intervention as IV
    t = next((x for x in store.list() if x.name == name), None)
    wss = store.load_workstreams(name)
    ivs = IV.summary(store, name)
    return {
        "id": name,
        **_task_root_tfields(t),
        "progress": _task_progress(wss),
        "interventions_pending": ivs.get("pending", 0),
    }


def tasks_topology(store: TopicStore | None = None, *, limit: int = 40) -> dict:
    """每个任务一张拓扑（拓扑 tab 的数据层，2026-11-07 口径）。

    为什么按任务出图而不是一张全系统大图：系统流水线回答的是"流程长什么样"，
    回答不了"**我的任务**现在到哪了"。任务拓扑是活的：
    立项未分解时只有根节点（带真实阶段与进度）；planner 切片后工作流长在
    **同一张图**里（依赖分波）；epic 认领的切片把 epic→里程碑链挂在祖先位。
    分解前后不换图——图是随任务长出来的，不是两个视图各画各的。

    顺序 = epic 优先，再按"值得看"排：在飞的相位在前（priority/更新时间），
    paused、failed 次之，closed 收尾；legacy 不进（那是历史账本不是任务）。
    """
    store = store or TopicStore()
    tasks: list[dict] = []

    # ② Topic 层：活着的在前，closed 收尾，legacy 不进
    def _rank(ph: str | None) -> int:
        if ph in ("running", "assembling", "merging", "final_review",
                  "dispatched", "planning", "discovering"):
            return 0
        if ph in ("received", "tagged"):
            return 1
        if ph == "paused":
            return 2
        if ph == "failed":
            return 3
        return 4

    try:
        rows = [t for t in topics(store, limit=200) if t["phase"] != "legacy"]
        rows.sort(key=lambda x: (_rank(x["phase"]), -int(x.get("priority") or 0),
                                 x.get("updated_at") or ""))
        for t in rows[:limit]:
            name = t["name"]
            tt = topic_topology(store, name)   # root/ancestors 已在单条里
            tt["kind"] = "topic"
            tasks.append(tt)
    except Exception as exc:  # noqa: swallow（topic 层读不到：epic 图照常出）
        tasks.append({"kind": "topic-error", "name": "", "root": {}, "nodes": [],
                      "edges": [], "waves": {}, "why": f"{type(exc).__name__}: {exc}"[:80]})

    return {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "tasks": tasks}


# ── 全系统诊断（只读）───────────────────────────────────────
def diagnostics(store: TopicStore | None = None) -> dict:
    """体检快照：检查项 + 证据 + 每主题审计行。

    逻辑住在 `apps/diagnostics.py`（独立可测），这里只做控制台入口的薄转发。
    这样 HTTP 处理器仍然只有"鉴权/解析/序列化"三件事。
    """
    from agent_stack.apps import diagnostics as DIAG
    return DIAG.snapshot(store)


# ── 指标导出 ────────────────────────────────────────────────
#: `_VERSION` 直接取自 `agent_stack.__version__`（与 pyproject.toml 单一事实源
#: 一致）；test_metrics 仍钉住它与 pyproject 不漂移。


def _metrics_device(out: list[str], emit) -> None:
    d = _device()
    if d.get("mem_avail_mb") is not None:
        emit("agent_stack_memory_available_kb", "memory available (KB)",
             [({}, d["mem_avail_mb"] * 1024)])
    try:
        import shutil
        du = shutil.disk_usage(_stack())
        emit("agent_stack_disk_free_bytes", "disk free on the stack filesystem",
             [({}, du.free)])
    except OSError:  # noqa: swallow（挂载点消失：少一节，不写 0 冒充可用）
        pass
    try:
        from agent_stack.ports import process as PPROC
        la = PPROC.loadavg()
        if la is not None:
            emit("agent_stack_load1", "1-minute load average", [({}, float(la[0]))])
    except Exception:  # noqa: BLE001  # noqa: swallow（无 loadavg 的平台/读不到：少一节）
        pass


def _metrics_backup(out: list[str], emit) -> None:
    try:
        root = home() / "backups" / "auto"
        subs = sorted((p for p in root.iterdir() if p.is_dir()), reverse=True) \
            if root.is_dir() else []
        if subs:
            age_h = (time.time() - subs[0].stat().st_mtime) / 3600.0
            emit("agent_stack_backup_age_hours",
                 "hours since the newest local backup", [({}, round(age_h, 2))])
        else:
            out.append("# backup none yet")
    except OSError as exc:  # noqa: swallow（备份目录读不到：少一节）
        out.append(f"# backup unreadable: {type(exc).__name__}: {exc}")


def _metrics_diagnostics(out: list[str], emit) -> None:
    try:
        snap = _cached("diag_snapshot", 30.0, diagnostics)
        counts = snap.get("counts") or {}
        emit("agent_stack_diagnostic_checks", "diagnostic checks by level",
             [({"level": k}, v) for k, v in sorted(counts.items())])
        emit("agent_stack_diagnostic_verdict", "current overall verdict (1 = this one)",
             [({"verdict": snap.get("verdict")}, 1)])
        led = snap.get("ledger") or {}
        emit("agent_stack_data_bad_lines", "bad JSONL lines inside scan window",
             [({"kind": "event"}, led.get("event_bad")),
              ({"kind": "transcript"}, led.get("transcript_bad"))])
        sess = (snap.get("resources") or {}).get("sessions") or {}
        emit("agent_stack_capacity_sessions", "session slots and waiters",
             [({"kind": "active"}, sess.get("active")),
              ({"kind": "budget"}, sess.get("budget")),
              ({"kind": "waiters"}, sess.get("waiters"))])
    except Exception as exc:  # noqa: swallow（体检快照失败：指标少一节，不编 0）
        out.append(f"# diagnostics unreadable: {type(exc).__name__}")


def metrics() -> str:
    """Prometheus 文本格式指标 —— /api/metrics。

    为什么不是又一个 JSON 路由：Grafana / Uptime-Kuma / Prometheus 这些
    现成工具只说 Prometheus 这一种方言，私有 JSON 它们读不了。数据层
    原则不变——每个数字有来源；读不到的整节跳过，**不编 0**
    （"0 个失败"会被读成"一切正常"，缺失才是诚实的）。
    """
    out: list[str] = []

    def emit(name: str, help_text: str,
             rows: list[tuple[dict, object]], *, mtype: str = "gauge") -> None:
        if not rows:
            return
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {mtype}")
        for labels, val in rows:
            if val is None:
                continue
            lab = "".join(f',{k}="{v}"' for k, v in labels.items())
            out.append(f"{name}{{{lab[1:]}}} {val}" if lab else f"{name} {val}")

    # ① 服务存活（来源：统一服务层 services，同 units()）。
    # unknown（后端/总线问不到）跳过该序列——不把"没查到"当成 0（掉线）。
    try:
        rows = []
        for u in (units().get("items") or []):
            state = u.get("active")
            if state == "active":
                val = 1
            elif state in ("inactive", "failed", "deactivating"):
                val = 0
            else:
                continue  # activating/reloading/unknown：不给确定的 0/1
            rows.append(({"unit": u["unit"]}, val))
        emit("agent_stack_service_up",
             "user service active (1) or definitively stopped/failed (0); "
             "unknown states are omitted", rows)
    except Exception as exc:  # noqa: swallow（服务层问不到就少一节，不编 0）
        out.append(f"# service_up unreadable: {type(exc).__name__}")

    # ② topic 阶段分布（来源：topics 账本，同控制台列表页）
    counts: dict[str, int] = {}
    try:
        for t in topics():
            p = t.get("phase") or "unknown"
            counts[p] = counts.get(p, 0) + 1
        emit("agent_stack_topics", "topics by phase",
             [({"phase": p}, n) for p, n in sorted(counts.items())])
    except Exception as exc:  # noqa: swallow（账本读不到就少一节）
        out.append(f"# topics unreadable: {type(exc).__name__}")

    # ③ 待人工（来源：~/life/needs-human.jsonl，同控制台第一屏）
    try:
        emit("agent_stack_needs_human", "entries waiting for a human",
             [({}, _needs_human(limit=1).get("count"))])
    except Exception as exc:  # noqa: swallow（同上）
        out.append(f"# needs_human unreadable: {type(exc).__name__}")

    # ④ 设备（来源：平台资源遥测、shutil.disk_usage）
    _metrics_device(out, emit)

    # ⑤ 备份新鲜度（来源：~/backups/auto/ 最新一份的目录时间戳，同 backup.py）
    _metrics_backup(out, emit)

    # ⑥ 体检与准入（来源：apps/diagnostics，只读；30s 缓存避免采集器每次全盘扫）
    _metrics_diagnostics(out, emit)

    out.append("# TYPE agent_stack_build_info gauge")
    out.append(f'agent_stack_build_info{{version="{_VERSION}"}} 1')
    try:
        from agent_stack.ports import obslog
        snap = obslog.snapshot().strip()
        if snap:
            out.append(snap)
    except Exception as exc:  # noqa: swallow（进程内计数器读不到：少一节，不编 0）
        out.append(f"# obslog unreadable: {type(exc).__name__}")
    return "\n".join(out) + "\n"
