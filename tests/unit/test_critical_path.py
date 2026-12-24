#!/usr/bin/env python3
"""关键路径优先调度：链长权重/环截断/终态排除/收敛只跑关键路径。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import critical_path as CP  # noqa: E402


def unit(uid, parent="", deps=(), phase="EXECUTING", share=None,
         seq=0, estimates=None, usage=None, control="running"):
    spec = {}
    if share is not None:
        spec["budget_share"] = share
    if estimates is not None:
        spec["estimates"] = estimates
    return SimpleNamespace(
        unit_id=uid, parent_id=parent, depends_on=list(deps),
        children_ids=[], phase=phase, spec=spec, created_seq=seq,
        usage=usage or {}, control_state=control,
        terminal=phase in {"COMPLETED", "FAILED"})


class CriticalPathTests(unittest.TestCase):
    def test_long_chain_beats_wide_shallow(self):
        # 窄而深：a→b→c→root；宽而浅：w 解锁三个叶子
        units = [unit("root", phase="WAITING_CHILDREN"),
                 unit("a", "root"), unit("b", "root", ["a"]),
                 unit("c", "root", ["b"]),
                 unit("w", "root"),
                 unit("l1", "root", ["w"]), unit("l2", "root", ["w"]),
                 unit("l3", "root", ["w"])]
        for u in units:
            u.children_ids = [x.unit_id for x in units
                              if x.parent_id == u.unit_id]
        analysis = CP.analyze(units)
        self.assertGreater(analysis["w"]["downstream"],
                           analysis["a"]["downstream"] - 1)
        self.assertGreater(analysis["a"]["length"],
                           analysis["w"]["length"])
        self.assertEqual(analysis["a"]["chain_nodes"], 4)  # a,b,c,root

    def test_remaining_share_weights_chain(self):
        # 同链长节点数，份额大的链更长（剩余工作量更大）
        units = [unit("root", phase="WAITING_CHILDREN"),
                 unit("big", "root", share=0.8),
                 unit("small", "root", share=0.1)]
        analysis = CP.analyze(units)
        self.assertGreater(analysis["big"]["length"],
                           analysis["small"]["length"])

    def test_estimates_remaining_fraction(self):
        units = [unit("root", phase="WAITING_CHILDREN"),
                 unit("fresh", "root", share=0.5,
                      estimates={"tokens": 1000}),
                 unit("spent", "root", share=0.5,
                      estimates={"tokens": 1000},
                      usage={"tokens_in": 900, "tokens_out": 0})]
        analysis = CP.analyze(units)
        self.assertGreater(analysis["fresh"]["length"],
                           analysis["spent"]["length"])

    def test_terminal_and_retired_excluded(self):
        units = [unit("root", phase="WAITING_CHILDREN"),
                 unit("done", "root", phase="COMPLETED"),
                 unit("dead", "root", phase="FAILED"),
                 unit("gone", "root", control="retired"),
                 unit("live", "root", ["done"])]
        analysis = CP.analyze(units)
        self.assertNotIn("done", analysis)
        self.assertNotIn("dead", analysis)
        self.assertNotIn("gone", analysis)
        # live 的链只剩 live→root，终态依赖不穿越
        self.assertEqual(analysis["live"]["chain_nodes"], 2)

    def test_cycle_does_not_crash(self):
        units = [unit("root", phase="WAITING_CHILDREN"),
                 unit("x", "root", ["y"]), unit("y", "root", ["x"])]
        analysis = CP.analyze(units)  # 不抛、不死循环
        self.assertTrue(analysis["x"]["cycle"] or analysis["y"]["cycle"])
        self.assertGreater(analysis["x"]["length"], 0)

    def test_critical_ids_tolerance(self):
        analysis = {"a": {"length": 1.0}, "b": {"length": 0.95},
                    "c": {"length": 0.5}}
        self.assertEqual(CP.critical_ids(["a", "b", "c"], analysis),
                         {"a", "b"})
        self.assertEqual(CP.critical_ids([], analysis), set())
        self.assertEqual(CP.critical_ids(["z"], {}), set())

    def test_ready_priority_prefers_critical_chain(self):
        from agent_stack.flow import quad_runner as QR
        units = [unit("root", phase="WAITING_CHILDREN", seq=0),
                 unit("a", "root", seq=5), unit("b", "root", ["a"], seq=6),
                 unit("c", "root", ["b"], seq=7),
                 unit("w", "root", seq=1),
                 unit("l1", "root", ["w"], seq=2),
                 unit("l2", "root", ["w"], seq=3),
                 unit("l3", "root", ["w"], seq=4)]
        ctx = SimpleNamespace(store=SimpleNamespace(
            list=lambda: units))
        ready = [units[1], units[4]]  # a（长链）vs w（宽浅、更老）
        ordered = QR._ready_priority(ctx, ready)
        self.assertEqual(ordered[0].unit_id, "a")


if __name__ == "__main__":
    unittest.main()
