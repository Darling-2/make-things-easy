#!/usr/bin/env python3
"""四项闭环：探索者模型 analyzer / MCP 工具注入审计 / 校准自动调阈 /
产品面（install opt-in、路径推导、config validate/show）。

全程 fake runner/fetcher/server，临时目录，不上网、不调真模型。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import config_cli  # noqa: E402
from agent_stack.flow import autonomy_roles as AR  # noqa: E402
from agent_stack.flow import calibration as CAL  # noqa: E402
from agent_stack.flow import quad_delegation as QD  # noqa: E402
from agent_stack.gateways.mcp_tools import McpToolSurface  # noqa: E402
from agent_stack.gateways.mcp_tools import tool_prompt_block  # noqa: E402

DOCS = [{"kind": "github", "url": "https://github.com/x/y",
         "title": "x/y", "summary": "orchestration delegation MIT",
         "fetched_at": "2026-12-19 23:00:00"},
        {"kind": "paper", "url": "https://arxiv.org/abs/1",
         "title": "paper", "summary": "multi agent verification",
         "fetched_at": "2026-12-19 23:00:00"}]
TASK = AR.research_tasks({}, cursor=0, limit=1)[0]


class ModelAnalyzerTests(unittest.TestCase):
    def test_model_proposals_source_validated(self):
        def runner(prompt):
            self.assertIn("[1]", prompt)
            self.assertIn(TASK["baseline"][:10], prompt)
            return json.dumps([{
                "problem": "p", "proposal": "借鉴其调度", "reuse_mode": "adapt",
                "diff_vs_self": "对方有 X", "evidence": ["[1] MIT"],
                "source_indexes": [1], "expected_benefit": "b",
                "cost": "small", "risks": ["r"]}])
        analyze = AR.make_model_analyzer(runner=runner)
        out = analyze(TASK, DOCS)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["analyzer"], "model")
        self.assertEqual(out[0]["sources"][0]["url"], DOCS[0]["url"])
        self.assertEqual(analyze.calls, 1)
        self.assertEqual(analyze.fallbacks, 0)

    def test_fabricated_sources_fall_back(self):
        def runner(prompt):
            return json.dumps([{
                "problem": "p", "proposal": "q", "reuse_mode": "adopt",
                "source_indexes": [99], "evidence": ["编造"]}])
        analyze = AR.make_model_analyzer(runner=runner)
        out = analyze(TASK, DOCS)
        self.assertTrue(out)
        self.assertTrue(all(p["analyzer"].startswith(
            "deterministic-fallback") for p in out))
        self.assertEqual(analyze.fallbacks, 1)

    def test_runner_failure_and_bad_json_fall_back(self):
        for runner in (lambda p: (_ for _ in ()).throw(RuntimeError("down")),
                       lambda p: "不是 JSON"):
            analyze = AR.make_model_analyzer(runner=runner)
            out = analyze(TASK, DOCS)
            self.assertTrue(out)
            self.assertIn("deterministic-fallback", out[0]["analyzer"])

    def test_budget_bounded(self):
        seen = {}

        def runner(prompt):
            seen["len"] = len(prompt)
            return "[]"
        analyze = AR.make_model_analyzer(runner=runner, max_docs=1,
                                         max_chars=500)
        self.assertEqual(analyze(TASK, DOCS * 10), [])
        self.assertLessEqual(seen["len"], 500)
        self.assertEqual(analyze.calls, 1)  # 每任务至多一次会话


def _surface(audit_rows):
    servers = {"fs": {"name": "fs", "command": "x", "args": [],
                      "env": {}, "timeout_s": 5}}
    return McpToolSurface(
        servers, audit=audit_rows.append,
        discover=lambda cfg: [{"name": "read", "description": "读文件",
                               "inputSchema": {"type": "object"}}],
        caller=lambda cfg, tool, args: {
            "content": [{"type": "text", "text": f"read:{args.get('path')}"}],
            "isError": False})


class McpSurfaceTests(unittest.TestCase):
    def test_namespaced_discovery_and_prompt(self):
        surface = _surface([])
        tools = surface.tools()
        self.assertEqual([t["name"] for t in tools], ["mcp__fs__read"])
        block = tool_prompt_block(tools, cli_hint=True)
        self.assertIn("mcp__fs__read", block)
        self.assertIn("agent-stack mcp call", block)
        self.assertEqual(tool_prompt_block([]), "")

    def test_call_audited_and_redacted(self):
        rows = []
        surface = _surface(rows)
        surface.tools()
        payload = surface.call("mcp__fs__read",
                               {"path": "/tmp/x", "key": "sk-1234567890ab"},
                               actor="test")
        self.assertTrue(payload["ok"] and payload["audited"])
        self.assertIn("read:/tmp/x", surface.result_text(payload))
        self.assertEqual(len(rows), 1)
        self.assertNotIn("sk-1234567890ab", rows[0]["args"])
        self.assertTrue(rows[0]["ok"])

    def test_unknown_server_fail_closed(self):
        surface = _surface([])
        payload = surface.call("mcp__nope__read", {})
        self.assertFalse(payload["ok"])

    def test_api_agent_tool_table_injection(self):
        from agent_stack.agents.drivers import api_agent as AA
        from agent_stack.agents.drivers.base import RunRequest
        rows = []
        prompts = []

        def fake_post(url, body, headers=None, timeout=0):
            text = "\n".join(m["content"] for m in body["messages"])
            prompts.append(text)
            content = ('{"tool": "mcp__fs__read", "args": {"path": "/tmp/y"}}'
                       if "read:/tmp/y" not in text else "完成")
            return 200, {"choices": [{"message": {"content": content}}]}, ""

        driver = AA.ApiAgent("t", {
            "endpoint": "http://x/v1/chat/completions", "model": "m",
            "tools": "none", "mcp": True,
            "_mcp_surface": _surface(rows)})
        original = AA.post_json
        AA.post_json = fake_post
        try:
            with tempfile.TemporaryDirectory() as tmp:
                result = driver.run(RunRequest(
                    role="executor", prompt="读文件", cwd=Path(tmp)))
        finally:
            AA.post_json = original
        self.assertEqual(result.rc, 0)
        self.assertIn("mcp__fs__read", prompts[0])
        self.assertIn("read:/tmp/y", prompts[1])
        self.assertEqual(len(rows), 1)  # 调用经控制面审计


def _rows(shape, n, ok):
    return [{"shape": shape, "verdict": "pass" if i < ok else "rework",
             "outcome": "completed" if i < ok else "failed"}
            for i in range(n)]


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "calibration.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_sample_gate_no_adjust(self):
        out = CAL.tune(_rows("solo", 5, 5) + _rows("fanout", 5, 0),
                       path=self.path)
        self.assertFalse(out["changed"])
        self.assertIn("样本不足", out["reason"])
        self.assertEqual(out["values"], CAL.DEFAULTS)

    def test_bounded_adjust_and_rollback(self):
        rows = _rows("solo", 20, 18) + _rows("fanout", 20, 8)
        out = CAL.tune(rows, path=self.path)
        self.assertTrue(out["changed"])
        # 拆分更差 → 门槛升，步长封顶
        self.assertAlmostEqual(
            out["values"]["delegation_net_threshold"],
            CAL.DEFAULTS["delegation_net_threshold"] + 0.01)
        self.assertAlmostEqual(out["values"]["fanout_min_slices"], 0.68)
        # 同一账本指纹不重复调
        again = CAL.tune(rows, path=self.path)
        self.assertFalse(again["changed"])
        # 留痕 + 回滚
        state = json.loads(self.path.read_text())
        self.assertTrue(state["history"][-1]["changes"])
        back = CAL.rollback(path=self.path)
        self.assertEqual(back["values"], CAL.DEFAULTS)
        self.assertEqual(CAL.current(self.path), CAL.DEFAULTS)

    def test_never_exceeds_bounds(self):
        for i in range(30):
            rows = _rows("solo", 20, 20) + _rows("tree", 20, 0)
            rows[0]["unit_id"] = i  # 指纹随行变化（shape/outcome 不变则同指纹）
            CAL.tune(rows, path=self.path)
        values = CAL.current(self.path)
        for key, (lo, hi) in CAL.BOUNDS.items():
            self.assertGreaterEqual(values[key], lo)
            self.assertLessEqual(values[key], hi)

    def test_corrupt_state_defaults(self):
        self.path.write_text("{坏", encoding="utf-8")
        self.assertEqual(CAL.current(self.path), CAL.DEFAULTS)

    def test_delegation_consumes_thresholds(self):
        signals = {"independent_slices": 0.7, "coupling": 0.3,
                   "interface_clarity": 0.8, "context_load": 0.3,
                   "uncertainty": 0.3, "latency_pressure": 0.3,
                   "risk": 0.3, "shared_state": 0.2,
                   "budget_pressure": 0.2, "verifiability": 0.8}
        self.assertEqual(QD.assess(signals).shape, "fanout")
        strict = {"delegation_net_threshold": 0.10,
                  "fanout_min_slices": 0.85}
        self.assertNotEqual(
            QD.assess(signals, thresholds=strict).shape, "fanout")


class ProductSurfaceTests(unittest.TestCase):
    def test_install_autonomy_opt_in(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("--with-autonomy", text)
        enable_block = text.split("自治 opt-in")[1]
        self.assertNotIn("bot-desktop", text)
        self.assertIn('sed "s|%h/agent-stack|$STACK|g"', text)
        self.assertIn("WITH_AUTONOMY", enable_block)

    def test_config_validate_show(self):
        self.assertEqual(config_cli.validate(ROOT), [])
        shown = config_cli.show(ROOT)
        self.assertIn("stack_root", shown)
        self.assertIn("validate", shown)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            (cfg / "agents.json").write_text("{坏", encoding="utf-8")
            problems = config_cli.validate(Path(tmp))
            self.assertTrue(any("agents.json" in p for p in problems))
            (cfg / "agents.json").write_text(json.dumps({
                "default": "ghost",
                "drivers": {"cli": {"type": "cli"}},
                "mcp_servers": {"bad": {"enabled": True}}}),
                encoding="utf-8")
            problems = config_cli.validate(Path(tmp))
            self.assertTrue(any("ghost" in p for p in problems))
            self.assertTrue(any("mcp_servers" in p for p in problems))

    def test_paths_derived_not_hardcoded(self):
        for rel in ("scripts/life.py", "scripts/manager.py",
                    "scripts/scheduler.py", "scripts/topic.py",
                    "src/agent_stack/flow/strategy.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn('HOME / "agent-stack"', text, rel)
        from agent_stack import config as CFG
        self.assertTrue((CFG.STACK / "config" / "frozen.json").is_file())


if __name__ == "__main__":
    unittest.main()
