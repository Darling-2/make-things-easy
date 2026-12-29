"""Subtree budget envelope: budget_share becomes an allocatable quota.

Root caps come from the topic budget. A unit's share is the product of
``spec.budget_share`` along the path from the root (root share = 1).
Undeclared shares inherit the parent's share (no invented split), so the
envelope only binds where a split actually declared shares. Spent is the
unit's own recorded usage plus descendants', so a parent sees its whole
subtree. Soft degradation: at >=85% of any cap, new delegation is
forbidden and the planner is told to converge; parent integration and
verification keep the reserved remainder. Hard root caps stay in the
store/runner and are unchanged.
"""
from __future__ import annotations

RESERVE = 0.15
SOFT_LIMIT = 1.0 - RESERVE


def _share(unit) -> float | None:
    spec = getattr(unit, "spec", None) or {}
    raw = spec.get("budget_share")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= 1 else None


def share_path(units_by_id: dict, unit_id: str) -> float:
    share = 1.0
    seen = set()
    cur = units_by_id.get(unit_id)
    while cur is not None and cur.unit_id not in seen:
        seen.add(cur.unit_id)
        declared = _share(cur)
        if declared is not None and cur.parent_id:
            share *= declared
        cur = units_by_id.get(cur.parent_id or "")
    return share


def _root_spent_snapshot(unit) -> dict:
    root_usage = (unit.usage or {}) if unit else {}
    # 在途预留（派发前按估算占用的 tokens/wall）也算已承诺占用：
    # 软上限判定若只看实际，并行未结算时会误判还有额度可委派。
    return {"calls": int(root_usage.get("calls") or 0),
            "tokens": int(root_usage.get("tokens_in") or 0)
            + int(root_usage.get("tokens_out") or 0)
            + int(root_usage.get("reserved_tokens") or 0),
            "active_s": float(root_usage.get("active_s") or 0)
            + float(root_usage.get("reserved_active_s") or 0)}


def _descendant_spent(by_id: dict, by_parent: dict, unit_id: str) -> dict:
    spent = {"calls": 0, "tokens": 0, "active_s": 0.0}
    stack, seen = [unit_id], set()
    while stack:
        uid = stack.pop()
        if uid in seen or uid not in by_id:
            continue
        seen.add(uid)
        usage = by_id[uid].usage or {}
        # Root usage is the topic total; counting it plus descendants
        # would double count. Non-root units carry only their own usage.
        if by_id[uid].parent_id:
            spent["calls"] += int(usage.get("calls") or 0)
            spent["tokens"] += int(usage.get("tokens_in") or 0) + int(
                usage.get("tokens_out") or 0)
            spent["active_s"] += float(usage.get("active_s") or 0)
        stack.extend(c.unit_id for c in by_parent.get(uid, []))
    return spent


def subtree_spent(units: list, unit_id: str) -> dict:
    by_id = {u.unit_id: u for u in units}
    target = by_id.get(unit_id)
    if target is None or not target.parent_id:
        return _root_spent_snapshot(target)
    by_parent: dict[str, list] = {}
    for u in units:
        by_parent.setdefault(u.parent_id or "", []).append(u)
    return _descendant_spent(by_id, by_parent, unit_id)


def envelope(units: list, unit_id: str, caps: dict) -> dict:
    """caps: {calls, tokens, active_s} root caps, 0 = unset."""
    by_id = {u.unit_id: u for u in units}
    share = share_path(by_id, unit_id)
    spent = subtree_spent(units, unit_id)
    out = {"share": round(share, 6), "spent": spent, "caps": {},
           "soft_exceeded": [], "degradation": ""}
    for key in ("calls", "tokens", "active_s"):
        cap = float(caps.get(key) or 0) * share
        out["caps"][key] = cap
        if cap > 0 and spent[key] >= SOFT_LIMIT * cap:
            out["soft_exceeded"].append(key)
    if out["soft_exceeded"]:
        out["degradation"] = (
            "子树预算已达软上限（" + ",".join(out["soft_exceeded"]) +
            "）：禁止新动态委派与低价值探索，优先父级整合、关键验证与收敛；"
            "剩余预留只用于整合/验证/返工。")
    return out


def children_share_problem(children: list) -> str:
    total = 0.0
    for child in children:
        if not isinstance(child, dict):
            continue
        raw = child.get("budget_share")
        if raw is None:
            spec = child.get("spec") if isinstance(child.get("spec"), dict) else {}
            raw = spec.get("budget_share")
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return "子 Unit budget_share 不是数字"
        if not 0.03 <= value <= 0.85:
            return "子 Unit budget_share 必须在 0.03..0.85"
        total += value
    if total > SOFT_LIMIT:
        return (f"子 Unit budget_share 合计 {total:.2f} 超过 0.85；"
                "至少保留 15% 给父级整合/验证/返工")
    return ""


# --- 收敛模式状态机 ---------------------------------------------------
# 此前 soft_exceeded 是单点布尔：85% 前无预警、85% 后只有一句降级
# 文案 + 委派拒绝 + wave=1，恢复条件不存在（预算追加后靠每拍重算
# 自然恢复，但无迟滞会抖动）。现为五级状态机，动作逐级收紧：
#   normal       <0.70  全放行
#   watch        0.70+  提示收敛，第二候选停（省非必需规划成本）
#   converge     0.85+  停新动态委派/低价值探索，wave=1 串行收敛
#   reserve_only 0.95+  只保整合/验证/返工预留，停一切扩张动作
#   exhausted    1.00+  硬帽已达（硬停仍由 store/runner 执行）
# 升级立即生效；降级（恢复）须跌破阈值-0.05 迟滞带，防抖动。
# 比率取各维度 spent/cap 最大值；无帽维度不参与（不编造压力）。
CONVERGENCE_LEVELS = ("normal", "watch", "converge", "reserve_only",
                      "exhausted")
_THRESHOLDS = {"watch": 0.70, "converge": SOFT_LIMIT,
               "reserve_only": 0.95, "exhausted": 1.0}
HYSTERESIS = 0.05

_ACTIONS = {
    "normal": {"allow_delegation": True, "allow_exploration": True,
               "allow_second_candidate": True, "wave_cap": 0},
    "watch": {"allow_delegation": True, "allow_exploration": True,
              "allow_second_candidate": False, "wave_cap": 0},
    "converge": {"allow_delegation": False, "allow_exploration": False,
                 "allow_second_candidate": False, "wave_cap": 1},
    "reserve_only": {"allow_delegation": False, "allow_exploration": False,
                     "allow_second_candidate": False, "wave_cap": 1},
    "exhausted": {"allow_delegation": False, "allow_exploration": False,
                  "allow_second_candidate": False, "wave_cap": 1},
}


def pressure_ratio(env: dict) -> float | None:
    """信封压力比：有帽维度 spent/cap 最大值；全无帽返回 None。"""
    ratios = []
    for key, cap in (env.get("caps") or {}).items():
        if cap and float(cap) > 0:
            ratios.append(float((env.get("spent") or {}).get(key) or 0)
                          / float(cap))
    return max(ratios) if ratios else None


def convergence_level(ratio: float | None, previous: str = "normal") -> str:
    """纯状态转移：升级立即，降级过迟滞带。ratio None 保持 previous。"""
    if ratio is None:
        return previous if previous in CONVERGENCE_LEVELS else "normal"
    target = "normal"
    for level in CONVERGENCE_LEVELS[1:]:
        if ratio >= _THRESHOLDS[level]:
            target = level
    prev = previous if previous in CONVERGENCE_LEVELS else "normal"
    if CONVERGENCE_LEVELS.index(target) >= CONVERGENCE_LEVELS.index(prev):
        return target
    # 降级：须跌破当前级阈值-迟滞，否则保持（防预算追加/结算抖动）
    if ratio >= _THRESHOLDS[prev] - HYSTERESIS:
        return prev
    return target


def convergence(env: dict, previous: str = "normal") -> dict:
    """信封 → 收敛状态 + 动作表 + 人读说明（planner/事件共用）。"""
    ratio = pressure_ratio(env)
    level = convergence_level(ratio, previous)
    notes = {
        "normal": "预算正常",
        "watch": "预算进入观察区：停第二候选等非必需规划成本，拆分从严",
        "converge": "收敛模式：停新动态委派与低价值探索，串行推进，"
                    "剩余预留保整合/验证/返工",
        "reserve_only": "预留模式：只保整合/验证/返工，停一切扩张动作",
        "exhausted": "预算帽已达：硬停由预算闸执行，只收口不扩张",
    }
    return {"level": level, "previous": previous,
            "ratio": None if ratio is None else round(ratio, 4),
            "changed": level != previous,
            "actions": dict(_ACTIONS[level]), "note": notes[level]}

def impl_budget() -> int:
    """一次执行/汇总会话的时间预算（秒）。面板 `timeout_budget.implement_s`。

    2026-12-29 自退役的 flow/workstream.py 迁入（其唯一现役调用方是
    final_review 终审会话）：没有预算的会话会无限期占着并发槽，
    "时间是预算"不能漏在最贵的那类调用上。钳制 300..21600，读不到
    配置回退 7200。
    """
    try:
        from agent_stack import limits as L
        v = int(L.get("timeout_budget.implement_s", 7200) or 7200)
        return max(300, min(21600, v))
    except Exception:  # noqa: BLE001 # noqa: swallow（配置读不到用默认预算，不阻断终审）
        return 7200
