#!/usr/bin/env python3
"""F1→已完成叶子的定向返工：目标、闭包、原子性与旧证据失效。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts.unit import ControlState, QuadPhase  # noqa: E402
from agent_stack.flow import quad_rework as QR  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class TargetedReworkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="quad-targeted-")
        self.home = Path(self._tmp.name)
        self.env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.home / "topics"),
            "AGENT_STACK_LIFE_DIR": str(self.home / "life"),
        })
        self.env.start()
        self.topics = TopicStore(self.home / "topics")
        self.name = "topic"
        self.topics.create(self.name, "root goal", tag_for("human"))
        self.topics.set_phase(self.name, "running", engine_version="quad_step_v1",
                              unit_id="root", root_topic_id="root")
        self.qs = __import__("agent_stack.store.quad", fromlist=["QuadStore"]).QuadStore(
            self.topics, self.name)
        self.qs.init_root("root", "root", {})

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def unit(self, uid: str, *, parent: str | None = None,
             phase: str = QuadPhase.COMPLETED.value, depends=None,
             children=None, seq: int = 0):
        from agent_stack.contracts.unit import QuadUnit
        rec = QuadUnit(unit_id=uid, topic_id=self.name, parent_id=parent,
                       goal=uid, phase=phase, depends_on=list(depends or []),
                       children_ids=list(children or []), created_seq=seq,
                       checks={"old": {"verdict": "pass"}},
                       rounds={"E1": 2, "F1": 1},
                       inherit_context={"child_deliverables": [{"unit_id": "old"}],
                                        "keep": True})
        self.qs._write(rec)
        if phase == QuadPhase.COMPLETED.value:
            # 真实 Quad 树中父 Unit 也有自己的 C1 探索/执行计划，并在孩子
            # 完成后运行 executor；不能把容器夹具当成无计划节点。
            node = self.qs.root / uid
            node.mkdir(parents=True, exist_ok=True)
            (node / "phase1_plan.json").write_text(json.dumps({"tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": f"research-{uid}", "deliverable": "notes.md",
                 "write_set": ["notes.md"], "depends_on": [],
                 "verify_commands": []},
                {"id": "build", "kind": "executor", "purpose": "build",
                 "goal": f"fix-{uid}", "deliverable": "a.txt",
                 "write_set": ["a.txt"], "depends_on": [],
                 "verify_commands": []}]}), encoding="utf-8")
        return rec

    def tree(self):
        # root → parent → target；root 另有 done 兄弟；down 依赖 target，
        # down2 传递依赖 down；independent 与 target 无关。
        self.unit("root", phase=QuadPhase.COMPLETED.value, children=["parent", "sibling"], seq=1)
        self.unit("parent", parent="root", phase=QuadPhase.COMPLETED.value,
                  children=["target"], seq=2)
        self.unit("target", parent="parent", seq=3)
        self.unit("sibling", parent="root", seq=4)
        self.unit("branch", parent="root", children=["down"], seq=5)
        self.unit("down", parent="branch", depends=["target"], seq=6)
        self.unit("down2", parent="branch", depends=["down"], seq=7)
        self.unit("independent", parent="root", seq=7)

    def plan(self, target="target", **kw):
        return QR.build_plan(self.qs, "root", target, reason="F1 指向子产物", **kw)

    def test_target_parsing_requires_one_valid_id(self):
        self.assertEqual(QR.target_from_verdict({}), "")
        self.assertEqual(QR.target_from_verdict({"target_unit": "a"}), "a")
        self.assertEqual(QR.target_from_verdict(
            {"issues": [{"target_unit": "a"}, {"target_unit": "a"}]}), "a")
        with self.assertRaises(QR.TargetedReworkError):
            QR.target_from_verdict({"target_unit": "a",
                                    "issues": [{"target_unit": "b"}]})
        with self.assertRaises(QR.TargetedReworkError):
            QR.target_from_verdict({"target_unit": "../escape"})

    def test_plan_excludes_unrelated_units_and_includes_closure(self):
        self.tree()
        plan = self.plan()
        self.assertEqual(set(plan["affected_unit_ids"]),
                         {"target", "parent", "root", "branch", "down", "down2"})
        self.assertEqual(plan["phases"]["branch"], QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(plan["phases"]["target"], QuadPhase.EXECUTING.value)
        self.assertEqual(plan["phases"]["parent"], QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(plan["phases"]["root"], QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(plan["updates"]["root"]["rounds"], {"F1": 1})
        self.assertEqual(plan["updates"]["target"]["rounds"], {})
        self.assertNotIn("child_deliverables",
                          plan["updates"]["parent"]["inherit_context"])
        self.assertIn("keep", plan["updates"]["parent"]["inherit_context"])

    def test_invalid_targets_do_not_change_any_unit(self):
        self.tree()
        before = {u.unit_id: (u.rev, u.epoch, u.phase) for u in self.qs.list()}
        cases = ["missing", "root"]
        for target in cases:
            with self.subTest(target=target), self.assertRaises(QR.TargetedReworkError):
                self.plan(target)
        failed = self.qs.load("target")
        self.qs._write(type(failed).from_dict(
            {**failed.to_dict(), "phase": QuadPhase.FAILED.value}))
        other = "other-topic"
        self.topics.create(other, "other", tag_for("human"))
        self.topics.set_phase(other, "running", engine_version="quad_step_v1",
                              unit_id="root", root_topic_id="root")
        other_qs = type(self.qs)(self.topics, other)
        other_qs.init_root("root", "other", {})
        foreign = self.qs.load("target")
        other_qs._write(type(foreign).from_dict(
            {**foreign.to_dict(), "topic_id": other}))
        with self.assertRaises(QR.TargetedReworkError):
            QR.build_plan(other_qs, "root", "target")
        retired = self.qs.load("target")
        self.qs._write(type(retired).from_dict(
            {**retired.to_dict(), "phase": QuadPhase.COMPLETED.value,
             "control_state": ControlState.RETIRED.value}))
        with self.assertRaises(QR.TargetedReworkError):
            self.plan()
        after = {u.unit_id: (u.rev, u.epoch, u.phase) for u in self.qs.list()}
        # 手工构造负向夹具本身会改 target；其余 Unit 必须不变。
        for uid in before:
            if uid != "target":
                self.assertEqual(after[uid], before[uid], uid)

    def test_active_intervention_and_superseded_target_are_rejected(self):
        self.tree()
        for field, value in (
                ("active_attempt_id", "attempt-live"),
                ("control_state", ControlState.PAUSED.value),
                ("superseded_by", "replacement-unit")):
            with self.subTest(field=field):
                target = self.qs.load("target")
                self.qs._write(type(target).from_dict({
                    **target.to_dict(), "phase": QuadPhase.COMPLETED.value,
                    "control_state": ControlState.RUNNING.value,
                    "active_attempt_id": "", "superseded_by": "",
                    field: value}))
                before = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
                with self.assertRaises(QR.TargetedReworkError):
                    self.plan()
                after = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
                self.assertEqual(before, after)

    def test_stale_cas_writes_none_and_replay_does_not_readvance(self):
        self.tree()
        plan = self.plan()
        stale = self.qs.load("down2")
        self.qs.update("down2", expected_rev=stale.rev, goal="new work")
        before = {u.unit_id: u.rev for u in self.qs.list()}
        result = QR.apply(self.qs, {**plan, "request_id": "req-cas"})
        self.assertTrue(result["abandoned"])
        after = {u.unit_id: u.rev for u in self.qs.list()}
        self.assertEqual(before, after)

        plan = self.plan()
        request_id = "req-once"
        first = QR.apply(self.qs, {**plan, "request_id": request_id})
        self.assertTrue(first["ok"])
        once = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
        # 清理后重放同一 journal：不增加 rev/epoch，也不重复事件。
        second = QR.apply(self.qs, {**plan, "request_id": request_id})
        self.assertTrue(second["ok"])
        twice = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
        self.assertEqual(once, twice)
        events = (self.qs.root / "target" / "events.jsonl").read_text(encoding="utf-8")
        self.assertEqual(events.count('"event": "unit.rework.targeted"'), 1)
        with self.assertRaises(QR.TargetedReworkConflict):
            QR.apply(self.qs, {**plan, "request_id": request_id,
                               "reason": "同一请求不能改内容"})

    def runner_context(self, verdict, *, max_rounds=3):
        from types import SimpleNamespace
        return SimpleNamespace(
            topics=self.topics, topic=self.name, store=self.qs, root_id="root",
            max_check_rounds=max_rounds, require_independent_checker=False,
            planner_model="", checker=lambda *a, **kw: verdict,
            append_event=lambda *a, **kw: None)

    def test_f1_routes_to_target_and_respects_round_cap(self):
        from agent_stack.flow import quad_runner as RUN
        self.tree()
        # F1 的 _check 需要真实 ctx；SimpleNamespace 不足以覆盖 reserve 等，
        # 使用 QuadContext，但把模型/会话设为本测试不应调用的桩。
        from agent_stack.flow.quad_runner import QuadContext
        verdict = {"verdict": "reject", "reasons": ["child bad"],
                   "target_unit": "target",
                   "issues": [{"target_unit": "target", "what": "bad"}]}
        ctx = QuadContext(topics=self.topics, topic=self.name, root_id="root",
                          llm=lambda *a, **kw: (_ for _ in ()).throw(
                              AssertionError("F1 不应调用 planner")),
                          session=lambda *a, **kw: (_ for _ in ()).throw(
                              AssertionError("F1 不应直接执行 session")),
                          checker=lambda *a, **kw: verdict,
                          max_check_rounds=3)
        root = self.qs.load("root")
        action, why = RUN._final_review(ctx, root)
        self.assertEqual(action, "stay", why)
        self.assertEqual(self.qs.load("target").phase, QuadPhase.EXECUTING.value)
        self.assertEqual(self.qs.load("sibling").epoch, 0)
        self.assertEqual(self.qs.load("sibling").rev, 0)
        events = (self.qs.root / "target" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.rework.targeted", events)
        self.assertIn('"affected_unit_ids"', events)
        from agent_stack.apps import console as CONSOLE
        detail = CONSOLE.quad_unit_detail(self.topics, self.name, "target")
        targeted = [e for e in detail["events"]
                    if e.get("event") == "unit.rework.targeted"]
        self.assertEqual(len(targeted), 1)
        self.assertEqual(targeted[0]["target_unit"], "target")
        self.assertIn("down", targeted[0]["affected_unit_ids"])
        self.assertEqual(CONSOLE.EVENT_TITLES["unit.rework.targeted"],
                         "F1 定向重开子 Unit")
        self.assertIn("target_unit=target", CONSOLE._event_detail(targeted[0]))

        # 上限场景：独立新树，F1 rounds 已达上限，不得再重开。
        other = "cap-topic"
        self.topics.create(other, "cap", tag_for("human"))
        self.topics.set_phase(other, "running", engine_version="quad_step_v1",
                              unit_id="root", root_topic_id="root")
        qs2 = type(self.qs)(self.topics, other)
        qs2.init_root("root", "cap", {})
        for uid, parent, seq in (("root", None, 1), ("target", "root", 2)):
            rec = self.unit(uid, parent=parent, seq=seq)
            d = rec.to_dict()
            d["topic_id"] = other
            qs2._write(type(rec).from_dict(d))
        root2 = qs2.load("root")
        qs2._write(type(root2).from_dict({
            **root2.to_dict(), "phase": QuadPhase.MACRO_PLANNING.value,
            "rounds": {"F1": 3}, "children_ids": ["target"]}))
        ctx2 = QuadContext(topics=self.topics, topic=other, root_id="root",
                           llm=ctx.llm, session=ctx.session,
                           checker=lambda *a, **kw: {
                               **verdict, "reasons": ["different cap reason"]},
                           max_check_rounds=3)
        before = qs2.load("target").rev
        action, why = RUN._final_review(ctx2, qs2.load("root"))
        self.assertEqual(action, "abort", why)
        self.assertEqual(qs2.load("target").rev, before)
        self.assertEqual(qs2.load("root").phase, QuadPhase.FAILED.value)

    def test_reopened_executor_is_ready_while_unaffected_stays_completed(self):
        from agent_stack.flow.unit_tasks import ready_wave
        self.tree()
        target_node = self.qs.root / "target"
        (target_node / "phase1_plan.json").write_text(json.dumps({"tasks": [
            {"id": "research", "kind": "explorer", "purpose": "discover",
             "goal": "research", "deliverable": "notes.md",
             "write_set": ["notes.md"], "depends_on": [], "verify_commands": []},
            {"id": "build", "kind": "executor", "purpose": "build",
             "goal": "fix", "deliverable": "a.txt", "write_set": ["a.txt"],
             "depends_on": [], "verify_commands": []}]}), encoding="utf-8")
        (target_node / "task_runs.json").write_text(json.dumps({"tasks": {
            "research": {"status": "completed", "commit": "old"},
            "build": {"status": "completed", "commit": "old"}}}), encoding="utf-8")
        plan = self.plan()
        QR.apply(self.qs, {**plan, "request_id": "req-ready"})
        runs = json.loads((target_node / "task_runs.json").read_text(encoding="utf-8"))
        completed = {tid for tid, row in runs["tasks"].items()
                     if row.get("status") == "completed"}
        tasks = json.loads((target_node / "phase1_plan.json").read_text())["tasks"]
        wave = ready_wave(tasks, kind="executor", completed=completed,
                          parallel_enabled=False, max_parallel=1)
        self.assertEqual([t["id"] for t in wave], ["build"])
        # 模拟本轮执行成功；再次调用 ready_wave 时不应重复执行。
        runs["tasks"]["build"]["status"] = "completed"
        completed = {"build"}
        self.assertEqual(ready_wave(tasks, kind="executor", completed=completed,
                                    parallel_enabled=False, max_parallel=1), [])
        down_runs = self.qs.root / "down" / "task_runs.json"
        if down_runs.exists():
            rows = json.loads(down_runs.read_text(encoding="utf-8")).get("tasks", {})
            self.assertTrue(all(row.get("status") != "completed"
                                for row in rows.values() if isinstance(row, dict)))

    def test_downstream_container_waits_for_child_reintegration(self):
        from agent_stack.flow import quad_runner as RUN
        self.tree()
        # down 是依赖 target 的下游，同时也是一个已完成容器。它的孩子没有
        # 被重开，但 down 自己的旧子交付摘要同样不能带进新一轮执行。
        child = self.unit("down-child", parent="down", seq=8)
        down = self.qs.load("down")
        self.qs._write(type(down).from_dict(
            {**down.to_dict(), "children_ids": [child.unit_id]}))
        old_child_file = self.qs.root / "down" / "child_deliverables.json"
        old_child_file.write_text('{"children": [{"unit_id": "old"}]}',
                                  encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan["phases"]["down"],
                         QuadPhase.WAITING_CHILDREN.value)
        QR.apply(self.qs, {**plan, "request_id": "req-down-container"})
        down = self.qs.load("down")
        self.assertEqual(down.phase, QuadPhase.WAITING_CHILDREN.value)
        self.assertNotIn("child_deliverables", down.inherit_context)
        self.assertFalse(old_child_file.exists())
        self.assertIn("target", down.blocked_by)
        self.assertNotIn("down-child", down.blocked_by)

        # target 修复完成后，down 的未完成依赖与孩子均已满足；此时必须先
        # 经过 _waiting_children 重建子交付，而不是直接执行旧上下文。
        target = self.qs.load("target")
        self.qs._write(type(target).from_dict(
            {**target.to_dict(), "phase": QuadPhase.COMPLETED.value}))
        ctx = self.runner_context({})
        RUN._refresh_schedule(ctx)
        self.assertEqual(self.qs.load("down").blocked_by, [])
        action, why = RUN._waiting_children(ctx, self.qs.load("down"))
        self.assertEqual(action, "advance", why)
        down = self.qs.load("down")
        self.assertEqual(down.phase, QuadPhase.EXECUTING.value)
        self.assertEqual(down.inherit_context["child_deliverables_count"], 1)
        self.assertIn("down-child", json.dumps(
            down.inherit_context["child_deliverables"], ensure_ascii=False))

    def test_scheduler_unblocks_only_target_until_new_completion(self):
        from agent_stack.flow import quad_runner as RUN
        self.tree()
        plan = self.plan()
        QR.apply(self.qs, {**plan, "request_id": "req-schedule"})
        ctx = self.runner_context({})
        RUN._refresh_schedule(ctx)
        states = {u.unit_id: (u.schedule_state, list(u.blocked_by))
                  for u in self.qs.list()}
        self.assertEqual(states["target"][0], "ready", states)
        self.assertIn("target", states["parent"][1])
        self.assertIn("parent", states["root"][1])
        self.assertIn("target", states["down"][1])
        self.assertIn("down", states["down2"][1])
        self.assertIn("down", states["branch"][1])
        self.assertEqual(self.qs.load("sibling").phase, QuadPhase.COMPLETED.value)
        self.assertEqual(self.qs.load("sibling").epoch, 0)
        self.assertEqual(states["sibling"][1], [])
        # 目标尚未 COMPLETED 前，任何下游都不能进入 ready。
        self.assertNotEqual(states["down"][0], "ready")
        self.assertNotEqual(states["down2"][0], "ready")

    def test_real_execution_loop_reruns_target_and_invalidated_downstream(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from agent_stack.flow import quad_runner as RUN

        self.tree()
        for uid in ("target", "down"):
            node = self.qs.root / uid
            (node / "phase1_plan.json").write_text(json.dumps({"tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": f"research-{uid}", "deliverable": "notes.md",
                 "write_set": ["notes.md"], "depends_on": [],
                 "verify_commands": []},
                {"id": "build", "kind": "executor", "purpose": "build",
                 "goal": f"fix-{uid}", "deliverable": "a.txt",
                 "write_set": ["a.txt"], "depends_on": [],
                 "verify_commands": []}]}), encoding="utf-8")
            (node / "task_runs.json").write_text(json.dumps({"tasks": {
                "research": {"status": "completed", "commit": "old"},
                "build": {"status": "completed", "commit": "old"}}}),
                encoding="utf-8")
        plan = self.plan()
        QR.apply(self.qs, {**plan, "request_id": "req-real-exec"})
        ctx = __import__(
            "agent_stack.flow.quad_runner", fromlist=["QuadContext"]).QuadContext(
                topics=self.topics, topic=self.name, root_id="root",
                llm=lambda *a, **kw: {}, session=lambda *a, **kw: (0, ""),
                checker=lambda *a, **kw: {"verdict": "pass"},
                max_check_rounds=3)
        calls = []

        def fake_task(_ctx, unit, role, task, _base, _feedback, _wt, **_kw):
            calls.append((unit.unit_id, task["id"]))
            return {"verify_ok": True, "committed": True, "model": "test",
                    "commit": "new", "verify": "ok"}

        from agent_stack.flow import workspace as WS
        from agent_stack.runtime import capacity as CAP
        from agent_stack.ports import exec as PEXEC
        with patch.object(RUN, "_ensure_worktree", return_value=self.home), \
                patch.object(WS, "project_write_lock", return_value=nullcontext()), \
                patch.object(WS, "project_snapshot_lock", return_value=nullcontext()), \
                patch.object(CAP, "session_budget", return_value=1), \
                patch.object(CAP, "active_sessions", return_value=0), \
                patch.object(CAP, "wave_target", return_value=(1, "")), \
                patch.object(CAP, "priority_scope", return_value=nullcontext()), \
                patch.object(RUN, "_run_shared_task", side_effect=fake_task), \
                patch.object(RUN, "_check", return_value=({"verdict": "pass"}, True, False)), \
                patch.object(PEXEC, "run", return_value=SimpleNamespace(
                    stdout="", returncode=0)):
            action, _why = RUN._explore_or_execute(
                ctx, self.qs.load("target"))
            self.assertEqual(action, "advance")
            # 模拟目标修复完成后，下游依赖已满足；其旧 completed 同样失效。
            down = self.qs.load("down")
            action, _why = RUN._explore_or_execute(ctx, down)
            self.assertEqual(action, "advance")
        self.assertEqual(calls, [("target", "build"), ("down", "build")])
        for uid in ("target", "down"):
            runs = json.loads((self.qs.root / uid / "task_runs.json")
                              .read_text(encoding="utf-8"))
            self.assertEqual(runs["tasks"]["build"]["status"], "completed")
            self.assertEqual(runs["tasks"]["build"]["commit"], "new")

    def test_reject_child_strict_direct_and_deep_cascade(self):
        self.tree()
        # 跨层穿透物理禁止：root 不能直接打回孙子 target。
        with self.assertRaises(QR.TargetedReworkError):
            QR.reject_child(self.qs, "root", "target",
                            {"reason": "cross-layer", "defects": []})
        # 深层目标由 root 打回直接子 parent，逐层传导到 target。
        out = QR.reject_child(
            self.qs, "root", "parent",
            {"target_unit": "target", "reason": "deep defect",
             "defects": [{"where": "a.txt", "what": "bad", "fix": "fix"}]},
            request_id="req-deep")
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.qs.load("target").phase, QuadPhase.EXECUTING.value)
        self.assertEqual(self.qs.load("parent").phase,
                         QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(self.qs.load("root").phase,
                         QuadPhase.WAITING_CHILDREN.value)
        self.assertEqual(self.qs.load("sibling").phase, QuadPhase.COMPLETED.value)
        self.assertEqual(self.qs.load("sibling").epoch, 0)
        journal = json.loads(QR._journal_path(self.qs, "req-deep").read_text())
        self.assertEqual(len(journal["reject_chain"]), 2)
        self.assertEqual(journal["reject_chain"][0],
                         {"parent_id": "root", "child_id": "parent"})
        self.assertEqual(journal["reject_chain"][1],
                         {"parent_id": "parent", "child_id": "target"})
        ticket = journal.get("ticket") or {}
        self.assertIn("error_fingerprint", ticket)
        self.assertIn("failure_logs", ticket)
        self.assertIn("unmet_goals", ticket)

    def test_reject_child_bounded_loop_escalates_to_manager(self):
        self.tree()
        ticket = {"reason": "same failure", "defects": [{"what": "bad"}]}
        first = QR.reject_child(self.qs, "parent", "target", ticket)
        self.assertTrue(first["ok"], first)
        # 模拟新一轮交付完成：受影响闭包都回到 COMPLETED 后再次打回。
        for unit in self.qs.list():
            if unit.phase != QuadPhase.COMPLETED.value:
                self.qs._write(type(unit).from_dict(
                    {**unit.to_dict(), "phase": QuadPhase.COMPLETED.value}))
        # 连续两次相同错误指纹即触顶：软挂起分支并上报 Topic Manager。
        second = QR.reject_child(self.qs, "parent", "target", ticket)
        self.assertFalse(second["ok"])
        self.assertTrue(second["escalated"])
        self.assertIn("连续相同错误指纹", second["reason"])
        from agent_stack.flow import quad_governance as QG
        pending = QG.list_requests(self.topics, self.name, status="pending")
        self.assertTrue(any(r.get("kind") == "reject_limit" for r in pending),
                        pending)

    def test_f1_rejects_direct_child_and_soft_lands_on_same_fingerprint(self):
        from agent_stack.flow import quad_runner as RUN
        from agent_stack.flow.quad_runner import QuadContext
        self.tree()
        verdict = {"verdict": "reject", "reasons": ["sibling bad"],
                   "target_unit": "sibling",
                   "issues": [{"target_unit": "sibling", "what": "bad"}]}
        ctx = QuadContext(topics=self.topics, topic=self.name, root_id="root",
                          llm=lambda *a, **kw: {},
                          session=lambda *a, **kw: (0, ""),
                          checker=lambda *a, **kw: verdict,
                          max_check_rounds=5)
        action, why = RUN._final_review(ctx, self.qs.load("root"))
        self.assertEqual(action, "stay", why)
        self.assertEqual(self.qs.load("sibling").phase, QuadPhase.EXECUTING.value)
        self.assertEqual(self.qs.load("parent").phase, QuadPhase.COMPLETED.value)
        # 模拟修复完成但同错误再次出现：第二次相同指纹触发软着陆上报。
        for uid in ("root", "sibling"):
            unit = self.qs.load(uid)
            self.qs._write(type(unit).from_dict(
                {**unit.to_dict(), "phase": QuadPhase.COMPLETED.value}))
        action, why = RUN._final_review(ctx, self.qs.load("root"))
        self.assertEqual(action, "stay", why)
        self.assertIn("打回触顶", why)
        from agent_stack.flow import quad_governance as QG
        pending = QG.list_requests(self.topics, self.name, status="pending")
        self.assertTrue(any(r.get("kind") == "reject_limit" for r in pending),
                        pending)

    def test_legacy_units_plan_default_kind_is_invalidated(self):
        self.tree()
        node = self.qs.root / "target"
        plan = json.loads((node / "phase1_plan.json").read_text(encoding="utf-8"))
        legacy = {"units": [
            {"name": "research", "role_phase": "explorer", "goal": "research",
             "write_set": ["notes.md"]},
            {"name": "build", "goal": "fix", "write_set": ["a.txt"]},
        ]}
        (node / "phase1_plan.json").write_text(json.dumps(legacy), encoding="utf-8")
        (node / "task_runs.json").write_text(json.dumps({"tasks": {
            "research": {"status": "completed"},
            "build": {"status": "completed"}}}), encoding="utf-8")
        QR.apply(self.qs, {**self.plan(), "request_id": "req-legacy-plan"})
        rows = json.loads((node / "task_runs.json").read_text(encoding="utf-8"))
        self.assertEqual(rows["tasks"]["build"]["status"], "needs_rework")
        self.assertEqual(rows["tasks"]["research"]["status"], "completed")

    def test_stale_uncommitted_journal_is_abandoned_not_recovery_blocker(self):
        self.tree()
        plan = self.plan()
        request_id = "req-stale"
        stale = self.qs.load("down2")
        self.qs.update("down2", expected_rev=stale.rev, goal="moved")
        result = QR.apply(self.qs, {**plan, "request_id": request_id})
        self.assertTrue(result["abandoned"])
        self.assertEqual(QR.recover_pending(self.qs), [])
        self.assertEqual(self.qs.load("target").rev,
                         plan["expected_revs"]["target"])
        fresh = self.plan()
        retry = QR.apply(self.qs, {**fresh, "request_id": "req-fresh"})
        self.assertTrue(retry["ok"])
        self.assertEqual(self.qs.load("target").epoch, 1)

    def test_dependents_of_new_downstream_ancestors_are_included(self):
        self.tree()
        # consumer 依赖 branch。branch 不是直接依赖 target 的 Unit，而是
        # down 的祖先；它被补入闭包后，consumer 也必须失效。
        self.unit("consumer", parent="root", depends=["branch"], seq=9)
        plan = self.plan()
        self.assertIn("consumer", plan["affected_unit_ids"])
        QR.apply(self.qs, {**plan, "request_id": "req-ancestor-dependent"})
        consumer = self.qs.load("consumer")
        self.assertEqual(consumer.phase, QuadPhase.EXECUTING.value)
        self.assertEqual(consumer.epoch, 1)
        self.assertEqual(consumer.blocked_by, ["branch"])
        self.assertEqual(self.qs.load("sibling").epoch, 0)

    def test_downstream_without_readable_plan_is_rejected_before_cas(self):
        self.tree()
        down_node = self.qs.root / "down"
        down_node.mkdir(parents=True, exist_ok=True)
        (down_node / "phase1_plan.json").unlink(missing_ok=True)
        (down_node / "task_runs.json").write_text(json.dumps({"tasks": {
            "unknown-old-executor": {"status": "completed"}}}), encoding="utf-8")
        before = {u.unit_id: u.rev for u in self.qs.list()}
        with self.assertRaises(QR.TargetedReworkError):
            self.plan()
        after = {u.unit_id: u.rev for u in self.qs.list()}
        self.assertEqual(before, after)
        rows = json.loads((down_node / "task_runs.json").read_text(encoding="utf-8"))
        self.assertEqual(rows["tasks"]["unknown-old-executor"]["status"],
                         "completed")

    def test_ancestor_without_executor_plan_is_rejected_before_cas(self):
        self.tree()
        (self.qs.root / "parent" / "phase1_plan.json").unlink()
        before = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
        with self.assertRaisesRegex(QR.TargetedReworkError, "C1 计划不可用"):
            self.plan()
        after = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
        self.assertEqual(before, after)

    def test_f1_material_reads_only_current_epoch_manifest(self):
        from agent_stack.flow import quad_runner as RUN
        from agent_stack.flow.quad_runner import QuadContext
        self.tree()
        old_agg = self.qs.root / "target" / "phase3_aggregated"
        old_agg.mkdir(parents=True)
        (old_agg / "manifest.json").write_text(
            '{"files": [{"path": "old-epoch.txt"}]}', encoding="utf-8")
        plan = self.plan()
        QR.apply(self.qs, {**plan, "request_id": "req-f1-material"})
        agg = self.qs.root / "target" / "phase3_aggregated"
        agg.mkdir(parents=True)
        body = b"new epoch artifact\n"
        (agg / "new-epoch.txt").write_bytes(body)
        (agg / "manifest.json").write_text(json.dumps({"files": [{
            "path": "new-epoch.txt", "bytes": len(body),
            "sha256": __import__("hashlib").sha256(body).hexdigest()}]}),
            encoding="utf-8")
        (self.qs.root / "root" / "phase3_aggregated").mkdir(parents=True)
        (self.qs.root / "root" / "phase3_aggregated" / "report.md").write_text(
            "new root report", encoding="utf-8")
        materials = []
        ctx = QuadContext(topics=self.topics, topic=self.name, root_id="root",
                          llm=lambda *a, **kw: {}, session=lambda *a, **kw: (0, ""),
                          checker=lambda material, **kw: materials.append(material)
                          or {"verdict": "pass"}, max_check_rounds=3)
        action, why = RUN._final_review(ctx, self.qs.load("root"))
        # 无聚合证据时 checker pass 不能放行交付（fail-closed）；
        # 本用例验的是材料只读当前 epoch manifest。
        self.assertEqual(action, "stay", why)
        self.assertIn("new-epoch.txt", materials[0])
        archived = list((self.qs.root / "target" / "interventions").rglob(
            "phase3_aggregated/manifest.json"))
        self.assertTrue(archived)
        self.assertNotIn("req-f1-material/archive", materials[0])

    def test_waiting_children_reintegrates_only_new_child_manifest(self):
        from agent_stack.flow import quad_runner as RUN
        self.tree()
        parent = self.qs.load("parent")
        d = parent.to_dict()
        d.update(phase=QuadPhase.WAITING_CHILDREN.value,
                 children_ids=["target"], rev=parent.rev + 1)
        self.qs._write(type(parent).from_dict(d))
        parent = self.qs.load("parent")
        target = self.qs.load("target")
        d = target.to_dict()
        d.update(phase=QuadPhase.COMPLETED.value, rev=target.rev + 1)
        self.qs._write(type(target).from_dict(d))
        agg = self.qs.root / "target" / "phase3_aggregated"
        agg.mkdir(parents=True)
        (agg / "report.md").write_text("new child report", encoding="utf-8")
        (agg / "manifest.json").write_text(json.dumps({"files": [
            {"path": "new.txt", "bytes": 4, "sha256": "a" * 64}]}),
            encoding="utf-8")
        ctx = self.runner_context({})
        action, why = RUN._waiting_children(ctx, parent)
        self.assertEqual(action, "advance", why)
        integrated = self.qs.load("parent")
        self.assertEqual(integrated.phase, QuadPhase.EXECUTING.value)
        refs = integrated.inherit_context["child_deliverables"]
        self.assertEqual(refs[0]["unit_id"], "target")
        self.assertIn("new child report", json.dumps(refs, ensure_ascii=False))
        self.assertTrue((self.qs.root / "parent" / "child_deliverables.json").is_file())

    def test_concurrent_same_request_applies_once(self):
        import concurrent.futures
        self.tree()
        plan = self.plan()
        journal = {**plan, "request_id": "req-concurrent"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: QR.apply(self.qs, dict(journal)), range(2)))
        self.assertTrue(all(row["ok"] for row in results))
        self.assertTrue(all(self.qs.load(uid).epoch == 1
                            for uid in plan["affected_unit_ids"]))
        events = (self.qs.root / "target" / "events.jsonl").read_text(encoding="utf-8")
        self.assertEqual(events.count('"event": "unit.rework.targeted"'), 1)

    def test_interrupted_journal_recovers_without_second_epoch(self):
        self.tree()
        plan = self.plan()
        request_id = "req-crash"
        journal = {**plan, "request_id": request_id}
        QR.finalize_fingerprint(journal)
        path = QR._journal_path(self.qs, request_id)
        QR._write_journal(self.qs, journal)
        # 模拟 CAS 已提交、清理/事件尚未完成的崩溃点。
        with self.qs.escalation_control_locked(), self.qs._locked():
            QR._apply_locked(self.qs, journal, acting_attempt="")
            journal["status"] = "committed"
            QR._write_journal(self.qs, journal)
        errors = QR.recover_pending(self.qs)
        self.assertEqual(errors, [])
        once = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
        self.assertEqual(QR.recover_pending(self.qs), [])
        twice = {u.unit_id: (u.rev, u.epoch) for u in self.qs.list()}
        self.assertEqual(once, twice)
        self.assertEqual(self.qs.load("target").phase, QuadPhase.EXECUTING.value)
        self.assertFalse((self.qs.root / "target" / "checks").exists())

    def test_f1_targeted_rework_conflict_does_not_burn_round(self):
        from agent_stack.flow import quad_runner as RUN
        from agent_stack.flow.quad_runner import QuadContext
        self.tree()
        verdict = {"verdict": "reject", "reasons": ["child bad"],
                   "target_unit": "target",
                   "issues": [{"target_unit": "target", "what": "bad"}]}
        ctx = QuadContext(topics=self.topics, topic=self.name, root_id="root",
                          llm=lambda *a, **kw: {},
                          session=lambda *a, **kw: (0, ""),
                          checker=lambda *a, **kw: verdict,
                          max_check_rounds=3)
        before = int((self.qs.load("root").rounds or {}).get("F1") or 0)
        with patch.object(QR, "apply",
                          side_effect=QR.TargetedReworkConflict("并发改动")):
            action, why = RUN._final_review(ctx, self.qs.load("root"))
        self.assertEqual(action, "stay", why)
        # 冲突只是并发干扰：F1 轮次不能因此被烧掉，否则重试一次就“轮次耗尽”。
        self.assertEqual(int((self.qs.load("root").rounds or {}).get("F1") or 0), before)
        action, why = RUN._final_review(ctx, self.qs.load("root"))
        self.assertEqual(action, "stay", why)
        self.assertEqual(self.qs.load("target").phase, QuadPhase.EXECUTING.value)
        # 真正被消费（进入定向返工）时才记一轮，且与重开更新同笔 CAS。
        root = self.qs.load("root")
        self.assertEqual(int((root.rounds or {}).get("F1") or 0), before + 1)
        self.assertEqual(root.context_handoff["last_targeted_rework"],
                         "f1-" + __import__("hashlib").sha256(
                             f"{self.name}|root|{root.epoch - 1}|{root.rev - 1}|"
                             f"{before + 1}|target".encode("utf-8")
                         ).hexdigest()[:24])

    def test_committed_journal_recovers_after_new_epoch_progress(self):
        self.tree()
        plan = self.plan()
        request_id = "req-progress"
        journal = {**plan, "request_id": request_id}
        QR.finalize_fingerprint(journal)
        path = QR._journal_path(self.qs, request_id)
        QR._write_journal(self.qs, journal)
        parent_checks = self.qs.root / "parent" / "checks"
        parent_checks.mkdir(parents=True, exist_ok=True)
        (parent_checks / "stale.json").write_text("{}", encoding="utf-8")
        with self.qs.escalation_control_locked(), self.qs._locked():
            QR._apply_locked(self.qs, journal, acting_attempt="")
            journal["status"] = "committed"
            QR._write_journal(self.qs, journal)
        # 提交后崩溃窗口里新 epoch 已在 target 上继续推进并写出新工件。
        target = self.qs.load("target")
        agg = self.qs.root / "target" / "phase3_aggregated"
        agg.mkdir(parents=True, exist_ok=True)
        (agg / "new-epoch.txt").write_text("fresh work", encoding="utf-8")
        self.qs.update("target", expected_rev=target.rev, schedule_state="running")
        errors = QR.recover_pending(self.qs)
        self.assertEqual(errors, [])
        self.assertTrue((agg / "new-epoch.txt").is_file())
        self.assertEqual(self.qs.load("target").rev, target.rev + 1)
        # 未推进的 parent 仍按旧 journal 完成清理；事件只记一次；状态 done。
        self.assertFalse(parent_checks.exists())
        events = (self.qs.root / "target" / "events.jsonl").read_text(encoding="utf-8")
        self.assertEqual(events.count('"event": "unit.rework.targeted"'), 1)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved.get("status"), "done")
        self.assertEqual(QR.recover_pending(self.qs), [])

    def test_partial_commit_conflict_escalates_instead_of_abandoning_closure(self):
        from agent_stack.flow import quad_runner as RUN
        self.tree()
        plan = self.plan()
        request_id = "req-partial"
        journal = {**plan, "request_id": request_id}
        QR.finalize_fingerprint(journal)
        path = QR._journal_path(self.qs, request_id)
        QR._write_journal(self.qs, journal)
        # 模拟提交只写了部分 Unit：按 affected 的 root→parent→target 顺序，
        # 这三个已带 request 标记（rev+1/epoch+1）；剩余 Unit 之一在补写前
        # 被并发改动，无法再按原计划落盘。
        with self.qs._locked():
            for uid in ("root", "parent", "target"):
                rec = self.qs.load(uid)
                d = rec.to_dict()
                d.update(journal["updates"][uid])
                d["phase"] = journal["phases"][uid]
                d["rev"] = rec.rev + 1
                d["context_handoff"] = {**dict(rec.context_handoff or {}),
                                        "last_targeted_rework": request_id}
                self.qs._write(type(rec).from_dict(d))
        down2 = self.qs.load("down2")
        self.qs.update("down2", expected_rev=down2.rev, goal="concurrent change")

        with self.assertRaises(QR.TargetedReworkConflict) as raised:
            QR.apply(self.qs, journal)
        self.assertTrue(raised.exception.partial_commit)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotEqual(saved.get("status"), "abandoned")
        self.assertTrue(saved.get("partial_commit"))
        # 未提交的 downstream 不能被当成“本请求已完成”而跳过。
        self.assertEqual(self.qs.load("down").epoch, 0)
        self.assertEqual(self.qs.load("down2").epoch, 0)

        errors = QR.recover_pending(self.qs)
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0]["partial_commit"])
        ctx = self.runner_context({})
        action, why = RUN.step(self.name, topics=self.topics, ctx=ctx)
        self.assertEqual(action, "abort", why)
        root = self.qs.load("root")
        self.assertEqual(root.phase, QuadPhase.FAILED.value)
        self.assertIn("定向返工部分提交后无法补齐", root.failure_reason)
        escalations = self.qs.list_escalations("root")
        self.assertEqual(escalations[-1]["cause"], "targeted_rework_incomplete")
        self.assertEqual(escalations[-1]["status"], "open")
        root_events = (self.qs.root / "root" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.rework.commit_conflict", root_events)

    def test_apply_invalidates_only_affected_current_evidence(self):
        self.tree()
        target_node = self.qs.root / "target"
        agg = target_node / "phase3_aggregated"
        agg.mkdir(parents=True)
        (agg / "manifest.json").write_text('{"files": []}', encoding="utf-8")
        plan_path = target_node / "phase1_plan.json"
        plan_path.write_text(json.dumps({"tasks": [
            {"id": "e1", "kind": "executor", "purpose": "build", "goal": "fix",
             "deliverable": "a.py", "write_set": ["a.py"], "depends_on": [],
             "verify_commands": []},
            {"id": "x1", "kind": "explorer", "purpose": "discover", "goal": "research",
             "deliverable": "notes.md", "write_set": ["notes.md"], "depends_on": [],
             "verify_commands": []},
        ]}), encoding="utf-8")
        (target_node / "task_runs.json").write_text(json.dumps({"tasks": {
            "e1": {"status": "completed"}, "x1": {"status": "completed"}}}),
            encoding="utf-8")
        sibling_agg = self.qs.root / "sibling" / "phase3_aggregated"
        sibling_agg.mkdir(parents=True)
        (sibling_agg / "keep.txt").write_text("keep", encoding="utf-8")

        (self.qs.root / "parent" / "phase4_subdivision.json").write_text(
            '{"subdivide": true}', encoding="utf-8")
        plan = self.plan()
        QR.apply(self.qs, {**plan, "request_id": "req-files",
                           "defects": [{"where": "a.py", "what": "bad", "fix": "fix"}]})
        target = self.qs.load("target")
        self.assertEqual(target.phase, QuadPhase.EXECUTING.value)
        self.assertEqual(target.epoch, 1)
        self.assertFalse(agg.exists())
        runs = json.loads((target_node / "task_runs.json").read_text(encoding="utf-8"))
        self.assertEqual(runs["tasks"]["e1"]["status"], "needs_rework")
        self.assertEqual(runs["tasks"]["x1"]["status"], "completed")
        feedback = target_node / "task_feedback" / "executor-e1.json"
        self.assertTrue(feedback.is_file())
        self.assertTrue(plan_path.is_file())
        self.assertTrue((self.qs.root / "sibling" / "phase3_aggregated" / "keep.txt").is_file())
        self.assertFalse((self.qs.root / "parent" / "child_deliverables.json").exists())
        self.assertTrue(self.qs.load("parent").macro_subdivision_used)
        self.assertFalse((self.qs.root / "parent" / "phase4_subdivision.json").exists())
        archives = list((target_node / "interventions" / "req-files" / "archive").glob("*"))
        self.assertTrue(archives)


if __name__ == "__main__":
    unittest.main(verbosity=2)
