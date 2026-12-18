#!/usr/bin/env python3
"""v6.73: transcript redaction + attempt calibration consumer."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow.attempt_ledger import append_attempt, read_attempts, recommend  # noqa: E402
from agent_stack.store.transcripts import record, redact  # noqa: E402


class CalibrationTests(unittest.TestCase):
    def test_redact_secret_shapes(self):
        out = redact("api_key=abc123 Authorization: Bearer xyz "
                     "sk-1234567890abcdefghij normal text")
        self.assertNotIn("abc123", out)
        self.assertNotIn("xyz", out)
        self.assertIn("normal text", out)

    def test_record_redacts_on_disk(self):
        with tempfile.TemporaryDirectory() as td:
            entry = record(td, "t", "k", role="executor", driver="cli",
                           prompt="password=hunter2 do work",
                           output="token: abcdef")
            self.assertNotIn("hunter2", entry["prompt"])
            self.assertNotIn("abcdef", entry["output"])

    def test_recommend_needs_samples(self):
        rows = [{"arm": "single", "verify_ok": True, "tokens_in": 10}] * 3
        self.assertIsNone(recommend(rows)["best_arm"])
        rows = ([{"arm": "single", "verify_ok": True, "tokens_in": 100}] * 5
                + [{"arm": "quad", "verify_ok": False, "tokens_in": 100}] * 5)
        self.assertEqual(recommend(rows)["best_arm"], "single")

    def test_ledger_append_locked_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(5):
                self.assertTrue(append_attempt(td, {"arm": "x", "calls": i}))
            self.assertEqual(len(read_attempts(td)), 5)


if __name__ == "__main__":
    unittest.main()
