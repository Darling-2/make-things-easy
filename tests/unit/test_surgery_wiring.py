#!/usr/bin/env python3
"""第三批接线：树手术 store 执行 + 份额失衡自动调剂 + 第二候选。

负向为主：份额不守恒不执行、prune 不伤兄弟/已完成产物、依赖者
阻断、epoch 过期拒绝、重放幂等、候选成本封顶、硬问题候选不胜出。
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
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.contracts.unit import ControlState, QuadPhase
from agent_stack.flow import quad_intervention as QI
from agent_stack.flow import quad_runner as QR
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicStore, tag_for


def child(uid, share, **kw):
    return {"unit_id": uid, "name": uid, "goal": f"做 {uid} 的事",
            "kind": "build", "deliverable": f"{uid}.txt",
            "acceptance": f"{uid} 产物可验收", "budget_share": share, **kw}


class SurgeryWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="surgery-")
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
        self.store.create("sw", "root goal", tag_for("human"))
        self.store.ensure_workspace("sw")
        self.store.set_phase("sw", "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        self.qs = QuadStore(self.store, "sw")
        self.qs.init_root("root", "root goal", {"root_goal": "root goal"})

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def make_children(self):
        self.qs.create_children("root", [child("c1", 0.4), child("c2", 0.4)])
        self.qs.create_children("c1", [child("g1", 0.4), child("g2", 0.4)])

    def complete(self, uid):
        unit = self.qs.load(uid)
        for phase in (QuadPhase.MICRO_PLANNING.value,
                      QuadPhase.EXECUTING.value,
                      QuadPhase.AGGREGATING.value,
                      QuadPhase.MACRO_PLANNING.value):
            unit = self.qs.transition(uid, phase, expected_rev=unit.rev)
        return self.qs.complete_unit(uid, expected_rev=unit.rev)

    def test_rebalance_executes_and_replays_idempotent(self):
        self.make_children()
        QI.submit_governance(self.store, "sw", "root", "rebalance_shares",
                             {"shares": {"c1": 0.6, "c2": 0.2}},
                             request_id="rb-1")
        results = QI.apply_pending_governance(self.store, "sw")
        self.assertEqual(results[0]["status"], "applied")
        self.assertEqual(self.qs.load("c1").spec["budget_share"], 0.6)
        self.assertEqual(self.qs.load("c2").spec["budget_share"], 0.2)
        journal = (self.store.dir("sw") / "nodes" / "root" / "surgery"
                   / "rb-1.json")
        self.assertEqual(json.loads(journal.read_text())["status"], "done")
        # 重放：同 request 已 applied，不重复执行/不改 rev
        rev = self.qs.load("c1").rev
        self.assertEqual(QI.apply_pending_governance(self.store, "sw"), [])
        self.assertEqual(self.qs.load("c1").rev, rev)

    def test_rebalance_over_total_rejected_not_partial(self):
        self.make_children()
        QI.submit_governance(self.store, "sw", "root", "rebalance_shares",
                             {"shares": {"c1": 0.7, "c2": 0.4}},
                             request_id="rb-bad")
        results = QI.apply_pending_governance(self.store, "sw")
        self.assertEqual(results[0]["status"], "failed")
        self.assertEqual(self.qs.load("c1").spec["budget_share"], 0.4)
        self.assertEqual(self.qs.load("c2").spec["budget_share"], 0.4)

    def test_prune_subtree_spares_siblings_and_completed(self):
        self.make_children()
        self.complete("c2")
        QI.submit_governance(self.store, "sw", "root", "prune_subtree",
                             {"target_unit": "c1", "reason": "路线放弃"},
                             request_id="pr-1")
        results = QI.apply_pending_governance(self.store, "sw")
        self.assertEqual(results[0]["status"], "applied", results)
        for uid in ("c1", "g1", "g2"):
            self.assertEqual(self.qs.load(uid).control_state,
                             ControlState.RETIRED.value)
        sibling = self.qs.load("c2")
        self.assertEqual(sibling.phase, QuadPhase.COMPLETED.value)
        self.assertNotEqual(sibling.control_state, ControlState.RETIRED.value)
        self.assertEqual(self.qs.load("root").children_ids, ["c2"])
        self.assertIn("c2", results[0]["result"]["preserved_completed_ids"])

    def test_prune_blocked_by_dependent(self):
        self.qs.create_children("root", [
            child("c1", 0.4),
            child("c2", 0.4, depends_on=["c1"])])
        QI.submit_governance(self.store, "sw", "root", "prune_subtree",
                             {"target_unit": "c1"}, request_id="pr-dep")
        results = QI.apply_pending_governance(self.store, "sw")
        self.assertEqual(results[0]["status"], "failed")
        self.assertIn("c2", results[0]["error"])
        self.assertNotEqual(self.qs.load("c1").control_state,
                            ControlState.RETIRED.value)
        self.assertEqual(sorted(self.qs.load("root").children_ids),
                         ["c1", "c2"])

    def test_prune_wrong_parent_rejected(self):
        self.make_children()
        QI.submit_governance(self.store, "sw", "root", "prune_subtree",
                             {"target_unit": "g1"}, request_id="pr-wrong")
        results = QI.apply_pending_governance(self.store, "sw")
        self.assertEqual(results[0]["status"], "failed")
        self.assertNotEqual(self.qs.load("g1").control_state,
                            ControlState.RETIRED.value)

    def test_surgery_epoch_expired_rejected(self):
        self.make_children()
        QI.submit_governance(self.store, "sw", "root", "rebalance_shares",
                             {"shares": {"c1": 0.6, "c2": 0.2}},
                             request_id="rb-epoch")
        root = self.qs.load("root")
        self.qs.update("root", expected_rev=root.rev, epoch=root.epoch + 1)
        results = QI.apply_pending_governance(self.store, "sw")
        self.assertEqual(results[0]["status"], "failed")
        self.assertIn("epoch", results[0]["error"])
        self.assertEqual(self.qs.load("c1").spec["budget_share"], 0.4)

    def test_auto_rebalance_on_imbalance(self):
        self.qs.create_children("root", [child("c1", 0.3), child("c2", 0.3)])
        # c1 烧掉份额信封 90%（根帽 1e6 × 份额 0.3 = 300k），c2 闲置
        c1 = self.qs.load("c1")
        self.qs.update("c1", expected_rev=c1.rev,
                       usage={"calls": 9, "tokens_in": 270000,
                              "tokens_out": 0, "active_s": 1.0})
        topic = self.store.load("sw")
        self.store.set_phase("sw", topic.phase,
                             budget={"topic_max_tokens": 1000000})
        ctx = QR.QuadContext(topics=self.store, topic="sw", root_id="root",
                             llm=lambda *a, **k: {}, session=lambda *a, **k: {},
                             checker=lambda *a, **k: {})
        children = [self.qs.load("c1"), self.qs.load("c2")]
        QR._maybe_auto_rebalance(ctx, self.qs.load("root"), children)
        self.assertGreater(self.qs.load("c1").spec["budget_share"], 0.3)
        total = (self.qs.load("c1").spec["budget_share"]
                 + self.qs.load("c2").spec["budget_share"])
        self.assertLessEqual(total, 0.85 + 1e-9)
        # 防重复：再检测不产生新治理请求
        before = len(QI.list_governance(self.store, "sw"))
        QR._maybe_auto_rebalance(ctx, self.qs.load("root"),
                                 [self.qs.load("c1"), self.qs.load("c2")])
        self.assertEqual(len(QI.list_governance(self.store, "sw")), before)

    # ---- 第二候选 ----
    def decision(self, names, coupling=0.5):
        children = []
        for name in names:
            children.append({
                "name": name, "goal": f"实现 {name} 模块功能",
                "kind": "build", "deliverable": f"{name}.py",
                "acceptance": f"{name} 测试通过", "interface": f"{name} 接口",
                "independence": "写集独立", "write_set": [f"{name}.py"],
                "depends_on": [], "estimates": {"tokens": 50000}})
        return {"schema": "decomposition_v2", "subdivide": True,
                "reason": "拆", "signals": {"coupling": coupling,
                                            "uncertainty": 0.8,
                                            "independent_slices": 0.8,
                                            "interface_clarity": 0.8,
                                            "verifiability": 0.8,
                                            "context_load": 0.8,
                                            "shared_state": 0.2},
                "aspects": [
                    {"id": "a1", "kind": "environment", "question": "环境?",
                     "status": "resolved", "evidence": "已确认环境可用"},
                    {"id": "a2", "kind": "verification", "question": "验收?",
                     "status": "covered_by_parent",
                     "evidence": "父级集成时跑全部测试验收"}],
                "children": children}

    def ctx_with_llm(self, llm, budget=None):
        if budget:
            topic = self.store.load("sw")
            self.store.set_phase("sw", topic.phase, budget=budget)
        return QR.QuadContext(topics=self.store, topic="sw", root_id="root",
                              llm=llm, session=lambda *a, **k: {},
                              checker=lambda *a, **k: {})

    def test_second_candidate_generated_scored_and_recorded(self):
        calls = []

        def fake_llm(prompt, **kw):
            calls.append(prompt)
            return self.decision(["alpha", "beta", "gamma"])

        ctx = self.ctx_with_llm(fake_llm,
                                budget={"topic_max_tokens": 10000000})
        first = self.decision(["one", "two"])
        problem = QR._split_children_problem(ctx, self.qs.load("root"), first)
        self.assertEqual(problem, "", problem)
        self.assertTrue(first["second_candidate"]["generate"], first)
        winner = QR._maybe_second_candidate(ctx, self.qs.load("root"), first)
        self.assertEqual(len(calls), 1)
        self.assertIn("形状摘要", calls[0])
        self.assertNotIn("实现 one 模块功能", calls[0])  # 防锚定
        record = json.loads((self.store.dir("sw") / "nodes" / "root"
                             / "phase4_candidates.json").read_text())
        self.assertTrue(record["generated"])
        self.assertEqual(len(record["candidates"]), 2)
        self.assertIn("candidate_cost_tokens", record)
        self.assertTrue(winner.get("children"))
        # 同 epoch+hash 重入不重烧
        QR._maybe_second_candidate(ctx, self.qs.load("root"), first)
        self.assertEqual(len(calls), 1)

    def test_second_candidate_cost_cap_skips(self):
        calls = []
        ctx = self.ctx_with_llm(
            lambda prompt, **kw: calls.append(prompt) or self.decision(["a", "b"]),
            budget={"topic_max_tokens": 100000})  # 根帽 2% = 2000 < 预估
        first = self.decision(["one", "two"])
        self.assertEqual(
            QR._split_children_problem(ctx, self.qs.load("root"), first), "")
        winner = QR._maybe_second_candidate(ctx, self.qs.load("root"), first)
        self.assertIs(winner, first)
        self.assertEqual(calls, [])
        record = json.loads((self.store.dir("sw") / "nodes" / "root"
                             / "phase4_candidates.json").read_text())
        self.assertFalse(record["generated"])
        self.assertIn("封顶", record["why"])

    def test_second_candidate_hard_problem_never_wins(self):
        bad = self.decision(["one", "one"])  # goal 重复等硬问题
        ctx = self.ctx_with_llm(lambda prompt, **kw: bad,
                                budget={"topic_max_tokens": 10000000})
        first = self.decision(["one", "two"])
        self.assertEqual(
            QR._split_children_problem(ctx, self.qs.load("root"), first), "")
        winner = QR._maybe_second_candidate(ctx, self.qs.load("root"), first)
        self.assertIs(winner, first)


if __name__ == "__main__":
    unittest.main()
