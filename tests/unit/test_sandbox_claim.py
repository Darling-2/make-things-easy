#!/usr/bin/env python3
"""沙箱声明核验独立回归（B4-r2c）：SANDBOXED_ENV 必须被内核事实核验。

运行：python3 tests/unit/test_sandbox_claim.py
B0a 实锤：env 可静默解除沙箱——NSpid 多层（bwrap --unshare-pid 的必然
产物）才承认「已在沙箱内」；伪造声明照常包一层 fail-closed。
"""
from __future__ import annotations

import os
import sys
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


if __name__ == "__main__":
    unittest.main(verbosity=1)
