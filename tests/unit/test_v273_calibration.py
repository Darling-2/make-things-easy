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
    append_attempt, append_attempt_record, current_fence, fence_epoch,
    read_attempts, recommend)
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

    def test_ledger_rotation_keeps_generations_and_idempotency(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "attempts.jsonl"
            # 先写满一"代"（手工造大文件触发轮转阈值）
            with patch.dict(os.environ,
                            {"AGENT_STACK_LEDGER_MAX_MB": "0.001",
                             "AGENT_STACK_LEDGER_KEEP": "2"}):
                ok, _ = append_attempt_record(
                    td, {"arm": "x", "idempotency_key": "rot-1",
                         "calls": 1})
                self.assertTrue(ok)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write('{"arm": "pad", "note": "'
                             + "y" * 2000 + '"}\n')
                ok, _ = append_attempt_record(
                    td, {"arm": "x", "idempotency_key": "rot-2",
                         "calls": 2})
                self.assertTrue(ok)
                # 轮转发生：旧代保留、新行进新文件、跨代读取不丢
                self.assertTrue((Path(td) / "attempts.jsonl.1").exists())
                keys = {r.get("idempotency_key")
                        for r in read_attempts(td)}
                self.assertIn("rot-1", keys)
                self.assertIn("rot-2", keys)
                # 轮转后同幂等键重试仍不双计（跨代查键）
                ok, row = append_attempt_record(
                    td, {"arm": "x", "idempotency_key": "rot-1",
                         "calls": 99})
                self.assertTrue(ok)
                self.assertEqual(row["calls"], 1)

    def test_ledger_append_locked_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(5):
                self.assertTrue(append_attempt(td, {"arm": "x", "calls": i}))
            self.assertEqual(len(read_attempts(td)), 5)



class AttemptFencingTests(unittest.TestCase):
    def test_stale_epoch_write_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            ok, _ = append_attempt_record(
                td, {"unit_id": "u1", "epoch": 2, "verify_ok": True})
            self.assertTrue(ok)
            # 旧 attempt 复活写旧 epoch：拒账，不进校准样本
            ok2, info = append_attempt_record(
                td, {"unit_id": "u1", "epoch": 1, "verify_ok": False})
            self.assertFalse(ok2)
            self.assertTrue(info["fenced"])
            self.assertEqual(info["current_epoch"], 2)
            rows = read_attempts(td)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["epoch"], 2)
            # 同 epoch 与更高 epoch 正常落账；其它 Unit 不受影响
            self.assertTrue(append_attempt(
                td, {"unit_id": "u1", "epoch": 2, "verify_ok": True}))
            self.assertTrue(append_attempt(
                td, {"unit_id": "u2", "epoch": 0, "verify_ok": True}))

    def test_fence_epoch_advances_before_new_attempt_writes(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(current_fence(td, "u1"), -1)
            # 恢复路径递增 epoch 后编排层主动推进 fence：
            # 新 attempt 还没写账，旧 epoch 写入已先被拒
            self.assertEqual(fence_epoch(td, "u1", 3), 3)
            self.assertEqual(fence_epoch(td, "u1", 2), 3)  # 只进不退
            ok, info = append_attempt_record(
                td, {"unit_id": "u1", "epoch": 2, "verify_ok": True})
            self.assertFalse(ok)
            self.assertTrue(info["fenced"])
            self.assertTrue(append_attempt(
                td, {"unit_id": "u1", "epoch": 3, "verify_ok": True}))
            # 无 epoch 旧调用方兼容：不参与 fencing
            self.assertTrue(append_attempt(
                td, {"unit_id": "u1", "verify_ok": True}))

    def test_fence_cache_external_edit_and_no_rewrite(self):
        import json as _json
        import os as _os
        from pathlib import Path as _Path
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(append_attempt(
                td, {"unit_id": "u1", "epoch": 2, "verify_ok": True}))
            fence_file = _Path(td) / "attempts-fence.json"
            before = fence_file.stat()
            # epoch 不前进：注册表不重写（Windows fsync 累积超时根源）
            self.assertTrue(append_attempt(
                td, {"unit_id": "u1", "epoch": 2, "verify_ok": True}))
            after = fence_file.stat()
            self.assertEqual(
                (before.st_mtime_ns, before.st_size),
                (after.st_mtime_ns, after.st_size))
            # 外部进程改注册表：缓存按签名失效，必须感知新 fence
            fence_file.write_text(_json.dumps(
                {"u1": 5, "external-marker-unit": 1}), encoding="utf-8")
            _os.utime(fence_file, ns=(after.st_atime_ns,
                                      after.st_mtime_ns + 1_000_000))
            self.assertEqual(current_fence(td, "u1"), 5)
            ok, info = append_attempt_record(
                td, {"unit_id": "u1", "epoch": 3, "verify_ok": True})
            self.assertFalse(ok)
            self.assertTrue(info["fenced"])
            self.assertEqual(info["current_epoch"], 5)


if __name__ == "__main__":
    unittest.main()
