"""runtime.liveness 跨平台判活 / 进程树终止 / 超时收口 / RSS 容错测试。

本机 macOS 真跑 POSIX 路径；Windows 的 taskkill /T 与 Job 语义由 CI 真机
覆盖（不 mock 被测核心，只在 RSS 这类外部遥测边界注入 None/异常）。

注意：本测试运行环境可能把 SIGTERM 继承为 SIG_IGN（执行器信号处置），
因此 POSIX 夹具用 preexec_fn 恢复默认 SIGTERM，使"优雅终止"路径可被真实验证；
强杀兜底路径不依赖该处置。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_stack.runtime import liveness as LIVE  # noqa: E402
from agent_stack.ports import process as PPROC  # noqa: E402
from agent_stack.agents.drivers import local as DRV  # noqa: E402


def _default_term():
    """子进程恢复 SIGTERM 默认处置（绕过测试执行器继承的 SIG_IGN）。"""
    if os.name == "posix":
        signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _spawn(cmd, *, new_group=True):
    kwargs = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  preexec_fn=_default_term if os.name == "posix" else None)
    if os.name == "nt":
        if new_group:
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    elif new_group:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


class PidAliveCrossPlatformTests(unittest.TestCase):
    def test_self_and_dead(self):
        self.assertTrue(LIVE.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait(timeout=5)
        self.assertFalse(LIVE.pid_alive(p.pid))

    @unittest.skipUnless(os.name == "posix", "僵尸状态仅 POSIX 可构造")
    def test_zombie_not_counted_alive(self):
        """已退出但父进程未回收的僵尸：kill(pid,0) 成功，但不能算在跑。"""
        p = subprocess.Popen([sys.executable, "-c", "import os;os._exit(0)"])
        time.sleep(0.4)  # 留成僵尸，不 wait
        try:
            self.assertFalse(
                LIVE.pid_alive(p.pid),
                "僵尸进程不应被 pid_alive 判为存活")
        finally:
            p.wait(timeout=5)

    def test_invalid_pid_false(self):
        self.assertFalse(LIVE.pid_alive(0))
        self.assertFalse(LIVE.pid_alive(-1))


class KillGroupTreeTests(unittest.TestCase):
    def test_kill_group_terminates_parent_and_grandchild(self):
        """POSIX killpg / Windows taskkill /T 都应收掉整棵树。"""
        tmp = Path(tempfile.mkdtemp(prefix="liveness-tree-"))
        grand_pid_file = tmp / "grand.pid"
        parent_code = (
            "import subprocess,sys,time\n"
            "g=subprocess.Popen([sys.executable,"
            "'-c','import time;time.sleep(60)'])\n"
            f"open(r'{grand_pid_file}','w').write(str(g.pid))\n"
            "time.sleep(60)\n"
        )
        parent = _spawn([sys.executable, "-c", parent_code])
        try:
            # 等孙进程 pid 落盘
            deadline = time.time() + 5
            grand_pid = None
            while time.time() < deadline:
                if grand_pid_file.exists():
                    grand_pid = int(grand_pid_file.read_text().strip())
                    break
                time.sleep(0.05)
            self.assertIsNotNone(grand_pid, "孙进程未启动")
            self.assertTrue(PPROC.alive(parent.pid))

            LIVE._kill_group(parent.pid, "test-tree-kill")

            # 父与孙都应退出（Windows taskkill /T；POSIX 同进程组）。
            for pid in (parent.pid, grand_pid):
                deadline = time.time() + 8
                while time.time() < deadline and PPROC.alive(pid):
                    time.sleep(0.1)
                self.assertFalse(PPROC.alive(pid),
                                 f"进程 {pid} 终止后仍存活")
        finally:
            for p in (parent,):
                try:
                    p.kill()
                    p.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass

    def test_windows_console_close_does_not_block_force_escalation(self):
        """Windows ended 清理直接强杀残余进程树，不再先等无用的温和 taskkill。

        回归：旧实现温和 taskkill 后固定等 3s，且执行超时 15s（超时路径还会
        再触发 kill_tree）；随后改成温和超时+宽限仍会在高负载 Windows CI 上
        偶发越过 wait_session "ended 立即清理" 的 5s 断言。控制台子进程收不到
        温和 taskkill，因此 liveness 清理直接用有界 timeout 的 /T /F 收整棵。
        这里在 POSIX 真机上把 os.name 临时换成 nt，确定性验证调用与有界耗时。
        """
        calls: list[tuple[bool, float | None]] = []

        def _fake_terminate(pid, *, force=False, expect_identity=None,
                            timeout=None):
            calls.append((force, timeout))
            return True

        with patch.object(os, "name", "nt"), \
                patch.object(LIVE, "pid_alive", return_value=True), \
                patch.object(PPROC, "terminate",
                            side_effect=_fake_terminate):
            t0 = time.monotonic()
            msg = LIVE._kill_group(4242, "ended（测试）")
            elapsed = time.monotonic() - t0

        # 只发一次强制 /T /F，且 exec 超时有界；总耗时远小于 5s 预算。
        self.assertEqual([c[0] for c in calls], [True], msg)
        self.assertIsNotNone(calls[0][1])
        self.assertLessEqual(calls[0][1], LIVE._WIN_FORCE_EXEC_S)
        self.assertLess(elapsed, 3.0, f"Windows 清理过慢: {elapsed:.2f}s")
        self.assertIn("强杀", msg)


class WaitSessionTimeoutTests(unittest.TestCase):
    def test_operator_timeout_returns_124_and_reaps(self):
        """长命令在 operator_timeout 后必须以 124 收口，且不留活进程。"""
        tmp = Path(tempfile.mkdtemp(prefix="liveness-timeout-"))
        t0 = time.time()
        rc, out = LIVE.wait_session(
            [sys.executable, "-c", "import time;time.sleep(60)"],
            cwd=tmp, profile="", since=time.time(),
            session_cwd=str(tmp), operator_timeout=0.3)
        elapsed = time.time() - t0
        self.assertEqual(rc, 124, f"超时应返回 124，实际 {rc}: {out}")
        # 优雅宽限 + 强杀兜底；给足余量但不应接近 60s。
        self.assertLess(elapsed, 20, f"超时收口过慢: {elapsed:.1f}s")


class RssSamplingTests(unittest.TestCase):
    def test_none_and_exception_do_not_crash_or_fake_zero(self):
        """platform_resources 取不到 RSS（None/抛错）时采样线程不死亡、
        峰值保持初始 0，绝不把 None 当数值比较。"""
        p = _spawn([sys.executable, "-c", "import time;time.sleep(30)"])
        try:
            for bad in (None, RuntimeError("boom")):
                stop = threading.Event()
                peak = [0.0]
                fake = (lambda *_a, **_k: None) if bad is None else \
                    (lambda *_a, **_k: (_ for _ in ()).throw(bad))
                with patch.object(DRV, "process_peak_mb", side_effect=fake):
                    th = threading.Thread(
                        target=DRV._sample_rss,
                        args=(p, stop, peak), daemon=True)
                    th.start()
                    time.sleep(0.4)
                    stop.set()
                    th.join(timeout=3)
                self.assertFalse(th.is_alive(), "采样线程在失败时卡死")
                self.assertEqual(peak[0], 0.0)
        finally:
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass


class ResolveHolderPortableTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform != "linux",
                         "Linux 走 pid namespace 扫描，行为不同")
    def test_alive_holder_returns_pid_without_proc_ns(self):
        """macOS/Windows 没有 pid namespace：holder 里的 pid 仍活着时直接
        返回该 pid，不能因 /proc 不可读而把活进程判成死、转去扫命名空间。"""
        pid = os.getpid()
        # holder 形如 pid=<n>[:pidns=<十进制 inode>]；macOS 无 pid namespace，
        # 即便带了 pidns 字段也不应因 /proc 不可读而把活进程判死。
        self.assertEqual(LIVE.resolve_holder(f"pid={pid}:pidns=12345"), pid)
        self.assertEqual(LIVE.resolve_holder(f"pid={pid}"), pid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
