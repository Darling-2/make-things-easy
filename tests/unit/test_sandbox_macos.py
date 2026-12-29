#!/usr/bin/env python3
"""macOS Seatbelt 后端的**真实行为**回归（S1）。

与只断言 argv 字符串的构造测试不同，这里真的用 ``sandbox-exec`` 起子进程，
验证默认拒绝 profile 的安全边界：

* 宿主 HOME 下的秘密文件读/写都被拒（PermissionError / 非 0）；
* 写 wd 之外的宿主路径被拒；
* ``allow_network=False`` 时外连与回环 bind/connect 都被拒；
* wd 内可读写，显式只读路径可读不可写；
* 宿主未声明的环境变量不进沙箱，``AGENT_STACK_SANDBOXED=1`` 被设置；
* 后端 probe 失败 / strict 准入失败时抛 ``SandboxUnavailable``，不返回
  未隔离 argv；
* overlay 会话在 macOS 上明确降级为只读（不写原目录冒充写后丢弃），
  hide 分区被拒，显式 writable_paths 可持久化；
* 路径含空格/引号/反斜杠时 profile 转义正确、不被注入。

仅在 darwin 且 sandbox-exec 可用时运行；其它平台整文件 skip（Windows
真机验证归 S2 / CI）。运行：

    python3 tests/unit/test_sandbox_macos.py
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
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from agent_stack.runtime import sandbox as SB  # noqa: E402
from agent_stack.runtime import sandbox_seatbelt as SEAT  # noqa: E402

IS_DARWIN = sys.platform == "darwin"
try:
    _BACKEND_OK, _BACKEND_REASON = SEAT.probe(force=True) if IS_DARWIN \
        else (False, "non-darwin")
except Exception as exc:  # noqa: BLE001
    _BACKEND_OK, _BACKEND_REASON = False, f"{type(exc).__name__}: {exc}"

PYEXE = sys.executable


def _child(code: str) -> str:
    """把一段 Python 代码包成"逐探针打印 ALLOWED/DENIED"的子脚本。"""
    return (
        "import os, socket\n"
        "def _p(label, fn):\n"
        "    try:\n"
        "        fn()\n"
        "        print(label + ':ALLOWED')\n"
        "    except Exception as e:\n"
        "        print(label + ':DENIED:' + type(e).__name__)\n"
        + code
    )


@unittest.skipUnless(
    IS_DARWIN and _BACKEND_OK,
    f"仅 macOS Seatbelt 真机运行（{_BACKEND_REASON}）")
class SeatbeltBehaviorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="sb-mac-", dir="/private/tmp"))
        self.wd = self._tmp / "wd"
        self.wd.mkdir()
        self.home_secret = Path.home() / (
            f".agent-stack-sb-secret-{os.getpid()}.txt")
        self.home_secret.write_text("TOP-SECRET-PAYLOAD\n")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            self.home_secret.unlink(missing_ok=True)
        except OSError:  # noqa: swallow
            pass
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _run(self, code: str, *, allow_network: bool = False,
             read_only_paths=(), writable_paths=(), overlay_paths=(),
             hide_paths=(), env=None, strict: bool = False,
             writable_wd: bool = True):
        child = [PYEXE, "-c", _child(code)]
        if overlay_paths or writable_paths or hide_paths:
            argv, note = SB.wrap_overlay_session(
                child, wd=self.wd,
                overlay_paths=tuple(overlay_paths),
                read_only_paths=tuple(read_only_paths),
                writable_paths=tuple(writable_paths),
                hide_paths=tuple(hide_paths),
                env=env, allow_network=allow_network)
        else:
            argv, note = SB.wrap_argv(
                child, self.wd,
                writable_wd=writable_wd,
                read_only_paths=tuple(read_only_paths),
                writable_files=(),
                tmpfs_paths=(),
                allow_network=allow_network,
                env=env, strict=strict)
        proc = subprocess.run(
            argv, cwd=str(self.wd), capture_output=True, text=True,
            timeout=60)
        return proc, note

    # -- 读 / 写边界 -------------------------------------------------------
    def test_host_home_secret_read_denied(self):
        code = (
            f"_p('HOST_READ', lambda: open({str(self.home_secret)!r}).read())\n"
        )
        proc, _ = self._run(code)
        self.assertIn("HOST_READ:DENIED", proc.stdout, proc.stderr)
        self.assertNotIn("TOP-SECRET-PAYLOAD", proc.stdout)

    def test_host_home_write_denied(self):
        target = self.home_secret.with_name(
            f".agent-stack-sb-write-{os.getpid()}.txt")
        self.addCleanup(lambda: target.unlink(missing_ok=True))
        code = (
            f"_p('HOST_WRITE', lambda: open({str(target)!r},'w').write('x'))\n"
        )
        proc, _ = self._run(code)
        self.assertIn("HOST_WRITE:DENIED", proc.stdout, proc.stderr)
        self.assertFalse(target.exists())

    def test_write_outside_wd_denied(self):
        outside = Path("/private/var") / (
            f"agent-stack-sb-out-{os.getpid()}.txt")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        code = (
            f"_p('VAR_WRITE', lambda: open({str(outside)!r},'w').write('x'))\n"
        )
        proc, _ = self._run(code)
        self.assertIn("VAR_WRITE:DENIED", proc.stdout, proc.stderr)
        self.assertFalse(outside.exists())

    def test_sibling_of_wd_under_host_tmp_not_visible(self):
        # 与 bwrap 私有 /tmp 对齐：宿主的 /tmp 邻居文件（不是 wd）不可读写。
        outside = self._tmp / "sibling-secret.txt"
        outside.write_text("TMP-SIBLING-SECRET")
        target = self._tmp / "sibling-write.txt"
        code = (
            f"_p('SIB_READ', lambda: open({str(outside)!r}).read())\n"
            f"_p('SIB_WRITE', lambda: open({str(target)!r},'w').write('x'))\n"
            "import tempfile\n"
            "with tempfile.NamedTemporaryFile('w', delete=True) as fh:\n"
            "    fh.write('ok'); fh.flush()\n"
            "print('TMP_OK')\n"
        )
        proc, _ = self._run(code)
        self.assertIn("SIB_READ:DENIED", proc.stdout, proc.stderr)
        self.assertIn("SIB_WRITE:DENIED", proc.stdout, proc.stderr)
        self.assertNotIn("TMP-SIBLING-SECRET", proc.stdout)
        self.assertFalse(target.exists())
        self.assertIn("TMP_OK", proc.stdout, proc.stderr)

    def test_wd_read_write_succeeds(self):
        code = (
            "open('inside.txt','w').write('ok')\n"
            "print('WD_RW:' + open('inside.txt').read())\n"
        )
        proc, _ = self._run(code)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WD_RW:ok", proc.stdout)
        self.assertTrue((self.wd / "inside.txt").exists())

    def test_read_only_path_readable_but_not_writable(self):
        ro = self._tmp / "ro"
        ro.mkdir()
        f = ro / "f.txt"
        f.write_text("ro-content")
        code = (
            f"print('RO_READ:' + open({str(f)!r}).read())\n"
            f"_p('RO_WRITE', lambda: open({str(f)!r},'a').write('x'))\n"
        )
        proc, _ = self._run(code, read_only_paths=(ro,))
        self.assertIn("RO_READ:ro-content", proc.stdout, proc.stderr)
        self.assertIn("RO_WRITE:DENIED", proc.stdout, proc.stderr)
        self.assertEqual(f.read_text(), "ro-content")

    def test_read_only_wd_is_not_writable(self):
        code = (
            "_p('WD_WRITE', lambda: open('x.txt','w').write('x'))\n"
        )
        proc, _ = self._run(code, writable_wd=False)
        self.assertIn("WD_WRITE:DENIED", proc.stdout, proc.stderr)
        self.assertFalse((self.wd / "x.txt").exists())

    def test_sibling_topic_dir_not_enumerable(self):
        # M1 回归：wd 是 HOME 下深层 topics/A/workspace；祖先目录（含
        # topics 根）只能做路径遍历（metadata），不能 listdir 出兄弟 topic B，
        # 也读不到 B 的文件；wd 自身仍可读写。
        root = Path.home() / f".agent-stack-sb-m1-{os.getpid()}"
        a_ws = root / "topics" / "A" / "workspace"
        b_secret = root / "topics" / "B" / "workspace" / "secret.txt"
        a_ws.mkdir(parents=True, exist_ok=True)
        b_secret.parent.mkdir(parents=True, exist_ok=True)
        b_secret.write_text("B-PRIVATE-PAYLOAD\n")
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))

        # 让 _run 以深层 A/workspace 为 cwd 与 wd。
        self.wd = a_ws
        code = (
            f"_root = {str(root / 'topics')!r}\n"
            "try:\n"
            "    print('ROOT_LIST:' + ','.join(sorted(os.listdir(_root))))\n"
            "except Exception as e:\n"
            "    print('ROOT_LIST:DENIED:' + type(e).__name__)\n"
            f"_p('B_READ', lambda: open({str(b_secret)!r}).read())\n"
            "open('probe-write.txt','w').write('ok')\n"
            "print('WD_WRITE:OK')\n"
        )
        proc, _ = self._run(code)
        self.assertIn("ROOT_LIST:DENIED", proc.stdout, proc.stderr)
        self.assertNotIn("ROOT_LIST:A,B", proc.stdout)
        self.assertIn("B_READ:DENIED", proc.stdout, proc.stderr)
        self.assertIn("WD_WRITE:OK", proc.stdout, proc.stderr)
        self.assertNotIn("B-PRIVATE-PAYLOAD", proc.stdout)
        self.assertTrue((a_ws / "probe-write.txt").exists())

    # -- 网络 --------------------------------------------------------------
    def test_network_denied_by_default(self):
        code = (
            "import socket\n"
            "def _bind():\n"
            "    s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(1)\n"
            "def _connect():\n"
            "    socket.create_connection(('1.1.1.1',80),timeout=2)\n"
            "_p('LOOPBACK_BIND', _bind)\n"
            "_p('EXTERNAL_CONNECT', _connect)\n"
        )
        proc, _ = self._run(code, allow_network=False)
        # 本机实测：Seatbelt deny network* 对 bind 与外连都给 EPERM。
        self.assertIn("LOOPBACK_BIND:DENIED", proc.stdout, proc.stderr)
        self.assertIn("EXTERNAL_CONNECT:DENIED", proc.stdout, proc.stderr)

    def test_network_allowed_when_requested(self):
        code = (
            "import socket\n"
            "s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(1)\n"
            "c=socket.socket(); c.connect(s.getsockname())\n"
            "print('NET_OK')\n"
        )
        proc, _ = self._run(code, allow_network=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NET_OK", proc.stdout)

    # -- 环境 --------------------------------------------------------------
    def test_host_env_secret_not_leaked_but_sandbox_flag_set(self):
        os.environ["AGENT_STACK_TEST_HOST_SECRET"] = "leak-me-not"
        try:
            code = (
                "print('HOST_SECRET:' + "
                "os.environ.get('AGENT_STACK_TEST_HOST_SECRET','<absent>'))\n"
                "print('SANDBOXED:' + os.environ.get("
                "'AGENT_STACK_SANDBOXED','<absent>'))\n"
            )
            proc, _ = self._run(code)
            self.assertIn("HOST_SECRET:<absent>", proc.stdout, proc.stderr)
            self.assertIn("SANDBOXED:1", proc.stdout)
        finally:
            os.environ.pop("AGENT_STACK_TEST_HOST_SECRET", None)

    def test_caller_declared_env_is_passed(self):
        code = (
            "print('DECLARED:' + os.environ.get('MY_MODEL_KEY','<absent>'))\n"
        )
        proc, _ = self._run(code, env={"MY_MODEL_KEY": "explicit-value"})
        self.assertIn("DECLARED:explicit-value", proc.stdout, proc.stderr)

    # -- 准入失败 fail-closed ----------------------------------------------
    def test_require_quad_sandbox_raises_when_probe_false(self):
        with patch.object(SB, "_quad_boundary_verified", return_value=False), \
                patch.object(SEAT, "probe", return_value=(False, "boom")):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.require_quad_sandbox()

    def test_strict_wrap_raises_when_backend_unavailable(self):
        with patch.object(SEAT, "probe", return_value=(False, "boom")):
            with self.assertRaises(SB.SandboxUnavailable):
                SB.wrap_argv(
                    [PYEXE, "-c", "pass"], self.wd, strict=True)

    # -- argv 形态 / 转义 ---------------------------------------------------
    def test_argv_shape_env_i_and_sandbox_exec(self):
        argv, note = SB.wrap_argv(
            [PYEXE, "-c", "print(1)"], self.wd, allow_network=False)
        self.assertEqual(argv[0], "/usr/bin/env")
        self.assertIn("-i", argv)
        self.assertIn("/usr/bin/sandbox-exec", argv)
        self.assertIn("-p", argv)
        profile = argv[argv.index("-p") + 1]
        self.assertIn("(deny default)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertIn(str(self.wd), profile)
        self.assertIn("Seatbelt", note)

    def test_path_with_spaces_quotes_escaped(self):
        weird = self._tmp / 'a "b" c'
        weird.mkdir()
        (weird / "f.txt").write_text("ok")
        code = (
            f"print('WEIRD:' + open({str(weird / 'f.txt')!r}).read())\n"
        )
        argv, _ = SB.wrap_argv(
            [PYEXE, "-c", _child(code)], weird, allow_network=False)
        proc = subprocess.run(
            argv, cwd=str(weird), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WEIRD:ok", proc.stdout)

    # -- overlay 会话 ------------------------------------------------------
    def test_overlay_default_degrades_to_readonly(self):
        (self.wd / "keep.txt").write_text("orig")
        code = (
            "_p('OV_WRITE', lambda: open('keep.txt','a').write('x'))\n"
        )
        proc, note = self._run(
            code, overlay_paths=(self.wd,), allow_network=False)
        self.assertIn("OV_WRITE:DENIED", proc.stdout, proc.stderr)
        self.assertEqual((self.wd / "keep.txt").read_text(), "orig")
        self.assertIn("降级", note)

    def test_overlay_hide_secret_denied(self):
        secret = self.wd / "secret.env"
        secret.write_text("TOKEN=should-not-read")
        code = (
            "try:\n"
            "    print('SECRET:' + open('secret.env').read())\n"
            "except OSError:\n"
            "    print('SECRET:DENIED')\n"
        )
        proc, _ = self._run(
            code, overlay_paths=(self.wd,), hide_paths=(secret,))
        self.assertIn("SECRET:DENIED", proc.stdout, proc.stderr)
        self.assertNotIn("should-not-read", proc.stdout)

    def test_overlay_writable_path_persists(self):
        state = self.wd / "state"
        state.mkdir()
        code = (
            "open('state/a.txt','w').write('persisted')\n"
            "print('WROTE')\n"
        )
        proc, _ = self._run(
            code, overlay_paths=(self.wd,), writable_paths=(state,))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((state / "a.txt").read_text(), "persisted")

    def test_root_and_home_wd_rejected(self):
        # 根目录/宿主 HOME 当 wd 等于放开整盘写/密钥树：三入口都必须拒绝。
        for wd in (Path("/"), Path.home()):
            with self.assertRaises(SB.SandboxUnavailable, msg=str(wd)):
                SB.wrap("echo hi", wd)
            with self.assertRaises(SB.SandboxUnavailable, msg=str(wd)):
                SB.wrap_argv([PYEXE, "-c", "pass"], wd)
            with self.assertRaises(SB.SandboxUnavailable, msg=str(wd)):
                SB.wrap_overlay_session([PYEXE, "-c", "pass"], wd=wd)

    def test_overlay_disabled_returns_plain_argv(self):
        argv, note = SB.wrap_overlay_session(
            [PYEXE, "-c", "print('plain')"], wd=self.wd, enabled=False)
        self.assertNotIn("/usr/bin/sandbox-exec", argv)
        self.assertIn("未隔离", note)


@unittest.skipUnless(IS_DARWIN, "仅 macOS 验证后端名")
class BackendNameTests(unittest.TestCase):
    def test_backend_name_and_available(self):
        self.assertEqual(SB.backend_name(), "seatbelt")
        self.assertTrue(SB.available())
        ok, reason = SEAT.probe(force=True)
        self.assertTrue(ok, reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
