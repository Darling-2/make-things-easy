#!/usr/bin/env python3
"""Pilot 落地包：preflight 拒绝假跑、判读门槛、报告渲染。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import eval_paper as EP  # noqa: E402


def _tasks(n=10):
    return [{"id": f"t{i}", "family": "parallel_breadth" if i % 2 else "coupled_negative",
             "goal": f"goal {i}", "hidden_acceptance": "python3 -c 'assert True'",
             "setup_files": {}, "budget_tokens": 300000} for i in range(n)]


def _rows(q_pass=8, s_pass=5, n=10, k=3, fake=False, usage_unknown=False,
          q_tok=100000, s_tok=100000):
    rows = []
    for i in range(n):
        for arm, passed_n, tok in (("Q1", q_pass, q_tok), ("S1", s_pass, s_tok)):
            for j in range(1, k + 1):
                passed = i < passed_n
                rows.append({
                    "task": f"t{i}", "arm": arm, "k": j, "passed": passed,
                    "phase": "closed" if passed else "failed",
                    "first_pass": passed, "in_tok": tok, "out_tok": 0,
                    "cache_read": 0, "calls": 5, "censored": False,
                    "fake": fake, "mode": "fake" if fake else "live",
                    "usage_unknown": usage_unknown,
                    "config_sha": "abc", "family": "parallel_breadth",
                    "defects": [], "run_ts": "2026-12-22 00:00:00"})
    return rows


class PreflightTests(unittest.TestCase):
    def test_fake_ok_with_warning(self):
        with tempfile.TemporaryDirectory() as td:
            pf = EP.pilot_preflight(_tasks(), ["Q1", "S1"], 3,
                                    budget_tokens=300000, executor="fake",
                                    out=str(Path(td) / "r.jsonl"))
        self.assertTrue(pf["ok"], pf["errors"])
        self.assertEqual(pf["estimate"]["cells"], 60)
        self.assertEqual(pf["estimate"]["max_tokens_total"], 18_000_000)
        self.assertTrue(any("fake" in w for w in pf["warnings"]))

    def test_missing_hidden_and_budget_rejected(self):
        tasks = _tasks()
        tasks[0]["hidden_acceptance"] = ""
        tasks[1]["budget_tokens"] = None
        with tempfile.TemporaryDirectory() as td:
            pf = EP.pilot_preflight(tasks, ["Q1", "S1"], 1,
                                    budget_tokens=None, executor="fake",
                                    out=str(Path(td) / "r.jsonl"))
        self.assertFalse(pf["ok"])
        self.assertTrue(any("hidden_acceptance" in e for e in pf["errors"]))
        self.assertTrue(any("预算帽" in e for e in pf["errors"]))

    def test_wrong_arms_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            pf = EP.pilot_preflight(_tasks(), ["Q1"], 1,
                                    budget_tokens=1, executor="fake",
                                    out=str(Path(td) / "r.jsonl"))
        self.assertFalse(pf["ok"])

    def test_external_private_holdout_passes_pilot_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            holdout = Path(td) / "holdout.json"
            holdout.write_text(json.dumps(
                {"commands": ["python3 -c 'assert True'"],
                 "canary": "secret-canary"}), encoding="utf-8")
            tasks = _tasks(1)
            tasks[0].pop("hidden_acceptance")
            tasks[0]["private_holdout_file"] = str(holdout)
            pf = EP.pilot_preflight(
                tasks, ["Q1", "S1"], 1, budget_tokens=300000,
                executor="fake", out=str(Path(td) / "r.jsonl"),
                repo_root=root)
        self.assertTrue(pf["ok"], pf["errors"])

    def test_holdout_inside_repo_rejected_by_pilot_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            holdout = root / "hidden.json"
            holdout.write_text(json.dumps(
                {"commands": ["true"]}), encoding="utf-8")
            tasks = _tasks(1)
            tasks[0].pop("hidden_acceptance")
            tasks[0]["holdout_file"] = "hidden.json"
            pf = EP.pilot_preflight(
                tasks, ["Q1", "S1"], 1, budget_tokens=300000,
                executor="fake", out=str(Path(td) / "r.jsonl"),
                repo_root=root)
        self.assertFalse(pf["ok"])
        self.assertTrue(any("私有 holdout 不可用" in e for e in pf["errors"]),
                        pf["errors"])

    def test_live_without_supply_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "config").mkdir()
            (repo / "config" / "providers.json").write_text(json.dumps({
                "egress": "gateway",
                "providers": {"gateway": {
                    "base_url": "http://127.0.0.1:9/v1",
                    "key_env": "DEFINITELY_UNSET_KEY_XYZ"}}}),
                encoding="utf-8")
            (repo / "config" / "model-rank.json").write_text(
                json.dumps({"entries": [{"model": "m", "alive": True}]}),
                encoding="utf-8")
            pf = EP.pilot_preflight(_tasks(), ["Q1", "S1"], 1,
                                    budget_tokens=300000, executor="live",
                                    out=str(repo / "r.jsonl"),
                                    repo_root=repo, probe=True)
        self.assertFalse(pf["ok"])
        self.assertTrue(any("无可用供给" in e for e in pf["errors"]), pf)
        self.assertTrue(any("连不上" in e for e in pf["errors"]), pf)

    def test_resume_counts_done_cells(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "r.jsonl"
            out.write_text(json.dumps({"task": "t0", "arm": "Q1", "k": 1}) + "\n",
                           encoding="utf-8")
            pf = EP.pilot_preflight(_tasks(), ["Q1", "S1"], 3,
                                    budget_tokens=300000, executor="fake",
                                    out=str(out))
        self.assertEqual(pf["estimate"]["cells_done"], 1)
        self.assertEqual(pf["estimate"]["cells_todo"], 59)


class VerdictTests(unittest.TestCase):
    def test_go(self):
        v = EP.pilot_verdict(_rows(q_pass=9, s_pass=5))
        self.assertTrue(v["capability_claim"], v["claim_blockers"])
        self.assertEqual(v["verdict"], "go", v)
        self.assertGreaterEqual(v["passed_diff"], 0.10)
        self.assertIsNotNone(v["permutation_p"])

    def test_no_go(self):
        v = EP.pilot_verdict(_rows(q_pass=4, s_pass=6))
        self.assertEqual(v["verdict"], "no-go", v)

    def test_fake_not_claimable(self):
        v = EP.pilot_verdict(_rows(fake=True))
        self.assertEqual(v["verdict"], "not_claimable")
        self.assertFalse(v["capability_claim"])

    def test_usage_unknown_not_claimable(self):
        v = EP.pilot_verdict(_rows(usage_unknown=True))
        self.assertEqual(v["verdict"], "not_claimable")

    def test_cost_ratio_blocks_go(self):
        v = EP.pilot_verdict(_rows(q_pass=9, s_pass=5,
                                   q_tok=400000, s_tok=100000))
        self.assertNotEqual(v["verdict"], "go", v)
        self.assertGreater(v["cost_ratio"], 1.5)

    def test_incomplete_cells_not_claimable(self):
        rows = _rows()
        rows = [r for r in rows if not (r["task"] == "t0" and r["arm"] == "S1")]
        v = EP.pilot_verdict(rows)
        self.assertEqual(v["verdict"], "not_claimable")

    def test_markdown_report(self):
        md = EP.render_pilot_markdown(EP.pilot_verdict(_rows(q_pass=9, s_pass=5)),
                                      runs="/tmp/r.jsonl")
        self.assertIn("结论：go", md)
        self.assertIn("每成功成本", md)
        self.assertIn("parallel_breadth", md)
        self.assertIn("superiority_claim=", md)
        self.assertIn("扩样门槛", md)


class SuperiorityTests(unittest.TestCase):
    def test_exact_mcnemar_p(self):
        from agent_stack.flow import pilot_stats as PS
        self.assertIsNone(PS.exact_mcnemar_p(0, 0))
        self.assertEqual(PS.exact_mcnemar_p(1, 1), 1.0)
        self.assertAlmostEqual(PS.exact_mcnemar_p(5, 0), 0.0625, places=6)
        self.assertAlmostEqual(PS.exact_mcnemar_p(10, 0), 2 / 1024, places=6)

    def test_go_does_not_imply_superiority(self):
        """go（扩样门槛）可以成立而严格优越性不成立：p 值过了才可宣称。"""
        v = EP.pilot_verdict(_rows(q_pass=9, s_pass=5))
        self.assertEqual(v["verdict"], "go")
        self.assertFalse(v["superiority_claim"], v)
        self.assertTrue(any("McNemar" in r for r in v["superiority_blockers"]))
        gate = EP.pilot_superiority_gate(_rows(q_pass=9, s_pass=5))
        self.assertFalse(gate["superiority_claim"])
        self.assertGreater(gate["wins"], 0)

    def test_strong_separation_claims_superiority(self):
        v = EP.pilot_verdict(_rows(q_pass=10, s_pass=1, q_tok=100000,
                                   s_tok=100000))
        self.assertTrue(v["capability_claim"], v["claim_blockers"])
        self.assertTrue(v["superiority_claim"], v["superiority_blockers"])
        self.assertLessEqual(v["exact_mcnemar_p"], 0.05)
        self.assertEqual(v["paired_losses"], 0)

    def test_cost_ratio_blocks_superiority(self):
        v = EP.pilot_verdict(_rows(q_pass=10, s_pass=1, q_tok=2000000,
                                   s_tok=100000))
        self.assertGreater(v["cost_ratio"], 1.5)
        self.assertFalse(v["superiority_claim"])
        self.assertTrue(any("成本" in r for r in v["superiority_blockers"]))

    def test_not_claimable_blocks_superiority_with_reasons(self):
        v = EP.pilot_verdict(_rows(q_pass=10, s_pass=1, fake=True))
        self.assertFalse(v["superiority_claim"])
        self.assertTrue(any("口径不满足" in r for r in v["superiority_blockers"]))


if __name__ == "__main__":
    unittest.main()
