"""控制台的数据层 —— 网页只负责画，所有判断都在这里。

为什么不让 HTTP 处理器直接拼 JSON
--------------------------------
`scripts/agent-dashboard.py` 是一个 `ThreadingHTTPServer`，它的处理器里每多
一行业务逻辑，就多一行**无法单独测试**的代码。控制台要回答的问题不少
（推进器是谁、租约在谁手里、这条 topic 卡在哪、哪个会话可以介入、设置项
当前值是多少），把它们放在这里，测试可以 `import` 后直接断言。

三条输出纪律
------------
1. **读不到就写 null，不写 0。** `0` 会被读成"很好"（0 个失败、0 个卡住），
   而 `null` 才诚实地说"没读到"。这条沿用 `gateways/external/api.health`。
2. **每个数字都带来源。** 阶段来自 `meta.json`，服务来自 `systemctl`，
   设置来自 `config/limits.json`，自主来自 `~/life/autonomy.json`。
   控制台不自己算"大概"。
3. **动作必须留痕。** 任何写操作都追加一条事件或审计；网页端不是后门。
"""


from __future__ import annotations

from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.store.topic import TopicStore

from agent_stack.apps.console_core import (
    annotations,
    ast,
    json,
    os,
    re,
    threading,
    time,
    Future,
    datetime,
    Path,
    _VERSION,
    PausedBy,
    TopicPhase,
    hermes_dir,
    home,
    life_dir,
    stack_root,
    read_json,
    TopicStore,
    _needs_human,
    blackboard_state,
    LAYERS,
    LAYER_DESC,
    ROLE_FILE,
    SERVICE_FILE,
    DRIVER_KINDS,
    KIND_ALIAS,
    ENTRYPOINTS,
    _TTL,
    _INFLIGHT,
    _CACHE_LOCK,
    _CACHE_GENERATION,
    _cached,
    _invalidate_cache,
    _stack,
    _sh,
    units,
    _call_series,
    _selfheal_summary,
    _outbox_items,
    _strategy_items,
    agents_usage,
    eval_quality,
    _device,
    pulse,
    overview,
)
from agent_stack.apps.console_delivery import (
    _last_event,
    topics,
    _auto_retry_fields,
    _topics_uncached,
    sessions,
    _tail_lines,
    events,
    _tree,
    _dlv,
    _dlv_files,
    _dlv_weak_acceptance,
    deliveries,
    delivery,
    _read_text,
    _delivery_brief,
    delivery_file,
    topic_detail,
    _unit_session_info,
    _unit_feedback_rows,
    _unit_events,
    _unit_interventions,
    _unit_session_rows,
    quad_unit_detail,
    topic_graph,
    _transcript_reply,
    session_messages,
    architecture,
    settings,
)
from agent_stack.apps.console_topology import (
    PIPELINE,
    PIPELINE_CN,
    PHASE_LABEL,
    WS_LABEL,
    SIDES,
    CONTAINER_PHASES,
    INFLIGHT_WS,
    _topology_phase_rows,
    _topology_roles,
    _topology_gateways,
    _topology_p0_waiting,
    topology,
    _quad_runtime_summary,
    _runtime_phases,
    _runtime_autonomy_engine,
    _runtime_role_activity,
    _runtime_role_cards,
    _runtime_gateways,
    _runtime_execution,
    _runtime_budget,
    _runtime_quad_budget,
    _runtime_queue,
    _runtime_quarantined,
    runtime,
    _tree_rev_sub,
    _tree_rev_state,
    _ProjectTreeView,
    _pt_edge,
    _pt_seen_and_reviews,
    _pt_manager_node,
    _pt_discovery_node,
    _pt_ck_state,
    _pt_workstream_node,
    _pt_planner_node,
    _pt_assembly_node,
    _pt_edges_top,
    _pt_edges_workstreams,
    _pt_edges_assembly,
    _pt_reference,
    _pt_topic_payload,
    _pt_child_units,
    _pt_root_state,
    project_tree,
)
from agent_stack.apps.console_insights import (
    EVENT_TITLES,
    _event_title,
    _event_detail,
    topic_timeline,
    _TraceCollector,
    topic_trace,
    topic_topology,
    _task_root,
    tasks_topology,
    diagnostics,
    _metrics_device,
    _metrics_backup,
    _metrics_diagnostics,
    metrics,
)
from agent_stack.apps.console_outbox import delivery_outbox_view
from agent_stack.apps.console_agents import (
    _ao_config,
    _ao_safe_endpoint,
    _ao_agent_manifest,
    _ao_driver_opts,
    _ao_probe_item,
    _ao_agent_item,
    _ao_agents,
    _ao_role_entries,
    _ao_route_state,
    _ao_sandbox,
    _ao_engine,
    _ao_mcp_servers,
    _ao_role_prompts,
    _ao_rolebook,
    _ao_kind_catalog,
    _ao_onboarding,
    _ao_backend,
    agents_overview,
    __all__,
)

def _action_intervene(payload: dict, store, name: str, actor: str, who: str,
                      claimed_author: str, act: str) -> dict:
    from agent_stack.flow import intervention as IV
    iv = IV.submit(store, name,
                   scope=str(payload.get("scope") or "topic"),
                   target=str(payload.get("target") or ""),
                   prompt=str(payload.get("prompt") or ""),
                   mode=str(payload.get("mode") or "steer"),
                   author=actor)
    return {"ok": not iv.error, "id": iv.id, "why": iv.error,
            "intervention": iv.to_dict()}


def _action_quad_pause(payload: dict, store, name: str, actor: str, who: str,
                       claimed_author: str, act: str) -> dict:
    from agent_stack.flow import quad_intervention as QI
    unit_id = str(payload.get("unit_id") or payload.get("unit") or "").strip()
    return QI.request_pause(
        store, name, unit_id,
        instruction=str(payload.get("instruction") or ""),
        request_id=str(payload.get("request_id") or ""),
        who=actor)


def _action_quad_resume(payload: dict, store, name: str, actor: str,
                        who: str, claimed_author: str, act: str) -> dict:
    from agent_stack.flow import quad_intervention as QI
    unit_id = str(payload.get("unit_id") or payload.get("unit") or "").strip()
    return QI.resume(
        store, name, unit_id,
        request_id=str(payload.get("request_id") or ""),
        expected_epoch=int(payload.get("expected_epoch") or 0),
        steer=str(payload.get("steer") or ""),
        who=actor)


def _action_quad_escalation_resolve(payload: dict, store, name: str,
                                    actor: str, who: str,
                                    claimed_author: str, act: str) -> dict:
    from agent_stack.flow import quad_escalation as QE
    unit_id = str(payload.get("unit_id") or payload.get("unit") or "").strip()
    evidence = payload.get("evidence") or []
    if not isinstance(evidence, list):
        return {"ok": False, "why": "evidence 必须是列表"}
    return QE.resolve(
        store, name, unit_id,
        escalation_id=str(payload.get("escalation_id") or ""),
        decision=str(payload.get("decision") or ""),
        request_id=str(payload.get("request_id") or ""),
        expected_rev=int(payload.get("expected_rev") or 0),
        expected_epoch=int(payload.get("expected_epoch") or 0),
        reason=str(payload.get("reason") or ""), evidence=evidence,
        who=actor)


def _action_pause(payload: dict, store, name: str, actor: str, who: str,
                  claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.engine_version == "quad_step_v1":
        return {"ok": False, "why": "Quad Topic 请使用 quad_pause 指定 Unit"}
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                   TopicPhase.LEGACY.value):
        return {"ok": False, "why": f"{t.phase} 不能暂停"}
    store.set_phase(name, TopicPhase.PAUSED.value,
                    paused_by=PausedBy.MANUAL.value,
                    paused_at_phase=t.phase)
    store.append_event(name, {"event": "topic.paused",
                              "by": PausedBy.MANUAL.value,
                              "from": t.phase, "who": who})
    return {"ok": True, "phase": TopicPhase.PAUSED.value}


def _action_resume(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.engine_version == "quad_step_v1":
        return {"ok": False, "why": "Quad Topic 请使用 quad_resume 指定 Unit/request_id/epoch"}
    if t.phase != TopicPhase.PAUSED.value:
        return {"ok": False, "why": f"{name} 现在是 {t.phase}，不是 paused"}
    back = t.paused_at_phase or TopicPhase.TAGGED.value
    store.set_phase(name, back, paused_by="", paused_at_phase="")
    store.append_event(name, {"event": "topic.resumed", "to": back,
                              "who": who, "by": "human"})
    return {"ok": True, "phase": back}


def _action_close(payload: dict, store, name: str, actor: str, who: str,
                  claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.LEGACY.value):
        return {"ok": False, "why": f"{t.phase} 不能终止"}
    outcome = ((t.terminal_outcome or "failed")
               if t.phase == TopicPhase.FAILED.value else "cancelled")
    store.set_phase(name, TopicPhase.CLOSED.value,
                    terminal_outcome=outcome,
                    closed_reason=str(payload.get("reason")
                                      or "人工终止")[:200])
    store.append_event(name, {"event": "topic.closed", "by": who,
                              "reason": "human", "outcome": outcome})
    try:
        from agent_stack.flow import delivery_dispatch as DD
        DD.finalize_topic(store, name)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（收口失败留痕；finalize_topic 已落 pending 标记供对账重试）
        store.append_event(name, {
            "event": "delivery.finalize_failed",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    return {"ok": True, "phase": TopicPhase.CLOSED.value,
            "outcome": outcome}


def _action_nh_do(payload: dict, store, name: str, actor: str, who: str,
                  claimed_author: str, act: str) -> dict:
    from agent_stack.flow import human_actions as HA
    op = str(payload.get("op") or "").strip()
    iid = str(payload.get("id") or "").strip()
    note = str(payload.get("note") or "")
    if op == "resolve":
        # choice=结构化业务选项 id，落 resolved.choice（与驾驶舱
        # _cockpit_action 同形状，批4 前 console 侧透传缺失）。
        return HA.resolve(iid, note=note, who=actor,
                          choice=str(payload.get("choice") or ""))
    if op in ("allow", "deny"):
        # gate 镜像行真裁决：option 直达 decision_gate。此前
        # console 白名单不认 allow/deny，按钮点了回未知动作。
        return HA.resolve(iid, note=note, option=op, who=actor)
    if op == "gate_option":
        # gate 自定义裁决选项（provided 等）：option id 由
        # human_actions 校验，非法明确拒绝不打假收据。
        return HA.resolve(iid, note=note, who=actor,
                          option=str(payload.get("option") or ""))
    if op == "snooze":
        try:
            hours = min(max(int(payload.get("hours") or 168), 1), 168)
        except (TypeError, ValueError):
            hours = 168
        return HA.snooze(iid, f"{hours}h", who=actor)
    if op == "retry":
        return HA.retry(iid, phase=str(payload.get("phase") or ""),
                        who=actor, store=store)
    if op == "recover":
        return HA.recover(iid, phase=str(payload.get("phase") or ""),
                          who=actor, store=store)
    return {"ok": False, "why": f"未知待人工动作：{op!r}"}


def _action_nh_sig(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    if not (act in ("nh_resolve", "nh_snooze")):
        return {"ok": False, "why": f"未知提醒动作：{act}"}
    sig = str(payload.get("sig") or "").strip()
    if not (8 <= len(sig) <= 40) or not all(
            c in "0123456789abcdef" for c in sig):
        return {"ok": False, "why": "sig 无效（8-40 位 hex）"}
    from agent_stack.flow import human_actions as HA
    if act == "nh_resolve":
        out = HA.resolve(sig, note=str(payload.get("note") or ""), who=actor)
        what = "resolved"
    else:
        try:
            hours = min(max(int(payload.get("hours") or 24), 1), 168)
        except (TypeError, ValueError):
            hours = 24
        out = HA.snooze(sig, f"{hours}h", who=actor)
        what = "snoozed"
    if not out.get("ok"):
        return {"ok": False, "sig": sig,
                "why": str(out.get("why") or "处置失败")}
    return {"ok": True, "sig": sig, "what": what,
            "result": out.get("result") or "ok"}


def _action_priority(payload: dict, store, name: str, actor: str, who: str,
                     claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                   TopicPhase.LEGACY.value):
        return {"ok": False, "why": f"{t.phase} 不在队列里"}
    store.boost(name, on=(act == "prioritize"))
    store.append_event(name, {
        "event": "queue.boosted" if act == "prioritize"
                 else "queue.restored", "who": who})
    pos = next((i for i, x in enumerate(store.open_topics())
                if x.name == name), None)
    return {"ok": True, "queue_pos": pos}


def _action_submit(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    from agent_stack.flow import intake
    goal = str(payload.get("goal") or "").strip()
    if not goal:
        return {"ok": False, "why": "目标为空"}
    r = intake.submit(goal, origin="human",
                      submitted_by=actor,
                      channel="console", store=store,
                      note=(f"claimed_author:{claimed_author}"
                            if claimed_author else ""))
    return {"ok": True, "topic": r.topic.name, "phase": r.topic.phase,
            "priority": r.priority, "preempted": r.preempted}


def _action_set_limit(payload: dict, store, name: str, actor: str, who: str,
                      claimed_author: str, act: str) -> dict:
    from agent_stack import limits as L
    return L.set_value(str(payload.get("path") or ""),
                       payload.get("value"), who=who)


def _action_preset(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    from agent_stack import limits as L
    return L.apply_preset(str(payload.get("preset") or ""), who=who)


def _action_outbox(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    from agent_stack.store.outbox import Outbox
    item = str(payload.get("item") or "").strip()
    if not name or not item:
        return {"ok": False, "why": "审批必须指定 topic 和 item"}
    data = Outbox(store).decide(
        name, item, approved=(act == "outbox_approve"), who=actor)
    return {"ok": True, "topic": name, "id": item,
            "state": data.get("state")}


def _action_strategy(payload: dict, store, name: str, actor: str, who: str,
                     claimed_author: str, act: str) -> dict:
    from agent_stack.flow import strategy as S
    item = str(payload.get("item") or "").strip()
    if not item:
        return {"ok": False, "why": "缺少提案 id"}
    if act == "strategy_dismiss":
        return S.dismiss(item, who=who)
    return S.accept(store, item, who=who)


_ACTION_HANDLERS = {
    "intervene": _action_intervene,
    "quad_pause": _action_quad_pause,
    "quad_resume": _action_quad_resume,
    "quad_escalation_resolve": _action_quad_escalation_resolve,
    "pause": _action_pause,
    "resume": _action_resume,
    "close": _action_close,
    "nh_do": _action_nh_do,
    "nh_resolve": _action_nh_sig,
    "nh_snooze": _action_nh_sig,
    "prioritize": _action_priority,
    "deprioritize": _action_priority,
    "submit": _action_submit,
    "set_limit": _action_set_limit,
    "preset": _action_preset,
    "outbox_approve": _action_outbox,
    "outbox_reject": _action_outbox,
    "strategy_accept": _action_strategy,
    "strategy_dismiss": _action_strategy,
}


def _action(payload: dict, *, who: str = "web") -> dict:
    """控制台写动作实现；公开入口负责失效缓存。"""
    store = TopicStore()
    act = str(payload.get("action") or "").strip()
    name = str(payload.get("topic") or "").strip()
    actor = "dashboard-token" if who in ("web", "") else who
    claimed_author = str(payload.get("author") or "").strip()
    try:
        handler = _ACTION_HANDLERS.get(act)
        if handler is None:
            return {"ok": False, "why": f"未知动作：{act}"}
        return handler(payload, store, name, actor, who, claimed_author, act)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}


def action(payload: dict, *, who: str = "web") -> dict:
    try:
        return _action(payload, who=who)
    finally:
        _invalidate_cache()



__all__ = ["overview", "topics", "topic_detail", "sessions", "events",
           "agents_overview",
           "architecture", "settings", "action", "units", "topology",
           "topic_graph", "session_messages", "topic_timeline", "topic_topology",
           "topic_trace", "diagnostics",
           "delivery_outbox_view",
           "tasks_topology", "blackboard_state", "metrics", "LAYERS", "LAYER_DESC",
           "ROLE_FILE",
           "SERVICE_FILE",
           "ENTRYPOINTS", "PIPELINE", "PIPELINE_CN", "SIDES"]
