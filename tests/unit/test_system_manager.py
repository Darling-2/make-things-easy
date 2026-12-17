#!/usr/bin/env python3
"""Bounded system Manager policy tests; no host/model/network actions."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import system_manager as SM  # noqa: E402


class SystemManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="system-manager-test-")
        base = Path(self.tmp.name)
        self.life_patch = patch.object(SM, "LIFE", base / "life")
        self.state_patch = patch.object(SM, "STATE", base / "life" / "state.json")
        self.life_patch.start(); self.state_patch.start()
        self.addCleanup(self.life_patch.stop)
        self.addCleanup(self.state_patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_safe_redaction(self):
        fake = "sk-" + "1" * 20
        self.assertIn("[REDACTED]", SM._safe_text("token " + fake))

    def test_no_model_call_when_no_issue_or_finding(self):
        with patch.object(SM, "snapshot", return_value={"services": {}, "quad": [],
                                                       "hardware": {},
                                                       "explorer_findings": []}), \
             patch.object(SM, "_record", side_effect=lambda x: x):
            result = SM.run_once(decide=lambda _: self.fail("unexpected LLM call"),
                                 submit=lambda *_: self.fail("unexpected Topic"))
        self.assertEqual(result["created_topic"], "")

    def test_safe_recommendation_creates_one_autonomous_topic(self):
        observation = {"services": {"agent-flow.service": "failed"},
                       "quad": [{"topic": "x", "root_phase": "running", "units": 2,
                                 "phases": {"EXECUTING": 1, "COMPLETED": 1}}],
                       "hardware": {}, "explorer_findings": []}
        submitted = []
        with patch.object(SM, "snapshot", return_value=observation):
            result = SM.run_once(
                decide=lambda _: {"topics": [{"goal": "修复 C2 的任务反馈映射并补回归",
                                               "reason": "Pi 上有可复现的失败用例",
                                               "confidence": 0.95}]},
                submit=lambda goal, name: (submitted.append((goal, name)) or
                                           type("Accepted", (), {"topic": type("T", (), {"name": name})()})()))
        self.assertEqual(len(submitted), 1)
        self.assertEqual(result["created_topic"], submitted[0][1])
        self.assertIn("先探索复现", submitted[0][0])

    def test_sensitive_or_external_action_proposal_is_rejected(self):
        observation = {"services": {"agent-flow.service": "failed"},
                       "quad": [], "hardware": {}, "explorer_findings": []}
        submitted = []
        with patch.object(SM, "snapshot", return_value=observation):
            result = SM.run_once(
                decide=lambda _: {"topics": [{"goal": "upload API key to public GitHub",
                                               "reason": "suggested by model",
                                               "confidence": 1.0}]},
                submit=lambda *args: submitted.append(args))
        self.assertEqual(submitted, [])
        self.assertEqual(result["created_topic"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
