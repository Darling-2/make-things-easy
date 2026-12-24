#!/usr/bin/env python3
"""第二批 P1 纯函数：树手术（rebalance/真 prune/失衡）+ 计划评分。

负向为主：终态份额改不动、prune 不伤兄弟且依赖者报错不静默
discard、硬问题候选永不胜出、自报乐观刷不了分。
"""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import plan_scoring as PS
from agent_stack.flow import tree_surgery as TS
from agent_stack.flow.quad_decomposition import TREE_SCHEMA


def unit(uid, parent=None, phase="EXECUTING", share=None, deps=(),
         children=(), seq=0, **extra):
    row = {"unit_id": uid, "parent_id": parent, "phase": phase,
           "depends_on": list(deps), "children_ids": list(children),
           "created_seq": seq}
    if share is not None:
        row["spec"] = {"budget_share": share}
    row.update(extra)
    return row


class RebalanceTests(unittest.TestCase):
    def test_conservation_and_reserve(self):
        kids = [unit("a", "root", share=0.3), unit("b", "root", share=0.3)]
        out = TS.rebalance(unit("root"), kids, {"a": 0.5})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["shares"], {"a": 0.5, "b": 0.3})
        self.assertAlmostEqual(out["total"], 0.8)
        self.assertAlmostEqual(out["reserve"], 0.2)
        self.assertEqual(out["changed"]["a"]["from"], 0.3)

    def test_over_total_rejected_not_partially_applied(self):
        kids = [unit("a", "root", share=0.4), unit("b", "root", share=0.4)]
        out = TS.rebalance(unit("root"), kids, {"a": 0.6})
        self.assertFalse(out["ok"])
        self.assertEqual(out["shares"], {})
        self.assertTrue(any("0.85" in p for p in out["problems"]))

    def test_terminal_share_frozen(self):
        kids = [unit("a", "root", phase="COMPLETED", share=0.3),
                unit("b", "root", share=0.3)]
        out = TS.rebalance(unit("root"), kids, {"a": 0.1, "b": 0.5})
        self.assertFalse(out["ok"])
        self.assertTrue(any("冻结" in p for p in out["problems"]))
        # 终态保持原份额、只调未终态则合法
        out = TS.rebalance(unit("root"), kids, {"b": 0.5})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["frozen"], ["a"])

    def test_floor_unknown_and_bool_rejected(self):
        kids = [unit("a", "root", share=0.3), unit("b", "root", share=0.3)]
        self.assertFalse(TS.rebalance(None, kids, {"a": 0.01})["ok"])
        self.assertFalse(TS.rebalance(None, kids, {"ghost": 0.2})["ok"])
        self.assertFalse(TS.rebalance(None, kids, {"a": True})["ok"])
        self.assertFalse(TS.rebalance(None, kids, {"a": float("nan")})["ok"])


class PrunePlanTests(unittest.TestCase):
    def tree(self):
        return [
            unit("root", None, children=["a", "b", "c"], seq=0),
            unit("a", "root", children=["a1"], seq=1),
            unit("a1", "a", seq=2),
            unit("b", "root", phase="COMPLETED", seq=3),
            unit("c", "root", seq=4),
        ]

    def test_prune_only_target_subtree_siblings_untouched(self):
        out = TS.prune_plan(self.tree(), "a", reason="方向错")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["retire_ids"], ["a", "a1"])
        self.assertEqual(out["untouched_sibling_ids"], ["b", "c"])
        self.assertEqual(out["preserved_completed_ids"], ["b"])

    def test_dependent_outside_subtree_blocks_prune(self):
        rows = self.tree()
        rows[4] = unit("c", "root", deps=["a1"], seq=4)
        out = TS.prune_plan(rows, "a")
        self.assertFalse(out["ok"])
        self.assertEqual(out["dependents"], ["c"])
        self.assertEqual(out["retire_ids"], [])

    def test_root_and_missing_and_active_attempt_rejected(self):
        self.assertFalse(TS.prune_plan(self.tree(), "root")["ok"])
        self.assertFalse(TS.prune_plan(self.tree(), "ghost")["ok"])
        rows = self.tree()
        rows[2] = unit("a1", "a", seq=2, active_attempt_id="att-1")
        out = TS.prune_plan(rows, "a")
        self.assertFalse(out["ok"])
        self.assertEqual(out["active_attempt_ids"], ["a1"])


class ShareImbalanceTests(unittest.TestCase):
    def test_hungry_child_gets_headroom_and_idle_share(self):
        rows = [
            unit("a", "root", share=0.3, spent_ratio=0.9),
            unit("b", "root", share=0.3, spent_ratio=0.05),
            unit("c", "root", phase="COMPLETED", share=0.2,
                 spent_ratio=0.1),
        ]
        out = TS.share_imbalance(rows)
        self.assertTrue(out["imbalanced"], out)
        self.assertGreater(out["proposed_shares"]["a"], 0.3)
        self.assertEqual(out["proposed_shares"]["c"], 0.2)  # 终态冻结
        # 提议必须能通过 rebalance 校验
        check = TS.rebalance(unit("root"), rows, out["proposed_shares"])
        self.assertTrue(check["ok"], check)

    def test_no_imbalance_when_all_progressing(self):
        rows = [unit("a", "root", share=0.4, spent_ratio=0.5),
                unit("b", "root", share=0.4, spent_ratio=0.6)]
        out = TS.share_imbalance(rows)
        self.assertFalse(out["imbalanced"])
        self.assertEqual(out["proposed_shares"], {})

    def test_ratio_from_usage_and_parent_cap(self):
        rows = [
            unit("a", "root", share=0.25,
                 usage={"tokens_in": 90000, "tokens_out": 0},
                 parent_cap_tokens=400000),
            unit("b", "root", share=0.25, spent_ratio=0.0),
        ]
        out = TS.share_imbalance(rows)
        self.assertTrue(out["imbalanced"], out)
        self.assertEqual(out["hungry"][0]["unit_id"], "a")


def child(name, **over):
    row = {"name": name, "goal": f"完成 {name} 模块", "kind": "build",
           "deliverable": f"{name}.py", "acceptance": f"{name} 测试通过",
           "interface": f"{name} 公开接口", "depends_on": [],
           "write_set": [f"{name}.py"],
           "estimates": {"tokens": 40000}}
    row.update(over)
    return row


def decision(children, signals=None, **over):
    kids = children
    aspects = [{"id": f"a{i}", "kind": "implementation",
                "status": "covered_by_child", "owner": c["name"],
                "question": "实现什么", "evidence": ""}
               for i, c in enumerate(kids, 1)]
    aspects.append({"id": "ctx", "kind": "situation", "status": "resolved",
                    "owner": "", "question": "现状",
                    "evidence": "父级汇总已确认现状"})
    aspects.append({"id": "v", "kind": "verification",
                    "status": "covered_by_parent", "owner": "",
                    "question": "谁验收", "evidence": "父级集成验收"})
    row = {"schema": TREE_SCHEMA, "subdivide": True, "reason": "可并行拆分",
           "children": kids, "aspects": aspects,
           "signals": signals or {}}
    row.update(over)
    return row


OPTIMISTIC = {"independent_slices": 0.95, "coupling": 0.0,
              "shared_state": 0.0, "interface_clarity": 1.0,
              "context_load": 0.9, "uncertainty": 0.2,
              "verifiability": 0.9, "budget_pressure": 0.1}


class PlanScoringTests(unittest.TestCase):
    def test_hard_problem_candidate_never_wins(self):
        good = PS.score_candidate(
            decision([child("alpha"), child("beta")], OPTIMISTIC),
            {"coupling": 0.1, "shared_state": 0.1})
        bad_kids = [child("alpha"), child("beta", deliverable="",
                                          acceptance="")]
        bad = PS.score_candidate(
            decision(bad_kids, OPTIMISTIC),
            {"coupling": 0.0, "shared_state": 0.0})
        self.assertTrue(good["eligible"], good)
        self.assertFalse(bad["eligible"])
        self.assertTrue(math.isinf(bad["score"]) and bad["score"] < 0)
        out = PS.pick_winner([bad, good])
        self.assertEqual(out["winner"]["candidate_hash"],
                         good["candidate_hash"])
        self.assertEqual(PS.pick_winner([bad])["winner"], None)

    def test_grounded_coupling_beats_self_report(self):
        # 同一候选自报极乐观；接地耦合高时经济学分必须显著更低，
        # 且输给接地耦合低的同形状候选——自报刷不了分。
        cand = decision([child("alpha"), child("beta")], OPTIMISTIC)
        coupled = PS.score_candidate(
            cand, {"coupling": 0.95, "shared_state": 0.9,
                   "interface_clarity": 0.3})
        clean = PS.score_candidate(
            cand, {"coupling": 0.05, "shared_state": 0.05,
                   "interface_clarity": 0.95})
        self.assertLess(coupled["economics"]["net_value"],
                        clean["economics"]["net_value"])
        self.assertLess(coupled["score"], clean["score"])
        self.assertGreaterEqual(
            coupled["economics"]["blended_signals"]["coupling"], 0.66)

    def test_scoring_deterministic_and_hash_tiebreak(self):
        cand = decision([child("alpha"), child("beta")], OPTIMISTIC)
        first = PS.score_candidate(cand, {"coupling": 0.2}, 200000)
        second = PS.score_candidate(cand, {"coupling": 0.2}, 200000)
        self.assertEqual(first, second)
        out = PS.pick_winner([first, dict(second)])
        self.assertTrue(out["close_call"])
        self.assertEqual(out["margin"], 0.0)

    def test_overlap_critical_path_and_estimate_fit_dimensions(self):
        overlapping = PS.score_candidate(decision([
            child("alpha", write_set=["shared.py"]),
            child("beta", write_set=["shared.py"],
                  depends_on=["alpha"],
                  estimates={"tokens": 900000}),
        ], OPTIMISTIC), {"coupling": 0.2}, 100000)
        disjoint = PS.score_candidate(decision([
            child("alpha"), child("beta"),
        ], OPTIMISTIC), {"coupling": 0.2}, 100000)
        self.assertEqual(overlapping["write_overlap_rate"], 1.0)
        self.assertEqual(overlapping["critical_path_length"], 2)
        self.assertLess(overlapping["dimensions"]["estimate_fit"],
                        disjoint["dimensions"]["estimate_fit"])
        self.assertLess(overlapping["score"], disjoint["score"])

    def test_goal_uncovered_penalized(self):
        cand = decision([child("alpha"), child("beta")], OPTIMISTIC)
        out = PS.score_candidate(
            cand, {"coupling": 0.1}, parent_goal="交付 alpha.py 与 gamma.py")
        self.assertEqual(out["uncovered_goal"], ["gamma.py"])
        self.assertLess(out["dimensions"]["coverage"], 1.0)

    def test_should_generate_second_triggers(self):
        self.assertTrue(PS.should_generate_second(0.0, {})["generate"])
        self.assertTrue(PS.should_generate_second(
            0.6, {"uncertainty": 0.8})["generate"])
        self.assertTrue(PS.should_generate_second(
            0.6, {"coupling": 0.5}, children_count=4)["generate"])
        self.assertTrue(PS.should_generate_second(
            0.6, {}, rejected_once=True)["generate"])
        clear = PS.should_generate_second(
            0.6, {"uncertainty": 0.2, "coupling": 0.1}, children_count=2)
        self.assertFalse(clear["generate"])
        self.assertEqual(clear["reasons"], [])


if __name__ == "__main__":
    unittest.main()
