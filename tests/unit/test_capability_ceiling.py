#!/usr/bin/env python3
"""能力上限线：计量缝/接地信号/经济学闸门/校准闭环/equal-budget 基准。

负向测试为主：未知用量不免费、自报信号压不过接地证据、超预算
censored 按失败计、fake 不支撑能力主张、shape 真落盘。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))


def _py_cmd(code: str) -> str:
    """当前平台 shell 都能执行的 `python -c <code>`（Windows cmd 不认单引号）。"""
    if os.name == "nt":
        return subprocess.list2cmdline([sys.executable, "-c", code])
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


class MeterTests(unittest.TestCase):
    def test_meter_unknown_is_not_free(self):
        from agent_stack.gateways.model.attempts import Meter
        m = Meter()
        m.record(100, 50)
        m.record(None, None)
        snap = m.snapshot()
        self.assertEqual(snap["tokens_in"], 100)
        self.assertEqual(snap["unknown_usage_calls"], 1)
        self.assertEqual(snap["model_calls"], 2)

    def test_spec_shape_signals_estimates_roundtrip(self):
        from agent_stack.contracts.unit_spec import normalize_spec, WORK_SHAPES
        from agent_stack.flow.quad_delegation import WORK_SHAPES as FLOW_SHAPES
        self.assertEqual(set(WORK_SHAPES), set(FLOW_SHAPES))
        spec = normalize_spec({
            "kind": "build", "shape": "fanout",
            "signals": {"coupling": 1.7, "bogus": 0.5},
            "estimates": {"tokens": 50000, "calls": -3}})
        self.assertEqual(spec["shape"], "fanout")
        self.assertEqual(spec["signals"], {"coupling": 1.0})
        self.assertEqual(spec["estimates"]["tokens"], 50000)
        self.assertEqual(normalize_spec({"shape": "nope"})["shape"], "")


class DelegationEconomicsTests(unittest.TestCase):
    def test_blend_grounded_dominates_self_report(self):
        from agent_stack.flow.quad_delegation import blend_signals
        blended = blend_signals({"coupling": 0.0}, {"coupling": 1.0})
        self.assertGreaterEqual(blended["coupling"], 0.7)

    def test_allocate_shares_total_and_estimates(self):
        from agent_stack.flow.quad_delegation import allocate_budget_shares
        rows = allocate_budget_shares([
            {"name": "a", "estimates": {"tokens": 30000}},
            {"name": "b", "estimates": {"tokens": 10000}},
            {"name": "c", "budget_share": 0.2}])
        total = sum(r["budget_share"] for r in rows)
        self.assertLessEqual(total, 0.851)
        self.assertGreater(rows[0]["budget_share"], rows[1]["budget_share"])
        self.assertEqual(rows[2]["budget_share"], 0.2)

    def test_structural_shape(self):
        from agent_stack.flow.quad_delegation import structural_shape
        self.assertEqual(structural_shape([{"name": "a"}]), "solo")
        self.assertEqual(structural_shape(
            [{"name": "a"}, {"name": "b"}]), "fanout")
        self.assertEqual(structural_shape(
            [{"name": "a"}, {"name": "b", "depends_on": ["a"]}]), "pipeline")

    def test_parse_delegation_enforces_max_children(self):
        from agent_stack.flow.quad_delegation import parse_delegation_request
        child = {"name": "c{i}", "goal": "做一件具体的事{i}",
                 "kind": "build", "deliverable": "out{i}.txt",
                 "acceptance": "文件存在且内容正确{i}",
                 "interface": "输入无，输出 out{i}.txt",
                 "independence": "写集互不重叠，可独立推进{i}"}
        children = [dict(child, name=f"c{i}", goal=f"做第{i}件具体的事",
                         deliverable=f"out{i}.txt",
                         acceptance=f"文件{i}存在且内容正确",
                         interface=f"输出 out{i}.txt",
                         independence=f"写集{i}互不重叠可独立")
                    for i in range(5)]
        request = {"reason": "可并行", "parent_retains": "整合",
                   "signals": {"independent_slices": 0.9, "coupling": 0.1,
                               "shared_state": 0.1, "interface_clarity": 0.9,
                               "context_load": 0.8, "uncertainty": 0.2,
                               "verifiability": 0.9},
                   "children": children}
        text = "DELEGATION_JSON: " + json.dumps(request, ensure_ascii=False)
        parsed, problems = parse_delegation_request(text)
        # fanout 上限 6 时 5 个合法；若形状更严必须给出明确问题，
        # 不允许静默放行超上限。
        if parsed is not None:
            self.assertLessEqual(
                len(children), parsed["decision"]["max_children"] or 99)
        else:
            self.assertTrue(problems)


class GroundedSignalsTests(unittest.TestCase):
    def test_coupling_across_child_boundary(self):
        from agent_stack.flow.planner_evidence import grounded_signals
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "a.py").write_text("import b\n", encoding="utf-8")
            (ws / "b.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "c.py").write_text("import b\n", encoding="utf-8")
            signals = grounded_signals(ws, [
                {"name": "one", "write_set": ["a.py"],
                 "deliverable": "a.py", "acceptance": "test 通过",
                 "interface": "a 接口"},
                {"name": "two", "write_set": ["c.py"],
                 "deliverable": "c.py", "acceptance": "test 通过",
                 "interface": "c 接口"}])
            # a->b、c->b 两条边都跨子 Unit 边界（b 无人拥有）
            self.assertEqual(signals["coupling"], 1.0)
            self.assertEqual(signals["interface_clarity"], 1.0)

    def test_empty_workspace_low_coupling_and_evidence_text_json(self):
        from agent_stack.flow.planner_evidence import (
            evidence_pack, evidence_text, grounded_signals)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            signals = grounded_signals(ws, [{"name": "a"}, {"name": "b"}])
            self.assertLess(signals["coupling"], 0.3)
            for i in range(300):
                (ws / f"mod{i:03d}.py").write_text("x=1\n", encoding="utf-8")
            text = evidence_text(evidence_pack(ws, [], []), limit=2000)
            payload = text.split("【规划证据包】", 1)[1]
            json.loads(payload)  # 永不硬截断 JSON

    def test_disjoint_contracts_ground_low_coupling_without_import_graph(self):
        from agent_stack.flow.planner_evidence import grounded_signals
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "existing.md").write_text("baseline\n", encoding="utf-8")
            signals = grounded_signals(ws, [
                {"name": "one", "write_set": ["one.py"],
                 "deliverable": "one.py", "acceptance": "one 测试通过",
                 "interface": "输入规范，输出 one.py"},
                {"name": "two", "write_set": ["two.py"],
                 "deliverable": "two.py", "acceptance": "two 测试通过",
                 "interface": "输入规范，输出 two.py"},
            ])
            self.assertEqual(signals["coupling"], 0.15)
            self.assertEqual(signals["shared_state"], 0.15)
            self.assertEqual(
                signals["_evidence"]["coupling_basis"],
                "no-import-edges+complete-disjoint-write-sets")


class CalibrationTests(unittest.TestCase):
    def test_verdict_vocabulary_and_cost_guard(self):
        from agent_stack.flow import calibration as CAL
        rows = ([{"shape": "solo", "verdict": "accept",
                  "tokens_in": 1000, "tokens_out": 0}] * 20
                + [{"shape": "fanout", "verdict": "revise",
                    "tokens_in": 9000, "tokens_out": 0}] * 20)
        with tempfile.TemporaryDirectory() as td:
            result = CAL.tune(rows, path=Path(td) / "cal.json", min_n=20)
        # rework_rate 用 checker 词表 revise 必须被识别（此前恒 0）
        self.assertIn("返工率", result["reason"])


class BenchTests(unittest.TestCase):
    def manifest(self):
        return {"budget": {"tokens": 1000, "wall_s": 30, "tool_calls": 10},
                "tasks": [{"id": "t1", "family": "parallel_breadth",
                           "prompt": "create out.txt",
                           "hidden_acceptance": _py_cmd(
                               "import pathlib,sys; sys.exit(0 if "
                               "pathlib.Path('out.txt').read_text()=='done' else 1)"),
                           "setup_files": {"../escape.txt": "x"}}]}

    def test_manifest_rejects_escape_and_bool_budget(self):
        from agent_stack.flow import quad_bench as bench
        self.assertTrue(any("逃逸" in p for p in
                            bench.validate_manifest(self.manifest())))
        bad = self.manifest()
        bad["tasks"][0]["setup_files"] = {}
        bad["budget"]["tokens"] = True
        self.assertTrue(bench.validate_manifest(bad))

    def test_command_run_over_budget_censored_failed(self):
        from agent_stack.flow import quad_bench as bench
        manifest = self.manifest()
        manifest["tasks"][0]["setup_files"] = {}
        rows = bench.command_run(
            manifest, ["single_lead"],
            _py_cmd("import json,pathlib; "
                    "pathlib.Path('out.txt').write_text('done'); "
                    "pathlib.Path('bench_usage.json').write_text("
                    "json.dumps({'tokens': 99999, 'model': 'm1'}))"))
        self.assertFalse(rows[0]["passed"])
        self.assertTrue(rows[0]["censored"])
        self.assertIn("budget_exceeded", rows[0]["failure_reason"])

    def test_paired_summary_claim_gate(self):
        from agent_stack.flow import quad_bench as bench
        manifest = {"budget": {"tokens": 1000, "wall_s": 30,
                               "tool_calls": 10},
                    "tasks": [{"id": f"t{i}", "family": "parallel_breadth",
                               "prompt": "x", "hidden_acceptance": "y"}
                              for i in range(3)]}
        rows = bench.fake_run(manifest, ["single_lead", "quad_adaptive"])
        summary = bench.paired_summary(rows)
        self.assertFalse(summary["_claim"]["capability_claim"])
        self.assertIn("paired_diff_ci95", summary["quad_adaptive"])
        self.assertIn("parallel_breadth", summary["_families"])


class EvalPaperArmTests(unittest.TestCase):
    def test_s1_fake_arm_and_passed_primary_metric(self):
        import eval_paper as EP
        task = {"id": "smoke", "goal": "写 report.md",
                "acceptance": {"verify_commands": [
                    "python3 -c \"import pathlib; "
                    "assert pathlib.Path('report.md').exists()\""]},
                "hidden_acceptance":
                "python3 -c \"import pathlib,sys; "
                "sys.exit(0 if '交付' in pathlib.Path('report.md')"
                ".read_text() else 1)\"",
                "artifacts": [{"path": "report.md",
                               "content": "# 交付\n"}]}
        row = EP.run_one({"task": task, "arm": "S1", "k": 1,
                          "executor": "fake", "budget_tokens": 100000})
        self.assertEqual(row["arm"], "S1")
        self.assertTrue(row["passed"], row)
        self.assertFalse(row["capability_claim"])
        rows = [row, {**row, "arm": "Q1", "passed": False, "score": 0.0}]
        report = EP.build_report(rows, "S1", 1)
        self.assertEqual(report["primary_metric"], "passed")
        diffs = EP._paired_task_diffs(rows, "passed", "S1")
        self.assertEqual(diffs["Q1"], [-1.0])


if __name__ == "__main__":
    unittest.main()
