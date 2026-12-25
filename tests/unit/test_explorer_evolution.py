#!/usr/bin/env python3
"""探索者深挖/研究记忆/确定性判定信号 + 管理者趋势提案。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import autonomy_roles as AR  # noqa: E402


class FakeFetcher:
    def __init__(self, docs):
        self.docs = docs
        self.deep_calls = []

    def fetch(self, kind, query):
        return list(self.docs) if kind == "github" else []

    def fetch_deep(self, doc):
        self.deep_calls.append(doc["url"])
        return {**doc, "deep": True,
                "summary": doc["summary"] + "\n[深挖摘录] README 内容"}


DOC = {"kind": "github", "url": "https://github.com/x/y",
       "title": "x/y", "summary": "recursive multi-agent orchestration",
       "stars": 5000, "license": "MIT", "fetched_at": "2026-12-22"}


class ExplorerEvolutionTests(unittest.TestCase):
    def test_seen_urls_skipped_and_deep_fetch(self):
        fetcher = FakeFetcher([DOC])
        out = AR.explorer_research(fetcher=fetcher, fetch_budget=3)
        self.assertEqual(len(out["proposals"]), 1)
        self.assertEqual(out["deep_fetches"], 1)
        # 已研究过的来源不再重复分析
        out2 = AR.explorer_research(
            fetcher=FakeFetcher([DOC]), fetch_budget=3,
            seen_urls={DOC["url"]})
        self.assertEqual(out2["proposals"], [])
        self.assertGreaterEqual(out2["skipped_seen"], 1)

    def test_deterministic_rejects_unlicensed_or_archived(self):
        task = AR.research_tasks(limit=1)[0]
        docs = [
            {**DOC, "url": "https://github.com/a/b", "title": "a/b",
             "license": None},
            {**DOC, "url": "https://github.com/c/d", "title": "c/d",
             "archived": True},
            DOC,
        ]
        props = AR._default_analyzer(task, docs)
        modes = [p["reuse_mode"] for p in props]
        self.assertEqual(modes, ["reject", "reject", "adapt"])
        self.assertIn("许可证不清晰", props[0]["evidence"][1])

    def test_rejected_themes_deprioritized(self):
        tasks = AR.research_tasks(
            cursor=0, limit=2,
            rejected_themes={"multi-agent-orchestration": 5,
                             "verification": 5})
        themes = [t["theme"] for t in tasks]
        self.assertNotIn("multi-agent-orchestration", themes)

    def test_trend_proposal_on_degradation(self):
        metrics = {"attempts": 100, "failure_modes": [],
                   "checker_disagreements": 0, "tokens_per_attempt": 100,
                   "stall": {}, "code": {}, "topic_phases": {},
                   "window_recent": {"judged": 50, "success_rate": 0.4,
                                     "attempts": 50,
                                     "tokens_per_attempt": 100},
                   "window_prior": {"judged": 50, "success_rate": 0.8,
                                    "attempts": 50,
                                    "tokens_per_attempt": 100}}
        props = AR.internal_proposals(metrics)
        self.assertTrue(any("退化" in p["problem"] for p in props))

    def test_code_signal_paths_are_posix(self):
        # 同一问题跨平台必须同一身份：Windows 反斜杠路径会让
        # 去重/冷却分叉（CI 实证重复提案抢占失败种子）。
        code = AR._code_signals(ROOT)
        for _n, path in code["largest"]:
            self.assertNotIn("\\", path)

    def test_largest_file_unchanged_not_reproposed(self):
        metrics = {"attempts": 0, "failure_modes": [],
                   "checker_disagreements": 0, "tokens_per_attempt": None,
                   "stall": {}, "topic_phases": {},
                   "code": {"largest": [[5000, "src/big.py"]],
                            "py_files": 10, "lines": 9000,
                            "long_functions": 3}}
        first = AR.internal_proposals(metrics)
        self.assertTrue(any("最大模块" in p["problem"] for p in first))
        again = AR.internal_proposals(metrics, previous=metrics)
        self.assertFalse(any("最大模块" in p["problem"] for p in again))


if __name__ == "__main__":
    unittest.main()
