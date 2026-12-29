#!/usr/bin/env python3
"""Quad OS isolation: fail closed and enforce the real filesystem boundary."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import session as SESS
from agent_stack.runtime import sandbox as SB


class FakeProvs:
    def hermes_provider_of(self, model: str) -> str:
        return {"model-a": "prov-a", "model-b": "prov-b"}.get(model, "")

    def family(self, model: str) -> str:
        return {"model-a": "fam-a", "model-b": "fam-b"}.get(model, "")

    def hermes_env(self) -> dict[str, str]:
        return {"GATEWAY_KEY": "provider-secret"}


class FakeLLM:
    def acquire(self, *args, **kwargs):
        return {"model": "model-b"}

    def report_failure(self, *args, **kwargs):
        pass

    def release(self, *args, **kwargs):
        pass

    def renew(self, *args, **kwargs):
        return True


class QuadSandboxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="quad-sandbox-", dir=Path.home())
        self.base = Path(self._tmp.name)
        self.wt = self.base / "wt"
        self.wt.mkdir()
        (self.wt / ".git").mkdir()
        self.outside = self.base / "outside"
        self.outside.write_text("original\n", encoding="utf-8")
        self.home = self.base / "home"
        self.profile = self.home / ".hermes" / "profiles" / "worker"
        self.profile.mkdir(parents=True)
        self.db = self.profile / "state.db"
        self.db.write_text("db\n", encoding="utf-8")
        self.config = self.profile / "config.yaml"
        self.config.write_text("config-original\n", encoding="utf-8")
        self._env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "UNRELATED_SECRET": "must-not-leak",
        })
        self._env.start()
        self._old_claim = os.environ.pop(SB.SANDBOXED_ENV, None)

    def tearDown(self):
        os.environ.pop(SB.SANDBOXED_ENV, None)
        if self._old_claim is not None:
            os.environ[SB.SANDBOXED_ENV] = self._old_claim
        self._env.stop()
        self._tmp.cleanup()

    def test_missing_bwrap_fails_closed(self):
        with patch.object(SB, "BWRAP", None):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="worker")

    def test_unavailable_userns_fails_closed(self):
        failed = subprocess.CompletedProcess([], 1, "", "userns disabled")
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", None), \
                patch.object(SB.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(SB.SandboxUnavailable, "userns disabled"):
                SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="worker")

    def test_forged_claim_and_policy_flags(self):
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.object(SB, "_in_pid_namespace", return_value=False):
            argv, note = SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="worker")
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        for flag in ("--unshare-user", "--unshare-pid", "--unshare-ipc",
                     "--unshare-uts", "--cap-drop", "--die-with-parent"):
            self.assertIn(flag, argv)
        self.assertIn(str(self.wt / ".git"), argv)
        self.assertIn(str(self.db), argv)
        # strict 最小可见：没有任何把宿主根挂进沙箱的 bind
        for i, a in enumerate(argv):
            if a in ("--ro-bind", "--bind", "--ro-bind-try"):
                self.assertNotEqual((argv[i + 1], argv[i + 2]), ("/", "/"))
        self.assertFalse(any(argv[i] == "--bind" and argv[i + 1].endswith("/pydeps")
                             for i in range(len(argv) - 1)))
        self.assertIn("已隔离", note)

    def test_env_clearenv_explicit_only(self):
        # 负向：宿主 UNRELATED_SECRET 不进 Quad 沙箱 argv（--clearenv）；
        # 显式 env 声明的 provider key 带入。
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True):
            argv, _ = SB.wrap_quad_bwrap(
                ["/bin/true"], self.wt, profile="worker",
                env={"GATEWAY_KEY": "provider-secret"})
        self.assertIn("--clearenv", argv)
        self.assertNotIn("UNRELATED_SECRET", argv)
        self.assertNotIn("must-not-leak", argv)
        setenvs = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv)
                   if a == "--setenv"}
        self.assertEqual(setenvs.get("GATEWAY_KEY"), "provider-secret")

    def test_pid_namespace_without_read_only_root_does_not_skip(self):
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.object(SB, "_in_pid_namespace", return_value=True), \
                patch.object(SB, "_root_is_read_only", return_value=False):
            argv, _ = SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="worker")
        self.assertEqual(argv[0], "/usr/bin/bwrap")

    def test_verified_quad_boundary_skips_nesting(self):
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_in_pid_namespace", return_value=True), \
                patch.object(SB, "_root_is_read_only", return_value=True):
            argv, note = SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="worker")
        self.assertEqual(argv, ["/bin/true"])
        self.assertIn("Quad 沙箱", note)

    def test_extra_read_only_mounts_task_pack_and_brief(self):
        """文件包模式：Linux strict 沙箱需只读挂载 worktree 外的任务包与 BRIEF。"""
        import inspect
        self.assertIn("extra_read_only", inspect.signature(SESS.run).parameters)
        pack = self.base / "promptpack"
        pack.mkdir()
        (pack / "TASK.md").write_text("TASK_PACK_OK\n", encoding="utf-8")
        brief = self.base / "BRIEF.md"
        brief.write_text("BRIEF_OK\n", encoding="utf-8")
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True):
            argv, _ = SB.wrap_quad_bwrap(
                ["/bin/true"], self.wt, profile="worker",
                extra_read_only=(pack, brief))
        bounds = {(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv)
                  if a == "--ro-bind" and i + 2 < len(argv)}
        self.assertIn((str(pack.resolve()), str(pack)), bounds)
        self.assertIn((str(brief.resolve()), str(brief)), bounds)
        # 只点名精确路径，不放开整个 topics / HOME
        self.assertFalse(any(dst == str(self.base) for _, dst in bounds))

    @unittest.skipUnless(SB.BWRAP, "bwrap unavailable on this host")
    def test_real_extra_read_only_prompt_pack_readable(self):
        pack = self.base / "realpack"
        pack.mkdir()
        (pack / "TASK.md").write_text("TASK_PACK_REAL_OK\n", encoding="utf-8")
        brief = self.base / "REAL_BRIEF.md"
        brief.write_text("BRIEF_REAL_OK\n", encoding="utf-8")
        script = 'cat "$1/TASK.md"; cat "$2"'
        try:
            argv, _ = SB.wrap_quad_bwrap(
                ["/bin/sh", "-c", script, "sh", str(pack), str(brief)],
                self.wt, profile="worker", extra_read_only=(pack, brief))
        except SB.SandboxUnavailable as exc:
            self.skipTest(f"bwrap 本机建不了命名空间：{exc}")
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("TASK_PACK_REAL_OK", result.stdout)
        self.assertIn("BRIEF_REAL_OK", result.stdout)

    def test_profile_traversal_is_rejected(self):
        with self.assertRaises(SB.SandboxUnavailable):
            SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="../worker")

    def test_state_db_symlink_is_rejected(self):
        target = self.base / "real-db"
        target.write_text("db\n", encoding="utf-8")
        self.db.unlink()
        self.db.symlink_to(target)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap_quad_bwrap(["/bin/true"], self.wt, profile="worker")

    @unittest.skipUnless(SB.BWRAP, "bwrap unavailable on this host")
    def test_real_filesystem_boundary(self):
        (self.wt / "escape").symlink_to(self.outside)
        script = (
            'printf ok > "$1/ok"; a=$?; '
            'printf bad >> "$2"; b=$?; '
            'printf bad > "$1/.git/forbidden"; c=$?; '
            'printf db >> "$4"; d=$?; '
            'printf bad > "$1/escape"; e=$?; '
            'printf bad >> "$5"; f=$?; '
            'touch "$6/ephemeral-ok"; g=$?; '
            'ln "$2" "$1/hardlink"; h=$?; '
            'printf "%s %s %s %s %s %s %s %s\\n" "$a" "$b" "$c" "$d" "$e" "$f" "$g" "$h"'
        )
        try:
            argv, _ = SB.wrap_quad_bwrap(
                ["/bin/sh", "-c", script, "sh", str(self.wt), str(self.outside),
                 str(self.wt / ".git"), str(self.db), str(self.config),
                 str(self.profile)], self.wt, profile="worker")
        except SB.SandboxUnavailable as exc:
            self.skipTest(f"bwrap 本机建不了命名空间：{exc}")
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        codes = result.stdout.strip().split()
        self.assertEqual(codes[0], "0")
        self.assertNotEqual(codes[1], "0")
        self.assertNotEqual(codes[2], "0")
        self.assertEqual(codes[3], "0")
        self.assertNotEqual(codes[4], "0")
        self.assertNotEqual(codes[5], "0")
        self.assertEqual(codes[6], "0")
        self.assertNotEqual(codes[7], "0")
        self.assertEqual((self.wt / "ok").read_text(encoding="utf-8"), "ok")
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "original\n")
        self.assertFalse((self.wt / ".git" / "forbidden").exists())
        self.assertEqual(self.db.read_text(encoding="utf-8"), "db\ndb")
        self.assertEqual(self.config.read_text(encoding="utf-8"), "config-original\n")
        self.assertFalse((self.profile / "ephemeral-ok").exists())

    def test_session_wraps_failover_and_sanitizes_environment(self):
        launched: list[tuple[list[str], dict[str, str]]] = []
        wrapped: list[list[str]] = []
        outputs = iter([(2, "429 rate-limited"), (0, "DONE")])

        def runner(cmd, cwd, env, timeout=0, since=None, session_id=""):
            launched.append((list(cmd), dict(env)))
            return next(outputs)

        declared: list[dict[str, str]] = []

        def fake_wrap(argv, cwd, *, profile, env=None, pydeps_key=""):
            wrapped.append(list(argv))
            declared.append(dict(env or {}))
            return ["bwrap", *argv], "test isolated"

        from agent_stack.agents import shell as SHELL
        hermes_shell = SHELL.ShellDecision(
            "cli", None, {"shell": "default", "backend": "cli", "agent": "hermes"})
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.object(SB, "wrap_quad", side_effect=fake_wrap), \
                patch("agent_stack.agents.shell.resolve", return_value=hermes_shell), \
                patch.object(SESS, "latest_session_id", return_value="sandbox-sid"), \
                patch.object(SESS, "usage", return_value=(10, 2)), \
                patch("agent_stack.runtime.capacity.acquire_session_slot", return_value=True), \
                patch("agent_stack.runtime.capacity.release_session_slot"):
            SESS.set_llm(FakeLLM(), FakeProvs())
            SESS.set_runner(runner)
            try:
                result = SESS.run("executor", "do work", self.wt, timeout=120,
                                  model="model-a", toolsets="terminal", sandbox=True)
            finally:
                SESS.set_runner(None)
                SESS.set_llm(None)
        self.assertEqual(result.rc, 0, result.out)
        self.assertEqual(len(wrapped), 2)
        self.assertTrue(all(cmd[0] == "bwrap" for cmd, _ in launched))
        self.assertTrue(all("UNRELATED_SECRET" not in env for _, env in launched))
        self.assertTrue(all(env.get("GATEWAY_KEY") == "provider-secret"
                            for _, env in launched))
        # 沙箱 env 声明清单 = 白名单化 runner_env：含出口密钥、
        # 不含宿主无关密钥（clearenv 后只带声明项）。
        self.assertTrue(all(e.get("GATEWAY_KEY") == "provider-secret"
                            and "UNRELATED_SECRET" not in e
                            for e in declared))

    def test_resumed_sandbox_session_uses_durable_existing_identity(self):
        launched: list[list[str]] = []
        recorded: list[tuple] = []

        class Store:
            def get(self, topic, key):
                return "existing-sid"

            def record(self, *args):
                recorded.append(args)

        def runner(cmd, *args, **kwargs):
            launched.append(list(cmd))
            return 0, "DONE"

        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.object(SB, "wrap_quad", side_effect=lambda a, c, **k: (a, "test")), \
                patch.object(SESS, "session_exists", return_value=True), \
                patch.object(SESS, "latest_session_id", return_value=""), \
                patch.object(SESS, "usage", return_value=(10, 2)), \
                patch("agent_stack.runtime.capacity.acquire_session_slot", return_value=True), \
                patch("agent_stack.runtime.capacity.release_session_slot"):
            SESS.set_llm(FakeLLM(), FakeProvs())
            SESS.set_runner(runner)
            try:
                result = SESS.run("executor", "continue", self.wt,
                                  session=("topic", "key"), store=Store(),
                                  model="model-a", toolsets="terminal", sandbox=True)
            finally:
                SESS.set_runner(None)
                SESS.set_llm(None)
        self.assertEqual(result.rc, 0, result.error)
        self.assertEqual(result.session_id, "existing-sid")
        self.assertIn("--resume", launched[0])
        self.assertEqual(recorded[0][2], "existing-sid")

    def test_session_without_persistent_identity_fails_closed(self):
        launched: list[list[str]] = []

        def runner(cmd, *args, **kwargs):
            launched.append(list(cmd))
            return 0, "DONE"

        from agent_stack.agents import shell as SHELL
        hermes_shell = SHELL.ShellDecision(
            "cli", None, {"shell": "default", "backend": "cli", "agent": "hermes"})
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.object(SB, "wrap_quad", side_effect=lambda a, c, **k: (a, "test")), \
                patch("agent_stack.agents.shell.resolve", return_value=hermes_shell), \
                patch.object(SESS, "latest_session_id", return_value=""), \
                patch("agent_stack.runtime.capacity.acquire_session_slot", return_value=True), \
                patch("agent_stack.runtime.capacity.release_session_slot"):
            SESS.set_llm(FakeLLM(), FakeProvs())
            SESS.set_runner(runner)
            try:
                result = SESS.run("executor", "do work", self.wt,
                                  model="model-a", toolsets="terminal", sandbox=True)
            finally:
                SESS.set_runner(None)
                SESS.set_llm(None)
        self.assertEqual(result.rc, 1)
        self.assertIn("未持久化 session id", result.error)
        self.assertEqual(len(launched), 1)

    def test_final_review_missing_bwrap_never_launches(self):
        from agent_stack.agents.base import AgentTask
        from agent_stack.agents.checker import Checker
        from agent_stack.agents.context import Budget

        launched: list[list[str]] = []

        def runner(cmd, *args, **kwargs):
            launched.append(list(cmd))
            return 0, "DONE"

        class Store:
            def get(self, topic, key):
                return ""

            def record(self, *args, **kwargs):
                pass

        class Tracker:
            def budget(self, session_id):
                return Budget(session_id=session_id)

        task = AgentTask(goal="终审", cwd=self.wt, write_set=[],
                         session=("topic", "checker:final"), topic="topic")
        # 强制走 Linux bwrap 准入分支，使"BWRAP 缺失即拒绝"的断言在
        # macOS 上也确定（mac 原生 Seatbelt 的 fail-closed 由
        # test_sandbox_macos.py 覆盖）。
        with patch.object(SB, "backend_name", return_value="bwrap"), \
                patch.object(SB, "BWRAP", None), \
                patch("agent_stack.runtime.capacity.acquire_session_slot", return_value=True), \
                patch("agent_stack.runtime.capacity.release_session_slot"):
            SESS.set_llm(FakeLLM(), FakeProvs())
            SESS.set_runner(runner)
            try:
                verdict, raw = Checker(gate="final").inspect(
                    task, store=Store(), tracker=Tracker(), log=lambda m: None)
            finally:
                SESS.set_runner(None)
                SESS.set_llm(None)
        self.assertEqual(launched, [])
        self.assertTrue(verdict.infra)
        self.assertIn("bwrap", raw + " ".join(verdict.reasons))

    def test_session_missing_bwrap_never_launches(self):
        launched: list[list[str]] = []

        def runner(cmd, *args, **kwargs):
            launched.append(list(cmd))
            return 0, "DONE"

        # 强制走 Linux bwrap 准入分支，使"BWRAP 缺失即拒绝"的断言在
        # macOS 上也确定（mac 原生 Seatbelt 的 fail-closed 由
        # test_sandbox_macos.py 覆盖）。
        with patch.object(SB, "backend_name", return_value="bwrap"), \
                patch.object(SB, "BWRAP", None), \
                patch("agent_stack.runtime.capacity.acquire_session_slot", return_value=True), \
                patch("agent_stack.runtime.capacity.release_session_slot"):
            SESS.set_llm(FakeLLM(), FakeProvs())
            SESS.set_runner(runner)
            try:
                result = SESS.run("executor", "do work", self.wt,
                                  model="model-a", toolsets="terminal", sandbox=True)
            finally:
                SESS.set_runner(None)
                SESS.set_llm(None)
        self.assertEqual(result.rc, 1)
        self.assertIn("未安装 bwrap", result.error)
        self.assertEqual(launched, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
