#!/usr/bin/env python3
"""校准真学习：显著性、成本意识、指纹全历史去重、调后评估自动回滚。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import calibration as CAL  # noqa: E402


def rows(shape, n, ok, *, tokens=100, ts=0, topic="t"):
    return [{"shape": shape, "topic": topic, "unit_id": f"{shape}-{i}",
             "verdict": "pass" if i < ok else "rework",
             "outcome": "completed" if i < ok else "failed",
             "tokens_in": tokens, "tokens_out": 0, "ts": ts}
            for i in range(n)]


class CalibrationEvolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "calibration.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_insignificant_diff_no_tune(self):
        # 差 15 个百分点但 n=20 不显著（z<1）→ 不为噪声调阈
        out = CAL.tune(rows("solo", 20, 10) + rows("fanout", 20, 13),
                       path=self.path)
        self.assertNotIn("delegation_net_threshold", out["changes"])
        self.assertIn("不显著", out["reason"])

    def test_expensive_success_no_threshold_drop(self):
        # 拆分成功率显著更高，但每成功 token 成本 10 倍 → 不降门槛
        out = CAL.tune(rows("solo", 40, 20, tokens=100)
                       + rows("fanout", 40, 36, tokens=5000),
                       path=self.path)
        self.assertEqual(
            out["values"]["delegation_net_threshold"],
            CAL.DEFAULTS["delegation_net_threshold"])
        self.assertIn("贵出来的成功", out["reason"])

    def test_fingerprint_dedup_against_all_history(self):
        a = rows("solo", 20, 18, topic="a") + rows("fanout", 20, 8, topic="a")
        b = rows("solo", 20, 18, topic="b") + rows("fanout", 20, 8, topic="b")
        first = CAL.tune(a, path=self.path, now=1000)
        self.assertTrue(first["changed"])
        CAL.tune(b, path=self.path, now=2000)
        # 交替调用同一批证据 a：全历史去重，不再推阈值
        again = CAL.tune(a, path=self.path, now=3000)
        self.assertFalse(again["changed"])
        self.assertIn("同一账本指纹", again["reason"])

    def test_post_tune_degradation_auto_rollback(self):
        base = rows("solo", 40, 36, ts=100) + rows("fanout", 40, 16, ts=100)
        out = CAL.tune(base, path=self.path, now=1000)
        self.assertTrue(out["changed"])
        tuned_values = dict(out["values"])
        self.assertNotEqual(tuned_values, CAL.DEFAULTS)
        # 调整后新样本显著变差（成功率从基线 ~0.65 跌到 0.1）
        fresh = rows("solo", 50, 5, ts=2000, topic="new")
        out2 = CAL.tune(base + fresh, path=self.path, now=3000)
        self.assertEqual(out2["evaluation"]["verdict"], "auto_rollback")
        self.assertEqual(CAL.current(self.path), CAL.DEFAULTS)
        self.assertIsNone(CAL.status(self.path)["pending_evaluation"])

    def test_post_tune_stable_passes_evaluation(self):
        base = rows("solo", 40, 36, ts=100) + rows("fanout", 40, 16, ts=100)
        CAL.tune(base, path=self.path, now=1000)
        fresh = rows("solo", 50, 40, ts=2000, topic="new")
        out = CAL.tune(base + fresh, path=self.path, now=3000)
        self.assertEqual(out["evaluation"]["verdict"], "passed")
        self.assertNotEqual(CAL.current(self.path), CAL.DEFAULTS)


    def test_unit_outcome_labels_preferred_over_gate_verdicts(self):
        # attempt 行闸门全 pass（旧口径成功率 100%），但 Unit
        # 终态对账行显示 split 大多失败——标签必须以终态为准，
        # 不能学成"拆分大获全胜"去降委派门槛。
        attempts = rows("solo", 40, 40) + rows("fanout", 40, 40)
        recon = (
            [{"record_kind": "reconciliation", "shape": "solo",
              "outcome": "completed" if i < 36 else "failed",
              "actual_tokens": 100, "unit_id": f"s{i}"}
             for i in range(40)]
            + [{"record_kind": "reconciliation", "shape": "fanout",
                "outcome": "completed" if i < 16 else "failed",
                "actual_tokens": 100, "unit_id": f"f{i}"}
               for i in range(40)])
        out = CAL.tune(attempts + recon, path=self.path, now=1000)
        self.assertEqual(out["stats"]["solo"]["label_source"],
                         "unit_outcome")
        self.assertAlmostEqual(
            out["stats"]["split"]["success_rate"], 0.4)
        # split 终态显著劣于 solo → 门槛应升（更保守），不降
        self.assertGreater(
            out["values"]["delegation_net_threshold"],
            CAL.DEFAULTS["delegation_net_threshold"])


    def test_pending_evaluation_freezes_new_tuning(self):
        base = rows("solo", 40, 36, ts=100) + rows("fanout", 40, 16, ts=100)
        out = CAL.tune(base, path=self.path, now=1000)
        self.assertTrue(out["changed"])
        # 评估未结案（新样本不足）时再 tune：冻结，不覆盖基线
        more = base + rows("solo", 40, 36, ts=500, topic="b") \
            + rows("fanout", 40, 16, ts=500, topic="b")
        out2 = CAL.tune(more, path=self.path, now=2000)
        self.assertFalse(out2["changed"])
        self.assertIn("冻结", out2["reason"])
        self.assertIsNotNone(
            CAL.status(self.path)["pending_evaluation"])


if __name__ == "__main__":
    unittest.main()
