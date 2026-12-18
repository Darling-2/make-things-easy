#!/usr/bin/env python3
"""features 事件去噪 + budget 僵尸护栏 独立回归。

运行：python3 tests/unit/test_features_budget.py
①features.sync：evidence-only 翻新落账本但不发事件；状态翻转才发
  （2026-11-20 实锤：SSO 63 条事件 22 条是 status 不变的抖动）。
②budget.active_hours_real：在飞挂死会话计到 last_activity+120s 封顶，
  不按 now 虚增（挂死 52min 的 panel 会话实锤）。
"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from agent_stack.flow import budget as BUD  # noqa: E402
from agent_stack.flow import features as FEAT  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class FeaturesDedupeTests(unittest.TestCase):
    def setUp(self):
        from _home_ctx import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def _ws(self, state="pending", evidence="e1"):
        from agent_stack.contracts.workstream import Workstream as _W
        return _W(id="ws-a", part="ws-a", unit_id="unit-fa",
                  write_set=["out.md"], state=state, evidence=evidence)

    def _events(self, store, name):
        import json
        p = store.dir(name) / "events.jsonl"
        if not p.is_file():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]

    def test_evidence_only_churn_emits_no_event(self):
        import json
        store = TopicStore(self.home / "topics")
        name = "feat-dedupe"
        store.create(name, "目标", tag_for("human", submitted_by="t"))
        # 首次 sync：seed 建行即预置 status → 无「翻转」可报（不发事件）
        FEAT.sync(store, name, [self._ws()])
        self.assertEqual(len([e for e in self._events(store, name)
                              if e.get("event") == "features.updated"]), 0)
        # 二次 sync：全同 → 无事件
        FEAT.sync(store, name, [self._ws()])
        self.assertEqual(len([e for e in self._events(store, name)
                              if e.get("event") == "features.updated"]), 0)
        # evidence-only 翻新（派发/被打回每轮改写）：落账本、不发事件
        FEAT.sync(store, name, [self._ws(evidence="e2 派发反馈")])
        led = store.load_feature_list(name)
        self.assertEqual(str(led["features"][0]["evidence"]), "e2 派发反馈")
        self.assertEqual(len([e for e in self._events(store, name)
                              if e.get("event") == "features.updated"]), 0)
        # 状态翻转：才发事件，且载荷形状不变（id+status）
        FEAT.sync(store, name, [self._ws(state="succeeded",
                                         evidence="e2 派发反馈")])
        evs = [e for e in self._events(store, name)
               if e.get("event") == "features.updated"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[-1]["changed"],
                         [{"id": "ws-a", "status": "passing"}])


class BudgetZombieGuardTests(unittest.TestCase):
    def setUp(self):
        from _home_ctx import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def test_inflight_capped_at_last_activity(self):
        store = TopicStore(self.home / "topics")
        store.create("zb-root", "目标", tag_for("human", submitted_by="t"))
        db = self.home / "zombie.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, "
                     "started_at REAL, ended_at REAL, last_activity_at REAL)")
        conn.executemany("INSERT INTO sessions VALUES (?,?,?,?,?)", [
            # 挂死会话：跑 300s 后挂住至今（now=10000）——只计 300+120
            ("hung", "/x/topics/zb-root/w", 0.0, None, 300.0),
            # 无 last_activity 的老库行：退回计到 now（保守口径）
            ("noact", "/x/topics/zb-root/w2", 0.0, None, None),
        ])
        conn.commit()
        conn.close()
        from datetime import datetime
        now = datetime.fromtimestamp(10000.0)
        with patch.object(BUD, "_tree_names", lambda s, n: ["zb-root"]), \
                patch.object(BUD, "_hermes_dbs", lambda root=None: [db]):
            h, real = BUD.active_hours_real(store, "zb-root", now=now)
        self.assertTrue(real)
        # hung=420s + noact=10000s = 10420s
        self.assertAlmostEqual(h, 10420 / 3600.0, places=6,
                               msg=f"挂死护栏：420s + 无 last_activity 10000s")


if __name__ == "__main__":
    unittest.main(verbosity=1)
