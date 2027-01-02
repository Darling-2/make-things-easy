from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import worktree_checkpoint as cp  # noqa: E402
from agent_stack.flow import workspace as ws  # noqa: E402
from agent_stack.flow.quad_runner_check import QuadInfra  # noqa: E402
from agent_stack.flow import quad_runner_session as qrs  # noqa: E402
from agent_stack.flow.quad_runner_session import _run_session  # noqa: E402
from agent_stack.runtime import sandbox_profile as sp  # noqa: E402
from agent_stack.runtime.sandbox_toolchain import (  # noqa: E402
    _toolchain_closure,
    driver_profile_mounts,
    probe_driver_profile,
)


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "alice",
        "GIT_AUTHOR_EMAIL": "alice@example.invalid",
        "GIT_COMMITTER_NAME": "alice",
        "GIT_COMMITTER_EMAIL": "alice@example.invalid",
    }
    if env:
        full_env.update(env)
    result = subprocess.run(
        ["git", *args], cwd=repo, env=full_env, capture_output=True,
        text=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout


def init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    return repo


class CheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = init_repo(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_filter_excludes_large_junk_and_dangling_links(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "progress.py").write_text("value = 1\n")
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor" / "noise.js").write_text("noise")
        (self.repo / "large.bin").write_bytes(b"x" * 4096)
        paths = [
            "src/progress.py", "vendor/noise.js", "large.bin", "dangling",
        ]
        dangling = self.repo / "dangling"
        try:
            dangling.symlink_to("/does/not/exist")
        except (OSError, NotImplementedError):
            kept, skipped = cp.filter_checkpoint_paths(
                self.repo, paths[:-1], max_file_bytes=1024)
            self.assertEqual(kept, ["src/progress.py"])
            reasons = {item["path"]: item["reason"] for item in skipped}
            self.assertEqual(reasons["vendor/noise.js"], "junk")
            self.assertEqual(reasons["large.bin"], "oversized")
            return
        kept, skipped = cp.filter_checkpoint_paths(
            self.repo, paths, max_file_bytes=1024)
        self.assertEqual(kept, ["src/progress.py"])
        reasons = {item["path"]: item["reason"] for item in skipped}
        self.assertEqual(reasons["vendor/noise.js"], "junk")
        self.assertEqual(reasons["large.bin"], "oversized")
        self.assertEqual(reasons["dangling"], "dangling_symlink")

    def test_save_load_and_restore_creates_recoverable_diff(self) -> None:
        (self.repo / "src").mkdir()
        progress = self.repo / "src" / "progress.py"
        progress.write_text("value = 1\n")
        (self.repo / "notes.txt").write_text("note\n")
        saved = cp.save_checkpoint(
            self.repo, "topic-a", "unit-a", "task-a")
        self.assertTrue(saved["saved"])
        self.assertEqual(saved["files"], ["notes.txt", "src/progress.py"])
        self.assertGreater(saved["bytes"], 0)
        self.assertIn("src/progress.py", saved["stat"])
        ref = saved["ref"]
        self.assertEqual(
            ref, "refs/quad/checkpoints/topic-a/unit-a/task-a")
        loaded = cp.load_checkpoint(
            self.repo, "topic-a", "unit-a", "task-a")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["commit"], saved["commit"])
        self.assertEqual(
            loaded["diff_summary"]["file_count"], 2)

        progress.write_text("discarded\n")
        (self.repo / "notes.txt").unlink()
        git(self.repo, "reset", "--hard", "HEAD")
        restored = cp.restore_checkpoint(
            self.repo, "topic-a", "unit-a", "task-a")
        self.assertTrue(restored["restored"])
        self.assertEqual(restored["mount_count"], 1)
        self.assertEqual(progress.read_text(), "value = 1\n")
        self.assertEqual((self.repo / "notes.txt").read_text(), "note\n")

    def test_mount_limit_and_attempt_level_are_deterministic(self) -> None:
        (self.repo / "progress.txt").write_text("one\n")
        cp.save_checkpoint(self.repo, "topic", "unit", "task")
        first = cp.restore_checkpoint(
            self.repo, "topic", "unit", "task")
        second = cp.restore_checkpoint(
            self.repo, "topic", "unit", "task")
        third = cp.restore_checkpoint(
            self.repo, "topic", "unit", "task")
        self.assertEqual(first["mount_count"], 1)
        self.assertEqual(second["mount_count"], 2)
        self.assertEqual(third["restored"], False)
        self.assertEqual(third["reason"], "mount_limit")

        level_three = cp.restore_checkpoint(
            self.repo, "topic", "unit", "other-task", attempt_level=3)
        self.assertEqual(level_three["reason"], "attempt_level_limit")
        abandoned = cp.restore_checkpoint(
            self.repo, "topic", "unit", "third-task",
            directional_abandoned=True)
        self.assertEqual(abandoned["reason"], "directional_abandoned")

    def test_empty_changes_do_not_create_ref(self) -> None:
        result = cp.save_checkpoint(
            self.repo, "topic", "unit", "empty")
        self.assertFalse(result["saved"])
        self.assertEqual(result["reason"], "no_changes")
        self.assertIsNone(cp.load_checkpoint(
            self.repo, "topic", "unit", "empty"))

    def test_timeout_classification(self) -> None:
        self.assertTrue(cp.is_timeout_failure(124))
        self.assertTrue(cp.is_timeout_failure(1, "command timed out"))
        self.assertTrue(cp.is_timeout_failure(1, error="执行超时"))
        self.assertFalse(cp.is_timeout_failure(0, "ok"))

    def test_make_isolated_tree_restores_after_branch_removal(self) -> None:
        topic, unit, task = "topic-wt", "unit-wt", "task-wt"
        tree, branch = ws.make_isolated_tree(
            self.repo, topic, unit, task)
        try:
            (tree / "progress.txt").write_text("checkpointed\n")
            saved = cp.save_checkpoint(tree, topic, unit, task)
            self.assertTrue(saved["saved"])
            ws.remove_isolated_tree(self.repo, tree, branch)
            restored_tree, restored_branch = ws.make_isolated_tree(
                self.repo, topic, unit, task)
            self.assertEqual(restored_branch, branch)
            self.assertEqual(
                (restored_tree / "progress.txt").read_text(),
                "checkpointed\n")
        finally:
            if tree.exists():
                ws.remove_isolated_tree(self.repo, tree, branch)

    def test_session_timeout_saves_before_original_error(self) -> None:
        topic, unit, task = "topic-session", "unit-session", "task-session"
        (self.repo / "progress.txt").write_text("in progress\n")
        events = []

        class Store:
            def append_event(self, unit_id: str, event: dict) -> None:
                events.append((unit_id, event))

            def get(self, *args):
                return ""

            def load(self, unit_id: str):
                return {}

        class Hooks:
            def resolve(self, name: str):
                return lambda ctx: Store()

        class Context:
            topic = "topic-session"
            root_id = "root"
            store = Store()
            hooks = Hooks()

            def session(self, *args, **kwargs):
                raise RuntimeError("session timed out")

        unit_obj = type("Unit", (), {"unit_id": unit, "spec": {}})()
        patches = {
            "_ensure_running": lambda *a, **k: None,
            "_maybe_orca_dispatch": lambda *a, **k: None,
            "_external_driver": lambda *a, **k: "external",
            "_record_session_capabilities": lambda *a, **k: None,
            "_session_key": lambda *a, **k: ("topic", unit, "executor"),
            "_adopt_legacy_session": lambda *a, **k: None,
            "_usage_baseline": lambda *a, **k: (0, 0),
            "_reserve_call": lambda *a, **k: {},
            "_settle_session_result": lambda *a, **k: None,
            "_session_kwargs": lambda *a, **k: {},
        }
        with mock.patch.multiple(qrs, **patches):
            with self.assertRaises(QuadInfra):
                _run_session(
                    Context(), unit_obj, "executor", "do work", self.repo,
                    task={"id": task})
        self.assertTrue(any(
            event.get("event") == "unit.task.timeout_checkpoint_saved"
            for _, event in events))
        self.assertIsNotNone(cp.load_checkpoint(
            self.repo, topic, unit, task))


class ProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.libexec = self.work / "libexec"
        self.libexec.mkdir()
        self.cache = self.work / ".cache" / "driver"
        self.cache.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "AGENT_STACK_HOME": str(self.home),
                "USERPROFILE": str(self.home),
            },
            clear=False)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.temp.cleanup()

    def test_valid_declaration_and_class_normalization(self) -> None:
        data = {
            "name": "external-cli",
            "read_only_libexec": [str(self.libexec)],
            "dynamic_libraries": [str(self.libexec / "helper")],
            "scoped_cache_dirs": [
                {"path": str(self.cache), "mode": "rw"}],
        }
        profile = sp.DriverSandboxProfile.from_dict(data)
        result = profile.validate(self.work)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(
            len(result["read_only_mounts"]), 2)
        self.assertEqual(len(result["scoped_cache_dirs"]), 1)
        self.assertEqual(result["scoped_cache_dirs"][0]["mode"], "rw")

    def test_sensitive_credentials_are_rejected(self) -> None:
        secret_paths = [
            self.home / ".ssh" / "id_rsa",
            self.home / ".gnupg" / "private.key",
            self.home / ".aws" / "credentials",
            self.home / ".kube" / "config",
            self.work / "config" / "private" / "key.pem",
            self.work / ".env",
            self.work / "stack.env",
            self.work / "secrets.env",
            self.work / ".env.production",
        ]
        result = sp.validate_driver_profile(
            {"read_only_libexec": [str(p) for p in secret_paths]},
            wd=self.work)
        self.assertFalse(result["ok"])
        joined = "\n".join(result["errors"])
        for fragment in (".ssh", ".gnupg", ".aws", ".kube", "config/private",
                         ".env", "stack.env", "secrets.env"):
            self.assertIn(fragment, joined)

    def test_cache_must_be_scoped_and_mode_valid(self) -> None:
        outside = self.root / "unscoped-cache"
        outside.mkdir()
        with mock.patch.object(
                sp.tempfile, "gettempdir",
                return_value=str(self.root / "system-temp")):
            result = sp.validate_driver_profile(
                {"scoped_cache_dirs": [
                    {"path": str(outside), "mode": "rw"},
                    {"path": str(self.cache), "mode": "bogus"}]},
                wd=self.work)
        self.assertFalse(result["ok"])
        joined = "\n".join(result["errors"])
        self.assertIn("缓存目录必须", joined)
        self.assertIn("不支持的缓存模式", joined)

    def test_toolchain_closure_consumes_profile_and_fails_closed(self) -> None:
        valid = {
            "read_only_libexec": [str(self.libexec)],
            "scoped_cache_dirs": [str(self.cache)],
        }
        mounts, warnings = _toolchain_closure(
            [sys.executable], self.work, driver_profile=valid)
        self.assertTrue(
            any(src == self.libexec.resolve() for _, src in mounts))
        self.assertEqual(
            len(mounts.writable_cache_mounts), 1)

        ro_mounts, cache_mounts = driver_profile_mounts(
            self.work, None, [], valid)
        self.assertTrue(
            any(src == self.libexec.resolve() for _, src in ro_mounts))
        self.assertEqual(
            [src for _, src in cache_mounts], [self.cache.resolve()])

        missing_cache = self.work / "missing-cache"
        missing_profile = {
            "scoped_cache_dirs": [{"path": str(missing_cache), "mode": "rw"}],
        }
        ok, report = probe_driver_profile(
            [sys.executable], missing_profile, wd=self.work)
        self.assertTrue(ok, report)
        self.assertEqual(report["writable_cache_mounts"], 1)
        self.assertIn(str(missing_cache.resolve()), report["missing_paths"])

        bad = {"read_only_libexec": [str(self.home / ".ssh")]}
        bad_mounts, bad_warnings = _toolchain_closure(
            [sys.executable], self.work, driver_profile=bad)
        self.assertFalse(
            any(".ssh" in str(src) for _, src in bad_mounts))
        self.assertTrue(any(".ssh" in item for item in bad_warnings))
        ok, reason = probe_driver_profile(
            [sys.executable], bad, wd=self.work)
        self.assertFalse(ok)
        self.assertIn(".ssh", reason)

    def test_json_string_and_path_parsing(self) -> None:
        payload = json.dumps({
            "name": "cli",
            "read_only_libexec": [str(self.libexec)],
        })
        parsed = sp.parse_driver_profile(payload)
        self.assertEqual(parsed.name, "cli")
        profile_file = self.root / "profile.json"
        profile_file.write_text(payload, encoding="utf-8")
        loaded = sp.load_driver_profile(profile_file)
        self.assertEqual(loaded.read_only_libexec, [str(self.libexec)])

    def test_windows_drive_path_is_recognized_as_profile_file(self) -> None:
        self.assertTrue(sp._is_profile_path(r"C:\drivers\profile.json"))
        self.assertTrue(sp._is_profile_path("C:/drivers/profile.json"))
        self.assertFalse(sp._is_profile_path("{\n  \"name\": \"cli\"\n}"))
        self.assertFalse(sp._is_profile_path("relative/profile.json"))


def _load_checkpoint_script():
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec = importlib.util.spec_from_file_location(
        "mte_checkpoint_script_under_test",
        ROOT / "scripts" / "checkpoint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CheckpointScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.ck = _load_checkpoint_script()
        self.saved_globals = {
            name: getattr(self.ck, name)
            for name in ("ROOT", "HERMES", "STACK", "TARGETS")
        }
        self.ck.ROOT = self.root / "checkpoints"
        self.ck.HERMES = self.root / "missing-hermes"
        self.ck.STACK = self.root
        self.ck.TARGETS = []

    def tearDown(self) -> None:
        for name, value in self.saved_globals.items():
            setattr(self.ck, name, value)
        self.temp.cleanup()

    def test_latest_symlink_failure_writes_pointer_and_resolves(self) -> None:
        with mock.patch.object(
                self.ck.PRIV, "docker", side_effect=OSError("no docker")), \
                mock.patch.object(
                    Path, "symlink_to",
                    side_effect=OSError(1314, "client policy")):
            cid = self.ck.create("latest-fallback")
        pointer = self.ck.ROOT / "latest.txt"
        self.assertEqual(pointer.read_text(encoding="utf-8"), cid)
        self.assertEqual(self.ck.resolve_id("latest"), cid)

    def test_norm_rel_strips_windows_drive_and_keeps_posix(self) -> None:
        self.assertEqual(
            self.ck._norm_rel(r"C:\Work\a\f.txt"), "Work/a/f.txt")
        self.assertEqual(
            self.ck._norm_rel("C:/Work/a/f.txt"), "Work/a/f.txt")
        self.assertEqual(
            self.ck._norm_rel("/srv/app/f.txt"), "srv/app/f.txt")
        self.assertEqual(
            self.ck._norm_rel("var/log/app.log"), "var/log/app.log")

    def test_windows_drive_manifest_maps_tar_member_back_to_original(self) -> None:
        original = r"C:\Work\demo\config.yaml"
        raw_arcname = "C:/Work/demo/config.yaml"
        rel_key = "Work/demo/config.yaml"
        self.assertEqual(self.ck._norm_rel(original), rel_key)
        self.assertEqual(self.ck._norm_rel(raw_arcname), rel_key)
        cid = "20260101-000000"
        checkpoint_dir = self.ck.ROOT / cid
        checkpoint_dir.mkdir(parents=True)
        content = b"gateway: {}\n"
        with tarfile.open(checkpoint_dir / "files.tar.gz", "w:gz") as tar:
            info = tarfile.TarInfo(rel_key)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        manifest = {
            "id": cid,
            "git": {},
            "files": [{
                "path": original,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }],
        }
        (checkpoint_dir / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8")
        self.assertTrue(self.ck.verify(cid))
        with tarfile.open(checkpoint_dir / "files.tar.gz") as tar:
            member = next(iter(tar))
        self.assertEqual(member.name, rel_key)
        self.assertEqual(
            self.ck._restore_destination(member.name, manifest),
            Path(original))

    def test_stripped_windows_member_maps_to_original_absolute_path(self) -> None:
        original = r"C:\Work\a\f.txt"
        stripped_member = "Work/a/f.txt"
        manifest = {"files": [{"path": original, "sha256": "", "size": 0}]}
        self.assertEqual(
            self.ck._restore_destination(stripped_member, manifest),
            Path(original))

    def test_legacy_relative_and_drive_arcnames_restore_without_manifest(self) -> None:
        self.assertEqual(
            self.ck._restore_destination(
                "opt/demo/config.yaml", {"files": []}),
            Path("/opt/demo/config.yaml"))
        self.assertEqual(
            self.ck._restore_destination(
                "C:/Work/demo/config.yaml", {"files": []}),
            Path("C:/Work/demo/config.yaml"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
