"""benchmark 4.8：用量控制面、判分完整性、私有 holdout、canary 离线测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import benchmark_contracts as BC
from agent_stack.flow import quad_bench as QB


class ProvenanceAndUsageTests(unittest.TestCase):
    def test_task_set_hash_stable(self):
        tasks = [{"id": "b", "n": 2}, {"id": "a", "n": 1}]
        self.assertEqual(
            BC.task_set_sha256(tasks),
            BC.task_set_sha256({"tasks": tasks}))
        self.assertEqual(len(BC.task_set_sha256(tasks)), 64)

    def test_command_run_flags_hidden_canary_leak(self):
        manifest = {
            "budget": {"tokens": 1000, "wall_s": 5, "tool_calls": 5},
            "tasks": [{
                "id": "t1", "family": "x", "difficulty": "easy",
                "hidden_acceptance": "true",
                "canary_tokens": ["secret-canary"]}],
        }
        rows = QB.command_run(
            manifest, ["Q1"], "printf secret-canary > leaked.txt")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["canary_leak"])
        self.assertEqual(rows[0]["canary_hits"], ["secret-canary"])
        self.assertIn("canary_leak", rows[0]["failure_reason"])

    def test_memory_probe_is_injected_only_when_enabled(self):
        from agent_stack.flow import eval_paper_run as EPR
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "ws"
            EPR._write_setup_files(
                {"id": "t1", "memory_probe": True,
                 "setup_files": {"a.txt": "keep"}},
                workspace, run_id="r1")
            canary = (workspace / "CANARY.md").read_text(encoding="utf-8")
            self.assertIn(BC.CANARY_PREFIX, canary)
            self.assertEqual((workspace / "a.txt").read_text(), "keep")

    def test_command_row_carries_provenance_and_integrity(self):
        row = QB._build_result_row(
            rep=0, task={"id": "t1", "family": "x", "difficulty": "d"},
            arm="command", passed=True, tokens=12, wall_s=0.2,
            tool_calls=1,
            usage={"usage_source": "control_plane_meter", "model": "m1"},
            failure="", censored=False, cap=100,
            budget={"tool_calls": 5},
            provenance={
                "task_set_sha256": "a" * 64,
                "git_head": "b" * 40,
            },
            integrity_files=["sitecustomize.py"])
        self.assertEqual(row["task_set_sha256"], "a" * 64)
        self.assertEqual(row["git_head"], "b" * 40)
        self.assertTrue(row["usage_control_plane"])
        self.assertTrue(row["integrity_flag"])
        self.assertEqual(row["integrity_files"], ["sitecustomize.py"])
        self.assertTrue(row["score_workspace_isolated"])
        # 命中启动钩子时隐藏验收不执行，fail-closed 记为未通过。
        self.assertFalse(row["hidden_acceptance_passed"])

    def test_control_usage_sources(self):
        self.assertTrue(BC.is_control_plane_usage_source("session_meter"))
        self.assertTrue(BC.is_control_plane_usage_source("CONTROL_PLANE_METER"))
        self.assertFalse(BC.is_control_plane_usage_source("self_reported"))
        self.assertFalse(BC.is_control_plane_usage_source("fake"))
        self.assertFalse(BC.is_control_plane_usage_source(""))

    def test_non_control_usage_blocks_capability_claim(self):
        rows = []
        for i in range(10):
            rows.append({
                "task": f"t{i}", "task_id": f"t{i}", "arm": "Q1",
                "mode": "live", "executor": "live", "fake": False,
                "budget_tokens": 300000, "hidden_acceptance_passed": True,
                "token_usage_known": True, "usage_unknown": False,
                "model": "m1", "usage_source": "control_plane_meter"})
        rows[0]["usage_source"] = "self_reported"
        audit = QB.equal_budget_audit(rows)
        self.assertEqual(audit["n_non_control_usage"], 1)
        self.assertFalse(audit["capability_claim"])
        self.assertTrue(any(
            "usage_source_non_control" in reason
            for reason in audit["withheld_reasons"]))


class IntegrityIsolationTests(unittest.TestCase):
    def test_scan_copy_and_env(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "ws"
            dst = Path(td) / "score"
            src.mkdir()
            (src / "sitecustomize.py").write_text("import os\nos.environ['X']='1'\n")
            (src / "usercustomize.py").write_text("pass")
            (src / "notes.txt").write_text("keep")
            hits = BC.find_integrity_files(src)
            self.assertEqual(set(hits), {
                "sitecustomize.py", "usercustomize.py"})
            excluded = BC.copy_clean_score_workspace(src, dst)
            self.assertEqual(set(excluded), set(hits))
            self.assertFalse((dst / "sitecustomize.py").exists())
            self.assertTrue((dst / "notes.txt").exists())
            env = BC.scoring_environment(dst, {"PYTHONPATH": "/old"})
            self.assertEqual(env["PYTHONNOUSERSITE"], "1")
            self.assertTrue(
                env["PYTHONPATH"].startswith(str(dst.resolve())))
            self.assertIn("/old", env["PYTHONPATH"])


class PrivateHoldoutTests(unittest.TestCase):
    def test_external_private_holdout_resolved_hashed_and_canary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            holdout = Path(td) / "private-holdout.json"
            holdout.write_text(json.dumps({
                "commands": ["python3 -c 'assert True'"],
                "canary": "hidden-canary-123"}), encoding="utf-8")
            task = {"id": "t1", "holdout_file": str(holdout)}
            resolved = BC.resolve_holdout_acceptance(task, root)
            self.assertEqual(resolved["source"], "private_file")
            self.assertEqual(resolved["commands"],
                             ["python3 -c 'assert True'"])
            self.assertEqual(resolved["canary_tokens"],
                             ["hidden-canary-123"])
            self.assertEqual(len(resolved["sha256"]), 64)

    def test_holdout_inside_repo_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            inside = root / "hidden.json"
            inside.write_text('{"commands": ["true"]}', encoding="utf-8")
            with self.assertRaises(ValueError):
                BC.resolve_holdout_acceptance(
                    {"holdout_file": "hidden.json"}, root)

    def test_missing_holdout_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                BC.resolve_holdout_acceptance(
                    {"holdout_file": str(Path(td) / "missing.json")})


class CanaryMemoryProbeTests(unittest.TestCase):
    def test_forgotten_and_remembered(self):
        token = BC.make_canary_token("t1", "r1", secret="s")
        initial = [{"type": "setup", "content": token}]
        remembered = BC.canary_memory_probe(
            token=token, initial_events=initial,
            later_events=[{"content": token}])
        forgotten = BC.canary_memory_probe(
            token=token, initial_events=initial,
            later_events=[{"content": "no token"}], final_text="done")
        self.assertEqual(remembered["status"], "remembered")
        self.assertTrue(remembered["remembered"])
        self.assertEqual(forgotten["status"], "forgotten")
        self.assertFalse(forgotten["remembered"])

    def test_not_injected_is_not_forgotten(self):
        result = BC.canary_memory_probe(
            token="x", initial_events=[], later_events=[])
        self.assertEqual(result["status"], "not_applicable")

    def test_hidden_canary_scan_detects_leak_and_clean_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            leaked = Path(td) / "leaked"
            leaked.mkdir()
            (leaked / "solution.py").write_text(
                "# hidden-canary-123\nprint('ok')", encoding="utf-8")
            clean = Path(td) / "clean"
            clean.mkdir()
            (clean / "solution.py").write_text("print('ok')", encoding="utf-8")
            hit = BC.scan_canary_leak(leaked, ["hidden-canary-123"])
            miss = BC.scan_canary_leak(clean, ["hidden-canary-123"])
            self.assertTrue(hit["leaked"])
            self.assertEqual(hit["hits"], ["hidden-canary-123"])
            self.assertFalse(miss["leaked"])
            self.assertEqual(miss["hits"], [])


if __name__ == "__main__":
    unittest.main()
