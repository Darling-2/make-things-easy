#!/usr/bin/env python3
"""v6.73: transcript redaction + attempt calibration consumer."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow.attempt_ledger import (  # noqa: E402
    append_attempt, append_attempt_record, read_attempts, recommend)
from agent_stack.store.transcripts import record, redact  # noqa: E402


class CalibrationTests(unittest.TestCase):
    def test_redact_secret_shapes(self):
        out = redact("api_key=abc123 Authorization: Bearer xyz "
                     "sk-" + "1" * 20 + " normal text")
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

    def test_ledger_rows_carry_time_identity_and_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            ok, row = append_attempt_record(
                td, {"arm": "x", "idempotency_key": "k-1", "calls": 1})
            self.assertTrue(ok)
            self.assertTrue(row["attempt_id"])
            self.assertIn("+00:00", row["ts_utc"])  # ISO 带时区
            # 同幂等键重试：不双计，返回已有行（calls 不被覆盖）
            ok2, row2 = append_attempt_record(
                td, {"arm": "x", "idempotency_key": "k-1", "calls": 99})
            self.assertTrue(ok2)
            self.assertEqual(row2["attempt_id"], row["attempt_id"])
            self.assertEqual(row2["calls"], 1)
            self.assertEqual(len(read_attempts(td)), 1)

    def test_ledger_legacy_rows_marked_and_duplicates_deduped(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "attempts.jsonl"
            path.write_text(
                '{"arm": "old", "calls": 1}\n'
                '{"arm": "x", "attempt_id": "a1", "calls": 2}\n'
                '{"arm": "x", "attempt_id": "a1", "calls": 3}\n',
                encoding="utf-8")
            rows = read_attempts(td)
            self.assertEqual(len(rows), 2)  # 同 attempt_id 历史重复去重
            self.assertEqual(rows[0]["_legacy_missing"],
                             ["ts_utc", "attempt_id"])  # 标注不伪造
            self.assertNotIn("ts_utc", rows[0])

    def test_ledger_append_locked_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(5):
                self.assertTrue(append_attempt(td, {"arm": "x", "calls": i}))
            self.assertEqual(len(read_attempts(td)), 5)


if __name__ == "__main__":
    unittest.main()
