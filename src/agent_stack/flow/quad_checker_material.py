"""Checker 材料子域（从 quad_runner 小步拆出，行为等价）。

原样搬出：`_compact_unit_spec`/`_checker_unit_goal`/`_context_text`/
`_checker_contract_text`——checker 先看合同再看证据的材料拼装。
`quad_runner.py` 文件头 re-export，`QR._*` 引用面不变。
依赖：flow→flow（quad_verify_view._cap/quad_human_text）、contracts 仅注解。
"""

from __future__ import annotations

from pathlib import Path

from agent_stack.contracts.unit import QuadUnit
from agent_stack.flow.quad_context import QuadContext
from agent_stack.flow.quad_human_text import _governance_text, _human_text
from agent_stack.flow.quad_verify_view import _cap


def _compact_unit_spec(u: QuadUnit) -> dict:
    """预算/规划展示用 spec：去掉与 Unit 目标重复的 goal 和空字段，避免同段材料重复灌入。"""
    spec = dict(u.spec or {})
    goal = str(u.goal or "").strip()
    if goal and str(spec.get("goal") or "").strip() == goal:
        spec.pop("goal", None)
    return {k: v for k, v in spec.items()
            if v not in (None, "", [], {})}


def _cap_field(pp, value, cap: int):
    return pp.cap_text(value, cap) if isinstance(value, str) else value


def _macro_children(pp, d: dict, child_cap: int, cons_cap: int) -> list:
    children = []
    child_keys = ("name", "kind", "shape", "goal", "deliverable",
                  "acceptance", "interface", "independence", "depends_on",
                  "write_set", "estimates", "budget_share")
    for child in d.get("children") or []:
        if not isinstance(child, dict):
            children.append(pp.cap_text(child, 160))
            continue
        item = {
            key: _cap_field(pp, child[key], child_cap)
            for key in child_keys
            if key in child and child[key] not in (None, "", [], {})
        }
        cons = child.get("constraints")
        if isinstance(cons, dict):
            item["constraints"] = {
                k: ([pp.cap_text(x, cons_cap) for x in v[:6]]
                    if isinstance(v, list) else pp.cap_text(v, cons_cap))
                for k, v in cons.items()
                if v not in (None, "", [], {})}
        elif cons:
            item["constraints"] = pp.cap_text(cons, cons_cap)
        children.append(item)
    return children


def _macro_aspects(pp, d: dict, aspect_cap: int) -> list:
    return [
        {k: _cap_field(pp, v, aspect_cap) for k, v in row.items()}
        for row in d.get("aspects") or []
        if isinstance(row, dict)
    ]


def _macro_decision_view(d: dict, child_cap: int, cons_cap: int,
                         aspect_cap: int, full_tail: bool) -> dict:
    from agent_stack.flow import prompt_pack as PP
    view: dict = {
        key: _cap_field(PP, d[key], 500)
        for key in ("schema", "subdivide", "reason") if key in d
    }
    aspects = _macro_aspects(PP, d, aspect_cap)
    if aspects:
        view["aspects"] = aspects
    children = _macro_children(PP, d, child_cap, cons_cap)
    if children:
        view["children"] = children
    econ = d.get("economics")
    if isinstance(econ, dict):
        keys = (("shape", "net_value", "costs", "benefits")
                if full_tail else ("shape", "net_value"))
        view["economics"] = {
            k: _cap_field(PP, v, 160)
            for k, v in econ.items() if k in keys}
    score = d.get("plan_score")
    if isinstance(score, dict):
        view["plan_score"] = {
            k: score.get(k) for k in (
                "score", "eligible", "winner", "best", "candidate_hash")
            if k in score}
    ledger = d.get("evidence_ledger")
    if isinstance(ledger, dict):
        entries = ledger.get("entries")
        view["evidence_ledger"] = {
            "coverage": ledger.get("coverage"),
            "entries_total": len(entries) if isinstance(entries, list) else None,
            "note": "证据账本正文省略，关键证据见报告/证据节",
        }
    return view


def _compact_macro_decision(decision: dict, limit: int = 5200) -> str:
    """C4 决策的审查视图：保留拆分/收尾/子契约与覆盖矩阵，压缩记账大块。

    手动选字段 + 逐级短摘要，保证 children 的 name/契约与 aspects 不被
    通用 JSON 收缩当低优先字段丢掉（旧版 _cap 会腰斩 JSON，compact_json
    的通用优先级曾把 name 省略）。
    """
    import json as _json
    d = decision if isinstance(decision, dict) else {}
    last = ""
    for child_cap, cons_cap, aspect_cap, full_tail in (
            (320, 160, 180, True), (220, 110, 140, True),
            (160, 80, 100, False), (110, 60, 80, False)):
        view = _macro_decision_view(d, child_cap, cons_cap, aspect_cap,
                                    full_tail)
        last = _json.dumps(view, ensure_ascii=False, sort_keys=True, default=str)
        if len(last) <= limit:
            return last
    from agent_stack.flow import prompt_pack as PP
    return PP.compact_json(_macro_decision_view(d, 80, 50, 60, False), limit)


def _checker_unit_goal(u: QuadUnit, root_id: str) -> str:
    """闸门裁判看到的当前 Unit 目标与授权边界。

    子 Unit 只对父级委派的目标/合同负责；根任务书由多个子 Unit 与父级整合
    共同兑现。不说明边界时，C1 等闸门会拿根任务书要求子 Unit 独自交付全部
    条目，把正确聚焦的子计划误判为遗漏（真实端到端验收已复现）。
    """
    goal = str(u.goal or "").strip()
    text = f"当前 Unit 目标：{_cap(goal, 900)}"
    if str(u.unit_id) == str(root_id):
        return text
    return (
        "当前 Unit 是父 Unit 委派的子单元，只负责本单元目标、交付合同与接口；"
        "根任务书是整棵树的上级合同，由多个子单元与父级整合共同完成。"
        "审查本单元时只按本单元目标/合同核对，不能因为本单元未独立覆盖根任务书"
        "全部条目而拒绝；只有本单元目标或继承合同明确要求的内容才必须在本单元交付。\n"
        + text)


def _context_text(u: QuadUnit) -> str:
    """有界继承上下文：去重紧凑 + 决策相关字段优先，未知大字段不能无限挤占 prompt。

    inherit_context 仍是兼容账本，但注入模型前先去掉与当前 Unit 目标相同的
    goal 副本、空字段与 _unit_spec.schema，再按字段优先级与总预算装配；
    完整值留在 unit.json/节点文件，可按引用读取，不靠全量复制传递。
    """
    from agent_stack.flow import prompt_pack as PP
    base = PP.compact_context(u, field_limit=2400, total_limit=8000)
    try:
        from agent_stack.flow import field_guide as FG
        guide = FG.for_workspace(getattr(u, "worktree", ""), limit=1200)
    except Exception:  # noqa: BLE001  # noqa: swallow（Field Guide 注入失败不阻断上下文装配）
        guide = ""
    return f"{base}\n\n{guide}" if guide else base


def _weak_acceptance_block(tasks: list[dict] | None) -> str:
    """弱验收提示（控制面确定性分级）：存在性/混合/无命令 → ⚠ 披露给检查者。

    只披露不硬拒（弱模型可能写不出更强判据，拒收只会空转返工），把
    「文件在」不等于「能用」的事实交给检查者按合同裁定。
    """
    from agent_stack.flow.unit_acceptance import plan_acceptance
    summary = plan_acceptance({"tasks": list(tasks or [])})
    weak = summary.get("weak") or []
    if not weak:
        return ""
    lines = [
        "### ⚠ 验收强度（控制面确定性分级）",
        "以下 task 的验收命令是弱判据（仅 test/ls/stat 证明存在、混合，或缺失）："
        "不能证明交付可用/正确；代码/工程类不得据此判为已验证，"
        "需按合同核对实际行为并如实披露。",
    ]
    for row in weak[:12]:
        lines.append(f"- task {row['task']}：{row['strength']}")
    return _cap("\n".join(lines), 900)


def _checker_contract_text(ctx: QuadContext, u: QuadUnit,
                           tasks: list[dict] | None = None, *,
                           surface: str = "execute",
                           include_tasks: bool = True) -> str:
    """checker 合同摘要（前置材料）：task 契约+child_contract+人工/治理/兄弟。

    旧材料把 Task Specs/Inherit 排在 evidence/diff 之后，12K 头部
    截断先切合同。合同摘要有界且排最前，checker 先知道判什么。
    Task Specs 用结构化优先收缩（verify_commands/rubric 必保、合法 JSON），
    不再用 ``json.dumps(...)[:3600]`` 腰斩把后几个 task 的验收切掉。
    """
    from agent_stack.flow import prompt_pack as PP
    rows = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        rows.append({k: t.get(k) for k in (
            "id", "title", "kind", "purpose", "goal", "deliverable",
            "write_set", "read_set", "verify_commands", "rubric",
            "depends_on", "approval", "requirement_ids")
            if t.get(k) not in (None, "", [])})
    inherit = u.inherit_context or {}
    parts = ["## Checker Contract（先核对交付是否对齐合同）"]
    if rows and include_tasks:
        parts.append("### Task Specs\n```json\n"
                     + PP.compact_json(rows, 5200) + "\n```")
    weak = _weak_acceptance_block(tasks)
    if weak:
        parts.append(weak)
    child = inherit.get("child_contract")
    if child:
        parts.append("### child_contract\n"
                     + PP.compact_json(child, 1200))
    spec = _compact_unit_spec(u)
    if spec:
        parts.append("### Unit Spec\n" + PP.compact_json(spec, 1000))
    try:
        from agent_stack.flow import field_guide as FG
        ws = str(getattr(u, "worktree", "") or "").strip()
        guide = FG.for_unit(ctx.topics.dir(ctx.topic),
                            Path(ws) if ws else None, limit=800)
    except Exception:  # noqa: BLE001  # noqa: swallow（Field Guide 注入失败不阻断检查材料）
        guide = ""
    if guide:
        parts.append("### Field Guide（探索已证实事实/约束）\n"
                     + FG.without_heading(guide))
    human = _human_text(ctx, surface)
    if human:
        parts.append("### Human Directives\n" + _cap(human, 1000))
    governance = _governance_text(u)
    if governance:
        parts.append("### Governance\n" + _cap(governance, 800))
    siblings = inherit.get("sibling_contracts")
    if siblings:
        parts.append("### Sibling Contracts\n"
                     + PP.sibling_contracts_json(siblings, limit=1200))
    return "\n\n".join(parts)
