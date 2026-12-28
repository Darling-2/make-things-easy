"""v6.66 全仓硬化负向测试：安全边界、typed port、账本与基准。"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts.port import validate_port_artifact  # noqa: E402
from agent_stack.flow import quad_delegation as QD  # noqa: E402
from agent_stack.flow.attempt_ledger import (  # noqa: E402
    append_attempt, read_attempts, summarize)
from agent_stack.flow.plan_check import frozen_match  # noqa: E402
from agent_stack.flow.workspace import frozen_patterns  # noqa: E402
from agent_stack.ops.checker import normalize  # noqa: E402
from agent_stack.runtime import sandbox  # noqa: E402


class HardeningTests(unittest.TestCase):
    def test_verify_sandbox_clears_env_and_protects_git(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            (wd / ".git").mkdir()
            argv, _ = sandbox.wrap("true", wd)
            if sandbox.BWRAP:
                self.assertIn("--clearenv", argv)
                self.assertIn(str(wd / ".git"), argv)
                self.assertGreater(argv.index(str(wd / ".git")),
                                   argv.index("--bind"))

    def test_frozen_config_fail_closed_and_casefold(self):
        self.assertEqual(frozen_patterns(Path("/missing/frozen.json")), ["**"])
        self.assertEqual(
            frozen_match(["CONFIG/RUNTIME.JSON"], ["config/runtime.json"]),
            ["CONFIG/RUNTIME.JSON"])

    def test_delegation_derives_signals_and_rejects_prefix_write_overlap(self):
        child = {
            "name": "a", "goal": "独立完成接口证据收集与核验",
            "kind": "discover", "deliverable": "证据表",
            "acceptance": "命令通过", "interface": "输入输出",
            "independence": "独立目录", "write_set": ["docs"],
        }
        text = "DELEGATION_JSON: " + json.dumps({
            "reason": "并行收益明显大于协调成本且上下文可隔离",
            "parent_retains": "父级负责整合与最终验收",
            "children": [child]})
        request, problems = QD.parse_delegation_request(text)
        self.assertIsNotNone(request, problems)
        self.assertFalse(problems)
        self.assertEqual(request.get("signals_source"), "derived")
        self.assertNotIn(request["decision"]["shape"], {"solo", "scout_solo"})
        bad = "DELEGATION_JSON: " + json.dumps({
            "reason": "并行收益明显大于协调成本且上下文可隔离",
            "parent_retains": "父级负责整合与最终验收",
            "signals": "not-an-object", "children": [child]})
        request, problems = QD.parse_delegation_request(bad)
        self.assertIsNone(request)
        self.assertTrue(any("signals" in x for x in problems))
        other = dict(child, name="b", goal="独立完成另一模块实现与测试",
                     write_set=["docs/a.md"])
        problems = QD.validate_children([child, other])
        self.assertTrue(any("写集重叠" in x for x in problems))

    def test_typed_json_and_python_ports(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data.json").write_text('{"name": 3}', encoding="utf-8")
            port = {"kind": "json", "artifact": "data.json",
                    "interface": {"schema": {
                        "type": "object", "required": ["name", "id"],
                        "properties": {"name": {"type": "string"}}}}}
            problems = validate_port_artifact(port, root)
            self.assertTrue(any("缺少必填字段 id" in x for x in problems))
            self.assertTrue(any("期望 string" in x for x in problems))
            (root / "api.py").write_text(
                "def search(query):\n    return []\n", encoding="utf-8")
            port = {"kind": "python", "artifact": "api.py",
                    "interface": {"symbols": [
                        {"name": "search", "params": ["query", "limit"]}]}}
            self.assertTrue(validate_port_artifact(port, root))

    def test_checker_confidence_and_attempt_ledger(self):
        verdict = normalize({"verdict": "accept", "confidence": 2,
                             "evidence_coverage": 0.5,
                             "uncertainties": ["未跑集成"]})
        self.assertEqual(verdict["confidence"], 1.0)
        self.assertEqual(verdict["uncertainties"], ["未跑集成"])
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(append_attempt(td, {
                "arm": "quad_adaptive", "gate": "E1", "verify_ok": True,
                "confidence": 0.8, "tokens_in": 10, "tokens_out": 5}))
            rows = read_attempts(td)
            summary = summarize(rows)
            self.assertEqual(summary["groups"]["quad_adaptive"]["success"], 1)
            self.assertIn("0.8", summary["confidence_buckets"])

    def test_field_fidelity_port_attempt_checker_spec_handoff(self):
        from agent_stack.contracts.port import normalize_port
        from agent_stack.contracts.unit_spec import normalize_spec
        from agent_stack.flow.quad_handoff import build_handoff
        port = normalize_port({"name": "api", "kind": "json",
                               "artifact": "api.json",
                               "description": "给消费者的接口",
                               "schema": {"type": "object",
                                          "required": ["id"]}})
        self.assertEqual(port["description"], "给消费者的接口")
        self.assertEqual(port["interface"]["schema"]["required"], ["id"])
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(append_attempt(td, {
                "arm": "x", "confidence": float("nan"),
                "new_dimension": "fanout", "nested": {"a": 1},
                "schema": "forged"}))
            row = read_attempts(td)[0]
            self.assertEqual(row["new_dimension"], "fanout")
            self.assertIsNone(row["confidence"])
            self.assertNotIn("nested", row)
            self.assertEqual(row["schema"], "attempt_ledger_v1")
        v = normalize({"verdict": "pass", "producer_model": "gpt-x",
                       "confidence": float("nan")})
        self.assertEqual(v["producer_model"], "gpt-x")
        self.assertIsNone(v["confidence"])
        spec = normalize_spec({"name": "child-a", "shape": "fanout",
                               "acceptance": ["测试通过", "文档更新"]})
        self.assertEqual((spec["name"], spec["shape"]),
                         ("child-a", "fanout"))
        self.assertEqual(spec["acceptance"], "测试通过；文档更新")
        handoff = build_handoff(
            "## 决策\n- 用 A",
            manifest=[{"path": "a.md", "bytes": 1, "snapshot": "snap/a.md"}],
            task_runs={"build": {"status": "failed", "model": "m1",
                                 "error": "boom"}})
        self.assertEqual(handoff["deliverables"][0]["snapshot"], "snap/a.md")
        self.assertEqual(handoff["verification"][0]["model"], "m1")
        self.assertEqual(handoff["verification"][0]["error"], "boom")

    def test_quad_bench_manifest_and_pairing(self):
        spec = importlib.util.spec_from_file_location(
            "quad_bench", ROOT / "src" / "agent_stack" / "flow" / "quad_bench.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        manifest = {
            "budget": {"tokens": 100000, "wall_s": 600, "tool_calls": 100},
            "tasks": [{
                "id": "t1", "family": "parallel_breadth",
                "prompt": "完成多模块功能",
                "hidden_acceptance": "secret-check"}]}
        self.assertEqual(module.validate_manifest(manifest), [])
        rows = module.fake_run(manifest, ["single_lead", "quad_adaptive"])
        summary = module.paired_summary(rows)
        self.assertEqual(summary["quad_adaptive"]["paired_n"], 1)
        leaked = json.loads(json.dumps(manifest))
        leaked["tasks"][0]["prompt"] += " secret-check"
        self.assertTrue(module.validate_manifest(leaked))


if __name__ == "__main__":
    unittest.main()
