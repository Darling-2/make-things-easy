"""F1 到已完成叶子 Unit 的定向返工。

与人工 ``QE.resolve`` 的区别：目标不是 FAILED，而是已经完成、但其产物在
根终审中被指出需要修复。这里只接受唯一叶子目标，显式计算祖先与传递依赖
下游，并用 request journal + epoch/rev 校验保证重试不会重置新一轮进度。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.contracts.unit import ControlState, QuadPhase, ScheduleState
from agent_stack.store.quad import QuadStore, _json_fingerprint, now

_JOURNAL_DIR = ".targeted-rework"
_ALLOWED_ANCESTOR_PHASES = {
    QuadPhase.COMPLETED.value,
    QuadPhase.WAITING_CHILDREN.value,
    QuadPhase.EXECUTING.value,
    QuadPhase.AGGREGATING.value,
    QuadPhase.MACRO_PLANNING.value,
}


class TargetedReworkError(ValueError):
    """目标或影响集合不满足自动重开条件（产品/契约问题）。"""


class TargetedReworkConflict(RuntimeError):
    """CAS、journal 或恢复冲突；调用方应稍后重试，而不是记产品失败。"""

    def __init__(self, message: str, *, partial_commit: bool = False):
        super().__init__(message)
        self.partial_commit = partial_commit


def target_from_verdict(verdict: dict) -> str:
    """返回唯一 target_unit；未声明返回空串，多值/非字符串直接拒绝。"""
    values: list[str] = []
    raw = verdict.get("target_unit")
    if raw is not None and str(raw).strip():
        values.append(str(raw).strip())
    for issue in verdict.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        value = issue.get("target_unit")
        if value is not None and str(value).strip():
            values.append(str(value).strip())
    unique = sorted(set(values))
    if len(unique) > 1:
        raise TargetedReworkError(
            "F1 一次只能定向一个 target_unit：" + ",".join(unique[:6]))
    if not unique:
        return ""
    target = unique[0]
    try:
        # 复用 Store 的 ID 规则，但不加载任何 Unit。
        if not target or any(c not in
                             "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                             for c in target):
            raise ValueError
    except ValueError as exc:
        raise TargetedReworkError(f"target_unit 非法：{target!r}") from exc
    return target


def _journal_path(qs: QuadStore, request_id: str) -> Path:
    return qs.root / _JOURNAL_DIR / f"{qs._safe_id(request_id)}.json"


def _write_journal(qs: QuadStore, journal: dict) -> None:
    qs._atomic(_journal_path(qs, journal["request_id"]), journal)


def _check_reopenable(qs: QuadStore, unit, *, root_id: str,
                      acting_attempt: str, acting_unit: str = "") -> None:
    uid = unit.unit_id
    if str(unit.topic_id or "") != qs.topic:
        raise TargetedReworkError(f"Unit 不属于当前 Topic：{uid}")
    if unit.control_state == ControlState.RETIRED.value or unit.superseded_by:
        raise TargetedReworkError(f"Unit 已退役/被替代：{uid}")
    if unit.control_state != ControlState.RUNNING.value:
        raise TargetedReworkError(f"Unit 控制态不可自动重开：{uid}/{unit.control_state}")
    active = str(unit.active_attempt_id or "")
    allowed_actor = uid == root_id or (acting_unit and uid == acting_unit)
    if active and not (allowed_actor and acting_attempt and active == acting_attempt):
        raise TargetedReworkError(f"Unit 有活跃执行会话：{uid}")


#: 有界防死循环：同一条父→子边连续相同错误 / 总打回次数上限。
MAX_REJECTS_PER_EDGE = 3
MAX_SAME_FINGERPRINT = 2


def _direct_child_on_path(by_id: dict, parent_id: str, target: str) -> str:
    """返回 parent 到 target 路径上的直接子节点；不满足树关系即拒绝。"""
    if target == parent_id:
        raise TargetedReworkError("不能把目标本身作为自己的子节点打回")
    current = by_id.get(target)
    if current is None:
        raise TargetedReworkError(f"目标 Unit 不存在：{target}")
    seen = {target}
    while current.parent_id and current.parent_id != parent_id:
        parent = by_id.get(current.parent_id)
        if parent is None:
            raise TargetedReworkError(f"目标祖先不存在：{current.parent_id}")
        if parent.unit_id in seen:
            raise TargetedReworkError(f"目标祖先链存在环：{parent.unit_id}")
        seen.add(parent.unit_id)
        current = parent
    if current.parent_id != parent_id:
        raise TargetedReworkError(f"目标不在 {parent_id} 的子树内：{target}")
    return current.unit_id


def _resolve_reject_nodes(qs: QuadStore, by_id: dict, parent_id: str,
                          child_id: str, target: str):
    parent_id = qs._safe_id(parent_id)
    child_id = qs._safe_id(child_id)
    target = qs._safe_id(target or child_id)
    if parent_id not in by_id:
        raise TargetedReworkError(f"父 Unit 不存在：{parent_id}")
    if child_id not in by_id:
        raise TargetedReworkError(f"子 Unit 不存在：{child_id}")
    parent = by_id[parent_id]
    child = by_id[child_id]
    if child.parent_id != parent_id or child_id not in (parent.children_ids or []):
        raise TargetedReworkError(
            f"严格逐层打回：{child_id} 不是 {parent_id} 的直接子节点（禁止跨层穿透）")
    path = [target]
    cur = target
    while cur != child_id:
        node = by_id.get(cur)
        if node is None:
            raise TargetedReworkError(f"深层目标不存在：{cur}")
        if not node.parent_id or node.parent_id not in by_id:
            raise TargetedReworkError(
                f"深层目标不在 {child_id} 子树内：{target}")
        cur = node.parent_id
        path.append(cur)
    path.reverse()
    if target not in by_id:
        raise TargetedReworkError(f"target_unit 不存在：{target}")
    return parent_id, child_id, target, by_id[target], path


def _resolve_reject_root(qs: QuadStore, by_id: dict, root_id: str,
                         target_unit) -> str:
    if not root_id:
        probe = target_unit
        seen_probe = {probe.unit_id}
        while probe.parent_id:
            nxt = by_id.get(probe.parent_id)
            if nxt is None:
                raise TargetedReworkError(f"祖先不存在：{probe.parent_id}")
            if nxt.unit_id in seen_probe:
                raise TargetedReworkError(f"祖先链存在环：{nxt.unit_id}")
            seen_probe.add(nxt.unit_id)
            probe = nxt
        root_id = probe.unit_id
    root_id = qs._safe_id(root_id)
    if root_id not in by_id:
        raise TargetedReworkError(f"根 Unit 不存在：{root_id}")
    return root_id


def _reject_ancestors(by_id: dict, target_unit, root_id: str) -> list[str]:
    ancestors: list[str] = []
    seen = {target_unit.unit_id}
    current = target_unit
    while current.parent_id:
        p = current.parent_id
        if p in seen:
            raise TargetedReworkError(f"target 祖先链存在环：{p}")
        if p not in by_id:
            raise TargetedReworkError(f"target 祖先不存在：{p}")
        ancestors.append(p)
        seen.add(p)
        current = by_id[p]
    if ancestors[-1:] != [root_id] or current.unit_id != root_id:
        raise TargetedReworkError("target 不在当前根 Unit 树内")
    return ancestors


def _check_reject_ancestors(qs, by_id: dict, ancestors: list[str],
                            root_id: str, acting_attempt: str,
                            acting_unit: str) -> None:
    for uid in ancestors:
        unit = by_id[uid]
        _check_reopenable(qs, unit, root_id=root_id,
                          acting_attempt=acting_attempt, acting_unit=acting_unit)
        if unit.phase not in _ALLOWED_ANCESTOR_PHASES:
            raise TargetedReworkError(
                f"祖先当前阶段不能安全撤销完成：{uid}/{unit.phase}")


def _add_downstream_ancestors(qs, by_id: dict, root_id: str,
                              affected: set, ancestors: list[str],
                              acting_attempt: str, acting_unit: str) -> bool:
    added = False
    for uid in list(affected):
        if uid in ancestors:
            continue
        seen_chain = {uid}
        current_local = by_id[uid]
        while current_local.parent_id:
            p = current_local.parent_id
            if p in seen_chain:
                raise TargetedReworkError(f"下游祖先链存在环：{p}")
            if p not in by_id:
                raise TargetedReworkError(f"下游祖先不存在：{p}")
            seen_chain.add(p)
            if p not in affected:
                unit = by_id[p]
                _check_reopenable(qs, unit, root_id=root_id,
                                  acting_attempt=acting_attempt,
                                  acting_unit=acting_unit)
                if unit.phase not in _ALLOWED_ANCESTOR_PHASES:
                    raise TargetedReworkError(
                        f"下游祖先当前阶段不能撤销完成：{p}/{unit.phase}")
                ancestors.append(p)
                affected.add(p)
                added = True
            current_local = by_id[p]
        if current_local.unit_id != root_id:
            raise TargetedReworkError(f"下游不在当前根 Unit 树内：{uid}")
    return added


def _add_downstream_dependents(qs, units: list, root_id: str, affected: set,
                               acting_attempt: str, acting_unit: str) -> bool:
    added = False
    for unit in units:
        uid = unit.unit_id
        if uid in affected or not affected.intersection(unit.depends_on or []):
            continue
        _check_reopenable(qs, unit, root_id=root_id,
                          acting_attempt=acting_attempt, acting_unit=acting_unit)
        if unit.phase != QuadPhase.COMPLETED.value:
            raise TargetedReworkError(
                f"下游不是已完成态，拒绝合并返工：{uid}/{unit.phase}")
        affected.add(uid)
        added = True
    return added


def _expand_reject_closure(qs, by_id: dict, units: list, root_id: str,
                           target: str, ancestors: list[str],
                           acting_attempt: str, acting_unit: str) -> set:
    affected = {target, *ancestors}
    changed = True
    while changed:
        changed = _add_downstream_ancestors(
            qs, by_id, root_id, affected, ancestors,
            acting_attempt, acting_unit)
        if _add_downstream_dependents(
                qs, units, root_id, affected, acting_attempt, acting_unit):
            changed = True
    return affected


def _load_reject_task_ids(qs, affected: set) -> dict[str, dict[str, list[str]]]:
    from agent_stack.flow.unit_tasks import normalize_plan
    task_ids: dict[str, dict[str, list[str]]] = {}
    for uid in affected:
        plan_path = qs.root / uid / "phase1_plan.json"
        try:
            raw_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            tasks = normalize_plan(raw_plan)
        except (OSError, ValueError, TypeError) as exc:
            raise TargetedReworkError(
                f"受影响 Unit 的 C1 计划不可用，拒绝自动重开：{uid}/{exc}") from exc
        task_ids[uid] = {
            "executor": [t["id"] for t in tasks if t.get("kind") == "executor"],
            "explorer": [t["id"] for t in tasks if t.get("kind") == "explorer"],
        }
    return task_ids


def _reject_unit_update(unit, *, uid: str, root_id: str, phase: str,
                        consumed_f1_round: int | None) -> dict:
    rounds = dict(unit.rounds or {})
    if uid == root_id:
        rounds = {"F1": int(rounds.get("F1") or 0)}
        if consumed_f1_round is not None:
            rounds["F1"] = max(rounds["F1"], int(consumed_f1_round))
    else:
        rounds = {}
    context = dict(unit.inherit_context or {})
    if phase == QuadPhase.WAITING_CHILDREN.value and unit.children_ids:
        context.pop("child_deliverables", None)
        context.pop("child_deliverables_ref", None)
        context.pop("child_deliverables_count", None)
    return {
        "epoch": int(unit.epoch) + 1,
        "rev": int(unit.rev) + 1,
        "checks": {}, "rounds": rounds,
        "failure_reason": "", "replan_pending": False,
        "infra_streak": 0, "last_infra_at": "",
        "inherit_context": context,
        "mode": (QuadPhase.EXECUTING.value
                 if phase == QuadPhase.EXECUTING.value else unit.mode),
        "phase_mode": ("REVERSE" if phase in {
            QuadPhase.WAITING_CHILDREN.value, QuadPhase.EXECUTING.value}
            else "FORWARD"),
        "macro_subdivision_used": bool(unit.children_ids)
        if phase == QuadPhase.WAITING_CHILDREN.value
        else unit.macro_subdivision_used,
    }


def _reject_blockers(unit, uid: str, phases: dict[str, str],
                     by_id: dict) -> list[str]:
    def incomplete(x: str) -> bool:
        return x not in by_id or phases.get(x, by_id[x].phase) \
            != QuadPhase.COMPLETED.value

    blockers = [x for x in (unit.depends_on or []) if incomplete(x)]
    if phases[uid] == QuadPhase.WAITING_CHILDREN.value:
        blockers.extend(x for x in unit.children_ids if incomplete(x))
    return sorted(set(blockers))


def _build_reject_updates(by_id: dict, affected: set, ancestors: list[str],
                          root_id: str,
                          consumed_f1_round: int | None) -> tuple[dict, dict]:
    phases: dict[str, str] = {}
    updates: dict[str, dict] = {}
    for uid in affected:
        unit = by_id[uid]
        phase = (QuadPhase.WAITING_CHILDREN.value
                 if uid in ancestors or unit.children_ids
                 else QuadPhase.EXECUTING.value)
        phases[uid] = phase
        updates[uid] = _reject_unit_update(
            unit, uid=uid, root_id=root_id, phase=phase,
            consumed_f1_round=consumed_f1_round)
    for uid in affected:
        blockers = _reject_blockers(by_id[uid], uid, phases, by_id)
        updates[uid]["blocked_by"] = blockers
        updates[uid]["schedule_state"] = (
            ScheduleState.BLOCKED.value if blockers
            else ScheduleState.READY.value)
    return phases, updates


def _build_reject_plan(qs: QuadStore, *, root_id: str, parent_id: str,
                       child_id: str, target: str, ticket: dict,
                       acting_attempt: str = "", acting_unit: str = "",
                       reason: str = "", evidence: list[str] | None = None,
                       consumed_f1_round: int | None = None) -> dict:
    """严格逐层打回的闭包计划：只允许打回直接子节点，深层目标逐层传导。"""
    units = qs.list()
    by_id = {u.unit_id: u for u in units}
    parent_id, child_id, target, target_unit, path = _resolve_reject_nodes(
        qs, by_id, parent_id, child_id, target)
    root_id = _resolve_reject_root(qs, by_id, root_id, target_unit)
    _check_reopenable(qs, target_unit, root_id=root_id,
                      acting_attempt=acting_attempt, acting_unit=acting_unit)
    if target_unit.phase != QuadPhase.COMPLETED.value:
        raise TargetedReworkError(
            f"被打回目标必须已完成：{target}/{target_unit.phase}")
    ancestors = _reject_ancestors(by_id, target_unit, root_id)
    _check_reject_ancestors(qs, by_id, ancestors, root_id,
                            acting_attempt, acting_unit)
    affected = _expand_reject_closure(
        qs, by_id, units, root_id, target, ancestors,
        acting_attempt, acting_unit)
    task_ids = _load_reject_task_ids(qs, affected)
    expected_revs = {uid: int(by_id[uid].rev) for uid in affected}
    expected_epochs = {uid: int(by_id[uid].epoch) for uid in affected}
    phases, updates = _build_reject_updates(
        by_id, affected, ancestors, root_id, consumed_f1_round)
    reject_chain = [{"parent_id": (parent_id if i == 0 else path[i - 1]),
                     "child_id": node} for i, node in enumerate(path)]
    return {
        "version": 2, "root_id": root_id, "target_unit": target,
        "entry_parent_id": parent_id, "entry_child_id": child_id,
        "acting_unit": acting_unit or parent_id,
        "reject_chain": reject_chain,
        "ticket": dict(ticket or {}),
        "error_fingerprint": str((ticket or {}).get("error_fingerprint") or ""),
        "gate": str((ticket or {}).get("gate") or ""),
        "affected_unit_ids": sorted(affected, key=lambda x: (by_id[x].created_seq, x)),
        "ancestor_ids": ancestors, "phases": phases,
        "expected_revs": expected_revs, "expected_epochs": expected_epochs,
        "task_ids": task_ids,
        "updates": updates, "reason": str(reason or "")[:1000],
        "evidence": [str(x)[:500] for x in (evidence or [])[:8]],
        "defects": list((ticket or {}).get("defects") or [])[:12],
        "status": "prepared", "created_at": now(),
    }


def build_plan(qs: QuadStore, root_id: str, target: str, *,
               acting_attempt: str = "", reason: str = "",
               evidence: list[str] | None = None,
               consumed_f1_round: int | None = None,
               ticket: dict | None = None) -> dict:
    """兼容入口：从 root 发起严格逐层打回（深层目标传导到直接子节点）。

    只接受 root 子树内的目标；容器目标不再被拒绝，而是由对应直接子节点
    先承接，必要时逐层向下传导。物理上每一步都只打回直接子节点。
    """
    units = qs.list()
    by_id = {u.unit_id: u for u in units}
    root_id = qs._safe_id(root_id)
    target = qs._safe_id(target)
    if root_id not in by_id:
        raise TargetedReworkError(f"根 Unit 不存在：{root_id}")
    if target not in by_id:
        raise TargetedReworkError(f"target_unit 不存在：{target}")
    if target == root_id:
        raise TargetedReworkError("不能打回根 Unit 本身")
    direct = _direct_child_on_path(by_id, root_id, target)
    t = dict(ticket or {})
    t.setdefault("target_unit", target)
    return _build_reject_plan(
        qs, root_id=root_id, parent_id=root_id, child_id=direct,
        target=target, ticket=t, acting_attempt=acting_attempt,
        acting_unit=root_id, reason=reason, evidence=evidence,
        consumed_f1_round=consumed_f1_round)


def _history_path(qs: QuadStore, parent_id: str) -> Path:
    return qs.root / qs._safe_id(parent_id) / "reject_history.json"


def reject_history(qs: QuadStore, parent_id: str) -> dict:
    data = qs._read(_history_path(qs, parent_id))
    if not isinstance(data, dict) or not isinstance(data.get("edges"), dict):
        return {"edges": {}}
    return data


def _record_reject_history(qs: QuadStore, parent_id: str, child_id: str,
                           ticket_id: str, fingerprint: str,
                           request_id: str = "") -> None:
    history = reject_history(qs, parent_id)
    rows = history["edges"].setdefault(child_id, [])
    if not isinstance(rows, list):
        rows = []
        history["edges"][child_id] = rows
    if any(isinstance(r, dict) and r.get("ticket_id") == ticket_id for r in rows):
        return
    rows.append({"ticket_id": ticket_id, "request_id": request_id,
                 "error_fingerprint": fingerprint, "at": now()})
    history["edges"][child_id] = rows[-50:]
    qs._atomic(_history_path(qs, parent_id), history)


def _reject_limit_reason(qs: QuadStore, parent_id: str, child_id: str,
                         fingerprint: str, *, max_rejects: int = MAX_REJECTS_PER_EDGE,
                         max_same: int = MAX_SAME_FINGERPRINT) -> str:
    rows = (reject_history(qs, parent_id).get("edges") or {}).get(child_id) or []
    if not isinstance(rows, list):
        return ""
    if len(rows) >= max(1, int(max_rejects)):
        return f"打回次数超限：{len(rows)}/{max_rejects}（{parent_id}→{child_id}）"
    same = 0
    for row in reversed(rows):
        if isinstance(row, dict) and row.get("error_fingerprint") == fingerprint:
            same += 1
        else:
            break
    # 含本次待签发 RejectTicket：连续两次报相同错误指纹即触顶。
    if same + 1 >= max(1, int(max_same)):
        return (f"连续相同错误指纹超限：{same + 1}/{max_same}"
                f"（{parent_id}→{child_id} fp={fingerprint[:12]}）")
    return ""


def _ticket_path(qs: QuadStore, parent_id: str, request_id: str) -> Path:
    return qs.root / qs._safe_id(parent_id) / "reject_tickets" / f"{qs._safe_id(request_id)}.json"


def _escalate_reject(qs: QuadStore, parent_id: str, child_id: str,
                     ticket: dict, request_id: str, reason: str) -> dict:
    """触顶软着陆：不判整棵树死刑，安全点暂停并唤醒树外 Topic Manager。"""
    from agent_stack.flow import quad_intervention as QI

    record = {
        "version": 1, "request_id": request_id, "parent_id": parent_id,
        "child_id": child_id, "status": "escalated", "reason": reason[:500],
        "ticket": dict(ticket or {}), "created_at": now(),
        "history": reject_history(qs, parent_id).get("edges", {}).get(child_id, []),
    }
    qs._atomic(_ticket_path(qs, parent_id, request_id), record)
    qs.append_event(parent_id, {
        "event": "unit.reject.escalated", "request_id": request_id,
        "child_id": child_id, "why": reason[:300],
        "error_fingerprint": str((ticket or {}).get("error_fingerprint") or "")[:64]})
    try:
        QI.request_pause(qs.topics, qs.topic, parent_id,
                         request_id=f"guard-{request_id}"[:96],
                         who="reject-guard")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（暂停失败仍保留治理请求与事件，下一拍重试）
        qs.append_event(parent_id, {
            "event": "unit.reject.pause_failed",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    try:
        from agent_stack.flow import quad_governance as QG
        QG.request_review(qs.topics, qs.topic, parent_id,
                          kind="reject_limit", ticket=record,
                          reason=reason)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（治理模块不可用时事件仍留痕）
        qs.append_event(parent_id, {
            "event": "unit.manager.requested", "kind": "reject_limit",
            "request_id": request_id,
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    return {"ok": False, "escalated": True, "request_id": request_id,
            "parent_id": parent_id, "child_id": child_id,
            "error_fingerprint": str((ticket or {}).get("error_fingerprint") or ""),
            "reason": reason}


def make_reject_ticket(parent_id: str, child_id: str, *, defects: list | None = None,
                       failure_logs: list | None = None,
                       unmet_goals: list | None = None,
                       error_fingerprint: str = "", gate: str = "",
                       reason: str = "", target_unit: str = "",
                       evidence: list | None = None) -> dict:
    """构造标准 RejectTicket：失败日志 + 未满足目标 + error_fingerprint。"""
    ticket = {
        "gate": str(gate or ""), "reason": str(reason or "")[:1000],
        "defects": list(defects or [])[:12],
        "failure_logs": [str(x)[:800] for x in (failure_logs or [])[:12]],
        "unmet_goals": [str(x)[:500] for x in (unmet_goals or [])[:12]],
        "evidence": [str(x)[:500] for x in (evidence or [])[:8]],
        "parent_id": str(parent_id or ""), "child_id": str(child_id or ""),
    }
    if target_unit:
        ticket["target_unit"] = str(target_unit)
    fp = str(error_fingerprint or "").strip()
    if not fp:
        fp = _json_fingerprint({
            "parent_id": ticket["parent_id"], "child_id": ticket["child_id"],
            "target_unit": ticket.get("target_unit", ""),
            "defects": ticket["defects"], "failure_logs": ticket["failure_logs"],
            "unmet_goals": ticket["unmet_goals"], "reason": ticket["reason"],
        })[:32]
    ticket["error_fingerprint"] = fp
    return ticket


def _resolve_reject_edge(qs: QuadStore, parent_id: str, child_id: str,
                         ticket: dict):
    """校验逐层打回关系并定位目标节点；返回 (parent_id, child_id, child, target)。"""
    parent_id = qs._safe_id(parent_id)
    child_id = qs._safe_id(child_id)
    units = qs.list()
    by_id = {u.unit_id: u for u in units}
    if parent_id not in by_id:
        raise TargetedReworkError(f"父 Unit 不存在：{parent_id}")
    if child_id not in by_id:
        raise TargetedReworkError(f"子 Unit 不存在：{child_id}")
    parent = by_id[parent_id]
    child = by_id[child_id]
    if child.parent_id != parent_id or child_id not in (parent.children_ids or []):
        raise TargetedReworkError(
            f"严格逐层打回：{child_id} 不是 {parent_id} 的直接子节点（禁止跨层穿透）")
    target = str(ticket.get("target_unit") or ticket.get("descendant_target")
                 or child_id).strip()
    target = qs._safe_id(target)
    # 目标必须在 child 子树内。
    probe = target
    while probe != child_id:
        node = by_id.get(probe)
        if node is None or not node.parent_id:
            raise TargetedReworkError(f"跨层打回被拒绝：{target} 不在 {child_id} 子树内")
        probe = node.parent_id
    return parent_id, child_id, child, target


def _fill_reject_ticket(ticket: dict, parent_id: str, child_id: str,
                        target: str, reason: str,
                        evidence: list[str] | None, defects: list | None
                        ) -> str:
    """补齐 RejectTicket 的默认字段并返回 error_fingerprint。"""
    if defects and not ticket.get("defects"):
        ticket["defects"] = list(defects)[:12]
    if evidence and not ticket.get("evidence"):
        ticket["evidence"] = [str(x)[:500] for x in list(evidence)[:8]]
    ticket.setdefault("failure_logs",
                      [str(x)[:800] for x in (ticket.get("failure_logs")
                                              or ticket.get("evidence") or [])[:12]])
    ticket.setdefault("unmet_goals",
                      [str(x)[:500] for x in (ticket.get("unmet_goals")
                                              or ticket.get("defects") or [])[:12]])
    if not ticket.get("error_fingerprint"):
        material = {"parent_id": parent_id, "child_id": child_id,
                    "target_unit": target,
                    "defects": ticket.get("defects") or [],
                    "failure_logs": ticket.get("failure_logs") or [],
                    "unmet_goals": ticket.get("unmet_goals") or [],
                    "reason": reason or ticket.get("reason") or ""}
        ticket["error_fingerprint"] = _json_fingerprint(material)[:32]
    fp = str(ticket["error_fingerprint"])
    ticket["parent_id"] = parent_id
    ticket["child_id"] = child_id
    ticket.setdefault("target_unit", target)
    return fp


def _reject_request_id(qs: QuadStore, ticket: dict, parent_id: str,
                       child_id: str, target: str, child, fp: str,
                       request_id: str) -> str:
    rid = str(request_id or ticket.get("request_id") or ticket.get("ticket_id")
              or "").strip()
    if not rid:
        rid = "rej-" + _json_fingerprint({
            "topic": qs.topic, "parent": parent_id, "child": child_id,
            "target": target, "fp": fp,
            "child_rev": int(child.rev), "child_epoch": int(child.epoch)})[:24]
    rid = qs._safe_id(rid)
    ticket["ticket_id"] = str(ticket.get("ticket_id") or rid)
    ticket["request_id"] = rid
    return rid


def reject_child(qs: QuadStore, parent_id: str, child_id: str,
                 ticket: dict | None = None, *, root_id: str = "",
                 acting_attempt: str = "", acting_unit: str = "",
                 request_id: str = "", reason: str = "",
                 evidence: list[str] | None = None,
                 defects: list | None = None,
                 consumed_f1_round: int | None = None,
                 max_rejects: int = MAX_REJECTS_PER_EDGE,
                 max_same: int = MAX_SAME_FINGERPRINT) -> dict:
    """通用逐层打回：parent 只能打回自己的直接子节点（child_id）。"""
    ticket = dict(ticket or {})
    parent_id, child_id, child, target = _resolve_reject_edge(
        qs, parent_id, child_id, ticket)
    fp = _fill_reject_ticket(ticket, parent_id, child_id, target, reason,
                             evidence, defects)
    rid = _reject_request_id(qs, ticket, parent_id, child_id, target, child,
                             fp, request_id)
    limit = _reject_limit_reason(qs, parent_id, child_id, fp,
                                 max_rejects=max_rejects, max_same=max_same)
    if limit:
        return _escalate_reject(qs, parent_id, child_id, ticket, rid, limit)
    plan = _build_reject_plan(
        qs, root_id=root_id, parent_id=parent_id, child_id=child_id,
        target=target, ticket=ticket, acting_attempt=acting_attempt,
        acting_unit=acting_unit or parent_id,
        reason=reason or str(ticket.get("reason") or ""),
        evidence=evidence if evidence is not None else ticket.get("evidence"),
        consumed_f1_round=consumed_f1_round)
    plan["request_id"] = rid
    plan["defects"] = list(ticket.get("defects") or [])[:12]
    plan["reject_edge"] = {
        "parent_id": parent_id, "child_id": child_id,
        "ticket_id": ticket["ticket_id"], "error_fingerprint": fp,
    }
    result = apply(qs, plan, acting_attempt=acting_attempt)
    if result.get("ok"):
        result.update({"parent_id": parent_id, "child_id": child_id,
                       "error_fingerprint": fp, "request_id": rid})
    return result


def finalize_fingerprint(plan: dict) -> dict:
    """request_id/defects 加入后生成稳定指纹；status 变化不参与。"""
    material = {k: v for k, v in plan.items()
                if k not in {"fingerprint", "status", "completed_at",
                             "abandon_reason", "last_conflict", "partial_commit"}}
    plan["fingerprint"] = _json_fingerprint(material)
    return plan


def _archive(qs: QuadStore, journal: dict) -> None:
    from agent_stack.flow import quad_intervention as QI

    request = {
        "request_id": journal["request_id"],
        "unit_id": journal["root_id"],
        "decision": "targeted_rework",
        "reason": journal["reason"], "evidence": journal["evidence"],
        "who": "quad-f1", "created_at": journal["created_at"],
        "affected_unit_ids": journal["affected_unit_ids"],
        "target_unit": journal["target_unit"],
    }
    for uid in journal["affected_unit_ids"]:
        unit = qs.load(uid)
        node = qs.root / uid
        archive = (node / "interventions" / request["request_id"]
                   / "archive" / uid)
        if archive.is_dir() and (archive / "manifest.json").is_file():
            # 崩溃重放不得把已经清空的 live 目录再归档成一份空快照。
            continue
        expected_rev = int(journal["expected_revs"][uid]) + 1
        expected_epoch = int(journal["expected_epochs"][uid]) + 1
        if unit.rev == expected_rev and int(unit.epoch) == expected_epoch:
            continue
        if unit.rev > expected_rev or int(unit.epoch) > expected_epoch:
            # 新 epoch 已继续推进（context_handoff 可能被后续交接覆盖，
            # 不能只看 last_targeted_rework 标记）：live 目录属于新工作。
            continue
        marked = str((unit.context_handoff or {}).get("last_targeted_rework") or "")
        if marked == journal["request_id"]:
            continue
        QI._archive_unit(qs.topics, qs.topic, uid, request)


def _task_id_sets(journal: dict, uid: str):
    """取出该 Unit 的 executor/explorer task id 集合（缺省为空）。"""
    ids = (journal.get("task_ids") or {}).get(uid) or {}
    executor_ids = {str(x) for x in (ids.get("executor") or [])}
    explorer_ids = {str(x) for x in (ids.get("explorer") or [])}
    return executor_ids, explorer_ids


def _load_task_runs(node: Path):
    """读取 task_runs.json；损坏/结构非法时回退空 tasks（不能当成全部完成）。"""
    state_path = node / "task_runs.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8")) \
            if state_path.is_file() else {"tasks": {}}
    except (OSError, ValueError):
        # 损坏状态不能被当成“全部完成”；先归档，再以空 runs 让计划任务重跑。
        state = {"tasks": {}}
    if not isinstance(state, dict) or not isinstance(state.get("tasks"), dict):
        state = {"tasks": {}}
    return state, state_path


def _invalidate_task_rows(state: dict, executor_ids: set, explorer_ids: set,
                          request_id: str) -> None:
    """把 executor task 标为 needs_rework；纯 explorer task（非 executor）保留。"""
    for tid, row in list(state["tasks"].items()):
        preserve_explorer = tid in explorer_ids and tid not in executor_ids
        if isinstance(row, dict) and not preserve_explorer:
            row.update({"status": "needs_rework", "review_gate": "F1-targeted",
                        "invalidated_by": request_id})


def _rework_feedback_text(journal: dict, uid: str) -> str:
    """汇总终审原因；目标 Unit 且带缺陷时追加 where/what/fix 清单。"""
    defects = journal.get("defects") or []
    text = journal["reason"] or "根终审要求重新执行"
    if uid == journal["target_unit"] and defects:
        text += "\n" + "\n".join(
            f"- {d.get('where', '')}: {d.get('what', '')} 修复：{d.get('fix', '')}"
            for d in defects if isinstance(d, dict))
    return text


def _write_executor_feedback(qs: QuadStore, node: Path, executor_ids: set,
                            journal: dict, text: str) -> None:
    """为每个 executor task 落 targeted_rework 反馈文件。"""
    feedback_dir = node / "task_feedback"
    feedback_dir.mkdir(parents=True, exist_ok=True)
    defects = journal.get("defects") or []
    for tid in sorted(executor_ids):
        qs._atomic(feedback_dir / f"executor-{tid}.json", {
            "kind": "targeted_rework", "gate": "F1", "task_id": tid,
            "request_id": journal["request_id"],
            "target_unit": journal["target_unit"],
            "defects": defects, "feedback": text,
        })


def _invalidate_tasks(qs: QuadStore, uid: str, journal: dict) -> None:
    """只让 executor task 失去 completed 跳过标记；C1/C2 材料保留。"""
    node = qs.root / uid
    executor_ids, explorer_ids = _task_id_sets(journal, uid)
    state, state_path = _load_task_runs(node)
    _invalidate_task_rows(
        state, executor_ids, explorer_ids, str(journal["request_id"]))
    qs._atomic(state_path, state)
    text = _rework_feedback_text(journal, uid)
    _write_executor_feedback(qs, node, executor_ids, journal, text)


def _cleanup(qs: QuadStore, journal: dict) -> None:
    import shutil

    for uid in journal["affected_unit_ids"]:
        unit = qs.load(uid)
        expected_rev = int(journal["expected_revs"][uid]) + 1
        expected_epoch = int(journal["expected_epochs"][uid]) + 1
        if unit.rev > expected_rev or int(unit.epoch) > expected_epoch:
            # 提交后新 epoch 已经继续跑过：checks/phase3_aggregated/task_runs
            # 属于新 epoch 的工作，恢复收尾时不能再按旧 journal 清掉。
            # 以 rev/epoch 是否越过提交点为准；last_targeted_rework 可能被
            # 后续交接覆盖，只看标记会误清新 epoch 的产物。
            continue
        marked = str((unit.context_handoff or {}).get("last_targeted_rework") or "")
        if marked == journal["request_id"] and (
                unit.rev != expected_rev or int(unit.epoch) != expected_epoch):
            continue
        node = qs.root / uid
        for name in ("checks", "phase3_aggregated", "task_feedback",
                     "forward_out", "reverse_out", "private"):
            path = node / name
            if path.is_symlink() or path.is_file() \
                or getattr(path, "is_junction", lambda: False)():
                path.unlink(missing_ok=True)
            elif path.exists():
                shutil.rmtree(path)
        for name in ("visibility_forward.json", "visibility_reverse.json",
                     "phase1_warnings.json"):
            (node / name).unlink(missing_ok=True)
        if unit.children_ids:
            (node / "child_deliverables.json").unlink(missing_ok=True)
            # 祖先恢复后应等待既有子树，不能按旧 C4 决策重新创建孩子。
            (node / "phase4_subdivision.json").unlink(missing_ok=True)
        for path in node.glob("*_feedback.txt"):
            if path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)
        _invalidate_tasks(qs, uid, journal)


def _has_event(qs: QuadStore, uid: str, request_id: str) -> bool:
    path = qs.root / uid / "events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（事件尾行可能半写；跳过坏行继续查找本 request_id，重复事件不会造成状态推进）
            continue
        if row.get("event") == "unit.rework.targeted" \
                and row.get("request_id") == request_id:
            return True
    return False


def _apply_locked(qs: QuadStore, journal: dict, *, acting_attempt: str) -> dict:
    """在一个 Store 锁内校验并写入所有尚未提交的 Unit。"""
    expected_revs = journal["expected_revs"]
    expected_epochs = journal["expected_epochs"]
    updates = journal["updates"]
    phases = journal["phases"]
    pending: list[str] = []
    recs = {}
    for uid in journal["affected_unit_ids"]:
        rec = qs.load(uid)
        recs[uid] = rec
        marked = str((rec.context_handoff or {}).get("last_targeted_rework") or "")
        if marked == journal["request_id"]:
            # 该 Unit 已提交过这份定向重开；提交后新 epoch 继续推进
            # （rev/epoch 再前进）是正常执行而非冲突：重放/恢复时跳过它，
            # 否则一次崩溃 + 一次正常执行就会让恢复永远卡死。
            continue
        if rec.rev != int(expected_revs[uid]) \
                or int(rec.epoch) != int(expected_epochs[uid]):
            raise TargetedReworkConflict(
                f"定向返工 CAS 冲突：{uid} expected rev={expected_revs[uid]}/"
                f"epoch={expected_epochs[uid]} actual={rec.rev}/{rec.epoch}")
        _check_reopenable(qs, rec, root_id=journal["root_id"],
                          acting_attempt=acting_attempt,
                          acting_unit=str(journal.get("acting_unit") or ""))
        pending.append(uid)
    for uid in pending:
        rec = recs[uid]
        fields = dict(updates[uid])
        fields["context_handoff"] = {
            **dict(rec.context_handoff or {}),
            "last_targeted_rework": journal["request_id"],
        }
        d = rec.to_dict()
        d.update(fields)
        d["phase"] = phases[uid]
        d["rev"] = rec.rev + 1
        qs._write(type(rec).from_dict(d))
    return recs


def _replay_existing_journal(qs: QuadStore, path: Path, journal: dict,
                             request_id: str) -> dict:
    """重放已存在的同 request_id 日志：abandoned 留审计副本，指纹不符拒绝，
    一致则以旧日志为准。"""
    if not path.exists():
        return journal
    saved = qs._read(path)
    if saved.get("status") == "abandoned":
        # 旧计划在 CAS 前已失效：保留审计副本，允许同一 F1 回合
        # 用最新 rev/epoch 重建计划，而不是永久阻塞 step。
        archive = path.with_name(
            path.name + f".abandoned-{__import__('uuid').uuid4().hex[:8]}")
        qs._atomic(archive, saved)
        return journal
    if saved.get("fingerprint") != journal.get("fingerprint"):
        raise TargetedReworkConflict("request_id 已用于不同定向返工")
    return saved


def _has_partial_commit(qs: QuadStore, journal: dict, request_id: str) -> bool:
    """是否已有任意受影响 Unit 进入新 epoch（或日志已 committed）。"""
    any_committed = any(
        str((qs.load(uid).context_handoff or {})
            .get("last_targeted_rework") or "") == request_id
        for uid in journal["affected_unit_ids"])
    return bool(any_committed or journal.get("status") == "committed")


def _handle_apply_conflict(qs: QuadStore, path: Path, journal: dict,
                           exc: TargetedReworkConflict,
                           request_id: str) -> dict:
    """CAS 冲突处置：部分提交则保留状态并拒绝放弃；零提交则标 abandoned 返回。"""
    if _has_partial_commit(qs, journal, request_id):
        # 部分 Unit 已进入新 epoch，绝不能把 journal 标成
        # abandoned：剩余 COMPLETED Unit 会被调度器永久跳过，
        # 旧 manifest 也可能继续进入 F1。保留 prepared/committed
        # 状态，交给 step 显式失败升级或人工核对后恢复。
        journal["last_conflict"] = str(exc)[:300]
        journal["partial_commit"] = True
        qs._atomic(path, journal)
        qs.append_event(journal["root_id"], {
            "event": "unit.rework.commit_conflict",
            "request_id": request_id,
            "target_unit": journal.get("target_unit", ""),
            "partial_commit": True, "why": str(exc)[:300]})
        raise TargetedReworkConflict(
            f"定向返工已有部分提交，拒绝放弃剩余闭包：{exc}",
            partial_commit=True) from exc
    # 没有任何 Unit 提交：计划在 CAS 前已失效，可保留审计副本并
    # abandoned；F1 下一拍按最新 rev/epoch 重建，不阻塞 step。
    journal["status"] = "abandoned"
    journal["abandon_reason"] = str(exc)[:300]
    journal["partial_commit"] = False
    qs._atomic(path, journal)
    qs.append_event(journal["root_id"], {
        "event": "unit.rework.abandoned", "request_id": request_id,
        "target_unit": journal.get("target_unit", ""),
        "partial_commit": False, "why": str(exc)[:300]})
    return {"ok": False, "abandoned": True, "request_id": request_id,
            "partial_commit": False, "error": str(exc)}


def _emit_targeted_events(qs: QuadStore, journal: dict,
                          request_id: str) -> None:
    """为尚未记录 targeted 事件的受影响 Unit 补发重开事件。"""
    for uid in journal["affected_unit_ids"]:
        if _has_event(qs, uid, request_id):
            continue
        qs.append_event(uid, {
            "event": "unit.rework.targeted", "gate": "F1",
            "request_id": request_id,
            "target_unit": journal["target_unit"],
            "affected_unit_ids": journal["affected_unit_ids"],
            "resume_phase": journal["phases"][uid],
            "epoch": int(journal["expected_epochs"][uid]) + 1,
            "reason": journal["reason"][:300],
            "evidence": journal["evidence"], "who": "quad-f1",
        })


def _record_reject_edge_if_any(qs: QuadStore, journal: dict,
                              request_id: str) -> None:
    """若本次返工来自 reject_edge，补记拒绝历史与 applied ticket 审计副本。"""
    edge = journal.get("reject_edge")
    if not (isinstance(edge, dict) and edge.get("parent_id")
            and edge.get("child_id")):
        return
    _record_reject_history(
        qs, str(edge["parent_id"]), str(edge["child_id"]),
        str(edge.get("ticket_id") or request_id),
        str(edge.get("error_fingerprint") or ""),
        request_id=request_id)
    try:
        ticket = dict(journal.get("ticket") or {})
        ticket.update({"status": "applied", "request_id": request_id,
                       "parent_id": edge.get("parent_id"),
                       "child_id": edge.get("child_id"),
                       "error_fingerprint": edge.get("error_fingerprint"),
                       "applied_at": now()})
        qs._atomic(_ticket_path(qs, str(edge["parent_id"]), request_id),
                   {"version": 1, "request_id": request_id,
                    "parent_id": edge.get("parent_id"),
                    "child_id": edge.get("child_id"),
                    "status": "applied", "ticket": ticket,
                    "created_at": journal.get("created_at") or now()})
    except Exception:  # noqa: BLE001  # noqa: swallow（ticket 审计副本写失败不影响已提交的重开）
        pass


def apply(qs: QuadStore, journal: dict, *, acting_attempt: str = "") -> dict:
    """归档、CAS、清理并记事件；同 request_id 重放可恢复。"""
    request_id = journal["request_id"]
    finalize_fingerprint(journal)
    path = _journal_path(qs, request_id)
    with qs.escalation_control_locked():
        journal = _replay_existing_journal(qs, path, journal, request_id)
        _write_journal(qs, journal)
        _archive(qs, journal)
        with qs._locked():
            try:
                _apply_locked(qs, journal, acting_attempt=acting_attempt)
            except TargetedReworkConflict as exc:
                return _handle_apply_conflict(
                    qs, path, journal, exc, request_id)
            journal["status"] = "committed"
            _write_journal(qs, journal)
        _cleanup(qs, journal)
        _emit_targeted_events(qs, journal, request_id)
        _record_reject_edge_if_any(qs, journal, request_id)
        journal["status"] = "done"
        journal["completed_at"] = now()
        _write_journal(qs, journal)
    return {"ok": True, "request_id": request_id,
            "target_unit": journal["target_unit"],
            "affected_unit_ids": journal["affected_unit_ids"],
            "phases": journal["phases"]}


def request_id_for(root, target: str, f1_round: int) -> str:
    import hashlib

    raw = f"{root.topic_id}|{root.unit_id}|{root.epoch}|{root.rev}|{f1_round}|{target}"
    return "f1-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def recover_pending(qs: QuadStore) -> list[dict]:
    """flow 启动时续做上次未完成的 journal；done 文件直接跳过。"""
    directory = qs.root / _JOURNAL_DIR
    if not directory.is_dir():
        return []
    errors = []
    for path in sorted(directory.glob("*.json")):
        try:
            journal = qs._read(path)
        except (OSError, ValueError) as exc:
            # 损坏到读不出来的 journal 不能每个 step 重复报错把 Topic 卡死；
            # 改名隔离（.corrupt 不再匹配 *.json）留证后继续。
            try:
                path.replace(path.with_name(path.name + ".corrupt"))
            except OSError:  # noqa: BLE001 # noqa: swallow（隔离改名失败：下拍还会再报同一错误，不会更糟）
                pass
            errors.append({"request_id": path.stem,
                           "error": f"journal 不可读：{type(exc).__name__}: {exc}"[:300]})
            continue
        if not journal or journal.get("status") in {"done", "abandoned"}:
            continue
        try:
            apply(qs, journal)
        except Exception as exc:  # noqa: BLE001（逐 journal 汇总给 step，不能静默跳过坏恢复）
            errors.append({"request_id": journal.get("request_id") or path.stem,
                           "error": f"{type(exc).__name__}: {exc}"[:300],
                           "partial_commit": bool(
                               getattr(exc, "partial_commit", False)
                               or journal.get("partial_commit")
                               or journal.get("status") == "committed")})
    return errors


__all__ = [
    "TargetedReworkError", "TargetedReworkConflict", "target_from_verdict",
    "build_plan", "reject_child", "make_reject_ticket", "reject_history",
    "apply", "request_id_for", "recover_pending",
]
