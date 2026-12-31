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

DEFAULTS = {
    "discovery_rounds": 3,
    "plan_rounds": 3,
    "review_rounds": 3,
    "running_rounds": 5,
    "assembly_rounds": 3,
    "final_rounds": 2,
    "assembly_rework": 2,      # 汇总打回工作流的最多次数
    "max_steps": 80,
    "max_topic_slice_s": 1800,
    "infra_rounds": 3,
    "resume_cooldown_s": 900,
    "wave_concurrency": 64,
    "max_handoffs": 3,
    "handoff_window": 131072,
    "handoff_compress_limit": 2,
}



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
    maintenance: Callable[[], object] | None = None

    stop: Callable[[], bool] = lambda: False

    def rounds(self, name: str) -> int:
        """这一轮生效的预算值。

        值在建 Context 时已经从面板取好（`panel_limits`），这里**不再读盘**：
        同一个 topic 在一轮里前后读到两个上限，日志就没法复现了。
        缺键才回 `DEFAULTS`。
        """
        return int(self.limits.get(name, DEFAULTS.get(name, 3)))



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
            if not control:
                store.mark_started(t.name)
            with CAP.priority_scope(CAP.PRIORITY_TOPIC):
                _act, why = ENGINE.step(t.name, store=store)
            if _act == FlowAction.ADVANCE.value:
                intake.clear_pause_cycles(store, t.name)
            t2 = store.load(t.name)
            if control and t2.phase == t.phase:
                return
            out.append((t.name, t2.phase))
            ctx.log(f"  ⬡ {t.name} 容器相位推进（{t.phase}→{t2.phase}）：{why}")
        except StoreConflictError as exc:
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
                store.set_phase(t.name, TopicPhase.PAUSED.value,
                                paused_at_phase=fresh.phase,
                                paused_by=PausedBy.UNIT_ERROR.value)
                intake.note_pause_cycle(store, t.name)
            if not control or fresh.phase != t.phase:
                out.append((t.name, f"unit:error:{type(exc).__name__}"))

    if len(batch) == 1:
        _step_one(batch[0])
    elif batch:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            list(pool.map(_step_one, batch))
    for t in paused_controlled:
        _step_one(t, control=True)  # paused 根也要能消费取消队列；不占活跃会话容量。
    return out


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
            if IV.pending(store, t.name):
                from agent_stack.flow import quad_runner as QR
                try:
                    QR.apply_pending_human(store, t.name, log=ctx.log)
                except Exception as exc:  # noqa: BLE001（单 topic 意见落账失败不阻路由）
                    store.append_event(t.name, {
                        "event": "intervention.apply_error",
                        "why": f"{type(exc).__name__}: {exc}"[:240]})
            return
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
    ctx = Context(store=store, log=log or (lambda m: None),
                  limits={**panel_limits(), **(limits or {})},
                  stop=should_stop or (lambda: False),
                  maintenance=maintenance)

    _apply_pending_interventions(store, ctx)

    resumed = intake.resume_paused(
        store, cooldown_s=int(ctx.rounds("resume_cooldown_s")))
    if resumed:
        ctx.log(f"  ↺ 恢复 {len(resumed)} 个 topic：{'、'.join(resumed[:3])}")

    results_head = _route_container_phases(store, ctx)
    if results_head and ctx.maintenance is not None:
        try:
            ctx.maintenance()
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（维护钩子故障不阻推进）
            ctx.log(f"  ! 忙时维护钩子异常：{type(exc).__name__}: {exc}")

    _dispatch_due_receipts(store, ctx)

    _reconcile_startup_deliveries(store, ctx)

    return list(results_head)

__all__ = ["Context", "DEFAULTS", "panel_limits", "run_once"]

