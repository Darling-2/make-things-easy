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
import time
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




class BudgetLeaseTests(unittest.TestCase):
    """预算预留租约化负向：幂等结算/过期回收/0 上限回退/全局日账/实际用量。"""

    def setUp(self):
        from _home_ctx import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()
        self.seq = 0

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def make_ctx(self, budget=None, llm=None, checker=None):
        from agent_stack.flow.quad_runner import QuadContext
        from agent_stack.store.quad import QuadStore
        self.seq += 1
        name = f"lease-{self.seq}"
        store = TopicStore(self.home / "topics")
        store.create(name, "目标", tag_for("human", submitted_by="t"))
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root",
                        budget=budget or {})
        QuadStore(store, name).init_root("root", "目标", {})
        ctx = QuadContext(
            topics=store, topic=name, root_id="root",
            llm=llm or (lambda prompt, **kw: {"ok": True}),
            session=lambda *a, **kw: (0, "DONE"),
            checker=checker or (lambda material, **kw: {"verdict": "pass"}))
        return ctx

    def usage(self, ctx):
        return ctx.store.load("root").usage

    def test_duplicate_settle_idempotent_and_unknown_fail_closed(self):
        from agent_stack.flow import quad_runner as QR
        ctx = self.make_ctx({"topic_max_calls": 100,
                             "topic_max_tokens": 100000,
                             "topic_max_active_wall_h": 10})
        root = ctx.store.load("root")
        res = QR._reserve_call(ctx, root, "llm", est_tokens=800,
                               est_wall_s=8.0)
        self.assertTrue(res["id"])
        ledger = self.usage(ctx)["reservations"]
        self.assertIn(res["id"], ledger)
        self.assertEqual(ledger[res["id"]]["tokens"], 800)
        QR._record_usage(ctx, root, tokens_in=100, tokens_out=50,
                         active_s=1.0, reservation=res)
        before = dict(self.usage(ctx))
        # 重复结算：不重复入账、不吃并行者预留。
        other = QR._reserve_call(ctx, root, "llm", est_tokens=500,
                                 est_wall_s=5.0)
        out = QR._record_usage(ctx, root, tokens_in=100, tokens_out=50,
                               active_s=1.0, reservation=res)
        self.assertTrue(out["duplicate_settle"])
        usage = self.usage(ctx)
        self.assertEqual(usage["tokens_in"], before["tokens_in"])
        self.assertEqual(usage["reserved_tokens"], 500)
        # 未知 id 直接调 store：fail-closed 不改账。
        with self.assertRaises(RuntimeError):
            ctx.store.adjust_usage(
                "root", tokens_in=999,
                settle_reservation_id="no-such-reservation")
        self.assertEqual(self.usage(ctx)["tokens_in"], before["tokens_in"])
        QR._settle_reservation(ctx, root, other, active_s=0.1,
                               result={"usage": {"input_tokens": 10,
                                                  "output_tokens": 5}})
        self.assertEqual(self.usage(ctx)["reserved_tokens"], 0)

    def test_expired_reservation_reclaimed_on_next_reserve(self):
        import os
        import time
        from agent_stack.flow import quad_runner as QR
        ctx = self.make_ctx({"topic_max_calls": 100,
                             "topic_max_tokens": 1000,
                             "topic_max_active_wall_h": 10})
        root = ctx.store.load("root")
        dead = QR._reserve_call(ctx, root, "executor", est_tokens=900,
                                est_wall_s=9.0)
        # 模拟 owner 进程被杀：租约改成已死 pid + 过期时间。
        usage = dict(self.usage(ctx))
        entry = dict(usage["reservations"][dead["id"]])
        entry["owner_pid"] = 999999
        entry["created_at"] = time.time() - 3 * 3600
        usage["reservations"] = {dead["id"]: entry}
        ctx.store.update("root", usage=usage)
        # 下一次预留先回收：额度恢复（不再永久泄漏），估算入账标注。
        fresh = QR._reserve_call(ctx, root, "llm", est_tokens=100,
                                 est_wall_s=1.0)
        usage = self.usage(ctx)
        self.assertNotIn(dead["id"], usage["reservations"])
        self.assertEqual(usage["estimated_tokens"], 900)
        self.assertEqual(usage["tokens_in"], 900)
        self.assertEqual(usage["reserved_tokens"], fresh["tokens"])
        self.assertNotEqual(os.getpid(), 999999)

    def test_settle_and_reclaim_same_call_no_crash_or_double_release(self):
        from agent_stack.flow import quad_runner as QR
        ctx = self.make_ctx({"topic_max_calls": 100,
                             "topic_max_tokens": 5000,
                             "topic_max_active_wall_h": 10})
        root = ctx.store.load("root")
        dead = QR._reserve_call(ctx, root, "executor", est_tokens=900,
                                est_wall_s=9.0)
        usage = dict(self.usage(ctx))
        entry = dict(usage["reservations"][dead["id"]])
        entry["owner_pid"] = 999999
        entry["created_at"] = time.time() - 3 * 3600  # 触发 TTL 到期回收（非 POSIX 无 pid 判死）
        usage["reservations"] = {dead["id"]: entry}
        ctx.store.update("root", usage=usage)
        # 带 budgets 的结算：对账回收和结算同一次调用，不能 KeyError，
        # 也不能把已经回收的 900 预留再释放一次。
        cur = ctx.store.adjust_usage(
            "root", tokens_in=50, tokens_out=10, active_s=1.0,
            settle_reservation_id=dead["id"], budgets=QR._budgets(ctx))
        self.assertFalse(cur.get("duplicate_settle"))
        usage = self.usage(ctx)
        self.assertNotIn(dead["id"], usage["reservations"])
        self.assertEqual(usage["reserved_tokens"], 0)
        self.assertEqual(usage["tokens_in"], 950)  # 回收估算 900 + 实际 50
        self.assertEqual(usage["tokens_out"], 10)
        self.assertEqual(usage["estimated_tokens"], 900)

    def test_global_unknown_settle_refund_does_not_decrement_other_calls(self):
        ctx = self.make_ctx({"topic_max_calls": 100,
                             "topic_max_tokens": 100000,
                             "topic_max_active_wall_h": 10})
        g = ctx.store.global_reserve("live-1", est_tokens=10,
                                     cap_calls=5, cap_tokens=1000)
        day = g["day"]
        before = ctx.store._global_read()["days"][day]["calls"]
        self.assertEqual(before, 1)
        out = ctx.store.global_settle("no-such-reservation",
                                      actual_tokens=0, refund_call=True)
        self.assertTrue(out.get("unknown"))
        after = ctx.store._global_read()["days"][day]["calls"]
        self.assertEqual(after, before)

    def test_zero_missing_nan_caps_fall_back_not_unlimited(self):
        import math
        from agent_stack.flow import quad_runner as QR
        ctx = self.make_ctx({"topic_max_calls": 0, "topic_max_tokens": -5,
                             "topic_max_active_wall_h": math.nan})
        budgets = QR._budgets(ctx)
        self.assertGreater(budgets["topic_max_calls"], 0)
        self.assertGreater(budgets["topic_max_tokens"], 0)
        self.assertGreater(budgets["topic_max_active_wall_h"], 0)
        ctx2 = self.make_ctx({})
        budgets2 = QR._budgets(ctx2)
        self.assertEqual(budgets2["topic_max_calls"],
                         budgets["topic_max_calls"])

    def test_global_daily_cap_rejects_across_topics(self):
        from agent_stack.flow import quad_context as QC
        from agent_stack.flow import quad_runner as QR
        caps = {"global_daily_max_calls": 2,
                "global_daily_max_tokens": 100000}
        # _global_budgets 正本在 quad_context（quad_runner 只是
        # 转引名，patch 那边不影响 quad_context 内部调用点）。
        with patch.object(QC, "_global_budgets", lambda: caps):
            ctx1 = self.make_ctx({"topic_max_calls": 100,
                                  "topic_max_tokens": 100000,
                                  "topic_max_active_wall_h": 10})
            ctx2 = self.make_ctx({"topic_max_calls": 100,
                                  "topic_max_tokens": 100000,
                                  "topic_max_active_wall_h": 10})
            r1 = QR._reserve_call(ctx1, ctx1.store.load("root"), "llm",
                                  est_tokens=10, est_wall_s=0.1)
            QR._settle_reservation(ctx1, ctx1.store.load("root"), r1,
                                   active_s=0.1,
                                   result={"usage": {"total_tokens": 10}})
            r2 = QR._reserve_call(ctx2, ctx2.store.load("root"), "llm",
                                  est_tokens=10, est_wall_s=0.1)
            QR._settle_reservation(ctx2, ctx2.store.load("root"), r2,
                                   active_s=0.1,
                                   result={"usage": {"total_tokens": 10}})
            # 两 Topic 各自远未满额，全局日账已满：第 3 次 fail-closed。
            with self.assertRaises(QR.QuadBudgetExceeded):
                QR._reserve_call(ctx1, ctx1.store.load("root"), "llm",
                                 est_tokens=10, est_wall_s=0.1)
            # 全局账跟随 store 根（测试隔离，不写真实账）。
            self.assertTrue(
                (self.home / "topics" / ".global-budget.json").is_file())

    def test_llm_actual_usage_and_estimated_fallback(self):
        from agent_stack.flow import quad_runner as QR
        ctx = self.make_ctx(
            {"topic_max_calls": 100, "topic_max_tokens": 1000000,
             "topic_max_active_wall_h": 10},
            llm=lambda prompt, **kw: {
                "ok": True,
                "usage": {"prompt_tokens": 111, "completion_tokens": 22},
                "attempts": 3})
        root = ctx.store.load("root")
        QR._call_llm(ctx, root, "p")
        usage = self.usage(ctx)
        self.assertEqual(usage["tokens_in"], 111)
        self.assertEqual(usage["tokens_out"], 22)
        # 内部重试 3 次：1 次预留 + 2 extra calls 入账。
        self.assertEqual(usage["calls"], 3)
        self.assertEqual(usage["reserved_tokens"], 0)

        ctx2 = self.make_ctx(
            {"topic_max_calls": 100, "topic_max_tokens": 1000000,
             "topic_max_active_wall_h": 10},
            llm=lambda prompt, **kw: {"ok": True})
        QR._call_llm(ctx2, ctx2.store.load("root"), "p")
        usage2 = self.usage(ctx2)
        # 无 usage 回报：按预留估算入账标注 estimated，绝不记 0。
        self.assertGreater(usage2["tokens_in"], 0)
        self.assertEqual(usage2["estimated_tokens"], usage2["tokens_in"])
        self.assertEqual(usage2["reserved_tokens"], 0)

    def test_checker_usage_recorded_and_settle_over_cap_keeps_verdict(self):
        from agent_stack.flow import quad_runner as QR
        ctx = self.make_ctx(
            {"topic_max_calls": 100, "topic_max_tokens": 100,
             "topic_max_active_wall_h": 10},
            checker=lambda material, **kw: {
                "verdict": "pass", "confidence": 0.9,
                "evidence_coverage": 0.9,
                "usage": {"input_tokens": 90, "output_tokens": 30}})
        root = ctx.store.load("root")
        verdict, passed, infra = QR._check(ctx, root, "C1", "plan", "材料")
        # 结算超上限不吞已成功的 verdict；熔断标记留给 step 下一拍。
        self.assertTrue(passed)
        self.assertFalse(infra)
        self.assertEqual(verdict["verdict"], "pass")
        usage = self.usage(ctx)
        self.assertEqual(usage["tokens_in"] + usage["tokens_out"], 120)
        self.assertTrue(ctx.budget_exceeded_reason)


if __name__ == "__main__":
    unittest.main(verbosity=1)
