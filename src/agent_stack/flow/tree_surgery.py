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
SOFT_TARGET = 0.85  # 投影压回目标（与 envelope 软上限同口径）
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


def _rebalance_proposed(rows, shares, ids, problems) -> dict:
    if isinstance(shares, (list, tuple)):
        if len(shares) != len(rows):
            problems.append("shares list 长度与 children 不一致")
            return {}
        return dict(zip(ids, shares))
    if isinstance(shares, dict):
        return dict(shares)
    problems.append("shares 必须是 dict 或 list")
    return {}


def _rebalance_apply_row(row, uid: str, proposed: dict, new_shares: dict,
                         frozen: list, changed: dict, problems: list) -> None:
    current = _current_share(row)
    if uid in proposed:
        value = _as_share(proposed[uid])
        if value is None:
            problems.append(f"{uid} 的新份额不是有限数字：{proposed[uid]!r}")
            return
    elif current is not None:
        value = current
    else:
        problems.append(f"{uid} 无现份额且未给新份额，无法守恒计算")
        return
    if _is_terminal(row):
        frozen.append(uid)
        if current is not None and abs(value - current) > _EPS:
            problems.append(
                f"{uid} 已终态/退役，份额冻结（现 {current}，"
                f"提议 {value}）；已结算的账不许事后改写")
            return
        value = current if current is not None else value
    if not MIN_SHARE - _EPS <= value <= TOTAL_SHARE + _EPS:
        problems.append(
            f"{uid} 份额 {value} 不在 {MIN_SHARE}..{TOTAL_SHARE}")
        return
    new_shares[uid] = round(value, 6)
    if current is None or abs(value - current) > _EPS:
        changed[uid] = {"from": current, "to": round(value, 6)}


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
    proposed = _rebalance_proposed(rows, shares, ids, problems)
    unknown = sorted(set(proposed) - set(ids))
    if unknown:
        problems.append(f"shares 含未知子 Unit：{unknown}")

    new_shares: dict[str, float] = {}
    frozen: list[str] = []
    changed: dict[str, dict] = {}
    for row in rows:
        _rebalance_apply_row(
            row, _unit_id(row), proposed, new_shares, frozen, changed,
            problems)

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


def _prune_dependents(by_id: dict, retire: set[str]) -> list[str]:
    return sorted(
        uid for uid, row in by_id.items()
        if uid not in retire
        and retire.intersection(
            str(d) for d in (_get(row, "depends_on", default=[]) or [])))


def _prune_sort_key(by_id: dict, uid: str):
    seq = _get(by_id[uid], "created_seq", default=0)
    return (seq if isinstance(seq, (int, float)) else 0, uid)


def _prune_lists(by_id: dict, children_of: dict, retire: set[str],
                 target: str, parent_id: str):
    key = lambda uid: _prune_sort_key(by_id, uid)
    already_retired = sorted(
        (uid for uid in retire
         if str(_get(by_id[uid], "control_state", default="") or "").lower()
         == "retired"), key=key)
    siblings = sorted(
        (uid for uid in children_of.get(parent_id, ())
         if uid != target), key=key) if parent_id else []
    preserved_completed = sorted(
        (uid for uid, row in by_id.items()
         if uid not in retire and _phase(row) == "COMPLETED"), key=key)
    return already_retired, siblings, preserved_completed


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
    children_of = _children_map(by_id)
    retire = _subtree(children_of, target)
    dependents = _prune_dependents(by_id, retire)
    if dependents:
        problems.append(
            f"子树外 Unit 依赖目标产物：{dependents}；"
            "先处理依赖再 prune，不静默 discard 依赖者")
    active = _active_in(by_id, retire)
    if active:
        problems.append(f"目标子树有活跃 attempt：{active}；先到安全点再 prune")
    already_retired, siblings, preserved_completed = _prune_lists(
        by_id, children_of, retire, target, parent_id)
    key = lambda uid: _prune_sort_key(by_id, uid)
    ok = not problems
    return {
        "ok": ok,
        "action": "prune",
        "target_id": target,
        "parent_id": parent_id,
        "reason": str(reason or ""),
        "problems": problems,
        "retire_ids": sorted(retire, key=key) if ok else [],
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


def _imbalance_scan(rows, hungry_ratio: float, idle_ratio: float):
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
    return shares, hungry, donors, terminal_evidence


def _imbalance_allocate(hungry, donors, headroom: float, proposed: dict):
    notes: list[str] = []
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
    return notes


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
    shares, hungry, donors, terminal_evidence = _imbalance_scan(
        rows, hungry_ratio, idle_ratio)
    headroom = max(0.0, total - sum(shares.values()))
    proposed = dict(shares)
    notes: list[str] = []
    if hungry and (headroom > _EPS or donors):
        notes = _imbalance_allocate(hungry, donors, headroom, proposed)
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



def _progress_ratio(row) -> float | None:
    """进度比 0..1：显式 progress_ratio 优先；无信号返回 None 不编造。

    调用方（runner）负责从子树终态占比/阶段序位算进度并显式传入；
    本模块不猜阶段语义，避免把容器等待误读成进度。
    """
    raw = _get(row, "progress_ratio", "progress")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return min(1.0, max(0.0, value))


def _burn_scan(rows, min_progress: float, risk_projected: float,
               donor_projected: float):
    at_risk, donors, unknown, terminal_evidence = [], [], [], []
    shares: dict[str, float] = {}
    for row in rows:
        uid = _unit_id(row)
        share = _current_share(row)
        if share is not None:
            shares[uid] = share
        spent_ratio = _usage_ratio(row)
        progress = _progress_ratio(row)
        if _is_terminal(row):
            if spent_ratio is not None and spent_ratio < 0.2:
                terminal_evidence.append(uid)
            continue
        if spent_ratio is None or progress is None \
                or progress < min_progress or share is None:
            unknown.append(uid)
            continue
        projected = spent_ratio / progress
        entry = {"unit_id": uid, "share": share,
                 "spent_ratio": round(spent_ratio, 4),
                 "progress_ratio": round(progress, 4),
                 "burn_rate": round(projected, 4),
                 "projected_ratio": round(projected, 4)}
        if projected > risk_projected and spent_ratio > 0.3:
            at_risk.append(entry)
        elif projected < donor_projected and spent_ratio < 0.4:
            donors.append(entry)
    return shares, at_risk, donors, unknown, terminal_evidence


def _burn_allocate(at_risk, donors, headroom: float, proposed: dict):
    notes: list[str] = []
    available = headroom
    donor_capacity: dict[str, float] = {}
    for donor in donors:
        share = donor["share"]
        floor = max(MIN_SHARE,
                    share * donor["projected_ratio"] * 1.25)
        capacity = max(0.0, share - floor)
        donor_capacity[donor["unit_id"]] = capacity
        available += capacity
    for entry in at_risk:
        share = entry["share"]
        want = min(share * 0.5,
                   share * (entry["projected_ratio"] / SOFT_TARGET - 1.0))
        grant = min(max(want, 0.0), available)
        if grant <= _EPS:
            notes.append(f"{entry['unit_id']} 投影超支但无可调剂来源")
            continue
        proposed[entry["unit_id"]] = round(share + grant, 6)
        entry["proposed_share"] = proposed[entry["unit_id"]]
        entry["grant"] = round(grant, 6)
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
    return notes


def burn_rate_rebalance(children_usage, *, total: float = TOTAL_SHARE,
                        min_progress: float = 0.1,
                        risk_projected: float = 1.0,
                        donor_projected: float = 0.5) -> dict:
    """burn-rate 份额再分配提议（纯函数）。

    share_imbalance 是事后检测：消耗 >80% 信封才算饥饿，那时
    往往只剩硬停/降级。本函数事前投影：投影终局消耗比 =
    已耗比 / 进度比（速率不变假设，显式标注）。投影 >1.0 的
    未终态子将超支（at_risk），在烧光前从 headroom 与投影
    <0.5 的闲置兄弟调剂；donor 保留 max(下限, 投影等值份额
    ×1.25) 安全垫。守恒/下限/终态冻结与 rebalance 一致，
    提议可直接喂 rebalance 校验。

    无消耗或进度数据（或进度 <min_progress 样本太小）的子列
    unknown，不参与调剂也不被当 donor——不编造速率。终态子
    冻结只作证据。投影是线性外推不是承诺：速率变化时下一拍
    重算，治理队列幂等防重复调剂。
    """
    rows = [r for r in (children_usage or []) if _unit_id(r)]
    shares, at_risk, donors, unknown, terminal_evidence = _burn_scan(
        rows, min_progress, risk_projected, donor_projected)
    headroom = max(0.0, total - sum(shares.values()))
    proposed = dict(shares)
    notes: list[str] = []
    if at_risk and (headroom > _EPS or donors):
        notes = _burn_allocate(at_risk, donors, headroom, proposed)
    imbalanced = bool(at_risk) and proposed != shares
    if at_risk and not imbalanced:
        notes.append("存在投影超支子但无 headroom/闲置兄弟可调剂；"
                     "考虑收敛模式/prune/向父级申请份额")
    return {
        "imbalanced": imbalanced,
        "source": "burn_rate",
        "at_risk": at_risk,
        "hungry": at_risk,
        "donors": donors,
        "unknown": unknown,
        "terminal_unused_evidence": terminal_evidence,
        "headroom": round(max(0.0, total - sum(shares.values())), 6),
        "proposed_shares": proposed if imbalanced else {},
        "notes": notes,
    }


__all__ = ["TOTAL_SHARE", "MIN_SHARE", "TERMINAL_PHASES",
           "rebalance", "prune_plan", "share_imbalance",
           "burn_rate_rebalance", "reparent_plan", "merge_plan"]


def _children_map(by_id: dict) -> dict[str, set[str]]:
    children_of: dict[str, set[str]] = {uid: set() for uid in by_id}
    for uid, row in by_id.items():
        pid = str(_get(row, "parent_id", default="") or "")
        if pid in children_of:
            children_of[pid].add(uid)
        for cid in _get(row, "children_ids", default=[]) or []:
            if str(cid) in by_id:
                children_of[uid].add(str(cid))
    return children_of


def _subtree(children_of: dict, target: str) -> set[str]:
    out, stack = set(), [target]
    while stack:
        uid = stack.pop()
        if uid not in out:
            out.add(uid)
            stack.extend(children_of.get(uid, ()))
    return out


def _ancestors(by_id: dict, uid: str) -> list[str]:
    out, seen, cur = [], set(), uid
    while cur and cur not in seen:
        seen.add(cur)
        pid = str(_get(by_id.get(cur), "parent_id", default="") or "")
        if not pid or pid not in by_id:
            break
        out.append(pid)
        cur = pid
    return out


def _active_in(by_id: dict, ids) -> list[str]:
    return sorted(uid for uid in ids
                  if str(_get(by_id[uid], "active_attempt_id",
                              default="") or ""))


def _children_share_total(by_id: dict, children_of: dict, parent: str,
                          exclude: str = "") -> float:
    total = 0.0
    for cid in children_of.get(parent, ()):
        if cid == exclude or _is_terminal(by_id[cid]):
            continue
        share = _current_share(by_id[cid])
        if share is not None:
            total += share
    return round(total, 6)


def _reparent_dependency_problems(by_id: dict, subtree: set[str],
                                  new_parent: str, problems: list[str]) -> None:
    guard = {new_parent, *_ancestors(by_id, new_parent)}
    for uid in sorted(subtree):
        deps = {str(d) for d in (_get(by_id[uid], "depends_on",
                                      default=[]) or [])}
        hit = sorted(deps & guard)
        if hit:
            problems.append(f"{uid} depends_on {hit}（新父级链），改挂成等待环")
    new_deps = {str(d) for d in (_get(by_id[new_parent], "depends_on",
                                      default=[]) or [])}
    if new_deps & subtree:
        problems.append(f"新父级 depends_on 目标子树 {sorted(new_deps & subtree)}，改挂成等待环")


def _reparent_share_plan(by_id: dict, children_of: dict, target: str,
                         new_parent: str, share, problems: list[str]):
    proposed = _as_share(share) if share is not None else _current_share(by_id[target])
    if proposed is None:
        problems.append("目标无现份额且未提议新份额，无法守恒计算")
    elif not MIN_SHARE - _EPS <= proposed <= TOTAL_SHARE + _EPS:
        problems.append(f"目标份额 {proposed} 不在 {MIN_SHARE}..{TOTAL_SHARE}")
    new_total = None
    if proposed is not None:
        new_total = round(_children_share_total(
            by_id, children_of, new_parent, exclude=target) + proposed, 6)
        if new_total > TOTAL_SHARE + 1e-6:
            problems.append(
                f"新父级子份额合计将达 {new_total:.4f} 超过 {TOTAL_SHARE}；"
                "先 rebalance 或提议更小份额")
    return proposed, new_total


def reparent_plan(units, target_id: str, new_parent_id: str, *,
                  share=None, reason: str = "") -> dict:
    """计算 reparent 计划（纯函数）：子树改挂新父级。

    纪律：根不可移；新父级不得在目标子树内（环）；目标/新父级
    终态或退役冻结；子树有活跃 attempt 先到安全点；份额守恒——
    目标份额（可提议新份额）计入新父级子合计 ≤0.85、单份 ≥0.03，
    旧父级合计相应释放；依赖边修正——子树内 depends_on 指向新
    父级或其祖先、新父级 depends_on 指向子树，都会形成等待环，
    显式拒绝不静默改边。子树外依赖者指向子树不受影响（id 不变）。
    """
    by_id = _normalize_units(units)
    target = str(target_id or "").strip()
    new_parent = str(new_parent_id or "").strip()
    problems: list[str] = []
    for uid, label in ((target, "目标"), (new_parent, "新父级")):
        if uid not in by_id:
            problems.append(f"{label} Unit 不存在：{uid!r}")
    if problems:
        return {"ok": False, "action": "reparent", "target_id": target,
                "new_parent_id": new_parent, "problems": problems}
    old_parent = str(_get(by_id[target], "parent_id", default="") or "")
    if not old_parent:
        problems.append("根 Unit 不可 reparent")
    if new_parent == old_parent:
        problems.append("新父级与现父级相同，无手术可做")
    children_of = _children_map(by_id)
    subtree = _subtree(children_of, target)
    if new_parent in subtree:
        problems.append(f"新父级 {new_parent} 在目标子树内，会成环")
    if _is_terminal(by_id[target]):
        problems.append("目标已终态/退役，冻结不可移（历史账不改写）")
    if _is_terminal(by_id[new_parent]):
        problems.append("新父级已终态/退役，不能再收子树")
    active = _active_in(by_id, subtree)
    if active:
        problems.append(f"目标子树有活跃 attempt：{active}；先到安全点")
    # 等待环 + 份额守恒
    _reparent_dependency_problems(by_id, subtree, new_parent, problems)
    proposed, new_total = _reparent_share_plan(
        by_id, children_of, target, new_parent, share, problems)
    ok = not problems
    return {
        "ok": ok, "action": "reparent", "target_id": target,
        "old_parent_id": old_parent, "new_parent_id": new_parent,
        "reason": str(reason or ""), "problems": problems,
        "subtree_ids": sorted(subtree) if ok else [],
        "share": round(proposed, 6) if ok and proposed is not None else None,
        "new_parent_children_total": new_total if ok else None,
        "active_attempt_ids": active,
    }


def _merge_basic_problems(by_id: dict, survivor: str, absorbed: str):
    initial: list[str] = []
    for uid, label in ((survivor, "survivor"), (absorbed, "absorbed")):
        if uid not in by_id:
            initial.append(f"{label} Unit 不存在：{uid!r}")
    if survivor == absorbed and survivor:
        initial.append("survivor 与 absorbed 不能相同")
    if initial:
        return initial, "", "", True
    problems: list[str] = []
    parent_s = str(_get(by_id[survivor], "parent_id", default="") or "")
    parent_a = str(_get(by_id[absorbed], "parent_id", default="") or "")
    if not parent_s or parent_s != parent_a:
        problems.append(f"merge 只允许同父兄弟（{parent_s!r} vs {parent_a!r}）")
    for uid in (survivor, absorbed):
        if _is_terminal(by_id[uid]):
            problems.append(f"{uid} 已终态/退役，冻结不可 merge")
    return problems, parent_s, parent_a, False


def _merge_tree_problems(by_id: dict, survivor: str, absorbed: str,
                         problems: list[str]):
    children_of = _children_map(by_id)
    sub_s, sub_a = _subtree(children_of, survivor), _subtree(children_of, absorbed)
    active = _active_in(by_id, sub_s | sub_a)
    if active:
        problems.append(f"合并子树有活跃 attempt：{active}；先到安全点")
    deps_s = {str(d) for d in
              (_get(by_id[survivor], "depends_on", default=[]) or [])}
    deps_a = {str(d) for d in
              (_get(by_id[absorbed], "depends_on", default=[]) or [])}
    if absorbed in deps_s or survivor in deps_a:
        problems.append("双方互为 depends_on，顺序语义不能靠 merge 抹掉")
    return children_of, sub_a, active


def _merge_kind_problem(by_id: dict, survivor: str, absorbed: str):
    spec_s = _get(by_id[survivor], "spec", default={}) or {}
    spec_a = _get(by_id[absorbed], "spec", default={}) or {}
    spec_s = spec_s if isinstance(spec_s, dict) else {}
    spec_a = spec_a if isinstance(spec_a, dict) else {}
    kind_s, kind_a = str(spec_s.get("kind") or ""), str(spec_a.get("kind") or "")
    problem = (f"kind 冲突（{kind_s} vs {kind_a}），拒绝静默合并契约"
               if kind_s and kind_a and kind_s != kind_a else None)
    return problem, spec_s, spec_a


def _merge_share_plan(by_id: dict, survivor: str, absorbed: str,
                      children_of: dict, parent_s: str, share,
                      problems: list[str]):
    share_s = _current_share(by_id[survivor])
    share_a = _current_share(by_id[absorbed])
    proposed = _as_share(share) if share is not None else (
        round((share_s or 0.0) + (share_a or 0.0), 6)
        if share_s is not None and share_a is not None else None)
    if proposed is None:
        problems.append("份额缺失且未提议新份额，无法守恒计算")
    elif not MIN_SHARE - _EPS <= proposed <= TOTAL_SHARE + _EPS:
        problems.append(f"合并份额 {proposed} 不在 {MIN_SHARE}..{TOTAL_SHARE}；"
                        "提议新份额或先 rebalance")
    parent_total = None
    if proposed is not None and parent_s:
        others = _children_share_total(by_id, children_of, parent_s,
                                       exclude=survivor)
        # absorbed 份额在 others 里，合并后由 proposed 取代两者
        parent_total = round(others - (share_a or 0.0) + proposed, 6)
        if parent_total > TOTAL_SHARE + 1e-6:
            problems.append(f"父级子份额合计将达 {parent_total:.4f} 超过 {TOTAL_SHARE}")
    return proposed, parent_total


def _merge_dependents(by_id: dict, sub_a: set, survivor: str,
                      absorbed: str) -> list[str]:
    return sorted(
        uid for uid, row in by_id.items()
        if uid not in sub_a and uid != survivor
        and absorbed in {str(d) for d in
                         (_get(row, "depends_on", default=[]) or [])})


def _join_text(a, b) -> str:
    parts = [str(x).strip() for x in (a, b) if str(x or "").strip()]
    return "；".join(dict.fromkeys(parts))


def _merge_spec(spec_s: dict, spec_a: dict, absorbed: str,
                proposed, ok: bool) -> dict:
    if not ok:
        return {}
    merged_spec = dict(spec_s)
    merged_spec.update({
        "deliverable": _join_text(spec_s.get("deliverable"),
                                  spec_a.get("deliverable")),
        "acceptance": _join_text(spec_s.get("acceptance"),
                                 spec_a.get("acceptance")),
        "write_set": sorted({str(x) for x in
                             (spec_s.get("write_set") or [])}
                            | {str(x) for x in (spec_a.get("write_set") or [])}),
        "budget_share": round(proposed, 6),
        "merged_from": absorbed,
    })
    return merged_spec


def merge_plan(units, survivor_id: str, absorbed_id: str, *,
               share=None, reason: str = "") -> dict:
    """计算兄弟 merge 计划（纯函数）：absorbed 并入 survivor。

    语义：absorbed 退役（superseded_by=survivor），其子 Unit 改挂
    survivor（产物与子树不丢），子树外 depends_on absorbed 的边
    改指 survivor，份额合并（默认两者之和，超 0.85 显式拒绝，
    可提议新份额），契约合并（deliverable/acceptance 并列、
    write_set 并集、kind 冲突拒绝）。纪律：须同父兄弟；双方
    非终态/退役；两子树无活跃 attempt；双方互为依赖拒绝
    （顺序语义不能靠合并抹掉）。
    """
    by_id = _normalize_units(units)
    survivor = str(survivor_id or "").strip()
    absorbed = str(absorbed_id or "").strip()
    problems, parent_s, parent_a, early = _merge_basic_problems(
        by_id, survivor, absorbed)
    if early:
        return {"ok": False, "action": "merge", "survivor_id": survivor,
                "absorbed_id": absorbed, "problems": problems}
    children_of, sub_a, active = _merge_tree_problems(
        by_id, survivor, absorbed, problems)
    kind_problem, spec_s, spec_a = _merge_kind_problem(
        by_id, survivor, absorbed)
    if kind_problem:
        problems.append(kind_problem)
    proposed, parent_total = _merge_share_plan(
        by_id, survivor, absorbed, children_of, parent_s, share, problems)
    dependents = _merge_dependents(by_id, sub_a, survivor, absorbed)
    ok = not problems
    return {
        "ok": ok, "action": "merge", "survivor_id": survivor,
        "absorbed_id": absorbed, "parent_id": parent_s,
        "reason": str(reason or ""), "problems": problems,
        "share": round(proposed, 6) if ok and proposed is not None else None,
        "parent_children_total": parent_total if ok else None,
        "adopted_child_ids": sorted(children_of.get(absorbed, ())) if ok else [],
        "redirect_dependent_ids": dependents if ok else [],
        "merged_spec": _merge_spec(spec_s, spec_a, absorbed, proposed, ok),
        "active_attempt_ids": active,
    }
