#!/usr/bin/env python3
"""分解质量事后评分：分桶/相关/建议门槛/建议账本幂等。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))


def _row(i, coverage, ok, rework=0, score=0.8, net=0.2):
    return {"record_kind": "reconciliation", "unit_id": f"u{i}",
            "epoch": 0, "shape": "fanout",
            "outcome": "completed" if ok else "failed",
            "predicted_evidence_coverage": coverage,
            "predicted_score": score, "predicted_net": net,
            "rework_rounds": rework, "actual_tokens": 1000,
            "estimate_ratio": 1.2}


class DecompositionReviewTests(unittest.TestCase):
    def test_small_n_reports_only_no_suggestions(self):
        from agent_stack.flow import calibration as CAL
        rows = [_row(i, 0.9, True) for i in range(5)] + \
               [_row(10 + i, 0.1, False, rework=3) for i in range(5)]
        report = CAL.decomposition_review(rows)
        self.assertEqual(report["total"], 10)
        self.assertFalse(report["weights_adjustable"])
        self.assertEqual(report["suggestions"], [])
        self.assertEqual(
            report["by_evidence_coverage"]["high>=0.8"]["success_rate"],
            1.0)
        self.assertEqual(
            report["by_evidence_coverage"]["low<0.5"]
            ["mean_rework_rounds"], 3.0)

    def test_enough_n_suggests_weight_up_not_applied(self):
        from agent_stack.flow import calibration as CAL
        from agent_stack.flow.plan_scoring import WEIGHTS
        before = dict(WEIGHTS)
        rows = [_row(i, 0.9, True) for i in range(12)] + \
               [_row(20 + i, 0.1, i < 3, rework=2) for i in range(12)]
        report = CAL.decomposition_review(rows)
        self.assertTrue(report["weights_adjustable"])
        cov = [s for s in report["suggestions"]
               if s["signal"] == "evidence_coverage"]
        self.assertEqual(len(cov), 1, report["suggestions"])
        self.assertGreater(cov[0]["weight"]["suggested"],
                           cov[0]["weight"]["current"])
        self.assertEqual(WEIGHTS, before, "建议不得自动改权重")
        self.assertGreater(report["correlations"]["coverage_success"], 0)
        self.assertLess(report["correlations"]["coverage_rework"], 0)

    def test_unknown_coverage_bucketed_not_zero(self):
        from agent_stack.flow import calibration as CAL
        row = _row(1, None, True)
        report = CAL.decomposition_review([row])
        self.assertEqual(
            report["by_evidence_coverage"]["unknown"]["n"], 1)
        self.assertEqual(
            report["by_evidence_coverage"]["low<0.5"]["n"], 0)
        text = CAL.render_decomposition_review(report)
        self.assertIn("分解质量事后评分", text)
        self.assertIn("—", text)

    def test_suggestion_ledger_idempotent(self):
        from agent_stack.flow import calibration as CAL
        rows = [_row(i, 0.9, True) for i in range(12)] + \
               [_row(20 + i, 0.1, False, rework=2) for i in range(12)]
        report = CAL.decomposition_review(rows)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "suggestions.jsonl"
            first = CAL.append_weight_suggestions(path, report)
            second = CAL.append_weight_suggestions(path, report)
            self.assertTrue(first["appended"])
            self.assertFalse(second["appended"])
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["status"],
                             "pending_review")

    def test_no_suggestion_no_ledger_write(self):
        from agent_stack.flow import calibration as CAL
        report = CAL.decomposition_review([_row(1, 0.9, True)])
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "s.jsonl"
            result = CAL.append_weight_suggestions(path, report)
            self.assertFalse(result["appended"])
            self.assertFalse(path.exists())

    def test_ledger_field_roundtrip(self):
        from agent_stack.flow.attempt_ledger import (
            append_reconciliation, read_attempts)
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(append_reconciliation(td, _row(1, 0.85, True)))
            rows = read_attempts(td)
            self.assertEqual(rows[0]["predicted_evidence_coverage"], 0.85)


if __name__ == "__main__":
    unittest.main()
