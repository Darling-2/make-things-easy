"""Quad Topic 投影与调度（自 quad_runner 拆出，行为不变）。

Topic.phase 兼容投影、就绪/阻塞调度刷新、前序遍历与就绪优先级
只读 Unit 树状态并写投影/调度字段，不推进阶段——与阶段机分离后
quad_runner 只留单步推进。quad_runner 以同名再导出。
"""
from __future__ import annotations

from agent_stack.contracts import TERMINAL_PHASES
from agent_stack.contracts.unit import QuadPhase, QuadUnit, ScheduleState
from agent_stack.flow import critical_path as CP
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


def _topic_lesson_tick(ctx, topic: str, outcome: str) -> None:
    """终态按配额触发教训提炼（autonomy.lessons_every_n_topics，默认每 8 个 1 次）。"""
    try:
        from agent_stack.flow import lessons as LS
        if not LS.lessons_enabled():
            return
        from agent_stack.flow.autonomy_state import load_state, _save
        from agent_stack.runtime.paths import life_dir
        st = load_state()
        n = int(st.get("topic_lessons_seen") or 0) + 1
        st["topic_lessons_seen"] = n
        try:
            from agent_stack import limits as L
            every = int(L.get("autonomy.lessons_every_n_topics", 8) or 0)
        except Exception:  # noqa: BLE001 # noqa: swallow（面板读不到按默认配额）
            every = 8
        _save(st)
        if every <= 0 or (n - 1) % every != 0:
            return
        kind = "landed" if outcome == "succeeded" else "failed"
        LS.distill(ctx.topics, topic, kind=kind, life_dir=life_dir(),
                   attempts=1)
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（教训提炼失败不影响关单投影）
        try:
            ctx.store.append_event(ctx.root_id, {
                "event": "topic.lesson.tick_failed",
                "why": f"{type(exc).__name__}: {exc}"[:160]})
        except Exception:  # noqa: BLE001 # noqa: swallow（事件兜底失败静默，教训本就是锦上添花）
            pass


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
    terminal = phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value)
    if terminal:
        # 先落收口意图再翻相位：若在 set_phase 之后、finalize_topic 之前
        # 进程被 kill -9，没有异常路径可写 pending；预写 marker 让下一拍
        # retry_pending_finalize 自动补齐交付收口与回执。
        try:
            from agent_stack.flow import delivery_dispatch as DD
            DD.mark_finalize_pending(ctx.topics, ctx.topic)
        except Exception as exc:  # noqa: BLE001  # fail-open
            ctx.store.append_event(ctx.root_id, {
                "event": "delivery.finalize_pending_failed",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
    ctx.topics.set_phase(
        ctx.topic, phase, engine_version="quad_step_v1", unit_id=ctx.root_id,
        root_topic_id=ctx.root_id, unit_kind="container", depth=0,
        control_state="active", terminal_outcome=outcome,
        total_units=len(ctx.store.list()),
    )
    if terminal:
        # 这里把收口放进同一拍，失败只留痕，不反向影响 Unit 终态。
        try:
            from agent_stack.flow import delivery_dispatch as DD
            DD.finalize_topic(ctx.topics, ctx.topic)
        except Exception as exc:  # noqa: BLE001  # fail-open
            ctx.store.append_event(ctx.root_id, {
                "event": "delivery.finalize_failed",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        _topic_lesson_tick(ctx, ctx.topic, outcome)


def _validate_unit_graph(units: list[QuadUnit], by_id: dict[str, QuadUnit]) -> None:
    """父节点存在 + 显式栈 DFS 环检测（错误文案与递归版一致）。"""
    for u in units:
        if u.parent_id and u.parent_id not in by_id:
            raise ValueError(f"Unit 父节点不存在：{u.unit_id}→{u.parent_id}")
    # 显式栈 DFS：树深由预算动态决定（max_depth=0 不封顶），递归版在
    # 长链 Unit 树上会撞 Python 递归上限，把可调度的图误报成"等待环"。
    # color: 1=访问中，2=已完成；错误信息与递归版一致。
    color: dict[str, int] = {}
    for u in units:
        if color.get(u.unit_id) == 2:
            continue
        stack: list[tuple[str, bool]] = [(u.unit_id, False)]
        while stack:
            uid, exiting = stack.pop()
            if exiting:
                color[uid] = 2
                continue
            state = color.get(uid)
            if state == 2:
                continue
            if state == 1:
                raise ValueError(f"Unit 等待环：{uid}")
            color[uid] = 1
            stack.append((uid, True))
            deps = [*(by_id[uid].depends_on or []),
                    *(by_id[uid].children_ids or [])]
            for dep in reversed(deps):
                if dep not in by_id:
                    raise ValueError(f"Unit 等待目标不存在：{uid}→{dep}")
                if color.get(dep) == 1:
                    raise ValueError(f"Unit 等待环：{dep}")
                if color.get(dep) != 2:
                    stack.append((dep, False))


def _schedule_fail_graph(ctx: QuadContext, u: QuadUnit,
                         by_id: dict[str, QuadUnit]) -> bool:
    """依赖/子节点退役或失败时把 u 标失败；返回 True 表示已处理。"""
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
        return True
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
        return True
    failed_deps = [d for d in u.depends_on
                   if by_id[d].phase == QuadPhase.FAILED.value]
    if failed_deps:
        QE.fail(ctx, u, cause="dependency_failed", label="dependencies",
                reason=f"依赖 Unit 失败：{failed_deps[0]}",
                source_ids=failed_deps)
        ctx.store.append_event(u.unit_id, {"event": "unit.dependency.failed",
                                           "dependencies": failed_deps})
        return True
    return False


def _dep_satisfied(ctx: QuadContext, u: QuadUnit, by_id: dict[str, QuadUnit],
                   dep_id: str) -> bool:
    if by_id[dep_id].phase == QuadPhase.COMPLETED.value:
        return True
    # 契约级提前发布：承诺接口已 READY 可提前消费，不死等整棵子树。
    try:
        from agent_stack.flow import quad_contracts as QC
        return QC.export_dep_satisfied(ctx.store, u, dep_id)
    except Exception:  # noqa: BLE001  # noqa: swallow（早发布判定失败按未满足等待）
        return False


def _blockers_for_unit(ctx: QuadContext, u: QuadUnit,
                       by_id: dict[str, QuadUnit]) -> list[str] | None:
    """计算 u 的阻塞项；u 因依赖/子节点退役或失败被标失败时返回 None。"""
    if u.control_state in {"requested", "pausing", "paused"}:
        return ["intervention"]
    if _schedule_fail_graph(ctx, u, by_id):
        return None
    # 等待父级不因单个子失败被全局熔断：_waiting_children 在全部
    # 子节点终态后做部分交付决策；健康兄弟在此期间继续推进。
    blockers = [d for d in u.depends_on
                if not _dep_satisfied(ctx, u, by_id, d)]
    if u.phase == QuadPhase.WAITING_CHILDREN.value:
        blockers.extend(
            x for x in u.children_ids
            if not by_id[x].terminal
            and by_id[x].control_state != "retired"
            and not by_id[x].superseded_by)
    return blockers


def _inject_ready_exports(ctx: QuadContext, u: QuadUnit) -> None:
    """READY 导出载荷注入消费者 inherit_context.ready_exports。

    只在载荷集合变化时写（去重比对），避免每拍刷新都写 unit。
    """
    if not (u.inherit_context or {}).get("export_deps"):
        return
    try:
        from agent_stack.flow import quad_contracts as QC
        payloads = QC.ready_export_payloads(ctx.store, u)
    except Exception:  # noqa: swallow（载荷读不到不阻断调度，等待判定已 fail-closed）
        return
    if not payloads:
        return
    fresh = ctx.store.load(u.unit_id)
    merged = dict(fresh.inherit_context or {})
    if merged.get("ready_exports") == payloads:
        return
    merged["ready_exports"] = payloads
    try:
        ctx.store.update(u.unit_id, expected_rev=fresh.rev,
                         inherit_context=merged)
    except RuntimeError:  # noqa: swallow（CAS 冲突下一拍再注入）
        return
    ctx.store.append_event(u.unit_id, {
        "event": "unit.export.ready_injected",
        "keys": [p["key"] for p in payloads]})


def _refresh_schedule(ctx: QuadContext) -> None:
    units = ctx.store.list()
    by_id = {u.unit_id: u for u in units}
    _validate_unit_graph(units, by_id)
    for u in units:
        if u.terminal or u.control_state == "retired":
            continue
        blockers = _blockers_for_unit(ctx, u, by_id)
        if blockers is None:
            continue
        state = ScheduleState.BLOCKED.value if blockers else ScheduleState.READY.value
        if not blockers:
            _inject_ready_exports(ctx, u)
            u = ctx.store.load(u.unit_id)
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
    # 关键路径分析（链长含剩余份额权重）+ 下游计数同源一次算清
    # （capability 线）：计数分不清宽而浅与窄而深，链长决定总工期。
    # 分析失败回落空表（链长/下游按 0），调度不被评分拖垮。
    try:
        analysis = CP.analyze(units)
    except Exception:  # noqa: BLE001  # noqa: swallow（关键路径是评分增强，失败回落）
        analysis = {}

    def downstream(uid: str) -> int:
        return int((analysis.get(uid) or {}).get("downstream") or 0)

    def chain_length(uid: str) -> float:
        return float((analysis.get(uid) or {}).get("length") or 0)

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
        # 链长权重 20.0：链长是份额量纲（典型 0.2~1.5），须压过
        # 宽而浅的 downstream 计数，但不淹没整合优先/老化项。
        return (downstream(u.unit_id) * downstream_weight / (0.5 + cost)
                + chain_length(u.unit_id) * 20.0
                + (7 - phase_rank.get(u.phase, 7)) * 2.0
                + depth(u) * 1.0
                - age * 0.5)

    return sorted(ready, key=lambda u: (-score(u), int(u.created_seq or 0),
                                        u.unit_id))

