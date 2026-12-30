#!/usr/bin/env python3
"""sandbox_policy 跨平台判定回归（S1）。

核心契约（.archify/cross-platform/contracts.md A 节）：

* ``auto`` 在 linux / darwin / win32 都要求原生沙箱（required=True），
  后端不可用由 ``require_quad_sandbox`` fail-closed，**不返回 off**；
* ``required`` 三平台都要求沙箱；
* ``off`` 显式关闭，返回 (False, False) 并带原因（留痕由调用方做）；
* 未知平台 fail-closed（required=True），不假装"无沙箱降级"。

运行：python3 tests/unit/test_sandbox_policy.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from agent_stack.core import sandbox_policy as P  # noqa: E402
from agent_stack.runtime import sandbox as SB  # noqa: E402


class DecisionTests(unittest.TestCase):
    def _decide(self, mode: str, platform: str | None = None):
        with patch.object(P, "_raw", return_value=mode):
            return P.decision(platform)

    def test_auto_requires_native_sandbox_on_all_three_platforms(self):
        for plat, backend in (("linux", "bwrap"), ("darwin", "Seatbelt"),
                              ("win32", "AppContainer")):
            enabled, required, reason = self._decide("auto", plat)
            self.assertTrue(enabled, f"{plat} auto 应启用沙箱")
            self.assertTrue(required,
                            f"{plat} auto 必须 required，不得静默降级 off")
            self.assertIn(backend, reason)

    def test_auto_unknown_platform_fails_closed(self):
        enabled, required, reason = self._decide("auto", "plan9")
        self.assertTrue(enabled)
        self.assertTrue(required)
        self.assertIn("未知平台", reason)

    def test_required_always_required(self):
        for plat in ("linux", "darwin", "win32", "plan9"):
            enabled, required, _ = self._decide("required", plat)
            self.assertEqual((enabled, required), (True, True), plat)

    def test_off_explicitly_disabled_with_reason(self):
        for plat in ("linux", "darwin", "win32"):
            enabled, required, reason = self._decide("off", plat)
            self.assertEqual((enabled, required), (False, False), plat)
            self.assertTrue(reason)

    def test_invalid_config_falls_back_to_auto(self):
        # 坏配置/非法值按 auto（fail-closed），不抛。
        with patch.object(P, "_raw", return_value="bogus"):
            enabled, required, _ = P.decision("darwin")
        self.assertEqual((enabled, required), (True, True))

    def test_default_platform_uses_sys_platform(self):
        # 不传 platform 时读 sys.platform；当前测试机是 darwin/linux 之一。
        enabled, required, _ = P.decision()
        self.assertTrue(enabled)
        self.assertTrue(required)


class IsolatedNoteTests(unittest.TestCase):
    """跨后端隔离 note 判定（workspace verify 准入用）。"""

    def test_bwrap_and_seatbelt_and_windows_marked_isolated(self):
        for note in (
            "bwrap 已隔离",
            "bwrap 已隔离（strict 最小可见）",
            "bwrap 已隔离（overlay 最小可见）",
            "Seatbelt 已隔离（最小可见）；网络已拒绝",
            "Seatbelt 已隔离（strict 最小可见）",
            "Seatbelt 已隔离（overlay 最小可见）（降级：只读）",
            "AppContainer 已隔离",
            "已在沙箱内（外层已隔离），不重复套娃",
        ):
            self.assertTrue(SB.is_isolated_note(note), note)

    def test_degraded_or_unisolated_notes_are_not_isolated(self):
        for note in (
            "",
            None,
            "未安装 bwrap，命令**未隔离**（只做了词表拦截）",
            "未隔离（降级：sandbox-exec 缺失；会话裸跑）",
            "降级：overlay 不支持，只读绑定",  # 含"降级"但无"已隔离"
            "命令未隔离",
            "unsandboxed-explicit",
        ):
            self.assertFalse(SB.is_isolated_note(note), repr(note))

    def test_unisolated_wording_does_not_false_match(self):
        # “未隔离”不含子串“已隔离”；网络无法核验的警告也不算已隔离。
        self.assertFalse(SB.is_isolated_note("警告：网络可能未隔离"))
        self.assertFalse(SB.is_isolated_note("无法核验外层沙箱的网络隔离"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
