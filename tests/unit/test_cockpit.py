#!/usr/bin/env python3
"""任务驾驶舱投影 + 人话控制 + 错误契约 + 上手体检。

钉住产品面纪律：
  [A] 投影回答五件事（在干什么/卡在哪/花多少/还差什么/需要你什么），
      内部黑话不进 headline，未知写 null 不写 0；
  [B] needs-human 翻译成决策卡：选项、后果、不决定的默认结果；
  [C] next_actions 只列当前状态真正可执行的动作；
  [D] pause/resume/steer 只报任务名，内部参数系统自解且真生效；
  [E] UserError 无 next_cmd 不许构造；找不到任务带下一步；
  [F] onboarding quick：结论先行、只给一条下一步、红项必带修法。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import acceptance as AC  # noqa: E402
from agent_stack.apps import amendment as AM  # noqa: E402
from agent_stack.apps import decision as DC  # noqa: E402
from agent_stack.apps import cockpit as CK  # noqa: E402
from agent_stack.apps import onboarding as OB  # noqa: E402
from agent_stack.apps.user_error import UserError, invalid_choice  # noqa: E402
from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class CockpitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="cockpit-")
        self.home = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.home / "topics"),
            "AGENT_STACK_LIFE_DIR": str(self.home / "life"),
        })
        self._env.start()
        (self.home / "life").mkdir(parents=True)
        self.store = TopicStore(root=self.home / "topics")
        self.store.create("demo", "做一个整理工具", tag_for("human"))
        self.store.ensure_workspace("demo")
        self.store.set_phase(
            "demo", "running", engine_version="quad_step_v1",
            unit_id="root", root_topic_id="root",
            budget={"max_calls": 100, "max_tokens": 100000})
        self.qs = QuadStore(self.store, "demo")
        self.qs.init_root("root", "做一个整理工具", {})
        self.qs.create_children("root", [
            {"unit_id": "c1", "name": "c1", "goal": "写核心模块"},
            {"unit_id": "c2", "name": "c2", "goal": "写测试"},
        ])

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _view(self):
        return CK.task_snapshot(self.store, "demo",
                                life=self.home / "life")

    # [A] 五件事 + 黑话不进 headline
    def test_a_projection_answers_five_questions(self):
        self.qs.transition("c1", QuadPhase.MICRO_PLANNING.value)
        self.qs.transition("c1", QuadPhase.EXECUTING.value)
        u = self.qs.load("c1")
        self.qs.update("c1", expected_rev=u.rev,
                       schedule_state="running",
                       usage={"calls": 7, "tokens_in": 1000,
                              "tokens_out": 500, "active_s": 120.0})
        view = self._view()
        self.assertEqual(view["state"]["code"], "running")
        self.assertIn("写核心模块", view["now"]["sentence"])
        self.assertNotIn("EXECUTING", view["headline"])
        self.assertNotIn("c1", view["headline"])
        self.assertEqual(view["progress"]["units_total"], 3)
        self.assertIn("写测试", view["progress"]["remaining"])
        self.assertEqual(view["spend"]["calls"], 7)
        self.assertEqual(view["spend"]["tokens"], 1500)
        self.assertEqual(view["spend"]["calls_pct"], 7.0)
        text = CK.render_task(view)
        self.assertIn("已花", text)
        self.assertIn("你可以", text)

    # [A2] token 未记录写 null 不写 0
    def test_a2_unknown_tokens_are_null_not_zero(self):
        u = self.qs.load("c1")
        self.qs.update("c1", expected_rev=u.rev,
                       usage={"calls": 3, "tokens_in": 0,
                              "tokens_out": 0, "active_s": 0.0})
        view = self._view()
        self.assertIsNone(view["spend"]["tokens"])
        self.assertIn("未记录", view["spend"]["unknown_reason"])

    # [A3] 超过 1 小时没更新的 running 任务在 verdict 里点名「疑似停滞」
    def test_a3_stale_running_is_called_out(self):
        stale = [{"state": {"code": "running"},
                  "freshness": {"stale": True}}]
        verdict = CK._verdict({"running": 1}, stale)
        self.assertIn("正在推进", verdict)
        self.assertIn("疑似停滞", verdict)
        self.assertIn("超过 1 小时", verdict)
        fresh = [{"state": {"code": "running"},
                  "freshness": {"stale": False}}]
        self.assertEqual(CK._verdict({"running": 1}, fresh),
                         "1 个任务正在推进，无需你介入")

    # [B] needs-human → 决策卡（选项/后果/默认）
    def test_b_needs_human_becomes_decision_card(self):
        ledger = self.home / "life" / "needs-human.jsonl"
        ledger.write_text(json.dumps({
            "sig": "abc123abc123", "topic": "demo",
            "problem": "要发布到生产吗", "needs": "需要你批准发布",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        snap = CK.snapshot(self.store, life=self.home / "life")
        self.assertEqual(snap["contract"], "task-cockpit/v1")
        self.assertIn("需要你决定", snap["verdict"])
        self.assertEqual(len(snap["attention"]), 1)
        card = snap["attention"][0]
        self.assertEqual(card["question"], "需要你批准发布")
        actions = {o["action"] for o in card["options"]}
        self.assertIn("resolve", actions)
        resolve = next(o for o in card["options"]
                       if o["action"] == "resolve")
        self.assertIn("不会唤醒", resolve["effect"])
        self.assertIn("保持阻塞", card["default_if_no_decision"])
        view = self._view()
        self.assertEqual(view["state"]["code"], "needs_you")
        self.assertEqual(view["blocker"]["owner"], "human")

    # [C] affordance 随状态变化：完成态只给 result
    def test_c_next_actions_match_state(self):
        view = self._view()
        actions = {a["action"] for a in view["next_actions"]}
        self.assertTrue({"watch", "pause", "steer"} <= actions)
        self.assertNotIn("resume", actions)
        self.store.set_phase("demo", "closed")
        done = self._view()
        self.assertEqual([a["action"] for a in done["next_actions"]],
                         ["result", "accept", "reject"])

    # [D] 人话 pause/resume/steer 真生效，不填内部参数
    def test_d_human_pause_resume_steer(self):
        out = CK.pause_task(self.store, "demo")
        self.assertTrue(out["ok"])
        self.assertEqual(self.qs.load("root").control_state, "paused")
        view = self._view()
        self.assertEqual(view["state"]["code"], "paused")
        self.assertIn("resume",
                      {a["action"] for a in view["next_actions"]})
        out = CK.resume_task(self.store, "demo")
        self.assertTrue(out["ok"])
        self.assertEqual(self.qs.load("root").control_state, "running")
        out = CK.steer_task(self.store, "demo", "优先保证跨平台")
        self.assertTrue(out["ok"])
        self.assertIn("不回退", out["note"])

    def test_d2_resume_when_not_paused_is_user_error(self):
        with self.assertRaises(UserError) as ctx:
            CK.resume_task(self.store, "demo")
        self.assertIn("cockpit", ctx.exception.next_cmd)

    def test_d3_resume_topic_level_self_pause_without_unit_pause_id(self):
        """infra/upstream 等自暂停没有 Unit pause_id，人工 resume 也要生效。"""
        from agent_stack.contracts import PausedBy
        self.store.set_phase(
            "demo", "paused", paused_by=PausedBy.INFRA.value,
            paused_at_phase="running", control_state="suspended")
        root = self.qs.load("root")
        self.qs.update("root", expected_rev=root.rev,
                       schedule_state="blocked", blocked_by=["infra"])
        self.assertEqual(self._view()["state"]["code"], "paused")
        out = CK.resume_task(self.store, "demo", who="tester")
        self.assertTrue(out["ok"])
        self.assertTrue(out["detail"]["self_pause"])
        topic = self.store.load("demo")
        self.assertEqual(topic.phase, "running")
        self.assertEqual(topic.paused_by, "")
        self.assertEqual(topic.paused_at_phase, "")
        self.assertEqual(topic.control_state, "active")
        root = self.qs.load("root")
        self.assertEqual(root.schedule_state, "ready")
        self.assertEqual(list(root.blocked_by or []), [])
        self.assertEqual(self._view()["state"]["code"], "running")
        events = (self.home / "topics" / "demo" / "events.jsonl").read_text(
            encoding="utf-8")
        self.assertIn('"manual": true', events)

    # [E] 错误契约
    def test_e_user_error_requires_next_cmd(self):
        with self.assertRaises(ValueError):
            UserError(code="usage", what="坏了", next_cmd="")
        err = invalid_choice("来源", "bogus", ["human", "external"])
        self.assertIn("human", err.why)
        with self.assertRaises(UserError) as ctx:
            CK.task_snapshot(self.store, "nope",
                             life=self.home / "life")
        self.assertIn("cockpit", ctx.exception.next_cmd)
        self.assertIn("下一步", ctx.exception.render())

    # [F] onboarding quick
    def test_f_onboarding_blocked_gives_one_next_step(self):
        report = OB.quick_check(
            backend={"ok": False, "why": "没有 agent",
                     "hint": "装一个 agent CLI"},
            topics_root=self.home / "topics")
        self.assertFalse(report["ready"])
        self.assertEqual(report["next_step"]["cmd"], "装一个 agent CLI")
        for c in report["checks"]:
            if c["status"] == "blocked":
                self.assertTrue(c["next_cmd"], c)

    def test_f2_onboarding_ready_gives_example_task(self):
        report = OB.quick_check(
            backend={"ok": True, "why": "cli 可用"},
            topics_root=self.home / "topics")
        self.assertTrue(report["ready"])
        self.assertIn("submit", report["next_step"]["cmd"])
        self.assertIn("cockpit", report["next_step"]["then"])


    # [G] 验收 accept/reject：收据、幂等、返工血缘
    def test_g_accept_reject_lineage(self):
        with self.assertRaises(UserError):
            AC.accept(self.store, "demo")  # 还没交付不能验收
        self.store.set_phase("demo", "closed")
        out = AC.accept(self.store, "demo", note="不错")
        self.assertEqual(out["result"], "accepted")
        self.assertEqual(AC.accept(self.store, "demo")["result"],
                         "already")
        self.assertEqual(AC.status(self.store, "demo")["acceptance"],
                         "accepted")
        with self.assertRaises(UserError):
            AC.reject(self.store, "demo", reason="")
        out = AC.reject(self.store, "demo", reason="缺跨平台测试")
        self.assertEqual(out["result"], "rejected")
        rework = out["rework_task"]
        self.assertTrue(self.store.exists(rework))
        self.assertIn("缺跨平台测试", self.store.load(rework).goal)
        self.assertIn("demo", self.store.load(rework).goal)
        again = AC.reject(self.store, "demo", reason="缺跨平台测试")
        self.assertEqual(again["result"], "already")
        self.assertEqual(again["rework_task"], rework)
        # 原任务保持 closed，交付证据不被改写
        self.assertEqual(self.store.load("demo").phase, "closed")


    # [H] 修订账本：版本化、brief 重建、暂停重规划、终态拒绝
    def test_h_amendment_ledger(self):
        with self.assertRaises(UserError):
            AM.amend(self.store, "demo")  # 二选一
        out = AM.amend(self.store, "demo", constraint="必须跨平台",
                       reason="用户追加")
        self.assertEqual(out["version"], 1)
        self.assertTrue(out["paused"])
        self.assertEqual(self.qs.load("root").control_state, "paused")
        brief = (self.store.dir("demo") / "brief.json").read_text(
            encoding="utf-8")
        self.assertIn("必须跨平台", brief)
        self.assertIn("必须跨平台", AM.effective_goal(self.store, "demo"))
        # 原始目标不改写
        self.assertEqual(self.store.load("demo").goal, "做一个整理工具")
        view = self._view()
        self.assertEqual(view["amendment"]["version"], 1)
        out2 = AM.amend(self.store, "demo", goal="做一个跨平台整理工具")
        self.assertEqual(out2["version"], 2)
        self.assertFalse(out2["paused"])  # 已暂停不重复暂停
        self.store.set_phase("demo", "closed")
        with self.assertRaises(UserError) as ctx:
            AM.amend(self.store, "demo", constraint="太晚了")
        self.assertIn("reject", ctx.exception.next_cmd)


    # [I] 结构化决策 schema：写者从严、幂等、驾驶舱优先结构化
    def test_i_structured_decision(self):
        with self.assertRaises(UserError):
            DC.decision_row(question="发布吗", options=[],
                            default_if_no_decision="保持阻塞")
        out = DC.ask(self.home / "life", question="要发布到生产吗？",
                     options=[{"label": "发布", "effect": "立即上线"},
                              {"label": "暂缓", "effect": "保持预发"}],
                     default_if_no_decision="保持预发，不上线",
                     topic="demo")
        self.assertEqual(out["result"], "asked")
        again = DC.ask(self.home / "life", question="要发布到生产吗？",
                       options=[{"label": "发布", "effect": "立即上线"}],
                       default_if_no_decision="保持预发，不上线",
                       topic="demo")
        self.assertEqual(again["result"], "already")
        snap = CK.snapshot(self.store, life=self.home / "life")
        card = snap["attention"][0]
        self.assertTrue(card["structured"])
        self.assertEqual(card["question"], "要发布到生产吗？")
        self.assertEqual(card["choices"][0]["label"], "发布")
        self.assertEqual(card["default_if_no_decision"],
                         "保持预发，不上线")


    # [J] setup --init：安全落盘、不覆盖、探测如实
    def test_j_setup_init(self):
        cfg = self.home / "config"
        cfg.mkdir()
        (cfg / "agents.example.json").write_text(
            '{"default": "cli"}', encoding="utf-8")
        out = OB.init_minimal(
            config_dir=cfg, topics_root=self.home / "t2",
            life_dir=self.home / "l2",
            which=lambda n: "/usr/bin/claude" if n == "claude" else None)
        self.assertTrue((cfg / "agents.json").exists())
        self.assertTrue((self.home / "t2").is_dir())
        self.assertEqual(out["detected_agent_clis"], ["claude"])
        (cfg / "agents.json").write_text('{"mine": 1}',
                                         encoding="utf-8")
        out2 = OB.init_minimal(config_dir=cfg,
                               topics_root=self.home / "t2",
                               which=lambda n: None)
        self.assertIn('"mine"', (cfg / "agents.json").read_text(
            encoding="utf-8"))
        kept = [x for x in out2["steps"]
                if x["step"] == "config/agents.json"][0]
        self.assertEqual(kept["result"], "kept")

    def test_k_setup_init_default_config_dir_respects_root(self):
        # 不传 config_dir 时必须走 runtime.paths.config_dir()（认
        # AGENT_STACK_ROOT），绝不把配置写回源码树。
        root = self.home / "isolated-root"
        (root / "config").mkdir(parents=True)
        (root / "config" / "agents.example.json").write_text(
            '{"default": "cli"}', encoding="utf-8")
        src_cfg = ROOT / "config" / "agents.json"
        existed = src_cfg.exists()
        old = os.environ.get("AGENT_STACK_ROOT")
        os.environ["AGENT_STACK_ROOT"] = str(root)
        try:
            out = OB.init_minimal(topics_root=self.home / "t3",
                                  life_dir=self.home / "l3",
                                  which=lambda n: None)
        finally:
            if old is None:
                os.environ.pop("AGENT_STACK_ROOT", None)
            else:
                os.environ["AGENT_STACK_ROOT"] = old
        self.assertTrue((root / "config" / "agents.json").exists())
        row = [x for x in out["steps"]
               if x["step"] == "config/agents.json"][0]
        self.assertEqual(row["result"], "created")
        self.assertEqual(src_cfg.exists(), existed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
