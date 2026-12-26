#!/usr/bin/env python3
"""跨 Topic 只读 FTS5 检索 + 有界用户记忆（`store/global_index.py` / `store/user_memory.py`）。

钉住：
  · 只索引定型产物（RESULT/BRIEF/report/evidence），不碰转录/private/密钥/二进制/链接；
  · 增量索引：未变跳过、改动重建、删除移除；库不存在写 unknown 不写 0；
  · 中文二元组检索 + 来源 sha256 + topic 过滤；
  · 有界记忆：超限抛 MemoryLimitError（不截断、不淘汰旧内容）、缺失读 unknown；
  · 冻结注入默认关；开时渲染 USER/MEMORY（超限标警告不静默）；
  · 接线：`Agent.act` 在开关开时把冻结快照追加进提示词，关时提示词不变。
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.base import Agent, AgentTask  # noqa: E402
from agent_stack.agents.session import SessionResult  # noqa: E402
from agent_stack.store import global_index as GI  # noqa: E402
from agent_stack.store import user_memory as UM  # noqa: E402


@contextlib.contextmanager
def _env(**values):  # noqa: dup（测试自包含环境夹具，文件可独立直跑）
    old = {k: os.environ.get(k) for k in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class GlobalIndexTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="global-index-")
        self.tmp = Path(self._td.name)
        self.topics = self.tmp / "topics"
        self.db = self.tmp / "index.sqlite3"
        alpha = self.topics / "alpha"
        (alpha / "phase3_aggregated").mkdir(parents=True)
        (alpha / "phase3_aggregated" / "report.md").write_text(
            "修复并行写集冲突；验证 C2 返工两轮后通过。", encoding="utf-8")
        (alpha / "RESULT.md").write_text(
            "# 结果\n最终交付通过 F1。", encoding="utf-8")
        (alpha / "transcripts").mkdir()
        (alpha / "transcripts" / "raw.jsonl").write_text(
            "并行写集冲突 的原始对话与密钥", encoding="utf-8")
        (alpha / "private").mkdir()
        (alpha / "private" / "secret.md").write_text(
            "并行写集冲突 private 内容", encoding="utf-8")
        beta = self.topics / "beta"
        beta.mkdir()
        (beta / "BRIEF.md").write_text("目标：优化模型供给稳定性。",
                                       encoding="utf-8")
        (beta / "RESULT.md").write_text("模型供给切换 Magpie 后稳定。",
                                        encoding="utf-8")
        self.alpha = alpha
        self.beta = beta

    def tearDown(self):
        self._td.cleanup()

    def test_index_only_curated_outputs_and_search_ranks_with_hashes(self):
        report = GI.index_topics(self.topics, db_path=self.db, now=100.0)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["topics"], 2)
        self.assertEqual(report["indexed"], 4)
        self.assertEqual(report["unchanged"], 0)
        out = GI.search("并行写集冲突", db_path=self.db, top_k=5)
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["results"])
        top = out["results"][0]
        self.assertEqual(top["topic"], "alpha")
        self.assertEqual(top["rel"], "phase3_aggregated/report.md")
        self.assertIn("并行写集冲突", top["snippet"])
        digest = hashlib.sha256(
            (self.alpha / "phase3_aggregated" / "report.md").read_bytes()
        ).hexdigest()
        self.assertEqual(top["sha256"], digest)
        self.assertTrue(top["uri"].startswith("global-artifact:alpha/"))
        # 转录与 private 不入索引（哪怕含关键词）。
        rels = {(r["topic"], r["rel"]) for r in GI.search(
            "并行写集冲突", db_path=self.db, top_k=10)["results"]}
        self.assertTrue(all("transcript" not in rel and "private" not in rel
                            for _t, rel in rels))
        # topic 过滤。
        beta_only = GI.search("模型供给", db_path=self.db, topic="beta")
        self.assertTrue(beta_only["results"])
        self.assertTrue(all(r["topic"] == "beta"
                            for r in beta_only["results"]))
        # 空查询。
        self.assertEqual(GI.search("   ", db_path=self.db)["status"],
                         "empty_query")

    def test_incremental_reindex_updates_and_removes(self):
        first = GI.index_topics(self.topics, db_path=self.db, now=100.0)
        self.assertEqual(first["indexed"], 4)
        second = GI.index_topics(self.topics, db_path=self.db, now=200.0)
        self.assertEqual(second["indexed"], 0)
        self.assertEqual(second["unchanged"], 4)
        # 改动一份文件 → 只重建它。
        (self.beta / "BRIEF.md").write_text("目标：改为优化检索稳定性。",
                                            encoding="utf-8")
        third = GI.index_topics(self.topics, db_path=self.db, now=300.0)
        self.assertEqual(third["indexed"], 1)
        self.assertEqual(third["unchanged"], 3)
        hit = GI.search("检索稳定性", db_path=self.db)
        self.assertEqual(hit["results"][0]["topic"], "beta")
        # 删除文件 → 索引同步移除。
        (self.beta / "BRIEF.md").unlink()
        fourth = GI.index_topics(self.topics, db_path=self.db, now=400.0)
        self.assertEqual(fourth["removed"], 1)
        gone = GI.search("改为优化检索", db_path=self.db)["results"]
        self.assertTrue(all(r["rel"] != "BRIEF.md" for r in gone))

    def test_skips_symlinks_large_and_binary_and_unknown_when_missing(self):
        outside = self.tmp / "outside.md"
        outside.write_text("外部文件 不应被索引", encoding="utf-8")
        (self.beta / "RESULT.md").unlink()
        (self.beta / "RESULT.md").symlink_to(outside)
        (self.beta / "phase3_aggregated").mkdir()
        (self.beta / "phase3_aggregated" / "report.md").write_bytes(
            b"\x00\x01binary")
        big = self.beta / "BRIEF.md"
        big.write_text("x" * (GI.MAX_INDEX_BYTES + 10), encoding="utf-8")
        report = GI.index_topics(self.topics, db_path=self.db, now=10.0)
        self.assertEqual(report["status"], "ok")
        self.assertGreaterEqual(report["skipped"], 3)
        out = GI.search("外部文件", db_path=self.db)
        self.assertEqual(out["results"], [])
        self.assertEqual(out["status"], "ok")
        # 库不存在：unknown（不写 0）。
        missing = self.tmp / "nope.sqlite3"
        self.assertEqual(GI.search("任意", db_path=missing)["status"],
                         "index_missing")
        self.assertEqual(GI.search("任意", db_path=missing)["results"], [])
        summary = GI.summary(db_path=missing)
        self.assertEqual(summary["status"], "unknown")
        self.assertIsNone(summary["files"])
        self.assertIsNone(summary["topics"])


class UserMemoryTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="user-memory-")
        self.dir = Path(self._td.name) / "profile"

    def tearDown(self):
        self._td.cleanup()

    def test_bounded_write_errors_instead_of_truncating_or_evicting(self):
        with _env(AGENT_STACK_PROFILE_DIR=str(self.dir),
                  AGENT_STACK_PROFILE_INJECT=None):
            missing = UM.read("USER")
            self.assertEqual(missing["status"], "unknown")
            self.assertEqual(missing["content"], "unknown")
            written = UM.write("USER", "偏好中文回答")
            self.assertEqual(written["status"], "ok")
            self.assertEqual(written["chars"], 6)
            self.assertEqual(written["limit"], 1375)
            # 恰好上限允许。
            UM.write("MEMORY", "m" * 2200)
            self.assertEqual(UM.read("MEMORY")["chars"], 2200)
            # 超限：抛错，旧内容原样保留（不截断、不静默淘汰）。
            with self.assertRaises(UM.MemoryLimitError) as ctx:
                UM.write("USER", "x" * 1376)
            self.assertIn("1376", str(ctx.exception))
            self.assertIn("1375", str(ctx.exception))
            self.assertEqual(UM.read("USER")["content"], "偏好中文回答")
            with self.assertRaises(UM.MemoryLimitError):
                UM.write("MEMORY", "y" * 2201)
            self.assertEqual(UM.read("MEMORY")["content"], "m" * 2200)
            with self.assertRaises(ValueError):
                UM.write("OTHER", "x")
            with self.assertRaises(ValueError):
                UM.write("USER", "bad\x00byte")

    def test_frozen_prompt_block_default_off_and_unknown_rendering(self):
        with _env(AGENT_STACK_PROFILE_DIR=str(self.dir),
                  AGENT_STACK_PROFILE_INJECT=None):
            self.assertFalse(UM.inject_enabled())
            self.assertEqual(UM.prompt_block(), "")
        with _env(AGENT_STACK_PROFILE_DIR=str(self.dir),
                  AGENT_STACK_PROFILE_INJECT="on"):
            block = UM.prompt_block()
            self.assertIn("### USER", block)
            self.assertIn("unknown", block)
            UM.write("USER", "喜欢先给结论")
            snap = UM.snapshot()
            UM.write("USER", "后来改的")
            frozen = UM.prompt_block(snap)
            self.assertIn("喜欢先给结论", frozen)
            self.assertNotIn("后来改的", frozen)
            # 超限文件（人手改超了）：读取标 over_limit，注入有界并提示。
            UM.path_for("MEMORY").write_text("z" * 2300, encoding="utf-8")
            over = UM.read("MEMORY")
            self.assertEqual(over["status"], "over_limit")
            rendered = UM.prompt_block()
            self.assertIn("超限", rendered)
            self.assertLess(len(rendered), 1375 + 2200 + 600)
            status = UM.status()
            self.assertEqual(status["items"]["MEMORY"]["status"], "over_limit")
            self.assertTrue(status["inject_enabled"])

    def test_agent_prompt_injection_wiring_default_off(self):
        class _Dummy(Agent):
            role = "executor"

            def prompt_body(self, task):
                return "PROMPT_BODY"

        captured: list[str] = []

        def fake_run(role, prompt, cwd, **kwargs):
            captured.append(prompt)
            return SessionResult(rc=0, out="DONE")

        with tempfile.TemporaryDirectory(prefix="agent-mem-") as td:
            with _env(AGENT_STACK_HOME=td,
                      AGENT_STACK_PROFILE_DIR=str(self.dir),
                      AGENT_STACK_PROFILE_INJECT=None):
                UM.write("USER", "长期偏好：先验证再交付")
                with mock.patch(
                        "agent_stack.agents.session.run", fake_run):
                    res = _Dummy().act(
                        AgentTask(goal="g", cwd=Path(td)), toolsets="")
                self.assertEqual(res.rc, 0)
                self.assertIn("PROMPT_BODY", captured[-1])
                self.assertNotIn("长期偏好：先验证再交付", captured[-1])
            with _env(AGENT_STACK_HOME=td,
                      AGENT_STACK_PROFILE_DIR=str(self.dir),
                      AGENT_STACK_PROFILE_INJECT="on"):
                with mock.patch(
                        "agent_stack.agents.session.run", fake_run):
                    res = _Dummy().act(
                        AgentTask(goal="g", cwd=Path(td)), toolsets="")
                self.assertEqual(res.rc, 0)
                self.assertIn("长期偏好：先验证再交付", captured[-1])
                self.assertIn("用户画像与长期记忆", captured[-1])


if __name__ == "__main__":
    unittest.main()
