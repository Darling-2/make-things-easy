"""申辩/反馈子域（从 quad_runner 小步拆出，行为等价）。

原样搬出：`_RESERVED_CONSTRAINT_KEYS`/`_sanitize_child_constraints`/
`_rebuttals_path`/`_pending_rebuttals`/`_save_pending_rebuttals`/
`_rebuttal_material_section`/`_consume_rebuttal_rulings`/`_record_rebuttals`
——子 Unit 约束防伪造 + REBUTTAL 持久化/材料注入/checker 裁决消费。
申辩不撤回缺陷、不放行，验证权威仍在控制面。
`quad_runner.py` 文件头 re-export，`QR._*` 引用面不变。
依赖：flow→flow（feedback_render/quad_plan_views）、contracts 仅注解。
"""

from __future__ import annotations

import json
from pathlib import Path

from agent_stack.contracts.unit import QuadUnit
from agent_stack.flow import feedback_render as FR
from agent_stack.flow import quad_delegation as QDL
from agent_stack.flow.quad_context import QuadContext
from agent_stack.flow.quad_plan_views import _node_dir, _read_json, _write_json


#: 子 Unit constraints 保留键：这些键进 inherit_context 后会被渲染为
#: 最高优先级（治理/人工指令）或当作控制面事实（契约/父级简报/根目标）。
#: planner/executor 在 constraints 里自带同名键 = 伪造指令，创建子
#: Unit 前一律剥除并留痕；控制面随后写入的同名键不受影响。
_RESERVED_CONSTRAINT_KEYS = frozenset({
    "governance_directives", "human_directives", "human_interventions",
    "parent_brief", "child_contract", "root_goal", "parent_goal",
    "sibling_contracts", "lca_contracts", "lca_contracts_ref",
    "delegation", "delegation_waves", "last_delegation",
    "partial_delivery", "partial_delivery_resolved",
    "child_deliverables", "child_deliverables_ref",
    "convergence_level", "finding",
})


def _sanitize_child_constraints(raw, *, ctx=None, parent_id: str = "") -> dict:
    """剥除子 Unit constraints 里的保留键（防伪造最高优先级指令）。"""
    constraints = dict(raw) if isinstance(raw, dict) else {}
    dropped = sorted(k for k in constraints
                     if k in _RESERVED_CONSTRAINT_KEYS)
    for k in dropped:
        constraints.pop(k, None)
    if dropped and ctx is not None and parent_id:
        try:
            ctx.store.append_event(parent_id, {
                "event": "unit.constraints.reserved_dropped",
                "keys": dropped})
        except Exception:  # noqa: BLE001  # noqa: swallow（留痕失败不阻断创建，剥除已生效）
            pass
    return constraints


def _rebuttals_path(ctx: QuadContext, uid: str) -> Path:
    return _node_dir(ctx, uid) / "rebuttals.json"


def _pending_rebuttals(ctx: QuadContext, uid: str) -> list[dict]:
    """待 checker 复核的申辩记录（持久化，跨轮次/重启不丢）。"""
    data = _read_json(_rebuttals_path(ctx, uid), {})
    rows = data.get("pending") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict)] \
        if isinstance(rows, list) else []


def _save_pending_rebuttals(ctx: QuadContext, uid: str,
                            rows: list[dict]) -> None:
    _write_json(_rebuttals_path(ctx, uid), {"pending": rows[-20:]})


def _rebuttal_material_section(rows: list[dict]) -> str:
    """checker 材料里的申辩复核段（独立小函数，不碰材料装配大改）。

    申辩不撤回缺陷、不放行：checker 必须逐条裁决 withdrawn/upheld，
    裁决只决定该缺陷是否继续作为必修项，整体 verdict 仍由 checker
    对产物本身作出。
    """
    if not rows:
        return ""
    lines = ["\n\n## 生产者申辩复核（逐条裁决）",
             "生产者对以下缺陷提出申辩。逐条核对证据后在输出 JSON 中"
             "增加 rebuttal_rulings: "
             "[{\"defect_id\": \"...\", \"ruling\": \"withdrawn|upheld\", "
             "\"reason\": \"...\"}]。withdrawn=缺陷不成立（不要再列入 "
             "issues）；upheld=缺陷维持（仍须列入 issues 并给修复）。"
             "申辩本身不构成通过理由，verdict 仍按产物本身判定。"]
    for r in rows[:8]:
        lines.append(
            f"- defect_id={r.get('defect_id')} task={r.get('task_id') or ''}"
            f"\n  claim：{str(r.get('claim') or '')[:400]}"
            f"\n  evidence：{'；'.join(str(e)[:200] for e in (r.get('evidence') or [])[:4])}")
    return "\n".join(lines)


def _consume_rebuttal_rulings(ctx: QuadContext, u: QuadUnit,
                              verdict: dict) -> dict:
    """消费 checker 的 rebuttal_rulings：校验、留事件、清 pending。

    未知 defect_id / 非法 ruling 不采信；withdrawn 只撤该缺陷的
    必修地位并留事件，不改 verdict、不放行验收。
    """
    pending = _pending_rebuttals(ctx, u.unit_id)
    if not pending:
        return verdict
    rulings = verdict.get("rebuttal_rulings")
    if not isinstance(rulings, list) or not rulings:
        return verdict
    by_id = {str(r.get("defect_id")): r for r in pending}
    accepted: list[dict] = []
    remaining = dict(by_id)
    for row in rulings:
        if not isinstance(row, dict):
            continue
        did = str(row.get("defect_id") or "").strip()
        ruling = str(row.get("ruling") or "").strip().lower()
        if did not in by_id or ruling not in ("withdrawn", "upheld"):
            continue
        remaining.pop(did, None)
        accepted.append({"defect_id": did, "ruling": ruling,
                         "reason": str(row.get("reason") or "")[:300]})
        try:
            ctx.store.append_event(u.unit_id, {
                "event": ("unit.rework.rebuttal.accepted"
                          if ruling == "withdrawn"
                          else "unit.rework.rebuttal.upheld"),
                "defect_id": did,
                "reason": str(row.get("reason") or "")[:300]})
        except Exception:  # noqa: BLE001  # noqa: swallow（事件失败不回滚裁决消费）
            pass
    if accepted:
        _save_pending_rebuttals(ctx, u.unit_id, list(remaining.values()))
        verdict = {**verdict, "rebuttal_rulings": accepted}
    return verdict


def _feedback_defect_map(feedback_obj) -> dict:
    """feedback JSON 里的 defect_id → 缺陷行映射（供 pending 补上下文）。"""
    _feedback_defects: dict = {}
    if isinstance(feedback_obj, dict):
        for d in feedback_obj.get("defects") or []:
            if isinstance(d, dict) and d.get("defect_id"):
                _feedback_defects[str(d["defect_id"])] = d
    return _feedback_defects


def _new_pending_from_records(records: list, task: dict,
                              feedback_obj) -> list:
    """待复核申辩补上下文（where/what/fix/category 来自 feedback 缺陷行）。"""
    _feedback_defects = _feedback_defect_map(feedback_obj)
    _new_pending = []
    for r in records:
        if r["status"] != "pending_checker_review":
            continue
        src = _feedback_defects.get(str(r.get("defect_id") or "")) or {}
        _new_pending.append({
            **r, "task_id": task.get("id"),
            "where": str(src.get("where") or ""),
            "what": str(src.get("what") or ""),
            "fix": str(src.get("fix") or ""),
            "category": str(src.get("category") or "")})
    return _new_pending


def _merge_pending_rebuttals(ctx: QuadContext, unit_id: str,
                             new_pending: list) -> None:
    """pending 合并去重（defect_id+claim 同键）后持久化到 node/rebuttals.json。"""
    _existing = _pending_rebuttals(ctx, unit_id)
    _seen = {(str(r.get("defect_id")), str(r.get("claim") or ""))
             for r in _existing}
    _save_pending_rebuttals(ctx, unit_id, _existing + [
        r for r in new_pending
        if (str(r.get("defect_id")), str(r.get("claim") or ""))
        not in _seen])


def _rebuttal_request_path(ctx: QuadContext) -> Path | None:
    """受控申辩请求文件路径；无 topic 时返回 None。"""
    topic = str(getattr(ctx, "topic", "") or "")
    if not topic:
        return None
    from agent_stack.flow import workspace as WS
    return QDL.request_path(WS.topic_workspace(topic), QDL.REBUTTAL_REQUEST_NAME)


def _parse_rebuttal_file(text: str) -> tuple[list[dict], list[dict]]:
    """把 rebuttal.json 文本适配成 parse_rebuttals 的 (entries, errors)。"""
    try:
        value = json.loads(str(text or ""))
    except (TypeError, ValueError) as exc:
        return [], [{"raw": str(text or "")[:120],
                     "error": f"rebuttal.json 解析失败：{exc}"}]
    if isinstance(value, dict) and "entries" in value:
        value = value.get("entries")
    items = value if isinstance(value, list) else [value]
    entries: list[dict] = []
    errors: list[dict] = []
    for item in items:
        if isinstance(item, dict):
            entries.append(item)
        else:
            errors.append({"raw": str(item)[:120],
                           "error": "rebuttal.json 条目不是对象"})
    return entries, errors


def _record_rebuttals(ctx: QuadContext, u: QuadUnit, task: dict,
                      output: str, feedback_text: str) -> list[dict]:
    """校验申辩（受控文件优先，内联 REBUTTAL_JSON 兼容兜底），落事件留痕。

    校验通过只是待 checker 复核：缺陷不撤回、验收不放行，下一轮
    checker 材料里 task output 与本记录共同作为复核输入。未知
    defect_id / 无证据 / 解析失败一律拒绝留痕，不抛错阻断 task。
    """
    entries: list[dict] = []
    errors: list[dict] = []
    from_file = False
    req_path = _rebuttal_request_path(ctx)
    if req_path is not None:
        file_text, read_err = QDL.consume_request_file(req_path)
        if read_err:
            from_file = True
            errors.append({"raw": "", "error": read_err})
        elif file_text is not None:
            from_file = True
            entries, errors = _parse_rebuttal_file(file_text)
    if not from_file:
        entries, errors = FR.parse_rebuttals(output)
    if not entries and not errors:
        return []
    feedback_obj = None
    try:
        feedback_obj = json.loads(feedback_text) if feedback_text else None
    except (ValueError, TypeError):
        feedback_obj = None
    known = FR.known_defect_ids(feedback_text, feedback_obj)
    records = FR.validate_rebuttals(entries, known, errors)
    _new_pending = _new_pending_from_records(records, task, feedback_obj)
    if _new_pending:
        _merge_pending_rebuttals(ctx, u.unit_id, _new_pending)
    for record in records:
        pending = record["status"] == "pending_checker_review"
        ctx.store.append_event(u.unit_id, {
            "event": ("unit.rework.rebuttal" if pending
                      else "unit.rework.rebuttal_rejected"),
            "task_id": task.get("id"),
            "defect_id": record["defect_id"],
            "status": record["status"],
            "reason": record["reason"],
            "claim": record["claim"][:300],
            "evidence": record["evidence"][:4]})
    return records
