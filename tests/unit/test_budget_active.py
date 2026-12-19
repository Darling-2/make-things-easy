#!/usr/bin/env python3
"""budget active 真口径独立回归（B5b）：hermes sessions 活跃和、cwd 归因、回退翻转。

运行：python3 tests/unit/test_budget_active.py
归因口径（B0a 实锤）：cwd 含 /topics/<name>（容器面会话）或
/worktrees/<name>-（叶子 worktree 会话）；在飞（ended NULL）计 now-started。
DB 缺失/坏 → (0.0, False) 回退 elapsed 近似。
"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from agent_stack.flow import budget as BUD  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class MultiProfileDbTests(unittest.TestCase):
    """2026-11-20 实锤回归：会话按 profile 分库，真口径必须跨库求和。"""

    def test_multi_profile_db_sum(self):
        store = TopicStore(Path(self.home) / "topics")
        root = Path(self.home) / "hermes-root"
        (root / "profiles" / "worker").mkdir(parents=True)
        dbs = []
        for rel, rows in (
            ("state.db", [("s1", "/home/x/topics/ba-root/workspace", 0.0, 600.0)]),
            ("profiles/worker/state.db",
             [("s2", "/home/x/builder/worktrees/ba-root-ws1", 0.0, 1200.0)]),
        ):
            p = root / rel
            conn = sqlite3.connect(p)
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, "
                         "started_at REAL, ended_at REAL)")
            conn.executemany("INSERT INTO sessions VALUES (?,?,?,?)", rows)
            conn.commit()
            conn.close()
            dbs.append(p)
        with patch.object(BUD, "_tree_names", lambda s, n: ["ba-root"]), \
                patch.object(BUD, "_hermes_dbs", lambda root=None: dbs):
            h, real = BUD.active_hours_real(store, "ba-root")
        self.assertTrue(real, "两库可读应可信")
        self.assertAlmostEqual(h, 1800 / 3600.0, places=6,
                               msg="跨库求和 600+1200s=0.5h")

    def setUp(self):
        from _home_ctx import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)


class BudgetActiveTests(unittest.TestCase):
    def setUp(self):
        from _home_ctx import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def build(self):
        store = TopicStore(self.home / "topics")
        store.create("ba-root", "根目标", tag_for("human", submitted_by="t"))
        store.create("ba-child", "子目标", tag_for("human", submitted_by="t"))
        t = store.load("ba-root")
        store.set_phase("ba-root", t.phase, children=["ba-child"])
        return store

    def fake_db(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, "
                     "started_at REAL, ended_at REAL)")
        conn.executemany(
            "INSERT INTO sessions (id, cwd, started_at, ended_at) "
            "VALUES (?,?,?,?)", [
                ("s1", "/home/x/topics/ba-root/workspace", 100.0, 1300.0),
                # 20 分钟 = 1200s：树内容器面会话
                ("s2", "/home/x/builder/worktrees/ba-child-ws1", 0.0, 600.0),
                # 10 分钟：叶子 worktree 会话（前缀归因）
                ("s3", "/home/x/topics/other-topic/x", 0.0, 9999.0),
                # 树外：不计
                ("s4", "/home/x/builder/worktrees/ba-child-other", 0.0, 60.0),
            ])
        conn.commit()
        conn.close()

    def test_active_hours_real_sums_tree_only(self):
        store = self.build()
        db = self.home / "fake-state.db"
        self.fake_db(db)
        hours, ok = BUD.active_hours_real(store, "ba-root", db_path=db)
        self.assertTrue(ok)
        # s1 1200s + s2 600s + s4 60s（ba-child 前缀）= 1860s
        self.assertAlmostEqual(hours, 1860.0 / 3600.0, places=6)
        # 树外会话必须被排除（9999s 不入账）
        self.assertLess(hours, 3.0)

    def test_inflight_session_counted_to_now(self):
        store = self.build()
        db = self.home / "fake2.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, "
                     "started_at REAL, ended_at REAL)")
        conn.execute("INSERT INTO sessions VALUES ('f1', "
                     "'/x/topics/ba-root/w', 0.0, NULL)")
        conn.commit()
        conn.close()
        now = datetime.fromtimestamp(300.0)
        hours, ok = BUD.active_hours_real(store, "ba-root", db_path=db,
                                          now=now)
        self.assertTrue(ok)
        self.assertAlmostEqual(hours, 300.0 / 3600.0, places=6)

    def test_missing_db_falls_back(self):
        store = self.build()
        hours, ok = BUD.active_hours_real(
            store, "ba-root", db_path=self.home / "no-such.db")
        self.assertFalse(ok)
        self.assertEqual(hours, 0.0)

    def test_snapshot_estimated_flag_flips(self):
        """snapshot 的 estimated 随 DB 可读性翻转（B7 语义的函数级钉）。"""
        store = self.build()
        db = self.home / "fake3.db"
        self.fake_db(db)
        with patch.object(BUD, "_hermes_dbs", lambda root=None: [db]):
            s = BUD.snapshot(store, "ba-root")
            self.assertFalse(s["active_h_estimated"])
            self.assertGreater(s["active_h"], 0.0)
        with patch.object(BUD, "_hermes_dbs",
                          lambda root=None: [self.home / "no-such.db"]):
            s2 = BUD.snapshot(store, "ba-root")
            self.assertTrue(s2["active_h_estimated"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
