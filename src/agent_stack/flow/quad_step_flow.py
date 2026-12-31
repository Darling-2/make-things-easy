"""Quad topic 单步调度的子阶段辅助（从 quad_runner.step 拆出）。"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from agent_stack.contracts import TERMINAL_PHASES, FlowAction
from agent_stack.contracts.unit import QuadPhase, ScheduleState
from agent_stack.flow import budget_envelope as BE
from agent_stack.flow import critical_path as CP
from agent_stack.flow import intake as INTAKE
from agent_stack.flow import quad_intervention as QI
from agent_stack.flow import quad_escalation as QE
from agent_stack.flow.quad_context import (
    QuadBudgetExceeded, QuadContext, QuadInfra, QuadPauseRequested,
)
from agent_stack.ports import obslog as OBS
from agent_stack.store.topic import TopicPhase, now


import agent_stack.flow.quad_context as _Q_quad_context
import agent_stack.flow.quad_runner_planning as _Q_quad_runner_planning
import agent_stack.flow.quad_schedule as _Q_quad_schedule

def _step_terminal_check(ctx: QuadContext, fresh):
    if fresh.phase not in TERMINAL_PHASES:
        return None
    # Topic 已终态（人工 close / 根判失败 / 隔离 / 旧账）：不再推进树，
    # 也不做投影。挂起的人工介入在这里拒掉落账——终态 Topic 等不到
    # "下一拍"来清队列，不能永远挂在待人工清单里。
    try:
        _Q_quad_runner_planning.apply_pending_human(ctx.topics, ctx.topic)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（终态拒绝落账失败留痕，不阻返回 DONE）
        ctx.store.append_event(ctx.root_id, {
            "event": "intervention.apply_error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    return FlowAction.DONE.value, f"Topic 已终态（{fresh.phase}），不再推进"


def _step_apply_pending(ctx: QuadContext):
    from agent_stack.flow import cancel_queue as CQ
    CQ.consume_quad(ctx)
    try:
        _Q_quad_runner_planning.apply_pending_human(ctx.topics, ctx.topic)
    except Exception as exc:  # noqa: BLE001（意见落账失败留痕，pending 留存下拍重试）
        ctx.store.append_event(ctx.root_id, {
            "event": "intervention.apply_error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    try:
        QI.advance_pending(ctx.topics, ctx.topic)
    except QI.QuadInterventionError as exc:
        ctx.store.append_event(ctx.root_id, {"event": "unit.intervention.error",
                                             "error": str(exc)[:240]})
        _Q_quad_schedule._project_topic(ctx)
        return FlowAction.STAY.value, f"人工干预没停成：{exc}"
    try:
        governed = QI.apply_pending_governance(ctx.topics, ctx.topic)
        if governed:
            ctx.store.append_event(ctx.root_id, {
                "event": "unit.governance.applied", "results": governed[:4]})
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（治理队列失败留痕，不阻断主推进）
        ctx.store.append_event(ctx.root_id, {
            "event": "unit.governance.error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    _Q_quad_schedule._project_topic(ctx)
    topic = ctx.topics.load(ctx.topic)
    if topic.phase == TopicPhase.PAUSED.value:
        return FlowAction.STAY.value, "Quad Unit 已暂停"
    return None


def _step_recover_rework(ctx: QuadContext, rework_errors: list[dict]):
    ctx.store.append_event(ctx.root_id, {"event": "unit.rework.recovery_error",
                                         "errors": rework_errors[:3]})
    if any(row.get("partial_commit") for row in rework_errors):
        # 部分 Unit 已进入新 epoch，不能继续按旧调度推进，也不能把
        # journal 当可重试冲突无限 STAY。显式失败升级，交由人工核对
        # 剩余闭包后 reopen；若连升级记录都写不进去，仍保留 STAY。
        root = ctx.store.load(ctx.root_id)
        reason = "定向返工部分提交后无法补齐：" + str(
            rework_errors[0].get("error") or "")[:300]
        try:
            failed, _ = QE.fail(
                ctx, root, cause="targeted_rework_incomplete",
                label="F1", reason=reason,
                # 普通 WAITING/EXECUTING 必须记录真实失败相位；只有
                # 异常恢复出的 COMPLETED 根需要显式可恢复规划相位。
                resume_phase=QuadPhase.MACRO_PLANNING.value
                if root.phase == QuadPhase.COMPLETED.value else "")
        except Exception as exc:  # noqa: BLE001（升级失败不能伪造 ABORT；journal 仍在，下拍继续恢复）
            _Q_quad_schedule._project_topic(ctx)
            return FlowAction.STAY.value, (
                f"定向返工部分提交冲突且升级失败：{type(exc).__name__}: {exc}")
        _Q_quad_schedule._project_topic(ctx)
        return FlowAction.ABORT.value, failed.failure_reason
    _Q_quad_schedule._project_topic(ctx)
    return FlowAction.STAY.value, f"定向返工恢复未完成：{rework_errors[0]['error']}"


def _step_recover_pending(ctx: QuadContext):
    from agent_stack.flow import quad_rework as RW
    recovery_errors = QE.recover_pending(ctx.topics, ctx.topic)
    if recovery_errors:
        ctx.store.append_event(ctx.root_id, {"event": "unit.escalation.recovery_error",
                                             "errors": recovery_errors[:3]})
        _Q_quad_schedule._project_topic(ctx)
        return FlowAction.STAY.value, f"升级重开恢复未完成：{recovery_errors[0]['error']}"
    rework_errors = RW.recover_pending(ctx.store)
    if rework_errors:
        return _step_recover_rework(ctx, rework_errors)
    return None


def _step_select_ready(ctx: QuadContext):
    root = ctx.store.load(ctx.root_id)
    if root.terminal:
        _Q_quad_schedule._project_topic(ctx)
        return (FlowAction.DONE.value, f"Unit 根已终态：{root.phase}"), []
    # 结算熔断：上一拍实际用量越过硬上限时结果已落盘，这里暂停后续
    # 派发（新进程 ctx 无标记时按账面实际+预留复算，同样熔断）。
    budget_why = _Q_quad_context._hard_budget_reason(_Q_quad_context._budgets(ctx), root.usage or {})
    if not budget_why:
        # 人工上调预算后旧熔断标记失效，不误暂停已放行的 Topic。
        ctx.budget_exceeded_reason = ""
    if budget_why:
        _Q_quad_context._pause_for_budget(ctx, budget_why)
        _Q_quad_schedule._project_topic(ctx)
        return (FlowAction.STAY.value, f"budget:suspended {budget_why}"), []
    ok, why = _Q_quad_schedule._safe_refresh(ctx)
    if not ok:
        return (FlowAction.ABORT.value, why), []
    ready = []
    for uid in _Q_quad_schedule._preorder(ctx, ctx.root_id):
        u = ctx.store.load(uid)
        if not u.terminal and u.schedule_state == ScheduleState.READY.value:
            ready.append(u)
    ready = _Q_quad_schedule._ready_priority(ctx, ready)
    ready, gate_blocked = ctx.hooks.resolve("_filter_decision_gated")(ctx, ready)
    if gate_blocked and not ready:
        _Q_quad_schedule._project_topic(ctx)
        detail = "；".join(
            f"{u.unit_id} 等 gate "
            + ",".join(str(g.get("gate_id") or "?") for g in gates)
            for u, gates in gate_blocked)
        return (FlowAction.STAY.value,
                f"decision gate 待裁决，暂缓派发（不判失败）：{detail}"), []
    return None, ready


def _step_prepare_wave(ctx: QuadContext, ready: list):
    # 同 Topic 内并行几个 Unit 不另设小上限：请求数 = 当前就绪数，放行几路由
    # 统一系统准入（设计内存上限与真实硬件额度折算的会话槽 - 当前活跃）决定。
    # `unit.wave_size` 仍管兼容容器链（unit_runner），不再给 Quad 树压一层。
    try:
        from agent_stack.runtime.capacity import wave_target
        wave, why_capacity = wave_target(len(ready))
    except Exception as exc:
        wave, why_capacity = 1, f"capacity probe fallback: {type(exc).__name__}: {exc}"
        ctx.store.append_event(ctx.root_id, {"event": "unit.capacity.probe_fallback",
                                             "why": why_capacity[:180]})
    if int(wave or 0) <= 0:
        _Q_quad_schedule._project_topic(ctx)
        return (FlowAction.STAY.value, f"资源闸门暂缓启动 Unit：{why_capacity}"), 0, why_capacity, ready
    wave = max(1, min(int(wave), len(ready)))
    try:
        _budgets_now = _Q_quad_context._budgets(ctx)
        _root_env = BE.envelope(ctx.store.list(), ctx.root_id, {
            "calls": _budgets_now["topic_max_calls"],
            "tokens": _budgets_now["topic_max_tokens"],
            "active_s": _budgets_now["topic_max_active_wall_h"] * 3600})
        _conv = _Q_quad_runner_planning._convergence_state(ctx, _root_env)
        # 收敛状态落账会 bump root rev；ready 里是旧快照，
        # 不刷新会在 step 内 CAS 冲突把预算暂停误报成异常。
        ready = [ctx.store.load(u.unit_id) for u in ready]
        _cap = int(_conv["actions"].get("wave_cap") or 0)
        if _cap and wave > _cap:
            # 收敛模式动作：串行推进，把剩余预算留给整合与终审，
            # 而不是继续并行扩散。恢复过迟滞带后自动放宽。
            wave = _cap
            # 只跑关键路径：非关键 ready 本拍不补位（下一拍重算，
            # 链推进后自然轮到），整合相位（等待/聚合）保留——
            # 收口动作不该被关键路径过滤饿死。
            try:
                _analysis = CP.analyze(ctx.store.list())
                _crit = CP.critical_ids(
                    [u.unit_id for u in ready], _analysis)
            except Exception:  # noqa: BLE001  # noqa: swallow（过滤失败回落全队列串行）
                _crit = set()
            if _crit:
                _keep = [u for u in ready
                         if u.unit_id in _crit or u.phase in {
                             QuadPhase.WAITING_CHILDREN.value,
                             QuadPhase.AGGREGATING.value}]
                if _keep and len(_keep) < len(ready):
                    ctx.store.append_event(ctx.root_id, {
                        "event": "unit.budget.degradation",
                        "action": "critical_path_only",
                        "level": _conv["level"],
                        "kept": [u.unit_id for u in _keep],
                        "deferred": [u.unit_id for u in ready
                                     if u not in _keep]})
                    ready = _keep
            ctx.store.append_event(ctx.root_id, {
                "event": "unit.budget.degradation",
                "action": f"wave_capped_{_cap}",
                "level": _conv["level"], "ratio": _conv["ratio"],
                "spent": _root_env["spent"]})
    except Exception:  # noqa: BLE001  # noqa: swallow（降级探测失败不阻断调度）
        pass
    return None, wave, why_capacity, ready


def _run_candidate(ctx: QuadContext, unit):
    from agent_stack.runtime import capacity as CAP
    uid = unit.unit_id
    try:
        # 同 Topic 内并行 Unit 的优先级高于其他 Topic；Unit 内部
        # 的 task 波次会在更内层覆盖成最高优先级。
        with CAP.priority_scope(CAP.PRIORITY_UNIT):
            return uid, ctx.hooks.resolve("_step_unit")(ctx, unit), ""
    except QuadPauseRequested as exc:
        OBS.log_event(OBS.get_logger(__name__), "quad.unit.isolated",
                      level=OBS.WARNING, topic=ctx.topic,
                      unit_id=uid, kind="pause")
        OBS.counter("quad_unit_isolated", {"kind": "pause"})
        return uid, (FlowAction.STAY.value, str(exc)), "pause"
    except QuadBudgetExceeded as exc:
        OBS.log_event(OBS.get_logger(__name__), "quad.unit.isolated",
                      level=OBS.WARNING, topic=ctx.topic,
                      unit_id=uid, kind="budget")
        OBS.counter("quad_unit_isolated", {"kind": "budget"})
        return uid, (FlowAction.STAY.value, str(exc)), "budget"
    except QuadInfra as exc:
        fresh = ctx.store.load(uid)
        streak = int(fresh.infra_streak or 0) + 1
        ctx.store.update(uid, expected_rev=fresh.rev,
                         infra_streak=streak, last_infra_at=now())
        ctx.store.append_event(uid, {"event": "unit.infra", "streak": streak,
                                     "why": str(exc)[:240]})
        kind = "infra_pause" if streak >= ctx.infra_pause_streak else "infra"
        OBS.log_event(OBS.get_logger(__name__), "quad.unit.isolated",
                      level=OBS.WARNING, topic=ctx.topic,
                      unit_id=uid, kind=kind, streak=streak)
        OBS.counter("quad_unit_isolated", {"kind": kind})
        return uid, (FlowAction.STAY.value, str(exc)), kind
    except Exception as exc:
        fresh = ctx.store.load(uid)
        rounds = dict(fresh.rounds or {})
        streak = int(rounds.get("step_error") or 0) + 1
        rounds["step_error"] = streak
        ctx.store.update(uid, expected_rev=fresh.rev, rounds=rounds)
        ctx.store.append_event(uid, {"event": "unit.error",
            "error": f"{type(exc).__name__}: {exc}", "streak": streak})
        kind = "error_pause" if streak >= ctx.error_pause_streak else "error"
        OBS.log_event(OBS.get_logger(__name__), "quad.unit.isolated",
                      level=OBS.WARNING, topic=ctx.topic,
                      unit_id=uid, kind=kind, streak=streak,
                      error_type=type(exc).__name__)
        OBS.counter("quad_unit_isolated", {"kind": kind})
        return uid, (FlowAction.STAY.value,
                     f"Unit 步骤异常：{type(exc).__name__}: {exc}"), kind


def _execute_ready_wave(ctx: QuadContext, ready: list, wave: int) -> list:
    outcomes = []
    # 连续补位而非波次屏障：任一 Unit 完成立即补入下一个 ready，
    # 慢 Unit 不再拖住整波；出现 fatal 信号则停止补位、先处理暂停。
    queue = list(ready[wave:])
    with ThreadPoolExecutor(max_workers=wave, thread_name_prefix="quad-unit") as pool:
        pending = {pool.submit(_run_candidate, ctx, unit) for unit in ready[:wave]}
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                outcomes.append(future.result())
            fatal_now = any(kind in {"pause", "budget", "infra_pause",
                                     "error_pause"}
                            for _uid, _res, kind in outcomes)
            while queue and not fatal_now and len(pending) < wave:
                nxt = queue.pop(0)
                try:
                    fresh = ctx.store.load(nxt.unit_id)
                except Exception:  # noqa: BLE001  # noqa: swallow（补位前重读失败则跳过该 Unit，下一拍再调度）
                    continue
                if fresh.terminal or fresh.schedule_state != ScheduleState.READY.value:
                    continue
                pending.add(pool.submit(_run_candidate, ctx, fresh))
    return outcomes


def _handle_fatal_outcome(ctx: QuadContext, outcomes: list, ready: list):
    fatal_id, fatal_kind = ctx.hooks.resolve("_wave_fatal")(outcomes)
    if fatal_kind == "pause":
        # 必须暂停**触发暂停的那个 Unit**：波里其他 Unit 的 ready[0]
        # 未必处于 requested/pausing 态，advance 会静默 no-op 并拖一拍。
        QI.advance(ctx.topics, ctx.topic, fatal_id or ready[0].unit_id)
        _Q_quad_schedule._project_topic(ctx)
        return FlowAction.STAY.value, "人工干预已到安全点，Unit 暂停"
    if fatal_kind == "budget":
        _Q_quad_context._pause_for_budget(ctx, "并行 Unit 触发根预算硬闸")
        _Q_quad_schedule._project_topic(ctx)
        return FlowAction.STAY.value, "budget:suspended 并行 Unit 触发根预算硬闸"
    if fatal_kind == "infra_pause":
        _Q_quad_context._pause_for_infra(ctx, fatal_id, ctx.store.load(fatal_id).infra_streak,
                            "并行 Unit 连续基础设施故障")
        _Q_quad_schedule._project_topic(ctx)
        return FlowAction.STAY.value, "infra:suspended 并行 Unit 连续基础设施故障"
    if fatal_kind == "error_pause":
        why = next((w for uid, (a, w), k in outcomes
                    if uid == fatal_id and k == "error_pause"), "")
        ctx.hooks.resolve("_pause_for_error")(ctx, fatal_id, why)
        if ctx.topics.load(ctx.topic).phase == TopicPhase.PAUSED.value:
            _Q_quad_schedule._project_topic(ctx)
        return FlowAction.STAY.value, (
            f"error:suspended Unit {fatal_id} 连续步骤异常，待人工 quad_resume")
    return None
