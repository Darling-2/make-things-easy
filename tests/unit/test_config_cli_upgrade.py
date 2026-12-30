#!/usr/bin/env python3
"""配置解释器 / 场景预设 / 首启入口接线的回归（只读，不碰配置）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import config_cli as CC
from agent_stack.contracts.values import (
    as_float, config_entry, goal_sha256,
    parse_naive_second_datetime, parse_second_timestamp)


class ConfigExplainProfileTests(unittest.TestCase):
    def test_explain_lists_scopes_and_rejects_unknown(self):
        text = CC.explain()
        self.assertIsNotNone(text)
        self.assertIn("生效域", text)
        self.assertIn("models.free_only", text)
        self.assertIn("仅 direct 模式", text)
        self.assertIsNone(CC.explain("no.such.knob"))

    def test_explain_json_contract(self):
        doc = json.loads(CC.explain(as_json=True))
        self.assertEqual(doc["contract"], "config-explain/v1")
        self.assertIn("unit.require_independent_checker", doc["knobs"])
        self.assertEqual(doc["knobs"]["unit.require_independent_checker"]
                         ["scope"], "仅 direct 模式")

    def test_profile_list_and_diff(self):
        self.assertIn("starter", CC.profile())
        self.assertIn("research", CC.profile("research"))
        doc = json.loads(CC.profile("balanced", as_json=True))
        self.assertEqual(doc["contract"], "config-profile/v1")
        self.assertEqual(doc["profile"], "balanced")
        for row in doc["diff"].values():
            self.assertIn("current", row)
            self.assertIn("recommended", row)
        self.assertIsNone(CC.profile("unknown"))

    def test_cli_dispatch(self):
        self.assertEqual(CC.main(["explain", "--json"]), 0)
        self.assertEqual(CC.main(["profile", "research", "--json"]), 0)
        self.assertEqual(CC.main(["explain", "no.such.knob"]), 2)
        self.assertEqual(CC.main(["profile", "unknown"]), 2)

    def test_entrypoint_exposes_setup_and_config_helpers(self):
        body = (ROOT / "bin" / "agent-stack").read_text(encoding="utf-8")
        self.assertIn('setup)    shift; python3 "$STACK/scripts/flow.py" setup "$@"',
                      body)
        self.assertIn('config explain|profile', body)
        self.assertIn('if [ "${2:-}" = "--quick" ]; then', body)
        self.assertIn('bench)', body)
        self.assertIn('scripts/quad-bench.py', body)
        self.assertIn('config explain [旋钮]', CC.show(ROOT))

    def test_doctor_quick_forwards_trailing_args(self):
        body = (ROOT / "bin" / "agent-stack").read_text(encoding="utf-8")
        self.assertIn('shift 2\n      python3 "$STACK/scripts/flow.py" setup "$@"',
                      body)

    def test_validate_strict_prints_each_warning_once(self):
        old = os.environ.get("AGENT_STACK_ROOT")
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            (cfg / "agents.json").write_text(json.dumps({
                "default": "cli", "drivers": {"cli": {"type": "cli"}},
                "bogus_top_key": 1}), encoding="utf-8")
            os.environ["AGENT_STACK_ROOT"] = td
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = CC.main(["validate", "--strict"])
            finally:
                if old is None:
                    os.environ.pop("AGENT_STACK_ROOT", None)
                else:
                    os.environ["AGENT_STACK_ROOT"] = old
        out = buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("未知顶层字段"), 1, out)
        self.assertEqual(out.count("无 schema_version"), 1, out)

    def test_manifest_override_fields_are_not_warned(self):
        # resume/json_output 等是 manifests.py 真读取的 CLI 覆盖字段，
        # 不能误报“未知字段（没人读）”；真正的拼错字段仍要报。
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            (cfg / "agents.json").write_text(json.dumps({
                "schema_version": 1, "default": "codebuddy",
                "drivers": {"codebuddy": {
                    "type": "cli", "family": "codebuddy",
                    "resume": True,
                    "json_output": {"text": "result"}}},
                "typo_field": 1}), encoding="utf-8")
            warns = CC.warnings(Path(td))
        joined = "\n".join(warns)
        self.assertNotIn("resume", joined)
        self.assertNotIn("json_output", joined)
        self.assertIn("typo_field", joined)
        self.assertEqual(len(warns), 1, joined)


class ConfigCoverageTests(unittest.TestCase):
    def test_all_shipped_json_and_examples_validate(self):
        problems = CC.validate(ROOT)
        self.assertEqual(problems, [], "\n".join(problems))
        cfg = ROOT / "config"
        names = {p.name for p in cfg.glob("*.json")}
        for expected in (
                "hermes-profiles.example.json",
                "model-provenance.json",
                "model-rank.json",
                "model-rank-kind.json",
                "god-file-exemptions.json",
                "agents.example.json",
                "life.example.json",
                "triggers.example.json",
                "tool-approval.example.json",
                "a2a-delegates.example.json"):
            self.assertIn(expected, names)
        self.assertGreaterEqual(len(names), 21)

    def test_large_table_summary_error_is_capped(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            (cfg / "model-rank.json").write_text(json.dumps({
                "entries": [{"model": ""} for _ in range(12)]}),
                encoding="utf-8")
            problems = CC.validate(Path(td))
        joined = "\n".join(problems)
        self.assertIn("entries[0]", joined)
        self.assertIn("另有 4 项未展开", joined)

    def test_provenance_drift_and_bad_manifest_fail(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            rank = cfg / "model-rank.json"
            rank.write_text(json.dumps({"entries": []}), encoding="utf-8")
            manifest = cfg / "model-provenance.json"

            manifest.write_text(json.dumps({
                "schema": "model_provenance_v1",
                "files": {
                    "model-rank.json": {
                        "sha256": "0" * 64,
                        "bytes": rank.stat().st_size,
                    }
                }
            }), encoding="utf-8")
            problems = CC.validate(Path(td))
            self.assertTrue(any("哈希漂移" in p for p in problems),
                            problems)

            manifest.write_text("{bad", encoding="utf-8")
            problems = CC.validate(Path(td))
            self.assertTrue(any("model-provenance.json" in p
                                and "不可解析" in p for p in problems),
                            problems)

    def test_env_reference_in_auth_header_is_not_plain_secret(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            (cfg / "agents.json").write_text(json.dumps({
                "default": "api-model",
                "drivers": {
                    "api-model": {
                        "type": "api",
                        "endpoint": "http://127.0.0.1:3001/v1",
                        "model": "m",
                        "api_key_env": "AGENT_API_KEY",
                        "headers": {"Authorization": "Bearer ${AGENT_API_KEY}"},
                    }
                }
            }), encoding="utf-8")
            self.assertEqual(CC.validate(Path(td)), [])

    def test_mixed_literal_and_env_reference_is_still_flagged(self):
        problem = CC._secret_literal_problem(
            "config/agents.json", "authorization",
            "Bearer sk-" + "a" * 16 + " ${AGENT_API_KEY}")
        self.assertIn("明文密钥", problem)
        self.assertEqual("", CC._secret_literal_problem(
            "config/agents.json", "authorization",
            "Bearer ${AGENT_API_KEY}"))

    def test_warnings_cli_dispatches(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = CC.main(["warnings"])
        self.assertEqual(rc, 0)

    def test_example_agent_warnings_cover_shape_not_placeholder_guidance(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            (cfg / "agents.example.json").write_text(json.dumps({
                "schema_version": 1,
                "drivers": {"demo": {"type": "not-a-driver", "model": ""}},
            }), encoding="utf-8")
            warns = CC.warnings(Path(td))
        joined = "\n".join(warns)
        self.assertIn("agents.example.json", joined)
        self.assertIn("未知", joined)
        self.assertNotIn("model 为空", joined)

    def test_generated_table_without_manifest_fails(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            cfg.mkdir()
            (cfg / "model-limits.json").write_text(
                json.dumps({"models": {}}), encoding="utf-8")
            problems = CC.validate(Path(td))
        self.assertTrue(any("model-provenance.json" in p and "缺失" in p
                            for p in problems), problems)

    def test_shared_value_helpers_preserve_legacy_semantics(self):
        self.assertIsNone(as_float(True))
        self.assertEqual(as_float(3), 3.0)
        self.assertEqual(config_entry("cli"), {"type": "cli"})
        self.assertEqual(config_entry({"a": 1}), {"a": 1})
        self.assertEqual(config_entry(None), {})
        self.assertEqual(
            parse_naive_second_datetime("2026-12-30 10:00:00.999").second,
            0)
        self.assertEqual(
            parse_second_timestamp("2026-12-30T10:00:00.999Z"),
            parse_second_timestamp("2026-12-30T10:00:00Z"))
        self.assertEqual(
            goal_sha256("  goal  "), goal_sha256("goal"))


if __name__ == "__main__":
    unittest.main()
