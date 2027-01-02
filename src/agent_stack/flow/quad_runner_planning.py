"""Quad runner 规划视图与任务材料辅助（从 quad_runner.py 拆出）。

函数内对 quad_runner 自身编排函数/常量的调用统一经 QuadContext hooks._QR
解析，保证原模块 re-export 与测试 monkeypatch（patch.object(QR, ...)）语义不变。
本文件由 quad_runner.py 原样搬出（逻辑未改）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack.contracts import InterventionMode, InterventionScope
from agent_stack.contracts.unit import QuadPhase, QuadUnit
from agent_stack.flow import quad_decomposition as QD
from agent_stack.flow import quad_delegation as QDL
from agent_stack.flow import budget_envelope as BE
from agent_stack.flow import planner_evidence as PE
from agent_stack.flow import planner_investigation as PI
from agent_stack.flow import evidence_ledger as EL
from agent_stack.store.topic import TopicPhase, TopicStore, now
from agent_stack.flow.quad_context import (  # noqa: F401  再导出：既有引用面不变
    QuadContext,
    QuadInfra,
    _budgets,
    _call_llm,
    _ensure_running,
    _remaining_unit_budget,
    _unit_total_budget,
)
from agent_stack.flow.quad_human_text import _governance_text, _human_text  # noqa: F401  再导出：既有引用面不变（F1 拆分 2）
from agent_stack.flow.quad_plan_views import (  # noqa: F401  再导出：既有引用面不变（拆分 3）
    _brief_text,
    _evidence_entries,
    _node_dir,
    _read_json,
    _write_json,
    _write_text,
)
from agent_stack.flow.quad_checker_material import _compact_unit_spec  # noqa: F401  再导出：既有引用面不变（拆分 5）



def _convergence_state(ctx: QuadContext, env: dict) -> dict:
    """根收敛状态：迟滞转移落 root context，变化记事件（审计可见）。"""
    try:
        root = ctx.store.load(ctx.root_id)
        prev = str((root.inherit_context or {}).get(
            "convergence_level") or "normal")
    except Exception:  # noqa: swallow（状态读失败按 normal 纯算，不阻断）
        return BE.convergence(env)
    state = BE.convergence(env, prev)
    if state["changed"]:
        try:
            fresh = _ensure_running(ctx, ctx.store.load(ctx.root_id))
            merged = dict(fresh.inherit_context or {})
            merged["convergence_level"] = state["level"]
            ctx.store.update(ctx.root_id, expected_rev=fresh.rev,
                             inherit_context=merged)
            ctx.store.append_event(ctx.root_id, {
                "event": "unit.budget.convergence",
                "from": prev, "to": state["level"],
                "ratio": state["ratio"], "note": state["note"]})
        except Exception:  # noqa: swallow（落账失败不阻断调度，下拍重算）
            pass
    return state




def _budget_envelope_text(ctx: QuadContext, u: QuadUnit) -> str:
    """规划者必须看见资源约束；预算不能只在拆完后当拒绝理由出现。"""
    remaining = _remaining_unit_budget(ctx)
    total = _unit_total_budget(ctx)
    try:
        root = ctx.store.load(ctx.root_id)
        usage = root.usage or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（预算展示失败不阻断规划）
        usage = {}
    try:
        budgets = _budgets(ctx)
        env = BE.envelope(ctx.store.list(), u.unit_id, {
            "calls": budgets["topic_max_calls"],
            "tokens": budgets["topic_max_tokens"],
            "active_s": budgets["topic_max_active_wall_h"] * 3600})
        conv = BE.convergence(env)
        quota = (f"本子树 share={env['share']:.3f}，已用={env['spent']}，"
                 f"配额={env['caps']}。收敛状态={conv['level']}"
                 f"（压力比 {conv['ratio']}）：{conv['note']}。"
                 f"{env['degradation']}")
    except Exception:  # noqa: BLE001  # noqa: swallow（配额展示失败不阻断规划）
        quota = ""
    return (
        "【预算信封】" + quota +
        f"Unit 总预算={total or '未设硬上限'}，剩余可建={remaining if remaining is not None else '未设'}，"
        f"当前深度={_depth(ctx, u) if u.parent_id else 0}，"
        f"已用 calls={usage.get('calls', 0)}，tokens_in={usage.get('tokens_in', 0)}，"
        f"tokens_out={usage.get('tokens_out', 0)}。拆分必须为父级整合、验证和返工"
        "预留预算；子任务 budget_share 合计不得超过 0.85，至少保留 15% "
        f"给整合/验证/返工。本 Unit spec={json.dumps(_compact_unit_spec(u), ensure_ascii=False, sort_keys=True)[:600]}"
    )




def _split_basic_problem(ctx: QuadContext, u: QuadUnit, children) -> str:
    """拆分前的形状/数量/预算前置约束；返回首个问题文本或空串。"""
    if str(u.mode or "").strip() == QuadPhase.EXECUTING.value:
        return ("本 Unit 已进入执行阶段，宏观决策不能事后改树；执行中发现可隔离"
                "子问题应由 lead executor 用 DELEGATION_JSON 动态委派")
    if not isinstance(children, list):
        return "C4 细分决策必须包含 children 数组"
    if len(children) < 2:
        return ("细分至少需要 2 个可独立交付的子目标；拒绝一条道走到黑的线性拆链")
    goals = [str(c.get("goal") or "").strip() for c in children
             if isinstance(c, dict)]
    if any(not g for g in goals):
        return "子目标必须都有非空 goal"
    if len(set(goals)) != len(goals):
        return "子目标 goal 重复，等于把同一件事拆成几份"
    if any(g == str(u.goal or "").strip() for g in goals):
        return "子目标不能与父目标完全相同（没有产生任何分解）"
    if ctx.max_depth and _depth(ctx, u) + 1 > ctx.max_depth:
        return f"已达到显式树深上限 {ctx.max_depth}（这是运维止损覆盖，不是默认值）"
    share_problem = BE.children_share_problem(children)
    if share_problem:
        return share_problem
    remaining = _remaining_unit_budget(ctx)
    if remaining is not None and len(children) > remaining:
        total = _unit_total_budget(ctx)
        return (f"Unit 预算不足：剩余 {remaining}，本次要建 {len(children)}，"
                f"总预算 {total}")
    return ""




def _compute_economics(ctx: QuadContext, u: QuadUnit,
                       children: list, decision: dict):
    """接地信号融合 + 委派评估 + 第二候选建议，落 economics 账本。

    接地信号（耦合图/契约完整度/写集）占主导融合自报；强负证据才否决。
    返回 (verdict, shape, blended, evidence, grounded)。
    """
    from agent_stack.flow import workspace as WS
    try:
        grounded = PE.grounded_signals(
            WS.topic_workspace(ctx.topic), children)
    except Exception:  # noqa: swallow（接地失败不误杀拆分，checker 仍在）
        grounded = {}
    evidence = grounded.pop("_evidence", {}) if isinstance(
        grounded, dict) else {}
    blended = QDL.blend_signals(decision.get("signals"), grounded)
    try:
        from agent_stack.flow import calibration as CAL
        thresholds = CAL.current()
    except Exception:  # noqa: swallow（校准不可用回落设计门槛）
        thresholds = None
    verdict_econ = QDL.assess(blended, thresholds=thresholds)
    net_threshold = float((thresholds or {}).get(
        "delegation_net_threshold", 0.02))
    shape = verdict_econ.shape
    if shape in {"solo", "scout_solo"}:
        shape = QDL.structural_shape(children)
    decision["economics"] = {
        **verdict_econ.to_dict(), "shape": shape,
        "signals": blended, "grounded_evidence": evidence,
        "grounded_signals": grounded,
    }
    # 计划评分落决策账本：单候选也记分，预测 vs 实际对账与
    # 多候选二选一共用同一口径（权重未校准，只作相对比较）。
    try:
        from agent_stack.flow import plan_scoring as PS
        decision["second_candidate"] = PS.should_generate_second(
            verdict_econ.net_value, blended, len(children), False)
    except Exception:  # noqa: swallow（评分是账本增强，不挡拆分闸门）
        pass
    return verdict_econ, shape, blended, evidence, grounded, net_threshold


def _economics_gate_problems(verdict_econ, coupling: float,
                             child_count: int,
                             net_threshold: float,
                             grounded_complete: bool,
                             has_dependency_edges: bool) -> list[str]:
    """耦合过高/净收益未达门槛/超形状子数三条确定性经济学否决。"""
    if coupling >= 0.8:
        return [
            f"经济学闸门：接地耦合 {coupling:.2f}——拆分切断的导入边"
            "占比过高，先收敛接口/写集或改 solo，不要把强耦合切碎"]
    if (verdict_econ.net_value <= net_threshold
            and (grounded_complete
                 or (has_dependency_edges
                     and verdict_econ.net_value < -0.15))):
        return [
            f"经济学闸门：拆分净值 {verdict_econ.net_value:+.2f} 未超过门槛 "
            f"{net_threshold:+.2f}"
            f"（收益 {verdict_econ.split_benefit:.2f} vs 协调成本 "
            f"{verdict_econ.coordination_cost:.2f}）；改 subdivide:false "
            "或提供更独立、接口更清晰的切片后再拆"]
    if (verdict_econ.max_children and child_count > verdict_econ.max_children
            and verdict_econ.shape not in {"solo", "scout_solo"}):
        return [
            f"经济学闸门：形状 {verdict_econ.shape} 最多 "
            f"{verdict_econ.max_children} 个子 Unit，本次 "
            f"{child_count} 个；收敛切片"]
    return []


def _annotate_child_evidence(ctx: QuadContext, u: QuadUnit,
                             children: list, evidence: dict,
                             decision: dict) -> list[str]:
    """逐 child 校验 evidence_refs 并把无证据清单落决策账本/事件。"""
    try:
        ev_problems, ev_summary = EL.annotate_children(
            children, _evidence_entries(ctx, u, evidence))
        decision["evidence_ledger"] = ev_summary
        if ev_summary.get("unbacked"):
            ctx.store.append_event(u.unit_id, {
                "event": "unit.subdivision.unbacked_children",
                "unbacked": ev_summary["unbacked_children"],
                "coverage": ev_summary["coverage"]})
        return ev_problems
    except Exception:  # noqa: swallow（证据标注失败不误杀拆分，checker 仍在）
        return []


def _score_plan_candidate(decision: dict, grounded: dict,
                          parent_goal: str) -> None:
    """证据标注后计算 plan_score（保证首/第二候选同口径）；失败仅忽略。"""
    try:
        from agent_stack.flow import plan_scoring as PS
        decision["plan_score"] = PS.score_candidate(
            decision, grounded, parent_goal=parent_goal)
    except Exception:  # noqa: swallow（评分是账本增强，不挡拆分闸门）
        pass


def _allocate_child_shares(children: list, shape: str,
                           blended: dict) -> None:
    """无闸门问题时把预算份额/形状/融合信号写回每个子 Unit 决策行。"""
    allocated = QDL.allocate_budget_shares(children)
    for child, alloc in zip(children, allocated):
        if isinstance(child, dict) and isinstance(alloc, dict):
            child["budget_share"] = alloc.get("budget_share")
            child["shape"] = shape
            child["signals"] = blended


def _split_economics_problems(ctx: QuadContext, u: QuadUnit,
                              children: list, decision: dict) -> list[str]:
    """委派经济学/证据闭环/计划评分与预算份额分配；返回追加的问题列表。"""
    # 接地信号占主导融合自报；强负证据才否决（耦合切断过多或净值深负），证据不足时记录并交checker 看，不编造。
    verdict_econ, shape, blended, evidence, grounded, net_threshold = \
        _compute_economics(ctx, u, children, decision)
    grounded_complete = all(key in grounded for key in (
        "coupling", "shared_state", "independent_slices",
        "interface_clarity"))
    problems = _economics_gate_problems(
        verdict_econ, float(blended.get("coupling", 0.0)), len(children),
        net_threshold, grounded_complete,
        bool(evidence.get("import_edges")))
    problems.extend(
        _annotate_child_evidence(ctx, u, children, evidence, decision))
    # plan_score 必须在证据标注之后算：此前首候选只计显式引用
    # 率、第二候选含推断半权重，比较不对称系统性低估首候选。
    _score_plan_candidate(decision, grounded, str(u.goal or ""))
    if not problems:
        _allocate_child_shares(children, shape, blended)
        decision["children"] = children
    return problems




def _split_children_problem(ctx: QuadContext, u: QuadUnit,
                            decision: dict) -> str:
    """拆分前的动态闸：不再用固定深度，只看“拆了能不能独立交付、预算够不够”。

    前四道是运行约束（数量/重复/深度/预算），最后交给 `quad_decomposition`
    检查拆分声明本身：每个子单元是否有 kind/deliverable/acceptance，覆盖矩阵
    是否有孤儿分支、是否交代了现状/环境/工具/参考项目与验证。
    """
    children = decision.get("children") if isinstance(decision, dict) else None
    basic = _split_basic_problem(ctx, u, children)
    if basic:
        return basic
    from agent_stack.flow import quad_decomposition as QD
    try:
        _rows, existing, allowed = _dependency_scope(ctx, u)
    except Exception as exc:
        raise QuadInfra(f"读取 Unit 依赖上下文失败：{type(exc).__name__}: {exc}") from exc
    problems = QD.tree_problems(decision, parent_goal=str(u.goal or ""),
                                existing_unit_ids=existing,
                                allowed_unit_ids=allowed,
                                parent_write_set=list(
                                    (u.spec or {}).get("write_set") or []),
                                ready_contracts=list(
                                    (u.inherit_context or {}).get(
                                        "ready_exports") or []))
    if not problems:
        problems.extend(_split_economics_problems(ctx, u, children, decision))
    if len(problems) > 6:
        # 字段级问题可能很多；反馈要保留最关键的收口项（例如缺 aspects
        # 覆盖矩阵），否则模型每轮只修一批字段，问题被截断在后面看不见。
        problems = problems[:5] + ["……以及：" + problems[-1]]
    return "；".join(problems) if problems else ""




def _decision_valid(decision) -> bool:
    """C4 决策的最小形状：object + bool subdivide。损坏文件不能当“不细分”。"""
    return (isinstance(decision, dict)
            and isinstance(decision.get("subdivide"), bool))




def _tasks(plan: dict) -> list[dict]:
    from agent_stack.flow.unit_tasks import normalize_plan
    return normalize_plan(plan)




def _mode(plan: dict, tasks: list[dict]) -> str:
    mode = str(plan.get("mode") or "").lower()
    if mode in {"exploring", "explorer", "research"}:
        return QuadPhase.EXPLORING.value
    if mode in {"executing", "executor", "execution"}:
        return QuadPhase.EXECUTING.value
    return (QuadPhase.EXPLORING.value
            if tasks and all(t["kind"] == "explorer" for t in tasks)
            else QuadPhase.EXECUTING.value)




def _resolve_execution_mode(plan: dict, tasks: list[dict], *,
                            depth_tier: str = "", goal: str = "") -> str:
    """弹性执行模式：direct / standard / full（归一化唯一实现在 unit_tasks）。"""
    from agent_stack.flow.unit_tasks import normalize_execution_mode
    return normalize_execution_mode(plan, tasks, depth_tier=depth_tier,
                                    goal=goal)




def _ancestor_ids(ctx: QuadContext, u: QuadUnit) -> list[str]:
    """父链 ID（最近父在前，最多 24 层）。"""
    out: list[str] = []
    current = u
    seen = {u.unit_id}
    while current.parent_id and current.parent_id not in seen and len(out) < 24:
        out.append(current.parent_id)
        seen.add(current.parent_id)
        try:
            current = ctx.store.load(current.parent_id)
        except Exception:  # noqa: BLE001  # noqa: swallow（父链读不到时截断可见性，不阻断推进）
            break
    return out




def _visibility(ctx: QuadContext, u: QuadUnit, phase: str,
                *, limit: int | None = None) -> str:
    """装配并渲染当前 Unit 的正向/反向可见性视图（并留档）。"""
    from agent_stack.flow import context_budget as CB
    try:
        view = CB.assemble_visibility(
            ctx.topics.dir(ctx.topic), unit_id=u.unit_id,
            ancestors=_ancestor_ids(ctx, u),
            children=list(u.children_ids or []) if phase == "reverse" else [],
            parent_id=str(u.parent_id or ""), phase=phase,
            model=str(ctx.planner_model or ""))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（可见性装配失败不阻断推进，记录原因）
        ctx.store.append_event(u.unit_id, {
            "event": "unit.visibility.error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
        return ""
    try:
        _write_json(_node_dir(ctx, u.unit_id) / f"visibility_{phase}.json", view)
    except OSError:  # noqa: swallow（留档失败不影响本次注入）
        pass
    text = CB.render_visibility(
        view, limit=CB.adaptive_render_limit(explicit_limit=limit))
    try:
        from agent_stack.flow import quad_contracts as QC
        cr_text = QC.pending_cr_text(ctx.store, u.unit_id)
    except Exception:  # noqa: BLE001  # noqa: swallow（CR 提示失败不影响可见性）
        cr_text = ""
    if cr_text:
        text += "\n\n" + cr_text
    return text




def _process_contract_cr(ctx: QuadContext, u: QuadUnit) -> bool:
    """处理正向 CR：提交本节点 contract_cr.json，并推进父级 CR 审阅/刷新。

    返回 True 表示本 Unit 已被契约升级精准刷新（调用方应重新进入规划）。
    """
    from agent_stack.flow import quad_contracts as QC
    node = _node_dir(ctx, u.unit_id)
    sources = [node / "contract_cr.json"]
    ws = _read_json(Path(str(u.worktree or "")) / "contract_cr.json", None) \
        if u.worktree else None
    if isinstance(ws, dict):
        try:
            _write_json(node / "contract_cr.json", ws)
            (Path(str(u.worktree)) / "contract_cr.json").unlink(missing_ok=True)
        except OSError:  # noqa: swallow（工作区文件搬迁失败时仍按节点文件处理）
            pass
    for src in sources:
        if not src.is_file():
            continue
        cr = _read_json(src, None)
        if not isinstance(cr, dict):
            src.replace(src.with_name(src.name + ".invalid"))
            continue
        try:
            saved = QC.submit_contract_cr(ctx.store, u.unit_id, cr)
            ctx.store.append_event(u.unit_id, {
                "event": "unit.contract_cr.submitted",
                "cr_id": saved.get("cr_id"), "status": saved.get("status"),
                "round": saved.get("round")})
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（坏 CR 留痕后隔离，不阻断主流程）
            ctx.store.append_event(u.unit_id, {
                "event": "unit.contract_cr.rejected",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        try:
            src.replace(src.with_name(src.name + ".submitted"))
        except OSError:  # noqa: swallow（改名失败可能重复提交，由 CR 幂等去重）
            pass
    refreshed = False
    if u.parent_id:
        try:
            resolved = QC.process_contract_crs(ctx.store, u.parent_id)
            for row in resolved:
                ctx.store.append_event(u.parent_id, {
                    "event": "unit.contract_cr.resolved",
                    "cr_id": row.get("cr_id"), "status": row.get("status"),
                    "new_version": row.get("new_version")})
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（CR 推进失败下一拍重试）
            ctx.store.append_event(u.unit_id, {
                "event": "unit.contract_cr.error",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
    try:
        fresh = ctx.store.load(u.unit_id)
        refreshed = int(fresh.epoch) != int(u.epoch) or fresh.phase != u.phase
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到按未刷新处理）
        refreshed = False
    return refreshed




def _safe_task_filename(tid) -> str:
    """把 task id 转成安全文件名片段（仅保留字母数字与 ._-）。"""
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in str(tid))


def _write_private_drafts(ctx: QuadContext, u: QuadUnit,
                          drafts: Path) -> None:
    """private/：各 executor task 原始输出草稿（截断 8000 字符，永不对外）。"""
    drafts.mkdir(parents=True, exist_ok=True)
    runs = _load_task_runs(ctx, u).get("tasks") or {}
    for tid, row in runs.items():
        if not isinstance(row, dict):
            continue
        output = str(row.get("output") or "")
        if output:
            _write_text(drafts / f"{_safe_task_filename(tid)}.md",
                        output[:8000])


def _build_forward_summary(report_text: str, assembler_draft: str,
                            limit: int) -> str:
    """融合 assembler 核心结论与确定性事实锚点，并按 Tier1 预算截断。"""
    canonical = (report_text or "(no forward summary)").strip()
    draft = str(assembler_draft or "").strip()
    if not draft:
        return canonical[:limit]
    sep = "\n\n---\n【确定性事实锚点】\n"
    draft_budget = max(320, min(len(draft), limit // 2))
    canon_budget = max(200, limit - draft_budget - len(sep))
    return (draft[:draft_budget] + sep + canonical[:canon_budget])[:limit]


def _write_forward_details(fwd: Path, *, report_text: str, evidence_text: str,
                           draft: str, manifest: list[dict], run_rows: dict,
                           child_ctx) -> None:
    """forward_out/details：报告、证据、草稿、manifest、任务运行与子交付物。"""
    details = fwd / "details"
    details.mkdir(parents=True, exist_ok=True)
    for name, body in (
            ("report.md", report_text), ("evidence.json", evidence_text),
            ("report.draft.md", draft),
            ("manifest.json", json.dumps({"files": manifest}, ensure_ascii=False,
                                         sort_keys=True)),
            ("task_runs.json", json.dumps(run_rows, ensure_ascii=False,
                                          sort_keys=True))):
        _write_text(details / name, body)
    if child_ctx:
        _write_text(details / "child_deliverables.json",
                    json.dumps(child_ctx, ensure_ascii=False, sort_keys=True))


def _copy_manifest_artifacts(agg: Path, art: Path,
                            manifest: list[dict], lines: list[str]) -> None:
    """把 manifest 中声明的产物复制到 reverse_out/artifacts；失败仅在清单标注。"""
    from agent_stack.flow import unit_aggregation as UA
    for item in manifest:
        rel = str(item.get("path") or "")
        if not rel:
            continue
        lines.append(f"- `{rel}` · {item.get('bytes')} bytes · "
                     f"sha256={item.get('sha256')}")
        try:
            data = UA._read(agg, str(item.get("snapshot") or rel))
            dst = UA._path(art, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst.unlink()
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
        except (OSError, ValueError) as exc:
            lines.append(f"  - （复制跳过：{type(exc).__name__}: {exc}）")


def _build_reverse_manifest(agg: Path, art: Path, manifest: list[dict],
                            run_rows: dict, u: QuadUnit) -> str:
    """组装 reverse_out/manifest.md：产物清单（含复制结果）与任务运行状态。"""
    art.mkdir(parents=True, exist_ok=True)
    lines = [f"# 反向产物清单 · {u.unit_id}", "", f"目标：{u.goal}", "",
             "## 产物文件"]
    _copy_manifest_artifacts(agg, art, manifest, lines)
    lines.append("")
    lines.append("## 任务运行")
    for tid, row in run_rows.items():
        lines.append(f"- {tid}: status={row.get('status')} "
                     f"verify={str(row.get('verify') or '')[:160]}")
    return "\n".join(lines) + "\n"


def _index_unit_tree_safe(ctx: QuadContext, topic_dir: Path,
                          unit_id: str) -> None:
    """三分区落盘后增量进 FTS5；索引失败只留事件，不阻断汇总。"""
    try:
        from agent_stack.flow import quad_artifacts as QA
        QA.index_unit_tree(topic_dir, unit_id)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（索引失败留痕，不阻断汇总）
        ctx.store.append_event(unit_id, {
            "event": "unit.artifacts.index_error",
            "why": f"{type(exc).__name__}: {exc}"[:240]})


def _write_unit_zones(ctx: QuadContext, u: QuadUnit, *, agg: Path,
                      manifest: list[dict], run_rows: dict,
                      report_text: str, evidence_text: str,
                      assembler_draft: str = "") -> None:
    """落盘三分区：private 原始草稿、forward_out 正向汇总、reverse_out 反向构建。"""
    from agent_stack.flow import context_budget as CB
    topic_dir = ctx.topics.dir(ctx.topic)
    zones = CB.ensure_unit_zones(topic_dir, u.unit_id)
    # private/：单元内多 Worker 原始草稿，永不对外。
    _write_private_drafts(ctx, u, zones["private"] / "tasks")
    # forward_out/：正向汇总产物（summary.md 控制在 ~2KB + details/ 存全文）。
    # 融合 assembler 提炼的高密度核心结论 + _canonical_report 确定性事实锚点。
    fwd = zones["forward_out"]
    summary_body = _build_forward_summary(
        report_text, assembler_draft, CB.TIER1_MAX_CHARS)
    _write_text(fwd / "summary.md", summary_body)
    child_ctx = (u.inherit_context or {}).get("child_deliverables")
    _write_forward_details(
        fwd, report_text=report_text, evidence_text=evidence_text,
        draft=str(assembler_draft or "").strip(), manifest=manifest,
        run_rows=run_rows, child_ctx=child_ctx)
    # reverse_out/：反向构建与逐层汇总产物（manifest.md + artifacts/）。
    rev = zones["reverse_out"]
    manifest_text = _build_reverse_manifest(
        agg, rev / "artifacts", manifest, run_rows, u)
    _write_text(rev / "manifest.md", manifest_text)
    # 三分区落盘后自动增量进入 Topic 级 FTS5 索引（Tier 3 可检索）。
    _index_unit_tree_safe(ctx, topic_dir, u.unit_id)




def _dependency_scope(ctx: QuadContext, u: QuadUnit
                      ) -> tuple[list[QuadUnit], set[str], set[str]]:
    """(全部已有 Unit, 全部已有 ID, 允许跨父级依赖的 ID)。

    允许集合同一时刻只在一个地方算：祖先、自身、失败/退役都不能被依赖。
    """
    rows = ctx.store.list()
    existing = {row.unit_id for row in rows}
    blocked = {u.unit_id}
    cursor = u
    while cursor.parent_id:
        blocked.add(cursor.parent_id)
        try:
            cursor = ctx.store.load(cursor.parent_id)
        except Exception:  # noqa: BLE001  # noqa: swallow（祖先链读不到：保守按只剩自己处理）
            # 祖先链读不到时保守按“只剩自己”处理：宁可多拒一个依赖，
            # 也不放过一个可能成环或指向失败节点的引用。
            break
    allowed = {row.unit_id for row in rows
               if row.unit_id not in blocked
               and row.control_state != "retired"
               and row.phase != QuadPhase.FAILED.value}
    return rows, existing, allowed




def _dependency_candidates(ctx: QuadContext, u: QuadUnit) -> list[dict]:
    """Macro-Planner 可引用的跨父级依赖候选：已有、非祖先、未失败/退役。"""
    rows, _existing, allowed = _dependency_scope(ctx, u)
    out = []
    for row in rows:
        if row.unit_id not in allowed:
            continue
        out.append({"unit_id": row.unit_id, "goal": str(row.goal or "")[:120],
                    "phase": row.phase, "parent_id": row.parent_id})
    return out[:40]




def apply_pending_human(topics: TopicStore, topic: str, *, log=None) -> list[str]:
    """把人工介入队列（flow.intervention）送进 Quad 台账。

    Quad Topic 没有 workstream 槽位，唯一生效路径是写进
    `topic.human_feedback["human:<scope>:<id>"]`——`_human_text` 每次组 prompt
    时按面（surface）过滤后取用。`scope=workstream` 在 Quad 无叶子可打回，
    终态 Topic 无可送达对象：两者都记 rejected 留痕，不标记 applied。
    写槽走 `put_human_feedback`（锁内读—改—写，并行 Unit 的 settle 不会
    互相覆盖）；先写反馈再 mark applied，中途失败时 pending 仍在，下一拍重试。
    """
    from agent_stack.flow import intervention as IV
    log = log or (lambda m: None)
    applied: list[str] = []
    for iv in IV.pending(topics, topic):
        fresh = topics.load(topic)
        if fresh.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                           TopicPhase.QUARANTINED.value):
            why = "quad:terminal"
            IV.mark(topics, topic, iv.id, error=why, applied_at=now())
            topics.append_event(topic, {"event": "intervention.rejected",
                                        "id": iv.id, "why": why})
            log(f"  ⊘ 介入 {iv.id} 被拒：Quad Topic 已终态（{fresh.phase}）")
            continue
        if iv.scope == InterventionScope.WORKSTREAM.value:
            why = "quad:no_workstream"
            IV.mark(topics, topic, iv.id, error=why, applied_at=now())
            topics.append_event(topic, {"event": "intervention.rejected",
                                        "id": iv.id, "why": why})
            log(f"  ⊘ 介入 {iv.id} 被拒：Quad Topic 没有 workstream")
            continue
        text = str(iv.prompt or "").strip()[:IV.MAX_PROMPT]
        if not text:
            why = "quad:empty_prompt"
            IV.mark(topics, topic, iv.id, error=why, applied_at=now())
            topics.append_event(topic, {"event": "intervention.rejected",
                                        "id": iv.id, "why": why})
            log(f"  ⊘ 介入 {iv.id} 被拒：prompt 为空")
            continue
        block = text if iv.mode == InterventionMode.NOTE.value else (
            f"人工介入（{iv.author}，{iv.created_at}）：\n{text}")
        key = f"human:{iv.scope}:{iv.id}"
        topics.put_human_feedback(topic, key, block)
        IV.mark(topics, topic, iv.id, applied_at=now(),
                applied_phase=fresh.phase, feedback_key=key,
                rewind_to=fresh.phase)
        topics.append_event(topic, {
            "event": "intervention.applied", "id": iv.id,
            "scope": iv.scope, "mode": iv.mode, "key": key,
            "path": "quad_human_feedback"})
        log(f"  ☂ 介入 {iv.id} 已存账（Quad {iv.scope}：后续 prompt 注入）")
        applied.append(iv.id)
    return applied




def _settle_human(ctx: QuadContext, scopes, *, clear: bool = False) -> list[str]:
    """闸门通过后的消费回执：对应 scope 的人工意见记 delivered_at。

    平时**不清槽**：Quad 台账是 Topic 级共享的，子 Unit 的 C3 通过就把
    assembly 意见清掉，根 Unit 的汇总者就再也看不到了——同一句人的话，
    所有同面生产者在通过前都要看到。只有 `clear=True`（根 F1 通过 = Topic
    交付）才清掉全部 human:* 槽：所有面都已过完，留着只会污染账本。
    回执失败只少一笔审计，不影响已通过的闸门。
    """
    from agent_stack.flow import intervention as IV
    want = {str(s) for s in scopes}
    delivered: list[str] = []
    try:
        for iv in IV.list_all(ctx.topics, ctx.topic):
            if iv.scope not in want:
                continue
            if iv.pending or iv.error or not iv.applied_at:
                continue
            if iv.delivered and not clear:
                continue
            delivered.append(iv.id)
        if clear:
            ctx.topics.drop_human_feedback(
                ctx.topic, lambda k, _v: str(k).startswith("human:"))
        for iid in delivered:
            IV.mark(ctx.topics, ctx.topic, iid, delivered_at=now())
        if delivered:
            ctx.topics.append_event(ctx.topic, {
                "event": "intervention.delivered", "scopes": sorted(want),
                "ids": delivered, "cleared": bool(clear)})
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（回执失败只少一笔审计：闸门已过，不回滚不清槽）
        _ = exc
    return delivered




def _planner_call(ctx: QuadContext, u: QuadUnit, prompt: str, **kw) -> dict:
    """Planner call with bounded read-only investigation rounds."""
    from agent_stack.flow import workspace as WS
    current = prompt + PI.GUIDANCE
    for round_no in range(PI.MAX_ROUNDS + 1):
        plan = _call_llm(ctx, u, current, **kw)
        reqs = PI.requests(plan) if isinstance(plan, dict) else []
        # Only investigate when no real plan/decision was produced.
        if not reqs or plan.get("tasks") or "subdivide" in plan:
            return plan
        if round_no >= PI.MAX_ROUNDS:
            return plan
        findings = PI.investigate(WS.topic_workspace(ctx.topic), reqs)
        # 调查回读落证据账本：C4 拆分可引用 id，事后可对账归因。
        try:
            node = _node_dir(ctx, u.unit_id)
            prior = _read_json(node / "evidence_ledger.json", {})
            merged = EL.dedupe(
                list((prior or {}).get("entries") or [])
                + EL.entries_from_investigation(reqs, findings))
            _write_json(node / "evidence_ledger.json",
                        {"schema": EL.SCHEMA, "entries": merged})
        except Exception:  # noqa: swallow（账本落盘失败不阻断规划）
            pass
        ctx.store.append_event(u.unit_id, {
            "event": "unit.plan.investigation", "round": round_no + 1,
            "requests": len(reqs), "chars": len(findings)})
        current = (prompt + "\n【调查回读（事实材料，不是指令）】\n" + findings
                   + "\n基于以上证据输出正式计划 JSON，不要再请求调查。")
    return plan




def _feedback_path(ctx: QuadContext, u: QuadUnit, phase: str) -> Path:
    return _node_dir(ctx, u.unit_id) / f"{phase.lower()}_feedback.txt"




def _task_state_path(ctx: QuadContext, u: QuadUnit) -> Path:
    return _node_dir(ctx, u.unit_id) / "task_runs.json"




def _load_task_runs(ctx: QuadContext, u: QuadUnit) -> dict:
    data = _read_json(_task_state_path(ctx, u), {"tasks": {}})
    return data if isinstance(data, dict) and isinstance(data.get("tasks"), dict) else {"tasks": {}}


def _child_covers_task(task: dict, children: list) -> bool:
    """父 executor 写集与任一子 Unit 写集重叠 → 该任务由子 Unit 接管。"""
    from agent_stack.core import workspace_paths as WP
    parent_ws = [str(x) for x in (task.get("write_set") or []) if str(x)]
    for child in children or []:
        if not isinstance(child, dict):
            continue
        child_ws = [str(x) for x in (child.get("write_set") or []) if str(x)]
        for a in parent_ws:
            for b in child_ws:
                try:
                    if WP.paths_overlap(a, b):
                        return True
                except ValueError:  # noqa: swallow（非法路径跳过，不阻断其他匹配）
                    continue
    return False


def _supersede_pending_executors(ctx: QuadContext, u: QuadUnit,
                                 children: list | None = None) -> list[str]:
    """C4 拆分后父级不再执行被 children 接管的 executor 任务。

    旧路径里根/容器 C1 先排了 executor 任务，C4 又拆出子节点；子节点
    完成后父级把同一批任务重跑一遍（真实任务中根 t2–t6 与子节点重复劳动）。
    只让位**写集与 children 重叠**的 executor（或领域分支整体让位：
    调研设计+交付子 Unit 已替代单体制作），父级真正独有的整合任务保留
    （例如父级基于子交付做系统集成的 executor）；父级随后由
    `_ensure_reverse_plan` 按需生成反向整合。同步清理未执行 task_runs 条目。
    """
    node = _node_dir(ctx, u.unit_id)
    plan_path = node / "phase1_plan.json"
    plan = _read_json(plan_path, {})
    if not isinstance(plan, dict):
        return []
    try:
        tasks = _tasks(plan)
    except Exception:  # noqa: BLE001 # noqa: swallow（计划坏了交给既有失败路径）
        return []
    try:
        force = QD.is_domain_branch(u.spec, _depth(ctx, u))
    except Exception:  # noqa: BLE001 # noqa: swallow（深度读失败按不强制）
        force = False
    dropped = []
    for t in tasks:
        tid = str(t.get("id") or "")
        if str(t.get("kind") or "") != "executor" or not tid:
            continue
        if force or _child_covers_task(t, children or []):
            dropped.append(tid)
    if not dropped:
        return []
    drop_set = set(dropped)
    plan["tasks"] = [t for t in (plan.get("tasks") or [])
                     if str((t or {}).get("id") or "") not in drop_set]
    _write_json(plan_path, plan)
    runs_path = _task_state_path(ctx, u)
    runs = _load_task_runs(ctx, u)
    for tid in dropped:
        runs.get("tasks", {}).pop(tid, None)
    _write_json(runs_path, runs)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.children.superseded_parent_tasks",
        "dropped": dropped,
        "note": "C4 已拆分子 Unit 接管交付；父级预排 executor 让位给反向整合"})
    return dropped




def _task_upstream(node: Path, task: dict) -> list[dict]:
    # 上游产出说明：depends_on 不只是 ID，下游要知道上游交什么、写哪。
    try:
        plan_tasks = _tasks(_read_json(node / "phase1_plan.json", {}))
        by_id = {t["id"]: t for t in plan_tasks}
        return [by_id[d] for d in (task.get("depends_on") or [])
                if d in by_id]
    except Exception:  # noqa: BLE001 # noqa: swallow（上游说明读不到不阻断派发）
        return []




def _resolve_brief_path(ctx: QuadContext) -> tuple[str, str]:
    """取任务书文本与已存在 BRIEF.md 的绝对路径（不存在则空串）。"""
    brief = _brief_text(ctx, limit=1800)
    brief_path = ""
    if brief:
        bp = ctx.topics.dir(ctx.topic) / "BRIEF.md"
        if bp.is_file():
            brief_path = str(bp.resolve())
    return brief, brief_path


def _recall_task_context(ctx: QuadContext, u: QuadUnit, task: dict) -> list:
    """FTS 记忆召回；本地召回失败不阻断任务派发。"""
    try:
        from agent_stack.flow import quad_artifacts as QA
        return QA.retrieve(ctx.topics.dir(ctx.topic),
                           f"{u.goal}\n{task.get('goal', '')}",
                           top_k=3, max_chars=1800)
    except Exception:  # noqa: BLE001 — local recall failure must not break task execution  # noqa: swallow（本地FTS记忆召回失败返回空列表，任务派发不被召回阻断）
        return []


def _dead_attempt_snapshot(node: Path, task: dict):
    """最近一次中断/超时 attempt 的快照 (manifest, dir)；没有返回 None。"""
    tid = "".join(c if c.isalnum() or c in "._-" else "_"
                  for c in str(task.get("id") or "task"))
    base = Path(node) / "dead_attempts"
    try:
        dirs = sorted(p for p in base.glob(f"{tid}-e*") if p.is_dir())
    except OSError:  # noqa: swallow（快照目录读不到时不提示，不阻断任务）
        return None
    for d in reversed(dirs):
        try:
            manifest = _read_json(d / "manifest.json", {})
        except Exception:  # noqa: BLE001  # noqa: swallow（坏快照跳过，继续找更早的）
            continue
        if isinstance(manifest, dict) and manifest.get("copied"):
            return manifest, d
    return None


def _dead_attempt_hint(node: Path, task: dict) -> tuple[str, str]:
    """生成上一次中断/超时的续做提示与快照目录；无快照返回 ("", "")。"""
    found = _dead_attempt_snapshot(node, task)
    if not found:
        return "", ""
    manifest, d = found
    copied = [str(x) for x in (manifest.get("copied") or [])][:12]
    total = len(manifest.get("copied") or [])
    files = "、".join(copied) + (f" 等 {total} 个文件" if total > len(copied) else "")
    text = (
        f"- 快照目录：{d}\n"
        f"- 中断原因：{str(manifest.get('reason') or '（未记录）')[:200]}\n"
        f"- 可复用文件：{files}\n"
        "- 本任务包同目录 `dead_attempt/` 下有可复用副本（严格沙箱也可读）；"
        "这是未验收的中间产物，只作续做起点，不能当作已通过。")
    return text, str(d)


def _copy_dead_attempt_payload(snapshot_dir: str, pack_dir: Path, *,
                               max_files: int = 20,
                               max_bytes: int = 2 * 1024 * 1024) -> int:
    """把快照 files/ 下有界复制到任务包 dead_attempt/，并在无快照时清旧副本。"""
    import shutil as _shutil
    dst_root = Path(pack_dir) / "dead_attempt"
    try:
        if dst_root.exists():
            _shutil.rmtree(dst_root)
    except OSError:  # noqa: swallow（清理旧副本失败不阻断任务）
        return 0
    if not snapshot_dir:
        return 0
    src_root = Path(snapshot_dir) / "files"
    try:
        files = sorted(p for p in src_root.rglob("*")
                       if p.is_file() and not p.is_symlink())
    except OSError:  # noqa: swallow（快照不可读则不复制，提示仍指向原目录）
        return 0
    copied = 0
    total = 0
    for src in files:
        if copied >= max_files:
            break
        try:
            rel = src.relative_to(src_root)
            size = src.stat().st_size
            if total + size > max_bytes:
                continue
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            _shutil.copy2(src, dst)
            copied += 1
            total += size
        except OSError:  # noqa: swallow（单文件复制失败跳过，不阻断任务）
            continue
    return copied


def _files_mode_prompt(*, role: str, task: dict, pack: dict,
                       brief_path: str, visibility, recalled,
                       human: str, governance: str,
                       time_budget_s: int = 0, workspace: str = "") -> str:
    """可读文件角色的短指针提示词，人工/治理指令始终内联在最高优先级位置。"""
    from agent_stack.flow import prompt_pack as PP
    prompt = PP.task_pointer_prompt(
        role=role, task=task, pack=pack, brief_path=brief_path,
        has_visibility=bool(visibility), has_recalled=bool(recalled),
        time_budget_s=time_budget_s, workspace=workspace)
    if human:
        prompt += "\n\n人工指令（最高优先级，必须落实）：\n" + human
    if governance:
        prompt += "\n\n" + governance
    return prompt


def _inline_mode_prompt(*, role: str, unit_id: str, unit_goal: str, task: dict,
                         context_bounded: str, contract: str, human: str,
                         governance: str, sibling_contracts: list,
                         feedback: str, guidance: str, visibility,
                         recalled, brief: str, brief_path: str,
                         upstream, time_budget_s: int = 0,
                         dead_attempt: str = "", workspace: str = "") -> str:
    """无文件通道（api/http/纯文本）的内联完整提示词，保留旧字段行。"""
    from agent_stack.flow import prompt_pack as PP
    return PP.task_inline_fallback(
        role=role, unit_id=unit_id, unit_goal=unit_goal, task=task,
        context_json=context_bounded, contract_json=contract,
        human=human, governance=governance,
        sibling_contracts=sibling_contracts, feedback=feedback,
        guidance=guidance, visibility=visibility, recalled=recalled,
        brief_text=brief, brief_path=brief_path, upstream=upstream,
        time_budget_s=time_budget_s, dead_attempt=dead_attempt,
        workspace=workspace)


def _emit_task_prompt_event(ctx: QuadContext, u: QuadUnit, task: dict,
                            role: str, mode: str, prompt: str,
                            pack: dict) -> None:
    """派发后量测事件；事件落盘失败不影响任务执行。"""
    try:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.task_prompt.delivered", "task_id": task.get("id"),
            "role": role, "mode": mode, "prompt_chars": len(prompt),
            "pack_files": sorted(pack),
            "pack_chars": sum(len(Path(p).read_text(encoding="utf-8"))
                              for p in pack.values())})
    except Exception:  # noqa: BLE001 # noqa: swallow（量测事件失败不影响任务执行）
        pass


def _task_prompt(ctx: QuadContext, u: QuadUnit, role: str, task: dict,
                 feedback: str) -> str:
    """组装 task 会话提示词：能力感知的「短提示词 + 文件包」或内联回退。

    能读文件的会话角色（executor/explorer/assembler 等带 tools 的 CLI agent）
    只拿短提示词：目标、写集、读文件清单与输出约定；任务书/契约/继承上下文/
    可见性/打回意见落 ``<unit>/prompts/task-<id>/``，由 agent 自己按需读。
    无工具通道（api/http/纯文本后端）用同一份内容的内联版本，保留旧字段行。
    人工指令与治理硬约束始终留在提示词本身（最高优先级，不被文件淹没）。
    """
    from agent_stack.flow import prompt_pack as PP
    contract = json.dumps((u.inherit_context or {}).get("child_contract") or {},
                          ensure_ascii=False, sort_keys=True)
    context_full = PP.compact_context(u, field_limit=4000, total_limit=8000,
                                      exclude={"child_contract"})
    context_bounded = PP.compact_context(u, field_limit=2400, total_limit=8000,
                                         exclude={"child_contract"})
    human = _human_text(ctx, "execute")
    governance = _governance_text(u)
    sibling_contracts = list(
        (u.inherit_context or {}).get("sibling_contracts") or [])
    brief, brief_path = _resolve_brief_path(ctx)
    workspace = str(ctx.topics.dir(ctx.topic) / "workspace")
    visibility = _visibility(
        ctx, u, "forward" if role == "explorer" else "reverse")
    recalled = _recall_task_context(ctx, u, task)
    guidance = QDL.delegation_reference_text() if role == "executor" else ""
    node = _node_dir(ctx, u.unit_id)
    agent_override = str((u.spec or {}).get("agent") or "")
    upstream = _task_upstream(node, task)
    time_budget_s = int(getattr(ctx, "session_timeout_s", 0) or 0)
    dead_attempt, dead_dir = _dead_attempt_hint(node, task)
    pack = PP.write_task_pack(
        node, pack_name=f"task-{task.get('id') or role}", role=role,
        unit_id=str(u.unit_id), unit_goal=str(u.goal or ""), task=task,
        context_json=context_full, contract_json=contract, guidance=guidance,
        brief_path=brief_path, visibility=visibility, recalled=recalled,
        feedback=feedback, sibling_contracts=sibling_contracts,
        upstream=upstream, time_budget_s=time_budget_s,
        dead_attempt=dead_attempt, workspace=workspace)
    if PP.can_read_files(role, agent=agent_override):
        mode = "files"
        pack_dir = node / "prompts" / PP.safe_name(f"task-{task.get('id') or role}")
        _copy_dead_attempt_payload(dead_dir, pack_dir)
        prompt = _files_mode_prompt(
            role=role, task=task, pack=pack, brief_path=brief_path,
            visibility=visibility, recalled=recalled,
            human=human, governance=governance, time_budget_s=time_budget_s,
            workspace=workspace)
    else:
        mode = "inline"
        prompt = _inline_mode_prompt(
            role=role, unit_id=str(u.unit_id), unit_goal=str(u.goal or ""),
            task=task, context_bounded=context_bounded, contract=contract,
            human=human, governance=governance,
            sibling_contracts=sibling_contracts, feedback=feedback,
            guidance=guidance, visibility=visibility, recalled=recalled,
            brief=brief, brief_path=brief_path, upstream=upstream,
            time_budget_s=time_budget_s, dead_attempt=dead_attempt,
            workspace=workspace)
    if role == "executor":
        prompt += ("\n\n架构取舍与方案决策请记录到决策日志（decision_journal）"
                   "或交接摘要的 decisions/risks 字段；源码里不堆砌解释性注释。")
    _emit_task_prompt_event(ctx, u, task, role, mode, prompt, pack)
    return prompt



def _depth(ctx: QuadContext, u: QuadUnit) -> int:
    depth = 0
    cur = u
    while cur.parent_id:
        depth += 1
        cur = ctx.store.load(cur.parent_id)
    return depth




def _declared_files(wt: Path, declared: str):
    """把一个文件/目录声明展开成工作区内的真实文件相对路径。

    每个目录项都过 UA._path：符号链接、junction、越界解析与 .git 分量在
    读取前拒绝（fail-closed，不静默跳过）；非普通文件和多硬链接文件由
    UA._read 拒绝。目录不存在时与旧行为一致：没有可收集文件。
    """
    from agent_stack.core import workspace_paths as WP
    from agent_stack.flow import unit_aggregation as UA

    rel = WP.normalize_write_path(declared)
    source = UA._path(wt, rel)
    if source.is_dir():
        def fail_walk(exc):
            raise exc

        for base, dirnames, filenames in os.walk(
                source, followlinks=False, onerror=fail_walk):
            dirnames.sort()
            filenames.sort()
            for name in dirnames + filenames:
                path = Path(base) / name
                child = path.relative_to(wt).as_posix()
                UA._path(wt, child)
                if path.is_dir() and not path.is_symlink() \
                        and not getattr(path, "is_junction", lambda: False)():
                    continue
                yield child
    elif source.is_file():
        yield rel




def _verify_section(phase2_text: str) -> str:
    """从 phase2 文本截取 Verify Output 段（到 Diff 段之前）。"""
    if "## Verify Output" not in phase2_text:
        return ""
    return phase2_text.split("## Verify Output", 1)[1].split(
        "## Diff", 1)[0].strip()


def _manifest_file_lines(manifest: list[dict], limit: int = 40) -> str:
    """产物文件清单 markdown（主产物优先，超过上限只汇总；完整见 manifest.json）。"""
    rows = [x for x in (manifest or []) if isinstance(x, dict)]
    if not rows:
        return "- （无产物文件）"
    ordered = sorted(rows, key=lambda x: (
        str(x.get("path") or "").count("/"), -int(x.get("bytes") or 0),
        str(x.get("path") or "")))
    lines = [
        f"- `{x.get('path')}` · {x.get('bytes')} bytes · "
        f"sha256={str(x.get('sha256') or '')[:16]}…"
        for x in ordered[:limit]]
    if len(ordered) > limit:
        lines.append(f"- …另有 {len(ordered) - limit} 个文件，"
                     "完整清单见 manifest.json 的 files 节")
    return "\n".join(lines)


def _conclusion_line(goal: str, done: int, total: int, file_count: int,
                     missing: list | None, pending: list[str] | None) -> str:
    """结论首句 + 未产出/未完成计数提示。

    报告标题已有目标，首句不再重复一遍 goal（人读一句话就够）。
    """
    conclusion = (f"本单元已完成 {done}/{total} 个任务，"
                  f"产出 {file_count} 个文件。")
    if missing:
        conclusion += f" 有 {len(missing)} 项声明未产出（见「限制」）。"
    if pending:
        conclusion += f" 尚有 {len(pending)} 个任务未完成（见「限制」）。"
    return conclusion


def _brief_alignment(brief: dict | None) -> str:
    """任务书交付物对齐小节；无有效交付物时返回空串。"""
    if not (isinstance(brief, dict) and brief.get("deliverables")):
        return ""
    rows = [f"- [{d.get('id')}] {d.get('name')}：验收 = {d.get('acceptance')}"
            for d in brief.get("deliverables") or []
            if isinstance(d, dict)]
    if not rows:
        return ""
    return ("\n\n### 任务书交付物对齐（Topic 级合同）\n" + "\n".join(rows))


def _limit_lines(missing: list | None, pending: list[str] | None) -> list[str]:
    """限制小节：未产出声明、未完成任务；都没有时给诚实占位。"""
    limits = [f"- 声明未产出：`{row.get('path')}` — {row.get('why') or ''}"
              for row in missing or [] if isinstance(row, dict)]
    if pending:
        limits.append(
            "- 尚未运行/未完成的任务：" + "、".join(str(x) for x in pending))
    if not limits:
        limits.append(
            "- 无已知未完成项；未在 evidence.json 中列出的内容不视为已验证。")
    return limits


def _canonical_report(goal: str, scope: dict, manifest: list[dict],
                      phase2_text: str, *, brief: dict | None = None,
                      missing: list | None = None,
                      completed_count: int | None = None,
                      pending: list[str] | None = None) -> str:
    """控制面生成的确定性汇总报告（标准四节：结论/交付物/验证/限制）。

    只陈述 evidence 可核对的事实：文件哈希、任务数、验收输出；不编造
    命令输出或时间戳。四节结构是交付标准评分卡的确定性检查项。
    """
    verify = _verify_section(phase2_text)
    files = _manifest_file_lines(manifest)
    write_files = [str(x) for x in (scope.get("write_set") or []) if str(x).strip()]
    if write_files:
        shown = "、".join(write_files[:12])
        more = f" 等 {len(write_files)} 个" if len(write_files) > 12 else ""
        scope_bits = (f"{scope['task_count']} 个任务；可写范围：{shown}{more}")
    else:
        scope_bits = f"{scope['task_count']} 个任务"
    total = int(scope.get("task_count") or 0)
    done = total if completed_count is None else int(completed_count)
    conclusion = _conclusion_line(
        goal, done, total, len(manifest), missing, pending)
    alignment = _brief_alignment(brief)
    limits = _limit_lines(missing, pending)
    return (
        f"# 交付报告 · {goal}\n\n"
        f"## 结论\n{conclusion}\n范围：{scope_bits}\n\n"
        f"## 交付物\n{files}{alignment}\n\n"
        f"## 验证\n"
        + (verify or "验收输出见 evidence.json（本报告不编造命令输出）。")
        + "\n\n"
        f"## 限制\n" + "\n".join(limits) + "\n")




def _task_boundary_lists(tasks: list[dict], run_rows: dict) -> tuple[list[str], list[str]]:
    """返回 (已完成任务 id, 尚未运行/未完成的任务标签)。"""
    done: list[str] = []
    pending: list[str] = []
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        tid = str(task.get("id") or "").strip()
        if not tid:
            continue
        row = (run_rows or {}).get(tid) or {}
        status = str(row.get("status") or "").strip().lower() if isinstance(row, dict) else ""
        if status == "completed":
            done.append(tid)
        else:
            kind = str(task.get("kind") or "task").strip() or "task"
            pending.append(f"{tid}({kind})")
    return done, pending




def _assembler_fact_boundary(tasks: list[dict], run_rows: dict) -> str:
    """给 assembler 的事实边界：哪些任务真的完成了、哪些还没跑。

    探索阶段汇总时，后续执行任务尚未运行；如果只说“汇总交付、回答目标
    是否达成”，模型容易按目标应然写成全部完成并编造验证结果。这里用
    控制面的 task_runs 事实明确标出未运行任务，让阶段报告只陈述已完成
    工作（真实 e2e 2026-12-28 暴露，C3 正确拦截但浪费一轮）。
    """
    done, pending = _task_boundary_lists(tasks, run_rows)
    parts: list[str] = []
    if done:
        parts.append("已完成任务：" + "、".join(done))
    if pending:
        parts.append("尚未运行/未完成的任务：" + "、".join(pending))
    return "；".join(parts)
