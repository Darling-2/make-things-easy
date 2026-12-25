#!/usr/bin/env python3
"""预算收敛模式状态机：五级、迟滞恢复、动作表、无帽不编造。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import budget_envelope as BE  # noqa: E402


def env(spent_tokens, cap_tokens=1000):
    return {"share": 1.0, "spent": {"calls": 0, "tokens": spent_tokens,
                                    "active_s": 0},
            "caps": {"calls": 0, "tokens": cap_tokens, "active_s": 0},
            "soft_exceeded": [], "degradation": ""}


class ConvergenceTests(unittest.TestCase):
    def test_levels_by_ratio(self):
        self.assertEqual(BE.convergence(env(100))["level"], "normal")
        self.assertEqual(BE.convergence(env(750))["level"], "watch")
        self.assertEqual(BE.convergence(env(900))["level"], "converge")
        self.assertEqual(BE.convergence(env(970))["level"], "reserve_only")
        self.assertEqual(BE.convergence(env(1100))["level"], "exhausted")

    def test_actions_tighten_monotonically(self):
        watch = BE.convergence(env(750))["actions"]
        self.assertTrue(watch["allow_delegation"])
        self.assertFalse(watch["allow_second_candidate"])
        conv = BE.convergence(env(900))["actions"]
        self.assertFalse(conv["allow_delegation"])
        self.assertFalse(conv["allow_exploration"])
        self.assertEqual(conv["wave_cap"], 1)

    def test_hysteresis_recovery(self):
        # converge(0.85) 降级须跌破 0.80：0.82 保持，0.79 恢复 watch
        self.assertEqual(BE.convergence_level(0.82, "converge"), "converge")
        self.assertEqual(BE.convergence_level(0.79, "converge"), "watch")
        self.assertEqual(BE.convergence_level(0.60, "converge"), "normal")
        # 升级立即生效，不等迟滞
        self.assertEqual(BE.convergence_level(0.90, "normal"), "converge")

    def test_no_caps_no_invented_pressure(self):
        e = env(999999, cap_tokens=0)
        self.assertIsNone(BE.pressure_ratio(e))
        self.assertEqual(BE.convergence(e)["level"], "normal")
        self.assertEqual(BE.convergence(e, "converge")["level"], "converge")

    def test_ratio_takes_max_dimension(self):
        e = {"spent": {"calls": 95, "tokens": 10, "active_s": 0},
             "caps": {"calls": 100, "tokens": 1000, "active_s": 0}}
        self.assertAlmostEqual(BE.pressure_ratio(e), 0.95)
        self.assertEqual(BE.convergence(e)["level"], "reserve_only")

    def test_changed_flag(self):
        self.assertTrue(BE.convergence(env(900), "normal")["changed"])
        self.assertFalse(BE.convergence(env(900), "converge")["changed"])


if __name__ == "__main__":
    unittest.main()
