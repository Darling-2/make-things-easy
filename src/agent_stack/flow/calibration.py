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
   状态文件损坏 = 回落默认值 + 显式标注，不带着坏阈值跑。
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

from agent_stack.flow.policy_ring import section_values

__all__ = ["DEFAULTS", "BOUNDS", "MIN_N", "effective_defaults", "current",
           "tune", "rollback",
           "preview_tune", "replay_world_pool",
           "state_path", "status", "reconciliation_summary",
           "decomposition_review", "append_weight_suggestions",
           "render_decomposition_review"]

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


def effective_defaults() -> dict:
    """安全读取 Ring 1 生效的委派阈值，缺省逐位等于 DEFAULTS。"""
    return section_values("delegation_thresholds", DEFAULTS)


def _ring1_overrides() -> dict:
    """仅返回相对 DEFAULTS 显式变更的 Ring 1 旋钮，不压制本地校准状态。"""
    return {k: v for k, v in effective_defaults().items()
            if k in DEFAULTS and v != DEFAULTS[k]}


MIN_N = 20
_SPLIT_SHAPES = ("fanout", "tree", "pipeline", "tournament")
_SIGNAL = 0.10
_MIN_Z = 1.0
_MAX_COST_RATIO = 1.5  # 整合裁决取严：capability 线 1.5 倍护栏
EVAL_MIN_N = 40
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
    """当前生效阈值（消费者读这个；坏状态回落默认，Ring 1 覆盖优先）。"""
    state, _note = _load(path)
    return {**state["values"], **_ring1_overrides()}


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


def _shape_group_stats(items: list[dict]) -> dict:
    """单形状组的成功率/成本统计；无成本或无成功时对应指标记 None。"""
    n = len(items)
    ok = sum(1 for r in items if _is_success(r))
    per_row = [(float(r.get("tokens_in") or 0)
                + float(r.get("tokens_out") or 0))
               or float(r.get("actual_tokens") or 0) for r in items]
    known = [t for t in per_row if t > 0]
    tokens = int(sum(per_row))
    return {
        "n": n, "success": ok,
        "success_rate": (ok / n) if n else None,
        "tokens": tokens,
        "tokens_per_success": (round(sum(known) / ok, 1)
                               if known and ok else None),
        "cost_coverage": round(len(known) / n, 4) if n else None,
    }


def _shape_stats(rows: list[dict]) -> dict:
    """solo/split 对比统计。标签口径优先 Unit 终态对账行。

    此前只吃 attempt 行的逐闸 verdict：一个 Unit 在 C1 过了、
    最终失败，账上仍记一次 pass——委派阈值学的是"闸门好过"
    不是"拆分真的交付"。对账行（record_kind=reconciliation，
    outcome=completed/failed，一 Unit 一行）才是终态标签。
    两组对账样本都达 MIN_N 才整表切换（单组切换会让两组
    口径不可比）；不足时退回 attempt 口径并在 stats 标注
    label_source，学习信号的成色可核对。
    """
    recon: dict[str, list[dict]] = {"solo": [], "split": []}
    groups: dict[str, list[dict]] = {"solo": [], "split": []}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        shape = str(row.get("shape") or "")
        group = ("solo" if shape in ("solo", "scout_solo")
                 else "split" if shape in _SPLIT_SHAPES else None)
        if group is None:
            continue
        if row.get("record_kind") == "reconciliation":
            recon[group].append(row)
        else:
            groups[group].append(row)
    if all(len(recon[g]) >= MIN_N for g in recon):
        return {name: {**_shape_group_stats(items),
                       "label_source": "unit_outcome"}
                for name, items in recon.items()}
    return {name: {**_shape_group_stats(items),
                   "label_source": "gate_verdict"}
            for name, items in groups.items()}


def _overall(rows: list[dict]) -> dict:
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


def _fresh_rows_since(rows: list[dict], tuned_at: float) -> list[dict]:
    """只保留调参时间戳之后的有效 dict 行。"""
    return [r for r in (rows or []) if isinstance(r, dict)
            and float(r.get("ts") or 0) > tuned_at]


def _evaluation_degraded(after: dict, base_sr, base_rw) -> bool:
    """成功率下滑或返工率上升达到阈值（基线/新样本缺值则该通道不判）。"""
    return (
        (base_sr is not None and after["success_rate"] is not None
         and base_sr - after["success_rate"] >= _EVAL_DEGRADE)
        or (base_rw is not None and after["rework_rate"] is not None
            and after["rework_rate"] - base_rw >= _EVAL_DEGRADE))


def _push_history(state: dict, entry: dict) -> None:
    """追加一条历史并保留最近 50 条。"""
    state["history"] = (state["history"] + [entry])[-50:]


def _evaluate_pending(state: dict, rows: list[dict],
                      now_ts: float) -> dict | None:
    """调后评估。返回评估结论 dict（可能触发自动回滚改 state），
    样本不足返回 None（继续等，不提前下结论）。"""
    pending = state.get("pending_evaluation")
    if not pending:
        return None
    tuned_at = float(pending.get("at") or 0)
    fresh = _fresh_rows_since(rows, tuned_at)
    after = _overall(fresh)
    if after["n"] < EVAL_MIN_N:
        return None
    baseline = pending.get("baseline") or {}
    base_sr = baseline.get("success_rate")
    base_rw = baseline.get("rework_rate")
    degraded = _evaluation_degraded(after, base_sr, base_rw)
    state["pending_evaluation"] = None
    if not degraded:
        entry = {"kind": "evaluation_passed", "at": int(now_ts),
                 "fingerprint": "", "changes": {},
                 "reason": (f"调后评估通过：新样本 n={after['n']} "
                            f"成功率 {after['success_rate']} "
                            f"返工率 {after['rework_rate']}（基线 "
                            f"{base_sr}/{base_rw}）"),
                 "values": dict(state["values"])}
        _push_history(state, entry)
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
    _push_history(state, entry)
    return {"verdict": "auto_rollback", "after": after,
            "baseline": baseline, "changes": entry["changes"]}


def _delegation_block_reason(diff: float, z: float, cost_ratio,
                            solo: dict, split: dict) -> str | None:
    """信号不足/不显著/成本过高时返回不调原因；否则 None（允许调整）。"""
    if abs(diff) < _SIGNAL:
        return (f"拆分/solo 成功率差 {diff:+.2f} 小于信号阈 "
                f"{_SIGNAL}，不调")
    if z < _MIN_Z:
        return (f"成功率差 {diff:+.2f} 但 z={z:.2f} 不显著"
                f"（样本 solo n={solo['n']} split n={split['n']}），不调")
    if diff > 0 and cost_ratio and cost_ratio > _MAX_COST_RATIO:
        return (f"拆分成功率更高（{diff:+.2f}）但每成功 token 成本"
                f" {cost_ratio:.1f} 倍于 solo，贵出来的成功不降门槛")
    return None


def _delegation_adjust(values: dict, solo: dict, split: dict,
                       min_n: int) -> tuple[dict, list[str]]:
    """拆分形状成功率/成本信号裁决；原地更新 values。

    返回 ``(changes, reasons)``；样本不足、信号弱、不显著或成本过高时
    只给原因不调整。
    """
    changes: dict[str, dict] = {}
    reasons: list[str] = []
    if solo["n"] < min_n or split["n"] < min_n:
        reasons.append(
            f"样本不足（solo n={solo['n']}，split n={split['n']}，"
            f"门槛各 {min_n}），不调")
        return changes, reasons
    diff = split["success_rate"] - solo["success_rate"]
    z = _two_proportion_z(split["success"], split["n"],
                          solo["success"], solo["n"])
    cost_ratio = None
    if solo["tokens_per_success"] and split["tokens_per_success"]:
        cost_ratio = (split["tokens_per_success"]
                      / solo["tokens_per_success"])
    blocked = _delegation_block_reason(
        diff, z, cost_ratio, solo, split)
    if blocked is not None:
        reasons.append(blocked)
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
    return changes, reasons


def _rework_adjust(values: dict, overall: dict,
                   min_n: int) -> tuple[dict, list[str]]:
    """按整体返工率调调度下游权重；原地更新 values，返回 changes/reasons。"""
    changes: dict[str, dict] = {}
    reasons: list[str] = []
    if overall["n"] < min_n or overall["rework_rate"] is None:
        return changes, reasons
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
    return changes, reasons


def _replay_split(rows: list[dict], threshold: float) -> list[dict]:
    """按委派阈值重放行归属：predicted_net>=threshold 进 split 组，缺字段保原 shape。"""
    out: list[dict] = []
    for r in rows:
        net = r.get("predicted_net")
        if isinstance(net, (int, float)) and not isinstance(net, bool):
            if float(net) >= threshold:
                out.append(r)
            continue
        if str(r.get("shape") or "").strip().lower() in _SPLIT_SHAPES:
            out.append(r)
    return out


def _group_econ(group: list[dict]) -> dict:
    """组内经济投影：每成功成本与成功率（无成功记 None）；token 口径同 _shape_group_stats。"""
    ok = sum(1 for r in group if _is_success(r))
    cost = 0
    for r in group:
        try:
            cost += (float(r.get("tokens_in") or 0)
                     + float(r.get("tokens_out") or 0)) \
                or float(r.get("actual_tokens") or 0)
        except (TypeError, ValueError):  # noqa: swallow（脏 token 行按 0 计，预演不因单行坏数据崩）
            continue
    return {"rows": len(group), "success": ok,
            "cost_per_success": round(cost / ok, 2) if ok else None,
            "success_rate": round(ok / len(group), 4) if group else None}


def preview_tune(rows: list[dict], candidate_values: dict | None = None, *,
                 current_values: dict | None = None) -> dict:
    """调前 0-Token 离线预演：候选阈值重放委派分组，成本恶化超限或净收益不显著即拒止。"""
    cur = {k: _clamp(k, (current_values or {}).get(k, DEFAULTS[k]))
           for k in DEFAULTS}
    cand = dict(cur)
    for k, v in (candidate_values or {}).items():
        if k in DEFAULTS:
            cand[k] = _clamp(k, v)
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    baseline = _group_econ(_replay_split(rows, cur["delegation_net_threshold"]))
    after = _group_econ(_replay_split(rows, cand["delegation_net_threshold"]))
    out = {"ok": True, "why": "预演通过", "baseline": baseline,
           "candidate": after}
    if baseline["success"] == 0 or after["success"] == 0:
        out["why"] = "预演无成功样本信号，放行"
        return out
    b_cost = baseline["cost_per_success"]
    n_cost = after["cost_per_success"]
    if not b_cost or not n_cost:
        out["why"] = "预演无成本信号（行未计量 token），按成功率判定"
        if (baseline["success_rate"] is not None
                and after["success_rate"] is not None
                and baseline["success_rate"] - after["success_rate"]
                > _SIGNAL):
            out["ok"] = False
            out["why"] = "预演成功率下降超阈值且无成本信号可比，拒止"
        return out
    ratio = n_cost / b_cost
    out["cost_ratio"] = round(ratio, 4)
    if ratio > _MAX_COST_RATIO:
        out["ok"] = False
        out["why"] = (f"预演每成功成本恶化 {ratio:.2f}x（>"
                      f"{_MAX_COST_RATIO}）：候选阈值把贵失败卷进委派组")
        return out
    if (baseline["success_rate"] is not None
            and after["success_rate"] is not None
            and baseline["success_rate"] - after["success_rate"] > _SIGNAL
            and after["cost_per_success"] >= baseline["cost_per_success"]):
        out["ok"] = False
        out["why"] = (f"预演成功率下降超 {_SIGNAL:.0%} 且每成功成本未降，"
                      "净收益不显著")
    return out


_WORLD_TOL_SCORE = 0.05
_WORLD_TOL_COP = 1.05
_WORLD_COLLAPSE_COST = 0.30


def _world_read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):  # noqa: swallow（坏节点文件跳过，历史树其余节点照读）
        return {}
    return data if isinstance(data, dict) else {}


def _world_topic_dirs(roots) -> list[Path]:
    from agent_stack.runtime.paths import topics_dir
    raw = [roots] if isinstance(roots, (str, Path)) else list(roots or [])
    if not raw:
        raw = [topics_dir()]
    out: list[Path] = []
    seen: set[str] = set()
    for item in raw:
        base = Path(item).expanduser()
        if not base.is_dir():
            continue
        candidates = [base] if (base / "nodes").is_dir() else []
        if not candidates:
            candidates = [d for d in sorted(base.iterdir())
                          if d.is_dir() and (d / "nodes").is_dir()]
        for cand in candidates:
            key = str(cand.resolve())
            if key not in seen:
                seen.add(key)
                out.append(cand)
    return out


def _world_signals(unit: dict, decision: dict) -> dict:
    econ = decision.get("economics") if isinstance(
        decision.get("economics"), dict) else {}
    spec = unit.get("spec") if isinstance(unit.get("spec"), dict) else {}
    for cand in (econ.get("signals"), econ.get("grounded_signals"),
                 decision.get("signals"), spec.get("signals"),
                 unit.get("grounded_signals"), unit.get("signals")):
        if isinstance(cand, dict) and cand:
            return cand
    return {}


def _world_child_shares(unit: dict, decision: dict) -> list[float]:
    shares: list[float] = []
    rows = decision.get("children") if isinstance(
        decision.get("children"), list) else []
    for child in rows:
        if not isinstance(child, dict):
            continue
        raw = child.get("budget_share")
        if raw is None and isinstance(child.get("spec"), dict):
            raw = child["spec"].get("budget_share")
        try:
            val = float(raw)
        except (TypeError, ValueError):  # noqa: swallow（坏份额字段跳过该项，不编造预算比例）
            continue
        if val > 0:
            shares.append(val)
    if not shares:
        for cid in unit.get("children_ids") or []:
            spec = unit.get("_child_specs", {}).get(cid) if isinstance(
                unit.get("_child_specs"), dict) else {}
            try:
                val = float(spec.get("budget_share"))
            except (TypeError, ValueError):  # noqa: swallow（子节点坏份额跳过，不编造预算比例）
                continue
            if val > 0:
                shares.append(val)
    return shares


def _world_rework_count(unit: dict) -> int:
    rounds = unit.get("rounds") if isinstance(unit.get("rounds"), dict) else {}
    count = 0
    for key, value in rounds.items():
        if "rework" in str(key).lower() or "返工" in str(key):
            try:
                count += max(0, int(value or 0))
            except (TypeError, ValueError):  # noqa: swallow（坏返工计数跳过该项，其余照计）
                continue
    checks = unit.get("checks") if isinstance(unit.get("checks"), dict) else {}
    for value in checks.values():
        if isinstance(value, dict) and str(value.get("verdict") or "").lower() in (
                "reject", "rework", "fail", "revise"):
            count += 1
    if str(unit.get("failure_reason") or "").strip():
        count += 1
    return count


def _world_load_topic(topic_dir: Path) -> dict | None:
    nodes = topic_dir / "nodes"
    units: dict[str, dict] = {}
    for path in sorted(nodes.glob("*/unit.json")):
        data = _world_read_json(path)
        if not data:
            continue
        uid = str(data.get("unit_id") or path.parent.name)
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        try:
            tokens = int(usage.get("tokens_in") or 0) + int(
                usage.get("tokens_out") or 0)
        except (TypeError, ValueError):  # noqa: swallow（坏 usage 按 0 token）
            tokens = 0
        data["_uid"] = uid
        data["_tokens"] = tokens
        decision = _world_read_json(path.parent / "phase4_subdivision.json")
        plan = _world_read_json(path.parent / "phase1_plan.json")
        data["_decision"] = decision
        data["_signals"] = _world_signals(data, decision)
        data["_parallel_enabled"] = bool(plan.get("parallel_enabled"))
        data["_shares"] = _world_child_shares(data, decision)
        data["_rework"] = _world_rework_count(data)
        units[uid] = data
    if not units:
        return None
    root = next((u for u in units.values()
                 if not u.get("parent_id") or u.get("unit_id") == "root"), None)
    if root is None:
        return None
    root_phase = str(root.get("phase") or "")
    if root_phase not in ("COMPLETED", "FAILED"):
        return None
    for uid, unit in units.items():
        unit["_child_specs"] = {
            str(cid): (units.get(str(cid)) or {}).get("spec") or {}
            for cid in (unit.get("children_ids") or [])}
    completed_units = sum(1 for u in units.values()
                          if str(u.get("phase")) == "COMPLETED")
    failed_units = sum(1 for u in units.values()
                       if str(u.get("phase")) == "FAILED")
    total_tokens = sum(int(u["_tokens"]) for u in units.values())
    rework_units = sum(1 for u in units.values() if int(u["_rework"]) > 0)
    split_nodes: list[dict] = []
    for uid, unit in units.items():
        kids = [str(c) for c in (unit.get("children_ids") or [])
                if str(c) in units]
        if len(kids) < 2:
            continue
        completed_kids = [k for k in kids
                          if str(units[k].get("phase")) == "COMPLETED"]
        kids_tokens = sum(int(units[k]["_tokens"]) for k in kids)
        shares = list(unit.get("_shares") or [])
        split_nodes.append({
            "topic": topic_dir.name, "parent": uid, "children": kids,
            "completed_children": len(completed_kids),
            "successful_parallel": len(completed_kids) >= 2,
            "signals": unit.get("_signals") or {},
            "shares": shares, "shares_sum": round(sum(shares), 4),
            "children_tokens": kids_tokens,
            "decision": unit.get("_decision") or {},
            "parallel_enabled": bool(unit.get("_parallel_enabled")),
        })
    return {"topic": topic_dir.name, "root_phase": root_phase,
            "root_ok": root_phase == "COMPLETED",
            "units": len(units), "completed_units": completed_units,
            "failed_units": failed_units, "tokens_total": total_tokens,
            "rework_units": rework_units, "split_nodes": split_nodes}


def _world_split_knobs(candidate_knobs: dict) -> tuple[dict, dict, dict, list]:
    from agent_stack.flow.plan_weights import WEIGHTS
    cand = candidate_knobs if isinstance(candidate_knobs, dict) else {}
    thresholds = dict(effective_defaults())
    weights = dict(WEIGHTS)
    budget = {"max_child_share_total": 0.85, "min_child_share": 0.03}
    ignored: list[str] = []
    for key, value in cand.items():
        if key in DEFAULTS and isinstance(value, (int, float)) and not isinstance(value, bool):
            thresholds[key] = _clamp(key, value)
        elif key in WEIGHTS and isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            weights[key] = float(value)
        elif key == "weights" and isinstance(value, dict):
            for wk, wv in value.items():
                if wk in WEIGHTS and isinstance(wv, (int, float)) and not isinstance(wv, bool) and wv >= 0:
                    weights[wk] = float(wv)
                else:
                    ignored.append(f"weights.{wk}")
        elif key == "max_child_share_total" and isinstance(value, (int, float)) and not isinstance(value, bool):
            budget["max_child_share_total"] = max(0.0, min(1.0, float(value)))
        elif key == "min_child_share" and isinstance(value, (int, float)) and not isinstance(value, bool):
            budget["min_child_share"] = max(0.0, min(1.0, float(value)))
        elif key == "reserve_ratio" and isinstance(value, (int, float)) and not isinstance(value, bool):
            budget["max_child_share_total"] = max(0.0, min(1.0, 1.0 - float(value)))
        elif key in DEFAULTS or key in WEIGHTS:
            ignored.append(key)
    return thresholds, weights, budget, ignored


def _world_base_stats(topics: list[dict]) -> dict:
    """Aggregate baseline metrics over historical topic trees."""
    base = {"topics": len(topics),
            "units": sum(t["units"] for t in topics),
            "completed_units": sum(t["completed_units"] for t in topics),
            "failed_units": sum(t["failed_units"] for t in topics),
            "rework_units": sum(t["rework_units"] for t in topics),
            "tokens_total": sum(t["tokens_total"] for t in topics),
            "split_nodes": sum(len(t["split_nodes"]) for t in topics),
            "successful_parallel_branches": sum(
                1 for t in topics for s in t["split_nodes"]
                if s["successful_parallel"])}
    base["cop_tokens"] = round(base["tokens_total"] / max(1, base["completed_units"]), 2)
    return base


def _world_shape_miscut(node: dict, thresholds: dict) -> dict | None:
    """Return a miscut row when replay would cut a historically successful branch."""
    from agent_stack.flow import quad_delegation as QDL
    signals = node.get("signals") or {}
    if not signals or not node["successful_parallel"]:
        return None
    cand_shape = str(QDL.assess(signals, thresholds=thresholds).shape)
    if cand_shape not in ("solo", "scout_solo"):
        return None
    return {"topic": node["topic"], "parent": node["parent"],
            "children": len(node["children"]), "shape": cand_shape}


def _world_budget_miscut(node: dict, budget: dict) -> dict | None:
    """Return a miscut row when candidate shares would fail the budget policy."""
    if not node["successful_parallel"]:
        return None
    shares = node.get("shares") or []
    too_small = [s for s in shares if s < budget["min_child_share"]]
    if not shares or not (too_small or node["shares_sum"] > budget["max_child_share_total"]):
        return None
    return {"topic": node["topic"], "parent": node["parent"],
            "children": len(node["children"]), "shape": "budget_reject",
            "shares_sum": node["shares_sum"]}


def _world_score_drop(node: dict, weights: dict) -> dict | None:
    """Return a regression row when candidate weights lower a historical decision score."""
    from agent_stack.flow import plan_scoring as PS
    if not node["successful_parallel"]:
        return None
    decision = node.get("decision") or {}
    if not isinstance(decision.get("children"), list) or not decision["children"]:
        return None
    probe = dict(decision)
    probe.setdefault("schema", "decomposition_v2")
    probe.setdefault("subdivide", True)
    economics = decision.get("economics")
    grounds = economics.get("grounded_signals") if isinstance(economics, dict) else None
    try:
        score_base = PS.score_candidate(probe, grounded_signals=grounds, weights=None)
        score_cand = PS.score_candidate(probe, grounded_signals=grounds, weights=weights)
    except Exception:  # noqa: BLE001  # noqa: swallow（历史决策无法评分时跳过权重对照）
        return None
    if (score_base.get("eligible") and score_cand.get("eligible")
            and float(score_cand.get("score") or 0)
            < float(score_base.get("score") or 0) - _WORLD_TOL_SCORE):
        return {"topic": node["topic"], "parent": node["parent"],
                "baseline": score_base.get("score"),
                "candidate": score_cand.get("score")}
    return None


def _world_project_topics(topics: list[dict], thresholds: dict, weights: dict,
                          budget: dict) -> tuple[list[dict], list[dict], int, int]:
    """Replay split nodes and return miscuts, score drops and projected totals."""
    miscut: list[dict] = []
    score_drops: list[dict] = []
    proj_tokens = sum(t["tokens_total"] for t in topics)
    proj_units = sum(t["completed_units"] for t in topics)
    for topic in topics:
        for node in topic["split_nodes"]:
            for row in (_world_shape_miscut(node, thresholds),
                        _world_budget_miscut(node, budget)):
                if not row:
                    continue
                miscut.append(row)
                proj_tokens += int(node["children_tokens"] * _WORLD_COLLAPSE_COST)
                proj_units -= max(0, int(node["completed_children"]) - 1)
            drop = _world_score_drop(node, weights)
            if drop:
                score_drops.append(drop)
    return miscut, score_drops, proj_tokens, proj_units


def _world_rejected_lines(miscut: list[dict], score_drops: list[dict],
                          base: dict, proj_tokens: int,
                          proj_units: int) -> tuple[list[str], float]:
    """Build rejection reasons and projected CoP for world-pool replay."""
    rejected: list[str] = []
    for row in miscut:
        rejected.append(
            f"误砍历史成功并行分支：{row['topic']}/{row['parent']} shape={row['shape']}")
    for row in score_drops:
        rejected.append(
            f"评分权重劣化历史成功分解：{row['topic']}/{row['parent']} "
            f"{row['baseline']}→{row['candidate']}")
    proj_cop = round(proj_tokens / max(1, proj_units), 2)
    if base["cop_tokens"] > 0 and proj_cop > base["cop_tokens"] * _WORLD_TOL_COP:
        rejected.append(
            f"预期 CoP 劣化：{base['cop_tokens']} → {proj_cop}")
    return rejected, proj_cop


def replay_world_pool(world_pool_dirs, candidate_knobs: dict | None = None) -> dict:
    """Zero-token tree-level Dream-RSI replay over historical terminal Unit trees."""
    thresholds, weights, budget, ignored = _world_split_knobs(candidate_knobs or {})
    topics = [t for t in (_world_load_topic(d) for d in _world_topic_dirs(world_pool_dirs)) if t]
    base = _world_base_stats(topics)
    miscut, score_drops, proj_tokens, proj_units = _world_project_topics(
        topics, thresholds, weights, budget)
    rejected, proj_cop = _world_rejected_lines(
        miscut, score_drops, base, proj_tokens, proj_units)
    ok = not rejected
    return {"schema": "world_pool_replay_v1", "ok": ok,
            "verdict": "accept" if ok else "reject",
            "rejected": rejected, "miscut_branches": miscut,
            "score_drops": score_drops, "baseline": base,
            "candidate": {"thresholds": thresholds, "weights": weights,
                          "budget": budget},
            "projected": {"completed_units": max(0, proj_units),
                          "tokens_total": proj_tokens,
                          "cop_tokens": proj_cop,
                          "cop_delta": round(proj_cop - base["cop_tokens"], 2)},
            "topics": [{"topic": t["topic"], "root_ok": t["root_ok"],
                        "units": t["units"],
                        "completed_units": t["completed_units"],
                        "rework_units": t["rework_units"],
                        "tokens_total": t["tokens_total"],
                        "split_nodes": len(t["split_nodes"])}
                       for t in topics],
            "ignored_knobs": ignored}


def tune(rows: list[dict], *, path: Path | None = None,
         min_n: int = MIN_N, now: float | None = None,
         world_pool_dirs=None) -> dict:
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
        if state.get("pending_evaluation"):
            return {"changed": False, "values": values, "changes": {},
                    "reason": "调后评估未结案，冻结新调参直至样本达标",
                    "stats": stats, "version": state["version"],
                    "state_note": note}
        changes: dict[str, dict] = {}
        reasons: list[str] = []
        solo, split = stats["solo"], stats["split"]
        del_changes, del_reasons = _delegation_adjust(
            values, solo, split, min_n)
        changes.update(del_changes)
        reasons.extend(del_reasons)
        overall = _overall(rows)
        rw_changes, rw_reasons = _rework_adjust(values, overall, min_n)
        changes.update(rw_changes)
        reasons.extend(rw_reasons)
        if changes:
            preview = preview_tune(rows, values,
                                   current_values=dict(state["values"]))
            if not preview.get("ok"):
                return {"changed": False,
                        "values": dict(state["values"]), "changes": {},
                        "reason": f"调前预演拒止：{preview.get('why')}",
                        "preview": preview, "stats": stats,
                        "version": state["version"], "state_note": note}
            replay = replay_world_pool(world_pool_dirs, values)
            if not replay.get("ok"):
                return {"changed": False,
                        "values": dict(state["values"]), "changes": {},
                        "reason": f"World Pool 树级重放拒止：{replay['rejected'][:2]}",
                        "replay": replay, "preview": preview, "stats": stats,
                        "version": state["version"], "state_note": note}
        entry = {"kind": "tune", "at": int(now_ts),
                 "fingerprint": fp, "changes": changes,
                 "reason": "；".join(reasons), "stats": stats,
                 "values": dict(values)}
        history.append(entry)
        new_state = {"version": state["version"] + 1, "values": values,
                     "history": history[-50:],
                     "pending_evaluation": state.get("pending_evaluation")}
        if changes:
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


def _group_reconciliation_rows(rows: list[dict]) -> dict[str, list[dict]]:
    """按 shape 归集 record_kind=reconciliation 的对账行。"""
    groups: dict[str, list[dict]] = {}
    for row in rows or []:
        if not isinstance(row, dict) \
                or row.get("record_kind") != "reconciliation":
            continue
        groups.setdefault(str(row.get("shape") or "unknown"),
                          []).append(row)
    return groups


def _float_field_values(items: list[dict], key: str) -> list[float]:
    return [float(r[key]) for r in items
            if isinstance(r.get(key), (int, float))]


def _labeled_field_values(items: list[dict], key: str) -> list[tuple]:
    return [(float(r[key]),
             1.0 if r.get("outcome") == "completed" else 0.0)
            for r in items
            if isinstance(r.get(key), (int, float))]


def _reconciliation_rate_values(n: int, ok: int, ratios: list[float],
                                 known: list[float]):
    """成功率/平均误差/覆盖率/每成功成本；样本或分母不足记 None（不写 0）。"""
    success_rate = round(ok / n, 4) if n else None
    mean_ratio = (round(sum(ratios) / len(ratios), 4)
                  if ratios else None)
    coverage = round(len(ratios) / n, 4) if n else None
    tokens_per_success = (round(sum(known) / ok, 1)
                          if known and ok else None)
    return success_rate, mean_ratio, coverage, tokens_per_success


def _reconciliation_shape_stats(items: list[dict], min_n: int) -> dict:
    """单个 shape 的预测误差/相关性/每成功成本；n<min_n 仍只报告。"""
    n = len(items)
    ok = sum(1 for r in items if r.get("outcome") == "completed")
    ratios = _float_field_values(items, "estimate_ratio")
    scores = _labeled_field_values(items, "predicted_score")
    nets = _labeled_field_values(items, "predicted_net")
    actual = [float(r.get("actual_tokens") or 0) for r in items]
    known = [a for a in actual if a > 0]
    success_rate, mean_ratio, coverage, tokens_per_success = \
        _reconciliation_rate_values(n, ok, ratios, known)
    return {
        "n": n,
        "success_rate": success_rate,
        "mean_estimate_ratio": mean_ratio,
        "estimate_coverage": coverage,
        "score_success_corr": _pearson(
            [x for x, _ in scores], [y for _, y in scores]),
        "net_success_corr": _pearson(
            [x for x, _ in nets], [y for _, y in nets]),
        "tokens_per_success": tokens_per_success,
        "enough": n >= min_n,
    }


def reconciliation_summary(rows: list[dict], *,
                           min_n: int = MIN_N) -> dict:
    """预测 vs 实际只读汇总（按 shape）；n<min_n 只报告不调权重。

    消费 record_kind=reconciliation 行：预测误差（estimate_ratio=
    实际/预测 tokens）、评分/net 与成败相关性、每成功成本。
    本函数永不写状态——调权重须另走 tune 的样本/步长/留痕纪律，
    且对账样本达标前权重保持未校准标注。
    """
    groups = _group_reconciliation_rows(rows)
    out = {}
    for shape, items in sorted(groups.items()):
        out[shape] = _reconciliation_shape_stats(items, min_n)
    total = sum(v["n"] for v in out.values())
    enough = any(v["enough"] for v in out.values())
    note = ("对账样本达标组可走 tune 纪律调权重"
            if enough
            else f"对账样本不足（各组需 ≥{min_n}），只报告不调权重")
    return {
        "shapes": out, "total": total, "min_n": min_n,
        "weights_adjustable": enough,
        "note": note,
    }


_COVERAGE_BUCKETS = (("low<0.5", 0.0, 0.5), ("mid0.5-0.8", 0.5, 0.8),
                     ("high>=0.8", 0.8, 1.0001))
_SCORE_BUCKETS = (("low<0.5", 0.0, 0.5), ("mid0.5-0.75", 0.5, 0.75),
                  ("high>=0.75", 0.75, 1.0001))
_NET_BUCKETS = (("neg<0", -9.9, 0.0), ("mid0-0.15", 0.0, 0.15),
                ("high>=0.15", 0.15, 9.9))


def _bucket_stats(items: list[dict], min_n: int) -> dict:
    n = len(items)
    ok = sum(1 for r in items if r.get("outcome") == "completed")
    rework = [float(r["rework_rounds"]) for r in items
              if isinstance(r.get("rework_rounds"), (int, float))]
    ratios = [float(r["estimate_ratio"]) for r in items
              if isinstance(r.get("estimate_ratio"), (int, float))]
    actual = [float(r.get("actual_tokens") or 0) for r in items]
    known = [a for a in actual if a > 0]
    return {
        "n": n,
        "success_rate": round(ok / n, 4) if n else None,
        "mean_rework_rounds": (round(sum(rework) / len(rework), 4)
                               if rework else None),
        "mean_estimate_ratio": (round(sum(ratios) / len(ratios), 4)
                                if ratios else None),
        "tokens_per_success": (round(sum(known) / ok, 1)
                               if known and ok else None),
        "enough": n >= min_n,
    }


def _bucketize(rows: list[dict], key: str, buckets, min_n: int) -> dict:
    out = {}
    for name, lo, hi in buckets:
        items = [r for r in rows
                 if isinstance(r.get(key), (int, float))
                 and lo <= float(r[key]) < hi]
        out[name] = _bucket_stats(items, min_n)
    unknown = [r for r in rows
               if not isinstance(r.get(key), (int, float))]
    out["unknown"] = _bucket_stats(unknown, min_n)
    return out


def _decomp_success_target(r: dict) -> float:
    return 1.0 if r.get("outcome") == "completed" else 0.0


def _decomp_rework_target(r: dict):
    return (float(r["rework_rounds"])
            if isinstance(r.get("rework_rounds"),
                          (int, float)) else None)


def _decomp_correlations(items: list[dict]) -> dict:
    """各预测字段与成败/返工的 Pearson 相关（样本不足为 None）。"""
    def corr(key, target):
        pairs = [(float(r[key]), float(target(r))) for r in items
                 if isinstance(r.get(key), (int, float))
                 and target(r) is not None]
        return _pearson([x for x, _ in pairs], [y for _, y in pairs])

    return {
        "coverage_success": corr("predicted_evidence_coverage",
                                 _decomp_success_target),
        "coverage_rework": corr("predicted_evidence_coverage",
                                _decomp_rework_target),
        "score_success": corr("predicted_score", _decomp_success_target),
        "score_rework": corr("predicted_score", _decomp_rework_target),
        "net_success": corr("predicted_net", _decomp_success_target),
        "net_rework": corr("predicted_net", _decomp_rework_target),
    }


def _decomp_signal_weak(diff: float, rework_diff) -> bool:
    """成功率差与返工差都未达信号阈值。"""
    return abs(diff) < _SIGNAL and not (
        rework_diff is not None and abs(rework_diff) >= 0.5)


def _decomp_bucket_suggestion(label: str, low: dict, high: dict,
                             weight_key, half: int,
                             weights: dict) -> dict | None:
    """单个高低桶：样本/信号达标则生成建议条目，否则 None。"""
    if low["n"] < half or high["n"] < half:
        return None
    diff = ((high["success_rate"] or 0)
            - (low["success_rate"] or 0))
    rework_diff = None
    if low["mean_rework_rounds"] is not None \
            and high["mean_rework_rounds"] is not None:
        rework_diff = round(
            low["mean_rework_rounds"]
            - high["mean_rework_rounds"], 4)
    if _decomp_signal_weak(diff, rework_diff):
        return None
    higher_better = diff > 0 or (rework_diff or 0) > 0
    entry = {
        "signal": label,
        "success_diff_high_minus_low": round(diff, 4),
        "rework_diff_low_minus_high": rework_diff,
        "n_low": low["n"], "n_high": high["n"],
        "action": "review_weight",
        "note": ("高桶显著更好，建议上调该维度权重"
                 if higher_better
                 else "高桶反而更差，建议下调/复查该维度口径"),
    }
    if weight_key and weight_key in weights:
        cur = weights[weight_key]
        step = 0.03 if higher_better else -0.03
        entry["weight"] = {
            "key": weight_key, "current": cur,
            "suggested": round(min(0.25, max(0.0, cur + step)), 4)}
    return entry


def _decomp_weight_suggestions(by_coverage: dict, by_score: dict,
                               min_n: int) -> list[dict]:
    """高低桶样本足够且信号达标时生成权重建议（不自动生效）。"""
    from agent_stack.flow.plan_weights import WEIGHTS
    half = max(2, min_n // 2)
    suggestions: list[dict] = []
    for label, buckets, weight_key, bucket_defs in (
            ("evidence_coverage", by_coverage, "evidence_coverage",
             _COVERAGE_BUCKETS),
            ("plan_score", by_score, None, _SCORE_BUCKETS)):
        names = [b[0] for b in bucket_defs]
        low, high = buckets[names[0]], buckets[names[-1]]
        entry = _decomp_bucket_suggestion(
            label, low, high, weight_key, half, WEIGHTS)
        if entry is not None:
            suggestions.append(entry)
    return suggestions


def _decomp_review_note(total: int, suggestions: list[dict],
                        min_n: int) -> str:
    if suggestions:
        return ("样本达标：建议已生成（不自动改权重，落建议账本"
                "等人工/校准环确认）")
    if total < min_n:
        return (f"样本不足或信号不足（total={total}，门槛 {min_n}），"
                "只报告不调权重")
    return "样本达标但高低桶信号不足，不建议调权重"


def decomposition_review(rows: list[dict], *,
                         min_n: int = MIN_N) -> dict:
    """每次拆分的事后分：预测分桶 vs 实际，只读不调权重。

    n<min_n 只报告；达标且高低桶各 ≥min_n/2、信号差够大时
    给出权重调整建议（suggestions），建议不自动生效。
    """
    items = [r for r in (rows or []) if isinstance(r, dict)
             and r.get("record_kind") == "reconciliation"]
    total = len(items)
    by_coverage = _bucketize(
        items, "predicted_evidence_coverage", _COVERAGE_BUCKETS, min_n)
    by_score = _bucketize(
        items, "predicted_score", _SCORE_BUCKETS, min_n)
    by_net = _bucketize(items, "predicted_net", _NET_BUCKETS, min_n)
    correlations = _decomp_correlations(items)
    suggestions: list[dict] = []
    if total >= min_n:
        suggestions = _decomp_weight_suggestions(
            by_coverage, by_score, min_n)
    return {
        "total": total, "min_n": min_n,
        "by_evidence_coverage": by_coverage,
        "by_plan_score": by_score,
        "by_predicted_net": by_net,
        "correlations": correlations,
        "suggestions": suggestions,
        "weights_adjustable": total >= min_n,
        "note": _decomp_review_note(total, suggestions, min_n),
    }


def append_weight_suggestions(path, report: dict, *,
                              now: float | None = None) -> dict:
    """建议落账本（jsonl，同指纹幂等）；永不改权重本身。"""
    suggestions = list(report.get("suggestions") or [])
    if not suggestions:
        return {"appended": False, "reason": "无建议不落账"}
    fp = hashlib.sha256(json.dumps(
        {"total": report.get("total"), "suggestions": suggestions},
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    path = Path(path)
    try:
        existing = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（账本不存在=首记）
        existing = []
    for line in existing:
        try:
            old = json.loads(line)
        except ValueError:  # noqa: swallow（坏行跳过继续查指纹）
            continue
        if isinstance(old, dict) and old.get("fingerprint") == fp:
            return {"appended": False, "reason": "同指纹已落账",
                    "fingerprint": fp}
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"kind": "weight_suggestion", "at": int(now or time.time()),
           "fingerprint": fp, "total": report.get("total"),
           "suggestions": suggestions, "status": "pending_review"}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True)
                 + "\n")
    return {"appended": True, "fingerprint": fp}


def render_decomposition_review(report: dict) -> str:
    """只读 markdown 报告（未知写 —，不写 0 冒充）。"""
    def fmt(v):
        return "—" if v is None else str(v)

    lines = ["# 分解质量事后评分", "",
             f"对账样本 total={report.get('total')} "
             f"（门槛 {report.get('min_n')}）；{report.get('note')}", ""]
    for title, key in (("按证据覆盖 predicted_evidence_coverage",
                        "by_evidence_coverage"),
                       ("按计划评分 predicted_score", "by_plan_score"),
                       ("按预测净值 predicted_net", "by_predicted_net")):
        lines += [f"## {title}", "",
                  "| 桶 | n | 成功率 | 平均返工 | estimate_ratio "
                  "| 每成功 tokens |",
                  "|---|---|---|---|---|---|"]
        for name, st in (report.get(key) or {}).items():
            lines.append(
                f"| {name} | {st['n']} | {fmt(st['success_rate'])} "
                f"| {fmt(st['mean_rework_rounds'])} "
                f"| {fmt(st['mean_estimate_ratio'])} "
                f"| {fmt(st['tokens_per_success'])} |")
        lines.append("")
    lines += ["## 相关性（Pearson，样本不足为 —）", ""]
    for k, v in (report.get("correlations") or {}).items():
        lines.append(f"- {k}: {fmt(v)}")
    lines += ["", "## 权重建议（不自动生效）", ""]
    if report.get("suggestions"):
        for s in report["suggestions"]:
            lines.append(f"- {s['signal']}: 成功率差 "
                         f"{s['success_diff_high_minus_low']:+.2f}，"
                         f"返工差 {fmt(s['rework_diff_low_minus_high'])}"
                         f"（n_low={s['n_low']} n_high={s['n_high']}）"
                         f"；{s['note']}"
                         + (f"；{s['weight']['key']} "
                            f"{s['weight']['current']}→"
                            f"{s['weight']['suggested']}"
                            if s.get("weight") else ""))
    else:
        lines.append("- 无（样本/信号不足，只报告）")
    return "\n".join(lines) + "\n"
