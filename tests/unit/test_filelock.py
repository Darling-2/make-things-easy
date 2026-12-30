"""ports.filelock 跨平台真实锁行为测试（多进程）。

为什么必须用子进程：Windows 的字节范围锁是**进程级强制锁**，同一进程内
第二个句柄锁同一区域不会与本进程已有锁互斥（与 POSIX flock 跨独立 open
描述符不同）。只有跨进程才能验证"共享并发 / 独占互斥 / 释放后可获取"。

本机 macOS 真跑 POSIX(fcntl.flock) 路径；Windows 真机由 CI 跑 Win32
LockFileEx 路径（``skipUnless(sys.platform == "win32")`` 只跳过仅 Windows
API 专属的错误码断言，不跳过通用互斥行为）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_stack.ports import filelock  # noqa: E402

# 持锁子进程：python -c <code> <lockpath> <sh|ex> <hold_seconds>
_HOLDER_CODE = r"""
import sys, time
sys.path.insert(0, %r)
from agent_stack.ports import filelock
path, mode, hold = sys.argv[1], sys.argv[2], float(sys.argv[3])
fh = open(path, "a+")
filelock.lock(fh, exclusive=(mode == "ex"))
sys.stdout.write("LOCKED\n")
sys.stdout.flush()
time.sleep(hold)
filelock.unlock(fh)
fh.close()
""" % str(SRC)


def _spawn_holder(path: Path, exclusive: bool, hold: float):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_CODE, str(path),
         "ex" if exclusive else "sh", str(hold)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    line = proc.stdout.readline() if proc.stdout else ""
    if "LOCKED" not in line:
        err = proc.stderr.read() if proc.stderr else ""
        proc.wait(timeout=5)
        raise RuntimeError(f"持锁子进程未就绪: {err}")
    return proc


class FileLockCrossProcessTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="filelock-"))
        self.path = self.tmp / "lock"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _try(self, exclusive: bool, blocking: bool):
        """在当前进程尝试加锁，返回 (ok, exc)。成功时立即解锁。"""
        fh = open(self.path, "a+")
        try:
            filelock.lock(fh, exclusive=exclusive, blocking=blocking)
        except OSError as exc:
            fh.close()
            return False, exc
        filelock.unlock(fh)
        fh.close()
        return True, None

    def test_shared_locks_concurrent_across_processes(self):
        """多个进程可同时持共享锁（Windows 不加 EXCLUSIVE 标志）。"""
        holder = _spawn_holder(self.path, exclusive=False, hold=1.5)
        try:
            ok, exc = self._try(exclusive=False, blocking=False)
            self.assertTrue(ok, f"共享锁应与另一共享锁并发: {exc!r}")
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_exclusive_blocked_by_shared(self):
        """共享锁持有期间，非阻塞独占锁必须立即失败。"""
        holder = _spawn_holder(self.path, exclusive=False, hold=1.5)
        try:
            ok, exc = self._try(exclusive=True, blocking=False)
            self.assertFalse(ok, "共享锁未释放时独占锁不应成功")
            self.assertIsInstance(exc, OSError)
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_exclusive_mutually_exclusive(self):
        """两个独占锁互斥；持有者退出/释放后第二个能拿到。"""
        # hold 留足余量：Windows 4 路并行 CI 下父进程被调度延迟 >0.8s
        # 时子进程可能已自然释放，互斥断言就会假红（非锁语义问题）。
        holder = _spawn_holder(self.path, exclusive=True, hold=2.0)
        try:
            ok, exc = self._try(exclusive=True, blocking=False)
            self.assertFalse(ok, "独占锁之间应互斥")
            self.assertIsInstance(exc, OSError)
        finally:
            holder.wait(timeout=5)  # 等它自然释放，而不是 terminate

        # 释放后非阻塞独占应成功。
        ok, exc = self._try(exclusive=True, blocking=False)
        self.assertTrue(ok, f"释放后独占锁应可获取: {exc!r}")

    def test_blocking_exclusive_waits_for_release(self):
        """阻塞独占锁应等到持有者释放后成功，而不是立即失败或死等。"""
        holder = _spawn_holder(self.path, exclusive=True, hold=0.8)
        acquired = {}

        def worker():
            try:
                fh = open(self.path, "a+")
                filelock.lock(fh, exclusive=True, blocking=True)
                acquired["ok"] = True
                filelock.unlock(fh)
                fh.close()
            except Exception as exc:  # noqa: BLE001
                acquired["err"] = exc

        t0 = time.monotonic()
        th = threading.Thread(target=worker, daemon=True)
        th.start()
        th.join(timeout=8)
        elapsed = time.monotonic() - t0
        self.assertFalse(th.is_alive(), "阻塞锁在持有者释放后仍未返回（疑似死锁）")
        self.assertTrue(acquired.get("ok"), f"阻塞加锁失败: {acquired.get('err')!r}")
        # 0.8s 的持有者：不应在远早于释放的时间点拿到（留调度余量）。
        self.assertGreaterEqual(elapsed, 0.4,
                                f"阻塞锁似乎没有等待释放，仅 {elapsed:.2f}s")
        holder.wait(timeout=5)

    def test_lock_does_not_rewrite_existing_content(self):
        """加锁/解锁不得改写或增删锁文件任何字节（空文件也保持为空）。"""
        marker = b"agent-stack-lock-content\n"
        self.path.write_bytes(marker)
        fh = open(self.path, "a+")
        filelock.lock(fh, exclusive=True)
        filelock.unlock(fh)
        fh.close()
        self.assertEqual(self.path.read_bytes(), marker)

    def test_reacquire_same_handle_after_unlock(self):
        """同一文件句柄 unlock 后可再次 lock（POSIX 与 Windows 均应成立）。"""
        fh = open(self.path, "a+")
        try:
            filelock.lock(fh, exclusive=True)
            filelock.unlock(fh)
            filelock.lock(fh, exclusive=True)
            filelock.unlock(fh)
        finally:
            fh.close()

    def test_empty_file_lockable_without_writing_bytes(self):
        """空锁文件可加锁，且锁后仍为 0 字节。

        Windows LockFileEx 允许锁定 EOF 之外的字节区间；若为凑 1 字节而
        ftruncate 补 0x00，追加式 JSONL 的首行会被写成 ``\x00{...}``，
        整条记录被 JSON 解析静默丢弃。这里钉死“锁不写数据”。
        """
        self.path.write_bytes(b"")
        fh = open(self.path, "a", encoding="utf-8")
        filelock.lock(fh, exclusive=True)
        filelock.unlock(fh)
        fh.close()
        self.assertEqual(self.path.read_bytes(), b"")
        # 空文件锁后首次追加必须是干净 JSON 行（无 NUL 前缀）。
        with open(self.path, "a", encoding="utf-8") as fh:
            filelock.lock(fh, exclusive=True)
            try:
                fh.write('{"ts": 0, "event": "unit.phase"}\n')
            finally:
                filelock.unlock(fh)
        self.assertEqual(self.path.read_bytes()[:1], b"{")


@unittest.skipUnless(sys.platform == "win32",
                    "Windows LockFileEx 专属错误码路径，仅 CI Windows 真机验证")
class WindowsLockFileExTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="filelock-win-"))
        self.path = self.tmp / "lock"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_nonblocking_contention_returns_lock_violation(self):
        """非阻塞抢锁失败时应映射到 Windows ERROR_LOCK_VIOLATION(33)。"""
        import ctypes
        holder = _spawn_holder(self.path, exclusive=True, hold=2.0)
        try:
            fh = open(self.path, "a+")
            with self.assertRaises(OSError) as cm:
                filelock.lock(fh, exclusive=True, blocking=False)
            fh.close()
            # winerror 或错误消息中应能看到 33。
            self.assertTrue(
                getattr(cm.exception, "winerror", None) == 33
                or "33" in str(cm.exception),
                f"期望 ERROR_LOCK_VIOLATION(33)，实际 {cm.exception!r}")
        finally:
            holder.terminate()
            holder.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
