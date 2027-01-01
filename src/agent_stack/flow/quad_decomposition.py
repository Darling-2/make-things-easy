"""Quad 拆分契约：C1 族内 task 分解、C4 族间 Unit 树覆盖。

为什么单独一层
--------------
提示词决定“模型应该想什么”，这一层决定“什么才算一份完整的拆分声明”。
语义判断（拆得对不对、覆盖够不够）仍由独立 Checker 负责；程序只检查
声明之间是否自洽、可调度、可追溯：

  · C4 细分的真闸门是 children 契约（依赖/重复/交付/验收）与构建类树的
    context + verification 责任面；aspects 覆盖矩阵的填表质量（孤儿、owner、
    evidence、词表）只进 warnings 交 Checker，不因仪式打回整份计划。
  · C1 的未知项须由任一 task 认领，或显式标 assumption/risk/fallback；
    purpose 只是路由提示、声明并行无独立对时调度自然串行，均只进 warnings。
    恒真 verify、缺 deliverable/验收等确定性契约仍硬拒。

本模块是纯函数：不读文件、不调用模型、不写状态。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from agent_stack.core import token_budget as _TB
from agent_stack.core import workspace_paths as WP
from agent_stack.flow.unit_tasks import (plan_parallelism,
                                         MIN_VERIFY_TIMEOUT, MAX_VERIFY_TIMEOUT)

#: 仍按旧契约调度（兼容运行中的 Topic）；新生成的必须满足本模块。
TREE_SCHEMA = "decomposition_v2"
MICRO_SCHEMA = "micro_plan_v2"

#: 子 Unit 的工作性质：kind 描述“这一块交付什么”，阶段另由 phase 表示。
CHILD_KINDS = frozenset({
    "discover",     # 调研 / 侦察 / 对比
    "environment",  # 运行、构建、部署环境与工具准备
    "design",       # 架构、接口、数据形状设计
    "build",        # 实现可交付产物
    "verify",       # 独立验证 / 验收剧本
    "integrate",    # 多来源集成
    "deliver",      # 打包、文档、发布
})

#: 项目解剖面。C4 用它们回答“这棵树有没有漏掉项目成立所需的东西”。
ASPECT_KINDS = frozenset({
    "situation",     # 现状、已有实现、数据与约束
    "environment",   # OS / 运行时 / 构建 / 部署环境
    "toolchain",     # 工具、版本、安装与使用方式
    "reference",     # 成熟项目 / 标准 / 竞品 / 许可证
    "architecture",  # 组件、边界、数据流
    "interface",     # 前后端 / 模块 / API 契约
    "implementation",# 实现切片
    "verification",  # 验收方式与证据责任方
    "delivery",      # 打包、文档、交接
    "constraint",    # 权限、合规、预算、人工决策
})

ASPECT_STATUSES = frozenset({
    "covered_by_child",   # 由某个子 Unit 负责
    "covered_by_parent",  # 由父级集成 / E1 / C3 负责
    "resolved",           # 已有报告、文件、证据解决
    "not_applicable",     # 与本目标无关，必须写理由
})

#: 只要树里有这些子单元，就必须交代“现状/环境/工具/参考”与“验证”。
BUILD_CHILD_KINDS = frozenset({"build", "integrate", "deliver"})
CONTEXT_ASPECTS = frozenset({"situation", "environment", "toolchain", "reference"})

#: 递归树的两类子节点（与领域词无关，只看工作性质）：
#:   inquiry  —— 本地调研 / 参照 / 设计（外部案例、规律、成熟工具、方案）
#:   production —— 实际产出交付物
#: 生产型领域分支在进入制作前必须有本地 inquiry 依据（调研任务或子 Unit），
#: 不能仅凭父级摘要/模型记忆直接开工。
INQUIRY_CHILD_KINDS = frozenset({"discover", "reference", "design"})
PRODUCTION_CHILD_KINDS = frozenset({"build", "integrate"})
#: 写集条目/交付物条数至少这么多才算「多产物领域分支」；单产物小任务不强制。
DOMAIN_BRANCH_MIN_SURFACE = 2


def scope_surface(spec: dict | None) -> int:
    """粗略衡量一个 Unit 的交付面大小（写集路径数 / 交付物条目数取大）。"""
    spec = spec if isinstance(spec, dict) else {}
    paths = {str(x).strip() for x in (spec.get("write_set") or [])
             if str(x).strip()}
    deliverable = str(spec.get("deliverable") or "")
    parts = [x for x in re.split(r"[、；;\n]", deliverable) if x.strip()]
    return max(len(paths), len(parts))


def is_domain_branch(spec: dict | None, depth: int) -> bool:
    """是否是「生产型领域分支」：根的直接子 Unit、制作类、交付面大。

    交付面大 = 多写集/多交付物条目，或预算预估本身是大任务量级
    （tokens≥20 万 或 calls≥20；来自 C4 规模预估）。单产物小任务不触发。
    """
    if int(depth or 0) != 1:
        return False
    spec = spec if isinstance(spec, dict) else {}
    kind = str(spec.get("kind") or "").strip().lower()
    if kind not in PRODUCTION_CHILD_KINDS:
        return False
    if scope_surface(spec) >= DOMAIN_BRANCH_MIN_SURFACE:
        return True
    est = spec.get("estimates") if isinstance(spec.get("estimates"), dict) else {}
    try:
        return (float(est.get("tokens") or 0) >= 200_000
                or float(est.get("calls") or 0) >= 20)
    except (TypeError, ValueError):  # noqa: swallow（脏预估按非大任务）
        return False


def _depends_inquiry(name: str, deps_by: dict[str, list[str]],
                     inquiry: set[str], seen: set[str]) -> bool:
    """沿 sibling depends_on 传递判断是否依赖某个 inquiry 子 Unit。"""
    for dep in deps_by.get(name) or []:
        dep = str(dep or "").strip()
        if not dep or dep in seen:
            continue
        if dep in inquiry:
            return True
        seen.add(dep)
        if _depends_inquiry(dep, deps_by, inquiry, seen):
            return True
    return False


def grounding_split_problem(decision: dict) -> str:
    """领域分支拆分的本地调研/设计依据契约；返回问题文本或空串。

    要求：
      1. 至少一个 inquiry 子 Unit（discover/reference/design）；
      2. 至少一个 production 子 Unit（build/integrate）；
      3. 每个 production 子 Unit 沿 depends_on 传递依赖至少一个 inquiry 子 Unit
         （先调研设计、后制作；否则调研白做/制作凭空猜）。
    """
    children = [c for c in (decision.get("children") or [])
                if isinstance(c, dict)]
    if len(children) < 2:
        return "领域分支至少需要 2 个子 Unit（调研/设计 + 交付）"
    kinds = {str(c.get("name") or ""): str(c.get("kind") or "").lower()
             for c in children}
    inquiry = {n for n, k in kinds.items() if k in INQUIRY_CHILD_KINDS}
    production = {n for n, k in kinds.items() if k in PRODUCTION_CHILD_KINDS}
    if not inquiry or not production:
        return ("生产型领域分支缺少本地调研/设计依据：children 需至少包含一个 "
                "discover/reference/design 子 Unit（调研外部案例、规律、成熟工具"
                "与可行方案）和一个 build/integrate 交付子 Unit")
    deps_by = {
        str(c.get("name") or ""): [
            str(d) for d in (c.get("depends_on") or []) if str(d).strip()]
        for c in children}
    missing = sorted(n for n in production
                     if not _depends_inquiry(n, deps_by, inquiry, set()))
    if missing:
        return (f"生产子 Unit {missing} 未依赖调研/设计子 Unit："
                "请用 depends_on 让制作基于本地调研结论（先调研设计、后制作）")
    return ""

TASK_PURPOSES = frozenset({
    "discover", "environment", "reference", "design",
    "build", "verify", "integrate", "deliver",
})
EXPLORER_PURPOSES = frozenset({"discover", "environment", "reference", "design"})
EXECUTOR_PURPOSES = frozenset({"environment", "build", "verify", "integrate", "deliver"})
UNKNOWN_AREAS = frozenset({
    "situation", "environment", "toolchain", "reference",
    "architecture", "interface", "risk",
})

#: 规划 JSON 比一次判断大得多。推理模型的 reasoning tokens 也计入
#: max_tokens：真实规划/复规划提示词约 1.1-1.3 万字符，4096 会被推理
#: 耗尽而返回空内容。数值收口在 core.token_budget（全系统一档）。
PLAN_MAX_TOKENS = _TB.PLAN_TOKENS
TREE_MAX_TOKENS = _TB.PLAN_TOKENS

#: “已解决 / 不适用 / 父级负责”不能只写一个词。低于这个长度视为没写。
_MIN_REASON = 8

#: 一次拆分的硬上限。预算会先限制 Unit 总数；这里防的是没有预算上限时
#: 模型一次吐出几十个子节点，把树和上下文同时撑爆。
MAX_CHILDREN = 12
MAX_ASPECTS = 24

#: 字段长度上限。超过就拒绝并让规划者收敛，不静默截断语义。
MAX_GOAL = 800
MAX_DELIVERABLE = 600
MAX_ACCEPTANCE = 600
MAX_QUESTION = 400
MAX_EVIDENCE = 1200
MAX_REASON = 1200
MAX_UNKNOWN_QUESTION = 400
MAX_TASK_DELIVERABLE = 600
MAX_PARALLEL_REASON = 600

#: 决策/计划的整体 JSON 上限。Checker 材料默认截断到 12000 字符；如果
#: 决策本身就把预算吃光，覆盖矩阵会在检查者那里被截掉——这等于没交。
MAX_TREE_JSON = 10000
MAX_PLAN_JSON = 9000


def tree_schema_active(decision: dict) -> bool:
    return (isinstance(decision, dict)
            and _text(decision.get("schema")).lower() == TREE_SCHEMA)


def micro_schema_active(plan: dict) -> bool:
    return (isinstance(plan, dict)
            and _text(plan.get("schema")).lower() == MICRO_SCHEMA)


def _text(value) -> str:
    return str(value or "").strip()


def _flag(value) -> bool:
    """布尔读法：JSON true / 字符串 "true"/"1" 都算开。"""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _unique_nonempty(rows: list[dict], key: str, label: str) -> tuple[list[str], list[str]]:
    values: list[str] = []
    problems: list[str] = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            problems.append(f"第 {i} 个{label}不是对象")
            continue
        value = _text(row.get(key))
        if not value:
            problems.append(f"第 {i} 个{label}缺 {key}")
        elif value in values:
            problems.append(f"{label} {key} 重复：{value}")
        else:
            values.append(value)
    return values, problems


def _child_identity(index: int, child: dict, existing: set[str],
                    sibling_refs: set[str], bad: list[str]) -> tuple[str, str, str]:
    label = _text(child.get("name")) or f"第 {index} 个子单元"
    name = _text(child.get("name"))
    if name and existing and name in existing:
        bad.append(f"{label} 与已有 Unit ID 重名；子单元 name 必须唯一")
    sibling_id = _text(child.get("unit_id"))
    if sibling_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", sibling_id):
            bad.append(f"{label} 的 unit_id 非法：{sibling_id!r}")
        sibling_refs.add(sibling_id)
    return label, name, sibling_id


def _child_goal_check(label: str, goal: str, parent_goal: str,
                      goals: list[str], bad: list[str], warn) -> None:
    if not goal:
        bad.append(f"{label} 缺 goal")
    elif goal == _text(parent_goal):
        bad.append(f"{label} 的 goal 与父目标完全相同，没有产生分解")
    elif goal in goals:
        bad.append(f"子目标重复：{goal}")
    else:
        if len(goal) > MAX_GOAL:
            warn(f"{label} 的 goal 超过 {MAX_GOAL} 字符（建议收敛，不阻塞）")
        goals.append(goal)


def _child_contract_fields(label: str, child: dict, bad: list[str],
                           warn) -> tuple[str, bool, str]:
    kind = _text(child.get("kind")).lower()
    kind_ok = kind in CHILD_KINDS
    if not kind_ok:
        bad.append(f"{label} 的 kind={kind!r} 不在 {sorted(CHILD_KINDS)}")
    deliverable = _text(child.get("deliverable"))
    if not deliverable:
        bad.append(f"{label} 缺 deliverable（这一块最终可检查的产物）")
    elif len(deliverable) > MAX_DELIVERABLE:
        warn(f"{label} 的 deliverable 超过 {MAX_DELIVERABLE} 字符（建议收敛，不阻塞）")
    acceptance = _text(child.get("acceptance"))
    if not acceptance:
        bad.append(f"{label} 缺 acceptance（可观察的验收方式）")
    elif len(acceptance) > MAX_ACCEPTANCE:
        warn(f"{label} 的 acceptance 超过 {MAX_ACCEPTANCE} 字符（建议收敛，不阻塞）")
    return kind, kind_ok, deliverable


def _child_dependency_list(label: str, child: dict,
                           bad: list[str]) -> list[str]:
    raw_deps = child.get("depends_on")
    if raw_deps is None:
        return []
    if not isinstance(raw_deps, list):
        bad.append(f"{label} 的 depends_on 必须是数组")
        return []
    if len(raw_deps) > 16:
        bad.append(f"{label} 的 depends_on 最多 16 项")
    deps: list[str] = []
    for j, dep in enumerate(raw_deps, 1):
        if not isinstance(dep, str):
            bad.append(f"{label} 的 depends_on 第 {j} 项必须是字符串")
            continue
        dep = dep.strip()
        if not dep:
            continue
        if dep in deps:
            bad.append(f"{label} 的 depends_on 重复：{dep}")
        else:
            deps.append(dep)
    return deps


def _child_aux_fields(label: str, child: dict, bad: list[str]) -> None:
    constraints = child.get("constraints")
    if constraints is not None and not isinstance(constraints, dict):
        bad.append(f"{label} 的 constraints 必须是对象")
    affinity = child.get("session_affinity")
    if affinity is not None and not isinstance(affinity, str):
        bad.append(f"{label} 的 session_affinity 必须是字符串")


def _check_child_entries(children: list, parent_goal: str, existing: set[str],
                         bad: list[str], warn) -> dict:
    """校验子单元自身字段并收集依赖/引用图输入。"""
    names, name_problems = _unique_nonempty(children, "name", "子单元")
    bad.extend(name_problems)
    goals: list[str] = []
    deliverables: dict[str, str] = {}
    child_kinds: set[str] = set()
    deps_by_child: dict[str, list[str]] = {}
    own_refs: dict[str, set[str]] = {}
    sibling_refs: set[str] = set(names)
    for i, child in enumerate(children, 1):
        if not isinstance(child, dict):
            continue
        label, name, sibling_id = _child_identity(
            i, child, existing, sibling_refs, bad)
        goal = _text(child.get("goal"))
        _child_goal_check(label, goal, parent_goal, goals, bad, warn)
        kind, kind_ok, deliverable = _child_contract_fields(
            label, child, bad, warn)
        if kind_ok:
            child_kinds.add(kind)
        deps = _child_dependency_list(label, child, bad)
        deps_by_child[name or label] = deps
        own_refs[name or label] = {x for x in (name, sibling_id) if x}
        _child_aux_fields(label, child, bad)
        if deliverable and kind in BUILD_CHILD_KINDS:
            key = deliverable.replace("\\", "/").lower()
            if key in deliverables:
                bad.append(f"{label} 与 {deliverables[key]} 的 deliverable 相同：拆分重叠")
            else:
                deliverables[key] = label
    return {
        "names": names,
        "child_kinds": child_kinds,
        "deps_by_child": deps_by_child,
        "own_refs": own_refs,
        "sibling_refs": sibling_refs,
    }


def _check_child_dependencies(deps_by_child: dict, own_refs: dict,
                              sibling_refs: set[str], allowed_unit_ids,
                              allowed: set[str], bad: list[str]) -> None:
    """依赖引用只能指向同批兄弟或上下文允许的已有 Unit。"""
    for label, deps in deps_by_child.items():
        for dep in deps:
            if dep in (own_refs.get(label) or {label}):
                bad.append(f"{label} 不允许自依赖")
            elif (allowed_unit_ids is not None
                  and dep not in sibling_refs and dep not in allowed):
                bad.append(f"{label} 的依赖不存在或不可引用：{dep}")


def _check_exports(children: list, known_refs: set[str],
                   bad: list[str]) -> dict[str, str]:
    """校验兄弟接口 exports / consume_exports 声明，返回 export key→owner。"""
    export_keys: dict[str, str] = {}
    for i, child in enumerate(children, 1):
        if not isinstance(child, dict):
            continue
        label = _text(child.get("name")) or f"第 {i} 个子单元"
        own = {_text(child.get("name")), _text(child.get("unit_id"))}
        exports = child.get("exports")
        if exports is not None:
            if not isinstance(exports, list):
                bad.append(f"{label} 的 exports 必须是数组")
            else:
                for j, item in enumerate(exports, 1):
                    if not isinstance(item, dict):
                        bad.append(f"{label} 的 exports 第 {j} 项必须是对象")
                        continue
                    key = _text(item.get("key"))
                    if not key or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", key):
                        bad.append(f"{label} 的 exports 第 {j} 项 key 非法：{key!r}")
                    elif key in export_keys:
                        bad.append(f"export key 重复：{key}（{export_keys[key]} 与 {label}）")
                    else:
                        export_keys[key] = label
        consume = child.get("consume_exports")
        if consume is not None:
            if not isinstance(consume, list):
                bad.append(f"{label} 的 consume_exports 必须是数组")
            else:
                for j, item in enumerate(consume, 1):
                    if not isinstance(item, dict):
                        bad.append(f"{label} 的 consume_exports 第 {j} 项必须是对象")
                        continue
                    key = _text(item.get("key"))
                    src = _text(item.get("from"))
                    if not key:
                        bad.append(f"{label} 的 consume_exports 第 {j} 项缺 key")
                    if not src or src not in known_refs:
                        bad.append(f"{label} 的 consume_exports 第 {j} 项 from 不存在：{src!r}")
                    elif src in own:
                        bad.append(f"{label} 不允许消费自己的导出：{key}")
    return export_keys


def _check_contracts(raw_contracts, known_refs: set[str], bad: list[str]) -> None:
    if raw_contracts is None:
        return
    if not isinstance(raw_contracts, list):
        bad.append("C4 决策的 contracts 必须是数组")
        return
    seen_contracts: set[tuple] = set()
    for i, item in enumerate(raw_contracts, 1):
        if not isinstance(item, dict):
            bad.append(f"contracts 第 {i} 项必须是对象")
            continue
        provider = _text(item.get("provider_id"))
        consumer = _text(item.get("consumer_id"))
        iface = _text(item.get("interface_name"))
        if not provider or provider not in known_refs:
            bad.append(f"contracts 第 {i} 项 provider_id 不存在：{provider!r}")
        if not consumer or consumer not in known_refs:
            bad.append(f"contracts 第 {i} 项 consumer_id 不存在：{consumer!r}")
        if not iface:
            bad.append(f"contracts 第 {i} 项缺 interface_name")
        triple = (provider, consumer, iface)
        if triple in seen_contracts:
            bad.append(f"contracts 第 {i} 项重复：{provider}->{consumer}:{iface}")
        seen_contracts.add(triple)


def _check_dependency_cycles(children: list, deps_by_child: dict,
                             bad: list[str]) -> None:
    ref_to_child: dict[str, str] = {}
    for child in children:
        if not isinstance(child, dict):
            continue
        name = _text(child.get("name"))
        if not name:
            continue
        ref_to_child[name] = name
        sibling_id = _text(child.get("unit_id"))
        if sibling_id:
            ref_to_child[sibling_id] = name
    graph = {label: [ref_to_child[d] for d in deps if d in ref_to_child]
             for label, deps in deps_by_child.items()}
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(node: str) -> None:
        if node in visiting:
            bad.append(f"子单元依赖成环：{node}")
            return
        if node in visited:
            return
        visiting.add(node)
        for dep in graph.get(node, []):
            _visit(dep)
        visiting.remove(node)
        visited.add(node)

    for node in graph:
        _visit(node)


def _validate_single_aspect(aspect, i: int, names: list[str], *,
                            aspect_ids: set, aspect_kinds: set, owned: set,
                            bad: list[str], warn) -> None:
    if not isinstance(aspect, dict):
        bad.append(f"第 {i} 个 aspect 不是对象")
        return
    aid = _text(aspect.get("id"))
    label = aid or f"第 {i} 个 aspect"
    if not aid:
        warn(f"{label} 缺 id（软提示，不阻塞）")
    elif aid in aspect_ids:
        warn(f"aspect id 重复：{aid}（软提示，不阻塞）")
    else:
        aspect_ids.add(aid)
    kind = _text(aspect.get("kind")).lower()
    if kind not in ASPECT_KINDS:
        warn(f"{label} 的 kind={kind!r} 不在项目解剖词表（软提示，不阻塞）")
    else:
        aspect_kinds.add(kind)
    question = _text(aspect.get("question"))
    if not question:
        bad.append(f"{label} 缺 question（这个方面要回答/准备什么）")
    elif len(question) > MAX_QUESTION:
        warn(f"{label} 的 question 超过 {MAX_QUESTION} 字符（建议收敛，不阻塞）")
    status = _text(aspect.get("status")).lower()
    if status not in ASPECT_STATUSES:
        warn(f"{label} 的 status={status!r} 不在 {sorted(ASPECT_STATUSES)}"
             "（软提示，不阻塞）")
        return
    owner = _text(aspect.get("owner"))
    evidence = _text(aspect.get("evidence"))
    if len(evidence) > MAX_EVIDENCE:
        warn(f"{label} 的 evidence 超过 {MAX_EVIDENCE} 字符（建议收敛，不阻塞）")
    if status == "covered_by_child":
        if not owner:
            warn(f"{label} 标为 covered_by_child 但缺 owner（软提示，不阻塞）")
        elif owner not in names:
            warn(f"{label} 的 owner={owner!r} 不是本次 children 的 name"
                 "（软提示，不阻塞）")
        else:
            owned.add(owner)
    elif status == "covered_by_parent":
        if len(evidence) < _MIN_REASON:
            warn(f"{label} 标为 covered_by_parent 但没写清父级如何验收"
                 "（软提示，不阻塞）")
    elif status == "resolved":
        if len(evidence) < _MIN_REASON:
            warn(f"{label} 标为 resolved 但没有可核对 evidence（软提示，不阻塞）")
    else:  # not_applicable
        if len(evidence) < _MIN_REASON:
            warn(f"{label} 标为 not_applicable 但没写理由（软提示，不阻塞）")


def _check_aspects(aspects: list, names: list[str], bad: list[str], warn) -> tuple[set[str], list]:
    """校验 aspects 覆盖矩阵（大部分只 warn，缺 question 等硬拒）。"""
    aspect_ids: set[str] = set()
    aspect_kinds: set[str] = set()
    owned: set[str] = set()
    for i, aspect in enumerate(aspects, 1):
        _validate_single_aspect(
            aspect, i, names, aspect_ids=aspect_ids,
            aspect_kinds=aspect_kinds, owned=owned, bad=bad, warn=warn)
    if names and aspects:
        orphans = [name for name in names if name not in owned]
        if orphans:
            warn(f"没有 aspect 认领的子单元：{orphans}（软提示，覆盖交 Checker）")
    verify = [a for a in aspects if isinstance(a, dict)
              and _text(a.get("kind")).lower() == "verification"]
    return aspect_kinds, verify


def _copies_parent_scope(child_paths: list[str], parent_paths: list[str],
                         directory_roots: list[str]) -> bool:
    if set(child_paths) == set(parent_paths):
        return True
    if not directory_roots:
        return False
    parent_covered = all(
        any(WP.path_contains(child_path, parent)
            for child_path in child_paths)
        for parent in directory_roots)
    child_covered = all(
        any(WP.path_contains(parent, child_path)
            for parent in directory_roots)
        for child_path in child_paths)
    return parent_covered and child_covered


def _write_set_shrinkage_issues(parent_write_set, children: list,
                               bad: list[str]) -> None:
    if not parent_write_set:
        return
    try:
        parent_paths = WP.normalize_write_set(parent_write_set)
    except ValueError as exc:
        bad.append(f"父级 write_set 非法：{exc}")
        return
    directory_roots = [path for path in parent_paths if not Path(path).suffix]
    builds: list[tuple[str, list[str]]] = []
    for child in children:
        if not isinstance(child, dict) or _text(child.get("kind")).lower() != "build":
            continue
        name = _text(child.get("name")) or "build 子单元"
        try:
            child_paths = WP.normalize_write_set(child.get("write_set") or [])
        except ValueError as exc:
            bad.append(f"{name} 的 write_set 非法：{exc}")
            continue
        if not child_paths:
            bad.append(f"{name} 缺 write_set，无法证明子写集严格收缩")
            continue
        outside = [path for path in child_paths
                   if path not in parent_paths and not any(
                       WP.path_contains(parent, path)
                       for parent in directory_roots)]
        if outside and (directory_roots or len(parent_paths) > 1):
            bad.append(f"{name} 的 write_set 超出父级范围：{outside[:3]}")
            continue
        builds.append((name, child_paths))
    non_build_siblings = any(
        isinstance(child, dict)
        and _text(child.get("kind")).lower() != "build"
        for child in children)
    for name, child_paths in builds:
        if not _copies_parent_scope(child_paths, parent_paths, directory_roots):
            continue
        if len(builds) == 1 and non_build_siblings:
            continue
        bad.append(f"{name} 的 write_set 与父级相同，拒绝空套娃")


def _u0_contracts_issues(children: list, contracts, ready_contracts,
                          bad: list[str]) -> None:
    if ready_contracts:
        return
    build_nodes: dict[str, dict] = {}
    node_by_ref: dict[str, str] = {}
    for child in children:
        if not isinstance(child, dict):
            continue
        refs = {_text(child.get("name")), _text(child.get("unit_id"))} - {""}
        node = _text(child.get("name")) or _text(child.get("unit_id"))
        for ref in refs:
            node_by_ref[ref] = node
        if _text(child.get("kind")).lower() == "build":
            build_nodes[node] = child
    if len(build_nodes) < 2:
        return
    exported_keys: set[str] = set()
    for child in children:
        if not isinstance(child, dict):
            continue
        for row in child.get("exports") or []:
            if isinstance(row, dict) and _text(row.get("key")):
                exported_keys.add(_text(row.get("key")))
    coupled: set[str] = set()
    for child in children:
        if not isinstance(child, dict) or _text(child.get("kind")).lower() != "build":
            continue
        node = _text(child.get("name")) or _text(child.get("unit_id"))
        for row in child.get("consume_exports") or []:
            if not isinstance(row, dict):
                continue
            src = node_by_ref.get(_text(row.get("from")), "")
            key = _text(row.get("key"))
            if (src in build_nodes and src != node and key
                    and key not in exported_keys):
                coupled.update((src, node))
    for row in contracts or []:
        if not isinstance(row, dict):
            continue
        provider = node_by_ref.get(_text(row.get("provider_id")), "")
        consumer = node_by_ref.get(_text(row.get("consumer_id")), "")
        key = _text(row.get("interface_name"))
        if (provider in build_nodes and consumer in build_nodes
                and provider != consumer
                and not (key and key in exported_keys)):
            coupled.update((provider, consumer))
    if len(coupled) < 2:
        return
    contract_node = next((child for child in children
                          if isinstance(child, dict)
                          and _text(child.get("name")) == "u0_contracts"), None)
    if contract_node is None or _text(contract_node.get("kind")).lower() != "design":
        bad.append("跨 build 子单元接口耦合且无 READY 契约：必须新增 kind=design 的 u0_contracts")
        return
    contract_refs = {_text(contract_node.get("name")),
                     _text(contract_node.get("unit_id"))} - {""}
    if contract_node.get("depends_on"):
        bad.append("u0_contracts 必须无前置依赖，作为第 0 波契约设计节点")
    missing = sorted(
        node for node in coupled
        if not (set(map(_text, build_nodes[node].get("depends_on") or []))
                & contract_refs))
    if missing:
        bad.append(f"耦合 build 子单元必须依赖 u0_contracts：{missing[:6]}")


def tree_problems(decision: dict, *, parent_goal: str = "",
                  existing_unit_ids: set[str] | None = None,
                  allowed_unit_ids: set[str] | None = None,
                  parent_write_set: list[str] | None = None,
                  ready_contracts: list[dict] | None = None,
                  warnings: list[str] | None = None) -> list[str]:
    """C4 细分决策的确定性契约。返回问题列表；空列表 = 结构上可落地。

    只检查“声明是否完整、互相引用是否成立”；某个子目标是否真的必要、
    aspect 是否覆盖充分，交给 C4 Checker 判断。
    字段长度 / JSON 体积等“官僚上限”降级为 warnings（仅记录，不打回）。

    `existing_unit_ids`：本 Topic 已有的 Unit ID，用来拦子单元重名。
    `allowed_unit_ids`：跨父级依赖允许引用的 Unit ID（不含祖先/失败/退役）。
    传 None 表示没有上下文可查（纯单测），只检查同一批子节点之间的依赖。
    """
    if not tree_schema_active(decision):
        return []
    bad: list[str] = []
    soft: list[str] = warnings if warnings is not None else []

    def warn(message: str) -> None:
        soft.append(message)

    reason = _text(decision.get("reason"))
    if not reason:
        bad.append("C4 决策缺 reason：必须说明为什么拆 / 转执行 / 收尾")
    elif len(reason) > MAX_REASON:
        warn(f"C4 reason 超过 {MAX_REASON} 字符（建议收敛，不阻塞）")
    size = len(json.dumps(decision, ensure_ascii=False, sort_keys=True))
    if size > MAX_TREE_JSON:
        warn(f"C4 决策 JSON 超过 {MAX_TREE_JSON} 字符（当前 {size}）；建议长材料放文件")
    if not _flag(decision.get("subdivide")):
        return bad

    children = decision.get("children")
    if not isinstance(children, list):
        return bad + ["C4 细分决策的 children 必须是数组"]
    if len(children) < 2:
        bad.append("细分至少需要 2 个可独立交付的子目标；拒绝线性拆链")
    if len(children) > MAX_CHILDREN:
        bad.append(f"一次细分最多 {MAX_CHILDREN} 个子单元；更多目标请拆成两层")
    existing = set(existing_unit_ids or ())
    allowed = set(allowed_unit_ids or ())
    parsed = _check_child_entries(children, parent_goal, existing, bad, warn)
    deps_by_child = parsed["deps_by_child"]
    _check_child_dependencies(deps_by_child, parsed["own_refs"],
                              parsed["sibling_refs"], allowed_unit_ids,
                              allowed, bad)
    known_refs = set(parsed["sibling_refs"]) | set(deps_by_child)
    _check_exports(children, known_refs, bad)
    _check_contracts(decision.get("contracts"), known_refs, bad)
    _check_dependency_cycles(children, deps_by_child, bad)
    _write_set_shrinkage_issues(parent_write_set, children, bad)
    _u0_contracts_issues(
        children, decision.get("contracts"), ready_contracts, bad)

    aspects = decision.get("aspects")
    if not isinstance(aspects, list) or not aspects:
        warn("C4 细分未给出 aspects 覆盖矩阵（现状/环境/工具/参考/实现/验证…；"
             "软提示，覆盖充分性交 Checker）")
        aspects = []
    if len(aspects) > MAX_ASPECTS:
        bad.append(f"aspects 最多 {MAX_ASPECTS} 项；覆盖矩阵要收敛，不是清单越长越好")
    aspect_kinds, verify = _check_aspects(aspects, parsed["names"], bad, warn)
    if parsed["child_kinds"] & BUILD_CHILD_KINDS:
        if not aspect_kinds & CONTEXT_ASPECTS:
            bad.append("要构建的树必须交代现状/环境/工具/参考项目之一"
                       "（aspects 缺 context 面）")
        if not verify:
            bad.append("要构建的树必须交代 verification：由子单元、父级集成"
                       "还是已有证据负责")
        elif all(_text(a.get("status")).lower() == "not_applicable" for a in verify):
            bad.append("构建类树的 verification 不能标 not_applicable："
                       "至少要有验收责任方")
    return bad

def _independence_pairs(tasks: list[dict]) -> list[tuple[str, str]]:
    """同一阶段内写集不相交、互不依赖的 task 对。"""
    by_id = {task["id"]: task for task in tasks}
    closures: dict[str, set[str]] = {}

    def closure(task_id: str) -> set[str]:
        if task_id in closures:
            return closures[task_id]
        seen: set[str] = set()
        stack = list(by_id[task_id].get("depends_on") or [])
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in by_id:
                continue
            seen.add(cur)
            stack.extend(by_id[cur].get("depends_on") or [])
        closures[task_id] = seen
        return seen

    pairs: list[tuple[str, str]] = []
    for i, left in enumerate(tasks):
        for right in tasks[i + 1:]:
            if left["kind"] != right["kind"]:
                continue
            if left["id"] in closure(right["id"]) or right["id"] in closure(left["id"]):
                continue
            if WP.write_sets_overlap(left.get("write_set") or [],
                                     right.get("write_set") or []):
                continue
            pairs.append((left["id"], right["id"]))
    return pairs


def _micro_restate_issues(plan: dict, soft: list[str], *, goal: str = "",
                          bad: list[str] | None = None) -> None:
    """意图复述（restate）软提示；例外是照抄硬闸：去空白标点后逐字相同进 bad。"""
    restate = plan.get("restate")
    if not isinstance(restate, dict):
        soft.append("C1 计划缺 restate 目标复述（软提示）：先用自己的话写清 "
                    "goal/success/gaps，供 C1 对照任务书核对意图一致")
        return
    goal_text = _text(restate.get("goal"))
    if len(goal_text) < 8:
        soft.append("restate.goal 为空或太短（软提示）：用自己的话复述要达成的结果，"
                    "不是照抄 goal 原句")
    raw_goal = re.sub(r"[\s\W_]+", "", str(goal or ""), flags=re.UNICODE)
    raw_restate = re.sub(r"[\s\W_]+", "", goal_text, flags=re.UNICODE)
    if raw_goal and len(raw_goal) >= 20 and raw_restate == raw_goal \
            and bad is not None:
        bad.append("restate.goal 与原始目标逐字相同（in-your-own-words 硬闸）："
                   "请用自己的话拆解真实意图与成功判据，不要照抄 goal 原句")
    if not _text(restate.get("success")):
        soft.append("restate.success 为空（软提示）：写清怎样算成功/可观察的验收判据")
    gaps = restate.get("gaps")
    if gaps is not None and not isinstance(gaps, list):
        soft.append("restate.gaps 应为字符串列表（软提示）")


def _micro_header_issues(plan: dict, bad: list[str], soft: list[str],
                         *, goal: str = "") -> None:
    size = len(json.dumps(plan, ensure_ascii=False, sort_keys=True))
    if size > MAX_PLAN_JSON:
        soft.append(f"C1 计划 JSON 超过 {MAX_PLAN_JSON} 字符（当前 {size}）；建议长材料放文件")
    _micro_restate_issues(plan, soft, goal=goal, bad=bad)
    if "verify_timeout_s" not in plan:
        return
    raw_timeout = plan.get("verify_timeout_s")
    try:
        timeout_value = int(raw_timeout)
    except (TypeError, ValueError):
        timeout_value = 0
    if (isinstance(raw_timeout, bool)
            or not MIN_VERIFY_TIMEOUT <= timeout_value <= MAX_VERIFY_TIMEOUT):
        bad.append(f"verify_timeout_s 必须是 {MIN_VERIFY_TIMEOUT}.."
                   f"{MAX_VERIFY_TIMEOUT} 的整数")


def _micro_verify_issues(tid: str, task: dict, bad: list[str]) -> None:
    from agent_stack.flow.unit_tasks import task_track
    track = task_track(task)
    given = [str(c).strip() for c in (task.get("verify_commands") or [])
             if str(c).strip()]
    rubric = [str(r).strip() for r in (task.get("rubric") or [])
              if str(r).strip()]
    if task["kind"] == "executor":
        from agent_stack.flow import plan_check as PC
        if track == "command":
            if not given:
                bad.append(f"{tid} 缺 verify_commands（代码/工程类 executor 必须声明"
                           "至少一条可执行、能失败的验收命令；不能只靠执行者自述）")
            else:
                for c in given:
                    why = (PC.toothless_verify(c) or PC.placeholder_verify(c)
                           or PC._malformed_verify(c))
                    if why:
                        bad.append(f"{tid} 的 verify_commands 有一条无效命令"
                                   f"（{why}）：{c[:80]!r}；要能失败、非占位、"
                                   "语法可解析的验收命令")
        elif not rubric and not given:
            bad.append(f"{tid} 缺 rubric（调研/设计/文档类 executor 用结构化"
                       "证据核验清单；不再要求无意义的 grep 命令）")
    elif given:
        from agent_stack.flow import plan_check as PC
        for c in given:
            why = (PC.toothless_verify(c) or PC.placeholder_verify(c)
                   or PC._malformed_verify(c))
            if why:
                bad.append(f"{tid} 的 verify_commands 有一条无效命令"
                           f"（{why}）：{c[:80]!r}")


def _micro_task_issues(task: dict, bad: list[str], soft: list[str]) -> None:
    tid = task["id"]
    try:
        arena_k = int(task.get("arena_k") or 0)
    except (TypeError, ValueError):  # noqa: swallow（arena_k 脏值按未开启处理，退回单候选）
        arena_k = 0
    if arena_k > 1:
        from agent_stack.flow.arena import experiment_enabled
        if not experiment_enabled():
            bad.append(f"{tid} 的 arena_k>1 仅允许显式实验模式")
    purpose = _text(task.get("purpose")).lower()
    allowed = (EXPLORER_PURPOSES if task["kind"] == "explorer"
               else EXECUTOR_PURPOSES)
    if purpose not in TASK_PURPOSES:
        soft.append(f"{tid} 缺 purpose 或不在词表（{sorted(TASK_PURPOSES)}；"
                    "路由提示，不阻塞）")
    elif purpose not in allowed:
        soft.append(f"{tid} 的 purpose={purpose!r} 与 kind={task['kind']} 不匹配"
                    "（路由提示，不阻塞）")
    deliverable = _text(task.get("deliverable"))
    if not deliverable:
        bad.append(f"{tid} 缺 deliverable（本 task 最终可检查的产物）")
    elif len(deliverable) > MAX_TASK_DELIVERABLE:
        soft.append(f"{tid} 的 deliverable 超过 {MAX_TASK_DELIVERABLE} 字符（建议收敛，不阻塞）")
    if not task.get("write_set"):
        soft.append(f"{tid} 未声明 write_set（软指引；不阻塞，冲突由乐观合并处理）")
    _micro_verify_issues(tid, task, bad)


def _micro_unknown_issues(plan: dict, by_id: dict, bad: list[str],
                          soft: list[str]) -> None:
    unknowns = plan.get("unknowns")
    if unknowns is None:
        return
    if not isinstance(unknowns, list):
        bad.append("unknowns 必须是数组")
        return
    if len(unknowns) > 24:
        bad.append("unknowns 最多 24 项；先收敛到会阻断实现的关键未知")
    seen: set[str] = set()
    for i, item in enumerate(unknowns, 1):
        if not isinstance(item, dict):
            bad.append(f"第 {i} 个未知项不是对象")
            continue
        uid = _text(item.get("id")) or f"u{i}"
        if uid in seen:
            bad.append(f"未知项 id 重复：{uid}")
        seen.add(uid)
        question = _text(item.get("question"))
        if not question:
            bad.append(f"未知项 {uid} 缺 question")
        elif len(question) > MAX_UNKNOWN_QUESTION:
            soft.append(f"未知项 {uid} 的 question 超过 {MAX_UNKNOWN_QUESTION} 字符（不阻塞）")
        area = _text(item.get("area")).lower()
        if area and area not in UNKNOWN_AREAS:
            bad.append(f"未知项 {uid} 的 area={area!r} 不在词表")
        probe = _text(item.get("resolved_by"))
        if probe:
            if probe not in by_id:
                bad.append(f"未知项 {uid} 的 resolved_by={probe!r} 不是本计划的 task")
        elif any(_text(item.get(key))
                 for key in ("assumption", "risk", "fallback")):
            soft.append(f"未知项 {uid} 无 task 认领，已标 assumption/risk/fallback"
                        "（软提示，假设是否成立交 Checker）")
        else:
            bad.append(f"未知项 {uid} 没有 task 认领，也没有标 "
                       "assumption/risk/fallback；等于带着未验证假设开工")


def _micro_parallel_reason_issues(plan: dict, soft: list[str]) -> None:
    parallel_reason = _text(plan.get("parallel_reason"))
    if not parallel_reason:
        soft.append("声明并行但缺 parallel_reason（软提示：建议写清可并行收益）")
    elif len(parallel_reason) > MAX_PARALLEL_REASON:
        soft.append(f"parallel_reason 超过 {MAX_PARALLEL_REASON} 字符（建议收敛，不阻塞）")


def _micro_serial_reason_issues(plan: dict, soft: list[str], pairs: list) -> None:
    serial_reason = _text(plan.get("serial_reason"))
    if not serial_reason:
        soft.append("存在可并行的 task 但未写 serial_reason（软提示，不阻塞；"
                    f"例如：{pairs[:3]}）")
    elif len(serial_reason) > MAX_PARALLEL_REASON:
        soft.append(f"serial_reason 超过 {MAX_PARALLEL_REASON} 字符（建议收敛，不阻塞）")


def _micro_parallel_issues(plan: dict, tasks: list[dict], by_id: dict,
                           bad: list[str], soft: list[str]) -> None:
    enabled, _cap = plan_parallelism(plan)
    parallel_cfg = plan.get("parallelism")
    parallel_cfg = parallel_cfg if isinstance(parallel_cfg, dict) else {}
    explicit_parallel = ("parallel_enabled" in plan) or ("enabled" in parallel_cfg)
    raw_cap = plan.get("max_parallel",
                       parallel_cfg.get("max", 8 if enabled else 1))
    try:
        cap_value = int(raw_cap)
    except (TypeError, ValueError):
        cap_value = 0
    pairs = _independence_pairs(tasks)

    def _parallel(task: dict) -> bool:
        return _flag(task.get("parallel", True))

    if not enabled:
        if pairs:
            _micro_serial_reason_issues(plan, soft, pairs)
        return
    if isinstance(raw_cap, bool) or not 1 <= cap_value <= 8:
        bad.append("max_parallel 必须是 1..8 的整数")
    elif cap_value < 2:
        bad.append("parallel_enabled=true 但 max_parallel<2")
    _micro_parallel_reason_issues(plan, soft)
    marked = [(a, b) for a, b in pairs
              if _parallel(by_id[a]) and _parallel(by_id[b])]
    if not marked and explicit_parallel:
        soft.append("声明并行但没有两个写集不相交、互不依赖且标记 parallel 的 task"
                    "（软提示，调度将自然串行）")
    elif not marked and pairs:
        _micro_serial_reason_issues(plan, soft, pairs)


def _micro_analysis(plan: dict, tasks: list[dict]) -> tuple[list[str], list[str]]:
    """C1 计划的硬问题与软提示（warnings）。"""
    if not micro_schema_active(plan):
        return [], []
    bad: list[str] = []
    soft: list[str] = []
def _micro_analysis(plan: dict, tasks: list[dict], *,
                    goal: str = "") -> tuple[list[str], list[str]]:
    """C1 计划的硬问题与软提示（warnings）。`goal` 是原始目标，供 restate 照抄闸对照。"""
    if not micro_schema_active(plan):
        return [], []
    bad: list[str] = []
    soft: list[str] = []
    _micro_header_issues(plan, bad, soft, goal=goal)
    by_id = {task["id"]: task for task in tasks}
    for task in tasks:
        _micro_task_issues(task, bad, soft)
    _micro_unknown_issues(plan, by_id, bad, soft)
    _micro_parallel_issues(plan, tasks, by_id, bad, soft)
    return bad, soft


def micro_problems(plan: dict, tasks: list[dict], *,
                   goal: str = "",
                   warnings: list[str] | None = None) -> list[str]:
    """C1 计划的结构硬契约；官僚字段与长度上限进入 warnings 不打回。"""
    bad, soft = _micro_analysis(plan, tasks, goal=goal)
    if warnings is not None:
        warnings.extend(soft)
    return bad


def micro_warnings(plan: dict, tasks: list[dict], *,
                   goal: str = "") -> list[str]:
    """C1 计划的软提示（字段长度、缺失理由等），仅记录日志。"""
    _bad, soft = _micro_analysis(plan, tasks, goal=goal)
    return soft


def tree_warnings(decision: dict, **kwargs) -> list[str]:
    """C4 决策的软提示（字段长度 / JSON 体积）。"""
    soft: list[str] = []
    kwargs.pop("warnings", None)
    tree_problems(decision, warnings=soft, **kwargs)
    return soft


__all__ = [
    "TREE_SCHEMA", "MICRO_SCHEMA", "CHILD_KINDS", "ASPECT_KINDS",
    "ASPECT_STATUSES", "TASK_PURPOSES", "EXPLORER_PURPOSES",
    "EXECUTOR_PURPOSES", "UNKNOWN_AREAS", "PLAN_MAX_TOKENS", "TREE_MAX_TOKENS",
    "MAX_CHILDREN", "MAX_ASPECTS", "MAX_TREE_JSON", "MAX_PLAN_JSON",
    "tree_schema_active", "micro_schema_active", "tree_problems", "micro_problems",
    "micro_warnings", "tree_warnings",
]
