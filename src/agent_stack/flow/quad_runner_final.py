"""Quad runner F1 终审与面板辅助（从 quad_runner.py 拆出）。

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


# ── F1 双裁判 panel 按需接线 ─────────────────────────────────────
# 阈值写死标注（未校准）：大树或降级交付才付双裁判成本，
# 小任务单裁判；panel 第二裁判缺失不降级放行（final_review 语义）。
_PANEL_MIN_UNITS = 12


_PANEL_MIN_CHANGED_FILES = 20




def _panel_needed(*, unit_count: int, changed_files: int,
                  scorecard: dict, final_verify: dict) -> tuple[bool, str]:
    """panel 触发判定：确定性闸全绿后，大规模或 degraded 才双裁判。"""
    if scorecard.get("failures"):
        return False, "scorecard_failures"
    if not final_verify.get("ok"):
        return False, "final_verify_not_green"
    if scorecard.get("degraded") or scorecard.get("status") == "degraded":
        return True, "degraded_delivery"
    if unit_count >= _QR._PANEL_MIN_UNITS:
        return True, f"units>={_QR._PANEL_MIN_UNITS}"
    if changed_files >= _QR._PANEL_MIN_CHANGED_FILES:
        return True, f"changed_files>={_QR._PANEL_MIN_CHANGED_FILES}"
    return False, "small_delivery"




def _panel_run(ctx: QuadContext, u: QuadUnit, producer_models: list[str],
               report: str, merged: list[str], human: str):
    """调用双裁判终审；infra 异常转 crash 文本，控制信号原样上抛。"""
    from agent_stack.flow import final_review as FR
    from agent_stack.flow import workspace as WS
    try:
        result = FR.run(
            topic=ctx.topic, goal=str(u.goal or ""),
            workspace=WS.topic_workspace(ctx.topic), report=report,
            merged=merged, store=ctx.topics,
            producer_model=_QR._primary_producer(producer_models),
            producer_models=producer_models, human_note=human,
            panel=True)
    except (QuadPauseRequested, QuadBudgetExceeded):
        raise
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（panel 崩=infra 不冒充产物失败）
        return None, f"{type(exc).__name__}: {exc}"
    return result, ""




def _normalize_panel_issues(v) -> list:
    """把 panel issues 归一化为 dict 列表；非 dict 项抽取 where/what/fix。"""
    issues = []
    for d in (getattr(v, "issues", None) or [])[:12]:
        if isinstance(d, dict):
            issues.append(d)
        else:
            issues.append({
                "where": str(getattr(d, "where", "") or ""),
                "what": str(getattr(d, "what", "") or ""),
                "fix": str(getattr(d, "fix", "") or ""),
                "severity": str(getattr(d, "severity", "") or "blocker"),
                "category": str(getattr(d, "category", "") or ""),
                "repro": dict(getattr(d, "repro", None) or {}),
                "target_task": str(getattr(d, "target_task", "") or "")})
    return issues


def _panel_status(passed: bool, infra: bool, v) -> str:
    if passed:
        return "pass"
    if infra:
        return "error"
    return str(getattr(v, "verdict", "") or "reject")


def _panel_reasons(v, result) -> list:
    return (list(getattr(v, "reasons", None) or [])[:6]
            or ([result.note] if result.note else []))


def _panel_verdict(result, reason: str, crash: str) -> tuple[dict, bool, bool]:
    if result is None:
        verdict = {"verdict": "error", "infra": True,
                   "reasons": [f"终审 panel 未跑成：{crash}"[:240]],
                   "panel": True, "panel_reason": reason}
        return verdict, False, True
    v = result.verdict
    infra = bool(getattr(v, "infra", False) or result.stopped
                 or result.shallow or result.unparseable)
    passed = bool(result.passed) and not infra
    verdict = {
        "verdict": _panel_status(passed, infra, v),
        "infra": infra,
        "reasons": _panel_reasons(v, result),
        "issues": _normalize_panel_issues(v),
        "suggestions": list(getattr(v, "suggestions", None) or []),
        "uncertainties": list(getattr(v, "uncertainties", None) or []),
        "route_to": str(getattr(v, "route_to", "") or ""),
        "evidence_coverage": getattr(v, "evidence_coverage", None),
        "confidence": getattr(v, "confidence", None),
        "auditor_model": str(getattr(v, "auditor_model", "") or ""),
        "cross_family": bool(getattr(v, "cross_family", False)),
        "effort": dict(getattr(v, "effort", None) or {}),
        "panel": True, "panel_reason": reason,
        "panel_note": result.note,
    }
    return verdict, passed, infra




def _panel_store_verdict(ctx: QuadContext, uid: str, verdict: dict,
                         infra: bool) -> int:
    """CAS 落盘 checks/F1.json 并写 F1.json 文件；返回 infra 连续失败数。"""
    # 与 _check 同口径落盘：checks 合并进最新 rev，轮次不在此记
    # （F1 轮次由消费判定处记，infra 不烧轮次）。
    streak = 0
    for attempt in range(4):
        fresh = ctx.store.load(uid)
        _ensure_running(ctx, fresh)
        rec = dict(fresh.checks)
        rec["F1"] = verdict
        fields = {"checks": rec}
        if infra:
            streak = int(fresh.infra_streak or 0) + 1
            fields.update(infra_streak=streak, last_infra_at=now())
        try:
            ctx.store.update(uid, expected_rev=fresh.rev, **fields)
            break
        except RuntimeError as exc:
            if "CAS" not in str(exc) or attempt == 3:
                raise
    _write_json(_node_dir(ctx, uid) / "checks" / "F1.json", verdict)
    return streak




def _panel_ledger(ctx: QuadContext, u: QuadUnit, verdict: dict, passed: bool,
                  infra: bool, meter: dict, started: float) -> None:
    try:
        from agent_stack.flow.attempt_ledger import append_attempt
        append_attempt(ctx.topics.dir(ctx.topic), {
            "arm": "quad_adaptive", "unit_id": u.unit_id, "gate": "F1",
            "kind": "checker", "model": verdict.get("auditor_model") or "",
            "verdict": verdict.get("verdict") or "",
            "shape": str((u.spec or {}).get("shape") or ""),
            "calls": int(meter.get("model_calls") or 0),
            "tokens_in": int(meter.get("tokens_in") or 0),
            "tokens_out": int(meter.get("tokens_out") or 0),
            "wall_s": round(time.monotonic() - started, 3),
            "verify_ok": passed, "rework": not passed and not infra,
            "spec": u.spec or {}})
    except Exception:  # noqa: swallow（attempt 账本失败不阻断判定落盘）
        pass




def _panel_final_check(ctx: QuadContext, u: QuadUnit, *,
                       producer_models: list[str], report: str,
                       merged: list[str], human: str,
                       reason: str) -> tuple[dict, bool, bool]:
    """双裁判终审（final_review.run panel=True）适配 F1 判定口径。

    成本走同一预留/计量缝（双会话估算）；infra/shallow/stopped
    一律 infra 返回，调用方 STAY 不烧 F1 轮次；判定落 checks/F1.json
    与 attempt 账本，与单裁判同账。预算/暂停控制信号原样上抛。
    """
    _ensure_running(ctx, u)
    reservation = _reserve_call(
        ctx, u, "final_panel", est_tokens=2 * _EST_SESSION_TOKENS,
        est_wall_s=2 * _EST_SESSION_WALL_S)
    started = time.monotonic()
    meter: dict = {}
    result = None
    crash = ""
    try:
        with _metered() as meter:
            result, crash = _QR._panel_run(ctx, u, producer_models, report,
                                       merged, human)
    finally:
        _settle_reservation(ctx, u, reservation,
                            active_s=time.monotonic() - started,
                            meter=meter, result=result)
    verdict, passed, infra = _QR._panel_verdict(result, reason, crash)
    uid = u.unit_id
    streak = _QR._panel_store_verdict(ctx, uid, verdict, infra)
    _QR._panel_ledger(ctx, u, verdict, passed, infra, meter, started)
    ctx.store.append_event(uid, {
        "event": "check.F1.panel", "passed": passed, "infra": infra,
        "reason": reason,
        "reasons": list(verdict.get("reasons") or [])[:6]})
    if infra and streak >= ctx.infra_pause_streak:
        raise QuadInfra(f"F1 panel 连续基础设施失败 {streak} 次")
    return verdict, passed, infra




def _is_retired_unit(row) -> bool:
    """退役/被替代单元不进入最终交付树（其报告不应触发终审缺陷）。"""
    return (row.control_state == "retired"
            or bool(str(row.superseded_by or "")))


def _unit_manifest_files(ctx, row) -> list:
    man = _node_dir(ctx, row.unit_id) / "phase3_aggregated" / "manifest.json"
    if not man.is_file():
        return []
    files = _read_json(man, {}).get("files", [])
    return files if isinstance(files, list) else []


def _changed_paths_from_files(files: list) -> list[str]:
    paths = []
    for x in files:
        if isinstance(x, dict) and x.get("path"):
            paths.append(str(x["path"]))
    return paths


def _unit_summary(row, files: list) -> dict:
    return {
        "unit_id": row.unit_id,
        "parent_id": row.parent_id,
        "goal": str(row.goal or "")[:160],
        "phase": row.phase,
        "children_ids": list(row.children_ids or []),
        "depends_on": list(row.depends_on or []),
        "producer_models": list(row.producer_models or [])[:4],
        "files": [{"path": x.get("path"), "sha256": x.get("sha256")}
                  for x in files[:12] if isinstance(x, dict)],
        "checks": {k: (v.get("verdict") if isinstance(v, dict) else v)
                   for k, v in (row.checks or {}).items()},
    }


def _read_optional_text(path: Path) -> str:
    return (path.read_text(encoding="utf-8", errors="replace")
            if path.is_file() else "")


def _final_collect(ctx: QuadContext, u: QuadUnit):
    """收集 F1 终审材料：存活 Unit 摘要、变更文件、根报告与证据文本。"""
    node = _node_dir(ctx, u.unit_id)
    agg = node / "phase3_aggregated"
    units = []
    changed_files: list[str] = []
    for row in ctx.store.list():
        if _is_retired_unit(row):
            continue
        files = _unit_manifest_files(ctx, row)
        changed_files.extend(_changed_paths_from_files(files))
        units.append(_unit_summary(row, files))
    report_text = _read_optional_text(agg / "report.md")
    evidence_text = _read_optional_text(agg / "evidence.json")
    return node, units, changed_files, report_text, evidence_text




def _final_snapshot(ctx: QuadContext, u: QuadUnit, FV) -> tuple[dict, str]:
    """干净快照复验：最终形态整体重跑全树 verify + holdout。"""
    try:
        final_verify = FV.run_final_verify(ctx.topics, ctx.topic,
                                           root_id=u.unit_id)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（复验本身崩=环境问题，记 infra 不冒充产物失败）
        # 同时覆盖落盘 final_verify.json：否则评分卡/RESULT/manifest 会
        # 继续沿用上一次成功/失败的旧复验记录，与本轮 infra 结论矛盾。
        final_verify = FV.record_env_failure(
            ctx.topics, ctx.topic, root_id=u.unit_id,
            detail=f"复验执行异常：{type(exc).__name__}: {exc}"[:200])
    ctx.store.append_event(u.unit_id, {
        "event": "unit.delivery.final_verify",
        "ok": bool(final_verify.get("ok")),
        "evaluated": bool(final_verify.get("evaluated")),
        "commands": len(final_verify.get("commands") or []),
        "holdout_count": int(final_verify.get("holdout_count") or 0),
        "holdout_sha256": str(final_verify.get("holdout_sha256") or ""),
        "env_failure": bool(final_verify.get("env_failure")),
        "censored": bool(final_verify.get("censored")),
        "degraded": bool(final_verify.get("degraded"))})
    return final_verify, FV.prompt_text(final_verify)




def _final_scorecard(ctx: QuadContext, u: QuadUnit, DS) -> tuple[dict, str]:
    """确定性的交付标准评分卡：评估、落盘、记事件，返回供提示词使用的文本。"""
    scorecard = DS.evaluate(ctx.topics, ctx.topic, unit_id=u.unit_id)
    try:
        DS.save_scorecard(ctx.topics, ctx.topic, scorecard)
    except OSError as exc:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.delivery.scorecard_error",
            "why": f"{type(exc).__name__}: {exc}"[:200]})
    ctx.store.append_event(u.unit_id, {
        "event": "unit.delivery.scorecard",
        "status": scorecard.get("status"), "score": scorecard.get("score"),
        "failures": list(scorecard.get("failures") or [])[:6]})
    return scorecard, DS.scorecard_prompt_text(scorecard)




def _final_material(u: QuadUnit, *, human: str, brief_block: str,
                    scorecard_text: str, final_verify_text: str,
                    report_text: str, evidence_text: str,
                    units: list[dict], PP) -> tuple[str, str]:
    """把 F1 材料压进 gate_prompt 的 12K 截断线；完整值在节点文件与 evidence= 节。"""
    material = (
        "# Final Delivery Review\n\n## Root Goal\n" + _cap(str(u.goal or ""), 600)
        + "\n\n## Human Directives\n" + (_cap(human, 1000) or "(none)")
        + "\n\n## 任务书（用户目标的可验收合同；逐条核对交付物与验收标准）\n"
        + (brief_block or "(none)")
        + "\n\n## 交付标准评分卡（控制面确定性检查）\n" + scorecard_text
        + "\n\n## 干净快照复验（控制面重跑判据）\n" + final_verify_text
        + "\n\n## 终审判据补充：必须逐条核对任务书的交付物与质量 rubric；"
          "任一必需交付物无证据、rubric 未达标、或评分卡有必需项未过，"
          "一律 reject（存疑不放行）。"
        + "\n\n## Root Report\n" + _cap(report_text, 2600)
        + "\n\n## Root Evidence\n"
        + PP.compact_evidence_text(evidence_text, limit=3000, phase2_limit=800,
                                   task_verify_limit=300, task_output_limit=300)
        + "\n\n## Unit Tree\n" + PP.compact_tree_text(units, limit=1500)
        + "\n"
    )
    # 任务书/评分卡/复验已在 material 合同节，evidence= 只给更大的 Root
    # Evidence 视图；人工指令（assembly/final 面）仍随证据带上，供终审复核。
    final_evidence = ("## Root Evidence\n"
                      + PP.compact_evidence_text(evidence_text, limit=5000,
                                                 phase2_limit=1200)
                      + "\n\n## Human Directives\n"
                      + (_cap(human, 1500) or "(none)"))
    return material, final_evidence




def _final_verify_issues(u: QuadUnit, row: dict, final_verify: dict, FV,
                          tree_ids: set[str]) -> list[dict]:
    """把 final_verify 的失败行转成结构化缺陷；F1 一次只定向一个 Unit。"""
    # 复验失败逐条带归属喂定向返工；F1 一次只定向一个
    # target（首个非根失败 Unit），其余只写 where。
    # holdout 原文不进 issues，防判据经返工反馈泄漏。
    target_set = False
    issues: list[dict] = []
    fv_rows = FV.failures(final_verify) or [
        r for r in (final_verify.get("commands") or [])
        if isinstance(r, dict) and r.get("censored")]
    if not fv_rows:
        issues.append({
            "where": "final_verify",
            "what": row.get("detail") or "零判据/复验未过",
            "fix": "补齐可执行 verify_commands 或 holdout 判据后重跑终审",
        })
    for fr in fv_rows[:8]:
        unit_id = str(fr.get("unit") or "")
        issue = {
            "where": (f"final_verify.{unit_id or 'holdout'}"
                      f".{fr.get('task') or ''}"),
            "what": ("holdout 验收未通过（原文隔离）"
                     if fr.get("source") == "holdout"
                     else f"复验未过 rc={fr.get('rc')}："
                          f"{str(fr.get('command') or '')[:120]}"),
            "fix": "修复产物使该验收命令在干净快照下通过后重跑终审",
        }
        if (not target_set and unit_id and unit_id != u.unit_id
                and unit_id in tree_ids):
            issue["target_unit"] = unit_id
            target_set = True
        issues.append(issue)
    return issues


def _final_scorecard_issues(u: QuadUnit, scorecard: dict, failures: set[str],
                            final_verify: dict, FV, tree_ids: set[str]):
    """把评分卡失败项转成结构化缺陷；final_verify 按归属定向返工。"""
    reasons, issues = [], []
    for row in scorecard.get("checks") or []:
        if not isinstance(row, dict) or row.get("id") not in failures:
            continue
        reasons.append(f"{row.get('title')}：{row.get('detail')}")
        if row.get("id") == "final_verify":
            issues.extend(_final_verify_issues(u, row, final_verify, FV, tree_ids))
            continue
        issues.append({
            "where": f"delivery_scorecard.{row.get('id')}",
            "what": row.get("detail") or row.get("title"),
            "fix": "按任务书补齐该交付标准后重跑（见 BRIEF.md）",
        })
    return reasons, issues


def _final_run_check(ctx: QuadContext, u: QuadUnit, *, producer_models,
                     material: str, final_evidence: str, scorecard: dict,
                     units: list[dict], changed_files: list[str],
                     report_text: str, brief_block: str, scorecard_text: str,
                     final_verify_text: str, human: str, final_verify: dict):
    """执行 F1 模型检查：符合条件走 panel，否则单裁判。"""
    panel, panel_reason = _QR._panel_needed(
        unit_count=len(units), changed_files=len(set(changed_files)),
        scorecard=scorecard, final_verify=final_verify)
    verdict, passed, infra = None, False, False
    if panel:
        # 大树/degraded 交付：双独立家族裁判；panel 供给不可用
        # （infra）时回落单裁判独立终审并标注，不无限 STAY 挂死，
        # 也不降级放行——单裁判仍须独立家族且判定照常记账。
        verdict, passed, infra = _QR._panel_final_check(
            ctx, u, producer_models=producer_models,
            report=(report_text + "\n\n## 任务书\n" + (brief_block or "(none)")
                    + "\n\n## 交付标准评分卡\n" + scorecard_text
                    + "\n\n## 干净快照复验\n" + final_verify_text),
            merged=sorted(set(changed_files))[:40], human=human,
            reason=panel_reason)
        if infra:
            verdict, passed, infra = _QR._check(
                ctx, u, "F1", "final", material,
                _QR._primary_producer(producer_models),
                exclude_family_extra=_producer_families(producer_models),
                evidence=final_evidence, count_round=False,
                require_independent=True)
            if isinstance(verdict, dict):
                verdict = dict(verdict)
                verdict["panel_fallback"] = panel_reason
    else:
        verdict, passed, infra = _QR._check(
            ctx, u, "F1", "final", material,
            _QR._primary_producer(producer_models),
            exclude_family_extra=_producer_families(producer_models),
            evidence=final_evidence, count_round=False,
            require_independent=True)
    return verdict, passed, infra




def _apply_f1_targeted_rework(ctx: QuadContext, u: QuadUnit, verdict: dict,
                              target: str, f1_round: int) -> tuple[str, str]:
    """F1 定位到子 Unit 时严格逐层打回：处理触顶/作废/冲突/拒绝等终态。"""
    from agent_stack.flow import quad_rework as QR
    try:
        # F1 统一走 reject_child 严格逐层打回：只能打回直接子节点，深层目标
        # 逐层传导；同错误指纹/打回超次触发软着陆并升级 Topic Manager。
        by_id = {row.unit_id: row for row in ctx.store.list()}
        direct = QR._direct_child_on_path(by_id, u.unit_id, target)
        defects = list(verdict.get("issues") or [])[:12]
        reasons = [str(x) for x in (verdict.get("reasons") or [])[:6]]
        ticket = QR.make_reject_ticket(
            u.unit_id, direct, gate="F1", target_unit=target,
            defects=defects, failure_logs=reasons,
            unmet_goals=[f"{d.get('where', '')}: {d.get('what', '')}"
                         for d in defects if isinstance(d, dict)],
            reason="F1 终审定位到子 Unit，需要逐层修复",
            evidence=[f"nodes/{u.unit_id}/checks/F1.json"])
        applied = QR.reject_child(
            ctx.store, u.unit_id, direct, ticket, root_id=u.unit_id,
            acting_attempt=str(u.active_attempt_id or ""),
            acting_unit=u.unit_id,
            request_id=QR.request_id_for(u, target, f1_round),
            consumed_f1_round=f1_round)
        if applied.get("escalated"):
            _QR._bump_round(ctx, u.unit_id, "F1")
            return FlowAction.STAY.value, (
                "F1 打回触顶已软挂起并通知 Topic Manager："
                + str(applied.get("reason") or "")[:160])
        if applied.get("abandoned"):
            return FlowAction.STAY.value, (
                "定向返工计划因 CAS 变化作废，下一拍按最新状态重建："
                + str(applied.get("error") or "")[:160])
        if ctx.topics.load(ctx.topic).phase in (
                TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
            ctx.topics.set_phase(
                ctx.topic, TopicPhase.RUNNING.value, control_state="active",
                terminal_outcome="", failed_at_phase="", closed_reason="")
        return FlowAction.STAY.value, (
            f"F1 缺陷已逐层打回直接子 Unit {direct}（目标 {target}），等待重新执行")
    except QR.TargetedReworkConflict as exc:
        # 并发人工干预/另一轮推进：不能当产品缺陷烧 F1 轮次，下一拍重算。
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.target_conflict", "gate": "F1",
            "target_unit": target, "why": str(exc)[:300]})
        return FlowAction.STAY.value, f"定向返工 CAS 冲突，下一拍重试：{exc}"
    except QR.TargetedReworkError as exc:
        verdict = dict(verdict)
        verdict["targeted_rework_error"] = str(exc)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.target_rejected", "gate": "F1",
            "target_unit": target, "why": str(exc)[:300]})
        _QR._bump_round(ctx, u.unit_id, "F1")
        return _QR._reject(ctx, u, "F1", QuadPhase.MACRO_PLANNING.value, verdict)


def _final_apply_rework(ctx: QuadContext, u: QuadUnit, verdict: dict,
                        node: Path) -> tuple[str, str]:
    """F1 未通过后的落账与返工：逐层打回直接子 Unit，或退回 executor 排期。"""
    from agent_stack.flow import quad_rework as QR

    # _check 已写入本次 verdict；后续 request_id/plan 必须基于最新 rev，
    # 不能继续使用进入函数时的旧 Unit，否则同一 F1 回合的键与 CAS 会错位。
    u = ctx.store.load(u.unit_id)
    # F1 轮次不在 _check 里先记：只有判定真的被消费（耗尽/被拒/进入
    # 返工）才记一轮；定向返工的 CAS 冲突只是并发干扰，重试不能烧轮次。
    f1_round = int((u.rounds or {}).get("F1") or 0) + 1
    if f1_round >= int(ctx.max_check_rounds):
        # 终审预算是全局上限；即使缺陷指向叶子，也不能无限自动重开。
        # 根在 F1 前通常仍是 MACRO_PLANNING；若恢复夹具已 COMPLETED，
        # 失败记录必须显式指向可恢复的规划相位。
        _QR._bump_round(ctx, u.unit_id, "F1")
        _QR._record_reconciliation(ctx, u, "failed")
        fresh = ctx.store.load(u.unit_id)
        if fresh.phase == QuadPhase.COMPLETED.value:
            failed, _ = QE.fail(
                ctx, fresh, cause="check_rounds_exhausted", label="F1",
                reason="F1 终审轮次耗尽", verdict=verdict,
                resume_phase=QuadPhase.MACRO_PLANNING.value)
            return FlowAction.ABORT.value, failed.failure_reason
        return _QR._reject(ctx, u, "F1", QuadPhase.MACRO_PLANNING.value, verdict)
    try:
        target = QR.target_from_verdict(verdict)
    except QR.TargetedReworkError as exc:
        target = ""
        verdict = dict(verdict)
        verdict["targeted_rework_error"] = str(exc)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.target_rejected", "gate": "F1",
            "why": str(exc)[:300]})
        _QR._bump_round(ctx, u.unit_id, "F1")
        return _QR._reject(ctx, u, "F1", QuadPhase.MACRO_PLANNING.value, verdict)
    if target:
        return _apply_f1_targeted_rework(
            ctx, u, verdict, target, f1_round)
    _ensure_running(ctx, u)
    _QR._bump_round(ctx, u.unit_id, "F1")
    plan = _read_json(node / "phase1_plan.json", {})
    try:
        tasks = _QR._tasks(plan)
    except Exception:  # noqa: swallow（无计划/空计划时无 task 可定向，整树返工）
        tasks = []
    targets = _QR._schedule_task_rework(ctx, u, verdict, tasks,
                                    kind="executor", label="F1")
    current = ctx.store.load(u.unit_id)
    if current.phase in {QuadPhase.AGGREGATING.value,
                         QuadPhase.MACRO_PLANNING.value}:
        current = ctx.store.transition(current.unit_id, QuadPhase.EXECUTING.value,
                                       mode=QuadPhase.EXECUTING.value)
    ctx.store.append_event(current.unit_id, {
        "event": "unit.rework.scheduled", "gate": "F1", "targets": targets})
    return _QR._reject(ctx, u, "F1", QuadPhase.MACRO_PLANNING.value, verdict)




def _final_scorecard_reject(ctx: QuadContext, u: QuadUnit, scorecard: dict,
                            failures: set, final_verify: dict, FV,
                            tree_ids: set) -> dict:
    """确定性交付标准未达标：组装结构化 reject verdict 并落账（不烧模型轮）。"""
    reasons, issues = _QR._final_scorecard_issues(
        u, scorecard, failures, final_verify, FV, tree_ids)
    verdict = {
        "verdict": "reject",
        "reasons": (reasons or ["交付标准评分卡未通过"])[:6],
        "issues": issues[:12],
        "deterministic": True,
        "scorecard": {"status": scorecard.get("status"),
                      "score": scorecard.get("score"),
                      "failures": sorted(failures)},
    }
    _QR._record_verdict_no_round(ctx, u, "F1", verdict)
    return verdict


def _final_unassessed_reject(ctx: QuadContext, u: QuadUnit,
                             scorecard: dict) -> dict:
    """评分卡未评估时，checker 的 pass 不能单独放行；构造结构化 reject。"""
    verdict = {
        "verdict": "reject",
        "reasons": [f"交付标准未评估：{scorecard.get('detail') or '无聚合证据'}"],
        "issues": [{"where": "delivery_scorecard",
                    "what": str(scorecard.get("detail") or "not_evaluated"),
                    "fix": "补齐聚合证据 evidence.json 与任务书后重跑终审"}],
        "deterministic": True,
        "scorecard": {"status": scorecard.get("status"),
                      "score": scorecard.get("score"),
                      "failures": ["not_evaluated"]},
    }
    _QR._record_verdict_no_round(ctx, u, "F1", verdict)
    return verdict


def _decide_final_outcome(ctx: QuadContext, u: QuadUnit, scorecard: dict,
                          final_verify: dict, FV, *, producer_models: list,
                          material: str, final_evidence: dict, units: list,
                          changed_files: list, report_text: str,
                          brief_block: str, scorecard_text: str,
                          final_verify_text: str, human: str):
    """F1 判定分流：返回 (kind, ...)。

    kind=early 时为 ("early", action, reason)；kind=infra 时为 ("infra",)；
    其余为 ("done", verdict, passed)。环境不可执行直接抛 QuadInfra。
    """
    if scorecard.get("applicable") and scorecard.get("failures"):
        failures = set(scorecard.get("failures") or [])
        if ("final_verify" in failures
                and _maybe_arbitrate_holdout(ctx, u, final_verify)):
            return ("early", FlowAction.STAY.value,
                    "holdout 判据经独立仲裁剔除与任务书矛盾的断言，重跑终审")
        tree_ids = {r.unit_id for r in ctx.store.list()}
        verdict = _final_scorecard_reject(
            ctx, u, scorecard, failures, final_verify, FV, tree_ids)
        return ("done", verdict, False)
    if (final_verify.get("env_failure")
            and not FV.failures(final_verify)
            and not final_verify.get("censored")):
        raise QuadInfra(
            "F1 干净快照复验环境失败（infra，不烧轮数）："
            + str(final_verify.get("detail") or "")[:160])
    verdict, passed, infra = _QR._final_run_check(
        ctx, u, producer_models=producer_models, material=material,
        final_evidence=final_evidence, scorecard=scorecard, units=units,
        changed_files=changed_files, report_text=report_text,
        brief_block=brief_block, scorecard_text=scorecard_text,
        final_verify_text=final_verify_text, human=human,
        final_verify=final_verify)
    if infra:
        return ("infra",)
    if passed and not scorecard.get("applicable"):
        verdict = _final_unassessed_reject(ctx, u, scorecard)
        passed = False
    return ("done", verdict, passed)


def _final_review(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    """根节点交付前的唯一一次终审。非根 Unit 不走这里。"""
    from agent_stack.flow import delivery_standard as DS
    from agent_stack.flow import final_verify as FV
    from agent_stack.flow import prompt_pack as PP

    node, units, changed_files, report_text, evidence_text = _QR._final_collect(ctx, u)
    human = _human_text(ctx, "final")
    _ensure_brief(ctx)
    brief_block = _brief_text(ctx, limit=1200)
    # 干净快照复验和评分卡必须在 F1 检查前完成并落盘。
    final_verify, final_verify_text = _QR._final_snapshot(ctx, u, FV)
    scorecard, scorecard_text = _QR._final_scorecard(ctx, u, DS)
    material, final_evidence = _QR._final_material(
        u, human=human, brief_block=brief_block, scorecard_text=scorecard_text,
        final_verify_text=final_verify_text, report_text=report_text,
        evidence_text=evidence_text, units=units, PP=PP)
    _write_text(node / "final_review_material.md", material)
    # 生产者集合取全树 + planner：只排除根 producer_models 会漏掉
    # 子 Unit 执行者与规划者，终审可能与真正生产者同家族。
    producer_models = [ctx.planner_model]
    for row in ctx.store.list():
        producer_models += list(row.producer_models or [])
    producer_models = [m for m in producer_models if str(m or "").strip()]
    kind, *rest = _decide_final_outcome(
        ctx, u, scorecard, final_verify, FV,
        producer_models=producer_models, material=material,
        final_evidence=final_evidence, units=units,
        changed_files=changed_files, report_text=report_text,
        brief_block=brief_block, scorecard_text=scorecard_text,
        final_verify_text=final_verify_text, human=human)
    if kind == "early":
        return rest[0], rest[1]
    if kind == "infra":
        return FlowAction.STAY.value, "F1 没跑成（infra，不烧轮数）"
    verdict, passed = rest
    if passed:
        # 根 F1 通过 = 整个 Topic 交付：所有面都已过完，人工意见清槽并
        # 全部记 delivered，账本不留悬账。
        _QR._settle_human(ctx, {"plan", "assembly", "final", "topic"}, clear=True)
        _QR._record_reconciliation(ctx, u, "completed")
        return FlowAction.ADVANCE.value, "F1 终审通过"
    return _QR._final_apply_rework(ctx, u, verdict, node)




def _ensure_reverse_plan(ctx: QuadContext, u: QuadUnit,
                         children: list[QuadUnit]) -> bool:
    """父级容器在子 Unit 交付后动态生成反向整合 executor 任务。

    正向 C1 允许只规划探索任务；当所有子 Unit 交付、父级被唤醒进入反向
    阶段时，引擎看着子节点的真实产出补出父级整合 executor，而不是让模型
    在还不知道子节点拆出什么时提前写死。已有 executor 的旧计划保持不变。
    返回是否新生成了任务。
    """
    node = _node_dir(ctx, u.unit_id)
    plan_path = node / "phase1_plan.json"
    plan = _read_json(plan_path, {})
    if not isinstance(plan, dict):
        plan = {}
    try:
        tasks = _QR._tasks(plan) if plan.get("tasks") or plan.get("units") or plan.get("parts") else []
    except Exception:  # noqa: BLE001  # noqa: swallow（损坏计划会在 C1 重建；这里只判断是否需要补反向任务）
        tasks = []
    if any(t.get("kind") == "executor" for t in tasks):
        return False
    deliverable = ""
    contract = dict((u.inherit_context or {}).get("child_contract") or {})
    deliverable = str(contract.get("deliverable") or "").strip()
    if not deliverable:
        deliverable = f"{u.unit_id} 父级集成报告"
    child_bits = "、".join(
        f"{c.unit_id}({str(c.goal or '')[:60]})" for c in children[:12])
    rel_path = f"reverse/{u.unit_id}/integration.md"
    reverse_task = {
        "id": "reverse-integrate", "kind": "executor", "purpose": "integrate",
        "goal": (f"读取 {len(children)} 个已完成子 Unit 的真实交付（{child_bits}）"
                 f"并完成父级反向整合，产出：{deliverable}"),
        "deliverable": deliverable,
        "write_set": [rel_path],
        "verify_commands": [],
        "rubric": [
            "逐项核对每个直接子 Unit 的 forward_out/summary.md 与 reverse_out/manifest.md",
            "产出父级集成交付文件，并说明与 child_contract 的对齐与差异",
        ],
        "depends_on": [], "parallel": True,
    }
    plan = dict(plan)
    plan.setdefault("schema", QD.MICRO_SCHEMA)
    plan["tasks"] = [*(plan.get("tasks") or []), reverse_task]
    plan["mode"] = QuadPhase.EXECUTING.value
    plan.setdefault("parallel_enabled", True)
    plan.setdefault("max_parallel", 4)
    _write_json(plan_path, plan)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.reverse_plan.generated", "task_id": reverse_task["id"],
        "children": [c.unit_id for c in children][:12]})
    return True
