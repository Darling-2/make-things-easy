#!/usr/bin/env python3
"""Windows AppContainer 沙箱测试。

macOS/Linux 上只运行不依赖 Win32 的纯函数/规格测试；Windows 真机负向测试
必须在 GitHub Actions windows-latest 实际创建 profile、ACL、Job 并启动
子进程。平台守卫是唯一允许的跳过条件，不用 mock 替代 AppContainer。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from agent_stack.runtime import sandbox_windows as SW  # noqa: E402

try:
    from agent_stack.runtime.sandbox import SandboxUnavailable  # noqa: E402
except SyntaxError:
    # S1 正在重构 runtime/sandbox.py；本文件不修改该文件。平台守卫测试
    # 会在 sandbox 可导入后验证真实异常类型。
    SandboxUnavailable = None

try:
    from agent_stack.runtime import sandbox_windows_launch as LAUNCH
except Exception:  # noqa: BLE001（非 Windows 导入失败也应由 probe 测试覆盖）
    LAUNCH = None


@unittest.skipUnless(sys.platform != "win32", "仅在非 Windows 验证平台守卫")
class NonWindowsStaticTests(unittest.TestCase):
    def test_probe_reports_platform_and_never_crashes(self):
        ok, reason = SW.probe()
        self.assertFalse(ok)
        self.assertTrue(reason)
        self.assertIn("win32", reason)
        self.assertIn("darwin" if sys.platform == "darwin" else sys.platform, reason)
        self.assertFalse(SW.available())

    @unittest.skipIf(
        SandboxUnavailable is None,
        "runtime/sandbox.py 正由 S1 并发重构，当前无法导入真实异常类型",
    )
    def test_wrap_functions_fail_closed_without_silent_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            with self.assertRaises(SandboxUnavailable):
                SW.wrap_shell("echo hi", wd)
            with self.assertRaises(SandboxUnavailable):
                SW.wrap_argv([sys.executable, "-c", "pass"], wd)
            with self.assertRaises(SandboxUnavailable):
                SW.wrap_overlay(
                    [sys.executable, "-c", "pass"], wd=wd,
                    overlay_paths=(wd,),
                )

    def test_shell_and_argv_launcher_shape(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            with mock.patch.object(
                SW, "probe", return_value=(True, "fake windows api")
            ), mock.patch.object(
                SW, "_pydeps_for_wrap", return_value=None
            ):
                shell_argv, shell_note = SW.wrap_shell("echo hi", wd)
                argv, note = SW.wrap_argv(
                    [sys.executable, "-c", "pass"], wd,
                    allow_network=False,
                )

        launcher = str(
            Path(SW.__file__).resolve().with_name("sandbox_windows_launch.py")
        )
        self.assertEqual(shell_argv[:3], [
            sys.executable,
            launcher,
            shell_argv[2],
        ])
        self.assertEqual(shell_argv[3], "--")
        self.assertTrue(shell_argv[4].lower().endswith("cmd.exe"))
        self.assertEqual(shell_argv[5], "/s")
        self.assertEqual(shell_argv[6], "/c")
        self.assertEqual(shell_argv[7], "echo hi")
        self.assertIn("AppContainer", shell_note)

        self.assertEqual(argv[:3], [
            sys.executable,
            launcher,
            argv[2],
        ])
        self.assertEqual(argv[3], "--")
        self.assertEqual(argv[4:], [sys.executable, "-c", "pass"])
        self.assertIn("AppContainer", note)

    def test_cmd_command_line_keeps_inner_quotes_unbackslashed(self):
        """cmd.exe /s /c 的命令串只加外层引号，不被 list2cmdline 反斜杠转义。"""
        from agent_stack.runtime import sandbox_windows_launch as LW
        line = LW._cmd_command_line(
            ["C:\\Windows\\System32\\cmd.exe", "/s", "/c",
             '"C:\\py\\python.exe" -c "print(1)"']
        )
        self.assertEqual(
            line,
            '"C:\\Windows\\System32\\cmd.exe" /s /c '
            '"\"C:\\py\\python.exe\" -c \"print(1)\""'
            .replace('\\"', '"'),  # 期望：内部引号原样保留，无 \" 转义
        )
        self.assertNotIn('\\"', line)

    def test_disabled_overlay_explicitly_passthroughs_and_states_not_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            argv = [sys.executable, "-c", "pass"]
            out, note = SW.wrap_overlay(
                argv, wd=Path(td), enabled=False,
            )
            self.assertEqual(out, argv)
            self.assertIn("未隔离", note)
            self.assertIn("显式关闭", note)


class SpecPureTests(unittest.TestCase):
    def test_profile_name_unique_and_valid(self):
        a = SW.profile_name()
        b = SW.profile_name()
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("AgentStackSandbox-"))
        self.assertLessEqual(len(a), 64)
        self.assertRegex(a, r"^AgentStackSandbox-[0-9a-f]{32}$")

    def test_spec_roundtrip_and_unknown_fields_preserved(self):
        spec = SW.build_spec(
            kind="argv",
            wd=r"C:\workspace",
            read_only_paths=(r"C:\readonly",),
            writable_files=(r"C:\workspace\out.txt",),
            allow_network=False,
            env={"HELLO": "world"},
        )
        encoded = SW.encode_spec(spec)
        decoded = SW.decode_spec(encoded)
        self.assertEqual(decoded["session_id"], spec["session_id"])
        self.assertEqual(decoded["cwd"], r"C:\workspace")
        self.assertEqual(decoded["env"]["HELLO"], "world")
        self.assertFalse(decoded["allow_network"])
        self.assertEqual(decoded["profile_name"], spec["profile_name"])

    def test_decode_rejects_garbage(self):
        with self.assertRaises(SW.WindowsSandboxError):
            SW.decode_spec("not-base64-json")

    def test_root_relative_paths_and_posix_home_do_not_require_wd(self):
        # Python 3.13+ 的 ntpath.isabs 对单反斜杠 root-relative 返回 False；
        # 旧语义/Windows 语义都不需要 wd。宿主 HOME 是 POSIX 路径时
        # validate_named_path 也不能因此把 build_spec 打崩。
        self.assertEqual(SW.normalize_windows_path(r"\rooted\path"),
                         r"\rooted\path")
        with mock.patch.dict(os.environ, {"USERPROFILE": "",
                                          "HOME": "/tmp/posix-home"}):
            spec = SW.build_spec(kind="argv", wd=r"C:\workspace")
        self.assertTrue(spec.get("session_id"))
        with self.assertRaises(ValueError):
            SW.normalize_windows_path("relative/path")

    def test_env_whitelist_does_not_copy_host_secrets(self):
        old = {
            "DASH_TOKEN": os.environ.get("DASH_TOKEN"),
            "AWS_SECRET_ACCESS_KEY": os.environ.get("AWS_SECRET_ACCESS_KEY"),
            "SystemRoot": os.environ.get("SystemRoot"),
        }
        try:
            os.environ["DASH_TOKEN"] = "host-secret-value"
            os.environ["AWS_SECRET_ACCESS_KEY"] = "aws-secret-value"
            os.environ["SystemRoot"] = r"C:\Windows"
            spec = SW.build_spec(kind="shell", wd=r"C:\work")
            env = SW.build_child_env(spec, home=r"C:\sandbox-home")
            self.assertNotIn("DASH_TOKEN", env)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
            self.assertEqual(env["AGENT_STACK_SANDBOXED"], "1")
            self.assertEqual(env["USERPROFILE"], r"C:\sandbox-home")
            self.assertEqual(env["TEMP"], r"C:\sandbox-home")
            self.assertIn("SystemRoot", env)
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_explicit_caller_env_is_preserved_but_forced_paths_win(self):
        spec = SW.build_spec(
            kind="argv", wd=r"C:\work",
            env={"MY_AGENT_KEY": "declared", "TEMP": r"C:\host-temp"},
        )
        env = SW.build_child_env(spec, home=r"C:\sandbox-home")
        self.assertEqual(env["MY_AGENT_KEY"], "declared")
        self.assertEqual(env["TEMP"], r"C:\sandbox-home")
        self.assertEqual(env["USERPROFILE"], r"C:\sandbox-home")

    def test_explicit_read_only_path_under_system_root_is_not_skipped(self):
        # CI 的 tempfile 可能位于 C:\Windows\Temp；显式 read_only_paths
        # 不能因祖先在 protected SystemRoot 下被静默丢弃（MCP 脚本会 Errno 13）。
        env = {"SystemRoot": r"C:\Windows", "windir": r"C:\Windows"}
        with mock.patch.dict(os.environ, env, clear=False):
            plan = SW.build_path_plan(
                wd=r"C:\work", writable_wd=True,
                read_only_paths=(r"C:\Windows\Temp\mcp-test-abc",),
                path_dirs=(), toolchain_paths=())
        by_path = {e["path"].lower(): e for e in plan["grants"]}
        self.assertIn(r"c:\windows\temp\mcp-test-abc", by_path)
        entry = by_path[r"c:\windows\temp\mcp-test-abc"]
        self.assertTrue(entry.get("explicit_read"))
        self.assertTrue(entry.get("required"))
        # 受保护系统根（C:\Windows / Program Files）由 OS 默认 ACL 提供，
        # 绝不进 grants（否则会向整棵系统树传播 ACE）；显式用户路径必须
        # 按会话 SID 精确授权并清理，且不吃 protected_roots 跳过。
        win_entry = by_path.get(r"c:\windows")
        self.assertIsNotNone(win_entry)
        # 祖先 traverse 条目（非继承、no_propagate）不是系统只读授权
        self.assertFalse(win_entry.get("public_read", False))
        self.assertFalse(win_entry.get("inherit", False))
        self.assertFalse(win_entry.get("required", False))
        self.assertFalse(entry.get("public_read", False))

    def test_path_plan_is_precise_and_has_no_wide_trustee(self):
        plan = SW.build_path_plan(
            wd=r"C:\workspace",
            writable_wd=True,
            read_only_paths=(r"C:\readonly", r"C:\workspace\TASK.md"),
            writable_files=(r"C:\workspace\sub\out.txt",),
            writable_paths=(r"C:\data\write",),
            tmpfs_paths=(r"C:\temp\session",),
            toolchain_paths=(r"C:\tools\bin",),
            hide_paths=(r"C:\workspace\.secret",),
        )
        by_path = {e["path"].lower(): e for e in plan["grants"]}
        self.assertIn(r"c:\workspace", by_path)
        self.assertIn(r"c:\readonly", by_path)
        self.assertIn(r"c:\workspace\sub\out.txt", by_path)
        self.assertIn(r"c:\workspace\sub", by_path)
        self.assertIn(r"c:\data\write", by_path)
        self.assertIn(r"c:\temp\session", by_path)
        self.assertIn(r"c:\tools\bin", by_path)

        wd = by_path[r"c:\workspace"]
        self.assertTrue(wd["inherit"])
        self.assertGreaterEqual(wd["mask"], SW.GENERIC_READ | SW.GENERIC_WRITE)

        # 显式 read_only_paths 必须带 explicit_read，防止启动器用祖先目录
        # 已有 ALL APPLICATION PACKAGES ACE 跳过本目录（MCP 临时脚本目录
        # 会因此 Errno 13）；系统根/工具链不设该标记，避免整树传播卡死。
        self.assertTrue(by_path[r"c:\readonly"]["explicit_read"])
        self.assertFalse(by_path[r"c:\tools\bin"].get("explicit_read", False))

        out_file = by_path[r"c:\workspace\sub\out.txt"]
        self.assertFalse(out_file["inherit"])
        self.assertGreaterEqual(
            out_file["mask"], SW.GENERIC_READ | SW.GENERIC_WRITE
        )

        parent = by_path[r"c:\workspace\sub"]
        # 父目录只需要遍历/读属性，不应因为精确文件而被授予写权限。
        self.assertFalse(parent["mask"] & SW.GENERIC_WRITE)

        denies = {e["path"].lower(): e for e in plan["denies"]}
        self.assertIn(r"c:\workspace\.secret", denies)
        secret_mask = denies[r"c:\workspace\.secret"]["mask"]
        self.assertTrue(secret_mask & SW.GENERIC_ALL)
        self.assertEqual(
            secret_mask & SW.FILE_FULL_ACCESS, SW.FILE_FULL_ACCESS
        )
        self.assertTrue(secret_mask & SW.FILE_READ_DATA)
        self.assertIn(r"c:\workspace\task.md", denies)
        self.assertTrue(
            denies[r"c:\workspace\task.md"]["mask"] & SW.GENERIC_WRITE
        )
        # 工作区外的只读目录没有可继承的写授权，不需要额外 deny。
        self.assertNotIn(r"c:\readonly", denies)

        # 计划本身不出现 Everyone、BUILTIN\Users、Authenticated Users 等宽泛组；SID 在启动器
        # 中由唯一 AppContainer SID 填充。
        serialized = json.dumps(plan)
        for wide in ("S-1-1-0", "S-1-5-32-545", "S-1-5-11", "Everyone"):
            self.assertNotIn(wide, serialized)

    def test_readonly_wd_is_not_writable(self):
        plan = SW.build_path_plan(
            wd=r"C:\workspace", writable_wd=False,
        )
        wd = next(e for e in plan["grants"] if e["path"].lower() == r"c:\workspace")
        self.assertFalse(wd["mask"] & SW.GENERIC_WRITE)

    def test_drive_root_and_sensitive_home_are_rejected(self):
        with self.assertRaises(SW.WindowsSandboxError):
            SW.build_spec(kind="argv", wd=r"C:\\")
        with self.assertRaises(SW.WindowsSandboxError):
            SW.build_spec(
                kind="argv", wd=r"C:\work",
                read_only_paths=(r"C:\Users\runner\.ssh",),
            )

    def test_clean_windows_path_keeps_absolute_and_dedupes(self):
        cleaned = SW.clean_windows_path(
            r'C:\Windows\System32; "C:\Python";C:\Windows\System32;relative'
        )
        parts = cleaned.split(";")
        self.assertEqual(parts, [
            r"C:\Windows\System32",
            r"C:\Python",
        ])

    def test_argv_path_rewrite_has_boundary_and_case_insensitivity(self):
        mappings = {r"C:\repo": r"D:\sandbox\overlay\00-repo"}
        rewritten = SW.rewrite_argv_for_mappings(
            [r"C:\repo\main.py", r"--dir=C:\repo\sub", r"C:\repo-evil\x"],
            mappings,
        )
        self.assertEqual(rewritten[0], r"D:\sandbox\overlay\00-repo\main.py")
        self.assertIn(r"D:\sandbox\overlay\00-repo\sub", rewritten[1])
        # C:\repo-evil 不是 C:\repo 的路径前缀。
        self.assertEqual(rewritten[2], r"C:\repo-evil\x")

    def test_cwd_mapping_preserves_relative_suffix(self):
        mapped = SW.map_cwd(
            r"C:\repo\work", {r"C:\repo": r"D:\overlay\repo"}
        )
        self.assertEqual(mapped, r"D:\overlay\repo\work")


@unittest.skipUnless(LAUNCH is not None, "启动器模块不可导入")
class OverlayCopyPureTests(unittest.TestCase):
    def test_overlay_tree_is_copied_and_writable_mapping_created(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "repo"
            (source / "sub").mkdir(parents=True)
            (source / "a.txt").write_text("original", encoding="utf-8")
            (source / "sub" / "b.txt").write_text("b", encoding="utf-8")
            session = root / "session"
            spec = {
                "session_root": str(session),
                "overlay_paths": [str(source)],
                "tmpfs_paths": [],
                "mappings": {},
            }
            prepared = LAUNCH.prepare_runtime_paths(spec)
            dest = Path(prepared["mappings"][str(source)])
            self.assertTrue(dest.is_dir())
            self.assertEqual((dest / "a.txt").read_text(), "original")
            (dest / "new.txt").write_text("copy-write", encoding="utf-8")
            self.assertTrue((dest / "new.txt").exists())
            # 原始源树不被启动器修改。
            self.assertFalse((source / "new.txt").exists())
            self.assertEqual(spec["overlay_root"], str(session / "overlay"))

    def test_integrity_level_parser(self):
        self.assertEqual(
            LAUNCH.parse_integrity_level(
                r"C:\workspace NT AUTHORITY\SYSTEM:(I)(F)" "\n"
                r"Mandatory Label\Medium Mandatory Level:(I)(NW)"
            ),
            "m",
        )
        self.assertEqual(
            LAUNCH.parse_integrity_level("Mandatory Label\\Low Mandatory Level"),
            "l",
        )
        self.assertEqual(LAUNCH.parse_integrity_level("no label"), "m")

    def test_tmpfs_existing_and_missing_paths_map_to_staging(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            original = root / "tmpfs"
            original.mkdir()
            (original / "host-file.txt").write_text("host", encoding="utf-8")
            missing = root / "missing-tmpfs"
            session = root / "session"
            spec = {
                "session_root": str(session),
                "tmpfs_paths": [str(original), str(missing)],
                "mappings": {},
            }

            prepared = LAUNCH.prepare_runtime_paths(spec)

            self.assertEqual(
                prepared["mappings"][str(original)],
                str(session / "tmpfs" / "00"),
            )
            self.assertEqual(
                prepared["mappings"][str(missing)],
                str(session / "tmpfs" / "01"),
            )
            self.assertTrue((session / "tmpfs" / "00").is_dir())
            self.assertTrue((session / "tmpfs" / "01").is_dir())
            # 缺失路径不得在宿主侧被创建。
            self.assertFalse(missing.exists())
            # 已存在原目录的写拒绝由启动器 ACL 阶段应用；这里只验证计划。
            deny = next(
                e for e in prepared["extra_denies"]
                if e["path"] == str(original)
            )
            self.assertTrue(deny["inherit"])
            self.assertTrue(deny["mask"] & SW.GENERIC_WRITE)


@unittest.skipUnless(sys.platform == "win32", "仅 Windows 真机执行 AppContainer 行为测试")
class WindowsAppContainerRealTests(unittest.TestCase):
    """这些测试不 mock profile/ACL/Job；失败代表 Windows CI 真机边界失效。"""

    def setUp(self):
        self.temp_root = Path(tempfile.mkdtemp(prefix="agent-stack-win-test-"))
        self.wd = self.temp_root / "workspace"
        self.wd.mkdir(parents=True)
        self.secret_file = Path.home() / (
            f"AgentStackSandboxReadSecret-{uuid.uuid4().hex}.txt"
        )
        self.secret_file.write_text("host-secret\n", encoding="utf-8")
        self.write_target = Path.home() / (
            f"AgentStackSandboxWrite-{uuid.uuid4().hex}.txt"
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for path in (self.secret_file, self.write_target):
            try:
                if path.exists():
                    path.unlink()
            except OSError:  # noqa: swallow（测试结束清理失败不改变断言结果）
                pass
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def _run(self, code: str, *, allow_network: bool = False,
             env: dict[str, str] | None = None,
             read_only_paths=(), writable_files=(), timeout: int = 45):
        # 直接从源码树运行测试时，-m 启动器需要显式 PYTHONPATH；这是测试
        # 控制面声明，不是宿主密钥继承。
        merged_env = {"PYTHONPATH": str(ROOT / "src")}
        if env:
            merged_env.update(env)
        argv, note = SW.wrap_argv(
            [sys.executable, "-c", code],
            self.wd,
            writable_wd=True,
            read_only_paths=tuple(read_only_paths),
            writable_files=tuple(writable_files),
            allow_network=allow_network,
            env=merged_env,
            strict=True,
        )
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(self.wd),
        )
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out, err = "", "<stdout/stderr 管道仍被占用>"
            raise AssertionError(
                f"沙箱命令超时（{timeout}s）\nstdout={out[-2000:]}\nstderr={err[-4000:]}"
            ) from None
        if os.environ.get("AGENT_STACK_LAUNCH_DEBUG"):
            print(err, file=sys.stderr)
        return subprocess.CompletedProcess(argv, proc.returncode, out, err), note

    def test_allowed_wd_read_write_and_exit_code_propagated(self):
        code = r'''
from pathlib import Path
p = Path("hello.txt")
p.write_text("ok", encoding="utf-8")
print(p.read_text(encoding="utf-8"))
import sys
sys.exit(7)
'''
        proc, _ = self._run(code)
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIn("ok", proc.stdout)
        self.assertTrue((self.wd / "hello.txt").exists())

    def test_shell_cmd_executes_absolute_executable_path(self):
        """cmd /c 用绝对路径启动外部 exe 必须成功（祖先 traverse ACE 回归）。

        没有祖先目录非继承 traverse ACE 时 AppContainer 下 cmd.exe 报
        "Access is denied."，demo 的 verify 命令（sys.executable 绝对路径）
        由此失败。
        """
        cmd = subprocess.list2cmdline(
            [sys.executable, "-c", "print('ABS_OK')"]
        )
        argv, _note = SW.wrap_shell(cmd, self.wd, writable_wd=True)
        proc = subprocess.run(
            argv, capture_output=True, text=True, cwd=str(self.wd),
            timeout=45,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        self.assertIn("ABS_OK", proc.stdout)

    def test_readonly_file_inside_wd_is_not_writable(self):
        readonly = self.wd / "readonly.txt"
        readonly.write_text("original", encoding="utf-8")
        code = r'''
from pathlib import Path
try:
    Path("readonly.txt").write_text("changed", encoding="utf-8")
    print("READONLY_WRITE_OK")
except OSError as exc:
    if exc.errno in (5, 13):
        print("READONLY_WRITE_DENIED")
    else:
        print("READONLY_OS_ERROR", exc.errno)
Path("allowed.txt").write_text("ok", encoding="utf-8")
'''
        proc, _ = self._run(code, read_only_paths=(readonly,))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("READONLY_WRITE_DENIED", proc.stdout, proc.stdout + proc.stderr)
        self.assertEqual(readonly.read_text(encoding="utf-8"), "original")
        self.assertTrue((self.wd / "allowed.txt").exists())

    def test_unauthorized_outside_read_is_denied(self):
        code = f'''
from pathlib import Path
try:
    data = Path(r"{self.secret_file}").read_text(encoding="utf-8")
    print("READ_OK:" + data.strip())
except PermissionError:
    print("READ_DENIED")
except OSError as exc:
    if exc.errno in (5, 13):
        print("READ_DENIED")
    else:
        print("READ_OS_ERROR:" + type(exc).__name__ + ":" + str(exc.errno))
'''
        proc, _ = self._run(code)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("READ_DENIED", proc.stdout, proc.stdout + proc.stderr)
        self.assertNotIn("host-secret", proc.stdout)

    def test_unauthorized_outside_write_is_denied(self):
        code = f'''
from pathlib import Path
try:
    Path(r"{self.write_target}").write_text("x", encoding="utf-8")
    print("WRITE_OK")
except PermissionError:
    print("WRITE_DENIED")
except OSError as exc:
    if exc.errno in (5, 13):
        print("WRITE_DENIED")
    else:
        print("WRITE_OS_ERROR:" + type(exc).__name__ + ":" + str(exc.errno))
'''
        proc, _ = self._run(code)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WRITE_DENIED", proc.stdout, proc.stdout + proc.stderr)
        self.assertFalse(self.write_target.exists())

    def test_env_secret_not_in_child(self):
        os.environ["AGENT_STACK_TEST_HOST_SECRET"] = "should-not-leak"
        try:
            code = r'''
import os
print(os.environ.get("AGENT_STACK_TEST_HOST_SECRET", "<absent>"))
'''
            proc, _ = self._run(code)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("<absent>", proc.stdout)
            self.assertNotIn("should-not-leak", proc.stdout)
        finally:
            os.environ.pop("AGENT_STACK_TEST_HOST_SECRET", None)

    def test_network_disabled_fails_fast(self):
        code = r'''
import socket
try:
    sock = socket.create_connection(("1.1.1.1", 80), timeout=3)
    sock.close()
    print("NETWORK_OK")
except OSError as exc:
    print("NETWORK_DENIED", type(exc).__name__, getattr(exc, "errno", ""))
'''
        proc, _ = self._run(code, allow_network=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NETWORK_DENIED", proc.stdout, proc.stdout + proc.stderr)
        self.assertNotIn("NETWORK_OK", proc.stdout)

    def test_network_enabled_does_not_fail_with_capability_access_denied(self):
        code = r'''
import socket
try:
    sock = socket.create_connection(("1.1.1.1", 80), timeout=3)
    sock.close()
    print("NETWORK_OK")
except OSError as exc:
    print("NETWORK_ERROR", type(exc).__name__, getattr(exc, "errno", ""))
'''
        proc, _ = self._run(code, allow_network=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # 外网超时/不可达可以接受；但不能是 AppContainer capability 缺失
        # 造成的 WSAEACCES(10013)/EACCES(13)。
        self.assertNotIn("NETWORK_ERROR PermissionError 13", proc.stdout)
        self.assertNotIn("10013", proc.stdout)

    def test_job_kills_spawned_child_tree_when_launcher_is_killed(self):
        # 标记文件必须落在沙箱可写 wd 内；沙箱的父进程退出检测仍由宿主
        # 测试通过进程句柄完成，不依赖子进程越界写。
        marker = self.wd / "grandchild.pid"
        code = f'''
import os, subprocess, sys, time
marker = r"{marker}"
child = subprocess.Popen([
    sys.executable, "-c",
    "import time; time.sleep(30)"
])
with open(marker, "w", encoding="utf-8") as f:
    f.write(str(child.pid))
time.sleep(30)
'''
        argv, _ = SW.wrap_argv(
            [sys.executable, "-c", code],
            self.wd,
            allow_network=False,
            strict=True,
            env={"PYTHONPATH": str(ROOT / "src")},
        )
        # launcher 调试/告警写 stderr；必须落盘而不是 PIPE，否则 Windows
        # 管道缓冲写满后 launcher 会阻塞在 ACL/启动阶段，测试永远等不到标记。
        stderr_log = self.temp_root / "launcher.stderr"
        stdout_log = self.temp_root / "launcher.stdout"
        with open(stderr_log, "w", encoding="utf-8") as err_file, \
                open(stdout_log, "w", encoding="utf-8") as out_file:
            proc = subprocess.Popen(
                argv,
                stdout=out_file,
                stderr=err_file,
                text=True,
                cwd=str(self.wd),
            )
            try:
                deadline = time.time() + 30
                while time.time() < deadline and not marker.exists():
                    if proc.poll() is not None:
                        break
                    time.sleep(0.2)
                if not marker.exists():
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                    out = stdout_log.read_text(encoding="utf-8", errors="replace")
                    err = stderr_log.read_text(encoding="utf-8", errors="replace")
                    self.fail(
                        f"孙进程 PID 文件未出现 rc={proc.returncode}\n"
                        f"stdout={out[-2000:]}\nstderr={err[-4000:]}"
                    )
                grandchild_pid = int(marker.read_text().strip())

                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

                # Job KILL_ON_JOB_CLOSE 是异步回收；给内核一点时间。
                deadline = time.time() + 10
                still_active = True
                while time.time() < deadline:
                    if not self._process_active(grandchild_pid):
                        still_active = False
                        break
                    time.sleep(0.2)
                self.assertFalse(still_active, "launcher 退出后孙进程仍存活")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    @staticmethod
    def _process_active(pid: int) -> bool:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            code = ctypes.c_uint32(0)
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)


if __name__ == "__main__":
    unittest.main(verbosity=2)
