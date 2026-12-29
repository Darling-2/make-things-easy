#!/usr/bin/env python3
"""进化实验契约：可证伪提案 + 落地兑现验证 + 回归触发。

钉住此前假闭环：fitness 只奖交付不奖改善、expected_benefit
自由文本从不对照指标。负向：自报假目标/假基线刷 confirmed
必须被夹住；护栏突破判 regressed；样本不足 inconclusive。
全程临时目录，不上网、不调模型。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import evolution as EV  # noqa: E402
from agent_stack.flow import evolution_experiment as EX  # noqa: E402

DAY = 86400


def metrics(success=0.8, judged=100, tpa=10000, attempts=100,
            disagreements=5, failures=None):
    return {
        "attempts": attempts,
        "checker_disagreements": disagreements,
        "failure_modes": failures or [("gate-x", 5)],
        "tokens_per_attempt": tpa,
        "window_recent": {"attempts": attempts, "judged": judged,
                          "success_rate": success,
                          "tokens_per_attempt": tpa},
        "window_prior": {"attempts": 0, "judged": 0,
                         "success_rate": None,
                         "tokens_per_attempt": None},
    }


class ExperimentTest(unittest.TestCase):
    def test_derive_uses_measured_baseline_not_self_report(self):
        prop = {"theme": "verification", "problem": "checker 分歧多",
                "expected_benefit": "少分歧",
                "experiment": {"metric": "checker_disagreement_rate",
                               "hypothesis": "分歧率下降",
                               "baseline": 0.99, "target": 0.98}}
        exp = EX.derive_experiment(prop, metrics(disagreements=10))
        # 基线以实测 10/100=0.1 为准，自报 0.99 不采信；
        # target 0.98 方向虽对但幅度荒谬（远高于基线=必达假目标）
        # 被夹回基线下方。
        self.assertEqual(exp["baseline"], 0.1)
        self.assertLess(exp["target"], 0.1)
        self.assertEqual(exp["source"], "proposed")

    def test_unknown_metric_is_not_an_experiment(self):
        self.assertIsNone(EX.normalize_experiment(
            {"metric": "vibes", "hypothesis": "感觉变好"}))
        self.assertEqual(EX.experiment_quality(
            {"experiment": {"metric": "vibes"}}), 0.0)

    def test_evaluate_confirmed_regressed_inconclusive_pending(self):
        exp = EX.derive_experiment(
            {"theme": "reliability", "problem": "成功率低",
             "expected_benefit": "成功率上升"}, metrics(success=0.8))
        self.assertEqual(exp["metric"], "success_rate")
        self.assertEqual(EX.evaluate(
            exp, metrics(success=0.9), elapsed_days=3)["verdict"],
            "pending")
        self.assertEqual(EX.evaluate(
            exp, metrics(success=0.9), elapsed_days=8)["verdict"],
            "confirmed")
        self.assertEqual(EX.evaluate(
            exp, metrics(success=0.6), elapsed_days=8)["verdict"],
            "regressed")
        self.assertEqual(EX.evaluate(
            exp, metrics(success=0.81, judged=5),
            elapsed_days=8)["verdict"], "inconclusive")
        self.assertEqual(EX.evaluate(
            exp, metrics(success=0.805), elapsed_days=8)["verdict"],
            "inconclusive")

    def test_guardrail_breach_is_regressed_even_if_metric_wins(self):
        exp = EX.derive_experiment(
            {"theme": "context-memory", "problem": "token 成本高",
             "expected_benefit": "降 token"}, metrics())
        self.assertEqual(exp["metric"], "tokens_per_attempt")
        # token 大降但成功率跌破护栏（0.8-0.05=0.75）
        ver = EX.evaluate(exp, metrics(success=0.6, tpa=5000),
                          elapsed_days=8)
        self.assertEqual(ver["verdict"], "regressed")
        self.assertTrue(ver["guardrail_breaches"])


class VerificationLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evo-exp-")
        self.path = Path(self.tmp) / "ledger.jsonl"
        self.t0 = 1_700_000_000.0

    def _landed(self, pid="a", success=0.8):
        prop = {"id": pid, "source": "manager", "author": "manager",
                "origin_kind": "internal", "problem": "成功率低需要修",
                "proposal": "修", "evidence": ["账"], "theme": "reliability",
                "expected_benefit": "成功率上升", "cost": "small",
                "risks": []}
        EV.record_proposals([prop], now=self.t0, path=self.path)
        exp = EX.derive_experiment(prop, metrics(success=success))
        EV.mark_selected(pid, "topic-1", experiment=exp,
                         now=self.t0, path=self.path)
        EV.mark_outcome(pid, landed=True,
                        outcome={"rounds_total": 2},
                        now=self.t0 + DAY, path=self.path)
        return exp

    def test_fitness_caps_unverified_and_rewards_confirmed(self):
        self._landed()
        row = EV.proposals(path=self.path)[0]
        self.assertLessEqual(EV.fitness(row), 0.6)
        out = EV.verify_landed(metrics(success=0.95),
                               now=self.t0 + 9 * DAY, path=self.path)
        self.assertEqual(out["judged"][0]["verdict"], "confirmed")
        row = EV.proposals(path=self.path)[0]
        self.assertGreater(EV.fitness(row), 0.9)
        # 终判后重复验证不刷账
        out2 = EV.verify_landed(metrics(success=0.5),
                                now=self.t0 + 20 * DAY, path=self.path)
        self.assertEqual(out2["count"], 0)

    def test_regressed_fitness_negative_and_listed(self):
        self._landed()
        out = EV.verify_landed(metrics(success=0.5),
                               now=self.t0 + 9 * DAY, path=self.path)
        self.assertEqual(len(out["regressed"]), 1)
        row = EV.proposals(path=self.path)[0]
        self.assertLess(EV.fitness(row), 0)
        rec = EV.track_record(path=self.path)
        self.assertEqual(
            rec["theme"]["reliability"]["regressed"], 1)

    def test_not_due_before_window(self):
        self._landed()
        self.assertEqual(EV.verification_due(
            now=self.t0 + 3 * DAY, path=self.path), [])
        self.assertEqual(len(EV.verification_due(
            now=self.t0 + 9 * DAY, path=self.path)), 1)

    def test_score_rewards_experiment_contract(self):
        base = {"id": "x", "source": "manager", "origin_kind": "internal",
                "problem": "问题", "proposal": "做", "evidence": ["e"],
                "expected_benefit": "收益 3", "cost": "small",
                "risks": [], "theme": "reliability"}
        with_exp = {**base, "experiment": EX.derive_experiment(
            base, metrics())}
        s0 = EV.score_proposal(base, frozen=[])
        s1 = EV.score_proposal(with_exp, frozen=[])
        self.assertGreater(s1["score"], s0["score"])
        self.assertIn("experiment", s1["parts"])


class VariantLineageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evo-var-")
        self.path = Path(self.tmp) / "ledger.jsonl"
        self.t0 = 1_700_000_000.0

    def _prop(self, pid, **kw):
        base = {"id": pid, "source": "manager", "author": "manager",
                "origin_kind": "internal",
                "problem": "checker 分歧率过高需要收紧证据要求",
                "proposal": "收紧", "evidence": ["账"],
                "expected_benefit": "少分歧", "cost": "small",
                "risks": [], "theme": "verification"}
        base.update(kw)
        return base

    def test_variant_of_failed_parent_not_suppressed_by_novelty(self):
        EV.record_proposals([self._prop("p1")], now=self.t0,
                            path=self.path)
        EV.mark_evaluation_failed("p1", note="证据不足",
                                  now=self.t0, path=self.path)
        # 原样重提（无谱系）被新颖度抑制
        r = EV.record_proposals([self._prop("p2")], now=self.t0,
                                path=self.path)
        self.assertEqual(len(r["added"]), 0)
        # 带谱系+变体说明的改进版放行
        r = EV.record_proposals([self._prop(
            "p3", parent_id="p1",
            variant_note="补分歧样本校准集，回应证据不足")],
            now=self.t0, path=self.path)
        self.assertEqual(len(r["added"]), 1)

    def test_variant_cap_per_parent(self):
        EV.record_proposals([self._prop("p1")], now=self.t0,
                            path=self.path)
        EV.mark_evaluation_failed("p1", note="不行", now=self.t0,
                                  path=self.path)
        for i in range(3):
            r = EV.record_proposals([self._prop(
                f"v{i}", parent_id="p1", variant_note=f"第{i}版修正",
                problem=f"checker 分歧率过高需要收紧证据要求 变体{i}")],
                now=self.t0, path=self.path)
            self.assertEqual(len(r["added"]), 1, r)
        r = EV.record_proposals([self._prop(
            "v3", parent_id="p1", variant_note="第四版",
            problem="checker 分歧率过高需要收紧证据要求 变体3")],
            now=self.t0, path=self.path)
        self.assertEqual(len(r["added"]), 0)


class AntiGamingParetoTest(unittest.TestCase):
    def test_evidence_text_inflation_scores_zero(self):
        base = {"id": "x", "source": "manager",
                "origin_kind": "internal", "problem": "问题",
                "proposal": "做", "expected_benefit": "收益",
                "cost": "small", "risks": [], "theme": "reliability"}
        inflated = {**base, "evidence": ["非常好", "很明显",
                                         "大家都知道", "毫无疑问"]}
        verifiable = {**base, "evidence": ["成功率 0.62（n=120）",
                                           "见 flow/evolution.py:281"]}
        s0 = EV.score_proposal(inflated, frozen=[])
        s1 = EV.score_proposal(verifiable, frozen=[])
        self.assertEqual(s0["parts"]["evidence"], 0.0)
        self.assertGreater(s1["parts"]["evidence"], 0.0)

    def test_pareto_front_keeps_cheap_safe(self):
        pend = [
            {"id": "big", "score": 2.0, "eligible": True,
             "risk_grade": "guarded"},
            {"id": "cheap", "score": 1.5, "eligible": True,
             "risk_grade": "auto"},
            {"id": "dominated", "score": 1.0, "eligible": True,
             "risk_grade": "guarded"},
        ]
        rows = [{"id": "big", "cost": "large"},
                {"id": "cheap", "cost": "small"},
                {"id": "dominated", "cost": "large"}]
        front = EV.pareto_front(pend, rows)
        self.assertIn("big", front)
        self.assertIn("cheap", front)
        self.assertNotIn("dominated", front)


class SchedulingTest(unittest.TestCase):
    """默认节律下 discover 不得饿死：backlog 感知调度。"""

    def _cfg_st(self):
        from agent_stack.flow import autonomy as A
        cfg = dict(A.DEFAULTS)
        # manager/explorer 都到期、配额都够（默认节律的常态）
        st = {"last_manager_at": "", "last_explorer_at": "",
              "manager_count_today": 0, "explorer_count_today": 0}
        return A, cfg, st

    def test_backlog_consumes_before_producing(self):
        A, cfg, st = self._cfg_st()
        # 无 backlog：manager 先（体检+校准）
        self.assertEqual(A._tick_pick_kind(cfg, st, backlog=0),
                         "manager")
        # manager 未到期 + 有 backlog：discover 先于 explorer
        from datetime import datetime
        st["last_manager_at"] = datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S")
        self.assertEqual(A._tick_pick_kind(cfg, st, backlog=1),
                         "discover")
        self.assertEqual(A._tick_pick_kind(cfg, st, backlog=0),
                         "explorer")
        # backlog 堆积：discover 甚至先于 manager 排水
        st["last_manager_at"] = ""
        self.assertEqual(A._tick_pick_kind(cfg, st, backlog=3),
                         "discover")


if __name__ == "__main__":
    unittest.main()
