"""Quad 上下文与预算地基（正本；quad_runner 同名再导出，同一对象）。

QuadContext 是引擎的依赖注入面；预算硬闸同住一处——fail-closed
上限（快照坏值回退 limits/保守缺省，永不不限量）、预留租约
（id + owner + TTL 回收、失败整笔回滚）、跨 Topic 全局日账、
实际用量结算（幂等、未知不等于免费、Meter 与 result 用量合一
不双计）与 Unit 总数推导。它们只依赖 store/topic 契约，不依赖
阶段机；quad_runner 只留阶段推进与整合，并以同名再导出本模块
对象，既有 ``quad_runner._reserve_call`` 等引用与同一性不变。
"""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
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


#: 上限缺省（limits 也读不到时的 fail-closed 保守值，与出厂
#: config/limits.json 的 unit.topic_max_* 同值）。
_DEFAULT_TOPIC_MAX_CALLS = 3000
# 与 calls 上限同口径：3000 次 × 40k 预留估算/次（_EST_SESSION_TOKENS）
# = 120M tokens。旧值 10M 在 3000 calls 上限的 1/12 处就熔断，
# calls 旋钮形同虚设；两旋钮应约束同一量级的工作量。
_DEFAULT_TOPIC_MAX_TOKENS = _DEFAULT_TOPIC_MAX_CALLS * 40_000
_DEFAULT_TOPIC_MAX_ACTIVE_WALL_H = 72.0


def _valid_cap(value: object) -> float:
    """合法上限 = 有限正数；0/负/NaN/inf/非数字一律 0（未配）。"""
    try:
        cap = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return cap if math.isfinite(cap) and cap > 0 else 0.0


def _limits_unit() -> dict:
    try:
        from agent_stack.limits import load as limits_load
        unit = limits_load().get("unit")
        return unit if isinstance(unit, dict) else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏时用保守缺省，不不限量）
        return {}


def _budgets(ctx: QuadContext) -> dict:
    """Topic 硬上限：快照值合法才用；0/缺失/负/NaN 回退 limits 现值，
    limits 也无合法值时回退保守缺省——**永不不限量**。旧 Topic 带零值/
    残缺 budget dict 不再永久绕过硬闸；调低 limits 对存量 Topic 的
    残缺维度同样生效。"""
    raw = dict(ctx.topics.load(ctx.topic).budget or {})
    ul = _limits_unit()

    def pick(snapshot_keys: tuple[str, ...], limits_key: str,
             default: float) -> float:
        for key in snapshot_keys:
            cap = _valid_cap(raw.get(key))
            if cap > 0:
                return cap
        cap = _valid_cap(ul.get(limits_key))
        return cap if cap > 0 else default

    return {
        "topic_max_calls": int(pick(
            ("topic_max_calls", "max_calls"), "topic_max_calls",
            _DEFAULT_TOPIC_MAX_CALLS)),
        "topic_max_tokens": int(pick(
            ("topic_max_tokens", "max_tokens"), "topic_max_tokens",
            _DEFAULT_TOPIC_MAX_TOKENS)),
        "topic_max_active_wall_h": float(pick(
            ("topic_max_active_wall_h", "max_active_wall_h"),
            "topic_max_active_wall_h", _DEFAULT_TOPIC_MAX_ACTIVE_WALL_H)),
    }


def _global_budgets() -> dict:
    """跨 Topic 全局日上限（calls/tokens）。

    limits unit 段显式 ``global_daily_max_calls`` /
    ``global_daily_max_tokens`` 合法则用之；未配时取 Topic 上限的 2 倍
    （保守缺省 6000 calls / 2000 万 tokens 每日）——N 个 Topic 各自
    满额叠加、自洽每天新建 Topic 刷新额度，都被这一道日闸封住。
    """
    ul = _limits_unit()
    # env 覆盖优先（运维临时调额/测试隔离）：合法正数才生效，
    # 坏值回退 limits/缺省，不因 env 写错变成不限量。
    calls = (_valid_cap(os.environ.get("AGENT_STACK_GLOBAL_DAILY_MAX_CALLS"))
             or _valid_cap(ul.get("global_daily_max_calls")))
    tokens = (_valid_cap(os.environ.get("AGENT_STACK_GLOBAL_DAILY_MAX_TOKENS"))
              or _valid_cap(ul.get("global_daily_max_tokens")))
    if calls <= 0:
        base = _valid_cap(ul.get("topic_max_calls")) \
            or _DEFAULT_TOPIC_MAX_CALLS
        calls = base * 2
    if tokens <= 0:
        base = _valid_cap(ul.get("topic_max_tokens")) \
            or _DEFAULT_TOPIC_MAX_TOKENS
        tokens = base * 2
    return {"global_daily_max_calls": int(calls),
            "global_daily_max_tokens": int(tokens)}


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


def _extract_usage(result: object) -> tuple[int, int, int, bool]:
    """从 LLM/checker 返回里提取实际用量。

    返回 ``(tokens_in, tokens_out, extra_calls, found)``。认的形状：
    dict 的 ``usage``/``_usage`` 子 dict（input_tokens/prompt_tokens/
    tokens_in、output_tokens/completion_tokens/tokens_out、total_tokens）、
    dict 顶层 tokens_in/tokens_out、对象属性 usage/input_tokens/
    output_tokens；内部重试数认 attempts/attempt_count/internal_attempts
    （>1 的部分计 extra_calls）与 retries。形状不认/数值坏 → found=False，
    调用方按预留估算入账并标注 estimated，不记 0。
    """
    def num(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            n = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return int(n) if math.isfinite(n) and n >= 0 else None

    def from_mapping(m: dict) -> tuple[int, int, int, bool] | None:
        tin = next((num(m[k]) for k in
                    ("tokens_in", "input_tokens", "prompt_tokens")
                    if num(m.get(k)) is not None), None)
        tout = next((num(m[k]) for k in
                     ("tokens_out", "output_tokens", "completion_tokens")
                     if num(m.get(k)) is not None), None)
        total = num(m.get("total_tokens"))
        if tin is None and tout is None and total is None:
            return None
        if tin is None and tout is None:
            tin, tout = int(total or 0), 0
        attempts = next((num(m[k]) for k in
                         ("attempts", "attempt_count", "internal_attempts")
                         if num(m.get(k)) is not None), None)
        retries = num(m.get("retries"))
        extra = 0
        if attempts is not None and attempts > 1:
            extra = attempts - 1
        elif retries:
            extra = retries
        return int(tin or 0), int(tout or 0), int(extra), True

    if isinstance(result, dict):
        for key in ("usage", "_usage"):
            sub = result.get(key)
            if isinstance(sub, dict):
                got = from_mapping(sub)
                if got is not None:
                    # 顶层 attempts/retries 与 usage 内取大者（顶层无
                    # token 字段时 from_mapping 返回 None，单独算重试数）。
                    attempts = next((num(result[k]) for k in
                                     ("attempts", "attempt_count",
                                      "internal_attempts")
                                     if num(result.get(k)) is not None),
                                    None)
                    retries = num(result.get("retries"))
                    top_extra = (attempts - 1 if attempts and attempts > 1
                                 else retries or 0)
                    return (got[0], got[1], max(got[2], int(top_extra)),
                            True)
        got = from_mapping(result)
        if got is not None:
            return got
        return 0, 0, 0, False
    usage = getattr(result, "usage", None)
    if isinstance(usage, dict):
        got = from_mapping(usage)
        if got is not None:
            return got
    tin = num(getattr(result, "input_tokens", None))
    tout = num(getattr(result, "output_tokens", None))
    if tin is not None or tout is not None:
        attempts = num(getattr(result, "attempts", None))
        extra = attempts - 1 if attempts and attempts > 1 else 0
        return int(tin or 0), int(tout or 0), int(extra), True
    return 0, 0, 0, False


def _reserve_call(ctx: QuadContext, u: QuadUnit, role: str, *,
                  est_tokens: int | None = None,
                  est_wall_s: float | None = None) -> dict:
    """派发前原子预留 calls + 估算 tokens/wall；超硬上限 fail-closed。

    票据带 ``id``（uuid）+ owner pid + 创建时间，租约落 root usage 的
    reservations 账，并同步占跨 Topic 全局日账（同一 id）；派发结束必须
    经 ``_record_usage(..., reservation=票据)`` 或 ``_settle_reservation``
    按 id 幂等结算。进程被杀的残留租约由下一次预留对账回收（owner 已死
    或超 TTL，按估算入账），不再永久泄漏、不用人工清理 reserved_*。
    预留中途失败（全局/Topic/子 Unit 任一）整笔回滚，不留半账。
    """
    if est_tokens is None:
        est_tokens = (_EST_SESSION_TOKENS if role in _SESSION_ROLES
                      else _EST_LLM_TOKENS)
    if est_wall_s is None:
        est_wall_s = (_EST_SESSION_WALL_S if role in _SESSION_ROLES
                      else _EST_LLM_WALL_S)
    rid = uuid.uuid4().hex
    store = ctx.store
    global_caps = _global_budgets()
    try:
        g = store.global_reserve(
            rid, est_tokens=int(est_tokens),
            cap_calls=global_caps["global_daily_max_calls"],
            cap_tokens=global_caps["global_daily_max_tokens"],
            role=role, unit_id=u.unit_id)
    except RuntimeError as exc:
        if str(exc).startswith("budget:"):
            raise QuadBudgetExceeded(str(exc).split(":", 1)[1]) from exc
        raise
    try:
        cur = store.adjust_usage(
            ctx.root_id, calls=1, reserve_tokens=int(est_tokens),
            reserve_active_s=float(est_wall_s), budgets=_budgets(ctx),
            reservation={"id": rid, "role": role, "unit_id": u.unit_id,
                         "owner_pid": os.getpid(),
                         "created_at": time.time()})
        if u.unit_id != ctx.root_id:
            store.adjust_usage(u.unit_id, calls=1)
    except BaseException as exc:
        _compensate_failed_reservation(store, ctx.root_id, rid)
        if isinstance(exc, RuntimeError) \
                and str(exc).startswith("budget:"):
            raise QuadBudgetExceeded(str(exc).split(":", 1)[1]) from exc
        raise
    reservation = {"id": rid, "role": role,
                   "tokens": int(cur.get("reserved_tokens_delta") or 0),
                   "active_s": float(cur.get("reserved_active_s_delta") or 0),
                   "global_tokens": int(g.get("tokens") or 0)}
    _emit_reservation_events(store, ctx.root_id, u.unit_id, role, rid,
                             cur, g, reservation)
    return reservation


def _compensate_failed_reservation(store, root_id: str, rid: str) -> None:
    """预留中途失败：回滚 Topic 租约并退全局日账 calls/预留（失败不盖原始异常）。"""
    try:
        store.adjust_usage(root_id, calls=-1, settle_reservation_id=rid)
    except Exception:  # noqa: BLE001  # noqa: swallow（租约未落时回滚无事可做，原始异常优先）
        pass
    try:
        store.global_settle(rid, actual_tokens=0, refund_call=True)
    except Exception:  # noqa: BLE001  # noqa: swallow（全局回滚失败留租约待回收，原始异常优先）
        pass


def _emit_reservation_events(store, root_id: str, unit_id: str, role: str,
                             rid: str, cur: dict, g: dict,
                             reservation: dict) -> None:
    """把残留租约回收与本次预留落事件；事件失败不影响已生效预留。"""
    try:
        for row in cur.get("reclaimed_reservations") or []:
            store.append_event(root_id, {
                "event": "unit.budget.reservation_reclaimed",
                "reservation_id": row.get("id", ""), "role": row.get("role", ""),
                "tokens": row.get("tokens", 0),
                "legacy": bool(row.get("legacy"))})
        for row in g.get("reclaimed") or []:
            store.append_event(root_id, {
                "event": "unit.budget.global_reservation_reclaimed",
                "reservation_id": row.get("id", ""),
                "tokens": row.get("tokens", 0)})
        store.append_event(unit_id, {
            "event": "unit.budget.reserve", "role": role,
            "reservation_id": rid, "calls": cur["calls"],
            "reserved_tokens": reservation["tokens"],
            "reserved_active_s": reservation["active_s"]})
    except Exception:  # noqa: BLE001  # noqa: swallow（事件落账失败不能泄漏已生效预留）
        pass


def _settle_root_usage(store, root_id: str, *, rid: str,
                       tokens_in: int, tokens_out: int, active_s: float,
                       extra_calls: int, estimated_tokens: int,
                       res: dict) -> tuple[dict, bool]:
    """根账原子结算；未知租约退化为不带释放的实际入账。返回 (账快照, 未知票据)。"""
    try:
        cur = store.adjust_usage(
            root_id, calls=max(0, int(extra_calls)),
            tokens_in=tokens_in, tokens_out=tokens_out,
            active_s=active_s,
            reserve_tokens=-int(res.get("tokens") or 0),
            reserve_active_s=-float(res.get("active_s") or 0),
            settle_reservation_id=rid or None,
            estimated_tokens=estimated_tokens)
        return cur, False
    except RuntimeError as exc:
        if not (rid and str(exc).startswith("budget:unknown_reservation")):
            raise
        cur = store.adjust_usage(
            root_id, calls=max(0, int(extra_calls)),
            tokens_in=tokens_in, tokens_out=tokens_out,
            active_s=active_s, estimated_tokens=estimated_tokens)
        return cur, True


def _post_settle_bookkeeping(ctx: QuadContext, u: QuadUnit, rid: str,
                             res: dict | None, *, tokens_in: int,
                             tokens_out: int, active_s: float,
                             extra_calls: int, estimated_tokens: int,
                             usage_known: bool | None, unknown: bool) -> None:
    """非重复结算后的子 Unit 账、全局账结算与 settle 事件（失败均不吞实际入账）。"""
    store = ctx.store
    if u.unit_id != ctx.root_id:
        store.adjust_usage(
            u.unit_id, calls=max(0, int(extra_calls)),
            tokens_in=tokens_in, tokens_out=tokens_out,
            active_s=active_s, estimated_tokens=estimated_tokens)
    if rid:
        try:
            store.global_settle(
                rid, actual_tokens=int(tokens_in) + int(tokens_out),
                estimated_tokens=estimated_tokens,
                extra_calls=max(0, int(extra_calls)))
        except Exception:  # noqa: BLE001  # noqa: swallow（全局账结算失败留租约待回收，不吞派发结果）
            pass
    if res:
        try:
            store.append_event(u.unit_id, {
                "event": "unit.budget.settle", "role": str(res.get("role") or ""),
                "reservation_id": rid,
                "reserved_tokens": int(res.get("tokens") or 0),
                "actual_tokens": int(tokens_in) + int(tokens_out),
                "estimated_tokens": int(estimated_tokens),
                "extra_calls": int(extra_calls),
                "unknown_reservation": unknown,
                # usage_known=False：上游没回报 usage，actual 含
                # 估算部分，不冒充完整实测（整合线诚实标注）。
                "usage_known": usage_known,
                "reserved_active_s": float(res.get("active_s") or 0),
                "actual_active_s": float(active_s)})
        except Exception:  # noqa: BLE001  # noqa: swallow（结算事件失败不回滚已入账实际）
            pass


def _mark_or_raise_budget_exceeded(ctx: QuadContext, rid: str, why: str,
                                   raise_on_exceed: bool) -> None:
    """超限：尽力落事件并写 ctx 标记；直接调用方口径下抛预算异常。"""
    try:
        ctx.store.append_event(ctx.root_id, {
            "event": "unit.budget.exceeded", "why": why,
            "reservation_id": rid})
    except Exception:  # noqa: BLE001  # noqa: swallow（超限事件失败仍靠 ctx 标记与下一拍预留闸熔断）
        pass
    ctx.budget_exceeded_reason = why
    if raise_on_exceed:
        raise QuadBudgetExceeded(why)


def _record_usage(ctx: QuadContext, u: QuadUnit, *, tokens_in: int = 0,
                  tokens_out: int = 0, active_s: float = 0.0,
                  reservation: dict | None = None,
                  estimated_tokens: int = 0, extra_calls: int = 0,
                  usage_known: bool | None = None,
                  raise_on_exceed: bool = True) -> dict:
    """结算：按租约 id 释放预留 + 记实际（同一笔原子调整），差额归还。

    同一票据重复结算幂等（不重复入账、不吃并行者预留）；未知 id 时
    实际仍如实入账并落事件（租约可能已被回收按估算入账，实际是另一笔
    真实花费，不能藏）。实际越过硬上限时：默认抛 QuadBudgetExceeded
    （直接调用方口径）；派发路径传 ``raise_on_exceed=False``——结算在
    finally 里抛错会吞掉已成功的 verdict/结果，改为落
    ``unit.budget.exceeded`` 事件 + ctx 标记，由 step 在下一拍暂停
    后续派发（结果先落盘、预算随后熔断）。
    """
    res = reservation or {}
    rid = str(res.get("id") or "")
    cur, unknown = _settle_root_usage(
        ctx.store, ctx.root_id, rid=rid, tokens_in=tokens_in,
        tokens_out=tokens_out, active_s=active_s, extra_calls=extra_calls,
        estimated_tokens=estimated_tokens, res=res)
    duplicate = bool(cur.get("duplicate_settle"))
    if not duplicate:
        _post_settle_bookkeeping(
            ctx, u, rid, reservation, tokens_in=tokens_in,
            tokens_out=tokens_out, active_s=active_s,
            extra_calls=extra_calls, estimated_tokens=estimated_tokens,
            usage_known=usage_known, unknown=unknown)
    why = _hard_budget_reason(_budgets(ctx), cur)
    if why and not duplicate:
        _mark_or_raise_budget_exceeded(ctx, rid, why, raise_on_exceed)
    return {"duplicate_settle": duplicate, "unknown_reservation": unknown,
            "budget_exceeded": why, "usage": cur}


@contextmanager
def _metered():
    """包住一次 LLM/checker 派发，收集网关真实用量（attempts.Meter）。

    整合裁决（结算语义合一）：只保留 Meter 一套收集器——嵌套派发
    复用同一 Meter 并按快照差结算，不双记；注入的 fake llm/checker
    不走网关，model_calls=0，结算不编造用量。原 UsageCollector
    删除，其诚实标注语义（usage_known=False）并入结算事件。
    """
    from agent_stack.gateways.model.attempts import Meter, current_meter
    holder: dict = {}
    existing = current_meter.get()
    if existing is not None:
        snap = existing.snapshot()
        try:
            yield holder
        finally:
            holder.update(existing.delta_since(snap))
        return
    meter = Meter()
    token = current_meter.set(meter)
    try:
        yield holder
    finally:
        holder.update(meter.snapshot())
        current_meter.reset(token)


def _settle_reservation(ctx: QuadContext, u: QuadUnit,
                        reservation: dict | None, *, active_s: float,
                        meter: dict | None = None,
                        result: object = None) -> dict:
    """派发结算合一口径（整合线 Meter 实测 + 可靠性线 result 用量）。

    两路用量是同一次派发的两份报告，不求和防双计：网关 Meter 有
    实测时以 Meter 为准，result 用量只补 Meter 未知部分（且更大时
    才采信）；Meter 无实测（fake/注入 checker 不走网关）时用 result
    提取的实际用量（含内部重试 extra_calls）。两路都无回报但派发
    确实跑过（传了 meter 或 result）按预留估算全额入账并标注
    estimated/usage_known=False——未知不等于免费。两者都没传 =
    会话失败等无回报路径（会话用量另有 session 账本基线结算）：
    只释放租约、记实测 wall，不按估算收费防与 session 账双计。
    结算超限不抛错吞结果，熔断标记交 step 下一拍暂停。
    """
    if not reservation:
        return {}
    m = meter or {}
    model_calls = int(m.get("model_calls") or 0)
    unknown = int(m.get("unknown_usage_calls") or 0)
    tin = int(m.get("tokens_in") or 0)
    tout = int(m.get("tokens_out") or 0)
    rtin, rtout, extra, found = _extract_usage(result)
    estimated = 0
    if model_calls:
        usage_known: bool | None = not unknown
        if unknown:
            if found and rtin + rtout > tin + tout:
                tin, tout = rtin, rtout
                usage_known = True
            else:
                estimated = max(
                    0, int(reservation.get("tokens") or 0) - tin - tout)
                tin += estimated
        ctx.store.append_event(u.unit_id, {
            "event": "unit.budget.metered",
            "role": str(reservation.get("role") or ""),
            "model_calls": model_calls,
            "tokens_in": tin, "tokens_out": tout,
            "unknown_usage_calls": unknown,
            "estimated_tokens": estimated,
            "usage_known": usage_known})
    elif found:
        tin, tout = rtin, rtout
        usage_known = True
    elif meter is not None or result is not None:
        estimated = max(0, int(reservation.get("tokens") or 0))
        tin, tout = estimated, 0
        usage_known = False
    else:
        tin, tout = 0, 0
        usage_known = None
    return _record_usage(ctx, u, tokens_in=tin, tokens_out=tout,
                         active_s=max(0.0, float(active_s)),
                         reservation=reservation,
                         estimated_tokens=estimated, extra_calls=extra,
                         usage_known=usage_known, raise_on_exceed=False)


def _ensure_running(ctx: QuadContext, u: QuadUnit) -> QuadUnit:
    fresh = ctx.store.load(u.unit_id)
    if fresh.control_state not in {"running", "replanning"}:
        raise QuadPauseRequested(
            f"Unit 已被人工干预封锁：{u.unit_id} control={fresh.control_state}")
    return fresh


def _escalation_signals(ctx: QuadContext, unit_id: str, stage: str, *,
                        same_error_streak: int = 0,
                        zero_gain_streak: int = 0) -> dict:
    """Derive continuous leverage/uncertainty/foundation signals for a stage."""
    from agent_stack.core.velocity_control import score_leverage_and_route
    ws = ctx.topics.dir(ctx.topic) / "workspace"
    has_foundation = (ws / ".foundation" / "INDEX.md").is_file()
    unit = None
    try:
        unit = ctx.store.load(unit_id) if unit_id else None
    except Exception:  # noqa: BLE001  # noqa: swallow（信号缺 unit 时仍按阶段与地基推导）
        unit = None
    children = list(getattr(unit, "children_ids", None) or [])
    depends = list(getattr(unit, "depends_on", None) or [])
    signals = {
        "role": "planner" if stage == "c4_decompose" else "checker",
        "phase": str(getattr(unit, "phase", "") or "") if unit else "",
        "root_level_foundation": stage in ("c4_decompose", "f1_final"),
        "foundation_synthesis": bool(has_foundation and stage == "c4_decompose"),
        "shared_contract": bool(children or depends),
        "fanout": len(children) + len(depends),
        "core_abstraction": stage in ("c4_decompose", "f1_final"),
        "leaf_independent": bool(unit and not children
                                 and stage == "same_error_diag"),
        "uncertainty": 0.8 if stage == "f1_final" else (
            0.6 if stage == "c4_decompose" else 0.7),
        "blocked": zero_gain_streak >= 2 or same_error_streak >= 2,
        "zero_gain_streak": int(zero_gain_streak or 0),
        "same_error_streak": int(same_error_streak or 0),
        "foundation_support": 1.0 if has_foundation else 0.0,
    }
    routed = score_leverage_and_route(signals)
    return {"leverage_score": routed["leverage_score"],
            "uncertainty_score": routed["uncertainty_score"],
            "zero_gain_streak": int(zero_gain_streak or 0),
            "foundation_support": routed["foundation_support"]}


def _task_zero_gain_streak(ctx: QuadContext, unit_id: str) -> int:
    """Read the persisted velocity-halt streak for a unit, zero when unavailable."""
    if not unit_id:
        return 0
    try:
        path = (ctx.topics.dir(ctx.topic) / "nodes" / unit_id
                / "task_runs.json")
        if not path.is_file():
            return 0
        from agent_stack.flow import quad_escalation as QE
        velocity = QE.unit_velocity_context(
            json.loads(path.read_text(encoding="utf-8")))
        return int((velocity or {}).get("zero_gain_streak") or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（速度上下文读不到按 0 信号处理）
        return 0


def _apply_stage_escalation(ctx: QuadContext, stage: str,
                            same_error_streak: int = 0, *,
                            unit_id: str = "", dynamic: bool = False,
                            leverage_score=None, uncertainty_score=None,
                            zero_gain_streak: int = 0,
                            foundation_support=None) -> dict:
    """Resolve a stage escalation slot, record the claim event, return result."""
    st = str(stage or "").strip().lower()
    if not st:
        return {}
    from agent_stack.agents import model_tier as MT
    root_calls = 0
    try:
        root_row = ctx.store.load(ctx.root_id)
        root_calls = max(0, int((root_row.usage or {}).get("calls") or 0))
    except Exception:  # noqa: BLE001  # noqa: swallow（根用量读不到按 0 常规调用处理，不挡主调用）
        root_calls = 0
    dyn_kw = {}
    if dynamic:
        zgs = int(zero_gain_streak or 0) or _task_zero_gain_streak(
            ctx, unit_id or str(getattr(ctx, "root_id", "") or ""))
        signals = _escalation_signals(
            ctx, unit_id or str(getattr(ctx, "root_id", "") or ""), st,
            same_error_streak=same_error_streak, zero_gain_streak=zgs)
        if leverage_score is not None:
            signals["leverage_score"] = leverage_score
        if uncertainty_score is not None:
            signals["uncertainty_score"] = uncertainty_score
        if foundation_support is not None:
            signals["foundation_support"] = foundation_support
        dyn_kw = {"dynamic": True, **signals}
    try:
        result = MT.resolve_escalation(
            st, topic=str(ctx.topic or ""),
            same_error_streak=same_error_streak,
            observed_calls=root_calls, **dyn_kw)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（提权解析异常按未获批处理，不挡主调用）
        result = {"stage": st, "eligible": False, "allowed": False,
                  "model": "", "claim": {},
                  "why": f"{type(exc).__name__}: {exc}"[:160]}
    if result.get("eligible"):
        claim = result.get("claim") or {}
        try:
            ctx.store.append_event(unit_id or str(getattr(ctx, "root_id", "") or ""), {
                "event": "topic.model.escalation",
                "stage": st, "allowed": bool(result.get("allowed")),
                "model": str(result.get("model") or ""),
                "configured_model": str(result.get("configured_model") or ""),
                "same_error_streak": int(result.get("same_error_streak") or 0),
                "observed_calls": root_calls,
                "slot": str(claim.get("slot") or "economy"),
                "topic_calls": claim.get("topic_calls"),
                "escalated_calls": claim.get("escalated_calls"),
                "share": claim.get("share"),
                "consume_slot": bool(claim.get("consume_slot",
                                               claim.get("allowed"))),
                "route": str(claim.get("route") or ""),
                "priority_score": claim.get("priority_score"),
                "reason": str(claim.get("reason") or "")})
        except Exception:  # noqa: BLE001  # noqa: swallow（提权留痕事件写失败不影响本次模型调用）
            pass
    return result


def _call_llm(ctx: QuadContext, u: QuadUnit, prompt: str, **kw):
    """LLM 派发：预留租约 + Meter 实测 + result 用量合一结算。"""
    _ensure_running(ctx, u)
    stage = str(kw.pop("stage", "") or "")
    streak = kw.pop("same_error_streak", 0)
    zero_gain = kw.pop("zero_gain_streak", 0)
    if stage:
        escalation = _apply_stage_escalation(
            ctx, stage, streak, unit_id=u.unit_id, dynamic=True,
            zero_gain_streak=int(zero_gain or 0))
        if escalation.get("model"):
            kw["model"] = escalation["model"]
    reservation = _reserve_call(ctx, u, "llm")
    started = time.monotonic()
    meter: dict = {}
    result = None
    try:
        with _metered() as meter:
            result = ctx.llm(prompt, **kw)
    finally:
        _settle_reservation(ctx, u, reservation,
                            active_s=time.monotonic() - started,
                            meter=meter, result=result)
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
class QuadHooks:
    _filter_decision_gated: Callable | None = None
    _pause_for_error: Callable | None = None
    _step_unit: Callable | None = None
    _wave_fatal: Callable | None = None
    _macro_contract_reject: Callable | None = None
    _macro_spawn_children: Callable | None = None
    _commit_staged_report: Callable | None = None
    _parent_brief: Callable | None = None
    _run_session: Callable | None = None
    _check: Callable | None = None
    _reject: Callable | None = None
    _record_forced_reject: Callable | None = None
    _final_review: Callable | None = None
    _planner_call: Callable | None = None
    _session_store: Callable | None = None
    _available_model_families: Callable | None = None

    def resolve(self, name: str) -> Callable:
        if name not in self.__dataclass_fields__:
            raise AttributeError(name)
        callback = getattr(self, name)
        if callback is not None:
            return callback
        from agent_stack.flow import quad_runner
        return getattr(quad_runner, name)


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
    #: 结算超限标记：派发结算（raise_on_exceed=False）落此标记，
    #: step 下一拍据此暂停后续派发（见 _record_usage）。
    budget_exceeded_reason: str = ""
    hooks: QuadHooks = field(default_factory=QuadHooks)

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
