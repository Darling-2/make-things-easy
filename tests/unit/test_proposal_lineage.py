#!/usr/bin/env python3
"""提案血统账（flow/proposal_lineage）的幂等、容错与接线。

DGM 教训：自我改进系统必须有可追溯 lineage。这里钉住：
  [A][B] selected/outcome 各自幂等（重复不落两行）；
  [C]   空参拒绝；
  [D]   坏账行（半截 JSON）不废整本账；
  [E]   history 过滤；
  [F]   discover_tick 接线：探索者提议被选中立项时真的落 selected 行。
血统账是审计增强不是流程依赖——写不进去不能挡主流程（[D] 的反面也是契约）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test_proposal_lineage：flow/autonomy 级联 import fcntl。"
          "真判定在设备上跑。")
    sys.exit(0)

from agent_stack.flow import proposal_lineage as PL  # noqa: E402
from agent_stack.flow import autonomy as AUT  # noqa: E402
from agent_stack.flow import discovery as DISC  # noqa: E402


class FakeWS:
    def __init__(self, ok: bool) -> None:
        self.ok = ok


class FakeTopic:
    closed_reason = "终审通过"


class FakeStore:
    def exists(self, name: str) -> bool:
        return True

    def load(self, name: str):
        return FakeTopic()

    def load_workstreams(self, name: str):
        return [FakeWS(True), FakeWS(False)]


class ProposalLineageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = Path(self._tmp.name) / "proposals" / "lineage.jsonl"
        self._old_path = PL._ledger_path
        PL._ledger_path = lambda: self.ledger

    def tearDown(self) -> None:
        PL._ledger_path = self._old_path
        self._tmp.cleanup()

    def _rows(self) -> list[dict]:
        return PL._read_rows()

    # [A] selected：追加 + 同 (pid, topic) 幂等
    def test_a_selected_idempotent(self):
        self.assertTrue(PL.mark_selected("m-1", "t-x", "explorer"))
        self.assertFalse(PL.mark_selected("m-1", "t-x", "explorer"))
        rows = [r for r in self._rows() if r["event"] == "selected"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "m-1")
        self.assertEqual(rows[0]["source"], "explorer")
        # 同 id 不同 topic 是两条独立的选中记录
        self.assertTrue(PL.mark_selected("m-1", "t-y", "manager"))

    # [B] outcome：追加 + 幂等 + 字段真实
    def test_b_outcome_idempotent_with_stats(self):
        self.assertTrue(PL.mark_outcome("t-x", store=FakeStore()))
        self.assertFalse(PL.mark_outcome("t-x", store=FakeStore()))
        rows = [r for r in self._rows() if r["event"] == "outcome"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["closed_reason"], "终审通过")
        self.assertEqual(rows[0]["ws_ok"], "1")
        self.assertEqual(rows[0]["ws_total"], "2")

    # [C] 空参拒绝
    def test_c_empty_args_rejected(self):
        self.assertFalse(PL.mark_selected("", "t", "s"))
        self.assertFalse(PL.mark_selected("m", "", "s"))
        self.assertFalse(PL.mark_outcome(""))

    # [D] 坏账行不废整本账
    def test_d_corrupt_line_tolerated(self):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text(
            "not-json-at-all\n"
            + json.dumps({"event": "selected", "id": "m-9", "topic": "t-q",
                          "source": "manager", "at": "t"}, ensure_ascii=False)
            + "\n", encoding="utf-8")
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "m-9")
        # 幂等扫描照常工作（坏行不算 selected，新选中正常落账）
        self.assertTrue(PL.mark_selected("m-2", "t-z", "manager"))
        self.assertFalse(PL.mark_selected("m-2", "t-z", "manager"))

    # [E] history 过滤
    def test_e_history_filters(self):
        PL.mark_selected("m-3", "t-a", "explorer")
        PL.mark_selected("m-4", "t-b", "manager")
        PL.mark_outcome("t-a", store=FakeStore())
        self.assertEqual(len(PL.history(pid="m-3")), 1)
        self.assertEqual(len(PL.history(topic="t-a")), 2)
        self.assertEqual(len(PL.history(pid="m-4", topic="t-b")), 1)
        self.assertEqual(len(PL.history()), 3)


class DiscoverWiringTest(unittest.TestCase):
    """[F] discover_tick 立项成功时真的调 mark_selected（接线钉住）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("AGENT_STACK_LIFE_DIR")
        os.environ["AGENT_STACK_LIFE_DIR"] = self._tmp.name
        self.ledger = (Path(self._tmp.name) / "proposals" / "lineage.jsonl")

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("AGENT_STACK_LIFE_DIR", None)
        else:
            os.environ["AGENT_STACK_LIFE_DIR"] = self._old_env
        self._tmp.cleanup()

    def test_f_discover_tick_writes_selected(self):
        st: dict = {"proposals": [{"id": "m-x1", "source": "explorer",
                                   "problem": "p", "used_at": ""}]}
        with mock.patch.object(AUT, "_pick_seed",
                               lambda store, s: ("seed 文本", "explorer",
                                                 "m-x1", "")), \
             mock.patch.object(DISC, "run",
                               lambda **kw: SimpleNamespace(
                                   ok=True,
                                   topic=SimpleNamespace(name="t-lin"),
                                   note="ok")), \
             mock.patch.object(AUT, "knowledge_context", lambda seed, **kw: ""), \
             mock.patch.object(AUT, "load_state", lambda: dict(st)), \
             mock.patch.object(AUT, "_save", lambda s: None), \
             mock.patch.object(AUT, "_log_row", lambda row: None), \
             mock.patch.object(AUT, "_personal_due", lambda: False), \
             mock.patch.object(AUT, "_limits",
                               lambda: {"discovery_rounds": 2}):
            out = AUT.discover_tick(store=None)
        self.assertTrue(out["ok"])
        self.assertEqual(out["topic"], "t-lin")
        rows = PL._read_rows()
        sel = [r for r in rows if r.get("event") == "selected"]
        self.assertEqual(len(sel), 1)
        self.assertEqual(sel[0]["id"], "m-x1")
        self.assertEqual(sel[0]["topic"], "t-lin")


if __name__ == "__main__":
    unittest.main()
