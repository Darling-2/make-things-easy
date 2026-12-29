"""trajectory_row_v1 导出与离线 MAST/judge 校准测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import eval_annotation as EA
from agent_stack.flow import trajectory_export as TE


class TrajectoryExportTests(unittest.TestCase):
    def test_q1_attempts_and_events_share_schema_with_s1(self):
        q1 = TE.q1_trajectory_rows(
            task_id="t1", run_id="r1",
            attempt_ledger=[
                {"id": "a1", "started_at": "2026-12-29T00:00:00Z",
                 "usage": {"tokens": 100, "calls": 2}},
                {"id": "a2", "started_at": "2026-12-29T00:01:00Z",
                 "usage": {"tokens": 200, "calls": 3}},
            ],
            events=[
                {"attempt_id": "a1", "type": "tool", "name": "bash"},
                {"attempt_id": "a2", "type": "tool", "name": "write"},
            ],
            result={"hidden_acceptance_passed": True, "passed": True})
        s1 = TE.s1_trajectory_rows(
            task_id="t1", run_id="r1",
            session={"session_id": "s1", "started_at": "2026-12-29T00:00:00Z",
                     "messages": [{"role": "user", "content": "do it"}]},
            usage={"tokens": 300, "calls": 4})
        self.assertEqual(len(q1), 2)
        self.assertEqual(len(s1), 1)
        self.assertEqual({r["schema"] for r in q1 + s1},
                         {TE.TRAJECTORY_SCHEMA})
        common = {"task_id", "run_id", "attempt_id", "events", "usage",
                  "hidden_acceptance_passed", "source_kind"}
        self.assertTrue(all(common <= set(r) for r in q1 + s1))
        self.assertEqual(q1[0]["source_kind"], "q1_attempt_ledger")
        self.assertEqual(s1[0]["source_kind"], "s1_session_usage")
        self.assertEqual(len(q1[0]["events"]), 1)
        self.assertEqual(q1[1]["usage"]["tokens"], 200)
        self.assertEqual(s1[0]["usage"]["tokens"], 300)
        self.assertTrue(s1[0]["events"][0]["content"])

    def test_export_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "traj.jsonl"
            count = TE.export_jsonl([
                {"task": {"id": "t1"}, "arm": "Q1", "run_id": "r1",
                 "family": "coupled_negative", "difficulty": "hard", "k": 2,
                 "task_set_sha256": "a" * 64, "git_head": "b" * 40,
                 "config_sha": "c" * 64, "model_id": "m1",
                 "attempt_ledger": [{"id": "a1"}], "events": []}], out)
            self.assertEqual(count, 1)
            rows = [json.loads(line) for line in
                    out.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["schema"], TE.TRAJECTORY_SCHEMA)
            self.assertEqual(rows[0]["task_id"], "t1")
            self.assertEqual(rows[0]["family"], "coupled_negative")
            self.assertEqual(rows[0]["k"], 2)
            self.assertEqual(rows[0]["task_set_sha256"], "a" * 64)
            self.assertEqual(rows[0]["git_head"], "b" * 40)
            self.assertEqual(rows[0]["config_sha"], "c" * 64)
            self.assertEqual(rows[0]["model_id"], "m1")


class MastAndCalibrationTests(unittest.TestCase):
    def test_mast_candidates_are_offline_and_human_review(self):
        rows = EA.annotate_records([
            {"what": "spec unclear and incomplete"},
            {"what": "no verification command"},
        ])
        self.assertEqual(rows[0]["mast_candidates"][0]["pattern"], "1.1")
        self.assertIn("1.2", {x["pattern"] for x in rows[0]["mast_candidates"]})
        self.assertEqual(rows[0]["mast_suggestion_status"], "candidate_only")
        self.assertEqual(rows[1]["mast_candidates"][0]["pattern"], "3.2")
        self.assertNotIn("mast_pattern", rows[0])

    def test_kappa_and_confusion(self):
        result = EA.calibrate_judge([
            {"human_pattern": "1.1", "judge_pattern": "1.1"},
            {"human_pattern": "1.1", "judge_pattern": "1.2"},
            {"human_pattern": "2.1", "judge_pattern": "2.1"},
        ])
        self.assertEqual(result["n"], 3)
        self.assertAlmostEqual(result["agreement"]["observed_agreement"],
                               2 / 3, places=6)
        self.assertIsNotNone(result["kappa"])
        confusion = result["confusion"]["matrix"]
        self.assertEqual(confusion["1.1"]["1.1"], 1)
        self.assertEqual(confusion["1.1"]["1.2"], 1)

    def test_perfect_agreement_kappa_one(self):
        result = EA.calibrate_judge([
            {"human_pattern": "3.2", "judge_pattern": "3.2"}
            for _ in range(5)])
        self.assertEqual(result["kappa"], 1.0)


if __name__ == "__main__":
    unittest.main()
