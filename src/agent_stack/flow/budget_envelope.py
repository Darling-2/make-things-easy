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


def subtree_spent(units: list, unit_id: str) -> dict:
    by_parent: dict[str, list] = {}
    for u in units:
        by_parent.setdefault(u.parent_id or "", []).append(u)
    spent = {"calls": 0, "tokens": 0, "active_s": 0.0}
    stack, seen = [unit_id], set()
    by_id = {u.unit_id: u for u in units}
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
    if not by_id.get(unit_id) or not by_id[unit_id].parent_id:
        root_usage = (by_id.get(unit_id).usage or {}) if by_id.get(unit_id) else {}
        # 在途预留（派发前按估算占用的 tokens/wall）也算已承诺占用：
        # 软上限判定若只看实际，并行未结算时会误判还有额度可委派。
        spent = {"calls": int(root_usage.get("calls") or 0),
                 "tokens": int(root_usage.get("tokens_in") or 0)
                 + int(root_usage.get("tokens_out") or 0)
                 + int(root_usage.get("reserved_tokens") or 0),
                 "active_s": float(root_usage.get("active_s") or 0)
                 + float(root_usage.get("reserved_active_s") or 0)}
    return spent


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
