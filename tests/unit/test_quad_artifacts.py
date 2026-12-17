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

    def test_inspect_artifact_is_read_only_audited_escape_hatch(self):
        with tempfile.TemporaryDirectory(prefix="quad-inspect-") as tmp:
            topic = Path(tmp)
            detail = topic / "nodes" / "u1" / "forward_out" / "details" / "report.md"
            detail.parent.mkdir(parents=True)
            detail.write_text("深层明细", encoding="utf-8")
            out = QA.inspect_artifact(topic, "u1",
                                      "forward_out/details/report.md",
                                      "排查验收失败原因", caller="tester")
            self.assertTrue(out["ok"])
            self.assertIn("深层明细", out["content"])
            audit = topic / "transcripts" / "inspect.jsonl"
            self.assertTrue(audit.is_file())
            self.assertIn("排查验收失败原因", audit.read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                QA.inspect_artifact(topic, "u1", "../u2/secret.txt", "越界")
            with self.assertRaises(ValueError):
                QA.inspect_artifact(topic, "u1",
                                    "forward_out/details/report.md", "")
            # Tier 3：全树任意节点文件只读可寻址（topic 级路径）。
            other = topic / "nodes" / "u2" / "forward_out" / "details" / "report.md"
            other.parent.mkdir(parents=True)
            other.write_text("其他分支深层明细", encoding="utf-8")
            deep = QA.inspect_artifact(topic, "*", "nodes/u2/forward_out/details/report.md",
                                       "跨模块深层冲突排查")
            self.assertIn("其他分支深层明细", deep["content"])

    def test_search_archive_is_global_fts5_audited_tool(self):
        with tempfile.TemporaryDirectory(prefix="quad-search-") as tmp:
            topic = Path(tmp)
            source = topic / "nodes" / "u1" / "forward_out"
            source.mkdir(parents=True)
            report = source / "summary.md"
            report.write_text("并行写集冲突与早发布接口验证。", encoding="utf-8")
            QA.index_file(topic, "u1", report, kind="report")
            out = QA.search_archive(topic, "并行写集冲突", top_k=3, caller="tester")
            self.assertTrue(out["ok"])
            self.assertEqual(out["results"][0]["source_unit"], "u1")
            self.assertTrue((topic / "transcripts" / "archive-search.jsonl").is_file())

    def test_index_unit_tree_covers_details_manifest_contracts_and_audits(self):
        with tempfile.TemporaryDirectory(prefix="quad-tree-index-") as tmp:
            topic = Path(tmp)
            base = topic / "nodes" / "u1"
            (base / "forward_out" / "details").mkdir(parents=True)
            (base / "reverse_out").mkdir(parents=True)
            (base / "contracts").mkdir(parents=True)
            (base / "private").mkdir(parents=True)
            (base / "forward_out" / "details" / "design.md").write_text(
                "鉴权令牌刷新采用双令牌轮换设计。", encoding="utf-8")
            (base / "reverse_out" / "manifest.md").write_text(
                "交付清单：auth 模块与 refresh_token 接口。", encoding="utf-8")
            (base / "contracts" / "current.json").write_text(
                '{"contracts":[{"interface_name":"auth_token"}]}', encoding="utf-8")
            (base / "private" / "draft.md").write_text(
                "私有草稿不应进入索引：鉴权令牌刷新", encoding="utf-8")
            refs = QA.index_unit_tree(topic, "u1")
            uris = {r["uri"] for r in refs}
            self.assertIn("topic-artifact:u1/forward_out/details/design.md", uris)
            self.assertIn("topic-artifact:u1/reverse_out/manifest.md", uris)
            self.assertIn("topic-artifact:u1/contracts/current.json", uris)
            self.assertFalse(any("private/" in u for u in uris), uris)
            found = QA.search_archive(topic, "鉴权令牌刷新", top_k=5)
            self.assertTrue(any("forward_out/details/design.md" in r["uri"]
                                for r in found["results"]), found)
            detail = QA.inspect_artifact(topic, "u1",
                                         "forward_out/details/design.md",
                                         "核对令牌刷新设计")
            self.assertIn("双令牌轮换", detail["content"])
            audit = (topic / "transcripts" / "inspect.jsonl").read_text(encoding="utf-8")
            self.assertIn("核对令牌刷新设计", audit)


if __name__ == "__main__":
    unittest.main(verbosity=2)
