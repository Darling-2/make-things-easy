"""多路并发稳定供应 —— 「失败 → 动作」单一决策者 + 加权并发供应池。

定位
----
模型 / agent 供应不是主备关系，而是**同时在场的多路产能**：
  · 所有可用供应按有效权重 × 在途负载抽样，没有主次、绝不阻塞等某一路；
  · 临时 429 / 忙 / 静默挂死只短暂降权（2~10s）与降权，成功或闲置后
    自动回补；只有鉴权 / 额度 / 下线这类硬证据才暂停（30s 起指数递增）；
  · 会话亲和是加分不是锁；全员暂停时按权重 panic 兜底，不整体断供；
  · `decide()` 是唯一的「失败证据 → 动作」函数（忽略 / 换路 / 等待 / 上报），
    外部网关（Magpie）在线时瞬态失败只上报，不叠加本地等待。

文献口径（LiteLLM / OpenRouter / Envoy / Portkey / Magpie）：429 是软成本
不是硬故障；同组有健康候选时等待为 0；每个供应保留 exploration 份额；
亲和只作偏好；全熔断必须旁路。

边界：零第三方依赖、纯决策 + 进程内状态、不写盘不发 HTTP（持久化由
`agents/supply_pool.py` 负责）；`UNKNOWN` / 上下文超长绝不记到供应头上。
"""
from __future__ import annotations

import hashlib
import random
import threading
import time
from dataclasses import dataclass, field

import agent_stack.gateways.model.failure as _F

IGNORE = "ignore"
WAIT_RETRY = "wait_retry"
ROTATE_TARGET = "rotate_target"
FALLBACK = "fallback"
SURFACE = "surface"

#: 外部供给模式标识（Magpie 等网关已承担等待与账号池轮换）。
MODE_MAGPIE = "magpie"
MODE_DIRECT = "direct"
#: 退避/等待上限（与 LiteLLM/Portkey 一致：不把 3600s 变成一次干等一小时）。
RETRY_AFTER_CAP_S = 60.0


@dataclass(frozen=True)
class Action:
    """一次供给失败的唯一动作结论（可写进决策记录/账本）。"""

    kind: str
    wait_s: float = 0.0
    cooldown_s: float = 0.0
    reason: str = ""
    evidence: dict = field(default_factory=dict)

    @property
    def should_retry(self) -> bool:
        return self.kind == WAIT_RETRY

    @property
    def should_switch(self) -> bool:
        return self.kind in (ROTATE_TARGET, FALLBACK)

    def as_meta(self) -> dict:
        return {"action": self.kind, "wait_s": round(self.wait_s, 2),
                "cooldown_s": round(self.cooldown_s, 2),
                "reason": self.reason, **self.evidence}


def backoff_s(attempt: int, *, retry_after_s: float = 0.0,
              base_s: float = 1.0, cap_s: float = 8.0,
              jitter: bool = True, rng: random.Random | None = None) -> float:
    """上游明确等待优先；否则指数退避 + 全抖动（避免并发重试对齐）。"""
    cap = max(0.0, float(cap_s))
    ra = max(0.0, float(retry_after_s or 0))
    if ra > 0:
        return min(cap, ra)
    n = max(0, int(attempt or 0))
    ceiling = min(cap, max(0.0, base_s) * (2 ** min(n, 20)))
    if ceiling <= 0:
        return 0.0
    if not jitter:
        return ceiling
    r = rng or random
    return r.uniform(0.0, ceiling)


def decide(ev: _F.Evidence, *, mode: str = MODE_DIRECT,
           attempt: int = 0, budget_s: float = 0.0,
           has_alternatives: bool = False,
           retry_wait_s: float | None = None,
           wait_base_s: float = 1.0,
           wait_cap_s: float = RETRY_AFTER_CAP_S,
           jitter: bool = True) -> Action:
    """把一次分类后的失败映射为唯一动作（含「等多久」）。

      · 不认识的失败 / 上下文超长 → `ignore`（不记到供应头上）；
      · 硬失败（额度/鉴权/下线/垃圾回答）→ `fallback`；
      · 瞬态且同池有健康候选 → `rotate_target`（等待 0，立即换路）；
      · 瞬态无候选 → 尊重 Retry-After（封顶 60s）或退避后 `wait_retry`；
        剩余预算不够等待 → `surface`（如实上报，不空等）；
      · Magpie 在线 → 瞬态 `surface`（它已等待/换过账号与供应商）。

    「等多久」只在这里算：调用方（会话层的 env 覆盖/默认等待、API 驱动的
    短退避）**不得再自己 sleep 一份**，只能把期望值作为 `retry_wait_s`
    传进来（仍由本函数判预算是否够等），或用 `wait_base_s`/`wait_cap_s`/
    `jitter` 表达该场景的退避口径——公式仍只有 `backoff_s` 一份。
    注意：注入的 `retry_wait_s` **原样采用、不受 `RETRY_AFTER_CAP_S`(60s) 封顶**
    （由调用方自己封顶：会话层 `_rate_wait_s` clamp 到 180s；审查 A3）；只有
    走 `backoff_s` 的路径才吃 `wait_cap_s`（默认 60s）。
    """
    kind = str(getattr(ev, "kind", _F.UNKNOWN) or _F.UNKNOWN)
    ra = float(getattr(ev, "retry_after_s", 0) or 0)
    if not getattr(ev, "supply_failure", False) or kind in (
            _F.UNKNOWN, _F.CONTEXT_OVERFLOW):
        return Action(IGNORE, reason="not_supply_failure",
                      evidence={"kind": kind})
    misc = {"kind": kind, "status": getattr(ev, "status", 0), "mode": mode}
    if getattr(ev, "hard", False):
        return Action(FALLBACK, cooldown_s=min(RETRY_AFTER_CAP_S, ra),
                      reason="hard_failure", evidence=misc)
    if mode == MODE_MAGPIE:
        return Action(SURFACE, reason="external_gateway_owns_transient",
                      evidence=misc)
    if has_alternatives:
        return Action(ROTATE_TARGET, wait_s=0.0,
                      reason="healthy_sibling_available", evidence=misc)
    wait: float | None = None
    if retry_wait_s is not None:
        try:
            wait = max(0.0, float(retry_wait_s))
        except (TypeError, ValueError):
            wait = None
    if wait is None:
        wait = backoff_s(attempt, retry_after_s=ra, base_s=wait_base_s,
                         cap_s=wait_cap_s, jitter=jitter)
    if budget_s and float(budget_s) < wait:
        return Action(SURFACE, reason="deadline_before_retry",
                      evidence={**misc, "wait_needed_s": round(wait, 2)})
    return Action(WAIT_RETRY, wait_s=wait,
                  reason=("upstream_retry_after" if ra > 0
                          else "exponential_backoff"), evidence=misc)


# ── 多路并发供应池（所有供应同时活跃，软惩罚而非硬踢出）──────────
RATE_SOFT_S = 6.0          # 临时 429 的短暂停顿（上限 8s，几秒就恢复）
BUSY_SOFT_S = 8.0          # 忙/无响应/传输的短暂停顿
EXPLORATION_FLOOR = 0.05   # 任何供应最低保留 5% 权重，保证能观察到恢复
AFFINITY_BONUS = 1.35      # 会话亲和是加分不是锁（不等待、不排他）
DECAY_IDLE_S = 60.0        # 闲置超过 60s 自动向基础权重回补
PACE_RELAX_AFTER = 3       # 连续干净成功多少次后允许按事实放宽参考节奏
PACE_RELAX_FLOOR = 0.25    # 事实最多把参考间隔/窗口放宽到 25%（RPM 最多 ×4）
PACE_TIGHT_CEIL = 4.0      # 事实最多把参考节奏收紧到 4 倍


@dataclass(frozen=True)
class ProviderLimit:
    """同一供应商（或同一限额池）的并发与启动节奏上限。

    供应商条件与设备条件都落在准入这一层：并发上限按"同时在飞的会话数"
    控制（不是频率窗口），`rpm` / `min_gap_s` 控制启动节奏，避免一次放
    一大批 agent 把同一家上游打出一串 429。
    """

    max_inflight: int = 4
    initial_inflight: int = 1
    rpm: int = 0              # 0 = 不设每分钟启动上限
    min_gap_s: float = 0.0    # 同一供应商两次启动的最小间隔
    increase_after: int = 0   # 0 = 用池级 increase_after
    prior_rpm: int = 0        # 硬规则参考 RPM（rateplan/model-limits，仅参考）
    prior_spacing_s: float = 0.0   # 由硬规则折算的参考启动间隔
    learned_spacing_s: float = 0.0  # 真实 429 经验学到的间隔（事实）
    source: str = ""          # explicit | rateplan | model-limits | default


@dataclass
class Supply:
    """一路可独立承接任务的 agent / 模型供应。"""

    name: str
    kind: str = "api"
    provider: str = ""        # 同一供应商/限额池分组键；空 = 按 name 独立
    weight: float = 1.0
    min_weight: float = EXPLORATION_FLOOR
    max_inflight: int = 2     # 单路并发硬上限（自适应只会在此之下调整）
    meta: dict = field(default_factory=dict)


@dataclass
class Allocation:
    """一次并发分配结论；`reserved=True` 表示已在途计数 +1，需 release。"""

    supply: Supply | None
    wait_s: float = 0.0
    reason: str = ""
    candidates: list[str] = field(default_factory=list)
    panic: bool = False
    reserved: bool = False


@dataclass
class SupplyState:
    weight: float
    inflight: int = 0
    limit: int = 1             # 自适应并发上限（1..ceiling）
    peak_limit: int = 1
    success_streak: int = 0
    soft_until: float = 0.0
    hard_until: float = 0.0
    consecutive_hard: int = 0
    consecutive_transient: int = 0
    ok: int = 0
    rate_fails: int = 0
    stalls: int = 0
    last_kind: str = ""
    last_ts: float = 0.0
    ttft_ema: float | None = None


@dataclass
class ProviderFact:
    """供应商维度的实测节奏事实：参考先验由此按真实结果放宽或收紧。"""

    tight: float = 1.0        # 节奏因子：>1 收紧参考，<1 按事实放宽（有下限）
    ok_streak: int = 0        # 距上次放宽的干净成功计数
    rate_429: int = 0
    ok: int = 0


def _is_paused(state, now: float) -> bool:
    """硬/软暂停截止时间任一未过即视为暂停。"""
    return state.hard_until > now or state.soft_until > now


def _max_wait(waits: list[tuple[float, str]]) -> float:
    """取正等待时间的最大值；没有正值时为 0。"""
    return max((x[0] for x in waits if x[0] > 0), default=0.0)


def _wait_reason(waits: list[tuple[float, str]], w: float) -> str:
    """根据等待原因集合与最大等待时间判定饱和/节奏/设备忙。"""
    reasons = {why for _, why in waits}
    if ("device_busy" in reasons and "inflight" not in reasons
            and "provider_inflight" not in reasons and w <= 0):
        return "device_busy"
    return "paced" if w > 0 else "saturated"


class ConcurrentPool:
    """加权并发供应池：所有供应同时活跃，按真实结果软升降权与调并发。

    并发治理（不超发、不吃不饱）：
      · 每路有效并发上限 = min(自适应 limit, Supply.max_inflight, ProviderLimit.max_inflight)；
      · `reserve()` 原子完成「有在途余量 + 供应商节奏允许 + 设备允许 → 占位」，
        占不到就返回 `saturated / paced / device_busy`，由调用方等待或暂缓；
      · 自适应（AIMD）：连续成功 `increase_after` 次并发 +1，遇 429/忙/挂死
        并发减半（不低于 1），硬失败回落到 1；
      · 权重 × 剩余并发余量，让空闲的供应拿到更多流量（最大化利用率）；
      · 全部暂停时 panic 按权重兜底，不整体断供。
    """

    def __init__(self, supplies: list[Supply] | None = None, *,
                 clock=None, rng=None,
                 soft_429_s: float = RATE_SOFT_S,
                 soft_busy_s: float = BUSY_SOFT_S,
                 adaptive: bool = True,
                 increase_after: int = 4,
                 relax_after: int = PACE_RELAX_AFTER,
                 stagger_s: float = 0.0,
                 provider_limits: dict[str, ProviderLimit] | None = None,
                 device_limit=None) -> None:
        self.clock = clock or time.monotonic
        self.rng = rng or random
        self.soft_429_s = soft_429_s
        self.soft_busy_s = soft_busy_s
        self.adaptive = bool(adaptive)
        self.increase_after = max(1, int(increase_after))
        self.relax_after = max(1, int(relax_after))
        self.stagger_s = max(0.0, float(stagger_s or 0.0))
        self.provider_limits: dict[str, ProviderLimit] = dict(
            provider_limits or {})
        self.device_limit = device_limit  # callable() -> int|None（设备总能开的会话数）
        self.supplies: dict[str, Supply] = {}
        self.states: dict[str, SupplyState] = {}
        self._pins: dict[str, str] = {}
        self._pfacts: dict[str, ProviderFact] = {}
        self._starts: dict[str, list[float]] = {}
        self._last_start: dict[str, float] = {}
        self._last_launch = -1e18
        self._lock = threading.RLock()
        for s in supplies or []:
            self.add(s)

    # ── 基础 ────────────────────────────────────────────────
    def add(self, supply: Supply) -> None:
        with self._lock:
            self.supplies[supply.name] = supply
            pl = self.provider_limits.get(self._provider_of(supply))
            init = pl.initial_inflight if pl else 1
            limit = max(1, min(int(init), self._ceiling(supply)))
            self.states[supply.name] = SupplyState(
                weight=float(supply.weight), limit=limit, peak_limit=limit)
            self._pfacts.setdefault(self._provider_of(supply), ProviderFact())

    def _provider_of(self, supply: Supply) -> str:
        return str(supply.provider or supply.name)

    def _ceiling(self, supply: Supply) -> int:
        pl = self.provider_limits.get(self._provider_of(supply))
        ceil = max(1, int(supply.max_inflight))
        if pl is not None:
            ceil = min(ceil, max(1, int(pl.max_inflight)))
        return max(1, ceil)

    @staticmethod
    def pin_key(session: str) -> str:
        return hashlib.sha256(str(session or "").encode("utf-8")).hexdigest()[:24]

    def _provider_inflight(self, provider: str) -> int:
        return sum(st.inflight for name, st in self.states.items()
                   if self._provider_of(self.supplies[name]) == provider)

    def _starts_in_window(self, provider: str, now: float) -> list[float]:
        rows = [t for t in self._starts.get(provider) or ()
                if now - t < 60.0]
        self._starts[provider] = rows
        return rows

    def _pace_effective(self, provider: str) -> tuple[float, int, float, float]:
        """参考节奏 × 实测事实 → (有效最小间隔, 有效 RPM, tight, 参考间隔)。

        硬规则（rateplan/model-limits）只是参考：连续干净成功按 `relax_after`
        逐步放宽（下限 `PACE_RELAX_FLOOR`，RPM 最多 ×4）；出现 429/忙/挂死按
        事实收紧（上限 `PACE_TIGHT_CEIL`）。显式配置（source=explicit）不被
        放宽，只允许按事实收紧。
        """
        pl = self.provider_limits.get(provider)
        if pl is None:
            return 0.0, 0, 1.0, 0.0
        fact = self._pfacts.get(provider)
        tight = max(0.05, float(fact.tight) if fact is not None else 1.0)
        floor = 1.0 if str(pl.source) == "explicit" else PACE_RELAX_FLOOR
        factor = max(floor, tight)
        gap = max(0.0, float(pl.min_gap_s)) * factor
        rpm = max(1, int(round(pl.rpm / factor))) if pl.rpm > 0 else 0
        return gap, rpm, tight, max(0.0, float(pl.min_gap_s))

    def _pacing_wait(self, provider: str, now: float) -> float:
        pl = self.provider_limits.get(provider)
        wait = 0.0
        if self._last_launch != -1e18:
            wait = max(wait, self._last_launch + self.stagger_s - now)
        if pl is None:
            return max(0.0, wait)
        gap, rpm, _tight, _ref = self._pace_effective(provider)
        last = self._last_start.get(provider)
        if gap > 0 and last is not None:
            wait = max(wait, last + gap - now)
        if rpm > 0:
            starts = self._starts_in_window(provider, now)
            if len(starts) >= rpm:
                wait = max(wait, starts[0] + 60.0 - now)
        return max(0.0, wait)

    def _note_provider_fact(self, provider: str, ok: bool, kind: str) -> None:
        fact = self._pfacts.setdefault(provider, ProviderFact())
        if ok:
            fact.ok += 1
            fact.ok_streak += 1
            pl = self.provider_limits.get(provider)
            floor = 1.0 if (pl is not None
                            and str(pl.source) == "explicit") else PACE_RELAX_FLOOR
            if fact.ok_streak >= self.relax_after:
                fact.ok_streak = 0
                fact.tight = max(floor, fact.tight * 0.8)
            return
        fact.ok_streak = 0
        if kind == _F.RATE_LIMITED:
            fact.rate_429 += 1
            fact.tight = min(PACE_TIGHT_CEIL, fact.tight * 1.5)
        elif kind in _F.HARD:
            fact.tight = min(PACE_TIGHT_CEIL, fact.tight * 1.5)
        else:
            fact.tight = min(PACE_TIGHT_CEIL, fact.tight * 1.25)

    def _capacity(self, supply: Supply, now: float,
                  *, check_device: bool = False) -> tuple[bool, float, str]:
        st = self.states[supply.name]
        if st.hard_until > now:
            return False, max(0.0, st.hard_until - now), "hard_paused"
        if st.soft_until > now:
            return False, st.soft_until - now, "soft_paused"
        if st.inflight >= max(1, min(st.limit, self._ceiling(supply))):
            return False, 0.0, "inflight"
        provider = self._provider_of(supply)
        pl = self.provider_limits.get(provider)
        if pl is not None and self._provider_inflight(provider) >= max(
                1, int(pl.max_inflight)):
            return False, 0.0, "provider_inflight"
        wait = self._pacing_wait(provider, now)
        if wait > 0:
            return False, wait, "paced"
        if check_device and self.device_limit is not None:
            try:
                cap = self.device_limit()
            except Exception:  # noqa: BLE001  # noqa: swallow（读不到设备容量=不因设备额外拦）
                cap = None
            if cap is not None:
                total = sum(s.inflight for s in self.states.values())
                if total >= int(cap):
                    return False, 0.0, "device_busy"
        return True, 0.0, "ok"

    def _ordered(self, exclude: set[str]) -> list[Supply]:
        rows = []
        for name, sup in self.supplies.items():
            if name in exclude:
                continue
            rows.append(sup)
        return rows

    def _weight_of(self, supply: Supply, now: float, pinned: str) -> float:
        st = self.states[supply.name]
        base = max(float(supply.min_weight), float(st.weight))
        if st.last_ts and now - st.last_ts > DECAY_IDLE_S:
            base = min(float(supply.weight), base * 1.5)
        headroom = max(0, min(st.limit, self._ceiling(supply)) - st.inflight)
        eff = base * (1.0 + 0.5 * headroom)
        if st.ok == 0 and not st.last_kind:
            eff *= 0.35  # 未证明的新供应先小流量试探
        if pinned == supply.name:
            eff *= AFFINITY_BONUS
        return max(1e-6, eff)

    def _pick_weighted(self, rows: list[Supply], now: float,
                       pinned: str) -> Supply:
        weights = [self._weight_of(s, now, pinned) for s in rows]
        return self.rng.choices(rows, weights=weights, k=1)[0]

    def _allocate_locked(self, *, key: str, exclude: set[str], now: float,
                         reserve: bool) -> Allocation:
        rows = self._ordered(exclude)
        if not rows:
            return Allocation(None, reason="no_supply")
        candidates = [s.name for s in rows]
        paused = [s for s in rows
                  if _is_paused(self.states[s.name], now)]
        if len(paused) == len(rows):
            # 全员暂停 → panic 兜底（按权重放一路，绝不整体断供）
            pinned = self._pins.get(self.pin_key(key)) if key else ""
            pick = self._pick_weighted(rows, now, pinned)
            if reserve:
                self._begin_locked(pick, now)
            return Allocation(pick, reason="panic_bypass", candidates=candidates,
                              panic=True, reserved=reserve)
        ready: list[Supply] = []
        waits: list[tuple[float, str]] = []
        for s in rows:
            ok, wait, why = self._capacity(s, now, check_device=reserve)
            if ok:
                ready.append(s)
            else:
                waits.append((wait, why))
        if not ready:
            waits.sort(reverse=True)
            w = _max_wait(waits)
            reason = _wait_reason(waits, w)
            return Allocation(None, wait_s=round(w, 2), reason=reason,
                              candidates=candidates)
        pinned = self._pins.get(self.pin_key(key)) if key else ""
        pick = self._pick_weighted(ready, now, pinned)
        if reserve:
            self._begin_locked(pick, now)
        return Allocation(pick, wait_s=0.0,
                          reason=("affinity_preferred" if pinned == pick.name
                                  else "weighted_concurrent"),
                          candidates=[s.name for s in ready],
                          reserved=reserve)

    def _begin_locked(self, supply: Supply, now: float) -> None:
        st = self.states[supply.name]
        st.inflight += 1
        provider = self._provider_of(supply)
        self._starts.setdefault(provider, []).append(now)
        self._last_start[provider] = now
        self._last_launch = now

    def allocate(self, *, key: str = "", exclude: tuple[str, ...] | set[str] = (),
                 now: float | None = None) -> Allocation:
        """按权重 × 余量抽样一路（不占位；饱和/节奏未到返回 None+reason）。"""
        with self._lock:
            t = float(self.clock() if now is None else now)
            return self._allocate_locked(key=key, exclude=set(exclude or ()),
                                         now=t, reserve=False)

    def reserve(self, *, key: str = "", exclude: tuple[str, ...] | set[str] = (),
                now: float | None = None) -> Allocation:
        """与 allocate 同口径，但成功时原子占一个在途位（session 用）。"""
        with self._lock:
            t = float(self.clock() if now is None else now)
            return self._allocate_locked(key=key, exclude=set(exclude or ()),
                                         now=t, reserve=True)

    def begin(self, name: str) -> bool:
        """显式占位（兼容入口）：受并发上限约束，满了返回 False。"""
        with self._lock:
            sup = self.supplies.get(name)
            if sup is None:
                return False
            now = float(self.clock())
            ok, _w, _why = self._capacity(sup, now, check_device=True)
            if not ok:
                return False
            self._begin_locked(sup, now)
            return True

    def end(self, name: str) -> None:
        self.release(name)

    def release(self, name: str) -> None:
        with self._lock:
            st = self.states.get(name)
            if st is not None:
                st.inflight = max(0, st.inflight - 1)

    def allocate_many(self, n: int, *, key: str = "",
                      exclude: tuple[str, ...] | set[str] = (),
                      now: float | None = None,
                      device_cap: int | None = None) -> list[Allocation]:
        """为并发波次挑最多 n 路不同且当前有并发余量的供应（不占位）。"""
        with self._lock:
            t = float(self.clock() if now is None else now)
            used = set(exclude or ())
            out: list[Allocation] = []
            limit = max(0, int(n))
            if device_cap is not None and int(device_cap) >= 0:
                total = sum(s.inflight for s in self.states.values())
                left = max(0, int(device_cap) - total)
                limit = min(limit, left)
            for _ in range(limit):
                a = self._allocate_locked(key=key, exclude=used, now=t,
                                          reserve=False)
                if a.supply is None:
                    break
                out.append(a)
                used.add(a.supply.name)
            return out

    def _apply_success(self, sup, st, t: float, base: float,
                       ttft_s: float | None) -> dict:
        st.weight = min(base, st.weight * 1.25 + 0.02)
        st.soft_until = 0.0
        st.hard_until = 0.0
        st.consecutive_hard = 0
        st.consecutive_transient = 0
        st.ok += 1
        st.success_streak += 1
        pl = self.provider_limits.get(self._provider_of(sup))
        need = (pl.increase_after if pl is not None
                and pl.increase_after > 0 else self.increase_after)
        if self.adaptive and st.limit < self._ceiling(sup) \
                and st.success_streak >= max(1, int(need)):
            st.limit += 1
            st.peak_limit = max(st.peak_limit, st.limit)
            st.success_streak = 0
        if ttft_s is not None and ttft_s >= 0:
            st.ttft_ema = (ttft_s if st.ttft_ema is None
                           else st.ttft_ema * 0.7 + float(ttft_s) * 0.3)
        self._note_provider_fact(self._provider_of(sup), True, "")
        return {"counted": True, "action": "recover",
                "weight": round(st.weight, 3), "limit": st.limit}

    def _apply_failure(self, sup, st, t: float, ra: float,
                       floor_w: float, kind: str) -> dict:
        st.success_streak = 0
        self._note_provider_fact(self._provider_of(sup), False, kind)
        if kind in _F.HARD:
            st.consecutive_hard += 1
            st.consecutive_transient = 0
            st.weight = max(floor_w, st.weight * 0.3)
            if self.adaptive:
                st.limit = 1
            pause = min(3600.0, 30.0 * (2 ** min(st.consecutive_hard - 1, 7)))
            if ra:
                pause = min(3600.0, max(pause, ra))
            st.hard_until = t + pause
            return {"counted": True, "action": "hard_pause",
                    "cooldown_s": round(st.hard_until - t, 2),
                    "weight": round(st.weight, 3), "limit": st.limit}

        st.consecutive_transient += 1
        st.consecutive_hard = 0
        if self.adaptive:
            st.limit = max(1, st.limit // 2)
        if kind == _F.RATE_LIMITED:
            st.rate_fails += 1
            st.weight = max(floor_w, st.weight * 0.55)
            st.soft_until = t + min(8.0, max(2.0, ra or self.soft_429_s))
            if st.consecutive_transient >= 4 or ra > 30:
                n = max(0, st.consecutive_transient - 4)
                st.hard_until = t + min(
                    300.0, max(15.0, ra or 20.0 * (2 ** min(n, 4))))
            action = "soft_429"
        else:
            st.stalls += 1
            st.weight = max(floor_w, st.weight * 0.65)
            st.soft_until = t + min(10.0, max(2.0, ra or self.soft_busy_s))
            if st.consecutive_transient >= 3:
                n = max(0, st.consecutive_transient - 3)
                st.hard_until = t + min(600.0, 20.0 * (2 ** min(n, 5)))
            action = "soft_busy"
        return {"counted": True, "action": action,
                "cooldown_s": round(max(st.soft_until, st.hard_until) - t, 2),
                "weight": round(st.weight, 3), "limit": st.limit}

    def on_result(self, name: str, ok: bool, *, kind: str = "",
                  retry_after_s: float = 0.0, ttft_s: float | None = None,
                  now: float | None = None) -> dict:
        """用真实结果软升降权与自适应并发；返回动作摘要供决策记录。"""
        with self._lock:
            sup = self.supplies.get(name)
            st = self.states.get(name)
            if sup is None or st is None:
                return {"counted": False, "reason": "unknown_supply"}
            t = float(self.clock() if now is None else now)
            st.last_ts = t
            st.last_kind = kind or ("ok" if ok else "")
            ra = max(0.0, float(retry_after_s or 0))
            base = max(float(sup.weight), 1e-6)
            floor_w = max(float(sup.min_weight), 0.01)
            if ok:
                return self._apply_success(sup, st, t, base, ttft_s)

            if kind in (_F.UNKNOWN, _F.CONTEXT_OVERFLOW, ""):
                return {"counted": False, "reason": "ignored_evidence"}
            return self._apply_failure(sup, st, t, ra, floor_w, kind)


    def pin(self, key: str, name: str) -> None:
        with self._lock:
            if key and name in self.supplies:
                self._pins[self.pin_key(key)] = name

    def snapshot(self) -> dict:
        with self._lock:
            t = float(self.clock())
            providers: dict[str, dict] = {}
            for name, s in self.supplies.items():
                p = self._provider_of(s)
                pl = self.provider_limits.get(p)
                gap, erpm, tight, _ref = self._pace_effective(p)
                fact = self._pfacts.get(p) or ProviderFact()
                slot = providers.setdefault(p, {
                    "inflight": 0,
                    "max_inflight": pl.max_inflight if pl else s.max_inflight,
                    "rpm": pl.rpm if pl else 0,
                    "min_gap_s": pl.min_gap_s if pl else 0.0,
                    "prior_rpm": pl.prior_rpm if pl else 0,
                    "prior_spacing_s": pl.prior_spacing_s if pl else 0.0,
                    "learned_spacing_s": pl.learned_spacing_s if pl else 0.0,
                    "source": pl.source if pl else "default",
                    "eff_rpm": erpm, "eff_min_gap_s": round(gap, 3),
                    "tight": round(tight, 3),
                    "rate_429": fact.rate_429,
                    "ok_streak": fact.ok_streak,
                    "starts_60s": len(self._starts_in_window(p, t)),
                })
                slot["inflight"] += self.states[name].inflight
            dev = None
            if self.device_limit is not None:
                try:
                    dev = self.device_limit()
                except Exception:  # noqa: BLE001  # noqa: swallow（快照读不到设备容量如实留空）
                    dev = None
            return {
                "supplies": {
                    n: {"kind": s.kind, "provider": self._provider_of(s),
                        "weight": round(self.states[n].weight, 3),
                        "inflight": self.states[n].inflight,
                        "limit": self.states[n].limit,
                        "peak_limit": self.states[n].peak_limit,
                        "soft_left_s": round(
                            max(0.0, self.states[n].soft_until - t), 1),
                        "hard_left_s": round(
                            max(0.0, self.states[n].hard_until - t), 1),
                        "ok": self.states[n].ok,
                        "rate_fails": self.states[n].rate_fails,
                        "stalls": self.states[n].stalls,
                        "last_kind": self.states[n].last_kind}
                    for n, s in self.supplies.items()},
                "providers": providers,
                "device_limit": dev,
                "pins": len(self._pins),
            }

    def export_state(self) -> dict:
        """导出可落盘的相对状态（剩余冷却/闲置时长，不存单调时钟）。"""
        with self._lock:
            t = float(self.clock())
            out: dict = {}
            for n, st in self.states.items():
                out[n] = {
                    "weight": round(float(st.weight), 4),
                    "limit": int(st.limit),
                    "peak_limit": int(st.peak_limit),
                    "success_streak": int(st.success_streak),
                    "soft_left_s": round(max(0.0, st.soft_until - t), 2),
                    "hard_left_s": round(max(0.0, st.hard_until - t), 2),
                    "consecutive_hard": st.consecutive_hard,
                    "consecutive_transient": st.consecutive_transient,
                    "ok": st.ok, "rate_fails": st.rate_fails,
                    "stalls": st.stalls, "last_kind": st.last_kind,
                    "idle_s": (round(max(0.0, t - st.last_ts), 2)
                               if st.last_ts else None),
                    "ttft_ema": st.ttft_ema,
                }
            facts = {
                p: {"tight": round(float(f.tight), 3),
                    "ok_streak": int(f.ok_streak),
                    "rate_429": int(f.rate_429), "ok": int(f.ok)}
                for p, f in self._pfacts.items()}
            return {"version": 2, "supplies": out, "providers": facts}

    def _restore_one_supply(self, sup, st, e: dict, t: float) -> bool:
        try:
            base = max(float(sup.weight), 1e-6)
            floor_w = max(float(sup.min_weight), 0.01)
            st.weight = min(base, max(floor_w,
                                      float(e.get("weight") or base)))
            ceil = self._ceiling(sup)
            st.limit = max(1, min(ceil, int(e.get("limit")
                                            or st.limit)))
            st.peak_limit = max(st.limit, int(e.get("peak_limit")
                                              or st.limit))
            st.success_streak = int(e.get("success_streak") or 0)
            st.soft_until = t + float(e.get("soft_left_s") or 0)
            st.hard_until = t + float(e.get("hard_left_s") or 0)
            st.consecutive_hard = int(e.get("consecutive_hard") or 0)
            st.consecutive_transient = int(
                e.get("consecutive_transient") or 0)
            st.ok = int(e.get("ok") or 0)
            st.rate_fails = int(e.get("rate_fails") or 0)
            st.stalls = int(e.get("stalls") or 0)
            st.last_kind = str(e.get("last_kind") or "")
            idle = e.get("idle_s")
            st.last_ts = (t - float(idle)) if idle is not None else 0.0
            tt = e.get("ttft_ema")
            st.ttft_ema = float(tt) if tt is not None else None
        except (TypeError, ValueError):  # noqa: swallow（单条坏状态跳过，不阻断其它供应温启动）
            return False
        return True

    def _import_provider_facts(self, pf: dict, known: set) -> None:
        for p, e in pf.items():
            key = str(p)
            if key not in known or not isinstance(e, dict):
                continue
            f = self._pfacts.setdefault(key, ProviderFact())
            try:
                f.tight = min(PACE_TIGHT_CEIL,
                              max(0.05, float(e.get("tight") or 1.0)))
                f.ok_streak = int(e.get("ok_streak") or 0)
                f.rate_429 = int(e.get("rate_429") or 0)
                f.ok = int(e.get("ok") or 0)
            except (TypeError, ValueError):  # noqa: swallow（单条供应商事实坏值跳过：该路退回参考节奏，不影响其它路温启动）
                continue

    def import_state(self, doc: dict, *, max_age_s: float = 7 * 86400.0) -> int:
        """从落盘状态温启动；只恢复已知供应，过期计时自动丢弃。"""
        if not isinstance(doc, dict):
            return 0
        raw = doc.get("supplies")
        if not isinstance(raw, dict):
            return 0
        with self._lock:
            t = float(self.clock())
            age = float(doc.get("age_s") or 0)
            if age > max_age_s:
                return 0
            n = 0
            for name, e in raw.items():
                sup = self.supplies.get(str(name))
                st = self.states.get(str(name))
                if sup is None or st is None or not isinstance(e, dict):
                    continue
                if self._restore_one_supply(sup, st, e, t):
                    n += 1
            known = {self._provider_of(s) for s in self.supplies.values()}
            pf = doc.get("providers")
            if isinstance(pf, dict):
                self._import_provider_facts(pf, known)
            return n


__all__ = [
    "IGNORE", "WAIT_RETRY", "ROTATE_TARGET", "FALLBACK", "SURFACE",
    "MODE_MAGPIE", "MODE_DIRECT", "RETRY_AFTER_CAP_S", "RATE_SOFT_S",
    "BUSY_SOFT_S", "EXPLORATION_FLOOR", "Action", "ProviderLimit", "backoff_s", "decide",
    "Supply", "Allocation", "SupplyState", "ProviderFact", "ConcurrentPool",
]
