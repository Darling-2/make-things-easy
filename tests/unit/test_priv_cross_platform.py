#!/usr/bin/env python3
"""特权动作层的三平台能力边界测试（S4b）。

锁定：
* Linux 只有在 sudo + 受控 helper 都就位时才 ``available()``，并给出缺失原因；
* macOS/Windows 绝不因 sudo/runas 存在而误报可用，``explain/capability`` 写清
  平台不支持与管理员安装路径；
* 执行前闸门 ``require_available`` / ``enforce=True`` 在不可用时抛
  ``PrivilegeUnavailable``，且不产生任何特权 argv；
* 纯翻译 ``docker()`` 仍保持 list 契约与未覆盖写法拒绝（P5 语义）；
* ``scripts/priv-exec`` 保持 Linux 白名单/denylist，且在非 Linux 直接拒绝。

本机 macOS 可真实跑（helper 不存在）；Windows 真机由 CI 用同一套断言覆盖。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.runtime import priv as P  # noqa: E402

PRIV_EXEC = P.PRIV_EXEC


def _usable_bash(*, require_non_linux: bool = False) -> str | None:
    """找一个**真能执行**的 bash 可执行文件。

    Windows 上 ``shutil.which("bash")`` 可能命中 ``System32\\bash.exe`` 的
    WSL 占位：本机没装发行版时它静默失败（stderr 为空、rc 非 0），旧用例
    因此拿不到守卫输出。这里优先 Git for Windows 自带的 MSYS bash，再用
    ``bash -c "uname -s"`` 实测可用性；WSL 内核（uname=Linux）在需要验证
    “非 Linux 拒绝”时不算数。
    """
    candidates: list[str] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(str(Path(base) / "Git" / "usr" / "bin" / "bash.exe"))
    candidates += [
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files (x86)\Git\usr\bin\bash.exe",
    ]
    on_path = shutil.which("bash")
    if on_path:
        candidates.append(on_path)

    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        try:
            probe = subprocess.run(
                [cand, "-c", "uname -s"], capture_output=True,
                text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode != 0:
            continue
        kernel = (probe.stdout or "").strip()
        if require_non_linux and kernel == "Linux":
            # WSL 里 uname 是 Linux：守卫按设计不触发，无法在该环境验证
            # “原生非 Linux 主机拒绝”，继续找原生 Git bash。
            continue
        return cand
    return None


#: 可用于“非 Linux 守卫”真机执行的 bash（Linux 宿主自身会在测试体内 skip）。
_NATIVE_BASH = _usable_bash(require_non_linux=True)
#: 仅做语法检查时，任意可用 bash（含 WSL）都可以。
_ANY_BASH = _usable_bash()


class CapabilityBoundaryTests(unittest.TestCase):
    def test_darwin_and_windows_never_available_even_with_sudo(self):
        expect_label = {"darwin": "macOS", "win32": "Windows"}
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform), \
                    patch.object(shutil, "which", return_value="/usr/bin/sudo"), \
                    patch.object(os.path, "exists", return_value=True):
                self.assertFalse(P.available(platform))
                cap = P.capability(platform)
                self.assertFalse(cap["available"])
                self.assertIsNone(cap["helper"],
                                  "非 Linux 不应声称存在 Linux helper 路径")
                self.assertEqual(cap["detail"], "")
                self.assertTrue(cap["reason"])
                self.assertIn(expect_label[platform], cap["reason"])
                # explain 与 capability.reason 一致且非空。
                self.assertEqual(P.explain(platform), cap["reason"])

    def test_unknown_platform_fails_closed(self):
        self.assertFalse(P.available("plan9"))
        self.assertTrue(P.explain("plan9"))
        with self.assertRaises(P.PrivilegeUnavailable):
            P.require_available("plan9")

    def test_linux_ready_requires_sudo_and_executable_helper(self):
        with patch.object(P, "_linux_ready", return_value=(True, "")):
            self.assertTrue(P.available("linux"))
            cap = P.capability("linux")
            self.assertEqual(cap["helper"], PRIV_EXEC)
            self.assertEqual(cap["reason"], "")
            self.assertIn(PRIV_EXEC, cap["detail"])
            # 就绪时 explain 为空阻塞原因，detail 给出可读说明。
            self.assertEqual(P.explain("linux"), "")
            self.assertTrue(P.check("linux")[0])

        with patch.object(P, "_linux_ready",
                          return_value=(False, "未找到 sudo")):
            self.assertFalse(P.available("linux"))
            self.assertIn("sudo", P.explain("linux"))
            self.assertIsNone(P.capability("linux")["helper"])

    def test_require_available_raises_on_non_linux_and_missing_helper(self):
        for platform in ("darwin", "win32"):
            with self.assertRaises(P.PrivilegeUnavailable) as ctx:
                P.require_available(platform)
            self.assertIn("helper", str(ctx.exception))

        with patch.object(P, "_linux_ready",
                          return_value=(False, "helper 不存在")):
            with self.assertRaises(P.PrivilegeUnavailable):
                P.require_available("linux")

        with patch.object(P, "_linux_ready", return_value=(True, "")):
            self.assertIsNone(P.require_available("linux"))

    def test_check_returns_bool_and_reason_tuple(self):
        ok, reason = P.check("darwin")
        self.assertFalse(ok)
        self.assertTrue(reason)
        with patch.object(P, "_linux_ready", return_value=(True, "")):
            ok, reason = P.check("linux")
            self.assertTrue(ok)
            self.assertEqual(reason, "")


class TranslationContractTests(unittest.TestCase):
    """纯翻译层：默认不执行、不因为平台缺 helper 而改变 list 契约。"""

    def test_default_docker_translation_returns_argv_on_any_platform(self):
        # 即使在 macOS（helper 不存在），结构翻译仍返回受控 argv；
        # 真正的执行失败由 exec 层（helper 缺失/非零退出）承担。
        argv = P.docker(["docker", "stats"])
        self.assertEqual(argv[:3], ["sudo", "-n", PRIV_EXEC])
        self.assertEqual(argv[-1], "docker-stats")
        self.assertEqual(
            P.docker(["docker", "inspect", "freellmapi"])[-2:],
            ["docker-inspect", "freellmapi"])

    def test_bad_forms_raise_unsupported_regardless_of_platform(self):
        for bad in (["docker", "run", "alpine"],
                    ["docker", "exec", "x"],
                    ["docker", "update", "--cpus", "1", "x"],
                    ["docker", "restart", "a", "b"],
                    ["not-docker"]):
            with self.subTest(bad=bad):
                with self.assertRaises(P.Unsupported):
                    P.docker(bad)

    def test_enforce_raises_on_non_linux_and_never_returns_argv(self):
        # 显式以 macOS 平台执行闸门：无论测试机是否 Linux 部署了 helper，
        # 非 Linux 都必须拒绝。
        with self.assertRaises(P.PrivilegeUnavailable):
            P.docker(["docker", "stats"], enforce=True, platform="darwin")
        with self.assertRaises(P.PrivilegeUnavailable):
            P.sudo_priv("docker-ps", enforce=True, platform="win32")

    def test_enforce_raises_when_linux_helper_missing(self):
        with patch.object(P, "_linux_ready",
                          return_value=(False, "helper 不存在")):
            with self.assertRaises(P.PrivilegeUnavailable):
                P.docker(["docker", "ps"], enforce=True, platform="linux")

    def test_enforce_success_on_linux_ready(self):
        with patch.object(P, "_linux_ready", return_value=(True, "")):
            argv = P.docker(["docker", "ps"], enforce=True, platform="linux")
            self.assertEqual(argv[-1], "docker-ps")
            self.assertEqual(
                P.sudo_priv("apt-list", enforce=True,
                            platform="linux")[-1], "apt-list")

    def test_privilege_unavailable_is_unsupported_subclass(self):
        # 既有 except Unsupported 兜底（health/checkpoint 等）仍能捕获。
        self.assertTrue(issubclass(P.PrivilegeUnavailable, P.Unsupported))

    def test_allowed_containers_unchanged(self):
        self.assertEqual(
            P.ALLOWED_CONTAINERS,
            ("freellmapi", "g4f", "magpie", "omniroute", "omniroute-shim"))


class PrivExecScriptTests(unittest.TestCase):
    """scripts/priv-exec 静态安全语义 + 非 Linux 守卫真机执行。"""

    @classmethod
    def setUpClass(cls):
        cls.script = ROOT / "scripts" / "priv-exec"
        cls.text = cls.script.read_text(encoding="utf-8")

    def test_linux_whitelist_and_denylist_static(self):
        # 白名单容器与内存边界保留。
        self.assertIn("freellmapi", self.text)
        self.assertIn("omniroute-shim", self.text)
        self.assertIn("MEM_MIN=134217728", self.text)
        self.assertIn("MEM_MAX=2147483648", self.text)
        # 系统底座 denylist：内核/glibc/sudo/ssh/docker 等。
        for token in ("libc6", "sudo", "openssh-server", "docker",
                      "containerd", "systemd", "grub"):
            self.assertIn(token, self.text, f"denylist 缺少 {token}")
        # 未知子命令仍走 deny（exit 3）。
        self.assertIn("未知子命令", self.text)

    def test_platform_guard_precedes_docker_actions(self):
        # 非 Linux 守卫必须出现在第一次真正 exec/动作分发之前。
        guard = self.text.find('uname -s')
        case = self.text.find('case "$cmd"')
        self.assertGreater(guard, 0)
        self.assertLess(guard, case, "平台守卫必须在 case 分发之前")
        self.assertIn("仅支持 Linux", self.text)

    @unittest.skipUnless(
        sys.platform.startswith("linux") or _NATIVE_BASH,
        "需要可执行的原生非 Linux bash（如 Git for Windows 的 bash.exe）；"
        "WSL 占位或本机确实没有 bash 时跳过")
    def test_non_linux_run_refuses_without_docker_action(self):
        if sys.platform.startswith("linux"):
            self.skipTest("Linux 上守卫不触发（语义保持）")
        self.assertIsNotNone(_NATIVE_BASH)
        # 用 POSIX 形式的脚本路径，Git Bash 才能正确识别 Windows 盘符。
        script_arg = self.script.as_posix() if os.name == "nt" else str(self.script)
        proc = subprocess.run(
            [_NATIVE_BASH, script_arg, "docker-ps"],
            capture_output=True, text=True, timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Linux", proc.stderr)
        # 拒绝信息里不应出现真实 docker 输出（无 docker ps 表格头）。
        self.assertNotIn("NAMES", proc.stdout)

    def test_script_is_bash_syntax_valid(self):
        bash = _ANY_BASH
        if not bash:
            self.skipTest("无可用 bash（含 Git for Windows / WSL）")
        script_arg = self.script.as_posix() if os.name == "nt" else str(self.script)
        proc = subprocess.run([bash, "-n", script_arg],
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class ScriptShimTests(unittest.TestCase):
    def test_scripts_priv_shim_forwards_new_capability_api(self):
        # scripts/priv.py 是兼容壳；显式函数转发调用，新增能力函数经
        # PEP562 __getattr__ 转发到真实模块。
        sys.path.insert(0, str(ROOT / "scripts"))
        import priv as shim  # type: ignore

        for name in ("available", "explain", "capability", "require_available",
                     "check", "PrivilegeUnavailable", "docker", "sudo_priv"):
            self.assertTrue(hasattr(shim, name), f"scripts/priv.py 缺少 {name}")

        # 显式 available 包装与真实模块行为一致。
        for platform in ("darwin", "win32", "linux"):
            self.assertEqual(shim.available(platform), P.available(platform))
        # PEP562 透传的函数直接是真实对象。
        self.assertIs(shim.explain, P.explain)
        self.assertIs(shim.capability, P.capability)
        self.assertIs(shim.PrivilegeUnavailable, P.PrivilegeUnavailable)


if __name__ == "__main__":
    unittest.main(verbosity=2)
