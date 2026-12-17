#!/usr/bin/env python3
"""Quad 跨父级依赖：允许引用已有 Unit，拒绝祖先/未知/失败/退役。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _topic(tmp: Path) -> QuadStore:
    store = TopicStore(tmp / "topics")
    store.create("cross", "跨父级依赖", tag_for("human"))
    store.set_phase("cross", TopicPhase.RUNNING.value,
                    engine_version="quad_step_v1", unit_id="root1",
                    root_topic_id="root1", total_units=1)
    q = QuadStore(store, "cross")
    q.init_root("root1", "根目标", {"root_goal": "根目标"})
    return q


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            q = _topic(Path(tmp))
            root = q.create_children("root1", [
                {"name": "A", "goal": "A"},
                {"name": "B", "goal": "B"},
                {"name": "E", "goal": "E"},
                {"name": "G", "goal": "G"},
                {"name": "J", "goal": "J"},
                {"name": "F", "goal": "F"},
                {"name": "R", "goal": "R"},
            ])
            ids = {u.goal: u.unit_id for u in root}
            A, B, E, G, J = ids["A"], ids["B"], ids["E"], ids["G"], ids["J"]
            F, R = ids["F"], ids["R"]

            # 跨父级：B 的子节点依赖 A（A 是 B 的兄弟/叔节点）
            c = q.create_children(B, [{"name": "C", "goal": "C",
                                       "depends_on": [A]}])[0]
            check("跨父级依赖落盘", c.depends_on == [A], str(c.depends_on))
            bundle = q.read_contract_bundle("root1")
            check("跨分支依赖上浮 LCA 契约",
                  any(row.get("provider_id") == A
                      and row.get("consumer_id") == c.unit_id
                      and row.get("kind") == "lca_dependency"
                      for row in bundle.get("contracts") or []),
                  str(bundle.get("contracts")))
            check("子节点持有 LCA 契约引用",
                  bool(c.inherit_context.get("lca_contracts_ref")),
                  str(c.inherit_context))

            # 同批 name 依赖仍然可用
            xy = q.create_children(J, [
                {"name": "X", "goal": "X"},
                {"name": "Y", "goal": "Y", "depends_on": ["X"]},
            ])
            by_goal = {u.goal: u for u in xy}
            check("同批 name 依赖", by_goal["Y"].depends_on == [by_goal["X"].unit_id],
                  str(by_goal["Y"].depends_on))

            # 祖先依赖必须拒绝
            try:
                q.create_children(E, [{"name": "EA", "goal": "EA",
                                       "depends_on": ["root1"]}])
                raise AssertionError("祖先依赖应被拒绝")
            except ValueError as exc:
                check("祖先依赖被拒", "祖先" in str(exc), str(exc))

            # 未知依赖必须拒绝
            try:
                q.create_children(E, [{"name": "EU", "goal": "EU",
                                       "depends_on": ["no-such-unit"]}])
                raise AssertionError("未知依赖应被拒绝")
            except ValueError as exc:
                check("未知依赖被拒", "不存在" in str(exc), str(exc))

            # 失败 Unit 不能作为依赖
            q.transition(F, "FAILED")
            try:
                q.create_children(E, [{"name": "EF", "goal": "EF",
                                       "depends_on": [F]}])
                raise AssertionError("失败依赖应被拒绝")
            except ValueError as exc:
                check("失败依赖被拒", "失败" in str(exc), str(exc))

            # 退役 Unit 不能作为依赖
            q.update(R, control_state="retired")
            try:
                q.create_children(E, [{"name": "ER", "goal": "ER",
                                       "depends_on": [R]}])
                raise AssertionError("退役依赖应被拒绝")
            except ValueError as exc:
                check("退役依赖被拒", "退役" in str(exc), str(exc))

            # A 完成后，仍可作为新父节点 G 的子依赖
            for phase in ("MICRO_PLANNING", "EXPLORING", "AGGREGATING",
                          "MACRO_PLANNING", "COMPLETED"):
                q.transition(A, phase)
            ga = q.create_children(G, [{"name": "GA", "goal": "GA",
                                        "depends_on": [A]}])[0]
            check("已完成 Unit 可依赖", ga.depends_on == [A],
                  str(ga.depends_on))

            # 隐式等待环：父等子 + 子跨父级依赖 + 叔依赖父
            # root → B（父等子）、B → C、C → E、E → B 应被拒绝。
            q2 = _topic(Path(tmp) / "cycle")
            first = q2.create_children("root1", [
                {"name": "B", "goal": "B"},
                {"name": "E", "goal": "E", "depends_on": ["B"]},
            ])
            cid = {u.goal: u.unit_id for u in first}
            try:
                q2.create_children(cid["B"], [{"name": "C", "goal": "C",
                                               "depends_on": [cid["E"]]}])
                raise AssertionError("隐式父等子环应被拒绝")
            except ValueError as exc:
                check("隐式父等子环被拒", "等待环" in str(exc), str(exc))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
