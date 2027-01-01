"""上下文预算分配策略：父级整合 prompt 的子结果份额不再均分。

均分的问题：大树时失败分支与关键路径子结果和健康叶子同份额，
关键信息（失败原因、被依赖者的交付）被截，健康叶子却占着预算。
本模块是纯函数：按失败状态 / 关键路径权重（dependents 数或显式
critical_weight）/ 证据覆盖 / 预算份额定权重，失败与关键路径
保底，健康叶子压缩；总分配不超预算，单子不超需求与上限。
权重信号缺席不编造——无信号行按健康叶子基线权重处理并标注。
"""
from __future__ import annotations

from agent_stack.flow.policy_ring import section_values

FLOOR_FAILED = 240
FLOOR_CRITICAL = 200
FLOOR_NORMAL = 80
FLOOR_LEAF = 40

CONTEXT_DEFAULTS = {
    "floor_failed": FLOOR_FAILED,
    "floor_critical": FLOOR_CRITICAL,
    "floor_normal": FLOOR_NORMAL,
    "floor_leaf": FLOOR_LEAF,
    "base_weight": 1.0,
    "failed_bonus": 3.0,
    "dependents_factor": 0.5,
    "dependents_cap": 2.0,
    "critical_cap": 2.0,
    "evidence_factor": 0.5,
    "budget_share_cap": 1.0,
    "critical_dependents_threshold": 2,
    "critical_weight_threshold": 1.0,
}


def effective_context_weights() -> dict:
    """安全读取 Ring 1 生效的父级上下文分配权重，缺省逐位一致回落常量。"""
    return section_values("context_allocation", CONTEXT_DEFAULTS)


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _row_failed(row: dict) -> bool:
    """phase=FAILED 或有非空失败原因，视为失败分支。"""
    return (str(row.get("phase") or "").upper() == "FAILED"
            or bool(str(row.get("failure_reason") or "").strip()))


def _evidence_coverage(row: dict, spec: dict):
    """显式覆盖度优先；否则按 evidence_refs 数量估算（空/非列表不给值）。"""
    coverage = row.get("evidence_coverage")
    if coverage is not None:
        return coverage
    refs = spec.get("evidence_refs") or row.get("evidence_refs")
    if isinstance(refs, list) and refs:
        return min(1.0, len(refs) / 3.0)
    return None


def _accumulate_weight(*, failed: bool, dependents: float, critical: float,
                       coverage, share: float) -> tuple[float, list[str]]:
    """按失败/依赖/关键路径/证据/份额逐项加分并记录命中信号。"""
    w = effective_context_weights()
    weight = w["base_weight"]
    signals: list[str] = []
    if failed:
        weight += w["failed_bonus"]
        signals.append("failed")
    if dependents:
        weight += min(w["dependents_cap"], dependents * w["dependents_factor"])
        signals.append(f"dependents={int(dependents)}")
    if critical:
        weight += min(w["critical_cap"], critical)
        signals.append("critical_path")
    if coverage is not None:
        weight += max(0.0, min(1.0, _num(coverage))) * w["evidence_factor"]
        signals.append("evidence")
    if share:
        weight += min(w["budget_share_cap"], share)
        signals.append("budget_share")
    return weight, signals


def _tier_floor(*, failed: bool, dependents: float, critical: float,
                signals: list[str]) -> tuple[str, int]:
    """失败 > 关键路径 > 有信号普通 > 无信号叶子，返回分级与保底字符。"""
    w = effective_context_weights()
    if failed:
        return "failed", w["floor_failed"]
    if (dependents >= w["critical_dependents_threshold"]
            or critical >= w["critical_weight_threshold"]):
        return "critical", w["floor_critical"]
    if signals:
        return "normal", w["floor_normal"]
    return "leaf", w["floor_leaf"]


def row_weight(row: dict) -> dict:
    """单行权重与分级。返回 {weight, tier, signals}，信号缺席如实标。"""
    row = row if isinstance(row, dict) else {}
    spec = row.get("spec") if isinstance(row.get("spec"), dict) else {}
    failed = _row_failed(row)
    dependents = max(0.0, _num(row.get("dependents")))
    critical = max(0.0, _num(row.get("critical_weight")))
    coverage = _evidence_coverage(row, spec)
    share = _num(spec.get("budget_share") or row.get("budget_share"))
    weight, signals = _accumulate_weight(
        failed=failed, dependents=dependents, critical=critical,
        coverage=coverage, share=share)
    tier, floor = _tier_floor(
        failed=failed, dependents=dependents, critical=critical,
        signals=signals)
    return {"weight": round(weight, 4), "tier": tier, "floor": floor,
            "signals": signals}


def _empty_allocation(infos: list[dict], demands: list[int]) -> list[dict]:
    return [{**info, "chars": 0, "demand": d}
            for info, d in zip(infos, demands)]


def _allocate_floors(infos: list[dict], caps: list[int], total: int):
    order = sorted(range(len(infos)),
                   key=lambda i: -infos[i]["floor"])
    alloc = [0] * len(infos)
    left = total
    for i in order:
        grant = min(infos[i]["floor"], caps[i], left)
        alloc[i] = grant
        left -= grant
    return alloc, left


def _fill_by_weight(infos: list[dict], caps: list[int], alloc: list[int],
                    left: int) -> None:
    while left > 0:
        active = [i for i in range(len(infos)) if alloc[i] < caps[i]]
        if not active:
            break
        wsum = sum(infos[i]["weight"] for i in active) or 1.0
        progressed = False
        for i in active:
            if left <= 0:
                break
            want = caps[i] - alloc[i]
            grant = min(want, left,
                        max(1, int(left * infos[i]["weight"] / wsum)))
            alloc[i] += grant
            left -= grant
            progressed = True
        if not progressed:
            break


def allocate(rows: list[dict], total_chars: int, *,
             per_row_max: int | None = None) -> list[dict]:
    """把 total_chars 分给各行 summary。返回与 rows 等长的分配表。

    保底先行（预算不足时按 tier 优先级缩放，失败保底最后才动），
    剩余按权重×需求水位填充，单行不超 summary 实际长度与
    per_row_max。坏输入不崩：非 dict 行按空行处理。
    """
    rows = [r if isinstance(r, dict) else {} for r in (rows or [])]
    total = max(0, int(total_chars or 0))
    infos = [row_weight(r) for r in rows]
    demands = [len(str(r.get("summary") or "")) for r in rows]
    caps = [min(d, per_row_max) if per_row_max else d for d in demands]
    if not rows or total <= 0:
        return _empty_allocation(infos, demands)
    alloc, left = _allocate_floors(infos, caps, total)
    _fill_by_weight(infos, caps, alloc, left)
    return [{**info, "chars": alloc[i], "demand": demands[i]}
            for i, info in enumerate(infos)]


__all__ = ["allocate", "row_weight", "FLOOR_FAILED", "FLOOR_CRITICAL",
           "FLOOR_NORMAL", "FLOOR_LEAF", "CONTEXT_DEFAULTS",
           "effective_context_weights"]
