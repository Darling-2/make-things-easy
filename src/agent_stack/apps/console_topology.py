"""控制台拓扑 / 运行时 / 项目树数据层（自 apps/console.py 拆出）。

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
    ROLE_FILE,
    SERVICE_FILE,
    overview,
    units,
)
from agent_stack.apps.console_delivery import (
    _auto_retry_fields,
    events,
    sessions,
    topic_graph,
)
from agent_stack.apps.console_sessions import decorate_sessions
from agent_stack import __version__ as _VERSION
from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.runtime.paths import hermes_dir, home, life_dir, stack_root
from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore
from agent_stack.apps.needs_human import needs_human as _needs_human
from agent_stack.apps.console_blackboard import blackboard_state


# ── 拓扑 ────────────────────────────────────────────────────
#: 拓扑页的流水线节点顺序（= `TopicPhase` 的主线生命周期）。
PIPELINE = ("received", "tagged", "discovering", "planning", "dispatched",
            "running", "assembling", "merging", "final_review", "closed")
PIPELINE_CN = {
    "received": "收到目标", "tagged": "打标签", "discovering": "探索⇄检查",
    "planning": "规划⇄检查", "dispatched": "派发", "running": "并行执行",
    "assembling": "汇总拼装", "merging": "合并", "final_review": "终审",
    "closed": "交付完成",
}
#: 异常态也给人话；项目树/阶段轨共用，避免前端各写一份。
#: B2 容器相位（contracts/enums.py TopicPhase 新增 7 值）在这里备好中文：
#: 现在没有任何 topic 会处于这些相位（unit_runner round2 才消费），
#: 备而不发 = 展示层零变化；B2 一接线，pill/树/详情自动出中文。
PHASE_LABEL = {**PIPELINE_CN,
               "skeleton_planning": "骨架规划", "expanding": "递归展开",
               "research_dispatching": "探索派发", "interface_refining": "接口精炼",
               "execution_dispatching": "执行派发", "merged_verify": "合并复验",
               "tail_planning": "收尾规划",
               "paused": "暂停", "failed": "判死",
               "quarantined": "隔离", "legacy": "v2 遗留"}
WS_LABEL = {"succeeded": "成功", "running": "在跑", "verifying": "验收中",
            "reviewing": "审查中", "revising": "返工中", "pending": "等待",
            "blocked": "阻塞", "stalled": "停滞", "cancelled": "取消",
            # B2 单元角色相位：explorer 两阶段派发的在飞态（非终态）。
            "exploring": "探索中", "explorer_check": "回执待检"}
#: 旁路节点：不在主线上，但拓扑页必须看见（卡住的东西要显眼）。
SIDES = ("paused", "failed", "legacy")
#: 容器相位（B2）：unit_runner 接管的主题走递归流水线，参考轨按
#: unit.phase 事件轨迹画，不走经典主线。
CONTAINER_PHASES = ("skeleton_planning", "expanding", "research_dispatching",
                    "interface_refining", "execution_dispatching",
                    "merged_verify", "tail_planning")
#: 工作流"真的在跑"的状态。只数 running 会把 verifying/reviewing/revising
#: 画成空闲——那几步恰恰是控制面验收与检查者在干活的时候。
#: B2 的 exploring/explorer_check 同理：explorer 在飞 ≠ 空闲，unit_runner
#: 派发回执期间节点必须亮着。默认值语义不变（今天没有工作流处于这两态）。
INFLIGHT_WS = ("running", "verifying", "reviewing", "revising",
               "exploring", "explorer_check")


def _topology_phase_rows(by_name: dict[str, list]):
    phases = []
    for p in PIPELINE:
        rows = by_name.get(p, [])
        phases.append({
            "phase": p, "label": PIPELINE_CN.get(p, p), "count": len(rows),
            "topics": [{"name": t.name, "priority": t.priority,
                        "origin": t.tag.origin} for t in rows[:4]],
        })
    sides = []
    for p in SIDES:
        rows = by_name.get(p, [])
        sides.append({
            "phase": p, "count": len(rows),
            "topics": [{"name": t.name, "priority": t.priority,
                        "paused_by": t.paused_by,
                        "closed_reason": t.closed_reason,
                        "quarantine_reason": t.quarantine_reason}
                       for t in rows[:4]],
        })
    # 隔离不是"判死"：它保留失败史与产物、不占 open_topics，但必须出现在
    # 系统图上——不然一条被隔离的 topic 在控制台里等于消失。测试锁的是
    # `sides` 的三项旁路，所以单独给一格，不混进那条契约。
    _quar = by_name.get(TopicPhase.QUARANTINED.value, [])
    quarantine = {
        "phase": TopicPhase.QUARANTINED.value, "count": len(_quar),
        "topics": [{"name": t.name, "priority": t.priority,
                    "origin": t.tag.origin,
                    "closed_reason": t.closed_reason,
                    "quarantine_reason": t.quarantine_reason}
                   for t in _quar[:6]],
    }
    return phases, sides, quarantine


def _topology_roles(store: TopicStore) -> list[dict]:
    roles = []
    for desc in ROLE_FILE:
        roles.append({"role": desc, "desc": ROLE_FILE[desc],
                      "running_ws": 0, "sessions": 0, "model": None})
    role_by_name = {r["role"]: r for r in roles}
    open_phases = set(PIPELINE) - {"closed"}
    for t in store.list():
        if t.phase not in open_phases:
            continue
        for w in store.load_workstreams(t.name):
            r = role_by_name.get(w.agent)
            if r is not None and w.state in INFLIGHT_WS:
                r["running_ws"] += 1
        for s in sessions(store, t.name):
            r = role_by_name.get(s["role"])
            if r is not None and s.get("count"):
                r["sessions"] += int(s["count"])
                r["model"] = r["model"] or (s.get("current") or {}).get("model")
    return roles


def _topology_gateways(store: TopicStore, U):
    calls = {"calls": None, "ok": None, "fail": None}
    try:
        calls = {k: U.today().get(k) for k in ("calls", "ok", "fail")}
    except Exception as exc:  # noqa: swallow（usage 账本读不到：拓扑少一格数字，不挡画图）
        calls["calls"] = None
        calls["fail"] = f"{type(exc).__name__}"
    back = {}
    try:
        from agent_stack.gateways.external import api as EXT
        back = EXT.queues()
    except Exception as exc:  # noqa: swallow（队列根读不到：同上，少一格）
        back = {"error": f"{type(exc).__name__}"}
    gate = {}
    try:
        from agent_stack.gateways.external import api as EXT
        gate = EXT.external_gate(store)
    except Exception as exc:  # noqa: swallow（外部闸读不到：同上）
        gate = {"error": f"{type(exc).__name__}"}
    return calls, back, gate


def _topology_p0_waiting(store: TopicStore) -> int:
    return sum(1 for t in store.list()
               if t.priority == 0
               and t.phase not in ("closed", "failed", "legacy", "quarantined"))


def topology(store: TopicStore | None = None) -> dict:
    """运行拓扑：目标从哪来、现在停在哪、谁在干活、经过哪些闸。

    给控制台的拓扑页用。**每个数字都有出处**：phase 计数来自
    `meta.json`（store.list），工作流活动来自 `workstreams.json`，
    网关账来自 `gateways/model/usage`，消息积压来自 message 队列，
    自主状态来自 `flow/autonomy.status()`。读不到写 null 不写 0。
    这里只读不判——画图与告警是前端的事。
    """
    from agent_stack.flow import autonomy as AUTO
    from agent_stack.gateways.model import usage as U

    store = store or TopicStore()

    # ① 流水线节点：每个阶段的 topic 数与最新几条名字
    by_name: dict[str, list] = {}
    for t in store.list():
        by_name.setdefault(t.phase, []).append(t)
    phases, sides, quarantine = _topology_phase_rows(by_name)

    # ② 角色活动：谁有会话在账、哪个角色的工作流在跑
    roles = _topology_roles(store)

    # ③ 网关：今天的调用账 + 消息积压 + 外部闸门
    calls, back, gate = _topology_gateways(store, U)

    # ④ 输入端：人 / 外部 / 自主
    auto = {}
    try:
        auto = AUTO.status()
    except Exception as exc:  # noqa: swallow（自主状态读不到：拓扑上自主节点显示为未知）
        auto = {"error": f"{type(exc).__name__}"}
    p0_waiting = _topology_p0_waiting(store)

    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "phases": phases, "sides": sides, "quarantine": quarantine,
        "roles": roles,
        "services": [{"role": k, "desc": v} for k, v in SERVICE_FILE.items()],
        "gateways": {
            "model": {"today": calls},
            "message": {"queues": back},
            "external": gate,
        },
        "inputs": {
            "human": {"waiting": p0_waiting},
            "autonomy": auto,
            "external_enabled": gate.get("submit_enabled"),
        },
        "engine": overview(store).get("engine", {}),
    }


def _quad_runtime_summary(store: TopicStore, topic) -> dict | None:
    if topic.engine_version != "quad_step_v1" or not topic.unit_id:
        return None
    from agent_stack.store.quad import QuadStore

    try:
        tree = QuadStore(store, topic.name).tree_view(topic.unit_id)
    except Exception as exc:  # noqa: swallow（Unit 账本读不到：运行页显示未知，不编零）
        return {"error": f"{type(exc).__name__}: {exc}"}
    nodes = []

    def walk(node: dict) -> None:
        nodes.append(node)
        for child in node.get("children") or []:
            walk(child)

    walk(tree)
    by_phase: dict[str, int] = {}
    for node in nodes:
        phase = str(node.get("phase") or "UNKNOWN")
        by_phase[phase] = by_phase.get(phase, 0) + 1
    terminal = {"COMPLETED", "FAILED"}
    inactive = {"paused", "retired"}
    return {
        "unit_phase": tree.get("phase"),
        "control_state": tree.get("control_state"),
        "total": len(nodes),
        "completed": by_phase.get("COMPLETED", 0),
        "failed": by_phase.get("FAILED", 0),
        "active": sum(1 for n in nodes if n.get("phase") not in terminal
                      and n.get("control_state") not in inactive),
        "blocked": sum(1 for n in nodes if n.get("schedule_state") == "blocked"),
        "by_phase": by_phase,
    }


# ── 运行架构 / 运行逻辑 ─────────────────────────────────────
def _runtime_phases(rows):
    by_phase: dict[str, int] = {}
    for t in rows:
        by_phase[t.phase] = by_phase.get(t.phase, 0) + 1
    phases = []
    for p in PIPELINE:
        rows_p = [t for t in rows if t.phase == p]
        phases.append({
            "phase": p, "label": PIPELINE_CN.get(p, p), "count": len(rows_p),
            "topics": [{"name": t.name, "priority": t.priority,
                        "origin": t.tag.origin, "updated_at": t.updated_at}
                       for t in rows_p[:6]],
        })
    exceptions = []
    for p, label in (("paused", "暂停"), ("failed", "判死转人工"),
                     ("quarantined", "隔离"), ("legacy", "v2 遗留")):
        rows_p = [t for t in rows if t.phase == p]
        exceptions.append({
            "phase": p, "label": label, "count": len(rows_p),
            "topics": [{"name": t.name, "priority": t.priority,
                        "origin": t.tag.origin, "paused_by": t.paused_by,
                        "paused_at_phase": t.paused_at_phase,
                        "closed_reason": t.closed_reason,
                        "failed_at_phase": t.failed_at_phase,
                        "quarantine_reason": t.quarantine_reason}
                       for t in rows_p[:6]],
        })
    return by_phase, phases, exceptions


def _runtime_autonomy_engine():
    from agent_stack.flow import autonomy as AUTO
    from agent_stack.ops import engine as EN
    auto = {}
    try:
        auto = AUTO.status()
    except Exception as exc:  # noqa: swallow（自主状态读不到：节点显示未知，不挡架构图）
        auto = {"error": f"{type(exc).__name__}: {exc}"}
    engine = {"engine": None, "why": "", "lease": {}, "halted": None}
    try:
        r = EN.resolve()
        engine = {"engine": r.get("engine"), "why": r.get("why", ""),
                  "lease": EN.holder() or {}, "halted": EN.halted().exists()}
    except Exception as exc:  # noqa: swallow（引擎判定读不到：显示未知，不伪造运行中）
        engine["why"] = f"读不到：{type(exc).__name__}: {exc}"
    loop_state = read_json(life_dir() / "flow.json", {}) or {}
    heartbeat = read_json(life_dir() / "heartbeat.json", {}) or {}
    return auto, engine, loop_state, heartbeat


def _runtime_role_activity(open_ts, wss, store):
    role_sessions: dict[str, int] = {}
    role_models: dict[str, str] = {}
    for t in open_ts:
        for s in sessions(store, t.name):
            role = str(s.get("role") or "")
            if role not in ROLE_FILE:
                continue
            role_sessions[role] = role_sessions.get(role, 0) + int(s.get("count") or 0)
            model = (s.get("current") or {}).get("model")
            if model and role not in role_models:
                role_models[role] = str(model)
    running_by_role: dict[str, int] = {r: 0 for r in ROLE_FILE}
    role_active_topics: dict[str, set] = {r: set() for r in ROLE_FILE}
    for t in open_ts:
        for w in wss.get(t.name, []):
            if w.agent in running_by_role and w.state in INFLIGHT_WS:
                running_by_role[w.agent] += 1
                role_active_topics.setdefault(w.agent, set()).add(t.name)
    return role_sessions, role_models, running_by_role, role_active_topics


def _runtime_role_cards(open_ts, wss, rows, store, auto, auto_state,
                        loop_state):
    role_sessions, role_models, running_by_role, role_active_topics = \
        _runtime_role_activity(open_ts, wss, store)
    current_name = str(loop_state.get("topic") or "")
    current_phase = next((t.phase for t in rows if t.name == current_name), "")
    if not current_phase and open_ts:
        current_name, current_phase = open_ts[0].name, open_ts[0].phase
    hint = {"explorer": {"discovering"},
            "planner": {"planning", "dispatched", "running"},
            "executor": {"running"},
            "checker": {"discovering", "planning", "running", "assembling",
                        "merging", "final_review"},
            "assembler": {"running", "assembling", "merging"},
            "manager": set()}
    manager_recent = bool(
        auto.get("enabled") and auto_state.get("last_kind") == "manager"
        and str(auto_state.get("last_at") or "")
        >= time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(time.time() - 900)))
    roles = []
    for role, desc in ROLE_FILE.items():
        duty = bool(hint.get(role, set()) & {current_phase}) if current_phase else False
        active = running_by_role.get(role, 0) > 0
        if role in ("explorer", "planner", "assembler", "checker"):
            active = active or duty
        if role == "manager":
            active = manager_recent
        roles.append({
            "role": role, "desc": desc,
            "running_ws": running_by_role.get(role, 0),
            "sessions": role_sessions.get(role, 0),
            "model": role_models.get(role),
            "active": active, "duty": duty,
            "active_topics": sorted(role_active_topics.get(role, set()))[:6],
        })
    return roles, current_name, current_phase


def _runtime_gateways(store):
    from agent_stack.gateways.external import api as EXT
    from agent_stack.gateways.model import usage as U
    calls = {"calls": None, "ok": None, "fail": None, "tokens": None}
    try:
        u = U.today()
        calls = {"calls": u.get("calls"), "ok": u.get("ok"),
                 "fail": u.get("fail"), "tokens": u.get("tokens")}
    except Exception as exc:  # noqa: swallow（账本读不到：调用数写 null，不写 0）
        calls["error"] = f"{type(exc).__name__}"
    queues = {}
    try:
        queues = EXT.queues()
    except Exception as exc:  # noqa: swallow（消息队列读不到：积压显示未知）
        queues = {"error": f"{type(exc).__name__}"}
    gate = {}
    try:
        gate = EXT.external_gate(store)
    except Exception as exc:  # noqa: swallow（外部闸读不到：提交口显示未知）
        gate = {"error": f"{type(exc).__name__}: {exc}"}
    return calls, queues, gate


def _runtime_execution(open_ts, wss, store):
    worktrees = 0
    session_slots = 0
    handoffs = 0
    for t in open_ts:
        worktrees += sum(1 for w in wss.get(t.name, []) if w.worktree)
        d = read_json(store.dir(t.name) / "sessions.json", {}) or {}
        items = d.get("sessions") if isinstance(d.get("sessions"), dict) else {}
        for slots in items.values():
            slots = [x for x in (slots or []) if isinstance(x, dict)]
            session_slots += len(slots)
            handoffs += sum(1 for x in slots
                            if str(x.get("note") or "") == "handoff")
    reports = None
    try:
        reports = len(list((life_dir() / "reports").glob("*.md")))
    except OSError:  # noqa: swallow（报告目录不可读：数字写 null）
        pass
    return {"worktrees": worktrees, "sessions": session_slots,
            "handoffs": handoffs, "reports": reports}


def _runtime_budget(RUN):
    try:
        budget_raw = RUN.panel_limits()
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了退回出厂值：与 runner 的行为一致）
        budget_raw = dict(RUN.DEFAULTS)
    budget_keys = ("discovery_rounds", "plan_rounds", "review_rounds",
                   "running_rounds", "assembly_rounds", "final_rounds",
                   "assembly_rework", "wave_concurrency", "infra_rounds",
                   "resume_cooldown_s", "max_handoffs", "handoff_window",
                   "handoff_compress_limit")
    return {k: budget_raw.get(k, RUN.DEFAULTS.get(k)) for k in budget_keys}


def _runtime_quad_budget():
    quad_budget: dict = {}
    try:
        from agent_stack import limits as L
        for key, path in (
                ("wave_concurrency", "flow.wave_concurrency"),
                ("max_total_units", "unit.max_total_units"),
                ("max_depth", "unit.max_depth"),
                ("dynamic_budget", "unit.dynamic_budget"),
                ("topic_max_calls", "unit.topic_max_calls"),
                ("topic_max_tokens", "unit.topic_max_tokens"),
                ("max_repair", "unit.max_repair"),
                ("max_supplement", "unit.max_supplement"),
                ("contract_revision_cap", "unit.contract_revision_cap"),
                ("max_rework", "pipeline.max_rework"),
                ("max_replan", "pipeline.max_replan"),
                ("max_handoffs", "pipeline.max_handoffs"),
                ("max_concurrent", "concurrency.max_concurrent"),
                ("auto_retry_max", "autonomy.auto_retry_max")):
            quad_budget[key] = L.get(path)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（面板读不到：写 error，不编 0）
        quad_budget = {"error": f"{type(exc).__name__}: {exc}"}
    return quad_budget


def _runtime_queue(open_ts, wss, quad):
    return [{
        "name": t.name, "goal": t.goal[:160], "phase": t.phase,
        "engine_version": t.engine_version, "quad": quad.get(t.name),
        "priority": t.priority, "origin": t.tag.origin,
        "updated_at": t.updated_at, "queue_boost": t.queue_boost,
        "workstreams": {
            "total": len(wss.get(t.name, [])),
            "succeeded": sum(1 for w in wss.get(t.name, []) if w.ok),
            "inflight": sum(1 for w in wss.get(t.name, [])
                            if w.state in INFLIGHT_WS),
            "pending": sum(1 for w in wss.get(t.name, [])
                           if w.state == "pending"),
            "blocked": sum(1 for w in wss.get(t.name, [])
                           if w.state in ("blocked", "stalled")),
        },
    } for t in open_ts[:16]]


def _runtime_quarantined(rows):
    return [{"name": t.name, "goal": t.goal[:120],
             "priority": t.priority, "origin": t.tag.origin,
             "updated_at": t.updated_at,
             "closed_reason": t.closed_reason,
             "quarantine_reason": t.quarantine_reason,
             "failed_at_phase": t.failed_at_phase}
            for t in rows if t.phase == TopicPhase.QUARANTINED.value]


def runtime(store: TopicStore | None = None) -> dict:
    """系统架构与运行逻辑页的数据层：真实链路 + 活状态 + 预算。

    和 `topology()` 的分工：
      · `topology()` 回答"每个阶段停了几条、今天的调用账"；
      · 这一份回答"谁把材料交给谁、程序在哪一步落权、此刻卡在哪个循环"。
    两者都只读账本；读不到写 null，不写 0。
    """
    from agent_stack.flow import runner as RUN
    store = store or TopicStore()
    rows = store.list()
    quad = {t.name: _quad_runtime_summary(store, t) for t in rows}
    wss = {t.name: store.load_workstreams(t.name) for t in rows}
    open_ts = store.open_topics()
    by_phase, phases, exceptions = _runtime_phases(rows)
    auto, engine, loop_state, heartbeat = _runtime_autonomy_engine()
    auto_state = auto.get("state") if isinstance(auto.get("state"), dict) else {}
    auto_pending = auto.get("pending_proposals")
    auto_pending_n = len(auto_pending) if isinstance(auto_pending, list) else 0
    roles, current_name, current_phase = _runtime_role_cards(
        open_ts, wss, rows, store, auto, auto_state, loop_state)
    calls, queues, gate = _runtime_gateways(store)
    execution = _runtime_execution(open_ts, wss, store)
    budget = _runtime_budget(RUN)
    quad_budget = _runtime_quad_budget()
    by_quad_phase: dict[str, int] = {}
    for summary in quad.values():
        for phase, count in (summary or {}).get("by_phase", {}).items():
            by_quad_phase[phase] = by_quad_phase.get(phase, 0) + count
    current_topic = next((t for t in rows if t.name == current_name), None)
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "engine": engine,
        "loop": loop_state,
        "heartbeat": heartbeat,
        "current": {"name": current_name, "phase": current_phase,
                    "engine_version": current_topic.engine_version if current_topic else "",
                    "quad": quad.get(current_name)},
        "phases": phases,
        "exceptions": exceptions,
        "roles": roles,
        "inputs": {
            "human": {"waiting": sum(1 for t in open_ts if t.priority == 0)},
            "external": gate,
            "autonomy": {
                "enabled": auto.get("enabled"),
                "pending": auto_pending_n,
                "last_kind": auto_state.get("last_kind"),
                "last_at": auto_state.get("last_at"),
                "next_earliest": auto.get("next_earliest"),
                "landed": auto.get("landed"),
                "limits": auto.get("limits"),
                "error": auto.get("error"),
            },
        },
        "gateways": {
            "model": {"today": calls},
            "message": {"queues": queues},
            "external": gate,
        },
        "services": units(),
        "execution": execution,
        "budget": budget,
        "quad_budget": quad_budget,
        "queue": _runtime_queue(open_ts, wss, quad),
        "quarantined": _runtime_quarantined(rows),
        "store": {"topics": len(rows), "open": len(open_ts),
                  "by_phase": by_phase, "by_quad_phase": by_quad_phase},
    }


# ── 项目树 ──────────────────────────────────────────────────
def _tree_rev_sub(rv) -> str:
    if not rv:
        return "未发生"
    return f"{rv.get('count') or 0} 次 · {rv.get('last_outcome') or '?'}"


def _tree_rev_state(rv) -> str:
    out = str((rv or {}).get("last_outcome") or "")
    if out in ("pass", "accept"):
        return "done"
    if out in ("infra", "error"):
        return "warn"
    if out in ("stalled", "blocked", "exhausted"):
        return "bad"
    return "current"


class _ProjectTreeView:
    """project_tree 的只读视图助手：把节点/键/审查状态的闭包逻辑挪出主函数。"""

    def __init__(self, sess, reviews, t, seen, wss, *, exception, stop_phase):
        self.sess = sess
        self.reviews = reviews
        self.t = t
        self.seen = seen
        self.wss = wss
        self.exception = exception
        self.stop_phase = stop_phase

    def ph_state(self, p: str) -> str:
        if self.exception and p == self.stop_phase:
            return self.t.phase
        if self.t.phase == "closed":
            return "closed" if p == "closed" else (
                "done" if p in self.seen else "pending")
        if p == self.t.phase:
            return "current"
        return "done" if p in self.seen else "pending"

    def keys(self, scope=None, target=None, role=None) -> list[str]:
        out = []
        for s in self.sess:
            if scope is not None and s.get("scope") != scope:
                continue
            if target is not None and s.get("target") != target:
                continue
            if role is not None and s.get("role") != role:
                continue
            out.append(str(s.get("key") or ""))
        return [x for x in out if x]

    @staticmethod
    def node(nid, kind, title, sub, state, **kw) -> dict:
        d = {"id": nid, "kind": kind, "title": title, "sub": sub,
             "state": state, "children": [], "session_keys": [],
             "event_prefixes": []}
        d.update(kw)
        return d

    def review_node(self, nid, gate, title):
        rv = self.reviews.get(gate)
        if not rv:
            return None
        return self.node(nid, "review", title, _tree_rev_sub(rv),
                         _tree_rev_state(rv), gate=gate,
                         event_prefixes=[gate + "."],
                         session_keys=(self.keys(scope="final")
                                       if gate == "final" else []))

    def agent(self, nid, role, title, sub, state, **kw):
        return self.node(nid, "agent", title, sub, state, role=role, **kw)

    def model_of(self, ks) -> str:
        for s in self.sess:
            if s.get("key") in ks:
                m = (s.get("current") or {}).get("model")
                if m:
                    return str(m)
        return ""

    def ws_groups(self):
        try:
            from agent_stack.flow import plan_check
            waves = plan_check.schedule(
                [w.to_dict() for w in self.wss])
            wave_of = {w["id"]: i for i, wave in enumerate(waves) for w in wave}
            out: dict[int, list] = {}
            for w in self.wss:
                out.setdefault(wave_of.get(w.id, 0), []).append(w)
            return out
        except Exception:  # noqa: swallow（分波失败退回单波：少一层排序，不改账本）
            return {0: list(self.wss)}


def _pt_edge(src, dst, kind, label, **kw) -> dict:
    return {"id": f"{kind}:{src}:{dst}", "src": src, "dst": dst,
            "kind": kind, "label": label, **kw}


_PT_EVENT_PREFIX_PHASE = (
    ("plan.", "planning"),
    ("execute.", "running"),
    ("assembly.", "assembling"),
    ("final.", "final_review"),
    ("discovery.", "discovering"),
)


def _pt_event_phase_name(ev: str) -> str:
    """把 plan./execute./... 事件前缀映射到流水线相位；不匹配返回空串。"""
    for prefix, phase in _PT_EVENT_PREFIX_PHASE:
        if ev.startswith(prefix):
            return phase
    if ev == "topic.closed":
        return "closed"
    return ""


def _pt_review_counts(evs) -> dict:
    """汇总每个 target 的 .review 事件次数与最近 outcome。"""
    rev_by_target: dict[str, dict] = {}
    for e in evs:
        ev = str(e.get("event") or "")
        if not ev.endswith(".review"):
            continue
        tgt = str(e.get("target") or "")
        if not tgt:
            continue
        r = rev_by_target.setdefault(tgt, {"count": 0, "last_outcome": ""})
        r["count"] += 1
        r["last_outcome"] = str(e.get("outcome") or "")
    return rev_by_target


def _pt_round_seen(rounds) -> set:
    """轮次计数为正的流水线相位（脏数据按 0 处理）。"""
    seen: set[str] = set()
    for p in PIPELINE:
        try:
            n = int(rounds.get(p, 0) or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            seen.add(p)
    return seen


def _pt_event_seen(evs) -> set:
    """从事件名推断已走过的相位。"""
    seen: set[str] = set()
    for e in evs:
        phase = _pt_event_phase_name(str(e.get("event") or ""))
        if phase:
            seen.add(phase)
    return seen


def _pt_terminal_seen(t) -> set:
    """当前/失败/暂停相位与恒有的 received。"""
    seen: set[str] = set()
    if t.phase in PIPELINE:
        seen.add(t.phase)
    if t.failed_at_phase:
        seen.add(t.failed_at_phase)
    if t.paused_at_phase:
        seen.add(t.paused_at_phase)
    seen.add("received")
    return seen


def _pt_seen_and_reviews(evs, rounds, t):
    rev_by_target = _pt_review_counts(evs)
    seen = _pt_round_seen(rounds)
    seen |= _pt_event_seen(evs)
    seen |= _pt_terminal_seen(t)
    return rev_by_target, seen


def _pt_manager_node(view):
    if view.t.tag.origin != "manager":
        return None
    return view.agent("agent:manager", "manager", "manager",
                      "自主线提议 · 无项目内会话槽", "done",
                      scope="topic", session_keys=[],
                      event_prefixes=["autonomy.", "topic."], via="自主发起")


def _pt_discovery_node(view, reviews):
    if "discovering" not in view.seen:
        return None
    eks = [s["key"] for s in view.sess
           if s.get("role") == "explorer" and s.get("scope") != "workstream"]
    discovery = view.agent(
        "agent:explorer:discover", "explorer", "explorer · 发现",
        (f"{view.model_of(eks)} · 发现" if eks else "无独立会话槽 · 发现"),
        view.ph_state("discovering"), scope="topic", session_keys=eks,
        event_prefixes=["discovery."], via="自主发现")
    rv = reviews.get("discovery")
    discovery["children"].append(view.agent(
        "agent:checker:discover", "checker", "checker · 发现",
        (_tree_rev_sub(rv) if rv else "发现已落库 · 判位未记录") + " · 薄调用",
        _tree_rev_state(rv) if rv else "done",
        gate="discovery", event_prefixes=["discovery."], session_keys=[],
        scope="topic", via="提交审查"))
    return discovery


def _pt_ck_state(w) -> str:
    if w.state == "succeeded":
        return "done"
    if w.state in ("blocked", "cancelled"):
        return "bad"
    if w.state == "stalled":
        return "warn"
    if w.state in INFLIGHT_WS:
        return "current"
    return "pending"


def _pt_ws_check_sub(w, wrv, ck_keys) -> str:
    """工作流自身审查史副标题：真实判次优先，否则按会话槽/薄调用兜底。"""
    if wrv:
        base = f"{wrv['count']} 次 · {wrv['last_outcome']}"
    elif ck_keys:
        base = "执行判位"
    else:
        base = "薄调用"
    return base + f" · {w.rounds or 0} 轮"


def _pt_ws_collection_fields(w) -> dict:
    """工作流的列表/字典/截断类展示字段（空值归一与长度上限）。"""
    return dict(
        write_set=list(w.write_set or []),
        read_set=list(w.read_set or []),
        depends_on=list(w.depends_on or []),
        verify_commands=list(w.verify_commands or [])[:8],
        evidence=(w.evidence or "")[:400],
        last_defects=list(w.last_defects or [])[:6],
        contract_pins=dict(w.contract_pins or {}),
        digest_ref=bool(w.digest_ref))


def _pt_ws_scalar_fields(w) -> dict:
    """工作流的标量展示字段（字符串/整数空值归一）。"""
    return dict(
        model=w.model or "", worktree=w.worktree or "",
        role_phase=w.role_phase or "",
        ws_control=w.control_state or "",
        ws_terminal=w.terminal_outcome or "",
        unit_id=w.unit_id or "",
        rework_round=int(w.rework_round or 0),
        supplement_rounds=int(w.supplement_rounds or 0),
        dispatch_id=w.dispatch_id or "")


def _pt_ws_agent_kwargs(w, sk) -> dict:
    """工作流节点的全部展示字段（传给 view.agent 的关键字参数）。"""
    fields = dict(
        scope="workstream", target=w.id, phase="running",
        session_keys=sk, event_prefixes=["execute.", "workstream."],
        part=w.part,
        # 递归三角单元（B0b 字段；explorer/active 是默认值，
        # 前端只对偏离值渲染徽章——零行为期视觉不变）。
        via="派发")
    fields.update(_pt_ws_collection_fields(w))
    fields.update(_pt_ws_scalar_fields(w))
    return fields


def _pt_workstream_node(view, w, rev_by_target):
    sk = view.keys(scope="workstream", target=w.id)
    wnode = view.agent(
        f"agent:ws:{w.id}", w.agent, f"{w.id} · {w.agent}",
        f"{WS_LABEL.get(w.state, w.state)} · {w.rounds or 0} 轮",
        w.state, **_pt_ws_agent_kwargs(w, sk))
    ck_state = _pt_ck_state(w)
    ck_keys = view.keys(scope="workstream", target=w.id, role="checker")
    # 这条工作流自己的审查史（execute.review target=<id>）：判过
    # 几次、最近结局——sub 用真实判次，不再用"薄调用"猜。
    wrv = rev_by_target.get(w.id)
    ck_sub = _pt_ws_check_sub(w, wrv, ck_keys)
    wnode["children"].append(view.agent(
        f"agent:checker:{w.id}", "checker", f"checker · {w.id}",
        ck_sub, ck_state,
        gate="execute", target=w.id,
        event_prefixes=["execute."],
        session_keys=ck_keys,
        scope="workstream", via="提交审查"))
    return wnode


def _pt_planner_node(view, groups, reviews, rev_by_target):
    t = view.t
    if not ("planning" in view.seen or "dispatched" in view.seen or view.wss):
        return None
    pks = view.keys(scope="plan")
    planner = view.agent(
        "agent:planner", "planner", "planner",
        f"{view.model_of(pks) or '会话槽已轮转'} · 规划 {int(t.rounds.get('planning', 0) or 0)} 轮",
        view.ph_state("planning"), scope="plan", session_keys=pks,
        event_prefixes=["plan."], via="派发")
    rv = reviews.get("plan")
    planner["children"].append(view.agent(
        "agent:checker:plan", "checker", "checker · 规划",
        (_tree_rev_sub(rv) if rv else "规划已落库 · 判位未记录") + " · 薄调用",
        _tree_rev_state(rv) if rv else "done",
        gate="plan", event_prefixes=["plan."], session_keys=[],
        scope="plan", via="提交审查"))
    for wi in sorted(groups):
        for w in groups[wi]:
            planner["children"].append(
                _pt_workstream_node(view, w, rev_by_target))
    return planner


def _pt_assembly_node(view, reviews):
    t = view.t
    if not ("assembling" in view.seen or "merging" in view.seen
            or "final_review" in view.seen):
        return None
    aks = view.keys(scope="assembly")
    asm_state = ("current" if t.phase in ("assembling", "merging")
                 else view.ph_state("assembling"))
    asm = view.agent(
        "agent:assembler", "assembler", "assembler",
        f"{view.model_of(aks) or '会话槽已轮转'} · 汇总 {int(t.rounds.get('assembling', 0) or 0)} 轮",
        asm_state, scope="assembly", session_keys=aks,
        event_prefixes=["assembly."], via="收口")
    rv = reviews.get("assembly")
    asm["children"].append(view.agent(
        "agent:checker:assembly", "checker", "checker · 汇总",
        (_tree_rev_sub(rv) if rv else "汇总已落库 · 判位未记录") + " · 薄调用",
        _tree_rev_state(rv) if rv else "done",
        gate="assembly", event_prefixes=["assembly."], session_keys=[],
        scope="assembly", via="提交审查"))
    if "final_review" in view.seen or reviews.get("final") or view.keys(scope="final"):
        fks = view.keys(scope="final")
        frv = reviews.get("final")
        fstate = ("done" if t.phase == "closed"
                  else "current" if t.phase == "final_review"
                  else _tree_rev_state(frv) if frv else "done")
        asm["children"].append(view.agent(
            "agent:checker:final", "checker", "checker · 终审",
            f"{view.model_of(fks) or '无独立会话槽'} · " + (_tree_rev_sub(frv) if frv else "终审已落库"),
            fstate, gate="final", scope="final", session_keys=fks,
            event_prefixes=["final."], via="提交终审"))
    return asm


def _pt_edges_top(view, reviews, manager, discovery, planner):
    edges = []
    if manager and discovery:
        edges.append(_pt_edge("agent:manager", "agent:explorer:discover", "flow", "提议"))
    elif manager and planner:
        edges.append(_pt_edge("agent:manager", "agent:planner", "flow", "立项"))
    if discovery and planner:
        edges.append(_pt_edge("agent:checker:discover", "agent:planner", "flow", "通过"))
    if planner:
        rv = reviews.get("plan")
        if rv and (int(rv.get("count") or 0) > 1
                   or str(rv.get("last_outcome") or "") not in ("pass", "accept")):
            edges.append(_pt_edge(
                "agent:checker:plan", "agent:planner", "rework", "返工",
                gate="plan", event_prefixes=["plan."],
                session_keys=view.keys(scope="plan")))
    return edges


def _pt_edges_workstreams(view, wss, asm):
    edges = []
    for w in wss:
        sk = view.keys(scope="workstream", target=w.id)
        for dep in (w.depends_on or []):
            if any(x.id == dep for x in wss):
                edges.append(_pt_edge(
                    f"agent:ws:{dep}", f"agent:ws:{w.id}", "dependency", "依赖",
                    session_keys=view.keys(scope="workstream", target=dep) + sk))
        if asm:
            edges.append(_pt_edge(
                f"agent:ws:{w.id}", "agent:assembler", "flow", "汇总",
                session_keys=sk + view.keys(scope="assembly")))
        if int(w.rounds or 0) > 1 or (w.last_defects or []):
            edges.append(_pt_edge(
                f"agent:checker:{w.id}", f"agent:ws:{w.id}", "rework", "返工",
                gate="execute", event_prefixes=["execute."], session_keys=sk))
    return edges


def _pt_edges_assembly(view, reviews, asm):
    if not asm:
        return []
    edges = []
    rv = reviews.get("assembly")
    if rv and (int(rv.get("count") or 0) > 1
               or str(rv.get("last_outcome") or "") not in ("pass", "accept")):
        edges.append(_pt_edge(
            "agent:checker:assembly", "agent:assembler", "rework", "返工",
            gate="assembly", event_prefixes=["assembly."],
            session_keys=view.keys(scope="assembly")))
    if (reviews.get("final") or view.keys(scope="final")) and view.t.phase != "closed":
        edges.append(_pt_edge(
            "agent:checker:final", "agent:assembler", "rework", "打回",
            gate="final", event_prefixes=["final.", "assembly."],
            session_keys=view.keys(scope="final") + view.keys(scope="assembly")))
    return edges


def _pt_container_phases(evs):
    """从 unit.phase 事件按首次到达顺序收集容器相位与每相计数。"""
    container_seq: list[str] = []
    container_counts: dict = {}
    for e in evs:
        if str(e.get("event") or "") != "unit.phase":
            continue
        to_p = str(e.get("to") or "")
        if not to_p:
            continue
        if to_p not in container_seq:
            container_seq.append(to_p)
        container_counts[to_p] = container_counts.get(to_p, 0) + 1
    return container_seq, container_counts


def _pt_container_seq(t, container_seq: list[str]) -> list[str]:
    """容器主题参考轨顺序：received 前置，补当前/closed 相位。"""
    seq = ["received"] + [p for p in container_seq if p != "received"]
    if t.phase not in seq:
        seq.append(t.phase)
    if t.phase == "closed" and "closed" not in seq:
        seq.append("closed")
    return seq


def _pt_ref_row(p: str, rounds: int, seen: bool, t, view) -> dict:
    """参考轨单行（容器轨/经典轨同构，仅 rounds 与 seen 来源不同）。"""
    return {"phase": p, "label": PHASE_LABEL.get(p, p),
            "rounds": rounds, "seen": seen, "current": p == t.phase,
            "stopped": p == view.stop_phase}


def _pt_reference(view, evs):
    t = view.t
    rounds = dict(view.t.rounds or {})
    # 参考轨（2026-11-18）：容器主题（unit_runner 接管）走递归流水线，
    # 经典主线对它几乎全"未走"——照画就是误导。容器主题的相位轨迹来自
    # unit.phase 事件（CAS 推进的唯一审计源），按首次到达顺序铺开；
    # 经典主题照旧走经典轨。形状两轨一致，前端零改动。
    container_seq, container_counts = _pt_container_phases(evs)
    if t.phase in CONTAINER_PHASES or container_seq:
        seq = _pt_container_seq(t, container_seq)
        return [_pt_ref_row(p, int(container_counts.get(p, 0) or 0),
                            True, t, view)
                for p in seq if p]
    return [_pt_ref_row(p, int(rounds.get(p, 0) or 0),
                        p in view.seen, t, view)
            for p in PIPELINE]


def _pt_topic_payload(view, rounds):
    t = view.t
    return {
        "name": t.name, "goal": t.goal, "phase": t.phase,
        "priority": t.priority, "origin": t.tag.origin,
        # 队列控制（提前/复原）要的字段：主题详情收口到项目树后，队列
        # 控制落在这里（renderProjectHead），不再依赖旧主题表页。
        "queue_boost": t.queue_boost,
        "created_at": t.created_at, "updated_at": t.updated_at,
        "closed_reason": t.closed_reason,
        "failed_at_phase": t.failed_at_phase,
        "paused_by": t.paused_by, "paused_at_phase": t.paused_at_phase,
        "quarantine_reason": t.quarantine_reason,
        **_auto_retry_fields(t),
        "rounds": rounds,
        # 递归三角单元字段（B0b 起落库，B2 起才有非默认值）。默认值语义
        # = "本项目无单元行为"，前端对默认值一律不渲染——今天视觉零
        # 变化，递归引擎接线后控制台自动点亮，不用再改前端。
        "unit_id": t.unit_id, "depth": int(t.depth or 0),
        "unit_kind": t.unit_kind, "children": list(t.children or []),
        "control_state": t.control_state,
        "terminal_outcome": t.terminal_outcome,
        "planner_phase": t.planner_phase,
        "escalation_round": int(t.escalation_round or 0),
        "repair_round": int(t.repair_round or 0),
        "skeleton_version": int(t.skeleton_version or 0),
        "budget_state": t.budget_state,
        "budget": dict(t.budget or {}),
        "total_units": int(t.total_units or 0),
        "degraded": list(t.degraded or []),
        "roster_count": len(t.roster or []),
        # B3 budget_tick 起 suspend_ts 才有非零值：挂起起点的 72h 计时
        # 是"整树 quarantine 倒计时"的输入——先透出，前端按需渲染。
        "suspend_ts": float(t.suspend_ts or 0),
    }


def _pt_child_units(store, t):
    # 递归子树（B2 起 children 才非空）：每个子容器给一份轻量摘要，
    # 让项目树能把"根项目横跨多个 topic"画成一棵可点击跳转的树。
    # 摘要只来自已提交的 store API（load/load_workstreams），不耦合
    # unit_runner 的 WIP 视图。诚实纪律：children 声明了但账本读不到
    # 的子容器是**异常状态**，必须以 missing 标记原样出现——静默丢弃
    # 会把账本不一致藏进一个好看的空。
    return [
        {"name": str(cname), "missing": True}
        if not store.exists(str(cname))
        else {
            "name": ct.name, "phase": ct.phase,
            "depth": int(ct.depth or 0),
            "control_state": ct.control_state,
            "terminal_outcome": ct.terminal_outcome,
            "unit_id": ct.unit_id,
            "goal": str(ct.goal or "")[:100],
            "ws": {"total": len(cw), "succeeded": sum(1 for w in cw if w.ok)},
        }
        for cname in (t.children or [])
        for ct in [store.load(str(cname))]
        for cw in [store.load_workstreams(str(cname))]
    ]


def _pt_root_state(t, exception: bool) -> str:
    if t.phase == "closed":
        return "closed"
    if exception or t.phase == "legacy":
        return t.phase
    return "current"


def _pt_root_fields(t) -> dict:
    """根节点的递归三角/预算/队列等展示字段（空值归一）。"""
    return dict(
        phase=t.phase, goal=t.goal, priority=t.priority,
        origin=t.tag.origin,
        unit_id=t.unit_id, depth=int(t.depth or 0),
        unit_kind=t.unit_kind, child_topics=list(t.children or []),
        control_state=t.control_state,
        terminal_outcome=t.terminal_outcome,
        escalation_round=int(t.escalation_round or 0),
        repair_round=int(t.repair_round or 0),
        skeleton_version=int(t.skeleton_version or 0),
        budget_state=t.budget_state, budget=dict(t.budget or {}),
        degraded=list(t.degraded or []),
        roster_count=len(t.roster or []),
        suspend_ts=float(t.suspend_ts or 0))


def _pt_root_node(view, t, name, branches, exception):
    """构造项目根节点（副标题 + 递归单元字段）。"""
    root_state = _pt_root_state(t, exception)
    subtitle = (f"{PHASE_LABEL.get(t.phase, t.phase)} · "
                f"P{t.priority} · {t.tag.origin}")
    return view.node(
        "root", "topic", name, subtitle, root_state,
        scope="topic", event_prefixes=["topic."],
        session_keys=view.keys(scope="topic"), children=branches,
        # 递归三角单元字段：抽屉详情直接读节点字段；默认值前端不渲染。
        **_pt_root_fields(t))


def project_tree(store: TopicStore | None = None, name: str = "") -> dict:
    """一个项目的真实拓扑树：只画这个项目账本里真的走过的分支。

    阶段轨（PIPELINE）是参考；这棵树按 `rounds`、事件和 `workstreams.json`
    生长：人提交的项目没有 discovering 就不画探索；没有工作流就只有根和
    受理；异常态单独挂在最后。节点带 `session_keys`，边带 `session_keys`
    与 `gate`，前端点节点/边时据此取会话与审查事件。
    """
    from agent_stack.flow import intervention as IV

    store = store or TopicStore()
    t = store.load(name)
    wss = store.load_workstreams(name)
    sess = decorate_sessions(store, name, sessions(store, name))
    evs = events(store, name, limit=800)
    ivs = IV.summary(store, name)
    try:
        graph = topic_graph(store, name)
    except Exception:  # noqa: swallow（图数据坏了：树仍可用工作流与事件重建）
        graph = {}
    rounds = dict(t.rounds or {})
    reviews = {str(r.get("gate") or ""): r for r in (graph.get("reviews") or [])}
    rev_by_target, seen = _pt_seen_and_reviews(evs, rounds, t)
    stop_phase = t.paused_at_phase or t.failed_at_phase or ""
    exception = t.phase in ("paused", "failed", "quarantined")
    view = _ProjectTreeView(sess, reviews, t, seen, wss,
                            exception=exception, stop_phase=stop_phase)
    groups = view.ws_groups() if wss else {}
    manager = _pt_manager_node(view)
    discovery = _pt_discovery_node(view, reviews)
    planner = _pt_planner_node(view, groups, reviews, rev_by_target)
    asm = _pt_assembly_node(view, reviews)
    branches = [b for b in (manager, discovery, planner, asm) if b]
    if not branches:
        branches.append(view.node("agent:none", "empty", "无 agent 记录",
                                  "这条项目没有 agent 会话/工作流", "pending", via=""))
    root = _pt_root_node(view, t, name, branches, exception)
    edges = (_pt_edges_top(view, reviews, manager, discovery, planner)
             + _pt_edges_workstreams(view, wss, asm)
             + _pt_edges_assembly(view, reviews, asm))
    ref = _pt_reference(view, evs)
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "name": name,
        "topic": _pt_topic_payload(view, rounds),
        "child_units": _pt_child_units(store, t),
        "reference": ref,
        "actual": [p for p in PIPELINE if p in seen],
        "tree": root,
        "edges": edges,
        "reviews": list(reviews.values()),
        "sessions": sess,
        "interventions": ivs,
    }
