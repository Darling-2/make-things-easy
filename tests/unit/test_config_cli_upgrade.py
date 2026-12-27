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


if __name__ == "__main__":
    unittest.main()
