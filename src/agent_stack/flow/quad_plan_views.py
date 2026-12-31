"""Quad 规划/提示视图辅助：从 quad_runner 拆出的只读材料组装。

保留 quad_runner 原命名空间再导出，调用方无需改动。
"""
from __future__ import annotations

from pathlib import Path

from agent_stack.flow.quad_context import QuadContext
from agent_stack.contracts.unit import QuadUnit
from agent_stack.flow import evidence_ledger as EL
from agent_stack.flow import planner_evidence as PE
from agent_stack.store.jsonio import atomic_json, atomic_text, read_json


def _node_dir(ctx: QuadContext, uid: str) -> Path:
    return ctx.topics.dir(ctx.topic) / "nodes" / uid


def _read_json(path: Path, default=None):
    return read_json(path, default, errors="replace")


def _write_json(path: Path, d: dict) -> None:
    atomic_json(path, d, indent=2, sort_keys=True, trailing_newline=True)


def _write_text(path: Path, text: str) -> None:
    atomic_text(path, text)



def _ensure_brief(ctx: QuadContext) -> dict:
    """读 Topic 级任务书；缺失时确定性补建（幂等，不调模型）。"""
    from agent_stack.flow import task_brief as TB
    try:
        brief = TB.load_brief(ctx.topics, ctx.topic)
        if not brief:
            brief = TB.ensure_brief(ctx.topics, ctx.topic)
        return brief if isinstance(brief, dict) else {}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（任务书补建失败不阻断推进，C1/F1 仍按目标原文走并留痕）
        ctx.store.append_event(ctx.root_id, {
            "event": "topic.brief.error",
            "why": f"{type(exc).__name__}: {exc}"[:200]})
        return {}


def _brief_text(ctx: QuadContext, limit: int = 1600) -> str:
    brief = _ensure_brief(ctx)
    if not brief:
        return ""
    from agent_stack.contracts.brief import brief_prompt_text
    return brief_prompt_text(brief, limit=limit)


def _planner_brief_block(ctx: QuadContext, u: QuadUnit, limit: int = 1400) -> str:
    """规划提示里的任务书块：保留交付物/约束/rubric，但不再重复整段 Unit 目标。"""
    text = _brief_text(ctx, limit=limit)
    goal = " ".join(str(u.goal or "").split())
    if not text or not goal:
        return text
    lines = text.splitlines()
    out = []
    removed = False
    for line in lines:
        if line.startswith("任务书 objective："):
            body = " ".join(line.split("：", 1)[1].split()) if "：" in line else ""
            if not removed and (body.startswith(goal[:120]) or goal.startswith(body[:120])):
                out.append("任务书 objective：（见上方「目标」，此处不重复）")
                removed = True
                continue
        out.append(line)
    return "\n".join(out)


def _macro_material(decision: dict, brief_block: str, report_text: str,
                    evidence_text: str) -> str:
    """C4 检查材料：合法 JSON + 章节感知摘要，压在 gate_prompt 预算内。

    旧实现 ``json.dumps(decision)[:4200]`` / ``report_text[:1800]`` 会把
    拆分约束与报告尾部的「限制」节腰斩，checker 只能凭猜测判。现在
    decision 走结构化优先收缩（children/aspects 先于记账字段），报告按
    关键章节优先保留，证据视图顶层交付物优先。
    """
    from agent_stack.flow import prompt_pack as PP
    from agent_stack.flow.quad_checker_material import _compact_macro_decision
    return (
        _compact_macro_decision(decision, 5200)
        + "\n\n## 任务书（交付合同，C4 必须核对决策是否对齐）\n"
        + (brief_block or "（无）")
        + "\n\n## Delivery Report\n"
        + PP.compact_document(
            report_text, 2200,
            priority_headings=("结论", "限制", "未完成", "风险", "交付物"))
        + "\n\n## Evidence\n"
        + PP.compact_evidence_text(evidence_text, limit=3800, phase2_limit=700,
                                   task_verify_limit=420, task_output_limit=260))



def _workspace_listing(ctx: QuadContext, limit: int = 200) -> str:
    """项目工作区里已有的一层文件。规划器没有工具，必须把“现状”作为事实给它。"""
    from agent_stack.flow import workspace as WS
    try:
        ws = WS.topic_workspace(ctx.topic)
        entries = [p for p in ws.iterdir() if p.name != ".git"]
        entries.sort(key=lambda p: (p.is_dir(), p.name))
    except OSError:
        return ""
    if not entries:
        return ""
    rows = [p.name[:80] + ("/" if p.is_dir() else "") for p in entries[:limit]]
    if len(entries) > limit:
        rows.append(f"…（共 {len(entries)} 项，只列前 {limit} 项）")
    return "\n".join(rows)


def _planner_evidence_text(ctx: QuadContext, u: QuadUnit) -> str:
    from agent_stack.flow import workspace as WS
    try:
        units = ctx.store.list()
        siblings = [x for x in units if x.parent_id == u.parent_id
                    and x.unit_id != u.unit_id] if u.parent_id else []
        failures = [x.failure_reason for x in units if x.failure_reason]
        pack = PE.evidence_pack(WS.topic_workspace(ctx.topic), siblings, failures)
        return PE.evidence_text(pack)
    except Exception:  # noqa: BLE001  # noqa: swallow（证据包失败不阻断规划）
        return ""


def _evidence_entries(ctx: QuadContext, u: QuadUnit,
                      grounded_evidence: dict | None = None) -> list:
    """汇总本 Unit 可引用证据：调查回读账本 + explorer 聚合工件
    + 接地耦合图。读失败降级为空，不阻断规划。"""
    node = _node_dir(ctx, u.unit_id)
    entries: list = []
    try:
        stored = _read_json(node / "evidence_ledger.json", {})
        if isinstance(stored, dict):
            entries += stored.get("entries") or []
        agg = node / "phase3_aggregated"
        evidence = _read_json(agg / "evidence.json", {})
        report = agg / "report.md"
        report_text = (report.read_text(encoding="utf-8", errors="replace")
                       if report.exists() else "")
        entries += EL.entries_from_aggregation(
            evidence if isinstance(evidence, dict) else {}, report_text)
        if grounded_evidence:
            entries += EL.entries_from_grounded(grounded_evidence)
    except Exception:  # noqa: swallow（证据账本读失败不阻断规划/拆分闸）
        pass
    return EL.dedupe(entries)


def _producer_families(models: list[str]) -> str:
    from agent_stack.ops.checker import model_family
    return ",".join(sorted({family for model in models
                            if (family := model_family(str(model or "")))}))
