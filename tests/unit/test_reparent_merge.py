#!/usr/bin/env python3
"""树手术 reparent/merge：纯计划纪律 + governance 执行接线。

负向为主：环/终态冻结/活跃 attempt/份额超限/依赖等待环/kind
冲突/非兄弟全部显式拒绝且不部分执行；正向验证改挂、子收养、
依赖改指、份额守恒与 journal 幂等。
"""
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

from agent_stack.contracts.unit import ControlState, QuadPhase
from agent_stack.flow import quad_intervention as QI
from agent_stack.flow import tree_surgery as TS
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicStore, tag_for


def row(uid, parent, share, **kw):
    base = {"unit_id": uid, "parent_id": parent, "phase": "INIT",
            "children_ids": [], "depends_on": [],
            "spec": {"budget_share": share, "kind": "build",
                     "deliverable": f"{uid}.txt",
                     "acceptance": f"{uid} 可验收",
                     "write_set": [f"{uid}.txt"]}}
    base.update(kw)
    return base


class PlanTests(unittest.TestCase):
    def tree(self):
        rows = [row("root", None, None, children_ids=["a", "b"]),
                row("a", "root", 0.4, children_ids=["a1"]),
                row("b", "root", 0.4, children_ids=["b1"]),
                row("a1", "a", 0.4), row("b1", "b", 0.4)]
        rows[0]["spec"] = {}
        return rows

    def test_reparent_ok_share_conserved(self):
        plan = TS.reparent_plan(self.tree(), "a1", "b", share=0.3)
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["old_parent_id"], "a")
        self.assertAlmostEqual(plan["new_parent_children_total"], 0.7)

    def test_reparent_cycle_and_terminal_and_active_rejected(self):
        self.assertFalse(TS.reparent_plan(self.tree(), "a", "a1")["ok"])
        rows = self.tree(); rows[3]["phase"] = "COMPLETED"
        self.assertFalse(TS.reparent_plan(rows, "a1", "b")["ok"])
        rows = self.tree(); rows[3]["active_attempt_id"] = "att-1"
        self.assertFalse(TS.reparent_plan(rows, "a1", "b")["ok"])
        self.assertFalse(TS.reparent_plan(self.tree(), "root", "b")["ok"])

    def test_reparent_share_overflow_and_dep_cycle_rejected(self):
        self.assertFalse(TS.reparent_plan(self.tree(), "a1", "b",
                                          share=0.5)["ok"])  # 0.4+0.5>0.85
        rows = self.tree(); rows[3]["depends_on"] = ["root"]
        self.assertFalse(TS.reparent_plan(rows, "a1", "b")["ok"])

    def test_merge_ok_adopts_and_redirects(self):
        rows = self.tree()
        rows.append(row("c", "root", 0.1, depends_on=["b"]))
        rows[0]["children_ids"] = ["a", "b", "c"]
        plan = TS.merge_plan(rows, "a", "b", share=0.7)
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["adopted_child_ids"], ["b1"])
        self.assertEqual(plan["redirect_dependent_ids"], ["c"])
        self.assertEqual(plan["merged_spec"]["budget_share"], 0.7)
        self.assertIn("b.txt", plan["merged_spec"]["write_set"])

    def test_merge_rejections(self):
        self.assertFalse(TS.merge_plan(self.tree(), "a", "b1")["ok"])  # 非兄弟
        self.assertTrue(TS.merge_plan(self.tree(), "a", "b")["ok"])  # 默认份额和 0.8
        rows = self.tree(); rows[2]["spec"]["kind"] = "design"
        self.assertFalse(TS.merge_plan(rows, "a", "b", share=0.8)["ok"])
        rows = self.tree(); rows[1]["depends_on"] = ["b"]
        self.assertFalse(TS.merge_plan(rows, "a", "b", share=0.8)["ok"])
        rows = self.tree(); rows[2]["phase"] = "FAILED"
        self.assertFalse(TS.merge_plan(rows, "a", "b", share=0.8)["ok"])


def child(uid, share, **kw):
    return {"unit_id": uid, "name": uid, "goal": f"做 {uid} 的事",
            "kind": "build", "deliverable": f"{uid}.txt",
            "acceptance": f"{uid} 产物可验收", "budget_share": share, **kw}


class WiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="reparent-")
        self.home = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.home / "topics"),
            "AGENT_STACK_LIFE_DIR": str(self.home / "life"),
            "AGENT_STACK_WORKTREES": str(self.home / "worktrees"),
            "AGENT_STACK_TEST": "1"})
        self._env.start()
        self.store = TopicStore(root=self.home / "topics")
        self.store.create("rp", "root goal", tag_for("human"))
        self.store.ensure_workspace("rp")
        self.store.set_phase("rp", "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        self.qs = QuadStore(self.store, "rp")
        self.qs.init_root("root", "root goal", {"root_goal": "root goal"})
        self.qs.create_children("root", [child("a", 0.4), child("b", 0.4)])
        self.qs.create_children("a", [child("a1", 0.4), child("a2", 0.4)])
        self.qs.create_children("b", [child("b1", 0.4), child("b2", 0.4)])

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_reparent_executes_and_replays(self):
        QI.submit_governance(self.store, "rp", "a", "reparent_subtree",
                             {"target_unit": "a1", "new_parent_id": "b",
                              "share": 0.05}, request_id="rp-1")
        results = QI.apply_pending_governance(self.store, "rp")
        self.assertEqual(results[0]["status"], "applied", results)
        self.assertEqual(self.qs.load("a1").parent_id, "b")
        self.assertEqual(self.qs.load("a1").spec["budget_share"], 0.05)
        self.assertNotIn("a1", self.qs.load("a").children_ids)
        self.assertIn("a1", self.qs.load("b").children_ids)
        journal = (self.store.dir("rp") / "nodes" / "a" / "surgery"
                   / "rp-1.json")
        self.assertEqual(json.loads(journal.read_text())["status"], "done")
        rev = self.qs.load("a1").rev
        self.assertEqual(QI.apply_pending_governance(self.store, "rp"), [])
        self.assertEqual(self.qs.load("a1").rev, rev)

    def test_reparent_wrong_mount_and_overflow_rejected(self):
        QI.submit_governance(self.store, "rp", "root", "reparent_subtree",
                             {"target_unit": "a1", "new_parent_id": "b"},
                             request_id="rp-wrong")
        results = QI.apply_pending_governance(self.store, "rp")
        self.assertEqual(results[0]["status"], "failed")
        self.assertEqual(self.qs.load("a1").parent_id, "a")
        QI.submit_governance(self.store, "rp", "a", "reparent_subtree",
                             {"target_unit": "a1", "new_parent_id": "b",
                              "share": 0.2}, request_id="rp-over")
        results = QI.apply_pending_governance(self.store, "rp")
        self.assertEqual(results[0]["status"], "failed")  # b 子合计 0.8+0.2
        self.assertEqual(self.qs.load("a1").parent_id, "a")

    def test_merge_executes_adopts_children(self):
        QI.submit_governance(self.store, "rp", "root", "merge_siblings",
                             {"merge_units": ["a", "b"], "share": 0.8},
                             request_id="mg-1")
        results = QI.apply_pending_governance(self.store, "rp")
        self.assertEqual(results[0]["status"], "applied", results)
        absorbed = self.qs.load("b")
        self.assertEqual(absorbed.control_state, ControlState.RETIRED.value)
        self.assertEqual(absorbed.superseded_by, "a")
        survivor = self.qs.load("a")
        self.assertEqual(survivor.spec["budget_share"], 0.8)
        self.assertEqual(survivor.spec["merged_from"], "b")
        for cid in ("b1", "b2"):
            self.assertEqual(self.qs.load(cid).parent_id, "a")
            self.assertIn(cid, survivor.children_ids)
        self.assertEqual(self.qs.load("root").children_ids, ["a"])

    def test_merge_terminal_rejected_not_partial(self):
        unit = self.qs.load("b")
        for phase in (QuadPhase.MICRO_PLANNING.value,
                      QuadPhase.EXECUTING.value,
                      QuadPhase.AGGREGATING.value,
                      QuadPhase.MACRO_PLANNING.value):
            unit = self.qs.transition("b", phase, expected_rev=unit.rev)
        self.qs.complete_unit("b", expected_rev=unit.rev)
        QI.submit_governance(self.store, "rp", "root", "merge_siblings",
                             {"merge_units": ["a", "b"], "share": 0.8},
                             request_id="mg-bad")
        results = QI.apply_pending_governance(self.store, "rp")
        self.assertEqual(results[0]["status"], "failed")
        self.assertNotEqual(self.qs.load("b").control_state,
                            ControlState.RETIRED.value)
        self.assertEqual(self.qs.load("b1").parent_id, "b")


if __name__ == "__main__":
    unittest.main()
