#!/usr/bin/env python3
"""Windows 原生入口与 POSIX 入口一致性的跨平台测试（S4b）。

- 静态断言三个入口文件的关键机制（路径引号、参数透传、Python 选择、
  PYTHONPATH 注入、不使用 shell=True）；
- 在本机（macOS/Linux）真跑跨平台 Python launcher 的核心子命令，证明不是
  空壳；
- Windows 真机 `cmd /c agent-stack.cmd --help` 与 PowerShell 用例仅在
  win32 CI 执行（本机无法运行 .cmd/.ps1）。

POSIX 入口 ``bin/agent-stack`` 归 S3a 服务段 owner，本测试只读取、不修改它。
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "bin"
LAUNCHER = BIN / "agent-stack.py"
CMD = BIN / "agent-stack.cmd"
PS1 = BIN / "agent-stack.ps1"

SPEC = importlib.util.spec_from_file_location("agent_stack_launcher", LAUNCHER)
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)  # type: ignore[union-attr]


class EntrypointStaticTests(unittest.TestCase):
    def test_three_entry_files_exist(self):
        for path in (LAUNCHER, CMD, PS1):
            self.assertTrue(path.is_file(), f"缺少入口文件 {path}")

    def test_python_launcher_markers(self):
        text = LAUNCHER.read_text(encoding="utf-8")
        # 环境与根解析
        for token in ("AGENT_STACK_PYSRC", "AGENT_STACK_ROOT", "PYTHONPATH",
                      "AGENT_STACK_HOME", "scripts/flow.py", "MIN_PY = (3, 10)"):
            self.assertIn(token, text, f"launcher 缺少 {token}")
        # 核心命令映射（至少 result/brief/status/flow/setup）。
        for cmd in ("result", "brief", "status", "flow", "setup"):
            self.assertIn(cmd, text, f"launcher 未覆盖核心命令 {cmd}")
        # 子进程必须用 list argv（无 shell=True），路径含空格才安全。
        self.assertNotIn("shell=True", text)
        self.assertIn("subprocess.run([*prefix, *argv]", text)

    def test_cmd_uses_quoted_self_path_and_passthrough(self):
        text = CMD.read_text(encoding="utf-8")
        # %~dp0 是脚本所在目录；路径必须加引号以兼容空格。
        self.assertIn("%~dp0agent-stack.py", text)
        self.assertIn('"%STACK_PY%"', text)
        # 参数原样透传、退出码回传、优先 py 启动器。
        self.assertIn("%*", text)
        self.assertIn("exit /b %errorlevel%", text)
        self.assertIn("py -3", text)
        # 线性脚本：不得有 label/goto 或括号代码块（LF 行尾下 cmd.exe 更稳）。
        code_lines = [
            ln for ln in text.splitlines()
            if ln.strip() and not ln.strip().lower().startswith("rem")
        ]
        for ln in code_lines:
            self.assertNotIn("goto", ln.lower(), ln)
            self.assertNotIn("(", ln, f"存在括号代码块: {ln}")
            self.assertNotIn(")", ln, f"存在括号代码块: {ln}")

    def test_ps1_uses_script_root_and_splat_args(self):
        text = PS1.read_text(encoding="utf-8")
        self.assertIn("$PSScriptRoot", text)
        self.assertIn("agent-stack.py", text)
        # @args 原样透传；退出码回传。
        self.assertIn("@args", text)
        self.assertIn("$LASTEXITCODE", text)
        self.assertIn("py -3", text)


class EnvPreparationTests(unittest.TestCase):
    def test_prepare_env_injects_src_and_preserves_home(self):
        tmp_home = tempfile.mkdtemp(prefix="agent-stack-home-")
        with unittest.mock.patch.dict(os.environ, {
                "PYTHONPATH": "/existing/site-packages",
                "AGENT_STACK_HOME": tmp_home,
                "AGENT_STACK_ROOT": "/should-be-overridden",
                "PYTHONIOENCODING": "utf-8"}):
            env = launcher._prepare_env(ROOT)
            # PYTHONPATH 前置 src，且保留调用方已有条目。
            self.assertIn(str(ROOT / "src"), env["PYTHONPATH"])
            self.assertIn("/existing/site-packages", env["PYTHONPATH"])
            self.assertEqual(env["AGENT_STACK_PYSRC"], str(ROOT / "src"))
            self.assertEqual(env["AGENT_STACK_ROOT"], str(ROOT))
            # 调用方设置的 AGENT_STACK_HOME 绝不被覆盖。
            self.assertEqual(env["AGENT_STACK_HOME"], tmp_home)
            self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_prepare_env_does_not_invent_home(self):
        # 调用方未设置 AGENT_STACK_HOME 时，启动器不擅自写入默认值
        # （数据根由上层/CLI 决定，与 POSIX 入口保持一致）。
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_STACK_HOME", None)
            env = launcher._prepare_env(ROOT)
            self.assertNotIn("AGENT_STACK_HOME", env)

    def test_root_resolution_honors_agent_stack_root(self):
        # 显式 AGENT_STACK_ROOT 优先。
        with unittest.mock.patch.dict(os.environ,
                                      {"AGENT_STACK_ROOT": str(ROOT)}):
            self.assertEqual(launcher._root(), ROOT.resolve())
        # 缺省为 bin 的上级（本仓库根）。
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_STACK_ROOT", None)
            self.assertEqual(launcher._root(), ROOT.resolve())


class LauncherRealRunTests(unittest.TestCase):
    """本机真跑 Python launcher（macOS/Linux），不 mock 业务。"""

    def _run(self, *args, env_extra=None):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("AGENT_STACK_HOME",
                       tempfile.mkdtemp(prefix="agent-stack-test-home-"))
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(LAUNCHER), *args],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)

    def test_help_exit_zero_and_lists_core_commands(self):
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for needle in ("result", "brief", "status", "flow"):
            self.assertIn(needle, proc.stdout)

    def test_version(self):
        proc = self._run("version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("agent-stack "), proc.stdout)

    def test_result_help_delegates_to_flow(self):
        # result --help 由 scripts/flow.py 的 argparse 处理，rc=0。
        proc = self._run("result", "--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.strip() or proc.stderr.strip())

    def test_unknown_command_fails_closed_nonzero(self):
        proc = self._run("definitely-not-a-real-command-xyz")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("尚未移植", proc.stderr)

    def test_flow_alias_phases(self):
        # 走 flow 分发的只读子命令，验证 PYTHONPATH/转发链路真实可用。
        proc = self._run("flow", "phases", "--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)


@unittest.skipUnless(sys.platform == "win32", "Windows cmd.exe 真机 CI")
class WindowsNativeRealTests(unittest.TestCase):
    def test_cmd_help(self):
        proc = subprocess.run(
            ["cmd", "/c", str(CMD), "--help"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("agent-stack", proc.stdout)

    def test_ps1_help(self):
        ps = shutil.which("pwsh") or shutil.which("powershell")
        if ps is None:
            self.skipTest("无 pwsh")
        proc = subprocess.run(
            [ps, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(PS1), "--help"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
