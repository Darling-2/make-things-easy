"""模型目录与管理接口：外部只说"我要什么样的模型"，这里负责给出一个。

对外只暴露三个动词
------------------
    select(spec)  要一个模型（可占住，也可只问不占）
    status()      现在谁在用、哪些可用、哪些过热
    discover()    还有哪些模型是我们没登记/没探过的

为什么要这一层
--------------
`policy.acquire()` 的入参是内部概念（`difficulty` / `max_score` / `provider` /
`hermes_only` / `affinity`），调用方要懂排序表和难度档位才能用对。
实际需求只有三句话：

    "要个够用的 / 要最好的"
    "别用 qwen 那家（盲审要跨家族）"
    "这个模型最近是不是被打太狠了"

所以 `spec` 用**业务词**描述需求，翻译成本层的事：

    tier="light"        够用就行（分数 ≤ 40）
    tier="normal"       中档（≤ 47）
    best=True           要最强的（不设分数上限，等价于 tier="heavy"）
    exclude_families=["qwen"]   排除某个厂商/家族（跨家族盲审用）
    exclude_providers=["amd"]   排除某个接入点
    avoid_hot=True      别挑最近被打太狠的（默认开）

`tier` 和 `best` 同时给时以 `best` 为准——"要最好"是最强的语义。

三个"能回答"的问题
------------------
`status()` 回答的就是用户问的三件事：
    · 哪些在用   → `in_use`（谁持有、持有多久、是不是卡住了）
    · 哪些可用   → `usable` / `by_state`
    · 哪些过热   → `hot`（窗口内调用次数超阈值）

可用性以**探活快照**为准，快照过期就退回排序表并标 `health_fresh=False`——
不要给出一个看起来精确、其实是三天前的结论。
"""

from __future__ import annotations

import time
from pathlib import Path

import agent_stack.gateways.model.policy as policy
import agent_stack.gateways.model.providers as providers
import agent_stack.gateways.model.usage as usage
import agent_stack.gateways.model.probe as probe_mod

TIERS = ("light", "normal", "heavy")

# 网关 /v1/models 里那些**不是模型**的条目：路由器伪模型和工具端点。
# 它们对 ping 也会正常回话，所以不能靠"探活成功"来判定是 chat 模型。
# 这是黑名单而不是白名单：免费池天天变，白名单维护不过来。
_NOT_A_MODEL = (
    "auto", "fusion", "arena", "agenttools", "cachedsearch", "bravesearch",
    "chatgpt", "bingcreateimages", "blackforestlabs", "antigravity",
)


def _as_list(v) -> list[str]:
    if not v:
        return []
    if isinstance(v, str):
        return [v]
    return [str(x) for x in v]


def _text(v) -> str:
    """None/假值归一为空串后转字符串。"""
    return str(v or "")


def _i0(v) -> int:
    """None/假值按 0 转 int。"""
    return int(v or 0)


def _f0(v) -> float:
    """None/假值按 0.0 转 float。"""
    return float(v or 0)


def _provider_of(e: dict) -> str:
    """条目厂商，缺省 gateway。"""
    return _text(e.get("provider")) or "gateway"


def _dig0(obj, key: str) -> float:
    """嵌套 dict 取字段并按 0.0 兜底（obj 为 None 时不抛）。"""
    return _f0((obj or {}).get(key))


def _spec(spec: dict | None, kw: dict) -> dict:
    s = dict(spec or {})
    s.update({k: v for k, v in kw.items() if v is not None})
    return s


def _live_state(e: dict) -> tuple[str, bool]:
    """(状态, 是否来自新鲜探活)。没有快照就退回表里的 state。"""
    st = probe_mod.state_of(str(e.get("model") or ""),
                        str(e.get("provider") or ""))
    if st:
        return st, True
    return str(e.get("state") or ("ok" if e.get("alive", True) else "busy")), False


def _build_entry_row(e: dict, st: str, fresh: bool, dead: bool,
                     calls: int, u: dict, hot_cap: int, recent, daily) -> dict:
    """把单条排序表条目与用量聚合成展示行。"""
    model = str(e["model"])
    provider = _provider_of(e)
    return {
        "model": model,
        "provider": provider,
        "family": _text(e.get("family")),
        "tier": _text(e.get("tier")),
        "score": _f0(e.get("score")),
        "key": e.get("key") or policy.key_of(model, provider),
        "state": st,
        "health_fresh": fresh,
        "dead": dead,
        "busy": st == probe_mod.BUSY,
        "calls": calls,
        "ok_rate": _f0(u.get("ok_rate")),
        "avg_ms": _i0(u.get("avg_ms")),
        "last_used": _i0(u.get("last_at")),
        "hot": bool(hot_cap and calls >= hot_cap),
        "free": e.get("free") is not False,   # 厂商挂牌价是否为 0（不是账单）
        "rpm": e.get("rpm"),
        "rpd": e.get("rpd"),
        "over_quota": policy.over_quota(e, recent, daily),
        "held_by": "",           # 由 status() 补；rows() 不管占用
        "_raw": e,
    }


def _row_for_entry(e: dict, *, fams: set, provs: set, include_dead: bool,
                   used: dict, hot_cap: int, recent, daily) -> dict | None:
    """单条排序表条目 → 展示行；被家族/厂商/死亡过滤时返回 None。"""
    if fams and _text(e.get("family")) in fams:
        return None
    if provs and _provider_of(e) in provs:
        return None
    st, fresh = _live_state(e)
    dead = st in policy.DEAD_STATES
    if dead and not include_dead:
        return None
    u = used.get(str(e["model"])) or {}
    calls = _i0(u.get("calls"))
    return _build_entry_row(
        e, st, fresh, dead, calls, u, hot_cap, recent, daily)


def rows(*, tier: str = "", best: bool = False, kind: str = "chat",
         exclude_families=None, exclude_providers=None,
         include_dead: bool = False, window_s: float | None = None,
         agent: str = "") -> list[dict]:
    """把"排序表 + 探活 + 用量"合成一张可读的表。

    顺序沿用 `policy.available()`（能力优先、同组相邻），只做两件事：
    1. 过掉不可用的（除非 `include_dead`）；
    2. 把"过热"的条目整体挪到后面（**稳定分区**，不打乱其余顺序）。
    """
    fams = set(_as_list(exclude_families))
    provs = set(_as_list(exclude_providers))
    cap = None if best else policy.ceiling_for(tier or "")

    raw = policy.available(agent, max_score=cap)
    if not raw:
        # 上限内全被占/冷却时向上放宽——可用性优先于省钱，否则简单任务会卡住
        raw = policy.available(agent)

    used = {e["model"]: e for e in usage.by_model(window_s)}
    hot_cap = usage.hot_cap()
    # 额度判定要两个窗口的次数，一次算好给所有行用（每行各查一次就是 700 次读盘）
    _recent, _daily = policy._recent_counts()

    out: list[dict] = []
    for e in raw:
        row = _row_for_entry(
            e, fams=fams, provs=provs, include_dead=include_dead,
            used=used, hot_cap=hot_cap, recent=_recent, daily=_daily)
        if row is not None:
            out.append(row)
    if any(r["hot"] for r in out):
        out = [r for r in out if not r["hot"]] + [r for r in out if r["hot"]]
    return out


def _filter_candidates(cands: list[dict], min_score, allow_busy) -> list[dict]:
    """分数下限与“不要忙模型”过滤；全被滤掉时保留原列表（可用性优先）。"""
    if min_score is not None:
        keep = [r for r in cands if r["score"] >= float(min_score)]
        cands = keep or cands
    if allow_busy is False:
        keep = [r for r in cands if not r["busy"]]
        cands = keep or cands          # 全是忙的也比没有强
    return cands


def _hold_pick(agent: str, pick: dict, affinity: str) -> None:
    if not (pick and agent):
        return
    try:
        policy.take(agent, pick["_raw"], affinity)
    except Exception:  # noqa: BLE001  # noqa: swallow（占不住也要能返回，调用方看 held_by）
        pass


def _selection_why(pick: dict, *, best: bool, tier: str,
                   exclude_families) -> str:
    return (
        f"{'最高性能' if best else (tier or '不限档')}"
        f"｜分数 {pick['score']}"
        + (f"｜{pick['state']}" if pick["state"] else "")
        + (f"｜近窗口 {pick['calls']} 次" if pick["calls"] else "")
        + ("｜免费" if pick.get("free") else "｜**付费**")
        + (f"｜排除 {sorted(set(_as_list(exclude_families)))}"
           if exclude_families else "")
    )


def select(spec: dict | None = None, **kw) -> dict | None:
    """按业务需求要一个模型。**返回 None 表示真的没有可用的**（不是出错）。

    spec 见模块文档。额外支持 `agent`（谁要，用于租约与记账）、
    `hold`（默认 True，占住不让别的 agent 拿到）、`affinity`（模型亲和）。

    返回值里带 `why`：一句话说明为什么选它，方便人和日志对照。
    """
    s = _spec(spec, kw)
    agent = str(s.get("agent") or "")
    hold = bool(s.get("hold", True))
    tier = str(s.get("tier") or "")
    best = bool(s.get("best"))
    if tier and tier not in TIERS and not best:
        raise ValueError(f"tier 只能是 {TIERS} 或给 best=True，收到 {tier!r}")

    cands = rows(tier=tier, best=best, kind=str(s.get("kind") or "chat"),
                 exclude_families=s.get("exclude_families"),
                 exclude_providers=s.get("exclude_providers"),
                 window_s=s.get("window_s"), agent=agent)
    if not cands:
        return None

    cands = _filter_candidates(cands, s.get("min_score"),
                               s.get("allow_busy"))

    pick = cands[0]
    if hold and agent:
        _hold_pick(agent, pick, str(s.get("affinity") or ""))
    res = {k: v for k, v in pick.items() if k != "_raw"}
    res["held_by"] = agent if (hold and agent) else ""
    res["why"] = _selection_why(
        pick, best=best, tier=tier,
        exclude_families=s.get("exclude_families"))
    return res


def release(agent: str) -> None:
    """用完释放。**调用方必须调它**，否则这个模型一直被占着。"""
    policy.release(agent)


def _hold_entry(agent: str, h):
    """解析单个持有记录为 (key, 展示条目)；无 key 返回 (None, None)。"""
    key = _text((h or {}).get("key"))
    if not key:
        return None, None
    age_s = int(time.time() - _dig0(h, "at"))
    return key, {"agent": agent, "age_s": age_s}


def _in_use_row(e: dict, h: dict) -> dict:
    """拼一条被占用模型的展示行。"""
    return {"model": str(e["model"]),
            "provider": _provider_of(e),
            "agent": h["agent"], "held_s": h["age_s"],
            "stale": h["age_s"] > policy.STALE_AFTER}


def status(window_s: float | None = None, *, refresh: bool = False) -> dict:
    """一页纸回答：谁在用、哪些可用、哪些过热。

    `refresh=True` 会先补探一小批过期条目（**有界 + 单飞**，最多十几秒）。
    默认不探：诊断入口不该因为"顺手探活"变慢，尤其它可能被 dashboard 轮询。
    """
    if refresh:
        probe_mod.ensure()
    snap = policy.snapshot()
    holds = snap.get("holds") or {}
    held: dict[str, dict] = {}
    for agent, h in holds.items():
        k, entry = _hold_entry(agent, h)
        if k:
            held[k] = entry

    ents = policy.entries()
    by_state: dict[str, int] = {}
    usable = 0
    in_use = []
    for e in ents:
        st, _fresh = _live_state(e)
        by_state[st] = by_state.get(st, 0) + 1
        if st not in policy.DEAD_STATES:
            usable += 1
        k = policy.key_of(str(e["model"]), _provider_of(e))
        h = held.get(k)
        if h:
            in_use.append(_in_use_row(e, h))

    snap_h = probe_mod.load()
    updated = snap_h.get("updated")
    age = int(time.time() - _f0(updated)) if updated else -1
    paid_n = sum(1 for e in ents if e.get("free") is False)
    return {
        "now": int(time.time()),
        "entries": len(ents),
        "usable": usable,
        "free_only": policy.free_only(),
        "paid": {"in_table": paid_n,
                 "blocked": paid_n if policy.free_only() else 0,
                 "allow": sorted(policy.paid_allow())},
        "by_state": by_state,
        "in_use": sorted(in_use, key=lambda x: -x["held_s"]),
        "hot": [{"model": h["model"], "calls": h["calls"],
                 "ok_rate": h["ok_rate"]} for h in usage.hot(window_s)],
        "health": {"probed": int(snap_h.get("probed") or 0),
                   "age_s": age,
                   "stale": age < 0 or age > probe_mod.DEFAULT_TTL,
                   "counts": snap_h.get("counts") or {}},
        "usage": usage.summary(window_s),
        "providers": providers.describe(),
    }


def _scan_provider(p, only, eg: str, known: set):
    """扫单个供应商的候选模型。

    返回 ``(live_count, candidates)``；``None`` 表示被 only 过滤、
    不应在 per 里计数；``(0, [])`` 表示非出口供应商（记 0 后跳过）。
    """
    if only and p.name not in only:
        return None
    if eg and p.name != eg:
        return 0, []
    live = _live_models(p.name)
    candidates: list[tuple[str, str]] = []
    for m in live:
        if not m or (m, p.name) in known:
            continue
        if any(m.lower().startswith(x) for x in _NOT_A_MODEL):
            continue
        candidates.append((m, p.name))
    return len(live), candidates


def discover(*, probe: bool = False, limit: int = 0, timeout: int = 20,
             workers: int = 6, only: list[str] | None = None) -> dict:
    """找出各家列了、但排序表里没有的模型。

    "接入更多模型"这件事的瓶颈不是"没有模型"，而是**没人知道多了哪些**。
    实测（2026-11-01）：
        网关 :3001  495 个   排序表 603 个名字   差集 244
        g4f  :8080  272 个（201 个与网关同名，只有 71 个是它独有的）

    **扫所有供应商**，不只是默认网关：反代类来源（g4f / magpie）的模型表
    是动态的，不扫就永远接不进来。

    `probe=True` 会顺手探一遍，只把**真的能 chat** 的挑出来——网关目录里
    混着图片/搜索/工具端点和路由器伪模型，它们对 ping 也会正常回话，
    光看名字分不出来。宁可多花几十秒探一次，也不要往表里塞一堆非 chat 条目。
    """
    known = {(_text(e.get("model")), _provider_of(e))
             for e in policy.entries()}
    # 2026-11-02 起单一出口：只有出口的目录能收编新模型。其他来源的
    # `/v1/models` 现在也返回出口目录（Gateway.models 已统一），再循环一遍
    # 只会把同一批模型按 nvidia/g4f/nous 的标签重复登记。
    eg = providers.egress_name()
    per: dict[str, int] = {}
    cand: list[tuple[str, str]] = []
    for p in _sources():
        scanned = _scan_provider(p, only, eg, known)
        if scanned is None:
            continue
        count, new_cand = scanned
        per[p.name] = count
        cand.extend(new_cand)
    cand.sort()
    if limit:
        cand = cand[:limit]
    out = {"providers": per, "known": len(known),
           "candidates": [{"model": m, "provider": pr} for m, pr in cand],
           "chat_capable": []}
    if probe and cand:
        res = probe_mod.probe(cand, timeout=timeout, workers=workers)
        ok = {k for k, r in res.items() if r.get("state") == probe_mod.OK}
        out["chat_capable"] = [{"model": m, "provider": pr}
                               for m, pr in cand
                               if probe_mod.key_of(m, pr) in ok]
        out["probed"] = res
    return out


def _providers() -> list:
    """按 priority 从高到低排好的**全部**注册项（含管理工具）。"""
    return sorted(providers.all_providers().values(), key=lambda p: -p.priority)


def _sources() -> list:
    """只保留**模型来源**。管理工具（magpie）不算"接了几家"，
    也不该被 discover 当成模型源去收编选择器。"""
    return [p for p in _providers() if p.is_source]


def _live_models(name: str, timeout: int = 20) -> list[str]:
    """问某家的 `/v1/models`。**HTTP 仍然只从 gateway 出**，这里不自己发请求。"""
    from .gateway import gateway
    try:
        return gateway().models(name, timeout)
    except Exception:  # noqa: BLE001  # noqa: swallow（这家没起就当没有模型）
        return []


def _rank_index() -> dict[tuple[str, str], dict]:
    """排序表里的 provider 是**上游标签**（custom/ovh/kilo…），不是供应商名。
    直接拿 (provider, model) 比会一条都对不上——必须先用 resolve() 归一，
    才知道"这条登记的是哪家的哪个模型"。"""
    rank: dict[tuple[str, str], dict] = {}
    for e in policy.entries():
        m = str(e["model"])
        lbl = str(e.get("provider") or "gateway")
        rank[(providers.resolve(m, lbl).name, m)] = e
    return rank


def _inventory_manager(p) -> dict:
    # 管理工具（magpie）单独列，不混进"接了几家模型源"这个数字里。
    return {
        "name": p.name, "base_url": p.base_url, "role": p.role,
        "priority": p.priority, "has_key": bool(p.key),
        "models": len(_live_models(p.name)),
        "note": "模型管理软件，不是模型源；它的 auto:* 是选择器，不登记",
    }


def _merge_model_names(declared: dict, seen_live: list) -> list[str]:
    names: list[str] = []
    for m in list(declared) + list(seen_live):
        if m and m not in names:
            names.append(m)
    return names


def _inventory_model_row(p, m: str, declared: dict, seen_live: list,
                         rank: dict, used: dict,
                         include_state: bool) -> dict:
    r = rank.get((p.name, m))
    u = used.get(m) or {}
    row = {
        "model": m,
        "provider": p.name,
        "declared": m in declared,
        "live": m in seen_live,
        "ranked": r is not None,
        "chat": bool(p.meta(m).get("chat", True)),
        "family": str((r or {}).get("family") or p.meta(m).get("family") or ""),
        "score": float((r or {}).get("score") or 0),
        "free": (r or {}).get("free") is not False,
        "calls": int(u.get("calls") or 0),
        "ok_rate": float(u.get("ok_rate") or 0),
    }
    if include_state:
        # 快照的键是 `provider::model`，而这里的 provider 用的是
        # **排序表的标签**（网关下面还有 custom/ovh/kilo 等上游标签）。
        # 用真实供应商名去查会查不到——那是两套命名，必须对齐。
        lbl = str((r or {}).get("provider") or p.name)
        row["state"] = (probe_mod.state_of(m, lbl)
                        or str((r or {}).get("state") or ""))
    return row


def _inventory_provider_entry(p, declared: dict, seen_live: list,
                              names: list[str], rank: dict,
                              rows: list[dict], eg: str) -> dict:
    return {
        "name": p.name,
        "base_url": p.base_url,
        "kind": str(p.spec.get("kind") or "openai"),
        "priority": p.priority,
        "dynamic": p.dynamic,
        "keyless": p.keyless,
        "has_key": bool(p.key),
        # 会话实际会用的 provider（按出口取）。单出口时是 llmhub。
        "hermes_provider": p.endpoint.hermes_provider,
        "egress": eg,
        "declared": len(declared),
        "live": len(seen_live),
        "ranked": sum(1 for m in names if (p.name, m) in rank),
        "total": len(names),
        "chat": sum(1 for x in rows if x["chat"]),
    }


def _inventory_source(p, rank: dict, used: dict, *, eg: str,
                      live: bool, timeout: int,
                      include_state: bool) -> tuple[dict, list[dict]]:
    declared = p.models(chat_only=False)
    # 对所有来源都问一次 /v1/models：直连的 nvidia 也会新增模型，
    # 只查"动态或没声明"的会让清单永远落后于现实。
    # `live=False` 可以跳过（离线环境 / 只想看静态表）。
    # 单出口时只有出口问目录；其他来源只看 declared（目录元数据）。
    seen_live = (_live_models(p.name, timeout)
                 if live and (not eg or p.name == eg) else [])
    names = _merge_model_names(declared, seen_live)
    rows = [_inventory_model_row(p, m, declared, seen_live, rank, used,
                                 include_state) for m in names]
    entry = _inventory_provider_entry(p, declared, seen_live, names, rank,
                                      rows, eg)
    return entry, rows


def _inventory_totals(provs: list[dict], managers: list[dict],
                      models: list[dict], states: dict[str, int]) -> dict:
    return {
        "providers": len(provs),
        "managers": len(managers),
        "models": len(models),
        "ranked": sum(1 for m in models if m["ranked"]),
        "chat": sum(1 for m in models if m["chat"]),
        "free": sum(1 for m in models if m["free"]),
        "paid": sum(1 for m in models if not m["free"]),
        "states": states,
    }


def inventory(*, include_state: bool = True, live: bool = True,
              timeout: int = 8) -> dict:
    """**全部供应商 + 全部模型**的一张总表。

    三个来源合起来看：
      · `declared` —— providers.json 里写死的模型表（nous/amd/nvidia）
      · `live`     —— 问 `/v1/models` 拿到的（网关/g4f/magpie 这类动态来源）
      · `rank`     —— 排序表里登记过的（有 score、能参与路由）

    一个模型可能同时出现在多个来源里，这里按 `(provider, model)` 合并。
    只出现在 `live` 里的模型是"接得进来但还没登记"——用 `register()` 收编。
    """
    used = {e["model"]: e for e in usage.by_model(None)}
    rank = _rank_index()
    provs: list[dict] = []
    managers: list[dict] = []
    models: list[dict] = []
    # 单出口时只有出口需要问目录；其他来源的 live 查询会返回同一份出口
    # 目录，按各家标签重复展开会制造"接了 5 家、每家 495 个"的假象。
    eg = providers.egress_name()
    for p in _providers():
        if not p.is_source:
            managers.append(_inventory_manager(p))
            continue
        entry, rows = _inventory_source(
            p, rank, used, eg=eg, live=live, timeout=timeout,
            include_state=include_state)
        models.extend(rows)
        provs.append(entry)
    states: dict[str, int] = {}
    if include_state:
        for m in models:
            k = m.get("state") or "unknown"
            states[k] = states.get(k, 0) + 1
    return {
        "generated_at": int(time.time()),
        "providers": provs,
        "managers": managers,
        "models": models,
        "totals": _inventory_totals(provs, managers, models, states),
    }


def _catalog_key_label(p: dict) -> str:
    return "免密钥" if p["keyless"] else ("有" if p["has_key"] else "**缺**")


def _catalog_kind(p: dict) -> str:
    if p["dynamic"]:
        return "动态反代"
    if p["name"] == "gateway":
        return "聚合器"
    if p.get("egress"):
        return f"目录（经 {p['egress']}）"
    return "直连"


def _catalog_provider_rows(inv: dict) -> list[str]:
    lines = []
    for p in inv.get("providers") or []:
        key = _catalog_key_label(p)
        kind = _catalog_kind(p)
        lines.append(
            f"| `{p['name']}` | `{p['base_url']}` | {p['priority']} | {key} | {kind} "
            f"| {p['declared']} | {p['live']} | {p['ranked']} | **{p['total']}** | {p['chat']} |")
    return lines


def _catalog_manager_lines(inv: dict) -> list[str]:
    lines: list[str] = []
    for m in inv.get("managers") or []:
        lines += ["", "**管理工具（不是模型来源，不计入上面的家数）：**", "",
                  "| 工具 | 地址 | 角色 | 暴露的模型数 |",
                  "|---|---|---|---|",
                  f"| `{m['name']}` | `{m['base_url']}` | {m['role']} | {m['models']} |"]
    return lines


def _catalog_state_lines(totals: dict) -> list[str]:
    st = (totals.get("states") or {})
    if not st:
        return []
    return ["", "状态分布（探活结论优先，其次排序表）："
            + "、".join(f"{k} {v}" for k, v in sorted(st.items(), key=lambda kv: -kv[1])), ""]


def _catalog_model_sections(inv: dict) -> list[str]:
    lines = ["## 二、各家模型完整列表", ""]
    for p in inv.get("providers") or []:
        names = [m["model"] for m in (inv.get("models") or [])
                 if m["provider"] == p["name"]]
        lines += [f"### `{p['name']}`（{len(names)} 个）", ""]
        if not names:
            lines += ["_这家现在列不出模型（没起、没密钥、或目录为空）。_", ""]
            continue
        buf = ""
        for m in names:
            if len(buf) + len(m) + 2 > 100:
                lines.append(buf.rstrip())
                buf = ""
            buf += m + "、"
        if buf:
            lines.append(buf.rstrip("、"))
        lines.append("")
    return lines


def render_markdown(inv: dict) -> str:
    """把 inventory() 渲染成人看的 Markdown（供应商总表 + 每家完整模型列表）。"""
    t = inv.get("totals") or {}
    lines = [
        "# 模型与供应商总清单",
        "",
        "> **自动生成**，不要手改。重新生成：",
        "> `python3 -m agent_stack.gateways.model.catalog inventory --markdown /tmp/model-inventory.md`",
        f"> 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(inv.get('generated_at') or 0))}",
        "",
        "## 一、供应商",
        "",
        f"共 **{t.get('providers', 0)}** 家模型来源、**{t.get('models', 0)}** 条模型记录，"
        f"其中 **{t.get('ranked', 0)}** 条已登记进排序表（能参与路由），"
        f"**{t.get('chat', 0)}** 条是 chat 模型。"
        f"挂牌价非 0 的 {t.get('paid', 0)} 条（**不是账单**，见 models.json 的 "
        f"`policy._note`；`free_only` 默认关）。",
        "",
        "| 供应商 | 地址 | 优先级 | 密钥 | 类型 | 声明 | 动态 | 已登记 | 合计 | chat |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    lines.extend(_catalog_provider_rows(inv))
    lines += [
        "",
        "> **「声明」和「live」不是一回事，别混：**",
        "> - **声明** = `providers.json` 里写死、**我们真的会路由**的模型名。",
        ">   nous 有 380 个模型，我们只声明了 6 个带 `:free` 的——另外 374 个要",
        ">   Nous 额度（付费），名字根本不会被路由。",
        "> - **live** = 对方 `/v1/models` 列出的全部名字（含我们没声明的）。",
        ">   列出来是为了**看得见**，不代表能用。",
        "> - **已登记** = 进了 `model-rank.json`，能参与选型。",
        "",
    ]
    lines.extend(_catalog_manager_lines(inv))
    lines.extend(_catalog_state_lines(t))
    lines.extend(_catalog_model_sections(inv))
    return "\n".join(lines) + "\n"


def save_inventory(path: str = "", markdown: bool = False, **kw) -> dict:
    """生成并保存清单。`markdown=True` 存 Markdown，否则存 JSON。"""
    inv = inventory(**kw)
    if not path:
        return inv
    text = render_markdown(inv) if markdown else json_dumps(inv)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8")
    return inv


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=1) + "\n"


def register(models, *, score: float = 0.0,
             provider: str = "gateway", source: str = "discovered") -> dict:
    """把发现的新模型登记进 `config/model-rank.json`。

    `models` 可以是 `["m1", "m2"]`（全部用 `provider`），也可以是
    `[{"model": "m1", "provider": "g4f"}, ...]`——`discover()` 的输出就是后者，
    直接喂进来即可。**跨供应商的模型必须带上各自的 provider**，
    否则 g4f 的 `gpt-4o` 会被登记成网关的 `gpt-4o`，那是两个不同的东西。

    **score 默认 0**：新模型没有可信的能力分，给 0 意味着它排在最后——
    只有在别处都没得用的时候才会被选中。这比"猜一个分数插到中间"安全：
    猜错了会让一个没验证过的模型顶掉已验证的强模型，而且不会让任何测试变红。

    登记之后 `probe` 会探它，探通了 `state` 变成 ok，人/`build-model-catalog.py`
    再给它打分，它才会往上升。**这个顺序不能反**：先能跑，再谈强不强。
    """
    from ...ports import JsonState
    # 必须写回**同一个**文件：`policy` 可能因为 AGENT_STACK_RANK 读的是别处
    # （worktree 测试、灰度表）。写死 config.CONFIG 会写到一个没人读的文件里，
    # 而且不会有任何报错。
    rp = policy._rank_path()
    store = JsonState(rp.parent)
    doc = store.read(rp.name, {}) or {}
    ents = doc.setdefault("entries", [])
    have = {(str(e.get("model") or ""), str(e.get("provider") or "gateway"))
            for e in ents}
    pairs: list[tuple[str, str]] = []
    for it in models or []:
        if isinstance(it, dict):
            pairs.append((str(it.get("model") or "").strip(),
                          str(it.get("provider") or provider)))
        else:
            pairs.append((str(it or "").strip(), provider))
    added = []
    for m, prov in pairs:
        if not m or (m, prov) in have:
            continue
        ents.append({
            "model": m, "provider": prov, "group": m,
            "score": float(score), "score_src": "unscored",
            "family": providers.family(m, prov),
            "tier": "", "alive": True, "state": "unlisted",
            "probed_at": "", "source": source,
        })
        have.add((m, prov))
        added.append({"model": m, "provider": prov})
    if added:
        doc["_stats"] = {**(doc.get("_stats") or {}),
                         "rank_entries": len(ents)}
        store.write(rp.name, doc)
        policy._rank_cache = None
    return {"added": added, "total": len(ents)}


def usage_report(window_s: float | None = None) -> dict:
    """谁在用、用了多少、成功率、失败原因。"""
    return {"summary": usage.summary(window_s),
            "by_model": usage.by_model(window_s),
            "by_agent": usage.by_agent(window_s)}


# ── CLI ──────────────────────────────────────────────────────
def _main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="agent_stack.gateways.model.catalog")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_st = sub.add_parser("status", help="谁在用 / 哪些可用 / 哪些过热")
    p_st.add_argument("--refresh", action="store_true",
                      help="先补探一小批过期条目（有界，最多十几秒）")
    sub.add_parser("usage", help="用量与成功率")
    p_sel = sub.add_parser("select", help="要一个模型")
    p_sel.add_argument("--tier", default="", choices=("",) + TIERS)
    p_sel.add_argument("--best", action="store_true")
    p_sel.add_argument("--exclude-family", action="append", default=[])
    p_sel.add_argument("--exclude-provider", action="append", default=[])
    p_sel.add_argument("--agent", default="")
    p_sel.add_argument("--no-hold", action="store_true")
    p_dis = sub.add_parser("discover", help="找出表里没有的模型")
    p_dis.add_argument("--probe", action="store_true", help="顺手探一遍，只留能 chat 的")
    p_dis.add_argument("--register", action="store_true", help="把探通的登记进表")
    p_dis.add_argument("--limit", type=int, default=0)
    p_dis.add_argument("--workers", type=int, default=6)
    p_dis.add_argument("--provider", action="append", default=[],
                       help="只扫这几家（可重复，默认全扫）")
    p_inv = sub.add_parser("inventory", help="全部供应商 + 全部模型的总清单")
    p_inv.add_argument("--write", default="", help="存到哪个文件（默认只打印统计）")
    p_inv.add_argument("--markdown", action="store_true", help="存 Markdown 而不是 JSON")
    p_inv.add_argument("--no-state", action="store_true", help="不查探活状态（快）")
    a = ap.parse_args(argv)

    if a.cmd == "status":
        print(json.dumps(status(refresh=a.refresh), ensure_ascii=False, indent=1))
    elif a.cmd == "usage":
        print(json.dumps(usage_report(), ensure_ascii=False, indent=1))
    elif a.cmd == "select":
        print(json.dumps(select({"tier": a.tier, "best": a.best,
                                 "exclude_families": a.exclude_family,
                                 "exclude_providers": a.exclude_provider,
                                 "agent": a.agent, "hold": not a.no_hold},
                                ), ensure_ascii=False, indent=1))
    elif a.cmd == "discover":
        d = discover(probe=a.probe, limit=a.limit, workers=a.workers,
                     only=(a.provider or None))
        if a.register and d.get("chat_capable"):
            d["registered"] = register(d["chat_capable"])
        d.pop("probed", None)
        print(json.dumps(d, ensure_ascii=False, indent=1))
    elif a.cmd == "inventory":
        inv = save_inventory(a.write, markdown=a.markdown,
                             include_state=not a.no_state)
        if a.write:
            print(f"已写入 {a.write}")
        print(json.dumps(inv["totals"], ensure_ascii=False, indent=1))
        for p in inv["providers"]:
            print(f"  {p['name']:9s} {p['base_url']:44s} 合计 {p['total']:4d}"
                  f"  已登记 {p['ranked']:4d}  chat {p['chat']:4d}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
