#!/usr/bin/env python3
"""cancel-subtree 持久队列独立回归：CLI 只追加、单推进器消费、崩溃重放幂等。

运行：python3 tests/unit/test_cancel_queue.py
规格 R12+R13 闭合：取消请求持久化于根黑板队列；先落 verdict 再执行；
取消语义=安全停止（paused_by=flow:manual，不自动醒、只有显式 resume 能解）。
"""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))

from agent_stack.contracts import PausedBy  # noqa: E402
from agent_stack.flow import cancel_queue as CQ  # noqa: E402
from agent_stack.flow import unit_runner as UR  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


def _events(store, name):
    p = store.dir(name) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(x) for x in
            p.read_text(encoding="utf-8").splitlines() if x.strip()]


class CancelQueueTests(unittest.TestCase):
    def setUp(self):
        """每个用例独立临时 home（复用 test_unit_runner 的 home_ctx）。"""
        from test_unit_runner import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def build(self):
        """根容器 + 一层子容器（手工盖章 unit_id），子容器挂进根 children。"""
        store = TopicStore(self.home / "topics")
        root, child = "cx-root", "cx-child"
        store.create(root, "根目标", tag_for("human", submitted_by="t"))
        store.create(child, "子目标", tag_for("human", submitted_by="t"))
        store.set_phase(child, "expanding", unit_id="unit-child-0001")
        t = store.load(root)
        store.set_phase(root, t.phase, children=[child])
        return store, root, child

    def queue_root(self, store, root):
        return store.dir(root) / "blackboard"

    # ── 队列基础 ──

    def test_submit_dedup_and_read(self):
        store, root, child = self.build()
        q = self.queue_root(store, root)
        r1 = CQ.submit(q, "unit-child-0001", reason="用户要求", by="human")
        self.assertFalse(r1["deduped"])
        r2 = CQ.submit(q, "unit-child-0001", reason="再点一次")
        self.assertTrue(r2["deduped"])
        self.assertEqual(r2["request_id"], r1["request_id"])
        rows = CQ.view(q)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")
        r3 = CQ.submit(q, "unit-other-9999")
        self.assertFalse(r3["deduped"])
        self.assertEqual(len(CQ.view(q)), 2)

    def test_torn_tail_tolerated(self):
        store, root, child = self.build()
        q = self.queue_root(store, root)
        CQ.submit(q, "unit-child-0001")
        with (q / CQ.QUEUE).open("a", encoding="utf-8") as f:
            f.write('{"request_id":"torn-1","status":"pend')  # 尾撕裂半行
        rows = CQ.view(q)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")

    def test_manual_not_auto_resume(self):
        """词表钉子：MANUAL 不在自暂停冷却集——取消不会被冷却自动唤醒。"""
        self.assertNotIn(PausedBy.MANUAL.value, PausedBy.cooldown())

    # ── 消费语义 ──

    def test_consume_rejects_unknown_target(self):
        store, root, child = self.build()
        q = self.queue_root(store, root)
        CQ.submit(q, "unit-ghost-404")
        ctx = UR.default_context(root, store=store)
        self.assertEqual(CQ.consume(ctx), 1)
        rows = CQ.view(q)
        self.assertEqual(rows[0]["status"], "rejected")
        self.assertEqual(rows[0]["verdict"], "target_not_found")
        evs = [e["event"] for e in _events(store, root)]
        self.assertIn("cancel.rejected", evs)
        self.assertEqual(CQ.consume(ctx), 0)  # rejected 不再处理（幂等）

    def test_consume_terminal_noop(self):
        store, root, child = self.build()
        store.transition_topic(child, "expanding", "closed",
                               terminal_outcome="failed")
        q = self.queue_root(store, root)
        CQ.submit(q, "unit-child-0001")
        ctx = UR.default_context(root, store=store)
        self.assertEqual(CQ.consume(ctx), 1)
        rows = CQ.view(q)
        self.assertEqual(rows[0]["status"], "done")
        self.assertIn("no-op", rows[0]["verdict"])

    def test_consume_stops_subtree_idempotent(self):
        store, root, child = self.build()
        store.set_phase(child, "executing", unit_id="unit-child-0001")
        q = self.queue_root(store, root)
        CQ.submit(q, "unit-child-0001", reason="用户取消")
        ctx = UR.default_context(root, store=store)
        self.assertEqual(CQ.consume(ctx), 1)
        c = store.load(child)
        self.assertEqual(c.phase, "paused")
        self.assertEqual(c.paused_by, PausedBy.MANUAL.value)
        rows = CQ.view(q)
        self.assertEqual([r["status"] for r in rows], ["done"])
        evs = [e["event"] for e in _events(store, child)]
        self.assertEqual(evs.count("unit.cancel.stopped"), 1)
        # 重放：done 不再处理，无重复停止事件
        self.assertEqual(CQ.consume(ctx), 0)
        evs2 = [e["event"] for e in _events(store, child)]
        self.assertEqual(evs2.count("unit.cancel.stopped"), 1)

    def test_crash_replay_between_accept_and_done(self):
        """模拟「accepted 已落盘、停止动作没执行完就崩」：重放续做幂等。"""
        store, root, child = self.build()
        store.set_phase(child, "executing", unit_id="unit-child-0001")
        q = self.queue_root(store, root)
        CQ.submit(q, "unit-child-0001")
        reqs = CQ.view(q)
        CQ._append(q, CQ._verdict(reqs[0], "accepted", ""))  # 崩溃点：verdict 后、动作前
        ctx = UR.default_context(root, store=store)
        self.assertEqual(CQ.consume(ctx), 1)
        self.assertEqual(store.load(child).phase, "paused")
        rows = CQ.view(q)
        self.assertEqual(rows[0]["status"], "done")

    def test_step_hook_drains_queue(self):
        """step 顶部消费：控制面动作先于控制态检查——paused 的根也能消费。"""
        store, root, child = self.build()
        store.set_phase(child, "executing", unit_id="unit-child-0001")
        # 根先被人工暂停（控制态非 active），取消仍要能消费
        store.transition_topic(root, store.load(root).phase, "paused",
                               paused_by=PausedBy.MANUAL.value)
        q = self.queue_root(store, root)
        CQ.submit(q, "unit-child-0001")
        ctx = UR.default_context(root, store=store)
        UR.step(root, ctx)
        self.assertEqual(store.load(child).phase, "paused")
        self.assertEqual(store.load(child).paused_by,
                         PausedBy.MANUAL.value)

    # ── CLI ──

    def test_cli_tree_readonly(self):
        store, root, child = self.build()
        from scripts.flow import cmd_tree
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cmd_tree(type("A", (), {"topic": root})(), store=store)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("cx-root", out)
        self.assertIn("cx-child", out)
        self.assertIn("phase=expanding", out)

    def test_cli_cancel_subtree_routes_to_root_queue(self):
        store, root, child = self.build()
        from scripts.flow import cmd_cancel_subtree
        args = type("A", (), {"unit": "unit-child-0001", "reason": "测试",
                              "by": "human"})()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cmd_cancel_subtree(args, store=store)
        self.assertEqual(rc, 0)
        self.assertIn("已入队", buf.getvalue())
        q = self.queue_root(store, root)  # 请求必须落在根黑板（沿 parent 链上溯）
        rows = CQ.view(q)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target_unit_id"], "unit-child-0001")
        # 未知目标：rc=2 且不落盘
        args2 = type("A", (), {"unit": "unit-none-000", "reason": "",
                               "by": ""})()
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cmd_cancel_subtree(args2, store=store)
        self.assertEqual(rc2, 2)
        self.assertEqual(len(CQ.view(q)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
