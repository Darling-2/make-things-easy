#!/usr/bin/env python3
"""失败恢复策略分级：分类×预算×覆盖建议路径、推翻记录、未知不编造。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import recovery_policy as RP  # noqa: E402


class ClassifyTests(unittest.TestCase):
    def test_classes(self):
        self.assertEqual(RP.classify_failure("verify failed rc=1"), "verify")
        self.assertEqual(RP.classify_failure("沙箱环境失败"), "infra")
        self.assertEqual(RP.classify_failure("预算上限 exceeded"), "budget")
        self.assertEqual(RP.classify_failure(
            "", {"E1": {"verdict": "reject"}}), "checker")
        self.assertEqual(RP.classify_failure("???"), "unknown")
        self.assertEqual(RP.classify_failure(None, None), "unknown")


class RecommendTests(unittest.TestCase):
    def test_infra_waits_not_rework(self):
        out = RP.recommend("infra", remaining_ratio=0.9)
        self.assertEqual(out["path"], "wait_infra")

    def test_infra_streak_escalates(self):
        out = RP.recommend("infra", infra_streak=3)
        self.assertEqual(out["path"], "escalate_human")

    def test_budget_low_degrades_with_siblings(self):
        out = RP.recommend("verify", remaining_ratio=0.05,
                           has_completed_siblings=True)
        self.assertEqual(out["path"], "degrade")
        self.assertEqual(out["disposition_hint"], "degraded")

    def test_budget_low_no_siblings_escalates(self):
        out = RP.recommend("verify", remaining_ratio=0.05)
        self.assertEqual(out["path"], "escalate_human")

    def test_verify_high_coverage_local_rework(self):
        out = RP.recommend("verify", remaining_ratio=0.8,
                           evidence_coverage=0.9)
        self.assertEqual(out["path"], "local_rework")

    def test_verify_low_coverage_retry_replace(self):
        out = RP.recommend("verify", remaining_ratio=0.8,
                           evidence_coverage=0.1)
        self.assertEqual(out["path"], "retry_replace")
        self.assertEqual(out["disposition_hint"], "replaced_by")

    def test_checker_repeated_reject_retry_replace(self):
        out = RP.recommend("checker", remaining_ratio=0.8, attempts=2)
        self.assertEqual(out["path"], "retry_replace")

    def test_unknown_inputs_not_invented(self):
        out = RP.recommend("verify")
        self.assertIsNone(out["remaining_ratio"])
        self.assertIsNone(out["evidence_coverage"])
        self.assertEqual(set(out["unknown_inputs"]),
                         {"remaining_ratio", "evidence_coverage"})
        self.assertEqual(out["path"], "local_rework")

    def test_bad_inputs_do_not_crash(self):
        out = RP.recommend("bogus", remaining_ratio="x",
                           evidence_coverage=float("nan"), attempts="y")
        self.assertEqual(out["failure_class"], "unknown")
        self.assertIn(out["path"], RP.PATHS)


class OverrideTests(unittest.TestCase):
    def test_consistent_disposition_no_override(self):
        rec = RP.recommend("verify", remaining_ratio=0.05,
                           has_completed_siblings=True)
        self.assertIsNone(RP.override_record(rec, "degraded"))
        self.assertIsNone(RP.override_record(rec, ""))

    def test_divergent_disposition_recorded(self):
        rec = RP.recommend("verify", remaining_ratio=0.05,
                           has_completed_siblings=True)
        out = RP.override_record(rec, "pruned")
        self.assertTrue(out["overridden"])
        self.assertEqual(out["recommended_path"], "degrade")
        self.assertEqual(out["actual_disposition"], "pruned")


if __name__ == "__main__":
    unittest.main()
