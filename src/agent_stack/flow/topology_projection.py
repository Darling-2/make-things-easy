"""Unit 树拓扑投影：AgentRearrange 式流语法 + 反向解析校验。

思想借 kyegomez/swarms 的 AgentRearrange（Apache-2.0，只借"用字符串
表达顺序/并发"的语法思想，不抄代码）：逗号 = 并发，``->`` = 顺序。
本项目是 unit 树而非扁平 agent 流，投影语法因此多一层括号嵌套表达
父子，依赖用 ``@`` 显式标注——投影是给人看的只读视图（控制台/报告），
不是调度输入，调度权威仍在 quad_runner + store。

语法（单行）::

    node := ID ["@" dep ("+" dep)*] ["(" seq ")"]
    seq  := par ("->" par)*        # 顺序阶段
    par  := node ("," node)*       # 同阶段并发

例：根 root 有子 a、b（b 依赖 a），b 有子 c::

    root(a -> b@a(c))

读法：a 先行，b 在 a 之后（``@a`` 是显式依赖，``->`` 是由依赖推导的
波次顺序），c 是 b 的子 unit；父级在子级全部完成后聚合（反向收敛
不写进语法，是 unit 树语义本身）。

波次推导：同一父级下按 depends_on 拓扑分层（只看兄弟间依赖；
跨分支依赖只保留 ``@`` 标注，不参与本层波次），同层逗号并发、
层间 ``->`` 顺序。兄弟依赖成环时不假装排得出顺序：退化为单层
并发 + ``@`` 标注原样保留，环由调度层 fail-closed 处理，投影只
如实呈现。

往返校验：``parse_projection`` 把投影解析回
``{unit_id: {children, depends_on}}``；``verify_roundtrip`` 与原树
逐 unit 对比 children 顺序与 depends_on 集合，不一致逐条列 diff。
投影丢弃 goal/phase/spec 等非拓扑字段——往返一致只对拓扑结构成立，
docstring 与函数名都按这个口径，不夸大。

结构校验（第六十六批）：``check_topology`` 对同一批坏结构
（依赖环/父子环/孤儿/重复边/多父/缺引用/父子不一致）逐类
明说不抛，供控制台渲染；投影本身仍 fail-closed 报错，调度
裁决不归校验面。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_TOKEN_RE = re.compile(r"\s*(->|\(|\)|,|@|\+|[A-Za-z0-9_.\-]+)")


class ProjectionError(ValueError):
    """投影/解析失败：id 含语法字符、重复 unit、语法非法等。"""


@dataclass
class _Node:
    unit_id: str
    children: list = field(default_factory=list)
    depends_on: list = field(default_factory=list)


def _as_node(unit) -> _Node:
    if isinstance(unit, dict):
        uid = str(unit.get("unit_id") or "")
        children = list(unit.get("children_ids")
                        or unit.get("children") or [])
        deps = list(unit.get("depends_on") or [])
    else:
        uid = str(getattr(unit, "unit_id", "") or "")
        children = list(getattr(unit, "children_ids", None) or [])
        deps = list(getattr(unit, "depends_on", None) or [])
    if not _ID_RE.match(uid):
        raise ProjectionError(
            f"unit_id 含投影语法字符或为空，无法投影：{uid!r}")
    for dep in deps:
        if not _ID_RE.match(str(dep)):
            raise ProjectionError(
                f"depends_on 含投影语法字符：{dep!r}（unit {uid}）")
    return _Node(uid, [str(c) for c in children],
                 [str(d) for d in deps])


def _index(units) -> dict:
    nodes: dict = {}
    for unit in units or []:
        node = _as_node(unit)
        if node.unit_id in nodes:
            raise ProjectionError(f"unit_id 重复：{node.unit_id}")
        nodes[node.unit_id] = node
    return nodes


def _waves(siblings: list, nodes: dict) -> list:
    """兄弟按兄弟间依赖拓扑分层；成环退化单层（不伪造顺序）。"""
    sib = set(siblings)
    deps = {s: [d for d in nodes[s].depends_on if d in sib]
            for s in siblings}
    waves, placed, rest = [], set(), list(siblings)
    while rest:
        layer = [s for s in rest
                 if all(d in placed for d in deps[s])]
        if not layer:            # 环：剩余全部一层，@ 标注如实保留
            waves.append(rest)
            break
        waves.append(layer)
        placed.update(layer)
        rest = [s for s in rest if s not in placed]
    return waves


def _render(node: _Node, nodes: dict, seen: frozenset) -> str:
    if node.unit_id in seen:
        raise ProjectionError(f"unit 树成环：{node.unit_id}")
    text = node.unit_id
    if node.depends_on:
        text += "@" + "+".join(node.depends_on)
    children = [c for c in node.children if c in nodes]
    if children:
        seen = seen | {node.unit_id}
        stages = []
        for layer in _waves(children, nodes):
            stages.append(", ".join(
                _render(nodes[c], nodes, seen) for c in layer))
        text += "(" + " -> ".join(stages) + ")"
    return text


def project_tree(units, *, root_id: str = "") -> str:
    """unit 集合 → 流语法投影。root_id 缺省取唯一无父引用者。

    children 指向集合外 unit 时该子节点不进投影（集合不完整时投影
    只呈现已知部分）；根判定有多个候选时报错，不猜。
    """
    nodes = _index(units)
    if not nodes:
        raise ProjectionError("空 unit 集合无法投影")
    if root_id:
        if root_id not in nodes:
            raise ProjectionError(f"root_id 不在集合内：{root_id}")
        root = nodes[root_id]
    else:
        referenced = {c for n in nodes.values() for c in n.children}
        roots = [uid for uid in nodes if uid not in referenced]
        if len(roots) != 1:
            raise ProjectionError(
                f"根判定不唯一（{roots}），请显式传 root_id")
        root = nodes[roots[0]]
    return _render(root, nodes, frozenset())


class _Parser:
    def __init__(self, text: str):
        self.tokens = []
        pos = 0
        text = str(text or "").strip()
        while pos < len(text):
            m = _TOKEN_RE.match(text, pos)
            if not m:
                raise ProjectionError(
                    f"投影语法非法字符位置 {pos}：{text[pos:pos + 12]!r}")
            self.tokens.append(m.group(1))
            pos = m.end()
        self.i = 0
        self.nodes: dict = {}

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self, expect=None):
        tok = self.peek()
        if tok is None:
            raise ProjectionError("投影意外结束")
        if expect is not None and tok != expect:
            raise ProjectionError(f"期望 {expect!r}，实际 {tok!r}")
        self.i += 1
        return tok

    def parse(self) -> dict:
        root = self.node()
        if self.peek() is not None:
            raise ProjectionError(f"投影尾部多余 token：{self.peek()!r}")
        return self.nodes

    def node(self) -> str:
        uid = self.take()
        if uid in ("->", "(", ")", ",", "@", "+"):
            raise ProjectionError(f"期望 unit_id，实际 {uid!r}")
        if uid in self.nodes:
            raise ProjectionError(f"投影中 unit_id 重复：{uid}")
        deps = []
        if self.peek() == "@":
            self.take("@")
            deps.append(self.take())
            while self.peek() == "+":
                self.take("+")
                deps.append(self.take())
        # 先登记再解析子级：子级引用父级为依赖时不误判重复
        self.nodes[uid] = {"children": [], "depends_on": deps}
        if self.peek() == "(":
            self.take("(")
            self.nodes[uid]["children"] = self.seq()
            self.take(")")
        return uid

    def seq(self) -> list:
        children = self.par()
        while self.peek() == "->":
            self.take("->")
            children.extend(self.par())
        return children

    def par(self) -> list:
        children = [self.node()]
        while self.peek() == ",":
            self.take(",")
            children.append(self.node())
        return children


def parse_projection(text: str) -> dict:
    """流语法投影 → {unit_id: {children, depends_on}}。语法非法报错。"""
    return _Parser(text).parse()


def verify_roundtrip(units, *, root_id: str = "") -> tuple:
    """投影→解析→与原树对比。返回 (一致?, diff 列表)。

    对比口径：投影可达的每个 unit 的 children 集合与 depends_on
    集合（children 顺序被波次归一化，不算结构差异）；原树中投影
    不可达的 unit（集合外子引用等）列为 diff，不静默放过。
    """
    nodes = _index(units)
    text = project_tree(units, root_id=root_id)
    parsed = parse_projection(text)
    diffs = []
    for uid, node in nodes.items():
        got = parsed.get(uid)
        if got is None:
            diffs.append(f"{uid}: 投影中缺失（不可达或集合外）")
            continue
        want_children = [c for c in node.children if c in nodes]
        if set(got["children"]) != set(want_children):
            diffs.append(
                f"{uid}: children 原 {want_children} 投影 {got['children']}")
        if set(got["depends_on"]) != set(node.depends_on):
            diffs.append(
                f"{uid}: depends_on 原 {node.depends_on} "
                f"投影 {got['depends_on']}")
    for uid in parsed:
        if uid not in nodes:
            diffs.append(f"{uid}: 投影多出原树没有的 unit")
    return (not diffs, diffs)


__all__ = ["ProjectionError", "parse_projection", "project_tree",
           "verify_roundtrip", "check_topology"]


# ── 拓扑结构校验（第六十六批）──────────────────────────────────────
#
# project_tree 对坏结构是 fail-closed 报错（重复 id、树环、根不唯一
# 直接 ProjectionError），控制台只能拿到一句 why。check_topology
# 是只读诊断面：同一批坏结构逐类明说（环/孤儿/重复边/缺引用/
# 父子不一致），不抛、不改树、不替调度层做裁决——调度权威仍在
# quad_runner + store，这里只把"哪里坏了"说全，供控制台渲染与
# 整合方定位。healthy 树 ok=True 且 issues 空（数过为零，不是
# 没查）；读不出的口径（多根/无根时不可达集）写 None 不写空集
# 冒充全可达。

_CHECK_LIST_CAP = 50


def _lenient_node(unit, bad_shapes: list) -> tuple:
    """宽容解析单个 unit：坏形状记 bad_shapes，不抛。

    返回 (unit_id, parent_id, children, depends_on)，id 原样转
    字符串（空/含语法字符由调用方记 invalid_ids，不在这里丢弃，
    否则坏节点会从诊断里静默消失）。
    """
    if isinstance(unit, dict):
        uid = str(unit.get("unit_id") or "")
        parent = str(unit.get("parent_id") or "")
        raw_children = unit.get("children_ids")
        if raw_children is None:
            raw_children = unit.get("children")
        raw_deps = unit.get("depends_on")
    else:
        uid = str(getattr(unit, "unit_id", "") or "")
        parent = str(getattr(unit, "parent_id", "") or "")
        raw_children = getattr(unit, "children_ids", None)
        raw_deps = getattr(unit, "depends_on", None)

    def _refs(raw, field_name):
        if raw is None:
            return []
        if isinstance(raw, (list, tuple)):
            return [str(r) for r in raw]
        bad_shapes.append({"unit_id": uid, "field": field_name,
                           "shape": type(raw).__name__})
        return []

    return uid, parent, _refs(raw_children, "children_ids"), \
        _refs(raw_deps, "depends_on")


def _sccs(graph: dict) -> list:
    """迭代 Tarjan 强连通分量（只回 size>1 的环分量，成员排序）。

    自环（size=1 且自指）由调用方单独分类，不在这里重复报。
    """
    index_of: dict = {}
    low: dict = {}
    on_stack: set = set()
    stack: list = []
    result: list = []
    counter = [0]
    for start in graph:
        if start in index_of:
            continue
        work = [(start, iter(graph.get(start, ())))]
        index_of[start] = low[start] = counter[0]
        counter[0] += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            node, it = work[-1]
            advanced = False
            for nxt in it:
                if nxt not in graph:
                    continue
                if nxt not in index_of:
                    index_of[nxt] = low[nxt] = counter[0]
                    counter[0] += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(graph.get(nxt, ()))))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index_of[nxt])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index_of[node]:
                comp = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    comp.append(member)
                    if member == node:
                        break
                if len(comp) > 1:
                    result.append(sorted(comp))
    return sorted(result)


def _check_duplicate_edges(seen: dict, _report) -> None:
    for uid, (parent, children, deps) in seen.items():
        for label, refs, kind in (
                ("children", children, "duplicate_child_edges"),
                ("depends_on", deps, "duplicate_dependency_edges")):
            dup = sorted({r for r in refs if refs.count(r) > 1})
            for ref in dup:
                _report(kind, [uid, ref],
                        f"{uid} 的 {label} 重复引用 {ref}"
                        f"（{refs.count(ref)} 次）")


def _build_projection_graphs(seen: dict, ids: set, _report):
    child_graph: dict = {}
    dep_graph: dict = {}
    referenced_by: dict = {}
    for uid, (parent, children, deps) in seen.items():
        child_graph[uid] = [c for c in dict.fromkeys(children)
                            if c in ids]
        dep_graph[uid] = [d for d in dict.fromkeys(deps) if d in ids]
        for child in dict.fromkeys(children):
            referenced_by.setdefault(child, []).append(uid)
            if child not in ids:
                _report("missing_children", [uid, child],
                        f"{uid} 的 children 指向集合外 unit：{child}")
        for dep in dict.fromkeys(deps):
            if dep not in ids:
                _report("missing_dependencies", [uid, dep],
                        f"{uid} 的 depends_on 指向集合外 unit：{dep}")
        if uid in deps:
            _report("self_dependencies", [uid],
                    f"{uid} 依赖自己（自环，调度层 fail-closed）")
        if parent and parent not in ids:
            _report("missing_parent", [uid, parent],
                    f"{uid} 的 parent_id 指向集合外 unit：{parent}")
        elif parent and uid not in seen[parent][1]:
            _report("parent_child_mismatch", [parent, uid],
                    f"{uid} 自称父级 {parent}，但 {parent} 的 "
                    "children 未列它")
    return child_graph, dep_graph, referenced_by


def _report_reverse_parent_issues(seen: dict, ids: set,
                                  referenced_by: dict, _report) -> None:
    for child, parents in sorted(referenced_by.items()):
        if child in ids and len(parents) > 1:
            _report("multi_parent", [child, *parents],
                    f"{child} 被多个父级 children 引用："
                    + "、".join(parents))
        # 反向 mismatch：被列为子但自称父级不是列它的人（且自称
        # 父级在集合内时正向已报过，避免同一对重复报）。
        if child in ids:
            claimed = seen[child][0]
            for parent in parents:
                if claimed and claimed != parent \
                        and claimed not in ids:
                    _report("parent_child_mismatch", [parent, child],
                            f"{parent} 的 children 列了 {child}，"
                            f"但 {child} 自称父级 {claimed}（集合外）")


def _report_topology_cycles(seen: dict, child_graph: dict,
                            dep_graph: dict, _report) -> None:
    for comp in _sccs(dep_graph):
        _report("dependency_cycles", comp,
                "depends_on 成环：" + "、".join(comp))
    for comp in _sccs(child_graph):
        _report("tree_cycles", comp,
                "children 父子成环：" + "、".join(comp))
    for uid in seen:
        if uid in seen[uid][1]:
            _report("tree_cycles", [uid],
                    f"{uid} 的 children 含自己（父子自环）")


def _resolve_topology_root(seen: dict, ids: set, referenced_by: dict,
                           root_id: str, _report):
    roots = [uid for uid in seen if uid not in referenced_by]
    root = None
    if root_id:
        if root_id not in ids:
            _report("missing_root", [root_id],
                    f"指定 root_id 不在集合内：{root_id}")
        else:
            root = root_id
    elif len(roots) == 1:
        root = roots[0]
    elif not roots:
        _report("no_root", [],
                "每个 unit 都被 children 引用，无根（树环或互引）")
    else:
        _report("multiple_roots", roots,
                "多个未被 children 引用的根候选："
                + "、".join(roots))
    return roots, root


def _check_topology_reach(root, ids: set, child_graph: dict, _report):
    if root is None:
        return None, None
    reached: set = set()
    stack = [root]
    while stack:
        cur = stack.pop()
        if cur in reached:
            continue
        reached.add(cur)
        stack.extend(child_graph.get(cur, ()))
    unreachable = sorted(ids - reached)
    for uid in unreachable:
        _report("orphans", [uid],
                f"{uid} 从根 {root} 沿 children 不可达（孤儿）")
    return len(reached), unreachable


def check_topology(units, *, root_id: str = "") -> dict:
    """unit 集合结构校验：逐类明说，不抛、不改树。

    检测类（counts 逐类计数，issues 逐条带 kind/units/detail）：
    empty_units / duplicate_units / invalid_ids / bad_shapes /
    duplicate_child_edges / duplicate_dependency_edges /
    multi_parent / missing_children / missing_dependencies /
    missing_parent / parent_child_mismatch / self_dependencies /
    dependency_cycles / tree_cycles / missing_root /
    multiple_roots / no_root / orphans（单根可达性口径下从根
    沿 children 到不了的 unit）。

    根判定同 project_tree：root_id 缺省取唯一未被 children 引
    用者；多根/无根/指定根缺失时 unreachable 与 reachable_count
    写 None（算不出，不写空集冒充全可达），orphans 不报（口径
    不成立时不硬判孤儿，根问题本身已明说）。parent_id 缺席的
    输入（纯投影形状）不判 missing_parent/mismatch——没给的
    字段不冒充查过。明细清单封顶 _CHECK_LIST_CAP，counts 是
    全数，truncated 明说封顶发生过。
    """
    bad_shapes: list = []
    parsed = [_lenient_node(u, bad_shapes) for u in units or []]
    counts: dict = {}
    issues: list = []

    def _report(kind: str, members: list, detail: str) -> None:
        counts[kind] = counts.get(kind, 0) + 1
        if len(issues) < _CHECK_LIST_CAP * 2:
            issues.append({"kind": kind,
                           "units": list(members)[:_CHECK_LIST_CAP],
                           "detail": detail})

    if not parsed:
        _report("empty_units", [], "unit 集合为空，无拓扑可校验")
        return {"ok": False, "unit_count": 0, "root": None,
                "roots": [], "reachable_count": None,
                "unreachable": None, "counts": counts,
                "issues": issues, "truncated": False,
                "source": "flow.topology_projection.check_topology"
                          "（只读诊断，不改调度裁决）"}

    seen: dict = {}
    duplicates: list = []
    for uid, parent, children, deps in parsed:
        if uid in seen:
            if uid not in duplicates:
                duplicates.append(uid)
            continue            # 图按首份建，重复份只计数明说
        seen[uid] = (parent, children, deps)
    for uid in duplicates:
        _report("duplicate_units", [uid],
                f"unit_id 重复出现，图按首份校验：{uid}")
    for shape in bad_shapes:
        _report("bad_shapes", [shape["unit_id"]],
                f"{shape['unit_id'] or '(空 id)'} 的 "
                f"{shape['field']} 不是列表（{shape['shape']}），"
                "按空引用校验")
    invalid = [uid for uid in seen if not _ID_RE.match(uid)]
    for uid in invalid:
        _report("invalid_ids", [uid],
                f"unit_id 为空或含投影语法字符：{uid!r}")

    ids = set(seen)
    _check_duplicate_edges(seen, _report)
    child_graph, dep_graph, referenced_by = _build_projection_graphs(
        seen, ids, _report)
    _report_reverse_parent_issues(seen, ids, referenced_by, _report)
    _report_topology_cycles(seen, child_graph, dep_graph, _report)
    roots, root = _resolve_topology_root(
        seen, ids, referenced_by, root_id, _report)
    reachable_count, unreachable = _check_topology_reach(
        root, ids, child_graph, _report)
    truncated = any(len(i["units"]) >= _CHECK_LIST_CAP
                    for i in issues) or \
        sum(counts.values()) > len(issues)
    return {"ok": not counts, "unit_count": len(parsed),
            "root": root, "roots": roots,
            "reachable_count": reachable_count,
            "unreachable": (unreachable[:_CHECK_LIST_CAP]
                            if unreachable is not None else None),
            "counts": counts, "issues": issues,
            "truncated": truncated,
            "source": "flow.topology_projection.check_topology"
                      "（只读诊断，不改调度裁决）"}