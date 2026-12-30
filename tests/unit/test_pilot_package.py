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
    """真实 Q1/S1 行形状：同预算帽、隐藏验收齐全、控制面用量来源、
    同一 supply_snapshot；Q1 model 是 planner+producer 多值拼接、
    S1 单值（供给快照一致才是同供给池证据）。"""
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
                    "budget_tokens": 300000,
                    "budget": {"tokens": 300000, "wall_s": 1800.0,
                               "tool_calls": 200},
                    "hidden_acceptance_passed": passed,
                    "model": ("fake-quad" if fake and arm == "Q1" else
                              "fake-single" if fake else
                              "plan-m,prod-m" if arm == "Q1" else "prod-m"),
                    "usage_source": ("fake" if fake else
                                     "control_plane_meter" if arm == "Q1"
                                     else "session_meter"),
                    "supply_snapshot": "fake" if fake else "snap-abc",
                    "config_sha": "snap-abc", "family": "parallel_breadth",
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


class AuditUnionTests(unittest.TestCase):
    """verdict 与 equal_budget_audit 取严合一：审计 withheld 时
    verdict 不许 go、superiority 不许 true，原因逐条带出。"""

    def test_model_inconsistent_without_snapshot_not_claimable(self):
        rows = _rows(q_pass=10, s_pass=1)
        for r in rows:
            r.pop("supply_snapshot")
        v = EP.pilot_verdict(rows)
        self.assertEqual(v["verdict"], "not_claimable", v)
        self.assertFalse(v["capability_claim"])
        self.assertFalse(v["superiority_claim"])
        self.assertTrue(any("model_inconsistent" in b
                            for b in v["claim_blockers"]), v["claim_blockers"])

    def test_snapshot_drift_not_claimable(self):
        rows = _rows(q_pass=10, s_pass=1)
        for r in rows:
            if r["arm"] == "S1":
                r["supply_snapshot"] = "snap-other"
        v = EP.pilot_verdict(rows)
        self.assertEqual(v["verdict"], "not_claimable", v)
        self.assertFalse(v["superiority_claim"])
        self.assertTrue(any("supply_snapshot_inconsistent" in b
                            for b in v["claim_blockers"]), v["claim_blockers"])

    def test_unknown_model_not_claimable_despite_snapshot(self):
        rows = _rows(q_pass=10, s_pass=1)
        for r in rows:
            if r["arm"] == "S1":
                r["model"] = "unknown"
        v = EP.pilot_verdict(rows)
        self.assertEqual(v["verdict"], "not_claimable", v)
        self.assertTrue(any("model_unknown" in b
                            for b in v["claim_blockers"]), v["claim_blockers"])

    def test_self_reported_usage_not_claimable(self):
        rows = _rows(q_pass=10, s_pass=1)
        for r in rows:
            r["usage_source"] = "self_reported"
        v = EP.pilot_verdict(rows)
        self.assertEqual(v["verdict"], "not_claimable", v)
        self.assertFalse(v["superiority_claim"])
        self.assertTrue(any("usage_source_non_control" in b
                            for b in v["claim_blockers"]), v["claim_blockers"])

    def test_snapshot_consistent_multimodel_claimable(self):
        v = EP.pilot_verdict(_rows(q_pass=10, s_pass=1))
        self.assertTrue(v["capability_claim"], v["claim_blockers"])
        self.assertTrue(v["equal_budget_audit"]["model_consistent"])
        self.assertEqual(v["equal_budget_audit"]["supply_snapshots"],
                         ["snap-abc"])


class LivePathWiringTests(unittest.TestCase):
    """一键 live 路径接线：顶层 budget 保留、双臂矩阵 preflight、
    S1 预算解析、嵌套 preflight 臂匹配（注入探针，不烧额度）。"""

    def _live_tasks(self, n=2):
        return [{"id": f"t{i}", "family": "parallel_breadth",
                 "goal": f"goal {i}",
                 "hidden_acceptance": "python3 -c 'assert True'",
                 "setup_files": {}, "budget_tokens": 300000,
                 "budget_wall_s": 1800, "budget_tool_calls": 200}
                for i in range(n)]

    def _probes(self):
        return {
            "backend_status": lambda role: {"ok": True, "backend": "cli",
                                            "why": "", "hint": ""},
            "pick_model": lambda kind: "prod-m",
            "probe_model": lambda model: True,
            "token_usage_seam": lambda: {"ok": True, "missing": []},
        }

    def test_load_tasks_top_level_budget_defaults(self):
        doc = {"budget": {"tokens": 300000, "wall_s": 1800,
                          "tool_calls": 200},
               "tasks": [{"id": "a", "goal": "g"},
                         {"id": "b", "goal": "g", "budget_wall_s": 60}]}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tasks.json"
            p.write_text(json.dumps(doc), encoding="utf-8")
            tasks = EP.load_tasks(str(p))
        self.assertEqual(tasks[0]["budget_tokens"], 300000)
        self.assertEqual(tasks[0]["budget_wall_s"], 1800)
        self.assertEqual(tasks[0]["budget_tool_calls"], 200)
        self.assertEqual(tasks[1]["budget_wall_s"], 60)  # 逐题优先

    def test_run_matrix_live_two_arms_preflight_per_arm(self):
        specs = []

        def one_fn(spec):
            specs.append(spec)
            return {"run_id": f"{spec['task']['id']}-{spec['arm']}",
                    "task": spec["task"]["id"], "arm": spec["arm"],
                    "k": spec["k"], "phase": "closed",
                    "in_tok": 1, "out_tok": 1}

        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "r.jsonl")
            summary = EP.run_matrix(
                self._live_tasks(), ["Q1", "S1"], 1, budget_tokens=None,
                executor="live", out=out, one_fn=one_fn,
                log=lambda m: None, preflight_probes=self._probes())
        self.assertEqual(summary["ran"], 4)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual({s["arm"] for s in specs}, {"Q1", "S1"})
        for s in specs:
            self.assertEqual(s["preflight"]["arm"], s["arm"])
            self.assertTrue(s["preflight"]["ok"])
        # ABBA：同题两臂相邻、逐题翻转
        self.assertEqual([(s["task"]["id"], s["arm"]) for s in specs],
                         [("t0", "Q1"), ("t0", "S1"),
                          ("t1", "S1"), ("t1", "Q1")])
        self.assertEqual(set(summary["preflight"]), {"Q1", "S1"})
        self.assertTrue(summary["preflight"]["Q1"]["supply_snapshot"])

    def test_run_matrix_live_rejects_other_arms(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(EP.LivePreflightError):
                EP.run_matrix(
                    self._live_tasks(), ["Q1", "R1"], 1,
                    budget_tokens=None, executor="live",
                    out=str(Path(td) / "r.jsonl"),
                    one_fn=lambda spec: None, log=lambda m: None,
                    preflight_probes=self._probes())

    def test_pilot_preflight_live_missing_wall_tool_named(self):
        tasks = self._live_tasks()
        for t in tasks:
            t.pop("budget_wall_s")
            t.pop("budget_tool_calls")
        with tempfile.TemporaryDirectory() as td:
            pf = EP.pilot_preflight(
                tasks, ["Q1", "S1"], 1, budget_tokens=None,
                executor="live", out=str(Path(td) / "r.jsonl"),
                repo_root=Path(td), probe=False)
        self.assertFalse(pf["ok"])
        self.assertTrue(any("wall_s" in e and "tool_calls" in e
                            for e in pf["errors"]), pf["errors"])

    def test_gate_live_spec_arm_mismatch_refused(self):
        from agent_stack.flow.eval_paper_preflight import _gate_live_spec
        task = self._live_tasks(1)[0]
        pf = EP.live_preflight([task], arm="Q1", executor="live",
                               probes=self._probes())
        self.assertTrue(pf["ok"], pf["problems"])
        spec = {"task": task, "arm": "S1", "preflight": pf,
                "budget_wall_s": None, "budget_tool_calls": None}
        with self.assertRaises(EP.LivePreflightError):
            _gate_live_spec(spec, task, budget_tokens=None, arm="S1")

    def test_single_fake_row_keeps_task_budget_caps(self):
        """spec budget_wall_s=None 不得吞掉 task 自带帽（S1 旧 bug）。"""
        task = {"id": "s1t", "goal": "写报告",
                "hidden_acceptance": "test -s report.md",
                "setup_files": {}, "budget_tokens": 300000,
                "budget_wall_s": 1800, "budget_tool_calls": 200,
                "acceptance": {"verify_commands": ["test -s report.md"]}}
        row = EP.run_one({"task": task, "arm": "S1", "k": 1,
                          "budget_tokens": 300000,
                          "budget_wall_s": None,
                          "budget_tool_calls": None,
                          "executor": "fake",
                          "repo_root": str(ROOT)})
        self.assertEqual(row["budget"]["wall_s"], 1800.0)
        self.assertEqual(row["budget"]["tool_calls"], 200)
        self.assertEqual(row["budget_tokens"], 300000)
        self.assertTrue(row["fake"])
        self.assertFalse(row["capability_claim"])


if __name__ == "__main__":
    unittest.main()
