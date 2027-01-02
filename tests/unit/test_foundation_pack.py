#!/usr/bin/env python3
"""foundation_pack 物理布局、跨源合并、锁定门禁与饱和信号测试。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.core import workspace_paths as WP
from agent_stack.flow import foundation_pack as FP
from agent_stack.flow import workspace as WS


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_head(ws: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ws, check=True,
        capture_output=True, text=True)
    return result.stdout.strip()


class FoundationLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="foundation-pack-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "workspace"

    def test_standard_layout_manifest_and_path_index(self):
        root = FP.ensure_foundation(self.ws)
        FP.write_architecture(
            self.ws, "# Architecture\n\n核心模块与数据流。\n")
        ref_body = "def parse(value):\n    return value\n" + "LONG_BODY_MARKER\n" * 40
        FP.add_ref(
            self.ws,
            "parser.py",
            ref_body,
            source="https://example.invalid/source/parser",
            license="MIT",
            module="flow.parser",
            data_structures=["Token", "SyntaxTree"],
        )
        FP.add_benchmark(
            self.ws,
            "parse_bench.py",
            "def run():\n    return 1\n",
            source="local benchmark",
            license="Apache-2.0",
        )

        self.assertTrue((root / "ARCHITECTURE.md").is_file())
        self.assertTrue((root / "refs" / "parser.py").is_file())
        self.assertTrue((root / "benchmarks" / "parse_bench.py").is_file())
        manifest = json.loads((root / "manifest.json").read_text("utf-8"))
        self.assertEqual(
            manifest["refs"]["parser.py"]["sha256"],
            _sha256(ref_body.encode("utf-8")))
        self.assertTrue(manifest["refs"]["parser.py"]["license_compatible"])
        self.assertEqual(manifest["refs"]["parser.py"]["module"], "flow.parser")
        self.assertEqual(
            manifest["refs"]["parser.py"]["data_structures"],
            ["Token", "SyntaxTree"])
        self.assertEqual(
            manifest["benchmarks"]["parse_bench.py"]["sha256"],
            _sha256(b"def run():\n    return 1\n"))

        index = (root / "INDEX.md").read_text("utf-8")
        self.assertLessEqual(len(index), FP.INDEX_LIMIT)
        self.assertIn("ARCHITECTURE.md", index)
        self.assertIn("refs/parser.py", index)
        self.assertIn("https://example.invalid/source/parser", index)
        self.assertIn("flow.parser", index)
        self.assertIn("Token", index)
        self.assertIn("benchmarks/parse_bench.py", index)
        self.assertIn("python3 benchmarks/parse_bench.py", index)
        self.assertNotIn("LONG_BODY_MARKER", index)

    def test_index_stays_bounded_for_many_refs(self):
        FP.ensure_foundation(self.ws)
        for index in range(80):
            FP.add_ref(
                self.ws,
                f"ref-{index}.py",
                f"# body {index}\n",
                source=f"https://example.invalid/{index}/" + "x" * 120,
                license="BSD-3-Clause",
                module=f"flow.module_{index}",
                data_structures=[f"Structure_{index}"],
            )
        index = FP.render_index(self.ws)
        self.assertLessEqual(len(index), FP.INDEX_LIMIT)
        self.assertIn("manifest.json", index)

    def test_license_review_is_recorded_without_dropping_file(self):
        FP.ensure_foundation(self.ws)
        gpl_path = FP.add_ref(
            self.ws, "gpl.py", "gpl body", license="GPL-3.0-only")
        missing_path = FP.add_ref(self.ws, "missing.py", "missing body")
        manifest = json.loads(
            (FP.foundation_root(self.ws) / "manifest.json").read_text("utf-8"))

        self.assertTrue(gpl_path.is_file())
        self.assertFalse(manifest["refs"]["gpl.py"]["license_compatible"])
        self.assertEqual(
            manifest["refs"]["gpl.py"]["license_status"],
            "copyleft_review_required")
        self.assertTrue(manifest["refs"]["gpl.py"]["license_reason"])
        self.assertTrue(missing_path.is_file())
        self.assertFalse(manifest["refs"]["missing.py"]["license_compatible"])
        self.assertEqual(
            manifest["refs"]["missing.py"]["license_status"], "missing")


class MergeFoundationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="foundation-merge-")
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name) / "parent"
        self.child1 = Path(self.tmp.name) / "child1"
        self.child2 = Path(self.tmp.name) / "child2"
        for child in (self.parent, self.child1, self.child2):
            FP.ensure_foundation(child)

        FP.add_ref(self.child1, "alpha.py", "alpha-only\n")
        FP.add_benchmark(self.child1, "b1.py", "print(1)\n")
        FP.add_ref(self.child2, "beta.py", "beta-only\n")
        FP.add_benchmark(self.child2, "b2.py", "print(2)\n")

    def test_no_conflict_merge_idempotent_and_synthesis_appended(self):
        synthesis = "## 跨源综合\n\n两个探索分支的公共契约是同一套接口。"
        first = FP.merge_child_foundations(
            self.parent, [self.child1, self.child2], synthesis_md=synthesis)

        self.assertIn("refs/alpha.py", first["merged"])
        self.assertIn("refs/beta.py", first["merged"])
        self.assertIn("benchmarks/b1.py", first["merged"])
        self.assertIn("benchmarks/b2.py", first["merged"])
        self.assertEqual(first["conflicts"], [])
        foundation_root = FP.foundation_root(self.parent)
        self.assertEqual(
            (foundation_root / "refs" / "alpha.py").read_text("utf-8"),
            "alpha-only\n")
        architecture = (foundation_root / "ARCHITECTURE.md").read_text("utf-8")
        self.assertIn("跨源综合", architecture)
        self.assertTrue(Path(first["index_path"]).is_file())

        second = FP.merge_child_foundations(
            self.parent, [self.child1, self.child2], synthesis_md=synthesis)
        self.assertEqual(second["merged"], [])
        self.assertTrue(second["skipped"])
        self.assertEqual(
            (foundation_root / "ARCHITECTURE.md").read_text("utf-8").count("跨源综合"),
            1)
        self.assertEqual(
            sorted(p.name for p in (foundation_root / "refs").iterdir()),
            ["alpha.py", "beta.py"])

    def test_same_name_different_content_is_renamed_not_overwritten(self):
        FP.add_ref(self.child1, "same.py", "alpha\n", license="MIT")
        FP.add_ref(self.child2, "same.py", "beta\n", license="MIT")
        result = FP.merge_child_foundations(
            self.parent, [self.child1, self.child2])

        foundation_root = FP.foundation_root(self.parent)
        self.assertEqual(len(result["conflicts"]), 1)
        conflict = result["conflicts"][0]
        self.assertEqual(conflict["path"], "refs/same.py")
        self.assertIn("same.from-c1-", conflict["conflict_path"])
        self.assertTrue((foundation_root / conflict["conflict_path"]).is_file())
        self.assertEqual(
            (foundation_root / "refs" / "same.py").read_text("utf-8"), "alpha\n")
        self.assertEqual(
            (foundation_root / conflict["conflict_path"]).read_text("utf-8"),
            "beta\n")
        manifest = json.loads(
            (foundation_root / "manifest.json").read_text("utf-8"))
        self.assertTrue(manifest["merge_conflicts"])


class BenchmarkLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="foundation-lock-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "ws"
        FP.ensure_foundation(self.ws)
        FP.add_benchmark(self.ws, "probe.py", "print('ok')\n")

    def test_lock_is_idempotent_and_protects_benchmarks_and_manifest(self):
        root = FP.foundation_root(self.ws)
        first = FP.lock_foundation_benchmarks(self.ws)
        manifest_path = root / "manifest.json"
        manifest_bytes = manifest_path.read_bytes()
        second = FP.lock_foundation_benchmarks(self.ws)

        self.assertEqual(first, second)
        self.assertEqual(manifest_path.read_bytes(), manifest_bytes)
        self.assertTrue(FP.foundation_locked(self.ws))
        self.assertEqual(
            FP.foundation_protected_paths(self.ws),
            [".foundation/benchmarks", ".foundation/manifest.json"])
        self.assertEqual(first["file_count"], 1)
        self.assertEqual(first["files"][0]["path"],
                         ".foundation/benchmarks/probe.py")
        self.assertTrue(first["aggregate_sha256"])

    def test_write_scope_gate_blocks_locked_paths_but_not_other_foundation_files(self):
        FP.lock_foundation_benchmarks(self.ws)
        protected = FP.foundation_protected_paths(self.ws)
        violations = WP.write_scope_violations(
            [
                ".foundation/benchmarks/probe.py",
                ".foundation/benchmarks/nested/deleted.py",
                ".foundation/manifest.json",
                ".foundation/refs/parser.py",
                ".foundation/ARCHITECTURE.md",
            ],
            [".foundation"],
            protected_paths=protected,
        )

        joined = "\n".join(violations)
        self.assertIn("修改已锁定地基基准：.foundation/benchmarks/probe.py", joined)
        self.assertIn(
            "修改已锁定地基基准：.foundation/benchmarks/nested/deleted.py",
            joined)
        self.assertIn("修改已锁定地基基准：.foundation/manifest.json", joined)
        self.assertNotIn("refs/parser.py", joined)
        self.assertNotIn("ARCHITECTURE.md", joined)

        backward_compatible = WP.write_scope_violations(
            [".foundation/manifest.json"], [".foundation"])
        self.assertEqual(backward_compatible, [])

        invalid_protected = WP.write_scope_violations(
            [], [], protected_paths=["../escape"])
        self.assertTrue(any("非法路径" in item for item in invalid_protected))

    def test_commit_paths_rejects_locked_benchmark_and_leaves_head_unchanged(self):
        ws = self.ws
        WS.ensure_git(ws)
        ok, detail = WS.commit_paths(ws, [".foundation"], {"goal": "init"})
        self.assertTrue(ok, detail)
        head_before = _git_head(ws)
        FP.lock_foundation_benchmarks(ws)

        benchmark = ws / ".foundation" / "benchmarks" / "probe.py"
        benchmark.write_text("print('changed')\n", encoding="utf-8")
        ok, detail = WS.commit_paths(
            ws, [".foundation/benchmarks"], {"goal": "change locked"})
        self.assertFalse(ok)
        self.assertIn("锁定", detail)
        self.assertIn(".foundation/benchmarks/probe.py", detail)
        self.assertEqual(_git_head(ws), head_before)
        self.assertEqual(benchmark.read_text("utf-8"), "print('changed')\n")

        restored, restore_detail = WS.restore_paths(
            ws, [".foundation/benchmarks/probe.py"])
        self.assertTrue(restored, restore_detail)
        self.assertEqual(benchmark.read_text("utf-8"), "print('ok')\n")

        manifest = ws / ".foundation" / "manifest.json"
        manifest_data = json.loads(manifest.read_text("utf-8"))
        manifest_data["tampered"] = True
        manifest.write_text(json.dumps(manifest_data), encoding="utf-8")
        ok, detail = WS.commit_paths(
            ws, [".foundation/manifest.json"], {"goal": "change lock"})
        self.assertFalse(ok)
        self.assertIn("锁定", detail)
        self.assertIn(".foundation/manifest.json", detail)
        self.assertEqual(_git_head(ws), head_before)
        WS.restore_paths(ws, [".foundation/manifest.json"])


class SaturationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="foundation-saturation-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "ws"
        FP.ensure_foundation(self.ws)

    def test_missing_dimensions_are_explicit(self):
        result = FP.assess_foundation_saturation(self.ws)
        self.assertFalse(result["has_architecture"])
        self.assertFalse(result["has_runnable_benchmark_or_spike"])
        self.assertFalse(result["saturated"])
        self.assertIn("architecture", result["missing"])
        self.assertIn("runnable_benchmark_or_spike", result["missing"])
        self.assertIn("marginal_gain_history", result["missing"])

    def test_consecutive_low_gain_waves_saturate(self):
        FP.write_architecture(self.ws, "# Architecture\n\n稳定设计。\n")
        FP.add_benchmark(self.ws, "ok.py", "print(1)\n")

        first = FP.assess_foundation_saturation(
            self.ws, history=[0.2, 0.1], gain_threshold=0.05, window=2)
        self.assertFalse(first["saturated"])
        self.assertIn("marginal_gain_convergence", first["missing"])

        converged = FP.assess_foundation_saturation(
            self.ws, history=[0.04, 0.03], gain_threshold=0.05, window=2)
        self.assertTrue(converged["has_architecture"])
        self.assertTrue(converged["has_runnable_benchmark_or_spike"])
        self.assertTrue(converged["saturated"])
        self.assertEqual(converged["missing"], [])
        self.assertEqual(converged["marginal_gain_ratio"], 0.03)

    def test_manifest_waves_and_bad_history_are_validated(self):
        FP.write_architecture(self.ws, "# Architecture\n\n设计。\n")
        FP.add_benchmark(self.ws, "ok.py", "print(1)\n")
        FP.record_saturation_wave(self.ws, 4, 10)
        FP.record_saturation_wave(self.ws, 1, 10)
        FP.record_saturation_wave(self.ws, 0, 10)
        FP.record_saturation_wave(self.ws, 0, 10)

        result = FP.assess_foundation_saturation(self.ws)
        self.assertTrue(result["saturated"])
        self.assertEqual(result["history_source"], "manifest")
        self.assertEqual(result["marginal_gain_ratio"], 0.0)

        mixed = FP.assess_foundation_saturation(
            self.ws, history=["bad", None, {"new_symbols": 1, "total_dimensions": 4}])
        self.assertEqual(mixed["all_gain_ratios"], [0.25])
        self.assertEqual(mixed["invalid_history_entries"], 2)
        self.assertFalse(mixed["saturated"])

        with self.assertRaises(ValueError):
            FP.record_saturation_wave(self.ws, -1, 10)
        with self.assertRaises(ValueError):
            FP.record_saturation_wave(self.ws, 1, 0)
        with self.assertRaises(ValueError):
            FP.assess_foundation_saturation(self.ws, gain_threshold=1.5)
        with self.assertRaises(ValueError):
            FP.assess_foundation_saturation(self.ws, window=0)

    def test_invalid_python_benchmark_is_not_runnable(self):
        FP.write_architecture(self.ws, "# Architecture\n\n设计。\n")
        FP.add_benchmark(self.ws, "broken.py", "def broken(\n")
        result = FP.assess_foundation_saturation(self.ws)
        self.assertFalse(result["has_runnable_benchmark_or_spike"])
        self.assertIn("runnable_benchmark_or_spike", result["missing"])
        self.assertFalse(result["saturated"])

    def test_explicit_pragma_probe_counts_as_runnable(self):
        FP.write_architecture(self.ws, "# Architecture\n\n设计。\n")
        FP.add_benchmark(
            self.ws, "probe.sh", "# pragma: benchmark-probe\necho ready\n")
        result = FP.assess_foundation_saturation(self.ws)
        self.assertTrue(result["has_runnable_benchmark_or_spike"])
        self.assertEqual(result["benchmarks"][0]["reason"], "pragma_probe")


if __name__ == "__main__":
    unittest.main(verbosity=2)
