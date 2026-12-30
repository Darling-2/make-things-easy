"""推进器入口 —— 每个 tick 选容器 Topic、并行路由到对应引擎。

本文件只负责三件事：恢复被暂停的 Topic、消费人工介入、把每个可运行的
Quad Topic 交给 `engine_router.step`（唯一引擎）。经典十相位机已整体
移出（2026-11-19），`panel_limits` 只保留容器调度仍读取的旋钮。

**让位只在阶段边界检查**。不在阶段中间让位：中间让位会留下半个产物
和一条 orphaned 租约，代价比等一轮大。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from agent_stack.contracts import FlowAction, TopicPhase
from agent_stack.flow import intake
from agent_stack.flow import intervention as IV
from agent_stack.store.topic import TopicStore

# 各阶段的轮数上限。**读一次就固化在 ctx 里**：一个 topic 跑到一半
# 面板改了上限，不该让这一轮的行为突然变化（审计不可复现）。
#
# 这里的值是**出厂默认**，不是最终值：`panel_limits()` 会拿面板
# (`flow.*` 那一组) 覆盖它。以前这张表只有代码能改，而面板上"系统有多努力"
# 那几行读不到它——写着一个调不动的默认值比没有默认值更糟，它看起来像门禁，
# 实际拦不住任何东西。
#
# 两类轮数分工不同，别混：
#   · `*_rounds`（discovery/plan/assembly/final/running）= **环外**有几班的机会，
#     每一班都带着上一轮检查者的意见接着做（`topic.review_feedback`）；
#   · `review_rounds` = **环内**那条"生产 ⇄ 审查 ⇄ 返工 ⇄ 再审"最多走几轮，
#     探索、规划、每个工作流、汇总**共用这一个数**——它们是同一个循环
#     （`review_loop`），预算当然也该是同一个。
DEFAULTS = {
    "discovery_rounds": 3,
    "plan_rounds": 3,
    "review_rounds": 3,
    "running_rounds": 5,
    "assembly_rounds": 3,
    "final_rounds": 2,
    "assembly_rework": 2,      # 汇总打回工作流的最多次数
    "max_steps": 80,
    # 同优先级时间片（秒）。单通道推进器不能只靠 FIFO：一个卡住的旧 topic
    # 会把后面的 P0 饿住（m3 实测 20h）。到点且还有同档 peer 时让位。
    "max_topic_slice_s": 1800,
    # 上游连续不可用几次就暂停自保（不记进产物账，见 `_h_final_review`）
    "infra_rounds": 3,
    # 自暂停（upstream / budget）后多久才允许自动恢复，见 `intake.resume_paused`
    "resume_cooldown_s": 900,
    # 波内并行度：同波写集不相交的部分**真的同时**起会话（1 = 串行）。
    # 这只是意愿值，实际并行数还要过 `capacity.plan_parallelism` 的内存闸。
    "wave_concurrency": 64,
    # 同一会话槽最多交接几次（agents/base.act 读）。到顶按预算问题 BLOCKED
    # 转人工，不让"交接-超限-再交接"滚成死循环。
    "max_handoffs": 3,
    # 上下文交接阈值（agents/context.tracker() 读）。交接没有占比早触发
    # （用户口径：窗口满→压缩反复多次之后才交），只有压缩次数与硬超窗。
    "handoff_window": 131072,
    "handoff_compress_limit": 2,
}

#: 终审连续上游失败的计数键。它和 `TopicPhase.*` 一起存在 `topic.rounds` 里，
#: 但**不是一个阶段**——它是"连续"计数，跑成功一次就清零，所以不能用
#: `bump_round` 那套只增不减的账本写法（见 `TopicStore.set_round`）。


def panel_limits() -> dict:
    """DEFAULTS ⇐ 面板 `flow.*`。延迟 import：`limits` 会去读磁盘上的面板文件。

    调用时机是**每次建 Context**（= 每次 `run_once`，也就是每个 tick），
    不是模块 import 时——"网页端改完下一轮生效"是这一整套面板的既定语义
    （见 `limits.overlay_pipeline` 的同一段说明）。

    面板读失败就退回 `DEFAULTS`：这一层是循环
    的心脏，一次 `AttributeError` 不该让整晚的推进停摆。（`limits.load()` 对
    **坏文件**已经返回 SAFE_FALLBACK，这里挡的是比那更糟的意外——比如面板
    模块本身被改动后抛异常。）
    """
    out = dict(DEFAULTS)
    try:
        from agent_stack import limits as L
        overlay = L.overlay_flow()
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了照旧跑，用出厂值）
        return out
    for k, v in overlay.items():
        if v is not None:
            out[k] = v
    return out


@dataclass
class Context:
    store: TopicStore
    log: Callable[[str], None] = lambda m: None
    limits: dict = field(default_factory=panel_limits)
    # 忙时维护钩子（依赖注入，src 不反向 import scripts/due）。`run_once`
    # 在路由出实际推进（results_head 非空）后调用一次——实测 2026-11-15：
    # 推进器忙起来，manager_patrol/checker_calibration/supply_learn 全部饿到
    # 超期 4-6h 没人派。节流由注入方负责（scripts/flow.py `_busy_maintenance`
    # 5 分钟一次），派发本身走 systemd-run（agent-due.service），不占推进器
    # 时间片。
    maintenance: Callable[[], object] | None = None

    # 停止/急停的探针。**由调用方注入**，flow 层不去读信号量或磁盘旗标：
    # 谁决定"该收了"（systemd 的 SIGTERM、`~/life/HALTED`、将来的远程指令）
    # 谁就把这个判断传进来，编排层只在边界上问一句。
    # 默认永不停止，所以现有的调用点（`--once`、单测）行为一字不变。
    stop: Callable[[], bool] = lambda: False

    def rounds(self, name: str) -> int:
        """这一轮生效的预算值。

        值在建 Context 时已经从面板取好（`panel_limits`），这里**不再读盘**：
        同一个 topic 在一轮里前后读到两个上限，日志就没法复现了。
        缺键才回 `DEFAULTS`。
        """
        return int(self.limits.get(name, DEFAULTS.get(name, 3)))


# 经典 10 相位机已整体移出（2026-11-19，Git 历史可查）。
# 本文件只剩递归容器的驱动核心：Context/run_once/_route_container_
# phases/triage_orphans。生产路径：intake → Quad。

def triage_orphans(store: TopicStore, *, log=None) -> int:
    """重启 triage（checkpoint 最小版）：把孤儿 running 工作流拨回 pending。

    flow 拿到租约 = 本机没有任何活着的会话；账本里 state=running 的工作流
    全是上一次进程死亡留下的。不拨回去的话，patrol 要等 stale_running 阈值
    才介入，这些部分长时间"看起来在跑"（实测重启后恢复长尾）。轮数账不动
    ——中断的那一轮已经花了，诚实记账。终态/隔离/暂停/legacy 不碰；
    AGENT_STACK_NO_TRIAGE=1 时不被调用（调用方守卫）。
    """
    n = 0
    for t in store.list():
        if t.phase in (TopicPhase.LEGACY.value, TopicPhase.QUARANTINED.value,
                       TopicPhase.PAUSED.value, TopicPhase.CLOSED.value,
                       TopicPhase.FAILED.value):
            continue
        try:
            wss = store.load_workstreams(t.name)
        except Exception:  # noqa: BLE001  # noqa: swallow（账读不到=没有可 triage 的）
            continue
        for w in wss:
            if w.state != "running":
                continue
            store.update_workstream(
                t.name, w.id, state="pending",
                evidence=f"checkpoint：推进器重启，会话中断"
                         f"（{t.updated_at or '未知时间'}），拨回待恢复")
            store.append_event(t.name, {"event": "checkpoint.triaged",
                                        "id": w.id})
            n += 1
            log and log(f"  ⏱ triage：{t.name}/{w.id} running→pending")
    return n


def _route_container_phases(store: TopicStore,
                            ctx: "Context") -> list[tuple[str, str]]:
    """D2 切换闸的推进器侧接线（round3；2026-11-22 并行化）。

    扫描 open_topics 里**带 unit_id 戳**且 phase ∈ unit_runner.CONTAINER_
    HANDLERS 的容器 topic，逐个调 unit_runner.step 推进一格。

    并行档（2026-11-22 用户口径："所有限制都应该是等达到高占用再设限制，
    不要有任何提前设置限制"）：**同时推进几个容器由
    runtime.capacity.topic_target 按真实利用率决定**——MemAvailable≤300MB
    →0 路；CPU≥90%→保持上一拍数量；其余=全量路由（有几个推几个）。取代
    旧的"一次只推一个"串行设计——那是把 4GB 设备性能预估当成了硬性上限
    （旧 docstring 理由），违背利用率闸口径。真到达高占用时容量闸自己收，
    不需要预估；会话级保护分层在位：slots.role_caps、wave 容量闸、
    session 级 MemAvailable 闸。

    识别依据必须是 unit_id 戳而非裸相位/unit_kind：received/assembling/
    final_review 在经典链与容器链**重名**，裸相位会把经典 topic 误路由进
    unit_runner；unit_kind 又不可用（Topic dataclass 默认值就是
    "container"，contracts/topic.py，经典 topic 读出来也带）——unit_id
    （默认 ""，仅单元链盖章）才是「这本来就是单元系统 topic」的事实。

    容器故障不得影响其余容器：单容器 try/except——CAS 冲突
    （StoreConflictError，重入）只留痕不暂停；真故障把该容器标
    paused_by="unit:error"（在 PausedBy.cooldown() 冷却集里，恢复走
    intake.resume_paused 的通用路径，恢复点=paused_at_phase）并继续其余
    容器；已在暂停/终态的容器不改写原暂停原因与相位。unit_runner 函数内
    懒 import：模块加载零成本、无 import 环（unit_runner 不 import 本模块，
    纪律双保险）。

    暂停中的容器**不进 routable**：它们不占 topic_target 的活跃名额（让位
    中的 topic 不该继续挤占在跑者的并发预算），但单独步进做控制面消费
    （取消队列/人工意见——`unit_runner.step`/`quad_runner.step` 顶部都要
    消费取消请求，暂停的根同样不能漏）。

    返回值 `out` 只收**真相位变化**（或暂停容器被唤醒/报错改相）的 topic：
    控制面步进相位没动就不算推进。否则一个停在 paused 的容器会让每个 tick
    都"非空"——`flow.py:_loop` 把非空当忙，永不进空闲维护、每秒空转。
    """
    from agent_stack.contracts import PausedBy
    from agent_stack.store.topic import StoreConflictError
    from agent_stack.flow import engine_router as ENGINE
    out: list[tuple[str, str]] = []
    routable = []
    for t in store.open_topics():
        if ENGINE.engine_of(t) != "quad":
            continue
        if t.phase == TopicPhase.PAUSED.value:
            # open_topics 只排除终态，暂停仍在其中；容量与批量路由只算
            # 真正在跑的容器，暂停的交给下面 paused_controlled 单独步进。
            continue
        routable.append(t)
    paused_controlled = [t for t in store.list(phase=TopicPhase.PAUSED.value)
                         if ENGINE.engine_of(t) == "quad"]
    if not routable and not paused_controlled:
        return []
    from agent_stack.runtime import capacity as CAP
    target, why = CAP.topic_target(len(routable))
    if target < len(routable):
        ctx.log(f"  ⬡ 容器并行路由 {target}/{len(routable)}（{why}）")
    batch = routable[:max(0, target)] if target > 0 else []
    if ctx.stop() and batch:
        return []

    def _step_one(t, *, control: bool = False) -> None:
        try:
            # 轮转公平性的落点：`open_topics()` 按 `last_started_at` 升序排，
            # 但经典机移除后没有任何地方再写这个字段——排序会退化成
            # created_at FIFO，老 topic 永久占住通道（m3 实测饿 20h）。
            # 在真正推进一步之前盖章；CAS 冲突也算"服务过"。暂停容器的
            # 控制面步进不是"轮到它跑"，不盖这个戳。
            if not control:
                store.mark_started(t.name)
            # 不同 Topic 之间是槽位竞争的最低优先级；Topic 内的 Unit 波次
            # 与 Unit 内的 task 波次会在更内层覆盖成更高优先级。
            with CAP.priority_scope(CAP.PRIORITY_TOPIC):
                _act, why = ENGINE.step(t.name, store=store)
            if _act == FlowAction.ADVANCE.value:
                intake.clear_pause_cycles(store, t.name)
            t2 = store.load(t.name)
            if control and t2.phase == t.phase:
                # 暂停容器消费完取消队列/人工意见仍是原相位：没有推进，不进 out。
                return
            out.append((t.name, t2.phase))
            ctx.log(f"  ⬡ {t.name} 容器相位推进（{t.phase}→{t2.phase}）：{why}")
        except StoreConflictError as exc:
            # CAS 冲突 = 重入（别的驱动方刚推过同一格），不是故障：
            # 留痕不暂停，下一 tick 按新相位继续。
            store.append_event(t.name, {"event": "unit.route.conflict",
                                        "why": str(exc)[:200]})
            ctx.log(f"  ⚠ {t.name} 容器 CAS 冲突（重入留痕）：{exc}")
        except Exception as exc:  # noqa: BLE001（一个容器炸不能带走整个推进器）
            ctx.log(f"  ! {t.name} 容器推进异常：{type(exc).__name__}: {exc}")
            store.append_event(
                t.name, {"event": "unit.route.error",
                         "why": f"{type(exc).__name__}: {exc}"[:200]})
            fresh = store.load(t.name)
            if fresh.phase not in {
                    TopicPhase.PAUSED.value, TopicPhase.CLOSED.value,
                    TopicPhase.FAILED.value, TopicPhase.QUARANTINED.value,
                    TopicPhase.LEGACY.value}:
                # 暂停原因与相位不能被这次异常覆盖：已经暂停的 topic（人按的
                # manual、抢占者名字、budget/infra…）归原主——把 manual 改写成
                # 可冷却恢复的 unit:error 等于让"人按下的暂停"自己醒过来；
                # 已终态的也不往回拉成 paused。
                store.set_phase(t.name, TopicPhase.PAUSED.value,
                                paused_at_phase=fresh.phase,
                                paused_by=PausedBy.UNIT_ERROR.value)
                # 记一次自暂停周期：resume_paused 的冷却按 pause_cycles
                # 指数拉长，连续卡死不再每 15 分钟空转一次。
                intake.note_pause_cycle(store, t.name)
            if not control or fresh.phase != t.phase:
                out.append((t.name, f"unit:error:{type(exc).__name__}"))

    if len(batch) == 1:
        _step_one(batch[0])
    elif batch:
        # 并行路由：每个容器一个线程（step 内嵌会话同步执行——多容器
        # 并发推进正是本改动交付的能力；out.append 原子，store 有锁）。
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            list(pool.map(_step_one, batch))
    for t in paused_controlled:
        _step_one(t, control=True)  # paused 根也要能消费取消队列；不占活跃会话容量。
    return out


#: 进程生命周期内只做一次的启动交付对账。run_once 每个 tick 都被调用，
#: 直接扫描/重建索引会重复开销；进程被 kill -9 后重启的首个 tick 即覆盖
#: "closed 投影已落、收口 manifest 未写"的崩溃窗口。
_DELIVERY_STARTUP_RECONCILED = False


def reconcile_missing_delivery_manifests(store: TopicStore, *,
                                         log=None) -> int:
    """启动对账：closed 但缺交付 manifest 的 Topic 补跑交付收集。

    只处理同时满足以下条件的 Topic，避免误伤与空转：

    - ``phase == "closed"``（进行中/失败的 Topic 不碰）；
    - 交付目录下没有 ``manifest.json``（已有清单一律跳过，幂等）；
    - ``workspace`` 目录仍在（无工作区的历史 closed Topic 无产物可收，
      ``deliverables.collect`` 自身也会返回 None，跳过可避免反复扫描）。

    任何异常（交付模块导入失败、单个 Topic 收集失败等）只记日志并返回
    已补收数量，不向上抛、不阻塞推进器主循环。返回实际补收的 Topic 数。
    显式调用时不受进程内一次性开关限制（测试/CLI 可重复调用）。
    """
    log = log or (lambda _m: None)
    try:
        from agent_stack.flow import deliverables as DLV
        names: list[str] = []
        for topic in store.list():
            name = str(getattr(topic, "name", "") or "")
            if not name or str(getattr(topic, "phase", "") or "") != "closed":
                continue
            if (DLV.delivery_dir(name) / DLV.MANIFEST).exists():
                continue
            if not (store.dir(name) / "workspace").is_dir():
                continue
            names.append(name)
        if not names:
            return 0
        return int(DLV.backfill(store, topics=names, log=log) or 0)
    except Exception as exc:  # noqa: BLE001（启动旁路对账失败不阻主循环）
        log(f"  ! 交付启动对账异常：{type(exc).__name__}: {exc}")
        return 0


def run_startup_delivery_reconcile(store: TopicStore, *, log=None) -> int:
    """进程内至多执行一次的启动交付对账（首个 tick 调用）。

    无论成功还是异常都置位：异常已在 :func:`reconcile_missing_delivery_manifests`
    内部吞掉，避免每个 tick 重复尝试同一批坏 Topic；需要重试时由重启或
    显式调用触发。
    """
    global _DELIVERY_STARTUP_RECONCILED
    if _DELIVERY_STARTUP_RECONCILED:
        return 0
    try:
        return reconcile_missing_delivery_manifests(store, log=log)
    finally:
        _DELIVERY_STARTUP_RECONCILED = True


def _apply_one_topic_interventions(store: TopicStore, ctx: "Context", t) -> None:
    """应用单个 Topic 的待处理人工介入（quad 台账/legacy 拒绝/终态补应用）。"""
    if str(t.unit_id or "").strip():
        from agent_stack.flow import engine_router as ENGINE
        if ENGINE.engine_of(t) == "quad":
            # Quad 人工意见走 quad_runner 台账：human_feedback 的
            # human:<id> 槽进每次 prompt；终态/无 workstream 诚实拒。
            if IV.pending(store, t.name):
                from agent_stack.flow import quad_runner as QR
                try:
                    QR.apply_pending_human(store, t.name, log=ctx.log)
                except Exception as exc:  # noqa: BLE001（单 topic 意见落账失败不阻路由）
                    store.append_event(t.name, {
                        "event": "intervention.apply_error",
                        "why": f"{type(exc).__name__}: {exc}"[:240]})
            return
        # legacy 引擎已删除：介入明确拒绝留痕，不静默吞。
        for iv in IV.pending(store, t.name):
            from agent_stack.store.topic import now as _now
            IV.mark(store, t.name, iv.id,
                    error="legacy 引擎已删除，介入无法执行",
                    applied_at=_now())
            store.append_event(t.name, {
                "event": "intervention.rejected", "id": iv.id,
                "why": "legacy_engine_deleted"})
        return
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value) \
            and IV.pending(store, t.name):
        IV.apply_pending(store, t, log=ctx.log)


def _apply_pending_interventions(store: TopicStore, ctx: "Context") -> None:
    """遍历全部 Topic，先把已结束 Topic 等人的介入应用掉。

    `open_topics()` 排除 closed/failed，所以"人对一条失败的 topic 说从这里
    重来"如果只靠 run_topic 里的 apply_pending，永远不会被取用——它压根进不
    了选队。
    """
    for t in store.list():
        _apply_one_topic_interventions(store, ctx, t)


def _dispatch_due_receipts(store: TopicStore, ctx: "Context") -> None:
    """外部回执重试/到期投递；单条失败不挡推进器。"""
    try:
        from agent_stack.flow import delivery_dispatch as DD
        out = DD.dispatch_due(store)
        retried = DD.retry_pending_finalize(store)
        if retried.get("recovered") or retried.get("failed"):
            ctx.log(f"  ✉ 回执补偿：恢复 {retried.get('recovered', 0)}，"
                    f"仍失败 {retried.get('failed', 0)}")
        if out.get("failed"):
            ctx.log(f"  ✉ 回执投递：成功 {out.get('sent', 0)}，"
                    f"失败 {out.get('failed', 0)}，待投 {out.get('queued', 0)}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（回执层故障不阻主循环）
        ctx.log(f"  ! 回执投递异常：{type(exc).__name__}: {exc}")


def _reconcile_startup_deliveries(store: TopicStore, ctx: "Context") -> None:
    """首个 tick 对 closed 且缺 manifest 的 Topic 补收集（旁路补偿，不影响推进）。"""
    try:
        backfilled = run_startup_delivery_reconcile(store, log=ctx.log)
        if backfilled:
            ctx.log(f"  ✉ 启动交付对账：补收 {backfilled} 个缺清单的 closed Topic")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（启动交付对账失败已写ctx.log，首个tick的推进不被旁路补偿拖死）
        ctx.log(f"  ! 交付启动对账异常：{type(exc).__name__}: {exc}")


def run_once(*, store: TopicStore | None = None, log=None,
             limits: dict | None = None,
             should_stop: Callable[[], bool] | None = None,
             maintenance: Callable[[], object] | None = None
             ) -> list[tuple[str, str]]:
    """跑一轮：恢复被暂停的，然后按**真实利用率**并行推进容器。

    并行档（2026-11-22 用户口径）：一次推几个由
    runtime.capacity.topic_target 按 MemAvailable/CPU 真实利用率决定——
    设备没到高占用就没有限制（有几个容器推几个）；到达高占用（内存≤300MB
    /CPU≥90%）容量闸自己收。取代旧的"一次只推一个"串行设计——那是把
    4GB 设备性能预估当成了硬性上限。会话级保护分层在位（role_caps/wave
    容量闸/session 级内存闸），OOM 防护由真实利用率闸承担，不由预估承担。

    `should_stop` 是常驻循环的停止探针，见 `Context.stop`。
    `maintenance` 是忙时维护钩子（flow.py 注入，见 `Context.maintenance`）。
    """
    store = store or TopicStore()
    # 显式传入的 limits 盖在面板之上：临时压档（`--limit`、测试）要能赢过面板，
    # 但**不该**赢在"把没传的那几键退回 DEFAULTS"——那会让一次临时压档悄悄
    # 把面板调好的另一个旋钮也改回出厂值。
    ctx = Context(store=store, log=log or (lambda m: None),
                  limits={**panel_limits(), **(limits or {})},
                  stop=should_stop or (lambda: False),
                  maintenance=maintenance)

    # **已结束的 topic 也可能在等人。** 先把这些介入应用掉，让 topic 回到
    # 某个进行中的阶段，再参与选队；逐 topic 的引擎分流见
    # `_apply_one_topic_interventions`。
    _apply_pending_interventions(store, ctx)

    # 恢复被暂停的。冷却值必须**传进来**：`run_once` 是每个 tick 都调的，
    # 不带冷却的恢复等于"暂停只活一个 tick"。
    # 「有没有 P0 在等」这道闸以前写在这里，但它**永远为假**：
    # `higher_priority_waiting(store, 0)` 里 `t.priority >= 0` 对每个 topic 都
    # 成立，循环一路 continue，永远返回 None——于是每个 tick 都执行恢复，
    # 抢占留痕在下一个 tick 就被抹掉。真正的"抢占者还在场就不恢复"现在写在
    # `intake.resume_paused` 里（那是恢复规则该有的地方），这里只管调。
    resumed = intake.resume_paused(
        store, cooldown_s=int(ctx.rounds("resume_cooldown_s")))
    if resumed:
        ctx.log(f"  ↺ 恢复 {len(resumed)} 个 topic：{'、'.join(resumed[:3])}")

    # ── 容器相位路由·头部位（2026-11-18：D2 扳闸后容器是正式公民）──
    # 经典 epic 积压的长会话会把 run_once 的 pass 拉得很长（实测单 pass
    # 数十分钟），只在 pass 尾路由会让容器饥饿（ticks 冻结实测）。头尾各
    # 路由一次：unit_runner.step 幂等（CAS），双调用安全；头部位保证容器
    # 每 pass 至少推进一格，不被经典 backlog 饿死。
    results_head = _route_container_phases(store, ctx)
    if results_head and ctx.maintenance is not None:
        # 忙时维护：本 tick 确实推进了才戳一下钩子（节流在注入方）。以前这个
        # 钩子只在 Context 里挂着、从没被调用，忙时维护实际只剩循环里的 24h
        # 兜底分支。
        try:
            ctx.maintenance()
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（维护钩子故障不阻推进）
            ctx.log(f"  ! 忙时维护钩子异常：{type(exc).__name__}: {exc}")

    # 外部回执重试/到期投递；单条失败不挡推进器。
    _dispatch_due_receipts(store, ctx)

    # 启动对账（每进程至多一次）：kill -9 打在 closed 投影之后、收口
    # manifest 写出之前时，没有 pending 标记可被 retry_pending_finalize
    # 扫描到；这里在首个 tick 对 closed 且缺 manifest 的 Topic 补收集。
    _reconcile_startup_deliveries(store, ctx)

    # 经典选择/并行尾段已随经典机拆除（2026-11-19 深度升级）：全库只剩
    # 容器 topic（带 unit_id 戳），上面头部路由已全部推进。冷却/并行
    # 语义由容器头部路由与 slots/容量闸承担。
    return list(results_head)

__all__ = ["Context", "DEFAULTS", "panel_limits", "run_once"]

