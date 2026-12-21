"""校准自动调阈 —— attempt 账本证据驱动、严格有界的阈值自调。

此前 recommend() 只是建议（且接线读错了键，等于死代码）。自进化
要求闭环：证据 → 调整 → 留痕 → 可回滚。本模块是唯一调整入口，
四道硬闸防失控：

1. **样本门槛**：对比组各 ``MIN_N`` 条以上才动；证据不足 = 不调，
   不是按噪声调。
2. **幅度上限**：单次步长与绝对区间双封顶（``BOUNDS``/``STEP``），
   阈值永远在设计区间内，调不飞。
3. **变更留痕**：每次调整 append 到状态 ``history``（旧值/新值/
   样本数/理由/账本指纹）；无变化也记 ``checked`` 结论。
4. **可回滚**：:func:`rollback` 回到任一历史版本并留痕；状态文件
   损坏 = 回落默认值 + 显式标注，绝不带着坏阈值跑。

调整对象（委派/调度阈值）：
- ``delegation_net_threshold``：委派净收益门槛。拆分形状（fanout/
  tree/pipeline/tournament）成功率显著优于 solo → 降门槛（更愿意
  拆）；显著劣于 → 升门槛（更保守）。
- ``fanout_min_slices``：fanout 独立切片下限，与上同向微调。
- ``scheduling_downstream_weight``：调度下游解锁权重。返工率高
  说明阻塞多 → 升权重（先做解锁者）；返工率低 → 向默认回归。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

__all__ = ["DEFAULTS", "BOUNDS", "MIN_N", "current", "tune", "rollback",
           "state_path", "reconciliation_summary"]

DEFAULTS = {
    "delegation_net_threshold": 0.02,
    "fanout_min_slices": 0.65,
    "scheduling_downstream_weight": 10.0,
}
BOUNDS = {
    "delegation_net_threshold": (0.0, 0.10),
    "fanout_min_slices": (0.50, 0.85),
    "scheduling_downstream_weight": (5.0, 20.0),
}
STEP = {
    "delegation_net_threshold": 0.01,
    "fanout_min_slices": 0.03,
    "scheduling_downstream_weight": 1.0,
}
MIN_N = 20
_SPLIT_SHAPES = ("fanout", "tree", "pipeline", "tournament")
# 成功率差小于此视为无信号：不为噪声调阈。
_SIGNAL = 0.10


def state_path() -> Path:
    raw = os.environ.get("AGENT_STACK_CALIBRATION", "").strip()
    if raw:
        return Path(raw).expanduser()
    from agent_stack.runtime.paths import life_dir
    return life_dir() / "calibration.json"


def _clamp(key: str, value: float) -> float:
    lo, hi = BOUNDS[key]
    return round(min(hi, max(lo, float(value))), 4)


def _load(path: Path | None = None) -> tuple[dict, str]:
    """(state, note)。坏文件回落默认并标注，不抛不猜。"""
    path = path or state_path()
    state = {"version": 0, "values": dict(DEFAULTS), "history": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:  # noqa: swallow（首次运行无状态文件=默认值，非异常）
        return state, "default:no-state"
    except (OSError, ValueError) as exc:  # noqa: swallow（坏状态回落默认，note 显式标注）
        return state, f"default:corrupt-state:{type(exc).__name__}"
    if not isinstance(raw, dict) or not isinstance(raw.get("values"), dict):
        return state, "default:corrupt-state:shape"
    values = dict(DEFAULTS)
    for key in DEFAULTS:
        try:
            values[key] = _clamp(key, float(raw["values"].get(
                key, DEFAULTS[key])))
        except (TypeError, ValueError):  # noqa: swallow（单键坏值回落该键默认，其余保留）
            values[key] = DEFAULTS[key]
    state = {"version": int(raw.get("version") or 0), "values": values,
             "history": list(raw.get("history") or [])[-50:]}
    return state, "loaded"


def current(path: Path | None = None) -> dict:
    """当前生效阈值（消费者读这个；坏状态自动回落默认）。"""
    state, _note = _load(path)
    return dict(state["values"])


def _save(state: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def _shape_stats(rows: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {"solo": [], "split": []}
    for row in rows or []:
        if not isinstance(row, dict) \
                or row.get("record_kind") == "reconciliation":
            continue  # 对账汇总行计入会与 attempt 行双计
        shape = str(row.get("shape") or "")
        if shape == "solo" or shape == "scout_solo":
            groups["solo"].append(row)
        elif shape in _SPLIT_SHAPES:
            groups["split"].append(row)
    out = {}
    for name, items in groups.items():
        n = len(items)
        ok = sum(1 for r in items if r.get("outcome") == "completed"
                 or r.get("verdict") in ("pass", "accept"))
        tokens = [float(r.get("tokens_in") or 0)
                  + float(r.get("tokens_out") or 0) for r in items]
        known = [t for t in tokens if t > 0]
        out[name] = {
            "n": n, "success_rate": (ok / n) if n else None,
            # 成本归一：只比成功率会奖励烧钱的拆分。无成本数据记
            # None（未知不写 0），调阈时不拿它当证据。
            "tokens_per_success": (round(sum(known) / ok, 1)
                                   if known and ok else None),
            "cost_coverage": round(len(known) / n, 4) if n else None,
        }
    return out


def _fingerprint(rows: list[dict]) -> str:
    blob = json.dumps(
        [[r.get("shape"), r.get("outcome"), r.get("verdict")]
         for r in (rows or []) if isinstance(r, dict)],
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def tune(rows: list[dict], *, path: Path | None = None,
         min_n: int = MIN_N, now: float | None = None) -> dict:
    """按账本证据有界调阈。返回 {changed, values, changes, reason,...}。

    同一账本指纹重复 tune 不重复调整（防同一批证据推多次）。
    """
    path = path or state_path()
    state, note = _load(path)
    values = dict(state["values"])
    stats = _shape_stats(rows)
    fp = _fingerprint(rows)
    history = list(state["history"])
    if history and history[-1].get("fingerprint") == fp \
            and history[-1].get("kind") == "tune":
        return {"changed": False, "values": values, "changes": {},
                "reason": "同一账本指纹已调过，不重复调整",
                "stats": stats, "version": state["version"],
                "state_note": note}
    changes: dict[str, dict] = {}
    reasons: list[str] = []
    solo, split = stats["solo"], stats["split"]
    if solo["n"] >= min_n and split["n"] >= min_n:
        diff = split["success_rate"] - solo["success_rate"]
        # 成本护栏：拆分成功率更高但每成功成本 > solo 的 1.5 倍时
        # 不降门槛——那是烧钱买成功率，不是分解更高效。
        cost_block = (
            diff > 0
            and split.get("tokens_per_success")
            and solo.get("tokens_per_success")
            and split["tokens_per_success"]
            > 1.5 * solo["tokens_per_success"])
        if cost_block:
            reasons.append(
                f"拆分成功率差 {diff:+.2f} 但每成功成本 "
                f"{split['tokens_per_success']:.0f} > solo "
                f"{solo['tokens_per_success']:.0f} 的 1.5 倍，不降门槛")
        elif abs(diff) >= _SIGNAL:
            direction = -1 if diff > 0 else 1  # 拆分更好→降门槛
            for key in ("delegation_net_threshold", "fanout_min_slices"):
                new = _clamp(key, values[key] + direction * STEP[key])
                if new != values[key]:
                    changes[key] = {"from": values[key], "to": new}
                    values[key] = new
            reasons.append(
                f"拆分成功率 {split['success_rate']:.2f}(n={split['n']}) "
                f"vs solo {solo['success_rate']:.2f}(n={solo['n']})，"
                f"差 {diff:+.2f} → 委派门槛{'降' if diff > 0 else '升'}")
        else:
            reasons.append(
                f"拆分/solo 成功率差 {diff:+.2f} 小于信号阈 {_SIGNAL}，不调")
    else:
        reasons.append(
            f"样本不足（solo n={solo['n']}，split n={split['n']}，"
            f"门槛各 {min_n}），不调")
    # 调度权重：返工率信号（全部行）。
    # checker 实际词表 accept/revise/reject/abandon 与旧 pass/rework/
    # fail 统一映射；此前只认旧词表，rework_rate 恒 0、调度权重
    # 只能单向回归（校准三处断链之一）。
    _verdict_map = {"pass": "pass", "accept": "pass",
                    "rework": "rework", "revise": "rework",
                    "reject": "rework", "fail": "fail",
                    "abandon": "fail"}
    judged = [_verdict_map[str(r.get("verdict") or "")]
              for r in (rows or []) if isinstance(r, dict)
              and str(r.get("verdict") or "") in _verdict_map]
    if len(judged) >= min_n:
        rework_rate = sum(1 for v in judged
                          if v == "rework") / len(judged)
        key = "scheduling_downstream_weight"
        if rework_rate >= 0.30:
            new = _clamp(key, values[key] + STEP[key])
            why = f"返工率 {rework_rate:.2f}≥0.30，先做解锁者"
        elif rework_rate <= 0.10 and values[key] > DEFAULTS[key]:
            new = _clamp(key, values[key] - STEP[key])
            why = f"返工率 {rework_rate:.2f}≤0.10，权重向默认回归"
        else:
            new, why = values[key], ""
        if new != values[key]:
            changes[key] = {"from": values[key], "to": new}
            values[key] = new
            reasons.append(why)
    entry = {"kind": "tune", "at": int(now or time.time()),
             "fingerprint": fp, "changes": changes,
             "reason": "；".join(reasons), "stats": stats,
             "values": dict(values)}
    history.append(entry)
    new_state = {"version": state["version"] + 1, "values": values,
                 "history": history[-50:]}
    try:
        _save(new_state, path)
        persisted = True
    except OSError as exc:  # noqa: swallow（落盘失败如实标注 persisted=False，内存值仍返回）
        persisted = False
        reasons.append(f"状态落盘失败：{exc}")
    return {"changed": bool(changes), "values": values,
            "changes": changes, "reason": "；".join(reasons),
            "stats": stats, "version": new_state["version"],
            "persisted": persisted, "state_note": note}


def rollback(*, path: Path | None = None, steps: int = 1,
             now: float | None = None) -> dict:
    """回滚到 ``steps`` 次调整前的阈值，并留痕（回滚本身也可追溯）。"""
    path = path or state_path()
    state, note = _load(path)
    history = list(state["history"])
    tunes = [h for h in history if h.get("kind") in ("tune", "rollback")]
    if len(tunes) <= max(1, int(steps)):
        values = dict(DEFAULTS)
        target = "defaults"
    else:
        values = dict(tunes[-1 - max(1, int(steps))].get("values")
                      or DEFAULTS)
        target = f"history[-{1 + max(1, int(steps))}]"
    values = {k: _clamp(k, values.get(k, DEFAULTS[k])) for k in DEFAULTS}
    entry = {"kind": "rollback", "at": int(now or time.time()),
             "fingerprint": "", "changes": {
                 k: {"from": state["values"][k], "to": values[k]}
                 for k in DEFAULTS if state["values"][k] != values[k]},
             "reason": f"回滚 {steps} 步 → {target}",
             "values": dict(values)}
    history.append(entry)
    new_state = {"version": state["version"] + 1, "values": values,
                 "history": history[-50:]}
    _save(new_state, path)
    return {"changed": bool(entry["changes"]), "values": values,
            "changes": entry["changes"], "reason": entry["reason"],
            "version": new_state["version"], "state_note": note}


def _pearson(xs: list[float], ys: list[float]):
    """Pearson 相关；样本<3 或零方差返回 None（不编造相关性）。"""
    n = len(xs)
    if n < 3 or n != len(ys):
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return None
    return round(cov / (vx * vy) ** 0.5, 4)


def reconciliation_summary(rows: list[dict], *,
                           min_n: int = MIN_N) -> dict:
    """预测 vs 实际只读汇总（按 shape）；n<min_n 只报告不调权重。

    消费 record_kind=reconciliation 行：预测误差（estimate_ratio=
    实际/预测 tokens）、评分/net 与成败相关性、每成功成本。
    本函数永不写状态——调权重须另走 tune 的样本/步长/留痕纪律，
    且对账样本达标前权重保持未校准标注。
    """
    groups: dict[str, list[dict]] = {}
    for row in rows or []:
        if not isinstance(row, dict) \
                or row.get("record_kind") != "reconciliation":
            continue
        groups.setdefault(str(row.get("shape") or "unknown"),
                          []).append(row)
    out = {}
    for shape, items in sorted(groups.items()):
        n = len(items)
        ok = sum(1 for r in items if r.get("outcome") == "completed")
        ratios = [float(r["estimate_ratio"]) for r in items
                  if isinstance(r.get("estimate_ratio"), (int, float))]
        scores = [(float(r["predicted_score"]),
                   1.0 if r.get("outcome") == "completed" else 0.0)
                  for r in items
                  if isinstance(r.get("predicted_score"), (int, float))]
        nets = [(float(r["predicted_net"]),
                 1.0 if r.get("outcome") == "completed" else 0.0)
                for r in items
                if isinstance(r.get("predicted_net"), (int, float))]
        actual = [float(r.get("actual_tokens") or 0) for r in items]
        known = [a for a in actual if a > 0]
        out[shape] = {
            "n": n,
            "success_rate": round(ok / n, 4) if n else None,
            "mean_estimate_ratio": (round(sum(ratios) / len(ratios), 4)
                                    if ratios else None),
            "estimate_coverage": round(len(ratios) / n, 4) if n else None,
            "score_success_corr": _pearson(
                [x for x, _ in scores], [y for _, y in scores]),
            "net_success_corr": _pearson(
                [x for x, _ in nets], [y for _, y in nets]),
            "tokens_per_success": (round(sum(known) / ok, 1)
                                   if known and ok else None),
            "enough": n >= min_n,
        }
    total = sum(v["n"] for v in out.values())
    return {
        "shapes": out, "total": total, "min_n": min_n,
        "weights_adjustable": any(v["enough"] for v in out.values()),
        "note": ("对账样本达标组可走 tune 纪律调权重"
                 if any(v["enough"] for v in out.values())
                 else f"对账样本不足（各组需 ≥{min_n}），只报告不调权重"),
    }
