#!/usr/bin/env python3
"""动态委派：拆分经济学、契约校验、执行期 spawn 与父级恢复整合。"""
from __future__ import annotations

import json
import re
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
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



def _prompt_with_pack(prompt: str) -> str:
    """文件模式下把短提示词指向的 TASK.md 一起读出来（内联模式原样返回）。"""
    m = re.search(r"：([^\n]+?TASK\.md)", prompt)
    if m:
        path = Path(m.group(1))
        if path.is_file():
            return prompt + "\n" + path.read_text(encoding="utf-8")
    return prompt


class DelegationPolicyTests(unittest.TestCase):
    def test_solo_is_default_when_coupling_is_high(self):
        from agent_stack.flow.quad_delegation import assess
        decision = assess({
            "independent_slices": 0.9, "coupling": 0.9,
            "shared_state": 0.9, "interface_clarity": 0.2,
        })
        self.assertEqual(decision.shape, "solo")
        self.assertEqual(decision.execution_mode, "direct")

    def test_fanout_requires_independence_and_clear_interface(self):
        from agent_stack.flow.quad_delegation import assess
        decision = assess({
            "independent_slices": 0.9, "coupling": 0.1,
            "shared_state": 0.1, "interface_clarity": 0.9,
            "context_load": 0.5, "verifiability": 0.9,
        })
        self.assertEqual(decision.shape, "fanout")
        self.assertGreater(decision.net_value, 0)
        self.assertEqual(decision.verification, "objective")

    def test_pipeline_requires_net_above_threshold(self):
        from agent_stack.flow.quad_delegation import assess
        # 净收益为负：即使切片存在且强耦合，也不应接受 pipeline（solo 默认）
        blocked = assess({
            "independent_slices": 0.5, "coupling": 0.62,
            "shared_state": 0.5, "interface_clarity": 0.65,
            "budget_pressure": 0.5, "context_load": 0.1,
            "uncertainty": 0.1, "latency_pressure": 0.0, "risk": 0.1,
        })
        self.assertLess(blocked.net_value, 0.02)
        self.assertEqual(blocked.shape, "solo")
        # 净收益过门槛：仍可选 pipeline（合法串行交接）
        allowed = assess({
            "independent_slices": 1.0, "coupling": 0.6,
            "shared_state": 0.2, "interface_clarity": 0.7,
            "budget_pressure": 0.0, "context_load": 1.0,
            "uncertainty": 1.0, "latency_pressure": 1.0, "risk": 1.0,
        })
        self.assertGreater(allowed.net_value, 0.02)
        self.assertEqual(allowed.shape, "pipeline")

    def test_tournament_requires_isolatable_candidates(self):
        from agent_stack.flow.quad_delegation import assess
        coupled = assess({
            "risk": 0.95, "verifiability": 0.2,
            "interface_clarity": 0.2, "coupling": 0.9,
            "shared_state": 0.9, "independent_slices": 0.1,
            "budget_pressure": 0.2,
        })
        self.assertEqual(coupled.shape, "solo")

        isolated = assess({
            "risk": 0.95, "verifiability": 0.2,
            "interface_clarity": 0.2, "coupling": 0.2,
            "shared_state": 0.2, "independent_slices": 0.1,
            "budget_pressure": 0.2,
        })
        self.assertLessEqual(isolated.net_value, 0.02)
        self.assertNotEqual(isolated.shape, "tournament")

        worthwhile = assess({
            "risk": 0.95, "verifiability": 0.2,
            "interface_clarity": 0.4, "coupling": 0.1,
            "shared_state": 0.1, "independent_slices": 0.4,
            "context_load": 0.8, "uncertainty": 0.7,
            "latency_pressure": 0.8, "budget_pressure": 0.1,
        })
        self.assertGreater(worthwhile.net_value, 0.02)
        self.assertEqual(worthwhile.shape, "tournament")

    def test_static_split_economics_gate_requires_net_value(self):
        from types import SimpleNamespace
        from agent_stack.flow.quad_runner_planning import (
            _economics_gate_problems,
        )

        uneconomic = SimpleNamespace(
            net_value=-0.2032, split_benefit=0.1288,
            coordination_cost=0.332, max_children=3, shape="fanout")
        problems = _economics_gate_problems(
            uneconomic, coupling=0.2, child_count=2, net_threshold=0.02,
            grounded_complete=True, has_dependency_edges=False)
        self.assertTrue(any("未超过门槛" in p for p in problems), problems)

        worthwhile = SimpleNamespace(
            net_value=0.08, split_benefit=0.5,
            coordination_cost=0.42, max_children=3, shape="fanout")
        self.assertEqual(_economics_gate_problems(
            worthwhile, coupling=0.2, child_count=2,
            net_threshold=0.02, grounded_complete=True,
            has_dependency_edges=False), [])

    def test_dynamic_delegation_uses_grounded_workspace_signals(self):
        from types import SimpleNamespace
        from unittest import mock
        from agent_stack.flow import quad_delegation_flow as QDF

        children = [{
            "name": name, "goal": f"完成 {name} 子目标", "kind": "build",
            "deliverable": f"{name}.py", "acceptance": f"{name} 测试通过",
            "interface": "实现指定模块接口",
            "independence": "文件写集独立，可单独验证",
            "write_set": [f"{name}.py"], "budget_share": 0.3,
        } for name in ("alpha", "beta")]
        request = {
            "reason": "高风险方案需要并行比较不同实现",
            "parent_retains": "整合并运行最终验收",
            "signals": {
                "risk": 0.95, "verifiability": 0.2,
                "independent_slices": 1.0, "coupling": 0.0,
                "shared_state": 0.0, "interface_clarity": 0.9,
            },
            "children": children,
        }
        output = "DELEGATION_JSON: " + json.dumps(request, ensure_ascii=False)
        ctx = SimpleNamespace(topic="topic")
        grounded = {
            "coupling": 0.95, "shared_state": 0.9,
            "interface_clarity": 0.3, "independent_slices": 0.1,
            "_evidence": {"import_edges": 8},
        }
        with mock.patch(
                "agent_stack.flow.planner_evidence.grounded_signals",
                return_value=grounded.copy()), mock.patch(
                "agent_stack.flow.workspace.topic_workspace",
                return_value=Path(".")):
            requests, problems = QDF._collect_delegation_requests(
                ctx, [{"id": "build", "kind": "executor"}],
                {"build": {"output": output}}, "完成产品")

        self.assertEqual(requests, [])
        self.assertTrue(any("工作形状不支持拆分" in p for p in problems), problems)

    def test_guidance_text_carries_calibrated_effort_scaling(self):
        from unittest import mock
        from agent_stack.flow import quad_delegation as QDL
        with mock.patch("agent_stack.flow.calibration.current",
                        return_value={"delegation_net_threshold": 0.05,
                                      "fanout_min_slices": 0.70}):
            text = QDL.guidance_text()
        self.assertIn("经验规模", text)
        self.assertIn("0.70", text)
        self.assertIn("0.05", text)
        self.assertIn("solo", text)
        with mock.patch("agent_stack.flow.calibration.current",
                        side_effect=RuntimeError("boom")):
            text2 = QDL.guidance_text()
        self.assertIn("0.65", text2)
        self.assertIn("0.02", text2)

    def test_role_only_and_parent_restatement_are_rejected(self):
        from agent_stack.flow.quad_delegation import validate_children
        problems = validate_children([{
            "name": "checker", "goal": "完成整个复杂系统交付",
            "kind": "checker", "deliverable": "审查意见",
            "acceptance": "审查通过", "interface": "输入产物输出意见",
            "independence": "只读审查不改代码",
        }], parent_goal="完成整个复杂系统交付")
        self.assertTrue(any("角色" in x for x in problems), problems)
        self.assertTrue(any("复述父目标" in x for x in problems), problems)

    def test_parse_requires_explicit_contract(self):
        from agent_stack.flow.quad_delegation import parse_delegation_request
        request, problems = parse_delegation_request("也许可以拆分一下")
        self.assertIsNone(request)
        self.assertEqual(problems, [])
        request, problems = parse_delegation_request(
            'DELEGATION_JSON: {"reason":"太短","children":[]}')
        self.assertIsNone(request)
        self.assertTrue(problems)

    def test_parse_rejects_restating_parent_goal(self):
        from agent_stack.flow.quad_delegation import parse_delegation_request
        payload = (
            'DELEGATION_JSON: {"reason":"把整个任务交给一个子单元处理",'
            '"parent_retains":"我负责最终整合验收",'
            '"children":[{"name":"all","goal":"完成整个复杂系统交付",'
            '"kind":"build","deliverable":"完整系统","acceptance":"测试通过",'
            '"interface":"输入需求输出系统","independence":"独立目录",'
            '"budget_share":0.5}]}')
        request, problems = parse_delegation_request(
            payload, parent_goal="完成整个复杂系统交付")
        self.assertIsNone(request)
        self.assertTrue(any("复述父目标" in x for x in problems), problems)

    def test_budget_share_reserves_parent_integration(self):
        from agent_stack.flow.quad_delegation import validate_children
        problems = validate_children([{
            "name": "big", "goal": "独立完成一个边界清楚的子系统模块",
            "kind": "build", "deliverable": "模块代码",
            "acceptance": "模块测试通过", "interface": "输入规格输出模块",
            "independence": "写集独立不改父级产物", "budget_share": 0.9,
        }], parent_goal="完成整个产品")
        self.assertTrue(any("15%" in x for x in problems), problems)

    def test_typed_handoff_and_spec_preserve_semantics(self):
        from agent_stack.contracts.unit_spec import normalize_spec
        from agent_stack.flow.quad_handoff import build_handoff
        handoff = build_handoff(
            "## 结论\n### 决策\n- 采用接口 A\n### 假设\n- 上游稳定\n"
            "## 交付物\n- a.md\n## 验证\n- test 通过\n"
            "## 限制\n### 风险\n- 限流未知\n### 未决问题\n- 是否需要缓存",
            manifest=[{"path": "a.md", "sha256": "a" * 64, "bytes": 3}],
            task_runs={"build": {"status": "completed", "verify": "ok"}})
        self.assertEqual(handoff["decisions"], ["采用接口 A"])
        self.assertEqual(handoff["assumptions"], ["上游稳定"])
        self.assertEqual(handoff["risks"], ["限流未知"])
        self.assertEqual(handoff["open_questions"], ["是否需要缓存"])
        self.assertTrue(handoff["complete"])
        spec = normalize_spec({"child_contract": {
            "kind": "build", "deliverable": "a.md", "acceptance": "测试通过",
            "interface": "规格到文件", "independence": "写集独立"},
            "budget_share": 0.3}, goal="构建 A")
        self.assertEqual(spec["schema"], "unit_spec_v1")
        self.assertEqual(spec["budget_share"], 0.3)

    def test_spec_ports_handoff_bad_bytes_and_ready_direction(self):
        from types import SimpleNamespace
        from agent_stack.contracts.unit import QuadUnit
        from agent_stack.contracts.unit_spec import normalize_spec
        from agent_stack.flow.quad_handoff import build_handoff
        from agent_stack.flow.quad_runner import _ready_priority
        spec = normalize_spec({"ports": {"inputs": ["spec.md"],
                                         "outputs": ["api.md"]}})
        self.assertEqual(spec["ports"]["outputs"][0]["name"], "api.md")
        handoff = build_handoff(
            "## 结论\n- done", manifest=[{"path": "a", "bytes": "bad"}])
        self.assertEqual(handoff["deliverables"][0]["bytes"], 0)
        root = QuadUnit("root", "t", None, "root", phase="WAITING_CHILDREN",
                        children_ids=["leaf"], created_seq=1)
        leaf = QuadUnit("leaf", "t", "root", "leaf", phase="EXECUTING",
                        created_seq=2)
        ctx = SimpleNamespace(store=SimpleNamespace(
            list=lambda: [root, leaf]))
        ordered = _ready_priority(ctx, [root, leaf])
        self.assertEqual([u.unit_id for u in ordered], ["leaf", "root"])

    def test_direct_rubric_only_is_promoted_to_standard(self):
        from agent_stack.flow.unit_tasks import normalize_execution_mode
        tasks = [{"id": "doc", "kind": "executor", "verify_commands": [],
                  "rubric": ["结论有证据"]}]
        self.assertEqual(
            normalize_execution_mode({"execution_mode": "direct"}, tasks),
            "standard")
        tasks[0]["verify_commands"] = [_exists_cmd('report.md')]
        self.assertEqual(
            normalize_execution_mode({"execution_mode": "direct"}, tasks),
            "direct")


class DynamicDelegationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="quad-delegation-test-")
        cls.home = Path(cls.tmp.name)
        cls.saved = {k: os.environ.get(k) for k in (
            "AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_WORKTREES", "AGENT_STACK_TEST")}
        os.environ["AGENT_STACK_HOME"] = str(cls.home)
        os.environ["AGENT_STACK_TOPICS"] = str(cls.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(cls.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(cls.home / "worktrees")
        os.environ["AGENT_STACK_TEST"] = "1"

    @classmethod
    def tearDownClass(cls):
        for key, value in cls.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def test_executor_delegates_then_parent_resumes_and_integrates(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for

        store = TopicStore()
        name = "dynamic-delegation"
        goal = "build root deliverable"
        store.create(name, goal, tag_for("human"))
        store.ensure_workspace(name)
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root")
        QuadStore(store, name).init_root("root", goal, {"root_goal": goal})

        def llm(prompt, *, kind="", **kw):
            if kind == "macro":
                return {"subdivide": False, "reason": "leaf", "children": []}
            self.assertEqual(kind, "plan")
            if "核实外部 API" in prompt:
                return {"execution_mode": "direct", "mode": "executing",
                        "tasks": [{
                            "id": "api", "kind": "executor",
                            "purpose": "deliver",
                            "goal": "核实外部 API 的限流与错误语义",
                            "deliverable": "api.md",
                            "write_set": ["api.md"],
                            "verify_commands": [_exists_cmd('api.md')],
                        }]}
            return {"execution_mode": "direct", "mode": "executing",
                    "tasks": [{
                        "id": "build", "kind": "executor", "purpose": "build",
                        "goal": goal, "deliverable": "root.txt",
                        "write_set": ["root.txt"],
                        "verify_commands": [_exists_cmd('root.txt')],
                    }]}

        root_calls = []
        delegation = {
            "reason": "外部 API 语义可独立只读核实，并行隔离收益大于协调成本",
            "parent_retains": "整合 API 证据并完成 root.txt 最终交付",
            "signals": {
                "independent_slices": 0.8, "coupling": 0.2,
                "shared_state": 0.2, "interface_clarity": 0.8,
                "context_load": 0.6, "uncertainty": 0.4,
                "verifiability": 0.8, "risk": 0.4,
            },
            "children": [{
                "name": "api-evidence",
                "goal": "核实外部 API 的限流与错误语义",
                "kind": "discover", "deliverable": "api.md 证据表",
                "acceptance": "每项结论可由 api.md 复核",
                "interface": "输入 API 问题，输出 api.md",
                "independence": "只读核实，不修改 root 共享产物",
                "budget_share": 0.3,
            }],
        }

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            self.assertEqual(role, "executor")
            if "本任务：核实外部 API" in prompt:
                (cwd / "api.md").write_text("rate limit evidence\n",
                                            encoding="utf-8")
                return 0, "DONE"
            root_calls.append(prompt)
            if len(root_calls) == 1:
                (cwd / "root.txt").write_text("partial\n", encoding="utf-8")
                return 0, "DELEGATION_JSON: " + json.dumps(
                    delegation, ensure_ascii=False)
            self.assertIn("child_deliverables", _prompt_with_pack(prompt))
            (cwd / "root.txt").write_text("final with api evidence\n",
                                          encoding="utf-8")
            return 0, "DONE"

        def checker(material, **kw):
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = QuadContext(store, name, "root", llm, session, checker,
                          max_check_rounds=2, max_units=10, max_depth=3)
        result = run_once(name, topics=store, ctx=ctx, max_steps=40)
        events = store.dir(name) / "nodes" / "root" / "events.jsonl"
        self.assertEqual(result["outcome"], "COMPLETED",
                         (result, events.read_text(encoding="utf-8") if events.exists() else ""))
        quad = QuadStore(store, name)
        root = quad.load("root")
        self.assertEqual(len(root.children_ids), 1)
        child = quad.load(root.children_ids[0])
        self.assertEqual(child.phase, "COMPLETED")
        self.assertEqual(root.inherit_context.get("delegation_waves"), 1)
        self.assertEqual(len(root_calls), 2)

    def test_create_children_append_keeps_existing_subtree(self):
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for

        store = TopicStore()
        name = "append-children"
        store.create(name, "root", tag_for("human"))
        store.ensure_workspace(name)
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root")
        quad = QuadStore(store, name)
        quad.init_root("root", "root", {"root_goal": "root"})
        first = quad.create_children(
            "root", [{"name": "a", "goal": "first child"}])
        second = quad.create_children(
            "root", [{"name": "b", "goal": "second child"}], append=True)
        root = quad.load("root")
        self.assertEqual(root.children_ids,
                         [first[0].unit_id, second[0].unit_id])

    def _make_topic(self, name, goal):
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        store.create(name, goal, tag_for("human"))
        store.ensure_workspace(name)
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root")
        QuadStore(store, name).init_root("root", goal, {"root_goal": goal})
        return store

    def test_exploration_evidence_replans_executor(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        from agent_stack.store.quad import QuadStore
        name, goal = "exploration-replan", "build researched deliverable"
        store = self._make_topic(name, goal)

        def llm(prompt, *, kind="", **kw):
            if "EXPLORATION_REPLAN" in prompt:
                return {"action": "revise",
                        "reason": "探索证明旧接口不可用，必须改写新文件",
                        "tasks": [{
                            "id": "build-new", "kind": "executor",
                            "purpose": "build", "goal": "build new deliverable",
                            "deliverable": "new.txt", "write_set": ["new.txt"],
                            "verify_commands": [_exists_cmd('new.txt')],
                            "rubric": [], "depends_on": ["probe"],
                            "parallel": True}]}
            if kind == "macro":
                return {"subdivide": False, "reason": "leaf", "children": []}
            return {"execution_mode": "standard", "mode": "executing",
                    "unknowns": [{"id": "u1", "area": "environment",
                                  "question": "接口是否可用",
                                  "resolved_by": "probe"}],
                    "tasks": [
                        {"id": "probe", "kind": "explorer",
                         "purpose": "discover", "goal": "probe interface",
                         "deliverable": "research.md",
                         "write_set": ["research.md"],
                         "verify_commands": [], "rubric": ["证据可复核"],
                         "depends_on": [], "parallel": True},
                        {"id": "build-old", "kind": "executor",
                         "purpose": "build", "goal": "build old deliverable",
                         "deliverable": "old.txt", "write_set": ["old.txt"],
                         "verify_commands": [_exists_cmd('old.txt')],
                         "rubric": [], "depends_on": ["probe"],
                         "parallel": True}]}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                (cwd / "research.md").write_text("old API removed\n", encoding="utf-8")
                return 0, "PLAN_CHANGE: old API removed"
            if role == "assembler":
                (cwd / "report.md").write_text(
                    "## 结论\n### 决策\n- 改用新接口\n## 交付物\n- research.md\n"
                    "## 验证\n- 证据已核对\n## 限制\n### 风险\n- 无\n",
                    encoding="utf-8")
                return 0, "DONE"
            self.assertIn("build new deliverable", prompt)
            (cwd / "new.txt").write_text("new\n", encoding="utf-8")
            return 0, "DONE"

        ctx = QuadContext(store, name, "root", llm, session,
                          lambda *a, **kw: {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9},
                          max_check_rounds=2, max_units=10, max_depth=3)
        result = run_once(name, topics=store, ctx=ctx, max_steps=50)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        workspace = store.dir(name) / "workspace"
        self.assertTrue((workspace / "new.txt").is_file())
        self.assertFalse((workspace / "old.txt").exists())
        root = QuadStore(store, name).load("root")
        self.assertEqual(root.inherit_context["exploration_replan"]["action"],
                         "revise")
        self.assertEqual(root.handoff["decisions"], ["改用新接口"])

    def test_exploration_replan_reads_plan_change_from_artifact(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        from agent_stack.store.quad import QuadStore
        name, goal = "exploration-file-replan", "build researched deliverable"
        store = self._make_topic(name, goal)

        def llm(prompt, *, kind="", **kw):
            if "EXPLORATION_REPLAN" in prompt:
                self.assertIn("research.md", prompt)
                return {"action": "revise",
                        "reason": "调查文档证明旧接口不可用",
                        "tasks": [{
                            "id": "build-new", "kind": "executor",
                            "purpose": "build", "goal": "build new deliverable",
                            "deliverable": "new.txt", "write_set": ["new.txt"],
                            "verify_commands": [_exists_cmd('new.txt')],
                            "rubric": [], "depends_on": ["probe"],
                            "parallel": True}]}
            if kind == "macro":
                return {"subdivide": False, "reason": "leaf", "children": []}
            return {"execution_mode": "standard", "mode": "executing",
                    "tasks": [
                        {"id": "probe", "kind": "explorer",
                         "purpose": "discover", "goal": "probe interface",
                         "deliverable": "research.md",
                         "write_set": ["research.md"],
                         "verify_commands": [], "rubric": ["证据可复核"],
                         "depends_on": [], "parallel": True},
                        {"id": "build-old", "kind": "executor",
                         "purpose": "build", "goal": "build old deliverable",
                         "deliverable": "old.txt", "write_set": ["old.txt"],
                         "verify_commands": [_exists_cmd('old.txt')],
                         "rubric": [], "depends_on": ["probe"],
                         "parallel": True}]}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                (cwd / "research.md").write_text(
                    "# 调查\n" + "证据\n" * 2000 + "PLAN_CHANGE: 旧接口已移除\n",
                    encoding="utf-8")
                return 0, "调查完成，详情见 research.md"
            if role == "assembler":
                (cwd / "report.md").write_text(
                    "## 结论\n- 调查完成\n## 交付物\n- research.md\n"
                    "## 验证\n- 已核对\n## 限制\n- 旧方案需调整\n",
                    encoding="utf-8")
                return 0, "DONE"
            self.assertIn("build new deliverable", prompt)
            (cwd / "new.txt").write_text("new\n", encoding="utf-8")
            return 0, "DONE"

        ctx = QuadContext(store, name, "root", llm, session,
                          lambda *a, **kw: {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9},
                          max_check_rounds=2, max_units=10, max_depth=3)
        result = run_once(name, topics=store, ctx=ctx, max_steps=50)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        workspace = store.dir(name) / "workspace"
        self.assertTrue((workspace / "new.txt").is_file())
        self.assertFalse((workspace / "old.txt").exists())
        root = QuadStore(store, name).load("root")
        self.assertEqual(root.inherit_context["exploration_replan"]["action"],
                         "revise")

    def test_failed_child_is_isolated_for_parent_decision(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        from agent_stack.store.quad import QuadStore
        name, goal = "partial-child-failure", "integrate two modules"
        store = self._make_topic(name, goal)
        children = [
            {"name": "good", "goal": "build good module", "kind": "build",
             "deliverable": "good.txt", "acceptance": "good.txt exists",
             "interface": "模块规格输入，输出 good.txt",
             "independence": "独立写 good.txt，不依赖 bad 模块",
             "write_set": ["good.txt"],
             "depends_on": []},
            {"name": "bad", "goal": "build bad module", "kind": "build",
             "deliverable": "bad.txt", "acceptance": "bad.txt exists",
             "interface": "模块规格输入，输出 bad.txt",
             "independence": "独立写 bad.txt，不依赖 good 模块",
             "write_set": ["bad.txt"],
             "depends_on": []},
        ]
        aspects = [
            {"id": "a1", "kind": "implementation", "question": "模块实现",
             "status": "covered_by_child", "owner": "good", "evidence": ""},
            {"id": "a2", "kind": "implementation", "question": "坏模块实现",
             "status": "covered_by_child", "owner": "bad", "evidence": ""},
            {"id": "a3", "kind": "situation", "question": "现状",
             "status": "resolved", "owner": "",
             "evidence": "父级探索报告 research.md 已确认两个模块边界"},
            {"id": "a4", "kind": "verification", "question": "验收",
             "status": "covered_by_parent", "owner": "",
             "evidence": "父级 E1/C3 检查子交付文件与集成报告"},
        ]

        def llm(prompt, *, kind="", **kw):
            if kind == "macro":
                if "目标：integrate two modules" in prompt:
                    return {"schema": "decomposition_v2", "subdivide": True,
                            "reason": "two independent modules",
                            "signals": {
                                "independent_slices": 0.95,
                                "coupling": 0.1,
                                "shared_state": 0.1,
                                "interface_clarity": 0.95,
                                "context_load": 0.8,
                                "uncertainty": 0.4,
                                "verifiability": 0.8,
                                "risk": 0.3,
                            },
                            "aspects": aspects, "children": children}
                return {"subdivide": False, "reason": "leaf", "children": []}
            if "retry bad module" in prompt:
                return {"execution_mode": "direct", "mode": "executing",
                        "tasks": [{"id": "bad-retry", "kind": "executor",
                                   "purpose": "build", "goal": "retry bad module",
                                   "deliverable": "bad.txt",
                                   "write_set": ["bad.txt"],
                                   "verify_commands": [_exists_cmd('bad.txt')]}]}
            if "build good module" in prompt:
                return {"execution_mode": "direct", "mode": "executing",
                        "tasks": [{"id": "good", "kind": "executor",
                                   "purpose": "build", "goal": "build good module",
                                   "deliverable": "good.txt",
                                   "write_set": ["good.txt"],
                                   "verify_commands": [_exists_cmd('good.txt')]}]}
            if "build bad module" in prompt:
                return {"execution_mode": "direct", "mode": "executing",
                        "tasks": [{"id": "bad", "kind": "executor",
                                   "purpose": "build", "goal": "build bad module",
                                   "deliverable": "bad.txt",
                                   "write_set": ["bad.txt"],
                                   "verify_commands": [_exists_cmd('missing.txt')]}]}
            return {"execution_mode": "standard", "mode": "executing",
                    "tasks": [{"id": "probe", "kind": "explorer",
                               "purpose": "discover", "goal": "probe modules",
                               "deliverable": "research.md",
                               "write_set": ["research.md"],
                               "verify_commands": [], "rubric": ["证据可复核"]}]}

        partial_calls = []
        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                (cwd / "research.md").write_text("two modules\n", encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text(
                    "## 结论\n- 已汇总\n## 交付物\n- research.md\n"
                    "## 验证\n- 已核对\n## 限制\n- 见部分交付\n",
                    encoding="utf-8")
            elif "本任务：retry bad module" in prompt:
                (cwd / "bad.txt").write_text("bad retry\n", encoding="utf-8")
            elif ("失败子单元" in _prompt_with_pack(prompt)
                    or '"partial_delivery":' in _prompt_with_pack(prompt)
                    or '"partial_delivery_resolved":' in _prompt_with_pack(prompt)):
                text = _prompt_with_pack(prompt)
                partial_calls.append(text)
                if len(partial_calls) == 1:
                    # 人话简报里的失败子单元行带完整 unit_id=…（委派替代要精确引用）。
                    failed_id = re.search(r"unit_id=([0-9a-f]{8,})", text).group(1)
                    return 0, "DELEGATION_JSON: " + json.dumps({
                        "reason": "失败模块可隔离换策略重试，收益大于协调成本",
                        "parent_retains": "整合 good 与 retry 结果并完成交付",
                        "signals": {"independent_slices": 0.8, "coupling": 0.2,
                                    "shared_state": 0.2, "interface_clarity": 0.8,
                                    "context_load": 0.5, "uncertainty": 0.3,
                                    "verifiability": 0.9, "risk": 0.3},
                        "children": [{
                            "name": "bad-retry", "goal": "retry bad module",
                            "kind": "build", "deliverable": "bad.txt",
                            "acceptance": "bad.txt exists and is non-empty",
                            "interface": "输入模块规格，输出 bad.txt",
                            "independence": "只写 bad.txt，不改 good 模块",
                            "budget_share": 0.3,
                            "replaces_unit_id": failed_id}]},
                        ensure_ascii=False)
                target = cwd / "reverse" / "root" / "integration.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("integrated good and retried bad\n",
                                  encoding="utf-8")
            elif "本任务：build good module" in prompt:
                (cwd / "good.txt").write_text("good\n", encoding="utf-8")
            elif "本任务：build bad module" in prompt:
                (cwd / "bad.txt").write_text("bad\n", encoding="utf-8")
            else:
                raise AssertionError(prompt[:500])
            return 0, "DONE"

        ctx = QuadContext(store, name, "root", llm, session,
                          lambda *a, **kw: {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9},
                          max_check_rounds=2, max_units=10, max_depth=3)
        result = run_once(name, topics=store, ctx=ctx, max_steps=80)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        quad = QuadStore(store, name)
        root = quad.load("root")
        phases = sorted(quad.load(x).phase for x in root.children_ids)
        self.assertEqual(phases, ["COMPLETED", "COMPLETED", "FAILED"])
        replaced = [quad.load(x) for x in root.children_ids
                    if quad.load(x).superseded_by]
        self.assertEqual(len(replaced), 1)
        self.assertNotIn("partial_delivery", root.inherit_context)
        self.assertEqual(
            len(root.inherit_context["partial_delivery_resolved"]["failed"]), 1)
        self.assertTrue((store.dir(name) / "workspace" / "good.txt").is_file())
        # 验绿才合入：只有 retry 的 bad.txt 进入共享主线。
        self.assertEqual(
            (store.dir(name) / "workspace" / "bad.txt").read_text(encoding="utf-8"),
            "bad retry\n")



class ControlFileChannelTests(unittest.TestCase):
    ENV_KEYS = ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
                "AGENT_STACK_LIFE_DIR", "AGENT_STACK_WORKTREES",
                "AGENT_STACK_TEST")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctrl-file-test-")
        self.home = Path(self.tmp.name)
        self.saved = {k: os.environ.get(k) for k in self.ENV_KEYS}
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_TOPICS"] = str(self.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(self.home / "worktrees")
        os.environ["AGENT_STACK_TEST"] = "1"

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _delegation_payload(self):
        children = [{
            "name": name, "goal": f"独立完成 {name} 子模块",
            "kind": "build", "deliverable": f"{name}.py",
            "acceptance": f"{name} 测试通过",
            "interface": "按接口交付指定模块",
            "independence": "写集独立，可单独验证",
            "write_set": [f"{name}.py"], "budget_share": 0.3,
        } for name in ("alpha", "beta")]
        return {
            "reason": "两个子模块边界清晰且可并行实现，收益大于协调成本",
            "parent_retains": "整合两个子模块并运行最终验收",
            "signals": {
                "independent_slices": 0.9, "coupling": 0.1,
                "shared_state": 0.1, "interface_clarity": 0.9,
                "context_load": 0.5, "uncertainty": 0.3,
                "verifiability": 0.8, "risk": 0.3,
            },
            "children": children,
        }

    def _grounded(self, *_args, **_kwargs):
        return {
            "independent_slices": 0.9, "coupling": 0.1,
            "shared_state": 0.1, "interface_clarity": 0.9,
            "_evidence": {"import_edges": 1},
        }

    def test_delegation_file_consumed_once_and_archived(self):
        from types import SimpleNamespace
        from unittest import mock
        from agent_stack.flow import quad_delegation as QDL
        from agent_stack.flow import quad_delegation_flow as QDF

        ws = self.home / "ws"
        req_path = QDL.delegation_request_path(ws)
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_text(
            json.dumps(self._delegation_payload(), ensure_ascii=False),
            encoding="utf-8")
        ctx = SimpleNamespace(topic="topic")
        tasks = [{"id": "build", "kind": "executor"}]
        runs = {"build": {"output": "已提交委派请求，详见受控请求文件。"}}
        with mock.patch(
                "agent_stack.flow.planner_evidence.grounded_signals",
                side_effect=self._grounded), mock.patch(
                "agent_stack.flow.workspace.topic_workspace",
                return_value=ws):
            requests, problems = QDF._collect_delegation_requests(
                ctx, tasks, runs, "完成产品")
            self.assertEqual(problems, [])
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0][0]["id"], "build")
            self.assertIn("decision", requests[0][1])
            self.assertTrue(requests[0][1].get("grounded_evidence"))
            self.assertFalse(req_path.exists())
            archived = list((req_path.parent / "archive").glob("delegation-*.json"))
            self.assertEqual(len(archived), 1)
            again, more_problems = QDF._collect_delegation_requests(
                ctx, tasks, runs, "完成产品")
        self.assertEqual(again, [])
        self.assertEqual(more_problems, [])

    def test_delegation_inline_fallback_still_works_without_file(self):
        from types import SimpleNamespace
        from unittest import mock
        from agent_stack.flow import quad_delegation_flow as QDF

        ws = self.home / "ws-inline"
        ws.mkdir(parents=True, exist_ok=True)
        output = "DELEGATION_JSON: " + json.dumps(
            self._delegation_payload(), ensure_ascii=False)
        ctx = SimpleNamespace(topic="topic")
        tasks = [{"id": "build", "kind": "executor"}]
        runs = {"build": {"output": output}}
        with mock.patch(
                "agent_stack.flow.planner_evidence.grounded_signals",
                side_effect=self._grounded), mock.patch(
                "agent_stack.flow.workspace.topic_workspace",
                return_value=ws):
            requests, problems = QDF._collect_delegation_requests(
                ctx, tasks, runs, "完成产品")
        self.assertEqual(problems, [])
        self.assertEqual(len(requests), 1)

    def test_delegation_invalid_file_reports_problem_and_is_archived(self):
        from types import SimpleNamespace
        from unittest import mock
        from agent_stack.flow import quad_delegation as QDL
        from agent_stack.flow import quad_delegation_flow as QDF

        ws = self.home / "ws-bad"
        req_path = QDL.delegation_request_path(ws)
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_text("{not valid json", encoding="utf-8")
        ctx = SimpleNamespace(topic="topic")
        tasks = [{"id": "build", "kind": "executor"}]
        runs = {"build": {"output": "ok"}}
        with mock.patch(
                "agent_stack.flow.planner_evidence.grounded_signals",
                side_effect=self._grounded), mock.patch(
                "agent_stack.flow.workspace.topic_workspace",
                return_value=ws):
            requests, problems = QDF._collect_delegation_requests(
                ctx, tasks, runs, "完成产品")
        self.assertEqual(requests, [])
        self.assertTrue(any("委派请求文件" in p for p in problems), problems)
        self.assertFalse(req_path.exists())

    def _rebuttal_ctx(self, name):
        from agent_stack.flow.quad_runner import QuadContext
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for

        topics = TopicStore()
        topics.create(name, "交付一个可验证的工具", tag_for("human"))
        topics.ensure_workspace(name)
        topics.set_phase(name, "received", engine_version="quad_step_v1",
                         unit_id="root", root_topic_id="root")
        qs = QuadStore(topics, name)
        qs.init_root("root", "交付一个可验证的工具",
                     {"root_goal": "交付一个可验证的工具"})
        ctx = QuadContext(topics=topics, topic=name, root_id="root",
                          llm=lambda *a, **k: {},
                          session=lambda *a, **k: (0, ""),
                          checker=lambda *a, **k: {})
        return ctx, qs.load("root")

    def test_rebuttal_file_consumed_and_invalid_file_rejected(self):
        from agent_stack.flow import feedback_render as FR
        from agent_stack.flow import quad_delegation as QDL
        from agent_stack.flow import quad_rebuttal as QR
        from agent_stack.flow import workspace as WS

        ctx, u = self._rebuttal_ctx("rebuttal-file")
        task = {"id": "t1", "kind": "executor"}
        verdict = {"verdict": "revise", "issues": [{
            "where": "src/a.py:42", "what": "空指针", "fix": "判空",
            "severity": "blocker"}]}
        defects = FR.annotate_defects(verdict, gate="E1", round_no=1)
        did = defects[0]["defect_id"]
        feedback_text = json.dumps({"defects": defects}, ensure_ascii=False)
        req_path = QDL.request_path(
            WS.topic_workspace(ctx.topic), QDL.REBUTTAL_REQUEST_NAME)
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_text(json.dumps({"entries": [{
            "defect_id": did, "claim": "已判空",
            "evidence": ["pytest passed"]}]}, ensure_ascii=False),
            encoding="utf-8")
        records = QR._record_rebuttals(ctx, u, task, "done", feedback_text)
        self.assertEqual([r["status"] for r in records],
                         ["pending_checker_review"])
        self.assertFalse(req_path.exists())
        archived = list((req_path.parent / "archive").glob("rebuttal-*.json"))
        self.assertEqual(len(archived), 1)
        req_path.write_text("{broken", encoding="utf-8")
        bad_records = QR._record_rebuttals(ctx, u, task, "done", feedback_text)
        self.assertTrue(bad_records)
        self.assertEqual(bad_records[0]["status"], "rejected")
        self.assertFalse(req_path.exists())


class JsonModeRequestTests(unittest.TestCase):
    def test_complete_json_requests_native_json_mode(self):
        from unittest import mock
        from agent_stack.gateways.model import service as SVC

        seen = []

        class FakeGW:
            def chat(self, model, prompt, system="", max_tokens=0,
                     timeout=0, agent="", kind="chat", probe=False,
                     provider="", session_id="", response_format=None):
                seen.append(response_format)
                return '{"verdict": "pass"}'

        real_gw = SVC._gw.gateway
        SVC._gw.gateway = lambda: FakeGW()
        try:
            with mock.patch.object(SVC.policy, "ok"), \
                    mock.patch.object(SVC.policy, "fail"):
                d = SVC.complete_json("x", model="m", agent="t")
        finally:
            SVC._gw.gateway = real_gw
        self.assertEqual(d.get("verdict"), "pass")
        self.assertEqual(seen, [{"type": "json_object"}])

    def test_complete_json_tolerates_old_signature_chat_and_budget(self):
        from unittest import mock
        from agent_stack.gateways.model import service as SVC

        class OldGW:
            def chat(self, model, prompt, system="", max_tokens=0,
                     timeout=0, agent="", kind="chat", probe=False,
                     provider=""):
                return '{"ok": true}'

        real_gw = SVC._gw.gateway
        SVC._gw.gateway = lambda: OldGW()
        try:
            with mock.patch.object(SVC.policy, "ok"), \
                    mock.patch.object(SVC.policy, "fail"):
                d = SVC.complete_json("x", model="m", agent="t")
        finally:
            SVC._gw.gateway = real_gw
        self.assertEqual(d.get("ok"), True)
        saved = SVC._chat_with_budget

        def old_budget(model, prompt, system, max_tokens, timeout, *,
                       agent, kind, provider="", session_id=""):
            return '{"legacy": true}'

        SVC._chat_with_budget = old_budget
        try:
            with mock.patch.object(SVC.policy, "ok"), \
                    mock.patch.object(SVC.policy, "fail"):
                d2 = SVC.complete_json("x", model="m", agent="t")
        finally:
            SVC._chat_with_budget = saved
        self.assertEqual(d2.get("legacy"), True)

    def test_post_variants_include_response_format_only_when_given(self):
        from agent_stack.gateways.model import gateway as GW

        plain = GW._post_variants("m", [], 10, 0.2, False)
        self.assertTrue(all("response_format" not in v for v in plain))
        with_rf = GW._post_variants(
            "m", [], 10, 0.2, False,
            response_format={"type": "json_object"})
        self.assertTrue(all(
            v.get("response_format") == {"type": "json_object"}
            for v in with_rf))

    def test_http_400_response_format_falls_back_without_param(self):
        import io
        import urllib.error
        from unittest import mock
        from agent_stack.gateways.model import gateway as GW

        seen = []

        def fake_urlopen(req, timeout=0):
            body = json.loads(req.data.decode())
            seen.append(body)
            if "response_format" in body:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    io.BytesIO(
                        b'{"error":{"message":'
                        b'"response_format is not supported"}}'))

            class Resp:
                headers = {"Content-Type": "application/json"}

                def read(self):
                    return json.dumps({
                        "choices": [{"message": {"content": '{"ok":true}'},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1}}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return Resp()

        client = GW._Client("http://127.0.0.1:9", "k", "test")
        with mock.patch.dict(os.environ, {"AGENT_STACK_MODEL_STREAM": "0"}), \
                mock.patch("urllib.request.urlopen",
                           side_effect=fake_urlopen):
            out, _tin, _tout = client._post(
                "m", [{"role": "user", "content": "hi"}], 16, 5, 0.2, False,
                response_format={"type": "json_object"})
        self.assertEqual(out, '{"ok":true}')
        self.assertEqual(len(seen), 2)
        self.assertIn("response_format", seen[0])
        self.assertNotIn("response_format", seen[1])

    def test_http_400_unrelated_error_is_not_retried(self):
        import io
        import urllib.error
        from unittest import mock
        from agent_stack.gateways.model import gateway as GW

        seen = []

        def fake_urlopen(req, timeout=0):
            seen.append(json.loads(req.data.decode()))
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {},
                io.BytesIO(b'{"error":"bad request"}'))

        client = GW._Client("http://127.0.0.1:9", "k", "test")
        with mock.patch.dict(os.environ, {"AGENT_STACK_MODEL_STREAM": "0"}), \
                mock.patch("urllib.request.urlopen",
                           side_effect=fake_urlopen):
            out, _tin, _tout = client._post(
                "m", [{"role": "user", "content": "hi"}], 16, 5, 0.2, False,
                response_format={"type": "json_object"})
        self.assertTrue(str(out).startswith(GW.ERR))
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
