"""Quad runner 执行波次/阶段收尾辅助（从 quad_runner.py 拆出）。

函数内对 quad_runner 自身编排函数/常量的调用统一经 quad_flow_bridge._QR
解析，保证原模块 re-export 与测试 monkeypatch（patch.object(QR, ...)）语义不变。
本文件由 quad_runner.py 原样搬出（逻辑未改）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import re
import time
import uuid
from pathlib import Path

from agent_stack.contracts import (
    TERMINAL_PHASES, FlowAction, InterventionMode, InterventionScope, PausedBy,
)
from agent_stack.contracts.unit import QuadPhase, QuadUnit, ScheduleState
from agent_stack.flow import intake as INTAKE
from agent_stack.flow import quad_decomposition as QD
from agent_stack.flow import quad_delegation as QDL
from agent_stack.flow import quad_escalation as QE
from agent_stack.flow import quad_handoff as QH
from agent_stack.flow import quad_intervention as QI
from agent_stack.flow import budget_envelope as BE
from agent_stack.flow import critical_path as CP
from agent_stack.flow import planner_evidence as PE
from agent_stack.flow import planner_investigation as PI
from agent_stack.flow import evidence_ledger as EL
from agent_stack.flow import attempt_strategy as AS
from agent_stack.flow import feedback_render as FR
from agent_stack.limits import as_bool
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.ports import obslog as OBS
from agent_stack.store.jsonio import atomic_json, atomic_text, read_json
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicPhase, TopicStore, now
from agent_stack.flow.quad_context import (  # noqa: F401  再导出：既有引用面不变
    QuadBudgetExceeded, QuadContext, QuadInfra, QuadPauseRequested,
    _AGG_RESERVED, _DEFAULT_TOPIC_MAX_ACTIVE_WALL_H,
    _DEFAULT_TOPIC_MAX_CALLS, _DEFAULT_TOPIC_MAX_TOKENS,
    _EST_LLM_TOKENS, _EST_LLM_WALL_S, _EST_SESSION_TOKENS,
    _EST_SESSION_WALL_S, _SESSION_ROLES,
    _budgets, _call_llm, _ensure_running, _extract_usage,
    _global_budgets, _hard_budget_reason, _limits_unit, _metered,
    _pause_for_budget, _pause_for_infra, _record_usage, _reserve_call,
    _remaining_unit_budget, _settle_reservation, _unit_budget_from,
    _unit_limits, _unit_total_budget, _valid_cap,
)
from agent_stack.flow.quad_schedule import (  # noqa: F401  再导出：既有引用面不变
    _preorder, _project_paused, _project_topic, _ready_priority,
    _refresh_schedule, _safe_refresh,
)
from agent_stack.flow.quad_verify_view import (  # noqa: F401  再导出：既有引用面不变（F1 拆分）
    _cap, _cumulative_diff_text, _phase2_verify, _stage_view, _task_diff_text,
    _verify_output,
)
from agent_stack.flow.quad_human_text import (  # noqa: F401  再导出：既有引用面不变（F1 拆分 2）
    _HUMAN_BLOCK_CHARS, _HUMAN_BLOCKS_MAX, _HUMAN_SCOPE_SURFACES,
    _HUMAN_TEXT_CHARS, _governance_text, _human_key_scope,
    _human_scopes_for_surface, _human_text,
)
from agent_stack.flow.quad_verdict_rules import (  # noqa: F401  再导出：既有引用面不变（拆分 4）
    _annotate_check_verdict,
    _downgrade_inconsistent_pass,
    _downgrade_low_scores,
)
from agent_stack.flow.quad_plan_views import (  # noqa: F401  再导出：既有引用面不变（拆分 3）
    _brief_text, _ensure_brief, _evidence_entries, _macro_material,
    _node_dir, _planner_brief_block, _planner_evidence_text, _read_json,
    _workspace_listing, _write_json, _write_text,
    _producer_families,
)
from agent_stack.flow.quad_delegation_flow import (
    _build_delegation_specs, _check_delegation_budget,
    _check_delegation_replacements, _collect_delegation_requests,
    _commit_delegation_wave, _delegation_wave_payload,
    _flatten_delegation_children, _record_delegation_created,
    _recover_delegation_wait, _reject_dynamic_delegation,
)
from agent_stack.flow.quad_children_flow import (
    _attach_child_deliverables, _collect_child_results,
    _integrate_child_results, _promote_failed_children,
    _record_partial_delivery,
)
from agent_stack.flow.quad_aggregation_flow import (
    _build_assembler_prompt, _collect_aggregation_manifest,
    _commit_staged_if_pending, _compact_aggregation_run_rows,
    _finalize_aggregation_report, _finish_simple_aggregation,
    _verify_aggregation_c3,
)
from agent_stack.flow.quad_step_flow import (
    _execute_ready_wave, _handle_fatal_outcome, _step_apply_pending,
    _step_prepare_wave, _step_recover_pending, _step_select_ready,
    _step_terminal_check,
)
from agent_stack.flow.quad_rebuttal import (  # noqa: F401  再导出：既有引用面不变（拆分 4）
    _RESERVED_CONSTRAINT_KEYS, _consume_rebuttal_rulings,
    _pending_rebuttals, _rebuttal_material_section, _rebuttals_path,
    _record_rebuttals, _sanitize_child_constraints, _save_pending_rebuttals,
)
from agent_stack.flow.quad_checker_material import (  # noqa: F401  再导出：既有引用面不变（拆分 5）
    _checker_contract_text, _checker_unit_goal, _compact_unit_spec,
    _context_text,
)
from agent_stack.flow.holdout_arbitration import (  # noqa: F401  再导出：既有引用面不变（F1 拆分 3）
    HOLDOUT_ARBITRATION_JSON, _degrade_holdout, _failed_holdout_indices,
    _maybe_arbitrate_holdout,
)

from agent_stack.flow.quad_flow_bridge import QR as _QR


def _phase_task_capacity(parallel_enabled: bool, max_parallel: int):
    try:
        from agent_stack.runtime import capacity as CAP
        slots = max(0, CAP.session_budget() - CAP.active_sessions())
        if slots <= 0:
            return 0, "", "等待全局会话容量槽释放"
        requested = min(max_parallel if parallel_enabled else 1, slots)
        task_capacity, capacity_reason = CAP.wave_target(requested)
        if task_capacity <= 0:
            return 0, capacity_reason, f"task wave 被设备资源闸门暂缓：{capacity_reason}"
        return min(requested, int(task_capacity)), capacity_reason, None
    except Exception as exc:
        return 1, f"capacity fallback: {type(exc).__name__}", None



def _load_phase_runs(ctx: QuadContext, u: QuadUnit):
    runs_doc = _QR._load_task_runs(ctx, u)
    runs = dict(runs_doc["tasks"])
    completed = {task_id for task_id, row in runs.items()
                 if row.get("status") == "completed"}
    producer_models = list(u.producer_models or [])
    for row in runs.values():
        model = str(row.get("model") or "")
        if row.get("status") in {"completed", "needs_review"} and model and model not in producer_models:
            producer_models.append(model)
    return runs, completed, producer_models



def _record_wave_task_result(ctx: QuadContext, u: QuadUnit, wt: Path,
                             role: str, task_id: str, result: dict,
                             runs: dict, producer_models: list,
                             completed: set, wave_epoch: int,
                             capacity_reason: str) -> None:
    ok = bool(result.get("verify_ok")) and bool(result.get("committed") or result.get("no_change"))
    status = "completed" if ok else "needs_review"
    runs[task_id] = _QR._merge_task_result(runs.get(task_id), result, status)
    if result.get("model"):
        producer_models.append(result["model"])
    event = "unit.task.completed" if ok else "unit.task.verify_failed"
    if result.get("policy_rejected"):
        event = "unit.task.policy_rejected"
    try:
        from agent_stack.flow.attempt_ledger import append_attempt
        append_attempt(ctx.topics.dir(ctx.topic), {
            "arm": "quad_adaptive", "unit_id": u.unit_id,
            "task_id": task_id, "kind": role,
            "model": result.get("model") or "",
            "execution_mode": u.execution_mode,
            "shape": str((u.spec or {}).get("shape") or ""),
            "verify_ok": ok, "rework": not ok,
            "adopted": bool(result.get("merged") or result.get("committed")),
            "epoch": wave_epoch,
            "spec": u.spec or {}})
    except Exception:  # noqa: swallow（attempt 账本失败不阻断任务落盘）
        pass
    ctx.store.append_event(u.unit_id, {
        "event": event, "task_id": task_id, "kind": role,
        "capacity": capacity_reason,
        "commit": str(result.get("commit") or ""),
        "verify": str(result.get("verify") or "")[:240]})
    if ok:
        completed.add(task_id)
        try:
            from agent_stack.flow import quad_contracts as QC
            QC.publish_unit_exports(
                ctx.store, ctx.store.load(u.unit_id), wt,
                producer_task=task_id)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（早发布失败留痕，不阻断任务完成）
            ctx.store.append_event(u.unit_id, {
                "event": "unit.export.publish_error",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
    _write_json(_QR._task_state_path(ctx, u), {"tasks": runs})



def _record_wave_failures(ctx: QuadContext, u: QuadUnit, runs: dict,
                          failures: dict) -> None:
    if failures:
        for task_id, reason in failures.items():
            runs[task_id] = {**runs.get(task_id, {}), "status": "failed", "error": reason[:1000]}
            ctx.store.append_event(u.unit_id, {"event": "unit.task.infra",
                                               "task_id": task_id,
                                               "why": reason[:240]})
        _write_json(_QR._task_state_path(ctx, u), {"tasks": runs})




def _resolve_wave_errors(pauses: list, failures: dict) -> None:
    if pauses:
        raise pauses[0]
    if failures:
        raise QuadInfra("并行 task 会话失败：" + "; ".join(f"{k}: {v[:120]}" for k, v in failures.items()))



def _stage_rows_for(selected: list, runs: dict) -> list[dict]:
    stage_rows = []
    for task_def in selected:
        row = dict(runs.get(task_def["id"])
                   or {"task_id": task_def["id"], "status": "not_run"})
        row.setdefault("task_id", task_def["id"])
        row["write_set"] = list(task_def.get("write_set") or [])
        stage_rows.append(row)
    return stage_rows



def _build_phase_material(ctx: QuadContext, u: QuadUnit, node: Path, wt: Path,
                          tasks: list, selected: list, stage_rows: list,
                          runs: dict, producer_models: list):
    from agent_stack.flow import workspace as WS
    from agent_stack.flow import verify_tier as VT
    write_set = [rel for t in tasks for rel in (t.get("write_set") or [])]
    evidence = []
    _ledger = _read_json(node / "evidence_ledger.json", {})
    _entries = _ledger.get("entries") if isinstance(_ledger, dict) else []
    tier = VT.assess(u.spec or {}, write_set=write_set, hub_paths=VT.hub_paths_from_ledger(_entries))
    scale = int(tier["policy"].get("material_scale") or 1)
    with WS.project_snapshot_lock(wt):
        for rel in write_set:
            path = wt / rel
            if path.is_file():
                evidence.append({"path": rel, "bytes": path.stat().st_size,
                                 "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        diff_text = _task_diff_text(wt, stage_rows, limit=4800 * scale)
    artifacts_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    artifact_text = _cap(artifacts_json, 1800 * scale)
    verify_text = _verify_output(stage_rows, selected, limit=2200 * scale)
    # 证据只传一份（evidence=）：artifact/verify/diff 不再在 material
    # 重复占预算；material 合同前置 + task 结果，gate_prompt 章节装配。
    check_evidence = (
        "## Artifact Evidence\n```json\n" + artifact_text + "\n```\n\n"
        "## Verify Output\n" + verify_text + "\n\n"
        "## Diff\n```diff\n" + diff_text + "\n```\n"
    )
    material = (
        "# Phase 2 Deliverable\n\n" + _checker_contract_text(ctx, u, selected, surface="execute")
        + f"\n\n## Unit Goal\n{_cap(u.goal, 800)}\n"
        + "\n## Task Results\n```json\n"
        + _cap(json.dumps(_stage_view(stage_rows), ensure_ascii=False,
                          sort_keys=True), 6000)
        + "\n```\n\n## Inherit Context\n" + _context_text(u) + "\n"
        + "\n（Artifact Evidence / Verify Output / Diff 见「验证证据」节，"
          "不在此重复。）\n"
    )
    _ensure_running(ctx, u)
    _write_text(node / "phase2_deliverable.md", material)
    fresh = ctx.store.load(u.unit_id)
    u = ctx.store.update(u.unit_id, expected_rev=fresh.rev,
                         producer_models=sorted(set(producer_models)))
    material = (node / "phase2_deliverable.md").read_text(
        encoding="utf-8", errors="replace")
    producer_models = list(u.producer_models or [])
    return u, material, check_evidence, tier, producer_models



def _phase_no_tasks(ctx: QuadContext, u: QuadUnit, label: str):
    _ensure_running(ctx, u)
    u = ctx.store.transition(u.unit_id, QuadPhase.AGGREGATING.value)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.phase", "to": u.phase,
        "reason": f"{label} 无任务，跳过检查"})
    return FlowAction.ADVANCE.value, f"{label} 无任务，直接进入汇总"



def _write_verification_feedback(node: Path, role: str, stage_rows: list,
                                 runs: dict) -> None:
    """objective verify 证据**合并**进已有 task_feedback，绝不覆盖。

    此前这里整文件覆盖 _schedule_task_rework 刚写好的反馈：策略阶梯
    guidance、attempt_level、fresh_session、defect_ids 全部丢失，
    executor 只拿到一段 verify 字符串，阶梯与新会话永不触发。
    现在保留既有字段，verify 证据追加进 feedback 文本并单列
    verification 字段；无既有文件时才新建 verification_failure。
    """
    for task_id in [r["task_id"] for r in stage_rows
                    if r.get("status") == "needs_review"]:
        path = node / "task_feedback" / f"{role}-{task_id}.json"
        existing = _read_json(path, {})
        verify_text = str((runs.get(task_id) or {}).get("verify", ""))
        if isinstance(existing, dict) and existing:
            merged = dict(existing)
            merged["verification"] = {
                "kind": "verification_failure", "result": verify_text}
            base = str(merged.get("feedback") or "").rstrip()
            merged["feedback"] = (
                base + "\n\n【客观验收失败证据】\n" + verify_text
                + "\n先让验收命令真实通过，再处理上面的缺陷。\n")
            _write_json(path, merged)
        else:
            _write_json(path, {
                "kind": "verification_failure", "task_id": task_id,
                "result": verify_text,
                "feedback": "【客观验收失败证据】\n" + verify_text + "\n"})



def _finish_direct_phase(ctx: QuadContext, u: QuadUnit, node: Path,
                         role: str, stage_rows: list, runs: dict, tasks: list):
    verification_failed = any(row.get("status") == "needs_review" for row in stage_rows)
    if verification_failed:
        verdict = {"verdict": "reject", "reasons": [
            "direct 模式客观验收未通过：",
            *(f"{r['task_id']}: {runs.get(r['task_id'], {}).get('verify', '')}"
              for r in stage_rows if r.get("status") == "needs_review")]}
        _QR._record_forced_reject(ctx, u, "E1", verdict)
        _QR._schedule_task_rework(ctx, u, verdict, tasks, kind=role, label="E1")
        _QR._write_verification_feedback(node, role, stage_rows, runs)
        return _QR._reject(ctx, ctx.store.load(u.unit_id), "E1", u.phase, verdict)
    _ensure_running(ctx, u)
    u = ctx.store.transition(u.unit_id, QuadPhase.AGGREGATING.value)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.phase", "to": u.phase,
        "execution_mode": "direct",
        "reason": "direct 模式跳过 E1 模型审查，仅保留客观验收"})
    return FlowAction.ADVANCE.value, "direct 模式客观验收通过，进入汇总"



def _finish_verified_phase(ctx: QuadContext, u: QuadUnit, node: Path,
                           role: str, label: str, gate: str, tasks: list,
                           stage_rows: list, runs: dict, tier: dict,
                           material: str, check_evidence: str,
                           producer_models: list):
    verification_failed = any(row.get("status") == "needs_review" for row in stage_rows)
    if verification_failed:
        # 客观验收已失败时，模型审查无权豁免；先返工，不为注定拒绝付费。
        verdict = {"verdict": "reject", "reasons": [
            "至少一个 task 的验收/安全策略检查未通过",
            *(f"{r['task_id']}: {runs.get(r['task_id'], {}).get('verify', '')}"
              for r in stage_rows if r.get("status") == "needs_review")]}
        passed = False
        _QR._record_forced_reject(ctx, u, label, verdict)
        u = ctx.store.load(u.unit_id)
    else:
        verdict, passed, infra = _QR._check(
            ctx, u, label, gate, material,
            _QR._primary_producer(producer_models),
            exclude_family_extra=_producer_families(producer_models),
            evidence=check_evidence,
            require_independent=(
                True if tier["policy"].get("require_independent")
                else None),
            verify_tier=tier)
        if infra:
            return FlowAction.STAY.value, f"{label} 没跑成（infra，不烧轮数）"
    if not passed:
        rejected = _QR._maybe_reject_child(ctx, u, verdict, label)
        if rejected is not None:
            return rejected
        _QR._schedule_task_rework(ctx, u, verdict, tasks, kind=role, label=label)
        if verification_failed:
            _QR._write_verification_feedback(node, role, stage_rows, runs)
        return _QR._reject(ctx, u, label, u.phase, verdict)
    _ensure_running(ctx, u)
    u = ctx.store.transition(u.unit_id, QuadPhase.AGGREGATING.value)
    ctx.store.append_event(u.unit_id, {"event": "unit.phase", "to": u.phase})
    return FlowAction.ADVANCE.value, f"{label} 通过，进入汇总"



def _direct_phase(u: QuadUnit, role: str, tier: dict) -> bool:
    return (str(u.execution_mode or "standard") == "direct"
            and role == "executor"
            and tier["policy"].get("skip_model_review") is not False)
