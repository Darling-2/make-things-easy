#!/usr/bin/env python3
"""自主双角色：探索者向外（外部研究管线）、管理者向内（内部指标提议）。

钉住：提议结构与来源区分、fake fetcher 全链、去重、无网降级不伪造、
内部指标提议、双角色调度配额分离。全程临时目录，不上网、不调模型。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import autonomy_roles as AR  # noqa: E402


class FakeFetcher:
    def __init__(self, docs=None, fail=False):
        self.docs = docs or []
        self.fail = fail
        self.calls = []

    def fetch(self, kind, query):
        self.calls.append((kind, query))
        if self.fail:
            raise AR.FetchError(f"{kind} 取数失败：URLError offline")
        return [dict(d, kind=kind) for d in self.docs]


DOCS = [{"url": "https://github.com/example/agent-orchestration",
         "title": "example/agent-orchestration",
         "summary": "recursive multi-agent orchestration delegation "
                    "license=MIT stars=1000",
         "fetched_at": "2026-12-19 23:00:00"}]


class ProposalShapeTests(unittest.TestCase):
    def test_external_requires_sources(self):
        self.assertIsNone(AR.normalize_proposal(
            {"problem": "p", "proposal": "q"},
            origin_kind="external", author="explorer"))
        p = AR.normalize_proposal(
            {"problem": "p", "proposal": "q", "sources": DOCS,
             "reuse_mode": "bogus", "diff_vs_self": "d"},
            origin_kind="external", author="explorer")
        self.assertEqual(p["origin_kind"], "external")
        self.assertEqual(p["reuse_mode"], "adapt")  # 非法值降级并标注
        self.assertTrue(any("reuse_mode" in r for r in p["risks"]))

    def test_normalize_proposal_preserves_finding_fields(self):
        p = AR.normalize_proposal({
            "problem": "p", "proposal": "do", "alternatives": ["alt"],
            "touched_paths": ["src/x.py"], "new_dimensions": ["dim"],
            "producer_model": "gpt-x", "effort": "large",
            "extra_proposals": [{"problem": "side"}],
            "streams": [{"scope": "web"}],
            "used_at": "2026-12-20 10:00",
            "evidence": [{"url": "https://example.com/a"}],
        }, origin_kind="internal", author="manager")
        self.assertEqual(p["alternatives"], ["alt"])
        self.assertEqual(p["touched_paths"], ["src/x.py"])
        self.assertEqual(p["new_dimensions"], ["dim"])
        self.assertEqual(p["producer_model"], "gpt-x")
        self.assertEqual(p["extra_proposals"], [{"problem": "side"}])
        self.assertEqual(p["streams"], [{"scope": "web"}])
        self.assertEqual(p["used_at"], "2026-12-20 10:00")
        self.assertEqual(p["evidence"], ["https://example.com/a"])

    def test_internal_shape_and_dedup(self):
        p = AR.normalize_proposal(
            {"problem": "失败模式重复", "proposal": "根因修复",
             "root_cause": "结构性", "evidence": ["fp×5"]},
            origin_kind="internal", author="manager")
        self.assertEqual(p["origin_kind"], "internal")
        self.assertEqual(p["reuse_mode"], "")
        queue, added = AR.enqueue([], [p, dict(p)])
        self.assertEqual(len(added), 1)  # 新颖度去重
        queue2, added2 = AR.enqueue(queue, [p])
        self.assertEqual(added2, [])


class ExplorerPipelineTests(unittest.TestCase):
    def test_fake_fetcher_full_chain(self):
        f = FakeFetcher(DOCS)
        out = AR.explorer_research(fetcher=f, fetch_budget=6)
        self.assertFalse(out["degraded"])
        self.assertTrue(out["proposals"])
        p = out["proposals"][0]
        self.assertEqual(p["origin_kind"], "external")
        self.assertIn(p["reuse_mode"], AR.REUSE_MODES)
        self.assertTrue(p["sources"][0]["url"].startswith("https://"))
        self.assertTrue(p["diff_vs_self"])
        self.assertEqual(len(out["tasks"]), 2)
        kinds = {k for k, _ in f.calls}
        self.assertTrue({"github", "arxiv", "docs"} <= kinds)

    def test_offline_degrades_without_fabrication(self):
        out = AR.explorer_research(fetcher=FakeFetcher(fail=True))
        self.assertTrue(out["degraded"])
        self.assertEqual(out["proposals"], [])
        self.assertTrue(out["errors"])

    def test_fetch_budget_bounded(self):
        f = FakeFetcher(DOCS)
        out = AR.explorer_research(fetcher=f, fetch_budget=2)
        self.assertEqual(out["fetches"], 2)
        self.assertTrue(any("配额" in e for e in out["errors"]))

    def test_weak_themes_prioritized(self):
        tasks = AR.research_tasks({"weak_themes": ["verification"]},
                                  cursor=3)
        self.assertEqual(tasks[0]["theme"], "verification")

    def test_http_fetcher_cache_and_rate_limit(self):
        with tempfile.TemporaryDirectory() as td:
            calls = {"n": 0}

            class Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"items": [{
                        "html_url": "https://github.com/a/b",
                        "full_name": "a/b", "description": "x",
                        "stargazers_count": 1,
                        "license": {"spdx_id": "MIT"},
                        "updated_at": "2026-12-01"}]}).encode()

            def opener(req, timeout=None):
                calls["n"] += 1
                return Resp()

            now = [1000.0]
            hf = AR.HttpFetcher(cache_dir=td, opener=opener,
                                clock=lambda: now[0],
                                sleeper=lambda s: now.__setitem__(0, now[0] + s))
            d1 = hf.fetch("github", "agent")
            d2 = hf.fetch("github", "agent")
            self.assertEqual(calls["n"], 1)  # 第二次命中缓存不上网
            self.assertEqual(hf.cache_hits, 1)
            self.assertEqual(d1[0]["url"], "https://github.com/a/b")
            self.assertEqual(d1, d2)


class ManagerInternalTests(unittest.TestCase):
    def test_internal_proposals_from_metrics(self):
        metrics = {
            "attempts": 40,
            "failure_modes": [("gate-e1", 5)],
            "checker_disagreements": 8,
            "tokens_total": 1_200_000, "tokens_per_attempt": 30000,
            "stall": {"stall": True, "reasons": ["no_success_in_window"],
                      "n": 8, "success_rate": 0.0},
            "topic_phases": {"failed": 4, "closed": 6},
            "code": {"py_files": 100, "lines": 60000,
                     "largest": [(4412, "src/agent_stack/flow/quad_runner.py")],
                     "long_functions": 12},
        }
        props = AR.internal_proposals(metrics)
        self.assertGreaterEqual(len(props), 4)
        self.assertTrue(all(p["origin_kind"] == "internal" for p in props))
        self.assertTrue(all(p["evidence"] and p["root_cause"]
                            for p in props))

    def test_no_metrics_no_fabricated_proposals(self):
        self.assertEqual(AR.internal_proposals({"attempts": 0}), [])
        self.assertEqual(AR.internal_proposals({}), [])

    def test_collect_metrics_from_attempt_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            os.environ["AGENT_STACK_HOME"] = td
            os.environ["AGENT_STACK_TOPICS"] = str(Path(td) / "topics")
            os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(td) / "life")
            from agent_stack.flow.attempt_ledger import append_attempt
            from agent_stack.store.topic import TopicStore, tag_for
            store = TopicStore(Path(td) / "topics")
            store.create("t1", "目标", tag_for("human"))
            for _ in range(4):
                append_attempt(store.dir("t1"), {
                    "gate": "E1", "verdict": "fail", "verify_ok": False,
                    "defect_fingerprint": "gate-e1",
                    "tokens_in": 100, "tokens_out": 50})
            m = AR.collect_internal_metrics(store, stack_root=ROOT)
            self.assertEqual(m["attempts"], 4)
            self.assertEqual(m["failure_modes"][0], ("gate-e1", 4))
            self.assertIn("verification", m["weak_themes"])
            self.assertGreater(m["code"]["lines"], 0)


class SchedulingTests(unittest.TestCase):
    def test_role_quotas_separate_in_defaults(self):
        from agent_stack.flow import autonomy as A
        cfg = A.DEFAULTS
        self.assertIn("explorer_every_s", cfg)
        self.assertIn("manager_every_s", cfg)
        self.assertNotEqual(cfg["explorer_max_per_day"],
                            cfg["manager_max_per_day"])
        self.assertGreater(cfg["explorer_fetch_budget"], 0)
        st = A._blank()
        for k in ("last_explorer_at", "explorer_count_today",
                  "manager_count_today", "research_cursor"):
            self.assertIn(k, st)


if __name__ == "__main__":
    unittest.main()
