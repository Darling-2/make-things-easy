#!/usr/bin/env python3
"""首跑体检脚本（scripts/bootstrap-check.py）的三条契约。

  [A] 健康仓库 → 退出码 0、--json 可解析、ok=True；
  [B] 残缺仓库（空目录）→ 退出码 1、error 计数与 checks 一致；
  [C] --json 输出与人类输出共存（json 是最后一行）。

体检自身零副作用：不 import agent_stack、不起子进程——用 runpy 在本进程
内执行脚本（也不借 subprocess，让测试自己也不成为第一个故障点）。
"""
from __future__ import annotations

import contextlib
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bootstrap-check.py"


def _run(argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    old_argv = sys.argv
    sys.argv = ["bootstrap-check.py"] + argv
    code = 0
    try:
        with contextlib.redirect_stdout(out):
            runpy.run_path(str(SCRIPT), run_name="__main__")
    except SystemExit as e:  # noqa: SIM105（SystemExit.code 就是退出码契约本身）
        code = int(e.code or 0)
    finally:
        sys.argv = old_argv
    return code, out.getvalue()


class BootstrapCheckTest(unittest.TestCase):
    # [A] 健康仓库（真实仓库根）→ 0 + json ok
    def test_a_healthy_repo_passes(self):
        code, out = _run(["--root", str(ROOT), "--json"])
        self.assertEqual(code, 0, out)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["errors"], 0)
        levels = {c["level"] for c in payload["checks"]}
        self.assertIn("ok", levels)

    # [B] 空目录 → 1 + error 计数一致
    def test_b_broken_repo_fails(self):
        with tempfile.TemporaryDirectory() as td:
            code, out = _run(["--root", td, "--json"])
            self.assertEqual(code, 1, out)
            payload = json.loads(out.strip().splitlines()[-1])
            self.assertFalse(payload["ok"])
            errs = [c for c in payload["checks"] if c["level"] == "error"]
            self.assertEqual(len(errs), payload["errors"])
            self.assertGreater(payload["errors"], 0)

    # [C] 人类可读输出也带结论行（无 --json 时）
    def test_c_human_output_has_verdict(self):
        code, out = _run(["--root", str(ROOT)])
        self.assertEqual(code, 0, out)
        self.assertIn("✓", out)
        self.assertIn("下一步", out)


if __name__ == "__main__":
    unittest.main()
