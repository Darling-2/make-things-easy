"""树手术 P1 纯函数：rebalance / 真 prune 计划 / 份额失衡检测。

此前治理动作名实不符：``prune_and_replan`` 只退役终态直接子，随后
pause(discard=True) 把目标与传递依赖者整子树推倒；份额失衡（一个子
烧光份额、兄弟闲置）没有任何再分配通道。本模块先把 P1 两项做成
纯计算：输入 dict/list（或带同名字段的对象，如 QuadUnit），输出
计划 dict，不读 store、不写盘、不调用模型。

接线点（主线后续做，本模块不碰）：
- ``quad_intervention.apply_pending_governance`` 新增 action
  ``rebalance`` / ``prune`` 时，先用本模块算计划，ok 才落盘；
  落盘须照 ``quad_rework`` 的 journal 模式（build_plan/apply/
  recover_pending）做原子事务：epoch/rev CAS、安全点（无活跃
  attempt）、兄弟契约刷新、事件落账，崩溃恢复幂等。
- ``quad_runner`` stall/份额检查处调用 ``share_imbalance``：
  非破坏性 rebalance 可直接执行并落事件；prune 涉及已完成产物
  时先交 checker/manager 确认，不自动执行。
- 旧 ``force_*`` action 映射到新操作时保留兼容，不改旧语义。

份额纪律与 ``budget_envelope`` 一致：子份额合计 ≤0.85（父级保留
≥15% 整合/验证/返工），单份下限 0.03，终态/退役子份额冻结
（已结算的历史账不许事后改写）。
"""
from __future__ import annotations

import math

TOTAL_SHARE = 0.85
MIN_SHARE = 0.03
TERMINAL_PHASES = frozenset({"COMPLETED", "FAILED"})
_EPS = 1e-9


def _get(row, *names, default=None):
    for name in names:
        if isinstance(row, dict):
            if row.get(name) is not None:
                return row[name]
        elif getattr(row, name, None) is not None:
            return getattr(row, name)
    return default


def _unit_id(row) -> str:
    return str(_get(row, "unit_id", "id", "name", default="") or "").strip()


def _phase(row) -> str:
    return str(_get(row, "phase", "status", default="") or "").strip().upper()


def _is_terminal(row) -> bool:
    return (_phase(row) in TERMINAL_PHASES
            or str(_get(row, "control_state", default="") or "").lower()
            == "retired")


def _current_share(row) -> float | None:
    raw = _get(row, "budget_share")
    if raw is None:
        spec = _get(row, "spec", default={}) or {}
        if isinstance(spec, dict):
            raw = spec.get("budget_share")
    return _as_share(raw)


def _as_share(raw) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def rebalance(parent, children, shares) -> dict:
    """校验并计算子份额再分配（纯函数，不落盘）。

    ``shares`` 为 {unit_id: 新份额}（可只给要改的，未给的保持现份额）
    或与 ``children`` 等长的 list。纪律：合计 ≤0.85、单份 ≥0.03、
    终态/退役子份额冻结（提议改动即报错，不静默忽略）、未知 id 报错。
    返回 {ok, problems, shares, total, reserve, frozen, changed}；
    ok=False 时 shares 为空，调用方不得部分执行。
    """
    rows = [c for c in (children or []) if _unit_id(c)]
    problems: list[str] = []
    ids = [_unit_id(c) for c in rows]
    if len(ids) != len(set(ids)):
        problems.append("children 存在重复 unit_id")
    if isinstance(shares, (list, tuple)):
        if len(shares) != len(rows):
            problems.append("shares list 长度与 children 不一致")
            proposed = {}
        else:
            proposed = dict(zip(ids, shares))
    elif isinstance(shares, dict):
        proposed = dict(shares)
    else:
        problems.append("shares 必须是 dict 或 list")
        proposed = {}
    unknown = sorted(set(proposed) - set(ids))
    if unknown:
        problems.append(f"shares 含未知子 Unit：{unknown}")

    new_shares: dict[str, float] = {}
    frozen: list[str] = []
    changed: dict[str, dict] = {}
    for row in rows:
        uid = _unit_id(row)
        current = _current_share(row)
        if uid in proposed:
            value = _as_share(proposed[uid])
            if value is None:
                problems.append(f"{uid} 的新份额不是有限数字：{proposed[uid]!r}")
                continue
        elif current is not None:
            value = current
        else:
            problems.append(f"{uid} 无现份额且未给新份额，无法守恒计算")
            continue
        if _is_terminal(row):
            frozen.append(uid)
            if current is not None and abs(value - current) > _EPS:
                problems.append(
                    f"{uid} 已终态/退役，份额冻结（现 {current}，"
                    f"提议 {value}）；已结算的账不许事后改写")
                continue
            value = current if current is not None else value
        if not MIN_SHARE - _EPS <= value <= TOTAL_SHARE + _EPS:
            problems.append(
                f"{uid} 份额 {value} 不在 {MIN_SHARE}..{TOTAL_SHARE}")
            continue
        new_shares[uid] = round(value, 6)
        if current is None or abs(value - current) > _EPS:
            changed[uid] = {"from": current, "to": round(value, 6)}

    total = round(sum(new_shares.values()), 6)
    if not problems and total > TOTAL_SHARE + 1e-6:
        problems.append(
            f"子份额合计 {total:.4f} 超过 {TOTAL_SHARE}；"
            "至少保留 15% 给父级整合/验证/返工")
    ok = not problems
    return {
        "ok": ok,
        "action": "rebalance",
        "parent_id": _unit_id(parent) if parent is not None else "",
        "problems": problems,
        "shares": new_shares if ok else {},
        "total": total if ok else None,
        "reserve": round(1.0 - total, 6) if ok else None,
        "frozen": frozen,
        "changed": changed if ok else {},
    }


def _normalize_units(units) -> dict[str, object]:
    if isinstance(units, dict):
        rows = []
        for uid, row in units.items():
            if isinstance(row, dict) and not _unit_id(row):
                row = {**row, "unit_id": uid}
            rows.append(row)
    else:
        rows = list(units or [])
    return {_unit_id(r): r for r in rows if _unit_id(r)}


def prune_plan(units, target_id: str, *, reason: str = "") -> dict:
    """计算真 prune 影响集（纯函数，不落盘）。

    只退役目标子树；兄弟与子树外已完成产物不受影响（与旧
    discard 闭包的本质区别）。子树外 Unit 若 depends_on 指向
    目标子树，报错并列出依赖者——不静默 discard 它们，调用方
    须先处理依赖（改依赖/一并 prune/放弃）。目标子树内有活跃
    attempt 时报错，要求先到安全点。根 Unit 不可 prune。
    """
    by_id = _normalize_units(units)
    target = str(target_id or "").strip()
    problems: list[str] = []
    if target not in by_id:
        return {"ok": False, "action": "prune", "target_id": target,
                "problems": [f"目标 Unit 不存在：{target!r}"],
                "retire_ids": [], "dependents": []}
    parent_id = str(_get(by_id[target], "parent_id", default="") or "")
    if not parent_id:
        problems.append("根 Unit 不可 prune（整树终止走 topic 级流程）")

    children_of: dict[str, set[str]] = {uid: set() for uid in by_id}
    for uid, row in by_id.items():
        pid = str(_get(row, "parent_id", default="") or "")
        if pid in children_of:
            children_of[pid].add(uid)
        for cid in _get(row, "children_ids", default=[]) or []:
            cid = str(cid)
            if cid in by_id:
                children_of[uid].add(cid)

    retire: set[str] = set()
    stack = [target]
    while stack:
        uid = stack.pop()
        if uid in retire:
            continue
        retire.add(uid)
        stack.extend(children_of.get(uid, ()))

    dependents = sorted(
        uid for uid, row in by_id.items()
        if uid not in retire
        and retire.intersection(
            str(d) for d in (_get(row, "depends_on", default=[]) or [])))
    if dependents:
        problems.append(
            f"子树外 Unit 依赖目标产物：{dependents}；"
            "先处理依赖再 prune，不静默 discard 依赖者")
    active = sorted(
        uid for uid in retire
        if str(_get(by_id[uid], "active_attempt_id", default="") or ""))
    if active:
        problems.append(f"目标子树有活跃 attempt：{active}；先到安全点再 prune")

    def sort_key(uid: str):
        seq = _get(by_id[uid], "created_seq", default=0)
        return (seq if isinstance(seq, (int, float)) else 0, uid)

    already_retired = sorted(
        (uid for uid in retire
         if str(_get(by_id[uid], "control_state", default="") or "").lower()
         == "retired"), key=sort_key)
    siblings = sorted(
        (uid for uid in children_of.get(parent_id, ())
         if uid != target), key=sort_key) if parent_id else []
    preserved_completed = sorted(
        (uid for uid, row in by_id.items()
         if uid not in retire and _phase(row) == "COMPLETED"),
        key=sort_key)
    ok = not problems
    return {
        "ok": ok,
        "action": "prune",
        "target_id": target,
        "parent_id": parent_id,
        "reason": str(reason or ""),
        "problems": problems,
        "retire_ids": sorted(retire, key=sort_key) if ok else [],
        "already_retired_ids": already_retired,
        "dependents": dependents,
        "active_attempt_ids": active,
        "untouched_sibling_ids": siblings,
        "preserved_completed_ids": preserved_completed,
    }


def _usage_ratio(row) -> float | None:
    """子 Unit 已消耗占其份额信封的比例；算不出返回 None 不编造。"""
    for name in ("spent_ratio", "usage_ratio", "ratio"):
        raw = _get(row, name)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) \
                and math.isfinite(raw):
            return float(raw)
    spent = _get(row, "spent_tokens", "usage_tokens", "tokens_spent")
    if spent is None:
        usage = _get(row, "usage", default={}) or {}
        if isinstance(usage, dict) and usage:
            spent = (float(usage.get("tokens_in") or 0)
                     + float(usage.get("tokens_out") or 0))
    cap = _get(row, "cap_tokens", "envelope_tokens", "budget_tokens")
    if cap is None:
        parent_cap = _get(row, "parent_cap_tokens", "root_cap_tokens")
        share = _current_share(row)
        if parent_cap is not None and share:
            cap = float(parent_cap) * share
    try:
        spent_f, cap_f = float(spent), float(cap)
    except (TypeError, ValueError):
        return None
    if cap_f <= 0 or not math.isfinite(spent_f):
        return None
    return spent_f / cap_f


def share_imbalance(children_usage, *, total: float = TOTAL_SHARE,
                    hungry_ratio: float = 0.8,
                    idle_ratio: float = 0.2) -> dict:
    """检测份额失衡并给出 rebalance 提议（纯函数）。

    失衡 = 未终态子消耗 >80% 份额信封未完成，且存在可调剂来源：
    合计未用满的 headroom（0.85-Σ份额）、闲置未终态兄弟（消耗
    <20% 或标 idle，可让出下限以上部分）。终态兄弟只作证据列出，
    其份额冻结不参与调剂。提议份额可直接喂 ``rebalance`` 校验。
    """
    rows = [r for r in (children_usage or []) if _unit_id(r)]
    hungry, donors, terminal_evidence = [], [], []
    shares: dict[str, float] = {}
    for row in rows:
        uid = _unit_id(row)
        share = _current_share(row)
        if share is not None:
            shares[uid] = share
        ratio = _usage_ratio(row)
        if _is_terminal(row):
            if ratio is not None and ratio < idle_ratio:
                terminal_evidence.append(uid)
            continue
        if ratio is not None and ratio > hungry_ratio:
            hungry.append({"unit_id": uid, "spent_ratio": round(ratio, 4),
                           "share": share})
        elif bool(_get(row, "idle", default=False)) or (
                ratio is not None and ratio < idle_ratio):
            donors.append({"unit_id": uid,
                           "spent_ratio": (round(ratio, 4)
                                           if ratio is not None else None),
                           "share": share})
    headroom = max(0.0, total - sum(shares.values()))
    proposed = dict(shares)
    notes: list[str] = []
    if hungry and (headroom > _EPS or donors):
        # 每名饥饿子目标增幅为现份额 50%；来源先 headroom 后闲置兄弟
        # 让出（保留 max(下限, 已消耗等值份额×1.25) 的安全垫）。
        available = headroom
        donor_capacity: dict[str, float] = {}
        for donor in donors:
            share = donor["share"] or 0.0
            ratio = donor["spent_ratio"] or 0.0
            floor = max(MIN_SHARE, share * ratio * 1.25)
            capacity = max(0.0, share - floor)
            donor_capacity[donor["unit_id"]] = capacity
            available += capacity
        for entry in hungry:
            share = entry["share"] or 0.0
            want = share * 0.5
            grant = min(want, available)
            if grant <= _EPS:
                notes.append(f"{entry['unit_id']} 无可调剂来源")
                continue
            proposed[entry["unit_id"]] = round(share + grant, 6)
            entry["proposed_share"] = proposed[entry["unit_id"]]
            available -= grant
            remaining = grant - min(grant, headroom)
            headroom -= min(grant, headroom)
            for uid, capacity in donor_capacity.items():
                if remaining <= _EPS:
                    break
                take = min(capacity, remaining)
                if take > _EPS:
                    proposed[uid] = round(proposed[uid] - take, 6)
                    donor_capacity[uid] -= take
                    remaining -= take
    imbalanced = bool(hungry) and proposed != shares
    if hungry and not imbalanced:
        notes.append("存在饥饿子但无 headroom/闲置兄弟可调剂；"
                     "考虑 prune/merge 或向父级申请份额")
    return {
        "imbalanced": imbalanced,
        "hungry": hungry,
        "donors": donors,
        "terminal_unused_evidence": terminal_evidence,
        "headroom": round(max(0.0, total - sum(shares.values())), 6),
        "proposed_shares": proposed if imbalanced else {},
        "notes": notes,
    }


__all__ = ["TOTAL_SHARE", "MIN_SHARE", "TERMINAL_PHASES",
           "rebalance", "prune_plan", "share_imbalance"]
