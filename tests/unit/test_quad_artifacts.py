#!/usr/bin/env python3
"""SQLite FTS artifact retrieval tests; no provider or external service."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from agent_stack.flow import quad_artifacts as QA  # noqa: E402


class QuadArtifactTests(unittest.TestCase):
    def test_ranked_retrieval_keeps_source_and_hash_with_cjk_terms(self):
        with tempfile.TemporaryDirectory(prefix="quad-artifacts-") as tmp:
            topic = Path(tmp)
            source = topic / "nodes" / "child_a" / "phase3_aggregated"
            source.mkdir(parents=True)
            report = source / "report.md"
            report.write_text("修复并行任务写集冲突；验证 C2 返工两轮后通过。", encoding="utf-8")
            ref = QA.index_file(topic, "child_a", report, kind="report")
            rows = QA.retrieve(topic, "并行写集冲突", top_k=2, max_chars=500)
            self.assertEqual(rows[0]["uri"], "topic-artifact:child_a/report.md")
            self.assertEqual(rows[0]["sha256"], ref["sha256"])
            self.assertIn("并行任务写集冲突", rows[0]["snippet"])

    def test_rejects_logs_and_session_files(self):
        with tempfile.TemporaryDirectory(prefix="quad-artifacts-") as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("private", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "only report.md"):
                QA.index_file(Path(tmp), "u1", path, kind="report")


if __name__ == "__main__":
    unittest.main(verbosity=2)
