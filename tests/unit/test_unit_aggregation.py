#!/usr/bin/env python3
"""Real store/git/files/acceptance tests; no model or orchestration doubles.

Run: python tests/unit/test_unit_aggregation.py
Gate records below are fixture setup, not replacements of acceptance.problems.
Only os.replace is fault-injected for the crash/replay tests.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shlex
import sys
import subprocess
import tempfile
import time
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import Workstream  # noqa: E402
from agent_stack.contracts.delivery import DeliveryEnvelope  # noqa: E402
from agent_stack.flow import unit_acceptance as UA  # noqa: E402
from agent_stack.flow import unit_aggregation as IMPORT  # noqa: E402
from agent_stack.flow import workspace as WS  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.ports import exec as EXEC  # noqa: E402
from agent_stack.ports import state as STATE  # noqa: E402
from agent_stack.runtime import sandbox as SANDBOX  # noqa: E402
from agent_stack.core import sandbox_policy as SPOLICY  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


@dataclass
class Context:
    store: TopicStore
    bb: Blackboard
    root: str
    unit: str
    depth: int
    llm: object = None
    clock: object = None


class UnitAggregationTests(unittest.TestCase):
    def setUp(self):
        _enabled, required, _reason = SPOLICY.decision()
        if required and (not SANDBOX.available()
                         or os.environ.get(SANDBOX.SANDBOXED_ENV)):
            self.skipTest("requires an independent OS sandbox")
        self.temp = tempfile.TemporaryDirectory(prefix="unit-aggregation-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        env = {"HOME": str(self.home), "AGENT_STACK_HOME": str(self.home),
               "AGENT_STACK_TOPICS": str(self.home / "topics"),
               "AGENT_STACK_WORKTREES": str(self.home / "worktrees"),
               "AGENT_STACK_ROOT": str(ROOT)}
        self.environment = patch.dict(os.environ, env)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.store = TopicStore(self.home / "topics")
        for name in ("parent", "child"):
            self.store.create(name, "real exported report", tag_for("human"))
            WS.topic_workspace(name).mkdir(parents=True, exist_ok=True)
        self.store.set_phase("parent", "assembling", unit_id="parent-id", children=["child"])
        self.store.set_phase("child", "closed", unit_id="child-id", parent="parent",
                             depth=1, terminal_outcome="succeeded")
        self.store.roster_add("parent", self.roster("child-id", "topic"))
        self.store.roster_add("child", self.roster("leaf-id", "workstream"))
        self.parent = WS.topic_workspace("parent")
        self.child = WS.topic_workspace("child")
        self.content = b"# Genuine child output\nanswer=42\n"
        (self.child / "report.md").write_bytes(self.content)
        self.command = self.python_command(
            "from pathlib import Path; "
            "assert Path('report.md').read_text(encoding='utf-8').splitlines()[1] "
            "== 'answer=42'; print('verified-output')")
        self.store.save_workstreams("child", [Workstream(
            id="leaf", unit_id="leaf-id", topic="child", state="succeeded",
            write_set=["report.md"], verify_commands=[self.command], model="fixture-producer")])
        self.ctx = Context(self.store, Blackboard(self.store.dir("parent")), "parent", "parent", 0)
        self.child_ctx = replace(self.ctx, unit="child", depth=1,
                                 bb=Blackboard(self.store.dir("child")))
        self.plan = {"units": [{"unit_id": "child-id", "unit_kind": "topic", "name": "child",
                               "write_set": ["report.md"], "acceptance": [self.command]}], "edges": []}
        self.save_plan()
        self.write_json(self.store.dir("child") / "unit_plan.json", {"edges": []})
        env = DeliveryEnvelope(
            unit_id="leaf-id", unit_kind="workstream", model="fixture-producer",
            summary="## 结论\nanswer=42\n## 变更\nreport.md\n## 验证\nreal command\n## 限制\nnone",
            files=[{"path": "report.md", "sha256": hashlib.sha256(self.content).hexdigest(),
                    "bytes": len(self.content), "role": "doc"}],
            evidence=[self.run_command(self.command, self.child)], tests=[self.command]).to_dict()
        self.child_ctx.bb.write_delivery(env, self.child)
        for gate in UA.GATES:
            before = UA.snapshot(self.child_ctx)
            self.run_command(self.command, self.child)
            UA.record(self.child_ctx, gate, True, before=before)
        self.assertEqual(UA.problems(self.child_ctx)[1], [])
        WS.ensure_git(self.parent)
        self.before_head = self.git(self.parent, "rev-parse", "HEAD")
        self.child_meta = (self.store.dir("child") / "meta.json").read_bytes()

    @staticmethod
    def roster(uid, kind):
        return {"unit_id": uid, "unit_kind": kind, "required_for_join": True,
                "order_key": uid, "created_seq": 1}

    @staticmethod
    def write_json(path, data):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def save_plan(self):
        self.write_json(self.store.dir("parent") / "unit_plan.json", self.plan)

    def git(self, wd, *args):
        result = EXEC.run(["git", *args], cwd=str(wd))
        self.assertEqual(result.returncode, 0, result.all)
        return result.stdout.strip()

    @staticmethod
    def python_command(code):
        if os.name == "nt":
            return subprocess.list2cmdline([sys.executable, "-c", code])
        return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"

    def run_command(self, command, wd):
        self.assertIsNone(SANDBOX.refuse_reason(command))
        started = time.monotonic()
        enabled, _required, _reason = SPOLICY.decision()
        if enabled:
            argv, _ = SANDBOX.wrap(command, wd)
            result = EXEC.run(argv, cwd=str(wd))
        else:
            result = EXEC.run(command, cwd=str(wd), shell=True)
        duration = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.all)
        return {"cmd": command, "rc": result.returncode, "duration_s": duration,
                "output_sha256": hashlib.sha256((result.stdout + result.stderr).encode()).hexdigest()}

    def journal(self):
        paths = list((self.store.dir("parent") / "aggregation").glob("*/transaction.json"))
        self.assertEqual(len(paths), 1)
        return paths[0], json.loads(paths[0].read_text("utf-8"))

    def rejected(self, note=None):
        results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(results, [])
        self.assertTrue(failures)
        if note:
            self.assertIn(note, str(failures))
        self.assertFalse((self.parent / "report.md").exists())
        self.assertEqual(self.git(self.parent, "rev-parse", "HEAD"), self.before_head)
        self.assertFalse((self.ctx.bb.root / "deliveries" / "child-id.json").exists())
        return failures

    def test_exports_real_manifest_bytes_envelope_and_result(self):
        self.assertEqual(self.git(self.parent, "config", "--get", "core.autocrlf"),
                         "false")
        results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        self.assertEqual((self.parent / "report.md").read_bytes(), self.content)
        self.assertEqual(results[0].state, "succeeded")
        self.assertIn("answer=42", results[0].note)
        self.assertEqual(results[0].files, ["report.md"])
        env = self.ctx.bb.read_delivery("child-id")
        self.assertEqual(env["unit_kind"], "topic")
        self.assertEqual(env["files"][0]["sha256"], hashlib.sha256(self.content).hexdigest())
        self.assertGreater(env["evidence"][0]["duration_s"], 0)
        self.assertEqual(env["evidence"][0]["output_sha256"],
                         hashlib.sha256(b"verified-output").hexdigest())
        enabled, _required, reason = SPOLICY.decision()
        if not enabled:
            self.assertEqual(self.journal()[1]["sandbox"],
                             f"未隔离（{reason}）")
        self.assertNotEqual(self.git(self.parent, "rev-parse", "HEAD"), self.before_head)
        self.assertEqual((self.store.dir("child") / "meta.json").read_bytes(), self.child_meta)
        self.assertEqual(UA.snapshot(self.ctx)["failures"], [])

    def test_reentry_does_not_commit_merge_accept_or_rewrite_envelope(self):
        first, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(failures, [])
        head = self.git(self.parent, "rev-parse", "HEAD")
        path, record = self.journal()
        stamps = (path.stat().st_mtime_ns,
                  (self.ctx.bb.root / "deliveries" / "child-id.json").stat().st_mtime_ns)
        second, failures = IMPORT.import_children(replace(self.ctx, bb=Blackboard(self.store.dir("parent"))),
                                                  copy.deepcopy(self.plan))
        self.assertEqual(failures, [])
        self.assertEqual(first, second)
        self.assertEqual(self.git(self.parent, "rev-parse", "HEAD"), head)
        self.assertEqual(self.journal()[1], record)
        self.assertEqual(stamps, (path.stat().st_mtime_ns,
                                 (self.ctx.bb.root / "deliveries" / "child-id.json").stat().st_mtime_ns))

    def test_missing_file_or_unmanifested_export_is_rejected(self):
        (self.child / "report.md").unlink()
        self.rejected("child_acceptance_failed")

    def test_existing_but_unmanifested_file_is_not_an_export(self):
        (self.child / "child_report.md").write_bytes(self.content)
        self.plan["units"][0]["write_set"] = ["child_report.md"]
        self.save_plan()
        self.rejected("child_export_not_in_verified_manifest")

    def test_old_depth3_nonexistent_report_declarations_are_rejected(self):
        self.plan["units"][0]["write_set"] = ["child_report.md", "grand_report.md"]
        self.save_plan()
        self.rejected("child_export_not_in_verified_manifest")
        self.assertFalse((self.child / "child_report.md").exists())

    def test_closed_succeeded_without_three_gates_is_not_proof(self):
        (self.store.dir("child") / UA.RECORD).unlink()
        self.rejected("child_acceptance_failed")

    def test_gate_with_failure_list_is_rejected_even_if_passed(self):
        path = self.store.dir("child") / UA.RECORD
        records = json.loads(path.read_text("utf-8"))
        records["assembly"]["failures"] = [{"note": "not actually accepted"}]
        self.write_json(path, records)
        self.rejected("child_acceptance_failed")

    def test_unclosed_child_and_missing_real_child_are_explicit_failures(self):
        self.store.set_phase("child", "assembling", terminal_outcome="succeeded")
        self.rejected("child_not_closed_succeeded")
        self.store.set_phase("parent", "assembling", children=[])
        self.rejected("child_topic_missing_or_ambiguous")

    def test_missing_declarations_and_path_escape_are_rejected(self):
        for paths in ([], ["../escape.md"], ["/tmp/escape.md"], ["C:/escape.md"],
                      ["nested\\escape.md"], [".git/config"], ["*.md"]):
            with self.subTest(paths=paths):
                self.plan["units"][0]["write_set"] = paths
                self.save_plan()
                self.rejected()

    def test_symlink_and_hardlink_source_rejected(self):
        report = self.child / "report.md"
        real = self.child / "actual.md"
        report.rename(real)
        report.symlink_to(real)
        self.rejected()
        report.unlink()
        os.link(real, report)
        self.rejected()

    def test_stale_source_sha_rejected(self):
        (self.child / "report.md").write_bytes(b"tampered")
        self.rejected("child_acceptance_failed")

    def test_acceptance_failure_keeps_stage_and_never_merges(self):
        self.plan["units"][0]["acceptance"] = [self.python_command(
            "import sys; print('actual-rejection'); sys.exit(9)")]
        self.save_plan()
        self.rejected("parent_acceptance_failed")
        path, record = self.journal()
        stage = Path(record["stage"])
        self.assertEqual((stage / "report.md").read_bytes(), self.content)
        self.assertEqual(record["evidence"][0]["rc"], 9)
        self.assertGreater(record["evidence"][0]["duration_s"], 0)
        self.assertEqual(record["output"], "actual-rejection")
        self.assertEqual(self.git(stage, "rev-parse", "HEAD"), self.before_head)
        self.rejected("import_interrupted_or_failed")
        self.assertTrue(path.exists())
        self.assertEqual((stage / "report.md").read_bytes(), self.content)

    def test_acceptance_cannot_change_export_or_introduce_extra_file(self):
        self.plan["units"][0]["acceptance"] = [self.python_command(
            "from pathlib import Path; Path('report.md').write_text('tampered')")]
        self.save_plan()
        self.rejected("export_sha_mismatch")

    def test_acceptance_cannot_commit_unrelated_files(self):
        self.plan["units"][0]["acceptance"] = [self.python_command(
            "from pathlib import Path; Path('extra.txt').write_text('stray')")]
        self.save_plan()
        self.rejected("staging_write_set_escape")
        self.assertTrue((Path(self.journal()[1]["stage"]) / "extra.txt").exists())

    def test_dirty_parent_is_not_reset_or_committed(self):
        (self.parent / "user-work.txt").write_text("preserve me", encoding="utf-8")
        self.rejected("parent_workspace_dirty")
        self.assertEqual((self.parent / "user-work.txt").read_text(), "preserve me")

    def test_optional_and_retired_roster_topics_are_not_imported(self):
        topic = self.store.load("parent")
        roster = copy.deepcopy(topic.roster)
        roster[0]["required_for_join"] = False
        self.store.set_phase("parent", "assembling", roster=roster)
        self.assertEqual(IMPORT.import_children(self.ctx, self.plan), ([], []))
        roster[0]["required_for_join"] = True
        self.store.set_phase("parent", "assembling", roster=roster)
        self.store.roster_retire("parent", "child-id")
        self.assertEqual(IMPORT.import_children(self.ctx, self.plan), ([], []))

    def test_crash_after_merge_before_envelope_recovers_without_new_commit(self):
        real_replace = STATE.os.replace
        delivery = self.ctx.bb.root / "deliveries" / "child-id.json"

        def fail_publication(src, dst):
            if Path(dst) == delivery:
                raise OSError("simulated publication crash")
            return real_replace(src, dst)

        with patch.object(STATE.os, "replace", side_effect=fail_publication):
            results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(results, [])
        self.assertTrue(failures)
        self.assertEqual((self.parent / "report.md").read_bytes(), self.content)
        head = self.git(self.parent, "rev-parse", "HEAD")
        evidence = self.journal()[1]["envelope"]["evidence"]
        results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(self.git(self.parent, "rev-parse", "HEAD"), head)
        self.assertEqual(self.ctx.bb.read_delivery("child-id")["evidence"], evidence)

    def test_crash_after_envelope_before_complete_replays_same_envelope(self):
        real_replace = STATE.os.replace

        def fail_complete(src, dst):
            if Path(dst).name == "transaction.json":
                record = json.loads(Path(src).read_text("utf-8"))
                if record.get("phase") == "complete":
                    raise OSError("simulated complete receipt crash")
            return real_replace(src, dst)

        with patch.object(STATE.os, "replace", side_effect=fail_complete):
            results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(results, [])
        self.assertTrue(failures)
        envelope = self.ctx.bb.read_delivery("child-id")
        head = self.git(self.parent, "rev-parse", "HEAD")
        results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(self.ctx.bb.read_delivery("child-id"), envelope)
        self.assertEqual(self.git(self.parent, "rev-parse", "HEAD"), head)

    def test_crash_in_command_receipt_gap_never_runs_command_twice(self):
        self.plan["units"][0]["acceptance"] = [self.python_command(
            "from pathlib import Path; p=Path('calls.txt'); "
            "p.write_text(p.read_text()+'x' if p.exists() else 'x')")]
        self.save_plan()
        real_replace = STATE.os.replace

        def fail_command_receipt(src, dst):
            if Path(dst).name == "transaction.json":
                record = json.loads(Path(src).read_text("utf-8"))
                if record.get("phase") == "accepting" and record.get("evidence"):
                    raise OSError("simulated command receipt crash")
            return real_replace(src, dst)

        with patch.object(STATE.os, "replace", side_effect=fail_command_receipt):
            self.rejected("aggregation_journal_not_durable")
        stage = Path(self.journal()[1]["stage"])
        self.assertEqual((stage / "calls.txt").read_text(), "x")
        self.rejected("import_interrupted_or_failed")
        self.assertEqual((stage / "calls.txt").read_text(), "x")

    def test_replay_never_restores_over_user_modified_export(self):
        results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        (self.parent / "report.md").write_bytes(b"user edit")
        results, failures = IMPORT.import_children(self.ctx, self.plan)
        self.assertEqual(results, [])
        self.assertTrue(failures)
        self.assertEqual((self.parent / "report.md").read_bytes(), b"user edit")

    def test_no_acceptance_declaration_is_not_empty_success(self):
        self.plan["units"][0]["acceptance"] = []
        self.save_plan()
        self.rejected("child_export_acceptance_missing")

    def test_child_runtime_changes_during_acceptance_blocks_merge(self):
        real_replace = STATE.os.replace
        changed = []

        def change_runtime_after_evidence(src, dst):
            result = real_replace(src, dst)
            if Path(dst).name == "transaction.json":
                record = json.loads(Path(dst).read_text("utf-8"))
                if record.get("phase") == "accepting" and record.get("evidence") and not changed:
                    changed.append(True)
                    self.store.set_phase("child", "closed", rev=99)
            return result

        with patch.object(STATE.os, "replace", side_effect=change_runtime_after_evidence):
            self.rejected("child_evidence_or_runtime_changed")
        self.assertTrue(changed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
