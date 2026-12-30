"""Checker 材料子域（从 quad_runner 小步拆出，行为等价）。

原样搬出：`_compact_unit_spec`/`_checker_unit_goal`/`_context_text`/
`_checker_contract_text`——checker 先看合同再看证据的材料拼装。
`quad_runner.py` 文件头 re-export，`QR._*` 引用面不变。
依赖：flow→flow（quad_verify_view._cap/quad_human_text）、contracts 仅注解。
"""

from __future__ import annotations

import json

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
    return PP.compact_context(u, field_limit=2400, total_limit=8000)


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
                           surface: str = "execute") -> str:
    """checker 合同摘要（前置材料）：task 契约+child_contract+人工/治理/兄弟。

    旧材料把 Task Specs/Inherit 排在 evidence/diff 之后，12K 头部
    截断先切合同。合同摘要有界且排最前，checker 先知道判什么。
    """
    from agent_stack.flow import prompt_pack as PP
    rows = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        rows.append({k: t.get(k) for k in (
            "id", "kind", "purpose", "goal", "deliverable", "write_set",
            "read_set", "verify_commands", "rubric", "depends_on",
            "approval", "requirement_ids") if t.get(k) not in (None, "", [])})
    inherit = u.inherit_context or {}
    parts = ["## Checker Contract（先核对交付是否对齐合同）"]
    if rows:
        parts.append("### Task Specs\n```json\n" + _cap(
            json.dumps(rows, ensure_ascii=False, sort_keys=True), 3600)
            + "\n```")
    weak = _weak_acceptance_block(tasks)
    if weak:
        parts.append(weak)
    child = inherit.get("child_contract")
    if child:
        parts.append("### child_contract\n" + _cap(
            json.dumps(child, ensure_ascii=False, sort_keys=True,
                       default=str), 1200))
    spec = _compact_unit_spec(u)
    if spec:
        parts.append("### Unit Spec\n" + _cap(
            json.dumps(spec, ensure_ascii=False, sort_keys=True,
                       default=str), 1000))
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
