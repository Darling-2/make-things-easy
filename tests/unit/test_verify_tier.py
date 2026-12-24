#!/usr/bin/env python3
"""checker 验证强度分级：定级三态、阈值只抬不降、账本落级。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import verify_tier as VT  # noqa: E402


class AssessTests(unittest.TestCase):
    def test_low_small_write_set_no_signals(self):
        out = VT.assess({}, write_set=["a.py"])
        self.assertEqual(out["tier"], "low")
        self.assertEqual(out["reasons"], [])
        # low 不加税也不降级：policy 全 None/1
        self.assertIsNone(out["policy"]["require_independent"])
        self.assertIsNone(out["policy"]["skip_model_review"])
        self.assertEqual(out["policy"]["material_scale"], 1)

    def test_standard_mid_write_set(self):
        out = VT.assess({}, write_set=[f"f{i}.py" for i in range(5)])
        self.assertEqual(out["tier"], "standard")

    def test_high_hub_hit(self):
        out = VT.assess({}, write_set=["src/core.py"],
                        hub_paths=["src/core.py"])
        self.assertEqual(out["tier"], "high")
        self.assertTrue(out["policy"]["require_independent"])
        self.assertFalse(out["policy"]["skip_model_review"])
        self.assertEqual(out["policy"]["material_scale"], 2)

    def test_high_hub_dir_cover(self):
        out = VT.assess({}, write_set=["src/pkg/mod.py"],
                        hub_paths=["src/pkg"])
        self.assertEqual(out["tier"], "high")

    def test_high_write_set_size(self):
        out = VT.assess({}, write_set=[f"f{i}.py" for i in range(8)])
        self.assertEqual(out["tier"], "high")

    def test_high_risk_word_and_signal(self):
        self.assertEqual(
            VT.assess({"risk": "涉及支付链路"}, write_set=["a.py"])["tier"],
            "high")
        self.assertEqual(
            VT.assess({"signals": {"coupling": 0.8}},
                      write_set=["a.py"])["tier"], "high")

    def test_missing_signals_not_invented(self):
        out = VT.assess({"signals": {"coupling": "high"}},
                        write_set=["a.py", "b.py", "c.py"])
        self.assertEqual(out["tier"], "standard")
        self.assertEqual(out["reasons"], [])

    def test_bad_input_no_crash(self):
        for spec, ws, hubs in [(None, None, None), ("x", "y", 3),
                               ({}, [None, ""], [None])]:
            out = VT.assess(spec, write_set=ws, hub_paths=hubs)
            self.assertIn(out["tier"], VT.TIERS)

    def test_hub_paths_from_ledger(self):
        entries = [
            {"source": "grounded_hub", "ref": "src/core.py"},
            {"source": "explorer_artifact", "ref": "report.md"},
            {"source": "grounded_hub", "ref": ""},
            "junk",
        ]
        self.assertEqual(VT.hub_paths_from_ledger(entries), ["src/core.py"])
        self.assertEqual(VT.hub_paths_from_ledger(None), [])


class LedgerFieldTests(unittest.TestCase):
    def test_attempt_ledger_keeps_verify_tier(self):
        import tempfile
        from agent_stack.flow.attempt_ledger import (
            append_attempt, read_attempts)
        with tempfile.TemporaryDirectory() as td:
            append_attempt(td, {"unit_id": "u1", "gate": "E1",
                                "kind": "checker", "verify_tier": "high"})
            rows = read_attempts(td)
            self.assertEqual(rows[0]["verify_tier"], "high")


if __name__ == "__main__":
    unittest.main()
