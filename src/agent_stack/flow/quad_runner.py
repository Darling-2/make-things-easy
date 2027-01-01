"""Quad-Step 四步 Unit 树引擎。

旧 11 相位容器仍由 unit_runner 排空；本引擎只处理 engine_version=quad_step_v1
的新 Topic。状态事实在 nodes/<unit_id>/unit.json，Topic.phase 只是兼容投影。
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from agent_stack.contracts import TERMINAL_PHASES, FlowAction, PausedBy
from agent_stack.contracts.unit import QuadPhase, QuadUnit, ScheduleState
from agent_stack.flow import intake as INTAKE
from agent_stack.flow import quad_escalation as QE
from agent_stack.flow import quad_intervention as QI
from agent_stack.limits import as_bool
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.ports import obslog as OBS
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicPhase, TopicStore
from agent_stack.flow.quad_context import (  # noqa: F401  再导出：既有引用面不变
    QuadBudgetExceeded, QuadContext, QuadHooks, QuadInfra, QuadPauseRequested,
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
from agent_stack.flow.quad_children_flow import (
    _attach_child_deliverables, _collect_child_results,
    _integrate_child_results, _promote_failed_children,
    _record_partial_delivery,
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
from agent_stack.flow.quad_runner_planning import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _convergence_state, _budget_envelope_text, _split_basic_problem,
    _split_economics_problems, _split_children_problem, _decision_valid,
    _tasks, _mode, _resolve_execution_mode, _ancestor_ids, _visibility,
    _process_contract_cr, _write_unit_zones, _dependency_scope,
    _dependency_candidates, apply_pending_human, _settle_human, _planner_call,
    _feedback_path, _task_state_path, _load_task_runs, _task_upstream,
    _task_prompt, _depth, _declared_files, _canonical_report,
    _task_boundary_lists, _assembler_fact_boundary,
)
from agent_stack.flow.quad_runner_check import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _primary_producer, _available_model_families, _dispatch_checker,
    _attempt_fenced, _check_policy, _merge_check_record,
    _record_check_calibration, _record_check_feedback, _check_with_rebuttal,
    _check_apply_rebuttals, _anchor_check_defects, _anchor_retry_once,
    _anchor_retry_material, _check_normalize,
    _prior_defects_section, _convergence_metrics,
    _check_defect_fp, _check_report,
    _check, _reject, _refund_vague_round, _record_forced_reject,
    _record_verdict_no_round, _bump_round, _review_targets,
    _merge_task_result, _expand_rework_targets, _task_rework_note,
    _schedule_task_rework, _maybe_reject_child, _plan_advisories,
)
from agent_stack.flow.quad_runner_micro import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _HOLDOUT_MAX_COMMANDS, _HOLDOUT_UNSAFE, _generated_holdout_problems,
    _holdout_review_bad_indices, _review_generated_holdout,
    _maybe_generate_holdout, _micro_validate_existing_plan,
    _micro_prompt_head, _MICRO_PLAN_SPEC, _micro_append_context,
    _micro_ask_planner, _micro_generate_plan, _micro_deterministic_problems,
    _micro_check_material, _micro_apply_mode, _micro_advance, _micro_planning,
)
from agent_stack.flow.quad_runner_session import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _ensure_worktree, _session_key, _legacy_session_candidate,
    _adopt_legacy_session, _session_store, _usage_baseline,
    _record_session_usage, _handoff_count, _set_handoff, _handoff_precheck,
    _handoff_summarize, _handoff_session, _external_driver,
    _sandbox_requested, _orca_binding_raw, _orca_dispatch_config,
    _orca_wait_worker, _maybe_orca_dispatch, _accepts_param, _session_budget,
    _session_budget_handoff, _session_kwargs, _settle_session_result,
    _session_outcome, _run_session, _rollback_shared_verify, _reverify_merged,
    _merge_isolated_result, _discard_uncommitted, _maybe_dynamic_delegation,
)
from agent_stack.flow.quad_runner_waves import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _phase_task_capacity, _load_phase_runs, _record_wave_task_result,
    _record_wave_failures, _resolve_wave_errors, _stage_rows_for,
    _build_phase_material, _phase_no_tasks, _write_verification_feedback,
    _finish_direct_phase, _finish_verified_phase, _direct_phase,
)
from agent_stack.flow.quad_runner_aggregation import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _C3_MATERIAL_CONTRACT, _commit_staged_report, _aggregating, _parent_brief,
    _explorer_file_outputs, _exploration_replan_prompt,
    _validate_replan_decision, _apply_exploration_replan, _replan_evidence,
    _maybe_replan_after_exploration, _record_decision_shape,
    _reconciliation_predictions, _reconciliation_subtree_usage,
    _reconciliation_regret, _reconciliation_row, _record_reconciliation,
    _second_candidate_allowed, _second_candidate_prompt,
    _second_candidate_cost_cap, _second_candidate_skip,
    _score_second_candidate, _second_candidate_commit,
    _second_candidate_generate, _maybe_second_candidate,
    _macro_recover_children,
)
from agent_stack.flow.quad_runner_macro import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _macro_prompt, _macro_decide, _macro_check_reject, _macro_review_material,
    _macro_finish_unit, _macro_planning, _maybe_auto_rebalance,
)
from agent_stack.flow.quad_runner_final import (  # noqa: F401  再导出：既有引用面不变（拆分）
    _PANEL_MIN_UNITS, _PANEL_MIN_CHANGED_FILES, _panel_needed, _panel_run,
    _panel_verdict, _panel_store_verdict, _panel_ledger, _panel_final_check,
    _final_collect, _final_snapshot, _final_scorecard, _final_material,
    _final_scorecard_issues, _final_run_check, _final_apply_rework,
    _final_review, _ensure_reverse_plan,
)


def default_context(topic: str, *, topics: TopicStore | None = None) -> QuadContext:
    topics = topics or TopicStore()
    t = topics.load(topic)
    if not str(t.unit_id or "").strip():
        raise ValueError(f"不是 Quad Unit 根 Topic：{topic}")
    from agent_stack import llm as LLM
    from agent_stack.agents import session as SESS
    from agent_stack.agents import shell_backend as SHELL_BACKEND
    from agent_stack.limits import load as limits_load, unit_budget
    ul = limits_load().get("unit") or {}
    if not t.budget:
        topics.set_phase(topic, t.phase, budget=unit_budget(ul))
    if SHELL_BACKEND.local_cli("planner")[0]:
        # 壳把 planner 交给本机 CLI agent：planner 产物的模型身份取该 agent
        # 的 family/model 标识；不再问模型网关 pick（否则会拿一个没真用的
        # 网管模型名去算生产家族与跨家族排除）。
        planner_model = SHELL_BACKEND.model_id("planner")
    else:
        try:
            planner_model = str(LLM.pick("plan") or "")
        except Exception:  # noqa: BLE001  # noqa: swallow（选型不可用=审查降级为非强制独立）
            planner_model = ""
    return QuadContext(
        topics=topics, topic=topic, root_id=str(t.unit_id),
        llm=SHELL_BACKEND.llm_complete,
        session=SESS.run,
        checker=SHELL_BACKEND.gate_judge,
        max_check_rounds=int(ul.get("max_repair") or 3),
        max_units=_unit_budget_from(t.budget or {}, ul),
        max_depth=int(ul.get("max_depth") or 0), planner_model=planner_model,
        require_independent_checker=as_bool(ul.get("require_independent_checker")),
        session_timeout_s=max(1, int(ul.get("session_timeout_s") or 900)),
        infra_pause_streak=max(1, int(ul.get("infra_pause_streak") or 3)),
    )




def _attach_rebuttals(result: dict, rebuttals: list) -> dict:
    """失败结果附加反驳记录与待 checker 复审的缺陷 id 列表。"""
    if not rebuttals:
        return result
    return {**result, "rebuttals": rebuttals,
            "rebuttal_pending_checker": [
                r["defect_id"] for r in rebuttals
                if r["status"] == "pending_checker_review"]}


def _reset_shared_worktree(ctx: QuadContext, u: QuadUnit, task: dict,
                         wt: Path, base_ref: str, isolated: bool,
                         branch: str, out: str, model: str, detail: str,
                         changed: list[str] | None, rebuttals: list) -> dict:
    """冻结区等策略拒绝：隔离树直接丢弃，共享树按写集+改动回滚。"""
    from agent_stack.flow import workspace as WS
    if isolated:
        GITCMD.run(["reset", "--hard", base_ref], cwd=str(wt),
                  capture_output=True)
        GITCMD.run(["clean", "-fd"], cwd=str(wt), capture_output=True)
    else:
        ok_reset, why = WS.restore_paths(
            wt, list(task.get("write_set") or []) + list(changed or []),
            base_ref)
        if not ok_reset:
            raise QuadInfra(
                f"{task['id']} 项目工作区无法安全复位：{why[:160]}")
    ctx.store.append_event(u.unit_id, {
        "event": "unit.task.policy_rejected", "task_id": task["id"],
        "why": detail[:240]})
    result = {"task_id": task["id"], "cwd": str(wt), "base_ref": base_ref,
              "output": out, "model": model, "verify_ok": False,
              "verify": f"policy rejection: {detail}", "committed": False,
              "policy_rejected": True, "isolated": isolated,
              "branch": branch, "worktree_path": str(wt)}
    return _attach_rebuttals(result, rebuttals)


def _handle_commit_failure(ctx: QuadContext, u: QuadUnit, task: dict,
                          wt: Path, base_ref: str, isolated: bool,
                          branch: str, out: str, model: str, ok: bool,
                          verify: str, detail: str, changed_files: list,
                          rebuttals: list) -> dict:
    """提交失败分流：冻结区回滚、无改动/无暂存按 no_change 判定，其余基础设施错。"""
    if "冻结区" in detail or detail.startswith("写集硬门禁："):
        return _reset_shared_worktree(
            ctx, u, task, wt, base_ref, isolated, branch, out, model,
            detail, changed_files, rebuttals)
    if any(x in detail for x in ("没有产生任何改动", "没能进暂存区")):
        no_change = "NO_CHANGE:" in str(out or "") and ok
        result = {"task_id": task["id"], "cwd": str(wt), "base_ref": base_ref,
                  "output": out, "model": model,
                  "verify_ok": bool(no_change),
                  "verify": verify if no_change else detail,
                  "committed": False, "no_change": bool(no_change),
                  "changed_files": changed_files, "isolated": isolated,
                  "branch": branch, "worktree_path": str(wt)}
        return _attach_rebuttals(result, rebuttals)
    raise QuadInfra(f"{task['id']} 提交失败：{detail[:200]}")


def _same_error_streak(ctx: QuadContext, u: QuadUnit, task: dict) -> int:
    """Consecutive trailing same-fingerprint failure count for the task."""
    try:
        runs = (_load_task_runs(ctx, u).get("tasks") or {})
        row = runs.get(str(task.get("id") or ""))
        history = list((row or {}).get("attempt_fingerprints") or [])
        if not history:
            return 0
        last = str(history[-1])
        streak = 1
        for fp in reversed(history[:-1]):
            if str(fp) != last:
                break
            streak += 1
        return streak
    except Exception:  # noqa: BLE001  # noqa: swallow（返工指纹读不到按未触发诊断处理）
        return 0


def _route_scout(ctx: QuadContext, u: QuadUnit, role: str, task: dict,
                 feedback_text: str, wt: Path) -> str:
    """route_to 先遣侦察：checker 指名 explorer/planner 时真消费。

    此前 route_to 只记账 consumed=False，缺陷根因是缺调研时 executor
    仍硬改空转。现在返工会话前先派指名工种做只读侦察（不改产物），
    结论注入返工反馈上下文；原生产者仍交付、仍过同一闸门复判，
    生产/判断分离与预算结算不变（侦察会话走 _run_session 计量）。
    侦察失败不阻断返工，留痕后按原反馈继续。
    """
    try:
        data = json.loads(feedback_text) if feedback_text.strip() else {}
    except ValueError:
        return feedback_text
    route = str((data or {}).get("route_to_next") or "")
    if route not in ("explorer", "planner") or route == role:
        return feedback_text
    feedback = str(data.get("feedback") or feedback_text)
    scout_prompt = (
        f"你是 {route} 先遣侦察。检查者判定返工根因是缺{route}工种，"
        "请只做调研/重规划，不要修改任何产物文件。\n"
        f"Unit 目标：{u.goal}\nTask 目标：{task.get('goal', '')}\n"
        f"交付物：{task.get('deliverable', '')}\n\n"
        f"检查者反馈：\n{feedback[:6000]}\n\n"
        "输出：根因假设、已核实的事实（带文件:行号/证据）、"
        "建议的修复路线与风险。控制面会把你的结论交给原生产者返工。")
    try:
        streak = _same_error_streak(ctx, u, task)
        stage_kw = ({"stage": "same_error_diag", "same_error_streak": streak}
                    if streak >= 2 else {})
        out, _model = _run_session(ctx, ctx.store.load(u.unit_id), route,
                                   scout_prompt, wt, "", task=task,
                                   fresh=True, **stage_kw)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（侦察失败不阻断返工，留痕继续）
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.route_to_scout_failed",
            "route_to": route, "task_id": task.get("id"),
            "why": f"{type(exc).__name__}: {exc}"[:240]})
        return feedback_text
    ctx.store.append_event(u.unit_id, {
        "event": "unit.rework.route_to_consumed", "route_to": route,
        "task_id": task.get("id"), "consumed": True})
    return (feedback_text + "\n\n【route_to 先遣侦察结论（"
            + route + "）】\n" + str(out or "")[:4000] + "\n")


def _write_scope_relatives(rows: list, u: QuadUnit, parent_id: str) -> set[str]:
    """Return ids of u, its ancestors and descendants excluded from peers."""
    by_id = {str(row.unit_id): row for row in rows}
    related = {str(u.unit_id)}
    cur = str(parent_id)
    while cur and cur in by_id and cur not in related:
        related.add(cur)
        cur = str(by_id[cur].parent_id or "")
    stack = [str(x) for x in (u.children_ids or [])]
    while stack:
        cid = stack.pop()
        if cid in related:
            continue
        related.add(cid)
        row = by_id.get(cid)
        if row:
            stack.extend(str(x) for x in (row.children_ids or []))
    return related


def _write_scope_row_paths(ctx: QuadContext, row) -> list[str]:
    """Return write-set paths declared by one unit and its phase1 plan tasks."""
    paths = list((row.spec or {}).get("write_set") or [])
    plan_path = _node_dir(ctx, row.unit_id) / "phase1_plan.json"
    plan = _read_json(plan_path, {}) if plan_path.is_file() else {}
    for task in (plan.get("tasks") or []) if isinstance(plan, dict) else []:
        if isinstance(task, dict):
            paths.extend(task.get("write_set") or [])
    return list(dict.fromkeys(str(p) for p in paths if str(p)))


def _write_scope_peers(ctx: QuadContext, u: QuadUnit, parent_id: str
                       ) -> tuple[list[list[str]], list[list[str]]]:
    """Return active peer write sets and all committed peer write sets."""
    peer_write_sets: list[list[str]] = []
    committed_peer_write_sets: list[list[str]] = []
    try:
        rows = ctx.store.list() if hasattr(ctx.store, "list") else []
        related = _write_scope_relatives(rows, u, parent_id)
        for row in rows:
            if str(row.unit_id) in related:
                continue
            paths = _write_scope_row_paths(ctx, row)
            if not paths:
                continue
            committed_peer_write_sets.append(paths)
            if (not row.terminal and str(row.schedule_state or "")
                    == ScheduleState.RUNNING.value):
                peer_write_sets.append(paths)
    except Exception as exc:
        raise QuadInfra(
            f"读取并发单元写集失败：{type(exc).__name__}: {exc}") from exc
    return peer_write_sets, committed_peer_write_sets


def _write_scope_locked_paths(u: QuadUnit) -> list[str]:
    """Return contract and ready-export paths locked by sibling providers."""
    context = u.inherit_context or {}
    locked_contract_paths = []
    for contract in context.get("sibling_contracts") or []:
        if (isinstance(contract, dict)
                and str(contract.get("provider_id") or "") != u.unit_id):
            locked_contract_paths.extend(contract.get("provider_write_set") or [])
    for export in context.get("ready_exports") or []:
        if isinstance(export, dict) and export.get("artifact"):
            locked_contract_paths.append(str(export["artifact"]))
    return sorted(set(locked_contract_paths))


def _task_write_scope(ctx: QuadContext, u: QuadUnit) -> dict:
    """Return sibling/peer write scope and locked contract paths for unit u."""
    parent_id = str(u.parent_id or "").strip()
    if not parent_id:
        return {"strict": False, "sibling_write_sets": [],
                "locked_contract_paths": []}
    try:
        parent = ctx.store.load(parent_id)
        siblings = [ctx.store.load(uid) for uid in (parent.children_ids or [])
                    if str(uid) != u.unit_id]
    except Exception as exc:
        raise QuadInfra(
            f"读取兄弟写集/契约范围失败：{type(exc).__name__}: {exc}") from exc
    sibling_write_sets = [list((s.spec or {}).get("write_set") or [])
                          for s in siblings
                          if s.control_state != "retired" and (s.spec or {}).get("write_set")]
    peer_write_sets, committed_peer_write_sets = _write_scope_peers(
        ctx, u, parent_id)
    return {"strict": True, "sibling_write_sets": sibling_write_sets,
            "peer_write_sets": peer_write_sets,
            "committed_peer_write_sets": committed_peer_write_sets,
            "locked_contract_paths": _write_scope_locked_paths(u)}


def _run_shared_task(ctx: QuadContext, u: QuadUnit, role: str, task: dict,
                     base_ref: str, feedback_root: Path, wt: Path,
                     verify_timeout_s: int = 120, *, isolated: bool = False,
                     branch: str = "", arena_note: str = "") -> dict:
    """在项目工作区（或隔离 task worktree）里跑一个 task：会话 → 验收 → 提交。

    write_set 已降级为软分工建议：提交记录任务真实改动清单，不再因“写集外
    文件”硬拒绝；冻结区仍是硬闸。调用方持有 `project_write_lock`（共享路径）
    或独立 worktree（并行波乐观并发）。
    """
    from agent_stack.flow import workspace as WS

    _ensure_running(ctx, ctx.store.load(u.unit_id))
    feedback_file = feedback_root / f"{role}-{task['id']}.json"
    feedback_text = (feedback_file.read_text(encoding="utf-8", errors="replace")
                     if feedback_file.is_file() else "")
    feedback_text = _route_scout(ctx, u, role, task, feedback_text, wt)
    current = ctx.store.load(u.unit_id)
    prompt = _task_prompt(ctx, current, role, task, feedback_text)
    if arena_note:
        prompt = (prompt + "\n\n## Arena 候选策略（只影响做法，不改验收）\n"
                  + str(arena_note))
    from agent_stack.flow import prompt_pack as PP
    pack_dir = _node_dir(ctx, current.unit_id) / "prompts" / PP.safe_name(
        f"task-{task.get('id') or role}")
    extra_ro = [pack_dir]
    brief_file = ctx.topics.dir(ctx.topic) / "BRIEF.md"
    if brief_file.is_file():
        extra_ro.append(brief_file)
    fresh = '"fresh_session": true' in feedback_text
    out, model = _run_session(ctx, current, role,
                              prompt, wt, u.session_affinity, task=task,
                              fresh=fresh, extra_read_only=tuple(extra_ro))
    rebuttals = _record_rebuttals(ctx, u, task, out, feedback_text)

    verify = "not_required"
    ok = True
    if task.get("verify_commands"):
        hooks: list[str] = []
        try:
            from agent_stack.flow import benchmark_contracts as BC
            hooks = BC.integrity_violations(WS.changed_since(wt, base_ref))
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（验前读不到 git 状态时不误伤任务执行，落盘闸仍会 fail-closed 拦截）
            ctx.store.append_event(u.unit_id, {
                "event": "unit.task.integrity_check_skipped",
                "task_id": task.get("id"),
                "why": f"{type(exc).__name__}: {exc}"[:200]})
        if hooks:
            ok = False
            verify = ("✗ 检测到 Python 启动钩子文件（sitecustomize/usercustomize/.pth）："
                      "这类文件在解释器启动时自动执行，可绕过验收；拒绝本次验证："
                      + "、".join(hooks[:4]))
            ctx.store.append_event(u.unit_id, {
                "event": "unit.task.integrity_hook_blocked",
                "task_id": task.get("id"), "files": hooks[:5]})
        else:
            ok, verify = WS.verify(task, wt, timeout=verify_timeout_s)
            if not ok and "||VERIFY_ENV" in verify:
                raise QuadInfra(f"{task['id']} 验证环境不可用：{verify}")

    if not isolated and not ok and task.get("verify_commands"):
        changed = _rollback_shared_verify(ctx, u, task, wt, base_ref)
        return _attach_rebuttals({
            "task_id": task["id"], "cwd": str(wt), "base_ref": base_ref,
            "output": out, "model": model, "verify_ok": False,
            "verify": verify, "committed": False, "isolated": False,
            "branch": branch, "worktree_path": str(wt),
            "changed_files": changed}, rebuttals)
    task_commit = {"id": f"{u.unit_id}-e{u.epoch}-task-{task['id']}",
                   "goal": task["goal"], "write_set": task.get("write_set") or [],
                   "_write_scope": _task_write_scope(ctx, u)}
    # base_ref..HEAD + 工作区改动一起纳入真实变更清单（允许执行者自行 commit）。
    committed, detail, changed_files = WS.commit_optimistic(
        wt, task_commit, base_ref=base_ref)
    if not committed:
        return _handle_commit_failure(
            ctx, u, task, wt, base_ref, isolated, branch, out, model, ok,
            verify, detail, changed_files, rebuttals)
    head = GITCMD.run(["rev-parse", "HEAD"], cwd=str(wt),
                     capture_output=True, text=True)
    commit = (head.stdout or "").strip() if head.returncode == 0 else ""
    result = {"task_id": task["id"], "cwd": str(wt), "base_ref": base_ref,
              "output": out, "model": model, "verify_ok": ok, "verify": verify,
              "committed": True, "commit": commit,
              "verify_commands": list(task.get("verify_commands") or []),
              "changed_files": changed_files}
    if isolated:
        result.update({"isolated": True, "branch": branch,
                       "worktree_path": str(wt)})
    return result




def _maybe_a2a_delegate(ctx: QuadContext, u: QuadUnit, role: str,
                        label: str, gate: str,
                        node: Path) -> tuple[str, str] | None:
    """A2A 远端委派接线（AGENT_STACK_A2A_DELEGATE 开且配置命中时）。

    返回 None = 不委派/失败降级本地，调用方走原本地路径；返回
    (action, why) = 本阶段已由委派路径收口。远端只是生产者：
    结果文本进 phase2 材料后走既有 _check（C2/E1），direct 模式
    也不跳过——远端自报 completed 不是证据。失败按配置策略：
    fallback_local 降级本地执行，fail 记强制拒绝烧一轮。开关关
    时 delegate_for_unit 直接 None，不读配置不联网，行为不变。
    """
    from agent_stack.flow import a2a_delegate as AD
    try:
        cfg = AD.delegate_for_unit(u)
    except AD.A2ADelegateConfigError as exc:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.a2a_delegate.config_error",
            "why": str(exc)[:240]})
        raise QuadInfra(f"A2A 委派配置非法：{exc}") from exc
    if cfg is None:
        return None
    _ensure_running(ctx, u)
    reservation = _reserve_call(ctx, u, "a2a_delegate")
    started = time.monotonic()
    ctx.store.append_event(u.unit_id, {
        "event": "unit.a2a_delegate.started", "delegate": cfg.name,
        "skill": cfg.skill, "role": role, "on_failure": cfg.on_failure})
    try:
        outcome = AD.run_delegation(cfg, u, role=role)
    finally:
        _settle_reservation(ctx, u, reservation,
                            active_s=time.monotonic() - started)
    _write_json(node / "a2a_delegation.json", outcome.ledger_row())
    if not outcome.ok:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.a2a_delegate.failed",
            **outcome.ledger_row(), "on_failure": cfg.on_failure})
        if cfg.on_failure == "fallback_local":
            return None
        verdict = {"verdict": "reject", "reasons": [
            f"A2A 远端委派失败（{outcome.error_kind}）：{outcome.why}"]}
        _record_forced_reject(ctx, u, label, verdict)
        return _reject(ctx, ctx.store.load(u.unit_id), label,
                       u.phase, verdict)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.a2a_delegate.completed", **outcome.ledger_row()})
    # producer 主体标注走 flows 构造器（flow→gateways 向下合法），
    # 合法名与手拼逐字节一致。card_name 是远端未清洗输入，含空格
    # 等拼不出矩阵认得的主体时回退本地配置名 cfg.name 并留痕——
    # 委派已成功，不因标注形状砸掉整段；两者都非法是配置问题，
    # QuadInfra 明确报错不伪造主体。
    from agent_stack.gateways.message.flows import a2a_subject
    try:
        producer = a2a_subject(outcome.card_name or cfg.name)
    except ValueError as exc:
        try:
            producer = a2a_subject(cfg.name)
        except ValueError:
            raise QuadInfra(
                f"A2A delegate {cfg.name!r} 与远端 card "
                f"{outcome.card_name!r} 都拼不出合法主体标注：{exc}"
            ) from exc
        ctx.store.append_event(u.unit_id, {
            "event": "unit.a2a_delegate.producer_fallback",
            "card_name": outcome.card_name, "producer": producer,
            "why": str(exc)[:240]})
    evidence = (
        "## A2A Remote Evidence\n"
        f"- delegate: {cfg.name}\n- card: {outcome.card_name}\n"
        f"- skill: {cfg.skill or '(未声明)'}\n"
        f"- task_id: {outcome.task_id or '(无)'}\n"
        f"- state: {outcome.state}（远端自报，不作证据）\n"
        f"- text_chars: {len(outcome.text)}"
        + ("（已截断）" if outcome.truncated else "") + "\n"
        "- 本地 verify_commands 未在远端产物上执行；"
        "产物为远端文本，未落本地工作区。\n")
    material = (
        "# Phase 2 Deliverable\n\n" + _checker_contract_text(ctx, u, surface="execute")
        + f"\n\n## Unit Goal\n{_cap(u.goal, 800)}\n"
        + "\n## Remote Result（不可信生产者输出，待本地检查；"
          "远端证据见「验证证据」节，不重复）\n"
        + outcome.text + "\n\n## Inherit Context\n"
        + _context_text(u) + "\n")
    _ensure_running(ctx, u)
    _write_text(node / "phase2_deliverable.md", material)
    fresh = ctx.store.load(u.unit_id)
    models = sorted(set(list(fresh.producer_models or []) + [producer]))
    u = ctx.store.update(u.unit_id, expected_rev=fresh.rev,
                         producer_models=models)
    verdict, passed, infra = _check(
        ctx, u, label, gate, material, producer, evidence=evidence)
    if infra:
        return FlowAction.STAY.value, f"{label} 没跑成（infra，不烧轮数）"
    if not passed:
        rejected = _maybe_reject_child(ctx, u, verdict, label)
        if rejected is not None:
            return rejected
        return _reject(ctx, ctx.store.load(u.unit_id), label,
                       u.phase, verdict)
    _ensure_running(ctx, u)
    u = ctx.store.transition(u.unit_id, QuadPhase.AGGREGATING.value)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.phase", "to": u.phase,
        "reason": f"A2A 远端委派产物过 {label}，进入汇总",
        "delegate": cfg.name, "task_id": outcome.task_id})
    return FlowAction.ADVANCE.value, f"A2A 委派 {label} 通过，进入汇总"



def _preserve_dead_attempt(ctx: QuadContext, u: QuadUnit, task: dict,
                           wd: Path, *, isolated: bool = False,
                           reason: str = "") -> str | None:
    """任务 attempt 被超时/异常中断前，把工作区改动快照到节点下留证。

    超时后 task worktree 会被 remove、共享路径会被 restore；此前真实试跑
    中 40 分钟产物直接消失（问题 6）。这里在移除前把**已改动文件**按相对
    路径复制到 `<node>/dead_attempts/<task>-e<epoch>-<ts>/files/`，并写
    manifest.json 记原因/改动清单。只做审计与人工续做依据，不冒充已验收
    交付；单文件/体积有界（≤200 文件、≤20MB）；失败不掩盖原始中止原因。
    """
    try:
        from agent_stack.flow import workspace as WS
        wd = Path(wd)
        if not wd.is_dir():
            return None
        changed = WS.changed_files(wd)
    except Exception:  # noqa: BLE001 # noqa: swallow（读改动失败不阻断原错误上抛）
        return None
    if not changed:
        return None
    import shutil as _shutil
    tid = "".join(c if c.isalnum() or c in "._-" else "_"
                  for c in str(task.get("id") or "task"))
    ts = time.strftime("%Y%m%d-%H%M%S")
    epoch = int(getattr(u, "epoch", 0) or 0)
    dest = _node_dir(ctx, u.unit_id) / "dead_attempts" / f"{tid}-e{epoch}-{ts}"
    files_dir = dest / "files"
    copied: list[str] = []
    skipped: list[str] = []
    total = 0
    try:
        for rel in changed:
            try:
                src = wd / rel
                if src.is_symlink() or not src.is_file():
                    skipped.append(rel)
                    continue
                size = src.stat().st_size
                if len(copied) >= 200 or total + size > 20 * 1024 * 1024:
                    skipped.append(rel)
                    continue
                dst = files_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                _shutil.copy2(src, dst)
                copied.append(rel)
                total += size
            except Exception:  # noqa: BLE001 # noqa: swallow（单文件快照失败记 skipped）
                skipped.append(rel)
        if not copied:
            return None
        _write_json(dest / "manifest.json", {
            "task_id": str(task.get("id") or ""),
            "unit_id": u.unit_id,
            "epoch": epoch,
            "reason": str(reason or "")[:400],
            "isolated": bool(isolated),
            "changed_total": len(changed),
            "copied": copied,
            "skipped": skipped[:50],
            "bytes": total,
            "created_at": ts,
        })
        ctx.store.append_event(u.unit_id, {
            "event": "unit.task.dead_attempt.preserved",
            "task_id": str(task.get("id") or ""),
            "dir": str(dest), "copied": len(copied), "bytes": total})
        return str(dest)
    except Exception:  # noqa: BLE001 # noqa: swallow（快照失败不掩盖原始中止原因）
        return None


def _arena_prepare_candidates(ctx: QuadContext, u: QuadUnit, wt: Path,
                              tid: str, k: int, task: dict) -> tuple[str, list]:
    """读项目 HEAD 并建 k 个隔离候选树；失败清理已建树后 re-raise。"""
    from agent_stack.flow import workspace as WS
    created: list[dict] = []
    try:
        head = GITCMD.run(["rev-parse", "HEAD"], cwd=str(wt),
                          capture_output=True, text=True)
        if head.returncode != 0:
            raise QuadInfra(f"{tid}: arena 无法读取项目工作区 HEAD")
        base_ref = (head.stdout or "").strip()
        for i in range(k):
            label = f"c{i + 1}"
            tcopy = dict(task)
            tcopy["id"] = f"{tid}-{label}"
            tree, branch = WS.make_isolated_tree(
                wt, ctx.topic, u.unit_id, f"{tid}-{label}")
            created.append({"label": label, "tree": tree, "branch": branch,
                            "task": tcopy})
        return base_ref, created
    except Exception:
        for item in created:
            WS.remove_isolated_tree(wt, item["tree"], item["branch"])
        raise


def _arena_run_candidates(ctx: QuadContext, u: QuadUnit, role: str,
                          base_ref: str, feedback_root: Path, created: list,
                          verify_timeout_s: float, lens_list: list) -> list[dict]:
    """并行跑 k 个候选（隔离树 + 各自 lens），返回候选行（结果/错误/摘要）。"""
    from concurrent.futures import ThreadPoolExecutor
    from agent_stack.runtime import capacity as CAP

    def _one(item: dict):
        try:
            with CAP.priority_scope(CAP.PRIORITY_TASK):
                res = _run_shared_task(
                    ctx, u, role, item["task"], base_ref, feedback_root,
                    item["tree"], verify_timeout_s=verify_timeout_s,
                    isolated=True, branch=item["branch"],
                    arena_note=lens_list[int(item["label"][1:]) - 1])
            return item, res, ""
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（单候选失败进选择记录，不炸整组）
            return item, None, f"{type(exc).__name__}: {exc}"[:240]

    with ThreadPoolExecutor(max_workers=max(1, min(len(created), 4))) as pool:
        outcomes = list(pool.map(_one, created))
    return [{
        "label": item["label"],
        "verify_ok": bool(res and res.get("verify_ok")),
        "changed_files": list((res or {}).get("changed_files") or []),
        "model": str((res or {}).get("model") or ""),
        "summary": str((res or {}).get("output") or "")[:600],
        "error": err, "result": res, "item": item}
        for item, res, err in outcomes]


def _arena_judge_fn(ctx: QuadContext, u: QuadUnit, task: dict, candidates: list):
    """可选盲测裁判：开关开且幸存 ≥2 才返回闭包（只喂匿名视图）。"""
    from agent_stack.flow import arena as AR
    if not AR.judge_enabled():
        return None
    if sum(1 for c in candidates if c["verify_ok"]) < 2:
        return None

    def judge_fn(view):
        prompt = AR.build_judge_prompt(
            view, goal=str(task.get("goal") or getattr(u, "goal", "") or ""))
        res = _call_llm(ctx, u, prompt, kind="review",
                        agent="arena_judge", max_tokens=200)
        if isinstance(res, dict):
            return str(res.get("display") or "")
        from agent_stack.core.jsonx import extract_json
        return str((extract_json(str(res)) or {}).get("display") or "")

    return judge_fn


def _arena_candidate_rows(candidates: list) -> list[dict]:
    """账本里的候选简要行（label/verify_ok/改动数/模型/错误）。"""
    return [{"label": c["label"], "verify_ok": c["verify_ok"],
             "changed_files": len(c["changed_files"]),
             "model": c["model"], "error": c["error"]}
            for c in candidates]


def _arena_record(ctx: QuadContext, u: QuadUnit, tid: str, k: int,
                  sel: dict, candidates: list) -> None:
    """落 arena-<task>.json 并写 unit.arena.scored 事件。"""
    from agent_stack.flow import arena as AR
    node = _node_dir(ctx, u.unit_id)
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in tid)
    _write_json(node / f"arena-{safe}.json", {
        "schema": AR.SCHEMA, "task_id": tid, "k": k,
        "selected": sel.get("winner_label") or "",
        "survivors": sel.get("survivors") or [],
        "rejected": sel.get("rejected") or [],
        "blind_order": sel.get("blind_order") or [],
        "judge_used": bool(sel.get("judge_used")),
        "candidates": _arena_candidate_rows(candidates)})
    ctx.store.append_event(u.unit_id, {
        "event": "unit.arena.scored", "task_id": tid, "k": k,
        "selected": sel.get("winner_label") or "",
        "survivors": len(sel.get("survivors") or []),
        "rejected": len(sel.get("rejected") or []),
        "judge_used": bool(sel.get("judge_used"))})


def _arena_cleanup_candidates(wt: Path, created: list, keep_label: str) -> None:
    """清理隔离树：保留 label==keep_label 的候选，其余全删（空串=全删）。"""
    from agent_stack.flow import workspace as WS
    for item in created:
        if item["label"] != keep_label:
            WS.remove_isolated_tree(wt, item["tree"], item["branch"])


def _arena_fail_result(tid: str, wt: Path, base_ref: str, k: int,
                       candidates: list) -> dict:
    """全候选失败的结果：不硬选，保留失败明细。"""
    detail = "; ".join(
        f"{c['label']}:{c['error'] or 'verify_failed'}" for c in candidates)
    return {"task_id": tid, "cwd": str(wt), "base_ref": base_ref,
            "output": "", "model": next(
                (c["model"] for c in candidates if c["model"]), ""),
            "verify_ok": False,
            "verify": f"arena {k} 候选全失败：{detail}"[:1000],
            "committed": False, "merged": False, "isolated": False,
            "changed_files": []}


def _run_arena_phase_task(ctx: QuadContext, u: QuadUnit, role: str,
                          task: dict, wt: Path, feedback_root: Path,
                          verify_timeout_s: float, k: int) -> dict:
    """同 task 跑 k 个隔离候选 → 可执行验证过滤/选择 → 只返回胜者或失败。"""
    from agent_stack.flow import arena as AR
    tid = str(task.get("id") or "task")
    lens_list = AR.lenses(k)
    base_ref, created = _arena_prepare_candidates(ctx, u, wt, tid, k, task)
    candidates = _arena_run_candidates(ctx, u, role, base_ref, feedback_root,
                                       created, verify_timeout_s, lens_list)
    seed = f"{ctx.topic}:{u.unit_id}:{tid}:{getattr(u, 'epoch', 0)}"
    judge_fn = _arena_judge_fn(ctx, u, task, candidates)
    sel = AR.select(candidates, judge=judge_fn, seed=seed)
    _arena_record(ctx, u, tid, k, sel, candidates)
    winner_label = str(sel.get("winner_label") or "")
    winner = next((c for c in candidates
                   if c["label"] == winner_label and c.get("result")), None)
    if winner is None:
        _arena_cleanup_candidates(wt, created, "")
        return _arena_fail_result(tid, wt, base_ref, k, candidates)
    _arena_cleanup_candidates(wt, created, winner_label)
    res = dict(winner["result"] or {})
    res["task_id"] = tid
    res["arena"] = {"label": winner_label, "k": k,
                    "survivors": sel.get("survivors") or [],
                    "rejected": sel.get("rejected") or []}
    return res


def _run_phase_task(ctx: QuadContext, u: QuadUnit, role: str, task: dict,
                    wt: Path, feedback_root: Path, verify_timeout_s: float,
                    isolate_wave: bool):
    from agent_stack.flow import workspace as WS
    from agent_stack.runtime import capacity as CAP
    if role == "executor":
        from agent_stack.flow import arena as AR
        k = AR.requested_k(task, role)
        if not AR.experiment_enabled():
            k = 1
        if k > 1:
            return _run_arena_phase_task(ctx, u, role, task, wt,
                                         feedback_root, verify_timeout_s, k)
    if isolate_wave:
        try:
            task_wt, branch = WS.make_isolated_tree(
                wt, ctx.topic, u.unit_id, str(task.get("id") or ""))
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（无法建隔离树时退回共享路径，但必须留痕）
            ctx.store.append_event(u.unit_id, {
                "event": "unit.task.isolation_fallback_shared",
                "task_id": task.get("id"),
                "why": f"{type(exc).__name__}: {exc}"[:200]})
            task_wt, branch = wt, ""
        if branch:
            head = GITCMD.run(["rev-parse", "HEAD"], cwd=str(wt),
                             capture_output=True, text=True)
            if head.returncode != 0:
                WS.remove_isolated_tree(wt, task_wt, branch)
                raise QuadInfra(f"{task['id']}: 无法读取项目工作区 HEAD")
            base_ref = (head.stdout or "").strip()
            try:
                with CAP.priority_scope(CAP.PRIORITY_TASK):
                    return _run_shared_task(
                        ctx, u, role, task, base_ref, feedback_root,
                        task_wt, verify_timeout_s=verify_timeout_s,
                        isolated=True, branch=branch)
            except Exception as exc:
                _preserve_dead_attempt(
                    ctx, u, task, task_wt, isolated=True,
                    reason=f"{type(exc).__name__}: {exc}")
                WS.remove_isolated_tree(wt, task_wt, branch)
                raise
    # 锁覆盖读基线→会话→验收→提交；基线在锁内读，避免混入 base_ref..HEAD 之外提交。
    with WS.project_write_lock(wt, task.get("write_set") or []):
        head = GITCMD.run(["rev-parse", "HEAD"], cwd=str(wt),
                         capture_output=True, text=True)
        if head.returncode != 0:
            raise QuadInfra(f"{task['id']}: 无法读取项目工作区 HEAD")
        base_ref = (head.stdout or "").strip()
        try:
            with CAP.priority_scope(CAP.PRIORITY_TASK):
                return _run_shared_task(ctx, u, role, task, base_ref,
                                        feedback_root, wt,
                                        verify_timeout_s=verify_timeout_s)
        except Exception as exc:
            _preserve_dead_attempt(
                ctx, u, task, wt, isolated=False,
                reason=f"{type(exc).__name__}: {exc}")
            _discard_uncommitted(
                ctx, u, wt, base_ref, task.get("write_set") or [],
                str(task.get("id") or ""),
                f"{type(exc).__name__}: {exc}")
            raise



def _execute_task_wave(ctx: QuadContext, u: QuadUnit, wt: Path, role: str,
                       prepared: list, parallel_enabled: bool, runs: dict,
                       producer_models: list, completed: set, wave_epoch: int,
                       capacity_reason: str, verify_timeout_s: float,
                       feedback_root: Path, isolate_wave: bool):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    failures = {}
    pauses = []
    budget_error = None
    workers = len(prepared) if parallel_enabled else 1
    with ThreadPoolExecutor(max_workers=max(1, workers),
                            thread_name_prefix=f"quad-{role}") as pool:
        futures = {pool.submit(_run_phase_task, ctx, u, role, task, wt,
                               feedback_root, verify_timeout_s, isolate_wave):
                   task["id"] for task in prepared}
        for future in as_completed(futures):
            task_id = futures[future]
            try:
                result = future.result()
                if _attempt_fenced(ctx, u.unit_id, wave_epoch,
                                   f"task.{task_id}"):
                    failures[task_id] = (
                        f"attempt 已被 epoch fence：stale={wave_epoch}")
                    continue
                if result.get("isolated"):
                    result = _merge_isolated_result(ctx, u, wt, result)
            except QuadPauseRequested as exc:
                pauses.append(exc)
                continue
            except QuadBudgetExceeded as exc:
                budget_error = budget_error or exc
                continue
            except Exception as exc:
                failures[task_id] = f"{type(exc).__name__}: {exc}"
                continue
            _record_wave_task_result(ctx, u, wt, role, task_id, result, runs,
                                     producer_models, completed, wave_epoch,
                                     capacity_reason)
    return failures, pauses, budget_error




def _prepare_wave_tasks(wave: list, runs: dict, role: str, wt: Path,
                        completed: set) -> list:
    """把本波未完成 task 置 running 并落状态；已完成的补记 completed。"""
    prepared = []
    for task in wave:
        row = dict(runs.get(task["id"]) or {})
        if row.get("status") == "completed":
            completed.add(task["id"])
            continue
        row.update({"status": "running", "kind": role, "cwd": str(wt)})
        runs[task["id"]] = row
        prepared.append(task)
    return prepared


def _finish_stage_phase(ctx: QuadContext, u: QuadUnit, node: Path, wt: Path,
                        role: str, label: str, gate: str, tasks: list,
                        selected: list, runs: dict, producer_models):
    """阶段任务耗尽后的产物聚合、材料构建与 direct/verified 收尾分发。"""
    stage_rows = _stage_rows_for(selected, runs)
    u, material, check_evidence, tier, producer_models = _build_phase_material(
        ctx, u, node, wt, tasks, selected, stage_rows, runs, producer_models)
    if not selected:
        return _phase_no_tasks(ctx, u, label)
    direct = _direct_phase(u, role, tier)
    if direct:
        return _finish_direct_phase(
            ctx, u, node, role, stage_rows, runs, tasks)
    return _finish_verified_phase(
        ctx, u, node, role, label, gate, tasks, stage_rows, runs, tier,
        material, check_evidence, producer_models)


def _explore_or_execute(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    node = _node_dir(ctx, u.unit_id)
    plan = _read_json(node / "phase1_plan.json", {})
    tasks = _tasks(plan)
    role = "explorer" if u.phase == QuadPhase.EXPLORING.value else "executor"
    # C2 只判前期探索；执行阶段用独立的 E1，不再复用探索关。
    label = "C2" if role == "explorer" else "E1"
    gate = "discovery" if role == "explorer" else "execute"
    from agent_stack.flow.unit_tasks import ready_wave
    selected = [t for t in tasks if t["kind"] == role]
    # A2A 远端委派（开关默认关）：命中且收口时整段替代本地 task
    # 执行，但产物仍过既有 checker；失败降级本地时返回 None 继续。
    delegated = _maybe_a2a_delegate(ctx, u, role, label, gate, node)
    if delegated is not None:
        return delegated
    u = ctx.store.load(u.unit_id)
    wt = _ensure_worktree(ctx, u)
    u = ctx.store.load(u.unit_id)
    from agent_stack.flow.unit_tasks import plan_parallelism, plan_verify_timeout
    parallel_enabled, max_parallel = plan_parallelism(plan)
    verify_timeout_s = plan_verify_timeout(plan)
    runs, completed, producer_models = _load_phase_runs(ctx, u)
    stage_ids = {t["id"] for t in selected}
    while stage_ids - completed:
        task_capacity, capacity_reason, early_reason = _phase_task_capacity(
            parallel_enabled, max_parallel)
        if early_reason is not None:
            return FlowAction.STAY.value, early_reason
        wave = ready_wave(tasks, kind=role, completed=completed,
                          parallel_enabled=parallel_enabled,
                          max_parallel=min(max_parallel, task_capacity))
        wave = [t for t in wave if t["id"] in stage_ids]
        if not wave:
            blocked = sorted(stage_ids - completed)
            raise QuadInfra(f"C1 task DAG 无可运行节点（依赖尚未满足或跨阶段顺序非法）：{blocked[:6]}")
        prepared = _prepare_wave_tasks(wave, runs, role, wt, completed)
        _write_json(_task_state_path(ctx, u), {"tasks": runs})
        feedback_root = node / "task_feedback"
        isolate_wave = True
        wave_epoch = int(u.epoch)
        failures, pauses, budget_error = _execute_task_wave(
            ctx, u, wt, role, prepared, parallel_enabled, runs,
            producer_models, completed, wave_epoch, capacity_reason,
            verify_timeout_s, feedback_root, isolate_wave)
        _record_wave_failures(ctx, u, runs, failures)
        if budget_error is not None:
            raise budget_error
        _resolve_wave_errors(pauses, failures)
        if any(runs.get(t["id"], {}).get("status") != "completed" for t in prepared):
            break
    delegated = _maybe_dynamic_delegation(
        ctx, ctx.store.load(u.unit_id), role, tasks, runs)
    if delegated is not None:
        return delegated
    from agent_stack.flow import partial_delivery as PD
    PD.apply_from_outputs_safe(ctx.store, ctx.topic, u.unit_id, role, tasks, runs)
    return _finish_stage_phase(
        ctx, u, node, wt, role, label, gate, tasks, selected, runs,
        producer_models)




def _macro_contract_reject(ctx: QuadContext, u: QuadUnit, feedback: Path,
                           problem: str) -> tuple[str, str]:
    """C4 拆分确定性契约未过：写反馈、记强制拒绝、按轮次退回或失败。"""
    verdict = {"verdict": "reject", "reasons": [problem]}
    _write_text(feedback, problem)
    _record_forced_reject(ctx, u, "C4", verdict)
    fresh = ctx.store.load(u.unit_id)
    rounds = int((fresh.rounds or {}).get("C4") or 0)
    if rounds >= ctx.max_check_rounds:
        failed, _ = QE.fail(ctx, fresh, cause="subdivision_rejected",
                            label="C4", reason=problem, verdict=verdict)
        return FlowAction.ABORT.value, failed.failure_reason
    ctx.store.append_event(u.unit_id, {
        "event": "unit.subdivision.rejected", "why": problem[:300]})
    return FlowAction.STAY.value, f"C4 拆分契约未过，已退回重规划：{problem[:160]}"




def _macro_spawn_children(ctx: QuadContext, u: QuadUnit,
                          decision: dict) -> tuple[str, str]:
    """C4 通过后创建子 Unit、写兄弟契约与索引，并进入等待。"""
    children = decision.get("children") or []
    # 父 Unit 的探索材料/可能性要传给子 Unit：子 Unit 在自己的 C1/C2
    # 里可以基于它继续细化，无需从零猜。只给有界摘要 + 文件指针。
    # child_contract 把子单元在父树中的职责（kind/deliverable/acceptance）
    # 带进子 Unit 的 inherit_context，C1 必须围绕它规划。
    brief = _parent_brief(ctx, u)
    for child in children:
        constraints = _sanitize_child_constraints(
            child.get("constraints"), ctx=ctx, parent_id=u.unit_id)
        constraints["parent_brief"] = brief
        constraints["child_contract"] = {
            "kind": str(child.get("kind") or "").strip(),
            "deliverable": str(child.get("deliverable") or "").strip(),
            "acceptance": str(child.get("acceptance") or "").strip(),
            "interface": str(child.get("interface") or "").strip(),
            "independence": str(child.get("independence") or "").strip(),
        }
        child["constraints"] = constraints
    with ctx.store.intervention_control_locked():
        fresh = _ensure_running(ctx, u)
        try:
            made = ctx.store.create_children(fresh.unit_id, children,
                                             max_units=_unit_total_budget(ctx))
        except Exception as exc:
            u, _ = QE.fail(ctx, fresh, cause="child_creation_failed", label="C4",
                           reason=f"创建子 Unit 失败：{exc}")
            return FlowAction.ABORT.value, u.failure_reason
        # 父级托管 contracts/：写兄弟接口契约 v1 并挂到子 Unit inherit_context。
        try:
            from agent_stack.flow import quad_contracts as QC
            QC.finalize_contracts(ctx.store, fresh.unit_id, decision,
                                  children, made)
            from agent_stack.flow import quad_artifacts as QA
            QA.index_unit_tree(ctx.topics.dir(ctx.topic), fresh.unit_id)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（契约区失败留痕，不阻断子树推进）
            ctx.store.append_event(fresh.unit_id, {
                "event": "unit.contracts.error",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        u = ctx.store.load(fresh.unit_id)
        u = _ensure_running(ctx, u)
        u = ctx.store.wait_for_children(u.unit_id, expected_rev=u.rev)
    ctx.store.append_event(u.unit_id, {"event": "unit.children",
                                       "children": [x.unit_id for x in made]})
    _settle_human(ctx, _human_scopes_for_surface("plan"))
    return FlowAction.ADVANCE.value, f"C4 通过，等待 {len(made)} 个子 Unit"




def _waiting_children(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    all_children = [ctx.store.load(x) for x in u.children_ids]
    children = [x for x in all_children
                if x.control_state != "retired" and not x.superseded_by]
    failed = [x for x in children if x.phase == QuadPhase.FAILED.value]
    if any(not x.terminal for x in children):
        _maybe_auto_rebalance(ctx, u, children)
        # 失败局部化：一个子分支失败不立刻判整棵树死刑。健康兄弟继续，
        # 全部终态后父级拿到部分交付+缺口清单，再决定重试/换策略/降级。
        return FlowAction.STAY.value, (
            "等待子 Unit 完成" + (f"（{len(failed)} 个已失败，隔离中）" if failed else ""))
    # ADaPT 提升（默认开、有界）：修复耗尽的失败叶子先提升为新子 Unit
    # 再拆（每父级终身 ≤2 次），在此之前不判父级部分交付；超限/关闭时
    # 回到下面的部分交付决策。提升后新子非终态，父级继续等待。
    promoted = _promote_failed_children(ctx, u, failed)
    if promoted is not None:
        return promoted
    # 用最新一版（干预可能改了 rev）；丢掉返回值会让下面的 CAS 必然冲突。
    u = _ensure_running(ctx, u)
    child_results = _collect_child_results(ctx, u, children)
    context = dict(u.inherit_context or {})
    if not failed and context.get("partial_delivery"):
        context["partial_delivery_resolved"] = context.pop("partial_delivery")
    bounded = _attach_child_deliverables(
        ctx, u, children, child_results, context)
    if failed:
        _record_partial_delivery(ctx, u, children, failed, context)
    _integrate_child_results(
        ctx, u, children, child_results, context, bounded, failed)
    return FlowAction.ADVANCE.value, (
        "子 Unit 部分失败，缺口已隔离并传给父级决策，进入执行整合"
        if failed else "子报告与证据已传给父级，进入执行整合")




def _step_unit(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    if u.control_state in {"requested", "pausing", "paused", "retired"}:
        raise QuadPauseRequested(f"Unit 被干预封锁：{u.unit_id}")
    from_phase = u.phase
    attempt_id = uuid.uuid4().hex
    fields = {"schedule_state": ScheduleState.RUNNING.value,
              "active_attempt_id": attempt_id}
    if u.control_state == "replanning":
        fields["control_state"] = "running"
    u = ctx.store.update(u.unit_id, expected_rev=u.rev, **fields)
    try:
        if u.phase == QuadPhase.INIT.value:
            _ensure_running(ctx, u)
            u = ctx.store.transition(u.unit_id, QuadPhase.MICRO_PLANNING.value,
                                     phase_mode="FORWARD")
            ctx.store.append_event(u.unit_id, {"event": "unit.phase", "to": u.phase})
            action, why = FlowAction.ADVANCE.value, "Unit 受理，进入微观规划"
        else:
            handlers = {
                QuadPhase.MICRO_PLANNING.value: _micro_planning,
                QuadPhase.EXPLORING.value: _explore_or_execute,
                QuadPhase.EXECUTING.value: _explore_or_execute,
                QuadPhase.AGGREGATING.value: _aggregating,
                QuadPhase.MACRO_PLANNING.value: _macro_planning,
                QuadPhase.WAITING_CHILDREN.value: _waiting_children,
            }
            if u.phase not in handlers:
                return FlowAction.DONE.value, f"Unit 已终态：{u.phase}"
            action, why = handlers[u.phase](ctx, u)
        fresh = ctx.store.load(u.unit_id)
        if not fresh.terminal:
            infra_stay = "infra" in why.lower()
            extra = {}
            if (fresh.rounds or {}).get("step_error"):
                rounds = dict(fresh.rounds or {})
                rounds["step_error"] = 0
                extra["rounds"] = rounds
            ctx.store.update(u.unit_id, expected_rev=fresh.rev,
                             schedule_state=ScheduleState.READY.value,
                             infra_streak=fresh.infra_streak if infra_stay else 0,
                             last_infra_at=fresh.last_infra_at if infra_stay else "",
                             **extra)
        ctx.store.append_event(u.unit_id, {"event": "unit.step", "phase": fresh.phase,
                                           "action": action, "why": why[:200]})
        # 结构化阶段转移事件（obslog）：与 unit.step 账本事件同事实、
        # 不同受众——账本给复盘，日志/计数给聚合告警。why 原文不进日志。
        OBS.log_event(OBS.get_logger(__name__), "quad.unit.step",
                      topic=ctx.topic, unit_id=u.unit_id,
                      from_phase=from_phase, to_phase=fresh.phase,
                      action=action)
        OBS.counter("quad_unit_steps",
                    {"from_phase": from_phase, "to_phase": fresh.phase,
                     "action": action})
        return action, why
    finally:
        fresh = ctx.store.load(u.unit_id)
        if fresh.active_attempt_id == attempt_id:
            ctx.store.update(u.unit_id, expected_rev=fresh.rev, active_attempt_id="")




def _pause_for_error(ctx: QuadContext, unit_id: str, why: str) -> str:
    """连续通用步骤异常 → 原生暂停（discard=False），人工 quad_resume 后再试。"""
    rid = f"err-{unit_id}-{uuid.uuid4().hex[:8]}"
    try:
        QI.request_pause(ctx.topics, ctx.topic, ctx.root_id,
                         request_id=rid, who="runner")
    except Exception as exc:  # noqa: BLE001（原生暂停失败：退回带冷却的暂停留痕，至少不空转）
        ctx.store.append_event(ctx.root_id, {
            "event": "unit.error.suspend_failed", "unit_id": unit_id,
            "why": f"{type(exc).__name__}: {exc}"[:240]})
        t = ctx.topics.load(ctx.topic)
        if t.phase != TopicPhase.PAUSED.value:
            ctx.topics.set_phase(
                ctx.topic, TopicPhase.PAUSED.value,
                paused_by=PausedBy.INFRA.value, paused_at_phase=t.phase,
                control_state="suspended")
            INTAKE.note_pause_cycle(ctx.topics, ctx.topic)
        rid = ""
    root = ctx.store.load(ctx.root_id)
    ctx.store.append_event(ctx.root_id, {
        "event": "unit.error.suspended", "unit_id": unit_id,
        "streak": int((root.rounds or {}).get("step_error") or 0),
        "request_id": rid, "why": why[:200]})
    return rid




#: 波内会触发根级暂停/中止的 kind，按此顺序裁决（确定性，不随完成先后漂移）。
_WAVE_FATAL_KINDS = ("pause", "budget", "infra_pause", "error_pause")



_UNIT_FP_KEYS = ("unit_id", "phase", "schedule_state", "control_state",
                 "blocked_by", "children_ids", "depends_on", "rounds",
                 "infra_streak", "replan_pending", "superseded_by",
                 "failure_reason", "macro_subdivision_used", "epoch",
                 # checks/spec 也可能在相位未变时被检查/人工修订改写；漏掉
                 # 会让 run_once 把“刚落了一次检查/改了一次规格”误判为空转。
                 "checks", "spec")




def _wave_lead(outcomes: list) -> tuple:
    """波内代表性结果：确定性选取（以前取 as_completed 第一个，随机）。"""
    return sorted(outcomes, key=lambda row: (
        row[1][0] == FlowAction.STAY.value, bool(row[2]), str(row[0])))




def _wave_fatal(outcomes: list) -> tuple[str, str]:
    """波内致命 kind 的确定性裁决：先按 _WAVE_FATAL_KINDS 优先级，再按 unit_id。"""
    rows = [(str(uid), kind) for uid, _, kind in outcomes
            if kind in _WAVE_FATAL_KINDS]
    if not rows:
        return "", ""
    rows.sort(key=lambda row: (_WAVE_FATAL_KINDS.index(row[1]), row[0]))
    return rows[0]




def _tree_fingerprint(ctx: QuadContext) -> tuple:
    """树 + 投影 + 预算用量的语义指纹：STAY 且指纹不变 = 这拍没有任何进展。

    不含 rev/active_attempt_id：`_step_unit` 每次进出都会改这两个（RUNNING→
    READY 的租约戳），拿它当指纹等于指纹永远在变。用量进指纹是为了让"这拍
    起了会话/调了模型但相位没动"仍算进展（run_once 接着走）。
    """
    topic = ctx.topics.load(ctx.topic)
    usage = ctx.store.load(ctx.root_id).usage or {}
    units = []
    for u in ctx.store.list():
        d = u.to_dict()
        units.append(tuple(
            json.dumps(d.get(k), sort_keys=True, default=str)
            if isinstance(d.get(k), (dict, list)) else d.get(k)
            for k in _UNIT_FP_KEYS))
    return (
        topic.phase, topic.paused_by, topic.control_state,
        int((topic.rounds or {}).get(INTAKE.PAUSE_CYCLES, 0) or 0),
        tuple(sorted(str(k) for k in (topic.human_feedback or {}))),
        usage.get("calls", 0), usage.get("tokens_in", 0),
        usage.get("tokens_out", 0),
        round(float(usage.get("active_s", 0.0) or 0.0), 6),
        tuple(sorted(units)),
    )




def _inject_decision_answers(ctx: QuadContext, u: QuadUnit) -> None:
    """裁决答案回注：resolved gate 的 question/option/note 进上下文。

    按 gate_id 去重，只在有新答案时写 unit（CAS 冲突静默跳过，
    下一拍再注入）；prompt_pack 优先级表含 decision_answers，
    派发 prompt 真正带上人的裁决，把裁决内容传达到位。
    """
    from agent_stack.flow import decision_gate as DG
    try:
        answers = DG.resolved_answers(topic=ctx.topic, unit_id=u.unit_id)
    except Exception:  # noqa: swallow（答案读不到不阻断派发，阻塞判定已 fail-closed）
        return
    if not answers:
        return
    fresh = ctx.store.load(u.unit_id)
    merged = dict(fresh.inherit_context or {})
    existing = [a for a in (merged.get("decision_answers") or [])
                if isinstance(a, dict)]
    known = {str(a.get("gate_id") or "") for a in existing}
    new = [a for a in answers if a["gate_id"] not in known]
    if not new:
        return
    merged["decision_answers"] = (existing + new)[-12:]
    try:
        ctx.store.update(u.unit_id, expected_rev=fresh.rev,
                         inherit_context=merged)
    except RuntimeError:  # noqa: swallow（CAS 冲突下一拍再注入）
        return
    ctx.store.append_event(u.unit_id, {
        "event": "unit.decision_gate.answers_injected",
        "gate_ids": [a["gate_id"] for a in new]})


def _filter_decision_gated(ctx: QuadContext,
                           ready: list[QuadUnit]) -> tuple[list, list]:
    """推进安全点咨询 decision gate（默认开，显式 off 才关）。

    pending gate 挡对应 unit 派发：不判失败、不起会话不烧预算，
    只留痕事件（同组 gate 重复咨询不重复写事件防刷账）；裁决后
    谓词自动放行且裁决答案回注 inherit_context.decision_answers，
    下一拍 prompt 带上。gate 账本读失败时 fail-closed 挡全部
    ready 并留痕——裁决面坏了不能假装没人挡。
    返回 (可派发, [(unit, gates), ...])。
    """
    from agent_stack.agents import tool_approval as TA
    from agent_stack.flow import decision_gate as DG
    if TA.enabled():
        # 工具审批 sink 与 decision gate 推进开关独立：派发前装好，
        # 会话内 api_agent 工具执行点才有裁决面（未装 fail-closed）。
        DG.install_tool_approval_sink()
    if not DG.wiring_enabled():
        return ready, []
    DG.install_orca_gate_sink()
    try:
        DG.sweep_timeouts()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（超时清扫失败留痕，阻塞判定仍以 pending 为准）
        ctx.store.append_event(ctx.root_id, {
            "event": "unit.decision_gate.sweep_error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    allowed, blocked = [], []
    for u in ready:
        try:
            ok, gates = DG.can_advance(topic=ctx.topic, unit_id=u.unit_id)
        except Exception as exc:  # noqa: BLE001（账本读失败 fail-closed，不放行）
            ok, gates = False, [{"gate_id": "", "question":
                                 f"gate 账本读取失败：{exc}"}]
        if ok:
            _inject_decision_answers(ctx, u)
            allowed.append(u)
            continue
        blocked.append((u, gates))
        gate_ids = sorted(str(g.get("gate_id") or "") for g in gates)
        # 事件去重：上一条 blocked 事件 gate 集合相同就不重复写。
        last_ids = None
        try:
            events_path = ctx.store.root / u.unit_id / "events.jsonl"
            for line in reversed(
                    events_path.read_text(encoding="utf-8").splitlines()):
                row = json.loads(line)
                if row.get("event") == "unit.decision_gate.blocked":
                    last_ids = sorted(row.get("gate_ids") or [])
                    break
        except Exception:  # noqa: BLE001  # noqa: swallow（事件读不到就照常留痕，去重是优化不是正确性）
            last_ids = None
        if last_ids != gate_ids:
            ctx.store.append_event(u.unit_id, {
                "event": "unit.decision_gate.blocked",
                "gate_ids": gate_ids,
                "questions": [str(g.get("question") or "")[:160]
                              for g in gates]})
        OBS.counter("quad_decision_gate_blocked", {"topic": ctx.topic})
    return allowed, blocked




def step(topic: str, *, topics: TopicStore | None = None,
         ctx: QuadContext | None = None) -> tuple[str, str]:
    ctx = ctx or default_context(topic, topics=topics)
    fresh = ctx.topics.load(ctx.topic)
    terminal = _step_terminal_check(ctx, fresh)
    if terminal is not None:
        return terminal
    pending = _step_apply_pending(ctx)
    if pending is not None:
        return pending
    recovered = _step_recover_pending(ctx)
    if recovered is not None:
        return recovered
    early, ready = _step_select_ready(ctx)
    if early is not None:
        return early
    if ready:
        early, wave, why_capacity, ready = _step_prepare_wave(ctx, ready)
        if early is not None:
            return early
        outcomes = _execute_ready_wave(ctx, ready, wave)
        if any(row[1][0] == FlowAction.ADVANCE.value for row in outcomes):
            # 有 Unit 真正 advance（含 INIT→MICRO_PLANNING）→ 连续暂停周期清零。
            INTAKE.clear_pause_cycles(ctx.topics, ctx.topic)
        fatal = _handle_fatal_outcome(ctx, outcomes, ready)
        if fatal is not None:
            return fatal
        ok, why = _safe_refresh(ctx)
        if not ok:
            return FlowAction.ABORT.value, why
        _project_topic(ctx)
        lead = _wave_lead(outcomes)[0]
        return lead[1][0], (f"并行波 {len(outcomes)}/{len(ready)} ({why_capacity})；"
                            f"{lead[0]}: {lead[1][1]}")
    _project_topic(ctx)
    return FlowAction.STAY.value, "没有可推进的 Unit（等待依赖或子 Unit）"




def run_once(topic: str, *, max_steps: int = 80,
             topics: TopicStore | None = None,
             ctx: QuadContext | None = None) -> dict:
    ctx = ctx or default_context(topic, topics=topics)
    phases: list[str] = []
    steps = 0
    outcome = ""
    while steps < max(0, int(max_steps)):
        if ctx.topics.load(ctx.topic).phase in TERMINAL_PHASES:
            break
        root = ctx.store.load(ctx.root_id)
        if not phases or phases[-1] != root.phase:
            phases.append(root.phase)
        if root.terminal:
            outcome = root.phase
            break
        before = _tree_fingerprint(ctx)
        action, _why = step(topic, topics=topics, ctx=ctx)
        steps += 1
        if action == FlowAction.STAY.value and _tree_fingerprint(ctx) == before:
            # 这拍 STAY 且树/投影/用量都没动（暂停中、等子 Unit、容量闸暂缓、
            # 恢复未完成…）：再转一圈只会原样空转 max_steps 次并反复写投影。
            break
    root = ctx.store.load(ctx.root_id)
    if root.terminal:
        outcome = root.phase
    return {"steps": steps, "phases": phases, "outcome": outcome,
            "tree": ctx.store.tree_view(ctx.root_id)}




def tree_view(topic: str, *, topics: TopicStore | None = None,
              ctx: QuadContext | None = None) -> dict:
    if ctx is not None:
        return ctx.store.tree_view(ctx.root_id)
    topics = topics or TopicStore()
    t = topics.load(topic)
    return QuadStore(topics, topic).tree_view(str(t.unit_id))




__all__ = ["QuadContext", "QuadHooks", "QuadInfra", "apply_pending_human", "default_context",
           "step", "run_once", "tree_view"]
