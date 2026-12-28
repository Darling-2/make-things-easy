#!/usr/bin/env python3
"""v6.68: attempt ladder, capture denylist, bench command adapter."""
from __future__ import annotations

import importlib.util
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def _py_cmd(code: str) -> str:
    """当前平台 shell 都能执行的 `python -c <code>`（Windows cmd 不认单引号）。"""
    if os.name == "nt":
        return subprocess.list2cmdline([sys.executable, "-c", code])
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"

from agent_stack.flow import attempt_strategy as AS  # noqa: E402
from agent_stack.store.transcripts import capture_files  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "quad_bench", ROOT / "src" / "agent_stack" / "flow" / "quad_bench.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


class StrategyTests(unittest.TestCase):
    def test_fingerprint_rewording_stable(self):
        a = AS.fingerprint("api.py: missing field name, fix schema")
        b = AS.fingerprint("fix schema! api.py missing name field")
        self.assertEqual(a, b)

    def test_ladder_levels(self):
        self.assertFalse(AS.ladder(0)["fresh_session"])
        self.assertTrue(AS.ladder(1)["fresh_session"])
        self.assertIn("禁止原样重试", AS.ladder(2)["guidance"])


class CaptureTests(unittest.TestCase):
    def test_sensitive_paths_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".env").write_text("SECRET=1")
            (root / "ok.txt").write_text("hello")
            captured, skipped = capture_files(
                root / "topics", "t", "k",
                [str(root / ".env"), str(root / "ok.txt")], cwd=root)
            self.assertEqual([c["name"] for c in captured], ["ok.txt"])
            self.assertEqual(len(skipped), 1)
            self.assertIn("敏感", skipped[0]["why"])


class BenchTests(unittest.TestCase):
    def test_command_adapter_hidden_acceptance(self):
        manifest = {"budget": {"tokens": 1000, "wall_s": 30, "tool_calls": 10},
                    "tasks": [{"id": "t1", "family": "coupled_negative",
                               "prompt": "create out.txt with done",
                               "hidden_acceptance": _py_cmd(
                                   "import pathlib,sys; sys.exit(0 if "
                                   "pathlib.Path('out.txt').read_text()=='done' else 1)"),
                               "setup_files": {}}]}
        rows = bench.command_run(
            manifest, ["single_lead"],
            _py_cmd("import json,pathlib; "
                    "pathlib.Path('out.txt').write_text('done'); "
                    "pathlib.Path('bench_usage.json').write_text("
                    "json.dumps({'tokens':42}))"))
        self.assertTrue(rows[0]["passed"])
        self.assertEqual(rows[0]["tokens"], 42)
        self.assertEqual(rows[0]["mode"], "command")


if __name__ == "__main__":
    unittest.main()
