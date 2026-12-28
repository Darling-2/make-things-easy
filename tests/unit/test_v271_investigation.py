#!/usr/bin/env python3
"""v6.71: planner investigation loop + scheduling aging."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import planner_investigation as PI  # noqa: E402


class InvestigationTests(unittest.TestCase):
    def test_excerpt_search_and_refusals(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "mod.py").write_text("def alpha():\n    return 1\n")
            (ws / ".env").write_text("SECRET=1")
            out = PI.investigate(ws, [
                {"path": "mod.py"}, {"path": ".env"},
                {"path": "../outside.txt"}, {"search": "alpha"}])
            self.assertIn("def alpha", out)
            self.assertIn("敏感路径", out)
            self.assertIn("逃逸", out)
            self.assertIn("mod.py:1", out)
            self.assertNotIn("SECRET=1", out)

    def test_search_skips_symlinked_files_outside_workspace(self):
        with tempfile.TemporaryDirectory() as outside, \
                tempfile.TemporaryDirectory() as inside:
            external = Path(outside) / "external.txt"
            external.write_text("unique-outside-marker")
            (Path(inside) / "linked.txt").symlink_to(external)

            out = PI.investigate(Path(inside), [
                {"search": "unique-outside-marker"}])

            self.assertNotIn("linked.txt:1:", out)
            self.assertIn("0 hits", out)

    def test_excerpt_reads_only_its_output_limit(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "large.txt").write_text("x" * (PI.MAX_FILE_CHARS + 100))

            with mock.patch.object(
                    Path, "read_text",
                    side_effect=AssertionError("unbounded text read")):
                out = PI.investigate(ws, [{"path": "large.txt"}])

            self.assertIn(
                f"first {PI.MAX_FILE_CHARS} chars; truncated", out)

    def test_requests_bounded(self):
        plan = {"investigate": [{"path": f"f{i}.py"} for i in range(20)]}
        self.assertEqual(len(PI.requests(plan)), PI.MAX_REQUESTS)
        self.assertEqual(PI.requests({"tasks": []}), [])


if __name__ == "__main__":
    unittest.main()
