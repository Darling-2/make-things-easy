#!/usr/bin/env python3
"""待人工处置动作（console.action nh_do resolve/snooze）的契约。
旧 nh_resolve/nh_snooze sig 别名保留兼容，但同走 human_actions
审计链（见 [G]/[H]）；新面 sig 作 nh_do id 传入。

  [A] resolve：行内打 resolved 标记（收据留档）、渲染层不再计数；
  [B] snooze：snooze_until 未到→隐藏；过期→回屏；
  [C] sig 非法/未知 → ok=False 不写账；
  [D] sig 留在文件里（供应链扫描的全表去重不被破坏）；
  [G] 审计哈希链：intent 先行 + result 补行、seq 单调、篡改可检；
  [H] 审计落不了账 → 动作拒绝执行（fail-closed），账本不变；
  [I] payload author 自报不作身份，actor 只认认证口径。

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
        self.assertEqual(rows[0]["resolved"]["by"], "dashboard-token")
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

    # [G] 审计哈希链：intent/result、seq 单调、篡改一行 verify 报错
    def test_g_audit_chain_intent_result_and_tamper(self):
        from agent_stack.ports import audit as PAUDIT
        self._write([{"sig": _sig("e"), "problem": "x"}])
        r = CON.action({"action": "nh_resolve", "sig": _sig("e"),
                        "author": "mallory"}, who="web")
        self.assertTrue(r["ok"], r)
        chain = self.life / "audit.jsonl"
        rows = [json.loads(ln) for ln in
                chain.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([x["detail"]["phase"] for x in rows],
                         ["intent", "result"])
        self.assertEqual([x["seq"] for x in rows], [1, 2])
        # [I] 自报 author 不作身份
        self.assertTrue(all(x["actor"] == "dashboard-token" for x in rows))
        self.assertEqual(self._rows()[0]["resolved"]["by"],
                         "dashboard-token")
        self.assertTrue(PAUDIT.verify(chain)["ok"])
        # 篡改 result 行的 actor → 链断，verify 指出断点 seq
        rows[1]["actor"] = "mallory"
        chain.write_text("".join(json.dumps(x) + "\n" for x in rows),
                         encoding="utf-8")
        v = PAUDIT.verify(chain)
        self.assertFalse(v["ok"])
        self.assertEqual(v["break_seq"], 2)

    # [J] 外部锚定：锚后整表重算链内自洽，但对锚校验必须暴露
    def test_j_audit_anchor_catches_full_rewrite(self):
        import os
        import stat as _stat
        from agent_stack.ports import audit as PAUDIT
        chain = self.life / "audit.jsonl"
        PAUDIT.append(chain, actor="dashboard-token",
                      action="outbox.decide", target="t/1")
        anc = PAUDIT.anchor(chain)
        self.assertEqual(anc["seq"], 1)
        self.assertEqual(
            _stat.S_IMODE(os.stat(anc["anchor_path"]).st_mode), 0o600)
        self.assertTrue(PAUDIT.verify(chain, anc["anchor_path"])["ok"])
        # 同 uid 整表重写并重算：无锚 verify 过（诚实边界），对锚必红
        rows = [json.loads(ln) for ln in
                chain.read_text(encoding="utf-8").splitlines() if ln.strip()]
        rows[0]["actor"] = "mallory"
        prev = PAUDIT.GENESIS_HASH
        for r in rows:
            r["prev_hash"] = prev
            r["hash"] = PAUDIT._row_hash(r)
            prev = r["hash"]
        chain.write_text("".join(json.dumps(x) + "\n" for x in rows),
                         encoding="utf-8")
        self.assertTrue(PAUDIT.verify(chain)["ok"])
        v = PAUDIT.verify(chain, anc)
        self.assertFalse(v["ok"])
        self.assertEqual(v["break_seq"], 1)
        # 截断到锚 seq 以下 / 锚坏形状都 fail-closed
        chain.write_text("", encoding="utf-8")
        self.assertFalse(PAUDIT.verify(chain, anc)["ok"])
        self.assertFalse(PAUDIT.verify(chain, {"seq": "x"})["ok"])

    # [H] 审计先行落不了账 → 动作未执行，needs-human 账本不变
    def test_h_audit_failure_blocks_action(self):
        self._write([{"sig": _sig("f"), "problem": "x"}])
        (self.life / "audit.jsonl").mkdir()  # 链账不可写
        before = self.ledger.read_text(encoding="utf-8")
        r = CON.action({"action": "nh_resolve", "sig": _sig("f")},
                       who="web")
        self.assertFalse(r["ok"], r)
        self.assertIn("未执行", r["why"])
        self.assertEqual(self.ledger.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
