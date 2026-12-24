#!/usr/bin/env python3
"""burn-rate 份额再分配：投影超支事前调剂、无数据不编造、守恒冻结。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))


def unit(uid, share=None, phase="EXECUTING", **over):
    row = {"unit_id": uid, "parent_id": "root", "phase": phase,
           "control_state": "running",
           "spec": {"budget_share": share} if share is not None else {}}
    row.update(over)
    return row


class BurnRateTests(unittest.TestCase):
    def setUp(self):
        from agent_stack.flow import tree_surgery as TS
        self.TS = TS

    def test_projected_overshoot_gets_donor_share_before_hungry(self):
        # a 已耗 50% 信封、进度 30% -> 投影 1.67 将超支（事后
        # share_imbalance 的 80% 饥饿线还没触发）；b 投影 0.2 闲置
        rows = [unit("a", 0.4, spent_ratio=0.5, progress_ratio=0.3),
                unit("b", 0.4, spent_ratio=0.1, progress_ratio=0.5)]
        out = self.TS.burn_rate_rebalance(rows)
        self.assertTrue(out["imbalanced"], out)
        self.assertEqual(out["at_risk"][0]["unit_id"], "a")
        self.assertGreater(out["proposed_shares"]["a"], 0.4)
        self.assertLess(out["proposed_shares"]["b"], 0.4)
        check = self.TS.rebalance(unit("root"), rows,
                                  out["proposed_shares"])
        self.assertTrue(check["ok"], check)

    def test_no_data_no_invented_rate(self):
        rows = [unit("a", 0.4),  # 无消耗无进度
                unit("b", 0.4, spent_ratio=0.9)]  # 无进度
        out = self.TS.burn_rate_rebalance(rows)
        self.assertFalse(out["imbalanced"])
        self.assertEqual(sorted(out["unknown"]), ["a", "b"])
        self.assertEqual(out["proposed_shares"], {})

    def test_tiny_progress_sample_not_projected(self):
        rows = [unit("a", 0.4, spent_ratio=0.2, progress_ratio=0.05),
                unit("b", 0.4, spent_ratio=0.05, progress_ratio=0.5)]
        out = self.TS.burn_rate_rebalance(rows)
        self.assertFalse(out["imbalanced"])
        self.assertIn("a", out["unknown"])

    def test_on_track_no_rebalance(self):
        rows = [unit("a", 0.4, spent_ratio=0.4, progress_ratio=0.5),
                unit("b", 0.4, spent_ratio=0.3, progress_ratio=0.4)]
        out = self.TS.burn_rate_rebalance(rows)
        self.assertFalse(out["imbalanced"], out)

    def test_terminal_frozen_not_donor(self):
        rows = [unit("a", 0.4, spent_ratio=0.5, progress_ratio=0.3),
                unit("b", 0.4, phase="COMPLETED", spent_ratio=0.05,
                     progress_ratio=1.0)]
        out = self.TS.burn_rate_rebalance(rows)
        # 只有 headroom 0.05 可调，终态 b 份额不动
        if out["imbalanced"]:
            self.assertEqual(out["proposed_shares"]["b"], 0.4)
        self.assertIn("b", out["terminal_unused_evidence"])

    def test_donor_floor_respected(self):
        rows = [unit("a", 0.3, spent_ratio=0.6, progress_ratio=0.3),
                unit("b", 0.5, spent_ratio=0.2, progress_ratio=0.5)]
        out = self.TS.burn_rate_rebalance(rows)
        self.assertTrue(out["imbalanced"], out)
        # b 投影 0.4，安全垫 floor=0.5*0.4*1.25=0.25
        self.assertGreaterEqual(out["proposed_shares"]["b"], 0.25 - 1e-9)
        check = self.TS.rebalance(unit("root"), rows,
                                  out["proposed_shares"])
        self.assertTrue(check["ok"], check)

    def test_grant_capped_half_share(self):
        rows = [unit("a", 0.2, spent_ratio=0.9, progress_ratio=0.2),
                unit("b", 0.6, spent_ratio=0.05, progress_ratio=0.5)]
        out = self.TS.burn_rate_rebalance(rows)
        self.assertTrue(out["imbalanced"], out)
        self.assertLessEqual(out["proposed_shares"]["a"], 0.3 + 1e-9)


if __name__ == "__main__":
    unittest.main()
