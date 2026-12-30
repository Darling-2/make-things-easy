"""Quad runner C3 聚合、探索重规划、对账与第二候选辅助（从 quad_runner.py 拆出）。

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


_C3_MATERIAL_CONTRACT = (
    "## 材料口径（控制面）\n"
    "- 上方 `report.md` 是本轮控制面汇总报告（位于 `nodes/<unit>/phase3_aggregated/`），"
    "不是任务交付物，正常不登记进 manifest；manifest 只登记单元工作区的任务交付物。\n"
    "- manifest 条目若带 `snapshot`（如 `path: REPORT.md`、`snapshot: _snapshot/REPORT.md`），"
    "表示该任务交付物因与汇总保留名同名而被复制保全；核对其 bytes/sha256 应看 snapshot 文件，"
    "`path` 仍是原始交付路径。阶段汇总 `report.md` 与任务交付物 `REPORT.md` 分处不同目录、"
    "用途不同，不能据此判为覆盖或身份冲突。\n"
    "- 对 d3 只需核对上方 `report.md` 正文是否包含四节且与 evidence/manifest 一致，"
    "不要要求汇总报告本身登记进 manifest。\n\n"
)




def _commit_staged_report(ctx: QuadContext, u: QuadUnit, agg: Path,
                          manifest: list, run_rows: dict, evidence: dict,
                          canonical: str, *, reason: str) -> QuadUnit:
    """写确定性阶段报告并进入宏观规划（未跑完任务的阶段汇总，不冒充最终交付）。"""
    _write_text(agg / "report.md", canonical)
    _write_text(agg / "report.draft.md", canonical)
    handoff = QH.build_handoff(canonical, manifest=manifest, task_runs=run_rows,
                               from_unit=u.unit_id,
                               to_unit=str(u.parent_id or ""))
    evidence["handoff"] = handoff
    _write_json(agg / "handoff.json", handoff)
    _write_json(agg / "evidence.json", evidence)
    fresh = ctx.store.load(u.unit_id)
    fresh = ctx.store.update(fresh.unit_id, expected_rev=fresh.rev, handoff=handoff)
    evidence_text = (agg / "evidence.json").read_text(encoding="utf-8", errors="replace")
    _QR._write_unit_zones(ctx, fresh, agg=agg, manifest=manifest, run_rows=run_rows,
                      report_text=canonical, evidence_text=evidence_text,
                      assembler_draft="")
    _QR._feedback_path(ctx, fresh, QuadPhase.AGGREGATING.value).unlink(missing_ok=True)
    _ensure_running(ctx, fresh)
    fresh = ctx.store.transition(fresh.unit_id, QuadPhase.MACRO_PLANNING.value)
    ctx.store.append_event(fresh.unit_id, {
        "event": "unit.phase", "to": fresh.phase, "reason": reason})
    return fresh




def _aggregating(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    node = _node_dir(ctx, u.unit_id)
    if _QR._process_contract_cr(ctx, u):
        return FlowAction.STAY.value, "兄弟契约已升级，本分支已按新版本刷新，重新规划"
    plan = _read_json(node / "phase1_plan.json", {})
    tasks = _QR._tasks(plan)
    # task 已在 _run_shared_task 里逐个提交到项目工作区；这里不再重复提交
    # 或合并 Unit 分支，只负责从工作区收产物、写 manifest/report。
    agg = node / "phase3_aggregated"
    agg.mkdir(parents=True, exist_ok=True)
    wt = _QR._ensure_worktree(ctx, u)
    u = ctx.store.load(u.unit_id)
    manifest, missing = _collect_aggregation_manifest(ctx, u, tasks, agg, wt)
    phase2 = node / "phase2_deliverable.md"
    scope = {"task_count": len(tasks),
             "write_set": list(dict.fromkeys(
                 x for task in tasks for x in (task.get("write_set") or [])))}
    run_rows = _compact_aggregation_run_rows(ctx, u)
    evidence = {"scope": scope, "manifest": manifest,
                "task_runs": run_rows,
                "child_deliverables": list((u.inherit_context or {}).get("child_deliverables") or []),
                "phase2": phase2.read_text(encoding="utf-8", errors="replace")[:16000]
                if phase2.exists() else ""}
    _write_json(agg / "evidence.json", evidence)
    completed_ids, pending_labels = _QR._task_boundary_lists(tasks, run_rows)
    has_pending = bool(pending_labels)
    direct = str(u.execution_mode or "standard") == "direct"
    staged = _commit_staged_if_pending(
        ctx, u, agg, tasks, manifest, missing, run_rows, scope, evidence,
        completed_ids, pending_labels, direct)
    if staged is not None:
        return staged
    feedback = _QR._feedback_path(ctx, u, QuadPhase.AGGREGATING.value)
    human = _human_text(ctx, "assembly")
    brief_block = _brief_text(ctx, limit=1200)
    feedback_text = (feedback.read_text(encoding="utf-8", errors="replace")
                     if feedback.exists() else "")
    fact_boundary = _QR._assembler_fact_boundary(tasks, run_rows)
    pending_note = (
        "事实边界（控制面 task_runs）：" + fact_boundary + "。\n"
        "这是当前真实完成范围：未运行/未完成的任务只能如实写在「限制」或「未决问题」里，"
        "不要按目标应然把它们写成已完成，也不要编造它们的代码改动或测试结果。\n"
        if "尚未运行/未完成的任务" in fact_boundary else "")
    assembler_prompt, assembly_mode = _build_assembler_prompt(
        agg, u, human=human, brief_block=brief_block,
        feedback_text=feedback_text, fact_boundary=fact_boundary,
        pending_note=pending_note, has_pending=has_pending,
        evidence_text=json.dumps(evidence, ensure_ascii=False,
                                 default=str))
    try:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.assembly_prompt.delivered", "mode": assembly_mode,
            "prompt_chars": len(assembler_prompt)})
    except Exception:  # noqa: BLE001 # noqa: swallow（量测事件失败不影响汇总）
        pass
    if direct:
        # direct 快车道跳过 assembler 会话与 C3 冗余审查，只留确定性报告。
        out, model = "", ""
    else:
        # assembler 可能把报告写进 agg/report.md 而只回 DONE；先清旧文件，
        # 避免上一轮被拒的草稿/handoff 留在 cwd 里污染重试（真实 e2e 中
        # assembler 曾复用旧幻觉草稿，把未执行的代码修改写成已完成）。
        for stale_name in ("report.md", "report.draft.md", "handoff.json"):
            (agg / stale_name).unlink(missing_ok=True)
        out, model = _QR._run_session(
            ctx, u, "assembler", assembler_prompt, agg,
            u.session_affinity, fresh=True, toolsets="file")
    u, report_text, evidence_text = _finalize_aggregation_report(
        ctx, u, agg, wt, out, model, scope, manifest, run_rows, evidence,
        missing, completed_ids, pending_labels)
    shortcut = _finish_simple_aggregation(ctx, u, direct, tasks)
    if shortcut is not None:
        return shortcut
    scope_note = (
        "Single-task Unit: cross-part integration is satisfied by the task's "
        "stage evidence (C2 exploration or E1 execution); do not demand "
        "nonexistent additional parts."
        if len(tasks) == 1 else
        "Multi-task Unit: verify interface/file/claim consistency and end-to-end integration.")
    draft_text = ((agg / "report.draft.md").read_text(
        encoding="utf-8", errors="replace") if (agg / "report.draft.md").is_file() else "(none)")
    return _verify_aggregation_c3(
        ctx, u, agg, wt, scope_note=scope_note, human=human,
        brief_block=brief_block, report_text=report_text,
        evidence_text=evidence_text, draft_text=draft_text,
        manifest=manifest, run_rows=run_rows, evidence=evidence, model=model,
        tasks=tasks)




def _parent_brief(ctx: QuadContext, u: QuadUnit) -> dict:
    """父 Unit 交给子 Unit 的探索材料：摘要 + 文件指纹 + 报告指针。"""
    agg = _node_dir(ctx, u.unit_id) / "phase3_aggregated"
    report = agg / "report.md"
    manifest = _read_json(agg / "manifest.json", {}).get("files", [])
    handoff_path = agg / "handoff.json"
    handoff = _read_json(handoff_path, {}) if handoff_path.is_file() else dict(u.handoff or {})
    return {
        "unit_id": u.unit_id,
        "goal": str(u.goal or ""),
        "spec": dict(u.spec or {}),
        "handoff": handoff,
        "report_uri": f"node:{u.unit_id}/phase3_aggregated/report.md",
        "summary": (report.read_text(encoding="utf-8", errors="replace")[:1200]
                    if report.is_file() else ""),
        "files": [{"path": x.get("path"), "bytes": x.get("bytes"),
                   "sha256": x.get("sha256")}
                  for x in manifest[:12] if isinstance(x, dict)],
    }




def _explorer_file_outputs(explorers: list[dict], explorer_outputs: dict,
                           wt: Path) -> dict[str, dict[str, str]]:
    """读 explorer 声明改写过的文件作为 replan 证据（限制大小/防越界）。"""
    explorer_files: dict[str, dict[str, str]] = {}
    root = wt.resolve()
    for task_def in explorers:
        tid = task_def["id"]
        if tid not in explorer_outputs:
            continue
        for rel in task_def.get("write_set") or []:
            try:
                target = (wt / str(rel)).resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    continue
                if target.stat().st_size > 300_000:
                    continue
                raw_text = target.read_text(encoding="utf-8", errors="replace")
                if len(raw_text) > 6000:
                    pos = raw_text.find("PLAN_CHANGE:")
                    if pos >= 0:
                        start = max(0, pos - 1500)
                        raw_text = ("…[前文省略]\n" if start else "") + raw_text[
                            start:start + 6000]
                    else:
                        raw_text = raw_text[:6000]
                explorer_files.setdefault(tid, {})[str(rel)] = raw_text
            except (OSError, ValueError):  # noqa: swallow（单文件读失败跳过，仍用聊天输出判断）
                continue
    return explorer_files




def _exploration_replan_prompt(ctx: QuadContext, u: QuadUnit,
                               unknowns: list, explorer_outputs: dict,
                               explorer_files: dict, report: str,
                               executors: list[dict]) -> str:
    """探索后重规划的提示词。"""
    return (
        "EXPLORATION_REPLAN\n"
        "你是当前 Unit 的 lead planner。探索已经完成，请基于证据判断尚未执行的 executor 计划"
        "是否仍然成立：原计划还站得住就 confirm（不要为改而改）；证据改变了路线、接口、写集或验收时才 revise。\n"
        + _QR._budget_envelope_text(ctx, u) + _planner_evidence_text(ctx, u) + QDL.guidance_text()
        + f"目标：{u.goal}\n继承约束：{_context_text(u)}\n"
        f"未知项：{json.dumps(unknowns, ensure_ascii=False)}\n"
        f"探索输出：{json.dumps(explorer_outputs, ensure_ascii=False)}\n"
        + (f"探索产出文件：{json.dumps(explorer_files, ensure_ascii=False)}\n"
           if explorer_files else "")
        + f"汇总报告：{report}\n"
        f"原 executor tasks：{json.dumps(executors, ensure_ascii=False)}\n"
        "只输出 JSON：{\"action\":\"confirm|revise\",\"reason\":\"证据如何支持该决定\","
        "\"tasks\":[{\"id\":\"build\",\"kind\":\"executor\","
        "\"goal\":\"...\",\"deliverable\":\"...\",\"write_set\":[\"...\"],"
        "\"verify_commands\":[\"...\"],\"rubric\":[],\"depends_on\":[],\"parallel\":true}]}。"
        "confirm 时 tasks 可为空；revise 时 tasks 只能是 executor（goal/deliverable 必填，"
        "代码/工程类给可失败 verify_commands 或给 rubric），depends_on 只能引用本批 executor "
        "或已完成 explorer 的 ID。"
    )




def _validate_replan_decision(decision) -> tuple[str, str]:
    """校验 replan 决策形状；返回 (action, reason)。"""
    if not isinstance(decision, dict):
        raise QuadInfra("探索后重规划返回无效 JSON（不是 object）")
    action = str(decision.get("action") or "").strip().lower()
    reason = str(decision.get("reason") or "").strip()
    if action not in {"confirm", "revise"} or len(reason) < 4:
        raise QuadInfra("探索后重规划必须给出 confirm/revise 与证据理由")
    return action, reason




def _apply_exploration_replan(ctx: QuadContext, u: QuadUnit, node: Path,
                              plan: dict, decision: dict, action: str,
                              reason: str, explorers: list[dict],
                              plan_change: bool) -> None:
    """revise 时写回新计划（旧计划留档 + DAG/契约校验）。"""
    if action != "revise":
        return
    revised = [t for t in (decision.get("tasks") or [])
               if isinstance(t, dict) and t.get("kind") == "executor"]
    if not revised:
        raise QuadInfra("探索后重规划 revise 但没有 executor tasks")
    new_plan = dict(plan)
    new_plan["tasks"] = [*explorers, *revised]
    new_plan["unknowns"] = []
    new_plan["exploration_replan"] = {
        "action": action, "reason": reason[:1000],
        "trigger": "plan_change" if plan_change else "unknowns",
    }
    try:
        new_tasks = _QR._tasks(new_plan)
    except Exception as exc:
        raise QuadInfra(f"探索后重规划 task DAG 不成立：{exc}") from exc
    problems = QD.micro_problems(new_plan, new_tasks)
    if problems:
        raise QuadInfra("探索后重规划契约未过：" + "；".join(problems[:6]))
    _write_json(node / "phase1_plan.pre_replan.json", plan)
    _write_json(node / "phase1_plan.json", new_plan)




def _explorer_completed_outputs(explorers: list, runs: dict) -> dict:
    return {
        t["id"]: str((runs.get(t["id"]) or {}).get("output") or "")[:3000]
        for t in explorers
        if (runs.get(t["id"]) or {}).get("status") == "completed"
    }


def _executor_has_completed(executors: list, runs: dict) -> bool:
    return any((runs.get(t["id"]) or {}).get("status") == "completed"
               for t in executors)


def _flatten_plan_change_texts(explorer_outputs: dict,
                               explorer_files: dict) -> list[str]:
    return list(explorer_outputs.values()) + [
        text for files in explorer_files.values() for text in files.values()]


def _plan_unknowns(plan: dict) -> list:
    unknowns = plan.get("unknowns")
    return unknowns if isinstance(unknowns, list) else []


def _replan_evidence(ctx: QuadContext, u: QuadUnit, plan: dict
                     ) -> tuple[list[dict], list[dict], dict, dict, list, bool] | None:
    """收集探索后 replan 的证据；无触发证据/不满足前置条件返回 None。"""
    try:
        tasks = _QR._tasks(plan)
    except Exception:  # noqa: BLE001  # noqa: swallow（损坏计划由 C1 路径处理）
        return None
    runs = dict((_QR._load_task_runs(ctx, u).get("tasks") or {}))
    explorers = [t for t in tasks if t.get("kind") == "explorer"]
    executors = [t for t in tasks if t.get("kind") == "executor"]
    if not explorers:
        return None
    if _executor_has_completed(executors, runs):
        return None
    explorer_outputs = _explorer_completed_outputs(explorers, runs)
    if not explorer_outputs:
        return None
    # 文件化交付后，完整调查写在 write_set 指定的调查文档里；会话输出可能
    # 被截断（task_result 上限/本处 3000 字）或只留一句摘要。PLAN_CHANGE
    # 若只写在文件里而控制面只扫聊天输出，证据就改不了 executor 计划。
    wt = _QR._ensure_worktree(ctx, u)
    explorer_files = _QR._explorer_file_outputs(explorers, explorer_outputs, wt)
    plan_change_texts = _flatten_plan_change_texts(
        explorer_outputs, explorer_files)
    unknowns = _plan_unknowns(plan)
    plan_change = any("PLAN_CHANGE:" in text for text in plan_change_texts)
    if not unknowns and not plan_change:
        return None
    return (explorers, executors, explorer_outputs, explorer_files,
            unknowns, plan_change)




def _maybe_replan_after_exploration(ctx: QuadContext, u: QuadUnit) -> bool:
    """探索证据必须能改变 executor 计划，而不是只走完仪式。

    触发条件是证据驱动的：计划声明了 unknowns，或 explorer 明确输出
    PLAN_CHANGE。没有未知、探索也没推翻计划时不额外调用 planner，
    避免把 replan 变成新的固定税。只在 executor 尚未运行时修订。
    """
    context = dict(u.inherit_context or {})
    if context.get("exploration_replan_done"):
        return False
    node = _node_dir(ctx, u.unit_id)
    plan = _read_json(node / "phase1_plan.json", {})
    if not isinstance(plan, dict):
        return False
    evidence = _QR._replan_evidence(ctx, u, plan)
    if evidence is None:
        return False
    (explorers, executors, explorer_outputs, explorer_files,
     unknowns, plan_change) = evidence
    report_path = node / "phase3_aggregated" / "report.md"
    report = (report_path.read_text(encoding="utf-8", errors="replace")[:5000]
              if report_path.is_file() else "")
    prompt = _QR._exploration_replan_prompt(ctx, u, unknowns, explorer_outputs,
                                        explorer_files, report, executors)
    kw = {"kind": "plan", "agent": "planner", "timeout": 180,
          "max_tokens": QD.PLAN_MAX_TOKENS}
    if ctx.planner_model:
        kw["model"] = ctx.planner_model
    try:
        decision = _QR._planner_call(ctx, u, prompt, **kw)
    except (QuadPauseRequested, QuadInfra):
        raise
    except Exception as exc:
        raise QuadInfra(
            f"探索后重规划没答成：{type(exc).__name__}: {exc}") from exc
    action, reason = _QR._validate_replan_decision(decision)
    _QR._apply_exploration_replan(ctx, u, node, plan, decision, action, reason,
                              explorers, plan_change)
    fresh = _ensure_running(ctx, ctx.store.load(u.unit_id))
    # planner 调用期间 context 可能被干预/子结果更新；合并最新账本，
    # 不用调用前快照覆盖并发写入。
    context = dict(fresh.inherit_context or {})
    context["exploration_replan_done"] = True
    context["exploration_replan"] = {
        "action": action, "reason": reason[:1000],
        "trigger": "plan_change" if plan_change else "unknowns",
    }
    ctx.store.update(fresh.unit_id, expected_rev=fresh.rev,
                     inherit_context=context)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.exploration_replan", "action": action,
        "reason": reason[:300],
        "trigger": "plan_change" if plan_change else "unknowns"})
    return True




def _record_decision_shape(ctx: QuadContext, u: QuadUnit,
                           decision: dict) -> None:
    """把分解决策形状落进父 Unit spec（校准账本的分组键）。

    此前 spec.shape 全仓无人写，calibration 按 shape 分组永远无
    样本、委派阈值永不自调。拆分用经济学/结构形状，不拆记 solo。
    落盘失败不阻断推进（账本是观测面），但不静默改其他字段。
    """
    try:
        econ = decision.get("economics") or {}
        shape = str(econ.get("shape") or "")
        if not decision.get("subdivide"):
            shape = "solo"
        elif shape not in QDL.WORK_SHAPES:
            shape = QDL.structural_shape(decision.get("children") or [])
        fresh = ctx.store.load(u.unit_id)
        spec = dict(fresh.spec or {})
        if spec.get("shape") == shape:
            return
        spec["shape"] = shape
        if isinstance(econ.get("signals"), dict):
            spec["signals"] = econ["signals"]
        ctx.store.update(fresh.unit_id, expected_rev=fresh.rev, spec=spec)
        ctx.store.append_event(fresh.unit_id, {
            "event": "unit.decomposition.shape", "shape": shape,
            "net_value": econ.get("net_value")})
    except Exception:  # noqa: swallow（形状落盘失败不阻断 C4 已通过的推进）
        pass




def _reconciliation_predictions(children: list[dict]
                                ) -> tuple[float | None, float | None]:
    """C4 预测的 tokens/calls 合计；无预估记 None（不编造 0）。"""
    pred_tokens = sum(
        float((c.get("estimates") or {}).get("tokens") or 0)
        for c in children) or None
    pred_calls = sum(
        float((c.get("estimates") or {}).get("calls") or 0)
        for c in children) or None
    return pred_tokens, pred_calls




def _reconciliation_subtree_usage(by_id: dict, root_id: str
                                  ) -> tuple[list[str], int, int, int]:
    """子树实际 usage 合计与返工轮次。"""
    subtree, stack = [], [root_id]
    while stack:
        cur = stack.pop()
        if cur in subtree or cur not in by_id:
            continue
        subtree.append(cur)
        stack.extend(by_id[cur].children_ids or [])
    actual_tokens = actual_calls = 0
    rework = 0
    for uid in subtree:
        usage = by_id[uid].usage or {}
        actual_tokens += int(usage.get("tokens_in") or 0) \
            + int(usage.get("tokens_out") or 0)
        actual_calls += int(usage.get("calls") or 0)
        rework += sum(int(v or 0) for v in
                      (by_id[uid].rounds or {}).values())
    return subtree, actual_tokens, actual_calls, rework




def _reconciliation_regret(ctx: QuadContext, u: QuadUnit, outcome: str) -> dict:
    """落选候选事后价值：regret 是观测面，读不到不阻断对账。"""
    try:
        from agent_stack.flow import plan_scoring as PS
        return PS.candidate_regret(
            _read_json(_node_dir(ctx, u.unit_id) / "phase4_candidates.json", {}),
            outcome)
    except Exception:  # noqa: swallow（regret 是观测面，不阻断对账）
        return {}




def _reconciliation_row(ctx: QuadContext, u: QuadUnit, decision: dict,
                        econ: dict, score: dict, children: list[dict],
                        shape: str, outcome: str, pred_tokens, pred_calls,
                        actual_tokens: int, actual_calls: int, rework: int,
                        regret: dict) -> dict:
    """组装一行预测 vs 实际对账记录。"""
    return {
        "arm": "quad_adaptive", "unit_id": u.unit_id,
        "parent_id": u.parent_id or "", "gate": "F1",
        "kind": "reconciliation", "epoch": int(u.epoch or 0),
        "shape": shape, "outcome": outcome,
        "candidate_hash": str(score.get("candidate_hash") or ""),
        "children_count": len(children),
        "predicted_net": econ.get("net_value"),
        "predicted_score": (score.get("score")
                            if score.get("eligible") else None),
        "predicted_evidence_coverage": (
            (decision.get("evidence_ledger") or {}).get("coverage")
            if isinstance(decision.get("evidence_ledger"), dict)
            else (score.get("dimensions") or {}).get(
                "evidence_coverage")),
        "predicted_tokens": pred_tokens,
        "predicted_calls": pred_calls,
        "actual_tokens": actual_tokens,
        "calls": actual_calls,
        "tokens_in": int((u.usage or {}).get("tokens_in") or 0),
        "tokens_out": int((u.usage or {}).get("tokens_out") or 0),
        "rework_rounds": rework, "rework": bool(rework),
        "estimate_ratio": (round(actual_tokens / pred_tokens, 4)
                           if pred_tokens and actual_tokens else None),
        "tokens_per_success": (actual_tokens
                               if outcome == "completed"
                               and actual_tokens else None),
        "verify_ok": outcome == "completed",
        "candidate_margin": regret.get("candidate_margin"),
        "runner_up_score": regret.get("runner_up_score"),
        "candidate_regret": regret.get("candidate_regret"),
        "regret_close_call": regret.get("regret_close_call"),
        "runner_evidence_coverage": regret.get(
            "runner_evidence_coverage"),
        "runner_evidence_advantage": regret.get(
            "runner_evidence_advantage"),
    }




def _record_reconciliation(ctx: QuadContext, u: QuadUnit,
                           outcome: str) -> None:
    """预测 vs 实际对账一行（同 unit+epoch 幂等，账本观测面）。

    C4 预测（plan_score/economics/children estimates）对实际
    （子树 usage 合计/返工轮次/成败）。无预测记录不编造——
    solo/direct 无 plan_score 时只记 shape 与实际成本。
    """
    try:
        from agent_stack.flow.attempt_ledger import append_reconciliation
        decision = _read_json(
            _node_dir(ctx, u.unit_id) / "phase4_subdivision.json", {})
        decision = decision if isinstance(decision, dict) else {}
        econ = decision.get("economics") or {}
        score = decision.get("plan_score") or {}
        children = [c for c in (decision.get("children") or [])
                    if isinstance(c, dict)]
        pred_tokens, pred_calls = _QR._reconciliation_predictions(children)
        by_id = {x.unit_id: x for x in ctx.store.list()}
        _, actual_tokens, actual_calls, rework = _QR._reconciliation_subtree_usage(
            by_id, u.unit_id)
        shape = str((u.spec or {}).get("shape")
                    or econ.get("shape") or "")
        regret = _QR._reconciliation_regret(ctx, u, outcome)
        append_reconciliation(ctx.topics.dir(ctx.topic), _QR._reconciliation_row(
            ctx, u, decision, econ, score, children, shape, outcome,
            pred_tokens, pred_calls, actual_tokens, actual_calls, rework,
            regret))
    except Exception:  # noqa: swallow（对账失败不阻断终审结论）
        pass




def _second_candidate_allowed(ctx: QuadContext, u: QuadUnit) -> bool:
    """收敛状态是否允许再烧一次第二候选（探测失败按允许，成本封顶仍在）。"""
    try:
        _b = _budgets(ctx)
        _env = BE.envelope(ctx.store.list(), u.unit_id, {
            "calls": _b["topic_max_calls"],
            "tokens": _b["topic_max_tokens"],
            "active_s": _b["topic_max_active_wall_h"] * 3600})
        _conv = BE.convergence(_env)
        if not _conv["actions"]["allow_second_candidate"]:
            ctx.store.append_event(u.unit_id, {
                "event": "unit.candidates.skipped",
                "why": f"收敛状态 {_conv['level']} 停第二候选"})
            return False
    except Exception:  # noqa: swallow（探测失败不阻断，成本封顶仍在）
        pass
    return True




def _second_candidate_prompt(ctx: QuadContext, u: QuadUnit,
                             children: list, shape: str, lens: str,
                             brief_block: str) -> str:
    """第二候选的提示词：只给首候选形状摘要防锚定，用不同透镜重切。"""
    return (
        "你是 Macro-Planner。已有一份细分方案（只给形状摘要，"
        "不要照抄），请用不同透镜独立再给一份细分方案供程序"
        "确定性评分二选一。\n"
        + _QR._budget_envelope_text(ctx, u) + _planner_evidence_text(ctx, u)
        + QDL.guidance_text()
        + f"目标：{u.goal}\n继承约束：{_context_text(u)}\n"
        + "【任务书】\n" + (brief_block or "（无）") + "\n"
        + f"首候选形状摘要：shape={shape}，children={len(children)}，"
        f"kinds={sorted({str(c.get('kind') or '') for c in children if isinstance(c, dict)})}。\n"
        + f"本候选透镜：{lens}。\n"
        "每个 child 写 name/goal/kind/deliverable/acceptance/"
        "interface/independence/write_set/depends_on/estimates/"
        "evidence_refs（引用证据账本 ev- id，无证据不编造），"
        "并给 signals 自评与 aspects 覆盖矩阵（build 树必须有 "
        "verification 与 context 面）。子目标互不重叠、合起来覆盖"
        "父目标，至少 2 个。只输出 JSON：{\"schema\":"
        "\"decomposition_v2\",\"subdivide\":true,\"reason\":\"...\","
        "\"signals\":{},\"aspects\":[],\"children\":[]}。"
    )




def _second_candidate_cost_cap(ctx: QuadContext, u: QuadUnit,
                                prompt: str) -> tuple[int, float]:
    """估算第二候选成本并算封顶：Unit 信封 15% 且根预算 2% 取小。"""
    budgets = _budgets(ctx)
    root_cap = float(budgets.get("topic_max_tokens") or 0)
    try:
        env = BE.envelope(ctx.store.list(), u.unit_id, {
            "calls": budgets["topic_max_calls"],
            "tokens": budgets["topic_max_tokens"],
            "active_s": budgets["topic_max_active_wall_h"] * 3600})
        envelope_cap = float((env.get("caps") or {}).get("tokens") or 0)
    except Exception:  # noqa: swallow（信封读不到按未设帽处理，根帽仍绑定）
        envelope_cap = 0.0
    estimate = len(prompt) // 4 + QD.TREE_MAX_TOKENS
    caps = [c for c in (0.15 * envelope_cap if envelope_cap > 0 else 0,
                        0.02 * root_cap if root_cap > 0 else 0) if c > 0]
    cap = min(caps) if caps else 0
    return estimate, cap




def _second_candidate_skip(ctx: QuadContext, u: QuadUnit, candidates_path: Path,
                           record: dict, **updates) -> None:
    """记录一次未生成第二候选的账本行（防重烧守卫仍在）。"""
    record.update(updates)
    _write_json(candidates_path, record)




def _score_second_candidate(decision: dict, second: dict, problem: str | None,
                            u: QuadUnit, grounded, PS
                            ) -> tuple[dict, dict, dict]:
    """同口径给两候选打分并二选一；硬问题候选永不胜出。"""
    first_score = decision.get("plan_score") or PS.score_candidate(
        decision, grounded, parent_goal=str(u.goal or ""))
    second_score = PS.score_candidate(
        second, grounded, parent_goal=str(u.goal or ""))
    if problem:
        second_score = {**second_score, "eligible": False,
                        "score": None,
                        "hard_problems": [problem]}
    outcome = PS.pick_winner([first_score, second_score])
    return first_score, second_score, outcome




def _second_candidate_commit(ctx: QuadContext, u: QuadUnit,
                             candidates_path: Path, record: dict, *,
                             decision: dict, second: dict, first_score: dict,
                             second_score: dict, outcome: dict, lens: str,
                             cost: int) -> dict:
    """落盘二选一结果、记事件，并给胜者挂上成本/close_call 标记。"""
    winner_is_second = bool(outcome.get("winner")) and \
        outcome["winner"].get("candidate_hash") == \
        second_score.get("candidate_hash")
    record.update({
        "generated": True, "candidate_cost_tokens": cost,
        "candidates": [
            {"decision": decision, "score": first_score},
            {"decision": second, "score": second_score}],
        "winner_hash": (outcome.get("winner") or {}).get("candidate_hash"),
        "margin": outcome.get("margin"),
        "close_call": outcome.get("close_call"),
    })
    _write_json(candidates_path, record)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.candidates.scored", "lens": lens,
        "candidate_cost_tokens": cost,
        "winner_is_second": winner_is_second,
        "margin": outcome.get("margin"),
        "close_call": outcome.get("close_call")})
    winner = second if winner_is_second else decision
    winner["candidate_cost_tokens"] = cost
    if outcome.get("close_call"):
        winner["candidates_close_call"] = {
            "margin": outcome.get("margin"),
            "first_score": first_score.get("score"),
            "second_score": second_score.get("score"),
            "note": "两候选分差 <0.05，checker 可否决但改选低分者须说明",
        }
    return winner




def _second_candidate_generate(ctx: QuadContext, u: QuadUnit, prompt: str
                                ) -> tuple[dict | None, int, str]:
    """调用 planner 生成第二候选并按根 usage 差计量实际成本。

    返回 (second_or_None, cost_tokens, why)；控制信号原样上抛。
    """
    root_before = ctx.store.load(ctx.root_id).usage or {}
    tokens_before = int(root_before.get("tokens_in") or 0) \
        + int(root_before.get("tokens_out") or 0)
    kw = {"kind": "macro", "agent": "planner", "timeout": 180,
          "max_tokens": QD.TREE_MAX_TOKENS}
    if ctx.planner_model:
        kw["model"] = ctx.planner_model
    try:
        second = _QR._planner_call(ctx, u, prompt, **kw)
    except (QuadPauseRequested, QuadInfra):
        raise
    except Exception as exc:
        return None, 0, f"第二候选没答成：{type(exc).__name__}: {exc}"[:240]
    root_after = ctx.store.load(ctx.root_id).usage or {}
    cost = max(0, int(root_after.get("tokens_in") or 0)
               + int(root_after.get("tokens_out") or 0) - tokens_before)
    return second, cost, ""




def _candidate_identity(decision: dict) -> dict:
    """剔除评分/成本等易变字段，只保留决定候选形状的身份字段。"""
    return {k: v for k, v in decision.items() if k not in {
        "economics", "plan_score", "second_candidate",
        "candidate_cost_tokens", "candidates_close_call"}}


def _same_candidate_generation(existing, first_hash: str, epoch: int) -> bool:
    return (isinstance(existing, dict)
            and existing.get("first_hash") == first_hash
            and existing.get("epoch") == epoch)


def _second_lens(shape: str) -> str:
    return {
        "fanout": "按风险隔离切分（高风险部分单独成子）",
        "pipeline": "按交付物切分（每个子交付一个可验收产物）"}.get(
        shape, "按模块边界切分（沿代码模块/接口边界）")


def _maybe_second_candidate(ctx: QuadContext, u: QuadUnit,
                            decision: dict) -> dict:
    """C4 第二候选：触发判定命中且成本封顶允许时生成并二选一。

    首候选已过确定性契约+经济学闸。生成带不同透镜 steer，只给
    首候选形状摘要防锚定；两次评分同接地信号口径，硬问题候选
    永不胜出；落选与分数落 phase4_candidates.json，胜者继续原
    流程。成本封顶：预估（prompt/4 + 输出上限）≤ Unit 信封
    15% 且 ≤ 根预算 2%（未设帽不绑定）；实际成本按 root usage
    差计量（_planner_call 已走计量缝结算）记入账本。同
    epoch+首候选 hash 已生成过则跳过，防每拍重烧。
    """
    trigger = decision.get("second_candidate") or {}
    if not trigger.get("generate"):
        return decision
    if not _QR._second_candidate_allowed(ctx, u):
        return decision
    from agent_stack.flow import plan_scoring as PS
    node = _node_dir(ctx, u.unit_id)
    candidates_path = node / "phase4_candidates.json"
    identity = _candidate_identity(decision)
    first_hash = PS.candidate_hash(identity)
    existing = _read_json(candidates_path, {})
    if _same_candidate_generation(existing, first_hash, int(u.epoch)):
        return decision
    children = decision.get("children") or []
    shape = str((decision.get("economics") or {}).get("shape") or "")
    lens = _second_lens(shape)
    brief_block = _brief_text(ctx, limit=1400)
    prompt = _QR._second_candidate_prompt(ctx, u, children, shape, lens, brief_block)
    estimate, cap = _QR._second_candidate_cost_cap(ctx, u, prompt)
    record = {"first_hash": first_hash, "epoch": int(u.epoch),
              "trigger": trigger, "lens": lens,
              "candidate_cost_estimate_tokens": estimate,
              "candidate_cost_cap_tokens": cap or None}
    if cap and estimate > cap:
        _QR._second_candidate_skip(
            ctx, u, candidates_path, record, generated=False,
            why=f"预估成本 {estimate} 超封顶 {int(cap)}")
        ctx.store.append_event(u.unit_id, {
            "event": "unit.candidates.skipped", "why": record["why"]})
        return decision
    second, cost, why = _QR._second_candidate_generate(ctx, u, prompt)
    if second is None:
        _QR._second_candidate_skip(
            ctx, u, candidates_path, record, generated=False,
            **({"candidate_cost_tokens": cost} if cost else {}), why=why)
        return decision
    if not isinstance(second, dict) \
            or second.get("subdivide") is not True:
        _QR._second_candidate_skip(
            ctx, u, candidates_path, record, generated=False,
            candidate_cost_tokens=cost, why="第二候选不是细分方案")
        return decision
    second["schema"] = QD.TREE_SCHEMA
    problem = _QR._split_children_problem(ctx, u, second)
    grounded = (decision.get("economics") or {}).get("grounded_signals")
    first_score, second_score, outcome = _QR._score_second_candidate(
        decision, second, problem, u, grounded, PS)
    return _QR._second_candidate_commit(
        ctx, u, candidates_path, record, decision=decision, second=second,
        first_score=first_score, second_score=second_score, outcome=outcome,
        lens=lens, cost=cost)




def _macro_recover_children(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    """create_children 已提交但 wait_for_children 没跑：直接恢复等待。"""
    # create_children 已提交、wait_for_children 还没跑（进程被杀/掉电）。
    # 不能重新规划：那会生成一份与已存在子树不一致的新决策。直接把
    # 已提交的子节点纳入等待，恢复事故前的状态。
    u = _ensure_running(ctx, u)
    u = ctx.store.wait_for_children(u.unit_id, expected_rev=u.rev)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.children.recovered",
        "children": list(u.children_ids)})
    return FlowAction.ADVANCE.value, "恢复已创建的子 Unit，直接等待"
