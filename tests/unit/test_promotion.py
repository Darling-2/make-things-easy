#!/usr/bin/env python3
"""叶子提升协议独立回归：fail-closed 闸、durable intent 崩溃矩阵、refines 方向。

运行：python3 tests/unit/test_promotion.py
规格 B13 修订版 + §5.10：提升=身份迁移走 intent（prepared→子容器→入册/
退役/ws 终态→committed）；生产深度（max_depth=1）下 promotion 必拒；
refines_check 参数序写死（guarantee 强化=compat(原g,新g)、assume 弱化=
compat(新a,原a)），用「正确序抓收窄、反向漏放」的不对称钉死方向。
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from agent_stack.contracts import WorkstreamState  # noqa: E402
from agent_stack.contracts.ag_contract import compat  # noqa: E402
from agent_stack.contracts.workstream import Workstream  # noqa: E402
from agent_stack.flow import promotion as PR  # noqa: E402
from agent_stack.flow.plan_check import refines_check  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


def _spec(ptype: str, rtype: str) -> dict:
    return {"name": "api",
            "params": [{"name": "x", "type": ptype, "required": True}],
            "returns": rtype}


class RefinesCheckTests(unittest.TestCase):
    def test_guarantee_strengthen_pass_and_catch(self):
        old_g = _spec("integer", "number")
        widened = _spec("number", "integer")    # 收更宽、返更窄 = 诚实强化
        self.assertEqual(refines_check(old_g, widened, None, None), [])
        narrowed = _spec("integer", "string")   # 返回从 number 放宽到 string
        bad = refines_check(old_g, narrowed, None, None)
        self.assertTrue(bad and all(
            x.startswith("refines.guarantee_strengthen.") for x in bad))

    def test_direction_pin_narrowing_caught_only_forward(self):
        """参数序钉子：provider 收窄接受范围——正确序必抓，反向漏放。"""
        old_g = _spec("number", "integer")      # 原保证：接受 number
        narrowed = _spec("integer", "integer")  # 新组合只接受 integer = 收窄
        self.assertTrue(refines_check(old_g, narrowed, None, None),
                        "正确序（原g 为期望）必须抓到收窄")
        self.assertEqual(compat(narrowed, old_g), [],
                         "反向（收窄方当期望）漏放——这就是参数序写死的原因")

    def test_assume_weaken_direction(self):
        old_a = _spec("number", "integer")      # 旧期望只会发 number
        weak_a = _spec("integer", "integer")    # 新期望只发 integer = 弱化 OK
        self.assertEqual(refines_check(None, None, old_a, weak_a), [])
        wide_a = _spec("number", "string")      # 新期望返回要求放宽
        bad = refines_check(None, None, old_a, wide_a)
        self.assertTrue(all(x.startswith("refines.assume_weaken.") for x in bad))

    def test_none_side_skipped(self):
        self.assertEqual(refines_check(None, None, None, None), [])


class PromotionTests(unittest.TestCase):
    def setUp(self):
        from test_unit_runner import home_ctx
        self._home = home_ctx()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def build(self):
        """父容器（depth=0，ws 已入册）+ 计划文件 + 黑板根。"""
        store = TopicStore(self.home / "topics")
        parent = "pm-root"
        store.create(parent, "大目标", tag_for("human", submitted_by="t"))
        store.set_phase(parent, "execution_dispatching",
                        unit_id="unit-parent-0001", depth=0, root=parent,
                        total_units=1)
        ws = Workstream(id="big-ws", part="big-ws", unit_id="unit-ws-0001",
                        write_set=["docs/big.md"])
        store.save_workstreams(parent, [ws])
        store.roster_add(parent, {"unit_id": "unit-ws-0001",
                                  "unit_kind": "workstream",
                                  "required_for_join": True,
                                  "order_key": "01", "created_seq": 1})
        (store.dir(parent) / "unit_plan.json").write_text(json.dumps({
            "units": [{"name": "big-ws", "goal": "独立交付的大功能",
                       "write_set": ["docs/big.md"]}]}), encoding="utf-8")
        return store, parent, ws, store.dir(parent) / "blackboard"

    def events(self, store, name):
        p = store.dir(name) / "events.jsonl"
        if not p.is_file():
            return []
        return [json.loads(x) for x in
                p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_promote_happy_path(self):
        store, parent, ws, bb = self.build()
        ok, child = PR.promote(store, bb, parent, ws, depth_cap=2)
        self.assertTrue(ok, child)
        self.assertEqual(child, "big-ws-sub")
        c = store.load(child)
        self.assertEqual(c.depth, 1)
        self.assertEqual(c.root_topic_id, "unit-parent-0001")  # 根 id=父的 root 或父自身全局 id
        self.assertTrue(c.unit_id)
        self.assertEqual(c.goal, "独立交付的大功能")
        # 名册：原单元退役留痕、子容器接棒同序位
        join = {e["unit_id"] for e in store.roster_join_set(parent)}
        self.assertIn(c.unit_id, join)
        self.assertNotIn("unit-ws-0001", join)
        retired = [e for e in store.load(parent).roster
                   if e.get("unit_id") == "unit-ws-0001"]
        self.assertTrue(retired and retired[0]["retired"]
                        and retired[0]["superseded_by"] == child)
        # 原 ws：终态 + 血统
        w2 = {w.id: w for w in store.load_workstreams(parent)}["big-ws"]
        self.assertEqual(w2.state, WorkstreamState.CANCELLED.value)
        self.assertEqual(w2.promoted_to_topic_id, child)
        # parent：children 挂链 + total_units 单调
        p2 = store.load(parent)
        self.assertIn(child, p2.children)
        self.assertEqual(p2.total_units, 2)
        # intent：committed
        intents = PR.view(bb)
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["state"], "committed")
        evs = [e["event"] for e in self.events(store, parent)]
        self.assertIn("unit.promotion", evs)

    def test_promote_reentrant_idempotent(self):
        """同 ws 重复 promote（含陈旧对象）：绝不建第二个子容器。"""
        store, parent, ws, bb = self.build()
        ok1, child1 = PR.promote(store, bb, parent, ws, depth_cap=2)
        ok2, child2 = PR.promote(store, bb, parent, ws, depth_cap=2)  # 陈旧对象重放
        self.assertTrue(ok1 and ok2)
        self.assertEqual(child1, child2)
        self.assertEqual([x["state"] for x in PR.view(bb)], ["committed"])

    def test_depth_cap_refuses_deeper_promotion(self):
        """深度收敛闸：child.depth ≤ depth_cap。

        max_depth=1（生产默认=v6.24 一层子容器语义）允许根级提升
        （child depth=1），但 depth-1 容器再提升（would-be depth 2）必拒
        ——depth>1 的放开走 fail-closed 三条件（b3_gate_passed 等）。
        """
        store, parent, ws, bb = self.build()
        # 根级提升（child depth=1 ≤ 1）：合法
        ok1, child = PR.promote(store, bb, parent, ws, depth_cap=1)
        self.assertTrue(ok1, child)
        # depth-1 子容器自己的叶子再提升：child depth=2 > 1 → 必拒
        sub = child
        store.set_phase(sub, "execution_dispatching",
                        unit_id=store.load(sub).unit_id)
        ws2 = Workstream(id="deep-ws", part="deep-ws",
                         unit_id="unit-ws-deep1", write_set=[])
        store.save_workstreams(sub, [ws2])
        store.roster_add(sub, {"unit_id": "unit-ws-deep1",
                               "unit_kind": "workstream",
                               "required_for_join": True,
                               "order_key": "01", "created_seq": 1})
        ok2, why2 = PR.promote(store, bb if False else store.dir(sub) / "blackboard",
                               sub, ws2, depth_cap=1)
        self.assertFalse(ok2)
        self.assertEqual(why2, "depth_cap")
        self.assertEqual(store.load(sub).depth, 1)

    def test_contract_bound_leaf_refused(self):
        """带契约 pin 的叶子：需要 §5.10 细化提案（B4-r2）——本批 fail-closed。"""
        store, parent, ws, bb = self.build()
        ws2 = Workstream(id="pin-ws", part="pin-ws", unit_id="unit-ws-0002",
                         contract_pins={"k": 1})
        store.save_workstreams(parent, [ws, ws2])
        store.roster_add(parent, {"unit_id": "unit-ws-0002",
                                  "unit_kind": "workstream",
                                  "required_for_join": True,
                                  "order_key": "02", "created_seq": 2})
        ok, why = PR.promote(store, bb, parent, ws2, depth_cap=3)
        self.assertFalse(ok)
        self.assertEqual(why, "contract_refinement_required")

    def test_quiescent_and_roster_gates(self):
        store, parent, ws, bb = self.build()
        ok, why = PR.promote(store, bb, parent, ws, depth_cap=3,
                             quiescent=False)
        self.assertFalse(ok)
        self.assertEqual(why, "session_not_quiescent")
        ghost = Workstream(id="ghost", part="ghost", unit_id="unit-ghost-9")
        ok2, why2 = PR.promote(store, bb, parent, ghost, depth_cap=3)
        self.assertFalse(ok2)
        self.assertEqual(why2, "ws_not_in_roster")

    def test_reconcile_rollforward_after_crash(self):
        """崩溃矩阵：prepared intent + 子容器已建 → rollforward 补齐 → committed。"""
        store, parent, ws, bb = self.build()
        child = "big-ws-sub"
        store.create(child, "独立交付的大功能", tag_for("human", submitted_by="t"))
        intent = {"promotion_id": "crash0001", "parent_topic_id": parent,
                  "origin_workstream_id": "big-ws", "origin_unit_id":
                  "unit-ws-0001", "child_topic_id": child,
                  "child_unit_id": "unit-child-abc", "child_depth": 1,
                  "target_goal": "独立交付的大功能", "order_key": "01",
                  "contract_refines": {}, "state": "prepared",
                  "created_seq": 2, "by": "t", "created_at": "t0"}
        self.assertTrue(PR.write_intent(bb, intent))
        done = PR.reconcile(bb, store)
        self.assertEqual(done, ["crash0001"])
        self.assertEqual(PR.view(bb)[0]["state"], "committed")
        c = store.load(child)
        self.assertEqual(c.unit_id, "unit-child-abc")  # 盖章沿用 intent，不另造
        self.assertEqual(c.depth, 1)
        self.assertIn(c.unit_id,
                      {e["unit_id"] for e in store.roster_join_set(parent)})

    def test_reconcile_abort_without_child(self):
        """崩溃矩阵：prepared、子容器没建 → abort（无孤儿）。"""
        store, parent, ws, bb = self.build()
        intent = {"promotion_id": "abort0001", "parent_topic_id": parent,
                  "origin_workstream_id": "big-ws", "origin_unit_id":
                  "unit-ws-0001", "child_topic_id": "never-created",
                  "child_unit_id": "unit-child-dead", "child_depth": 1,
                  "target_goal": "g", "order_key": "01",
                  "contract_refines": {}, "state": "prepared",
                  "created_seq": 2, "by": "t", "created_at": "t0"}
        PR.write_intent(bb, intent)
        self.assertEqual(PR.reconcile(bb, store), ["abort0001"])
        self.assertEqual(PR.view(bb)[0]["state"], "aborted")
        self.assertFalse(store.exists("never-created"))
        self.assertEqual(PR.reconcile(bb, store), [])  # aborted 不再处理


if __name__ == "__main__":
    unittest.main(verbosity=1)


class RefinesGateTests(PromotionTests):
    """§5.10 细化提案闸（B4-r2）：契约叶子带方向正确的提案可过闸。"""

    KEY = '{"consumer":"c","name":"n","provider":"p"}'

    def setup_pinned(self):
        store, parent, ws, bb = self.build()
        from agent_stack.flow.blackboard import Blackboard
        ws2 = Workstream(id="pin-ws", part="pin-ws", unit_id="unit-ws-0002",
                         contract_pins={self.KEY: 1})
        store.save_workstreams(parent, [ws, ws2])
        store.roster_add(parent, {"unit_id": "unit-ws-0002",
                                  "unit_kind": "workstream",
                                  "required_for_join": True,
                                  "order_key": "02", "created_seq": 2})
        bbobj = Blackboard(bb)
        return store, parent, ws2, bb, bbobj

    def test_valid_proposal_passes(self):
        store, parent, ws2, bb, bbobj = self.setup_pinned()
        old_g = _spec("integer", "number")
        old_a = _spec("number", "integer")
        good = {"guarantee": _spec("number", "integer"),   # 收更宽返更窄
                "assumes": _spec("integer", "integer")}    # 只发更窄
        with patch.object(bbobj, "read_current",
                          return_value={"guarantees": old_g,
                                        "assumes": old_a}):
            ok, child = PR.promote(store, bb, parent, ws2, depth_cap=3,
                                   bb=bbobj, refines={self.KEY: good})
        self.assertTrue(ok, child)
        intent = PR.view(bb)[0]
        self.assertEqual(intent["contract_refines"][self.KEY], "ok")
        self.assertEqual(intent["state"], "committed")

    def test_missing_proposal_refused(self):
        store, parent, ws2, bb, bbobj = self.setup_pinned()
        ok, why = PR.promote(store, bb, parent, ws2, depth_cap=3, bb=bbobj)
        self.assertFalse(ok)
        self.assertEqual(why, "contract_refinement_required")

    def test_direction_violation_refused(self):
        """提案把 provider 接受范围收窄（integer<number）→ 方向闸必抓。"""
        store, parent, ws2, bb, bbobj = self.setup_pinned()
        old_g = _spec("number", "integer")
        narrow = {"guarantee": _spec("integer", "integer"),  # 收窄=违规
                  "assumes": _spec("number", "integer")}
        with patch.object(bbobj, "read_current",
                          return_value={"guarantees": old_g,
                                        "assumes": old_g}):
            ok, why = PR.promote(store, bb, parent, ws2, depth_cap=3,
                                 bb=bbobj, refines={self.KEY: narrow})
        self.assertFalse(ok)
        self.assertTrue(why.startswith("refines_violation:"), why)


class TailTriggerTests(PromotionTests):
    """tail ADaPT 提升触发（B4-r2 接线，unit.adapt_promotion 默认关）。"""

    def build_tail(self, rework=9, state="blocked"):
        store, parent, ws, bb = self.build()
        store.set_phase(parent, "tail_planning")
        w2 = replace(ws, state=state, rework_round=rework)
        store.save_workstreams(parent, [w2])
        return store, parent, w2, bb

    def lims(self, **over):
        base = {"adapt_promotion": True, "max_depth": 1, "max_rework": 8,
                "depth_override": [], "max_total_units": 40}
        base.update(over)
        return base

    def ctx_of(self, store, parent):
        return UR.default_context(parent, store=store)

    def test_trigger_promotes_exhausted_leaf(self):
        store, parent, ws, bb = self.build_tail()
        with patch.object(UR, "unit_limits", lambda: self.lims()):
            ctx = self.ctx_of(store, parent)
            fired = UR._maybe_promote_failed(
                ctx, [{"id": "big-ws", "note": "始终截断"}])
        self.assertTrue(fired)
        child = store.load("big-ws-sub")
        self.assertEqual(child.depth, 1)
        self.assertEqual(store.load(parent).escalation_round, 1)
        w2 = {w.id: w for w in store.load_workstreams(parent)}["big-ws"]
        self.assertEqual(w2.promoted_to_topic_id, "big-ws-sub")
        evs = [json.loads(x) for x in
               (store.dir(parent) / "events.jsonl").read_text().splitlines()]
        self.assertIn("unit.promotion.triggered", [e["event"] for e in evs])

    def test_knob_off_no_trigger(self):
        """默认关（golden 承诺）：不出厂即触发。"""
        store, parent, ws, bb = self.build_tail()
        with patch.object(UR, "unit_limits",
                          lambda: self.lims(adapt_promotion=False)):
            ctx = self.ctx_of(store, parent)
            fired = UR._maybe_promote_failed(
                ctx, [{"id": "big-ws", "note": "n"}])
        self.assertFalse(fired)
        self.assertFalse(store.exists("big-ws-sub"))

    def test_budget_suspended_no_trigger(self):
        """根预算 suspended 拦建新单元（B3 回压口径）。"""
        store, parent, ws, bb = self.build_tail()
        t = store.load(parent)
        store.set_phase(parent, t.phase, budget_state="suspended")
        with patch.object(UR, "unit_limits", lambda: self.lims()):
            ctx = self.ctx_of(store, parent)
            fired = UR._maybe_promote_failed(
                ctx, [{"id": "big-ws", "note": "n"}])
        self.assertFalse(fired)

    def test_depth1_sub_refused_with_event(self):
        """depth-1 子容器内的失败叶子：cap=1 → 拒绝留痕，不静默。"""
        store, parent, ws, bb = self.build_tail()
        store.set_phase(parent, "tail_planning", depth=1,
                        root_topic_id="unit-parent-0001")
        with patch.object(UR, "unit_limits", lambda: self.lims()):
            ctx = self.ctx_of(store, parent)
            fired = UR._maybe_promote_failed(
                ctx, [{"id": "big-ws", "note": "n"}])
        self.assertFalse(fired)
        evs = [json.loads(x) for x in
               (store.dir(parent) / "events.jsonl").read_text().splitlines()]
        refused = [e for e in evs if e.get("event") == "unit.promotion.refused"]
        self.assertTrue(refused and refused[-1]["why"] == "depth_cap")

    def test_not_exhausted_no_trigger(self):
        """未耗尽（rework 未到帽且非 BLOCKED/STALLED）→ 不触发。"""
        store, parent, ws, bb = self.build_tail(rework=1, state="running")
        with patch.object(UR, "unit_limits", lambda: self.lims()):
            ctx = self.ctx_of(store, parent)
            fired = UR._maybe_promote_failed(
                ctx, [{"id": "big-ws", "note": "n"}])
        self.assertFalse(fired)
        self.assertFalse(store.exists("big-ws-sub"))
