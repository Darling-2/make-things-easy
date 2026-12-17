#!/usr/bin/env python3
"""供应链自愈（scripts/patch-selfheal.py）的核心契约。

全流程用假 PEXEC 跑（不起真 hermes、不动真 ~/.hermes）：
  [A] pin 定向升级：行内 marker/注释保留，旧版本返回；
  [B] 上游阻塞：pm lock 失败 → pin 自动回滚 + 转 watch 台账；
  [C] 完整治愈：lock/install/重启健康/复扫全过 → 收据 + 待人工行收档；
  [D] 连续失败 ×3 → 才升级 needs-human（带证据）；
  [E] watch 解锁：阻塞包解锁 → 自动走全流程 → 台账移除。
台账全在临时 AGENT_STACK_HOME 下。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

if not sys.platform.startswith("linux"):
    print("跳过 test-patch-selfheal：PEXEC 级联 import fcntl。真判定在设备上跑。")
    sys.exit(0)

_TMP = tempfile.mkdtemp(prefix="selfheal-test-")
os.environ["AGENT_STACK_HOME"] = _TMP

import importlib.util  # noqa: E402
# 文件名带连字符（patch-selfheal.py），import 语句导不进来——用 spec 装载
_spec = importlib.util.spec_from_file_location(
    "patch_selfheal", ROOT / "scripts" / "patch-selfheal.py")
SH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SH)
from agent_stack.ports import state as PSTATE  # noqa: E402

PYPROJECT = """[project]
dependencies = [
  "Pillow==12.3.0; python_version >= '3.14'",  # 13.0.0 被 browser-harness 阻塞（示例注释）
  "PyJWT[crypto]==2.13.0; python_version >= '3.14'",
]
"""


class FakeRunner:
    """按命令形状脚本化的假 PEXEC。rules: list[(matcher, rc, out)]，matcher 对
    argv 做子串全命中判断；未命中返回 rc=0 空输出。"""

    def __init__(self, rules):
        self.rules = list(rules)
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout=0):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for matcher, rc, out in self.rules:
            if all(m in joined for m in matcher):
                return SimpleNamespace(rc=rc, out=out, err="")
        return SimpleNamespace(rc=0, out="", err="")


class SelfhealTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="selfheal-case-"))
        self.life = self.tmp / "life"
        self.life.mkdir(parents=True)
        self.old_life = SH.LIFE
        SH.LIFE = self.life
        self.old_cfg_path = SH.CFG_PATH
        self.pyproject = self.tmp / "pyproject.toml"
        self.pyproject.write_text(PYPROJECT, encoding="utf-8")
        cfg = {"hermes": {"pyproject": str(self.pyproject),
                          "bin": "/fake/bin/hermes",
                          "restart_units": [], "dashboard_url": ""}}
        SH.CFG_PATH = self.tmp / "selfheal.json"
        SH.CFG_PATH.write_text(json.dumps(cfg), encoding="utf-8")

    def tearDown(self) -> None:
        SH.LIFE = self.old_life
        SH.CFG_PATH = self.old_cfg_path

    # [A] pin 定向升级，marker/注释保留
    def test_a_bump_pin_preserves_marker(self):
        old = SH._bump_pin(self.pyproject, "Pillow", "13.0.0")
        self.assertEqual(old, "12.3.0")
        line = next(l for l in self.pyproject.read_text(encoding="utf-8").splitlines()
                    if "Pillow" in l)
        self.assertIn("Pillow==13.0.0", line)
        self.assertIn("browser-harness 阻塞", line)   # 注释没被吃掉
        self.assertIn("python_version >= '3.14'", line)  # marker 没被吃掉
        # 大小写不敏感命中（pyjwt vs PyJWT）
        self.assertEqual(SH._bump_pin(self.pyproject, "pyjwt", "2.14.0"), "2.13.0")

    # [B] 上游阻塞：lock 失败 → pin 回滚 + 转 watch 台账（不占待人工卡）
    def test_b_blocked_rolls_back_and_watches(self):
        SH._scan_targets = lambda: (
            [{"pkg": "Pillow==12.3.0", "fixed": ["13.0.0"]}], "sigb", 100)
        SH.PEXEC.run = FakeRunner([(["pm", "lock"], 1,
                                    "unsolvable: browser-harness pins pillow==12.3.0")])
        self.assertEqual(SH.cmd_heal(), 0)
        line = next(l for l in self.pyproject.read_text(encoding="utf-8").splitlines()
                    if "Pillow" in l)
        self.assertIn("Pillow==12.3.0", line)   # pin 已回滚
        watch = SH._watch_rows()
        self.assertEqual(len(watch), 1)
        self.assertEqual(watch[0]["pkg"], "Pillow==12.3.0")
        self.assertIn("browser-harness", watch[0]["blocker"])
        # 未占待人工卡
        p = self.life / "needs-human.jsonl"
        nh = ([json.loads(l) for l in p.read_text().splitlines()] if p.exists() else [])
        self.assertFalse(any("Pillow" in str(r.get("problem") or "") for r in nh))

    # [C] 完整治愈（cmd 层）：收据 + 待人工行收档
    def test_c_healed_writes_receipt_and_resolves(self):
        sig = "abc123def456"
        PSTATE.JsonState(self.life).append(
            "needs-human.jsonl",
            {"sig": sig, "problem": "供应链：Pillow==12.3.0 CRITICAL"})
        SH._scan_targets = lambda: (
            [{"pkg": "Pillow==12.3.0", "fixed": ["13.0.0"]}], sig, 100)
        SH.PEXEC.run = FakeRunner([(["pm", "lock"], 0, "ok"),
                                   (["pm", "install"], 0, "ok")])
        SH._rescan_cleared = lambda *a, **k: (True, "")
        self.assertEqual(SH.cmd_heal(), 0)
        receipt = [json.loads(l) for l in
                   (self.life / "selfheal.jsonl").read_text().splitlines()]
        self.assertEqual(receipt[-1]["outcome"], "healed")
        nh = [json.loads(l) for l in
              (self.life / "needs-human.jsonl").read_text().splitlines()]
        self.assertEqual(nh[-1]["resolved"]["by"], "autonomous-selfheal")

    # [D] 连续失败 ×3（cmd 层）才升级 needs-human
    def test_d_three_failures_escalate(self):
        SH._scan_targets = lambda: (
            [{"pkg": "PyJWT==2.13.0", "fixed": ["2.14.0"]}], "sigy", 100)
        SH.PEXEC.run = FakeRunner([(["pm", "install"], 1, "boom")])
        for i in range(3):
            self.assertEqual(SH.cmd_heal(), 0)
        rows = [json.loads(l) for l in
                (self.life / "needs-human.jsonl").read_text().splitlines()]
        esc = [r for r in rows if str(r.get("sig") or "").startswith("selfheal-fail")]
        self.assertEqual(len(esc), 1)
        self.assertIn("连续 3 次失败", esc[0]["problem"])
        # pin 已回滚
        line = next(l for l in self.pyproject.read_text(encoding="utf-8").splitlines()
                    if "PyJWT" in l)
        self.assertIn("PyJWT[crypto]==2.13.0", line)

    # [E] watch 解锁 → 自动全流程 → 台账移除
    def test_e_watch_unlock_heals(self):
        PSTATE.JsonState(self.life).append(
            "upstream-watch.jsonl",
            {"pkg": "Pillow==12.3.0", "want": "13.0.0",
             "blocker": "browser-harness", "attempts": 2})
        SH.PEXEC.run = FakeRunner([(["pm", "lock"], 0, "ok"),
                                   (["pm", "install"], 0, "ok")])
        SH._rescan_cleared = lambda *a, **k: (True, "")
        rc = SH.cmd_watch()
        self.assertEqual(rc, 0)
        self.assertEqual(SH._watch_rows(), [])       # 台账移除
        receipt = [json.loads(l) for l in
                   (self.life / "selfheal.jsonl").read_text().splitlines()]
        self.assertEqual(receipt[-1].get("via"), "upstream-unlock")
        line = next(l for l in self.pyproject.read_text(encoding="utf-8").splitlines()
                    if "Pillow" in l)
        self.assertIn("Pillow==13.0.0", line)        # 真升上去了


if __name__ == "__main__":
    unittest.main()
