#!/usr/bin/env python3
"""生成式 holdout 隔离 + F1 双裁判 panel 按需接线（零真模型、离线）。

负向为主：生成判据原文不进 brief/prompt/材料、恒真/危险命令整批
降级不落账、用户判据不被生成覆盖、panel 只在大树/degraded 且
确定性闸全绿时触发、panel infra 不烧 F1 轮次。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

def _exists_cmd(path: str, *, nonempty: bool = True) -> str:
    """跨平台等价 ``test -s``（默认）/ ``test -f``：用当前解释器断言文件存在。

    Windows 的 cmd.exe 没有 ``test``，Git Bash 的 test.exe 在 AppContainer
    沙箱里还可能崩溃；统一走 ``sys.executable``，代码内部只用单引号、
    ``-c`` 参数用外层双引号，sh 与 cmd.exe 都能正确解析。
    """
    size = " and p.stat().st_size > 0" if nonempty else ""
    return (f'"{sys.executable}" -c "from pathlib import Path; '
            f'p = Path({path!r}); assert p.is_file(){size}"')


from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402
from agent_stack.flow import task_brief as TB  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

SECRET_CMD = "python3 -c \"import secret_mod; assert secret_mod.answer() == 42\""


def _env(home: Path) -> dict:
    return {
        "AGENT_STACK_HOME": str(home),
        "AGENT_STACK_TOPICS": str(home / "topics"),
        "AGENT_STACK_LIFE_DIR": str(home / "life"),
        "AGENT_STACK_WORKTREES": str(home / "worktrees"),
        "AGENT_STACK_DELIVERABLES": str(home / "deliverables"),
        "AGENT_STACK_DELIVERY_OUTBOX": str(home / "outbox"),
        "AGENT_STACK_TEST": "1",
    }


class HoldoutPanelBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="holdout-panel-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()
        self.seq = 0

    def topic(self, goal="做一个命令行记账工具，必须跨平台", *,
              delivery=None) -> tuple[str, QuadStore]:
        self.seq += 1
        name = f"t{self.seq}"
        self.store.create(name, goal, tag_for("human"))
        self.store.ensure_workspace(name)
        self.store.set_phase(name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        if delivery:
            t = self.store.load(name)
            self.store.set_phase(name, t.phase, delivery=delivery)
        qs = QuadStore(self.store, name)
        qs.init_root("root", goal, {"root_goal": goal})
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        return name, qs

    def ctx(self, name, llm, checker=None):
        return QR.QuadContext(
            topics=self.store, topic=name, root_id="root", llm=llm,
            session=lambda *a, **k: (0, ""),
            checker=checker or (lambda *a, **k: {
                "verdict": "pass", "reasons": [],
                "confidence": 0.9, "evidence_coverage": 0.9}),
            max_check_rounds=3, planner_model="planner-model-x")


class GeneratedHoldoutTests(HoldoutPanelBase):
    def test_generated_holdout_committed_and_isolated(self):
        name, qs = self.topic()
        prompts = []

        def llm(prompt, **kw):
            prompts.append((prompt, kw))
            if kw.get("kind") == "verify_holdout_review":
                return {"reviews": [{"index": 0, "verdict": "keep",
                                     "why": "ok"}]}
            self.assertEqual(kw.get("kind"), "verify_holdout")
            return {"holdout_commands": [SECRET_CMD]}

        ctx = self.ctx(name, llm)
        out = QR._maybe_generate_holdout(ctx, qs.load("root"))
        self.assertEqual(out["commands"], [SECRET_CMD])
        self.assertEqual(out["source"], "generated_verify")
        self.assertTrue(out["sha256"])
        # 生成 prompt 只给目标/任务书，不给 executor 计划细节
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("phase1_plan", prompts[0][0])
        self.assertNotIn("verify_commands\":", prompts[0][0].split("只输出")[0])
        # 复核只看任务书与候选命令，同样没有计划细节
        self.assertEqual(prompts[1][1].get("kind"), "verify_holdout_review")
        self.assertNotIn("phase1_plan", prompts[1][0])
        # 原文只在私有 holdout.json；brief/prompt/材料面不可见
        brief = TB.ensure_brief(self.store, name)
        self.assertNotIn("secret_mod", json.dumps(brief, ensure_ascii=False))
        self.assertNotIn("secret_mod", TB.brief_text(self.store, name))
        for fname in (TB.BRIEF_JSON, TB.BRIEF_MD):
            text = (self.store.dir(name) / fname).read_text(encoding="utf-8")
            self.assertNotIn("secret_mod", text)
        self.assertIn("secret_mod", (self.store.dir(name)
                                     / TB.HOLDOUT_JSON).read_text())
        # executor task prompt 不含原文
        task = {"id": "t", "kind": "executor", "goal": "实现",
                "purpose": "build", "deliverable": "a.txt",
                "write_set": ["a.txt"], "verify_commands": [_exists_cmd('a.txt')],
                "rubric": []}
        prompt = QR._task_prompt(ctx, qs.load("root"), "executor", task, "")
        self.assertNotIn("secret_mod", prompt)
        # 事件账本只记 count+sha+复核计数，不记原文
        events = (self.store.dir(name) / "events.jsonl").read_text()
        self.assertNotIn("secret_mod", events)
        unit_events = (self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"review_status": "ok"', unit_events)
        self.assertNotIn("secret_mod", unit_events)
        # 二次调用零成本：不再烧生成模型
        again = QR._maybe_generate_holdout(
            self.ctx(name, lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("不应重生成"))), qs.load("root"))
        self.assertEqual(again["commands"], [SECRET_CMD])

    def test_holdout_review_filters_contradictory_command(self):
        name, qs = self.topic()
        good = "python3 -c \"import secret_mod; assert secret_mod.answer() == 42\""
        bad = "python3 -c \"import secret_mod; assert secret_mod.answer() == 99\""

        def llm(prompt, **kw):
            if kw.get("kind") == "verify_holdout_review":
                return {"reviews": [
                    {"index": 0, "verdict": "keep", "why": "ok"},
                    {"index": 1, "verdict": "reject",
                     "why": "任务书写 42"}]}
            return {"holdout_commands": [good, bad]}

        out = QR._maybe_generate_holdout(self.ctx(name, llm), qs.load("root"))
        self.assertEqual(out["commands"], [good])
        unit_events = (self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"review_status": "filtered"', unit_events)
        self.assertIn('"review_rejected": 1', unit_events)
        self.assertNotIn("secret_mod", unit_events)

    def test_holdout_review_all_rejected_degrades(self):
        name, qs = self.topic()

        def llm(prompt, **kw):
            if kw.get("kind") == "verify_holdout_review":
                return {"reviews": [
                    {"index": 0, "verdict": "reject"},
                    {"index": "1", "verdict": "REJECT"}]}
            return {"holdout_commands": [SECRET_CMD,
                    "python3 -c \"import secret_mod; assert secret_mod.ok()\""]}

        out = QR._maybe_generate_holdout(self.ctx(name, llm), qs.load("root"))
        self.assertTrue(out["degraded"])
        self.assertEqual(out["reason"], "review_rejected_all")
        self.assertEqual(out["commands"], [])

    def test_holdout_review_unavailable_keeps_original_commands(self):
        name, qs = self.topic()

        def llm(prompt, **kw):
            if kw.get("kind") == "verify_holdout_review":
                raise RuntimeError("review upstream down")
            return {"holdout_commands": [SECRET_CMD]}

        out = QR._maybe_generate_holdout(self.ctx(name, llm), qs.load("root"))
        self.assertFalse(out.get("degraded"))
        self.assertEqual(out["commands"], [SECRET_CMD])
        unit_events = (self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"review_status": "unavailable"', unit_events)

    def test_holdout_review_retries_transient_failure(self):
        name, qs = self.topic()
        review_calls = []

        def llm(prompt, **kw):
            if kw.get("kind") == "verify_holdout_review":
                review_calls.append(1)
                if len(review_calls) == 1:
                    return {"verdict": "error", "reasons": ["transient cli failure"]}
                return {"reviews": [{"index": 0, "verdict": "keep", "why": "ok"}]}
            return {"holdout_commands": [SECRET_CMD]}

        out = QR._maybe_generate_holdout(self.ctx(name, llm), qs.load("root"))
        self.assertFalse(out.get("degraded"))
        self.assertEqual(out["commands"], [SECRET_CMD])
        self.assertEqual(len(review_calls), 2)
        unit_events = (self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"review_status": "ok"', unit_events)

    def test_toothless_and_unsafe_degrade_without_commit(self):
        for commands, why in (
                (["echo ok"], "toothless_or_malformed"),
                (["true"], "toothless_or_malformed"),
                (["rm -rf build && test -s a.txt"], "unsafe_command"),
                ([], "empty_commands")):
            name, qs = self.topic()
            ctx = self.ctx(name, lambda *a, _c=commands, **k:
                           {"holdout_commands": _c})
            out = QR._maybe_generate_holdout(ctx, qs.load("root"))
            self.assertTrue(out["degraded"], (commands, out))
            self.assertEqual(out["reason"], why)
            self.assertEqual(out["commands"], [])
            loaded = TB.load_holdout(self.store, name)
            self.assertTrue(loaded["degraded"])
            # 降级标记防重烧
            again = QR._maybe_generate_holdout(
                self.ctx(name, lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("降级后不应重生成"))), qs.load("root"))
            self.assertTrue(again["degraded"])

    def test_generation_failure_degrades_not_blocks(self):
        name, qs = self.topic()
        def boom(*a, **k):
            raise RuntimeError("upstream down")
        out = QR._maybe_generate_holdout(self.ctx(name, boom),
                                         qs.load("root"))
        self.assertTrue(out["degraded"])
        self.assertIn("generation_failed", out["reason"])

    def test_user_holdout_not_overwritten_by_generation(self):
        user_cmd = "python3 -c \"import user_mod; assert user_mod.ok()\""
        name, qs = self.topic(delivery={"holdout_commands": [user_cmd]})
        TB.ensure_brief(self.store, name)
        out = QR._maybe_generate_holdout(
            self.ctx(name, lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("有用户判据不应生成"))), qs.load("root"))
        self.assertEqual(out["commands"], [user_cmd])
        self.assertEqual(out["source"], "intake")

    def test_non_build_topic_skips_generation(self):
        name, qs = self.topic(goal="写一份市场调研报告，比较三家竞品")
        out = QR._maybe_generate_holdout(
            self.ctx(name, lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("非 build 不应生成"))), qs.load("root"))
        self.assertEqual(out, {})


class HoldoutIntegrityTests(HoldoutPanelBase):
    """2026-12-28 审计修复：超长命令不静默丢、降级账本一致、错误判据可仲裁删除、
    holdout 降级在评分卡/结果卡显式披露。"""

    def test_overlong_command_degrades_with_consistent_events(self):
        name, qs = self.topic()
        long_cmd = ('python3 -c "' + "x = 1; " * 300 + 'assert x == 1"')
        self.assertGreater(len(long_cmd), TB._MAX_HOLDOUT_CMD)
        prompts = []

        def llm(prompt, **kw):
            prompts.append(kw.get("kind"))
            return {"holdout_commands": [SECRET_CMD, long_cmd]}

        out = QR._maybe_generate_holdout(self.ctx(name, llm), qs.load("root"))
        self.assertTrue(out["degraded"])
        self.assertEqual(out["reason"], "command_too_long")
        self.assertEqual(out["commands"], [])
        # 生成层就拦下，不进入复核（不会出现"生成 N 条→提交全丢"）
        self.assertEqual(prompts, ["verify_holdout"])
        unit_events = (self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"event": "unit.holdout.degraded"', unit_events)
        self.assertNotIn('"event": "unit.holdout.generated"', unit_events)
        self.assertIn('"count": 0', unit_events)
        # 直接提交也显式降级，不静默丢弃
        name2, _qs2 = self.topic()
        direct = TB.commit_generated_holdout(
            self.store, name2, [SECRET_CMD, long_cmd])
        self.assertTrue(direct["degraded"])
        self.assertEqual(direct["reason"], "command_too_long")
        self.assertEqual(TB.load_holdout(self.store, name2)["commands"], [])

    def test_holdout_arbitration_removes_wrong_command_once(self):
        name, qs = self.topic()
        bad_cmd = ('python3 -c "import numkit; '
                   'assert numkit.clamp(0, -10, -2) == -10"')
        TB.commit_generated_holdout(
            self.store, name, [SECRET_CMD, bad_cmd],
            quality={"status": "strong"})
        fv = {
            "ok": False, "evaluated": True,
            "commands": [
                {"source": "plan", "command": _exists_cmd('a.txt'), "ok": True},
                {"source": "holdout", "command": "", "ok": True},
                {"source": "holdout", "command": "", "ok": False, "rc": 1},
            ],
        }
        prompts = []

        def llm(prompt, **kw):
            prompts.append((prompt, kw))
            self.assertEqual(kw.get("kind"), "holdout_arbitration")
            return {"verdict": "holdout_wrong", "reject_indexes": [1],
                    "why": "clamp(0,-10,-2) 应为 -2（任务书规则）"}

        ctx = self.ctx(name, llm)
        changed = QR._maybe_arbitrate_holdout(ctx, qs.load("root"), fv)
        self.assertTrue(changed)
        holdout = TB.load_holdout(self.store, name)
        self.assertEqual(holdout["commands"], [SECRET_CMD])
        self.assertFalse(holdout["degraded"])
        # 仲裁者能看到编号命令原文与失败序号；不是 executor 可见面
        self.assertEqual(len(prompts), 1)
        self.assertIn("numkit", prompts[0][0])
        self.assertIn("【复验失败的命令序号】[1]", prompts[0][0])
        unit_events = (self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"event": "unit.holdout.arbitrated"', unit_events)
        self.assertIn('"removed": 1', unit_events)
        # 修正后重跑的复验不再失败 → 不再仲裁、不烧调用
        clean_fv = {"ok": True, "evaluated": True, "commands": [
            {"source": "plan", "command": _exists_cmd('a.txt'), "ok": True},
            {"source": "holdout", "command": "", "ok": True}]}
        again = QR._maybe_arbitrate_holdout(
            self.ctx(name, lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("无 holdout 失败不应仲裁"))),
            qs.load("root"), clean_fv)
        self.assertFalse(again)

    def test_holdout_index_survives_plan_dedupe_for_arbitration(self):
        from agent_stack.flow import final_verify as FV
        name, qs = self.topic()
        node = self.store.dir(name) / "nodes" / "root"
        node.mkdir(parents=True, exist_ok=True)
        plan = {"schema": "micro_plan_v2", "tasks": [{
            "id": "t1", "kind": "executor", "goal": "实现并自测",
            "deliverable": "done.txt", "write_set": ["done.txt"],
            "verify_commands": ["python3 -m unittest -v",
                                _exists_cmd('done.txt')],
            "rubric": []}]}
        (node / "phase1_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        bad_cmd = ('python3 -c "import numkit; '
                   'assert numkit.clamp(0, -10, -2) == -10"')
        cmds = ["python3 -m unittest -v", bad_cmd, _exists_cmd('done.txt')]
        TB.commit_generated_holdout(
            self.store, name, cmds, quality={"status": "strong"})
        collected = FV.collect_verify_commands(self.store, name)
        self.assertEqual([c["source"] for c in collected],
                         ["plan", "plan", "holdout"])
        self.assertEqual(collected[2].get("holdout_index"), 1)
        rows = []
        for cmd in collected:
            row = FV._public_row(cmd)
            row.update({"ok": cmd["source"] == "plan",
                        "env_failure": False, "censored": False})
            rows.append(row)
        fv = {"ok": False, "evaluated": True, "commands": rows}
        # 关键：plan 重复命令（holdout 第 0 条）不生成 holdout 行，
        # 失败索引必须仍指向原始第 1 条，而不是错位成 0。
        self.assertEqual(QR._failed_holdout_indices(fv), [1])
        prompts = []

        def llm(prompt, **kw):
            prompts.append(prompt)
            return {"verdict": "holdout_wrong", "reject_indexes": [1],
                    "why": "clamp(0,-10,-2) 应为 -2"}

        changed = QR._maybe_arbitrate_holdout(
            self.ctx(name, llm), qs.load("root"), fv)
        self.assertTrue(changed)
        self.assertIn("【复验失败的命令序号】[1]", prompts[0])
        # 只删原始第 1 条；与 plan 重复的第 0/2 条保留在承诺里
        self.assertEqual(TB.load_holdout(self.store, name)["commands"],
                         ["python3 -m unittest -v", _exists_cmd('done.txt')])

    def test_final_verify_flags_self_modified_test_commands(self):
        from agent_stack.flow import final_verify as FV
        name, _qs = self.topic()
        node = self.store.dir(name) / "nodes" / "root"
        node.mkdir(parents=True, exist_ok=True)
        plan = {"schema": "micro_plan_v2", "tasks": [{
            "id": "t1", "kind": "executor", "goal": "实现",
            "deliverable": "app.py",
            "write_set": ["app.py", "tests/test_app.py"],
            "verify_commands": ["python3 -m pytest -q tests/test_app.py",
                                _exists_cmd("app.py")],
            "rubric": []}]}
        (node / "phase1_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        (node / "task_runs.json").write_text(json.dumps({"tasks": {
            "t1": {"status": "completed",
                   "changed_files": ["app.py", "tests/test_app.py"]}}}),
            encoding="utf-8")
        collected = FV.collect_verify_commands(self.store, name)
        by_cmd = {c["command"]: c for c in collected}
        self.assertEqual(
            by_cmd["python3 -m pytest -q tests/test_app.py"]["judgment_edited"],
            ["tests/test_app.py"])
        self.assertNotIn("judgment_edited", by_cmd[_exists_cmd("app.py")])
        rows = [{**FV._public_row(c), "ok": True, "rc": 0}
                for c in collected]
        fv = {"ok": True, "evaluated": True, "commands": rows,
              "holdout_count": 0}
        text = FV.prompt_text(fv)
        self.assertIn("判据被同任务修改 1 条", text)
        self.assertIn("判据/测试文件被同任务修改", text)
        self.assertIn("tests/test_app.py", text)

    def test_holdout_arbitration_right_marks_done_and_no_mutation(self):
        name, qs = self.topic()
        TB.commit_generated_holdout(self.store, name, [SECRET_CMD])
        fv = {"ok": False, "evaluated": True, "commands": [
            {"source": "holdout", "command": "", "ok": False, "rc": 1}]}
        calls = []

        def llm(prompt, **kw):
            calls.append(1)
            return {"verdict": "holdout_right", "reject_indexes": [],
                    "why": "产物没达标"}

        ctx = self.ctx(name, llm)
        self.assertFalse(
            QR._maybe_arbitrate_holdout(ctx, qs.load("root"), fv))
        self.assertEqual(TB.load_holdout(self.store, name)["commands"],
                         [SECRET_CMD])
        # 判 holdout 正确后落 done：下一轮不再重复仲裁
        self.assertFalse(
            QR._maybe_arbitrate_holdout(ctx, qs.load("root"), fv))
        self.assertEqual(len(calls), 1)

    def test_amend_generated_holdout_only_deletes(self):
        name, _qs = self.topic()
        TB.commit_generated_holdout(self.store, name, [SECRET_CMD])
        with self.assertRaises(ValueError):
            TB.amend_generated_holdout(
                self.store, name, [SECRET_CMD, "python3 -c \"assert 2 == 2\""])
        # 外部/intake 判据不允许仲裁改写
        name2, _qs2 = self.topic(delivery={"holdout_commands": [SECRET_CMD]})
        TB.ensure_brief(self.store, name2)
        with self.assertRaises(ValueError):
            TB.amend_generated_holdout(self.store, name2, [])

    def test_degraded_holdout_disclosed_in_scorecard_and_result_md(self):
        from agent_stack.flow import delivery_standard as DS
        from agent_stack.flow import final_verify as FV
        name, _qs = self.topic()
        TB.mark_holdout_degraded(self.store, name, "command_too_long")
        FV._save(self.store, name, {
            "schema": FV.FINAL_VERIFY_SCHEMA, "topic": name, "root_id": "root",
            "build_like": True, "holdout_count": 0,
            "holdout_sha256": "", "holdout_source": "generated_verify",
            "holdout_degraded": True, "holdout_reason": "command_too_long",
            "holdout_quality": {}, "holdout_quality_degraded": False,
            "commands": [{
                "command": _exists_cmd('a.txt'), "unit": "root", "task": "build",
                "source": "plan", "ok": True, "rc": 0,
                "env_failure": False, "censored": False}],
            "evaluated": True, "ok": True, "degraded": False,
            "censored": False, "env_failure": False,
            "detail": "1 条判据干净快照复验全过"})
        check_row = DS._final_verify_check(self.store, name, "root", {})
        self.assertTrue(check_row["ok"])
        self.assertIn("holdout 隔离判据未执行", check_row["detail"])
        self.assertIn("command_too_long", check_row["detail"])
        md = DS.render_result_md({
            "topic": name, "phase": "closed", "outcome": "succeeded",
            "brief": {},
            "scorecard": {"applicable": True, "status": "ready",
                          "score": 100, "checks": []},
            "delivery": {"ready": True, "dir": "/tmp/out", "files": 1,
                         "completeness": {
                             "status": "complete",
                             "holdout": {"present": False, "degraded": True,
                                         "count": 0,
                                         "reason": "command_too_long"}}},
            "usage": {"calls": 39, "tokens_in": 256000, "tokens_out": 0,
                      "estimated_tokens": 256000, "estimated": True,
                      "active_s": 2782.4},
            "files": [], "verification": {}, "limitations": [],
            "next_steps": [], "generated_at": "2026-12-28 00:00:00"})
        self.assertIn("holdout 隔离判据：未执行", md)
        self.assertIn("command_too_long", md)
        self.assertIn("含估算 256,000", md)


class PanelTriggerTests(unittest.TestCase):
    def test_panel_needed_matrix(self):
        green = {"ok": True}
        self.assertEqual(
            QR._panel_needed(unit_count=3, changed_files=2,
                             scorecard={"status": "ready", "failures": []},
                             final_verify=green),
            (False, "small_delivery"))
        self.assertTrue(QR._panel_needed(
            unit_count=QR._PANEL_MIN_UNITS, changed_files=0,
            scorecard={"status": "ready", "failures": []},
            final_verify=green)[0])
        self.assertTrue(QR._panel_needed(
            unit_count=1, changed_files=QR._PANEL_MIN_CHANGED_FILES,
            scorecard={"status": "ready", "failures": []},
            final_verify=green)[0])
        self.assertEqual(
            QR._panel_needed(unit_count=1, changed_files=0,
                             scorecard={"status": "degraded",
                                        "degraded": True, "failures": []},
                             final_verify=green),
            (True, "degraded_delivery"))
        # 确定性闸未全绿不 panel（先打回/单裁判，不付双裁判钱）
        self.assertFalse(QR._panel_needed(
            unit_count=99, changed_files=99,
            scorecard={"status": "needs_work", "failures": ["x"]},
            final_verify=green)[0])
        self.assertFalse(QR._panel_needed(
            unit_count=99, changed_files=99,
            scorecard={"status": "ready", "failures": []},
            final_verify={"ok": False})[0])


class PanelWiringTests(HoldoutPanelBase):
    def _ready_topic(self, *, degraded=False):
        name, qs = self.topic()
        TB.ensure_brief(self.store, name)
        agg = self.store.dir(name) / "nodes" / "root" / "phase3_aggregated"
        agg.mkdir(parents=True, exist_ok=True)
        artifact = b"artifact\n"
        (agg / "a.txt").write_bytes(artifact)
        (agg / "report.md").write_text(
            "# 交付报告\n\n## 结论\n完成\n\n## 交付物\n- `a.txt`\n\n"
            "## 验证\nok\n\n## 限制\n- 无\n", encoding="utf-8")
        manifest = [{"path": "a.txt", "bytes": len(artifact),
                     "sha256": hashlib.sha256(artifact).hexdigest()}]
        (agg / "evidence.json").write_text(json.dumps({
            "scope": {"task_count": 1, "write_set": ["a.txt"]},
            "manifest": manifest,
            "task_runs": {"t": {"status": "completed", "verify_ok": True}},
            "phase2": "## Verify Output\nok\n## Diff\n"}), encoding="utf-8")
        (agg / "manifest.json").write_text(
            json.dumps({"files": manifest}), encoding="utf-8")
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "t", "kind": "executor", "purpose": "build",
                 "goal": "x", "deliverable": "a.txt",
                 "write_set": ["a.txt"],
                 "verify_commands": [_exists_cmd('a.txt')]}]}), encoding="utf-8")
        # workspace 里放产物，final_verify 干净快照/降级复制能验绿
        from agent_stack.flow import workspace as WS
        ws = WS.topic_workspace(name)
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "a.txt").write_bytes(artifact)
        return name, qs

    def test_degraded_delivery_uses_panel_and_passes(self):
        from agent_stack.flow import delivery_standard as DS
        from agent_stack.flow import final_review as FR
        name, qs = self._ready_topic()
        single_calls = []
        ctx = self.ctx(name, lambda *a, **k: {},
                       checker=lambda *a, **k: single_calls.append(1)
                       or {"verdict": "pass", "reasons": [],
                           "confidence": 0.9, "evidence_coverage": 0.9})
        panel_calls = []

        def fake_run(**kw):
            panel_calls.append(kw)
            self.assertTrue(kw["panel"])
            return SimpleNamespace(
                passed=True, stopped=False, shallow=False,
                unparseable=False, note="终审通过｜裁判=m2（跨家族）",
                verdict=SimpleNamespace(
                    verdict="pass", infra=False, reasons=[], issues=[],
                    confidence=0.9, auditor_model="m2", cross_family=True,
                    effort={"panel": {"second": "m3"}}))

        real_evaluate = DS.evaluate
        def degraded_evaluate(topics, topic, unit_id=""):
            card = real_evaluate(topics, topic, unit_id=unit_id)
            card = {**card, "status": "degraded", "degraded": True,
                    "failures": []}
            return card

        with patch.object(FR, "run", fake_run), \
                patch.object(DS, "evaluate", degraded_evaluate):
            action, why = QR._final_review(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        self.assertEqual(len(panel_calls), 1)
        self.assertEqual(single_calls, [], "panel 触发时不应再跑单裁判")
        root = qs.load("root")
        self.assertTrue(root.checks["F1"]["panel"])
        self.assertEqual(root.checks["F1"]["panel_reason"],
                         "degraded_delivery")

    def test_panel_infra_falls_back_single_judge(self):
        from agent_stack.flow import delivery_standard as DS
        from agent_stack.flow import final_review as FR
        name, qs = self._ready_topic()
        ctx = self.ctx(name, lambda *a, **k: {})

        def fake_run(**kw):
            return SimpleNamespace(
                passed=False, stopped=False, shallow=False,
                unparseable=True, note="终审面板候选不足，未放行",
                verdict=SimpleNamespace(
                    verdict="error", infra=True,
                    reasons=["终审面板缺第二独立家族裁判"], issues=[],
                    confidence=0.0, auditor_model="",
                    cross_family=False, effort={}))

        real_evaluate = DS.evaluate
        def degraded_evaluate(topics, topic, unit_id=""):
            card = real_evaluate(topics, topic, unit_id=unit_id)
            return {**card, "status": "degraded", "degraded": True,
                    "failures": []}

        before = int((qs.load("root").rounds or {}).get("F1") or 0)
        with patch.object(FR, "run", fake_run), \
                patch.object(DS, "evaluate", degraded_evaluate):
            action, why = QR._final_review(ctx, qs.load("root"))
        # panel 供给不可用回落单裁判独立终审（不挂死、不降级放行）；
        # 单裁判 pass 才 advance，且不烧 F1 轮次。
        self.assertEqual(action, "advance", why)
        after = int((qs.load("root").rounds or {}).get("F1") or 0)
        self.assertEqual(after, before, "panel infra 回落不烧 F1 轮次")

    def test_small_delivery_keeps_single_judge(self):
        from agent_stack.flow import final_review as FR
        name, qs = self._ready_topic()
        single_calls = []
        ctx = self.ctx(name, lambda *a, **k: {},
                       checker=lambda *a, **k: single_calls.append(1)
                       or {"verdict": "pass", "reasons": [],
                           "confidence": 0.9, "evidence_coverage": 0.9})
        with patch.object(FR, "run", side_effect=AssertionError(
                "小任务不应 panel")):
            action, why = QR._final_review(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        self.assertEqual(len(single_calls), 1)


class SecondJudgeLensTests(unittest.TestCase):
    def test_second_judge_gets_intent_lens_material(self):
        from dataclasses import dataclass, field
        from unittest.mock import patch
        from agent_stack.flow import final_review as FR
        from agent_stack.ops import checker as GATE

        @dataclass
        class FakeV:
            auditor_model: str = "m1"
            passed: bool = True
            effort: dict = field(default_factory=dict)

        task = SimpleNamespace(material="BASE-MATERIAL")
        captured = {}

        def fake_inspect(checker, task_arg, *, store, log, model,
                         producer_model, fresh_reason):
            captured["material"] = task_arg.material
            v2 = SimpleNamespace(passed=True, infra=False, shallow=False,
                                 auditor_model="m2", cross_family=True)
            return v2, "{}", None

        with patch.object(GATE, "model_family",
                          side_effect=lambda m: {"m1": "famA", "m2": "famB"}.get(m, "")), \
                patch.object(GATE, "model_score", return_value=80), \
                patch.object(GATE, "choose_auditor", return_value={
                    "model": "m2", "family": "famB", "score": 80}), \
                patch.object(FR, "_inspect_final", side_effect=fake_inspect):
            out_v, early = FR._second_judge(
                object(), task, store=None, log=lambda m: None,
                v=FakeV(), rep="prod", fams=["prodFam"], floor=44)
        self.assertIsNone(early)
        self.assertTrue(captured["material"].startswith("BASE-MATERIAL"))
        self.assertIn("第二裁判独立镜头", captured["material"])
        self.assertIn("意图与用户价值", captured["material"])
        self.assertEqual(out_v.effort["panel"]["second"], "m2")


if __name__ == "__main__":
    unittest.main()
