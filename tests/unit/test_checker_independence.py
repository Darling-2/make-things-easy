#!/usr/bin/env python3
"""checker 独立性强化：standard/full 默认跨家族、单家族降级抬阈值、
evidence_coverage 低时 pass 降级。

钉住的口径（flow/quad_runner._check）：
- standard/full 默认要求独立家族，不以环境已配置多家族为前提；
  direct 保持配置口径（require_independent_checker）。
- 仅单家族可用时显式降级：unit.checker.family_degraded 事件 +
  verdict 标注 family_degraded + confidence/evidence_coverage
  pass 阈值由 0.5 抬到 0.75。
- evidence_coverage 低于阈值（standard/full 0.5、降级时 0.75）的
  pass 降为 rework，标注 low_evidence_downgrade + reasons。
- 多家族（未降级）时无 confidence/evidence_coverage 字段（缺席/None）
  的判定不惩罚：量不到 ≠ 低；单家族降级时 fail-closed：缺数值评分
  无法核对 0.75 阈值，pass 降为 rework 并标 missing_scores_downgrade。

ctx/checker fake 的构造复用 test_quad_unit.QuadStepTests 的形态：
真 TopicStore/QuadStore 落临时目录，checker 换成记录 kwargs 的桩，
家族集合 patch _available_model_families，不依赖本机模型配置。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402


class CheckerIndependenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="checker-indep-test-")
        cls.home = Path(cls.tmp.name)
        cls.saved = {k: os.environ.get(k) for k in (
            "AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_WORKTREES", "AGENT_STACK_TEST")}
        os.environ["AGENT_STACK_HOME"] = str(cls.home)
        os.environ["AGENT_STACK_TOPICS"] = str(cls.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(cls.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(cls.home / "worktrees")
        os.environ["AGENT_STACK_TEST"] = "1"

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls.tmp.cleanup()

    def setUp(self):
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        self.QuadStore = QuadStore
        self.store = TopicStore()
        self.tag_for = tag_for
        self.seq = 0

    def _topic(self, *, mode="standard", require_independent_checker=False):
        """建一个 root Unit 并切到 MICRO_PLANNING，返回 (name, ctx 工厂)。"""
        self.seq += 1
        name = f"{self._testMethodName}-{self.seq}"
        self.store.create(name, "root", self.tag_for("human"))
        self.store.ensure_workspace(name)
        self.store.set_phase(name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        qs = self.QuadStore(self.store, name)
        qs.init_root("root", "root", {"root_goal": "root"})
        unit = qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        if mode != "standard":
            qs.update("root", expected_rev=unit.rev, execution_mode=mode)

        def make_ctx(verdict):
            seen = []

            def checker(material, **kw):
                seen.append(kw)
                return dict(verdict)

            ctx = QR.QuadContext(
                topics=self.store, topic=name, root_id="root",
                llm=lambda *a, **k: {}, session=lambda *a, **k: (0, "DONE"),
                checker=checker, max_check_rounds=3, max_units=10,
                max_depth=2,
                require_independent_checker=require_independent_checker)
            return ctx, seen

        return name, qs, make_ctx

    def _events(self, name):
        path = self.store.dir(name) / "nodes" / "root" / "events.jsonl"
        if not path.is_file():
            return []
        return [json.loads(x) for x in
                path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def _degraded_events(self, name):
        return [e for e in self._events(name)
                if e.get("event") == "unit.checker.family_degraded"]

    # ── standard 单家族：降级事件 + 高阈值 ──────────────────────
    def test_standard_single_family_degrades_and_raises_thresholds(self):
        # 配置开关关着（默认）也一样：standard 不再依赖 multi_family 才 want。
        name, qs, make_ctx = self._topic(mode="standard")
        # 0.6 过得了普通 0.5 阈值、过不了降级后的 0.75 阈值。
        ctx, seen = make_ctx({"verdict": "pass", "reasons": [],
                              "confidence": 0.6, "evidence_coverage": 0.6})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a"}):
            verdict, passed, infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertFalse(infra)
        self.assertFalse(passed)
        self.assertFalse(seen[-1]["require_independent"])
        self.assertTrue(seen[-1]["avoid_family"])
        self.assertTrue(verdict["family_degraded"])
        self.assertTrue(verdict["low_confidence_downgrade"])
        self.assertTrue(verdict["low_evidence_downgrade"])
        reasons = "；".join(verdict["reasons"])
        self.assertIn("置信度过低", reasons)
        self.assertIn("证据覆盖过低", reasons)
        self.assertIn("0.75", reasons)
        # 降级 pass 降为 rework 要烧一轮，与普通 reject 同口径。
        self.assertEqual(int(qs.load("root").rounds.get("C1") or 0), 1)
        events = self._degraded_events(name)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["families"], ["fam-a"])
        self.assertEqual(events[0]["confidence_threshold"], 0.75)
        self.assertEqual(events[0]["evidence_threshold"], 0.75)

    def test_single_family_high_scores_still_pass_but_stay_annotated(self):
        for mode in ("standard", "full"):
            with self.subTest(mode=mode):
                name, qs, make_ctx = self._topic(mode=mode)
                ctx, seen = make_ctx({"verdict": "pass", "reasons": [],
                                      "confidence": 0.8,
                                      "evidence_coverage": 0.8})
                with patch.object(QR, "_available_model_families",
                                  return_value={"fam-a"}):
                    verdict, passed, infra = QR._check(
                        ctx, qs.load("root"), "C1", "plan", "material",
                        "producer")
                self.assertTrue(passed)
                self.assertFalse(infra)
                self.assertTrue(verdict["family_degraded"])
                self.assertNotIn("low_confidence_downgrade", verdict)
                self.assertNotIn("low_evidence_downgrade", verdict)
                self.assertEqual(len(self._degraded_events(name)), 1)

    # ── 多家族：真独立，普通阈值 ────────────────────────────────
    def test_standard_multi_family_is_independent_at_base_thresholds(self):
        name, qs, make_ctx = self._topic(mode="standard")
        ctx, seen = make_ctx({"verdict": "pass", "reasons": [],
                              "confidence": 0.6, "evidence_coverage": 0.6})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a", "fam-b"}):
            verdict, passed, infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer",
                exclude_family_extra="fam-a")
        self.assertTrue(passed)
        self.assertFalse(infra)
        self.assertTrue(seen[-1]["require_independent"])
        self.assertFalse(seen[-1]["avoid_family"])
        self.assertEqual(seen[-1]["exclude_family_extra"], "fam-a")
        self.assertNotIn("family_degraded", verdict)
        self.assertEqual(self._degraded_events(name), [])

    def test_standard_unknown_families_still_requires_independent(self):
        # 家族集合为空（策略表不可读）不预先降级：仍要求独立，
        # 选不到独立裁判由 checker 层判 infra。
        name, qs, make_ctx = self._topic(mode="standard")
        ctx, seen = make_ctx({"verdict": "pass", "reasons": []})
        with patch.object(QR, "_available_model_families", return_value=set()):
            verdict, passed, _infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertTrue(passed)
        self.assertTrue(seen[-1]["require_independent"])
        self.assertFalse(seen[-1]["avoid_family"])
        self.assertNotIn("family_degraded", verdict)
        self.assertEqual(self._degraded_events(name), [])

    # ── evidence_coverage / confidence 低降级 ───────────────────
    def test_low_evidence_coverage_downgrades_pass(self):
        _name, qs, make_ctx = self._topic(mode="standard")
        ctx, _seen = make_ctx({"verdict": "pass", "reasons": ["看起来行"],
                               "confidence": 0.9, "evidence_coverage": 0.4})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a", "fam-b"}):
            verdict, passed, infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertFalse(passed)
        self.assertFalse(infra)
        self.assertTrue(verdict["low_evidence_downgrade"])
        self.assertNotIn("low_confidence_downgrade", verdict)
        self.assertEqual(verdict["reasons"][0], "看起来行")
        self.assertIn("证据覆盖过低", verdict["reasons"][-1])
        self.assertIn("0.5", verdict["reasons"][-1])

    def test_threshold_boundary_is_not_below_threshold(self):
        _name, qs, make_ctx = self._topic(mode="full")
        ctx, _seen = make_ctx({"verdict": "pass", "reasons": [],
                               "confidence": 0.5, "evidence_coverage": 0.5})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a", "fam-b"}):
            verdict, passed, _infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertTrue(passed)
        self.assertNotIn("low_confidence_downgrade", verdict)
        self.assertNotIn("low_evidence_downgrade", verdict)

    def test_low_confidence_still_downgrades_at_base_threshold(self):
        _name, qs, make_ctx = self._topic(mode="standard")
        ctx, _seen = make_ctx({"verdict": "pass", "reasons": [],
                               "confidence": 0.4, "evidence_coverage": 0.9})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a", "fam-b"}):
            verdict, passed, _infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertFalse(passed)
        self.assertTrue(verdict["low_confidence_downgrade"])
        self.assertNotIn("low_evidence_downgrade", verdict)

    # ── 缺字段：多家族不惩罚；单家族降级 fail-closed ────────────
    def test_missing_fields_not_punished_with_independent_family(self):
        for verdict_in in ({"verdict": "pass", "reasons": []},
                           {"verdict": "pass", "reasons": [],
                            "confidence": None,
                            "evidence_coverage": None}):
            with self.subTest(verdict=verdict_in):
                _name, qs, make_ctx = self._topic(mode="standard")
                ctx, _seen = make_ctx(verdict_in)
                with patch.object(QR, "_available_model_families",
                                  return_value={"fam-a", "fam-b"}):
                    verdict, passed, infra = QR._check(
                        ctx, qs.load("root"), "C1", "plan", "material",
                        "producer")
                self.assertTrue(passed)
                self.assertFalse(infra)
                self.assertNotIn("low_confidence_downgrade", verdict)
                self.assertNotIn("low_evidence_downgrade", verdict)
                self.assertNotIn("missing_scores_downgrade", verdict)

    def test_missing_scores_fail_closed_under_family_degraded(self):
        for verdict_in in ({"verdict": "pass", "reasons": []},
                           {"verdict": "pass", "reasons": [],
                            "confidence": None,
                            "evidence_coverage": None}):
            with self.subTest(verdict=verdict_in):
                _name, qs, make_ctx = self._topic(mode="standard")
                ctx, _seen = make_ctx(verdict_in)
                with patch.object(QR, "_available_model_families",
                                  return_value={"fam-a"}):
                    verdict, passed, infra = QR._check(
                        ctx, qs.load("root"), "C1", "plan", "material",
                        "producer")
                # 单家族降级下缺评分无法核对 0.75 阈值：不能默认放行。
                self.assertFalse(passed)
                self.assertFalse(infra)
                self.assertTrue(verdict["family_degraded"])
                self.assertTrue(verdict["missing_scores_downgrade"])
                reasons = "；".join(verdict["reasons"])
                self.assertIn("缺少数值评分", reasons)
                self.assertIn("0.75", reasons)

    # ── direct 保持配置口径 ─────────────────────────────────────
    def test_direct_keeps_config_semantics(self):
        # 配置关：单家族也不算降级，evidence 不加闸，confidence 沿用 0.5。
        name, qs, make_ctx = self._topic(
            mode="direct", require_independent_checker=False)
        ctx, seen = make_ctx({"verdict": "pass", "reasons": [],
                              "confidence": 0.6, "evidence_coverage": 0.1})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a"}):
            verdict, passed, _infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertTrue(passed)
        self.assertFalse(seen[-1]["require_independent"])
        self.assertNotIn("family_degraded", verdict)
        self.assertNotIn("low_evidence_downgrade", verdict)
        self.assertEqual(self._degraded_events(name), [])

        # 配置开：direct 也要求独立，单家族时同样降级抬阈值。
        name, qs, make_ctx = self._topic(
            mode="direct", require_independent_checker=True)
        ctx, seen = make_ctx({"verdict": "pass", "reasons": [],
                              "confidence": 0.9, "evidence_coverage": 0.6})
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a"}):
            verdict, passed, _infra = QR._check(
                ctx, qs.load("root"), "C1", "plan", "material", "producer")
        self.assertFalse(passed)
        self.assertFalse(seen[-1]["require_independent"])
        self.assertTrue(verdict["family_degraded"])
        self.assertTrue(verdict["low_evidence_downgrade"])
        self.assertEqual(len(self._degraded_events(name)), 1)


if __name__ == "__main__":
    unittest.main()
