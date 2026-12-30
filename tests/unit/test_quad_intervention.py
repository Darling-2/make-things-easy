#!/usr/bin/env python3
"""Quad 人工干预：安全点、归档、epoch、级联与幂等。"""
from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

def _exists_cmd(path: str, *, nonempty: bool = True) -> str:
    """跨平台等价 ``test -s``（默认）/ ``test -f``：用当前解释器断言文件存在。

    Windows 的 cmd.exe 没有 ``test``，Git Bash 的 test.exe 在 AppContainer
    沙箱里还可能崩溃；统一走 ``sys.executable``，代码内部只用单引号、
    ``-c`` 参数用外层双引号，sh 与 cmd.exe 都能正确解析。
    """
    size = " and p.stat().st_size > 0" if nonempty else ""
    return (f'"{sys.executable}" -c "from pathlib import Path; '
            f'p = Path({path!r}); assert p.is_file(){size}"')

sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.contracts import Intervention
from agent_stack.contracts.unit import ControlState, QuadPhase, ScheduleState
from agent_stack.flow import intervention as IV
from agent_stack.flow import quad_intervention as QI
from agent_stack.flow import quad_runner as QR
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicStore, now, tag_for


class QuadInterventionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="quad-intervention-")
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
        self.store.create("qi", "root", tag_for("human"))
        self.store.ensure_workspace("qi")
        self.store.set_phase("qi", "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        self.qs = QuadStore(self.store, "qi")
        self.qs.init_root("root", "root", {"root_goal": "root"})
        self.node = self.store.dir("qi") / "nodes" / "root"

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def plan(self, unit_id="root"):
        path = self.store.dir("qi") / "nodes" / unit_id / "phase1_plan.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mode": "executing", "tasks": [
            {"id": "research", "kind": "explorer", "purpose": "discover",
             "goal": "root-research", "deliverable": "研究结论",
             "write_set": ["root.research.md"], "verify_commands": []},
            {"id": "t", "kind": "executor", "purpose": "build",
             "goal": "root", "deliverable": "root.txt",
             "write_set": ["root.txt"], "verify_commands": [_exists_cmd('root.txt')]},
        ]}), encoding="utf-8")
        return path

    def executing(self):
        u = self.qs.load("root")
        u = self.qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        return self.qs.transition("root", QuadPhase.EXECUTING.value,
                                  mode=QuadPhase.EXECUTING.value)

    def test_restart_triage_clears_stale_attempt(self):
        root = self.qs.load("root")
        self.qs.update("root", expected_rev=root.rev, active_attempt_id="dead-attempt")
        self.assertEqual(QI.recover_stale_attempts(self.store, "qi"), 1)
        self.assertEqual(self.qs.load("root").active_attempt_id, "")
        events = [json.loads(x) for x in (self.node / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(x.get("event") == "unit.attempt.recovered" for x in events))

    def test_pure_root_pause_covers_descendants(self):
        self.qs.create_children("root", [{"unit_id": "c1", "name": "c1", "goal": "c1"}])
        QI.request_pause(self.store, "qi", "root", request_id="tree-pause")
        self.assertEqual(self.qs.load("c1").pause_id, "tree-pause")
        self.assertEqual(self.qs.load("c1").control_state, ControlState.PAUSED.value)

    def test_pure_pause_resume_preserves_phase_plan_and_epoch(self):
        self.executing()
        plan = self.plan()
        paused = QI.request_pause(self.store, "qi", "root", request_id="pause-1")
        self.assertEqual(paused["control_state"], ControlState.PAUSED.value)
        self.assertTrue(plan.exists())
        resumed = QI.resume(self.store, "qi", "root", request_id="pause-1",
                            expected_epoch=0)
        u = self.qs.load("root")
        self.assertEqual(resumed["control_state"], ControlState.RUNNING.value)
        self.assertEqual(u.phase, QuadPhase.EXECUTING.value)
        self.assertEqual(u.epoch, 0)
        self.assertTrue(plan.exists())

    def _complete_child(self, uid):
        child = self.qs.load(uid)
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXECUTING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value):
            child = self.qs.transition(uid, phase, expected_rev=child.rev)
        return self.qs.complete_unit(uid, expected_rev=child.rev)

    def test_pause_with_terminal_descendant_does_not_brick_resume(self):
        """纯暂停只锁非终态后代：已完成子 Unit 不被扫进 affected，恢复不炸。"""
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2"},
        ])
        done = self._complete_child("c1")
        self.assertEqual(done.phase, QuadPhase.COMPLETED.value)
        unit = self.qs.load("root")
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXECUTING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value,
                      QuadPhase.WAITING_CHILDREN.value):
            unit = self.qs.transition("root", phase, expected_rev=unit.rev)
        paused = QI.request_pause(self.store, "qi", "root", request_id="with-terminal")
        self.assertEqual(paused["control_state"], ControlState.PAUSED.value)
        req = json.loads((self.node / "interventions" / "with-terminal" /
                          "request.json").read_text(encoding="utf-8"))
        self.assertNotIn("c1", req["affected_unit_ids"])
        self.assertIn("c2", req["affected_unit_ids"])
        self.assertEqual(self.qs.load("c1").phase, QuadPhase.COMPLETED.value)
        self.assertEqual(self.qs.load("c1").control_state, ControlState.RUNNING.value)
        resumed = QI.resume(self.store, "qi", "root", request_id="with-terminal",
                            expected_epoch=0)
        self.assertEqual(resumed["control_state"], ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("c2").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("c1").phase, QuadPhase.COMPLETED.value)
        self.assertEqual(self.qs.load("c1").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("c1").schedule_state, ScheduleState.DONE.value)

    def test_legacy_pause_journal_with_terminal_unit_replays_and_heals(self):
        """旧版本已写坏的暂停态（终态后代 PAUSED + journal resuming）仍能恢复。"""
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
        ])
        done = self._complete_child("c1")
        rid = "legacy-terminal"
        root = self.qs.load("root")
        self.qs.update("root", expected_rev=root.rev,
                       control_state=ControlState.PAUSED.value, pause_id=rid,
                       schedule_state=ScheduleState.BLOCKED.value,
                       blocked_by=["intervention"])
        self.qs.update("c1", expected_rev=done.rev,
                       control_state=ControlState.PAUSED.value, pause_id=rid,
                       schedule_state=ScheduleState.BLOCKED.value,
                       blocked_by=["intervention"])
        req_dir = self.node / "interventions" / rid
        req_dir.mkdir(parents=True)
        (req_dir / "request.json").write_text(json.dumps({
            "version": 1, "request_id": rid, "topic": "qi", "unit_id": "root",
            "instruction": "", "discard": False, "fingerprint": "legacy",
            "affected_unit_ids": ["root", "c1"], "epoch": 0,
            "created_at": now(), "who": "human"}), encoding="utf-8")
        resumed = QI.resume(self.store, "qi", "root", request_id=rid, expected_epoch=0)
        self.assertEqual(resumed["control_state"], ControlState.RUNNING.value)
        root = self.qs.load("root")
        child = self.qs.load("c1")
        self.assertEqual(root.control_state, ControlState.RUNNING.value)
        self.assertEqual(child.phase, QuadPhase.COMPLETED.value)
        self.assertEqual(child.control_state, ControlState.RUNNING.value)
        self.assertEqual(child.schedule_state, ScheduleState.DONE.value)
        self.assertEqual(child.pause_id, "")
        again = QI.resume(self.store, "qi", "root", request_id=rid, expected_epoch=0)
        self.assertEqual(again["control_state"], ControlState.RUNNING.value)

    def test_discard_archives_plan_retires_children_and_replans(self):
        self.plan()
        self.qs.create_children("root", [{"unit_id": "c1", "name": "c1", "goal": "c1"}])
        root = self.qs.load("root")
        context = dict(root.inherit_context or {})
        context["child_deliverables"] = [{"unit_id": "c1", "summary": "old"}]
        self.qs.update("root", expected_rev=root.rev, inherit_context=context)
        u = self.qs.load("root")
        self.qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        self.qs.transition("root", QuadPhase.EXECUTING.value,
                           mode=QuadPhase.EXECUTING.value)
        self.qs.transition("root", QuadPhase.AGGREGATING.value)
        self.qs.transition("root", QuadPhase.MACRO_PLANNING.value)
        self.qs.transition("root", QuadPhase.WAITING_CHILDREN.value)
        paused = QI.request_pause(self.store, "qi", "root", instruction="改目标",
                                  request_id="pause-2")
        self.assertEqual(paused["control_state"], ControlState.PAUSED.value)
        self.assertTrue(paused["replan_pending"])
        self.assertFalse((self.node / "phase1_plan.json").exists())
        self.assertTrue((self.node / "interventions" / "pause-2" / "archive"
                         / "root" / "phase1_plan.json").exists())
        child = self.qs.load("c1")
        self.assertEqual(child.control_state, ControlState.RETIRED.value)
        resumed = QI.resume(self.store, "qi", "root", request_id="pause-2",
                            expected_epoch=0, steer="按新目标重做")
        u = self.qs.load("root")
        self.assertEqual(u.phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(u.epoch, 1)
        self.assertEqual(u.children_ids, [])
        self.assertEqual(u.inherit_context["child_deliverables"], [])
        self.assertEqual(u.inherit_context["human_interventions"][-1]["instruction"],
                         "按新目标重做")
        self.assertEqual(resumed["epoch"], 1)

    def test_discard_resets_transitive_dependents(self):
        self.plan()
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2", "depends_on": ["c1"]},
        ])
        paused = QI.request_pause(self.store, "qi", "c1", instruction="重做 c1",
                                  request_id="pause-3")
        self.assertEqual(set(paused["affected_unit_ids"]), {"c1", "c2"})
        QI.resume(self.store, "qi", "c1", request_id="pause-3", expected_epoch=0)
        self.assertEqual(self.qs.load("c1").phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(self.qs.load("c2").phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(self.qs.load("c2").epoch, 1)

    def test_active_attempt_waits_for_safe_point(self):
        self.executing()
        self.plan()
        u = self.qs.load("root")
        self.qs.update("root", expected_rev=u.rev, active_attempt_id="live")
        paused = QI.request_pause(self.store, "qi", "root", instruction="停",
                                  request_id="pause-4")
        self.assertEqual(paused["control_state"], ControlState.PAUSING.value)
        self.assertTrue((self.node / "phase1_plan.json").exists())
        u = self.qs.load("root")
        self.qs.update("root", expected_rev=u.rev, active_attempt_id="")
        paused = QI.advance(self.store, "qi", "root")
        self.assertEqual(paused["control_state"], ControlState.PAUSED.value)
        self.assertFalse((self.node / "phase1_plan.json").exists())

    def test_duplicate_request_is_idempotent_and_conflicting_instruction_rejected(self):
        first = QI.request_pause(self.store, "qi", "root", instruction="方向 A",
                                 request_id="same")
        second = QI.request_pause(self.store, "qi", "root", instruction="方向 A",
                                  request_id="same")
        self.assertEqual(first["request_id"], second["request_id"])
        with self.assertRaises(QI.QuadInterventionConflict):
            QI.request_pause(self.store, "qi", "root", instruction="方向 B",
                             request_id="same")

    def test_cas_conflict_leaves_no_partial_control_update(self):
        with patch.object(QuadStore, "cas_many", side_effect=RuntimeError("cas boom")):
            with self.assertRaisesRegex(QI.QuadInterventionConflict, "cas boom"):
                QI.request_pause(self.store, "qi", "root", instruction="x",
                                 request_id="cas")
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        self.assertTrue((self.node / "interventions" / "cas" / "request.json").exists())

    def test_pause_request_file_recovers_after_cas_failure(self):
        with patch.object(QuadStore, "cas_many", side_effect=RuntimeError("cas boom")):
            with self.assertRaisesRegex(QI.QuadInterventionConflict, "cas boom"):
                QI.request_pause(self.store, "qi", "root", instruction="stop",
                                 request_id="recover-pause")
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("root").pause_id, "")
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("root").pause_id, "recover-pause")
        self.assertIn(self.qs.load("root").control_state,
                      {ControlState.REQUESTED.value, ControlState.PAUSING.value,
                       ControlState.PAUSED.value})

    def test_complete_rejects_intervened_unit(self):
        unit = self.qs.load("root")
        unit = self.qs.transition("root", QuadPhase.MICRO_PLANNING.value,
                                  expected_rev=unit.rev)
        unit = self.qs.transition("root", QuadPhase.EXECUTING.value,
                                  expected_rev=unit.rev)
        unit = self.qs.transition("root", QuadPhase.AGGREGATING.value,
                                  expected_rev=unit.rev)
        unit = self.qs.transition("root", QuadPhase.MACRO_PLANNING.value,
                                  expected_rev=unit.rev)
        unit = self.qs.update("root", expected_rev=unit.rev,
                              control_state=ControlState.PAUSING.value,
                              pause_id="racing-pause")
        with self.assertRaisesRegex(RuntimeError, "干预封锁"):
            self.qs.complete_unit("root", expected_rev=unit.rev)
        self.assertEqual(self.qs.load("root").phase, QuadPhase.MACRO_PLANNING.value)

    def test_new_pause_supersedes_old_request_before_resume(self):
        QI.request_pause(self.store, "qi", "root", request_id="p1")
        QI.request_pause(self.store, "qi", "root", request_id="p2")
        QI.resume(self.store, "qi", "root", request_id="p2", expected_epoch=0)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("root").pause_id, "")
        old = json.loads((self.node / "interventions" / "p1" /
                          "request.json").read_text())
        self.assertEqual(old["status"], "superseded")

    def test_discard_waits_for_active_descendants(self):
        self.qs.create_children("root", [{"unit_id": "c1", "name": "c1", "goal": "c1"}])
        child = self.qs.load("c1")
        self.qs.update("c1", expected_rev=child.rev, active_attempt_id="live")
        out = QI.request_pause(self.store, "qi", "root", instruction="discard",
                               request_id="wait-child")
        self.assertEqual(out["control_state"], ControlState.PAUSING.value)
        self.assertEqual(self.qs.load("c1").active_attempt_id, "live")
        self.assertEqual(self.qs.load("c1").control_state, ControlState.PAUSED.value)
        child = self.qs.load("c1")
        self.qs.update("c1", expected_rev=child.rev, active_attempt_id="")
        QI.advance(self.store, "qi", "root")
        self.assertEqual(self.qs.load("c1").control_state, ControlState.RETIRED.value)

    def test_terminal_cancel_clears_all_affected_units(self):
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2", "depends_on": ["c1"]},
        ])
        c1 = self.qs.load("c1")
        self.qs.transition("c1", QuadPhase.MICRO_PLANNING.value,
                           expected_rev=c1.rev)
        c1 = self.qs.load("c1")
        self.qs.transition("c1", QuadPhase.EXECUTING.value,
                           expected_rev=c1.rev)
        QI.request_pause(self.store, "qi", "c1", instruction="discard",
                         request_id="terminal-closure")
        c1 = self.qs.load("c1")
        self.qs.transition("c1", QuadPhase.FAILED.value,
                           failure_reason="failed", expected_rev=c1.rev)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("c1").pause_id, "")
        self.assertEqual(self.qs.load("c2").pause_id, "")
        self.assertEqual(self.qs.load("c2").control_state, ControlState.RUNNING.value)

    def test_discard_supersedes_dependent_old_pause(self):
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2", "depends_on": ["c1"]},
        ])
        QI.request_pause(self.store, "qi", "c2", request_id="old")
        QI.request_pause(self.store, "qi", "c1", instruction="discard",
                         request_id="new")
        QI.resume(self.store, "qi", "c1", request_id="new", expected_epoch=0)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("c1").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("c2").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("c2").pause_id, "")
        old = json.loads((self.store.dir("qi") / "nodes" / "c2" / "interventions" /
                          "old" / "request.json").read_text())
        self.assertEqual(old["status"], "superseded")

    def test_partial_final_pause_cas_recovers_from_request_owner(self):
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2", "depends_on": ["c1"]},
        ])
        QI.request_pause(self.store, "qi", "c1", instruction="discard",
                         request_id="partial-final")
        dependent = self.qs.load("c2")
        self.qs.update("c2", expected_rev=dependent.rev,
                       control_state=ControlState.PAUSING.value)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("c1").control_state, ControlState.PAUSED.value)
        self.assertEqual(self.qs.load("c2").control_state, ControlState.PAUSED.value)

    def test_concurrent_pause_requests_leave_one_resumable_owner(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(QI.request_pause, self.store, "qi", "root",
                                   request_id="a"),
                       pool.submit(QI.request_pause, self.store, "qi", "root",
                                   request_id="b")]
            for future in futures:
                future.result()
        current = self.qs.load("root")
        self.assertIn(current.pause_id, {"a", "b"})
        QI.resume(self.store, "qi", "root", request_id=current.pause_id,
                  expected_epoch=current.epoch)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("root").pause_id, "")

    def test_superseded_discard_request_cannot_execute(self):
        self.plan()
        self.qs.create_children("root", [{"unit_id": "c1", "name": "c1", "goal": "c1"}])
        root = self.qs.load("root")
        self.qs.update("root", expected_rev=root.rev,
                       control_state=ControlState.PAUSING.value, pause_id="old")
        request = {"version": 1, "request_id": "old", "topic": "qi",
                   "unit_id": "root", "instruction": "discard", "discard": True,
                   "fingerprint": "x", "affected_unit_ids": ["root"],
                   "epoch": 0, "created_at": "now", "who": "tester",
                   "status": "superseded"}
        QI._atomic_json(self.node / "interventions" / "old" / "request.json", request)
        QI.advance(self.store, "qi", "root")
        self.assertNotEqual(self.qs.load("c1").control_state, ControlState.RETIRED.value)
        self.assertTrue((self.node / "phase1_plan.json").exists())

    def test_recovery_uses_reduced_nonterminal_closure(self):
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2", "depends_on": ["c1"]},
        ])
        c2 = self.qs.load("c2")
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXECUTING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value,
                      QuadPhase.COMPLETED.value):
            c2 = self.qs.transition("c2", phase, expected_rev=c2.rev)
        c2node = self.store.dir("qi") / "nodes" / "c2"
        evidence = c2node / "phase2_deliverable.md"
        evidence.write_text("keep", encoding="utf-8")
        request = {"version": 1, "request_id": "reduce", "topic": "qi",
                   "unit_id": "c1", "instruction": "discard", "discard": True,
                   "fingerprint": "x", "affected_unit_ids": ["c1", "c2"],
                   "epoch": 0, "created_at": "now", "who": "tester"}
        QI._atomic_json(c2node.parent / "c1" / "interventions" / "reduce" /
                        "request.json", request)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("c2").phase, QuadPhase.COMPLETED.value)
        self.assertTrue(evidence.is_file())
        saved = json.loads((c2node.parent / "c1" / "interventions" / "reduce" /
                            "request.json").read_text())
        self.assertEqual(saved["affected_unit_ids"], ["c1"])

    def test_resume_journal_finishes_after_final_write_failure(self):
        self.plan()
        QI.request_pause(self.store, "qi", "root", instruction="redo",
                         request_id="resume-crash")
        original = QI._atomic_json

        def fail_final(path, data):
            if Path(path).name == "resume.json" and data.get("status") == "applied":
                raise OSError("disk full")
            return original(path, data)

        with patch.object(QI, "_atomic_json", side_effect=fail_final):
            with self.assertRaisesRegex(OSError, "disk full"):
                QI.resume(self.store, "qi", "root", request_id="resume-crash",
                          expected_epoch=0)
        self.assertEqual(self.qs.load("root").epoch, 1)
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("root").epoch, 1)
        journal = json.loads((self.node / "interventions" / "resume-crash" /
                              "resume.json").read_text())
        self.assertEqual(journal["status"], "applied")

    def test_stale_resume_journal_after_later_cycle_is_idempotent(self):
        self.plan()
        QI.request_pause(self.store, "qi", "root", instruction="redo",
                         request_id="old-resume")
        original = QI._atomic_json

        def fail_final(path, data):
            if Path(path).name == "resume.json" and data.get("status") == "applied":
                raise OSError("disk full")
            return original(path, data)

        with patch.object(QI, "_atomic_json", side_effect=fail_final):
            with self.assertRaisesRegex(OSError, "disk full"):
                QI.resume(self.store, "qi", "root", request_id="old-resume",
                          expected_epoch=0)
        QI.request_pause(self.store, "qi", "root", instruction="redo again",
                         request_id="new-cycle")
        QI.resume(self.store, "qi", "root", request_id="new-cycle", expected_epoch=1)
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("root").epoch, 2)
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        journal = json.loads((self.node / "interventions" / "old-resume" /
                              "resume.json").read_text())
        self.assertEqual(journal["status"], "applied")

    def test_duplicate_request_ids_recover_each_unit(self):
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "c1"},
            {"unit_id": "c2", "name": "c2", "goal": "c2"},
        ])
        QI.request_pause(self.store, "qi", "c1", request_id="same")
        with patch.object(QuadStore, "cas_many", side_effect=RuntimeError("cas boom")):
            with self.assertRaisesRegex(QI.QuadInterventionConflict, "cas boom"):
                QI.request_pause(self.store, "qi", "c2", request_id="same")
        QI.advance_pending(self.store, "qi")
        self.assertEqual(self.qs.load("c1").pause_id, "same")
        self.assertEqual(self.qs.load("c2").pause_id, "same")

    def test_recovered_pause_is_cancelled_after_target_completes(self):
        with patch.object(QuadStore, "cas_many", side_effect=RuntimeError("cas boom")):
            with self.assertRaisesRegex(QI.QuadInterventionConflict, "cas boom"):
                QI.request_pause(self.store, "qi", "root", request_id="late-pause")
        unit = self.qs.load("root")
        self.qs.update("root", expected_rev=unit.rev,
                       control_state=ControlState.PAUSING.value,
                       pause_id="late-pause")
        unit = self.qs.load("root")
        self.qs.transition("root", QuadPhase.MICRO_PLANNING.value,
                           expected_rev=unit.rev)
        unit = self.qs.load("root")
        self.qs.transition("root", QuadPhase.EXECUTING.value,
                           expected_rev=unit.rev)
        unit = self.qs.load("root")
        self.qs.transition("root", QuadPhase.AGGREGATING.value,
                           expected_rev=unit.rev)
        unit = self.qs.load("root")
        self.qs.transition("root", QuadPhase.MACRO_PLANNING.value,
                           expected_rev=unit.rev)
        unit = self.qs.load("root")
        self.qs.transition("root", QuadPhase.COMPLETED.value,
                           expected_rev=unit.rev)
        QI.advance_pending(self.store, "qi")
        request = json.loads((self.node / "interventions" / "late-pause" /
                              "request.json").read_text())
        self.assertEqual(request["status"], "cancelled")
        self.assertEqual(self.qs.load("root").phase, QuadPhase.COMPLETED.value)
        self.assertEqual(self.qs.load("root").control_state, ControlState.RUNNING.value)
        self.assertEqual(self.qs.load("root").pause_id, "")

    def test_archive_failure_keeps_live_plan_and_can_retry(self):
        self.executing()
        self.plan()
        with patch.object(QI, "_archive_unit", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                QI.request_pause(self.store, "qi", "root", instruction="x",
                                 request_id="archive-fail")
        self.assertEqual(self.qs.load("root").control_state, ControlState.PAUSING.value)
        self.assertTrue((self.node / "phase1_plan.json").exists())
        paused = QI.advance(self.store, "qi", "root")
        self.assertEqual(paused["control_state"], ControlState.PAUSED.value)

    def test_topic_pause_cli_uses_quad_control_contract(self):
        import topic as TOPIC
        with patch.object(TOPIC, "ROOT", self.store.root):
            rc, message = TOPIC.set_paused("qi", True)
            self.assertEqual(rc, 0, message)
            self.assertEqual(self.qs.load("root").control_state, ControlState.PAUSED.value)
            rc, message = TOPIC.set_paused("qi", False)
            self.assertEqual(rc, 1)
            self.assertIn("quad-resume", message)

    def test_console_actions_use_quad_control_contract(self):
        from agent_stack.apps import console as C
        paused = C.action({"action": "quad_pause", "topic": "qi", "unit_id": "root",
                           "instruction": "web steer", "request_id": "web-1",
                           "author": "tester"}, who="web")
        self.assertTrue(paused["ok"])
        self.assertEqual(paused["control_state"], ControlState.PAUSED.value)
        resumed = C.action({"action": "quad_resume", "topic": "qi", "unit_id": "root",
                            "request_id": "web-1", "expected_epoch": 0,
                            "author": "tester"}, who="web")
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["phase"], QuadPhase.MICRO_PLANNING.value)
        rejected = C.action({"action": "pause", "topic": "qi"}, who="web")
        self.assertFalse(rejected["ok"])
        self.assertIn("quad_pause", rejected["why"])

    def test_topic_scope_human_intervention_reaches_quad_prompts(self):
        """scope=topic：step 消费队列 → human_feedback 存账 → _human_text 可见。"""
        QI.request_pause(self.store, "qi", "root", request_id="hold")
        iv = IV.submit(self.store, "qi", scope="topic", author="tester",
                       prompt="先对齐验收口径再动手")
        self.assertFalse(iv.error, iv.error)

        def boom(*a, **k):
            raise AssertionError("paused topic must not call llm/session")

        ctx = QR.QuadContext(self.store, "qi", "root", llm=boom,
                             session=boom, checker=boom)
        action, why = QR.step("qi", topics=self.store, ctx=ctx)
        self.assertEqual(action, "stay")
        self.assertIn("暂停", why, why)
        self.assertEqual(IV.pending(self.store, "qi"), [])
        t = self.store.load("qi")
        key = f"human:{iv.scope}:{iv.id}"
        self.assertIn(key, t.human_feedback or {})
        self.assertIn("先对齐验收口径再动手", t.human_feedback[key])
        self.assertIn("人工介入（tester", t.human_feedback[key])
        evs = [json.loads(x) for x in
               (self.store.dir("qi") / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        applied = [e for e in evs if e.get("event") == "intervention.applied"
                   and e.get("id") == iv.id]
        self.assertEqual(len(applied), 1, evs[-5:])
        self.assertEqual(applied[0].get("path"), "quad_human_feedback")
        text = QR._human_text(ctx)
        self.assertIn("先对齐验收口径再动手", text)

    def test_note_mode_and_runner_preloop_routes_quad_intervention(self):
        """note 原样入账；flow.runner.run_once 预循环也取用 Quad 队列。"""
        from agent_stack.flow import runner as RN
        QI.request_pause(self.store, "qi", "root", request_id="hold-note")
        iv = IV.submit(self.store, "qi", scope="plan", mode="note",
                       author="tester", prompt="保留原话不加重规划头")
        self.assertFalse(iv.error, iv.error)
        RN.run_once(store=self.store, log=lambda m: None)
        self.assertEqual(IV.pending(self.store, "qi"), [])
        t = self.store.load("qi")
        self.assertEqual((t.human_feedback or {}).get(f"human:plan:{iv.id}"),
                         "保留原话不加重规划头")
        evs = [json.loads(x) for x in
               (self.store.dir("qi") / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        self.assertTrue(any(e.get("event") == "intervention.applied"
                            and e.get("id") == iv.id for e in evs))

    def test_quad_workstream_scope_rejected_at_submit_and_when_in_flight(self):
        """Quad 没有 workstream：提交时明确拒；在飞旧记录落盘也诚实 rejected。"""
        bad = IV.submit(self.store, "qi", scope="workstream", target="ws1",
                        author="tester", prompt="改口径")
        self.assertTrue(bad.error)
        self.assertIn("workstream", bad.error)
        self.assertIn("quad_pause", bad.error)
        self.assertEqual(IV.pending(self.store, "qi"), [])
        stale = Intervention(id="h-inflight-ws", topic="qi", scope="workstream",
                             target="ws1", prompt="改口径", author="tester",
                             created_at=now())
        IV._atomic(IV._path(self.store, "qi", stale.id), stale.to_dict())
        self.assertEqual(QR.apply_pending_human(self.store, "qi"), [])
        self.assertEqual(IV.pending(self.store, "qi"), [])
        self.assertNotIn("改口径",
                         json.dumps(self.store.load("qi").human_feedback or {},
                                    ensure_ascii=False))
        evs = [json.loads(x) for x in
               (self.store.dir("qi") / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        rej = [e for e in evs if e.get("event") == "intervention.rejected"
               and e.get("id") == "h-inflight-ws"]
        self.assertEqual(len(rej), 1, evs[-5:])
        self.assertEqual(rej[0].get("why"), "quad:no_workstream")

    def test_terminal_quad_topic_rejects_intervention_honestly(self):
        """终态 Quad：提交即拒；在飞 pending 由 run_once 预循环拒并留痕。"""
        from agent_stack.flow import runner as RN
        iv = IV.submit(self.store, "qi", scope="topic", author="tester",
                       prompt="终态前写下的意见")
        self.assertFalse(iv.error, iv.error)
        self.store.set_phase("qi", "closed", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        late = IV.submit(self.store, "qi", scope="topic", author="tester",
                         prompt="终态后再提")
        self.assertTrue(late.error)
        self.assertIn("终态", late.error)
        RN.run_once(store=self.store, log=lambda m: None)
        self.assertEqual(IV.pending(self.store, "qi"), [])
        t = self.store.load("qi")
        self.assertNotIn(f"human:{iv.scope}:{iv.id}", t.human_feedback or {})
        evs = [json.loads(x) for x in
               (self.store.dir("qi") / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        rej = [e for e in evs if e.get("event") == "intervention.rejected"
               and e.get("id") == iv.id]
        self.assertEqual(len(rej), 1, evs[-5:])
        self.assertEqual(rej[0].get("why"), "quad:terminal")
        row = IV._read(IV._path(self.store, "qi", iv.id))
        self.assertEqual(row.error, "quad:terminal")

    def test_native_resume_steer_merged_into_human_text(self):
        """discard 重规划的 steer 写根 human_interventions，_human_text 合入。"""
        iv = IV.submit(self.store, "qi", scope="topic", author="tester",
                       prompt="补充验收标准")
        self.assertFalse(iv.error, iv.error)
        QR.apply_pending_human(self.store, "qi")
        self.executing()
        self.plan()
        QI.request_pause(self.store, "qi", "root", instruction="交付物改中文",
                         request_id="steer-merge")
        QI.resume(self.store, "qi", "root", request_id="steer-merge",
                  expected_epoch=0, steer="交付物改中文")
        ctx = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                             session=lambda *a, **k: (1, ""),
                             checker=lambda *a, **k: {"verdict": "pass", "confidence": 0.9, "evidence_coverage": 0.9})
        text = QR._human_text(ctx)
        self.assertIn("补充验收标准", text)
        self.assertIn("人工重规划指令", text)
        self.assertIn("交付物改中文", text)
        self.assertIn("steer-merge", text)

    def test_human_scope_routing_filters_surfaces_and_keeps_legacy_topic(self):
        for scope, prompt in (("topic", "全局面貌约束"), ("plan", "规划只拆两层"),
                              ("assembly", "汇总报告用中文"), ("final", "终审核对许可证")):
            iv = IV.submit(self.store, "qi", scope=scope, author="tester", prompt=prompt)
            self.assertFalse(iv.error, iv.error)
        QR.apply_pending_human(self.store, "qi")
        ctx = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                             session=lambda *a, **k: (1, ""),
                             checker=lambda *a, **k: {"verdict": "pass", "confidence": 0.9, "evidence_coverage": 0.9})
        plan_text = QR._human_text(ctx, "plan")
        exec_text = QR._human_text(ctx, "execute")
        asm_text = QR._human_text(ctx, "assembly")
        fin_text = QR._human_text(ctx, "final")
        for text in (plan_text, exec_text, asm_text, fin_text):
            self.assertIn("全局面貌约束", text)
        self.assertIn("规划只拆两层", plan_text)
        self.assertNotIn("规划只拆两层", exec_text)
        self.assertNotIn("规划只拆两层", asm_text)
        self.assertNotIn("规划只拆两层", fin_text)
        self.assertIn("汇总报告用中文", asm_text)
        self.assertIn("汇总报告用中文", fin_text)
        self.assertNotIn("汇总报告用中文", exec_text)
        self.assertNotIn("汇总报告用中文", plan_text)
        self.assertIn("终审核对许可证", fin_text)
        self.assertIn("终审核对许可证", asm_text)
        self.assertNotIn("终审核对许可证", plan_text)
        self.assertNotIn("终审核对许可证", exec_text)
        # 旧格式 human:<id> 无 scope 段：按 topic（所有面）兼容
        self.store.put_human_feedback("qi", "human:h-legacy", "旧台账意见")
        self.assertIn("旧台账意见", QR._human_text(ctx, "execute"))
        self.assertIn("旧台账意见", QR._human_text(ctx, "final"))

    def test_human_text_caps_blocks_keeping_most_recent(self):
        ctx = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                             session=lambda *a, **k: (1, ""),
                             checker=lambda *a, **k: {"verdict": "pass", "confidence": 0.9, "evidence_coverage": 0.9})
        for i in range(12):
            self.store.put_human_feedback(
                "qi", f"human:topic:h-{i:02d}", f"第{i}条 " + "x" * 900)
        text = QR._human_text(ctx, "plan")
        self.assertLessEqual(len(text), QR._HUMAN_TEXT_CHARS + 200)
        self.assertIn("第11条", text)
        self.assertNotIn("第0条", text)
        self.assertIn("…", text)

    def test_assembly_and_final_directives_reach_assembler_checker_and_settle(self):
        """B5：汇总者/C3/F1 都能看到该看的意见；闸门通过记 delivered；
        根 F1 通过清槽。平时不清槽（子 Unit 通过不能让别人看不到）。"""
        from agent_stack.flow import workspace as WS
        ivs = {}
        for scope, prompt in (("assembly", "汇总报告必须写中文"),
                              ("final", "终审核对许可证"),
                              ("plan", "规划只拆两层")):
            iv = IV.submit(self.store, "qi", scope=scope, author="tester", prompt=prompt)
            self.assertFalse(iv.error, iv.error)
            ivs[scope] = iv
        QR.apply_pending_human(self.store, "qi")
        self.executing()
        self.qs.transition("root", QuadPhase.AGGREGATING.value)
        self.plan()
        # 本测试只关心汇总/终审面上的指令可见性；模拟两个任务都已运行并验收
        # 完成（有未运行任务时阶段汇总会走确定性直通，不调用 assembler/C3）。
        (self.node / "task_runs.json").write_text(json.dumps({"tasks": {
            "research": {"status": "completed", "verify_ok": True, "output": "done"},
            "t": {"status": "completed", "verify_ok": True, "output": "done"},
        }}), encoding="utf-8")
        wt = WS.ensure_project_workspace("qi")
        (wt / "root.txt").write_text("root\n", encoding="utf-8")
        ctx0 = self.qs.load("root")
        self.qs.update("root", expected_rev=ctx0.rev, worktree=str(wt),
                       mode="aggregating")
        prompts, checks = [], []

        def fake_session(ctx, u, role, prompt, cwd, *a, **k):
            prompts.append((role, prompt))
            return "# Report\n\nDONE\n", "m"

        def fake_check(ctx, u, label, gate, material, *a, **k):
            checks.append((label, material, k.get("evidence") or ""))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}, True, False

        ctx = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                             session=lambda *a, **k: (1, ""),
                             checker=lambda *a, **k: {"verdict": "pass", "confidence": 0.9, "evidence_coverage": 0.9})
        with patch.object(QR, "_run_session", side_effect=fake_session), \
                patch.object(QR, "_check", side_effect=fake_check):
            action, why = QR._aggregating(ctx, self.qs.load("root"))
        self.assertEqual(action, "advance", why)
        self.assertEqual(prompts[0][0], "assembler")
        self.assertIn("汇总报告必须写中文", prompts[0][1])
        self.assertIn("终审核对许可证", prompts[0][1])
        self.assertNotIn("规划只拆两层", prompts[0][1])
        c3_label, c3_material, c3_evidence = checks[0]
        self.assertEqual(c3_label, "C3")
        self.assertIn("## Human Directives", c3_material)
        self.assertIn("汇总报告必须写中文", c3_material)
        self.assertIn("终审核对许可证", c3_material)
        self.assertNotIn("规划只拆两层", c3_material)
        self.assertIn("汇总报告必须写中文", c3_evidence)
        # C3 通过 → assembly 意见记 delivered，但槽还在（不清槽）
        self.assertTrue(IV._read(IV._path(self.store, "qi", ivs["assembly"].id)).delivered)
        self.assertTrue(IV._read(IV._path(self.store, "qi", ivs["final"].id)).delivered)
        self.assertIn(f"human:assembly:{ivs['assembly'].id}",
                      self.store.load("qi").human_feedback or {})
        self.assertFalse(IV._read(IV._path(self.store, "qi", ivs["plan"].id)).delivered)

        f1_materials = []

        def f1_checker(material, **kw):
            f1_materials.append((material, kw.get("evidence") or ""))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx_f1 = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                                session=lambda *a, **k: (1, ""),
                                checker=f1_checker)
        action, why = QR._final_review(ctx_f1, self.qs.load("root"))
        self.assertEqual(action, "advance", why)
        f1_material, f1_evidence = f1_materials[0]
        self.assertIn("## Human Directives", f1_material)
        self.assertIn("终审核对许可证", f1_material)
        self.assertIn("汇总报告必须写中文", f1_material)
        self.assertNotIn("规划只拆两层", f1_material)
        self.assertIn("终审核对许可证", f1_evidence)
        # 根 F1 通过：全部 human:* 清槽，且所有 opinion 记 delivered
        fb = self.store.load("qi").human_feedback or {}
        self.assertFalse([k for k in fb if str(k).startswith("human:")], fb)
        for iv in ivs.values():
            self.assertTrue(IV._read(IV._path(self.store, "qi", iv.id)).delivered, iv.scope)

    def test_console_intervene_quad_errors_are_actionable(self):
        """控制台对 Quad 的非法 scope/终态给出可执行拒绝，而非接受后无效应。"""
        from agent_stack.apps import console as C
        r = C.action({"action": "intervene", "topic": "qi",
                      "scope": "workstream", "target": "u1",
                      "prompt": "改一下"}, who="web")
        self.assertFalse(r["ok"])
        self.assertIn("quad_pause", r["why"])
        ok = C.action({"action": "intervene", "topic": "qi",
                       "scope": "topic", "prompt": "补一句约束"}, who="web")
        self.assertTrue(ok["ok"], ok.get("why"))
        self.store.set_phase("qi", "failed", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        late = C.action({"action": "intervene", "topic": "qi",
                         "scope": "topic", "prompt": "太晚了"}, who="web")
        self.assertFalse(late["ok"])
        self.assertIn("终态", late["why"])

    def test_same_second_interventions_do_not_overwrite(self):
        a = IV.submit(self.store, "qi", scope="topic", author="tester",
                      prompt="第一条")
        b = IV.submit(self.store, "qi", scope="topic", author="tester",
                      prompt="第二条")
        self.assertNotEqual(a.id, b.id)
        self.assertEqual({x.id for x in IV.pending(self.store, "qi")},
                         {a.id, b.id})

    def test_repeated_step_exception_pauses_instead_of_infinite_retry(self):
        """连续步骤异常（非 infra）熔断为原生暂停；恢复后成功一步清零计数。"""
        def boom(*a, **k):
            raise AssertionError("should not be called")

        ctx = QR.QuadContext(self.store, "qi", "root", llm=boom,
                             session=boom, checker=boom)
        action, _why = QR.step("qi", topics=self.store, ctx=ctx)
        self.assertEqual(action, "advance")
        self.assertEqual(self.qs.load("root").phase, QuadPhase.MICRO_PLANNING.value)
        with patch.object(QR, "_micro_planning", side_effect=RuntimeError("boom")):
            for _ in range(3):
                action, _why = QR.step("qi", topics=self.store, ctx=ctx)
                self.assertEqual(action, "stay")
        t = self.store.load("qi")
        self.assertEqual(t.phase, "paused")
        u = self.qs.load("root")
        self.assertEqual(u.control_state, ControlState.PAUSED.value)
        self.assertEqual(int((u.rounds or {}).get("step_error") or 0), 3)
        self.assertTrue(str(u.pause_id).startswith("err-"), u.pause_id)
        self.assertEqual(u.phase, QuadPhase.MICRO_PLANNING.value)
        events = [json.loads(x) for x in
                  (self.node / "events.jsonl").read_text(
                      encoding="utf-8").splitlines() if x.strip()]
        self.assertTrue(any(e.get("event") == "unit.error"
                            and e.get("streak") == 3 for e in events))
        self.assertTrue(any(e.get("event") == "unit.error.suspended"
                            and e.get("request_id") == u.pause_id for e in events))
        res = QI.resume(self.store, "qi", "root", request_id=u.pause_id,
                        expected_epoch=u.epoch)
        self.assertEqual(res["control_state"], ControlState.RUNNING.value)
        # 显式 resume 即视为根因已处理：step_error 立即清零，不能等下一步成功。
        self.assertEqual(int((self.qs.load("root").rounds or {})
                             .get("step_error") or 0), 0)
        with patch.object(QR, "_micro_planning",
                          return_value=("stay", "占位，无异常")):
            QR.step("qi", topics=self.store, ctx=ctx)
        self.assertEqual(int((self.qs.load("root").rounds or {})
                             .get("step_error") or 0), 0)

    def test_wrong_epoch_is_rejected(self):
        QI.request_pause(self.store, "qi", "root", request_id="epoch")
        with self.assertRaises(QI.QuadInterventionConflict):
            QI.resume(self.store, "qi", "root", request_id="epoch", expected_epoch=9)

    def test_pause_during_session_prevents_verify_commit_and_merge(self):
        self.executing()
        self.plan()
        observed = {}

        def session(role, prompt, cwd, **kw):
            observed["session_key"] = kw["session"]
            (Path(cwd) / "root.txt").write_text("partial\n", encoding="utf-8")
            QI.request_pause(self.store, "qi", "root", instruction="停止旧方案",
                             request_id="during")
            return 0, "DONE"

        ctx = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                             session=session, checker=lambda *a, **k: {
                                 "verdict": "pass", "reasons": []})
        with patch("agent_stack.runtime.sandbox.require_quad_sandbox"):
            action, why = QR.step("qi", topics=self.store, ctx=ctx)
        u = self.qs.load("root")
        self.assertEqual(action, "stay")
        self.assertIn("安全点", why)
        self.assertEqual(u.control_state, ControlState.PAUSED.value)
        self.assertEqual(u.phase, QuadPhase.EXECUTING.value)
        self.assertFalse((self.store.dir("qi") / "workspace" / "root.txt").exists())
        self.assertFalse((self.node / "phase3_aggregated").exists())
        self.assertEqual(observed["session_key"][1],
                         "root:root:executor:task:t")

    def test_replan_keeps_session_slot_across_epoch(self):
        self.executing()
        self.plan()
        QI.request_pause(self.store, "qi", "root", instruction="重做", request_id="fresh")
        QI.resume(self.store, "qi", "root", request_id="fresh", expected_epoch=0)
        u = self.qs.load("root")
        self.qs.transition("root", QuadPhase.EXECUTING.value,
                           mode=QuadPhase.EXECUTING.value)
        observed = {}

        def session(role, prompt, cwd, **kw):
            observed["cwd"] = str(cwd)
            observed["session"] = kw["session"]
            return 0, "DONE"

        ctx = QR.QuadContext(self.store, "qi", "root", llm=lambda *a, **k: {},
                             session=session, checker=lambda *a, **k: {
                                 "verdict": "pass", "reasons": []})
        self.plan()
        with patch("agent_stack.runtime.sandbox.require_quad_sandbox"):
            wt = QR._ensure_worktree(ctx, self.qs.load("root"))
            QR._run_session(ctx, self.qs.load("root"), "executor", "work", wt, "")
        from agent_stack.flow import workspace as WS
        self.assertEqual(Path(observed["cwd"]), WS.topic_workspace("qi"))
        self.assertEqual(self.qs.load("root").epoch, 1)
        self.assertEqual(observed["session"][1], "root:root:executor")


    def test_governance_inject_directive_and_prune_replan(self):
        from agent_stack.flow import quad_governance as QG
        self.executing()
        self.plan()
        QI.submit_governance(self.store, "qi", "root", "inject_directive",
                             {"instruction": "必须补充证据"}, request_id="gov-inj")
        results = QI.apply_pending_governance(self.store, "qi")
        self.assertTrue(any(r["status"] == "applied" for r in results), results)
        root = self.qs.load("root")
        directives = root.inherit_context.get("governance_directives") or []
        self.assertTrue(any("必须补充证据" in str(x.get("instruction"))
                            for x in directives), directives)
        QI.submit_governance(self.store, "qi", "root", "prune_and_replan",
                             {"instruction": "剪枝后重拆"}, request_id="gov-prune")
        QI.apply_pending_governance(self.store, "qi")
        fresh = self.qs.load("root")
        self.assertEqual(fresh.phase, QuadPhase.MICRO_PLANNING.value)
        self.assertEqual(fresh.epoch, 1)
        self.assertTrue(QG.list_requests(self.store, "qi") == [])

    def test_escalation_routes_to_manager_and_auto_governs(self):
        from types import SimpleNamespace
        from agent_stack.flow import quad_escalation as QE
        from agent_stack.flow import quad_governance as QG
        from agent_stack.agents.manager import parse_governance_decision
        u = self.qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        u = self.qs.update("root", expected_rev=u.rev, rounds={"C1": 2})
        ctx = SimpleNamespace(store=self.qs, topics=self.store, topic="qi",
                              max_check_rounds=2)
        failed, record = QE.exhausted(
            ctx, u, label="C1", reason="C1 exhausted",
            verdict={"verdict": "reject", "reasons": ["bad"]})
        pending = QG.list_requests(self.store, "qi", status="pending")
        self.assertTrue(any(r.get("kind") == "escalation" for r in pending), pending)
        out = QG.handle_escalation(
            self.store, "qi", "root", record["escalation_id"],
            decision={"action": "inject_directive", "reason": "补证据",
                      "instruction": "先补失败路径测试"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "governance_queued")
        self.assertEqual(self.qs.load("root").phase, QuadPhase.MICRO_PLANNING.value)
        QI.apply_pending_governance(self.store, "qi")
        root = self.qs.load("root")
        self.assertTrue(any("先补失败路径测试" in str(x.get("instruction"))
                            for x in (root.inherit_context.get("governance_directives") or [])))
        self.assertEqual(parse_governance_decision(
            '{"action":"force_split","reason":"r","split":{"parts":2}}')["action"],
            "force_split")
        self.assertEqual(parse_governance_decision({"action": "bogus"})["action"], "")

    def test_governance_request_auto_polled_by_manager_and_prompt_highlight(self):
        from agent_stack.flow import quad_governance as QG
        class FakeLLM:
            def complete_json(self, prompt, **kw):
                return {"action": "inject_directive", "reason": "补测试",
                        "instruction": "必须补充失败路径回归测试"}
        QG.request_review(self.store, "qi", "root", kind="reject_limit",
                          ticket={"error_fingerprint": "fp1"}, reason="触顶",
                          request_id="reject-limit-test")
        results = QG.poll_pending_requests(self.store, topic="qi",
                                           llm=FakeLLM(), limit=2)
        self.assertTrue(results and results[0].get("status") == "governance_queued",
                        results)
        QI.apply_pending_governance(self.store, "qi")
        root = self.qs.load("root")
        directives = root.inherit_context.get("governance_directives") or []
        self.assertTrue(any("失败路径回归测试" in str(x.get("instruction"))
                            for x in directives), directives)
        # 治理硬约束必须在 Prompt 中独立高亮呈现，而不是埋在 JSON 里。
        highlighted = QR._governance_text(root)
        self.assertIn("治理硬约束", highlighted)
        self.assertIn("失败路径回归测试", highlighted)
        reqs = QG.list_requests(self.store, "qi")
        self.assertEqual(reqs[0]["status"], "handled")

    def test_governance_manager_unavailable_keeps_request_pending(self):
        from unittest.mock import patch
        from agent_stack.flow import quad_governance as QG
        QG.request_review(self.store, "qi", "root", kind="reject_limit",
                          ticket={"error_fingerprint": "fp2"}, reason="触顶",
                          request_id="reject-limit-retry")
        with patch("agent_stack.agents.manager.Manager.propose_governance",
                   side_effect=RuntimeError("上游暂不可用")):
            out = QG.poll_pending_requests(self.store, topic="qi", limit=2)
        self.assertTrue(out and out[0].get("status") == "manager_unavailable",
                        out)
        reqs = {r["request_id"]: r for r in QG.list_requests(self.store, "qi")}
        self.assertEqual(reqs["reject-limit-retry"]["status"], "pending",
                         reqs["reject-limit-retry"])

        class FakeLLM:
            def complete_json(self, prompt, **kw):
                return {"action": "inject_directive", "reason": "重试成功",
                        "instruction": "补回归测试"}
        out2 = QG.poll_pending_requests(self.store, topic="qi",
                                        llm=FakeLLM(), limit=2)
        self.assertTrue(out2 and out2[0].get("status") == "governance_queued",
                        out2)
        reqs = {r["request_id"]: r for r in QG.list_requests(self.store, "qi")}
        self.assertEqual(reqs["reject-limit-retry"]["status"], "handled")

    def test_contracts_cr_incompatible_is_rejected_by_deterministic_gate(self):
        from agent_stack.flow import quad_contracts as QC
        made = self.qs.create_children("root", [
            {"unit_id": "a", "name": "a", "goal": "A"},
            {"unit_id": "b", "name": "b", "goal": "B"},
        ])
        decision = {"contracts": [{
            "provider_id": "a", "consumer_id": "b", "interface_name": "api",
            "interface": {"name": "api", "params": [], "returns": "string"},
        }]}
        specs = [{"name": "a", "unit_id": "a"}, {"name": "b", "unit_id": "b"}]
        QC.finalize_contracts(self.qs, "root", decision, specs, made)
        cr = QC.submit_contract_cr(self.qs, "a", {
            "provider_id": "a", "consumer_id": "b", "interface_name": "api",
            "base_version": 1, "reason": "改坏返回类型",
            "diff": {"set": {"interface": {
                "name": "api", "params": [], "returns": "bogus_type"}}},
            "cr_id": "cr-bad"})
        for uid in cr["affected_units"]:
            self.qs.record_cr_review("root", "cr-bad", uid, "approve", "ok")
        out = QC.process_contract_crs(self.qs, "root")
        self.assertTrue(out)
        bad = self.qs.list_contract_crs("root")[0]
        self.assertEqual(bad["status"], "reviewing")
        self.assertTrue(bad.get("compatibility_violations"), bad)
        self.assertEqual(self.qs.read_contract_bundle("root")["version"], 1)
        self.assertEqual(self.qs.load("a").epoch, 0)

    def test_contracts_cr_bump_refreshes_only_bound_branch_and_early_publish(self):
        from agent_stack.flow import quad_contracts as QC
        made = self.qs.create_children("root", [
            {"unit_id": "a", "name": "a", "goal": "A"},
            {"unit_id": "b", "name": "b", "goal": "B"},
            {"unit_id": "c", "name": "c", "goal": "C"},
        ])
        decision = {
            "contracts": [{"provider_id": "a", "consumer_id": "b",
                           "interface_name": "api"}],
        }
        specs = [
            {"name": "a", "unit_id": "a", "exports": [{"key": "api"}]},
            {"name": "b", "unit_id": "b",
             "consume_exports": [{"from": "a", "key": "api"}]},
            {"name": "c", "unit_id": "c"},
        ]
        QC.finalize_contracts(self.qs, "root", decision, specs, made)
        bundle = self.qs.read_contract_bundle("root")
        self.assertEqual(bundle["version"], 1)
        b = self.qs.load("b")
        self.assertEqual(b.inherit_context["export_deps"],
                         [{"from": "a", "key": "api"}])
        cr = QC.submit_contract_cr(self.qs, "a", {
            "provider_id": "a", "consumer_id": "b", "interface_name": "api",
            "base_version": 1, "reason": "补充字段",
            "diff": {"set": {"fields": ["x"]}}, "cr_id": "cr-1"})
        self.assertEqual(cr["status"], "reviewing")
        for uid in cr["affected_units"]:
            self.qs.record_cr_review("root", "cr-1", uid, "approve", "ok")
        resolved = QC.process_contract_crs(self.qs, "root")
        self.assertTrue(any(r.get("status") == "applied" for r in resolved), resolved)
        self.assertEqual(self.qs.read_contract_bundle("root")["version"], 2)
        self.assertEqual(self.qs.load("a").epoch, 1)
        self.assertEqual(self.qs.load("b").epoch, 1)
        self.assertEqual(self.qs.load("c").epoch, 0)
        self.qs.publish_export("a", "api", {"ok": True}, consumer_ids=["b"])
        self.assertIsNotNone(QC.export_dep_satisfied(self.qs, self.qs.load("b"), "a"))
        self.assertIsNotNone(self.qs.export_ready("a", "api", "b"))
        export_file = (self.store.dir("qi") / "nodes" / "root" / "contracts"
                       / "exports" / "api" / "export.json")
        self.assertTrue(export_file.is_file(), export_file)


if __name__ == "__main__":
    unittest.main(verbosity=1)
