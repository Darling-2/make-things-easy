#!/usr/bin/env python3
"""待人工处置动作（console.action nh_do resolve/snooze）的契约。
旧 nh_resolve/nh_snooze sig 别名已删（死 API），sig 作 id 传入。

  [A] resolve：行内打 resolved 标记（收据留档）、渲染层不再计数；
  [B] snooze：snooze_until 未到→隐藏；过期→回屏；
  [C] sig 非法/未知 → ok=False 不写账；
  [D] sig 留在文件里（供应链扫描的全表去重不被破坏）。

数据全部在临时 AGENT_STACK_LIFE_DIR 下，不碰真 home。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test_needs_human_actions：store/console 级联 import fcntl。"
          "真判定在设备上跑。")
    sys.exit(0)

from agent_stack.apps import console as CON  # noqa: E402


def _sig(s: str) -> str:
    return (s * 12)[:12]


class NeedsHumanActionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        life = Path(self._tmp.name) / "life"
        (life / "topics").mkdir(parents=True)
        self._old_life = os.environ.get("AGENT_STACK_LIFE_DIR")
        self._old_topics = os.environ.get("AGENT_STACK_TOPICS")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(life)
        os.environ["AGENT_STACK_TOPICS"] = str(life / "topics")
        self.life = life
        self.ledger = life / "needs-human.jsonl"
        CON._CACHE.clear() if hasattr(CON, "_CACHE") else None

    def tearDown(self) -> None:
        if self._old_life is None:
            os.environ.pop("AGENT_STACK_LIFE_DIR", None)
        else:
            os.environ["AGENT_STACK_LIFE_DIR"] = self._old_life
        if self._old_topics is None:
            os.environ.pop("AGENT_STACK_TOPICS", None)
        else:
            os.environ["AGENT_STACK_TOPICS"] = self._old_topics
        self._tmp.cleanup()

    def _write(self, rows: list[dict]) -> None:
        self.ledger.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8")

    def _rows(self) -> list[dict]:
        out = []
        for ln in self.ledger.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                out.append(json.loads(ln))
        return out

    # [A] resolve：标记+收据、渲染层隐藏
    def test_a_resolve_marks_and_hides(self):
        self._write([{"sig": _sig("a"), "problem": "供应链：pillow CRITICAL",
                      "needs": "人的决定"}])
        r = CON.action({"action": "nh_do", "op": "resolve", "id": _sig("a"),
                        "note": "升级完成"}, who="web")
        self.assertTrue(r["ok"], r)
        rows = self._rows()
        self.assertEqual(len(rows), 1)          # 行还在（去重靠它）
        self.assertEqual(rows[0]["resolved"]["by"], "web")
        self.assertIn("升级完成", rows[0]["resolved"]["note"])
        nh = CON._needs_human()
        self.assertEqual(nh["count"], 0)        # 渲染层不再计数
        self.assertEqual(nh["items"], [])

    # [B] snooze：挂起隐藏、过期回屏
    def test_b_snooze_and_expiry(self):
        self._write([{"sig": _sig("b"), "problem": "x"}])
        r = CON.action({"action": "nh_do", "op": "snooze", "id": _sig("b"), "hours": 24},
                       who="web")
        self.assertTrue(r["ok"], r)
        self.assertEqual(CON._needs_human()["count"], 0)
        # 手动把 snooze_until 改到过去 → 回屏
        rows = self._rows()
        rows[0]["snooze_until"] = "2000-01-01 00:00"
        self._write(rows)
        self.assertEqual(CON._needs_human()["count"], 1)
        # hours 越界被钳到 168
        r2 = CON.action({"action": "nh_do", "op": "snooze", "id": _sig("b"), "hours": 9999},
                        who="web")
        self.assertTrue(r2["ok"])
        until = self._rows()[0]["snooze_until"]
        self.assertLessEqual(until, time.strftime("%Y-%m-%d %H:%M",
                                                  time.localtime(time.time()
                                                                 + 169 * 3600)))

    # [C] sig 非法/未知 → ok=False 且不写账
    def test_c_invalid_and_unknown_sig(self):
        self._write([{"sig": _sig("c"), "problem": "y"}])
        before = self.ledger.read_text(encoding="utf-8")
        r1 = CON.action({"action": "nh_do", "op": "resolve", "id": "zzz"}, who="web")
        self.assertFalse(r1["ok"])
        r2 = CON.action({"action": "nh_do", "op": "resolve", "id": _sig("nope")},
                        who="web")
        self.assertFalse(r2["ok"])
        self.assertEqual(self.ledger.read_text(encoding="utf-8"), before)

    # [D] sig 留在文件里（供应链扫描的全表去重不被破坏）
    def test_d_sig_still_present_for_dedup(self):
        self._write([{"sig": _sig("d"), "problem": "z"}])
        CON.action({"action": "nh_do", "op": "resolve", "id": _sig("d")}, who="web")
        sigs = {str(r.get("sig")) for r in self._rows()}
        self.assertIn(_sig("d"), sigs)

    def test_e_old_pending_survives_large_resolved_tail(self):
        old = {"sig": _sig("old"), "problem": "old pending", "at": "2020-01-01 00:00"}
        with self.ledger.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(old) + "\n")
            for i in range(3000):
                fh.write(json.dumps({"sig": _sig(f"done-{i}"), "resolved": {"by": "web"},
                                     "problem": "x" * 40}) + "\n")
        self.assertGreater(self.ledger.stat().st_size, 65536)
        nh = CON._needs_human()
        self.assertEqual(nh["count"], 1)
        self.assertEqual(nh["items"][0]["sig"], _sig("old"))

    def test_f_unreadable_ledger_is_unknown_not_zero(self):
        self.ledger.mkdir()
        nh = CON._needs_human()
        self.assertIsNone(nh["count"])
        self.assertTrue(nh["unreadable"])


if __name__ == "__main__":
    unittest.main()
