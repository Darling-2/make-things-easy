#!/usr/bin/env python3
"""核心不变量的轻量属性测试（纯 stdlib + 固定种子）：状态机、预算份额、依赖 DAG。"""
from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import unit as U  # noqa: E402
from agent_stack.flow import budget_envelope as BE  # noqa: E402
from agent_stack.flow import quad_decomposition as QD  # noqa: E402

_PHASES = [p.value for p in U.QuadPhase]
_SCHED = [s.value for s in U.ScheduleState]
_CTRL = [c.value for c in U.ControlState]


class StateMachinePropertyTests(unittest.TestCase):
    def test_legal_states_match_validator_both_ways(self):
        legal = set(U.LEGAL_STATES)
        self.assertTrue(legal)
        for p in _PHASES:
            for s in _SCHED:
                for c in _CTRL:
                    ok = not U.validate_state(p, s, c)
                    self.assertEqual(ok, (p, s, c) in legal, (p, s, c))

    def test_transition_closure_and_terminals(self):
        for p in _PHASES:
            for nxt in U.ALLOWED_TRANSITIONS.get(p, set()):
                self.assertIn(nxt, _PHASES, (p, nxt))
                self.assertTrue(
                    any(not U.validate_state(nxt, s, c)
                        for s in _SCHED for c in _CTRL),
                    f"迁移 {p}->{nxt} 没有任何合法三轴组合")
        for p in U.UNIT_TERMINAL_PHASES:
            self.assertEqual(U.ALLOWED_TRANSITIONS.get(p, set()), set())

    def test_every_nonterminal_phase_can_reach_terminal(self):
        terminal = set(U.UNIT_TERMINAL_PHASES)
        for start in _PHASES:
            seen = {start}
            stack = [start]
            while stack:
                cur = stack.pop()
                for nxt in U.ALLOWED_TRANSITIONS.get(cur, set()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            self.assertTrue(seen & terminal, f"{start} 无法到达终态")


class BudgetSharePropertyTests(unittest.TestCase):
    def test_random_children_within_soft_limit_pass(self):
        rng = random.Random(20261231)
        for _ in range(200):
            n = rng.randint(0, 5)
            left = 0.85
            shares = []
            for _ in range(n):
                hi = min(0.85, left)
                if hi < 0.03:
                    break
                v = round(rng.uniform(0.03, hi), 4)
                shares.append(v)
                left = round(left - v, 6)
            children = [{"name": f"c{i}", "budget_share": v}
                        for i, v in enumerate(shares)]
            if not children:
                continue
            self.assertEqual(BE.children_share_problem(children), "",
                             children)

    def test_over_soft_limit_and_out_of_range_rejected(self):
        self.assertTrue(BE.children_share_problem([
            {"budget_share": 0.5}, {"budget_share": 0.4}]))
        self.assertTrue(BE.children_share_problem([{"budget_share": 0.9}]))
        self.assertTrue(BE.children_share_problem([{"budget_share": 0.01}]))
        self.assertTrue(BE.children_share_problem([{"budget_share": "x"}]))


class DependencyDagPropertyTests(unittest.TestCase):
    def _children(self, n):
        return [{"name": f"n{i}"} for i in range(n)]

    def test_random_dag_has_no_cycle(self):
        rng = random.Random(20261231)
        for _ in range(60):
            n = rng.randint(1, 12)
            names = [f"n{i}" for i in range(n)]
            deps = {name: [] for name in names}
            for i in range(n):
                for j in range(i):
                    if rng.random() < 0.25:
                        deps[names[i]].append(names[j])
            bad: list[str] = []
            QD._check_dependency_cycles(self._children(n), deps, bad)
            self.assertEqual(bad, [], deps)

    def test_random_dag_plus_back_edge_creates_cycle(self):
        rng = random.Random(20261231)
        for _ in range(30):
            n = rng.randint(2, 10)
            names = [f"n{i}" for i in range(n)]
            deps = {name: [] for name in names}
            for i in range(1, n):
                deps[names[i]].append(names[i - 1])
            bad: list[str] = []
            QD._check_dependency_cycles(self._children(n), deps, bad)
            self.assertEqual(bad, [], deps)
            deps[names[0]].append(names[n - 1])
            bad2: list[str] = []
            QD._check_dependency_cycles(self._children(n), deps, bad2)
            self.assertTrue(bad2, deps)


if __name__ == "__main__":
    unittest.main(verbosity=2)
