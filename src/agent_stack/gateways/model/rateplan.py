"""每家上游的显式限速/额度计划（rate plan）—— 429 不靠猜，靠声明。

为什么要有这一层（用户原话的落点）
--------------------------------
"让模型 429 不靠猜测，而是明确的速率和额度。每家供应商的规则可能不一样，
要单独设置。"

在此之前系统里只有两类"额度"知识，都是**事后**的：
  · rank 表里的 per-model rpm/rpd（717 条里 134 条手填，来源不明）——
    policy.over_quota 消费，超了挪到候选末尾（软）；
  · supply.py 从 429 前的间隔分位学 spacing_s——撞了才知道，撞得越多学得越准。
两层共同的盲区：**发出请求之前没有任何东西能说"这一发会不会撞"**。每次
429 都是真烧掉一次上游调用、真占一格冷却阶梯。

rateplan 把这件事倒过来：每家上游把官方文档给的 RPM / RPD / TPM 写进
`config/rateplan.json`（带来源 URL 和检索日期），网关出口在发请求**之前**
按计划检查——窗口满了就不发，一次上游调用都不烧。每家规则不同就分家写，
谁也不用迁就谁的格式。

两层键（scope）
--------------
· `exit`  —— 按**解析后的本地供应商记账键**（gateway/nvidia/g4f/amd/nous/magpie）
  检查，账本里 `prov` 就是这个值，不保证它是聚合器最终使用的真实上游。
  这是硬闸：拦下 = 不发请求。
· `label` —— 按**排序表里的上游标签**（custom/ovh/groq/kilo…）检查。这些
  标签在统一出口（egress=gateway）下都发给同一个 llmhub，网关侧看不出
  实际落在哪家上游，所以这层只在选型时起作用：policy._order 把打满的
  标签压到最后（和 over_quota 同一个哲学：压位不剔除，真没别的可用时
  还得用它）。

限什么（字段语义，全部可空 = 不限）
--------------------------------
  rpm   每 60s 滑窗请求数        rpd  每日请求数（daily_reset 定重置点）
  tpm   每 60s 滑窗 token 数     tpd  每日 token 数
  daily_reset: "utc"（默认，多数厂商按 UTC 0 点重置）| "local" | "rolling24"
  retry_after: 429 时上游给 Retry-After 头 → policy.fail 用它当精确冷却
  models: per-model 覆盖——写了就**只**按该模型的行算（厂商按模型发限额
  表时用），不与供应商级叠加（避免同一额度算两遍）。

计数来源是 usage 账本（calls.jsonl）：**本地 HTTP 尝试**。hermes 直连、
聚合器内部重试、最终真实 upstream 的用量未知；不能把本地 observed_fraction
当成每家上游的利用率。账本里 `local=1` 的行是**我们自己拦下的、没发请求**：
不占上游额度、不进学习/可靠性统计，只在 problems/status 里可见。

谁消费
------
  · gateway._Client.post —— `gate()`：硬闸（见上）。
  · policy._order —— `order_penalty()`：把打满的条目压到最后。
  · policy.fail —— 读 reason 里的 `cool=N`：上游 Retry-After / 本地计划
    给的精确等待，替代"跳一档"的猜测。
  · scripts/model-rateplan.py / nightly-report —— `status()`：每家
    "计划 vs 实际用量"一页看完。
"""

from __future__ import annotations

import json
from itertools import chain
from pathlib import Path
from datetime import datetime, timedelta, timezone
import math
import os
import sys
import threading
import time
import traceback

from ... import config, limits
from ...core import filecache
import agent_stack.gateways.model.usage as usage

__all__ = ["load", "plan_for", "check", "blocked", "gate", "release",
           "windows", "headroom", "order_penalty", "provider_strain",
           "api_pressure", "status", "RATEPLAN_FILE"]

RESERVATIONS = "request-reservations.jsonl"
MAX_REQUEST_TIMEOUT_S = 3600
RESERVATION_GRACE_S = 30
_RESERVATION_LOCK = threading.RLock()
#: 最近 20 次 gate 内部异常 traceback（排障可见性；热路径不刷 stderr）。
LAST_ERRORS: list[str] = []
COVERAGE = {
    "scope": "local_http_attempts_only",
    "true_upstream_usage": None,
    "aggregator_internal_retries": None,
    "hermes_direct_usage": None,
    "labels_are_upstreams": False,
}

# 与 providers.json / model-supply.json 同一处 config/。不在 import
# 时冻结 config.CONFIG：__getattr__ 调用时求值，显式赋值优先。
#: 逐模型限额（由 scripts/model-supply-sync.py 从网关 freeapi.db 生成）。
#: 上游把 RPM/RPD/TPM/TPD 写在模型级而不是供应商级（Google/Groq/NVIDIA
#: 都是按模型限速），只靠 rateplan 的手写供应商条目会漏掉绝大多数模型。
def _config_path(name: str, filename: str):
    override = globals().get(name)
    return override if override is not None else config.CONFIG / filename


def __getattr__(name: str):
    if name == "RATEPLAN_FILE":
        return _config_path(name, "rateplan.json")
    if name == "MODEL_LIMITS_FILE":
        return _config_path(name, "model-limits.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# 压位强度：打满的条目统一 +100 个位次——比 supply/latency/reliability 的
# 任何软力都大（它们是 ±个位数），但仍是"排序"而不是"剔除"：真没别的
# 可用时它照样会被选中（和 over_quota 挪末尾同一哲学）。
OVER_PENALTY = 100.0

# ── 上游过载软退避（strain）────────────────────────────────
# 没有声明限额的社区上游（llmhub 的大多数上游）没有 rateplan 可依——
# 唯一能提前感知"上游正在饱和"的信号，是看自己刚挨的打：近 5 分钟内
# 429 是限流信号（权重高），5xx/超时/垃圾是繁忙信号（权重低）。
# 只做排序压位不做硬闸：llmhub 是唯一真池，硬闸等于全停。
STRAIN_WINDOW_S = 300.0
STRAIN_429_W = 0.34          # 3 个 429 / 5min ≈ 饱和
STRAIN_BUSY_W = 0.12         # ~8 个繁忙 / 5min ≈ 饱和
STRAIN_MAX_PEN = 4.0         # 饱和时最多压 4 个位次

# ── 稀缺日额度配速（pacing）────────────────────────────────
# rpd 型额度最怕"上午烧完下午干瞪眼"。按当日时间进度配速：用量超过
# 进度的 1.5 倍就轻推（≤2 位）。cap 太小（<20）不配速——那种额度每一发
# 都紧张，配速没有意义。只对 utc/local 重置生效（rolling24 本身就是滑窗）。
PACE_PEN_MAX = 2.0
PACE_MIN_CAP = 20
PACE_MIN_USED = 3

# fail() 从 reason 里解析 cool=N 之后的夹取范围：太短等于没拦（下一个候选
# 立刻又选回它），太长会把一个"窗口几秒"的限速冻成一小时。
COOL_MIN_S = 2
COOL_MAX_S = 3600

# 出口闸最多等的默认值。真正的默认在面板（models.rateplan_max_wait_s），
# 这里只是面板读不到时的地板——跟其它旋钮的"常量兜底"同一写法。
DEFAULT_MAX_WAIT_S = 5.0

#: 哪些前缀算"每日"字段的窗口起点。默认 utc：绝大多数厂商按 UTC 0 点重置。
_DAILY_RESETS = ("utc", "local", "rolling24")

# usage.rows() 的解析有 (mtime,size) 缓存，但"按 prov 过滤 + 求和"这一步
# 没有缓存：order_penalty 一轮要对几百条候选查额度，每个都重扫账本太浪费。
# 按 (行集合签名, key) 缓存快照——账本变了签名变，自动失效。
_SNAP_CACHE: dict[tuple, dict] = {}
# 缓存对应的账本签名。换了账本就整体失效——只清一次，而不是每来一个新
# (key,now) 就 clear()（那等于让缓存永远命中不了，实测选型一轮重扫账本 339 次）。
_SNAP_SIG: tuple | None = None


def scope_of(provider: str) -> str:
    """限额的计量口径：'model' | 'shared'。

    'model' = **每模型独立**（NIM/AMD 式）：429 只代表这一个模型的额度
    被打满，换同平台别的模型就是新的一份独立额度——同平台轮转有效。
    'shared' = **全厂商共用池**（Mistral 组织级 1 RPS 式）：429 意味着
    池被打满，换同平台任何模型都还在同一口池子里——必须换平台。
    没声明的标签默认 'model'（乐观口径：社区中继通常按模型限，
    且默认值保持既有行为）。
    """
    try:
        plan = json.loads(_plan_path().read_text(encoding="utf-8"))
        e = (plan.get("providers") or {}).get(str(provider or "")) or {}
        return str(e.get("scope") or "model")
    except Exception:  # noqa: BLE001  # noqa: swallow（计划读不到=乐观默认）
        return "model"


def _reset_wait_seconds(daily_reset: str, now: datetime) -> int:
    """按重置口径算到下一个重置点的秒数。

    local 用朴素本地时间（且 nxt 与差值各取一次当前时间，与原内联实现逐字
    一致）；utc 用调用方传入的 timezone-aware ``now``；rolling24 保守给 24h。
    """
    if daily_reset == "rolling24":
        return 86400
    if daily_reset == "local":
        nxt = (datetime.now() + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return max(0, int((nxt - datetime.now()).total_seconds()))
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0,
                                            microsecond=0)
    return max(0, int((nxt - now).total_seconds()))


def _rpd_provider_entry(plan: dict, model: str,
                        provider: str) -> tuple[dict | None, str]:
    """在 providers 中按 模型级覆盖 → provider 键 的顺序找 RPD 条目。

    返回 ``(条目, daily_reset)``；找不到时条目为 None（reset 给默认 utc，
    调用方在条目为空时不会使用它）。模型覆盖命中但本身无 rpd 时仍原样返回，
    由调用方判定。
    """
    provs = plan.get("providers") or {}
    mname = str(model or "")
    for key, e in provs.items():
        if not isinstance(e, dict):
            continue
        m_ov = (e.get("models") or {})
        if mname and mname in m_ov and isinstance(m_ov[mname], dict):
            return m_ov[mname], str(e.get("daily_reset") or "utc")
        if key == str(provider or "") and e.get("rpd") is not None:
            return e, str(e.get("daily_reset") or "utc")
    return None, "utc"


def rpd_cooldown_seconds(model: str, provider: str = "") -> int:
    """这个模型/供应商当日额度见底后，该冷却到重置点还有几秒。

    只认 rateplan 里**声明了 rpd** 的家（OpenRouter 50/天、Groq 1000/天…）。
    查找顺序：模型名级覆盖（任一供应商条目的 models 表）→ provider 键。
    返回 0 = 没有声明/快重置了（<300s，正常分钟级冷却更划算）/口径未知。
    重置口径：utc（默认，到下一个 UTC 零点）/ local（本地零点）/
    rolling24（未知相位，给 24h——保守）。
    """
    try:
        plan = json.loads(_plan_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（计划读不到=无 RPD 冷却）
        return 0
    ml = model_limit(model, provider)
    if ml.get("rpd") is not None:
        _reset = str(ml.get("daily_reset") or "utc")
        try:
            _cap = int(ml.get("rpd") or 0)
        except (TypeError, ValueError):
            _cap = 0
        if _cap <= 0:
            return 0
        # 与下方同一套重置口径
        now = datetime.now(timezone.utc)
        return _reset_wait_seconds(_reset, now)
    ent, _reset = _rpd_provider_entry(plan, model, provider)
    if ent is None or ent.get("rpd") is None:
        return 0
    now = datetime.now(timezone.utc)
    return _reset_wait_seconds(_reset, now)


def _plan_path() -> object:
    env = os.environ.get("AGENT_STACK_RATEPLAN_FILE")
    return Path(env) if env else _config_path("RATEPLAN_FILE", "rateplan.json")


def load() -> dict:
    """计划表。**按文件签名缓存**（与 providers.load 同一机制）。

    返回共享只读对象；文件缺失/写坏 = 空表（没有计划 = 不拦，闸不挡路）。
    """
    d = filecache.json_view(_plan_path(), None)
    return d if isinstance(d, dict) else {}


def _providers() -> dict:
    p = load().get("providers")
    return p if isinstance(p, dict) else {}


def _model_limits() -> dict:
    d = filecache.json_view(_config_path("MODEL_LIMITS_FILE", "model-limits.json"), None)
    if not isinstance(d, dict):
        return {}
    m = d.get("models")
    return m if isinstance(m, dict) else {}


def model_limit(model: str, provider_label: str = "", *,
                _data: dict | None = None) -> dict:
    """(模型, 标签) 的逐模型限额；没有返回 {}。"""
    m = str(model or "")
    if not m:
        return {}
    ml = _model_limits() if _data is None else _data
    for key in (f"{provider_label}::{m}" if provider_label else "",
                f"gateway::{m}", m):
        if key and isinstance(ml.get(key), dict):
            return dict(ml[key])
    return {}


def _merge_plan(model: str, key: str, provider_plan: dict,
                model_plan: dict) -> tuple[dict, str]:
    provider_scope = str(provider_plan.get("scope") or "").lower()
    if not provider_plan and not model_plan:
        return {}, ""
    merged = dict(provider_plan)
    merged.pop("models", None)
    overrides = provider_plan.get("models") if provider_plan else {}
    scoped_override = False
    if isinstance(overrides, dict):
        override = overrides.get(str(model or ""))
        if isinstance(override, dict) and override:
            merged.update(override)
            scoped_override = True
    if model_plan:
        merged.update({k: v for k, v in model_plan.items()
                       if k in ("rpm", "rpd", "tpm", "tpd", "daily_reset",
                                "scope", "source", "as_of", "retry_after")})
    declared_scope = (
        provider_scope if provider_scope in {"model", "shared"}
        else str(merged.get("scope") or "").lower())
    merged["_model_scope"] = (
        declared_scope == "model" if declared_scope in {"model", "shared"}
        else bool(scoped_override or model_plan))
    merged.setdefault("daily_reset", "utc")
    return merged, key


def _num(v) -> float | None:
    """字段值 → float；空/None/非法 = None（不限）。0 是合法值（真禁用）。"""
    if v is None or v == "":
        return None
    try:
        n = float(v)
        return n if math.isfinite(n) and n >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _plan_of(name: str) -> dict:
    p = _providers().get(str(name or ""))
    return p if isinstance(p, dict) else {}


def resolve_key(model: str, provider_label: str) -> str:
    """这个 (模型, 标签) 组合的额度应该记在谁头上。

    标签本身有计划 → 就用标签（label 层，custom/ovh 这类上游标签也能单独
    设规则）。没有 → 按真实供应商解析（providers.resolve，与账本 prov 同
    口径）→ 还是没有 → "gateway"（统一出口下的兜底键）。
    """
    label = str(provider_label or "")
    if label and label in _providers():
        return label
    try:
        import agent_stack.gateways.model.providers as _prov
        return _prov.resolve(str(model or ""), label).name
    except Exception:  # noqa: BLE001  # noqa: swallow（解析不出就按出口兜底键记账）
        return "gateway"


def plan_for(model: str, provider_label: str) -> tuple[dict, str]:
    """(合并后的计划, 记账键)。没计划 → ({}, "")。

    合并顺序：per-model 覆盖 > 供应商级计划。**不跨层叠加**——model 写了
    限额就只按该模型的行算（避免同一额度被供应商级再算一遍，压得过头）。
    """
    key = resolve_key(model, provider_label)
    provider_plan = _plan_of(key)
    model_plan = model_limit(model, provider_label)
    return _merge_plan(model, key, provider_plan, model_plan)


# ── 计数（usage 账本 → 每个记账键一份快照）──────────────────
def _day_cut(daily_reset: str, now: float) -> tuple[float, float]:
    """(当日窗口起点, 到重置还有多少秒)。daily_reset 见模块 docstring。"""
    if daily_reset == "rolling24":
        return now - 86400.0, 86400.0    # 滑窗：最老一次滑出窗口即"重置"
    if daily_reset == "local":
        day0 = time.mktime(time.strptime(
            time.strftime("%Y-%m-%d", time.localtime(now)), "%Y-%m-%d"))
        return day0, day0 + 86400.0 - now
    # utc（默认）：epoch 本身按 UTC 走，取整到当天 0 点即可
    day0 = float(int(now) // 86400 * 86400)
    return day0, day0 + 86400.0 - now


def _empty_snapshot() -> dict:
    return {k: None for k in ("r60", "r_day", "t60", "t_day",
                              "oldest_60_ts", "oldest_day_ts")}


def _count_usage(rows: list[dict], key: str, model_scope: bool, model: str,
                 now: float, day0: float, daily_reset: str) -> dict:
    r60 = r_day = t60 = t_day = 0
    known60 = known_day = True
    oldest60 = oldest_day = None
    for r in rows:
        if not _matches(r, key, model_scope, model):
            continue
        ts = float(r.get("ts") or 0)
        if ts > now:
            continue
        known = usage.tokens_known(r)
        tok = int(r.get("in_tok") or 0) + int(r.get("out_tok") or 0) if known else 0
        if ts > now - 60.0:
            r60 += 1
            t60 += tok
            known60 = known60 and known
            oldest60 = ts if oldest60 is None else min(oldest60, ts)
        if ts >= day0 and (daily_reset != "rolling24" or ts > day0):
            r_day += 1
            t_day += tok
            known_day = known_day and known
            oldest_day = ts if oldest_day is None else min(oldest_day, ts)
    return {"r60": r60, "r_day": r_day,
            "t60": t60 if known60 else None, "t_day": t_day if known_day else None,
            "oldest_60_ts": oldest60, "oldest_day_ts": oldest_day}


def snapshot(key: str, model_scope: bool = False, model: str = "",
             daily_reset: str = "utc", *, now: float | None = None,
             rows: list[dict] | None = None) -> dict:
    """本地记账键的当前用量，探活计入，local 行排除。

    空账本或窗口内缺 token coverage 返回 None，不代表真实上游利用率。
    """
    rows = usage.rows(None) if rows is None else rows
    if not rows:
        return _empty_snapshot()
    key = str(key or "gateway")
    model = str(model or "")
    now = time.time() if now is None else now
    day0, _ = _day_cut(daily_reset, now)
    return _count_usage(rows, key, model_scope, model, now, day0, daily_reset)


def _matches(row: dict, key: str, model_scope: bool, model: str) -> bool:
    return (not row.get("local") and str(row.get("prov") or "gateway") == key
            and (not model_scope or str(row.get("model") or "") == model))


def _snap(key: str, model_scope: bool, model: str,
          daily_reset: str = "utc", now: float | None = None) -> dict:
    global _SNAP_SIG
    rows = usage.rows(None)
    now = time.time() if now is None else now
    sig = (len(rows), float(rows[-1].get("ts") or 0) if rows else 0.0)
    # **按秒取整**参与键：一轮选型里几百条候选共用同一个 now，快照只算一次；
    # 跨秒会自然失效，60s 滑窗的边界误差最多 1 秒（与原来每次重算相比可忽略）。
    ck = (sig, str(key), bool(model_scope), str(model), str(daily_reset),
          int(now))
    hit = _SNAP_CACHE.get(ck)
    if hit is not None:
        return hit
    if _SNAP_SIG != sig:
        _SNAP_CACHE.clear()
        _SNAP_SIG = sig
    s = snapshot(key, model_scope, model, daily_reset, now=now, rows=rows)
    _SNAP_CACHE[ck] = s
    return s


def _has_caps(plan: dict) -> bool:
    """计划里有没有**真正的限额**。全 null（如 gateway 聚合器本体）不算。

    `check` 原来只判 `plan` 非空就去扫一遍账本，而 gateway 的计划四项全 null：
    `_violations` 注定返回空，快照却白算了。选型一轮几百条候选、绝大多数
    落在 gateway 上，这就是 model-policy 在树莓派上 2.7s/轮的直接原因。
    """
    return any(_num(plan.get(k)) is not None
               for k in ("rpm", "tpm", "rpd", "tpd"))


def _check_plan(model: str, key: str, plan: dict,
                now: float | None = None) -> list[dict]:
    if not plan or not key or not _has_caps(plan):
        return []
    now = now if now is not None else time.time()
    model_scope = bool(plan.get("_model_scope"))
    daily_reset = _reset(plan)
    s = _snap(key, model_scope, model if model_scope else "", daily_reset, now)
    return _violations(plan, s, now)


def check(model: str, provider_label: str, now: float | None = None) -> list[dict]:
    """这个 (模型, 标签) 现在违反了哪些限额。空列表 = 可以发。

    每条违规带 wait_s（等多久能发）和 limit（哪条限额），调用方据此决定
    等一下还是换人。计划为空 = 不拦，永远空列表。
    """
    plan, key = plan_for(model, provider_label)
    return _check_plan(model, key, plan, now)


def _reset(plan: dict) -> str:
    reset = str(plan.get("daily_reset") or "utc")
    return reset if reset in _DAILY_RESETS else "utc"


def _violations(plan: dict, s: dict, now: float) -> list[dict]:
    daily_reset = _reset(plan)
    out: list[dict] = []
    def _viol(limit: str, cap_v: float, used, wait: float) -> None:
        if cap_v is None or used is None:
            return                    # 不限 / 用量未知 → 不猜
        if used >= cap_v:
            out.append({"limit": limit, "cap": int(cap_v), "used": int(used),
                        "wait_s": max(1.0, round(wait, 1))})

    rpm, tpm = _num(plan.get("rpm")), _num(plan.get("tpm"))
    rpd, tpd = _num(plan.get("rpd")), _num(plan.get("tpd"))
    if rpm is not None or tpm is not None:
        # 60s 滑窗：等最老一次滑出窗口；没记到时间戳就整窗 60s（保守）
        oldest = s.get("oldest_60_ts")
        w60 = (oldest + 60.0 - now) if oldest else 60.0
        _viol("rpm", rpm, s.get("r60"), w60)
        _viol("tpm", tpm, s.get("t60"), w60)
    if rpd is not None or tpd is not None:
        # 重置点按计划自己的 daily_reset 算（快照的当日窗口也是这个口径）
        _, w_day = _day_cut(daily_reset, now)
        if daily_reset == "rolling24" and s.get("oldest_day_ts") is not None:
            w_day = s["oldest_day_ts"] + 86400.0 - now
        _viol("rpd", rpd, s.get("r_day"), w_day)
        _viol("tpd", tpd, s.get("t_day"), w_day)
    return out


def blocked(model: str, provider_label: str) -> bool:
    """选型层的布尔判定（不等待、不睡眠）。给 policy 用。"""
    return bool(check(model, provider_label))


def _retained(stored: list[dict], ledger: list[dict], now: float) -> list[dict]:
    recorded = {r.get("attempt_id") for r in ledger if not r.get("local")}
    out = []
    for row in stored:
        row = dict(row)
        if row.get("attempt_id") in recorded:
            continue
        if row.get("active") and float(row["expires_at"]) <= now:
            row["active"] = False
            row["expires_at"] = float(row["ts"]) + 86400.0
        if float(row["expires_at"]) > now:
            out.append(row)
    return out


def windows(model: str, provider_label: str) -> dict:
    plan, key = plan_for(model, provider_label)
    now = time.time()
    ledger = usage.rows(None)
    stored = usage.STORE.read_lines(RESERVATIONS)
    reserved = _retained(stored, ledger, now)
    s = snapshot(key, bool(plan.get("_model_scope")), model, _reset(plan),
                 now=now, rows=ledger + reserved)
    _, day_wait = _day_cut(_reset(plan), now)
    if _reset(plan) == "rolling24" and s.get("oldest_day_ts") is not None:
        day_wait = s["oldest_day_ts"] + 86400.0 - now
    minute_wait = (s["oldest_60_ts"] + 60.0 - now
                   if s.get("oldest_60_ts") is not None else 60.0)
    out = {}
    for limit, field, wait in (("rpm", "r60", minute_wait),
                               ("rpd", "r_day", day_wait),
                               ("tpm", "t60", minute_wait),
                               ("tpd", "t_day", day_wait)):
        cap, used = _num(plan.get(limit)), s.get(field) if key else None
        known = cap is not None and used is not None
        out[limit] = {"cap": cap, "used": used,
                      "remaining": max(0, cap - used) if known else None,
                      "reset_in_s": max(0.0, wait) if cap is not None else None,
                      "observed_fraction": used / cap if known and cap > 0 else None}
    return out


def headroom(model: str, provider_label: str) -> dict:
    """日额度 calls/tokens 保持独立单位，windows 提供分钟和日窗口的只读视图。

    None 表示未知；仅本地 HTTP 尝试口径，不代表真实上游的免费余量。
    """
    plan, _key = plan_for(model, provider_label)
    if not plan or not _has_caps(plan):
        # 没有声明限额 = 预测不了 ⇒ 消费方（policy._insufficient）按"充足"
        # 处理。这里直接返回全 None，省掉整本账 + 预留文件的扫描：实测
        # _sustain_penalty 在 339 条候选上因此从 1.3s 降到毫秒级。
        w = {k: {"cap": None, "used": None, "remaining": None,
                 "reset_in_s": None, "observed_fraction": None}
             for k in ("rpm", "rpd", "tpm", "tpd")}
        return {"calls": None, "tokens": None, "limit": None,
                "calls_limit": None, "tokens_limit": None,
                "windows": w, "coverage": dict(COVERAGE)}
    w = windows(model, provider_label)
    calls, tokens = w["rpd"]["remaining"], w["tpd"]["remaining"]
    calls = int(calls) if calls is not None else None
    tokens = int(tokens) if tokens is not None else None
    return {"calls": calls, "tokens": tokens,
            "limit": "rpd" if calls is not None else "tpd" if tokens is not None else None,
            "calls_limit": "rpd" if calls is not None else None,
            "tokens_limit": "tpd" if tokens is not None else None,
            "windows": w, "coverage": dict(COVERAGE)}


# ── 出口硬闸（gateway._Client.post 调用）─────────────────────
def _enabled() -> bool:
    try:
        return bool(limits.get("models.rateplan"))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时按默认开——429 是现实，与 respect_provider_quota 同理）
        return True


def _max_wait_s() -> float:
    try:
        v = float(limits.get("models.rateplan_max_wait_s") or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（rateplan最大等待面板读不到退回缺省秒数，限速计划仍可算）
        v = DEFAULT_MAX_WAIT_S
    return max(0.0, v)


def _text(value) -> str:
    """None/假值归一为空串后转字符串，等价于 ``str(value or "")``。"""
    return str(value or "")


def _failure_kind(err: str):
    """429 归 0（限流），5xx/超时/坏体归 1（上游故障），其余 None。"""
    if err == "HTTP 429":
        return 0
    if err in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504",
               "TimeoutError", "BAD_BODY", "EMPTY"):
        return 1
    return None


def _row_tokens(row: dict, known: bool) -> int:
    """token 覆盖已知时求和 in/out，否则计 0。"""
    if not known:
        return 0
    return int(row.get("in_tok") or 0) + int(row.get("out_tok") or 0)


def _accumulate_window(s: dict, ts: float, now: float, day0: dict,
                       reset: str, tok: int, known: bool) -> None:
    """把一条用量计入 60s 与当日窗口；rolling24 要求严格晚于日界。"""
    if ts > now - 60.0:
        s["r60"] += 1
        s["t60"] += tok
        s["known60"] = s["known60"] and known
    if ts >= day0[reset] and (reset != "rolling24" or ts > day0[reset]):
        s["r_day"] += 1
        s["t_day"] += tok
        s["known_day"] = s["known_day"] and known


def _pressure_observation(scopes: set[tuple[str, bool, str, str]],
                          ledger: list[dict], reserved: list[dict],
                          now: float) -> tuple[dict[str, list[int]],
                                                dict[tuple[str, str], list[int]], dict]:
    failures: dict[str, list[int]] = {}
    model_failures: dict[tuple[str, str], list[int]] = {}
    stats = {scope: {"r60": 0, "r_day": 0, "t60": 0, "t_day": 0,
                     "known60": True, "known_day": True} for scope in scopes}
    provider_scopes: dict[str, list[tuple[str, bool, str, str]]] = {}
    model_scopes: dict[tuple[str, str], list[tuple[str, bool, str, str]]] = {}
    for scope in scopes:
        key, model_scope, model, _ = scope
        if model_scope:
            model_scopes.setdefault((key, model), []).append(scope)
        else:
            provider_scopes.setdefault(key, []).append(scope)
    day0 = {reset: _day_cut(reset, now)[0] for reset in {s[3] for s in scopes}}
    cutoff = now - STRAIN_WINDOW_S

    def observe(row: dict, *, failures_too: bool) -> None:
        if row.get("local"):
            return
        ts = float(row.get("ts") or 0)
        key = _text(row.get("prov")) or "gateway"
        model = _text(row.get("model"))
        if failures_too and not row.get("ok") and ts >= cutoff:
            counts = failures.setdefault(key, [0, 0])
            scoped = model_failures.setdefault((key, model), [0, 0])
            kind = _failure_kind(_text(row.get("err")))
            if kind is not None:
                counts[kind] += 1
                scoped[kind] += 1
        if ts > now:
            return
        known = usage.tokens_known(row)
        tok = _row_tokens(row, known)
        for scope in chain(provider_scopes.get(key, ()),
                           model_scopes.get((key, model), ())):
            _accumulate_window(stats[scope], ts, now, day0,
                               scope[3], tok, known)

    for row in ledger:
        observe(row, failures_too=True)
    for row in reserved:
        observe(row, failures_too=False)
    return failures, model_failures, stats


def _pressure_route(route: dict):
    """单条路由归一成 pressure spec。

    返回 ``(spec, scope, has_key)``：非 dict 路由返回 None；``scope`` 仅在
    该路由声明了真实限额时非空（用于聚合观测窗口）。无记账键时 reset 固定
    "utc"、model_scope 固定 False，与原内联分支一致。
    """
    if not isinstance(route, dict):
        return None
    model = str(route.get("model") or "")
    label = str(route.get("provider") or route.get("prov") or "")
    available_now = route.get("available_now") is not False
    plan, key = plan_for(model, label)
    if not key:
        return ({}, "", False, "", "utc", available_now), None, False
    model_scope = bool(plan.get("_model_scope"))
    reset = _reset(plan)
    scoped_model = model if model_scope else ""
    spec = (plan, key, model_scope, scoped_model, reset, available_now)
    scope = ((key, model_scope, scoped_model, reset)
             if _has_caps(plan) else None)
    return spec, scope, True


def _pressure_spec(spec: tuple, failures: dict, model_failures: dict,
                    stats: dict) -> tuple[bool, float, list[str]]:
    """判定一条路由当前是否饱和。

    返回 ``(blocked, strain, reasons)``；reasons 按原追加顺序（unavailable /
    命中的限额 / strain），由调用方统一 extend，保证每条路由的原因连续且顺序
    不变。
    """
    plan, key, model_scope, model, reset, available_now = spec
    observed = (model_failures.get((key, model), [0, 0]) if model_scope
                else failures.get(key, [0, 0]))
    n429, nbusy = observed
    strain = min(1.0, n429 * STRAIN_429_W + nbusy * STRAIN_BUSY_W)
    reasons: list[str] = []
    exhausted = not available_now
    if exhausted:
        reasons.append(f"{key or 'unknown'}:unavailable")
    elif _has_caps(plan):
        s = stats[(key, model_scope, model, reset)]
        for cap_name, field, known_field in (("rpm", "r60", "known60"),
                                             ("rpd", "r_day", "known_day"),
                                             ("tpm", "t60", "known60"),
                                             ("tpd", "t_day", "known_day")):
            cap = _num(plan.get(cap_name))
            used = s[field]
            if cap_name in ("tpm", "tpd") and not s[known_field]:
                used = None
            if cap is not None and used is not None and used >= cap:
                exhausted = True
                reasons.append(f"{key}:{cap_name}={used}/{cap}")
                break
    blocked = exhausted or strain >= 1.0
    if strain >= 1.0:
        reasons.append(f"{key}:strain={strain:.2f}")
    return blocked, strain, reasons


def api_pressure(routes: list[dict]) -> dict:
    """Summarize observed API saturation across eligible routes in one ledger read."""
    if not routes:
        return {"state": "unknown", "score": 0.0, "blocked": 0, "total": 0,
                "reason": "没有可用路由"}
    now = time.time()
    specs: list[tuple[dict, str, bool, str, str, bool]] = []
    scopes: set[tuple[str, bool, str, str]] = set()
    known = 0
    for route in routes:
        built = _pressure_route(route)
        if built is None:
            continue
        spec, scope, has_key = built
        specs.append(spec)
        if has_key:
            known += 1
        if scope is not None:
            scopes.add(scope)
    total = len(specs)
    if total == 0:
        return {"state": "unknown", "score": 0.0, "blocked": 0, "total": 0,
                "reason": "路由没有可观测的限额/账本键"}
    ledger = usage.rows(None)
    reserved = _retained(usage.STORE.read_lines(RESERVATIONS), ledger, now)
    failures, model_failures, stats = _pressure_observation(
        scopes, ledger, reserved, now)
    blocked = 0
    max_strain = 0.0
    reasons: list[str] = []
    for spec in specs:
        is_blocked, strain, new_reasons = _pressure_spec(
            spec, failures, model_failures, stats)
        max_strain = max(max_strain, strain)
        if is_blocked:
            blocked += 1
        reasons.extend(new_reasons)
    if known == 0 and blocked == 0:
        return {"state": "unknown", "score": max_strain, "blocked": 0,
                "total": total, "reason": "路由没有可观测的限额/账本键"}
    state = "saturated" if blocked == total else "clear"
    reason = ("；".join(reasons[:6]) if state == "saturated"
              else f"{total - blocked}/{total} 条路由仍可放行")
    return {"state": state, "score": max_strain, "blocked": blocked,
            "total": total, "reason": reason}


def provider_strain(key: str, window_s: float = STRAIN_WINDOW_S) -> tuple[float, int, int]:
    """(strain, n429, nbusy)：这家上游最近的过载程度，0=平静，1=饱和。

    从账本数失败（不含 local 行——那是我们自己拦的，没打上游）：
    429 权重高（明确在限流），5xx/超时/BAD_BODY/EMPTY 权重低（繁忙但不
    一定限流）。给 order_penalty 消费：上游正在挨打时把它家的候选整体
    压后，让位给平静的上游——"不要短时间连续调用相同供应商"的实时版。
    """
    key = str(key or "gateway")
    n429 = nbusy = 0
    for r in usage.rows(window_s):
        if r.get("ok") or r.get("local"):
            continue
        if str(r.get("prov") or "gateway") != key:
            continue
        err = str(r.get("err") or "")
        if err == "HTTP 429":
            n429 += 1
        elif err in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504",
                     "TimeoutError", "BAD_BODY", "EMPTY"):
            nbusy += 1
    strain = min(1.0, n429 * STRAIN_429_W + nbusy * STRAIN_BUSY_W)
    return strain, n429, nbusy


def _pace_penalty(model: str, label: str, now: float,
                  plan_context: tuple[dict, str] | None = None) -> float:
    """稀缺日额度的配速压位（0..PACE_PEN_MAX）。

    rpd 型额度按"当日时间进度"消耗才最大化总利用：进度 10% 时用掉 50%
    意味着傍晚就没得用。超进度 1.5 倍起轻推，越超推得越多（封顶 2 位）。
    rolling24 不配速（滑窗没有"当日进度"可言）。
    """
    plan, key = (plan_context if plan_context is not None
                 else plan_for(model, label))
    if not plan or not key:
        return 0.0
    rpd = _num(plan.get("rpd"))
    reset = str(plan.get("daily_reset") or "utc")
    if rpd is None or rpd < PACE_MIN_CAP or reset == "rolling24":
        return 0.0
    model_scope = bool(plan.get("_model_scope"))
    s = _snap(key, model_scope, model if model_scope else "", reset, now=now)
    used = s.get("r_day")
    if used is None or used < PACE_MIN_USED:
        return 0.0
    day0, _ = _day_cut(reset, now)
    frac = min(1.0, max(0.0, (now - day0) / 86400.0))
    expected = max(1.0, rpd * frac)
    if used <= expected * 1.5:
        return 0.0
    return min(PACE_PEN_MAX, (used / expected - 1.5) * PACE_PEN_MAX)


def _spacing_wait(model: str, mw: float) -> None:
    """观测节奏（supply 学的 spacing_s）→ **真实间距**。

    学到的节奏原来只影响排序——候选多时会被别的软力盖过。这里在出口
    把它落实：刚调完一个"隔 X 秒才安全"的模型，等一小会儿再发（≤ 面板
    max_wait，越界的由排序压位与冷却兜底）。这是 429 的最后防线。
    """
    if mw <= 0:
        return
    try:
        import agent_stack.gateways.model.supply as supply
        sp = supply.spacing_s(model)
        if sp <= 0:
            return
        since = supply.last_use_s(model)
        if since < sp:
            wait = sp - since
            if 0.5 < wait <= mw:
                time.sleep(wait + 0.05)
    except Exception:  # noqa: BLE001  # noqa: swallow（间距是优化不是闸，任何意外直接放行）
        return


def _reserve_read_ledger() -> list[dict]:
    """轮转账本 + 当前账本的拼接（只读）。"""
    return (usage.STORE.read_lines(usage.ROTATED)
            + usage.STORE.read_lines(usage.LEDGER))


def _reserve_is_duplicate(stored: list[dict], ledger: list[dict],
                          attempt_id: str) -> bool:
    return any(r.get("attempt_id") == attempt_id for r in stored + ledger)


def _reserve_pending(retained: list[dict], key: str, scope: bool,
                     model: str) -> list[dict]:
    """仍活跃且属于本 (key, model scope) 的预留租约（用于 token 类额度）。"""
    return [r for r in retained if r.get("active")
            and _matches(r, key, scope, model)]


def _reserve_usage_violations(plan: dict, key: str, scope: bool, model: str,
                              s: dict, now: float,
                              retained: list[dict]) -> list[dict]:
    """在窗口违规之外，补计本次请求将占用的 rpm/rpd 与活跃租约的 tpm/tpd。

    rpm/rpd 已在窗口违规里出现同一 limit 时不重复追加（wait 仍按原逻辑取
    当日重置秒数，rpm 最终用 60.0）；tpm/tpd 仅在声明了 cap 且 cap==0 或
    存在活跃租约时追加。
    """
    violations = _violations(plan, s, now)
    for limit, field in (("rpm", "r60"), ("rpd", "r_day")):
        cap = _num(plan.get(limit))
        if cap is not None and (s.get(field) or 0) + 1 > cap:
            if not any(v["limit"] == limit for v in violations):
                _, wait = _day_cut(_reset(plan), now)
                violations.append({"limit": limit, "cap": cap,
                                   "used": s.get(field) or 0,
                                   "wait_s": 60.0 if limit == "rpm" else wait})
    pending = _reserve_pending(retained, key, scope, model)
    for limit in ("tpm", "tpd"):
        cap = _num(plan.get(limit))
        if cap is not None and (cap == 0 or pending):
            violations.append({"limit": limit, "cap": cap, "used": None,
                               "wait_s": min(float(r["expires_at"]) - now
                                             for r in pending) if pending else 60.0})
    return violations


def _new_reservation_row(model: str, provider: str, key: str,
                         attempt_id: str, now: float, timeout: float) -> dict:
    return {"attempt_id": attempt_id, "model": model,
            "prov": key or provider or "gateway", "ts": now,
            "active": True, "token_usage_known": False,
            "expires_at": now + max(1.0, min(float(timeout),
                                           MAX_REQUEST_TIMEOUT_S))
            + RESERVATION_GRACE_S}


def _reserve(model: str, provider: str, attempt_id: str, timeout: float,
             enforce: bool) -> list[dict]:
    # 跨进程互斥由 `usage.STORE.update_lines` → `ports.filelock` 承担
    # （POSIX flock / Windows msvcrt），这里不再 `import fcntl` 探测。
    # 原探测只 import 不使用，却在 Windows 抛 ModuleNotFoundError，
    # 被 gate() 兜住后返回 "RATEPLAN reservation unavailable" —— 等于
    # 在非 POSIX 平台上把所有模型调用判死（控制面完全不可用）。
    plan, key = plan_for(model, provider)
    scope = bool(plan.get("_model_scope"))
    violations = []
    acquired = False

    def transact(stored):
        nonlocal violations, acquired
        now = time.time()
        ledger = _reserve_read_ledger()
        retained = _retained(stored, ledger, now)
        if _reserve_is_duplicate(stored, ledger, attempt_id):
            raise ValueError("duplicate attempt_id")
        s = snapshot(key, scope, model, _reset(plan), now=now, rows=ledger + retained)
        if enforce and plan and key:
            violations = _reserve_usage_violations(
                plan, key, scope, model, s, now, retained)
        if violations:
            return retained
        retained.append(_new_reservation_row(
            model, provider, key, attempt_id, now, timeout))
        acquired = True
        return retained

    with _RESERVATION_LOCK:
        saved = usage.STORE.update_lines(RESERVATIONS, transact)
    if not saved or (not acquired and not violations):
        raise OSError("reservation transaction failed")
    return violations


def release(attempt_id: str, *, in_tok: int | None = None,
            out_tok: int | None = None) -> None:
    def transact(stored):
        for row in stored:
            if row.get("attempt_id") == attempt_id:
                row.update({"active": False, "expires_at": float(row["ts"]) + 86400.0,
                            "in_tok": in_tok, "out_tok": out_tok,
                            "token_usage_known": in_tok is not None and out_tok is not None})
        ledger = (usage.STORE.read_lines(usage.ROTATED)
                  + usage.STORE.read_lines(usage.LEDGER))
        return _retained(stored, ledger, time.time())

    with _RESERVATION_LOCK:
        if not usage.STORE.update_lines(RESERVATIONS, transact):
            raise OSError("reservation release failed")


def _reserve_with_retry(model: str, provider: str, attempt_id: str,
                        timeout: float, enforce: bool) -> list[dict]:
    """带瞬态存储重试的 _reserve。

    高并发/Windows 下文件锁与原子替换偶发 PermissionError/OSError：这类
    存储瞬态不是上游限速，直接 fail-closed 成 "reservation unavailable"
    会把没超额的请求误拦（test-rateplan 并发实测偶发 8 拒 1）。
    - 只对 OSError 做有界退避重试（0.05/0.1/0.2/0.4/0.8/1.5s，总 ≤3.05s）；
      高负载 Windows CI 上临时文件创建/替换可能被系统扫描等短暂占用，原
      0.5s 预算偶发仍不够；真正限额违规返回的 violations 列表原样立即返回，
      绝不重试绕过限速；
    - 若上一次调用其实已把租约落盘、只是收尾 unlock/close 抛了 OSError，
      重试会撞 'duplicate attempt_id'：这是本次同一请求自己写的占位，
      视为已取得租约返回 []（attempt_id 由调用方按次新生成，不与他人撞）。
    """
    delays = (0.05, 0.1, 0.2, 0.4, 0.8, 1.5)
    for attempt in range(len(delays) + 1):
        try:
            return _reserve(model, provider, attempt_id, timeout, enforce)
        except OSError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])
        except ValueError as exc:
            if attempt > 0 and "duplicate attempt_id" in str(exc):
                return []
            raise
    return []


def _wait_for_window(v: list[dict], mw: float) -> bool:
    """等待时间落在 (0, mw] 时短睡（+0.05 余量），返回是否睡过。"""
    wait = max(float(x.get("wait_s") or 0) for x in v)
    if 0 < wait <= mw:
        time.sleep(min(wait + 0.05, mw))
        return True
    return False


def _rate_limit_why(model: str, provider: str, v: list[dict]) -> str:
    """按当前阻塞条目拼限速原因文案。"""
    wait = max(float(x.get("wait_s") or 0) for x in v)
    _, key = plan_for(model, provider)
    top = v[0]
    return (f"RATEPLAN cool={max(COOL_MIN_S, int(round(wait)))}s "
            f"{key} {top.get('limit')} {top.get('used')}/{top.get('cap')} 已满"
            f"（本地 HTTP 尝试限速计划，未发请求）")


def gate(model: str, provider: str, *, agent: str = "",
         kind: str = "chat", attempt_id: str = "", timeout: float = 180,
         probe: bool = False) -> str | None:
    """出口闸；真实 HTTP 请求传 attempt_id，在锁内建立有界租约。

    check 保持只读账本语义；完成记录后 release，失联租约过期转为未知用量。
    """
    enabled = _enabled()
    if not enabled and not attempt_id:
        return None
    mw = _max_wait_s() if enabled else 0.0
    why = None
    try:
        v = check(model, provider) if enabled else []
        if v and _wait_for_window(v, mw):
            v = check(model, provider)
        if not v:
            _spacing_wait(model, mw)
            if attempt_id:
                v = _reserve_with_retry(model, provider, attempt_id,
                                         timeout, enabled)
                if v and _wait_for_window(v, mw):
                    v = _reserve_with_retry(model, provider, attempt_id,
                                             timeout, enabled)
        if v:
            why = _rate_limit_why(model, provider, v)
    except Exception as exc:
        # 记最近 20 条完整 traceback 供排障（有界、内存常量），错误串带异常摘要。
        LAST_ERRORS.append(traceback.format_exc(limit=6))
        del LAST_ERRORS[:-20]
        msg = str(exc).replace("\n", " ")[:120]
        why = f"RATEPLAN reservation unavailable: {type(exc).__name__}: {msg}"
    if why:
        try:
            usage.record(model, provider=provider, agent=agent, kind=kind, ok=False,
                         ms=0, err=f"__ERROR__ {why}", local=True, probe=probe,
                         attempt_id=attempt_id)
        except Exception as exc:
            print(f"rateplan local ledger write failed: {type(exc).__name__}", file=sys.stderr)
    return why


# ── 选型压位（policy._order 消费）────────────────────────────
def _model_plan_keys() -> dict[str, str]:
    """模型名 → 有计划的 exit 键（一次构建，整轮复用）。

    `order_penalty` 一轮要对几百条候选判额度；逐条走 `providers.resolve()`
    太贵（每条都要排序供应商 + 重建模型表）。这里反过来：**有计划的供应商
    就那么几家**，把它们声明的模型名收进一张反查表——表外的模型解析到
    gateway（没计划），零成本跳过。语义与 `resolve_key` 等价（标签层命中 /
    按声明的模型归属 / gateway 兜底），只在"多家声明同名模型"时不看
    priority——对额度判定无所谓，保守方向多拦不漏拦。
    """
    rev: dict[str, str] = {}
    try:
        import agent_stack.gateways.model.providers as _prov
        for name in _providers():
            p = _prov.get(name)
            if p is None or p.router:
                continue                # magpie 这类选择器不声明模型
            for m in p.models(chat_only=False):
                rev.setdefault(m, name)
    except Exception:  # noqa: BLE001  # noqa: swallow（注册表读不出 → 反查表为空，全部按没计划处理）
        pass
    return rev


def _row_penalty(model: str, label: str, provider_plans: dict,
                 rev: dict, model_limits: dict, now: float,
                 cache: dict, strain_cache: dict) -> float:
    """单条候选的排序惩罚（同 (model,label) 只算一次并缓存）。"""
    ck = (model, label)
    pen = cache.get(ck)
    if pen is not None:
        return pen
    # 与 resolve_key 同一条解析顺序，但用反查表代替逐条 resolve
    if label and label in provider_plans:
        key = label
    else:
        key = rev.get(model, "gateway")
    pen = 0.0
    provider_plan = provider_plans.get(key)
    provider_plan = (provider_plan if isinstance(provider_plan, dict)
                     else {})
    model_plan = model_limit(model, label, _data=model_limits)
    plan_context = (
        _merge_plan(model, key, provider_plan, model_plan)
        if provider_plan else
        plan_for(model, label) if model_plan else None)
    if provider_plan or model_plan:
        plan, plan_key = plan_context
        v = _check_plan(model, plan_key, plan, now)
        if v:
            pen = OVER_PENALTY
        else:
            pen = _pace_penalty(model, label, now, plan_context)
    if pen < OVER_PENALTY:
        st = strain_cache.get(key)
        if st is None:
            st = provider_strain(key)[0]
            strain_cache[key] = st
        pen += st * STRAIN_MAX_PEN
    cache[ck] = pen
    return pen


def order_penalty(rows: list[dict]) -> list[dict]:
    """把"现在不该先打"的条目压到最后（稳定排序，不剔除）。

    三股力，从硬到软：
      · OVER_PENALTY（+100）——声明限额已打满（发也是白烧）；
      · strain × 4——上游正在挨打（近 5min 的 429/繁忙），整体压后让位给
        平静的上游：没有声明限额的社区上游（llmhub 各上游）靠这个提前
        感知饱和；
      · pacing（≤2）——稀缺日额度超前于当日进度，轻推向后（别上午烧完）。
    与 supply.order_penalty 同一形状：penalty 只是排序键。每个**记账键**
    只查一次快照（几百条候选通常就落在 3~5 家上）。
    """
    if not rows:
        return rows
    try:
        rev = _model_plan_keys()
        provider_plans = _providers()
        model_limits = _model_limits()
        now = time.time()
        cache: dict[tuple, float] = {}
        strain_cache: dict[str, float] = {}
        scored = []
        for i, row in enumerate(rows):
            model = _text(row.get("model"))
            label = _text(row.get("provider") or row.get("prov"))
            pen = _row_penalty(
                model, label, provider_plans, rev, model_limits, now,
                cache, strain_cache)
            scored.append((i + pen, i, row))
        if not any(p > 0 for p, _, _ in scored):
            return rows                  # 全部平静：原序返回，零扰动
        scored.sort(key=lambda t: (t[0], t[1]))
        return [r for _, _, r in scored]
    except Exception:  # noqa: BLE001  # noqa: swallow（计划层任何意外都不许影响选型主路径：少压一位，闸还在）
        return rows


# ── 状态与报告 ───────────────────────────────────────────────
def status() -> dict:
    """一页"计划 vs 实际"。CLI / nightly / 控制台共用。

    每家给出：计划值、当前用量、哪个限额正在挡（state）、剩余等待。
    读不到的一律 null（不是 0）——"读不到写 null"是全系统的口径。
    """
    now = time.time()
    provs = []
    for name, p in sorted(_providers().items()):
        if not isinstance(p, dict):
            continue
        entry: dict = {"key": name, "source": p.get("source") or None,
                       "as_of": p.get("as_of") or None,
                       "notes": p.get("notes") or None,
                       "plan": {k: p.get(k) for k in
                                ("rpm", "rpd", "tpm", "tpd", "daily_reset",
                                 "retry_after") if k in p}}
        key = name
        reset = _reset(p)
        s = _snap(key, False, "", reset, now)
        entry["usage"] = {k: s.get(k) for k in ("r60", "r_day", "t60", "t_day")}
        entry["windows"] = windows("", name)
        entry["coverage"] = dict(COVERAGE)
        v = check("", name, now)          # 模型级覆盖不在 status 里展开
        entry["state"] = (max(v, key=lambda x: float(x.get("wait_s") or 0))
                          if v else None)
        _st, n429, nbusy = provider_strain(name)
        entry["strain"] = {"n429_5m": n429, "nbusy_5m": nbusy}
        provs.append(entry)
    try:
        knob = {"enabled": bool(limits.get("models.rateplan")),
                "max_wait_s": limits.get("models.rateplan_max_wait_s")}
    except Exception:  # noqa: BLE001  # noqa: swallow（面板读不到就如实报 null）
        knob = {"enabled": None, "max_wait_s": None}
    return {"file": str(_plan_path()), "knob": knob, "providers": provs,
            "model_limits": {"file": str(_config_path("MODEL_LIMITS_FILE", "model-limits.json")),
                             "count": len(_model_limits())},
            "coverage": dict(COVERAGE)}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="model-rateplan", description="每家上游的显式限速计划")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["status", "check"])
    ap.add_argument("--model", default="", help="check：模型名")
    ap.add_argument("--provider", default="", help="check：排序表标签")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        print(json.dumps(check(a.model, a.provider), ensure_ascii=False,
                         indent=1))
        return 0
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
