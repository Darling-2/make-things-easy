#!/usr/bin/env python3
"""零密钥 demo 的确定性契约：真控制面、真 verify、零 key、零网络、可重复。

钉住 `scripts/demo.py` 不会退化成"打印一段假成功"的装饰脚本：
  · 控制面真跑并 closed/COMPLETED；
  · verify 命令真的执行 unittest（Ran 3 tests / OK）；
  · final_verify 与 scorecard 真产出；
  · 两次运行结果稳定，且诚实标注 mode=fake / capability_claim=false。
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEMO = ROOT / "scripts" / "demo.py"


class DemoContractTest(unittest.TestCase):
    def _run(self) -> dict:
        proc = subprocess.run(
            [sys.executable, str(DEMO), "--json"],
            capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return json.loads(proc.stdout)

    def test_zero_key_full_chain_and_determinism(self):
        a = self._run()
        b = self._run()
        for r in (a, b):
            self.assertEqual(r["mode"], "fake")
            self.assertFalse(r["capability_claim"])
            self.assertEqual(r["api_keys"], 0)
            self.assertEqual(r["network_calls"], 0)
            self.assertEqual(r["topic_phase"], "closed")
            self.assertEqual(r["unit_phase"], "COMPLETED")
            self.assertTrue(r["final_verify_ok"])
            self.assertEqual(r["scorecard"], 100)
            self.assertIn("Ran 3 tests", r["verify_output"])
            self.assertIn("OK", r["verify_output"])
            self.assertEqual(r["artifacts"],
                             ["README.md", "greeting.py", "test_greeting.py"])
            self.assertIn("EXECUTING", r["phases"])
            self.assertIn("MICRO_PLANNING", r["phases"])
        for key in ("topic_phase", "unit_phase", "final_verify_ok",
                    "scorecard", "artifacts", "phases", "counters", "steps"):
            self.assertEqual(a[key], b[key], f"两次运行 {key} 不一致")


if __name__ == "__main__":
    unittest.main()
