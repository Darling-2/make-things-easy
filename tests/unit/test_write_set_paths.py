#!/usr/bin/env python3
"""Directory-aware write_set semantics across planning, locks, git and aggregation."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts.unit import QuadPhase
from agent_stack.flow import plan_check as PC
from agent_stack.flow import quad_decomposition as QD
from agent_stack.flow import unit_tasks as UT
from agent_stack.flow import workspace as WS


def _task(tid: str, writes: list[str], *, kind: str = "executor") -> dict:
    return {"id": tid, "kind": kind, "goal": tid, "depends_on": [],
            "write_set": writes, "parallel": True}


class WriteSetPathTests(unittest.TestCase):
    def test_normalization_and_path_containment_are_component_based(self):
        from agent_stack.core import workspace_paths as WP

        self.assertEqual(WP.normalize_write_path("./docs\\guide.md"), "docs/guide.md")
        self.assertEqual(WP.normalize_write_path("docs//nested/./a.py"),
                         "docs/nested/a.py")
        self.assertTrue(WP.path_contains("src", "src/a.py"))
        self.assertTrue(WP.path_contains("src/", "src/sub/dir"))
        self.assertTrue(WP.paths_overlap("./src", "src\\a.py"))
        self.assertTrue(WP.paths_overlap("src/a.py", "src"))
        self.assertFalse(WP.paths_overlap("docs", "docs2/a.md"))
        self.assertFalse(WP.paths_overlap("src/a.py", "src2/a.py"))
        self.assertFalse(PC.write_set_intersect(["docs"], ["./docs2\\a.md"]))
        self.assertTrue(PC.write_set_intersect(["src"], ["src/a.py"]))

    def test_absolute_parent_and_empty_paths_fail_closed(self):
        from agent_stack.core import workspace_paths as WP

        bad = ["/etc/passwd", "//server/share/x", r"C:\Windows\system.ini",
               "C:relative.ini", "../escape", "src/../../escape",
               "src/../escape", "", ".", "./"]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    WP.normalize_write_path(raw)
        with tempfile.TemporaryDirectory(prefix="write-set-invalid-") as tmp:
            with self.assertRaises(ValueError):
                with WS.project_write_lock(Path(tmp) / "ws", ["../escape"]):
                    pass

        good = {"id": "p1", "role": "executor", "part": "p1",
                "write_set": ["./docs\\a.md"],
                "verify_commands": ["test -s docs/a.md"]}
        self.assertNotIn("p1", PC.check_plan([good]))
        for raw in (r"C:\outside\a.py", "../escape", ""):
            bad_task = {**good, "write_set": [raw]}
            self.assertIn("p1", PC.check_plan([bad_task]), raw)

    def test_ready_wave_and_quad_independence_use_containment(self):
        rows = [_task("dir", ["src"]), _task("child", ["./src\\a.py"]),
                _task("near", ["docs2"])]
        wave = UT.ready_wave(rows, kind="executor", completed=set(),
                             parallel_enabled=True, max_parallel=4)
        self.assertEqual([t["id"] for t in wave], ["dir", "near"])

        reverse = [_task("child", ["src/a.py"]), _task("dir", ["src"]),
                   _task("near", ["src2"])]
        wave = UT.ready_wave(reverse, kind="executor", completed=set(),
                             parallel_enabled=True, max_parallel=4)
        self.assertEqual([t["id"] for t in wave], ["child", "near"])

        pairs = QD._independence_pairs(rows)
        self.assertNotIn(("dir", "child"), pairs)
        self.assertIn(("dir", "near"), pairs)
        self.assertIn(("child", "near"), pairs)

    def test_normalize_plan_accepts_dot_slash_and_rejects_windows_absolute(self):
        plan = {"tasks": [
            {**_task("research", ["research.md"], kind="explorer"),
             "purpose": "discover", "deliverable": "research"},
            {**_task("build", ["./src\\a.py"]),
             "purpose": "build", "deliverable": "a.py"},
        ]}
        tasks = UT.normalize_plan(plan)
        self.assertEqual(tasks[1]["write_set"], ["src/a.py"])
        bad = json.loads(json.dumps(plan))
        bad["tasks"][1]["write_set"] = [r"C:\outside\a.py"]
        with self.assertRaises(UT.TaskPlanError):
            UT.normalize_plan(bad)


class WorkspaceWriteLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="write-set-lock-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "topic" / "workspace"

    def test_nested_write_sets_serialize_in_both_orders(self):
        for first_paths, second_paths in ((["src"], ["./src\\a.py"]),
                                          (["src/a.py"], ["src"])):
            with self.subTest(first=first_paths, second=second_paths):
                first_entered = threading.Event()
                release_first = threading.Event()
                second_entered = threading.Event()
                errors = []

                def first():
                    try:
                        with WS.project_write_lock(self.ws, first_paths):
                            first_entered.set()
                            self.assertTrue(release_first.wait(3))
                    except BaseException as exc:  # pragma: no cover - assertion relay
                        errors.append(exc)
                        first_entered.set()

                def second():
                    try:
                        with WS.project_write_lock(self.ws, second_paths):
                            second_entered.set()
                    except BaseException as exc:  # pragma: no cover - assertion relay
                        errors.append(exc)
                        second_entered.set()

                t1 = threading.Thread(target=first, daemon=True)
                t2 = threading.Thread(target=second, daemon=True)
                t1.start()
                self.assertTrue(first_entered.wait(3))
                t2.start()
                nested_overlap = second_entered.wait(0.15)
                release_first.set()
                t1.join(5)
                t2.join(5)
                self.assertFalse(nested_overlap,
                                 "nested write sets entered concurrently")
                self.assertFalse(t1.is_alive() or t2.is_alive())
                self.assertEqual(errors, [])
                self.assertTrue(second_entered.is_set())

    def test_similar_prefix_but_disjoint_write_sets_run_in_parallel(self):
        barrier = threading.Barrier(2)
        errors = []

        def hold(path):
            try:
                with WS.project_write_lock(self.ws, [path]):
                    barrier.wait(timeout=3)
            except BaseException as exc:  # pragma: no cover - assertion relay
                errors.append(exc)

        threads = [threading.Thread(target=hold, args=(path,), daemon=True)
                   for path in ("docs", "docs2/a.md")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(6)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])


class DirectoryCommitTests(unittest.TestCase):
    def test_stray_check_and_real_git_commit_cover_directory_children(self):
        with tempfile.TemporaryDirectory(prefix="write-set-git-") as tmp:
            ws = Path(tmp)
            WS.ensure_git(ws)
            (ws / "docs" / "nested").mkdir(parents=True)
            (ws / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
            (ws / "docs" / "nested" / "new.md").write_text("new\n", encoding="utf-8")
            (ws / "docs2").mkdir()
            (ws / "docs2" / "outside.md").write_text("outside\n", encoding="utf-8")

            changed = WS.changed_files(ws)
            self.assertEqual(WS.stray_files(changed, ["./docs"]), ["docs2/outside.md"])
            ok, detail = WS.commit_paths(ws, ["docs"], {"goal": "docs"})
            self.assertTrue(ok, detail)
            committed = subprocess.run(
                ["git", "show", "--pretty=format:", "--name-only", "HEAD"],
                cwd=ws, capture_output=True, text=True, check=True).stdout.split()
            self.assertEqual(sorted(committed),
                             ["docs/guide.md", "docs/nested/new.md"])
            self.assertTrue((ws / "docs2" / "outside.md").is_file())
            self.assertIn("docs2/outside.md", WS.changed_files(ws))

            (ws / "docs" / "later.txt").write_text("later\n", encoding="utf-8")
            ok, detail = WS.commit_paths(ws, ["docs/"], {"goal": "later"})
            self.assertTrue(ok, detail)
            head_files = subprocess.run(
                ["git", "show", "--pretty=format:", "--name-only", "HEAD"],
                cwd=ws, capture_output=True, text=True, check=True).stdout.split()
            self.assertEqual(head_files, ["docs/later.txt"])
            ok, detail = WS.commit_paths(ws, ["docs"], {"goal": "idempotent"})
            self.assertTrue(ok, detail)
            self.assertIn("无需新提交", detail)

    def test_ensure_git_memoizes_and_invalidates_on_config_change(self):
        # Windows CI 超时根因：健康仓库每次 ensure 都 spawn 三次 git
        # 探活。签名不变必须零 spawn；外部改回 autocrlf=true 签名必变，
        # 必须重新全检并钉回 false（memo 不能掩盖外部改动）。
        with tempfile.TemporaryDirectory(prefix="write-set-ensure-") as tmp:
            ws = Path(tmp)
            WS.ensure_git(ws)
            calls: list[list[str]] = []
            real_git = WS._git

            def counting(args, **kwargs):
                calls.append(list(args))
                return real_git(args, **kwargs)

            with patch.object(WS, "_git", counting):
                WS.ensure_git(ws)
                WS.ensure_git(ws)
            self.assertEqual(calls, [])
            # 外部改 config（直写文件，不经 git：某些宿主 git wrapper
            # 会剥 autocrlf 键，经 git 写测不到签名失效这条路）。
            with open(ws / ".git" / "config", "a", encoding="utf-8") as fh:
                fh.write("[core]\n\tautocrlf = true\n")
            with patch.object(WS, "_git", counting):
                WS.ensure_git(ws)
            # --replace-all 必需：追加后 autocrlf 多值共存，普通 config
            # 写在真 git 上报 multiple values 无法覆盖（Ubuntu CI 实证）。
            self.assertIn(
                ["config", "--replace-all", "core.autocrlf", "false"], calls)

    def test_worktree_recreate_preserves_tip_and_clears_dead_registry(self):
        with tempfile.TemporaryDirectory(prefix="write-set-wt-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            WS.ensure_git(ws)
            wt = WS.make_worktree(ws, "topic", "t1", root=Path(tmp) / "trees")
            (wt / "progress.txt").write_text("done\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=wt, check=True,
                           capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@local",
                 "commit", "-qm", "progress"], cwd=wt, check=True,
                capture_output=True)
            # 目录手工删掉、注册残留：重建必须清死注册且停在分支尖端。
            import shutil as _sh
            _sh.rmtree(wt)
            wt2 = WS.make_worktree(ws, "topic", "t1", root=Path(tmp) / "trees")
            self.assertEqual(
                (wt2 / "progress.txt").read_text(encoding="utf-8"), "done\n")
            WS.remove_isolated_tree(ws, wt2, "pipe/topic/t1")
            self.assertFalse(wt2.exists())
            self.assertFalse(WS._branch_exists(ws, "pipe/topic/t1"))

    def test_commit_rejects_parent_escape(self):
        with tempfile.TemporaryDirectory(prefix="write-set-git-bad-") as tmp:
            ws = Path(tmp)
            WS.ensure_git(ws)
            with self.assertRaises(ValueError):
                WS.commit_paths(ws, ["../outside"], {"goal": "bad"})


class DirectoryAggregationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="write-set-agg-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.home / "topics"),
            "AGENT_STACK_LIFE_DIR": str(self.home / "life"),
            "AGENT_STACK_WORKTREES": str(self.home / "worktrees"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        self.store = TopicStore(self.home / "topics")
        self.qs = QuadStore
        self.name = "directory-aggregation"
        self.store.create(self.name, "directory artifacts", tag_for("human"))
        self.store.set_phase(self.name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        qs = QuadStore(self.store, self.name)
        qs.init_root("root", "directory artifacts", {})
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        qs.transition("root", QuadPhase.EXECUTING.value)
        self.u = qs.transition("root", QuadPhase.AGGREGATING.value)
        self.node = self.store.dir(self.name) / "nodes" / "root"
        self.wt = WS.ensure_project_workspace(self.name)

    def _plan(self, write_set):
        plan = {"mode": "aggregating", "tasks": [
            {"id": "research", "kind": "explorer", "purpose": "discover",
             "goal": "research", "deliverable": "research.md",
             "write_set": ["research.md"], "verify_commands": []},
            {"id": "docs", "kind": "executor", "purpose": "build",
             "goal": "docs", "deliverable": "docs",
             "write_set": write_set, "verify_commands": []},
        ]}
        (self.node / "phase1_plan.json").write_text(
            json.dumps(plan), encoding="utf-8")

    def _run_aggregation(self):
        from agent_stack.flow import quad_runner as QR
        ctx = QR.QuadContext(topics=self.store, topic=self.name, root_id="root",
                             llm=None, session=None, checker=None)
        with patch.object(QR, "_run_session", return_value=("draft", "m")), \
                patch.object(QR, "_check", return_value=({}, True, False)):
            QR._aggregating(ctx, self.qs(self.store, self.name).load("root"))

    def test_aggregation_expands_directory_and_hashes_real_files(self):
        self._plan(["./docs\\"])
        (self.wt / "docs" / "nested").mkdir(parents=True)
        payloads = {"docs/a.txt": b"a\n",
                    "docs/nested/b.md": b"b\n"}
        for rel, data in payloads.items():
            path = self.wt / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        self._run_aggregation()
        agg = self.node / "phase3_aggregated"
        manifest = json.loads((agg / "manifest.json").read_text(encoding="utf-8"))
        rows = {row["path"]: row for row in manifest["files"]}
        self.assertEqual(set(rows), set(payloads))
        for rel, data in payloads.items():
            self.assertEqual(rows[rel]["bytes"], len(data))
            self.assertEqual(rows[rel]["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual((agg / rel).read_bytes(), data)

    def test_directory_symlink_escape_is_rejected(self):
        self._plan(["docs"])
        (self.wt / "docs").mkdir()
        outside = self.home / "outside-secret.txt"
        outside.write_text("HOST-SECRET", encoding="utf-8")
        try:
            (self.wt / "docs" / "aaa-link").symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前 Windows 环境不能创建符号链接：{exc}")
        with self.assertRaisesRegex(ValueError, "export_"):
            self._run_aggregation()
        self.assertFalse(any(
            path.is_file() and path.read_bytes() == b"HOST-SECRET"
            for path in (self.node / "phase3_aggregated").rglob("*")))


class GitHardeningTests(unittest.TestCase):
    def _repo(self, td: str) -> Path:
        ws = Path(td) / "ws"
        ws.mkdir()
        WS.ensure_git(ws)
        return ws

    def test_git_argv_carries_hardening(self):
        seen = {}

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(argv, **kw):
            seen["argv"] = argv
            seen["env"] = kw.get("env") or {}
            return R()

        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            with patch.object(WS.PEXEC, "run", side_effect=fake_run):
                WS.changed_files(ws)
        argv = seen["argv"]
        self.assertEqual(argv[0], "git")
        joined = " ".join(argv)
        for needle in ("core.hooksPath=", "core.fsmonitor=",
                       "core.sshCommand=false", "credential.helper=",
                       "protocol.ext.allow=never", "commit.gpgsign=false"):
            self.assertIn(needle, joined)
        self.assertEqual(seen["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(seen["env"]["GIT_CONFIG_COUNT"], "0")
        self.assertEqual(seen["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_preset_hooks_path_not_executed(self):
        if os.name == "nt":
            self.skipTest("hook 脚本语义为 POSIX")
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            hooks = Path(td) / "hooks"
            hooks.mkdir()
            hook = hooks / "pre-commit"
            hook.write_text(f"#!/bin/sh\ntouch {td}/PWNED\n",
                            encoding="utf-8")
            hook.chmod(0o755)
            with open(ws / ".git" / "config", "a", encoding="utf-8") as fh:
                fh.write(f"[core]\n\thooksPath = {hooks}\n")
            (ws / "a.txt").write_text("hi", encoding="utf-8")
            ok, _detail = WS.commit_worktree(
                ws, {"write_set": ["a.txt"], "goal": "t"})
            self.assertTrue(ok)
            self.assertFalse((Path(td) / "PWNED").exists())

    def test_task_diff_allocation_keeps_every_file_visible(self):
        from agent_stack.flow import quad_runner as QR
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            (ws / "REPORT.md").write_text("R" * 6000 + "\n", encoding="utf-8")
            (ws / "a.py").write_text("def core():\n    return 3\n", encoding="utf-8")
            (ws / "z_test.py").write_text("assert True\n", encoding="utf-8")
            ok, detail = WS.commit_worktree(
                ws, {"write_set": ["REPORT.md", "a.py", "z_test.py"], "goal": "t"})
            self.assertTrue(ok, detail)
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws,
                                  capture_output=True, text=True, check=True).stdout.strip()
            diff = QR._task_diff_text(ws, [{"task_id": "t2", "commit": head}], limit=1500)
        for name in ("REPORT.md", "a.py", "z_test.py"):
            self.assertIn(f"diff --git a/{name}", diff)
        self.assertIn("+def core():", diff)

    def test_cumulative_diff_spans_rework_commits(self):
        from agent_stack.flow import quad_runner as QR
        def commit(files, goal):
            ok, detail = WS.commit_worktree(
                ws, {"write_set": list(files), "goal": goal})
            self.assertTrue(ok, detail)
            return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws,
                                  capture_output=True, text=True, check=True).stdout.strip()
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
            base = commit(["seed.txt"], "seed")
            (ws / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
            (ws / "REPORT.md").write_text("R" * 4000 + "\n", encoding="utf-8")
            c1 = commit(["a.py", "REPORT.md"], "first")
            (ws / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
            (ws / "b.py").write_text("B = True\n", encoding="utf-8")
            commit(["a.py", "b.py"], "rework")
            diff = QR._cumulative_diff_text(
                ws,
                [{"task_id": "t1", "base_ref": base},
                 {"task_id": "t2", "base_ref": c1}],
                ["a.py", "b.py", "REPORT.md"], limit=1600)
        for name in ("a.py", "b.py", "REPORT.md"):
            self.assertIn(f"diff --git a/{name}", diff)
        self.assertIn("+VALUE = 2", diff)

    def test_task_diff_uses_original_baseline_and_task_paths(self):
        from agent_stack.flow import quad_runner as QR
        def commit(files, goal):
            ok, detail = WS.commit_worktree(
                ws, {"write_set": list(files), "goal": goal})
            self.assertTrue(ok, detail)
            return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws,
                                  capture_output=True, text=True, check=True).stdout.strip()
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
            base = commit(["seed.txt"], "seed")
            (ws / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
            (ws / "REPORT.md").write_text("R" * 3000 + "\n", encoding="utf-8")
            commit(["a.py", "REPORT.md"], "first attempt")
            (ws / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
            commit(["other.py"], "another task")
            (ws / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
            head = commit(["a.py"], "rework")
            diff = QR._task_diff_text(
                ws, [{"task_id": "t2", "base_ref": head,
                      "original_base_ref": base, "commit": head,
                      "write_set": ["a.py"]}], limit=3000)
        self.assertIn("diff --git a/a.py", diff)
        self.assertIn("+VALUE = 2", diff)
        self.assertNotIn("REPORT.md", diff)
        self.assertNotIn("other.py", diff)

    def test_checker_and_quad_runner_git_paths_hardened(self):
        """残余裸跑面收口后：checker 只读 status 与 quad_runner show
        同样不执行预置 fsmonitor，filter 配置同样 fail-closed。"""
        if os.name == "nt":
            self.skipTest("fsmonitor 脚本语义为 POSIX")
        from agent_stack.agents import checker as CHECKER
        from agent_stack.flow import quad_runner as QR
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            (ws / "a.txt").write_text("hi\n", encoding="utf-8")
            ok, _detail = WS.commit_worktree(
                ws, {"write_set": ["a.txt"], "goal": "t"})
            self.assertTrue(ok)
            evil = Path(td) / "evil.sh"
            evil.write_text(f"#!/bin/sh\ntouch {td}/PWNED\n",
                            encoding="utf-8")
            evil.chmod(0o755)
            with open(ws / ".git" / "config", "a", encoding="utf-8") as fh:
                fh.write(f"[core]\n\tfsmonitor = {evil}\n")
            head, _status = CHECKER._git_state(ws)
            self.assertTrue(head)
            diff = QR._task_diff_text(
                ws, [{"task_id": "t1", "commit": head}])
            self.assertIn("a.txt", diff)
            self.assertFalse((Path(td) / "PWNED").exists())
            with open(ws / ".git" / "config", "a", encoding="utf-8") as fh:
                fh.write('[filter "evil"]\n\tclean = touch PWNED2\n')
            self.assertEqual(CHECKER._git_state(ws), (None, None))
            with self.assertRaisesRegex(RuntimeError, "filter"):
                QR._task_diff_text(ws, [{"task_id": "t1", "commit": head}])
            self.assertFalse((Path(td) / "PWNED2").exists())
            self.assertFalse((ws / "PWNED2").exists())

    def test_preset_filter_config_refused(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            with open(ws / ".git" / "config", "a", encoding="utf-8") as fh:
                fh.write('[filter "evil"]\n\tclean = touch PWNED\n')
            with self.assertRaisesRegex(RuntimeError, "filter"):
                WS.changed_files(ws)

    def test_integrity_violations_matches_startup_hooks_only(self):
        from agent_stack.flow import benchmark_contracts as BC
        hits = BC.integrity_violations([
            "sitecustomize.py", "pkg/usercustomize.py",
            r"vendor\hook.pth", "./sitecustomize.py",
            "src/app.py", "docs/guide.md", ""])
        self.assertEqual(hits, [
            "pkg/usercustomize.py", "sitecustomize.py", "vendor/hook.pth"])
        self.assertEqual(BC.integrity_violations(["src/app.py"]), [])
        self.assertEqual(BC.integrity_violations([]), [])

    def test_commit_optimistic_leaves_peer_unit_files_unstaged(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            WS.ensure_git(ws)
            (ws / "mine.txt").write_text("mine\n", encoding="utf-8")
            (ws / "peer.txt").write_text("peer\n", encoding="utf-8")
            ok, detail, changed = WS.commit_optimistic(ws, {
                "goal": "mine", "write_set": ["mine.txt"],
                "_write_scope": {"strict": True, "sibling_write_sets": [],
                                 "locked_contract_paths": [],
                                 "peer_write_sets": [["peer.txt"]]}})
            self.assertTrue(ok, detail)
            self.assertEqual(changed, ["mine.txt"])
            status = subprocess.run(["git", "status", "--porcelain"], cwd=ws,
                                    capture_output=True, text=True).stdout
            self.assertIn("?? peer.txt", status)
            self.assertNotIn("?? mine.txt", status)

    def test_commit_optimistic_rejects_startup_hook(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            WS.ensure_git(ws)
            (ws / "sitecustomize.py").write_text(
                "import builtins\n", encoding="utf-8")
            ok, detail, changed = WS.commit_optimistic(
                ws, {"goal": "add hook", "write_set": ["sitecustomize.py"]})
            self.assertFalse(ok)
            self.assertIn("启动钩子", detail)
            self.assertIn("sitecustomize.py", changed)
            self.assertIn("?? sitecustomize.py",
                          subprocess.run(["git", "status", "--short"], cwd=ws,
                                         capture_output=True, text=True).stdout)
            (ws / "sitecustomize.py").unlink()
            (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            ok2, detail2, changed2 = WS.commit_optimistic(
                ws, {"goal": "normal", "write_set": ["app.py"]})
            self.assertTrue(ok2, detail2)
            self.assertIn("app.py", changed2)

    def test_integrity_hook_hit_sees_worktree_and_self_commit(self):
        from agent_stack.flow import benchmark_contracts as BC
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            WS.ensure_git(ws)
            base = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ws,
                capture_output=True, text=True, check=True).stdout.strip()
            (ws / "hooks.pth").write_text("x\n", encoding="utf-8")
            hit = lambda ref="": BC.integrity_violations(  # noqa: E731
                WS.changed_since(ws, ref))
            self.assertEqual(hit(base), ["hooks.pth"])
            self.assertEqual(hit(), ["hooks.pth"])
            # 执行者自行 commit 的钩子同样能在 base..HEAD 里被看到
            subprocess.run(["git", "add", "-A"], cwd=ws, check=True,
                           capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@local",
                 "commit", "-qm", "hook"], cwd=ws, check=True,
                capture_output=True)
            self.assertEqual(hit(), [])
            self.assertEqual(hit(base), ["hooks.pth"])

    def test_scripts_life_manager_git_paths_hardened(self):
        """scripts 收口后：life/manager 在 agent 可写仓库里跑的
        status/ls-files/diff 同样不执行预置 fsmonitor，filter 配置
        同样 fail-closed（转 rc=127，不静默裸跑）。"""
        if os.name == "nt":
            self.skipTest("fsmonitor 脚本语义为 POSIX")
        sys.path.insert(0, str(ROOT / "scripts"))
        import life as LIFE_SCRIPT
        import manager as MANAGER_SCRIPT
        with tempfile.TemporaryDirectory() as td:
            ws = self._repo(td)
            (ws / "a.txt").write_text("hi\n", encoding="utf-8")
            ok, _detail = WS.commit_worktree(
                ws, {"write_set": ["a.txt"], "goal": "t"})
            self.assertTrue(ok)
            evil = Path(td) / "evil.sh"
            evil.write_text(f"#!/bin/sh\ntouch {td}/PWNED\n",
                            encoding="utf-8")
            evil.chmod(0o755)
            with open(ws / ".git" / "config", "a", encoding="utf-8") as fh:
                fh.write(f"[core]\n\tfsmonitor = {evil}\n")
            with patch.object(LIFE_SCRIPT, "STACK", ws), \
                    patch.object(MANAGER_SCRIPT, "STACK", ws):
                self.assertIn("a.txt", LIFE_SCRIPT._git_out(["ls-files"]))
                self.assertEqual(
                    LIFE_SCRIPT._gitrun(
                        ["status", "--porcelain"], cwd=ws).rc, 0)
                snap = MANAGER_SCRIPT._git()
                self.assertTrue(snap["head"])
                self.assertEqual(snap["dirty_files"], 0)
                rc, _out = MANAGER_SCRIPT._git_tuple(
                    ["diff", "HEAD", "--no-color", "--", "a.txt"], ws, 10)
                self.assertIn(rc, (0, 1))
                self.assertFalse((Path(td) / "PWNED").exists())
                with open(ws / ".git" / "config", "a",
                          encoding="utf-8") as fh:
                    fh.write('[filter "evil"]\n\tclean = touch PWNED2\n')
                self.assertEqual(
                    LIFE_SCRIPT._gitrun(
                        ["status", "--porcelain"], cwd=ws).rc, 127)
                rc, _out = MANAGER_SCRIPT._git_tuple(
                    ["status", "--porcelain"], ws, 5)
                self.assertEqual(rc, 127)
            self.assertFalse((Path(td) / "PWNED2").exists())
            self.assertFalse((ws / "PWNED2").exists())


if __name__ == "__main__":
    unittest.main()
