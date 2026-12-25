#!/usr/bin/env python3
"""证据账本：C4 拆分引用校验/推断映射/unbacked 标注/评分维度。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import evidence_ledger as EL  # noqa: E402


def _entries():
    return EL.dedupe(
        EL.entries_from_aggregation(
            {"manifest": [{"path": "research/api.md", "bytes": 10,
                           "sha256": "abc"}]},
            "report body")
        + EL.entries_from_grounded(
            {"hubs": [{"path": "src/core.py", "dependents": 5}],
             "import_edges": 9, "total_files": 20})
        + EL.entries_from_investigation(
            [{"path": "src/auth.py", "why": "auth boundary"},
             {"search": "TODO", "why": "debt"}], "findings"))


class EvidenceLedgerTests(unittest.TestCase):
    def test_entries_have_ids_sources_confidence(self):
        entries = _entries()
        sources = {e["source"] for e in entries}
        self.assertIn("explorer_artifact", sources)
        self.assertIn("investigation_excerpt", sources)
        self.assertIn("grounded_hub", sources)
        for e in entries:
            self.assertTrue(e["id"].startswith("ev-"))
            self.assertGreater(e["confidence"], 0)
        # 摘录置信高于搜索命中高于图推断
        by_source = {e["source"]: e["confidence"] for e in entries}
        self.assertGreater(by_source["investigation_excerpt"],
                           by_source["investigation_search"])
        self.assertGreater(by_source["investigation_search"],
                           by_source["grounded_graph"])

    def test_backed_inferred_unbacked(self):
        entries = _entries()
        artifact = next(e for e in entries
                        if e["source"] == "explorer_artifact")
        children = [
            {"name": "api", "goal": "build api",
             "evidence_refs": [artifact["id"]]},
            {"name": "core", "goal": "refactor core",
             "write_set": ["src/core.py"]},
            {"name": "guess", "goal": "pure guess",
             "write_set": ["elsewhere/x.py"]},
        ]
        problems, summary = EL.annotate_children(children, entries)
        self.assertEqual(problems, [])
        self.assertEqual(children[0]["evidence_status"], "backed")
        self.assertEqual(children[1]["evidence_status"], "inferred")
        self.assertEqual(children[2]["evidence_status"], "unbacked")
        self.assertEqual(summary["unbacked_children"], ["guess"])
        self.assertAlmostEqual(summary["coverage"], 0.5)
        self.assertGreater(summary["mean_confidence"], 0)

    def test_unknown_ref_rejected(self):
        children = [{"name": "api", "goal": "build api",
                     "evidence_refs": ["ev-forged000"]}]
        problems, summary = EL.annotate_children(children, _entries())
        self.assertTrue(any("未知证据" in p for p in problems), problems)
        self.assertEqual(children[0]["evidence_status"], "unbacked")
        self.assertEqual(summary["coverage"], 0.0)

    def test_no_entries_all_unbacked_not_crash(self):
        children = [{"name": "a", "goal": "x"}, {"name": "b", "goal": "y"}]
        problems, summary = EL.annotate_children(children, [])
        self.assertEqual(problems, [])
        self.assertEqual(summary["unbacked"], 2)
        self.assertEqual(summary["entry_count"], 0)

    def test_ledger_text_bounded_and_ids_only(self):
        text = EL.ledger_text(_entries())
        self.assertIn("ev-", text)
        self.assertIn("evidence_refs", text)
        self.assertEqual(EL.ledger_text([]), "")

    def test_plan_scoring_evidence_dimension(self):
        from agent_stack.flow import plan_scoring as PS
        base = {
            "schema": "decomposition_v2", "subdivide": True,
            "reason": "split", "signals": {"independent_slices": 0.8},
            "children": [
                {"name": "a", "goal": "build a module", "kind": "build",
                 "deliverable": "a.py", "acceptance": "test a",
                 "interface": "in/out", "independence": "own file",
                 "write_set": ["a.py"]},
                {"name": "b", "goal": "build b module", "kind": "build",
                 "deliverable": "b.py", "acceptance": "test b",
                 "interface": "in/out", "independence": "own file",
                 "write_set": ["b.py"]},
            ],
        }
        unbacked = PS.score_candidate(dict(base), parent_goal="ship")
        backed_decision = dict(base)
        backed_decision["evidence_ledger"] = {
            "children": 2, "coverage": 1.0}
        backed = PS.score_candidate(backed_decision, parent_goal="ship")
        self.assertEqual(
            unbacked["dimensions"]["evidence_coverage"], 0.0)
        self.assertEqual(backed["dimensions"]["evidence_coverage"], 1.0)
        if unbacked["eligible"] and backed["eligible"]:
            self.assertGreater(backed["score"], unbacked["score"])


if __name__ == "__main__":
    unittest.main()
