"""模型供给的自优化层 —— 从自己的调用经验里学"这家免费上游怎么喂才对"。

为什么要有这一层（用户设计原话的落点）
------------------------------------
"免费供应商通常有限速和限额，应该根据使用经验去优化模型供应，可以从
频次、质量等多角度正确分配，尽量不要短时间连续调用相同供应商的相同模型。"

policy（排序/租约/冷却）管的是"**谁现在能用**"；usage（calls.jsonl）记的是
"**每次调用发生了什么**"。中间缺的一环是：把 usage 的经验**学成规则**，
再喂回 policy 的排序——这样限速节奏、按任务类型的质量、供应商分散这些
"只有用过才知道"的事，变成系统自己长期调整的参数，而不是人拍脑袋写的常数。

学什么（全部来自 calls.jsonl，无新增埋点）：
  · **限速节奏**（per-model spacing）：对每个模型，看它 429 之前的那几次
    调用间隔——历史上"隔多久调一次没事、隔多久必撞"就是这家上游的真实
    规则，比网上抄的 RPM 表更贴近本机的并发形态。学出来存成
    `spacing_s`，policy 排序时对"刚刚用过、还没到间距"的模型压位。
  · **按任务类型的质量**（per (kind, model)）：同一个模型做 review 老失败、
    做 code 很稳，是常态——按 kind 记 24h 成功率，policy 排序时对本
    kind 低质量的模型压位。这是"根据请求连接适合的模型，而不是只推荐
    最高级的"的落地：档位决定候选池，kind 质量决定池内顺序。
  · **供应商突发**（per-provider burst）：同一家上游 60 秒内被打了多少次
    ——policy 排序时对突发高的供应商整体压位，让候选链自然在供应商之间
    轮转。
  · **问题记录**（problems）：按模型/供应商聚合的错误类目与最近失败事件
    ——"记录问题"不是记完就完，要能被查、被报告（nightly）、被学习。

谁在学：`due.py` 的 `supply_learn` 任务每 6 小时跑一次 `model-learn.py`；
policy 读取按文件签名缓存，学完下一轮生效，不需要重启。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import agent_stack.gateways.model.usage as usage

__all__ = ["learn", "status", "problems", "spacing_s", "last_use_s",
           "provider_burst", "kind_quality", "SUPPLY_FILE"]

# 配置路径唯一推导在 runtime.paths（手写 parents[4] 写错过一次落到
# src/config/，且不认 AGENT_STACK_ROOT：隔离环境里学出的供给规则会
# 写进真仓库）。SUPPLY_FILE 不在 import 时冻结：模块 __getattr__ 调用时
# 求值；外部显式赋值（测试/评测 overlay）即覆盖，删掉赋值恢复动态。
from agent_stack.runtime.paths import config_file as _config_file


def __getattr__(name: str):
    if name == "SUPPLY_FILE":
        return _config_file("model-supply.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# 学习窗口与兜底
LEARN_WINDOW_H = 72          # 限速节奏的学习窗口（跨昼夜才看得出节奏）
KIND_WINDOW_H = 24           # 按 kind 的质量窗口（模型状态会变，质量要看近期）
MIN_SAMPLES = 4              # 与 policy.MIN_RELI_SAMPLES 同一口径：样本太少不判
SPACING_FLOOR = 2.0          # 学出再小的间距也不小于 2s（防抖动）
SPACING_CEIL = 120.0         # 学出再大也不超过 2 分钟（那不如冷却，已另有一套）
SPACING_DEFAULT = 0.0        # 没学到节奏 = 不额外加间距（冷却/过热闸已有兜底）
PROVIDER_SOFT_BURST = 4      # 同供应商 60s 内第 5 次起开始压位（软，不硬拦）
PROVIDER_HARD_BURST = 12     # 突发压位封顶对应的次数

# 历史先验（网上公开的免费层限制，2026-11 检索）：本机没经验时用它们当
# spacing 初值；一旦自己的 429 经验学出来了，以自己的为准。
#   nvidia NIM ~40 RPM（≈1.5s）、groq ~6k tok/min（按次算 ≈2s）+日额度、
#   openrouter free ~20 RPM（3s）、mistral free 20 RPM（3s）。
# 这些数字不进代码逻辑之外的地方——它们只是"没经验时的起点"。
PROVIDER_PRIOR_SPACING = {
    "nvidia": 1.5, "groq": 2.5, "openrouter": 3.0, "mistral": 3.0,
}


def _supply_file() -> Path:
    env = os.environ.get("AGENT_STACK_SUPPLY_FILE")
    if env:
        return Path(env).expanduser()
    # 显式重绑 SUPPLY_FILE（赋值进模块命名空间）优先于动态推导。
    override = globals().get("SUPPLY_FILE")
    if override is not None:
        return Path(override)
    return _config_file("model-supply.json")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ── 学习 ────────────────────────────────────────────────────
def _bucket_rows(rows: list[dict]
                 ) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    by_model: dict[str, list[dict]] = {}
    by_provider: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("local"):
            # rateplan 出口闸拦下的行**没发上游**（见 `usage.record` 的
            # `local=True` 说明）——它的"间隔"不反映上游限速节奏，它的成败
            # 不反映模型质量。账本的口径是统一的：`usage._agg`、24h 额度、
            # 失败计数四处都跳过 local 行，这里跳过是唯一 consistent 的读法。
            # 混进来会把 spacing 学歪（闸拦得越勤，间隔越假），而 spacing
            # 是 policy 排序要消费的。闸自己的出账在 rateplan.status。
            continue
        m = str(r.get("model") or "")
        if not m:
            continue
        by_model.setdefault(m, []).append(r)
        by_provider.setdefault(str(r.get("prov") or "gateway"), []).append(r)
    return by_model, by_provider


def _learn_spacing(rs: list[dict]) -> tuple[float, int]:
    """① 限速节奏：429 前的间隔 vs 正常间隔；返回 (spacing, 429 间隔数)。"""
    gaps_pre429: list[float] = []
    gaps_clean: list[float] = []
    prev_ts = 0.0
    for r in rs:
        ts = float(r.get("ts") or 0)
        if prev_ts and ts > prev_ts:
            gap = ts - prev_ts
            if str(r.get("err") or "") == "HTTP 429":
                gaps_pre429.append(gap)
            elif r.get("ok"):
                gaps_clean.append(gap)
        prev_ts = ts
    spacing = SPACING_DEFAULT
    if gaps_pre429:
        # 429 前的间隔分位 × 1.15 = "再宽一点点就能不撞"的估计。
        # 一次 429 也学：下限 2s 兜住噪声，软压位不剔除——学错一次的
        # 代价是同档内多等几秒，学不到的代价是对着限速连撞。
        gaps = sorted(gaps_pre429)
        p60 = gaps[int(len(gaps) * 0.6)]
        spacing = min(SPACING_CEIL, max(SPACING_FLOOR, p60 * 1.15))
    elif gaps_clean and rs:
        # 没撞过 429 → 用供应商先验当保守起点（本机经验优先于网上抄表）
        prov = str((rs[-1].get("prov") or "gateway"))
        spacing = PROVIDER_PRIOR_SPACING.get(prov, SPACING_DEFAULT)
    return spacing, len(gaps_pre429)


def _learn_kinds(rs: list[dict], cut24: float) -> dict[str, dict]:
    """② 按 kind 的质量（近 24h）。"""
    kinds: dict[str, dict] = {}
    for r in rs:
        if float(r.get("ts") or 0) < cut24:
            continue
        k = str(r.get("kind") or "")
        if not k or r.get("probe"):
            continue
        e = kinds.setdefault(k, {"calls": 0, "ok": 0})
        e["calls"] += 1
        e["ok"] += 1 if r.get("ok") else 0
    for k, e in kinds.items():
        e["ok_rate"] = round(e["ok"] / e["calls"], 3) if e["calls"] else 0
    return kinds


def _learn_model_entry(rs: list[dict], cut24: float) -> dict:
    rs = sorted(rs, key=lambda x: float(x.get("ts") or 0))
    calls = len(rs)
    ok = sum(1 for r in rs if r.get("ok"))
    entry: dict = {
        "calls": calls, "ok": ok, "ok_rate": round(ok / calls, 3) if calls else 0,
    }
    spacing, gaps_429 = _learn_spacing(rs)
    entry["spacing_s"] = round(spacing, 2)
    entry["gaps_429"] = gaps_429
    kinds = _learn_kinds(rs, cut24)
    if kinds:
        entry["kinds"] = kinds
    return entry


def _learn_provider_entry(rs: list[dict]) -> dict:
    rs = sorted(rs, key=lambda x: float(x.get("ts") or 0))
    ok = sum(1 for r in rs if r.get("ok"))
    # 60s 滑窗突发峰值（本机实际打出来的密度，给 policy 的压位做分母）
    ts_list = [float(r.get("ts") or 0) for r in rs]
    burst = 0
    for i, ts in enumerate(ts_list):
        j = i
        while j < len(ts_list) and ts_list[j] - ts <= 60:
            j += 1
        burst = max(burst, j - i)
    return {"calls": len(rs),
            "ok_rate": round(ok / len(rs), 3) if rs else 0,
            "burst60_peak": burst}


def _write_supply(out: dict) -> str | None:
    """原子写 model-supply.json；失败返回错误文本。"""
    p = _supply_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:  # noqa: BLE001  # noqa: swallow（学完写不进：本轮白学，policy 用旧规则照常跑）
        return f"{type(exc).__name__}: {exc}"
    return None


def learn(window_h: float = LEARN_WINDOW_H) -> dict:
    """从 calls.jsonl 学一轮供给规则，写 config/model-supply.json。

    返回摘要（给 model-learn.py CLI 与 nightly report 用）。**只读账本、
    原子写结果**——学失败不影响任何调用路径（policy 读不到这份文件就是
    没有额外约束，冷却/过热/租约那些硬闸本来就在）。
    """
    rows = usage.rows(window_h * 3600.0)
    by_model, by_provider = _bucket_rows(rows)
    cut24 = time.time() - KIND_WINDOW_H * 3600
    models = {m: _learn_model_entry(rs, cut24)
              for m, rs in by_model.items()}
    providers = {p: _learn_provider_entry(rs)
                 for p, rs in by_provider.items()}
    out = {"_comment": "模型供给的自学习规则——由 due.py supply_learn 每 6h 重学，"
                       "policy 排序消费（间距/供应商分散/按 kind 质量）。手工改会被"
                       "下一轮学习覆盖；要改规则去改 supply.learn。",
           "updated_at": _now(), "window_h": window_h,
           "models": models, "providers": providers}
    err = _write_supply(out)
    if err:
        return {"ok": False, "error": err, "models": len(models)}
    return {"ok": True, "file": str(_supply_file()), "models": len(models),
            "providers": len(providers), "spacing_learned": sum(
                1 for v in models.values() if v.get("spacing_s", 0) > 0)}


# ── 消费（policy 排序用；按文件签名缓存，学完即生效）────────
_CACHE: dict[tuple, dict] = {}


def state() -> dict:
    p = _supply_file()
    try:
        st = p.stat()
        key = (str(p), st.st_mtime, st.st_size)
    except OSError:
        return {}
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    d = d if isinstance(d, dict) else {}
    _CACHE.clear()
    _CACHE[key] = d
    return d


def spacing_s(model: str) -> float:
    """这个模型两次调用之间建议隔多少秒（0 = 没学到节奏，不加间距）。"""
    e = (state().get("models") or {}).get(str(model or "")) or {}
    v = float(e.get("spacing_s") or 0)
    return min(SPACING_CEIL, max(0.0, v))


def last_use_s(model: str) -> float:
    """距这个模型上一次调用过了多少秒（从 usage 账本读，TTL 缓存）。"""
    rows = usage.rows(600.0)          # 最近 10 分钟足够判断"刚用过"
    for r in reversed(rows):
        if str(r.get("model") or "") == str(model or ""):
            return max(0.0, time.time() - float(r.get("ts") or 0))
    return 1e9


def provider_burst(provider: str, window_s: float = 60.0) -> int:
    """这家供应商最近 window_s 秒内被调了几次（含失败）。"""
    provider = str(provider or "gateway")
    return sum(1 for r in usage.rows(window_s)
               if str(r.get("prov") or "gateway") == provider)


def kind_quality(kind: str, model: str) -> tuple[float, int]:
    """(ok_rate, calls)：这个模型近 24h 在这类任务上的实测成功率。"""
    e = ((state().get("models") or {}).get(str(model or "")) or {})
    k = (e.get("kinds") or {}).get(str(kind or "")) or {}
    return float(k.get("ok_rate") or 0.0), int(k.get("calls") or 0)


_CALIBRATION_CACHE: dict = {"at": 0, "root": "", "models": {}}


def calibration_quality(model: str) -> dict:
    from agent_stack import config
    from agent_stack.ports import JsonState
    cache = _CALIBRATION_CACHE
    root = str(config.LIFE / "eval")
    if cache["root"] != root or time.time() - cache["at"] > 60:
        counts: dict[str, list[int]] = {}
        for row in JsonState(Path(root)).read_lines("checker-calibration.jsonl", limit=500):
            if float(row.get("at") or 0) < time.time() - 7 * 86400:
                continue
            count = counts.setdefault(str(row.get("model") or ""), [0, 0, 0, 0])
            for case in row.get("cases", []):
                if case.get("infra"):
                    continue
                if case.get("known_bad"):
                    count[0] += 1
                    count[1] += bool(case.get("caught"))
                else:
                    count[2] += 1
                    count[3] += bool(case.get("rejected"))
        cache.update(at=time.time(), root=root, models={
            m: {"samples": c[0] + c[2], "detection": c[1] / c[0] if c[0] else None,
                "false_reject": c[3] / c[2] if c[2] else None} for m, c in counts.items()})
    return cache["models"].get(model, {"samples": 0, "detection": None, "false_reject": None})


def _quality_delta(kind: str, model: str) -> float:
    """按本 kind 实测成功率给质量压位（负补偿封顶 2 位）；样本不足/中性为 0。"""
    if not kind:
        return 0.0
    ok, calls = kind_quality(kind, model)
    if calls < MIN_SAMPLES:
        return 0.0
    if ok < 0.4:
        return 15.0
    if ok < 0.6:
        return (0.6 - ok) * 10.0
    if ok >= 0.8:
        return -min(2.0, (ok - 0.8) * 8.0)
    return 0.0


def _calibration_delta(model: str) -> float:
    """终审类校准：误拒率/漏检率超阈值各加 4 位，样本不足为 0。"""
    calibrated = calibration_quality(model)
    if calibrated["samples"] < 20:
        return 0.0
    delta = 0.0
    false_reject = calibrated["false_reject"]
    if false_reject is not None and false_reject > 0.5:
        delta += 4.0
    detection = calibrated["detection"]
    if detection is not None and detection < 0.5:
        delta += 4.0
    return delta


def _penalty(model: str, provider: str, kind: str,
             last_use: dict[str, float] | None = None,
             bursts: dict[str, int] | None = None) -> float:
    """排序压位值。四股力：模型间距、供应商突发、按 kind 的质量、分散基线。

    **kind 感知**（2026-11-06 修正）：
    · `review`/`final`/`life` 判据质量最重要——间距/分散压位减为 1/3、
      去掉 recency 基线，让高 rank 模型优先被终审选中。
    · `code`/`research`/`ops` 执行类——保持激进的分散（20.0 间距+15 低质量
      硬压+3 recency 基线），最大化免费额度的利用率。

    `last_use` / `bursts` 是**一轮排序内共享的预计算表**。原来每条候选都调
    `last_use_s`（每次扫描并复制最近 10 分钟账本）和 `provider_burst`（再扫
    一遍 60 秒账本），339 条候选实测 0.97s——这是树莓派上选型慢的主要来源
    之一。`order_penalty` 现在只读一次账本、建两张小表后传进来。单独调用
    时省略这两个参数，行为与原来完全一致。
    """
    if last_use is not None:
        since = last_use.get(model, 1e9)
    else:
        since = last_use_s(model)
    # 审查类调用：质量优先于分散
    is_review = kind in ("review", "final", "life")
    # 分散系数：执行类 1.0（全量），审查类 0.3（只轻微压，不遮高rank）
    spread_k = 0.3 if is_review else 1.0
    # recency 基线：执行类有 3.0 的"刚用过就换"基线，审查类没有
    recency_baseline = 0.0 if is_review else 3.0

    pen = 0.0
    sp = spacing_s(model)
    if sp > 0 and since < sp:
        cap = 20.0 * spread_k
        pen += min(cap, (sp - since) / max(sp, 1.0) * cap)
    if since < 30:
        pen += recency_baseline
    burst = (bursts.get(provider, 0) if bursts is not None
             else provider_burst(provider))
    if burst > PROVIDER_SOFT_BURST:
        pen += min(8.0 * spread_k, (burst - PROVIDER_SOFT_BURST) * 1.2 * spread_k)
    # 质量硬压/补偿：<40% 成功率的臂无论什么 kind 都该被跳过；
    # 正向补偿把"本 kind 实测很稳"的部分还给排序（负压封顶 2 位）。
    pen += _quality_delta(kind, model)
    if is_review:
        # 终审类额外看误拒率/漏检率（样本足够才计）。
        pen += _calibration_delta(model)
    return max(-2.0, pen)


def order_penalty(rows: list[dict], kind: str = "") -> list[dict]:
    """给 policy._order 用的稳定压位：返回重排后的 rows。

    与 `_by_latency` 同一写法：penalty 只是排序键，大没有副作用、不剔除
    任何条目——所有硬闸（冷却/过热/租约/配额）都已经在更前面生效。
    """
    if not rows:
        return rows
    try:
        now = time.time()
        # 两张表都只读一次账本：模型 → 距上次调用秒数（取最新一条），
        # 供应商 → 最近 60s 调用数。与 last_use_s/provider_burst 同口径。
        last: dict[str, float] = {}
        for r in reversed(usage.rows(600.0)):
            m = str(r.get("model") or "")
            if m and m not in last:
                last[m] = max(0.0, now - float(r.get("ts") or 0))
        bursts: dict[str, int] = {}
        for r in usage.rows(60.0):
            p = str(r.get("prov") or "gateway")
            bursts[p] = bursts.get(p, 0) + 1
        scored = []
        for i, row in enumerate(rows):
            pen = _penalty(str(row.get("model") or ""),
                           str(row.get("provider") or row.get("prov")
                               or "gateway"), kind,
                           last_use=last, bursts=bursts)
            scored.append((i + pen, i, row))
        scored.sort(key=lambda t: (t[0], t[1]))
        return [r for _, _, r in scored]
    except Exception:  # noqa: BLE001  # noqa: swallow（供给层任何意外都不许影响选型主路径：少压一位，闸还在）
        return rows


# ── 问题记录与报告 ──────────────────────────────────────────
def problems(window_h: float = 24) -> dict:
    """"问题记录"的聚合面：谁在什么错上失败了多少次。给 nightly 与 CLI。"""
    cut = time.time() - window_h * 3600
    per_model: dict[str, dict[str, int]] = {}
    per_provider: dict[str, dict[str, int]] = {}
    recent: list[dict] = []
    for r in usage.rows(window_h * 3600.0):
        if r.get("ok") or r.get("probe"):
            continue
        m, p, e = (str(r.get("model") or "?"), str(r.get("prov") or "gateway"),
                   str(r.get("err") or "?"))
        per_model.setdefault(m, {}).setdefault(e, 0)
        per_model[m][e] += 1
        per_provider.setdefault(p, {}).setdefault(e, 0)
        per_provider[p][e] += 1
        if float(r.get("ts") or 0) >= cut:
            recent.append({"model": m, "provider": p, "err": e,
                           "agent": str(r.get("agent") or ""),
                           "kind": str(r.get("kind") or "")})
    return {"window_h": window_h, "by_model": per_model,
            "by_provider": per_provider,
            "recent": recent[-12:]}


def status() -> dict:
    """一页供给状态：学到的规则 + 当前问题。CLI/nightly/控制台共用。"""
    st = state()
    top = sorted((st.get("models") or {}).items(),
                 key=lambda kv: -int(kv[1].get("calls") or 0))[:12]
    return {
        "updated_at": st.get("updated_at", ""),
        "models_learned": len(st.get("models") or {}),
        "spacing": {m: v.get("spacing_s") for m, v in top},
        "kinds": {m: v.get("kinds") for m, v in top
                  if v.get("kinds")},
        "problems": problems(24),
    }


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="model-supply", description="模型供给的自学习层")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["learn", "status", "problems"])
    ap.add_argument("--window-h", type=float, default=0.0,
                    help="覆盖学习/查询窗口（小时）")
    a = ap.parse_args(argv)
    if a.cmd == "learn":
        print(json.dumps(learn(a.window_h or LEARN_WINDOW_H), ensure_ascii=False))
        return 0
    if a.cmd == "problems":
        print(json.dumps(problems(a.window_h or 24), ensure_ascii=False,
                         indent=1))
        return 0
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
