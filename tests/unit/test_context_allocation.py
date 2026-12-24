#!/usr/bin/env python3
"""上下文预算分配：失败/关键路径保底、健康叶子压缩、截断标注。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import context_allocation as CA  # noqa: E402
from agent_stack.flow import context_budget as CB  # noqa: E402


def row(uid, summary="结" * 1000, **kw):
    return {"unit_id": uid, "goal": "目标", "summary": summary, **kw}


class AllocationTests(unittest.TestCase):
    def test_failed_and_critical_get_more_than_leaf(self):
        rows = [row("leaf"), row("bad", phase="FAILED",
                                 failure_reason="verify 失败"),
                row("hub", dependents=3)]
        plan = CA.allocate(rows, 900)
        by = {r["unit_id"]: p for r, p in zip(rows, plan)}
        self.assertGreater(by["bad"]["chars"], by["leaf"]["chars"])
        self.assertGreater(by["hub"]["chars"], by["leaf"]["chars"])
        self.assertEqual(by["bad"]["tier"], "failed")
        self.assertEqual(by["hub"]["tier"], "critical")
        self.assertLessEqual(sum(p["chars"] for p in plan), 900)

    def test_floor_priority_under_scarcity(self):
        rows = [row("leaf"), row("bad", phase="FAILED")]
        plan = CA.allocate(rows, 240)
        self.assertEqual(plan[1]["chars"], 240)
        self.assertEqual(plan[0]["chars"], 0)

    def test_no_invented_signals(self):
        info = CA.row_weight(row("x"))
        self.assertEqual(info["tier"], "leaf")
        self.assertEqual(info["signals"], [])
        self.assertEqual(CA.row_weight(None)["tier"], "leaf")
        self.assertEqual(CA.allocate([None, "bad"], 100)[0]["chars"], 0)
        self.assertEqual(CA.allocate([], 100), [])
        self.assertTrue(all(p["chars"] == 0
                            for p in CA.allocate([row("a")], 0)))

    def test_demand_and_cap_respected(self):
        rows = [row("short", summary="短"), row("long")]
        plan = CA.allocate(rows, 5000, per_row_max=300)
        self.assertEqual(plan[0]["chars"], 1)
        self.assertEqual(plan[1]["chars"], 300)

    def test_evidence_and_share_raise_weight(self):
        plain = CA.row_weight(row("a"))["weight"]
        rich = CA.row_weight(row(
            "b", evidence_coverage=1.0,
            spec={"budget_share": 0.5,
                  "evidence_refs": ["e1", "e2", "e3"]}))["weight"]
        self.assertGreater(rich, plain)

    def test_bounded_results_annotate_truncation(self):
        rows = [row(f"u{i}", phase="FAILED" if i == 0 else "COMPLETED",
                    failure_reason="boom" if i == 0 else "",
                    dependents=3 if i == 1 else 0,
                    artifacts=[{"uri": f"a{i}", "kind": "report"}],
                    deliverable_files=[{"path": "x.py"}])
                for i in range(8)]
        out = CB.bounded_child_results(rows, max_chars=3000,
                                       per_child_max=800)
        total = len(json.dumps(out, ensure_ascii=False, sort_keys=True))
        self.assertLessEqual(total, 3400, total)
        self.assertEqual(out[0]["phase"], "FAILED")
        self.assertEqual(out[0]["failure_reason"], "boom")
        self.assertGreater(len(out[0]["summary"]),
                           len(out[7]["summary"]))
        self.assertIn("s", out[7]["truncated"])


if __name__ == "__main__":
    unittest.main()
