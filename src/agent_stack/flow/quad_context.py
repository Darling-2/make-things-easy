"""Quad 上下文与预算地基（自 quad_runner 拆出，行为不变）。

QuadContext 是引擎的依赖注入面；预算硬闸（预留/结算/暂停）与 Unit
总数推导同住一处——它们只依赖 store/topic 契约，不依赖阶段机，
拆出后 quad_runner 只留阶段推进与整合。quad_runner 以同名再导出，
既有 ``quad_runner.QuadInfra`` / ``_reserve_call`` 等引用不变。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from agent_stack.contracts import PausedBy
from agent_stack.contracts.unit import QuadUnit, ScheduleState
from agent_stack.flow import intake as INTAKE
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicPhase, TopicStore


class QuadInfra(RuntimeError):
    """模型/会话/验收环境没跑成；不是 Unit 产物失败。"""


class QuadBudgetExceeded(QuadInfra):
    """根 Unit 预算硬闸已触发；控制面需要暂停而不是继续烧额度。"""


class QuadPauseRequested(RuntimeError):
    """人工干预已封锁当前 Unit；调用方必须停在下一个安全点。"""


def _budgets(ctx: QuadContext) -> dict:
    raw = dict(ctx.topics.load(ctx.topic).budget or {})
    return {
        "topic_max_calls": int(raw.get("topic_max_calls", raw.get("max_calls", 0)) or 0),
        "topic_max_tokens": int(raw.get("topic_max_tokens", raw.get("max_tokens", 0)) or 0),
        "topic_max_active_wall_h": float(raw.get("topic_max_active_wall_h",
                                                   raw.get("max_active_wall_h", 0)) or 0),
    }


def _hard_budget_reason(budgets: dict, usage: dict) -> str:
    """实际 + 在途预留是否已越过硬上限（预留也算占用：并行未结算的
    派发已经承诺了这部分额度，新派发不得再把它算作可用）。"""
    caps = (("calls", "topic_max_calls"), ("tokens", "topic_max_tokens"),
            ("active_s", "topic_max_active_wall_h"))
    for key, cap_key in caps:
        cap = float(budgets.get(cap_key) or 0)
        if key == "tokens":
            used = (int(usage.get("tokens_in") or 0)
                    + int(usage.get("tokens_out") or 0)
                    + int(usage.get("reserved_tokens") or 0))
        elif key == "active_s":
            used = (float(usage.get("active_s") or 0)
                    + float(usage.get("reserved_active_s") or 0))
            cap *= 3600.0
        else:
            used = float(usage.get(key) or 0)
        if cap > 0 and used > cap:
            return f"{key}={used:g}/{cap:g}"
    return ""


#: 派发前预留估算（硬预算闸）：会话是长调用，估算取得比单次 LLM/审查大。
#: 估算只决定"并行时先占多少额度"，不冒充实际用量——结算按实际释放差额。
#: 估算大于剩余额度时 store 封顶到剩余额度；剩余额度 ≤0 拒绝新派发。
_EST_SESSION_TOKENS = 40_000
_EST_SESSION_WALL_S = 300.0
_EST_LLM_TOKENS = 8_000
_EST_LLM_WALL_S = 60.0
_SESSION_ROLES = {"explorer", "executor", "assembler", "planner"}

#: phase3_aggregated 根目录的控制面保留文件名：同名交付物快照须改存
#: _snapshot/（见 _aggregating），否则被聚合报告覆盖后 F1 校验必失败。
_AGG_RESERVED = {"report.md", "report.draft.md", "evidence.json",
                 "manifest.json", "handoff.json"}


def _reserve_call(ctx: QuadContext, u: QuadUnit, role: str, *,
                  est_tokens: int | None = None,
                  est_wall_s: float | None = None) -> dict:
    """派发前原子预留 calls + 估算 tokens/wall；超硬上限 fail-closed。

    返回预留票据 ``{role, tokens, active_s}``（生效值，可能被剩余额度
    封顶）；派发结束必须经 ``_record_usage(..., reservation=票据)`` 或
    ``_settle_reservation`` 结算释放——每个派发点都用 try/finally 包住，
    异常路径也不泄漏预留（进程被杀的残留预留会计入占用，属已知限制：
    人工放行时需同时上调预算或清理 root usage 的 reserved_*）。
    """
    if est_tokens is None:
        est_tokens = (_EST_SESSION_TOKENS if role in _SESSION_ROLES
                      else _EST_LLM_TOKENS)
    if est_wall_s is None:
        est_wall_s = (_EST_SESSION_WALL_S if role in _SESSION_ROLES
                      else _EST_LLM_WALL_S)
    try:
        cur = ctx.store.adjust_usage(
            ctx.root_id, calls=1, reserve_tokens=int(est_tokens),
            reserve_active_s=float(est_wall_s), budgets=_budgets(ctx))
        if u.unit_id != ctx.root_id:
            ctx.store.adjust_usage(u.unit_id, calls=1)
    except RuntimeError as exc:
        if str(exc).startswith("budget:"):
            raise QuadBudgetExceeded(str(exc).split(":", 1)[1]) from exc
        raise
    reservation = {"role": role,
                   "tokens": int(cur.get("reserved_tokens_delta") or 0),
                   "active_s": float(cur.get("reserved_active_s_delta") or 0)}
    ctx.store.append_event(u.unit_id, {
        "event": "unit.budget.reserve", "role": role, "calls": cur["calls"],
        "reserved_tokens": reservation["tokens"],
        "reserved_active_s": reservation["active_s"]})
    return reservation


def _record_usage(ctx: QuadContext, u: QuadUnit, *, tokens_in: int = 0,
                  tokens_out: int = 0, active_s: float = 0.0,
                  reservation: dict | None = None,
                  usage_known: bool | None = None) -> None:
    """结算：释放预留 + 记实际（同一笔原子调整），差额自动归还额度池。

    实际超过估算且越过硬上限时实际仍如实入账，然后抛
    QuadBudgetExceeded 暂停后续派发（不把已花的钱藏起来）。
    """
    res = reservation or {}
    cur = ctx.store.adjust_usage(
        ctx.root_id, tokens_in=tokens_in, tokens_out=tokens_out,
        active_s=active_s,
        reserve_tokens=-int(res.get("tokens") or 0),
        reserve_active_s=-float(res.get("active_s") or 0))
    if u.unit_id != ctx.root_id:
        ctx.store.adjust_usage(u.unit_id, tokens_in=tokens_in,
                               tokens_out=tokens_out, active_s=active_s)
    if reservation:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.budget.settle", "role": str(res.get("role") or ""),
            "reserved_tokens": int(res.get("tokens") or 0),
            "actual_tokens": int(tokens_in) + int(tokens_out),
            "reserved_active_s": float(res.get("active_s") or 0),
            "actual_active_s": float(active_s),
            # usage_known=False：上游没回报 usage，actual 只是已知
            # 部分的下界，不冒充完整实际（用量接缝诚实标注）。
            "usage_known": usage_known})
    why = _hard_budget_reason(_budgets(ctx), cur)
    if why:
        raise QuadBudgetExceeded(why)


def _settle_reservation(ctx: QuadContext, u: QuadUnit,
                        reservation: dict | None, *, active_s: float,
                        collector=None) -> None:
    """派发结算：有收集器就按网关回报的真实 usage 入账（LLM/checker
    派发以前一律记 0，硬预算在真实路径上系统性偏低）；无收集器
    （会话失败等无回报路径）释放全部预留、只记实测 wall。收集器
    里有未知 usage 尝试时 usage_known=False 如实标注下界。"""
    if reservation:
        if collector is not None:
            _record_usage(ctx, u, tokens_in=collector.tokens_in,
                          tokens_out=collector.tokens_out,
                          active_s=max(0.0, float(active_s)),
                          reservation=reservation,
                          usage_known=collector.known)
        else:
            _record_usage(ctx, u, active_s=max(0.0, float(active_s)),
                          reservation=reservation)


def _ensure_running(ctx: QuadContext, u: QuadUnit) -> QuadUnit:
    fresh = ctx.store.load(u.unit_id)
    if fresh.control_state not in {"running", "replanning"}:
        raise QuadPauseRequested(
            f"Unit 已被人工干预封锁：{u.unit_id} control={fresh.control_state}")
    return fresh


def _call_llm(ctx: QuadContext, u: QuadUnit, prompt: str, **kw):
    from agent_stack.gateways.model.attempts import collect_usage
    _ensure_running(ctx, u)
    reservation = _reserve_call(ctx, u, "llm")
    started = time.monotonic()
    with collect_usage() as collector:
        try:
            result = ctx.llm(prompt, **kw)
        finally:
            _settle_reservation(ctx, u, reservation,
                                active_s=time.monotonic() - started,
                                collector=collector)
    _ensure_running(ctx, u)
    return result


def _pause_for_budget(ctx: QuadContext, why: str) -> None:
    t = ctx.topics.load(ctx.topic)
    if t.phase != TopicPhase.PAUSED.value:
        ctx.topics.set_phase(ctx.topic, TopicPhase.PAUSED.value,
                             paused_by=PausedBy.BUDGET.value,
                             paused_at_phase=t.phase, control_state="suspended",
                             budget_state="suspended")
        INTAKE.note_pause_cycle(ctx.topics, ctx.topic)
    root = ctx.store.load(ctx.root_id)
    if not root.terminal:
        ctx.store.update(ctx.root_id, expected_rev=root.rev,
                         schedule_state=ScheduleState.BLOCKED.value,
                         blocked_by=["budget"])
    ctx.store.append_event(ctx.root_id, {"event": "unit.budget.suspended", "why": why})


def _pause_for_infra(ctx: QuadContext, unit_id: str, streak: int, why: str) -> None:
    t = ctx.topics.load(ctx.topic)
    if t.phase != TopicPhase.PAUSED.value:
        ctx.topics.set_phase(ctx.topic, TopicPhase.PAUSED.value,
                             paused_by=PausedBy.INFRA.value,
                             paused_at_phase=t.phase, control_state="suspended")
        INTAKE.note_pause_cycle(ctx.topics, ctx.topic)
    root = ctx.store.load(ctx.root_id)
    if not root.terminal:
        ctx.store.update(ctx.root_id, expected_rev=root.rev,
                         schedule_state=ScheduleState.BLOCKED.value,
                         blocked_by=["infra"])
    ctx.store.append_event(ctx.root_id, {"event": "unit.infra.suspended",
                                         "unit_id": unit_id, "streak": streak,
                                         "why": why[:240]})


@dataclass
class QuadContext:
    topics: TopicStore
    topic: str
    root_id: str
    llm: Callable
    session: Callable
    checker: Callable
    max_check_rounds: int = 3
    #: 0 = 由 Topic 的真实资源预算推导；正数 = 运维硬上限。
    max_units: int = 0
    #: 0 = 不设固定树深；正数 = 显式覆盖，只用于测试/运维止损。
    max_depth: int = 0
    #: standard/full 默认要求检查者换模型家族；此配置只决定 direct
    #: （及显式覆盖缺席时 direct 的口径），不再是 standard 的开关。
    require_independent_checker: bool = False
    planner_model: str = ""
    session_timeout_s: int = 900
    infra_pause_streak: int = 3
    #: 同一 Unit 连续 N 步抛通用异常（非 infra）即原生暂停，人工 quad_resume
    #: 后才再试；不设的话异常每 tick 原样重跑，空转且刷爆事件账。
    error_pause_streak: int = 3

    @property
    def store(self) -> QuadStore:
        return QuadStore(self.topics, self.topic)


#: 一个 Unit 的最低资源消耗估计。用途不是“限制深度”，而是把 Topic 的真实
#: calls / tokens / 时长预算折算成“还能建几个 Unit”。真实成本会随模型和
#: 任务变化，所以在没有实测均值时取保守下界；这里只防止预算被拆成
#: 一堆注定跑不完的空 Unit。
_MIN_CALLS_PER_UNIT = 6
_MIN_TOKENS_PER_UNIT = 40_000
_MIN_SECONDS_PER_UNIT = 120


def _unit_budget_from(budget: dict, limits_unit: dict) -> int:
    """按真实资源推导 Unit 总数上限；0 = 没有任何资源上限可算。"""
    b = budget if isinstance(budget, dict) else {}
    caps: list[int] = []
    calls = float(b.get("max_calls") or limits_unit.get("topic_max_calls") or 0)
    tokens = float(b.get("max_tokens") or limits_unit.get("topic_max_tokens") or 0)
    wall_h = float(b.get("max_active_wall_h")
                   or limits_unit.get("topic_max_active_wall_h") or 0)
    if calls > 0:
        caps.append(max(1, int(calls // _MIN_CALLS_PER_UNIT)))
    if tokens > 0:
        caps.append(max(1, int(tokens // _MIN_TOKENS_PER_UNIT)))
    if wall_h > 0:
        caps.append(max(1, int(wall_h * 3600 // _MIN_SECONDS_PER_UNIT)))
    configured = int(limits_unit.get("max_total_units") or 0)
    if configured > 0:
        caps.append(configured)
    return min(caps) if caps else 0


def _unit_limits() -> dict:
    from agent_stack.limits import load as limits_load
    try:
        return limits_load().get("unit") or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏时按无硬上限处理）
        return {}


def _unit_total_budget(ctx: QuadContext) -> int:
    """当前 Topic 的 Unit 总数上限（实时读预算，不缓存）。0 = 无资源上限。

    `ctx.max_units` 是创建上下文时的同一口径快照；测试/运维可以直接注入
    一个更小的值作为硬上限，所以两者取较小值。
    """
    try:
        topic = ctx.topics.load(ctx.topic)
        derived = _unit_budget_from(topic.budget or {}, _unit_limits())
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到预算按无上限）
        derived = 0
    caps = [x for x in (derived, int(ctx.max_units or 0)) if x > 0]
    return min(caps) if caps else 0


def _remaining_unit_budget(ctx: QuadContext) -> int | None:
    """剩余可建 Unit 数；None = 没有资源上限（不是“剩 0 个”）。"""
    total = _unit_total_budget(ctx)
    if total <= 0:
        return None
    return max(0, total - len(ctx.store.list()))


