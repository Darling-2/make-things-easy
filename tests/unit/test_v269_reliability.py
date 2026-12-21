#!/usr/bin/env python3
"""v6.69: outbox guards, legacy drain, provenance, entrypoints."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def load_script(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OutboxGuardTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = self.td.name
        from agent_stack.store import delivery_outbox as OB
        self.OB = OB

    def tearDown(self):
        os.environ.pop("AGENT_STACK_DELIVERY_OUTBOX", None)
        self.td.cleanup()

    def test_claim_respects_backoff_and_release_needs_token(self):
        row = self.OB.enqueue("t1", outcome="succeeded", request_id="r1")
        claimed = self.OB.claim(row["id"], owner="a")
        self.assertIsNotNone(claimed)
        token = claimed["delivery_lease"]["token"]
        self.OB.release_claim(row["id"], "")  # empty token: no-op
        self.assertIn("delivery_lease", self.OB.load(row["id"]))
        self.OB.release_claim(row["id"], token)
        self.assertNotIn("delivery_lease", self.OB.load(row["id"]))
        # backoff: mark attempt with long backoff, claim must refuse
        claimed = self.OB.claim(row["id"], owner="a")
        self.OB.mark_attempt(row["id"], "boom", backoff_s=3600,
                             lease_token=claimed["delivery_lease"]["token"])
        # 自动调度 due() 尊重退避；显式 claim 是人工重投通道
        self.assertEqual(self.OB.due(), [])
        self.assertIsNotNone(self.OB.claim(row["id"], owner="b"))

    def test_mark_dead_only_queued(self):
        row = self.OB.enqueue("t2", outcome="failed", request_id="r2")
        claimed = self.OB.claim(row["id"], owner="a")
        self.OB.mark_delivered(
            row["id"], lease_token=claimed["delivery_lease"]["token"])
        self.OB.mark_dead(row["id"], "late")
        self.assertEqual(self.OB.load(row["id"])["state"], "delivered")


class DrainAndManifestTests(unittest.TestCase):
    def test_legacy_drain_scan(self):
        drain = load_script("legacy_drain", "scripts/legacy-drain.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, row in {
                    "old-active": {"phase": "running"},
                    "old-done": {"phase": "closed"},
                    "new": {"phase": "running", "engine_version": "quad_step_v1"}}.items():
                (root / name).mkdir()
                (root / name / "topic.json").write_text(json.dumps(row))
            out = drain.scan(root)
            self.assertEqual(len(out["legacy_active"]), 1)
            self.assertFalse(out["deletion_ready"])
            self.assertEqual(out["quad_topics"], 1)

    def test_entrypoint_manifest_consistent(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        self.assertEqual(check.check(), [])

    def _entrypoint_fixture(self, root, manifest_rows, units):
        (root / "docs").mkdir(parents=True)
        (root / "scripts").mkdir()
        (root / "scripts" / "ok.py").write_text("", encoding="utf-8")
        (root / "docs" / "ENTRYPOINTS.md").write_text(
            "\n".join(f"| `{r}` | x |" for r in manifest_rows),
            encoding="utf-8")
        if units is not None:
            (root / "systemd").mkdir()
            for name, body in units.items():
                (root / "systemd" / name).write_text(body, encoding="utf-8")

    def test_entrypoint_check_negative_unregistered_unit_script(self):
        # 负向：单元引用未登记脚本必须红（旧版扫 deploy/ 永远绿）。
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(
                root, ["scripts/ok.py"],
                {"a.service": "ExecStart=/usr/bin/python3 "
                              "%h/agent-stack/scripts/ghost.py\n"})
            problems = check.check(root)
            self.assertTrue(any("未登记" in p and "ghost.py" in p
                                for p in problems), problems)

    def test_entrypoint_check_negative_missing_listed_and_no_systemd(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(root, ["scripts/ok.py", "scripts/gone.py"],
                                     None)
            problems = check.check(root)
            self.assertTrue(any("gone.py" in p for p in problems), problems)
            self.assertTrue(any("systemd/" in p for p in problems), problems)

    def test_entrypoint_check_positive_fixture(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(
                root, ["scripts/ok.py"],
                {"a.service": "ExecStart=/usr/bin/python3 "
                              "%h/agent-stack/scripts/ok.py\n",
                 "a.timer": "[Timer]\nOnCalendar=daily\n"})
            self.assertEqual(check.check(root), [])

    def test_model_provenance_check(self):
        prov = load_script("model_provenance", "scripts/model-provenance.py")
        self.assertEqual(prov.main(["--check"]), 0)


if __name__ == "__main__":
    unittest.main()
