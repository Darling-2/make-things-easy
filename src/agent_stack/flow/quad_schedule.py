"""Quad Topic 投影与调度（自 quad_runner 拆出，行为不变）。

Topic.phase 兼容投影、就绪/阻塞调度刷新、前序遍历与就绪优先级
只读 Unit 树状态并写投影/调度字段，不推进阶段——与阶段机分离后
quad_runner 只留单步推进。quad_runner 以同名再导出。
"""
from __future__ import annotations

from agent_stack.contracts import TERMINAL_PHASES
from agent_stack.contracts.unit import QuadPhase, QuadUnit, ScheduleState
from agent_stack.flow import quad_escalation as QE
from agent_stack.flow.quad_context import QuadContext
from agent_stack.store.topic import TopicPhase


def _project_paused(ctx: QuadContext, topic, *, control_state: str) -> None:
    """暂停投影幂等：字段一致且 paused_at 已打戳就不重写（保 updated_at）。

    以前每 tick 重写一次 paused 容器 → updated_at 每拍刷新：resume_paused
    的「最后暂停的最先恢复」逆序失效（全部并列最新），autonomy 空闲判定
    永远看到"主线刚活动过"，账本还多出无意义写盘。
    """
    total = len(ctx.store.list())
    if (topic.phase == TopicPhase.PAUSED.value and topic.paused_at
            and topic.engine_version == "quad_step_v1"
            and topic.unit_id == ctx.root_id
            and topic.root_topic_id == ctx.root_id
            and topic.control_state == control_state
            and topic.total_units == total):
        return
    ctx.topics.set_phase(ctx.topic, TopicPhase.PAUSED.value,
                         engine_version="quad_step_v1", unit_id=ctx.root_id,
                         root_topic_id=ctx.root_id, control_state=control_state,
                         total_units=total)


def _project_topic(ctx: QuadContext) -> None:
    topic = ctx.topics.load(ctx.topic)
    if topic.phase in TERMINAL_PHASES:
        # 人工 close / 失败 / 隔离是 Topic 层终态，树里的 root 即便还没到
        # COMPLETED 也不能把它翻回 running——投影曾是单向的，被终止的
        # Topic 会在下一拍被引擎"复活"继续烧调用。
        return
    root = ctx.store.load(ctx.root_id)
    if root.control_state in {"requested", "pausing", "paused"}:
        _project_paused(ctx, topic, control_state="suspended")
        return
    if topic.phase == TopicPhase.PAUSED.value:
        _project_paused(ctx, topic, control_state=topic.control_state)
        return
    if root.phase == QuadPhase.COMPLETED.value:
        phase, outcome = TopicPhase.CLOSED.value, "succeeded"
    elif root.phase == QuadPhase.FAILED.value:
        phase, outcome = TopicPhase.FAILED.value, "failed"
    else:
        phase, outcome = TopicPhase.RUNNING.value, ""
    ctx.topics.set_phase(
        ctx.topic, phase, engine_version="quad_step_v1", unit_id=ctx.root_id,
        root_topic_id=ctx.root_id, unit_kind="container", depth=0,
        control_state="active", terminal_outcome=outcome,
        total_units=len(ctx.store.list()),
    )
    if phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
        # 关单即收口 + 外部回执：Quad 此前只改 Topic 相位，交付包与回执
        # 要等维护任务/人工补发。这里把收口放进同一拍，失败只留痕，
        # 不反向影响 Unit 终态。
        try:
            from agent_stack.flow import delivery_dispatch as DD
            DD.finalize_topic(ctx.topics, ctx.topic)
        except Exception as exc:  # noqa: BLE001  # fail-open
            ctx.store.append_event(ctx.root_id, {
                "event": "delivery.finalize_failed",
                "why": f"{type(exc).__name__}: {exc}"[:240]})


def _refresh_schedule(ctx: QuadContext) -> None:
    units = ctx.store.list()
    by_id = {u.unit_id: u for u in units}
    for u in units:
        if u.parent_id and u.parent_id not in by_id:
            raise ValueError(f"Unit 父节点不存在：{u.unit_id}→{u.parent_id}")
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(uid: str) -> None:
        if uid in visiting:
            raise ValueError(f"Unit 等待环：{uid}")
        if uid in visited:
            return
        visiting.add(uid)
        for dep in [*(by_id[uid].depends_on or []),
                    *(by_id[uid].children_ids or [])]:
            if dep not in by_id:
                raise ValueError(f"Unit 等待目标不存在：{uid}→{dep}")
            visit(dep)
        visiting.remove(uid)
        visited.add(uid)

    for u in units:
        visit(u.unit_id)
    for u in units:
        if u.terminal or u.control_state == "retired":
            continue
        if u.control_state in {"requested", "pausing", "paused"}:
            blockers = ["intervention"]
        else:
            retired_deps = [d for d in u.depends_on
                            if by_id[d].control_state == "retired"]
            if retired_deps:
                # 依赖被人工退役/替代后，等待边永远不会满足；fail-closed
                # 比无声阻塞好，依赖方需要重新规划或走人工重开。
                QE.fail(ctx, u, cause="dependency_retired", label="dependencies",
                        reason=f"依赖 Unit 已退役：{retired_deps[0]}",
                        source_ids=retired_deps)
                ctx.store.append_event(u.unit_id, {"event": "unit.dependency.retired",
                                                   "dependencies": retired_deps})
                continue
            retired_children = [x for x in u.children_ids
                                if x in by_id
                                and by_id[x].control_state == "retired"
                                and not by_id[x].superseded_by]
            if retired_children:
                QE.fail(ctx, u, cause="child_retired", label="children",
                        reason=f"子 Unit 已退役：{retired_children[0]}",
                        source_ids=retired_children)
                ctx.store.append_event(u.unit_id, {"event": "unit.child.retired",
                                                   "children": retired_children})
                continue
            failed_deps = [d for d in u.depends_on if by_id[d].phase == QuadPhase.FAILED.value]
            if failed_deps:
                QE.fail(ctx, u, cause="dependency_failed", label="dependencies",
                        reason=f"依赖 Unit 失败：{failed_deps[0]}",
                        source_ids=failed_deps)
                ctx.store.append_event(u.unit_id, {"event": "unit.dependency.failed",
                                                   "dependencies": failed_deps})
                continue
            # 等待父级不因单个子失败被全局熔断：_waiting_children 在全部
            # 子节点终态后做部分交付决策；健康兄弟在此期间继续推进。
            def _dep_satisfied(dep_id: str) -> bool:
                if by_id[dep_id].phase == QuadPhase.COMPLETED.value:
                    return True
                # 契约级提前发布：承诺接口已 READY 可提前消费，不死等整棵子树。
                try:
                    from agent_stack.flow import quad_contracts as QC
                    return QC.export_dep_satisfied(ctx.store, u, dep_id)
                except Exception:  # noqa: BLE001  # noqa: swallow（早发布判定失败按未满足等待）
                    return False

            blockers = [d for d in u.depends_on if not _dep_satisfied(d)]
            if u.phase == QuadPhase.WAITING_CHILDREN.value:
                blockers.extend(
                    x for x in u.children_ids
                    if not by_id[x].terminal
                    and by_id[x].control_state != "retired"
                    and not by_id[x].superseded_by)
        state = ScheduleState.BLOCKED.value if blockers else ScheduleState.READY.value
        if u.schedule_state != state or u.blocked_by != blockers:
            was_blocked = u.schedule_state == ScheduleState.BLOCKED.value
            u = ctx.store.update(u.unit_id, expected_rev=u.rev,
                                 schedule_state=state, blocked_by=blockers)
            if was_blocked and not blockers:
                ctx.store.append_event(u.unit_id, {"event": "unit.wakeup",
                                                   "deps": list(u.depends_on)})


def _safe_refresh(ctx: QuadContext) -> tuple[bool, str]:
    """刷新调度；失败时把根 Unit 记为失败并投影 Topic（调用方直接返回）。

    调度图损坏（父/依赖缺失、等待环）不是 Unit 产物失败，但没有安全的
    继续路径：fail-closed 比带着坏图空转好。首次调度与波后重算共用这一处，
    避免第二次刷新漏掉 try 而把异常抛穿推进器。
    """
    try:
        _refresh_schedule(ctx)
        return True, ""
    except Exception as exc:  # noqa: BLE001（任何调度图错误都必须转成根失败）
        root, _ = QE.fail(ctx, ctx.store.load(ctx.root_id),
                          cause="scheduler_failed", label="scheduler",
                          reason=f"Unit 调度失败：{exc}")
        _project_topic(ctx)
        return False, root.failure_reason


def _preorder(ctx: QuadContext, uid: str):
    """前序遍历（父 → 子从左到右）。

    显式栈而不是递归：树深由预算动态决定，深树不应撞 Python 递归上限；
    `seen` 是最后一道防环保险（调度前已有全图环检测）。
    """
    stack = [uid]
    seen: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        yield cur
        stack.extend(reversed(ctx.store.load(cur).children_ids))



def _ready_priority(ctx: QuadContext, ready: list[QuadUnit]) -> list[QuadUnit]:
    """就绪队列按关键路径而非前序遍历排序。

    优先级：能解锁的下游越多越先；已进入执行/等待整合的先于新开工；
    深层叶子先于浅层新分支（先收敛再扩散）；最后按 created_seq 防饥饿。
    这是确定性启发式，真实价值密度需由基准校准。
    """
    units = ctx.store.list()
    by_id = {u.unit_id: u for u in units}
    dependents: dict[str, set[str]] = {u.unit_id: set() for u in units}
    for unit in units:
        for dep in unit.depends_on or []:
            if dep in dependents:
                dependents[dep].add(unit.unit_id)
        if unit.parent_id in dependents:
            # 父级等待子级：完成子级解锁父级，而不是反过来。
            dependents[unit.unit_id].add(unit.parent_id)

    def downstream(uid: str) -> int:
        # 只计未终态下游：已完成/失败的 dependents 不再被解锁，
        # 计入会让老分支价值虚高、饿死真正关键路径（capability 线）。
        seen: set[str] = set()
        stack = [x for x in (dependents.get(uid) or [])
                 if x in by_id and not by_id[x].terminal]
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in by_id or by_id[cur].terminal:
                continue
            seen.add(cur)
            stack.extend(dependents.get(cur) or [])
        return len(seen)

    def depth(unit: QuadUnit) -> int:
        value, cur, seen = 0, unit, {unit.unit_id}
        while cur.parent_id and cur.parent_id in by_id and cur.parent_id not in seen:
            value += 1
            seen.add(cur.parent_id)
            cur = by_id[cur.parent_id]
        return value

    phase_rank = {
        QuadPhase.WAITING_CHILDREN.value: 0,
        QuadPhase.AGGREGATING.value: 1,
        QuadPhase.EXECUTING.value: 2,
        QuadPhase.MACRO_PLANNING.value: 3,
        QuadPhase.EXPLORING.value: 4,
        QuadPhase.MICRO_PLANNING.value: 5,
        QuadPhase.INIT.value: 6,
    }
    seqs = [int(u.created_seq or 0) for u in ready]
    oldest = min(seqs) if seqs else 0
    try:
        from agent_stack.flow import calibration as CAL
        downstream_weight = float(CAL.current().get(
            "scheduling_downstream_weight", 10.0))
    except Exception:  # noqa: BLE001  # noqa: swallow（校准层不可用回落设计权重，调度不被拖垮）
        downstream_weight = 10.0

    def score(u: QuadUnit) -> float:
        # Value density + aging: downstream unlocks dominate, but a unit
        # waiting far behind the oldest ready seq eventually outranks
        # fresh high-fanout work, so nothing starves indefinitely.
        # downstream 权重由校准层按返工率有界自调（5~20）。
        # seq 差只是创建序代理、不是等待时长；惩罚封顶，避免持续
        # 建新分支时新关键路径被无界压到队尾（假老化修正）。
        age = min(40, max(0, int(u.created_seq or 0) - oldest))
        share = (u.spec or {}).get("budget_share")
        cost = float(share) if isinstance(share, (int, float)) and share else 0.25
        return (downstream(u.unit_id) * downstream_weight / (0.5 + cost)
                + (7 - phase_rank.get(u.phase, 7)) * 2.0
                + depth(u) * 1.0
                - age * 0.5)

    return sorted(ready, key=lambda u: (-score(u), int(u.created_seq or 0),
                                        u.unit_id))

