#!/usr/bin/env python3
"""第二候选证据对称 + 落选 regret 对账。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))


def _record(winner_score, runner_score, *, w_cov=0.5, r_cov=0.5,
            runner_eligible=True, margin=None):
    return {
        "generated": True, "winner_hash": "w",
        "margin": margin if margin is not None
        else abs(winner_score - runner_score),
        "candidates": [
            {"decision": {}, "score": {
                "candidate_hash": "w", "eligible": True,
                "score": winner_score,
                "dimensions": {"evidence_coverage": w_cov}}},
            {"decision": {}, "score": {
                "candidate_hash": "r", "eligible": runner_eligible,
                "score": runner_score,
                "dimensions": {"evidence_coverage": r_cov}}},
        ],
    }


class CandidateRegretTests(unittest.TestCase):
    def test_failed_and_runner_higher_is_regret(self):
        from agent_stack.flow import plan_scoring as PS
        out = PS.candidate_regret(_record(0.60, 0.72), "failed")
        self.assertTrue(out["candidate_regret"])
        self.assertEqual(out["runner_up_score"], 0.72)

    def test_completed_never_regret(self):
        from agent_stack.flow import plan_scoring as PS
        out = PS.candidate_regret(_record(0.60, 0.72), "completed")
        self.assertFalse(out["candidate_regret"])
        self.assertFalse(out["regret_close_call"])

    def test_close_call_and_evidence_advantage_separate(self):
        from agent_stack.flow import plan_scoring as PS
        out = PS.candidate_regret(
            _record(0.70, 0.68, w_cov=0.3, r_cov=0.9), "failed")
        self.assertFalse(out["candidate_regret"])
        self.assertTrue(out["regret_close_call"])
        self.assertTrue(out["runner_evidence_advantage"])
        self.assertEqual(out["runner_evidence_coverage"], 0.9)

    def test_ineligible_runner_never_regret(self):
        from agent_stack.flow import plan_scoring as PS
        out = PS.candidate_regret(
            _record(0.60, 0.99, runner_eligible=False), "failed")
        self.assertFalse(out["candidate_regret"])
        self.assertIsNone(out["runner_up_score"])

    def test_no_record_no_fabrication(self):
        from agent_stack.flow import plan_scoring as PS
        for bad in (None, {}, {"generated": False}, {"generated": True},
                    {"generated": True, "candidates": []}):
            out = PS.candidate_regret(bad, "failed")
            self.assertIsNone(out["candidate_regret"], bad)
            self.assertIsNone(out["candidate_margin"], bad)

    def test_evidence_coverage_symmetric_scoring(self):
        # 账本 coverage（含推断半权重）与显式引用率同口径进评分：
        # 两候选同结构、仅证据标注不同，coverage 维度如实反映。
        from agent_stack.flow import plan_scoring as PS
        base = {"schema": "decomposition_v2", "subdivide": True,
                "reason": "x", "signals": {}, "children": [
                    {"name": "a", "goal": "build a module alpha",
                     "kind": "build", "deliverable": "a.py",
                     "acceptance": "a works", "interface": "in out",
                     "independence": "only a", "write_set": ["a.py"]},
                    {"name": "b", "goal": "build b module beta",
                     "kind": "build", "deliverable": "b.py",
                     "acceptance": "b works", "interface": "in out",
                     "independence": "only b", "write_set": ["b.py"]}]}
        with_ledger = {**base, "evidence_ledger": {
            "coverage": 0.75, "children": [{"name": "a"}, {"name": "b"}]}}
        scored = PS.score_candidate(with_ledger, {},
                                    parent_goal="build modules")
        self.assertEqual(
            scored["dimensions"]["evidence_coverage"], 0.75)
        plain = PS.score_candidate(base, {}, parent_goal="build modules")
        self.assertEqual(plain["dimensions"]["evidence_coverage"], 0.0)

    def test_ledger_fields_roundtrip(self):
        import tempfile
        from agent_stack.flow import attempt_ledger as AL
        with tempfile.TemporaryDirectory() as td:
            AL.append_reconciliation(td, {
                "unit_id": "root", "epoch": 0, "outcome": "failed",
                "candidate_margin": 0.02, "runner_up_score": 0.72,
                "candidate_regret": True, "regret_close_call": True,
                "runner_evidence_coverage": 0.9,
                "runner_evidence_advantage": True})
            rows = AL.read_attempts(td)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["candidate_regret"])
            self.assertEqual(rows[0]["runner_up_score"], 0.72)


if __name__ == "__main__":
    unittest.main()
