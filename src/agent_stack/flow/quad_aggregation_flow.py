"""C3 阶段汇总聚合流程辅助（从 quad_runner._aggregating 拆出）。"""
from __future__ import annotations

import hashlib
import os

from pathlib import Path

from agent_stack.contracts import FlowAction
from agent_stack.contracts.unit import QuadPhase, QuadUnit
from agent_stack.flow import quad_handoff as QH
from agent_stack.flow.quad_context import QuadContext, _AGG_RESERVED
from agent_stack.flow.quad_plan_views import _write_json, _write_text


import agent_stack.flow.quad_context as _Q_quad_context
import agent_stack.flow.quad_human_text as _Q_quad_human_text
import agent_stack.flow.quad_plan_views as _Q_quad_plan_views
import agent_stack.flow.quad_runner_check as _Q_quad_runner_check
import agent_stack.flow.quad_runner_planning as _Q_quad_runner_planning
import agent_stack.flow.quad_verify_view as _Q_quad_verify_view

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


def _store_manifest_snapshot(agg: Path, wt: Path, rel: str,
                             seen_paths: set[str], manifest: list[dict],
                             UA) -> None:
    if rel in seen_paths:
        return
    seen_paths.add(rel)
    data = UA._read(wt, rel)
    # agg 根目录的保留名（report.md/evidence.json/…）随后会被
    # 控制面自己的聚合报告覆盖：同名交付物（如最常见的
    # report.md）的快照改存 _snapshot/ 下，manifest 用
    # snapshot 字段指明实际位置，path 仍是交付物原路径。
    # 否则 F1 逐字节校验永远对不上，任务被误判失败。
    # 比较用小写：macOS/Windows 文件系统大小写不敏感，
    # 交付物 `REPORT.md` 与聚合报告 `report.md` 是同一个文件。
    rel_lower = rel.lower()
    snapshot = rel
    if rel_lower in _AGG_RESERVED or rel_lower.startswith("_snapshot/"):
        snapshot = "_snapshot/" + rel
    dst = UA._path(agg, snapshot)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    row = {"path": rel, "bytes": len(data),
           "sha256": hashlib.sha256(data).hexdigest()}
    if snapshot != rel:
        row["snapshot"] = snapshot
    manifest.append(row)


def _collect_aggregation_manifest(ctx: QuadContext, u: QuadUnit,
                                  tasks: list[dict], agg: Path,
                                  wt: Path):
    from agent_stack.flow import deliverables as DLV
    from agent_stack.flow import unit_aggregation as UA
    from agent_stack.flow import workspace as WS
    from agent_stack.core import workspace_paths as WP
    manifest: list[dict] = []
    missing: list[dict] = []
    declared: list[str] = []
    missing_paths: set[str] = set()
    seen_paths: set[str] = set()

    def collect_declaration(declaration: str, *, record_missing: bool,
                            declare: bool = True) -> None:
        if declare and declaration not in declared:
            declared.append(declaration)
        expanded = list(_Q_quad_runner_planning._declared_files(wt, declaration))
        collected = [rel for rel in expanded if not DLV._skipped(rel)]
        if not collected:
            if record_missing:
                normalized = declaration.replace("\\", "/").strip().rstrip("/")
                if normalized not in missing_paths:
                    missing_paths.add(normalized)
                    missing.append({"path": normalized,
                                    "why": "C1 声明不存在、为空目录或产物均被跳过"})
            return
        for rel in collected:
            _store_manifest_snapshot(agg, wt, rel, seen_paths, manifest, UA)

    # 收产物是“读快照”：与写会话互斥，避免把另一个 Unit 改到一半的文件
    # 收进本 Unit 的 manifest。
    with WS.project_snapshot_lock(wt):
        for task in tasks:
            for raw_declared in task.get("write_set") or []:
                collect_declaration(str(raw_declared), record_missing=True)
        # write_set 是软指引：任务真实改动过的文件同样进入交付清单。
        for row in (_Q_quad_runner_planning._load_task_runs(ctx, u).get("tasks") or {}).values():
            if not isinstance(row, dict):
                continue
            for rel in row.get("changed_files") or []:
                try:
                    normalized = WP.normalize_write_path(str(rel))
                except ValueError:  # noqa: swallow（非法路径不进入交付清单，其余真实改动照收）
                    continue
                # 软写集真实改动只进 files 快照，不写进 declared 缺件清单：
                # 后来被清理的临时产物/符号链接不应在交付时被追认为缺件。
                collect_declaration(normalized, record_missing=False, declare=False)
        _write_json(agg / "manifest.json",
                    {"files": manifest, "declared": declared, "missing": missing})
    return manifest, missing


def _compact_aggregation_run_rows(ctx: QuadContext, u: QuadUnit) -> dict:
    run_rows = {}
    for tid, row in (_Q_quad_runner_planning._load_task_runs(ctx, u).get("tasks") or {}).items():
        if not isinstance(row, dict):
            continue
        run_rows[str(tid)] = {
            "status": str(row.get("status") or "")[:40],
            # F1 评分卡（delivery_standard）按 verify_ok 判断任务级验收信号；
            # 只留文本 verify 会让 scorecard 把已通过的任务当成“没有验收证据”。
            "verify_ok": (bool(row.get("verify_ok"))
                          if row.get("verify_ok") is not None else None),
            "verify": str(row.get("verify") or "")[:1200],
            "commit": str(row.get("commit") or "")[:64],
            "model": str(row.get("model") or "")[:120],
            "output": str(row.get("output") or "")[:2000],
        }
    return run_rows


def _commit_staged_if_pending(ctx: QuadContext, u: QuadUnit, agg: Path,
                              tasks: list[dict], manifest: list[dict],
                              missing: list[dict], run_rows: dict,
                              scope: dict, evidence: dict,
                              completed_ids: list, pending_labels: list,
                              direct: bool):
    has_executor = any(str(t.get("kind") or "") == "executor" for t in tasks)
    explorer_only = bool(tasks) and not has_executor
    if direct or not ((pending_labels) or explorer_only):
        return None
    # 阶段汇总：①还有未运行任务 或 ②本阶段只有探索任务（调研/设计叶子）——
    # 都不需要 assembler 再写一遍叙述或 C3 复审，直接用确定性事实报告进入
    # 宏观规划；避免白付会话与检查费，也避免草稿幻觉污染。
    reason = ("仅探索任务，探索结果使用确定性事实报告，跳过 assembler/C3"
              if explorer_only and not pending_labels
              else "尚有未运行任务，阶段汇总使用控制面事实报告，跳过 assembler/C3")
    ctx.store.append_event(u.unit_id, {
        "event": "unit.assembly.staged_deferred",
        "pending": pending_labels, "completed": sorted(completed_ids),
        "explorer_only": explorer_only, "reason": reason})
    canonical = _Q_quad_runner_planning._canonical_report(
        u.goal, scope, manifest, evidence["phase2"],
        brief=_Q_quad_plan_views._ensure_brief(ctx), missing=missing,
        completed_count=len(completed_ids), pending=pending_labels)
    ctx.hooks.resolve("_commit_staged_report")(ctx, u, agg, manifest, run_rows, evidence, canonical,
                             reason=reason)
    return (FlowAction.ADVANCE.value,
            "阶段汇总跳过模型审查，使用确定性报告进入宏观规划")


def _build_assembler_prompt(agg: Path, u: QuadUnit, *, human: str,
                            brief_block: str, feedback_text: str,
                            fact_boundary: str, pending_note: str,
                            has_pending: bool,
                            evidence_text: str = ""):
    from agent_stack.flow import prompt_pack as PP
    assembler_full = (
        pending_note +
        f"汇总 Unit {u.unit_id} 的交付。目标：{u.goal}\n"
        "根据当前目录的 evidence.json / manifest.json（范围、任务运行、子交付和 phase2 汇总）"
        "写一份有判断的 report.md：结论要回答目标是否达成、关键取舍与依据；"
        "把各 task 的决策、假设、风险和未决问题综合起来，而不是复述文件清单；"
        "只陈述可核对的事实，不需要重新执行命令，也不要编造验证结果。"
        "你只负责写汇总报告：把完整报告写入当前目录的 report.md（或以最终回复返回），不要修改源码、测试或既有交付物，也不要改动 evidence.json / manifest.json；report.md 是控制面阶段汇总，与任务自己的交付物（例如 REPORT.md）用途不同，不要互相覆盖或声称改动了任务交付物。"
        "未运行的任务由系统随后安排执行，不要替它实现。\n"
        "为便于下游自动读取，报告保留四个二级标题：## 结论 / ## 交付物 / ## 验证 / ## 限制；"
        "并在结论或限制下用三级标题写 ### 决策 / ### 假设 / ### 风险 / "
        "### 未决问题（没有可写“无”）。「限制」诚实写明未完成项或已知边界；其余组织方式由你判断。\n"
        "报告要让人快速看懂：按交付物类别汇总，不要逐行复述几百个文件清单（完整清单引用 "
        "manifest.json）；结论与限制写在报告可见位置，不要把关键限制藏在超长清单末尾。\n"
        + ("任务书（汇总必须对齐其交付物与验收标准）：\n" + brief_block + "\n"
           if brief_block else "")
        + ("\n人工指令（必须落实进 report.md；与 evidence.json 冲突时"
           "以事实为准并写明）：\n" + _Q_quad_verify_view._cap(human, 1500) if human else "")
        + ("\n上一轮 C3 未通过，必须修正：" + feedback_text if feedback_text else ""))
    agent_override = str((u.spec or {}).get("agent") or "")
    if PP.can_read_files("assembler", agent=agent_override):
        assembly_pack = PP.write_text_pack(
            agg, "agg", {"ASSEMBLY_TASK.md": "# 汇总任务（assembler）\n\n"
                         + assembler_full + "\n"})
        assembler_prompt = (
            f"你是 assembler。汇总 Unit {u.unit_id} 的交付。目标：{_Q_quad_verify_view._cap(u.goal, 800)}\n"
            + (("先读事实边界：" + fact_boundary + "；只写 report.md，不要实现未运行任务，"
                "也不要把它们写成已完成。\n") if has_pending else "")
            + f"汇总要求、任务书与上一轮反馈见：{assembly_pack['ASSEMBLY_TASK.md']}\n"
            "读当前目录的 evidence.json 后写 report.md（仅阶段汇总，不要改动任务交付物）；完成后简要说明即可。\n")
        if human:
            assembler_prompt += ("\n人工指令（必须落实进 report.md；与 evidence.json "
                                 "冲突时以事实为准并写明）：\n" + _Q_quad_verify_view._cap(human, 1500))
        assembly_mode = "files"
    else:
        # inline 通道读不了文件：evidence 必须内联，否则 api/http
        # assembler 只能凭目标编汇总（此前正是如此）。紧凑版与文件
        # 模式 evidence.json 同源，截断留痕由 compact_evidence_text。
        assembler_prompt = assembler_full
        if evidence_text:
            assembler_prompt += (
                "\n\n证据（evidence.json 紧凑版，控制面事实，"
                "不得改写）：\n" + PP.compact_evidence_text(
                    evidence_text, limit=8000))
        assembly_mode = "inline"
    return assembler_prompt, assembly_mode


def _select_report_body(agg: Path, out: str, canonical: str) -> str:
    # Assembler 的综合是信息，不是草稿装饰：结构合格时成为正式报告，
    # 确定性清单降为证据附录；不合格才回退模板，避免父级只看到计数。
    candidate = out
    if not (candidate and all(f"## {h}" in candidate
                              for h in ("结论", "交付物", "验证", "限制"))):
        file_report = agg / "report.md"
        if file_report.is_file():
            candidate = file_report.read_text(encoding="utf-8", errors="replace")
    if candidate and all(f"## {h}" in candidate
                         for h in ("结论", "交付物", "验证", "限制")):
        return candidate.rstrip() + "\n\n## 证据清单（控制面）\n" + canonical
    return canonical


def _finalize_aggregation_report(ctx: QuadContext, u: QuadUnit, agg: Path,
                                 wt: Path, out: str, model: str, scope: dict,
                                 manifest: list[dict], run_rows: dict,
                                 evidence: dict, missing: list[dict],
                                 completed_ids: list, pending_labels: list):
    u = ctx.store.load(u.unit_id)
    _Q_quad_context._ensure_running(ctx, u)
    _write_text(agg / "report.draft.md", out)
    canonical = _Q_quad_runner_planning._canonical_report(
        u.goal, scope, manifest, evidence["phase2"],
        brief=_Q_quad_plan_views._ensure_brief(ctx), missing=missing,
        completed_count=len(completed_ids), pending=pending_labels)
    report_body = _select_report_body(agg, out, canonical)
    _write_text(agg / "report.md", report_body)
    handoff = QH.build_handoff(report_body, manifest=manifest, task_runs=run_rows,
                               from_unit=u.unit_id,
                               to_unit=str(u.parent_id or ""))
    _write_json(agg / "handoff.json", handoff)
    evidence["handoff"] = handoff
    _write_json(agg / "evidence.json", evidence)
    models = sorted(set([*(u.producer_models or []), model])) if model else list(u.producer_models or [])
    u = ctx.store.update(u.unit_id, expected_rev=u.rev, producer_models=models,
                         handoff=handoff)
    report_text = (agg / "report.md").read_text(
        encoding="utf-8", errors="replace") if (agg / "report.md").is_file() else ""
    evidence_text = ((agg / "evidence.json").read_text(
        encoding="utf-8", errors="replace") if (agg / "evidence.json").is_file() else "")
    # 三分区落盘：private 草稿永不对外；forward_out/reverse_out 供双向可见性装配。
    _Q_quad_runner_planning._write_unit_zones(ctx, u, agg=agg, manifest=manifest, run_rows=run_rows,
                         report_text=report_text, evidence_text=evidence_text,
                         assembler_draft=out)
    return u, report_text, evidence_text


def _finish_simple_aggregation(ctx: QuadContext, u: QuadUnit,
                               direct: bool, tasks: list[dict]):
    if direct:
        # direct 快车道跳过 assembler 会话与 C3 冗余审查，只留确定性报告。
        _Q_quad_context._ensure_running(ctx, u)
        u = ctx.store.transition(u.unit_id, QuadPhase.MACRO_PLANNING.value)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.phase", "to": u.phase, "execution_mode": "direct",
            "reason": "direct 模式跳过 C3 审查，仅保留客观校验"})
        return FlowAction.ADVANCE.value, "direct 模式汇总完成，进入宏观规划"
    mode_name = str(u.execution_mode or "standard")
    # 三档差异（保持向后兼容）：
    # - direct：前面已跳过 assembler/C3 模型审查，只保留客观校验；
    # - standard：多 Worker 并行 + 汇总推进；单 task 且客观验收已通过时跳过
    #   重复的 C3 组装模型审查（assembler 已生成报告，确定性证据齐全）；
    # - full：完整执行所有闸门，并在 _check 中强制跨模型家族盲审。
    if mode_name == "standard" and len(tasks) == 1:
        _Q_quad_runner_planning._settle_human(ctx, _Q_quad_human_text._human_scopes_for_surface("assembly"))
        _Q_quad_context._ensure_running(ctx, u)
        u = ctx.store.transition(u.unit_id, QuadPhase.MACRO_PLANNING.value)
        ctx.store.append_event(u.unit_id, {
            "event": "unit.phase", "to": u.phase,
            "reason": "standard 单任务且客观验收通过，跳过冗余 C3 组装模型审查"})
        return FlowAction.ADVANCE.value, "standard 单任务汇总完成，进入宏观规划"
    return None


def _verify_aggregation_c3(ctx: QuadContext, u: QuadUnit, agg: Path, wt: Path,
                           *, scope_note: str, human: str, brief_block: str,
                           report_text: str, evidence_text: str,
                           draft_text: str, manifest: list[dict],
                           run_rows: dict, evidence: dict, model: str,
                           tasks: list[dict] | None = None):
    from agent_stack.flow import prompt_pack as PP
    from agent_stack.flow.quad_checker_material import _checker_contract_text
    if tasks is None:
        try:
            tasks = _Q_quad_runner_planning._tasks(_Q_quad_plan_views._read_json(_Q_quad_plan_views._node_dir(ctx, u.unit_id)
                                            / "phase1_plan.json", {}))
        except Exception:  # noqa: BLE001  # noqa: swallow（phase1计划任务读不到按空任务组装证据视图，聚合不中断）
            tasks = []
    # manifest/ task_runs/phase2 细节另经 evidence= 传给 checker（该节不截断）。
    compact_evidence = PP.compact_evidence_text(
        evidence_text, limit=2600, phase2_limit=700,
        task_verify_limit=350, task_output_limit=350)
    material = (
        "# C3 Control-Plane Evidence\n"
        + _checker_contract_text(ctx, u, tasks, surface="assembly") + "\n\n"
        + f"Integration scope: {scope_note}\n\n"
        + _C3_MATERIAL_CONTRACT
        + "## Human Directives\n" + (_Q_quad_verify_view._cap(human, 1500) or "(none)")
        + "\n\n## 任务书（交付合同，C3 必须核对报告是否对齐）\n"
        + (brief_block or "（无）")
        + "\n\n## report.md\n"
        + PP.compact_document(
            report_text, 2400,
            priority_headings=("结论", "限制", "未完成", "风险", "交付物"))
        + "\n\n## evidence.json\n" + compact_evidence
        + "\n\n## Assembler 收尾说明（非权威会话回复，不是交付物；"
          "与 report.md 正文冲突时以 report.md 为准）\n" + _Q_quad_verify_view._cap(draft_text, 600)
    )
    _raw_runs = _Q_quad_runner_planning._load_task_runs(ctx, u).get("tasks") or {}
    _diff_rows = [
        {"task_id": str(tid), "commit": row.get("commit"),
         "base_ref": row.get("base_ref")}
        for tid, row in _raw_runs.items() if isinstance(row, dict)
    ]
    cumulative_diff = _Q_quad_verify_view._cumulative_diff_text(
        wt, _diff_rows, [str(m.get("path") or "") for m in manifest if isinstance(m, dict)],
        limit=3200)
    c3_evidence = (
        "## Manifest\n```json\n"
        + PP.compact_manifest_summary(manifest, 2200)
        + "\n```\n\n## Task Runs\n```json\n"
        + PP.compact_json(run_rows, 2400)
        + "\n```\n\n## Phase 2 Verify Output\n"
        + _Q_quad_verify_view._cap(_Q_quad_verify_view._phase2_verify(evidence["phase2"]), 1700)
        + ("\n\n## 交付物累计 Diff（最早基线→HEAD，按文件公平展示）\n```diff\n"
           + cumulative_diff + "\n```" if cumulative_diff else "")
        + "\n\n## Human Directives\n" + (_Q_quad_verify_view._cap(human, 1500) or "(none)")
    )
    producer_models = [model, *(u.producer_models or [])]
    verdict, passed, infra = ctx.hooks.resolve("_check")(
        ctx, u, "C3", "assembly", material, _Q_quad_runner_check._primary_producer(producer_models),
        exclude_family_extra=_Q_quad_plan_views._producer_families(producer_models),
        evidence=c3_evidence,
        count_round=True)
    if infra:
        return FlowAction.STAY.value, "C3 没跑成（infra，不烧轮数）"
    if not passed:
        rejected = _Q_quad_runner_check._maybe_reject_child(ctx, u, verdict, "C3")
        if rejected is not None:
            return rejected
        return ctx.hooks.resolve("_reject")(ctx, u, "C3", QuadPhase.AGGREGATING.value, verdict)
    _Q_quad_runner_planning._settle_human(ctx, _Q_quad_human_text._human_scopes_for_surface("assembly"))
    _Q_quad_context._ensure_running(ctx, u)
    u = ctx.store.transition(u.unit_id, QuadPhase.MACRO_PLANNING.value)
    ctx.store.append_event(u.unit_id, {"event": "unit.phase", "to": u.phase})
    return FlowAction.ADVANCE.value, "C3 通过，进入宏观规划"
