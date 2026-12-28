#!/usr/bin/env python3
"""第四批：预测 vs 实际对账闭环 + partial_delivery 结构化降级。

负向为主：对账重复记账被拒、汇总不双计、n<20 不调权重、
无处置/无未满足清单的失败分支 scorecard 硬拦、合法降级才放行
且状态标 degraded 不冒充 ready。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


class ReconciliationTests(unittest.TestCase):
    def test_append_dedupe_and_no_double_count(self):
        from agent_stack.flow import calibration as CAL
        from agent_stack.flow.attempt_ledger import (
            append_attempt, append_reconciliation, read_attempts, summarize)
        with tempfile.TemporaryDirectory() as td:
            row = {"unit_id": "root", "epoch": 1, "shape": "fanout",
                   "outcome": "completed", "predicted_net": 0.2,
                   "predicted_score": 0.8, "predicted_tokens": 1000,
                   "actual_tokens": 1500, "estimate_ratio": 1.5,
                   "tokens_per_success": 1500}
            self.assertTrue(append_reconciliation(td, row))
            self.assertTrue(append_reconciliation(td, row))  # 重放幂等
            append_attempt(td, {"arm": "quad_adaptive", "gate": "F1",
                                "verdict": "accept", "shape": "fanout",
                                "tokens_in": 10, "tokens_out": 5})
            rows = read_attempts(td)
            self.assertEqual(
                sum(1 for r in rows
                    if r.get("record_kind") == "reconciliation"), 1)
            # 汇总排除对账行：只计 1 条 attempt
            self.assertEqual(
                summarize(rows)["groups"]["quad_adaptive"]["n"], 1)
            summary = CAL.reconciliation_summary(rows)
            self.assertEqual(summary["total"], 1)
            self.assertFalse(summary["weights_adjustable"])
            self.assertIn("只报告不调权重", summary["note"])
            fan = summary["shapes"]["fanout"]
            self.assertEqual(fan["mean_estimate_ratio"], 1.5)
            self.assertFalse(fan["enough"])

    def test_summary_correlation_and_enough(self):
        from agent_stack.flow import calibration as CAL
        rows = []
        for i in range(24):
            ok = i % 2 == 0
            rows.append({
                "record_kind": "reconciliation", "shape": "fanout",
                "outcome": "completed" if ok else "failed",
                "predicted_score": 0.9 if ok else 0.3,
                "predicted_net": 0.3 if ok else -0.2,
                "estimate_ratio": 1.2, "actual_tokens": 1000})
        summary = CAL.reconciliation_summary(rows)
        fan = summary["shapes"]["fanout"]
        self.assertTrue(fan["enough"])
        self.assertGreater(fan["score_success_corr"], 0.9)
        self.assertEqual(fan["tokens_per_success"], 2000.0)
        self.assertTrue(summary["weights_adjustable"])


class PartialDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self._old = dict(os.environ)
        os.environ.update({
            "AGENT_STACK_HOME": str(home),
            "AGENT_STACK_TOPICS": str(home / "topics"),
            "AGENT_STACK_LIFE_DIR": str(home / "life"),
            "AGENT_STACK_WORKTREES": str(home / "worktrees"),
            "AGENT_STACK_DELIVERABLES": str(home / "deliverables"),
            "AGENT_STACK_DELIVERY_OUTBOX": str(home / "outbox"),
            "AGENT_STACK_TEST": "1"})
        from agent_stack.contracts.unit import QuadPhase
        from agent_stack.flow import task_brief as TB
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        self.store = TopicStore()
        self.store.create("t1", "目标", tag_for("human"))
        self.store.ensure_workspace("t1")
        self.store.set_phase("t1", "received",
                             engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        qs = QuadStore(self.store, "t1")
        qs.init_root("root", "目标", {"root_goal": "目标"})
        TB.ensure_brief(self.store, "t1")
        # 子 Unit：一个完成、一个失败
        qs.create_children("root", [
            {"unit_id": "c-ok", "name": "ok", "goal": "子目标ok"},
            {"unit_id": "c-bad", "name": "bad", "goal": "子目标bad"}])
        for cid, phase in (("c-ok", QuadPhase.COMPLETED.value),
                           ("c-bad", QuadPhase.FAILED.value)):
            qs.transition(cid, QuadPhase.MICRO_PLANNING.value)
            qs.transition(cid, QuadPhase.EXECUTING.value,
                          mode=QuadPhase.EXECUTING.value)
            if phase == QuadPhase.COMPLETED.value:
                qs.transition(cid, QuadPhase.AGGREGATING.value)
                qs.transition(cid, QuadPhase.MACRO_PLANNING.value)
            qs.transition(cid, phase)
        agg = self.store.dir("t1") / "nodes/root/phase3_aggregated"
        agg.mkdir(parents=True, exist_ok=True)
        artifact = b"artifact\n"
        (agg / "a.txt").write_bytes(artifact)
        (agg / "report.md").write_text(
            "# 报告\n\n## 结论\n降级完成\n\n## 交付物\n- a.txt\n\n"
            "## 验证\nok\n\n## 限制\n- c-bad 未达成\n", encoding="utf-8")
        manifest = [{"path": "a.txt", "bytes": len(artifact),
                     "sha256": hashlib.sha256(artifact).hexdigest()}]
        (agg / "evidence.json").write_text(json.dumps({
            "scope": {"task_count": 1}, "manifest": manifest,
            "task_runs": {"t": {"status": "completed",
                                "verify_ok": True}},
            "phase2": "## Verify Output\nok\n"}, ensure_ascii=False),
            encoding="utf-8")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old)
        self.tmp.cleanup()

    def _write_partial(self, entry):
        node = self.store.dir("t1") / "nodes/root"
        node.mkdir(parents=True, exist_ok=True)
        (node / "partial_delivery.json").write_text(json.dumps({
            "schema": "partial_delivery_v1", "parent_id": "root",
            "completed": ["c-ok"], "failed": [entry]},
            ensure_ascii=False), encoding="utf-8")

    def test_no_disposition_hard_blocks(self):
        from agent_stack.flow import delivery_standard as DS
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertIn("tree", card["failures"])
        self._write_partial({"unit_id": "c-bad", "disposition": "",
                             "unmet_acceptance": ["验收 X"]})
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertIn("tree", card["failures"])

    def test_degraded_without_unmet_list_blocks(self):
        from agent_stack.flow import delivery_standard as DS
        self._write_partial({"unit_id": "c-bad",
                             "disposition": "degraded",
                             "unmet_acceptance": []})
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertIn("tree", card["failures"])

    def test_degraded_with_unmet_passes_as_degraded(self):
        from agent_stack.flow import delivery_standard as DS
        self._write_partial({"unit_id": "c-bad",
                             "disposition": "degraded",
                             "unmet_acceptance": ["验收 X 未达成"]})
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertNotIn("tree", card["failures"])
        self.assertTrue(card["degraded"])
        if not card["failures"]:
            self.assertEqual(card["status"], "degraded")
        self.assertIn("降级", DS.scorecard_prompt_text(card))

    def test_tree_check_covers_unfinished_grandchildren(self):
        from agent_stack.flow import delivery_standard as DS
        from agent_stack.store.quad import QuadStore
        self._write_partial({"unit_id": "c-bad",
                             "disposition": "degraded",
                             "unmet_acceptance": ["验收 X 未达成"]})
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertNotIn("tree", card["failures"])
        qs = QuadStore(self.store, "t1")
        qs.create_children("c-ok", [{
            "unit_id": "gc1", "name": "gc1", "goal": "孙目标"}])
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertIn("tree", card["failures"])
        tree = next(c for c in card["checks"] if c["id"] == "tree")
        self.assertIn("gc1", tree["detail"])

    def test_degraded_flag_is_structured_not_text_inferred(self):
        from agent_stack.flow import delivery_standard as DS
        self._write_partial({"unit_id": "c-bad",
                             "disposition": "degraded",
                             "unmet_acceptance": ["验收 X 未达成"]})
        with patch.object(DS, "_tree_check",
                          return_value=(True, "降级交付（文案含关键字）", False)):
            card = DS.evaluate(self.store, "t1", unit_id="root")
            self.assertFalse(card["degraded"])
        with patch.object(DS, "_tree_check",
                          return_value=(True, "全部完成", True)):
            card = DS.evaluate(self.store, "t1", unit_id="root")
            self.assertTrue(card["degraded"])

    def test_partial_disposition_marker_writes_and_invalid_rejected(self):
        from agent_stack.flow import delivery_standard as DS
        from agent_stack.flow import partial_delivery as PD
        self._write_partial({"unit_id": "c-bad", "disposition": "",
                             "unmet_acceptance": ["验收 X"]})
        tasks = [{"id": "t1", "kind": "executor"}]
        output = (
            "整合完成\nPARTIAL_DISPOSITION_JSON: "
            '{"failed":[{"unit_id":"c-bad","disposition":"degraded",'
            '"unmet_acceptance":["验收 X 未达成"]}]}')
        n = PD.apply_from_outputs_safe(
            self.store, "t1", "root", "executor", tasks,
            {"t1": {"status": "completed", "output": output}})
        self.assertEqual(n, 1)
        rec = json.loads((self.store.dir("t1") / "nodes" / "root"
                          / "partial_delivery.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["failed"][0]["disposition"], "degraded")
        self.assertIn("验收 X 未达成", rec["failed"][0]["unmet_acceptance"])
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertNotIn("tree", card["failures"])
        self.assertTrue(card["degraded"])
        # 非法处置（不是本父级的失败子 Unit）整批拒绝，文件不被改写
        self._write_partial({"unit_id": "c-bad", "disposition": "",
                             "unmet_acceptance": ["验收 X"]})
        bad = ('PARTIAL_DISPOSITION_JSON: {"failed":[{"unit_id":"ghost",'
               '"disposition":"degraded","unmet_acceptance":["x"]}]}')
        n = PD.apply_from_outputs_safe(
            self.store, "t1", "root", "executor", tasks,
            {"t1": {"status": "completed", "output": bad}})
        self.assertEqual(n, 0)
        rec = json.loads((self.store.dir("t1") / "nodes" / "root"
                          / "partial_delivery.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["failed"][0]["disposition"], "")
        events = (self.store.dir("t1") / "nodes" / "root"
                  / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"event": "unit.partial.disposition_rejected"', events)

    def test_final_verify_env_failure_overwrites_stale_record(self):
        from agent_stack.flow import delivery_standard as DS
        from agent_stack.flow import final_verify as FV
        stale = {"schema": "final_verify_v1", "topic": "t1",
                 "root_id": "root", "ok": True, "evaluated": True,
                 "build_like": True, "env_failure": False, "censored": False,
                 "degraded": False, "commands": [
                     {"command": "test -s a.txt", "source": "plan",
                      "ok": True}], "detail": "旧的成功记录",
                 "generated_at": "2026-01-01 00:00:00"}
        (self.store.dir("t1") / "final_verify.json").write_text(
            json.dumps(stale, ensure_ascii=False), encoding="utf-8")
        rec = FV.record_env_failure(
            self.store, "t1", root_id="root",
            detail="复验执行异常：RuntimeError: boom")
        self.assertTrue(rec["env_failure"])
        self.assertFalse(rec["ok"])
        loaded = FV.load_final_verify(self.store, "t1")
        self.assertTrue(loaded["env_failure"])
        self.assertFalse(loaded["ok"])
        self.assertEqual(loaded["commands"], [])
        self.assertIn("boom", loaded["detail"])
        row = DS._final_verify_check(self.store, "t1", "root", {})
        self.assertFalse(row["ok"])
        self.assertFalse(row["applicable"])
        self.assertIn("boom", row["detail"])

    def test_replaced_by_requires_completed_replacement(self):
        from agent_stack.flow import delivery_standard as DS
        self._write_partial({"unit_id": "c-bad",
                             "disposition": "replaced_by",
                             "replaced_by": "c-ok",
                             "unmet_acceptance": []})
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertNotIn("tree", card["failures"])
        self._write_partial({"unit_id": "c-bad",
                             "disposition": "replaced_by",
                             "replaced_by": "ghost",
                             "unmet_acceptance": []})
        card = DS.evaluate(self.store, "t1", unit_id="root")
        self.assertIn("tree", card["failures"])


if __name__ == "__main__":
    unittest.main()
