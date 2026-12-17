#!/usr/bin/env python3
"""role_caps v3 槽位独立回归：acquire/release 计数、上限 enforcement、坏读数 fail-closed。

运行：python3 tests/unit/test_slots.py
B5a：concurrency.role_caps 的 flow 消费方——取/放都在派发点（unit_runner），
本文件钉槽位注册表自身的语义；同步会话模型下进程内计数=真并发。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))

from agent_stack.flow import slots  # noqa: E402


class SlotsTests(unittest.TestCase):
    def setUp(self):
        slots.reset()

    def tearDown(self):
        slots.reset()

    def test_acquire_release_cycle(self):
        self.assertTrue(slots.acquire("executor"))
        self.assertEqual(slots.held("executor"), 1)
        slots.release("executor")
        self.assertEqual(slots.held("executor"), 0)

    def test_cap_enforced_from_limits(self):
        """cap 读面板真值（concurrency.role_caps.executor 出厂 8）：
        拿满即拒，还一放就能再拿。"""
        cap = slots.cap_of("executor")
        self.assertGreaterEqual(cap, 1)
        got = sum(1 for _ in range(cap) if slots.acquire("executor"))
        self.assertEqual(got, cap)
        self.assertFalse(slots.acquire("executor"),
                         "满槽必须拒绝（role_caps enforcement）")
        slots.release("executor")
        self.assertTrue(slots.acquire("executor"),
                        "还槽后可再取")

    def test_bad_cap_failclosed_to_one(self):
        """cap 读数坏（0/负/面板异常）→ cap_of 钳到 1 慢行：宁紧勿松。"""
        with patch("agent_stack.limits.get_nested",
                   return_value={"executor": 0}):
            self.assertEqual(slots.cap_of("executor"), 1)
            self.assertTrue(slots.acquire("executor"))
            self.assertFalse(slots.acquire("executor"))
        slots.reset()
        with patch("agent_stack.limits.get_nested",
                   side_effect=RuntimeError("boom")):
            self.assertEqual(slots.cap_of("explorer"), 1)
        slots.reset()
        with patch("agent_stack.limits.get_nested",
                   return_value={"executor": -3}):
            self.assertEqual(slots.cap_of("executor"), 1)

    def test_over_release_clamped(self):
        """多还无害（下限 0）——异常路径不因账目卡死推进器。"""
        slots.release("planner")
        self.assertEqual(slots.held("planner"), 0)
        self.assertTrue(slots.acquire("planner"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
