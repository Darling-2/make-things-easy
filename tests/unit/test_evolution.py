#!/usr/bin/env python3
"""进化账本：提案全生命周期、评分选择、结局对账、负知识。

钉住此前断掉的闭环：结局有人回写、队列不截断丢失、reject 不被
选中、冻结触碰需人批、全历史去重、战绩进入评分、对账幂等。
全程临时目录，不上网、不调模型。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import evolution as EV  # noqa: E402

DAY = 86400


def prop(pid, problem, **kw):
    base = {"id": pid, "source": "manager", "author": "manager",
            "origin_kind": "internal", "problem": problem,
            "proposal": "做点什么", "evidence": ["账本数字"],
            "expected_benefit": "少返工 3 次", "cost": "small",
            "risks": [], "theme": "verification"}
    base.update(kw)
    return base


class EvolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evo-")
        self.path = Path(self.tmp) / "ledger.jsonl"
        self.t0 = 1_700_000_000.0

    def record(self, props, now=None):
        return EV.record_proposals(props, now=now or self.t0,
                                   path=self.path)

    def test_lifecycle_and_illegal_transitions(self):
        r = self.record([prop("a", "失败模式甲重复出现")])
        self.assertEqual(len(r["added"]), 1)
        # 未立项不能直接 landed（非法转移拒绝落账）
        self.assertFalse(EV.mark_outcome("a", landed=True, path=self.path))
        self.assertTrue(EV.mark_selected("a", "topic-1", path=self.path))
        # 重复 selected 拒绝
        self.assertFalse(EV.mark_selected("a", "topic-1", path=self.path))
        self.assertTrue(EV.mark_outcome(
            "a", landed=True, outcome={"rounds_total": 5}, path=self.path))
        # 终局后重复结局拒绝（对账幂等的根基）
        self.assertFalse(EV.mark_outcome("a", landed=True, path=self.path))
        rows = EV.proposals(path=self.path)
        self.assertEqual(rows[0]["state"], "landed")
        self.assertEqual(rows[0]["outcome"]["rounds_total"], 5)

    def test_reject_is_negative_knowledge_never_selected(self):
        self.record([
            prop("rej", "外部方案乙不值得学", source="explorer",
                 origin_kind="external", reuse_mode="reject",
                 sources=[{"kind": "github", "url": "https://x/y"}]),
            prop("ok", "内部问题丙需要修复"),
        ])
        rows = {p["id"]: p for p in EV.proposals(path=self.path)}
        self.assertEqual(rows["rej"]["state"], "rejected_knowledge")
        best = EV.select_next(path=self.path, frozen=[])
        self.assertEqual(best["id"], "ok")
        mem = EV.research_memory(path=self.path)
        self.assertIn("https://x/y", mem["seen_urls"])

    def test_frozen_touch_needs_human(self):
        self.record([prop(
            "fz", "改 src/agent_stack/runtime/sandbox.py 的策略",
            proposal="直接改 src/agent_stack/runtime/sandbox.py")])
        best = EV.select_next(
            path=self.path,
            frozen=["src/agent_stack/runtime/**"])
        self.assertIsNone(best)
        s = EV.summary(path=self.path)
        self.assertTrue(s["pending_top"][0]["needs_human"])

    def test_dedup_against_full_history_and_cooldown(self):
        self.record([prop("a", "checker 分歧率过高需要收紧证据要求")])
        EV.mark_evaluation_failed("a", note="证据不足", now=self.t0, path=self.path)
        # 终局后同类问题冷却期内抑制（哪怕换个 id）
        r = self.record(
            [prop("b", "checker 分歧率过高需要收紧证据要求啊")],
            now=self.t0 + DAY)
        self.assertEqual(len(r["added"]), 0)
        self.assertTrue(r["suppressed"])
        # 冷却期满允许重访
        r2 = self.record(
            [prop("c", "checker 分歧率过高需要收紧证据要求啊")],
            now=self.t0 + 40 * DAY)
        self.assertEqual(len(r2["added"]), 1)

    def test_scoring_prefers_evidence_and_track_record(self):
        # 先给 verification 主题攒战绩：2 落地
        for i in range(2):
            self.record([prop(f"win{i}", ["沙箱逃逸路径封堵完成", "预算预留竞态修复完成"][i])],
                        now=self.t0 + i)
            EV.mark_selected(f"win{i}", f"t{i}", path=self.path)
            EV.mark_outcome(f"win{i}", landed=True, path=self.path)
        self.record([
            prop("weak", "探索者降级评估的外部想法丁", source="explorer",
                 origin_kind="external", analyzer="deterministic-fallback:X",
                 theme="benchmark", cost="large", evidence=[],
                 sources=[{"kind": "docs", "url": "https://d"}]),
            prop("strong", "内部证据充分的验证改进戊", theme="verification"),
        ], now=self.t0 + 10)
        best = EV.select_next(path=self.path, frozen=[],
                              now=self.t0 + 10)
        self.assertEqual(best["id"], "strong")
        self.assertIn("track_theme", best["score_parts"])

    def test_expire_stale(self):
        self.record([prop("old", "很久没人选的提案己")])
        expired = EV.expire_stale(now=self.t0 + 100 * DAY, path=self.path)
        self.assertEqual(expired, ["old"])
        self.assertEqual(EV.pending(path=self.path), [])

    def test_reconcile_writes_outcomes_idempotently(self):
        self.record([prop("a", "对账测试问题庚"),
                     prop("b", "对账测试问题辛完全不同")])
        EV.mark_selected("a", "topic-a", path=self.path)
        EV.mark_selected("b", "topic-b", path=self.path)

        class FakeTopic:
            def __init__(self, phase):
                self.phase = phase
                self.rounds = {"running": 3}
                self.closed_reason = "终审通过" if phase == "closed" else "失败"

        class FakeStore:
            def exists(self, name):
                return name in ("topic-a", "topic-b")

            def load(self, name):
                return FakeTopic(
                    "closed" if name == "topic-a" else "failed")

        out = EV.reconcile(FakeStore(), path=self.path)
        self.assertEqual(out["count"], 2)
        states = {p["id"]: p["state"] for p in EV.proposals(path=self.path)}
        self.assertEqual(states, {"a": "landed", "b": "failed"})
        # 第二次对账零新增（幂等，不重复记产出账）
        out2 = EV.reconcile(FakeStore(), path=self.path)
        self.assertEqual(out2["count"], 0)

    def test_risk_grade_and_fitness(self):
        self.assertEqual(EV.risk_grade(
            {"problem": "改 docs/guide.md 的说明"}, frozen=[]), "auto")
        self.assertEqual(EV.risk_grade(
            {"problem": "改 src/agent_stack/flow/autonomy.py"},
            frozen=[]), "guarded")
        # landed 未兑现验证封顶 0.6（交付≠变好，见
        # test_evolution_experiment 的 confirmed/regressed 分档）
        self.assertEqual(EV.fitness(
            {"state": "landed", "outcome": {"rounds_total": 4}}), 0.52)
        self.assertLess(EV.fitness({"state": "failed", "outcome": {}}), 0)
        self.assertIsNone(EV.fitness({"state": "expired", "outcome": {}}))

    def test_starvation_diagnostics(self):
        s = EV.summary(path=self.path)
        self.assertIn("无待选提案", s["diagnostics"]["starvation"])
        self.record([prop("a", "枯竭问题甲")])
        s = EV.summary(path=self.path)
        self.assertEqual(s["diagnostics"]["eligible_pending"], 1)
        self.assertEqual(s["diagnostics"]["starvation"], "")

    def test_exploration_bonus_and_stalled(self):
        fresh = EV.score_proposal(prop("x", "探索问题"), record={},
                                  frozen=[])
        tried = EV.score_proposal(
            prop("x", "探索问题"),
            record={"theme": {"verification": {"n": 9, "rate": 0.5}}},
            frozen=[])
        self.assertGreater(fresh["parts"]["exploration"],
                           tried["parts"]["exploration"])
        self.record([prop("s", "停滞问题乙")])
        EV.mark_selected("s", "topic-stalled", path=self.path)
        import time as _t
        s = EV.summary(now=_t.time() + 20 * 86400, path=self.path)
        self.assertEqual(len(s["diagnostics"]["stalled_in_flight"]), 1)

    def test_summary_counts(self):
        self.record([prop("a", "汇总问题壬"), prop("b", "汇总问题癸不同")])
        s = EV.summary(path=self.path)
        self.assertEqual(s["counts"]["proposed"], 2)
        self.assertEqual(len(s["pending_top"]), 2)


if __name__ == "__main__":
    unittest.main()
