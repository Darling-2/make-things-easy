from __future__ import annotations

import ast
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from agent_stack.flow import intake

spec = importlib.util.spec_from_file_location("bridge", ROOT / "scripts" / "agent-bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class AcceptanceTests(unittest.TestCase):
    def test_answer_is_never_delivery_or_verified(self):
        self.assertEqual(bridge.reply_status(0), "answered")
        self.assertEqual(bridge.reply_status(0, True), "answered")
        self.assertEqual(bridge.reply_status(2), "failed(rc=2)")

    def test_both_message_paths_have_no_verification_or_delivery_counter(self):
        tree = ast.parse((ROOT / "scripts" / "agent-bridge.py").read_text())
        for fn in tree.body:
            if isinstance(fn, ast.FunctionDef) and fn.name in ("_pass", "_pass_topics"):
                names = [n.func.id if isinstance(n.func, ast.Name) else n.func.attr
                         for n in ast.walk(fn) if isinstance(n, ast.Call)
                         and isinstance(n.func, (ast.Name, ast.Attribute))]
                self.assertNotIn("bump_and_maybe_review", names)
                self.assertNotIn("_run_verifies", names)
                self.assertIn("_submit_work", names)

    def test_submission_is_idempotent_and_unverified(self):
        result = SimpleNamespace(ok=True, topic=SimpleNamespace(name="new-topic"))
        with patch.object(bridge.SHUTDOWN, "requested", return_value=False), \
             patch.object(intake, "submit", return_value=result) as submit:
            first = bridge._submit_work("worker", "human", "目标", ["echo should-not-run"])
            second = bridge._submit_work("worker", "human", "目标", ["echo should-not-run"])
        self.assertEqual(first, second)
        self.assertEqual(first[0], 0)
        self.assertIn("尚未执行、验收或交付", first[1])
        self.assertEqual(submit.call_args_list[0].kwargs["name"], submit.call_args_list[1].kwargs["name"])
        self.assertEqual(submit.call_args.kwargs["origin"], "autonomous")


if __name__ == "__main__":
    unittest.main(verbosity=2)
