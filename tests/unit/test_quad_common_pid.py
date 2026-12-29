"""quad_common 的 pid 判活 / 启动令牌 / 预留过期保守策略测试。

重点回归（S4a）：

1. 旧实现 ``os.name != "posix"`` 时 ``_pid_alive`` 直接返回 True——Windows
   上 owner 已死也永不判死，预留只能等 TTL。现在合法 pid 统一走
   ``ports.process.alive``，Windows 真机由 CI 验证（``skipUnless win32``）。
2. 令牌取不到（None）是"未知"，不能当成与记录相同（同进程），也不能据此
   提前回收；TTL 与 pid 存活仍兜底。
3. 真实进程：令牌随进程不同而不同；进程退出后令牌为 None。
4. 形状坏 / None / <=0 的 pid 是"无法判活"，保守按在飞处理（TTL 兜底），
   不伪造"已死"。

不 mock 被测核心；只在"读不到令牌"这类外部边界用 patch 模拟。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_stack.store import quad_common as QC  # noqa: E402


def _spawn_sleeper(seconds: float = 30.0):
    return subprocess.Popen(
        [sys.executable, "-c", f"import time;time.sleep({seconds})"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _reaped_dead_pid() -> int:
    """起一个立即退出的子进程并回收，返回确定已死的 pid。"""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(timeout=5)
    return p.pid


def _force_reap(p: subprocess.Popen) -> None:
    """SIGKILL 强杀并回收，容忍高负载下的回收延迟；清理不应让用例报错。

    本执行环境可能把 SIGTERM 继承为忽略（见测试运行器信号处置），所以
    清理统一用不可忽略的 kill；仍超时就再补一次，最终放弃等待。
    """
    for _ in range(3):
        try:
            p.kill()
        except OSError:
            pass
        try:
            p.wait(timeout=8)
            return
        except subprocess.TimeoutExpired:
            continue


class PidAliveTests(unittest.TestCase):
    def test_self_alive(self):
        self.assertTrue(QC._pid_alive(os.getpid()))

    def test_dead_pid_not_alive(self):
        self.assertFalse(QC._pid_alive(_reaped_dead_pid()))

    def test_invalid_shape_is_unknown_conservative_alive(self):
        """None/空串/非数字/0/负数：无法判活，保守按在飞（TTL 兜底），
        而不是伪造一个"已死"。这是预留回收的 fail-open 口径。"""
        for bad in (None, "", "not-a-pid", 0, -1):
            with self.subTest(bad=bad):
                self.assertTrue(QC._pid_alive(bad),
                                f"坏 pid {bad!r} 应保守判活（未知）")

    def test_out_of_range_pid_is_not_alive(self):
        """可解析但超出系统 pid 范围的整数（损坏记录）：确定不存在，
        不抛 OverflowError，判为不活。"""
        self.assertFalse(QC._pid_alive(999999999999))

    @unittest.skipUnless(sys.platform == "win32",
                         "Windows 真机：死 pid 不得再 fail-open 返回 True")
    def test_windows_dead_pid_false(self):
        self.assertFalse(QC._pid_alive(_reaped_dead_pid()))

    @unittest.skipUnless(sys.platform == "win32",
                         "Windows 真机：合法活 pid 必须判活")
    def test_windows_live_pid_true(self):
        p = _spawn_sleeper()
        try:
            self.assertTrue(QC._pid_alive(p.pid))
        finally:
            _force_reap(p)


class StartTokenTests(unittest.TestCase):
    def test_self_token_is_string_or_none(self):
        token = QC._pid_start_token(os.getpid())
        self.assertTrue(token is None or isinstance(token, str))

    def test_dead_pid_token_none(self):
        self.assertIsNone(QC._pid_start_token(_reaped_dead_pid()))

    def test_invalid_pid_token_none(self):
        for bad in (None, "", "x", 0, -3):
            self.assertIsNone(QC._pid_start_token(bad), bad)

    def test_token_stable_for_same_live_process(self):
        p = _spawn_sleeper()
        try:
            t1 = QC._pid_start_token(p.pid)
            t2 = QC._pid_start_token(p.pid)
            self.assertEqual(t1, t2)
        finally:
            _force_reap(p)

    def test_tokens_differ_for_distinct_processes(self):
        """两个先后启动的真实进程启动令牌应不同（macOS ps lstart 秒级精度，
        故间隔 >1s 保证落在不同秒；Windows/Linux 为更细时间戳）。"""
        p1 = _spawn_sleeper()
        try:
            t1 = QC._pid_start_token(p1.pid)
            time.sleep(1.2)
            p2 = _spawn_sleeper()
            try:
                t2 = QC._pid_start_token(p2.pid)
            finally:
                _force_reap(p2)
            # 取不到令牌的受限环境允许 None；两者都可得时必须不同。
            if t1 is not None and t2 is not None:
                self.assertNotEqual(t1, t2,
                                    "不同进程的启动令牌不应相同")
        finally:
            _force_reap(p1)

    @unittest.skipUnless(sys.platform == "win32",
                         "Windows GetProcessTimes 令牌前缀")
    def test_windows_token_uses_creation_time(self):
        token = QC._pid_start_token(os.getpid())
        self.assertIsInstance(token, str)
        self.assertTrue(token.startswith("win-create:"), token)


class ReuseDetectionPolicyTests(unittest.TestCase):
    def test_no_stored_token_never_reuse(self):
        self.assertFalse(QC._start_token_reuse_detected("", "any"))
        self.assertFalse(QC._start_token_reuse_detected(None, "any"))

    def test_same_token_not_reuse(self):
        self.assertFalse(
            QC._start_token_reuse_detected("boot:1", "boot:1"))

    def test_different_token_is_reuse(self):
        self.assertTrue(
            QC._start_token_reuse_detected("boot:1", "boot:2"))

    def test_unknown_current_token_is_not_same_process(self):
        """None 不能被当成与 stored 相同：它既不证明复用，也不证明同进程。
        保守策略是不据此提前回收（交给 TTL），而不是判复用。"""
        self.assertFalse(
            QC._start_token_reuse_detected("boot:1", None))


class ReservationExpiryTests(unittest.TestCase):
    def _entry(self, **overrides):
        now = time.time()
        entry = {
            "created_at": now,
            "owner_pid": os.getpid(),
            "owner_start": QC._pid_start_token(os.getpid()) or "",
        }
        entry.update(overrides)
        return entry

    def test_fresh_live_matching_token_not_expired(self):
        self.assertFalse(QC._reservation_expired(self._entry(), time.time()))

    def test_fresh_live_reused_token_expired_early(self):
        """pid 活着但令牌确定不同：旧 owner 已被复用，不必等 TTL。"""
        entry = self._entry(owner_start="definitely-old-token")
        self.assertTrue(QC._reservation_expired(entry, time.time()))

    def test_unknown_token_does_not_early_expire_but_ttl_does(self):
        """当前令牌读不到（None）：TTL 内不提前回收；过 TTL 仍回收。"""
        now = time.time()
        entry = self._entry(owner_start="stored-token")
        with patch.object(QC, "_pid_start_token", return_value=None):
            self.assertFalse(
                QC._reservation_expired(entry, now + 60))
            self.assertTrue(
                QC._reservation_expired(
                    entry, now + QC.RESERVATION_TTL_S + 1))

    def test_dead_owner_expires_even_when_fresh(self):
        dead = _reaped_dead_pid()
        entry = self._entry(owner_pid=dead, owner_start="x")
        self.assertTrue(QC._reservation_expired(entry, time.time()))

    def test_invalid_pid_unknown_kept_until_ttl(self):
        """pid 形状坏/None 是未知存活：TTL 内不回收，过 TTL 回收。"""
        now = time.time()
        entry = self._entry(owner_pid=None, owner_start="")
        self.assertFalse(QC._reservation_expired(entry, now + 60))
        self.assertTrue(
            QC._reservation_expired(
                entry, now + QC.RESERVATION_TTL_S + 1))

    def test_ttl_expiry_regardless_of_alive(self):
        now = time.time()
        entry = self._entry(created_at=now - QC.RESERVATION_TTL_S - 10)
        self.assertTrue(QC._reservation_expired(entry, now))

    def test_legacy_record_without_token(self):
        """旧记录无 owner_start：pid 活着且未过 TTL 时保留，即使当前令牌
        可得且不同（不做令牌比对）。"""
        entry = self._entry(owner_start="")
        with patch.object(QC, "_pid_start_token", return_value="different"):
            self.assertFalse(QC._reservation_expired(entry, time.time()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
