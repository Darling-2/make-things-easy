#!/usr/bin/env python3
"""equal-budget 任务集扩容：20 题十 family、难度分层帽、初始全失败。"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import eval_paper as EP  # noqa: E402
from agent_stack.flow import quad_bench as QB  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "validate_pilot_tasks", ROOT / "scripts" / "validate-pilot-tasks.py")
VPT = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(VPT)


def _load(rel):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


class TasksetTests(unittest.TestCase):
    def setUp(self):
        self.doc = _load("eval/equal-budget-pilot.json")
        self.bench = _load("eval/quad-bench-pilot.json")
        self.tasks = self.doc["tasks"]

    def test_twenty_tasks_ten_families(self):
        self.assertEqual(len(self.tasks), 20)
        fams = Counter(t["family"] for t in self.tasks)
        self.assertEqual(set(fams), set(VPT.FAMILIES))
        self.assertTrue(all(n == 2 for n in fams.values()), fams)
        self.assertEqual(len({t["id"] for t in self.tasks}), 20)

    def test_difficulty_tiers_and_budgets(self):
        diffs = Counter(t["difficulty"] for t in self.tasks)
        self.assertEqual(diffs, {"easy": 6, "medium": 9, "hard": 5})
        for t in self.tasks:
            self.assertEqual(t["budget_tokens"],
                             VPT.DIFFICULTY_BUDGETS[t["difficulty"]], t["id"])
            self.assertGreaterEqual(t["estimated_steps"], 1)
        self.assertEqual(sum(t["budget_tokens"] for t in self.tasks), 6_400_000)
        # 两处口径单一事实：eval_paper / quad_bench / validator 一致
        self.assertEqual(EP.DIFFICULTY_BUDGETS, VPT.DIFFICULTY_BUDGETS)
        self.assertEqual(QB.DIFFICULTY_BUDGETS, VPT.DIFFICULTY_BUDGETS)
        self.assertEqual(set(QB.FAMILIES), set(VPT.FAMILIES))

    def test_schema_and_sync(self):
        self.assertEqual(VPT.schema_problems(self.tasks, prompt_key="goal"), [])
        self.assertEqual(
            VPT.schema_problems(self.bench["tasks"], prompt_key="prompt"), [])
        self.assertEqual(QB.validate_manifest(self.bench), [])
        bench = {t["id"]: t for t in self.bench["tasks"]}
        for t in self.tasks:
            b = bench[t["id"]]
            self.assertEqual(b["prompt"], t["goal"])
            for key in ("family", "difficulty", "budget_tokens",
                        "hidden_acceptance", "setup_files"):
                self.assertEqual(b[key], t[key], (t["id"], key))

    def test_initial_hidden_acceptance_all_fail(self):
        rows = VPT.initial_failures(self.tasks, timeout=30)
        self.assertEqual(len(rows), 20)
        for r in rows:
            self.assertTrue(r["timed_out"] or r["rc"] != 0,
                            f"{r['id']} 初始隐藏验收已通过（已解题）")

    def test_preflight_rejects_tier_mismatch(self):
        tasks = [dict(t) for t in self.tasks]
        tasks[0]["budget_tokens"] = 12345
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            pf = EP.pilot_preflight(tasks, ["Q1", "S1"], 1,
                                    budget_tokens=300000, executor="fake",
                                    out=str(Path(td) / "r.jsonl"))
        self.assertFalse(pf["ok"])
        self.assertTrue(any("难度" in e for e in pf["errors"]), pf["errors"])
        self.assertEqual(pf["estimate"]["difficulties"],
                         {"easy": 6, "medium": 9, "hard": 5})
        self.assertEqual(pf["estimate"]["cells"], 40)
        self.assertEqual(pf["estimate"]["max_tokens_total"],
                         (6_400_000 - 300_000 + 12345) * 2)

    def test_validate_manifest_rejects_bad_difficulty(self):
        bench = json.loads(json.dumps(self.bench))
        bench["tasks"][0]["difficulty"] = "impossible"
        problems = QB.validate_manifest(bench)
        self.assertTrue(any("difficulty" in p for p in problems), problems)
        bench = json.loads(json.dumps(self.bench))
        bench["tasks"][0]["budget_tokens"] = 1
        problems = QB.validate_manifest(bench)
        self.assertTrue(any("budget_tokens" in p for p in problems), problems)

    def test_fake_run_uses_per_task_cap(self):
        rows = QB.fake_run(self.bench, ["single_lead"])
        self.assertEqual(len(rows), 20)
        by_id = {t["id"]: t for t in self.tasks}
        for r in rows:
            self.assertEqual(r["budget"]["tokens"],
                             by_id[r["task_id"]]["budget_tokens"])
            self.assertEqual(r["difficulty"],
                             by_id[r["task_id"]]["difficulty"])


if __name__ == "__main__":
    unittest.main()
