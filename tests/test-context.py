from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from agent_stack.core import capabilities as CAP
from agent_stack.gateways import model

spec = importlib.util.spec_from_file_location("bridge", ROOT / "scripts" / "agent-bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class ContextTests(unittest.TestCase):
    def test_task_roles_keep_full_capabilities(self):
        for role in ("executor", "explorer", "scribe", "assembler"):
            tools = CAP.role_toolsets(role).split(",")
            for name in ("terminal", "file", "skills"):
                self.assertIn(name, tools)

    def test_information_messages_have_no_execution_channel(self):
        with patch.object(bridge.SHUTDOWN, "requested", return_value=False), \
             patch.object(bridge, "_status_summary", return_value={"available": True}), \
             patch.object(model, "complete", return_value="收到") as complete, \
             patch.object(bridge.subprocess, "Popen", side_effect=AssertionError("不能起会话")) as process:
            code, answer = bridge.run_agent("worker", "请修改任意文件", lite=False)
        self.assertEqual((code, answer), (0, "收到"))
        complete.assert_called_once()
        process.assert_not_called()
        self.assertEqual(complete.call_args.kwargs["kind"], "chat")

    def test_short_message_classification_does_not_authorize_work(self):
        self.assertTrue(bridge.is_trivial("收到"))
        self.assertFalse(bridge.is_trivial("查一下 Groq 免费额度还剩多少"))
        self.assertFalse(bridge.is_trivial("好" * 80))


if __name__ == "__main__":
    unittest.main(verbosity=2)
