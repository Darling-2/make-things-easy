#!/usr/bin/env python3
"""能力账本聚合报告：六账本聚合/无数据标注/采纳率/趋势。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow.capability_report import (
    build_report, collect_topic, render_report)


def _recon(**kw):
    row = {"record_kind": "reconciliation", "shape": "fanout",
           "outcome": "completed", "predicted_net": 0.2,
           "predicted_score": 0.8,
           "predicted_evidence_coverage": 0.9,
           "estimate_ratio": 1.1, "actual_tokens": 1000,
           "rework_rounds": 0}
    row.update(kw)
    return row


class CapabilityReportTests(unittest.TestCase):
    def test_empty_topics_no_fabrication(self):
        report = build_report([])
        self.assertEqual(report["attempt_rows"], 0)
        self.assertEqual(report["reconciliation"]["total"], 0)
        self.assertIsNone(report["recovery"]["adoption_rate"])
        self.assertIsNone(report["cost_trend"]["latest"])
        text = render_report(report)
        self.assertIn("无对账记录", text)
        self.assertIn("无收敛状态变化记录", text)

    def test_aggregation_sections(self):
        attempts = [_recon(), _recon(outcome="failed",
                                      actual_tokens=500),
                    {"verify_tier": "high", "rework": True,
                     "verdict": "reject"},
                    {"verify_tier": "high", "rework": False,
                     "verdict": "pass"},
                    {"verify_tier": "low", "verdict": "pass"}]
        partials = [{"failed": [
            {"unit_id": "a", "disposition": "degraded",
             "recovery_recommendation": {"path": "degrade"}},
            {"unit_id": "b", "disposition": "pruned",
             "recovery_recommendation": {"path": "degrade"},
             "recovery_override": {"path": "degrade"}},
            {"unit_id": "c", "disposition": "",
             "recovery_recommendation": {"path": "retry_replace"}},
            {"unit_id": "d", "disposition": "degraded"}]}]
        events = [{"event": "unit.budget.convergence",
                   "ts": "2026-12-22 10:00", "from": "normal",
                   "to": "watch", "ratio": 0.72},
                  {"event": "other", "ts": "2026-12-22 09:00"}]
        report = build_report([{"topic_dir": "t", "attempts": attempts,
                                "partials": partials,
                                "events": events}])
        self.assertEqual(report["reconciliation"]["total"], 2)
        self.assertEqual(
            report["decomposition"]["by_evidence_coverage"]
            ["high>=0.8"]["n"], 2)
        self.assertEqual(report["verify_tier"]["high"]["n"], 2)
        self.assertEqual(report["verify_tier"]["high"]["rework_rate"],
                         0.5)
        recov = report["recovery"]
        self.assertEqual((recov["adopted"], recov["overridden"],
                          recov["pending"],
                          recov["no_recommendation"]), (1, 1, 1, 1))
        self.assertEqual(recov["adoption_rate"], 0.5)
        self.assertEqual(len(report["convergence_history"]), 1)
        self.assertEqual(report["convergence_history"][0]["to"],
                         "watch")
        text = render_report(report)
        for needle in ("拆分预测 vs 实际", "证据覆盖分布",
                       "验证 tier 返工率", "恢复建议采纳率",
                       "收敛状态历史", "每成功成本趋势"):
            self.assertIn(needle, text)

    def test_cost_trend_window_unknown(self):
        rows = [_recon(actual_tokens=1000),
                _recon(outcome="failed", actual_tokens=0),
                _recon(actual_tokens=3000)]
        report = build_report([{"attempts": rows, "partials": [],
                                "events": []}])
        trend = report["cost_trend"]
        self.assertEqual(trend["points"][0], 1000.0)
        self.assertIsNotNone(trend["latest"])

    def test_collect_topic_reads_ledgers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "attempts.jsonl").write_text(
                json.dumps(_recon()) + "\n坏行\n", encoding="utf-8")
            node = root / "nodes" / "root"
            node.mkdir(parents=True)
            (node / "partial_delivery.json").write_text(json.dumps(
                {"failed": [{"unit_id": "x", "disposition": "",
                             "recovery_recommendation":
                             {"path": "prune"}}]}), encoding="utf-8")
            (node / "events.jsonl").write_text(json.dumps(
                {"event": "unit.budget.convergence", "ts": "t1",
                 "from": "watch", "to": "converge",
                 "ratio": 0.9}) + "\n", encoding="utf-8")
            topic = collect_topic(root)
            self.assertEqual(len(topic["attempts"]), 1)
            self.assertEqual(len(topic["partials"]), 1)
            report = build_report([topic])
            self.assertEqual(report["recovery"]["pending"], 1)
            self.assertEqual(
                report["convergence_history"][0]["to"], "converge")

    def test_collect_missing_dir_no_crash(self):
        topic = collect_topic("/nonexistent-topic-dir-xyz")
        self.assertEqual(topic["attempts"], [])
        self.assertEqual(topic["partials"], [])


if __name__ == "__main__":
    unittest.main()
