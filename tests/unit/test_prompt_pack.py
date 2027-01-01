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

    def test_api_driver_reads_files_for_non_control_roles(self):
        decision = SimpleNamespace(kind="api", driver="openai", meta={})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            with mock.patch.object(PP, "_role_entry", return_value={}), \
                    mock.patch("agent_stack.agents.shell.resolve", return_value=decision):
                self.assertTrue(PP.can_read_files("executor"))
                self.assertTrue(PP.can_read_files("explorer"))
                self.assertFalse(PP.can_read_files("planner"))
                self.assertFalse(PP.can_read_files("checker"))

    def test_non_cli_non_api_driver_cannot_read_files(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            for kind, backend in (("http", "http"), ("mailbox", "mailbox"),
                                  ("driver", "http"), ("driver", "mailbox")):
                decision = SimpleNamespace(kind=kind, driver="remote",
                                           meta={"backend": backend})
                with mock.patch.object(PP, "_role_entry", return_value={}), \
                        mock.patch("agent_stack.agents.shell.resolve",
                                   return_value=decision):
                    self.assertFalse(PP.can_read_files("executor"), backend)

    def test_api_driver_requires_file_tools_when_declared(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PP.ENV, None)
            with mock.patch.object(PP, "_role_entry", return_value={}):
                off = SimpleNamespace(
                    kind="driver", driver=SimpleNamespace(tools="none"),
                    meta={"backend": "api-default-agent"})
                with mock.patch("agent_stack.agents.shell.resolve", return_value=off):
                    self.assertFalse(PP.can_read_files("executor"))
                for tools in ("files", "full"):
                    on = SimpleNamespace(
                        kind="driver", driver=SimpleNamespace(tools=tools),
                        meta={"backend": "api-default-agent"})
                    with mock.patch("agent_stack.agents.shell.resolve",
                                    return_value=on):
                        self.assertTrue(PP.can_read_files("executor"))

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
                             {"TASK.md", "FEEDBACK.md", "VISIBILITY.md",
                              "RECALLED.md", "pack_manifest.json"})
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
            recalled_md = Path(pack["RECALLED.md"]).read_text(encoding="utf-8")
            self.assertIn("[artifact] a", recalled_md)
            self.assertNotIn("原始条目", recalled_md)
            self.assertNotIn("```json", recalled_md)
            self.assertNotIn('"uri"', recalled_md)
            self.assertNotIn('["x.py"]', task_md)
            self.assertNotIn("['x.py']", task_md)
            self.assertIn("`x.py`", task_md)
            self.assertNotIn("pack_sha", task_md)
            self.assertNotIn("回显", task_md)

            prompt = PP.task_pointer_prompt(
                role="executor", task=task, pack=pack,
                brief_path=str(Path(td) / "BRIEF.md"),
                has_visibility=True, has_recalled=True)
            self.assertIn("本任务：实现函数 x", prompt)
            self.assertIn("写集（软建议）：`x.py`", prompt)
            self.assertNotIn("pack_sha", prompt)
            self.assertNotIn("回显", prompt)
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
            self.assertEqual(set(pack), {"TASK.md", "pack_manifest.json"})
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
        self.assertIn("restate", C._GATE_ASK["plan"])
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
            self.assertEqual(set(pack), {"TASK.md", "pack_manifest.json"})
            task_md = Path(pack["TASK.md"]).read_text(encoding="utf-8")
            self.assertIn("PLAN_CHANGE", task_md)
            self.assertNotIn("DELEGATION_JSON", task_md)
            self.assertNotIn("## 父树契约", task_md)   # 空契约/空上下文不写噪音小节
            self.assertNotIn("## 继承上下文", task_md)

    def test_task_markdown_renders_task_fields_without_raw_json(self):
        task = {
            "id": "t9", "kind": "executor", "purpose": "build",
            "goal": "实现接口", "deliverable": "api.py",
            "write_set": ["src/api.py", "tests/test_api.py"],
            "read_set": ["src/base.py"],
            "inputs": ["输入契约：请求体"],
            "outputs": [{"name": "resp", "type": "json"}],
            "ports": [{"name": "get_user", "schema": {"id": "int"}}],
            "outreach": {"channel": "email", "to": "owner@example.invalid"},
            "extra": {"priority": "high", "nested": {"k": "v"}},
            "verify_commands": ["pytest -q"], "rubric": ["接口可用"],
        }
        md = PP.task_markdown(role="executor", unit_id="u1", unit_goal="g",
                              task=task, context_json="{}")
        self.assertIn("`src/api.py`、`tests/test_api.py`", md)
        self.assertIn("读集 read_set：`src/base.py`", md)
        self.assertIn("输入契约：请求体", md)
        self.assertIn("- name：resp；type：json", md)
        self.assertIn("- name：get_user", md)
        self.assertIn("channel：email", md)
        self.assertIn("priority：high", md)
        for raw in ('["src/api.py"', '["src/api.py", "tests/test_api.py"]',
                    '{"name": "resp"', '{"channel": "email"',
                    '{"priority": "high"', '["src/base.py"]'):
            self.assertNotIn(raw, md)
        self.assertNotIn("json.dumps", md)

    def test_task_markdown_closing_evidence_discipline(self):
        md = PP.task_markdown(role="executor", unit_id="u1", unit_goal="g",
                              task=self._task(), context_json="{}")
        for marker in ("[实测]", "[推断]", "[假设]", "严禁粘贴原始大段终端日志",
                       "## 结论", "## 决策", "## 风险", "## 未决问题", "## 证据",
                       "NO_CHANGE:", "BLOCKED:", "QUESTION:"):
            self.assertIn(marker, md)
        self.assertNotIn("pack_sha", md)
        self.assertNotIn("回显", md)

    def test_time_budget_guidance_optional(self):
        with tempfile.TemporaryDirectory() as td:
            base = PP.task_markdown(
                role="executor", unit_id="u1", unit_goal="g",
                task=self._task(), context_json="{}")
            self.assertNotIn("本会话时间上限", base)
            timed = PP.task_markdown(
                role="executor", unit_id="u1", unit_goal="g",
                task=self._task(), context_json="{}", time_budget_s=900)
            self.assertIn("本会话时间上限约 900 秒", timed)
            self.assertIn("落盘", timed)
            pack = PP.write_task_pack(
                td, pack_name="task-timed", role="executor", unit_id="u1",
                unit_goal="g", task=self._task(), context_json="{}",
                time_budget_s=900)
            self.assertIn("900 秒",
                          Path(pack["TASK.md"]).read_text(encoding="utf-8"))
            prompt = PP.task_pointer_prompt(
                role="executor", task=self._task(), pack=pack,
                time_budget_s=900)
            self.assertIn("时间上限约 900 秒", prompt)
            inline = PP.task_inline_fallback(
                role="executor", unit_id="u1", unit_goal="g",
                task=self._task(), context_json="{}", time_budget_s=900)
            self.assertIn("时间上限约 900 秒", inline)


class RecalledAndPointerCleanTest(unittest.TestCase):
    def test_recalled_markdown_has_no_json_dump(self):
        md = PP.recalled_markdown([{"kind": "artifact", "uri": "u/report.md",
                                    "source_unit": "u1abcdef", "snippet": "结论"}])
        self.assertIn("[artifact] u/report.md（来源单元 u1abcdef）", md)
        self.assertIn("结论", md)
        self.assertNotIn("原始条目", md)
        self.assertNotIn("```json", md)
        self.assertNotIn('{"kind"', md)
        self.assertIn("节点文件", md)

    def test_pointer_prompt_forbids_pack_sha_echo(self):
        task = {"id": "t1", "kind": "executor", "purpose": "build",
                "goal": "实现函数 x", "deliverable": "x.py",
                "write_set": ["x.py"]}
        pack = {"TASK.md": "/abs/TASK.md",
                "pack_manifest.json": "/abs/pack_manifest.json"}
        prompt = PP.task_pointer_prompt(role="executor", task=task, pack=pack)
        self.assertIn("写集（软建议）：`x.py`", prompt)
        self.assertNotIn("pack_sha", prompt)
        self.assertNotIn("回显", prompt)


class SiblingContractsAndManifestTest(unittest.TestCase):
    def test_sibling_contracts_never_cut_into_invalid_json(self):
        contracts = [{
            "provider_id": f"unit-{i}", "consumer_id": "parent",
            "interface_name": f"api-{i}", "version": "1",
            "interface": "x" * 500, "notes": "y" * 500,
        } for i in range(10)]
        text = PP.sibling_contracts_json(contracts)
        data = json.loads(text)  # 旧 [:1800] 在这里直接 JSONDecodeError
        self.assertLessEqual(len(text), 1800)
        self.assertTrue(data["contracts"])
        self.assertEqual(data["contracts"][0]["provider_id"], "unit-0")
        self.assertGreater(data["dropped_contracts"], 0)
        self.assertTrue(data["truncated_fields"])
        # 装得下时形状不变（list 原样）。
        small = PP.sibling_contracts_json([{"k": "v"}])
        self.assertEqual(json.loads(small), [{"k": "v"}])
        # 任务书里给人看的是一行一条的契约要点（不再倒 JSON 墙）；
        # 超预算时仍保留 dropped_contracts 留痕，指向完整契约文件。
        md = PP.task_markdown(role="executor", unit_id="u", unit_goal="g",
                              task={"id": "t"}, context_json="{}",
                              sibling_contracts=contracts)
        self.assertIn("api-0（v1，unit-0 → parent）", md)
        self.assertNotIn('"interface"', md)
        from agent_stack.flow import agent_brief as AB
        brief = AB.sibling_contracts_brief(contracts, limit=80)
        self.assertIn("dropped_contracts", brief)

    def test_pack_manifest_receipt_and_prune_keeps_it(self):
        import hashlib
        with tempfile.TemporaryDirectory() as td:
            pack = PP.write_text_pack(td, "task-x", {"TASK.md": "目标\n",
                                                     "FEEDBACK.md": "缺陷\n"})
            self.assertIn("pack_manifest.json", pack)
            manifest = json.loads(
                Path(pack["pack_manifest.json"]).read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], "prompt_pack_manifest_v1")
            by_name = {f["name"]: f for f in manifest["files"]}
            self.assertEqual(
                by_name["TASK.md"]["sha256"],
                hashlib.sha256("目标\n".encode()).hexdigest())
            self.assertEqual(by_name["TASK.md"]["bytes"],
                             len("目标\n".encode()))
            self.assertEqual(len(manifest["pack_sha"]), 64)
            # 返工重写：FEEDBACK 被 prune，manifest 保留并更新为新回执。
            pack2 = PP.write_text_pack(td, "task-x", {"TASK.md": "新目标\n"},
                                       prune=True)
            self.assertEqual(set(pack2), {"TASK.md", "pack_manifest.json"})
            self.assertFalse(
                (Path(td) / "prompts" / "task-x" / "FEEDBACK.md").exists())
            manifest2 = json.loads(
                Path(pack2["pack_manifest.json"]).read_text(encoding="utf-8"))
            self.assertNotEqual(manifest2["pack_sha"], manifest["pack_sha"])
            self.assertEqual([f["name"] for f in manifest2["files"]],
                             ["TASK.md"])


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
        for piece in ("本任务：goal-x", "允许写集：`a.py`", "unit-goal-x", "brief-x",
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

    def test_large_manifest_does_not_hide_task_verify_output(self):
        # 大 manifest（几十个中间文件）不能把 task_runs 的 verify 挤出预算：
        # 先压 manifest 保留 summary，再截断其它；JSON 必须仍可解析。
        manifest = [
            {"path": f"build/audio/line_{i:02d}.wav", "bytes": 500000 + i,
             "sha256": f"{i:064x}"} for i in range(40)]
        ev = {
            "scope": {"task_count": 1},
            "manifest": manifest,
            "task_runs": {"t1": {"status": "completed", "verify_ok": True,
                                 "verify": "✓ wav_seconds 64.91 rc=0",
                                 "output": "done"}},
            "phase2": "## Verify Output\n✓ rc=0 64.91s\n",
        }
        out = PP.compact_evidence_text(
            json.dumps(ev), limit=3400, phase2_limit=800,
            task_verify_limit=300, task_output_limit=300)
        self.assertLessEqual(len(out), 3400)
        data = json.loads(out)
        self.assertIn("t1", data["task_runs"])
        self.assertIn("64.91", data["task_runs"]["t1"]["verify"])
        self.assertEqual(data.get("manifest_total"), 40)
        self.assertLessEqual(len(data["manifest"]), 40)
        # manifest 先退到 path/bytes 紧凑行（不丢 sha256 之外的校验事实由
        # 控制面落盘校验负责），保证 task_runs 与 phase2 不被截断。
        self.assertTrue(all("sha256" not in row for row in data["manifest"]))
        self.assertNotIn("handoff", data)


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
        for evidence in ("[实测]", "[推断]", "[假设]"):
            self.assertIn(evidence, text)
        for heading in ("## 结论", "## 决策", "## 风险", "## 未决问题", "## 证据"):
            self.assertIn(heading, text)
        self.assertIn("严禁粘贴原始大段终端日志", text)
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
        for evidence in ("[实测]", "[推断]", "[假设]"):
            self.assertIn(evidence, text)
        for heading in ("## 结论", "## 决策", "## 风险", "## 未决问题", "## 证据"):
            self.assertIn(heading, text)
        self.assertIn("严禁粘贴原始大段终端日志", text)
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
        self.assertIn("写集（软建议）：`tool.txt`", prompt)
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


    def test_prompt_carries_session_time_budget(self):
        from agent_stack.flow import quad_runner as QR
        ctx, u, task = self._build()
        self.assertEqual(int(getattr(ctx, "session_timeout_s", 0)), 900)
        os.environ["AGENT_STACK_PROMPT_FILES"] = "1"
        prompt = QR._task_prompt(ctx, u, "executor", task, "")
        self.assertIn("时间上限约 900 秒", prompt)
        os.environ["AGENT_STACK_PROMPT_FILES"] = "0"
        prompt2 = QR._task_prompt(ctx, u, "executor", task, "")
        self.assertIn("时间上限约 900 秒", prompt2)
        self.assertIn("已完成/未完成部分", prompt2)

    def test_prompt_references_dead_attempt_snapshot(self):
        from agent_stack.flow import quad_runner as QR
        ctx, u, task = self._build()
        node = ctx.topics.dir(ctx.topic) / "nodes" / "root"
        snap = node / "dead_attempts" / "t1-e0-20261231-010203"
        (snap / "files").mkdir(parents=True)
        (snap / "files" / "tool.txt").write_text("partial\n", encoding="utf-8")
        (snap / "manifest.json").write_text(json.dumps({
            "task_id": "t1", "unit_id": "root", "epoch": 0,
            "reason": "session timeout", "copied": ["tool.txt"],
            "skipped": [], "bytes": 8, "created_at": "20261231-010203",
        }), encoding="utf-8")
        os.environ["AGENT_STACK_PROMPT_FILES"] = "1"
        prompt = QR._task_prompt(ctx, u, "executor", task, "")
        self.assertIn("DEAD_ATTEMPT.md", prompt)
        pack_dir = node / "prompts" / "task-t1"
        text = (pack_dir / "DEAD_ATTEMPT.md").read_text(encoding="utf-8")
        self.assertIn("session timeout", text)
        self.assertIn("tool.txt", text)
        self.assertIn("不是已通过验收", text)
        self.assertTrue((pack_dir / "dead_attempt" / "tool.txt").is_file())
        os.environ["AGENT_STACK_PROMPT_FILES"] = "0"
        inline = QR._task_prompt(ctx, u, "executor", task, "")
        self.assertIn("上一次中断/超时 attempt 的产物快照", inline)
        self.assertIn("session timeout", inline)
        self.assertIn("tool.txt", inline)
        task2 = {**task, "id": "t2"}
        os.environ["AGENT_STACK_PROMPT_FILES"] = "1"
        prompt2 = QR._task_prompt(ctx, u, "executor", task2, "")
        self.assertNotIn("DEAD_ATTEMPT.md", prompt2)

    def test_c3_material_clarifies_stage_report_vs_task_deliverable(self):
        from agent_stack.flow.quad_runner import _C3_MATERIAL_CONTRACT
        self.assertIn("phase3_aggregated", _C3_MATERIAL_CONTRACT)
        self.assertIn("_snapshot/REPORT.md", _C3_MATERIAL_CONTRACT)
        self.assertIn("不要要求汇总报告本身登记进 manifest",
                      _C3_MATERIAL_CONTRACT)
        self.assertIn("不是任务交付物", _C3_MATERIAL_CONTRACT)



class FeedbackRenderTest(unittest.TestCase):
    """批A：反馈保真 / task 归属 / vague 分流 / REBUTTAL 闭环负向测试。"""

    VERDICT = {
        "verdict": "revise",
        "reasons": ["核心逻辑有空指针"],
        "suggestions": ["补一个空输入单测"],
        "uncertainties": ["并发路径未覆盖"],
        "route_to": "explorer",
        "issues": [
            {"where": "src/a.py:42", "what": "空指针", "fix": "判空返回默认值",
             "severity": "blocker", "category": "correctness",
             "repro": {"cmd": "python -m pytest tests/test_a.py",
                       "expected": "通过", "actual": "TypeError"}},
            {"where": "src/xa.py:7", "what": "命名不清", "fix": "改名",
             "severity": "major", "category": "style"},
            {"where": "", "what": "感觉不够好", "fix": "",
             "severity": "blocker", "category": "correctness"},
        ],
    }

    def test_render_keeps_all_fields_and_defect_ids(self):
        from agent_stack.flow import feedback_render as FR
        defects = FR.annotate_defects(self.VERDICT, gate="E1", round_no=2)
        text = FR.render_feedback(self.VERDICT, gate="E1", round_no=2,
                                  defects=defects)
        for needle in ("核心逻辑有空指针", "src/a.py:42", "判空返回默认值",
                       "blocker/correctness", "python -m pytest",
                       "补一个空输入单测", "并发路径未覆盖",
                       "待补证缺陷", "感觉不够好", "route_to",
                       "先遣侦察"):
            self.assertIn(needle, text)
        ids = [d["defect_id"] for d in defects]
        self.assertEqual(len(ids), len(set(ids)))
        for defect_id in ids:
            self.assertIn(defect_id, text)
            self.assertTrue(defect_id.startswith("E1-r2-"), defect_id)
        # 确定性：同输入重渲染 ID 不变
        again = FR.annotate_defects(self.VERDICT, gate="E1", round_no=2)
        self.assertEqual(ids, [d["defect_id"] for d in again])

    def test_attribution_exact_path_not_substring(self):
        from agent_stack.flow import feedback_render as FR
        tasks = [{"id": "t1", "kind": "executor", "write_set": ["src/a.py"]},
                 {"id": "t2", "kind": "executor", "write_set": ["src/xa.py"]}]
        defects = FR.annotate_defects(self.VERDICT, gate="E1", round_no=1)
        assigned, unassigned = FR.attribute_defects(defects, tasks)
        self.assertEqual([d["where"] for d in assigned["t1"]], ["src/a.py:42"])
        self.assertEqual([d["where"] for d in assigned["t2"]], ["src/xa.py:7"])
        self.assertEqual(len(unassigned), 1)
        self.assertEqual(unassigned[0]["attribution"], "unassigned")

    def test_vague_does_not_block_pass(self):
        from agent_stack.contracts.review import Defect, Verdict
        vague = Verdict(verdict="pass", issues=[
            Defect(where="", what="感觉不够好", fix="", severity="blocker")])
        self.assertTrue(vague.passed)
        hard = Verdict(verdict="pass", issues=[
            Defect(where="a.py:1", what="错", fix="改", severity="blocker")])
        self.assertFalse(hard.passed)
        self.assertIn("待补证", vague.feedback_text())

    def test_rebuttal_unknown_id_and_no_evidence_rejected(self):
        from agent_stack.flow import feedback_render as FR
        known = {"E1-r1-1-deadbeef"}
        out = (
            'REBUTTAL_JSON: {"defect_id": "E1-r1-1-deadbeef", '
            '"claim": "已判空", "evidence": ["pytest 3 passed"]}\n'
            'REBUTTAL_JSON: {"defect_id": "E1-r9-9-00000000", '
            '"claim": "伪造", "evidence": ["x"]}\n'
            'REBUTTAL_JSON: {"claim": "无 id", "evidence": ["x"]}\n'
            'REBUTTAL_JSON: {"defect_id": "E1-r1-1-deadbeef", '
            '"claim": "无证据", "evidence": []}\n'
            'REBUTTAL_JSON: 不是JSON\n')
        entries, errors = FR.parse_rebuttals(out)
        records = FR.validate_rebuttals(entries, known, errors)
        statuses = [r["status"] for r in records]
        self.assertEqual(statuses.count("pending_checker_review"), 1)
        self.assertEqual(statuses.count("rejected"), 4)
        pending = [r for r in records
                   if r["status"] == "pending_checker_review"][0]
        self.assertIn("未撤回", pending["reason"])


class FeedbackQuadWiringTest(unittest.TestCase):
    """_reject/_schedule_task_rework/_record_rebuttals 真接线（非替身）。"""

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


    def _tasks(self):
        return [
            {"id": "t1", "kind": "executor", "goal": "改 a",
             "write_set": ["src/a.py"], "depends_on": []},
            {"id": "t2", "kind": "executor", "goal": "改 xa",
             "write_set": ["src/xa.py"], "depends_on": []},
            {"id": "t3", "kind": "executor", "goal": "下游整合",
             "write_set": ["src/c.py"], "depends_on": ["t1"]},
        ]

    def test_schedule_rework_filters_per_task(self):
        from agent_stack.flow import quad_runner as QR
        ctx, u, _task = self._build()
        targets = QR._schedule_task_rework(
            ctx, u, dict(FeedbackRenderTest.VERDICT), self._tasks(),
            kind="executor", label="E1")
        self.assertEqual(targets, ["t1", "t2", "t3"])
        node = ctx.topics.dir(ctx.topic) / "nodes" / "root"
        fb1 = json.loads((node / "task_feedback" / "executor-t1.json")
                         .read_text(encoding="utf-8"))
        self.assertIn("src/a.py:42", fb1["feedback"])
        self.assertNotIn("src/xa.py:7", fb1["feedback"])
        self.assertIn("未归属", fb1["feedback"])  # vague 未归属显式标注
        self.assertTrue(fb1["defect_ids"])
        fb3 = json.loads((node / "task_feedback" / "executor-t3.json")
                         .read_text(encoding="utf-8"))
        self.assertIn("连带重跑", fb3["feedback"])
        self.assertNotIn("空指针", fb3["feedback"].split("连带重跑")[1]
                         .split("检查者结论理由")[0])
        self.assertEqual(fb3["defects"], [])

    def test_reject_renders_structured_and_vague_refunds_round(self):
        from agent_stack.flow import quad_runner as QR
        ctx, u, _task = self._build()
        # 先记一轮，模拟 _check 已计数
        fresh = ctx.store.load("root")
        ctx.store.update("root", expected_rev=fresh.rev,
                         rounds={"C1": 1})
        verdict = {"verdict": "revise", "reasons": ["感觉不够好"],
                   "issues": [{"where": "", "what": "感觉不够好", "fix": "",
                               "severity": "blocker"}]}
        action, _msg = QR._reject(ctx, ctx.store.load("root"), "C1",
                                  "MICRO_PLANNING", verdict)
        self.assertEqual(action, "stay")
        # vague-only：轮次退还，不烧返工轮次
        self.assertEqual(ctx.store.load("root").rounds.get("C1"), 0)
        node = ctx.topics.dir(ctx.topic) / "nodes" / "root"
        feedback = (node / "micro_planning_feedback.txt").read_text(
            encoding="utf-8")
        self.assertIn("待补证缺陷", feedback)
        self.assertIn("C1-r1-1-", feedback)
        events = (node / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.rework.vague_defect_refund", events)

    def test_record_rebuttals_events_and_pending_only(self):
        from agent_stack.flow import feedback_render as FR
        from agent_stack.flow import quad_runner as QR
        ctx, u, task = self._build()
        defects = FR.annotate_defects(FeedbackRenderTest.VERDICT,
                                      gate="E1", round_no=1)
        feedback_text = json.dumps({"defects": defects}, ensure_ascii=False)
        good_id = defects[0]["defect_id"]
        out = (f'REBUTTAL_JSON: {{"defect_id": "{good_id}", '
               '"claim": "已判空", "evidence": ["pytest passed"]}\n'
               'REBUTTAL_JSON: {"defect_id": "E1-r1-1-00000000", '
               '"claim": "伪造", "evidence": ["x"]}')
        records = QR._record_rebuttals(ctx, u, task, out, feedback_text)
        self.assertEqual([r["status"] for r in records],
                         ["pending_checker_review", "rejected"])
        node = ctx.topics.dir(ctx.topic) / "nodes" / "root"
        events = (node / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"unit.rework.rebuttal"', events)
        self.assertIn("unit.rework.rebuttal_rejected", events)
        self.assertNotIn("rebuttal.accepted", events)

class MaterialContractTest(unittest.TestCase):
    """批D：checker 材料装配/字段契约下达/brief 章节预算。"""

    def test_gate_prompt_contract_first_dedupe_and_omitted(self):
        from agent_stack.ops import checker as CK
        evidence = "## Diff\n" + ("+line\n" * 400)
        material = ("## Diff\n" + ("+line\n" * 400)
                    + "\n\n## Task Specs\nCONTRACT-MARKER verify=test -s a.py"
                    + "\n\n## Report\n" + ("report " * 3000))
        prompt = CK.gate_prompt(material, gate="execute", evidence=evidence)
        self.assertIn("CONTRACT-MARKER", prompt)
        self.assertEqual(prompt.count("## Diff"), 1)  # evidence 去重
        self.assertIn("材料装配说明", prompt)
        self.assertLess(prompt.index("CONTRACT-MARKER"),
                        prompt.index("## Report"))

    def test_task_contract_lines_five_and_upstream(self):
        task = {"id": "t2", "depends_on": ["t1"], "read_set": ["a.py"],
                "inputs": ["in"], "ports": [{"name": "api"}],
                "approval": "external_contact", "requirement_ids": ["r1"],
                "edge_cases": ["空输入"], "human_decisions": ["无"],
                "docs_impact": "README", "cleanup": "删旧实现",
                "ui_impact": "无", "extra": {"custom": "x"}}
        md = PP.task_markdown(
            role="executor", unit_id="u", unit_goal="g", task=task,
            context_json="{}",
            upstream=[{"id": "t1", "goal": "上游目标",
                       "deliverable": "a.py", "write_set": ["a.py"]}])
        for marker in ("依赖上游", "上游目标", "read_set", "ports",
                       "external_contact", "requirement_ids",
                       "edge_cases", "human_decisions", "docs_impact",
                       "cleanup", "ui_impact", "planner 附加字段"):
            self.assertIn(marker, md)
        self.assertIn("`a.py`", md)
        self.assertIn("name：api", md)
        self.assertIn("custom：x", md)
        self.assertNotIn('"read_set"', md)
        self.assertNotIn('{"name"', md)
        self.assertNotIn('{"custom"', md)
        self.assertNotIn('["a.py"]', md)
        inline = PP.task_inline_fallback(
            role="executor", unit_id="u", unit_goal="g", task=task,
            context_json="{}")
        self.assertIn("edge_cases", inline)
        self.assertIn("依赖上游", inline)

    def test_brief_long_objective_keeps_contract_sections(self):
        from agent_stack.contracts.brief import brief_prompt_text
        brief = {
            "objective": "长目标" * 2000, "task_type": "build_tool",
            "deliverables": [{"id": "d1", "name": "产物",
                              "description": "说明",
                              "acceptance": "ACCEPT-MARKER"}],
            "constraints": ["约束一"], "non_goals": ["NONGOAL-MARKER"],
            "assumptions": ["ASSUME-MARKER"],
            "definition_of_done": ["DOD-MARKER"],
            "quality_rubric": [{"dimension": "correctness",
                                "label": "正确", "bar": "达标"}],
        }
        text = brief_prompt_text(brief, limit=1400)
        self.assertLessEqual(len(text), 1400)
        for marker in ("ACCEPT-MARKER", "NONGOAL-MARKER",
                       "ASSUME-MARKER", "DOD-MARKER"):
            self.assertIn(marker, text)



class ConvergenceFingerprintTest(unittest.TestCase):
    """批A：指纹去轮次 / objective 反馈合并 / verify 摘录 / 锚点降级。"""

    def test_same_defect_across_rounds_same_fingerprint(self):
        from agent_stack.flow import feedback_render as FR
        v1 = {"reasons": ["不行"], "issues": [
            {"where": "src/a.py:10", "what": "空指针", "fix": "加判空",
             "severity": "blocker", "category": "correctness"}]}
        v2 = {"reasons": ["还是不行"], "issues": [
            {"where": "src/a.py:10", "what": "空指针", "fix": "加判空",
             "severity": "major", "category": "correctness"}]}
        d1 = FR.annotate_defects(v1, gate="E1", round_no=1)
        d2 = FR.annotate_defects(v2, gate="E1", round_no=2)
        self.assertNotEqual(d1[0]["defect_id"], d2[0]["defect_id"])
        self.assertEqual(FR.feedback_fingerprint(v1, d1),
                         FR.feedback_fingerprint(v2, d2))

    def test_different_defect_different_fingerprint(self):
        from agent_stack.flow import feedback_render as FR
        a = [{"where": "a.py", "what": "x", "fix": "y", "category": "c"}]
        b = [{"where": "b.py", "what": "x", "fix": "y", "category": "c"}]
        self.assertNotEqual(FR.feedback_fingerprint({}, a),
                            FR.feedback_fingerprint({}, b))

    def test_anchor_unverified_defect_is_vague_not_must(self):
        from agent_stack.flow import feedback_render as FR
        verdict = {"issues": [
            {"where": "src/ghost.py:99", "what": "编造", "fix": "改它",
             "anchor_unverified": True}]}
        defects = FR.annotate_defects(verdict, gate="E1", round_no=1)
        must, vague = FR.split_defects(defects)
        self.assertEqual(must, [])
        self.assertEqual(len(vague), 1)
        text = FR.render_feedback(verdict, defects=defects)
        self.assertIn("待补证", text)
        self.assertIn("疑似编造位置", text)

    def test_verification_feedback_merges_not_overwrites(self):
        from agent_stack.flow.quad_runner_waves import (
            _write_verification_feedback)
        with tempfile.TemporaryDirectory() as td:
            node = Path(td)
            fb = node / "task_feedback"
            fb.mkdir(parents=True)
            (fb / "executor-t1.json").write_text(json.dumps({
                "kind": "checker_rework", "feedback": "必修缺陷 X",
                "attempt_level": 2, "fresh_session": True,
                "defect_ids": ["E1-r1-1-abcdef01"]}), encoding="utf-8")
            _write_verification_feedback(
                node, "executor",
                [{"task_id": "t1", "status": "needs_review"}],
                {"t1": {"verify": "✗ pytest rc=1 AssertionError"}})
            data = json.loads((fb / "executor-t1.json").read_text(
                encoding="utf-8"))
            self.assertEqual(data["attempt_level"], 2)
            self.assertTrue(data["fresh_session"])
            self.assertEqual(data["defect_ids"], ["E1-r1-1-abcdef01"])
            self.assertIn("必修缺陷 X", data["feedback"])
            self.assertIn("客观验收失败证据", data["feedback"])
            self.assertIn("AssertionError", data["feedback"])

    def test_decision_gate_default_on_and_question_roundtrip(self):
        from agent_stack.flow import decision_gate as DG
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_STACK_DECISION_GATE", None)
            self.assertTrue(DG.wiring_enabled())
        with mock.patch.dict(os.environ,
                             {"AGENT_STACK_DECISION_GATE": "off"}):
            self.assertFalse(DG.wiring_enabled())
        with tempfile.TemporaryDirectory() as td:
            life = Path(td)
            created = DG.gate_from_question(
                "用哪个数据库？", topic="t", unit_id="root",
                task_id="t1", asked_by="executor", life=life)
            gate = created["gate"]
            self.assertEqual(gate["kind"], "question")
            again = DG.gate_from_question(
                "用哪个数据库？", topic="t", unit_id="root",
                task_id="t1", asked_by="executor", life=life)
            self.assertEqual(again["result"], "already")
            ok, gates = DG.can_advance(topic="t", unit_id="root",
                                       life=life)
            self.assertFalse(ok)
            DG.resolve_gate(gate["gate_id"], "provided", by="human",
                            note="用 SQLite", life=life)
            answers = DG.resolved_answers(topic="t", unit_id="root",
                                          life=life)
            self.assertEqual(len(answers), 1)
            self.assertEqual(answers[0]["note"], "用 SQLite")
            self.assertEqual(answers[0]["option"], "provided")

    def test_route_to_note_promises_scout(self):
        from agent_stack.flow import feedback_render as FR
        route, valid, note = FR.route_note({"route_to": "explorer"})
        self.assertTrue(valid)
        self.assertIn("先遣侦察", note)

    def test_child_context_drops_layer_local_keys(self):
        from agent_stack.store.quad_children import (
            _LAYER_LOCAL_CONTEXT_KEYS)
        for key in ("sibling_contracts", "export_promises",
                    "child_deliverables", "partial_delivery",
                    "parent_brief", "child_contract"):
            self.assertIn(key, _LAYER_LOCAL_CONTEXT_KEYS)
        self.assertNotIn("root_goal", _LAYER_LOCAL_CONTEXT_KEYS)
        self.assertNotIn("human_directives", _LAYER_LOCAL_CONTEXT_KEYS)

    def test_dependency_contract_carries_provider_semantics(self):
        from agent_stack.flow.quad_contracts import build_bundle
        children = [
            {"name": "api", "goal": "做接口", "deliverable": "api.py",
             "interface": "GET /x", "acceptance": "200",
             "write_set": ["api.py"]},
            {"name": "ui", "goal": "做页面", "depends_on": ["api"],
             "consume_exports": [{"from": "api", "key": "api-spec",
                                  "expected_port_sha256": "abc123"}]},
        ]
        bundle = build_bundle({}, children, [])
        dep = [c for c in bundle["contracts"]
               if c.get("kind") == "dependency"]
        self.assertEqual(len(dep), 1)
        self.assertEqual(dep[0]["provider_deliverable"], "api.py")
        self.assertEqual(dep[0]["provider_interface"], "GET /x")
        consume = bundle["consume_by_child"]["ui"][0]
        self.assertEqual(consume["expected_port_sha256"], "abc123")

    def test_minor_defect_not_must_and_rulings_rendered(self):
        from agent_stack.flow import feedback_render as FR
        verdict = {"issues": [
            {"where": "a.py:1", "what": "命名", "fix": "改名",
             "severity": "minor"}],
            "rebuttal_rulings": [
                {"defect_id": "E1-r1-1-aaaa1111", "ruling": "upheld",
                 "reason": "证据不成立"}]}
        defects = FR.annotate_defects(verdict, gate="E1", round_no=1)
        must, vague = FR.split_defects(defects)
        self.assertEqual(must, [])
        text = FR.render_feedback(verdict, defects=defects)
        self.assertIn("申辩裁决", text)
        self.assertIn("证据不成立", text)
        self.assertIn("不要重复申辩", text)

    def test_convergence_metrics_counts(self):
        from agent_stack.flow.quad_runner_check import (
            _convergence_metrics)
        prior = [{"where": "a.py", "what": "x", "fix": "y"},
                 {"where": "b.py", "what": "x", "fix": "y"}]
        verdict = {"issues": [
            {"where": "a.py", "what": "x", "fix": "y"},
            {"where": "c.py", "what": "x", "fix": "y"}]}
        m = _convergence_metrics(prior, verdict)
        self.assertEqual(m, {"prior": 2, "fixed": 1,
                             "persistent": 1, "new": 1})

    def test_compact_context_structured_shrink_keeps_risks(self):
        unit = _unit(inherit_context={
            "parent_brief": {
                "summary": "长" * 3000,
                "risks": ["风险一"],
                "open_questions": ["未决一"],
                "decisions": ["决策一"],
                "files": [{"path": f"f{i}.py"} for i in range(50)],
            },
            "human_directives": "必须保留",
        })
        text = PP.compact_context(unit, field_limit=1200,
                                  total_limit=4000)
        data = json.loads(text)  # 必须是合法 JSON，不是截断字符串
        brief = data["parent_brief"]
        self.assertIsInstance(brief, dict)
        self.assertEqual(brief["risks"], ["风险一"])
        self.assertEqual(brief["open_questions"], ["未决一"])
        self.assertEqual(data["human_directives"], "必须保留")
        # 优先级顺序：human_directives 在 parent_brief 之后按表序，
        # 且输出不被字母序打乱（root/parent 优先键在前）
        self.assertLess(text.index("parent_brief"),
                        text.index("human_directives"))

    def test_compact_context_skips_oversized_keeps_small(self):
        unit = _unit(inherit_context={
            "parent_brief": {"summary": "长" * 5000},
            "decision_answers": [{"gate_id": "g1", "note": "答案"}],
        })
        text = PP.compact_context(unit, field_limit=6000,
                                  total_limit=900)
        data = json.loads(text)
        self.assertIn("decision_answers", data)

    def test_manager_finding_passthrough_fields(self):
        from agent_stack.agents.manager import FLOW_SCHEMA, to_findings
        self.assertIn("alternatives", FLOW_SCHEMA)
        self.assertIn("touched_paths", FLOW_SCHEMA)
        report = {"proposals": [{
            "problem": "p", "evidence": ["e"], "proposal": "做",
            "expected_benefit": "好", "risks": ["r"],
            "alternatives": ["备选"], "touched_paths": ["a.py"],
            "effort": "large", "new_dimensions": ["新维度"]}]}
        findings = to_findings(report, author="manager")
        self.assertEqual(findings[0].alternatives, ["备选"])
        self.assertEqual(findings[0].touched_paths, ["a.py"])
        self.assertEqual(findings[0].effort, "large")
        self.assertEqual(findings[0].new_dimensions, ["新维度"])

    def test_dead_proposal_contracts_removed(self):
        import agent_stack.contracts as C
        self.assertFalse(hasattr(C, "Proposal"))
        self.assertFalse(hasattr(C, "Integration"))
        self.assertTrue(hasattr(C, "Finding"))

    def test_shrink_list_fair_share_keeps_all_children(self):
        unit = _unit(inherit_context={"child_deliverables": [
            {"goal": "frontend", "summary": "长" * 2000},
            {"goal": "backend", "summary": "长" * 2000},
        ]})
        text = PP.compact_context(unit, field_limit=1200,
                                  total_limit=4000)
        data = json.loads(text)
        goals = [c.get("goal") for c in data["child_deliverables"]
                 if isinstance(c, dict)]
        self.assertEqual(goals, ["frontend", "backend"])

    def test_verify_excerpt_keeps_head_and_tail(self):
        from agent_stack.flow.workspace import _verify_excerpt
        body = "HEAD-MARKER\n" + ("x" * 5000) + "\nTAIL file.py:42 Error"
        out = _verify_excerpt(body, limit=2000)
        self.assertIn("HEAD-MARKER", out)
        self.assertIn("TAIL file.py:42", out)
        self.assertIn("中间省略", out)
        self.assertLessEqual(len(out), 2100)


class ReviewMaterialCompactionTests(unittest.TestCase):
    def test_compact_plan_keeps_all_tasks_and_verify_commands(self):
        tasks = []
        for i in range(1, 7):
            tasks.append({
                "id": f"t{i}", "kind": "executor", "purpose": "build",
                "title": f"任务 {i}", "goal": f"目标 {i} " + "细节" * 80,
                "deliverable": f"art{i}.txt",
                "write_set": [f"art{i}.txt"], "depends_on": [],
                "verify_commands": [
                    f"python3 -c \"assert open('art{i}.txt').read()\"",
                    f"test -s art{i}.txt -- LONG-{i}-" + "x" * 280],
                "rubric": [f"验收点 {i}-{j} " + "r" * 60 for j in range(6)],
                "shared_context": "共享约定 " * 60,
            })
        plan = {"execution_mode": "full", "tasks": tasks,
                "unknowns": [{"id": f"u{i}", "question": "未知" * 80}
                             for i in range(8)]}
        text = PP.compact_plan_json(plan, 9800)
        self.assertLessEqual(len(text), 9800)
        data = json.loads(text)
        self.assertEqual([t["id"] for t in data["tasks"]],
                         [f"t{i}" for i in range(1, 7)])
        for t in data["tasks"]:
            self.assertEqual(len(t["verify_commands"]), 2, t["id"])
            self.assertTrue(t["rubric"], t["id"])
            self.assertIn("goal", t)
            self.assertIn("deliverable", t)

    def test_compact_plan_keeps_restate_but_caps_fields(self):
        plan = {"restate": {"goal": "目标复述 " * 100, "success": "成功判据 " * 100,
                            "gaps": ["缺口" * 50, "缺口二" * 30, "缺口三"]},
                "tasks": []}
        text = PP.compact_plan_json(plan, 2000)
        data = json.loads(text)
        self.assertIn("restate", data)
        self.assertLessEqual(len(data["restate"]["goal"]), 240)
        self.assertLessEqual(len(data["restate"]["success"]), 240)
        self.assertEqual(len(data["restate"]["gaps"]), 3)

    def test_compact_document_keeps_limits_section(self):
        report = ("# 报告\n\n## 结论\n" + "结论内容\n" * 400
                  + "\n## 交付物\n" + "- f\n" * 500
                  + "\n## 验证\n" + "ok\n" * 500
                  + "\n## 限制\n- LIMIT-MARKER 未完成项一条\n")
        out = PP.compact_document(report, 1800,
                                  priority_headings=("结论", "限制"))
        self.assertLessEqual(len(out), 1800)
        self.assertIn("LIMIT-MARKER", out)
        self.assertIn("目录", out)
        self.assertIn("限制", out)

    def test_compact_evidence_shallow_manifest_and_verify_survive(self):
        video = {"path": "out.mp4", "bytes": 1000, "sha256": "a" * 64}
        nested = [{"path": f"scripts/render/vendor/p{i}/x.py",
                   "bytes": 10, "sha256": "b" * 64} for i in range(300)]
        evidence = {
            "scope": {"task_count": 1},
            "manifest": [*nested, video],
            "task_runs": {"t1": {
                "status": "completed", "verify_ok": True,
                "verify": "VERIFY-EVIDENCE " + "v" * 400,
                "output": "o" * 500}},
            "phase2": "p" * 3000,
        }
        text = PP.compact_evidence_text(
            json.dumps(evidence), limit=2200, phase2_limit=600,
            task_verify_limit=400, task_output_limit=200)
        self.assertLessEqual(len(text), 2200)
        data = json.loads(text)
        paths = [x.get("path") for x in data["manifest"]]
        self.assertIn("out.mp4", paths)
        self.assertTrue(paths[0] == "out.mp4", paths)
        verify = data["task_runs"]["t1"]["verify"]
        self.assertIn("VERIFY-EVIDENCE", verify)
        self.assertEqual(data.get("manifest_total"), 301)

    def test_compact_json_never_returns_invalid_json(self):
        value = {"tasks": [{"id": f"t{i}", "goal": "长" * 500,
                            "verify_commands": ["cmd " + "x" * 300]}
                           for i in range(5)]}
        text = PP.compact_json(value, 500)
        parsed = json.loads(text)
        self.assertIsInstance(parsed, dict)


class AnchorRetryAndPriorDefectQuoteTests(unittest.TestCase):
    @staticmethod
    def _ctx(checker):
        events = []
        ctx = SimpleNamespace(
            checker=checker,
            store=SimpleNamespace(
                append_event=lambda uid, ev: events.append((uid, ev))))
        return ctx, events

    def test_anchor_retry_asks_for_reanchor_and_returns_retry(self):
        calls = []

        def checker(material, **kw):
            calls.append(material)
            return {"verdict": "revise", "defects": [
                {"where": "src/app.py:12", "what": "真实问题", "fix": "改"}]}

        ctx, events = self._ctx(checker)
        u = SimpleNamespace(unit_id="root")
        verdict = {"verdict": "revise", "defects": [
            {"where": "src/ghost.py:99", "what": "编造", "fix": "改"}]}
        from agent_stack.flow import quad_runner_check as CQ
        out, retried = CQ._anchor_retry_once(
            ctx, u, "E1", "材料：src/app.py:12 通过", "", {}, verdict)
        self.assertTrue(retried)
        self.assertEqual(len(calls), 1)
        self.assertIn("锚点复核", calls[0])
        self.assertEqual(out["defects"][0]["where"], "src/app.py:12")
        self.assertTrue(out["anchor_retry"]["recovered"])
        self.assertTrue(any(ev.get("event") == "unit.rework.defect_anchor_retry"
                            for _uid, ev in events))

    def test_anchor_retry_skipped_for_f1_and_all_anchored(self):
        calls = []
        ctx, _events = self._ctx(
            lambda material, **kw: calls.append(material) or {})
        u = SimpleNamespace(unit_id="root")
        from agent_stack.flow import quad_runner_check as CQ
        verdict = {"verdict": "revise", "defects": [
            {"where": "src/ghost.py:99", "what": "x", "fix": "y"}]}
        out, retried = CQ._anchor_retry_once(ctx, u, "F1", "材料", "", {}, verdict)
        self.assertFalse(retried)
        self.assertIs(out, verdict)
        self.assertEqual(calls, [])
        ok = {"verdict": "pass", "reasons": []}
        out2, retried2 = CQ._anchor_retry_once(ctx, u, "E1", "材料", "", {}, ok)
        self.assertFalse(retried2)
        self.assertIs(out2, ok)
        self.assertEqual(calls, [])

    def test_prior_defect_section_is_quote_only(self):
        from agent_stack.flow import quad_runner_check as CQ
        u = SimpleNamespace(
            checks={"E1": {"issues": [
                {"where": "a.py:12", "what": "缺少边界用例",
                 "fix": "补充断言", "severity": "blocker"}]}},
            rounds={"E1": 2})
        text, ann = CQ._prior_defects_section(u, "E1")
        self.assertEqual(len(ann), 1)
        self.assertIn("原始记录", text)
        self.assertIn("a.py:12", text)
        self.assertIn("缺少边界用例", text)
        self.assertNotIn("修复要求", text)
        self.assertNotIn("补充断言", text)
        self.assertNotIn("blocker", text)
        self.assertIn("withdrawn", text)


class VerifyAuthorityTests(unittest.TestCase):
    """验收命令引用被本任务修改的测试/判据文件：软信号进检查材料。"""

    def test_judgment_path_classification(self):
        from agent_stack.ops import checker as C
        for rel in ("tests/unit/test_x.py", "./pkg/test_a.py",
                    "src/foo_test.py", "conftest.py", "pytest.ini",
                    "web/app.test.tsx", "web/a.spec.js"):
            self.assertTrue(C.is_judgment_path(rel), rel)
        for rel in ("src/app.py", "docs/guide.md", "testdata/sample.txt"):
            self.assertFalse(C.is_judgment_path(rel), rel)

    def test_verify_edits_own_tests_marks_only_referenced_test_files(self):
        from agent_stack.ops import checker as C
        cmds = ["python3 -m pytest -q tests/unit/test_x.py",
                "python3 -m py_compile src/app.py"]
        changed = ["tests/unit/test_x.py", "src/app.py", "tests/unit/test_other.py"]
        self.assertEqual(C.verify_edits_own_tests(cmds, changed),
                         ["tests/unit/test_x.py"])
        self.assertEqual(C.verify_edits_own_tests(cmds, ["src/app.py"]), [])
        self.assertEqual(C.verify_edits_own_tests([], changed), [])
        plain = C.describe_evidence(cmds)
        self.assertNotIn("被本任务修改", plain)
        flagged = C.describe_evidence(cmds, changed_files=changed)
        self.assertIn("判据/测试文件被本任务修改", flagged)
        self.assertIn("tests/unit/test_x.py", flagged)
        self.assertIn("独立性存疑", flagged)

    def test_verify_output_surfaces_self_modified_test_signal(self):
        from agent_stack.flow import quad_verify_view as QVV
        spec = {"id": "t1", "kind": "executor",
                "verify_commands": ["python3 -m pytest -q tests/test_a.py"]}
        row = {"task_id": "t1", "kind": "executor", "status": "completed",
               "verify_ok": True, "committed": True,
               "verify": "passed", "changed_files": ["tests/test_a.py"]}
        text = QVV._verify_output([row], [spec])
        self.assertIn("判据/测试文件被本任务修改", text)
        self.assertIn("tests/test_a.py", text)
        row2 = {**row, "changed_files": ["src/app.py"]}
        text2 = QVV._verify_output([row2], [spec])
        self.assertNotIn("判据/测试文件被本任务修改", text2)


if __name__ == "__main__":
    unittest.main()