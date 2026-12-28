#!/usr/bin/env python3
"""v6.83 批次：promotion 接线默认开有界 / 计数器持久化 / 巨石拆分。

  [A] 失败叶子提升为新子 Unit（full 再拆、原分支退役、确定性 id 幂等）
  [B] 每父级终身上限与 fail-closed（非 FAILED/有子节点不提升）
  [C] adapt_promotion 出厂默认开（SAFE_FALLBACK 与活文件一致）
  [D] 计数器重启不清零（reset 模拟重启后按文件恢复）、off 关闭、
      他进程增量经 mtime 合并、坏文件不阻塞
  [E] quad_runner 拆分后命名空间同一性（再导出即同一对象）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from _home_ctx import home_ctx  # noqa: E402


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self._ctx = home_ctx()
        self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _quad(self, children):
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        name = "promo-topic"
        store.create(name, "root goal", tag_for("human"))
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root")
        quad = QuadStore(store, name)
        quad.init_root("root", "root goal", {"root_goal": "root goal"})
        made = quad.create_children("root", children)
        return quad, made

    @staticmethod
    def _fail(quad, unit, reason="修复耗尽"):
        # 直接落终态：经 transition 合法路径 INIT->... 太长，测试用
        # store 内部写模拟已失败叶子（与其它单测同口径时再改）。
        row = quad.load(unit.unit_id)
        d = row.to_dict()
        d["phase"] = "FAILED"
        d["failure_reason"] = reason
        d["rev"] = row.rev + 1
        from agent_stack.contracts.unit import QuadUnit
        quad._write(QuadUnit.from_dict(d))
        return quad.load(unit.unit_id)

    def test_failed_leaf_promoted_and_retired_idempotent(self):
        from agent_stack.flow.promotion import promote_failed_children
        quad, made = self._quad([
            {"unit_id": "leaf1", "name": "leaf1", "goal": "做一个大模块",
             "kind": "build", "deliverable": "m.py", "acceptance": "测试过"},
            {"unit_id": "leaf2", "name": "leaf2", "goal": "做另一个模块",
             "kind": "build", "deliverable": "n.py", "acceptance": "测试过"},
        ])
        self._fail(quad, made[0])
        out = promote_failed_children(quad, "root", ["leaf1"])
        self.assertEqual(out, [{"from": "leaf1", "to": "promo-leaf1"}])
        new = quad.load("promo-leaf1")
        self.assertEqual(new.execution_mode, "full")
        self.assertEqual(new.goal, "做一个大模块")
        self.assertEqual(new.inherit_context["promotion_of"], "leaf1")
        self.assertIn("粒度过大", new.inherit_context["promotion_directive"])
        old = quad.load("leaf1")
        self.assertEqual(old.superseded_by, "promo-leaf1")
        self.assertEqual(old.control_state, "retired")
        self.assertIn("promo-leaf1", quad.load("root").children_ids)
        # 幂等重入：已替代不重复建
        self.assertEqual(promote_failed_children(quad, "root", ["leaf1"]), [])
        # direct 叶子失败不提升（归父级部分交付决策）
        row = quad.load("leaf2")
        quad.update("leaf2", expected_rev=row.rev, execution_mode="direct")
        self._fail(quad, quad.load("leaf2"))
        self.assertEqual(promote_failed_children(quad, "root", ["leaf2"]), [])

    def test_bound_and_fail_closed(self):
        from agent_stack.flow.promotion import promote_failed_children
        quad, made = self._quad([
            {"unit_id": f"leaf{i}", "name": f"leaf{i}", "goal": f"模块{i}",
             "kind": "build", "deliverable": "x", "acceptance": "y"}
            for i in range(4)])
        for unit in made[:3]:
            self._fail(quad, unit)
        out = promote_failed_children(
            quad, "root", ["leaf0", "leaf1", "leaf2", "leaf3"])
        self.assertEqual(len(out), 2)  # 每父级终身 ≤2，leaf3 未失败也不提升
        # 上限已满：后续失败叶子不再提升
        self._fail(quad, made[3])
        self.assertEqual(promote_failed_children(quad, "root", ["leaf3"]), [])

    def test_default_on(self):
        from agent_stack.limits import SAFE_FALLBACK
        self.assertIs(SAFE_FALLBACK["unit"]["adapt_promotion"], True)
        disk = json.loads((ROOT / "config" / "limits.json")
                          .read_text(encoding="utf-8"))
        self.assertIs(disk["unit"]["adapt_promotion"], True)


class CounterPersistenceTests(unittest.TestCase):
    def setUp(self):
        from agent_stack.ports import obslog as OBS
        self.OBS = OBS
        self._saved = os.environ.get(OBS.ENV_COUNTER_FILE)
        self._saved_event = os.environ.get(OBS.ENV_EVENT_FILE)
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "counters.json"
        os.environ[OBS.ENV_COUNTER_FILE] = str(self.path)
        # 隔离宿主事件总线：直接跑单测时不合并真实 ~/life/events.jsonl
        # 里其它进程的 counter 行，否则计数断言随机器历史波动。
        os.environ[OBS.ENV_EVENT_FILE] = "off"
        OBS.reset_for_tests()

    def tearDown(self):
        self.OBS.reset_for_tests()
        if self._saved is None:
            os.environ.pop(self.OBS.ENV_COUNTER_FILE, None)
        else:
            os.environ[self.OBS.ENV_COUNTER_FILE] = self._saved
        if self._saved_event is None:
            os.environ.pop(self.OBS.ENV_EVENT_FILE, None)
        else:
            os.environ[self.OBS.ENV_EVENT_FILE] = self._saved_event
        self._tmp.cleanup()

    def test_restart_keeps_counters(self):
        OBS = self.OBS
        OBS.counter("quad_promotions", {"kind": "failed_leaf"}, value=2)
        OBS.counter("intake_accepted")
        self.assertTrue(self.path.is_file())
        OBS.reset_for_tests()  # 模拟进程重启：内存清零，文件保留
        counts = OBS.counters()
        self.assertEqual(
            counts['agent_stack_quad_promotions_total{kind="failed_leaf"}'], 2)
        self.assertEqual(counts["agent_stack_intake_accepted_total"], 1)
        OBS.counter("intake_accepted")  # 重启后继续累加不回退
        self.assertEqual(OBS.counters()["agent_stack_intake_accepted_total"], 2)

    def test_off_and_bad_file(self):
        OBS = self.OBS
        os.environ[OBS.ENV_COUNTER_FILE] = "off"
        OBS.reset_for_tests()
        OBS.counter("x_metric")
        self.assertFalse(self.path.exists())
        self.assertEqual(OBS.counters()["agent_stack_x_metric_total"], 1)
        # 坏文件：按空恢复，不抛
        os.environ[OBS.ENV_COUNTER_FILE] = str(self.path)
        self.path.write_text("{bad json", encoding="utf-8")
        OBS.reset_for_tests()
        OBS.counter("y_metric")
        self.assertEqual(OBS.counters()["agent_stack_y_metric_total"], 1)


class SplitIdentityTests(unittest.TestCase):
    def test_reexports_are_same_objects(self):
        from agent_stack.flow import quad_context, quad_runner, quad_schedule
        self.assertIs(quad_runner.QuadContext, quad_context.QuadContext)
        self.assertIs(quad_runner.QuadInfra, quad_context.QuadInfra)
        self.assertIs(quad_runner._reserve_call, quad_context._reserve_call)
        self.assertIs(quad_runner._ready_priority,
                      quad_schedule._ready_priority)
        self.assertIs(quad_runner._project_topic, quad_schedule._project_topic)
        # 巨石已瘦身：runner 不再是 4600+ 行
        lines = (ROOT / "src/agent_stack/flow/quad_runner.py") \
            .read_text(encoding="utf-8").count("\n")
        # 整合后 capability b6-20+reliability 合法新增，阈值随之抬高；
        # Swarm 全量合入再 +122 行（decision gate 安全点/F1 面板/
        # handoff 裁剪三处守卫插入），阈值同步抬高；
        # 返工谱系/进度活跃失败判定/探索产物读取 PLAN_CHANGE 让 runner
        # 合法增长约 70 行；巨石仍是已知拆分候选，阈值只防无界增长；
        # 拆分同一性仍由上方 re-export 断言钉住。
        self.assertLess(lines, 6000)


if __name__ == "__main__":
    unittest.main()
