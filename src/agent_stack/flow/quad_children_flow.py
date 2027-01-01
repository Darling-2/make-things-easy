"""子 Unit 等待收口阶段的辅助（从 quad_runner._waiting_children 拆出）。"""
from __future__ import annotations

import json

from agent_stack.contracts import FlowAction
from agent_stack.contracts.unit import QuadPhase, QuadUnit
from agent_stack.flow import quad_handoff as QH
from agent_stack.flow.quad_context import QuadContext
from agent_stack.flow.quad_plan_views import (
    _node_dir, _read_json, _write_json,
)
from agent_stack.limits import as_bool
from agent_stack.ports import obslog as OBS


import agent_stack.flow.quad_context as _Q_quad_context
import agent_stack.flow.quad_runner_final as _Q_quad_runner_final

def _promote_failed_children(ctx: QuadContext, u: QuadUnit,
                             failed: list[QuadUnit]):
    if not (failed and as_bool(_Q_quad_context._unit_limits().get("adapt_promotion", True))):
        return None
    from agent_stack.flow.promotion import promote_failed_children
    try:
        promoted = promote_failed_children(
            ctx.store, u.unit_id, [x.unit_id for x in failed],
            max_units=_Q_quad_context._unit_total_budget(ctx))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（提升失败不阻断部分交付，留痕后走原决策）
        ctx.store.append_event(u.unit_id, {
            "event": "unit.promotion.error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
        promoted = []
    if promoted:
        OBS.counter("quad_promotions", {"kind": "failed_leaf"},
                    value=len(promoted))
        return FlowAction.STAY.value, (
            f"{len(promoted)} 个失败叶子已提升为新子 Unit 再拆，等待完成")
    return None


def _collect_child_results(ctx: QuadContext, u: QuadUnit,
                           children: list[QuadUnit]) -> list[dict]:
    from agent_stack.flow import quad_artifacts as QA
    child_results = []
    topic_dir = ctx.topics.dir(ctx.topic)
    for child in children:
        n = _node_dir(ctx, child.unit_id) / "phase3_aggregated"
        report, evidence = n / "report.md", n / "evidence.json"
        refs = []
        if report.is_file():
            refs.append(QA.index_file(topic_dir, child.unit_id, report, kind="report"))
        if evidence.is_file():
            refs.append(QA.index_file(topic_dir, child.unit_id, evidence, kind="evidence"))
        try:
            QA.index_unit_tree(topic_dir, child.unit_id)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（子分区索引失败留痕，不阻断汇总）
            ctx.store.append_event(child.unit_id, {
                "event": "unit.artifacts.index_error",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        summary = report.read_text(encoding="utf-8", errors="replace")[:500] if report.is_file() else ""
        manifest = _read_json(n / "manifest.json", {}).get("files", [])
        # handoff 协议层裁剪（默认关）：开时父级 summary 换成
        # filter_handoff 渲染（结论/文件/决策在前，裁剪留痕随
        # child_deliverables.json 落盘 + integrated 事件计数）；
        # 关时 summary 与接线前逐字节一致、不多带任何键。
        filter_trace = None
        if QH.handoff_filter_enabled():
            summary, filter_trace = QH.parent_context(
                dict(child.handoff or {}), from_unit=child.unit_id,
                to_unit=u.unit_id, summary=summary)
        child_results.append({"unit_id": child.unit_id, "goal": child.goal,
            "phase": child.phase, "failure_reason": child.failure_reason,
            "spec": dict(child.spec or {}), "handoff": dict(child.handoff or {}),
            "summary": summary, "artifacts": refs,
            **({"handoff_filter": filter_trace} if filter_trace else {}),
            "producer_models": list(child.producer_models or []),
            "deliverable_files": [{"path": x.get("path"), "sha256": x.get("sha256")}
                                  for x in manifest[:8] if isinstance(x, dict)]})
    return child_results


def _attach_child_deliverables(ctx: QuadContext, u: QuadUnit,
                               children: list[QuadUnit], child_results: list[dict],
                               context: dict) -> list:
    from agent_stack.flow import context_budget as CB
    # 子交付清单（摘要 + 工件引用）留在文件里，进入父级上下文的只有
    # 有界摘要。完整报告在各子节点 phase3_aggregated/report.md。
    # 这是硬预算：子节点再多，也不会让父级 prompt 随数量线性膨胀。
    _write_json(_node_dir(ctx, u.unit_id) / "child_deliverables.json",
                {"children": child_results})
    # 上下文分配信号：被兄弟依赖数（关键路径代理）注入行，
    # 分配策略据此保底；证据覆盖从 spec.evidence_refs 读。
    _dep_count: dict[str, int] = {}
    for _c in children:
        for _d in (_c.depends_on or []):
            _dep_count[str(_d)] = _dep_count.get(str(_d), 0) + 1
    for _row in child_results:
        _row["dependents"] = _dep_count.get(str(_row.get("unit_id")), 0)
    bounded = CB.bounded_child_results(child_results)
    context["child_deliverables"] = bounded
    context["child_deliverables_ref"] = (
        f"node:{u.unit_id}/child_deliverables.json")
    context["child_deliverables_count"] = len(child_results)
    return bounded


def _remaining_budget_ratio(ctx: QuadContext, u: QuadUnit):
    from agent_stack.flow import budget_envelope as BE
    try:
        _budgets = _Q_quad_context._budgets(ctx)
        _env = BE.envelope(ctx.store.list(), u.unit_id, {
            "calls": _budgets["topic_max_calls"],
            "tokens": _budgets["topic_max_tokens"],
            "active_s": _budgets["topic_max_active_wall_h"] * 3600})
        _ratio = BE.convergence(_env).get("ratio")
        if _ratio is not None:
            return max(0.0, 1.0 - float(_ratio))
    except Exception:  # noqa: swallow（预算读失败建议标未知，不阻断 partial）
        pass
    return None


def _unmet_acceptance(x: QuadUnit, spec: dict, prev: dict) -> list[str]:
    """取未达标验收项；历史无记录时从 spec 验收字段兜底，再退化为目标描述。"""
    unmet = [str(v).strip() for v in
             (prev.get("unmet_acceptance") or []) if str(v).strip()]
    if unmet:
        return unmet
    acc = str(spec.get("acceptance")
              or (spec.get("child_contract") or {}).get(
                  "acceptance") or "").strip()
    return [acc] if acc else [f"子目标未达成：{x.goal}"]


def _build_one_failed_row(x: QuadUnit, prev: dict, remaining_ratio,
                          has_completed_siblings: bool) -> dict:
    """构造单个失败分支的瘦身落账行（含确定性恢复建议）。"""
    from agent_stack.flow import recovery_policy as RP
    spec = dict(x.spec or {})
    unmet = _unmet_acceptance(x, spec, prev)
    disposition = str(prev.get("disposition") or "")
    auto = bool(prev.get("auto"))
    # 不自动落 degraded：父级应先有机会隔离失败分支换策略
    # 重试（replaced_by）或显式降级；自动处置会短路恢复路径。
    # 行保持瘦身：完整 spec 会撑爆父级 prompt 预算并截断
    # unit_id，父级就无法引用失败分支做替代/处置。
    _rec = RP.recommend(
        RP.classify_failure(x.failure_reason,
                            getattr(x, "checks", None)),
        remaining_ratio=remaining_ratio,
        evidence_coverage=spec.get("evidence_coverage"),
        attempts=sum(int(v or 0) for v in
                     (getattr(x, "rounds", None) or {}).values()),
        has_completed_siblings=has_completed_siblings,
        infra_streak=int(getattr(x, "infra_streak", 0) or 0))
    _override = RP.override_record(_rec, disposition)
    return {
        "unit_id": x.unit_id, "goal": x.goal,
        "failure_reason": x.failure_reason,
        "kind": str(spec.get("kind") or ""),
        "deliverable": str(spec.get("deliverable") or ""),
        "disposition": disposition, "auto": auto,
        "unmet_acceptance": unmet,
        "replaced_by": str(prev.get("replaced_by") or ""),
        "recovery_recommendation": _rec,
        **({"recovery_override": _override} if _override else {}),
    }


def _build_failed_rows(ctx: QuadContext, u: QuadUnit,
                       children: list[QuadUnit], failed: list[QuadUnit],
                       prior: dict):
    # 恢复策略建议：失败分类×剩余预算×证据覆盖的确定性默认
    # 路径落账，父级可推翻但推翻落 override 记录（见
    # recovery_policy）。剩余比取收敛压力比补数，无帽为未知。
    remaining_ratio = _remaining_budget_ratio(ctx, u)
    has_siblings = any(
        c.phase == QuadPhase.COMPLETED.value for c in children)
    failed_rows = []
    for x in failed:
        prev = prior.get(x.unit_id) or {}
        failed_rows.append(
            _build_one_failed_row(x, prev, remaining_ratio, has_siblings))
    return failed_rows


def _record_partial_delivery(ctx: QuadContext, u: QuadUnit,
                             children: list[QuadUnit],
                             failed: list[QuadUnit], context: dict) -> None:
    # 结构化降级记录：处置（degraded/pruned/replaced_by）默认
    # 待定，父级/人工填入后 scorecard 才认；无处置硬拦完成。
    # 已有处置（context/旧文件）按 unit 保留，不被重写冲掉。
    prior = {}
    old_partial = context.get("partial_delivery") or _read_json(
        _node_dir(ctx, u.unit_id) / "partial_delivery.json", {})
    if isinstance(old_partial, dict):
        for e in old_partial.get("failed") or []:
            if isinstance(e, dict) and e.get("unit_id"):
                prior[str(e["unit_id"])] = e
    failed_rows = _build_failed_rows(ctx, u, children, failed, prior)
    partial = {
        "schema": "partial_delivery_v1", "parent_id": u.unit_id,
        "completed": [x.unit_id for x in children
                      if x.phase == QuadPhase.COMPLETED.value],
        "failed": failed_rows,
        "parent_decision_required": (
            "父级必须显式选择并落 disposition：degraded（降级交付）"
            "/pruned（剪枝）/replaced_by（替代者已完成），且列未满足"
            "验收清单；父级 executor 首选把处置 JSON 写到工作区 "
            "`.agent-stack/requests/partial_disposition.json`（缺省回退兼容最终回复末尾 "
            "PARTIAL_DISPOSITION_JSON，见 DELEGATION.md），或由人工写入本节点 "
            "partial_delivery.json；无结构化处置 scorecard 硬拦，不得当作已完成或"
            "原样转发部分结果。"),
    }
    context["partial_delivery"] = partial
    _write_json(_node_dir(ctx, u.unit_id) / "partial_delivery.json", partial)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.children.partial_delivery",
        "completed": partial["completed"],
        "failed": [x["unit_id"] for x in partial["failed"]],
        "recovery_paths": {
            x["unit_id"]: (x.get("recovery_recommendation")
                           or {}).get("path", "")
            for x in partial["failed"]},
        "recovery_overrides": [
            x["unit_id"] for x in partial["failed"]
            if x.get("recovery_override")]})


def _integrate_child_results(ctx: QuadContext, u: QuadUnit,
                             children: list[QuadUnit], child_results: list[dict],
                             context: dict, bounded: list,
                             failed: list[QuadUnit]) -> None:
    models = sorted(set(u.producer_models or []) | {
        model for child in children for model in (child.producer_models or [])})
    # 收子树产物/索引工件期间可能有并发写入（介入请求等）：写回前按最新
    # rev 再校验一次，不用索引开始前的快照撞 CAS。
    u = _Q_quad_context._ensure_running(ctx, ctx.store.load(u.unit_id))
    merged_context = dict(u.inherit_context or {})
    merged_context.update(context)
    if not failed and merged_context.get("partial_delivery"):
        merged_context["partial_delivery_resolved"] = merged_context.pop(
            "partial_delivery")
    u = ctx.store.update(u.unit_id, expected_rev=u.rev,
                         inherit_context=merged_context,
                         producer_models=models)
    # 正向只规划探索任务的容器：现在看着子节点真实产出动态补反向整合 executor。
    reverse_generated = _Q_quad_runner_final._ensure_reverse_plan(ctx, u, children)
    u = ctx.store.load(u.unit_id)
    u = ctx.store.transition(u.unit_id, QuadPhase.EXECUTING.value,
                             mode=QuadPhase.EXECUTING.value, phase_mode="REVERSE")
    ctx.store.append_event(u.unit_id, {"event": "unit.children.integrated",
                                       "children": [x.unit_id for x in children],
                                       "reverse_plan_generated": reverse_generated,
                                       "handoff_filter": {
                                           "enabled": QH.handoff_filter_enabled(),
                                           "dropped": sum(
                                               len((x.get("handoff_filter") or {})
                                                   .get("dropped") or [])
                                               for x in child_results),
                                           "truncated": sum(
                                               len((x.get("handoff_filter") or {})
                                                   .get("truncated") or [])
                                               for x in child_results)},
                                       "child_context_chars": len(json.dumps(
                                           bounded, ensure_ascii=False, sort_keys=True))})
