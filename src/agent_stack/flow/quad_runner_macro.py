"""Quad runner C4 宏观规划与再平衡辅助（从 quad_runner.py 拆出）。

函数内对 quad_runner 自身编排函数/常量的调用统一经 QuadContext hooks._QR
解析，保证原模块 re-export 与测试 monkeypatch（patch.object(QR, ...)）语义不变。
本文件由 quad_runner.py 原样搬出（逻辑未改）。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent_stack.contracts import FlowAction
from agent_stack.contracts.unit import QuadPhase, QuadUnit
from agent_stack.flow import quad_decomposition as QD
from agent_stack.flow import quad_delegation as QDL
from agent_stack.flow import quad_intervention as QI
from agent_stack.flow.quad_runner_planning import _supersede_pending_executors
from agent_stack.flow import budget_envelope as BE
from agent_stack.flow import evidence_ledger as EL
from agent_stack.flow.quad_context import (  # noqa: F401  再导出：既有引用面不变
    QuadContext,
    QuadInfra,
    QuadPauseRequested,
    _budgets,
    _ensure_running,
)
from agent_stack.flow.quad_human_text import (  # noqa: F401  再导出：既有引用面不变（F1 拆分 2）
    _governance_text,
    _human_scopes_for_surface,
    _human_text,
)
from agent_stack.flow.quad_plan_views import (  # noqa: F401  再导出：既有引用面不变（拆分 3）
    _brief_text,
    _evidence_entries,
    _macro_material,
    _node_dir,
    _planner_brief_block,
    _planner_evidence_text,
    _read_json,
    _write_json,
    _producer_families,
)
from agent_stack.flow.quad_checker_material import (  # noqa: F401  再导出：既有引用面不变（拆分 5）
    _checker_contract_text,
    _context_text,
)

import agent_stack.flow.quad_runner_aggregation as _Q_quad_runner_aggregation
import agent_stack.flow.quad_runner_check as _Q_quad_runner_check
import agent_stack.flow.quad_runner_planning as _Q_quad_runner_planning


def _macro_prompt(ctx: QuadContext, u: QuadUnit, node: Path,
                  feedback: Path) -> str:
    """构建 Macro-Planner 提示词（含任务书、候选、C4 退回反馈与可见性）。"""
    report = node / "phase3_aggregated" / "report.md"
    try:
        candidates = _Q_quad_runner_planning._dependency_candidates(ctx, u)
    except Exception:  # noqa: BLE001  # noqa: swallow（候选读不到不挡规划，只是少了跨父级提示）
        candidates = []
    brief_block = _planner_brief_block(ctx, u, limit=2400)
    from agent_stack.flow import prompt_pack as PP
    report_excerpt = (PP.compact_document(
        report.read_text(encoding="utf-8", errors="replace"), 2200,
        priority_headings=("结论", "限制", "未完成", "风险", "交付物"))
        if report.exists() else "")
    prompt = (
        "你是 Macro-Planner，也是这棵项目结构树的架构师。"
        + _Q_quad_runner_planning._budget_envelope_text(ctx, u) + _planner_evidence_text(ctx, u)
        + EL.ledger_text(_evidence_entries(ctx, u)) + QDL.guidance_text()
        + "决定当前 Unit 是否继续细分，以及整棵树下一步怎么走。\n"
        f"目标：{u.goal}\n继承约束：{_context_text(u)}\n"
        f"当前阶段：{u.phase}，mode：{u.mode or '（未设置）'}\n"
        f"人工指令：{_human_text(ctx, 'plan')}\n"
        + ((_governance_text(u) + "\n") if _governance_text(u) else "")
        + "【任务书（Topic 级可验收合同；收尾/拆分/转执行都必须对齐"
        "其交付物与验收标准）】\n" + (brief_block or "（无）") + "\n"
        f"当前汇总：{report_excerpt}\n"
        f"可依赖的已有 Unit（跨父级；只能引用这些 ID；不能引用祖先/失败/退役；"
        f"不得成环）：{PP.compact_json(candidates, 1800)}\n"
        "【怎么判断】\n"
        "1) 先看汇总证据是否已经覆盖目标：已覆盖就收尾（subdivide:false）；"
        "还缺实现但方向明确就转执行（subdivide:false）；只有存在 2 个以上可独立交付、"
        "独立验收的子目标时才细分（subdivide:true）。reason 要写清是哪一种。"
        "进入执行阶段后宏观层不再事后改树；执行者在工作中发现可隔离子问题时走动态委派，"
        "父级等待后恢复整合。\n"
        "2) 细分时按可独立交付的产物切分，不要按角色或电线级碎片切；子目标互不重叠、"
        "合起来覆盖父目标。每个 child 给 name、goal、kind（discover|environment|design|"
        "build|verify|integrate|deliver）、deliverable（可检查的产物）、acceptance"
        "（可观察的验收）、interface（输入/输出/边界）、independence（为何可独立推进）、"
        "write_set、depends_on（只写真实先后，只能引用已有 Unit ID 或本批子节点 name）；"
        "有成熟开源方案优先复用并在 constraints 对象里写 source/license/why_not_existing"
        "（constraints 必须是 JSON 对象，如 {\"source\":\"...\",\"license\":\"...\","
        "\"why_not_existing\":\"...\"}，不要写成字符串）；"
        "estimates（calls/tokens 预估）、budget_share（可省，系统按 estimates 真分配，"
        "合计 ≤0.85）和 agent（可选）按需填。\n"
        "3) 构建类树需要交代现状/环境/工具/参考之一（aspects 的 kind 取 situation|"
        "environment|toolchain|reference|architecture|interface|implementation|"
        "verification|delivery|constraint）与验收责任面 verification：每条 aspect 写 "
        "question、status（covered_by_child / covered_by_parent / resolved / "
        "not_applicable）及对应 owner 或 evidence。无关的面不要硬凑，它只是覆盖提示，"
        "不是填表仪式；没有构建类子任务时 aspects 可省。\n"
        "4) signals 可省略——系统会用工作区耦合图等接地证据做经济学闸门，强耦合切碎会被"
        "确定性拒绝；如你想补充判断可附 signals（0..1：independent_slices/coupling/"
        "shared_state/interface_clarity/context_load/uncertainty/verifiability/risk）。"
        "也可选 contracts（provider_id/consumer_id/interface_name）、children[].exports "
        "与 consume_exports 提前发布/消费接口契约。\n"
        "【输出】只输出 JSON object（不要 Markdown 围栏或解释）：\n"
        "{\"schema\":\"decomposition_v2\",\"subdivide\":true,\"reason\":\"...\","
        "\"aspects\":[{\"id\":\"a1\",\"kind\":\"environment\",\"question\":\"...\","
        "\"status\":\"covered_by_child\",\"owner\":\"env\",\"evidence\":\"\"}],"
        "\"children\":[{\"name\":\"env\",\"goal\":\"...\",\"kind\":\"environment\","
        "\"deliverable\":\"...\",\"acceptance\":\"...\",\"interface\":\"...\","
        "\"independence\":\"...\",\"write_set\":[],\"depends_on\":[],"
        "\"estimates\":{\"tokens\":50000}}]}\n"
        "subdivide:false 时 aspects/children 可为空，但 reason 必须说清“转执行”还是“收尾”。"
    )
    if feedback.exists():
        prompt += "\n上一版被 C4 拒绝，必须修正：" + feedback.read_text(encoding="utf-8", errors="replace")
    visibility = _Q_quad_runner_planning._visibility(ctx, u, "forward", limit=2800)
    if visibility:
        prompt += "\n\n" + visibility
    return prompt




def _macro_decide(ctx: QuadContext, u: QuadUnit, node: Path,
                  decision_path: Path, feedback: Path) -> dict:
    """读取/生成/校验 Macro 决策文件。"""
    loaded = _read_json(decision_path, None)
    if decision_path.exists() and not _Q_quad_runner_planning._decision_valid(loaded):
        # 损坏/半写完的决策不能当成 subdivide:false 悄悄跳过宏观决策。
        decision_path.unlink(missing_ok=True)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.decision.corrupt", "path": decision_path.name})
    if not decision_path.exists() or feedback.exists():
        prompt = _macro_prompt(ctx, u, node, feedback)
        try:
            kw = {"kind": "macro", "agent": "planner", "timeout": 180,
                  "max_tokens": QD.TREE_MAX_TOKENS}
            if ctx.planner_model:
                kw["model"] = ctx.planner_model
            if not u.parent_id or _domain_branch_needs_grounding(ctx, u):
                kw["stage"] = "c4_decompose"
            decision = ctx.hooks.resolve("_planner_call")(ctx, u, prompt, **kw)
        except (QuadPauseRequested, QuadInfra):
            # 同 Micro-Planner：控制信号原样上抛，预算硬闸不能被
            # 兜底改写成语义不同的普通 QuadInfra。
            raise
        except Exception as exc:
            raise QuadInfra(f"Macro-Planner 没答成：{type(exc).__name__}: {exc}") from exc
        if not isinstance(decision, dict) or not isinstance(
                decision.get("subdivide"), bool):
            raise QuadInfra("Macro-Planner 返回无效决定 JSON（缺 subdivide 或是错误响应）")
        # 新决策必须满足 decomposition_v2 契约；旧版本落盘、无 schema
        # 的决策仍按旧契约执行。
        decision["schema"] = QD.TREE_SCHEMA
        _ensure_running(ctx, u)
        _write_json(decision_path, decision)
    decision = _read_json(decision_path, {})
    if not _Q_quad_runner_planning._decision_valid(decision):
        raise QuadInfra("Macro-Planner 决策文件不可用且未能重建")
    return decision




def _macro_check_reject(ctx: QuadContext, u: QuadUnit, decision: dict,
                        verdict: dict) -> tuple[str, str]:
    """C4 审查未通过：按“怎么拆/产物不达标”分别路由回重规划或执行返工。"""
    # C4 是宏观决策检查（拆 / 执行 / 收尾），不是交付终审。缺陷仍然
    # 路由回执行、C3 和 C4；终审只在根节点交付前跑一次（F1）。
    rejected = _Q_quad_runner_check._maybe_reject_child(ctx, u, verdict, "C4")
    if rejected is not None:
        return rejected
    if decision.get("subdivide"):
        # 被否的是“怎么拆”，不是“产物不达标”。这一轮 executor 还没跑
        # （拆分支发生在执行之前），把 Unit 推去执行只会烧一轮；正确动作
        # 是留在 MACRO_PLANNING，带着 C4 缺陷重新规划拆分。
        ctx.store.append_event(u.unit_id, {
            "event": "unit.subdivision.replanned", "gate": "C4"})
        return ctx.hooks.resolve("_reject")(ctx, u, "C4", QuadPhase.MACRO_PLANNING.value, verdict)
    plan = _read_json(_node_dir(ctx, u.unit_id) / "phase1_plan.json", {})
    tasks = _Q_quad_runner_planning._tasks(plan)
    targets = _Q_quad_runner_check._schedule_task_rework(ctx, u, verdict, tasks,
                                    kind="executor", label="C4")
    _ensure_running(ctx, u)
    current = ctx.store.load(u.unit_id)
    if current.phase != QuadPhase.EXECUTING.value:
        current = ctx.store.transition(current.unit_id, QuadPhase.EXECUTING.value,
                                       mode=QuadPhase.EXECUTING.value,
                                       phase_mode="REVERSE")
    ctx.store.append_event(current.unit_id, {"event": "unit.rework.scheduled",
                                              "gate": "C4", "targets": targets})
    return ctx.hooks.resolve("_reject")(ctx, u, "C4", QuadPhase.MACRO_PLANNING.value, verdict)




def _macro_review_material(ctx: QuadContext, u: QuadUnit, node: Path,
                           decision: dict
                           ) -> tuple[str, str, str, str, str]:
    """装配 C4 审查材料：返回 (material, macro_evidence, brief_block,
    report_text, evidence_text)。"""
    report = node / "phase3_aggregated" / "report.md"
    evidence = node / "phase3_aggregated" / "evidence.json"
    report_text = (report.read_text(encoding="utf-8", errors="replace")
                   if report.exists() else "")
    evidence_text = (evidence.read_text(encoding="utf-8", errors="replace")
                     if evidence.exists() else "")
    brief_block = _brief_text(ctx, limit=2400)
    material = _macro_material(decision, brief_block, report_text, evidence_text)
    # report/evidence/任务书已在 material，evidence= 只补合同摘要，
    # 不再整段重复占 checker 预算。
    macro_evidence = _checker_contract_text(ctx, u, surface="plan")
    return material, macro_evidence, brief_block, report_text, evidence_text




def _unit_kind(u: QuadUnit) -> str:
    return str((u.spec or {}).get("kind") or "").strip().lower()


def _plan_tasks(ctx: QuadContext, u: QuadUnit) -> list[dict]:
    plan = _read_json(_node_dir(ctx, u.unit_id) / "phase1_plan.json", {})
    return [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]


def _local_research_evidence(ctx: QuadContext, u: QuadUnit) -> bool:
    """本 Unit 是否已完成本地 explorer 调研任务（控制面任务账本为准）。"""
    tasks = _plan_tasks(ctx, u)
    explorer_ids = {str(t.get("id") or "") for t in tasks
                    if str(t.get("kind") or "") == "explorer"
                    and str(t.get("id") or "")}
    if not explorer_ids:
        return False
    runs = (_Q_quad_runner_planning._load_task_runs(ctx, u).get("tasks") or {})
    done = {"completed", "passed", "succeeded", "done"}
    return any(str((runs.get(tid) or {}).get("status") or "").lower() in done
               for tid in explorer_ids)


def _domain_branch_needs_grounding(ctx: QuadContext, u: QuadUnit) -> bool:
    """是否是根的直接生产型领域分支且交付面≥2（需本地调研/设计依据）。"""
    if not u.parent_id:
        return False
    try:
        depth = _Q_quad_runner_planning._depth(ctx, u)
    except Exception:  # noqa: BLE001 # noqa: swallow（读父链失败按非领域分支）
        return False
    return QD.is_domain_branch(u.spec, depth)


def _has_inquiry_child(ctx: QuadContext, u: QuadUnit) -> bool:
    for cid in u.children_ids or []:
        try:
            child = ctx.store.load(cid)
        except Exception:  # noqa: BLE001 # noqa: swallow（单子读失败按未满足）
            continue
        if _unit_kind(child) in QD.INQUIRY_CHILD_KINDS:
            return True
    return False


def _domain_grounding_problem(ctx: QuadContext, u: QuadUnit,
                              decision: dict) -> str:
    """生产型领域分支进入执行/拆分前的本地调研依据契约；空串=通过。"""
    if not _domain_branch_needs_grounding(ctx, u):
        return ""
    if decision.get("subdivide"):
        return QD.grounding_split_problem(decision)
    if _local_research_evidence(ctx, u) or _has_inquiry_child(ctx, u):
        return ""
    return ("生产型领域分支尚未完成本地调研/设计：不能直接进入制作。请先通过 C4 拆出"
            "至少一个 discover/reference/design 调研设计子 Unit（探索现有优秀案例、"
            "规律、成熟工具与可行方案）与 build/integrate 交付子 Unit，并让交付子 Unit "
            "依赖调研子 Unit；或先在本 Unit 计划内完成 explorer 调研任务")


def _grounding_reject(ctx: QuadContext, u: QuadUnit, feedback: Path,
                      problem: str) -> tuple[str, str]:
    """本地调研依据不足：退回重规划（不计产品失败轮），累计 3 次后走常规拒绝。"""
    node = _node_dir(ctx, u.unit_id)
    count = 0
    try:
        for line in (node / "events.jsonl").read_text(
                encoding="utf-8", errors="replace").splitlines():
            if '"unit.grounding.rejected"' in line:
                count += 1
    except OSError:  # noqa: swallow（事件文件不可读按 0 次重试）
        count = 0
    if count >= 3:
        return ctx.hooks.resolve("_macro_contract_reject")(ctx, u, feedback, problem)
    try:
        feedback.write_text(problem, encoding="utf-8")
    except OSError:  # noqa: swallow（反馈落盘失败仍可凭事件状态重试）
        pass
    ctx.store.append_event(u.unit_id, {
        "event": "unit.grounding.rejected", "gate": "C4",
        "attempt": count + 1, "why": problem[:300]})
    return FlowAction.STAY.value, f"领域分支缺本地调研/设计依据，退回重规划：{problem[:140]}"


def _inquiry_leaf_ready(ctx: QuadContext, u: QuadUnit) -> bool:
    """调研/设计叶子：仅有 explorer 任务且已完成本地调研，无需再宏观规划。"""
    if u.unit_id == ctx.root_id:
        return False
    if _unit_kind(u) not in QD.INQUIRY_CHILD_KINDS:
        return False
    tasks = _plan_tasks(ctx, u)
    if not tasks or any(str(t.get("kind") or "") == "executor" for t in tasks):
        return False
    return _local_research_evidence(ctx, u)


def _macro_finish_unit(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    """C4 通过且不细分：叶子转执行，或根节点终审后完成 Unit。"""
    if u.mode != QuadPhase.EXECUTING.value:
        tasks = _plan_tasks(ctx, u)
        if (u.unit_id != ctx.root_id
                and _unit_kind(u) in QD.INQUIRY_CHILD_KINDS
                and tasks
                and not any(str(t.get("kind") or "") == "executor"
                            for t in tasks)):
            fresh = _ensure_running(ctx, u)
            _Q_quad_runner_planning._settle_human(ctx, _human_scopes_for_surface("plan"))
            try:
                done = ctx.store.complete_unit(fresh.unit_id,
                                               expected_rev=fresh.rev)
            except RuntimeError:
                return FlowAction.STAY.value, "完成前控制态已变化，等下一个安全点重试"
            ctx.store.append_event(done.unit_id, {"event": "unit.completed"})
            return FlowAction.DONE.value, "调研/设计叶子交付完成，Unit 完成"
        _Q_quad_runner_aggregation._maybe_replan_after_exploration(ctx, ctx.store.load(u.unit_id))
        _Q_quad_runner_aggregation._rebind_unit_plan(ctx, ctx.store.load(u.unit_id))
        _ensure_running(ctx, u)
        u = ctx.store.transition(u.unit_id, QuadPhase.EXECUTING.value,
                                 mode=QuadPhase.EXECUTING.value,
                                 phase_mode="REVERSE")
        ctx.store.append_event(u.unit_id, {"event": "unit.phase", "to": u.phase, "reason": "leaf execution"})
        _Q_quad_runner_planning._settle_human(ctx, _human_scopes_for_surface("plan"))
        return FlowAction.ADVANCE.value, "C4 确认叶子，进入执行阶段"
    fresh = _ensure_running(ctx, u)
    if fresh.unit_id == ctx.root_id:
        # 全项目只有这里做“交付前终审”：根节点、所有子 Unit 都已完成、
        # 汇总材料已经齐了。非根 Unit 的 C4 只是普通宏观决策检查。
        action, why = ctx.hooks.resolve("_final_review")(ctx, fresh)
        if action != FlowAction.ADVANCE.value:
            return action, why
        fresh = ctx.store.load(fresh.unit_id)
    if fresh.unit_id != ctx.root_id:
        _Q_quad_runner_planning._settle_human(ctx, _human_scopes_for_surface("plan"))
    try:
        u = ctx.store.complete_unit(fresh.unit_id, expected_rev=fresh.rev)
    except RuntimeError:
        return FlowAction.STAY.value, "完成前控制态已变化，等下一个安全点重试"
    ctx.store.append_event(u.unit_id, {"event": "unit.completed"})
    if u.unit_id == ctx.root_id:
        return FlowAction.DONE.value, "根节点终审通过，项目完成"
    return FlowAction.DONE.value, "C4 决策通过，Unit 完成"




def _all_children_terminal(ctx: QuadContext, u: QuadUnit) -> bool:
    """直接子 Unit 是否全部终态（读不到按未终态处理，不冒险跳过）。"""
    for cid in u.children_ids or []:
        try:
            child = ctx.store.load(cid)
        except Exception:  # noqa: BLE001 # noqa: swallow（读失败按未终态保守处理）
            return False
        if not child.terminal:
            return False
    return True


def _post_execution_finish(ctx: QuadContext, u: QuadUnit) -> bool:
    """已进入反向/执行阶段且子节点都已结束：只剩确定性收尾，不需要宏观规划。

    C4 的职责是「继续拆 / 转执行 / 收尾」的决策检查，不是交付终审；
    执行与汇总已经过 E1/C3（根节点还有 F1）。旧路径在执行完后仍为每个
    Unit 调一次 Macro-Planner + C4 checker：direct 单任务单元白付 2 次模型
    调用，根节点在 F1 环境失败重试时还会反复重跑 C4。收尾是执行完成后的
    唯一合法决定（执行后禁止再拆），因此直接确定性收尾并留事件。
    安全边界：若上一轮 C4 明确 reject 且尚未被后续 C4 pass 清掉，保留
    原复审路径（C4 拒绝的返工仍要在收口前复判），不跳过门禁。
    """
    executing = (str(u.mode or "") == QuadPhase.EXECUTING.value
                 or str(u.phase_mode or "").upper() == "REVERSE")
    if not executing or not _all_children_terminal(ctx, u):
        return False
    last = (u.checks or {}).get("C4") or {}
    verdict = str(last.get("verdict") or "").lower() if isinstance(last, dict) else ""
    if verdict in {"pass", "accept"}:
        return True
    if verdict in {"reject", "revise"} or int((u.rounds or {}).get("C4") or 0) > 0:
        return False
    # 没有历史 C4 结论：direct 快车道本就跳过宏观复审；其余模式走原路径。
    return str(u.execution_mode or "standard") == "direct"


def _maybe_freeze_root_brief(ctx: QuadContext, u: QuadUnit) -> dict:
    """根单元正向探索聚合后唯一一次固化临时合同，并补调根级 holdout。"""
    if u.unit_id != ctx.root_id:
        return {}
    from agent_stack.flow import quad_runner as QR
    from agent_stack.flow import task_brief as TB
    brief = TB.load_brief(ctx.topics, ctx.topic)
    if str(brief.get("contract_state") or "committed") != "provisional":
        return {}
    agg = _node_dir(ctx, u.unit_id) / "phase3_aggregated"
    findings = _Q_quad_runner_aggregation._recon_findings_from_aggregation(agg)
    try:
        committed = TB.freeze_provisional_brief(
            ctx.topics, ctx.topic, findings)
    except Exception as exc:  # noqa: swallow（勘探边界提取异常不阻断宏观决策，保留临时合同待下拍重试）
        ctx.store.append_event(u.unit_id, {
            "event": "topic.brief.freeze_error",
            "why": f"{type(exc).__name__}: {exc}"[:200]})
        return {}
    QR._maybe_generate_holdout(ctx, ctx.store.load(u.unit_id))
    try:
        from agent_stack.flow import features
        synced = features.sync_committed_deliverables(
            ctx.topics, ctx.topic, committed)
        if not synced.get("ok"):
            raise RuntimeError(str(synced.get("why") or "sync_failed"))
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（账本同步失败不阻断固化主流程，留痕待下拍幂等重试）
        ctx.store.append_event(u.unit_id, {
            "event": "topic.deliverables.sync_error",
            "why": f"{type(exc).__name__}: {exc}"[:200]})
    return committed


def _macro_planning(ctx: QuadContext, u: QuadUnit) -> tuple[str, str]:
    _maybe_freeze_root_brief(ctx, u)
    node = _node_dir(ctx, u.unit_id)
    if _Q_quad_runner_planning._process_contract_cr(ctx, u):
        return FlowAction.STAY.value, "兄弟契约已升级，本分支已按新版本刷新，重新规划"
    decision_path = node / "phase4_subdivision.json"
    feedback = _Q_quad_runner_planning._feedback_path(ctx, u, QuadPhase.MACRO_PLANNING.value)
    if u.children_ids and not u.macro_subdivision_used:
        return _Q_quad_runner_aggregation._macro_recover_children(ctx, u)
    if _post_execution_finish(ctx, u):
        decision = {
            "schema": QD.TREE_SCHEMA, "subdivide": False,
            "reason": "本 Unit 已完成执行/阶段汇总，收尾是确定性决定；"
                      "最终交付由根 F1 终审（不再调 Macro-Planner / C4 模型）",
        }
        try:
            _write_json(decision_path, decision)
        except OSError:  # noqa: swallow（决策落盘失败不阻断收尾）
            pass
        _Q_quad_runner_aggregation._record_decision_shape(ctx, u, decision)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.check.skipped", "gate": "C4",
            "reason": "post_execution_finish_deterministic",
            "note": "已执行完成；跳过 Macro-Planner 与 C4 模型复审，直接收尾"})
        return _macro_finish_unit(ctx, ctx.store.load(u.unit_id))
    if _inquiry_leaf_ready(ctx, u):
        decision = {
            "schema": QD.TREE_SCHEMA, "subdivide": False,
            "reason": "调研/设计叶子：本地 explorer 调研已完成并通过阶段验证，"
                      "无需宏观拆分或模型复审",
        }
        try:
            _write_json(decision_path, decision)
        except OSError:  # noqa: swallow（决策落盘失败不阻断收尾）
            pass
        _Q_quad_runner_aggregation._record_decision_shape(ctx, u, decision)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.check.skipped", "gate": "C4",
            "reason": "inquiry_leaf_deterministic",
            "note": "调研/设计叶子已完成本地调研，跳过 Macro-Planner 与 C4 模型"})
        return _macro_finish_unit(ctx, ctx.store.load(u.unit_id))
    if u.macro_subdivision_used:
        decision = {"subdivide": False, "reason": "本轮已使用细分预算"}
    else:
        decision = _macro_decide(ctx, u, node, decision_path, feedback)
    material, macro_evidence, brief_block, report_text, evidence_text = \
        _macro_review_material(ctx, u, node, decision)
    if decision.get("subdivide") and not u.macro_subdivision_used:
        # 确定性契约先行（与 C1 对齐）：结构非法不先付模型审查费，
        # checker 只判语义覆盖，不重复判表格完整性。
        problem = _Q_quad_runner_planning._split_children_problem(ctx, u, decision)
        if problem:
            return ctx.hooks.resolve("_macro_contract_reject")(ctx, u, feedback, problem)
        decision = _Q_quad_runner_aggregation._maybe_second_candidate(ctx, u, decision)
    if decision.get("economics"):
        # 经济学闸门已把接地信号/净值/份额分配写进 decision；重建
        # checker 材料让审查者看见确定性证据，并落盘决策记录供
        # 预测 vs 实际对账（决策账本）。
        material = _macro_material(decision, brief_block, report_text, evidence_text)
        try:
            _write_json(decision_path, decision)
        except OSError:  # noqa: swallow（决策落盘失败不阻断审查，内存决策仍有效）
            pass
    grounding = _domain_grounding_problem(ctx, u, decision)
    if grounding:
        return _grounding_reject(ctx, u, feedback, grounding)
    producer_models = [ctx.planner_model, *(u.producer_models or [])]
    verdict, passed, infra = ctx.hooks.resolve("_check")(
        ctx, u, "C4", "macro", material, _Q_quad_runner_check._primary_producer(producer_models),
        exclude_family_extra=_producer_families(producer_models),
        evidence=macro_evidence)
    if infra:
        return FlowAction.STAY.value, "C4 没跑成（infra，不烧轮数）"
    if not passed:
        return _macro_check_reject(ctx, u, decision, verdict)
    _Q_quad_runner_aggregation._record_decision_shape(ctx, u, decision)
    if decision.get("subdivide") and not u.macro_subdivision_used:
        _supersede_pending_executors(ctx, u, decision.get("children") or [])
        return ctx.hooks.resolve("_macro_spawn_children")(ctx, u, decision)
    return _macro_finish_unit(ctx, u)




_PHASE_PROGRESS = {
    "INIT": 0.0, "MICRO_PLANNING": 0.1, "EXPLORING": 0.25,
    "AGGREGATING": 0.4, "MACRO_PLANNING": 0.5, "EXECUTING": 0.65,
    "WAITING_CHILDREN": 0.8,
}


def _build_descendants(units: list) -> dict[str, list]:
    """按 parent_id 聚合子单元，供子树终态占比统计。"""
    descendants: dict[str, list] = {}
    for unit in units:
        descendants.setdefault(unit.parent_id or "", []).append(unit)
    return descendants


def _subtree_progress(descendants: dict, child) -> float | None:
    """容器子看子树终态叶子占比；叶子看阶段序位；都没有返回 None。

    封顶 0.8（阶段表最高值），未终态不冒充接近完成。
    """
    stack, total_n, terminal_n = [child], 0, 0
    seen: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur.unit_id in seen:
            continue
        seen.add(cur.unit_id)
        kids = descendants.get(cur.unit_id) or []
        if kids:
            stack.extend(kids)
        else:
            total_n += 1
            if cur.terminal:
                terminal_n += 1
    if total_n > 1:
        return terminal_n / total_n
    return _PHASE_PROGRESS.get(str(child.phase or ""))


def _build_rebalance_rows(children: list, parent_cap: float,
                          descendants: dict) -> list[dict]:
    """构造份额调剂输入行（含 token 用量与可选进度信号）。"""
    rows = []
    for child in children:
        usage = child.usage or {}
        row = {
            "unit_id": child.unit_id, "phase": child.phase,
            "control_state": child.control_state,
            "spec": dict(child.spec or {}),
            "usage_tokens": int(usage.get("tokens_in") or 0)
            + int(usage.get("tokens_out") or 0),
            "parent_cap_tokens": parent_cap,
        }
        progress = _subtree_progress(descendants, child)
        if progress is not None:
            row["progress_ratio"] = progress
        rows.append(row)
    return rows


def _rebalance_verdict(TS, rows: list[dict]) -> dict:
    """burn-rate 事前投影优先；无失衡再退回事后份额失衡判定。"""
    verdict = TS.burn_rate_rebalance(rows)
    if not verdict.get("imbalanced"):
        verdict = TS.share_imbalance(rows)
    return verdict


def _auto_rebalance_request_id(u, verdict: dict) -> str:
    """由父单元 epoch 与提议份额确定性生成幂等 request_id。"""
    import hashlib
    material = json.dumps(
        {"parent": u.unit_id, "epoch": int(u.epoch),
         "shares": verdict["proposed_shares"]},
        ensure_ascii=False, sort_keys=True)
    return "auto-rebalance-" + hashlib.sha256(
        material.encode("utf-8")).hexdigest()[:20]


def _submit_and_emit_rebalance(ctx: QuadContext, u: QuadUnit,
                               verdict: dict, rid: str) -> None:
    """走 governance 安全点队列提交调剂并立即执行，发自动调剂事件。"""
    QI.submit_governance(
        ctx.topics, ctx.topic, u.unit_id, "rebalance_shares",
        {"shares": verdict["proposed_shares"],
         "instruction": "份额失衡自动调剂（非破坏性）",
         "source": verdict.get("source") or "share_imbalance",
         "hungry": verdict.get("hungry") or []},
        request_id=rid, who="control-plane")
    results = QI.apply_pending_governance(ctx.topics, ctx.topic)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.surgery.auto_rebalance", "request_id": rid,
        "hungry": verdict.get("hungry") or [],
        "proposed_shares": verdict["proposed_shares"],
        "results": [r for r in results if r.get("request_id") == rid]})


def _emit_rebalance_error(ctx: QuadContext, u: QuadUnit, exc: Exception) -> None:
    """自动调剂失败留错误事件；留痕本身失败也不阻断等待推进。"""
    try:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.surgery.auto_rebalance_error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    except Exception:  # noqa: BLE001  # noqa: swallow（留痕失败也不阻断）
        pass


def _maybe_auto_rebalance(ctx: QuadContext, u: QuadUnit,
                          children: list) -> None:
    """份额失衡自动 rebalance（非破坏性）：饥饿子 + 可调剂来源才动。

    走 governance 安全点队列（rebalance_shares）同一执行路径，
    request_id 由份额提议+epoch 确定性生成，重复检测幂等不重提；
    无预算帽时算不出消耗比例，share_imbalance 不编造、直接返回。
    """
    try:
        from agent_stack.flow import tree_surgery as TS
        budgets = _budgets(ctx)
        root_cap = float(budgets.get("topic_max_tokens") or 0)
        if root_cap <= 0:
            return
        units = ctx.store.list()
        by_id = {x.unit_id: x for x in units}
        parent_cap = root_cap * BE.share_path(by_id, u.unit_id)
        descendants = _build_descendants(units)
        rows = _build_rebalance_rows(children, parent_cap, descendants)
        verdict = _rebalance_verdict(TS, rows)
        if not verdict.get("imbalanced"):
            return
        rid = _auto_rebalance_request_id(u, verdict)
        existing = {r.get("request_id") for r in
                    QI.list_governance(ctx.topics, ctx.topic)}
        if rid in existing:
            return
        _submit_and_emit_rebalance(ctx, u, verdict, rid)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（自动调剂失败留痕，不阻断等待推进）
        _emit_rebalance_error(ctx, u, exc)
