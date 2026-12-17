#!/usr/bin/env python3
"""容器人工介入独立回归（B5 深升级）：ws 打回带人话意见 / running 拒 / topic 存账。

运行：python3 tests/unit/test_container_intervention.py
复用 microfix.bounce（CAS→revising→rework_round+1→exec-rework-N 信封，
意见进 materials=下次派发 seed_feedback）；applied/rejected 全留痕。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from agent_stack.contracts import (  # noqa: E402
    Workstream, WorkstreamState,
)
from agent_stack.flow import runner as RN  # noqa: E402
from agent_stack.flow import intervention as IV  # noqa: E402
from agent_stack.flow import microfix as MF  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class ContainerInterventionTests(unittest.TestCase):
    def setUp(self):
        from test_unit_runner import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def build(self, ws_state="succeeded", rework=0):
        store = TopicStore(self.home / "topics")
        name = "ci-root"
        store.create(name, "交付两份文档", tag_for("human", submitted_by="t"))
        store.set_phase(name, "execution_dispatching",
                        unit_id="unit-ci-root-0001", depth=0,
                        root_topic_id="unit-ci-root-0001")
        ws = Workstream(id="doc-ws", part="doc-ws",
                        unit_id="unit-ws-doc-0001",
                        write_set=["docs/a.md"], state=ws_state,
                        rework_round=rework,
                        worktree=str(self.home / "wt-doc"))
        store.save_workstreams(name, [ws])
        return store, name

    def submit(self, store, name, scope, prompt, target=""):
        return IV.submit(store, name, scope=scope, prompt=prompt,
                         target=target, author="human")

    def events(self, store, name):
        return [json.loads(x) for x in
                (store.dir(name) / "events.jsonl").read_text(
                    encoding="utf-8").splitlines() if x.strip()]

    def test_ws_bounce_carries_human_note(self):
        """scope=workstream：叶子打回，exec-rework-1 materials 带人话原话。"""
        store, name = self.build()
        self.submit(store, name, "workstream",
                    "第三章的口径改成本机优先", target="doc-ws")
        RN._apply_container_intervention(store, store.load(name))
        rows = {w.id: w for w in store.load_workstreams(name)}
        self.assertEqual(rows["doc-ws"].state,
                         WorkstreamState.REVISING.value)
        self.assertEqual(rows["doc-ws"].rework_round, 1)
        bb_iv = MF
        from agent_stack.flow.blackboard import Blackboard
        bb = Blackboard(store.dir(name))
        env = bb.read_dispatch(rows["doc-ws"].unit_id, "exec-rework-1")
        self.assertIn("本机优先", json.dumps(env.get("materials") or [],
                                            ensure_ascii=False))
        ivs = IV.pending(store, name)
        self.assertEqual(ivs, [])  # 已标记 applied
        evs = [e["event"] for e in self.events(store, name)]
        self.assertIn("intervention.bounced", evs)

    def test_running_ws_honestly_rejected(self):
        """RUNNING 叶子（在飞无安全点）→ rejected 留痕，不拆会话。"""
        store, name = self.build(ws_state="running")
        self.submit(store, name, "workstream", "改口径", target="doc-ws")
        RN._apply_container_intervention(store, store.load(name))
        rows = {w.id: w for w in store.load_workstreams(name)}
        self.assertEqual(rows["doc-ws"].state,
                         WorkstreamState.RUNNING.value)
        evs = [e["event"] for e in self.events(store, name)]
        self.assertIn("intervention.rejected", evs)

    def test_topic_scope_note_recorded(self):
        """scope=topic：意见进 human_feedback 台账+事件（不动相位）。"""
        store, name = self.build()
        self.submit(store, name, "topic", "整体节奏放慢，先对齐验收口径")
        RN._apply_container_intervention(store, store.load(name))
        t = store.load(name)
        self.assertIn("整体节奏放慢",
                      json.dumps(t.human_feedback or {}, ensure_ascii=False))
        evs = [e["event"] for e in self.events(store, name)]
        self.assertIn("intervention.applied", evs)

    def test_blocked_ws_not_revived(self):
        """blocked 叶子不复活（bounce 终态闸同款）→ rejected 留痕。"""
        store, name = self.build(ws_state="blocked")
        self.submit(store, name, "workstream", "再试一次", target="doc-ws")
        RN._apply_container_intervention(store, store.load(name))
        rows = {w.id: w for w in store.load_workstreams(name)}
        self.assertEqual(rows["doc-ws"].state,
                         WorkstreamState.BLOCKED.value)
        evs = [e["event"] for e in self.events(store, name)]
        self.assertIn("intervention.rejected", evs)

    def test_run_once_routes_container_interventions(self):
        """run_once 分流：容器介入在主循环被取用（经典分支不碰容器）。"""
        store, name = self.build()
        self.submit(store, name, "workstream", "改口径", target="doc-ws")
        ctx = RN.Context(store=store, log=lambda m: None,
                         limits={**RN.DEFAULTS})
        RN.run_once(store=store, log=lambda m: None)
        # run_once 会继续把 revising 叶子派发出去（容器路由）——断言
        # 打回事件而非终态（终态由容器链自己走）。
        evs = [e["event"] for e in self.events(store, name)]
        self.assertIn("intervention.bounced", evs)


if __name__ == "__main__":
    unittest.main(verbosity=1)
