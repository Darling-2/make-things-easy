#!/usr/bin/env python3
"""agent_brief —— 子智能体式简报（短名、人话上下文、裁剪保真）。

这个文件钉住 agent 之间的「材料怎么说得像人话」：
  [A] task_title：显式 title 优先；单模块目录 / 源码文件 / purpose / goal 动宾短语
  [B] action_phrase：跳过「先读/等待/在…目录」前置，清单一串只留首项
  [C] 契约与上下文：contract_lines / context_brief（去重 goal、保留 parent_brief、
      失败子单元带完整 unit_id、兄弟契约、未知字段兜底）
  [D] sibling_contracts_brief / recalled_brief：一行一条；超预算写明 dropped_contracts
  [E] prompt_pack 集成：_shrink_json_value 保持合法 JSON 且优先保身份/摘要；
      TASK.md / pointer prompt / inline fallback 都带短名与人话材料；
      unit_tasks 归一化保留 planner 的 title。
全程纯函数，不启服务、不调模型。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import agent_brief as AB
from agent_stack.flow import prompt_pack as PP
from agent_stack.flow import unit_tasks as UT


class TaskTitleTest(unittest.TestCase):
    def test_explicit_title_wins(self):
        self.assertEqual(
            AB.task_title({"title": "实现登录校验", "goal": "做点什么"}),
            "实现登录校验")

    def test_single_module_dir(self):
        task = {"purpose": "build", "goal": "按 alpha/REQUIREMENTS.md 实现",
                "write_set": ["alpha/metrics.py", "alpha/cli.py"]}
        self.assertEqual(AB.task_title(task), "实现 alpha 模块")

    def test_source_file_with_goal_verb(self):
        task = {"purpose": "build",
                "goal": "依据 INVESTIGATION.md 的权威结论修复 legacy_inventory.py 的缺陷",
                "write_set": ["legacy_inventory.py", "test_inventory.py"]}
        self.assertEqual(AB.task_title(task), "修复 legacy_inventory.py")

    def test_integrate_and_deliver(self):
        self.assertEqual(AB.task_title({"purpose": "integrate", "goal": "x"}),
                         "整合核对")
        self.assertEqual(AB.task_title({"purpose": "deliver", "goal": "x"}),
                         "交付收尾")

    def test_discover_prefers_source_file_in_goal(self):
        task = {"kind": "explorer", "purpose": "discover",
                "goal": "读取 legacy_inventory.py、test_inventory.py、docs/policy.md 并运行现有测试",
                "write_set": ["INVESTIGATION.md"]}
        self.assertEqual(AB.task_title(task), "调研 legacy_inventory.py")

    def test_verify_gets_short_label(self):
        task = {"purpose": "verify",
                "goal": "独立复跑最终验收命令并核查实现、测试与调查结论的一致性",
                "write_set": ["REPORT.md", "evidence.json"]}
        self.assertEqual(AB.task_title(task), "验证核对")

    def test_no_hint_falls_back_to_empty(self):
        self.assertEqual(AB.task_title({"goal": ""}), "")


class ActionPhraseTest(unittest.TestCase):
    def test_skips_leading_read_and_location(self):
        self.assertEqual(
            AB.action_phrase("先阅读 beta/REQUIREMENTS.md，然后在 beta/ 目录内实现功能"),
            "实现功能")
        self.assertEqual(
            AB.action_phrase("在仓库根目录完成整合核对：先读取规格"),
            "整合核对")

    def test_skips_wait_prefix(self):
        self.assertEqual(
            AB.action_phrase("等待 alpha 与 beta 均完成后，核对两个子项目无交叉 import"),
            "核对两个子项目无交叉 import")

    def test_list_takes_first_item_only(self):
        self.assertEqual(
            AB.action_phrase("调查 legacy_inventory.py、test_inventory.py、docs/policy.md"),
            "调查 legacy_inventory.py")


class ContractAndContextTest(unittest.TestCase):
    def test_contract_lines_human(self):
        lines = AB.contract_lines(json.dumps({
            "kind": "build", "deliverable": "alpha 模块",
            "acceptance": "单测通过", "interface": "不 import beta"}))
        joined = "\n".join(lines)
        self.assertIn("交付物：alpha 模块", joined)
        self.assertIn("验收标准：单测通过", joined)
        self.assertIn("实现（build）", joined)
        self.assertEqual(AB.contract_lines("{}"), [])
        self.assertEqual(AB.contract_lines("not json"), [])

    def test_context_brief_dedupes_goal_and_keeps_parent_brief(self):
        ctx = {
            "root_goal": "总体目标",
            "parent_goal": "上级目标",
            "parent_brief": {"summary": "## 结论\n- 子模块已完成\n## 限制\n- 无",
                             "handoff": {"decisions": ["沿用 v1 接口"]}},
            "human_directives": "不要改冻结区",
            "custom_note": "自定义短值",
        }
        lines = AB.context_brief(json.dumps(ctx, ensure_ascii=False),
                                 unit_goal="总体目标")
        text = "\n".join(lines)
        self.assertIn("上级目标：上级目标", text)
        self.assertNotIn("总体目标：总体目标", text)  # 与 unit_goal 相同的去重
        self.assertIn("上级交接（parent_brief）", text)
        self.assertIn("上级结论：子模块已完成", text)
        self.assertIn("沿用 v1 接口", text)
        self.assertIn("不要改冻结区", text)
        self.assertIn("custom_note：自定义短值", text)

    def test_context_brief_failed_rows_keep_full_unit_id(self):
        uid = "7ddf78d9a36244669c80b1270624ad78"
        ctx = {"partial_delivery": {"failed": [
            {"unit_id": uid, "goal": "build bad module",
             "failure_reason": "E1 连续未过"}]}}
        text = "\n".join(AB.context_brief(json.dumps(ctx, ensure_ascii=False)))
        self.assertIn("失败子单元", text)
        self.assertIn(f"unit_id={uid}", text)
        self.assertIn("build bad module", text)
        self.assertIn("E1 连续未过", text)

    def test_context_brief_renders_resolved(self):
        ctx = {"partial_delivery_resolved": {"failed": [
            {"unit_id": "abc12345", "goal": "bad", "disposition": "replaced_by"}]}}
        text = "\n".join(AB.context_brief(json.dumps(ctx)))
        self.assertIn("unit_id=abc12345", text)
        self.assertIn("已处置：replaced_by", text)

    def test_windows_write_set_paths(self):
        task = {"purpose": "build", "goal": "实现 alpha",
                "write_set": ["alpha\\metrics.py", "alpha\\cli.py"]}
        self.assertEqual(AB.task_title(task), "实现 alpha 模块")
        task2 = {"purpose": "build", "goal": "修复 legacy_inventory.py",
                 "write_set": ["src\\legacy_inventory.py"]}
        self.assertEqual(AB.task_title(task2), "修复 legacy_inventory.py")

    def test_context_brief_sibling_contract_dict(self):
        ctx = {"sibling_contracts": {"interface_name": "api-x", "version": "1"}}
        text = "\n".join(AB.context_brief(json.dumps(ctx)))
        self.assertIn("跨分支接口契约（1 条）", text)
        self.assertIn("api-x", text)
        self.assertNotIn("\n  \n", text)

    def test_unknown_context_shape_degrades_to_one_line(self):
        lines = AB.context_brief("some plain text")
        self.assertEqual(lines, ["- 继承约束：some plain text"])

    def test_sibling_contracts_human_and_fallback(self):
        rows = [
            {"interface_name": "api-a", "kind": "http", "version": "2",
             "provider_id": "prov123456789", "consumer_id": "cons987654321"},
            {"to": "peer-x"},
        ]
        text = AB.sibling_contracts_brief(rows)
        self.assertIn("api-a（http，v2，prov1234 → cons9876）", text)
        self.assertIn("peer-x", text)
        # 超预算时留 dropped_contracts 提示并指向完整契约文件
        many = [{"interface_name": f"api-{i}", "version": "1"} for i in range(10)]
        brief = AB.sibling_contracts_brief(many, limit=80)
        self.assertIn("dropped_contracts", brief)
        self.assertIn("contracts/current.json", brief)

    def test_recalled_brief(self):
        items = [
            {"kind": "artifact", "uri": "topic-artifact:u1/report.md",
             "source_unit": "u1abcdef12345678", "snippet": "报告摘要"},
        ] * 8
        text = AB.recalled_brief(items, limit=6, width=30)
        self.assertIn("[artifact] topic-artifact:u1/report.md（来源单元 u1abcdef）", text)
        self.assertIn("摘要：报告摘要", text)
        self.assertIn("另有 2 条", text)


class HumanizedFieldsTest(unittest.TestCase):
    def test_path_list_backticks_and_overflow(self):
        text = AB.path_list(["src/foo.py", "tests/test_foo.py"])
        self.assertEqual(text, "`src/foo.py`、`tests/test_foo.py`")
        many = AB.path_list([f"f{i}.py" for i in range(20)], limit=16)
        self.assertIn("`f0.py`", many)
        self.assertIn("…另有 4 项", many)
        self.assertNotIn("['", many)

    def test_field_lines_scalars_lists_and_nested_dict(self):
        lines = AB.field_lines("写集", ["a.py", "b.py"], paths=True)
        self.assertEqual(lines, ["- 写集：`a.py`、`b.py`"])
        nested = AB.field_lines("附加", {"k": {"inner": "值"}, "n": 2})
        text = "\n".join(nested)
        self.assertIn("- 附加：", text)
        self.assertIn("  - k：", text)
        self.assertIn("    - inner：值", text)
        self.assertIn("  - n：2", text)
        self.assertNotIn("{", text)
        self.assertNotIn('"', text)

    def test_field_lines_list_of_dicts_indented(self):
        lines = AB.field_lines("接口 ports", [{"name": "api", "v": 1}])
        self.assertEqual(lines[0], "- 接口 ports：")
        self.assertIn("  - name：api；v：1", lines)
        self.assertFalse(any("{" in line for line in lines))

    def test_inline_value_no_json(self):
        text = AB.inline_value({"a": [1, 2], "b": {"c": True}})
        self.assertIn("a：1、2", text)
        self.assertIn("b：c：是", text)
        self.assertNotIn("{", text)
        self.assertNotIn("[", text)

    def test_task_markdown_uses_humanized_fields(self):
        task = {"id": "t1", "kind": "executor", "purpose": "build",
                "goal": "实现 x", "deliverable": "x.py",
                "write_set": ["src/x.py"], "read_set": ["src/y.py"],
                "outreach": {"owner": "team"}, "extra": {"why": "兼容旧接口"}}
        md = PP.task_markdown(role="executor", unit_id="u1", unit_goal="g",
                              task=task, context_json="{}")
        self.assertIn("`src/x.py`", md)
        self.assertIn("`src/y.py`", md)
        self.assertIn("owner：team", md)
        self.assertIn("why：兼容旧接口", md)
        self.assertNotIn('["src/x.py"]', md)
        self.assertNotIn('{"owner"', md)
        self.assertNotIn('{"why"', md)


class PromptPackIntegrationTest(unittest.TestCase):
    def test_shrink_json_value_keeps_identity_and_summary(self):
        row = {
            "artifacts": [{"kind": "report", "uri": "topic-artifact:u1/report.md",
                           "sha256": "a" * 64}] * 3,
            "deliverable_files": [{"path": "a.py", "sha256": "b" * 64}] * 3,
            "goal": "实现 alpha 模块",
            "phase": "COMPLETED",
            "summary": "# 交付报告\n" + "结论与验证细节\n" * 40,
            "unit_id": "u1abcdef12345678",
        }
        shrunk = PP._shrink_json_value(row, 700)
        json.dumps(shrunk)  # 必须是合法 JSON
        self.assertEqual(shrunk.get("unit_id"), row["unit_id"])
        self.assertEqual(shrunk.get("goal"), row["goal"])
        self.assertIn("summary", shrunk)
        self.assertLessEqual(len(json.dumps(shrunk, ensure_ascii=False,
                                            sort_keys=True)), 700)

    def test_task_markdown_humanized_with_title(self):
        task = {"id": "t1", "kind": "executor", "purpose": "build",
                "goal": "实现函数 x", "deliverable": "x.py",
                "write_set": ["x.py"], "verify_commands": ["pytest -q"],
                "rubric": ["有测试"]}
        ctx = json.dumps({"parent_brief": {"summary": "## 结论\n- 已交接口"},
                          "root_goal": "做一件大事"}, ensure_ascii=False)
        md = PP.task_markdown(role="executor", unit_id="u1",
                              unit_goal="Unit 总目标", task=task,
                              context_json=ctx)
        self.assertIn("# 任务：实现 x.py", md)
        self.assertIn("- 标题：实现 x.py", md)
        self.assertIn("上级交接（parent_brief）", md)
        self.assertIn("上级结论：已交接口", md)
        self.assertIn("总体目标：做一件大事", md)
        self.assertNotIn('{"parent_brief"', md)  # 不再倒原始 JSON

    def test_pointer_prompt_has_short_title_and_deliverable(self):
        task = {"id": "t1", "kind": "executor", "purpose": "build",
                "goal": "实现函数 x", "deliverable": "x.py",
                "write_set": ["x.py"]}
        prompt = PP.task_pointer_prompt(
            role="executor", task=task, pack={"TASK.md": "/abs/TASK.md"})
        self.assertTrue(prompt.startswith("【任务】实现 x.py\n"))
        self.assertIn("交付物：x.py", prompt)
        self.assertIn("本任务：实现函数 x", prompt)

    def test_inline_fallback_human_context(self):
        task = {"id": "t1", "kind": "executor", "purpose": "build",
                "goal": "实现函数 x", "deliverable": "x.py",
                "write_set": ["x.py"]}
        prompt = PP.task_inline_fallback(
            role="executor", unit_id="u1", unit_goal="Unit 目标", task=task,
            contract_json=json.dumps({"deliverable": "x.py",
                                      "acceptance": "测试通过"}),
            context_json=json.dumps({"parent_brief": "上级交办",
                                     "root_goal": "总目标"}),
            human="人工意见")
        self.assertIn("【任务】实现 x.py", prompt)
        self.assertIn("交付物：x.py", prompt)
        self.assertIn("交付物：x.py", prompt)
        self.assertIn("parent_brief", prompt)
        self.assertIn("上级交办", prompt)
        self.assertNotIn('"parent_brief":', prompt)

    def test_unit_tasks_normalizes_title(self):
        tasks = UT.normalize_plan({"execution_mode": "direct", "tasks": [
            {"id": "t1", "kind": "executor", "title": "实现登录校验",
             "goal": "实现登录校验逻辑", "deliverable": "login.py",
             "write_set": ["login.py"], "verify_commands": ["pytest -q"]}]})
        self.assertEqual(tasks[0].get("title"), "实现登录校验")


if __name__ == "__main__":
    unittest.main()
