"""prompt_pack 单测：能力感知的文件包 / 内联回退 / 紧凑证据视图 / 角色模板。"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import prompt_pack as PP


def _unit(goal="做一件事", **kw):
    base = {"goal": goal, "inherit_context": {}, "spec": {}}
    base.update(kw)
    return SimpleNamespace(**base)


class CanReadFilesTest(unittest.TestCase):
    def test_env_off_forces_inline(self):
        with mock.patch.dict(os.environ, {PP.ENV: "off"}):
            self.assertFalse(PP.can_read_files("executor"))
            self.assertFalse(PP.can_read_files("planner"))

    def test_env_on_forces_files(self):
        with mock.patch.dict(os.environ, {PP.ENV: "1"}):
            self.assertTrue(PP.can_read_files("executor"))
            self.assertTrue(PP.can_read_files("planner"))

    def test_control_plane_roles_default_inline(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            with mock.patch.object(PP, "_role_entry", return_value={}):
                self.assertFalse(PP.can_read_files("planner"))
                self.assertFalse(PP.can_read_files("checker"))

    def test_role_entry_can_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            with mock.patch.object(PP, "_role_entry", return_value={"prompt_files": False}):
                self.assertFalse(PP.can_read_files("executor"))
            with mock.patch.object(PP, "_role_entry", return_value={"prompt_files": True}):
                self.assertTrue(PP.can_read_files("planner"))

    def test_non_cli_driver_cannot_read_files(self):
        decision = SimpleNamespace(kind="api", driver="openai", meta={})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            with mock.patch.object(PP, "_role_entry", return_value={}), \
                    mock.patch("agent_stack.agents.shell.resolve", return_value=decision):
                self.assertFalse(PP.can_read_files("executor"))

    def test_cli_manifest_capabilities(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            with mock.patch.object(PP, "_role_entry", return_value={}):
                dec = SimpleNamespace(kind="cli", driver="x",
                                      meta={"manifest": {"capabilities": ["tools"]}})
                with mock.patch("agent_stack.agents.shell.resolve", return_value=dec):
                    self.assertTrue(PP.can_read_files("executor"))
                dec2 = SimpleNamespace(kind="cli", driver="x",
                                       meta={"manifest": {"capabilities": ["chat"]}})
                with mock.patch("agent_stack.agents.shell.resolve", return_value=dec2):
                    self.assertFalse(PP.can_read_files("executor"))
                dec3 = SimpleNamespace(kind="cli", driver="hermes", meta={})
                with mock.patch("agent_stack.agents.shell.resolve", return_value=dec3):
                    self.assertTrue(PP.can_read_files("executor"))


class CompactContextTest(unittest.TestCase):
    def test_dedupes_goal_copies_and_empty_fields(self):
        u = _unit(goal="实现 x", inherit_context={
            "root_goal": "实现 x", "parent_goal": "实现 x",
            "parent_brief": "brief 内容", "empty": "", "none": None, "list": []},
            spec={"schema": "unit_spec/v1", "goal": "实现 x",
                  "deliverable": "结果", "id": "t1", "risk": ""})
        data = json.loads(PP.compact_context(u))
        self.assertNotIn("root_goal", data)
        self.assertNotIn("parent_goal", data)
        self.assertNotIn("empty", data)
        self.assertEqual(data["parent_brief"], "brief 内容")
        self.assertEqual(data["_unit_spec"], {"deliverable": "结果", "id": "t1"})

    def test_different_root_goal_kept(self):
        u = _unit(goal="子目标", inherit_context={"root_goal": "总目标"})
        self.assertEqual(json.loads(PP.compact_context(u))["root_goal"], "总目标")

    def test_limits_keep_priority_and_marker(self):
        u = _unit(goal="g", inherit_context={
            "z_note": "尾" * 50, "root_goal": "g2" * 50,
            "governance_directives": "治理" * 20})
        s = PP.compact_context(u, field_limit=20, total_limit=120)
        data = json.loads(s)
        self.assertIn("governance_directives", data)
        self.assertIn("已截断", data["governance_directives"])
        self.assertIn("_truncated_keys", data)


class TaskPackTest(unittest.TestCase):
    def _task(self):
        return {"id": "implement-x", "purpose": "p", "goal": "实现函数 x",
                "deliverable": "x.py", "write_set": ["x.py"],
                "verify_commands": ["pytest -q"], "rubric": ["有测试"]}

    def test_write_pack_and_pointer_prompt(self):
        task = self._task()
        with tempfile.TemporaryDirectory() as td:
            pack = PP.write_task_pack(
                td, pack_name="task-implement-x", role="executor",
                unit_id="u1", unit_goal="Unit 总目标", task=task,
                context_json='{"parent_brief":"pb"}',
                contract_json='{"scope":"x"}',
                visibility="Tier1 材料", recalled=[{"uri": "a"}],
                feedback="returncode=1 失败", sibling_contracts=[{"k": "v"}],
                brief_path=str(Path(td) / "BRIEF.md"))
            self.assertEqual(set(pack),
                             {"TASK.md", "FEEDBACK.md", "VISIBILITY.md", "RECALLED.md"})
            self.assertTrue(Path(pack["TASK.md"]).is_absolute())
            task_md = Path(pack["TASK.md"]).read_text(encoding="utf-8")
            for piece in ("Unit 总目标", "实现函数 x", "pytest -q", "有测试",
                          "parent_brief", "兄弟接口契约", "同目录材料",
                          "FEEDBACK.md", "VISIBILITY.md", "RECALLED.md"):
                self.assertIn(piece, task_md)
            self.assertIn("REBUTTAL_JSON",
                          Path(pack["FEEDBACK.md"]).read_text(encoding="utf-8"))
            self.assertIn("returncode=1 失败",
                          Path(pack["FEEDBACK.md"]).read_text(encoding="utf-8"))
            vis_md = Path(pack["VISIBILITY.md"]).read_text(encoding="utf-8")
            self.assertIn("Tier1 材料", vis_md)
            self.assertIn("严格沙箱", vis_md)
            self.assertIn('"uri": "a"',
                          Path(pack["RECALLED.md"]).read_text(encoding="utf-8"))

            prompt = PP.task_pointer_prompt(
                role="executor", task=task, pack=pack,
                brief_path=str(Path(td) / "BRIEF.md"),
                has_visibility=True, has_recalled=True)
            self.assertIn("本任务：实现函数 x", prompt)
            self.assertIn("写集（软建议）：['x.py']", prompt)
            self.assertIn("TASK.md", prompt)
            self.assertIn("FEEDBACK.md", prompt)
            self.assertNotIn("parent_brief", prompt)
            self.assertNotIn("pytest -q", prompt)
            self.assertIn("交付物：x.py", prompt)
            self.assertIn("控制面会真实执行验收", prompt)
            self.assertIn("typed handoff", task_md)
            self.assertLess(len(prompt), 1500)

    def test_rework_clears_stale_optional_material(self):
        with tempfile.TemporaryDirectory() as td:
            PP.write_task_pack(
                td, pack_name="task-x", role="executor", unit_id="u1",
                unit_goal="Unit 目标", task=self._task(), context_json="{}",
                feedback="上一轮缺陷", visibility="旧可见性")
            pack = PP.write_task_pack(
                td, pack_name="task-x", role="executor", unit_id="u1",
                unit_goal="Unit 目标", task=self._task(), context_json="{}")
            self.assertEqual(set(pack), {"TASK.md"})
            self.assertFalse((Path(td) / "prompts" / "task-x" / "FEEDBACK.md").exists())
            self.assertFalse((Path(td) / "prompts" / "task-x" / "VISIBILITY.md").exists())

    def test_delegation_protocol_is_optional_file_not_inline_rules(self):
        with tempfile.TemporaryDirectory() as td:
            pack = PP.write_task_pack(
                td, pack_name="task-x", role="executor", unit_id="u1",
                unit_goal="Unit 目标", task=self._task(), context_json="{}",
                guidance="## 动态委派（可选）\n使用 DELEGATION_JSON 协议")
            self.assertIn("DELEGATION.md", pack)
            task_md = Path(pack["TASK.md"]).read_text(encoding="utf-8")
            self.assertIn("DELEGATION.md", task_md)
            self.assertIn("信息不全", task_md)
            self.assertIn("可逆假设", task_md)
            self.assertNotIn("DELEGATION_JSON", task_md)
            self.assertNotIn("最后一行输出 `DONE`", task_md)
            prompt = PP.task_pointer_prompt(role="executor", task=self._task(),
                                            pack=pack)
            self.assertIn("动态委派参考", prompt)
            self.assertIn("DELEGATION.md", prompt)
            self.assertNotIn("DELEGATION_JSON", prompt)
            self.assertNotIn("最后一行只输出 DONE", prompt)

    def test_checker_gates_allow_documented_uncertainty(self):
        from agent_stack.ops import checker as C
        self.assertNotIn("存疑一律 revise", "".join(C._GATE_ASK.values()))
        self.assertNotIn("判不准时给 revise", C.GATE_SYS)
        self.assertIn("uncertainties", C.GATE_SYS)
        self.assertIn("不要仅因计划里有未知/假设而打回", C._GATE_ASK["plan"])
        self.assertIn("不要把“执行中可以再探索", C._GATE_ASK["macro"])
        self.assertIn("evidence_coverage", C._GATE_HELP)
        self.assertIn("0.75", C._GATE_HELP)
        self.assertIn("不应仅因截断", C._GATE_HELP)

    def test_no_feedback_writes_only_task(self):
        with tempfile.TemporaryDirectory() as td:
            pack = PP.write_task_pack(
                td, pack_name="task-x", role="explorer", unit_id="u1",
                unit_goal="Unit 目标", task=self._task(),
                context_json="{}")
            self.assertEqual(set(pack), {"TASK.md"})
            task_md = Path(pack["TASK.md"]).read_text(encoding="utf-8")
            self.assertIn("PLAN_CHANGE", task_md)
            self.assertNotIn("DELEGATION_JSON", task_md)
            self.assertNotIn("## 父树契约", task_md)   # 空契约/空上下文不写噪音小节
            self.assertNotIn("## 继承上下文", task_md)


class InlineFallbackTest(unittest.TestCase):
    def test_fallback_keeps_all_fields(self):
        task = {"id": "t1", "purpose": "purpose-x", "goal": "goal-x",
                "deliverable": "deliv-x", "write_set": ["a.py"],
                "verify_commands": ["python -c pass"], "rubric": ["rubric-x"]}
        text = PP.task_inline_fallback(
            role="executor", unit_id="u1", unit_goal="unit-goal-x", task=task,
            context_json='{"parent_brief":"brief-x"}', contract_json='{"scope":"c"}',
            human="人工意见-x", governance="治理-x",
            sibling_contracts=[{"to": "peer-x"}], feedback="缺陷-x",
            guidance="DELEGATION_JSON 协议-x", visibility="Tier1 可见-x",
            recalled=[{"uri": "recall-x"}], brief_text="任务书对齐-x")
        for piece in ("本任务：goal-x", "允许写集：['a.py']", "unit-goal-x", "brief-x",
                      "人工意见-x", "治理-x", "peer-x", "缺陷-x", "REBUTTAL_JSON",
                      "DELEGATION_JSON", "可见-x", "recall-x", "任务书对齐-x",
                      "rubric-x", "python -c pass"):
            self.assertIn(piece, text)


class CompactEvidenceTest(unittest.TestCase):
    def test_keeps_valid_json_and_drops_repeated_handoff(self):
        ev = {
            "scope": {"task_count": 2, "mode": "standard"},
            "manifest": [{"path": "a.txt", "status": "present"}],
            "task_runs": {"t1": {"status": "ok", "verify": "v" * 800, "output": "o" * 800},
                          "t2": {"status": "failed", "verify": "bad", "output": "x"}},
            "child_deliverables": {"c1": "ok"},
            "phase2": "p" * 5000,
            "handoff": {"huge": "h" * 5000},
        }
        out = PP.compact_evidence_text(json.dumps(ev), limit=1500)
        self.assertLessEqual(len(out), 1500)
        data = json.loads(out)
        self.assertEqual(data["scope"]["task_count"], 2)
        self.assertIn("t1", data["task_runs"])
        self.assertIn("t2", data["task_runs"])
        self.assertIn("child_deliverables", data)
        self.assertIn("phase2", data)
        self.assertNotIn("handoff", data)

    def test_plain_text_fallback_marks_truncation(self):
        out = PP.compact_evidence_text("x" * 50, limit=40)
        self.assertLessEqual(len(out), 40)
        self.assertIn("已截断", out)


class CompactTreeTest(unittest.TestCase):
    def test_one_line_per_unit(self):
        units = [
            {"unit_id": "u-root", "phase": "completed", "parent_id": None, "goal": "root goal",
             "checks": {"C1": "pass", "F1": "pass"}, "files": [{"path": "a.py"}]},
            {"unit_id": "u-child", "phase": "completed", "parent_id": "u-root",
             "goal": "child goal", "checks": {"E1": "pass"},
             "files": [{"path": "b.py"}, {"path": "c.py"}]},
        ]
        text = PP.compact_tree_text(units)
        self.assertEqual(len(text.splitlines()), 2)
        self.assertIn("u-root", text)
        self.assertIn("F1:pass", text)
        self.assertIn("u-child", text)
        self.assertIn("parent=u-root", text)


class RoleTemplateTest(unittest.TestCase):
    def test_executor_role_concise_and_autonomous(self):
        path = ROOT / "roles" / "executor.md"
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 执行者（executor）"))
        self.assertIn("模型任务类型：**code**", text)
        self.assertLess(len(text), 1600)
        self.assertIn("软分工", text)
        self.assertIn("可逆假设", text)
        self.assertIn("NO_CHANGE", text)
        self.assertNotIn("最后一行必须只输出", text)
        self.assertNotIn("feature-list.json", text)
        self.assertNotIn("直接失败", text)

    def test_planner_role_concise_and_task_oriented(self):
        text = (ROOT / "roles" / "planner.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 规划者（planner）"))
        self.assertIn("模型任务类型：**research**", text)
        self.assertLess(len(text), 2200)
        self.assertIn("write_set", text)
        self.assertIn("可修订的假设", text)
        self.assertIn("NO_CHANGE", text)
        self.assertNotIn('"mode":"research|build|mixed"', text)

    def test_explorer_role_keeps_recall_anchors(self):
        path = ROOT / "roles" / "explorer.md"
        text = path.read_text(encoding="utf-8")
        self.assertIn("模型任务类型：**research**", text)
        for anchor in ("route_to", "调研问题清单", "不修代码"):
            self.assertIn(anchor, text)
        self.assertNotIn("最后一行只输出", text)

    def test_autonomy_and_ambiguity_guidance_in_roles(self):
        text = "\n".join(
            (ROOT / "roles" / name).read_text(encoding="utf-8")
            for name in ("executor.md", "explorer.md", "planner.md"))
        self.assertIn("信息不全", text)
        self.assertIn("可逆假设", text)
        self.assertIn("不需要固定结尾标记", text)
        self.assertNotIn("最后一行只输出 `DONE`", text)


class QuadRunnerPromptDeliveryTest(unittest.TestCase):
    """_task_prompt 端到端：文件包模式短提示词 / 内联回退保留完整字段。"""

    ENV_KEYS = ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
                "AGENT_STACK_LIFE_DIR", "AGENT_STACK_WORKTREES",
                "AGENT_STACK_TEST", "AGENT_STACK_PROMPT_FILES")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pp-runner-test-")
        self.home = Path(self.tmp.name)
        self.saved = {k: os.environ.get(k) for k in self.ENV_KEYS}
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_TOPICS"] = str(self.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(self.home / "worktrees")
        os.environ["AGENT_STACK_TEST"] = "1"

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _build(self):
        from agent_stack.store.topic import TopicStore, tag_for
        from agent_stack.store.quad import QuadStore
        from agent_stack.flow.quad_runner import QuadContext
        topics = TopicStore()
        name = "pp-runner"
        goal = "交付一个可验证的工具"
        topics.create(name, goal, tag_for("human"))
        topics.ensure_workspace(name)
        topics.set_phase(name, "received", engine_version="quad_step_v1",
                         unit_id="root", root_topic_id="root")
        long_ctx = "父级很长的背景材料 " * 300
        qs = QuadStore(topics, name)
        qs.init_root("root", goal, {"root_goal": goal,
                                    "parent_brief": long_ctx,
                                    "root_context": long_ctx})
        u = qs.load("root")
        ctx = QuadContext(topics=topics, topic=name, root_id="root",
                          llm=lambda *a, **k: {}, session=lambda *a, **k: (0, ""),
                          checker=lambda *a, **k: {})
        task = {"id": "t1", "kind": "executor", "goal": "实现工具核心",
                "purpose": "build", "deliverable": "tool.txt",
                "write_set": ["tool.txt"],
                "verify_commands": ["test -s tool.txt"]}
        return ctx, u, task

    def test_file_mode_short_prompt_and_task_pack(self):
        from agent_stack.flow import quad_runner as QR
        os.environ["AGENT_STACK_PROMPT_FILES"] = "1"
        ctx, u, task = self._build()
        prompt = QR._task_prompt(ctx, u, "executor", task, "上次漏了日志")
        self.assertIn("本任务：实现工具核心", prompt)
        self.assertIn("写集（软建议）：['tool.txt']", prompt)
        self.assertNotIn("父级很长的背景材料", prompt)
        self.assertLess(len(prompt), 1800)
        match = re.search(r"任务说明[^：]*：([^\n]+)$", prompt, re.M)
        self.assertIsNotNone(match, prompt)
        task_path = Path(match.group(1))
        self.assertTrue(task_path.is_file())
        task_text = task_path.read_text(encoding="utf-8")
        self.assertIn("实现工具核心", task_text)
        self.assertIn("tool.txt", task_text)
        self.assertIn("test -s tool.txt", task_text)
        self.assertIn("父级很长的背景材料", task_text)
        feedback = task_path.parent / "FEEDBACK.md"
        self.assertTrue(feedback.is_file())
        self.assertIn("上次漏了日志", feedback.read_text(encoding="utf-8"))
        self.assertIn("FEEDBACK.md", prompt)
        events = (ctx.topics.dir(ctx.topic) / "nodes" / "root"
                  / "events.jsonl").read_text(encoding="utf-8")
        row = [json.loads(x) for x in events.splitlines()
               if '"unit.task_prompt.delivered"' in x][-1]
        self.assertEqual(row["mode"], "files")
        self.assertEqual(row["prompt_chars"], len(prompt))
        self.assertGreater(row["pack_chars"], len(prompt))
        self.assertIn("TASK.md", row["pack_files"])

    def test_inline_mode_keeps_fields_and_still_writes_pack(self):
        from agent_stack.flow import quad_runner as QR
        os.environ["AGENT_STACK_PROMPT_FILES"] = "0"
        ctx, u, task = self._build()
        prompt = QR._task_prompt(ctx, u, "executor", task, "上次漏了日志")
        self.assertIn("本任务：实现工具核心", prompt)
        self.assertIn("继承约束：", prompt)
        self.assertIn("父级很长的背景材料", prompt)
        self.assertIn("上次漏了日志", prompt)
        self.assertIn("REBUTTAL_JSON", prompt)
        self.assertGreater(len(prompt), 1500)
        packs = list((ctx.topics.dir(ctx.topic) / "nodes").glob(
            "*/prompts/task-t1/TASK.md"))
        self.assertEqual(len(packs), 1, packs)
        events = (ctx.topics.dir(ctx.topic) / "nodes" / "root"
                  / "events.jsonl").read_text(encoding="utf-8")
        row = [json.loads(x) for x in events.splitlines()
               if '"unit.task_prompt.delivered"' in x][-1]
        self.assertEqual(row["mode"], "inline")


    def test_c3_material_clarifies_stage_report_vs_task_deliverable(self):
        from agent_stack.flow.quad_runner import _C3_MATERIAL_CONTRACT
        self.assertIn("phase3_aggregated", _C3_MATERIAL_CONTRACT)
        self.assertIn("_snapshot/REPORT.md", _C3_MATERIAL_CONTRACT)
        self.assertIn("不要要求汇总报告本身登记进 manifest",
                      _C3_MATERIAL_CONTRACT)
        self.assertIn("不是任务交付物", _C3_MATERIAL_CONTRACT)


if __name__ == "__main__":
    unittest.main()