#!/usr/bin/env python3
"""Quad 失败升级：审计、幂等、受控重开与负向闸门。"""
from __future__ import annotations

import contextlib
import concurrent.futures
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.contracts.unit import ALLOWED_TRANSITIONS, ControlState, QuadPhase
from agent_stack.flow import quad_escalation as QE
from agent_stack.flow.quad_context import QuadHooks
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicStore, tag_for


class QuadEscalationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="quad-escalation-")
        self.home = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.home / "topics"),
            "AGENT_STACK_LIFE_DIR": str(self.home / "life"),
            "AGENT_STACK_WORKTREES": str(self.home / "worktrees"),
            "AGENT_STACK_TEST": "1",
        })
        self._env.start()
        self.store = TopicStore(root=self.home / "topics")
        self.seq = 0

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def topic(self, name="esc"):
        self.seq += 1
        name = f"{self._testMethodName}-{name}-{self.seq}"
        self.store.create(name, "root", tag_for("human"))
        self.store.set_phase(name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        self.qs = QuadStore(self.store, name)
        self.qs.init_root("root", "root", {"root_goal": "root"})
        self.name = name
        self.node = self.store.dir(name) / "nodes" / "root"
        return name

    def context(self):
        return SimpleNamespace(store=self.qs, topics=self.store, topic=self.name,
                               max_check_rounds=2, hooks=QuadHooks())

    def advance(self, unit_id, phase):
        current = self.qs.load(unit_id)
        queue = [(current.phase, [])]
        seen = {current.phase}
        path = []
        while queue:
            node, steps = queue.pop(0)
            if node == phase:
                path = steps
                break
            for target in sorted(ALLOWED_TRANSITIONS.get(node, set())):
                if target not in seen:
                    seen.add(target)
                    queue.append((target, [*steps, target]))
        if current.phase != phase and not path:
            raise AssertionError(f"no path {current.phase} -> {phase}")
        for target in path:
            fields = {"mode": target} if target in {
                QuadPhase.EXPLORING.value, QuadPhase.EXECUTING.value} else {}
            current = self.qs.transition(unit_id, target, **fields)
        return current

    def exhaust(self, unit_id="root", label="C1", phase=QuadPhase.MICRO_PLANNING.value,
                verdict=None):
        unit = self.advance(unit_id, phase)
        unit = self.qs.update(unit_id, expected_rev=unit.rev, rounds={label: 2})
        checks = self.node / "checks"
        checks.mkdir(parents=True, exist_ok=True)
        (checks / f"{label}.json").write_text(json.dumps({
            "verdict": "reject", "reasons": ["blocked"],
        }), encoding="utf-8")
        verdict = verdict or {"verdict": "reject", "reasons": ["blocked"],
                              "issues": [{"what": "missing proof"}]}
        failed, record = QE.exhausted(self.context(), unit, label=label,
                                      reason=f"{label} exhausted", verdict=verdict)
        if unit_id == "root":
            self.store.set_phase(self.name, "failed", terminal_outcome="failed")
        return failed, record

    def reopen(self, failed, record, *, request_id="resolve-1", reason="retry with proof",
               evidence=None, decision="reopen"):
        return QE.resolve(
            self.store, self.name, failed.unit_id, record["escalation_id"],
            decision=decision, request_id=request_id,
            expected_rev=failed.rev, expected_epoch=failed.epoch,
            reason=reason, evidence=["checks/C1.json"] if evidence is None else evidence,
            who="tester")

    def test_exhaustion_record_is_complete_and_idempotent(self):
        self.topic()
        failed, record = self.exhaust()
        self.assertEqual(failed.phase, QuadPhase.FAILED.value)
        self.assertEqual(record["status"], "open")
        self.assertTrue(record["applied"])
        self.assertEqual(record["failed_from_phase"], QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(record["round"], 2)
        self.assertEqual(record["limit"], 2)
        self.assertEqual(record["evidence"], ["nodes/root/checks/C1.json"])
        again, saved = QE.exhausted(
            self.context(), self.qs.load("root"), label="C1", reason="C1 exhausted",
            verdict={"verdict": "reject", "reasons": ["blocked"],
                     "issues": [{"what": "missing proof"}]})
        self.assertEqual(again.rev, failed.rev)
        self.assertEqual(saved["escalation_id"], record["escalation_id"])
        self.assertEqual(len(self.qs.list_escalations("root")), 1)

    def test_c1_c4_exhaustion_wiring_creates_records(self):
        from agent_stack.flow import quad_runner as QR
        cases = (("C1", QuadPhase.MICRO_PLANNING.value),
                 ("C2", QuadPhase.EXECUTING.value),
                 ("C3", QuadPhase.AGGREGATING.value),
                 ("C4", QuadPhase.EXECUTING.value))
        for label, phase in cases:
            with self.subTest(label=label):
                self.topic()
                unit = self.advance("root", phase)
                unit = self.qs.update("root", expected_rev=unit.rev, rounds={label: 2})
                action, why = QR._reject(
                    self.context(), unit, label, phase,
                    {"verdict": "reject", "reasons": ["blocked"]})
                self.assertEqual(action, "abort")
                records = self.qs.list_escalations("root")
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["gate"], label)
                self.assertEqual(records[0]["failed_from_phase"], phase)
                self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_conflicting_escalation_fingerprint_is_rejected(self):
        self.topic()
        self.exhaust()
        with self.assertRaisesRegex(QE.QuadEscalationConflict, "记录不匹配"):
            QE.fail(self.context(), self.qs.load("root"), cause="different",
                    label="C1", reason="different")

    def test_infra_error_cannot_create_product_escalation(self):
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        with self.assertRaisesRegex(QE.QuadEscalationError, "基础设施错误"):
            QE.fail(self.context(), unit, cause="infra", label="C1", reason="bad",
                    verdict={"verdict": "error", "infra": True})
        self.assertEqual(self.qs.load("root").phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(self.qs.list_escalations("root"), [])

    def test_failed_transition_remains_closed_without_resolution(self):
        self.topic()
        self.exhaust()
        with self.assertRaisesRegex(ValueError, "非法 Unit 转移"):
            self.qs.transition("root", QuadPhase.EXECUTING.value)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_reopen_archives_resets_and_is_idempotent(self):
        self.topic()
        (self.node / "phase1_plan.json").write_text('{"tasks": []}', encoding="utf-8")
        (self.node / "task_runs.json").write_text('{"tasks": {}}', encoding="utf-8")
        failed, record = self.exhaust()
        out = self.reopen(failed, record)
        self.assertEqual(out["status"], "applied")
        unit = self.qs.load("root")
        self.assertEqual(unit.phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(unit.epoch, 1)
        self.assertEqual(unit.rounds, {})
        self.assertEqual(unit.checks, {})
        self.assertEqual(self.store.load(self.name).phase, "running")
        self.assertFalse((self.node / "phase1_plan.json").exists())
        archive = self.node / "interventions" / "resolve-1" / "archive" / "root"
        self.assertTrue((archive / "phase1_plan.json").is_file())
        self.assertTrue((archive / "task_runs.json").is_file())
        self.assertEqual(self.qs.load_escalation("root", record["escalation_id"])["status"],
                         "reopened")
        again = self.reopen(failed, record)
        self.assertEqual(again["status"], "applied")
        self.assertEqual(self.qs.load("root").rev, unit.rev)
        self.assertEqual(self.qs.load("root").epoch, 1)

    def test_downstream_reopen_preserves_plan_and_task_state(self):
        from agent_stack.flow import quad_runner as QR
        for label, phase in (("C2", QuadPhase.EXECUTING.value),
                             ("C3", QuadPhase.AGGREGATING.value),
                             ("C4", QuadPhase.EXECUTING.value)):
            with self.subTest(label=label):
                self.topic()
                plan = self.node / "phase1_plan.json"
                tasks = self.node / "task_runs.json"
                plan.write_text('{"tasks": []}', encoding="utf-8")
                tasks.write_text('{"tasks": {}}', encoding="utf-8")
                unit = self.advance("root", phase)
                unit = self.qs.update("root", expected_rev=unit.rev, rounds={label: 2})
                QR._reject(self.context(), unit, label, phase,
                           {"verdict": "reject", "reasons": ["blocked"]})
                failed = self.qs.load("root")
                record = self.qs.list_escalations("root")[0]
                self.reopen(failed, record)
                self.assertTrue(plan.is_file())
                self.assertTrue(tasks.is_file())
                self.assertEqual(self.qs.load("root").phase, phase)

    def test_downstream_reopen_preserves_completed_worktree_outputs(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        wt = self.home / "existing-wt"
        wt.mkdir()
        (wt / "a.txt").write_text("a", encoding="utf-8")
        (wt / "b.txt").write_text("b", encoding="utf-8")
        (self.node / "phase1_plan.json").write_text(json.dumps({"tasks": [
            {"id": "a", "kind": "executor", "write_set": ["a.txt"]},
            {"id": "b", "kind": "executor", "write_set": ["b.txt"]},
        ]}), encoding="utf-8")
        (self.node / "task_runs.json").write_text(json.dumps({"tasks": {
            "a": {"status": "completed"}, "b": {"status": "needs_rework"},
        }}), encoding="utf-8")
        unit = self.advance("root", QuadPhase.EXECUTING.value)
        unit = self.qs.update("root", expected_rev=unit.rev, rounds={"C2": 2},
                              worktree=str(wt), producer_models=["producer-a"])
        QR._reject(self.context(), unit, "C2", QuadPhase.EXECUTING.value,
                   {"verdict": "reject", "reasons": ["blocked"]})
        failed = self.qs.load("root")
        record = self.qs.list_escalations("root")[0]
        self.reopen(failed, record)
        self.assertEqual(self.qs.load("root").worktree, str(wt))
        self.assertEqual(self.qs.load("root").producer_models, ["producer-a"])
        self.assertEqual((wt / "a.txt").read_text(encoding="utf-8"), "a")
        self.assertEqual((wt / "b.txt").read_text(encoding="utf-8"), "b")
        self.assertEqual(json.loads((self.node / "task_runs.json").read_text())["tasks"]["a"]["status"],
                         "completed")

    def test_tampered_failure_phase_is_rejected_by_record_fingerprint(self):
        self.topic()
        _, record = self.exhaust()
        record["failed_from_phase"] = QuadPhase.MACRO_PLANNING.value
        path = self.node / "escalations" / f"{record['escalation_id']}.json"
        self.qs._atomic(path, record)
        errors = QE.recover_pending(self.store, self.name)
        self.assertTrue(any("指纹不匹配" in x["error"] for x in errors), errors)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_keep_failed_crash_is_recovered_and_blocks_later_reopen(self):
        self.topic()
        failed, record = self.exhaust()
        with patch.object(QuadStore, "save_escalation", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.reopen(failed, record, decision="keep_failed", evidence=[])
        resolution = self.qs.list_resolutions("root", record["escalation_id"])[0]
        self.assertEqual(resolution["status"], "keeping_failed")
        self.assertEqual(QE.recover_pending(self.store, self.name), [])
        self.assertEqual(self.qs.load_escalation("root", record["escalation_id"])["status"],
                         "kept_failed")
        self.assertEqual(self.qs.list_resolutions("root", record["escalation_id"])[0]["status"],
                         "kept_failed")
        with self.assertRaisesRegex(QE.QuadEscalationConflict, "不是 open/applied"):
            self.reopen(failed, record, request_id="later-reopen")

    def test_keep_failed_works_with_connected_failed_units(self):
        self.topic()
        self.qs.create_children("root", [{"unit_id": "c1", "name": "c1", "goal": "c1"}])
        self.advance("root", QuadPhase.WAITING_CHILDREN.value)
        self.advance("c1", QuadPhase.EXECUTING.value)
        c1 = self.qs.load("c1")
        c1 = self.qs.update("c1", expected_rev=c1.rev, rounds={"C2": 2})
        c1, record = QE.exhausted(
            self.context(), c1, label="C2", reason="C2 exhausted",
            verdict={"verdict": "reject", "reasons": ["blocked"]})
        root = self.qs.load("root")
        QE.fail(self.context(), root, cause="child_failed", label="children",
                reason="child failed", source_ids=["c1"])
        self.store.set_phase(self.name, "failed", terminal_outcome="failed")
        out = QE.resolve(self.store, self.name, "c1", record["escalation_id"],
                         decision="keep_failed", request_id="keep-child",
                         expected_rev=c1.rev, expected_epoch=c1.epoch,
                         reason="accept failure", evidence=[], who="tester")
        self.assertEqual(out["status"], "kept_failed")
        self.assertEqual(self.qs.load("c1").phase, QuadPhase.FAILED.value)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_malformed_affected_item_is_reported_without_crashing_recovery(self):
        self.topic()
        failed, record = self.exhaust()
        with patch.object(QE, "_apply_resolution", side_effect=RuntimeError("stop")):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.reopen(failed, record)
        resolution = self.qs.list_resolutions("root", record["escalation_id"])[0]
        resolution["affected"] = [None]
        self.qs._atomic(self.qs._resolution_path("root", record["escalation_id"],
                                                 resolution["request_id"]), resolution)
        errors = QE.recover_pending(self.store, self.name)
        self.assertTrue(errors)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_malformed_sidecar_is_reported_without_halting_recovery(self):
        self.topic()
        _, record = self.exhaust()
        path = self.node / "escalations" / f"{record['escalation_id']}.json"
        path.write_text("{broken", encoding="utf-8")
        errors = QE.recover_pending(self.store, self.name)
        self.assertEqual(len(errors), 1)
        self.assertIn("JSON", errors[0]["error"])
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_tampered_resolution_affected_set_is_rejected(self):
        self.topic()
        failed, record = self.exhaust()
        with patch.object(QE, "_apply_resolution", side_effect=RuntimeError("stop")):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.reopen(failed, record)
        resolution = self.qs.list_resolutions("root", record["escalation_id"])[0]
        resolution["affected"][0]["resume_phase"] = QuadPhase.EXECUTING.value
        self.qs._atomic(self.qs._resolution_path("root", record["escalation_id"],
                                                 resolution["request_id"]), resolution)
        errors = QE.recover_pending(self.store, self.name)
        self.assertTrue(any("受影响集合指纹" in x["error"] for x in errors), errors)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_archive_rejects_symlinked_parent_escape(self):
        self.topic()
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("HOST-SECRET", encoding="utf-8")
        wt = self.home / "wt"
        wt.mkdir()
        (wt / "link").symlink_to(outside, target_is_directory=True)
        plan = self.node / "phase1_plan.json"
        plan.write_text(json.dumps({"tasks": [{
            "id": "t", "kind": "executor", "goal": "root",
            "write_set": ["link/secret.txt"],
        }]}), encoding="utf-8")
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        unit = self.qs.update("root", expected_rev=unit.rev, rounds={"C1": 2},
                              worktree=str(wt))
        failed, record = QE.exhausted(
            self.context(), unit, label="C1", reason="C1 exhausted",
            verdict={"verdict": "reject", "reasons": ["blocked"]})
        self.store.set_phase(self.name, "failed", terminal_outcome="failed")
        self.reopen(failed, record)
        archived = self.node / "interventions" / "resolve-1" / "archive" / "root" / "files"
        self.assertFalse((archived / "link" / "secret.txt").exists())

    def test_archive_rejects_symlinked_checks_directory(self):
        self.topic()
        outside = self.home / "outside-checks"
        outside.mkdir()
        (outside / "secret.txt").write_text("HOST-SECRET", encoding="utf-8")
        (self.node / "checks").symlink_to(outside, target_is_directory=True)
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        unit = self.qs.update("root", expected_rev=unit.rev, rounds={"C1": 2})
        failed, record = QE.exhausted(
            self.context(), unit, label="C1", reason="C1 exhausted",
            verdict={"verdict": "reject", "reasons": ["blocked"]})
        self.store.set_phase(self.name, "failed", terminal_outcome="failed")
        self.reopen(failed, record)
        archive = self.node / "interventions" / "resolve-1" / "archive" / "root"
        self.assertFalse((archive / "checks" / "secret.txt").exists())
        self.assertEqual((outside / "secret.txt").read_text(encoding="utf-8"), "HOST-SECRET")

    def test_concurrent_keep_and_reopen_cannot_contradict(self):
        self.topic()
        failed, record = self.exhaust()

        def keep():
            return self.reopen(failed, record, request_id="keep",
                               decision="keep_failed", evidence=[])

        def reopen():
            return self.reopen(failed, record, request_id="reopen")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(keep), pool.submit(reopen)]
            outcomes = []
            for future in futures:
                try:
                    outcomes.append(("ok", future.result()))
                except QE.QuadEscalationError as exc:
                    outcomes.append(("error", exc))
        self.assertEqual(sum(x[0] == "ok" for x in outcomes), 1, outcomes)
        status = self.qs.load_escalation("root", record["escalation_id"])["status"]
        if status == "kept_failed":
            self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)
        else:
            self.assertEqual(status, "reopened")
            self.assertNotEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_listing_separates_current_and_failure_cas_values(self):
        self.topic()
        failed, record = self.exhaust()
        self.reopen(failed, record)
        row = QE.list_topic(self.store, self.name)["escalations"][0]
        current = self.qs.load("root")
        self.assertEqual(row["unit_rev"], current.rev)
        self.assertEqual(row["epoch"], current.epoch)
        self.assertEqual(row["failed_unit_rev"], record["unit_rev"])
        self.assertEqual(row["failed_epoch"], record["epoch"])

    def test_reopened_unit_reruns_gates_and_can_complete(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        rejecting = {"value": True}

        def llm(prompt, *, kind="", **kwargs):
            if kind == "plan":
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer", "purpose": "discover",
                     "goal": "root-research", "deliverable": "研究结论",
                     "write_set": ["root.research.md"], "verify_commands": []},
                    {"id": "t", "kind": "executor", "purpose": "build",
                     "goal": "root", "deliverable": "root.txt",
                     "write_set": ["root.txt"],
                     "verify_commands": [
                         f'"{sys.executable}" -c "import os; '
                         f"assert os.path.getsize('root.txt') > 0\""]},
                ]}
            return {"subdivide": False, "reason": "leaf", "children": []}

        def session(role, prompt, cwd, **kwargs):
            cwd = Path(cwd)
            if role == "explorer":
                (cwd / "root.research.md").write_text("research\n", encoding="utf-8")
            elif role == "executor":
                (cwd / "root.txt").write_text("root\n", encoding="utf-8")
                (cwd / "progress.jsonl").write_text('{"step": 1}\n', encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        def checker(material, **kwargs):
            if rejecting["value"] and kwargs.get("gate") == "plan":
                return {"verdict": "reject", "reasons": ["blocked"]}
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = QR.QuadContext(self.store, self.name, "root", llm, session, checker,
                             max_check_rounds=2, max_units=10, max_depth=2)
        with patch("agent_stack.runtime.sandbox.require_quad_sandbox"):
            first = QR.run_once(self.name, topics=self.store, ctx=ctx, max_steps=10)
            self.assertEqual(first["outcome"], "FAILED")
            failed = self.qs.load("root")
            record = self.qs.list_escalations("root")[0]
            self.reopen(failed, record)
            rejecting["value"] = False
            second = QR.run_once(self.name, topics=self.store, ctx=ctx, max_steps=40)
        self.assertEqual(second["outcome"], "COMPLETED", second)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.COMPLETED.value)
        self.assertEqual(self.qs.load("root").epoch, 1)
        self.assertTrue(self.qs.load("root").checks)

    def test_keep_failed_preserves_terminal_state(self):
        self.topic()
        failed, record = self.exhaust()
        out = self.reopen(failed, record, decision="keep_failed", evidence=[])
        self.assertEqual(out["status"], "kept_failed")
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)
        self.assertEqual(self.qs.load("root").epoch, 0)
        self.assertEqual(self.qs.load_escalation("root", record["escalation_id"])["status"],
                         "kept_failed")

    def test_request_id_conflict_is_rejected(self):
        self.topic()
        failed, record = self.exhaust()
        self.reopen(failed, record)
        with self.assertRaisesRegex(QE.QuadEscalationConflict, "不同升级决议"):
            self.reopen(failed, record, reason="different reason")

    def test_stale_revision_and_epoch_are_rejected(self):
        for field in ("rev", "epoch"):
            with self.subTest(field=field):
                self.topic()
                failed, record = self.exhaust()
                kwargs = {"expected_rev": failed.rev, "expected_epoch": failed.epoch}
                kwargs["expected_" + field] += 1
                with self.assertRaisesRegex(QE.QuadEscalationConflict, "不匹配"):
                    QE.resolve(self.store, self.name, "root", record["escalation_id"],
                               decision="reopen", request_id="stale", reason="retry",
                               evidence=["proof"], who="tester", **kwargs)
                self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_invalid_decision_and_missing_evidence_are_rejected(self):
        self.topic()
        failed, record = self.exhaust()
        with self.assertRaisesRegex(QE.QuadEscalationError, "决议只能"):
            self.reopen(failed, record, decision="pass")
        with self.assertRaisesRegex(QE.QuadEscalationError, "必须提供可核对证据"):
            self.reopen(failed, record, evidence=[])
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_child_resolve_reopens_failed_ancestors_and_dependents(self):
        self.topic()
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2", "depends_on": ["c1"]},
            {"unit_id": "c3", "name": "c3", "goal": "c3"},
        ])
        self.advance("root", QuadPhase.WAITING_CHILDREN.value)
        self.advance("c1", QuadPhase.EXECUTING.value)
        self.advance("c2", QuadPhase.EXECUTING.value)
        self.advance("c3", QuadPhase.COMPLETED.value)
        c1 = self.qs.load("c1")
        c1 = self.qs.update("c1", expected_rev=c1.rev, rounds={"C2": 2})
        c1, c1_record = QE.exhausted(
            self.context(), c1, label="C2", reason="C2 exhausted",
            verdict={"verdict": "reject", "reasons": ["bad"]})
        root = self.qs.load("root")
        root, _ = QE.fail(self.context(), root, cause="child_failed", label="children",
                          reason="child failed", source_ids=["c1"])
        c2 = self.qs.load("c2")
        QE.fail(self.context(), c2, cause="dependency_failed", label="dependencies",
                reason="dependency failed", source_ids=["c1"])
        self.store.set_phase(self.name, "failed", terminal_outcome="failed")
        out = QE.resolve(self.store, self.name, "c1", c1_record["escalation_id"],
                         decision="reopen", request_id="child-resolve",
                         expected_rev=c1.rev, expected_epoch=c1.epoch,
                         reason="retry child", evidence=["checks/c2.json"], who="tester")
        self.assertEqual(set(out["affected_unit_ids"]), {"c1", "c2", "root"})
        self.assertEqual(self.qs.load("c1").phase, QuadPhase.EXECUTING.value)
        self.assertEqual(self.qs.load("c2").phase, QuadPhase.EXECUTING.value)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(self.qs.load("c3").phase, QuadPhase.COMPLETED.value)
        self.assertTrue(all(self.qs.load(x).epoch == 1 for x in ("c1", "c2", "root")))

    def test_crash_between_escalation_record_and_failure_is_recoverable(self):
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        unit = self.qs.update("root", expected_rev=unit.rev, rounds={"C1": 2})
        with patch.object(QuadStore, "_write", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                QE.exhausted(self.context(), unit, label="C1", reason="C1 exhausted",
                             verdict={"verdict": "reject", "reasons": ["blocked"]})
        record = self.qs.list_escalations("root")[0]
        self.assertFalse(record["applied"])
        self.assertEqual(self.qs.load("root").phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(QE.recover_pending(self.store, self.name), [])
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)
        self.assertTrue(self.qs.load_escalation("root", record["escalation_id"])["applied"])

    def test_crash_after_reopen_cas_is_recoverable(self):
        self.topic()
        failed, record = self.exhaust()
        with patch.object(QuadStore, "save_escalation", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.reopen(failed, record)
        self.assertEqual(self.qs.load("root").epoch, 1)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.MICRO_PLANNING.value)
        errors = QE.recover_pending(self.store, self.name)
        self.assertEqual(errors, [])
        self.assertEqual(self.qs.load_escalation("root", record["escalation_id"])["status"],
                         "reopened")
        resolutions = self.qs.list_resolutions("root", record["escalation_id"])
        self.assertEqual(resolutions[0]["status"], "applied")

    def test_pending_pause_cancel_preserves_escalation_cas(self):
        from agent_stack.flow import quad_intervention as QI
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        unit = self.qs.update("root", expected_rev=unit.rev, rounds={"C1": 2})
        QI.request_pause(self.store, self.name, "root", request_id="pending")
        QR._reject(self.context(), unit, "C1", QuadPhase.MICRO_PLANNING.value,
                   {"verdict": "reject", "reasons": ["blocked"]})
        QI.advance_pending(self.store, self.name)
        failed = self.qs.load("root")
        record = self.qs.list_escalations("root")[0]
        self.assertEqual(record["unit_rev"], failed.rev)
        self.assertEqual(failed.control_state, ControlState.RUNNING.value)
        out = self.reopen(failed, record, request_id="after-cancel")
        self.assertEqual(out["status"], "applied")

    def test_legacy_failure_without_record_cannot_reopen(self):
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        failed = self.qs.transition("root", QuadPhase.FAILED.value,
                                    failure_reason="legacy", expected_rev=unit.rev)
        with self.assertRaises(KeyError):
            self.reopen(failed, {"escalation_id": "esc-missing"})

    def test_generic_retry_and_autonomy_cannot_bypass_resolver(self):
        from agent_stack.flow import autonomy, intake
        self.topic()
        failed, _ = self.exhaust()
        ok, why = intake.retry(self.store, self.name, by="human")
        self.assertFalse(ok)
        self.assertIn("quad-escalation-resolve", why)
        with patch.object(autonomy, "_limits", return_value={
                "auto_retry": True, "auto_retry_max": 3,
                "auto_retry_cooldown_s": 0, "lessons": False}):
            out = autonomy.retrial_tick(self.store)
        self.assertEqual(out["kind"], "auto_retry")
        self.assertIn("skipped", out)
        self.assertEqual(self.qs.load("root").rev, failed.rev)

    def test_retired_failed_descendant_is_excluded_from_reopen_closure(self):
        self.topic()
        self.qs.create_children("root", [{"unit_id": "c1", "name": "c1", "goal": "c1"}])
        self.advance("root", QuadPhase.WAITING_CHILDREN.value)
        child = self.advance("c1", QuadPhase.EXECUTING.value)
        child = self.qs.transition("c1", QuadPhase.FAILED.value,
                                   failure_reason="failed", expected_rev=child.rev)
        child = self.qs.update("c1", expected_rev=child.rev,
                               control_state=ControlState.RETIRED.value)
        root = self.qs.load("root")
        root, record = QE.fail(self.context(), root, cause="child_failed",
                               label="children", reason="child failed", source_ids=["c1"])
        self.store.set_phase(self.name, "failed", terminal_outcome="failed")
        out = self.reopen(root, record)
        self.assertEqual(out["affected_unit_ids"], ["root"])
        self.assertEqual(self.qs.load("c1").control_state, ControlState.RETIRED.value)

    def test_checker_receives_all_producer_family_exclusions(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        seen = {}

        def checker(material, **kwargs):
            seen.update(kwargs)
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = self.context()
        ctx.root_id = "root"
        ctx.checker = checker
        # 本用例专门验证“开启独立检查”时，生产者家族排除仍然完整。
        ctx.require_independent_checker = True
        # 显式声明多家族可用：不依赖本机 config/agents.json（若本机把检查者
        # 配成本机 CLI，_available_model_families 只返回那一个家族，会走
        # 单家族降级 require_independent=False，与本用例要测的口径无关）。
        multi = {"family-a", "family-b", "family-c"}
        with patch("agent_stack.ops.checker.model_family",
                   side_effect=lambda model: {"a": "family-a", "b": "family-b",
                                               "planner": "family-c"}.get(model, "")), \
                patch.object(QR, "_available_model_families", return_value=multi):
            self.assertEqual(QR._producer_families(["a", "b", ""]), "family-a,family-b")
            self.assertEqual(QR._primary_producer(["", "a", "b"]), "a")
            QR._check(ctx, unit, "C4", "macro", "material", "planner",
                      exclude_family_extra="family-a,family-b")
            self.assertEqual(seen["producer_model"], "planner")
            self.assertTrue(seen["require_independent"])
            self.assertEqual(seen["exclude_family_extra"], "family-a,family-b")

            seen.clear()
            QR._check(ctx, unit, "C4", "macro", "material", "")
            self.assertTrue(seen["require_independent"])

    def test_failure_write_shares_resolution_control_lock(self):
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        original = self.qs.escalation_control_locked
        with patch.object(QuadStore, "escalation_control_locked",
                          side_effect=lambda: original()) as locked:
            QE.fail(self.context(), unit, cause="probe", label="C1", reason="probe")
        locked.assert_called_once()
        self.assertEqual(self.qs.load("root").phase, QuadPhase.FAILED.value)

    def test_shared_workspace_commit_failure_is_bounded(self):
        # quad_runner 拆分后：max_depth/预算 helper 在 quad_context，
        # 拆分判定仍在 quad_runner——两份源码合起来钉接线。
        source = "".join(
            (ROOT / "src" / "agent_stack" / "flow" / name).read_text(
                encoding="utf-8")
            for name in ("quad_runner.py", "quad_context.py",
                         "quad_children_flow.py", "quad_aggregation_flow.py",
                         "quad_delegation_flow.py", "quad_step_flow.py"))
        self.assertIn("project_write_lock", source)
        self.assertIn("_run_shared_task", source)
        self.assertIn("base_ref..HEAD", source)
        self.assertIn("unit.task.policy_rejected", source)
        # 并行波的预算硬闸延后到兄弟结果落盘之后再抛（循环内只记账），
        # 否则预算恢复后整波重跑。不能改回循环内直接 raise。
        self.assertIn("except QuadBudgetExceeded as exc:", source)
        self.assertIn("budget_error = budget_error or exc", source)
        self.assertIn("if budget_error is not None:\n            raise budget_error",
                      source)
        self.assertIn("with ctx.store.intervention_control_locked():", source)
        # 旧的分支合并/隔离目录不应再回到 Quad 主路径。
        self.assertNotIn("_merge_task_branch", source)
        self.assertNotIn("_task_worktree", source)

    def test_child_creation_rejects_paused_parent(self):
        self.topic()
        root = self.qs.load("root")
        self.qs.update("root", expected_rev=root.rev,
                       control_state=ControlState.PAUSED.value)
        with self.assertRaisesRegex(RuntimeError, "干预封锁"):
            self.qs.create_children("root", [
                {"unit_id": "c1", "name": "c1", "goal": "c1"},
            ])

    def test_child_wait_transition_is_atomic_and_retryable(self):
        self.topic()
        root = self.advance("root", QuadPhase.MACRO_PLANNING.value)
        made = self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
        ])
        self.assertEqual([x.unit_id for x in made], ["c1"])
        root = self.qs.load("root")
        self.assertFalse(root.macro_subdivision_used)
        self.assertEqual(root.phase, QuadPhase.MACRO_PLANNING.value)
        again = self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
        ])
        self.assertEqual([x.unit_id for x in again], ["c1"])
        root = self.qs.load("root")
        root = self.qs.wait_for_children("root", expected_rev=root.rev)
        self.assertEqual(root.phase, QuadPhase.WAITING_CHILDREN.value)
        self.assertTrue(root.macro_subdivision_used)
        self.assertEqual(root.blocked_by, ["c1"])

    def test_dynamic_budget_and_child_producer_families_are_wired(self):
        # quad_runner 拆分后 max_depth 声明在 quad_context，合读两份。
        source = "".join(
            (ROOT / "src" / "agent_stack" / "flow" / name).read_text(
                encoding="utf-8")
            for name in ("quad_runner.py", "quad_context.py",
                         "quad_children_flow.py", "quad_aggregation_flow.py",
                         "quad_delegation_flow.py", "quad_step_flow.py"))
        # 固定深度退场：默认 0 = 由资源预算和“能否独立交付”动态决定。
        self.assertIn("max_depth: int = 0", source)
        self.assertNotIn("max_depth: int = 2", source)
        self.assertIn("_split_children_problem", source)
        self.assertIn("_remaining_unit_budget", source)
        self.assertIn('cause="subdivision_rejected"', source)
        self.assertIn("max_units=_unit_total_budget(ctx)", source)
        self.assertNotIn('decision = {"subdivide": False, "reason": "达到最大深度，转为叶子执行"}',
                         source)
        self.assertIn('"producer_models": list(child.producer_models or [])', source)
        self.assertIn("models = sorted(set(u.producer_models or []) | {", source)

    def test_parallel_session_usage_updates_do_not_lose_cas(self):
        self.topic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.qs.record_session_usage, "root", "s1",
                                   input_tokens=10, output_tokens=3),
                       pool.submit(self.qs.record_session_usage, "root", "s2",
                                   input_tokens=20, output_tokens=4)]
            for future in futures:
                future.result()
        usage = self.qs.load("root").session_usage
        self.assertEqual(usage["s1"]["input_tokens"], 10)
        self.assertEqual(usage["s2"]["input_tokens"], 20)

    def test_verify_env_and_c3_draft_are_wired(self):
        source = "".join(
            (ROOT / "src" / "agent_stack" / "flow" / name).read_text(
                encoding="utf-8")
            for name in ("quad_runner.py", "quad_aggregation_flow.py",
                         "quad_children_flow.py"))
        self.assertIn('if not ok and "||VERIFY_ENV" in verify:', source)
        self.assertIn('raise QuadInfra(f"{task[\'id\']} 验证环境不可用：{verify}")', source)
        self.assertIn('Assembler 收尾说明（非权威会话回复，不是交付物；', source)
        self.assertIn('_C3_MATERIAL_CONTRACT', source)

    def test_checker_infra_trips_circuit_without_burning_product_round(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.MICRO_PLANNING.value)
        ctx = self.context()
        ctx.root_id = "root"
        ctx.infra_pause_streak = 2
        ctx.checker = lambda *a, **k: {"verdict": "error", "infra": True,
                                       "reasons": ["upstream down"]}
        QR._check(ctx, unit, "C1", "plan", "material", "planner")
        with self.assertRaisesRegex(QR.QuadInfra, "连续基础设施失败"):
            QR._check(ctx, unit, "C1", "plan", "material", "planner")
        root = self.qs.load("root")
        self.assertGreaterEqual(root.infra_streak, 2)
        self.assertNotIn("C1", root.rounds)

    def test_project_workspace_creation_failure_is_bounded_infra(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.EXECUTING.value)
        with patch("agent_stack.flow.workspace.ensure_project_workspace",
                   side_effect=OSError("disk full")):
            with self.assertRaisesRegex(QR.QuadInfra, "项目工作区创建失败"):
                QR._ensure_worktree(self.context(), unit)

    def test_rework_reopens_transitive_task_dependents(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.EXECUTING.value)
        tasks = [
            {"id": "a", "kind": "executor", "write_set": ["a"], "depends_on": []},
            {"id": "b", "kind": "executor", "write_set": ["b"], "depends_on": ["a"]},
            {"id": "c", "kind": "executor", "write_set": ["c"], "depends_on": ["b"]},
        ]
        state = self.node / "task_runs.json"
        state.write_text(json.dumps({"tasks": {
            "a": {"status": "completed"}, "b": {"status": "completed"},
            "c": {"status": "completed"},
        }}), encoding="utf-8")
        targets = QR._schedule_task_rework(
            self.context(), unit, {"target_tasks": ["a"], "reasons": []},
            tasks, kind="executor", label="C2")
        self.assertEqual(targets, ["a", "b", "c"])
        rows = json.loads(state.read_text())["tasks"]
        self.assertTrue(all(row["status"] == "needs_rework" for row in rows.values()))

    def test_task_result_merge_preserves_rework_lineage(self):
        from agent_stack.flow import quad_runner as QR
        prev = {"status": "needs_rework", "base_ref": "B1",
                "original_base_ref": "B0", "attempt_fingerprints": ["fp1"],
                "attempt_level": 2, "review_gate": "E1"}
        merged = QR._merge_task_result(
            prev, {"base_ref": "B2", "commit": "C2", "verify_ok": True},
            "completed")
        self.assertEqual(merged["status"], "completed")
        self.assertEqual(merged["base_ref"], "B2")
        self.assertEqual(merged["original_base_ref"], "B0")
        self.assertEqual(merged["attempt_fingerprints"], ["fp1"])
        self.assertEqual(merged["attempt_level"], 2)
        first = QR._merge_task_result(
            {"status": "completed", "base_ref": "B1"},
            {"base_ref": "B2", "commit": "C2"}, "completed")
        self.assertEqual(first["original_base_ref"], "B1")

    def test_schedule_rework_records_original_baseline(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.EXECUTING.value)
        tasks = [{"id": "a", "kind": "executor", "write_set": ["a"],
                  "depends_on": []}]
        state = self.node / "task_runs.json"
        state.write_text(json.dumps({"tasks": {
            "a": {"status": "completed", "base_ref": "B0", "commit": "C0"},
        }}), encoding="utf-8")
        QR._schedule_task_rework(
            self.context(), unit, {"target_tasks": ["a"], "reasons": ["bad"]},
            tasks, kind="executor", label="E1")
        row = json.loads(state.read_text())["tasks"]["a"]
        self.assertEqual(row["original_base_ref"], "B0")
        self.assertEqual(len(row["attempt_fingerprints"]), 1)
        self.assertEqual(row["attempt_level"], 1)

    def test_schedule_rework_persists_velocity_halt_on_repeated_fp(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.EXECUTING.value)
        tasks = [{"id": "a", "kind": "executor", "write_set": ["a"],
                  "depends_on": []}]
        state = self.node / "task_runs.json"
        state.write_text(json.dumps({"tasks": {
            "a": {"status": "needs_rework"},
        }}), encoding="utf-8")
        verdict = {"target_tasks": ["a"], "reasons": ["same defect"],
                   "issues": [{"what": "same defect", "where": "a",
                               "fix": "fix it"}]}
        ctx = self.context()
        QR._schedule_task_rework(ctx, unit, verdict, tasks,
                                 kind="executor", label="E1")
        QR._schedule_task_rework(ctx, unit, verdict, tasks,
                                 kind="executor", label="E1")
        row = json.loads(state.read_text())["tasks"]["a"]
        self.assertIn("velocity_halt", row)
        self.assertEqual(row["velocity_halt"]["action"],
                         "halt_and_escalate")
        feedback = json.loads((self.node / "task_feedback"
                               / "executor-a.json").read_text())
        self.assertEqual(feedback["velocity"]["action"],
                         "halt_and_escalate")
        events = (self.node / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.rework.velocity_halt", events)

    def test_reject_exhaustion_persists_velocity_context(self):
        from agent_stack.flow import quad_runner as QR
        self.topic()
        unit = self.advance("root", QuadPhase.EXECUTING.value)
        unit = self.qs.update("root", expected_rev=unit.rev,
                              rounds={"C2": 2})
        (self.node / "task_runs.json").write_text(json.dumps({"tasks": {
            "a": {"status": "needs_rework",
                  "attempt_fingerprints": ["fp-x", "fp-x"]},
        }}), encoding="utf-8")
        action, why = QR._reject(
            self.context(), unit, "C2", QuadPhase.EXECUTING.value,
            {"verdict": "reject", "reasons": ["blocked"]})
        self.assertEqual(action, "abort")
        records = self.qs.list_escalations("root")
        self.assertEqual(len(records), 1)
        self.assertIn("velocity", records[0])
        self.assertTrue(records[0]["velocity"]["halt"])
        self.assertEqual(records[0]["velocity"]["zero_gain_streak"], 2)
        events = (self.node / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.escalation.velocity_halt", events)

    def test_tree_and_console_expose_escalation_and_resolver(self):
        from agent_stack.apps import console as C
        self.topic()
        failed, record = self.exhaust()
        tree = self.qs.tree_view("root")
        self.assertEqual(tree["escalations"][0]["escalation_id"], record["escalation_id"])
        out = C.action({
            "action": "quad_escalation_resolve", "topic": self.name,
            "unit_id": "root", "escalation_id": record["escalation_id"],
            "decision": "reopen", "request_id": "web-resolve",
            "expected_rev": failed.rev, "expected_epoch": failed.epoch,
            "reason": "retry with evidence", "evidence": ["checks/C1.json"],
            "author": "tester",
        }, who="web")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "applied")

    def test_cli_lists_and_resolves_escalations(self):
        import flow as FLOW
        self.topic()
        failed, record = self.exhaust()
        args = SimpleNamespace(topic=self.name, unit="root")
        with patch.object(FLOW, "_store", return_value=self.store), \
                contextlib.redirect_stdout(io.StringIO()) as captured:
            self.assertEqual(FLOW.cmd_quad_escalations(args), 0)
        listed = json.loads(captured.getvalue())
        self.assertEqual(listed["escalations"][0]["escalation_id"], record["escalation_id"])
        args = SimpleNamespace(
            topic=self.name, unit="root", escalation_id=record["escalation_id"],
            decision="reopen", request_id="cli-resolve", expected_rev=failed.rev,
            expected_epoch=failed.epoch, reason="retry", evidence=["proof"], by="tester")
        with patch.object(FLOW, "_store", return_value=self.store), \
                contextlib.redirect_stdout(io.StringIO()) as captured:
            self.assertEqual(FLOW.cmd_quad_escalation_resolve(args), 0)
        self.assertEqual(json.loads(captured.getvalue())["status"], "applied")


if __name__ == "__main__":
    unittest.main(verbosity=2)
