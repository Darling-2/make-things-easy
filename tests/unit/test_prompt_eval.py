"""prompt-eval 装置回归：schema 四副本一致性闸、提示词口径、缺陷可定位性、golden 基线。"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

EVAL_DIR = ROOT / "eval" / "prompt_eval"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"_prompt_eval_{name}", EVAL_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SchemaSyncGateTests(unittest.TestCase):
    def test_four_schema_copies_are_consistent(self):
        ss = _load("schema_sync")
        problems = ss.check(ss.collect())
        self.assertEqual(problems, [], "四份 checker schema 副本漂移")

    def test_self_test_negative_control_catches_drift(self):
        ss = _load("schema_sync")
        self.assertEqual(ss.self_test(), [])

    def test_thresholds_are_visible_to_judges(self):
        from agent_stack.ops import checker as GATE
        from agent_stack.agents import checker as ACHECK
        from agent_stack.agents.base import AgentTask
        self.assertIn("0.75", GATE.GATE_SYS)
        self.assertIn("0.75", GATE.GATE_SCHEMA)
        self.assertIn("0.75", GATE._GATE_HELP)
        body = ACHECK.Checker().prompt_body(
            AgentTask(goal="判一份产物", feedback="无快照，只读核对"))
        self.assertIn("0.75", body)


class NormalizeAndAnchorTests(unittest.TestCase):
    def test_unresolved_string_is_not_split_into_chars(self):
        from agent_stack.ops import checker as GATE
        out = GATE.normalize({"verdict": "accept",
                              "unresolved": "上游接口未确认"})
        self.assertEqual(out.get("unresolved"), ["上游接口未确认"])
        out2 = GATE.normalize({"verdict": "accept",
                               "uncertainties": "缺真实 verify 输出"})
        self.assertEqual(out2.get("uncertainties"), ["缺真实 verify 输出"])

    def test_to_verdict_merges_unresolved_sources(self):
        from agent_stack.agents.checker import to_verdict
        v = to_verdict({"verdict": "pass", "questions": ["q1"],
                        "unresolved": ["u1"],
                        "uncertainties": ["c1", "q1"]})
        self.assertEqual(list(v.unresolved), ["q1", "u1", "c1"])

    def test_defect_anchors_flags_fabricated_path(self):
        from agent_stack.ops.checker import defect_anchors
        material = "verify 输出：src/app.py:12 通过。结论：交付。"
        verdict = {"defects": [
            {"where": "src/app.py:12", "what": "x"},
            {"where": "src/rate_limit.py:999", "what": "编造"},
            {"where": "段落：结论", "what": "段落锚点"},
        ]}
        bad = defect_anchors(material, verdict)
        self.assertEqual([x["where"] for x in bad], ["src/rate_limit.py:999"])
        self.assertEqual(bad[0]["reason"], "file_not_in_material")


class GoldenBaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scorer = _load("scorer")
        cls.cases = cls.scorer.load_cases(EVAL_DIR / "cases.json")
        cls.rows = [cls.scorer.score_case(c) for c in cls.cases]

    def test_cases_and_metrics_baseline(self):
        summary = self.scorer.aggregate(self.rows)
        self.assertEqual(summary["cases"], 20)
        self.assertEqual(summary["json_valid_rate"], 1.0)
        self.assertEqual(summary["false_positive_rate"], 0.0)

    def test_unresolved_string_case_passes_after_normalize(self):
        row = next(r for r in self.rows
                   if r["id"] == "CHK-neg-unresolved-string")
        self.assertTrue(row.get("unresolved_ok"))
        self.assertEqual(self.scorer.case_flags(row), [])


class MicroPlanFieldSourceTests(unittest.TestCase):
    def test_outreach_prompt_and_hard_gate_share_fields(self):
        from agent_stack.flow import plan_check as PC
        from agent_stack.flow.quad_runner_micro import _MICRO_PLAN_SPEC

        clause = PC.outreach_prompt_clause()
        for key, _kind, label in PC.OUTREACH_REQUIRED_FIELDS:
            self.assertIn(key, clause)
            self.assertIn(label, clause)
            self.assertIn(key, _MICRO_PLAN_SPEC)
        self.assertIn(PC.OUTREACH_EVIDENCE_REL, clause)
        self.assertIn(PC.OUTREACH_EVIDENCE_REL, _MICRO_PLAN_SPEC)

    def test_each_registered_outreach_field_is_really_rejected(self):
        from agent_stack.flow import plan_check as PC

        base_ws = ["outreach/evidence.jsonl"]
        for key, _kind, _label in PC.OUTREACH_REQUIRED_FIELDS:
            task = {
                "id": "t1", "kind": "executor", "goal": "联系外部",
                "deliverable": "证据", "approval": "external_contact",
                "write_set": base_ws,
                "outreach": {
                    "recipients": ["a@example.com"],
                    "channel": "email", "body": "hello", "min_records": 1,
                },
            }
            if key == "min_records":
                task["outreach"][key] = 0
            elif key == "recipients":
                task["outreach"][key] = []
            else:
                task["outreach"][key] = ""
            problems = PC._plan_outreach_problems(task, base_ws)
            self.assertTrue(
                any(f"external_contact 缺 {key}" in p for p in problems),
                f"{key} 未被硬拒：{problems}")

    def test_evidence_path_is_single_source(self):
        from agent_stack.flow import plan_check as PC

        task = {
            "id": "t1", "kind": "executor", "goal": "联系外部",
            "deliverable": "证据", "approval": "external_contact",
            "write_set": [],
            "outreach": {
                "recipients": ["a@example.com"], "channel": "email",
                "body": "hello", "min_records": 1,
            },
        }
        problems = PC._plan_outreach_problems(task, [])
        self.assertTrue(
            any(PC.OUTREACH_EVIDENCE_REL in p for p in problems))


class DiscoveryGateLandingTests(unittest.TestCase):
    def test_discovery_ask_only_uses_schema_consumers(self):
        from agent_stack.ops import checker as CK

        ask = CK._GATE_ASK["discovery"]
        self.assertNotIn("是否有价值", ask)
        self.assertNotIn("是否值得推荐", ask)
        for consumer in ("reasons", "uncertainties", "defects",
                         "suggestions", "route_to"):
            self.assertIn(consumer, ask)
        for field in ("duplicate", "valuable", "recommend"):
            self.assertNotIn(f'"{field}"', CK.GATE_SCHEMA)


class ContractSectionMarkerTests(unittest.TestCase):
    def test_generated_contract_is_marked_independent_of_outer_title(self):
        from agent_stack.ops import checker as CK

        material = (
            "## 调用方随便改的标题\n"
            "### Task Specs\n```json\n{\"id\":\"t1\"}\n```\n"
            "## Report\n" + ("report body " * 500)
        )
        assembled = CK.assemble_material(material, budget=5000)
        self.assertIn(CK.CONTRACT_SECTION_MARKER, assembled)
        self.assertLess(
            assembled.index(CK.CONTRACT_SECTION_MARKER),
            assembled.index("## Report"))

    def test_title_keyword_alone_does_not_rank_contract(self):
        from agent_stack.ops import checker as CK

        self.assertEqual(CK._section_rank("目标与合同", "普通正文"), 1)
        self.assertEqual(
            CK._section_rank("任意标题", "### Task Specs\n{}"), 0)
        self.assertEqual(
            CK._section_rank("任意标题", CK.CONTRACT_SECTION_MARKER), 0)


class ExplicitUnitRegistrationTests(unittest.TestCase):
    def test_prompt_eval_and_pilot_package_are_registered(self):
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "run_local", ROOT / "tests" / "run-local.py")
        run_local = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run_local)
        self.assertEqual(run_local.missing_explicit_unit_tests(), [])
        for rel in run_local.EXPLICIT_UNIT_TEST_FILES:
            self.assertTrue((ROOT / rel).is_file(), rel)


if __name__ == "__main__":
    unittest.main()
