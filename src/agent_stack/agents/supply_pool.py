"""多路并发 agent 供应池 —— 让所有相对稳定的供应同时在工作。

为什么不是"主备降级"
--------------------
用户口径（2026-12-27）：应尽可能同时有更多相对稳定的 agent 供应，都要同时用。
现状的 `agents.shell.resolve` / `registry.route` 只会选**一个** agent；
`policy.acquire` 又因 45s 亲和等待与 15~45s 的 429 硬冷却把刚限流的供应
暂时踢出池子。高频 agent 场景下 429 常常几秒就恢复，NIM 偶尔忙到不吐字，
推理模型思考时也可能长时间没有可见文字——用"踢出+主备"处理它们，等于
主动放弃了本可并发分担的产能。

本模块把 `config/agents.json` 里所有可用驱动 + 本机发现的 CLI agent +
在线的 Magpie 组成一张 `ConcurrentPool`：
  · 每轮按有效权重 × 在途负载抽样，**没有主次**，所有供应都有非零份额；
  · 429 / 忙 / 挂死只短暂降权（2~10s），几秒后自动回到轮转；
  · 会话亲和是加分不是锁，绝不为了等某一路而阻塞整轮任务；
  · 只有 401/额度/404 这类硬证据才短暂 hard pause，到期自愈；
  · 全员暂停时 panic 兜底，不整体断供。

开关：`config/agents.json` 的 `"supply_pool": {"enabled": true}` 或
`AGENT_STACK_SUPPLY_POOL=1`。不开时 `shell.resolve` 逐字节保持旧行为。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agent_stack.gateways.model import prior as _PRIOR
from agent_stack.gateways.model import resilience as _RES

_POOL: _RES.ConcurrentPool | None = None
_POOL_SIG: tuple = ()
_LAST_SAVE = 0.0
_STATE_NAME = "supply-pool.json"


def _state_path() -> Path:
    env = os.environ.get("AGENT_STACK_SUPPLY_POOL_STATE", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        from agent_stack import config
        d = config.HERMES / "state"
        return d / _STATE_NAME
    except Exception:  # noqa: BLE001  # noqa: swallow（拿不到数据根就退到临时目录，不阻断池）
        import tempfile
        return Path(tempfile.gettempdir()) / _STATE_NAME


def load_state(pool: _RES.ConcurrentPool, path: Path | None = None) -> int:
    """从落盘状态温启动（重启后保留权重/软停顿/短期统计）。"""
    p = path or _state_path()
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（无状态文件/坏文件=冷启动）
        return 0
    if isinstance(doc, dict) and doc.get("saved_at"):
        try:
            doc = {**doc, "age_s": max(0.0, time.time() - float(doc["saved_at"]))}
        except (TypeError, ValueError):
            doc = {**doc, "age_s": 0.0}
    return pool.import_state(doc)


def save_state(pool: _RES.ConcurrentPool, path: Path | None = None) -> bool:
    """原子写回落盘状态（临时文件 + os.replace，不写半截文件）。"""
    p = path or _state_path()
    doc = pool.export_state()
    doc["saved_at"] = time.time()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except OSError:  # noqa: BLE001  # noqa: swallow（落盘失败=下次重启冷启，不影响当前调用）
        return False


def _pool_cfg(cfg: dict | None = None) -> dict:
    if cfg is None:
        from agent_stack.agents import drivers as DRIVERS
        cfg = DRIVERS.config()
    raw = (cfg or {}).get("supply_pool") or {}
    return dict(raw) if isinstance(raw, dict) else {}


def _persist_enabled(cfg: dict | None = None) -> bool:
    """持久化开关（`supply_pool.persist`，缺省 True）。

    关掉 = **不读也不写** `supply-pool.json`。旧实现只挡了温启动加载，
    `report()` 仍会无条件落盘（审查 A1）；显式调用 `save_state()/load_state()`
    的工具与测试不受此开关限制（它们自己指定路径）。
    """
    try:
        return bool(_pool_cfg(cfg).get("persist", True))
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到配置 = 默认持久化）
        return True


def enabled(cfg: dict | None = None) -> bool:
    env = os.environ.get("AGENT_STACK_SUPPLY_POOL", "").strip().lower()
    if env:
        return env not in ("0", "false", "no", "off")
    return bool(_pool_cfg(cfg).get("enabled"))


def stall_s(cfg: dict | None = None) -> float:
    """事件级空闲看门狗秒数（0 = 关）。开启并发池时默认 240s。"""
    env = os.environ.get("AGENT_STACK_SESSION_STALL_S", "").strip()
    if env:
        try:
            return max(0.0, float(env))
        except ValueError:  # noqa: swallow（坏环境变量退回配置值，不阻断会话）
            pass
    p = _pool_cfg(cfg)
    if "stall_s" in p:
        try:
            return max(0.0, float(p["stall_s"]))
        except (TypeError, ValueError):  # noqa: swallow（坏配置值退回默认看门狗）
            pass
    return 240.0 if enabled(cfg) else 0.0


def clear_cache() -> None:
    global _POOL, _POOL_SIG
    _POOL, _POOL_SIG = None, ()



def _concurrency_cfg(pcfg: dict) -> dict:
    raw = pcfg.get("concurrency") or {}
    return dict(raw) if isinstance(raw, dict) else {}


def _provider_name(name: str, opts: dict, desc: dict | None = None) -> str:
    """供应商分组键：显式 supply_provider > manifest family > agent 名。"""
    raw = str(opts.get("supply_provider") or "").strip()
    if raw:
        return raw
    fam = str((desc or {}).get("family") or opts.get("family") or "").strip()
    return fam or str(name)


def _aggregate_kinds(
    grouping: list[tuple[str, str, dict]],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    kinds: dict[str, list[str]] = {}
    models_of: dict[str, list[str]] = {}
    for _supply, provider, opts in grouping:
        kinds.setdefault(provider, []).append(
            str(opts.get("type") or "api").lower())
        m = str(opts.get("model") or "").strip()
        if m:
            models_of.setdefault(provider, []).append(m)
    return kinds, models_of


def _kind_rate_defaults(ks: list[str], ccfg: dict, pcfg: dict):
    """按供应类型（magpie/cli/普通 api）给并发上限与最小间隔默认值。"""
    cli = any(k in ("cli", "hermes", "command") for k in ks)
    magpie = any(k == "magpie" for k in ks)
    if magpie:
        max_inflight = int(ccfg.get("magpie_max_inflight",
                                    pcfg.get("magpie_max_inflight", 6)))
        min_gap = float(ccfg.get("magpie_min_gap_s", 0.1))
    elif cli:
        max_inflight = int(ccfg.get("cli_max_inflight", 2))
        min_gap = float(ccfg.get("cli_min_gap_s", 1.0))
    else:
        max_inflight = int(ccfg.get("api_max_inflight", 4))
        min_gap = float(ccfg.get("api_min_gap_s", 0.25))
    return max_inflight, min_gap


def _apply_explicit_limit(e, max_inflight: int, initial: int,
                           min_gap: float, rpm: int, increase_after: int):
    """显式 provider_limits 覆盖默认值；返回更新后的字段与来源标记。

    `gap_explicit` 表示最小间隔由显式配置给定，后续参考节奏不得覆盖它。
    """
    gap_explicit = False
    source = "default"
    if isinstance(e, dict):
        source = "explicit"
        max_inflight = int(e.get("max_inflight", max_inflight))
        initial = int(e.get("initial_inflight", initial))
        if "min_gap_s" in e:
            min_gap = float(e["min_gap_s"])
            gap_explicit = True
        rpm = int(e.get("rpm", rpm))
        increase_after = int(e.get("increase_after", increase_after))
    return (max_inflight, initial, min_gap, rpm, increase_after,
            gap_explicit, source)


def _blend_reference_rhythm(*, source: str, rpm: int, min_gap: float,
                            gap_explicit: bool, prior_rpm: int,
                            ref_spacing: float, learned: float,
                            ref_origin: str) -> tuple[int, float, str]:
    """把历史/学到的节奏参考与显式配置融合，返回 (rpm, min_gap, source)。"""
    if source != "explicit":
        if prior_rpm > 0:
            rpm = rpm or prior_rpm
        if ref_spacing > 0 and not gap_explicit:
            min_gap = max(min_gap, ref_spacing)
        if learned > 0:
            source = "learned"
        elif ref_origin:
            source = ref_origin
        return rpm, min_gap, source

    if rpm > 0 and not gap_explicit:
        min_gap = max(min_gap, 60.0 / float(rpm))
    elif not gap_explicit and ref_spacing > 0:
        min_gap = max(min_gap, ref_spacing)
    if rpm == 0 and prior_rpm > 0:
        rpm = prior_rpm
    return rpm, min_gap, source


def _build_provider_limit(provider: str, ks: list[str], models: list[str],
                          e, ccfg: dict, pcfg: dict) -> _RES.ProviderLimit:
    max_inflight, min_gap = _kind_rate_defaults(ks, ccfg, pcfg)
    initial = int(ccfg.get("initial_inflight", 1))
    rpm = 0
    increase_after = 0
    (max_inflight, initial, min_gap, rpm, increase_after,
     gap_explicit, source) = _apply_explicit_limit(
        e, max_inflight, initial, min_gap, rpm, increase_after)

    ref = _PRIOR.get(provider, models)
    prior_rpm = int(ref.rpm or 0)
    prior_spacing = round(float(ref.spacing_s or 0.0), 3)
    learned = round(float(ref.learned_spacing_s or 0.0), 3)
    ref_spacing = float(ref.effective_spacing_s or 0.0)

    rpm, min_gap, source = _blend_reference_rhythm(
        source=source, rpm=rpm, min_gap=min_gap, gap_explicit=gap_explicit,
        prior_rpm=prior_rpm, ref_spacing=ref_spacing, learned=learned,
        ref_origin=ref.origin)

    return _RES.ProviderLimit(
        max_inflight=max(1, max_inflight),
        initial_inflight=max(1, min(initial, max_inflight)),
        rpm=max(0, rpm), min_gap_s=max(0.0, min_gap),
        increase_after=max(0, increase_after),
        prior_rpm=prior_rpm, prior_spacing_s=prior_spacing,
        learned_spacing_s=learned, source=source)


def _provider_limits(pcfg: dict,
                    grouping: list[tuple[str, str, dict]]) -> dict:
    """按供应商生成并发/节奏上限。

    优先级：显式 ``provider_limits`` > 硬规则参考（`rateplan.json` 厂商条目 /
    `model-limits.json` 逐模型表 / `model-supply.json` 真实学到的节奏）>
    类型默认。**硬规则只是参考**：非显式来源（`source != "explicit"`）的节奏
    会被并发池按真实成功/429 事实放宽或收紧；`supply_pool` 不把参考当硬墙。
    """
    ccfg = _concurrency_cfg(pcfg)
    explicit = ccfg.get("provider_limits") or {}
    kinds, models_of = _aggregate_kinds(grouping)
    out: dict[str, _RES.ProviderLimit] = {}
    for provider, ks in kinds.items():
        e = explicit.get(provider)
        models = models_of.get(provider) or []
        out[provider] = _build_provider_limit(
            provider, ks, models, e, ccfg, pcfg)
    return out


def _device_limit_fn(pcfg: dict):
    """设备总能开的并发会话数（capacity.session_budget）；关掉返回 None。"""
    ccfg = _concurrency_cfg(pcfg)
    if os.environ.get("AGENT_STACK_SUPPLY_DEVICE_AWARE", "1") == "0":
        return None
    if ccfg.get("device_aware", True) is False:
        return None
    headroom = min(0.5, max(0.0, float(ccfg.get("device_headroom", 0.0) or 0.0)))

    def _limit():
        try:
            from agent_stack.runtime import capacity as _CAP
            v = int(_CAP.session_budget())
            if headroom > 0:
                v = int(v * (1.0 - headroom))
            return max(0, v)
        except Exception:  # noqa: BLE001  # noqa: swallow（读不到设备容量=不做额外设备限制）
            return None

    return _limit

def _collect_driver_specs(drivers_cfg: dict, by_name: dict,
                          specs: list, grouping: list) -> None:
    for name, raw in drivers_cfg.items():
        opts = raw if isinstance(raw, dict) else {"type": raw}
        typ = str(opts.get("type") or name).strip().lower()
        if typ == "shell":
            continue
        d = by_name.get(str(name)) or {}
        if not d.get("available", True):
            continue
        try:
            weight = max(0.01, float(opts.get("supply_weight") or 1.0))
        except (TypeError, ValueError):  # noqa: swallow（坏权重按 1.0 处理，不影响建池）
            weight = 1.0
        try:
            max_inflight = max(1, int(opts.get("supply_max_inflight")
                                      or (2 if typ in ("cli", "hermes", "command") else 4)))
        except (TypeError, ValueError):  # noqa: swallow（坏并发数退回类型默认）
            max_inflight = 2 if typ in ("cli", "hermes", "command") else 4
        provider = _provider_name(str(name), opts, d)
        specs.append(_RES.Supply(str(name), kind=typ, provider=provider,
                                 weight=weight, max_inflight=max_inflight))
        grouping.append((str(name), provider, opts))


def _collect_discovered_specs(reg: list, drivers_cfg: dict, pcfg: dict,
                              specs: list, grouping: list) -> None:
    if not pcfg.get("include_discovered", True):
        return
    for d in reg:
        if d.get("kind") in ("cli", "hermes", "command") \
                and d.get("available") and d["name"] not in drivers_cfg:
            provider = _provider_name(d["name"], {}, d)
            specs.append(_RES.Supply(
                d["name"], kind="cli", provider=provider,
                weight=float(pcfg.get("discovered_weight", 1.0)),
                max_inflight=1))
            grouping.append((d["name"], provider,
                             {"type": "cli",
                              "family": d.get("family") or ""}))


def _collect_magpie_spec(pcfg: dict, specs: list, grouping: list) -> None:
    try:
        from agent_stack.gateways.model import magpie as _MAGPIE
        if _MAGPIE.active():
            specs.append(_RES.Supply(
                "magpie", kind="magpie", provider="magpie",
                weight=float(pcfg.get("magpie_weight", 1.5)),
                max_inflight=int(pcfg.get("magpie_max_inflight", 6))))
            grouping.append(("magpie", "magpie", {"type": "magpie"}))
    except Exception:  # noqa: BLE001  # noqa: swallow（能力配置不可用 = 不加 Magpie 这一路）
        pass


def build_pool(cfg: dict | None = None, *, registry=None,
               include_magpie: bool = True) -> _RES.ConcurrentPool:
    """把所有可用供应建成并发加权池（按配置签名缓存，避免热路径重复构建）。

    并发治理按供应商 + 设备：
      · 每个供应商有 `ProviderLimit`（在途上限 / RPM / 最小启动间隔 / AIMD）；
      · 显式 `supply_pool.concurrency.provider_limits` 覆盖默认，rateplan.json
        里声明的 rpm 作节奏先验；
      · `device_aware` 时以 `runtime.capacity.session_budget()` 作总并发上限，
        与设备内存/CPU/API 压力同源；
      · 自适应并发初始 1 路，连续成功逐步 +1，429/忙/挂死减半。
    """
    global _POOL, _POOL_SIG
    from agent_stack.agents import drivers as DRIVERS
    from agent_stack.agents import registry as REGISTRY

    cfg = DRIVERS.config() if cfg is None else cfg
    drivers_cfg = dict((cfg or {}).get("drivers") or {})
    pcfg = _pool_cfg(cfg)
    sig = (tuple(sorted(drivers_cfg.items(), key=lambda kv: kv[0])),
           json.dumps(pcfg, ensure_ascii=False, sort_keys=True, default=str),
           bool(pcfg.get("include_discovered", True)),
           include_magpie, bool(pcfg.get("enabled")))
    if _POOL is not None and _POOL_SIG == sig:
        return _POOL

    reg = registry if registry is not None else REGISTRY.build_registry(drivers_cfg)
    by_name = {d["name"]: d for d in reg}
    specs: list[_RES.Supply] = []
    grouping: list[tuple[str, str, dict]] = []
    _collect_driver_specs(drivers_cfg, by_name, specs, grouping)
    _collect_discovered_specs(reg, drivers_cfg, pcfg, specs, grouping)
    if include_magpie:
        _collect_magpie_spec(pcfg, specs, grouping)
    ccfg = _concurrency_cfg(pcfg)
    limits = _provider_limits(pcfg, grouping)
    pool = _RES.ConcurrentPool(
        specs,
        adaptive=(ccfg.get("adaptive", True) is not False),
        increase_after=int(ccfg.get("increase_after", 4)),
        stagger_s=float(ccfg.get("stagger_s", 0.5)),
        provider_limits=limits,
        device_limit=_device_limit_fn(pcfg))
    if _persist_enabled(pcfg):
        load_state(pool)
    _POOL, _POOL_SIG = pool, sig
    return pool


def _key(role: str, session: str) -> str:
    return f"{role}|{session}" if session else str(role or "")


def pick(role: str = "", session: str = "", *,
         exclude: tuple[str, ...] | set[str] = (),
         cfg: dict | None = None, pool: _RES.ConcurrentPool | None = None
         ) -> _RES.Allocation:
    """按角色 + 会话槽位从并发池选一路供应（只读，不占位）。"""
    p = pool or build_pool(cfg)
    return p.allocate(key=_key(role, session), exclude=exclude)


def reserve(role: str = "", session: str = "", *,
            exclude: tuple[str, ...] | set[str] = (),
            cfg: dict | None = None, pool: _RES.ConcurrentPool | None = None
            ) -> _RES.Allocation:
    """与 pick 同口径但原子占一个在途并发位（session 真正起会话前用）。"""
    p = pool or build_pool(cfg)
    return p.reserve(key=_key(role, session), exclude=exclude)


def release(name: str, pool: _RES.ConcurrentPool | None = None) -> None:
    p = pool or _POOL
    if p is not None:
        p.release(name)


def pin(role: str, session: str, name: str,
        pool: _RES.ConcurrentPool | None = None) -> None:
    p = pool or _POOL
    if p is not None:
        p.pin(_key(role, session), name)


def report(name: str, ok: bool, *, kind: str = "",
           retry_after_s: float = 0.0, ttft_s: float | None = None,
           pool: _RES.ConcurrentPool | None = None) -> dict:
    """把一次真实会话结果回写给供应池（软升降权）并温存落盘。"""
    global _LAST_SAVE
    p = pool or _POOL
    if p is None:
        return {"counted": False, "reason": "no_pool"}
    rec = p.on_result(name, ok, kind=kind, retry_after_s=retry_after_s,
                      ttft_s=ttft_s)
    now = time.monotonic()
    # persist:false = 不读也不写（审查 A1：旧实现只挡了加载，report 仍落盘）
    if p is _POOL and now - _LAST_SAVE >= 1.0 and _persist_enabled():
        _LAST_SAVE = now
        save_state(p)
    return rec


def status(pool: _RES.ConcurrentPool | None = None) -> dict:
    p = pool or build_pool()
    snap = p.snapshot()
    snap["enabled"] = enabled()
    snap["stall_s"] = stall_s()
    return snap


__all__ = ["enabled", "stall_s", "build_pool", "pick", "reserve", "release",
           "pin", "report", "status", "clear_cache", "load_state",
           "save_state"]
