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

import contextlib
import importlib.util
import io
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
        verdict = CK._verdict({"running": 1}, stale, 0)
        self.assertIn("正在推进", verdict)
        self.assertIn("疑似停滞", verdict)
        self.assertIn("超过 1 小时", verdict)
        fresh = [{"state": {"code": "running"},
                  "freshness": {"stale": False}}]
        self.assertEqual(CK._verdict({"running": 1}, fresh, 0),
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
                       schedule_state="blocked", blocked_by=["infra"],
                       infra_streak=5,
                       last_infra_at="2026-12-31 00:00:00")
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
        # 人工 resume 是「根因已处理」：熔断计数清零，不再让旧 streak 一触即停。
        self.assertEqual(root.infra_streak, 0)
        self.assertEqual(root.last_infra_at, "")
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
        # submit 只受理不推进：三步必须连着给（submit→run→cockpit）
        self.assertIn("submit", report["next_step"]["cmd"])
        self.assertIn("first-task", report["next_step"]["cmd"])
        self.assertIn("run --topic first-task",
                      report["next_step"]["then"])
        self.assertIn("cockpit", report["next_step"]["finally"])
        rendered = OB.render(report)
        self.assertIn("run --topic first-task", rendered)
        self.assertIn("cockpit", rendered)

    def test_f3_sandbox_preflight_and_init_creates_minimal_profile(self):
        # 严格沙箱前置缺失只给 warn（不把已有后端判成不可用），setup --init
        # 负责补建最小 execution profile，避免首个真实会话 fail-closed。
        report = OB.quick_check(
            backend={"ok": True, "why": "cli 可用"},
            topics_root=self.home / "topics")
        row = next(c for c in report["checks"] if c["id"] == "sandbox")
        self.assertIn(row["status"], {"ok", "warn"})
        self.assertTrue(report["ready"])
        cfg = self.home / "config"
        cfg.mkdir()
        with patch.dict(os.environ, {"AGENT_STACK_HOME": str(self.home)}), \
                patch("agent_stack.core.sandbox_policy.mode",
                      return_value="auto"):
            out = OB.init_minimal(
                config_dir=cfg, topics_root=self.home / "t4",
                life_dir=self.home / "l4",
                which=lambda n: "/usr/bin/claude" if n == "claude" else None,
                opener=lambda req, timeout=None: (_ for _ in ()).throw(
                    OSError("connection refused（测试注入）")))
        db = self.home / ".hermes" / "profiles" / "worker" / "state.db"
        self.assertTrue(db.is_file())
        prof = [x for x in out["steps"]
                if x["step"] == "严格沙箱 profile"][0]
        self.assertIn(prof["result"], {"created", "exists"})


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


    @staticmethod
    def _no_gateway(req, timeout=None):
        raise OSError("connection refused（测试注入：无活网关）")

    # [J] setup --init：接 bootstrap 发现生成可用配置、不覆盖、探测如实
    def test_j_setup_init(self):
        cfg = self.home / "config"
        cfg.mkdir()
        (cfg / "agents.example.json").write_text(
            '{"default": "cli"}', encoding="utf-8")
        out = OB.init_minimal(
            config_dir=cfg, topics_root=self.home / "t2",
            life_dir=self.home / "l2",
            which=lambda n: "/usr/bin/claude" if n == "claude" else None,
            opener=self._no_gateway)
        self.assertTrue((cfg / "agents.json").exists())
        self.assertTrue((self.home / "t2").is_dir())
        self.assertEqual(out["detected_agent_clis"], ["claude"])
        # 生成的不是样例复制：default 指向探测到的 claude
        generated = json.loads((cfg / "agents.json").read_text(
            encoding="utf-8"))
        self.assertEqual(generated["default"], "claude")
        self.assertIn("claude", generated["drivers"])
        self.assertEqual(out["default_driver"], "claude")
        (cfg / "agents.json").write_text('{"mine": 1}',
                                         encoding="utf-8")
        out2 = OB.init_minimal(config_dir=cfg,
                               topics_root=self.home / "t2",
                               which=lambda n: None,
                               opener=self._no_gateway)
        self.assertIn('"mine"', (cfg / "agents.json").read_text(
            encoding="utf-8"))
        kept = [x for x in out2["steps"]
                if x["step"] == "config/agents.json"][0]
        self.assertEqual(kept["result"], "kept")

    def test_k_setup_init_default_config_dir_respects_root(self):
        # 不传 config_dir 时必须走 runtime.paths.config_dir()（认
        # AGENT_STACK_ROOT），不把配置写回源码树。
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
                                  which=lambda n: None,
                                  opener=self._no_gateway)
        finally:
            if old is None:
                os.environ.pop("AGENT_STACK_ROOT", None)
            else:
                os.environ["AGENT_STACK_ROOT"] = old
        # 探测不到任何后端：不生成不可用配置冒充成功，如实报阻塞
        self.assertFalse((root / "config" / "agents.json").exists())
        row = [x for x in out["steps"]
               if x["step"] == "config/agents.json"][0]
        self.assertEqual(row["result"], "skipped")
        self.assertFalse(out["ready"])
        self.assertFalse(out["has_backend"])
        self.assertIn("装一个 agent", out["verdict"])
        self.assertIn("setup --init", out["next_step"]["cmd"])
        self.assertEqual(src_cfg.exists(), existed)

    # [L] 最近完成分区：验收死链修复（done 不进 tasks、进 recent_done）
    def test_l_recent_done_section_feeds_acceptance(self):
        self.store.set_phase("demo", "closed")
        for i in range(12):
            name = f"done-{i:02d}"
            self.store.create(name, f"已完成任务 {i}", tag_for("human"))
            self.store.set_phase(name, "closed")
        snap = CK.snapshot(self.store, life=self.home / "life")
        self.assertNotIn("demo", {t["id"] for t in snap["tasks"]})
        self.assertEqual(len(snap["recent_done"]),
                         CK.RECENT_DONE_LIMIT)
        # 按更新时间倒序：最后关闭的在最前
        self.assertEqual(snap["recent_done"][0]["id"], "done-11")
        done_actions = {a["action"] for a in
                        snap["recent_done"][0]["next_actions"]}
        self.assertTrue({"result", "accept", "reject"} <= done_actions)
        self.assertIn("最近完成", CK.render(snap))
        # limit=0 关闭分区（旧调用方可显式不要）
        snap0 = CK.snapshot(self.store, life=self.home / "life",
                            recent_done_limit=0)
        self.assertEqual(snap0["recent_done"], [])

    # [M] orphan 待决进 verdict；同一任务多条待决全进 attention
    def test_m_orphan_verdict_and_attention_completeness(self):
        self.store.set_phase("demo", "closed")
        ledger = self.home / "life" / "needs-human.jsonl"
        rows = [
            {"sig": "orphan000001", "topic": "不存在的任务",
             "problem": "供应链高危", "needs": "决定是否升级依赖"},
        ]
        ledger.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
            + "\n", encoding="utf-8")
        snap = CK.snapshot(self.store, life=self.home / "life")
        self.assertEqual(len(snap["attention"]), 1)
        self.assertIn("1 件需要你决定", snap["verdict"])
        self.assertNotIn("没有正在推进", snap["verdict"])
        # 同一任务挂 3 条：attention 含全部，不只第一条
        self.store.set_phase("demo", "running")
        rows = [{"sig": f"multi000000{i}", "topic": "demo",
                 "problem": f"问题 {i}", "needs": f"决定事项 {i}"}
                for i in range(3)]
        ledger.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
            + "\n", encoding="utf-8")
        snap = CK.snapshot(self.store, life=self.home / "life")
        self.assertEqual(len(snap["attention"]), 3)
        self.assertIn("3 件需要你决定", snap["verdict"])
        self.assertEqual(snap["counts"]["attention"], 3)
        view = self._view()
        self.assertEqual(view["decision_count"], 3)

    # [N] gate 镜像行 allow/deny：中文文案、真实 cmd、snooze 时长明说
    def test_n_gate_allow_deny_card(self):
        ledger = self.home / "life" / "needs-human.jsonl"
        ledger.write_text(json.dumps({
            "sig": "gate00000001", "topic": "demo", "gate_id": "g-1",
            "problem": "工具调用待批准", "needs": "允许执行写文件吗",
            "first_seen": "2026-12-20 10:00:00",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        snap = CK.snapshot(self.store, life=self.home / "life")
        card = snap["attention"][0]
        by_action = {o["action"]: o for o in card["options"]}
        self.assertIn("allow", by_action)
        self.assertIn("deny", by_action)
        self.assertEqual(by_action["allow"]["label"], "允许")
        self.assertIn("真正执行", by_action["allow"]["effect"])
        self.assertIn("不会执行", by_action["deny"]["effect"])
        # cmd 必须是真实 CLI 形状，不是 needs-human allow 这种不存在的命令
        self.assertTrue(by_action["allow"]["cmd"].startswith(
            "agent-stack needs-human resolve "))
        self.assertTrue(by_action["allow"]["cmd"].endswith(" allow"))
        self.assertTrue(by_action["snooze"]["cmd"].endswith(
            " " + CK.SNOOZE_DURATION))
        self.assertIn(CK.SNOOZE_LABEL, by_action["snooze"]["effect"])
        self.assertEqual(card["first_seen"], "2026-12-20 10:00:00")
        self.assertTrue(card["waiting_label"].startswith("已等"))

    def _dashboard(self):
        spec = importlib.util.spec_from_file_location(
            "agent_dashboard_cockpit_test",
            ROOT / "scripts" / "agent-dashboard.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    # [O] _cockpit_action 新动作分发：submit/steer/reject/pause 带
    # instruction/nh allow-deny 透传；未知动作仍拒绝；who 不可冒充
    def test_o_cockpit_action_dispatch(self):
        dash = self._dashboard()
        # 未知动作明确拒绝（负向）
        out = dash._cockpit_action({"action": "explode"})
        self.assertFalse(out["ok"])
        self.assertIn("未知驾驶舱动作", out["why"])
        out = dash._cockpit_action(
            {"action": "nh_do", "op": "explode", "id": "H1-x"})
        self.assertFalse(out["ok"])
        self.assertIn("未知待人工动作", out["why"])
        # submit 空目标拒绝；真提交落 topic
        out = dash._cockpit_action({"action": "submit", "goal": "  "})
        self.assertFalse(out["ok"])
        out = dash._cockpit_action(
            {"action": "submit", "goal": "整理下载目录",
             "who": "冒充者", "author": "冒充者"})
        self.assertTrue(out["ok"], out)
        self.assertTrue(self.store.exists(out["topic"]))
        # steer 真落账
        out = dash._cockpit_action(
            {"action": "steer", "task": "demo",
             "message": "优先跨平台"})
        self.assertTrue(out["ok"], out)
        # pause 带 instruction = 暂停并准备重规划
        out = dash._cockpit_action(
            {"action": "pause", "task": "demo",
             "instruction": "改成只做 Linux 版"})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["replan"])
        # reject 带 reason 立返工任务
        self.store.set_phase("demo", "closed")
        out = dash._cockpit_action(
            {"action": "reject", "task": "demo", "reason": ""})
        self.assertFalse(out["ok"])  # 无原因拒绝，why 带下一步
        out = dash._cockpit_action(
            {"action": "reject", "task": "demo",
             "reason": "缺跨平台测试"})
        self.assertTrue(out["ok"], out)
        self.assertTrue(self.store.exists(out["rework_task"]))
        # nh allow/deny 透传 option+note 到 human_actions.resolve
        from agent_stack.flow import human_actions as HA
        with patch.object(HA, "resolve",
                          return_value={"ok": True}) as mock:
            out = dash._cockpit_action(
                {"action": "nh_do", "op": "allow", "id": "H1-abc",
                 "note": "可以执行", "who": "冒充者"})
            self.assertTrue(out["ok"])
            mock.assert_called_once_with(
                "H1-abc", note="可以执行", option="allow", who="web")
        with patch.object(HA, "resolve",
                          return_value={"ok": True}) as mock:
            dash._cockpit_action(
                {"action": "nh_do", "op": "resolve", "id": "H1-abc",
                 "note": "已处理"})
            mock.assert_called_once_with(
                "H1-abc", note="已处理", who="web", choice="")


    # [P] queued 的 next_actions 含 run（submit 只受理不推进）
    def test_p_queued_next_actions_include_run(self):
        for state in ("queued", "running", "blocked"):
            acts = CK._next_actions(state, "demo", has_decision=False)
            by_action = {a["action"]: a for a in acts}
            self.assertIn("run", by_action, state)
            self.assertEqual(by_action["run"]["cmd"],
                             "python3 scripts/flow.py run --topic demo")
            self.assertIn("没人推进", by_action["run"]["label"])
        paused = {a["action"] for a in
                  CK._next_actions("paused", "demo", has_decision=False)}
        self.assertNotIn("run", paused)

    def _flow(self):
        spec = importlib.util.spec_from_file_location(
            "flow_cli_onboarding_test", ROOT / "scripts" / "flow.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    # [Q] 老命令错误契约：未知来源列合法值、不存在≠legacy、顶层收敛
    def test_q_flow_old_commands_user_error(self):
        flow = self._flow()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = flow.main(["submit", "目标", "--origin", "bogus"])
        self.assertEqual(rc, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")
        for choice in ("human", "external", "manager", "autonomous"):
            self.assertIn(choice, payload["error"]["why"])
        self.assertTrue(payload["next"])

        for argv in (["run", "--topic", "nope"], ["reorder", "nope"],
                     ["result", "nope"], ["brief", "nope"],
                     ["delivery", "nope"], ["retry", "nope"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = flow.main(argv)
            self.assertEqual(rc, 2, argv)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["error"]["code"], "not_found", argv)
            self.assertIn("cockpit", payload["next"], argv)
            self.assertNotIn("legacy", json.dumps(payload), argv)

        # 顶层收敛：未预期异常不裸抛 traceback（负向）
        def boom(args):
            raise RuntimeError("kaboom-测试注入")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(flow, "cmd_result", boom), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = flow.main(["result", "demo"])
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["error"]["code"], "internal")
        self.assertIn("RuntimeError", payload["error"]["why"])
        self.assertIn("cockpit", payload["next"])
        # 调试开关下才打完整堆栈
        out, err = io.StringIO(), io.StringIO()
        with patch.object(flow, "cmd_result", boom), \
                patch.dict(os.environ, {"AGENT_STACK_DEBUG": "1"}), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = flow.main(["result", "demo"])
        self.assertEqual(rc, 1)
        self.assertIn("Traceback", err.getvalue())

    # [R] watch 无推进器显形：警告带 run 下一步，退出码契约不变
    def test_r_watch_driver_warning(self):
        import time as _time
        flow = self._flow()
        queued = {"state": {"code": "queued"}, "freshness": {}}
        warn = flow._driver_warning(
            "demo", queued, heartbeat=self.home / "no-heartbeat.json")
        self.assertIn("不会自己动", warn)
        self.assertIn("run --topic demo", warn)
        # 心跳新鲜 = 有人开车，不警告
        beat = self.home / "heartbeat.json"
        beat.write_text(json.dumps({"ts": _time.time()}),
                        encoding="utf-8")
        self.assertEqual(flow._driver_warning(
            "demo", queued, heartbeat=beat), "")
        # 终态不警告
        done = {"state": {"code": "done"}, "freshness": {}}
        self.assertEqual(flow._driver_warning(
            "demo", done, heartbeat=self.home / "nope.json"), "")
        # cmd_watch 首帧真打印警告（stderr），polls 耗尽仍退 4
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = flow.main(["watch", "demo", "--polls", "1",
                            "--interval", "0.2"])
        self.assertEqual(rc, 4)
        self.assertIn("run --topic demo", err.getvalue())


    # [S] 批3 写者迁移：discovery/governance 行带结构化 decision
    def test_s_decision_writers_structured(self):
        from agent_stack.flow import discovery as DISC
        from agent_stack.flow.human_decision import validate_decision
        finding = DISC.Finding(
            problem="照片散落", evidence=["有 3 个相册"],
            expected_benefit="好找", risks=["耗时"], effort="small")
        with patch.object(DISC, "_life_dir",
                          return_value=self.home / "life"):
            DISC._ask_owner(finding, "把家庭照片整理成相册")
        rows = [json.loads(ln) for ln in
                (self.home / "life" / "needs-human.jsonl")
                .read_text(encoding="utf-8").splitlines() if ln.strip()]
        row = rows[-1]
        self.assertEqual(row["kind"], "personal-proposal")
        self.assertEqual(validate_decision(row["decision"]), [])
        self.assertEqual(
            [o["id"] for o in row["decision"]["options"]],
            ["approve", "reject"])
        # 驾驶舱卡片 choices 可点选（带 id）
        snap = CK.snapshot(self.store, life=self.home / "life")
        card = next(c for c in snap["attention"]
                    if c["kind"] == "personal-proposal")
        self.assertEqual([c["id"] for c in card["choices"]],
                         ["approve", "reject"])
        # governance 写者
        from agent_stack.flow import quad_governance as QG
        with patch("agent_stack.runtime.paths.life_dir",
                   return_value=self.home / "life"):
            QG._needs_human(self.store, "demo", "root",
                            "连续返工触顶", action="escalate_human")
        rows = [json.loads(ln) for ln in
                (self.home / "life" / "needs-human.jsonl")
                .read_text(encoding="utf-8").splitlines() if ln.strip()]
        gov = next(r for r in rows if r.get("kind") == "quad-governance")
        self.assertEqual(validate_decision(gov["decision"]), [])
        self.assertIn("recover",
                      [o["id"] for o in gov["decision"]["options"]])
        self.assertTrue(gov["sig"])  # sig 去重语义不变

    # [T] 批3 gate 镜像结构化 + Orca 镜像 + cancel 收口
    def test_t_gate_mirror_structured_and_cancel_closes(self):
        from agent_stack.flow import decision_gate as DG
        from agent_stack.flow import human_actions as HA
        life = self.home / "life"
        out = DG.create_gate(
            "允许执行 rm 吗？", kind="permission", topic="demo",
            unit_id="root", mirror_needs_human=True, life=life)
        self.assertTrue(out["ok"], out)
        gate_id = out["gate"]["gate_id"]
        pend = HA.list_pending(life=life, store=self.store)
        item = next(i for i in pend["items"] if i["gate_id"] == gate_id)
        self.assertIsNotNone(item["decision"])  # list_pending 透传
        self.assertEqual(
            [o["id"] for o in item["decision"]["options"]],
            ["allow", "deny"])
        self.assertIn("永不自动放行",
                      item["decision"]["default_if_no_decision"])
        self.assertIn("allow", item["actions"])
        # cancel 同步收口镜像行，不留僵尸卡
        out = DG.cancel_gate(gate_id, reason="问题不再成立", life=life)
        self.assertTrue(out["ok"], out)
        pend = HA.list_pending(life=life, store=self.store)
        self.assertFalse(any(i["gate_id"] == gate_id
                             for i in pend["items"]))
        # Orca gate 也镜像（此前 needs-human 不可见）
        out = DG.gate_from_orca_notice(
            {"type": "escalation", "subject": "需要批准",
             "body": "worker 请求执行", "task_id": "t1"},
            topic="demo", life=life)
        self.assertTrue(out["ok"], out)
        pend = HA.list_pending(life=life, store=self.store)
        orca = [i for i in pend["items"] if i["gate_id"]]
        self.assertTrue(orca)
        self.assertIsNotNone(orca[0]["decision"])
        # question 类自定义选项进 actions（不再假装 allow/deny）
        out = DG.create_gate(
            "部署窗口是几点？", kind="question", topic="demo",
            options=[{"id": "provided", "label": "已提供信息"},
                     {"id": "proceed_without", "label": "无此信息继续"}],
            mirror_needs_human=True, life=life)
        pend = HA.list_pending(life=life, store=self.store)
        item = next(i for i in pend["items"]
                    if i["gate_id"] == out["gate"]["gate_id"])
        self.assertIn("provided", item["actions"])
        self.assertNotIn("allow", item["actions"])

    # [U] 批3 choice 落账 + 消费端优先 + 非法 choice 拒绝
    def test_u_choice_recorded_and_consumed_first(self):
        from agent_stack.flow import autonomy as AUT
        from agent_stack.flow import human_actions as HA
        life = self.home / "life"
        ledger = life / "needs-human.jsonl"
        ledger.write_text(json.dumps({
            "sig": "pp1", "kind": "personal-proposal", "topic": "",
            "problem": "整理照片", "goal": "把照片整理成相册",
            "needs": "推进还是不做",
            "decision": {"question": "推进吗？",
                         "options": [
                             {"id": "approve", "label": "推进",
                              "effect": "立项"},
                             {"id": "reject", "label": "不做",
                              "effect": "归档"}],
                         "default_if_no_decision": "挂着",
                         "deadline": None},
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        pend = HA.list_pending(life=life, store=self.store)
        iid = pend["items"][0]["id"]
        # 非法 choice 拒绝不落账
        out = HA.resolve(iid, choice="explode", who="web", life=life)
        self.assertFalse(out["ok"])
        # note 写「不做」但 choice=approve：choice 优先
        out = HA.resolve(iid, note="不做也行但还是推进吧",
                         choice="approve", who="web", life=life)
        self.assertTrue(out["ok"], out)
        rows = [json.loads(ln) for ln in
                ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[0]["resolved"]["choice"], "approve")
        with patch.object(AUT, "life_dir", return_value=life):
            done = AUT._consume_personal_proposals(self.store)
        self.assertEqual(done, 1)
        rows = [json.loads(ln) for ln in
                ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[0]["consumed"]["decision"], "approved")

    # [V] 批3 单一动作契约：actions_for 产出 ⊆ 文案表/白名单/cmd
    def test_v_single_action_contract(self):
        from agent_stack.flow import human_actions as HA
        rows = [
            {"kind": "personal-proposal", "topic": ""},
            {"kind": "decision-permission", "topic": "demo",
             "gate_id": "gate_1"},
            {"kind": "decision-question", "topic": "demo",
             "gate_id": "gate_2",
             "decision": {"question": "q", "options": [
                 {"id": "provided", "label": "已提供",
                  "effect": "继续"},
                 {"id": "proceed_without", "label": "无信息继续",
                  "effect": "换路"}],
                 "default_if_no_decision": "阻塞",
                 "deadline": None}},
            {"kind": "quad-governance", "topic": "demo"},
        ]
        dash_src = (ROOT / "scripts" / "agent-dashboard.py") \
            .read_text(encoding="utf-8")
        # 驾驶舱动作层已上收 apps/cockpit_web.py：dashboard 只留 HTTP
        # 传输与再导出；白名单 handler 契约跟着实现走。
        web_src = (ROOT / "src" / "agent_stack" / "apps" / "cockpit_web.py") \
            .read_text(encoding="utf-8")
        bin_src = (ROOT / "bin" / "agent-stack") \
            .read_text(encoding="utf-8")
        self.assertIn("needs-human", bin_src)
        for row in rows:
            for action in HA.actions_for(row, self.store):
                # 文案表有条目（gate 自定义选项文案来自 decision，
                # 此处样本 provided/proceed_without 已入表）
                self.assertIn(action, CK.DECISION_OPTIONS,
                              f"{action} 无文案")
                # 白名单有 handler：处置动作直认，gate 裁决走
                # allow/deny 或 gate_option 通道
                handled = (f'op == "{action}"' in web_src
                           or action in ("allow", "deny")
                           or '"gate_option"' in web_src)
                self.assertTrue(handled, f"{action} 白名单无 handler")
                # cmd 真实形状：needs-human 子命令或 resolve 带选项
                cmd = CK._decision_cmd(action, "H1-abc123")
                self.assertTrue(
                    cmd.startswith("agent-stack needs-human "),
                    cmd)
                sub = cmd.split()[2]
                self.assertIn(sub, ("resolve", "snooze", "retry",
                                    "recover"), cmd)

    # [W] 批3 ask 加固：first_seen + topic 校验 + 锁内幂等
    def test_w_ask_hardened(self):
        out = DC.ask(self.home / "life", question="发布吗？",
                     options=[{"label": "发布", "effect": "上线"}],
                     default_if_no_decision="不发布", topic="demo")
        self.assertEqual(out["result"], "asked")
        rows = [json.loads(ln) for ln in
                (self.home / "life" / "needs-human.jsonl")
                .read_text(encoding="utf-8").splitlines()]
        self.assertTrue(rows[0]["first_seen"])
        self.assertEqual(rows[0]["decision"]["options"][0]["id"],
                         "opt1")
        with self.assertRaises(UserError):
            DC.ask(self.home / "life", question="发布吗？",
                   options=[{"label": "发布", "effect": "上线"}],
                   default_if_no_decision="不发布",
                   topic="不存在的任务xyz")

    # [X] 批4 同源收敛：summary/labels 下发 + console 无自有译名表
    #     + overview 内嵌摘要 + console 白名单 gate/choice
    def test_x_same_source_summary_and_labels(self):
        # 写一条待决，摘要与全量投影 verdict 必须同口径
        DC.ask(self.home / "life", question="发布吗？",
               options=[{"label": "发布", "effect": "上线"}],
               default_if_no_decision="不发布", topic="demo")
        snap = CK.snapshot(self.store, life=self.home / "life")
        summ = CK.summary(self.store, life=self.home / "life")
        self.assertEqual(summ["verdict"], snap["verdict"])
        self.assertEqual(summ["attention_total"],
                         snap["counts"]["attention"])
        self.assertLessEqual(len(summ["attention"]),
                             CK.SUMMARY_ATTENTION_LIMIT)
        self.assertTrue(summ["generated_at"])
        # 标签单一事实源：短标签/英文/决策文案随投影下发
        labels = snap["labels"]
        self.assertEqual(labels["phase"]["tagged"], "已分级")
        self.assertEqual(labels["phase"]["WAITING_CHILDREN"],
                         "等待子单元")
        self.assertIn("不会唤醒",
                      labels["decision_options"]["resolve"]["effect"])
        self.assertEqual(CK.labels()["phase"], labels["phase"])
        # console.js 不再自带译名表（真收敛，不是逐项相等）
        console_js = (ROOT / "dashboard" / "console.js") \
            .read_text(encoding="utf-8")
        self.assertNotIn("PHASE_CN", console_js)
        self.assertNotIn("WS_CN", console_js)
        self.assertIn("state.labels", console_js)
        self.assertIn("hero-machine", console_js)
        # overview 内嵌同一摘要 + labels；pulse 也带 labels
        from agent_stack.apps import console as CON
        ov = CON.overview(self.store)
        self.assertIsNotNone(ov["cockpit"], ov.get("cockpit_error"))
        self.assertEqual(ov["cockpit"]["verdict"], summ["verdict"])
        self.assertEqual(ov["labels"]["phase"]["tagged"], "已分级")
        self.assertIn("labels", CON.pulse())
        # console 白名单：allow/deny/gate_option/choice 透传
        from agent_stack.flow import human_actions as HA
        calls = []
        with patch.object(
                HA, "resolve",
                side_effect=lambda *a, **k: calls.append((a, k))
                or {"ok": True}):
            for payload in (
                    {"op": "allow", "id": "H1-x"},
                    {"op": "deny", "id": "H1-x"},
                    {"op": "gate_option", "id": "H1-x",
                     "option": "provided"},
                    {"op": "resolve", "id": "H1-x",
                     "choice": "approve"}):
                out = CON._action_nh_do(
                    payload, self.store, "", "web", "web", "",
                    "nh_do")
                self.assertTrue(out["ok"], payload)
        self.assertEqual(calls[0][1].get("option"), "allow")
        self.assertEqual(calls[1][1].get("option"), "deny")
        self.assertEqual(calls[2][1].get("option"), "provided")
        self.assertEqual(calls[3][1].get("choice"), "approve")
        # 未知 op 仍明确拒绝（负向）
        out = CON._action_nh_do(
            {"op": "bogus", "id": "H1-x"}, self.store, "", "web",
            "web", "", "nh_do")
        self.assertFalse(out["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
