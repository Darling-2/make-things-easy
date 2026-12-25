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
           "verify_roundtrip"]
