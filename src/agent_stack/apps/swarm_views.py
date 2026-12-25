"""控制台 swarm 面投影 —— 只读数据层（第七批）。

把 swarm 复用线前六批落地的机制面（unit 树拓扑投影、decision gate、
checker 面板分歧、触发源派发）投影成控制台可直接渲染的 dict。
与 `apps/console.py` 同纪律：

1. **只读**：本模块不写任何状态、不建目录、不持锁。看一眼不能留下
   副作用（decision gate 账本、trigger 状态都只读文件本身）。
2. **读不到写 null，不写 0**：等待时长算不出（时间戳坏）写 None；
   分歧率无样本写 None。0 只在真数过且为零时出现。
3. **每个数字带来源**：拓扑来自 QuadStore 的 unit 记录、gate 来自
   decision_gate 账本、面板分歧来自 topic 事件账本的 `panel` 字段、
   触发源来自 config/triggers.json + 泵状态 + topic 来源标签。

接线：`scripts/agent-dashboard.py` 的 `GET /api/console/swarm`
（可选 `?name=<topic>` 带单 topic 拓扑）。dashboard HTML 不在本批
改动面（产品线在动），前端按字段渲染即可。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from agent_stack.store.topic import TopicStore

__all__ = ["unit_topology", "pending_gates", "panel_summary",
           "triggers_view", "swarm_overview"]


def _parse_ts(text: str) -> datetime | None:
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):  # noqa: swallow（坏时间戳=算不出等待，写 null 不猜）
        return None


# ── unit 树拓扑投影 ──────────────────────────────────────────────────

def unit_topology(store: TopicStore | None = None, name: str = "") -> dict:
    """单 topic 的 unit 树：流语法投影字符串 + 结构化节点/边。

    投影失败（id 含语法字符、根不唯一、成环）不抛给控制台：
    projection 写 None、why 写原因，结构化部分照常给——画不出
    一行字符串不等于整棵树不可见。
    """
    from agent_stack.flow import topology_projection as TP
    from agent_stack.store.quad import QuadStore

    store = store or TopicStore()
    try:
        topic = store.load(name)
    except KeyError:
        return {"ok": False, "why": "topic not found", "name": name}
    from agent_stack.flow.engine_router import QUAD_ENGINE
    if topic.engine_version != QUAD_ENGINE:
        return {"ok": False, "why": "topic is not a Quad workflow",
                "name": name}
    units = QuadStore(store, name).list()
    nodes = [{"unit_id": u.unit_id, "parent_id": u.parent_id or "",
              "phase": u.phase, "children_ids": list(u.children_ids),
              "depends_on": list(u.depends_on),
              "execution_mode": u.execution_mode,
              "control_state": u.control_state}
             for u in units]
    edges = [{"src": d, "dst": u.unit_id}
             for u in units for d in u.depends_on]
    phases: dict[str, int] = {}
    for u in units:
        phases[u.phase] = phases.get(u.phase, 0) + 1
    roots = [u.unit_id for u in units if not u.parent_id]
    projection, why = None, ""
    if units:
        try:
            projection = TP.project_tree(
                units, root_id=roots[0] if len(roots) == 1 else "")
        except TP.ProjectionError as exc:
            why = str(exc)
    else:
        why = "topic 尚无 unit 记录"
    return {"ok": True, "name": name, "projection": projection,
            "projection_why": why, "root": roots[0] if len(roots) == 1
            else None, "roots": roots, "nodes": nodes, "edges": edges,
            "phases": phases, "unit_count": len(units),
            "source": "store/quad unit 记录 + flow.topology_projection"}


# ── pending decision gates ───────────────────────────────────────────

def pending_gates(*, life: Path | None = None,
                  now: datetime | None = None, limit: int = 50) -> dict:
    """待裁决 gate 清单：问题/选项/阻塞对象/等待时长，老的在前。

    等待时长 = now - created_at（秒）；created_at 坏或缺失写 None
    不写 0。账本不存在 = 真没有 gate，count 0（数过的结果）。
    """
    from agent_stack.flow import decision_gate as DG

    now = now or datetime.now()
    rows = DG.list_gates(status="pending", life=life, now=now)["items"]
    items = []
    for g in rows:
        created = _parse_ts(g.get("created_at") or "")
        items.append({
            "gate_id": g.get("gate_id", ""), "kind": g.get("kind", ""),
            "question": g.get("question", ""),
            "options": [{"id": o.get("id", ""), "label": o.get("label", "")}
                        for o in g.get("options") or []
                        if isinstance(o, dict)],
            "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
            "task_id": g.get("task_id", ""),
            "decider": g.get("decider", ""), "asked_by": g.get("asked_by", ""),
            "created_at": g.get("created_at", ""),
            "deadline": g.get("deadline", ""),
            "overdue": bool(g.get("overdue")),
            "wait_seconds": (max(0, int((now - created).total_seconds()))
                             if created else None),
            "thread_count": len(g.get("thread") or []),
        })
    # 老的在前；算不出等待的排最后（不冒充新/旧）。
    items.sort(key=lambda x: (x["wait_seconds"] is None,
                              -(x["wait_seconds"] or 0)))
    return {"count": len(items), "items": items[:limit],
            "overdue_count": sum(1 for i in items if i["overdue"]),
            "source": "flow.decision_gate 账本（life 目录）"}


# ── checker 面板分歧率汇总 ───────────────────────────────────────────

def panel_summary(store: TopicStore | None = None, name: str = "",
                  *, limit: int = 800, recent: int = 10) -> dict:
    """从 topic 事件账本读面板分歧：样本数/均值/峰值/最近几条。

    面板默认关，没开过就没有 panel 事件——count 0、均值 None，
    这是"数过、没有"，不是读不到。坏 panel 字段（非 dict、
    分歧率非数）跳过并计数，不静默当 0 分歧。
    """
    from agent_stack.apps import console as C

    store = store or TopicStore()
    rows, bad = [], 0
    for e in C.events(store, name, limit=limit):
        panel = e.get("panel")
        if panel is None:
            continue
        if not isinstance(panel, dict):
            bad += 1
            continue
        rate = panel.get("disagreement_rate")
        if not isinstance(rate, (int, float)) or isinstance(rate, bool):
            bad += 1
            continue
        rows.append({
            "topic": e.get("topic", ""), "event": e.get("event", ""),
            "ts": e.get("ts", ""), "outcome": e.get("outcome", ""),
            "disagreement_rate": float(rate),
            "topology": panel.get("topology", ""),
            "valid_votes": panel.get("valid_votes"),
            "conclusion": panel.get("conclusion", ""),
        })
    rates = [r["disagreement_rate"] for r in rows]
    return {
        "count": len(rows), "bad_rows": bad,
        "avg_disagreement": (round(sum(rates) / len(rates), 4)
                             if rates else None),
        "max_disagreement": (max(rates) if rates else None),
        "unanimous": sum(1 for r in rates if r == 0.0),
        "recent": rows[-recent:],
        "source": "topic events.jsonl 的 panel 字段（review_loop 账本）",
    }


# ── 触发源清单与最近派发 ─────────────────────────────────────────────

def triggers_view(store: TopicStore | None = None, *,
                  config_path: Path | str | None = None,
                  state_path: Path | str | None = None,
                  recent: int = 10) -> dict:
    """触发源清单（enabled 的，load_triggers 口径）+ 最近派发。

    最近派发两个来源互相印证：泵状态的 last_run 时隙（schedule
    源）与 topic 来源标签 `submitted_by=trigger:<name>`（所有源
    派发建的 topic）。配置坏掉不抛给控制台：error 字段明说，
    清单写 None（读不到）而不是空表冒充没配置。
    """
    from agent_stack.gateways.external import trigger_pump as PUMP
    from agent_stack.gateways.external import triggers as TR

    store = store or TopicStore()
    try:
        configs = TR.load_triggers(config_path)
        error = ""
    except TR.TriggerError as exc:
        configs, error = None, str(exc)
    spath = Path(state_path) if state_path else PUMP._state_path()
    last_run: dict = {}
    try:
        state = json.loads(spath.read_text(encoding="utf-8"))
        if isinstance(state, dict) and isinstance(state.get("last_run"), dict):
            last_run = state["last_run"]
    except (OSError, ValueError):  # noqa: swallow（无泵状态=从未泵过，last_run 空是事实）
        last_run = {}
    sources = None
    if configs is not None:
        sources = [{
            "name": c.name, "kind": c.kind, "enabled": c.enabled,
            "interval_minutes": c.interval_minutes, "cron": c.cron,
            "last_run_slot": last_run.get(c.name),
        } for c in configs]
    dispatched = []
    for t in store.list():
        by = str(getattr(t.tag, "submitted_by", "") or "")
        if by.startswith("trigger:"):
            dispatched.append({
                "trigger": by[len("trigger:"):], "topic": t.name,
                "phase": t.phase, "created_at": t.created_at,
                "goal": str(t.goal or "")[:120],
            })
    dispatched.sort(key=lambda x: str(x["created_at"] or ""))
    return {"sources": sources, "error": error,
            "recent_dispatched": dispatched[-recent:],
            "dispatched_total": len(dispatched),
            "source": "config/triggers.json + 泵状态 + topic 来源标签"}


# ── 汇总入口 ─────────────────────────────────────────────────────────

def swarm_overview(store: TopicStore | None = None, name: str = "",
                   *, life: Path | None = None) -> dict:
    """控制台 swarm 面一页数据。name 给了才带单 topic 拓扑。"""
    store = store or TopicStore()
    out: dict = {
        "gates": pending_gates(life=life),
        "panel": panel_summary(store, name),
        "triggers": triggers_view(store),
        "topology": unit_topology(store, name) if name else None,
    }
    return out
