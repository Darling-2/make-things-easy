#!/usr/bin/env python3
"""沙箱声明核验独立回归（B4-r2c）：SANDBOXED_ENV 必须被内核事实核验。

运行：python3 tests/unit/test_sandbox_claim.py
B0a 实锤：env 可静默解除沙箱——NSpid 多层（bwrap --unshare-pid 的必然
产物）才承认「已在沙箱内」；伪造声明照常包一层 fail-closed。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))

from agent_stack.runtime import sandbox as SB  # noqa: E402


class SandboxClaimTests(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop(SB.SANDBOXED_ENV, None)

    def tearDown(self):
        os.environ.pop(SB.SANDBOXED_ENV, None)
        if self._old is not None:
            os.environ[SB.SANDBOXED_ENV] = self._old

    def test_nspid_false_on_plain_host(self):
        """普通主机（无 pid ns）→ False：保守不承认沙箱声明。"""
        self.assertIs(SB._in_pid_namespace(), False)

    def test_forged_claim_still_wraps(self):
        """env 声明沙箱但 NSpid 单层（伪造）→ 不承认，照常 bwrap 包一层。"""
        if not SB.BWRAP:
            self.skipTest("bwrap 未安装（非目标机）")
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "_in_pid_namespace", return_value=False):
            argv, note = SB.wrap("true", Path("/tmp"))
        self.assertEqual(argv[0], SB.BWRAP,
                         "伪造声明必须仍被 bwrap 包住（fail-closed）")
        self.assertNotIn("已在沙箱内", note)

    def test_honest_claim_skips_nesting(self):
        """真在 pid ns（NSpid 多层，patch 模拟内核事实）→ 不重复套娃。"""
        if not SB.BWRAP:
            self.skipTest("bwrap 未安装（非目标机）")
        os.environ[SB.SANDBOXED_ENV] = "1"
        with patch.object(SB, "_in_pid_namespace", return_value=True):
            argv, note = SB.wrap("true", Path("/tmp"))
        self.assertEqual(argv, ["/bin/sh", "-c", "true"])
        self.assertIn("已在沙箱内", note)

    def test_no_env_no_skip(self):
        """无声明 → 恒包一层（基线行为）。"""
        if not SB.BWRAP:
            self.skipTest("bwrap 未安装（非目标机）")
        argv, _ = SB.wrap("true", Path("/tmp"))
        self.assertEqual(argv[0], SB.BWRAP)


def _mounts(argv, flag):
    """argv 里 flag 的 (src, dst) 对。"""
    return [(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv)
            if a == flag and i + 2 < len(argv)]


class MinimalVisibilityTests(unittest.TestCase):
    """默认拒绝：verify / strict / 非 strict 都不全盘只读，降级不静默。

    以 argv 构造断言为主（bwrap 在部分主机不可用）；最后一项在
    bwrap 真能建命名空间时做真实执行核验。
    """

    def setUp(self):
        self._old = {k: os.environ.pop(k, None)
                     for k in (SB.SANDBOXED_ENV, SB.REQUIRE_NETNS_ENV)}
        self._tmp = tempfile.TemporaryDirectory()
        self.wd = Path(self._tmp.name) / "wd"
        self.wd.mkdir()

    def tearDown(self):
        self._tmp.cleanup()
        for k, v in self._old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def _wrap(self, netns=True, **kw):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=netns):
            return SB.wrap("true", self.wd, **kw)

    def test_verify_argv_is_minimal_not_full_host(self):
        argv, note = self._wrap()
        # 负向：没有任何把宿主根挂进沙箱的 bind
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        # tmpfs 根 + 系统必需路径只读 + 根收口只读
        self.assertIn("--tmpfs", argv)
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/")
        for path in ("/usr", "/lib", "/lib64", "/bin", "/sbin",
                     "/etc/ssl", "/etc/resolv.conf", "/etc/passwd",
                     "/etc/group"):
            self.assertIn((path, path), _mounts(argv, "--ro-bind-try"), path)
        self.assertIn(("/",), [(argv[i + 1],) for i, a in enumerate(argv)
                                if a == "--remount-ro"])
        # HOME 是 tmpfs 里的空目录，宿主 HOME 不进 argv
        home_i = argv.index("HOME")
        self.assertEqual(argv[home_i - 1], "--setenv")
        self.assertEqual(argv[home_i + 1], SB.SANDBOX_HOME)
        self.assertNotIn(str(Path.home()), argv)
        # wd 与 pydeps 仍挂（点名可见），netns 可用时真隔离、无警告
        self.assertIn((str(self.wd), str(self.wd)), _mounts(argv, "--bind"))
        self.assertIn("--unshare-net", argv)
        self.assertEqual(note, "bwrap 已隔离")

    def test_verify_read_only_paths_still_mounted(self):
        extra = Path(self._tmp.name) / "material"
        extra.mkdir()
        argv, _ = self._wrap(read_only_paths=(extra,))
        self.assertIn((str(extra), str(extra)), _mounts(argv, "--ro-bind"))

    def test_netns_unavailable_warns_in_note_not_silent(self):
        argv, note = self._wrap(netns=False)
        self.assertNotIn("--unshare-net", argv)
        self.assertTrue(note.startswith("bwrap 已隔离"), note)
        self.assertIn("警告", note)
        self.assertIn("网络未隔离", note)

    def test_require_netns_refuses_when_unavailable(self):
        os.environ[SB.REQUIRE_NETNS_ENV] = "1"
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=False):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap("true", self.wd)
            # 显式允许联网是调用方的 opt-in，不受 REQUIRE 影响
            _argv, note = SB.wrap("true", self.wd, allow_network=True)
        self.assertEqual(note, "bwrap 已隔离")

    def test_allow_network_opt_in_has_no_warning(self):
        argv, note = self._wrap(netns=False, allow_network=True)
        self.assertNotIn("--unshare-net", argv)
        self.assertEqual(note, "bwrap 已隔离")

    def test_root_as_workspace_is_refused(self):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap("true", Path("/"))

    def test_wrap_argv_non_strict_is_minimal(self):
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_netns_ok", return_value=False):
            argv, note = SB.wrap_argv(["/bin/true"], self.wd,
                                      allow_network=False)
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        self.assertEqual(argv[argv.index("HOME") + 1], SB.SANDBOX_HOME)
        self.assertIn("网络未隔离", note)

    def test_wrap_argv_strict_is_minimal_not_full_host(self):
        # strict Quad 同样默认拒绝最小可见：无全盘只读、无 secret mask，
        # 叠加 userns/cap-drop；/bin/true 在系统路径内无降级。
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv(["/bin/true"], self.wd, strict=True)
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/")
        for flag in ("--unshare-user", "--unshare-ipc", "--unshare-uts",
                     "--cap-drop"):
            self.assertIn(flag, argv)
        self.assertIn(("/",), [(argv[i + 1],) for i, a in enumerate(argv)
                                if a == "--remount-ro"])
        self.assertEqual(note, "bwrap 已隔离（strict 最小可见）")

    def test_strict_mounts_toolchain_closure(self):
        # agent 二进制目录 + 符号链接目标目录 + venv 根都进闭包只读挂载。
        venv = Path(self._tmp.name) / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
        exe = venv / "bin" / "myagent"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        linkbin = Path(self._tmp.name) / "linkbin"
        linkbin.mkdir()
        (linkbin / "myagent").symlink_to(exe)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv([str(linkbin / "myagent")], self.wd,
                                      strict=True)
        ro = _mounts(argv, "--ro-bind")
        self.assertIn((str(linkbin), str(linkbin)), ro)
        self.assertIn((str(venv / "bin"), str(venv / "bin")), ro)
        self.assertIn((str(venv), str(venv)), ro)
        self.assertNotIn("降级", note)

    def test_strict_unresolvable_agent_degrades_explicitly(self):
        # 负向：闭包解析不了 → note 明示降级 + obslog 事件 + 计数，
        # 且仍然最小可见（不回退全盘）。
        from agent_stack.ports import obslog
        before = obslog.counters().get(
            "agent_stack_sandbox_strict_degraded_total", 0)
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: ""}):
            argv, note = SB.wrap_argv(["no-such-agent-xyz"], self.wd,
                                      strict=True)
        self.assertIn("降级", note)
        self.assertIn("未回退全盘", note)
        for flag in ("--ro-bind", "--bind", "--ro-bind-try"):
            self.assertNotIn(("/", "/"), _mounts(argv, flag), flag)
        after = obslog.counters().get(
            "agent_stack_sandbox_strict_degraded_total", 0)
        self.assertEqual(after, before + 1)

    def test_strict_env_ro_paths_named_only(self):
        # 显式点名路径挂入；点名根目录/不存在路径拒绝并降级明示。
        extra = Path(self._tmp.name) / "runtime"
        extra.mkdir()
        env_val = os.pathsep.join(
            ["/", str(Path(self._tmp.name) / "missing"), str(extra)])
        with patch.object(SB, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(SB, "_USERNS_OK", True), \
                patch.dict(os.environ, {SB.TOOLCHAIN_RO_ENV: env_val}):
            argv, note = SB.wrap_argv(["/bin/true"], self.wd, strict=True)
        self.assertIn((str(extra), str(extra)), _mounts(argv, "--ro-bind"))
        self.assertNotIn(("/", "/"), _mounts(argv, "--ro-bind"))
        self.assertIn("降级", note)
        self.assertIn("根目录被拒绝", note)

    @unittest.skipUnless(SB.BWRAP, "bwrap 未安装（非目标机）")
    def test_real_minimal_execution(self):
        secret = Path(self._tmp.name) / "secret.txt"
        secret.write_text("must-not-be-visible\n", encoding="utf-8")
        probe_argv, _ = SB.wrap("true", self.wd)
        probe = subprocess.run(probe_argv, capture_output=True, text=True,
                               timeout=30)
        if probe.returncode != 0:
            self.skipTest(f"bwrap 本机建不了命名空间：{probe.stderr[:160]}")
        git_check = "git --version >/dev/null && " if shutil.which("git") else ""
        cmd = (f"test \"$HOME\" = {SB.SANDBOX_HOME} && "
               "python3 -c 'import ssl' && " + git_check +
               "test ! -e ../secret.txt && touch ok")
        argv, _ = SB.wrap(cmd, self.wd)
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.wd / "ok").exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
