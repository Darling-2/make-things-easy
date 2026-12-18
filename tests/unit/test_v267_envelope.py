#!/usr/bin/env python3
"""v6.67: subtree budget envelope, planner evidence, merge reverify."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import budget_envelope as BE  # noqa: E402
from agent_stack.flow import planner_evidence as PE  # noqa: E402


def unit(uid, parent, share=None, calls=0, tin=0, tout=0):
    spec = {"budget_share": share} if share is not None else {}
    return SimpleNamespace(
        unit_id=uid, parent_id=parent, goal=f"goal {uid}", phase="EXECUTING",
        spec=spec, handoff={}, failure_reason="",
        usage={"calls": calls, "tokens_in": tin, "tokens_out": tout,
               "active_s": 0.0})


class EnvelopeTests(unittest.TestCase):
    def test_share_path_and_subtree_spent(self):
        units = [unit("root", None, calls=999), unit("a", "root", 0.5, calls=10),
                 unit("a1", "a", 0.5, calls=5), unit("b", "root", 0.3, calls=7)]
        env = BE.envelope(units, "a", {"calls": 100, "tokens": 0, "active_s": 0})
        self.assertEqual(env["share"], 0.5)
        self.assertEqual(env["caps"]["calls"], 50)
        self.assertEqual(env["spent"]["calls"], 15)  # a + a1, not root/b
        self.assertEqual(env["soft_exceeded"], [])

    def test_soft_limit_blocks_delegation_signal(self):
        units = [unit("root", None), unit("a", "root", 0.5, calls=43)]
        env = BE.envelope(units, "a", {"calls": 100, "tokens": 0, "active_s": 0})
        self.assertEqual(env["soft_exceeded"], ["calls"])  # 43 >= 0.85*50
        self.assertIn("禁止新动态委派", env["degradation"])

    def test_children_share_problem(self):
        self.assertIn("0.85", BE.children_share_problem(
            [{"budget_share": 0.6}, {"budget_share": 0.4}]))
        self.assertEqual("", BE.children_share_problem(
            [{"budget_share": 0.5}, {"budget_share": 0.3}]))
        self.assertEqual("", BE.children_share_problem([{}, {}]))
        self.assertIn("不是数字", BE.children_share_problem(
            [{"budget_share": "x"}]))


class EvidenceTests(unittest.TestCase):
    def test_pack_index_tests_and_bound(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir(); (root / "tests").mkdir()
            (root / "src" / "api.py").write_text("x=1\n")
            (root / "tests" / "test_api.py").write_text("def test_a(): pass\n")
            (root / ".git").mkdir(); (root / ".git" / "config").write_text("secret")
            pack = PE.evidence_pack(root, [unit("sib", "root", 0.3)], ["boom"])
            paths = [f["path"] for f in pack["workspace"]["files"]]
            self.assertIn("src/api.py", paths)
            self.assertNotIn(".git/config", paths)
            self.assertEqual(pack["workspace"]["tests"], ["tests/test_api.py"])
            self.assertTrue(pack["workspace"]["index_sha256"])
            self.assertEqual(pack["siblings"][0]["spec"]["budget_share"], 0.3)
            self.assertLessEqual(len(PE.evidence_text(pack, limit=800)), 820)


if __name__ == "__main__":
    unittest.main()
