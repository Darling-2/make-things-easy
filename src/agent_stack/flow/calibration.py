"""整合裁决（calibration 留一套）：调阈核心取自进化线（文件锁、
调后评估自动回滚、z 检验、status），capability 线的成本护栏
（1.5 倍）与对账只读汇总并入同一模块，不再有第二套调阈逻辑。

校准自动调阈 —— attempt 账本证据驱动、严格有界的阈值自调。

此前 recommend() 只是建议（且接线读错了键，等于死代码）。自进化
要求闭环：证据 → 调整 → 留痕 → 可回滚。本模块是唯一调整入口，
硬闸防失控：

1. **样本门槛**：对比组各 ``MIN_N`` 条以上才动；证据不足 = 不调，
   不是按噪声调。
2. **显著性**：成功率差除了过信号阈，还要过两比例 z 检验的
   最低线——n=20 时 10 个百分点的差大概率是噪声，不为噪声调阈。
3. **成本意识**：拆分成功率更高但每成功 token 成本翻倍以上，
   不降门槛——贵出来的成功不是委派经济学的胜利。
4. **幅度上限**：单次步长与绝对区间双封顶（``BOUNDS``/``STEP``），
   阈值永远在设计区间内，调不飞。
5. **同一证据只调一次**：账本指纹与**全部历史**比对（此前只比
   最后一条，两个 topic 交替调用同一批证据能反复推阈值）。
6. **调后评估与自动回滚**：每次调整记录基线（成功率/返工率）；
   调整后新 attempt 攒够样本后自动评估，显著变差就自动回滚到
   调前值并留痕——自调必须能证明自己没调坏，证明不了就退回去。
7. **变更留痕 + 可回滚**：每次调整 append 到状态 ``history``；
   状态文件损坏 = 回落默认值 + 显式标注，绝不带着坏阈值跑。
   状态读写带文件锁，多 topic 并发判定不会互相覆盖。

调整对象（委派/调度阈值）：
- ``delegation_net_threshold``：委派净收益门槛。拆分形状（fanout/
  tree/pipeline/tournament）成功率显著优于 solo → 降门槛（更愿意
  拆）；显著劣于 → 升门槛（更保守）。
- ``fanout_min_slices``：fanout 独立切片下限，与上同向微调。
- ``scheduling_downstream_weight``：调度下游解锁权重。返工率高
  说明阻塞多 → 升权重（先做解锁者）；返工率低 → 向默认回归。

证据来源：manager 体检时喂**全 topic** attempt 账本（全局证据）；
quad 判定路径喂单 topic 账本做即时微调。两者同一入口、同一
指纹去重，不会重复消费同一批证据。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path

__all__ = ["DEFAULTS", "BOUNDS", "MIN_N", "current", "tune", "rollback",
           "state_path", "status", "reconciliation_summary"]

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
# 两比例 z 检验最低线（约 84% 单侧置信）：与 _SIGNAL 双闸。
_MIN_Z = 1.0
# 拆分每成功 token 成本超过 solo 此倍数，成功率优势不算数。
_MAX_COST_RATIO = 1.5  # 整合裁决取严：capability 线 1.5 倍护栏
# 调后评估：新 attempt 至少这么多才判调好/调坏。
EVAL_MIN_N = 40
# 调后变差判定：成功率跌幅或返工率涨幅超过此值 → 自动回滚。
_EVAL_DEGRADE = 0.15


def state_path() -> Path:
    raw = os.environ.get("AGENT_STACK_CALIBRATION", "").strip()
    if raw:
        return Path(raw).expanduser()
    from agent_stack.runtime.paths import life_dir
    return life_dir() / "calibration.json"


def _clamp(key: str, value: float) -> float:
    lo, hi = BOUNDS[key]
    return round(min(hi, max(lo, float(value))), 4)


@contextmanager
def _locked(path: Path):
    """状态文件锁：并发 tune/rollback 串行化，防互相覆盖。"""
    try:
        from agent_stack.ports import filelock as FILELOCK
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path.with_suffix(path.suffix + ".lock"), "a+")
    except OSError:  # noqa: swallow（锁文件建不出时退化为无锁，状态原子写仍在）
        yield
        return
    try:
        FILELOCK.lock(fh)
        try:
            yield
        finally:
            FILELOCK.unlock(fh)
    finally:
        fh.close()


def _load(path: Path | None = None) -> tuple[dict, str]:
    """(state, note)。坏文件回落默认并标注，不抛不猜。"""
    path = path or state_path()
    state = {"version": 0, "values": dict(DEFAULTS), "history": [],
             "pending_evaluation": None}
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
    pending = raw.get("pending_evaluation")
    state = {"version": int(raw.get("version") or 0), "values": values,
             "history": list(raw.get("history") or [])[-50:],
             "pending_evaluation": pending if isinstance(pending, dict)
             else None}
    return state, "loaded"


def current(path: Path | None = None) -> dict:
    """当前生效阈值（消费者读这个；坏状态自动回落默认）。"""
    state, _note = _load(path)
    return dict(state["values"])


def status(path: Path | None = None) -> dict:
    """给 CLI/控制台的一页校准状态。"""
    state, note = _load(path)
    return {"values": state["values"], "defaults": dict(DEFAULTS),
            "bounds": {k: list(v) for k, v in BOUNDS.items()},
            "version": state["version"], "state_note": note,
            "pending_evaluation": state.get("pending_evaluation"),
            "history_tail": state["history"][-5:]}


def _save(state: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def _is_success(row: dict) -> bool:
    return (row.get("outcome") == "completed"
            or row.get("verdict") in ("pass", "accept"))


def _shape_stats(rows: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {"solo": [], "split": []}
    for row in rows or []:
        if not isinstance(row, dict) \
                or row.get("record_kind") == "reconciliation":
            continue  # 对账汇总行计入会与 attempt 行双计
        shape = str(row.get("shape") or "")
        if shape in ("solo", "scout_solo"):
            groups["solo"].append(row)
        elif shape in _SPLIT_SHAPES:
            groups["split"].append(row)
    out = {}
    for name, items in groups.items():
        n = len(items)
        ok = sum(1 for r in items if _is_success(r))
        per_row = [float(r.get("tokens_in") or 0)
                   + float(r.get("tokens_out") or 0) for r in items]
        known = [t for t in per_row if t > 0]
        tokens = int(sum(per_row))
        out[name] = {
            "n": n, "success": ok,
            "success_rate": (ok / n) if n else None,
            "tokens": tokens,
            # 成本归一：无成本数据记 None（未知不写 0），不拿它当证据。
            "tokens_per_success": (round(sum(known) / ok, 1)
                                   if known and ok else None),
            "cost_coverage": round(len(known) / n, 4) if n else None,
        }
    return out


def _overall(rows: list[dict]) -> dict:
    # checker 词表两套并存：pass/accept=成功，rework/revise=返工
    # （capability 线钉住：只认 rework 时返工率恒 0、调度权重不调）。
    judged = [r for r in (rows or []) if isinstance(r, dict)
              and r.get("verdict") in ("pass", "accept", "rework",
                                       "revise", "fail", "reject")]
    n = len(judged)
    return {
        "n": n,
        "success_rate": (sum(1 for r in judged
                             if r["verdict"] in ("pass", "accept"))
                         / n) if n else None,
        "rework_rate": (sum(1 for r in judged
                            if r["verdict"] in ("rework", "revise"))
                        / n) if n else None,
    }


def _two_proportion_z(a_ok: int, a_n: int, b_ok: int, b_n: int) -> float:
    if not a_n or not b_n:
        return 0.0
    pa, pb = a_ok / a_n, b_ok / b_n
    pooled = (a_ok + b_ok) / (a_n + b_n)
    se = math.sqrt(pooled * (1 - pooled) * (1 / a_n + 1 / b_n))
    return abs(pa - pb) / se if se > 0 else 0.0


def _fingerprint(rows: list[dict]) -> str:
    blob = json.dumps(
        sorted([str(r.get("topic") or ""), str(r.get("unit_id") or ""),
                str(r.get("shape") or ""), str(r.get("outcome") or ""),
                str(r.get("verdict") or "")]
               for r in (rows or []) if isinstance(r, dict)),
        ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _evaluate_pending(state: dict, rows: list[dict],
                      now_ts: float) -> dict | None:
    """调后评估。返回评估结论 dict（可能触发自动回滚改 state），
    样本不足返回 None（继续等，不提前下结论）。"""
    pending = state.get("pending_evaluation")
    if not pending:
        return None
    tuned_at = float(pending.get("at") or 0)
    fresh = [r for r in (rows or []) if isinstance(r, dict)
             and float(r.get("ts") or 0) > tuned_at]
    after = _overall(fresh)
    if after["n"] < EVAL_MIN_N:
        return None
    baseline = pending.get("baseline") or {}
    base_sr = baseline.get("success_rate")
    base_rw = baseline.get("rework_rate")
    degraded = (
        (base_sr is not None and after["success_rate"] is not None
         and base_sr - after["success_rate"] >= _EVAL_DEGRADE)
        or (base_rw is not None and after["rework_rate"] is not None
            and after["rework_rate"] - base_rw >= _EVAL_DEGRADE))
    state["pending_evaluation"] = None
    if not degraded:
        entry = {"kind": "evaluation_passed", "at": int(now_ts),
                 "fingerprint": "", "changes": {},
                 "reason": (f"调后评估通过：新样本 n={after['n']} "
                            f"成功率 {after['success_rate']} "
                            f"返工率 {after['rework_rate']}（基线 "
                            f"{base_sr}/{base_rw}）"),
                 "values": dict(state["values"])}
        state["history"] = (state["history"] + [entry])[-50:]
        return {"verdict": "passed", "after": after, "baseline": baseline}
    before = pending.get("values_before") or dict(DEFAULTS)
    restored = {k: _clamp(k, before.get(k, DEFAULTS[k])) for k in DEFAULTS}
    entry = {"kind": "auto_rollback", "at": int(now_ts),
             "fingerprint": "",
             "changes": {k: {"from": state["values"][k], "to": restored[k]}
                         for k in DEFAULTS
                         if state["values"][k] != restored[k]},
             "reason": (f"调后评估变差自动回滚：新样本 n={after['n']} "
                        f"成功率 {after['success_rate']}（基线 {base_sr}）"
                        f"返工率 {after['rework_rate']}（基线 {base_rw}）"),
             "values": dict(restored)}
    state["values"] = restored
    state["history"] = (state["history"] + [entry])[-50:]
    return {"verdict": "auto_rollback", "after": after,
            "baseline": baseline, "changes": entry["changes"]}


def tune(rows: list[dict], *, path: Path | None = None,
         min_n: int = MIN_N, now: float | None = None) -> dict:
    """按账本证据有界调阈。返回 {changed, values, changes, reason,...}。

    同一账本指纹（与全部历史比对）重复 tune 不重复调整；调后
    评估在每次 tune 时先跑，变差自动回滚且本轮不再叠加新调整。
    """
    path = path or state_path()
    now_ts = float(now if now is not None else time.time())
    with _locked(path):
        state, note = _load(path)
        values = dict(state["values"])
        stats = _shape_stats(rows)
        fp = _fingerprint(rows)
        history = list(state["history"])
        evaluation = _evaluate_pending(state, rows, now_ts)
        if evaluation:
            state["version"] += 1
            try:
                _save(state, path)
                persisted = True
            except OSError:  # noqa: swallow（落盘失败如实标注，内存结论仍返回）
                persisted = False
            return {"changed": evaluation["verdict"] == "auto_rollback",
                    "values": dict(state["values"]),
                    "changes": evaluation.get("changes") or {},
                    "reason": f"调后评估：{evaluation['verdict']}",
                    "evaluation": evaluation, "stats": stats,
                    "version": state["version"], "persisted": persisted,
                    "state_note": note}
        if any(h.get("fingerprint") == fp and h.get("kind") == "tune"
               for h in history):
            return {"changed": False, "values": values, "changes": {},
                    "reason": "同一账本指纹已调过，不重复调整",
                    "stats": stats, "version": state["version"],
                    "state_note": note}
        changes: dict[str, dict] = {}
        reasons: list[str] = []
        solo, split = stats["solo"], stats["split"]
        if solo["n"] >= min_n and split["n"] >= min_n:
            diff = split["success_rate"] - solo["success_rate"]
            z = _two_proportion_z(split["success"], split["n"],
                                  solo["success"], solo["n"])
            cost_ratio = None
            if solo["tokens_per_success"] and split["tokens_per_success"]:
                cost_ratio = (split["tokens_per_success"]
                              / solo["tokens_per_success"])
            if abs(diff) < _SIGNAL:
                reasons.append(
                    f"拆分/solo 成功率差 {diff:+.2f} 小于信号阈 "
                    f"{_SIGNAL}，不调")
            elif z < _MIN_Z:
                reasons.append(
                    f"成功率差 {diff:+.2f} 但 z={z:.2f} 不显著"
                    f"（样本 solo n={solo['n']} split n={split['n']}），不调")
            elif diff > 0 and cost_ratio and cost_ratio > _MAX_COST_RATIO:
                reasons.append(
                    f"拆分成功率更高（{diff:+.2f}）但每成功 token 成本"
                    f" {cost_ratio:.1f} 倍于 solo，贵出来的成功不降门槛")
            else:
                direction = -1 if diff > 0 else 1  # 拆分更好→降门槛
                for key in ("delegation_net_threshold", "fanout_min_slices"):
                    new = _clamp(key, values[key] + direction * STEP[key])
                    if new != values[key]:
                        changes[key] = {"from": values[key], "to": new}
                        values[key] = new
                reasons.append(
                    f"拆分成功率 {split['success_rate']:.2f}(n={split['n']}) "
                    f"vs solo {solo['success_rate']:.2f}(n={solo['n']})，"
                    f"差 {diff:+.2f} z={z:.2f}"
                    + (f" 成本比 {cost_ratio:.1f}" if cost_ratio else "")
                    + f" → 委派门槛{'降' if diff > 0 else '升'}")
        else:
            reasons.append(
                f"样本不足（solo n={solo['n']}，split n={split['n']}，"
                f"门槛各 {min_n}），不调")
        # 调度权重：返工率信号（全部行）。
        overall = _overall(rows)
        if overall["n"] >= min_n and overall["rework_rate"] is not None:
            rework_rate = overall["rework_rate"]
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
        entry = {"kind": "tune", "at": int(now_ts),
                 "fingerprint": fp, "changes": changes,
                 "reason": "；".join(reasons), "stats": stats,
                 "values": dict(values)}
        history.append(entry)
        new_state = {"version": state["version"] + 1, "values": values,
                     "history": history[-50:],
                     "pending_evaluation": state.get("pending_evaluation")}
        if changes:
            # 登记调后评估：基线是调整时刻的整体表现，之后的新
            # attempt 攒够样本自动判调好/调坏（见 _evaluate_pending）。
            new_state["pending_evaluation"] = {
                "at": now_ts, "baseline": overall,
                "values_before": dict(state["values"]),
                "fingerprint": fp}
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
    with _locked(path):
        state, note = _load(path)
        history = list(state["history"])
        tunes = [h for h in history if h.get("kind") in ("tune", "rollback",
                                                         "auto_rollback")]
        if len(tunes) <= max(1, int(steps)):
            values = dict(DEFAULTS)
            target = "defaults"
        else:
            values = dict(tunes[-1 - max(1, int(steps))].get("values")
                          or DEFAULTS)
            target = f"history[-{1 + max(1, int(steps))}]"
        values = {k: _clamp(k, values.get(k, DEFAULTS[k])) for k in DEFAULTS}
        entry = {"kind": "rollback",
                 "at": int(now if now is not None else time.time()),
                 "fingerprint": "", "changes": {
                     k: {"from": state["values"][k], "to": values[k]}
                     for k in DEFAULTS if state["values"][k] != values[k]},
                 "reason": f"回滚 {steps} 步 → {target}",
                 "values": dict(values)}
        history.append(entry)
        new_state = {"version": state["version"] + 1, "values": values,
                     "history": history[-50:],
                     "pending_evaluation": None}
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
