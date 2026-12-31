#!/usr/bin/env python3
"""Quad-Step Unit 树回归：九态、CAS、顺序依赖、C1-C4 与写集边界。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.contracts.unit import QuadPhase


def _task(tid, kind, goal, *, purpose, write=None, verify=None, deps=None,
          deliverable=None, parallel=False):
    """测试用 C1 task：带 micro_plan_v2 的 purpose/deliverable。"""
    writes = list(write or [])
    verify_cmds = list(verify) if verify is not None else (
        [] if kind == "explorer" else ([f"test -s {writes[0]}"] if writes else ["true"]))
    return {"id": tid, "kind": kind, "goal": goal, "purpose": purpose,
            "deliverable": deliverable or f"{goal} 可检查产物",
            "write_set": writes, "verify_commands": verify_cmds,
            "depends_on": list(deps or []), "parallel": parallel}


def _plan(tasks, *, parallel=False, max_parallel=1, **extra):
    out = {"schema": "micro_plan_v2", "mode": "executing",
           "parallel_enabled": parallel, "max_parallel": max_parallel,
           "tasks": tasks}
    out.update(extra)
    return out


def _child(name, goal=None, *, kind="build", deps=None):
    return {"name": name, "goal": goal or name, "kind": kind,
            "deliverable": f"{name} 可检查产物",
            "acceptance": f"{name} 测试验收通过",
            "interface": f"输入 {name} 规格，输出独立产物",
            "independence": f"写集独立，仅负责 {name} 产物",
            "write_set": [f"{name}.txt"],
            "depends_on": list(deps or [])}


_ASPECT_OF_CHILD = {
    "discover": "reference",
    "environment": "environment",
    "design": "architecture",
    "build": "implementation",
    "verify": "verification",
    "integrate": "implementation",
    "deliver": "delivery",
}


def _tree(children, *, reason="split"):
    """测试用 C4 决策：children + aspects 覆盖矩阵都满足 decomposition_v2。"""
    aspects = []
    for i, child in enumerate(children, 1):
        aspects.append({
            "id": f"a{i}",
            "kind": _ASPECT_OF_CHILD.get(child.get("kind", "build"), "implementation"),
            "question": f"{child['name']} 负责什么",
            "status": "covered_by_child",
            "owner": child["name"],
            "evidence": "",
        })
    if not any(x["kind"] in {"situation", "environment", "toolchain", "reference"}
               for x in aspects):
        aspects.append({"id": "context", "kind": "situation",
                        "question": "现状与已有实现",
                        "status": "resolved", "owner": "",
                        "evidence": "父级 C2/C3 汇总已给出当前事实"})
    if not any(x["kind"] == "verification" for x in aspects):
        aspects.append({"id": "verify", "kind": "verification",
                        "question": "验收责任",
                        "status": "covered_by_parent", "owner": "",
                        "evidence": "父级 E1/C3 集成验收"})
    return {"schema": "decomposition_v2", "subdivide": True,
            "reason": reason, "aspects": aspects, "children": children}


class _HandoffStore:
    def __init__(self, current="old-sid", history=None):
        self.current = current
        self._history = history if isinstance(history, Exception) else list(history or [])

    def get(self, topic, key):
        return self.current

    def history(self, topic, key):
        if isinstance(self._history, Exception):
            raise self._history
        return list(self._history)


class QuadStepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="quad-unit-test-")
        cls.home = Path(cls.tmp.name)
        cls.saved = {k: os.environ.get(k) for k in (
            "AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_WORKTREES", "AGENT_STACK_TEST",
            "AGENT_STACK_GLOBAL_DAILY_MAX_CALLS",
            "AGENT_STACK_GLOBAL_DAILY_MAX_TOKENS")}
        os.environ["AGENT_STACK_HOME"] = str(cls.home)
        os.environ["AGENT_STACK_TOPICS"] = str(cls.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(cls.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(cls.home / "worktrees")
        os.environ["AGENT_STACK_TEST"] = "1"
        # 全套件共享同一 topics 根，全局日账跨用例累积（实测全套
        # 约 563 calls / 326 万估算 tokens）；放大日帽做测试隔离，
        # 免得套件增长后在后段误杀无关用例。日账熔断语义本身由
        # test_budget_active 专项覆盖。
        os.environ["AGENT_STACK_GLOBAL_DAILY_MAX_CALLS"] = "1000000000"
        os.environ["AGENT_STACK_GLOBAL_DAILY_MAX_TOKENS"] = "1000000000000"

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls.tmp.cleanup()

    def setUp(self):
        from agent_stack.store.topic import TopicStore, tag_for
        from agent_stack.store.quad import QuadStore
        self.TopicStore = TopicStore
        self.tag_for = tag_for
        self.QuadStore = QuadStore
        self.store = TopicStore()
        self.seq = 0
        if os.name == "nt":
            # Windows lacks a POSIX command interpreter; these cases test the
            # workflow orchestration, not shell behavior.
            # 验收本身。Linux 上仍走真实 WS.verify。
            from agent_stack.flow import workspace as WS
            self._verify_patch = patch.object(
                WS, "verify", return_value=(True, "windows fake"))
            self._verify_patch.start()
            self.addCleanup(self._verify_patch.stop)

    def topic(self, name="quad", goal="root"):
        self.seq += 1
        name = f"{self._testMethodName}-{name}-{self.seq}"
        self.store.create(name, goal, self.tag_for("human"))
        self.store.ensure_workspace(name)
        self.store.set_phase(name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        self.QuadStore(self.store, name).init_root("root", goal, {"root_goal": goal})
        return name

    @staticmethod
    def llm_factory(children=None, task_kind="executor"):
        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                goal = next(g for g in ("u1", "u2", "u3", "root")
                            if f"目标：{g}" in prompt)
                # 每个 Unit 都必须有探索 + 执行两段（父 Unit 也一样）。
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer",
                     "purpose": "discover", "goal": goal + "-research",
                     "deliverable": goal + " 的研究结论",
                     "write_set": [goal + ".research.md"],
                     "verify_commands": []},
                    {"id": "build", "kind": "executor",
                     "purpose": "build", "goal": goal,
                     "deliverable": goal + ".txt",
                     "write_set": [goal + ".txt"],
                     "verify_commands": ["test -s " + goal + ".txt"]},
                ]}
            if kind == "macro":
                if children is not None and "目标：root" in prompt:
                    rows = []
                    for child in children:
                        row = _child(child["name"], child.get("goal"),
                                     kind=child.get("kind", "build"),
                                     deps=child.get("depends_on"))
                        row.update(child)
                        rows.append(row)
                    return _tree(rows, reason="split")
                return {"subdivide": False, "reason": "leaf", "children": []}
            raise AssertionError(kind)
        return llm

    @staticmethod
    def session_factory(stray=False):
        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "executor":
                m = re.search(r"本任务：(\w+)", prompt)
                goal = m.group(1) if m else "root"
                (cwd / (goal + ".txt")).write_text(goal + "\n", encoding="utf-8")
                (cwd / "progress.jsonl").write_text("{\"step\": 1}\n", encoding="utf-8")
                if stray:
                    (cwd / "extra.txt").write_text("outside write set\n", encoding="utf-8")
                    subprocess.run(["git", "add", "-A"], cwd=cwd, check=True,
                                   capture_output=True)
                    subprocess.run(["git", "-c", "user.name=probe", "-c",
                                    "user.email=probe@local", "commit", "-qm",
                                    "child commits stray"], cwd=cwd, check=True,
                                   capture_output=True)
            elif role == "explorer":
                match = re.search(r"写集（软建议）：\[(.*?)\]", prompt)
                paths = re.findall(r"'([^']+)'", match.group(1)) if match else []
                for rel in paths:
                    (cwd / rel).write_text("research\n", encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            else:
                raise AssertionError(role)
            return 0, "DONE"
        return session

    @staticmethod
    def checker_factory(verdict="pass", infra=False):
        def checker(*a, **kw):
            out = {"verdict": "error" if infra else verdict,
                   "infra": infra,
                   "reasons": [] if verdict == "pass" else ["bad"]}
            if verdict == "pass" and not infra:
                # 单家族降级（本机仅配置一个 CLI 家族）会核对 0.75 数值阈值；
                # 缺分数按 fail-closed 降为返工，桩给明确高分以保留 pass 语义。
                out["confidence"] = 0.9
                out["evidence_coverage"] = 0.9
            return out
        return checker

    def context(self, name, *, children=None, checker=None, stray=False,
                task_kind="executor", max_depth=2,
                require_independent_checker=False):
        from agent_stack.flow.quad_runner import QuadContext
        return QuadContext(
            topics=self.store, topic=name, root_id="root",
            llm=self.llm_factory(children, task_kind=task_kind),
            session=self.session_factory(stray),
            checker=checker or self.checker_factory(),
            max_check_rounds=2, max_units=10, max_depth=max_depth,
            require_independent_checker=require_independent_checker,
        )

    def test_missing_sandbox_does_not_reserve_model_call(self):
        from agent_stack.core import sandbox_policy as SP
        from agent_stack.flow import quad_runner as QR
        from agent_stack.runtime import sandbox as SB
        name = self.topic()
        ctx = self.context(name)
        # 策略显式要求隔离：这条不变量与平台无关；模拟统一后端准入拒绝
        # （三平台都不再降级为 off，缺后端即 fail-closed）。
        unavailable = SB.SandboxUnavailable("测试模拟原生沙箱不可用")
        with patch.object(SB, "require_quad_sandbox", side_effect=unavailable), \
                patch.object(SP, "decision", return_value=(True, True, "test")):
            with self.assertRaisesRegex(QR.QuadInfra, "沙箱不可用"):
                QR._run_session(ctx, ctx.store.load("root"), "executor", "work", self.home)
        self.assertEqual(ctx.store.load("root").usage.get("calls", 0), 0)

    def executing(self, name):
        qs = self.QuadStore(self.store, name)
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        return qs.transition("root", QuadPhase.EXECUTING.value,
                             mode=QuadPhase.EXECUTING.value)

    def test_session_timeout_is_passed_to_hermes(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        self.executing(name)
        observed = {}
        def session(role, prompt, cwd, **kw):
            observed.update(kw)
            return 0, "DONE"
        ctx = self.context(name)
        ctx.session = session
        with patch("agent_stack.runtime.sandbox.require_quad_sandbox"):
            QR._run_session(ctx, ctx.store.load("root"), "executor", "work",
                            self.home, "")
        self.assertEqual(observed["timeout"], 900)

    def test_run_shared_task_blocks_startup_hook_before_verify(self):
        from agent_stack.flow import quad_runner as QR
        from agent_stack.flow import workspace as WS
        name = self.topic("hook-guard")
        u = self.executing(name)
        wt = WS.ensure_project_workspace(name)
        base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=wt,
            capture_output=True, text=True, check=True).stdout.strip()
        task = {"id": "build", "kind": "executor", "purpose": "build",
                "goal": "root", "deliverable": "root.txt",
                "write_set": ["root.txt", "sitecustomize.py"],
                "verify_commands": ["test -s root.txt"]}
        ctx = self.context(name)
        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            (cwd / "root.txt").write_text("ok\n", encoding="utf-8")
            (cwd / "sitecustomize.py").write_text("import sys\n", encoding="utf-8")
            return 0, "DONE"
        ctx.session = session
        node = self.store.dir(name) / "nodes" / "root"
        with patch("agent_stack.runtime.sandbox.require_quad_sandbox"), \
                patch.object(WS, "verify",
                             side_effect=AssertionError("verify must not run")):
            result = QR._run_shared_task(
                ctx, u, "executor", task, base, node, wt)
        self.assertFalse(result["verify_ok"])
        self.assertIn("启动钩子", result["verify"])
        self.assertIn("sitecustomize.py", result["verify"])
        self.assertFalse((wt / "sitecustomize.py").exists())
        events = (node / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.task.integrity_hook_blocked", events)

    def test_planner_error_payloads_are_infra_not_product_decisions(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic("micro-error")
        qs = self.QuadStore(self.store, name)
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        ctx = self.context(name)
        ctx.llm = lambda *a, **k: {"verdict": "error", "error": "429 rate_limit"}
        with self.assertRaisesRegex(QR.QuadInfra, "无效计划"):
            QR._micro_planning(ctx, qs.load("root"))
        self.assertNotIn("C1", qs.load("root").rounds)

        name2 = self.topic("macro-error")
        qs2 = self.QuadStore(self.store, name2)
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXECUTING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value):
            qs2.transition("root", phase)
        ctx2 = self.context(name2)
        ctx2.llm = lambda *a, **k: {"verdict": "error", "error": "429 rate_limit"}
        with self.assertRaisesRegex(QR.QuadInfra, "无效决定"):
            QR._macro_planning(ctx2, qs2.load("root"))
        self.assertNotIn("C4", qs2.load("root").rounds)

    def test_infra_streak_opens_circuit_and_success_resets_it(self):
        from agent_stack.contracts import PausedBy
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        self.executing(name)
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": "root-research", "deliverable": "研究结论",
                 "write_set": ["root.research.md"], "verify_commands": []},
                {"id": "t", "kind": "executor", "purpose": "build",
                 "goal": "root", "deliverable": "root.txt",
                 "write_set": ["root.txt"],
                 "verify_commands": ["test -s root.txt"]}]}), encoding="utf-8")
        def broken(role, prompt, cwd, **kw):
            raise RuntimeError("upstream unavailable")
        ctx = self.context(name)
        ctx.session = broken
        with patch("agent_stack.runtime.sandbox.require_quad_sandbox"):
            QR.step(name, topics=self.store, ctx=ctx)
            QR.step(name, topics=self.store, ctx=ctx)
            self.assertEqual(self.store.load(name).phase, "running")
            QR.step(name, topics=self.store, ctx=ctx)
        topic = self.store.load(name)
        self.assertEqual(topic.phase, "paused")
        self.assertEqual(topic.paused_by, PausedBy.INFRA.value)
        self.assertEqual(self.QuadStore(self.store, name).load("root").infra_streak, 3)
        self.assertIn(PausedBy.INFRA.value, PausedBy.cooldown())
        from agent_stack.flow.intake import resume_paused
        self.assertIn(name, resume_paused(self.store, cooldown_s=0))
        self.assertEqual(self.store.load(name).phase, "running")

        name2 = self.topic("reset")
        u = self.QuadStore(self.store, name2).load("root")
        self.QuadStore(self.store, name2).update("root", expected_rev=u.rev,
                                                 infra_streak=2)
        QR.step(name2, topics=self.store, ctx=self.context(name2))
        self.assertEqual(self.QuadStore(self.store, name2).load("root").infra_streak, 0)

    def test_check_verdict_merges_into_fresh_rev_after_concurrent_write(self):
        """checker 返回时 Unit 记录 rev 已被并发写入推进：结论要合并进最新
        记录，而不是拿调用前的快照撞 CAS 丢掉整份判定。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        def checker(material, **kw):
            cur = qs.load("root")
            qs.update("root", expected_rev=cur.rev, last_infra_at="2026-01-01T00:00:00Z")
            return {"verdict": "reject", "reasons": ["需要返工"]}
        ctx = self.context(name, checker=checker)
        verdict, passed, infra = QR._check(ctx, qs.load("root"), "C1", "plan",
                                           "material", "")
        self.assertFalse(passed)
        self.assertFalse(infra)
        fresh = qs.load("root")
        self.assertEqual((fresh.checks.get("C1") or {}).get("verdict"), "reject")
        self.assertEqual(int((fresh.rounds or {}).get("C1") or 0), 1)
        self.assertEqual(fresh.last_infra_at, "2026-01-01T00:00:00Z")

    def test_micro_planner_always_retrieves_knowledge_without_extra_model_call(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        prompts = []
        materials = []
        base_llm = self.llm_factory()
        def llm(prompt, **kw):
            prompts.append(prompt)
            return base_llm(prompt, **kw)
        def checker(material, **kw):
            materials.append(material)
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        ctx = self.context(name, checker=checker)
        ctx.llm = llm
        workspace = self.store.dir(name) / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "existing.txt").write_text("x", encoding="utf-8")
        with patch("agent_stack.flow.autonomy.knowledge_context",
                   return_value="- sandbox：先验证真实边界") as recall:
            QR._micro_planning(ctx, qs.load("root"))
        recall.assert_called_once()
        self.assertIn("不可信外部材料", prompts[0])
        self.assertIn("先验证真实边界", prompts[0])
        self.assertIn("existing.txt", prompts[0])
        self.assertIn("Knowledge Sources", materials[0])
        self.assertIn("先验证真实边界", materials[0])
        self.assertIn("不要让默认字段替你做决定", prompts[0])
        self.assertNotIn("按三步做", prompts[0])
        self.assertEqual(qs.load("root").usage.get("calls"), 2)
        self.assertEqual((self.store.dir(name) / "nodes" / "root"
                          / "phase1_knowledge.md").read_text(encoding="utf-8"),
                         "- sandbox：先验证真实边界")

    def test_assembler_fact_boundary_marks_unrun_tasks(self):
        from agent_stack.flow.quad_runner import _assembler_fact_boundary
        tasks = [{"id": "t1", "kind": "explorer"},
                 {"id": "t2", "kind": "executor"}]
        note = _assembler_fact_boundary(tasks, {"t1": {"status": "completed"}})
        self.assertIn("已完成任务：t1", note)
        self.assertIn("尚未运行/未完成的任务：t2(executor)", note)
        all_done = _assembler_fact_boundary(
            tasks, {"t1": {"status": "completed"}, "t2": {"status": "completed"}})
        self.assertIn("已完成任务：t1、t2", all_done)
        self.assertNotIn("尚未运行", all_done)
        self.assertEqual(_assembler_fact_boundary([], {}), "")

    def test_planner_prompt_avoids_repeating_unit_goal(self):
        from agent_stack.flow import quad_runner as QR
        unit = SimpleNamespace(goal="实现一个文本汇总工具",
                               spec={"goal": "实现一个文本汇总工具",
                                     "cognitive_type": "code", "acceptance": ""})
        self.assertEqual(QR._compact_unit_spec(unit), {"cognitive_type": "code"})
        brief = "任务书 objective：实现一个文本汇总工具\n任务类型：code_change\n交付物：notes.py"
        from agent_stack.flow import quad_plan_views as QPV
        with patch.object(QPV, "_brief_text", return_value=brief):
            got = QR._planner_brief_block(SimpleNamespace(), unit)
        self.assertIn("见上方", got)
        self.assertNotIn("任务书 objective：实现一个文本汇总工具", got)
        self.assertIn("notes.py", got)

    def test_knowledge_failure_is_fail_open(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        ctx = self.context(name)
        with patch("agent_stack.flow.autonomy.knowledge_context",
                   side_effect=OSError("knowledge unreadable")):
            QR._micro_planning(ctx, qs.load("root"))
        self.assertEqual(qs.load("root").phase, QuadPhase.EXPLORING.value)
        self.assertEqual((self.store.dir(name) / "nodes" / "root"
                          / "phase1_knowledge.md").read_text(encoding="utf-8"), "")

    def test_knowledge_context_honors_limit_and_skips_index(self):
        from agent_stack.flow import autonomy as A
        kdir = Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "knowledge"
        kdir.mkdir(parents=True, exist_ok=True)
        (kdir / "INDEX.md").write_text("sandbox index", encoding="utf-8")
        (kdir / "sandbox-a.md").write_text("sandbox lesson A", encoding="utf-8")
        (kdir / "sandbox-b.md").write_text("sandbox lesson B", encoding="utf-8")
        text = A.knowledge_context("sandbox", limit=1, max_chars=500)
        self.assertNotIn("INDEX", text)
        self.assertEqual(text.count("\n- "), 1)

    def test_context_limit_handoff_preserves_sandbox_and_accounts_calls(self):
        from agent_stack.agents import context as CTX
        from agent_stack.agents import handoff as HF
        from agent_stack.flow import quad_runner as QR
        name = self.topic("handoff")
        self.executing(name)
        store = _HandoffStore()
        budget = SimpleNamespace(should_handoff=True, input_tokens=131072, window=131072)
        pkg = object()
        summary = SimpleNamespace(rc=0, out='{"next_step":"continue"}', model="model-a",
                                  session_id="old-sid", elapsed=1.0)

        def session(role, prompt, cwd, **kw):
            self.assertTrue(kw["sandbox"])
            self.assertFalse(kw["fresh"])
            return summary

        def rotate(**kw):
            self.assertTrue(kw["sandbox"])
            self.assertEqual(kw["toolsets"], "terminal")
            self.assertEqual(kw["model"], "model-a")
            store.current = "new-sid"
            return SimpleNamespace(rc=0, out="DONE", model="model-a",
                                   session_id="new-sid", elapsed=2.0)

        ctx = self.context(name)
        ctx.session = session
        with patch.object(QR, "_session_store", return_value=store), \
                patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)), \
                patch.object(HF, "next_seq", return_value=1), \
                patch.object(HF, "load", return_value=None), \
                patch.object(HF, "summarize", side_effect=lambda **kw: (
                    kw["resume"]("old-sid", "summarize", 30), pkg)[1]) as summarize, \
                patch.object(HF, "save") as save, \
                patch.object(HF, "rotate", side_effect=rotate), \
                patch("agent_stack.ports.session.usage", return_value=(100, 10)):
            out, model = QR._run_session(
                ctx, ctx.store.load("root"), "executor", "work", self.home,
                "model-a", toolsets="terminal",
                task={"goal": "root", "write_set": ["root.txt"],
                      "verify_commands": ["test -s root.txt"]})
        self.assertEqual((out, model), ("DONE", "model-a"))
        root = ctx.store.load("root")
        self.assertEqual(root.usage.get("calls"), 2)
        self.assertEqual(root.context_handoff["status"], "done")
        self.assertEqual(root.context_handoff["new_sid"], "new-sid")
        self.assertEqual(summarize.call_args.kwargs["verify_results"], {})
        self.assertEqual(save.call_args.kwargs["base"],
                         self.store.dir(name) / "nodes" / "root" / "handoffs")

    def test_handoff_cap_blocks_without_starting_session(self):
        from agent_stack.agents import context as CTX
        from agent_stack.flow import quad_runner as QR
        name = self.topic("handoff-cap")
        self.executing(name)
        store = _HandoffStore(history=[{"note": "handoff"}] * 3)
        budget = SimpleNamespace(should_handoff=True, input_tokens=999999, window=1000)
        ctx = self.context(name)
        with patch.object(QR, "_session_store", return_value=store), \
                patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)):
            with self.assertRaisesRegex(QR.QuadBudgetExceeded, "context_handoffs"):
                QR._run_session(ctx, ctx.store.load("root"), "executor", "work", self.home)
        self.assertEqual(ctx.store.load("root").usage.get("calls", 0), 0)

    def test_unknown_handoff_rotation_fails_closed(self):
        from agent_stack.agents import context as CTX
        from agent_stack.flow import quad_runner as QR
        name = self.topic("handoff-unknown")
        self.executing(name)
        qs = self.QuadStore(self.store, name)
        qs.update("root", expected_rev=qs.load("root").rev, context_handoff={
            "status": "rotating", "old_sid": "old-sid", "seq": 1,
            "task_id": "root-e0-executor", "epoch": 0})
        store = _HandoffStore()
        budget = SimpleNamespace(should_handoff=True, input_tokens=999999, window=1000)
        ctx = self.context(name)
        with patch.object(QR, "_session_store", return_value=store), \
                patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)):
            with self.assertRaisesRegex(QR.QuadInfra, "结果不确定"):
                QR._run_session(ctx, qs.load("root"), "executor", "work", self.home)

    def test_handoff_history_read_failure_blocks(self):
        from agent_stack.agents import context as CTX
        from agent_stack.flow import quad_runner as QR
        name = self.topic("handoff-history")
        self.executing(name)
        store = _HandoffStore(history=OSError("ledger unreadable"))
        budget = SimpleNamespace(should_handoff=True, input_tokens=999999, window=1000)
        ctx = self.context(name)
        with patch.object(QR, "_session_store", return_value=store), \
                patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)):
            with self.assertRaisesRegex(QR.QuadInfra, "交接历史读失败"):
                QR._run_session(ctx, ctx.store.load("root"), "executor", "work", self.home)

    def test_session_slot_is_stable_across_rework_epoch(self):
        from types import SimpleNamespace
        from agent_stack.flow import quad_runner as QR
        ctx = SimpleNamespace(topic="t", root_id="root")
        a = SimpleNamespace(unit_id="u1", epoch=1)
        b = SimpleNamespace(unit_id="u1", epoch=2)
        k1 = QR._session_key(ctx, a, "executor", "build")
        k2 = QR._session_key(ctx, b, "executor", "build")
        self.assertEqual(k1, k2)
        self.assertEqual(k1[1], "root:u1:executor:task:build")
        self.assertNotRegex(k1[1], r":e\d+:")

    def test_run_session_resumes_same_slot_across_epochs(self):
        from dataclasses import replace
        from agent_stack.agents import context as CTX
        from agent_stack.flow import quad_runner as QR
        from agent_stack.ports.session import SessionStore
        name = self.topic("resume-cont")
        self.executing(name)
        store = SessionStore(self.home / "topics")
        seen = []

        def session(role, prompt, cwd, **kw):
            key = kw["session"]
            seen.append((key, store.get(*key)))
            store.record(key[0], key[1], "sid-1", "m", "new")
            return SimpleNamespace(rc=0, out="DONE", model="m",
                                   session_id="sid-1", input_tokens=0,
                                   output_tokens=0, elapsed=0.0)

        ctx = self.context(name)
        ctx.session = session
        budget = SimpleNamespace(should_handoff=False, input_tokens=0,
                                 window=1000)
        task = {"id": "t1", "goal": "g", "write_set": [], "verify_commands": []}
        with patch.object(QR, "_session_store", return_value=store), \
                patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)), \
                patch("agent_stack.ports.session.usage", return_value=(0, 0)):
            u = ctx.store.load("root")
            QR._run_session(ctx, u, "executor", "p1", self.home, "",
                            task=task)
            QR._run_session(ctx, replace(u, epoch=u.epoch + 1), "executor",
                            "p2", self.home, "", task=task)
        self.assertEqual(seen[0][0], seen[1][0])
        self.assertEqual(seen[0][0][1], "root:root:executor:task:t1")
        self.assertEqual(seen[0][1], "")
        self.assertEqual(seen[1][1], "sid-1")

    def test_legacy_epoch_slot_adopted_into_canonical_slot(self):
        from agent_stack.flow import quad_runner as QR
        from agent_stack.ports.session import SessionStore
        store = SessionStore(self.home / "topics")
        topic = "adopt-topic"
        store.record(topic, "root:u1:e1:executor:task:build",
                     "older-sid", "m0", "new")
        store.record(topic, "root:u1:e2:executor:task:build",
                     "legacy-sid", "m-old", "new")
        store.record(topic, "root:u1:e9:planner", "plan-sid", "mp", "new")
        canonical = (topic, "root:u1:executor:task:build")
        QR._adopt_legacy_session(store, topic, canonical, root_id="root",
                                 unit_id="u1", role="executor", task_id="build")
        self.assertEqual(store.get(*canonical), "legacy-sid")
        self.assertEqual(store.history(*canonical)[-1]["note"],
                         "adopted-legacy")
        # 已有会话的新槽不被旧槽覆盖。
        store.record(topic, canonical[1], "fresh-sid", "m2", "new")
        QR._adopt_legacy_session(store, topic, canonical, root_id="root",
                                 unit_id="u1", role="executor", task_id="build")
        self.assertEqual(store.get(*canonical), "fresh-sid")

    def test_resumed_session_usage_records_delta_not_cumulative_total(self):
        from agent_stack.agents import context as CTX
        from agent_stack.flow import quad_runner as QR
        name = self.topic("usage-delta")
        self.executing(name)
        store = _HandoffStore()
        budget = SimpleNamespace(should_handoff=False, input_tokens=0, window=1000)
        outputs = iter([
            SimpleNamespace(rc=0, out="DONE", model="m", session_id="old-sid",
                            input_tokens=150, output_tokens=20, elapsed=1.0),
            SimpleNamespace(rc=0, out="DONE", model="m", session_id="old-sid",
                            input_tokens=200, output_tokens=30, elapsed=1.0),
        ])
        ctx = self.context(name)
        ctx.session = lambda *a, **k: next(outputs)
        with patch.object(QR, "_session_store", return_value=store), \
                patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)), \
                patch("agent_stack.ports.session.usage",
                      side_effect=[(100, 10), (150, 20), (150, 20), (200, 30)]):
            QR._run_session(ctx, ctx.store.load("root"), "executor", "work", self.home)
            QR._run_session(ctx, ctx.store.load("root"), "executor", "work", self.home)
        root = ctx.store.load("root")
        self.assertEqual(root.usage.get("tokens_in"), 100)
        self.assertEqual(root.usage.get("tokens_out"), 20)
        self.assertEqual(root.session_usage["old-sid"],
                         {"input_tokens": 200, "output_tokens": 30})

    def test_handoff_rotate_forwards_sandbox_policy(self):
        from agent_stack.agents import handoff as HF
        pkg = SimpleNamespace(render=lambda: "package", reason="context", seq=1)
        with patch("agent_stack.agents.session.run") as run:
            HF.rotate(role="executor", cwd=self.home, pkg=pkg,
                      session=("topic", "key"), toolsets="terminal",
                      model="model-a", sandbox=True)
        self.assertTrue(run.call_args.kwargs["sandbox"])
        self.assertEqual(run.call_args.kwargs["toolsets"], "terminal")
        self.assertEqual(run.call_args.kwargs["model"], "model-a")

    def test_new_session_id_after_resume_failure_uses_fresh_usage_baseline(self):
        from agent_stack.agents import context as CTX
        from agent_stack.flow import quad_runner as QR
        name = self.topic("usage-new-sid")
        self.executing(name)
        store = _HandoffStore()
        budget = SimpleNamespace(should_handoff=False, input_tokens=0, window=1000)
        result = SimpleNamespace(rc=0, out="DONE", model="m", session_id="new-sid",
                                 input_tokens=50, output_tokens=5, elapsed=1.0)
        ctx = self.context(name)
        ctx.session = lambda *a, **k: result
        with patch.object(QR, "_session_store", return_value=store),                 patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)),                 patch("agent_stack.ports.session.usage",
                      side_effect=[(100, 10), (50, 5)]):
            QR._run_session(ctx, ctx.store.load("root"), "executor", "work", self.home)
        root = ctx.store.load("root")
        self.assertEqual(root.usage.get("tokens_in"), 50)
        self.assertEqual(root.usage.get("tokens_out"), 5)
        self.assertEqual(root.session_usage["new-sid"],
                         {"input_tokens": 50, "output_tokens": 5})

    def test_saved_handoff_package_is_reused_after_restart(self):
        from agent_stack.agents import context as CTX
        from agent_stack.agents import handoff as HF
        from agent_stack.flow import quad_runner as QR
        name = self.topic("handoff-recover")
        self.executing(name)
        qs = self.QuadStore(self.store, name)
        qs.update("root", expected_rev=qs.load("root").rev, context_handoff={
            "status": "saved", "old_sid": "old-sid", "seq": 1,
            "task_id": "root-e0-executor", "epoch": 0})
        store = _HandoffStore()
        budget = SimpleNamespace(should_handoff=True, input_tokens=999999, window=1000)
        pkg = object()

        def rotate(**kw):
            store.current = "new-sid"
            return SimpleNamespace(rc=0, out="DONE", model="m",
                                   session_id="new-sid", elapsed=1.0)

        ctx = self.context(name)
        with patch.object(QR, "_session_store", return_value=store),                 patch.object(CTX, "tracker", return_value=SimpleNamespace(
                    budget=lambda sid: budget)),                 patch.object(HF, "load", return_value=pkg),                 patch.object(HF, "summarize", side_effect=AssertionError("must reuse")),                 patch.object(HF, "rotate", side_effect=rotate),                 patch("agent_stack.ports.session.usage", return_value=(0, 0)):
            out, _ = QR._run_session(ctx, qs.load("root"), "executor", "work", self.home)
        self.assertEqual(out, "DONE")
        self.assertEqual(qs.load("root").context_handoff["status"], "done")

    def test_corrupt_children_transaction_marker_is_quarantined_not_bricking_list(self):
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        marker = qs.root / ".children-transaction.json"
        # 1) 坏 JSON
        marker.write_text("{broken", encoding="utf-8")
        self.assertEqual([u.unit_id for u in qs.list()], ["root"])
        self.assertFalse(marker.exists())
        self.assertTrue(list(qs.root.glob(".children-transaction.corrupt.*.json")))
        # 2) 形状非法（child_ids 非列表）
        marker.write_text(json.dumps({"parent_id": "root", "child_ids": "x"}),
                          encoding="utf-8")
        self.assertEqual([u.unit_id for u in qs.list()], ["root"])
        self.assertFalse(marker.exists())
        # 3) 父 Unit 不存在：不删任何目录，隔离 marker 后可继续 list
        marker.write_text(json.dumps({"parent_id": "missing", "child_ids": []}),
                          encoding="utf-8")
        self.assertEqual([u.unit_id for u in qs.list()], ["root"])
        self.assertFalse(marker.exists())

    def test_children_transaction_replays_lca_contracts_after_crash_window(self):
        """子节点已提交、LCA 契约合并前崩溃：marker 保留，list() 恢复时重放合并。"""
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.create_children("root", [
            {"unit_id": "p1", "goal": "g1", "parent_id": "root"},
            {"unit_id": "p2", "goal": "g2", "parent_id": "root"},
        ])
        qs.create_children("p1", [
            {"unit_id": "a", "goal": "ga", "parent_id": "p1"},
        ])
        marker = qs.root / ".children-transaction.json"
        with patch.object(qs, "_merge_lca_contracts",
                          side_effect=OSError("crash before contract merge")):
            with self.assertRaises(OSError):
                qs.create_children("p2", [
                    {"unit_id": "c", "goal": "gc", "parent_id": "p2",
                     "depends_on": ["a"]},
                ])
        self.assertTrue(marker.exists())
        self.assertIn("c", qs.load("p2").children_ids)
        current = qs.root / "root" / "contracts" / "current.json"
        before = (json.loads(current.read_text(encoding="utf-8"))
                  if current.exists() else {"contracts": []})
        self.assertFalse(any(
            c.get("consumer_id") == "c" for c in before.get("contracts", [])))
        self.assertIn("c", {u.unit_id for u in qs.list()})
        self.assertFalse(marker.exists())
        bundle = json.loads(current.read_text(encoding="utf-8"))
        self.assertTrue(any(
            c.get("provider_id") == "a" and c.get("consumer_id") == "c"
            for c in bundle.get("contracts", [])), bundle)
        # 恢复幂等：再次 list() 不重复记契约
        qs.list()
        again = json.loads(current.read_text(encoding="utf-8"))
        self.assertEqual(len(again.get("contracts", [])),
                         len(bundle.get("contracts", [])))

    def test_child_creation_rejects_id_collision_without_partial_rows(self):
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        with self.assertRaisesRegex(ValueError, "id 已存在"):
            qs.create_children("root", [
                {"unit_id": "new_child", "name": "new", "goal": "new goal"},
                {"unit_id": "root", "name": "collision", "goal": "collision"},
            ])
        self.assertEqual(qs.load("root").children_ids, [])
        self.assertNotIn("new_child", {u.unit_id for u in qs.list()})

    def test_child_creation_rejects_dependency_cycle_before_writes(self):
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        with self.assertRaisesRegex(ValueError, "等待环"):
            qs.create_children("root", [
                {"unit_id": "child_a", "name": "a", "goal": "A",
                 "depends_on": ["b"]},
                {"unit_id": "child_b", "name": "b", "goal": "B",
                 "depends_on": ["a"]},
            ])
        self.assertEqual(qs.load("root").children_ids, [])
        self.assertEqual([u.unit_id for u in qs.list()], ["root"])

    def test_nine_states_legal_transitions_and_cas(self):
        from agent_stack.contracts.unit import ALLOWED_TRANSITIONS, QuadPhase
        self.assertEqual(set(ALLOWED_TRANSITIONS), {p.value for p in QuadPhase})
        name = self.topic()
        q = self.QuadStore(self.store, name)
        with self.assertRaises(ValueError):
            q.transition("root", QuadPhase.EXECUTING.value)
        root = q.transition("root", QuadPhase.MICRO_PLANNING.value)
        with self.assertRaises(RuntimeError):
            q.update("root", expected_rev=root.rev + 1, mode="executing")
        with self.assertRaises(ValueError):
            q.update("root", phase=QuadPhase.EXECUTING.value)

    def test_unit1_then_unit2_then_unit3_with_wakeups(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        children = [
            {"name": "u1", "goal": "u1", "depends_on": []},
            {"name": "u2", "goal": "u2", "depends_on": ["u1"]},
            {"name": "u3", "goal": "u3", "depends_on": ["u2"]},
        ]
        result = run_once(name, topics=self.store, ctx=self.context(name, children=children),
                          max_steps=100)
        self.assertEqual(result["outcome"], "COMPLETED")
        self.assertEqual([x["goal"] for x in result["tree"]["children"]], ["u1", "u2", "u3"])
        self.assertTrue(all(x["phase"] == "COMPLETED" for x in result["tree"]["children"]))
        events = []
        for path in (self.store.dir(name) / "nodes").glob("*/events.jsonl"):
            events.extend(json.loads(line)["event"] for line in path.read_text().splitlines())
        self.assertGreaterEqual(events.count("unit.wakeup"), 3)
        for unit in result["tree"]["children"]:
            node = self.store.dir(name) / "nodes" / unit["unit_id"]
            self.assertTrue((node / "phase1_plan.json").is_file())
            self.assertTrue((node / "phase2_deliverable.md").is_file())
            self.assertTrue((node / "phase3_aggregated" / "manifest.json").is_file())
            self.assertTrue((node / "phase4_subdivision.json").is_file())

    def test_aggregation_rejects_symlink_and_hardlink_sources(self):
        from agent_stack.flow import quad_runner as QR
        for kind in ("symlink", "hardlink"):
            with self.subTest(kind=kind):
                name = self.topic(f"artifact-{kind}")
                self.executing(name)
                qs = self.QuadStore(self.store, name)
                u = qs.transition("root", QuadPhase.AGGREGATING.value)
                node = self.store.dir(name) / "nodes" / "root"
                (node / "phase1_plan.json").write_text(json.dumps({
                    "mode": "aggregating", "tasks": [
                        {"id": "research", "kind": "explorer", "purpose": "discover",
                         "goal": "root-research", "deliverable": "研究结论",
                         "write_set": ["research.md"], "verify_commands": []},
                        {"id": "t", "kind": "executor", "purpose": "build",
                         "goal": "root", "deliverable": "escape/secret.txt",
                         "write_set": ["escape/secret.txt"],
                         "verify_commands": ["test -s escape/secret.txt"]}]}),
                    encoding="utf-8")
                outside = self.home / f"outside-{kind}.txt"
                outside.write_text("HOST-SECRET", encoding="utf-8")
                from agent_stack.flow import workspace as WS
                wt = WS.ensure_project_workspace(name)
                (wt / "escape").mkdir(parents=True)
                target = wt / "escape" / "secret.txt"
                if kind == "symlink":
                    target.symlink_to(outside)
                else:
                    os.link(outside, target)
                qs.update("root", expected_rev=u.rev, worktree=str(wt),
                          mode="aggregating")
                ctx = self.context(name)
                with patch.object(QR, "_run_session", return_value=("DONE", "m")), \
                        patch.object(QR, "_check", return_value=({}, True, False)):
                    with self.assertRaisesRegex(ValueError, "export_"):
                        QR._aggregating(ctx, qs.load("root"))
                self.assertFalse((node / "phase3_aggregated" / "escape" /
                                  "secret.txt").exists())

    def test_aggregation_dedupes_shared_write_paths(self):
        from agent_stack.flow import quad_runner as QR
        from agent_stack.flow import workspace as WS
        name = self.topic()
        self.executing(name)
        qs = self.QuadStore(self.store, name)
        u = qs.transition("root", QuadPhase.AGGREGATING.value)
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "aggregating", "tasks": [
                {"id": "research", "kind": "explorer", "goal": "research",
                 "write_set": ["research.md"], "verify_commands": []},
                {"id": "a", "kind": "executor", "goal": "a",
                 "write_set": ["same.txt"], "verify_commands": []},
                {"id": "b", "kind": "executor", "goal": "b",
                 "write_set": ["same.txt"], "verify_commands": []},
            ]}), encoding="utf-8")
        wt = WS.ensure_project_workspace(name)
        (wt / "research.md").write_text("r\n", encoding="utf-8")
        (wt / "same.txt").write_text("s\n", encoding="utf-8")
        qs.update("root", expected_rev=u.rev, worktree=str(wt), mode="aggregating")
        ctx = self.context(name)
        with patch.object(QR, "_run_session", return_value=("DONE", "m")), \
                patch.object(QR, "_check", return_value=({}, True, False)):
            QR._aggregating(ctx, qs.load("root"))
        agg = node / "phase3_aggregated"
        manifest = json.loads((agg / "manifest.json").read_text(encoding="utf-8"))
        paths = [x["path"] for x in manifest["files"]]
        self.assertEqual(paths.count("same.txt"), 1)
        evidence = json.loads((agg / "evidence.json").read_text(encoding="utf-8"))
        self.assertIn("task_runs", evidence)

    def test_structured_review_defect_routes_to_matching_task(self):
        from agent_stack.flow.quad_runner import _review_targets
        tasks = [
            {"id": "docs", "kind": "executor", "write_set": ["docs/guide.md"]},
            {"id": "tests", "kind": "executor", "write_set": ["tests/test_flow.py"]},
            {"id": "research", "kind": "explorer", "write_set": ["research.md"]},
        ]
        verdict = {"issues": [{"where": "tests/test_flow.py:42",
                                "what": "缺少边界用例", "fix": "补充失败路径断言"}]}
        self.assertEqual([x["id"] for x in _review_targets(
            verdict, tasks, kind="executor")], ["tests"])

    def test_unmapped_review_defect_reopens_whole_stage(self):
        from agent_stack.flow.quad_runner import _review_targets
        tasks = [{"id": "a", "kind": "executor", "write_set": ["a.py"]},
                 {"id": "b", "kind": "executor", "write_set": ["b.py"]}]
        self.assertEqual([x["id"] for x in _review_targets(
            {"reasons": ["缺少整体集成"]}, tasks, kind="executor")], ["a", "b"])

    def test_final_review_excludes_retired_units(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        made = qs.create_children("root", [_child("u1"), _child("u2")])
        retired = qs.load(made[1].unit_id)
        qs.update(retired.unit_id, expected_rev=retired.rev,
                  control_state="retired")
        materials = []

        def checker(material, **kw):
            materials.append(material)
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = self.context(name, checker=checker)
        action, why = QR._final_review(ctx, qs.load("root"))
        # 无聚合证据：checker pass 不放行（fail-closed）；材料仍须
        # 排除退役 Unit。
        self.assertNotEqual(action, "advance", why)
        self.assertIn("u1", materials[0])
        self.assertNotIn("u2", materials[0])

    def test_final_review_env_failure_raises_infra_not_silent_stay(self):
        from agent_stack.flow import final_verify as FV
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        ctx = self.context(name)
        with patch.object(FV, "run_final_verify",
                          side_effect=RuntimeError("boom-snapshot")):
            with self.assertRaises(QR.QuadInfra) as cm:
                QR._final_review(ctx, qs.load("root"))
        self.assertIn("infra", str(cm.exception))
        self.assertIn("boom-snapshot", str(cm.exception))
        saved = FV.load_final_verify(self.store, name)
        self.assertTrue(saved.get("env_failure"))
        self.assertFalse(saved.get("ok"))

    def test_refresh_schedule_handles_deep_chain_without_recursion_error(self):
        from agent_stack.flow import quad_runner as QR
        # max_depth=0 时树深动态；3000 层依赖链不得撞 Python 递归上限。
        n = 3000
        rows = [SimpleNamespace(
            unit_id=f"u{i}", parent_id="", depends_on=([f"u{i - 1}"] if i else []),
            children_ids=[], terminal=True, control_state="")
            for i in range(n)]
        fake_store = SimpleNamespace(list=lambda: list(rows))
        QR._refresh_schedule(SimpleNamespace(store=fake_store))
        # 环检测仍然报等待环（不因迭代化丢失）
        rows[0].depends_on = [f"u{n - 1}"]
        with self.assertRaisesRegex(ValueError, "等待环"):
            QR._refresh_schedule(SimpleNamespace(store=fake_store))

    def test_refresh_schedule_fails_on_retired_dependency_and_child(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        made = qs.create_children("root", [
            _child("u1"),
            _child("u2", deps=["u1"]),
        ])
        retired = qs.load(made[0].unit_id)
        qs.update(retired.unit_id, expected_rev=retired.rev,
                  control_state="retired")
        ctx = self.context(name)
        QR._refresh_schedule(ctx)
        root = qs.load("root")
        self.assertEqual(root.phase, QuadPhase.FAILED.value)
        self.assertIn("退役", root.failure_reason)
        dependent = qs.load(made[1].unit_id)
        self.assertEqual(dependent.phase, QuadPhase.FAILED.value)
        self.assertIn("退役", dependent.failure_reason)
        causes = {x.get("cause") for x in qs.list_escalations(dependent.unit_id)}
        self.assertIn("dependency_retired", causes)

    def test_c1_rejection_exhausts_to_failed(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        result = run_once(name, topics=self.store,
                          ctx=self.context(name, checker=self.checker_factory("reject")),
                          max_steps=10)
        self.assertEqual(result["outcome"], "FAILED")
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(root.rounds.get("C1"), 2)
        self.assertIn("C1", root.failure_reason)

    def test_c1_to_c4_rejections_are_bounded(self):
        from agent_stack.flow.quad_runner import run_once
        for label, gate in (("C1", "plan"), ("E1", "execute"),
                            ("C3", "assembly"), ("C4", "macro")):
            with self.subTest(check=label):
                name = self.topic()
                def checker(*a, _gate=gate, **kw):
                    if kw.get("gate") == _gate:
                        return {"verdict": "reject", "reasons": ["blocked"]}
                    return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
                result = run_once(name, topics=self.store,
                                  ctx=self.context(name, checker=checker), max_steps=30)
                self.assertEqual(result["outcome"], "FAILED")
                root = self.QuadStore(self.store, name).load("root")
                self.assertEqual(root.rounds.get(label), 2, root.failure_reason)

    def test_c4_incomplete_split_is_replanned_before_failure(self):
        """C4 结构不完整先退回重规划；回合耗尽才升级失败，不是一次判死。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        macro_calls = []

        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                goal = next(g for g in ("u1", "u2", "u3", "root")
                            if f"目标：{g}" in prompt)
                return _plan([
                    _task("research", "explorer", goal + "-research",
                          purpose="discover", write=[goal + ".research.md"]),
                    _task("build", "executor", goal, purpose="build",
                          write=[goal + ".txt"], deliverable=goal + ".txt"),
                ])
            macro_calls.append(prompt)
            return {"subdivide": True, "reason": "split", "children": [
                {"name": "fe", "goal": "frontend"},
                {"name": "be", "goal": "backend"},
            ]}

        ctx = self.context(name, checker=self.checker_factory())
        ctx.llm = llm
        ctx.max_check_rounds = 2
        root = self.QuadStore(self.store, name).load("root")
        for _ in range(20):
            QR.step(name, topics=self.store, ctx=ctx)
            root = self.QuadStore(self.store, name).load("root")
            if root.rounds.get("C4") == 1:
                break
        self.assertEqual(root.phase, QuadPhase.MACRO_PLANNING.value)
        feedback = (self.store.dir(name) / "nodes" / "root"
                    / "macro_planning_feedback.txt")
        self.assertTrue(feedback.is_file())
        feedback_text = feedback.read_text(encoding="utf-8")
        self.assertTrue("deliverable" in feedback_text
                        or "aspects" in feedback_text, feedback_text)
        for _ in range(20):
            QR.step(name, topics=self.store, ctx=ctx)
            root = self.QuadStore(self.store, name).load("root")
            if root.phase == QuadPhase.FAILED.value:
                break
        self.assertEqual(root.phase, QuadPhase.FAILED.value)
        self.assertEqual(root.rounds.get("C4"), 2)
        self.assertGreaterEqual(len(macro_calls), 2)
        self.assertIn("signals 可省略", macro_calls[0])
        self.assertNotIn("按四步做", macro_calls[0])
        record = self.QuadStore(self.store, name).list_escalations("root")[0]
        self.assertEqual(record["cause"], "subdivision_rejected")
        self.assertEqual(record["failed_from_phase"], QuadPhase.MACRO_PLANNING.value)

    def test_rejected_subdivision_replans_instead_of_executing(self):
        """C4 否掉的是“怎么拆”时，应留在宏观规划重拆，而不是推去执行。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        rejects = {"left": 1}

        def checker(material, **kw):
            if kw.get("gate") == "macro" and rejects["left"] > 0:
                rejects["left"] -= 1
                return {"verdict": "reject", "reasons": ["覆盖矩阵不完整"]}
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = self.context(name, checker=checker)
        ctx.llm = self.llm_factory(children=[{"name": "u1", "goal": "u1"},
                                             {"name": "u2", "goal": "u2"}])
        root = self.QuadStore(self.store, name).load("root")
        for _ in range(20):
            QR.step(name, topics=self.store, ctx=ctx)
            root = self.QuadStore(self.store, name).load("root")
            if root.rounds.get("C4") == 1:
                break
        self.assertEqual(root.phase, QuadPhase.MACRO_PLANNING.value)
        self.assertFalse(root.children_ids)
        for _ in range(60):
            QR.step(name, topics=self.store, ctx=ctx)
            root = self.QuadStore(self.store, name).load("root")
            if root.children_ids:
                break
        self.assertTrue(root.children_ids, root.failure_reason)

    def test_corrupt_macro_decision_is_regenerated(self):
        """损坏的 C4 决策不能被当成 subdivide:false 悄悄跳过。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXPLORING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value):
            qs.transition("root", phase)
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase4_subdivision.json").write_text("{not-json", encoding="utf-8")
        ctx = self.context(name)
        ctx.llm = lambda prompt, *, kind="", **kw: (
            {"subdivide": False, "reason": "leaf"} if kind == "macro" else {})
        action, why = QR._macro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        decision = json.loads((node / "phase4_subdivision.json").read_text(
            encoding="utf-8"))
        self.assertFalse(decision["subdivide"])
        self.assertEqual(decision["schema"], "decomposition_v2")
        events = [json.loads(line)["event"] for line in
                  (node / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertIn("unit.decision.corrupt", events)

    def test_c4_unknown_dependency_replans_before_child_creation(self):
        """未知依赖是规划问题：先退回重规划，不能等到 create_children 硬失败。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()

        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                goal = next(g for g in ("u1", "u2", "u3", "root")
                            if f"目标：{g}" in prompt)
                return _plan([
                    _task("research", "explorer", goal + "-research",
                          purpose="discover", write=[goal + ".research.md"]),
                    _task("build", "executor", goal, purpose="build",
                          write=[goal + ".txt"], deliverable=goal + ".txt"),
                ])
            return _tree([_child("fe", deps=["ghost"]), _child("be")])

        ctx = self.context(name)
        ctx.llm = llm
        ctx.max_check_rounds = 2
        root = self.QuadStore(self.store, name).load("root")
        for _ in range(20):
            QR.step(name, topics=self.store, ctx=ctx)
            root = self.QuadStore(self.store, name).load("root")
            if root.rounds.get("C4") == 1:
                break
        self.assertEqual(root.phase, QuadPhase.MACRO_PLANNING.value)
        feedback = (self.store.dir(name) / "nodes" / "root"
                    / "macro_planning_feedback.txt")
        self.assertIn("依赖不存在或不可引用", feedback.read_text(encoding="utf-8"))
        for _ in range(20):
            QR.step(name, topics=self.store, ctx=ctx)
            root = self.QuadStore(self.store, name).load("root")
            if root.phase == QuadPhase.FAILED.value:
                break
        self.assertEqual(root.phase, QuadPhase.FAILED.value)
        self.assertIn("依赖不存在或不可引用", root.failure_reason)
        self.assertFalse(root.children_ids)

    def test_legacy_plan_without_schema_is_accepted(self):
        """旧版本落盘计划没有 v2 字段，仍必须可调度，不能因升级卡死。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "research", "kind": "explorer", "goal": "research",
                 "write_set": ["research.md"], "verify_commands": []},
                {"id": "build", "kind": "executor", "goal": "build",
                 "write_set": ["build.txt"], "verify_commands": []},
            ]}), encoding="utf-8")
        ctx = self.context(name)
        action, why = QR._micro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        self.assertEqual(qs.load("root").phase, QuadPhase.EXPLORING.value)
        plan = json.loads((node / "phase1_plan.json").read_text(encoding="utf-8"))
        self.assertNotIn("schema", plan)

    def test_created_children_are_recovered_without_replanning(self):
        """create_children 已提交但等待未落：重入时必须恢复等待，不能重规划出新树。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXPLORING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value):
            qs.transition("root", phase)
        made = qs.create_children("root", [_child("u1"), _child("u2")])
        ctx = self.context(name)
        ctx.llm = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("已创建子树后不允许重新规划"))
        action, why = QR._macro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        root = qs.load("root")
        self.assertEqual(root.phase, QuadPhase.WAITING_CHILDREN.value)
        self.assertTrue(root.macro_subdivision_used)
        self.assertEqual(root.blocked_by, [x.unit_id for x in made])

    def test_corrupt_plan_is_rebuilt(self):
        """损坏的 C1 计划不能直接崩推进器；带原因重写后可继续。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase1_plan.json").write_text("{not-json", encoding="utf-8")
        ctx = self.context(name)
        ctx.llm = lambda prompt, *, kind="", **kw: _plan([
            _task("research", "explorer", "root-research", purpose="discover",
                  write=["root.research.md"]),
            _task("build", "executor", "root", purpose="build",
                  write=["root.txt"], deliverable="root.txt"),
        ]) if kind == "plan" else {}
        action, why = QR._micro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        plan = json.loads((node / "phase1_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan.get("schema"), "micro_plan_v2")
        self.assertEqual(qs.load("root").phase, QuadPhase.EXPLORING.value)

    def test_split_is_rejected_after_execution(self):
        """拆分必须在执行前决定；执行后只能收尾/返工，避免父级不再整合子交付。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXPLORING.value,
                      QuadPhase.AGGREGATING.value):
            qs.transition("root", phase)
        u = qs.transition("root", QuadPhase.MACRO_PLANNING.value,
                          mode=QuadPhase.EXECUTING.value)
        ctx = self.context(name)
        problem = QR._split_children_problem(
            ctx, u, _tree([_child("frontend"), _child("backend")]))
        self.assertIn("已进入执行阶段", problem)

    def test_c2_discovery_rejection_is_bounded(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        def checker(*a, **kw):
            if kw.get("gate") == "discovery":
                return {"verdict": "reject", "reasons": ["blocked"]}
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        result = run_once(name, topics=self.store,
                          ctx=self.context(name, checker=checker,
                                           task_kind="explorer"), max_steps=30)
        self.assertEqual(result["outcome"], "FAILED")
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(root.rounds.get("C2"), 2, root.failure_reason)

    def test_infra_does_not_burn_product_rounds(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        result = run_once(name, topics=self.store,
                          ctx=self.context(name, checker=self.checker_factory(infra=True)),
                          max_steps=5)
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(root.phase, "MICRO_PLANNING")
        self.assertNotIn("C1", root.rounds)
        self.assertNotEqual(result["outcome"], "FAILED")

    def test_c2_c3_receive_real_producer_identity(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        name = self.topic()
        calls = []
        fresh_flags = []
        def session(role, prompt, cwd, **kw):
            fresh_flags.append((role, bool(kw.get("fresh")), kw.get("toolsets")))
            cwd = Path(cwd)
            if role == "explorer":
                match = re.search(r"写集（软建议）：\[(.*?)\]", prompt)
                paths = re.findall(r"'([^']+)'", match.group(1)) if match else []
                for rel in paths:
                    (cwd / rel).write_text("research\n", encoding="utf-8")
            elif role == "executor":
                (cwd / "root.txt").write_text("root\n", encoding="utf-8")
            else:
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return SimpleNamespace(rc=0, out="DONE", model="producer-x")
        materials = []
        def checker(material, **kw):
            calls.append(kw)
            materials.append((kw.get("gate"), material, kw))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        ctx = QuadContext(self.store, name, "root", self.llm_factory(), session,
                          checker, max_check_rounds=2, max_units=10, max_depth=2)
        run_once(name, topics=self.store, ctx=ctx, max_steps=30)
        from agent_stack.flow import quad_runner as _QR
        single_family = len(_QR._available_model_families()) == 1
        for gate in ("execute", "assembly"):
            call = next(c for c in calls if c.get("gate") == gate)
            self.assertEqual(call.get("producer_model"), "producer-x")
            # 策略：standard 默认要求跨家族盲审（不以多家族配置为前提）；
            # 仅当环境恰好只有单家族可用时才显式降级为同家族隔离。
            if single_family:
                self.assertFalse(call.get("require_independent"))
                self.assertTrue(call.get("avoid_family"))
            else:
                self.assertTrue(call.get("require_independent"))
                self.assertFalse(call.get("avoid_family"))
        self.assertIn(("assembler", True, "file"), fresh_flags)
        self.assertIn(("executor", False, None), fresh_flags)
        e1_material = next(text for gate, text, _kw in materials if gate == "execute")
        e1_kw = next(kw for gate, _text, kw in materials if gate == "execute")
        self.assertIn("## Unit Goal", e1_material)
        self.assertIn("## Task Specs", e1_material)
        # 批D 去重：artifact/verify/diff 只在 evidence= 一份，
        # material 合同前置，不再重复占 checker 预算。
        self.assertNotIn("## Artifact Evidence\n```", e1_material)
        self.assertIn("Checker Contract", e1_material)
        e1_evidence = e1_kw.get("evidence", "")
        self.assertIn("## Artifact Evidence", e1_evidence)
        self.assertIn("## Verify Output", e1_evidence)
        self.assertIn("## Diff", e1_evidence)
        self.assertIn("+root", e1_evidence)
        self.assertIn("root.txt", e1_evidence)
        c3_material = next(text for gate, text, _kw in materials if gate == "assembly")
        c3_evidence = next(kw.get("evidence", "") for gate, _text, kw in materials
                           if gate == "assembly")
        c3_last_evidence = [kw.get("evidence", "") for gate, _text, kw in materials
                            if gate == "assembly"][-1]
        self.assertIn("# C3 Control-Plane Evidence", c3_material)
        self.assertIn("## evidence.json", c3_material)
        self.assertIn('"phase2"', c3_material)
        self.assertIn('"task_count"', c3_material)
        self.assertIn("Multi-task Unit", c3_material)
        self.assertNotIn("## Assembler Output", c3_material)
        for evidence in (c3_evidence, c3_last_evidence):
            self.assertIn("## Manifest", evidence)
            self.assertIn("## Task Runs", evidence)
            self.assertIn("## Phase 2 Verify Output", evidence)
        self.assertIn("root.txt", c3_last_evidence)
        macro_material = next(text for gate, text, _kw in materials if gate == "macro")
        self.assertIn("## Delivery Report", macro_material)
        self.assertIn("## Evidence", macro_material)
        macro_kw = next(kw for gate, _text, kw in materials if gate == "macro")
        # 批D：report/evidence 已在 material，evidence= 只补合同摘要。
        self.assertIn("Checker Contract", macro_kw.get("evidence", ""))
        self.assertNotIn("## Delivery Report", macro_kw.get("evidence", ""))
        final_material = next(text for gate, text, _kw in materials if gate == "final")
        self.assertIn("# Final Delivery Review", final_material)
        self.assertIn("## Root Report", final_material)
        final_kw = next(kw for gate, _text, kw in materials if gate == "final")
        self.assertIn("## Root Evidence", final_kw.get("evidence", ""))

    def test_stage_evidence_survives_long_inherit_context(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        root = qs.load("root")
        qs.update("root", expected_rev=root.rev,
                  inherit_context={"parent_report": "x" * 30000})
        captured = []
        def checker(material, **kw):
            captured.append((kw.get("gate"), material, kw))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        ctx = QuadContext(self.store, name, "root", self.llm_factory(),
                          self.session_factory(), checker,
                          max_check_rounds=2, max_units=10, max_depth=2)
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=30)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        e1_material = next(text for gate, text, _kw in captured if gate == "execute")
        e1_kw = next(kw for gate, _text, kw in captured if gate == "execute")
        self.assertIn("Checker Contract", e1_material)
        evidence = e1_kw.get("evidence", "")
        self.assertIn("## Verify Output", evidence)
        self.assertIn("## Diff", evidence)
        self.assertIn("+root", evidence)
        self.assertIn("root.txt", evidence)
        c3_kw_all = [kw for gate, _text, kw in captured if gate == "assembly"]
        c3_last = c3_kw_all[-1].get("evidence", "")
        self.assertIn("## Phase 2 Verify Output", c3_last)
        self.assertIn("root.txt", c3_last)
        final_kw = next(kw for gate, _text, kw in captured if gate == "final")
        self.assertIn("## Root Evidence", final_kw.get("evidence", ""))

    def test_c1_rejects_executor_without_verify_commands(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        name = self.topic()
        seen_gates = []
        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer", "purpose": "discover",
                     "goal": "root-research", "deliverable": "研究",
                     "write_set": ["root.research.md"], "verify_commands": []},
                    {"id": "build", "kind": "executor", "purpose": "build",
                     "goal": "root", "deliverable": "root.txt",
                     "write_set": ["root.txt"], "verify_commands": []},
                ]}
            return {"subdivide": False, "reason": "leaf", "children": []}
        def checker(material, **kw):
            seen_gates.append(kw.get("gate"))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        ctx = QuadContext(self.store, name, "root", llm, self.session_factory(),
                          checker, max_check_rounds=2, max_units=10, max_depth=2)
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=8)
        self.assertEqual(result["outcome"], "FAILED")
        root = self.QuadStore(self.store, name).load("root")
        self.assertIn("verify_commands", root.failure_reason or "")
        self.assertNotIn("plan", seen_gates)

    def test_independent_checker_flag_can_be_enabled(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        seen = []
        def checker(material, **kw):
            seen.append(kw)
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        from agent_stack.flow import quad_runner as QR
        ctx = self.context(name, checker=checker,
                           require_independent_checker=True)
        # 多家族可用（显式声明，不依赖本机 config/agents.json）
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a", "fam-b"}):
            run_once(name, topics=self.store, ctx=ctx, max_steps=30)
        for gate in ("execute", "assembly", "macro", "final"):
            call = next(c for c in seen if c.get("gate") == gate)
            self.assertTrue(call.get("require_independent"), gate)
            self.assertFalse(call.get("avoid_family"), gate)

    def test_all_units_share_one_project_workspace(self):
        from agent_stack.flow.quad_runner import run_once
        from agent_stack.flow import workspace as WS
        name = self.topic()
        children = [{"name": "u1", "goal": "u1"},
                    {"name": "u2", "goal": "u2"}]
        result = run_once(name, topics=self.store,
                          ctx=self.context(name, children=children), max_steps=60)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        ws = WS.topic_workspace(name)
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(Path(root.worktree), ws)
        for child in root.children_ids:
            self.assertEqual(Path(self.QuadStore(self.store, name)
                                  .load(child).worktree), ws)
        for rel in ("root.txt", "u1.txt", "u2.txt"):
            self.assertTrue((ws / rel).is_file(), rel)

    def test_disjoint_writes_run_in_parallel(self):
        from agent_stack.flow.quad_runner import run_once
        from agent_stack.flow import workspace as WS
        name = self.topic()
        barrier = threading.Barrier(2)

        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                return {"parallel_enabled": True, "max_parallel": 2,
                        "parallel_reason": "a 与 b 写集不相交且无依赖，可并行",
                        "tasks": [
                    {"id": "research", "kind": "explorer", "purpose": "discover",
                     "goal": "research", "deliverable": "研究结论",
                     "write_set": ["research.md"], "verify_commands": []},
                    {"id": "a", "kind": "executor", "purpose": "build",
                     "goal": "a", "deliverable": "a.txt",
                     "write_set": ["a.txt"], "verify_commands": ["test -s a.txt"],
                     "parallel": True},
                    {"id": "b", "kind": "executor", "purpose": "build",
                     "goal": "b", "deliverable": "b.txt",
                     "write_set": ["b.txt"], "verify_commands": ["test -s b.txt"],
                     "parallel": True},
                ]}
            return {"subdivide": False, "reason": "leaf", "children": []}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                (cwd / "research.md").write_text("research\n", encoding="utf-8")
            elif role == "executor":
                # 两个写集不相交的 task 必须能同时到达这里；串行会超时。
                barrier.wait(timeout=5)
                goal = re.search(r"本任务：(\S+)", prompt).group(1)
                (cwd / f"{goal}.txt").write_text(goal + "\n", encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        ctx = self.context(name)
        ctx.llm = llm
        ctx.session = session
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=30)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        ws = WS.topic_workspace(name)
        self.assertTrue((ws / "a.txt").is_file())
        self.assertTrue((ws / "b.txt").is_file())

    def test_wave_budget_pause_keeps_finished_sibling_result(self):
        """并行波里一个 task 撞预算硬闸时，已提交的兄弟 task 必须逐个落盘；
        否则放宽预算恢复后整波重跑：重复会话、重复提交。"""
        from agent_stack.flow import quad_runner as QR
        from agent_stack.flow.quad_runner import QuadContext
        from agent_stack.flow import workspace as WS
        name = self.topic()
        self.executing(name)
        qs = self.QuadStore(self.store, name)
        node = self.store.dir(name) / "nodes" / "root"
        node.mkdir(parents=True, exist_ok=True)
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "parallel_enabled": True, "max_parallel": 2,
            "tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": "root-research", "deliverable": "研究结论",
                 "write_set": ["research.md"], "verify_commands": []},
                {"id": "a", "kind": "executor", "purpose": "build",
                 "goal": "a", "deliverable": "a.txt", "write_set": ["a.txt"],
                 "verify_commands": ["test -s a.txt"], "parallel": True},
                {"id": "b", "kind": "executor", "purpose": "build",
                 "goal": "b", "deliverable": "b.txt", "write_set": ["b.txt"],
                 "verify_commands": ["test -s b.txt"], "parallel": True},
            ]}), encoding="utf-8")
        # 只够一次会话预留的调用预算：并行波里一个 task 通过预留并完成提交，
        # 另一个 task 的预留必然撞闸（QuadBudgetExceeded）。
        self.store.set_phase(name, "received", budget={"topic_max_calls": 1,
                             "topic_max_tokens": 0, "topic_max_active_wall_h": 0,
                             "max_total_units": 10})
        calls = {}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "executor":
                goal = re.search(r"本任务：(\S+)", prompt).group(1)
                calls[goal] = calls.get(goal, 0) + 1
                (cwd / f"{goal}.txt").write_text(goal + "\n", encoding="utf-8")
                return SimpleNamespace(rc=0, out="DONE", model="producer-x")
            if role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        ctx = QuadContext(self.store, name, "root", self.llm_factory(), session,
                          self.checker_factory(), max_check_rounds=2,
                          max_units=10, max_depth=2)
        with self.assertRaises(QR.QuadBudgetExceeded):
            QR._explore_or_execute(ctx, qs.load("root"))
        runs = json.loads((node / "task_runs.json").read_text(
            encoding="utf-8"))["tasks"]
        done = [tid for tid in ("a", "b")
                if runs.get(tid, {}).get("status") == "completed"]
        self.assertEqual(len(done), 1, runs)
        winner = done[0]
        loser = "b" if winner == "a" else "a"
        self.assertNotEqual(runs[loser].get("status"), "completed")
        events = [json.loads(line) for line in
                  (node / "events.jsonl").read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        done_ids = {e.get("task_id") for e in events
                    if e.get("event") == "unit.task.completed"}
        self.assertEqual(done_ids, {winner})
        ws = WS.topic_workspace(name)
        self.assertTrue((ws / f"{winner}.txt").is_file())
        self.assertEqual(list(calls), [winner])

        # 放宽预算后恢复：只补跑没完成的那个 task，已提交的不再重跑。
        self.store.set_phase(name, "received", budget={"topic_max_calls": 0,
                             "topic_max_tokens": 0, "topic_max_active_wall_h": 0,
                             "max_total_units": 10})
        result = QR.run_once(name, topics=self.store, ctx=ctx, max_steps=20)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        self.assertEqual(calls, {"a": 1, "b": 1})
        self.assertTrue((ws / "a.txt").is_file())
        self.assertTrue((ws / "b.txt").is_file())

    def test_parent_executes_with_child_deliverables(self):
        from agent_stack.flow.quad_runner import run_once
        from agent_stack.flow import workspace as WS
        name = self.topic()
        prompts = {}

        def tasks(goal, research, build, write):
            return {"mode": "executing", "tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": research, "deliverable": research + ".md",
                 "write_set": [research + ".md"], "verify_commands": []},
                {"id": "build", "kind": "executor", "purpose": "integrate",
                 "goal": build, "deliverable": write,
                 "write_set": [write], "verify_commands": ["test -s " + write]},
            ]}

        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
                if goal == "root":
                    return tasks("root", "root-research", "system-build", "system.txt")
                return tasks(goal, goal + "-research", goal + "-build",
                             goal + ".txt")
            goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
            if goal == "root":
                return _tree([_child("frontend"), _child("backend")],
                             reason="split")
            return {"subdivide": False, "reason": "leaf", "children": []}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                goal = re.search(r"本任务：(\S+)", prompt).group(1)
                (cwd / f"{goal}.md").write_text("research\n", encoding="utf-8")
            elif role == "executor":
                goal = re.search(r"本任务：(\S+)", prompt).group(1)
                prompts[goal] = prompt
                if goal == "system-build":
                    (cwd / "system.txt").write_text("system\n", encoding="utf-8")
                else:
                    part = goal.split("-", 1)[0]
                    (cwd / f"{part}.txt").write_text(part + "\n", encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        ctx = self.context(name)
        ctx.llm = llm
        ctx.session = session
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=80)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        ws = WS.topic_workspace(name)
        for rel in ("root-research.md", "frontend.txt", "backend.txt", "system.txt"):
            self.assertTrue((ws / rel).is_file(), rel)
        # 文件模式下任务上下文落在 prompts/task-*/TASK.md；内联模式在 prompt 本身。
        pack_root = self.store.dir(name) / "nodes"

        def _packs_containing(needle: str) -> str:
            chunks = []
            for path in pack_root.glob("*/prompts/task-*/TASK.md"):
                text = path.read_text(encoding="utf-8")
                if needle in text:
                    chunks.append(text)
            return "\n".join(chunks)

        self.assertIn("frontend", prompts["system-build"]
                      + _packs_containing("目标：system-build"))
        self.assertIn("backend", prompts["system-build"]
                      + _packs_containing("目标：system-build"))
        self.assertIn("parent_brief", prompts["frontend-build"]
                      + _packs_containing("目标：frontend-build"))
        self.assertIn("parent_brief", prompts["backend-build"]
                      + _packs_containing("目标：backend-build"))
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(set(root.checks), {"C1", "C2", "C3", "C4", "E1", "F1"})
        child_rows = {self.QuadStore(self.store, name).load(x).goal:
                      self.QuadStore(self.store, name).load(x)
                      for x in root.children_ids}
        contract = child_rows["frontend"].inherit_context.get("child_contract") or {}
        self.assertEqual(contract.get("kind"), "build")
        self.assertTrue(contract.get("deliverable"))
        self.assertTrue(contract.get("acceptance"))
        tree = self.QuadStore(self.store, name).tree_view("root")
        frontend_node = next(x for x in tree["children"] if x["goal"] == "frontend")
        self.assertEqual(frontend_node["child_contract"].get("kind"), "build")
        for child in root.children_ids:
            self.assertEqual(set(self.QuadStore(self.store, name).load(child).checks),
                             {"C1", "C2", "C3", "C4", "E1"})

    def test_same_path_writes_serialize(self):
        from agent_stack.flow.workspace import ensure_project_workspace, project_write_lock
        ws = ensure_project_workspace("lock-same")
        order = []
        def hold(tag):
            with project_write_lock(ws, ["same.txt"]):
                order.append(("enter", tag))
                time.sleep(0.15)
                order.append(("exit", tag))
        threads = [threading.Thread(target=hold, args=(x,)) for x in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(len(order), 4, order)
        self.assertIn(order[0][1], {"a", "b"})
        self.assertEqual(order[0][1], order[1][1], order)
        self.assertEqual(order[2][1], order[3][1], order)
        self.assertNotEqual(order[0][1], order[2][1], order)

    def test_different_topics_do_not_block_each_other(self):
        from agent_stack.flow.workspace import ensure_project_workspace, project_write_lock
        ws1 = ensure_project_workspace("lock-topic-a")
        ws2 = ensure_project_workspace("lock-topic-b")
        barrier = threading.Barrier(2)
        entered = []
        def hold(ws, tag):
            with project_write_lock(ws, ["same.txt"]):
                entered.append(tag)
                barrier.wait(timeout=5)
        threads = [threading.Thread(target=hold, args=(ws1, "a")),
                   threading.Thread(target=hold, args=(ws2, "b"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(sorted(entered), ["a", "b"], entered)

    def test_lock_file_replace_does_not_fence(self):
        """P2-2 边界：锁文件被外部删除/替换（新 inode）后，旧 holder 仍锁
        旧 inode，新进程能在新 inode 上同时拿到锁。

        这不是缺陷修复，而是把"单机可信进程 + 稳定锁目录、不删不换"的
        现有边界钉成回归：本仓 flock 没有 fencing token，跨机/网络 FS、
        锁文件替换、第三方直写都不在互斥保证内（见 workspace 三个锁的
        docstring）。正常同 inode 互斥由 test_same_path_writes_serialize
        等覆盖。
        """
        import hashlib
        from agent_stack.flow.workspace import ensure_project_workspace

        holder_script = (
            "import sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from agent_stack.flow import workspace as W\n"
            "kind, ws, rel = sys.argv[2], sys.argv[3], sys.argv[4]\n"
            "if kind == 'write':\n"
            "    cm = W.project_write_lock(ws, [rel])\n"
            "elif kind == 'commit':\n"
            "    cm = W.commit_lock(ws)\n"
            "else:\n"
            "    cm = W.repo_lock(ws)\n"
            "with cm:\n"
            "    print('READY', flush=True)\n"
            "    if '--acquire' in sys.argv:\n"
            "        print('ACQUIRED', flush=True)\n"
            "    else:\n"
            "        time.sleep(20)\n"
        )
        rel = "same.txt"
        for kind in ("write", "commit", "repo"):
            with self.subTest(kind=kind):
                ws = ensure_project_workspace(f"lock-replace-{kind}")
                if kind == "write":
                    lock_path = (
                        ws.parent / ".quad-locks"
                        / (hashlib.sha256(rel.encode()).hexdigest() + ".lock"))
                elif kind == "commit":
                    lock_path = ws.parent / ".quad-commit.lock"
                else:
                    lock_path = ws / ".git" / "pipeline.lock"
                holder = subprocess.Popen(
                    [sys.executable, "-c", holder_script,
                     str(ROOT / "src"), kind, str(ws), rel],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True)
                try:
                    ready = holder.stdout.readline()
                    self.assertEqual(
                        ready.strip(), "READY",
                        holder.stderr.read() if holder.stderr else "")
                    self.assertTrue(lock_path.exists())
                    old_ino = lock_path.stat().st_ino
                    # 外部替换为新 inode：先建临时文件再 os.replace 覆盖
                    # （语义同删除后重建），避免 unlink 后立刻新建时文件
                    # 系统复用同一 inode 号导致断言误报（Linux CI 实测）。
                    repl = lock_path.with_name(lock_path.name + ".replacement")
                    repl.write_text("", encoding="utf-8")
                    os.replace(repl, lock_path)
                    self.assertNotEqual(
                        lock_path.stat().st_ino, old_ino)
                    # 旧 holder 仍活着且锁旧 inode；新进程在新 inode 上
                    # 不应被阻塞（timeout 兜底，避免真的挂死测试）。
                    acq = subprocess.run(
                        [sys.executable, "-c", holder_script,
                         str(ROOT / "src"), kind, str(ws), rel,
                         "--acquire"],
                        capture_output=True, text=True, timeout=20)
                    self.assertEqual(
                        acq.returncode, 0,
                        f"{kind} 新 inode 加锁失败：{acq.stderr}")
                    self.assertIn("ACQUIRED", acq.stdout)
                finally:
                    holder.terminate()
                    try:
                        holder.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        holder.kill()
                        holder.wait(timeout=5)
                    if holder.stdout is not None:
                        holder.stdout.close()
                    if holder.stderr is not None:
                        holder.stderr.close()

    def test_staged_aggregation_defers_c3_until_all_tasks_ran(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        assembly_calls = []
        def checker(material, **kw):
            if kw.get("gate") == "assembly":
                assembly_calls.append(material)
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        ctx = self.context(name, checker=checker)
        roles = []
        base_session = ctx.session
        def session(role, *a, **kw):
            roles.append(role)
            return base_session(role, *a, **kw)
        ctx.session = session
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=40)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        # 探索后尚有 executor 未运行：阶段汇总不应调用 assembler 或 C3；
        # 只有全部任务完成后的最终聚合才调用一次 assembler 和 C3。
        self.assertEqual(len(assembly_calls), 1)
        self.assertEqual(roles.count("assembler"), 1)
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(root.rounds.get("C3", 0), 0)
        events = [json.loads(line) for line in (self.store.dir(name) / "nodes" / "root" / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(e.get("event") == "unit.assembly.staged_deferred" for e in events))
        self.assertFalse(any(e.get("event") == "unit.assembly.staged_fallback" for e in events))

    def test_c2_is_exploration_only_and_e1_is_execution(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        gates = []
        def checker(material, **kw):
            gates.append(kw.get("gate"))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}
        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer", "purpose": "discover",
                     "goal": "research", "deliverable": "research.md",
                     "write_set": ["research.md"], "verify_commands": []},
                    {"id": "build", "kind": "executor", "purpose": "build",
                     "goal": "build", "deliverable": "build.txt",
                     "write_set": ["build.txt"],
                     "verify_commands": ["test -s build.txt"]},
                ]}
            return {"subdivide": False, "reason": "leaf", "children": []}
        ctx = self.context(name, checker=checker)
        ctx.llm = llm
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=30)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        # 执行/汇总后的收尾是确定性决定，不再重复调 C4；终审只走唯一一次 F1。
        self.assertEqual(gates, ["plan", "discovery", "macro",
                                 "execute", "assembly", "final"])
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(set(root.checks), {"C1", "C2", "C3", "C4", "E1", "F1"})

    def test_dynamic_unit_budget_stops_at_resource_cap(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer",
                     "purpose": "discover", "goal": goal + "-research",
                     "deliverable": goal + " 的研究结论",
                     "write_set": [goal + ".research.md"],
                     "verify_commands": []},
                    {"id": "t", "kind": "executor", "purpose": "build",
                     "goal": goal, "deliverable": goal + ".txt",
                     "write_set": [goal + ".txt"],
                     "verify_commands": ["test -s " + goal + ".txt"]}]}
            goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
            if goal == "root":
                return _tree([_child("u1"), _child("u2"), _child("u3")],
                             reason="root")
            if goal == "u1":
                return _tree([_child("u1a"), _child("u1b")], reason="u1")
            return {"subdivide": False, "reason": "leaf", "children": []}
        ctx = self.context(name)
        ctx.llm = llm
        ctx.max_units = 4
        ctx.max_depth = 0
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=40)
        self.assertEqual(result["outcome"], "FAILED")
        reasons = [u.failure_reason for u in self.QuadStore(self.store, name).list()]
        self.assertTrue(any("Unit 预算不足" in r for r in reasons), reasons)

    def test_dynamic_depth_can_exceed_old_fixed_two(self):
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer",
                     "purpose": "discover", "goal": goal + "-research",
                     "deliverable": goal + " 的研究结论",
                     "write_set": [goal + ".research.md"],
                     "verify_commands": []},
                    {"id": "t", "kind": "executor", "purpose": "build",
                     "goal": goal, "deliverable": goal + ".txt",
                     "write_set": [goal + ".txt"],
                     "verify_commands": ["test -s " + goal + ".txt"]}]}
            goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
            if goal == "root":
                return _tree([_child("u1"), _child("u2")], reason="root")
            if goal == "u1":
                return _tree([_child("u1a"), _child("u1b")], reason="u1")
            if goal == "u1a":
                return _tree([_child("u1a1"), _child("u1a2")], reason="u1a")
            return {"subdivide": False, "reason": "leaf", "children": []}
        ctx = self.context(name)
        ctx.llm = llm
        ctx.max_units = 20
        ctx.max_depth = 0
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=120)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        goals = {u.goal: u for u in self.QuadStore(self.store, name).list()}
        self.assertIn("u1a1", goals)
        self.assertEqual(goals["u1a1"].phase, "COMPLETED")

    def test_committed_stray_file_is_accepted_optimistically(self):
        """write_set 降级为软指引：越界改动被真实记录并纳入交付清单，不再硬拒绝。"""
        from agent_stack.flow.quad_runner import run_once
        name = self.topic()
        result = run_once(name, topics=self.store,
                          ctx=self.context(name, stray=True), max_steps=30)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        ws = self.store.dir(name) / "workspace"
        self.assertTrue((ws / "extra.txt").is_file())
        node = self.store.dir(name) / "nodes" / "root"
        manifest = json.loads(
            (node / "phase3_aggregated" / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("extra.txt", [x["path"] for x in manifest["files"]])

    def test_runner_drives_quad_root_to_closed(self):
        from agent_stack.flow import quad_runner, runner
        from agent_stack.store.topic import TopicStore
        self.store = TopicStore(root=self.home / "runner-topics")
        name = self.topic()
        ctx = self.context(name)
        with patch.object(quad_runner, "default_context", return_value=ctx):
            for _ in range(40):
                runner.run_once(store=self.store)
        self.assertEqual(self.store.load(name).phase, "closed")
        self.assertEqual(self.store.load(name).terminal_outcome, "succeeded")

    def test_internal_quad_close_collects_deliverables(self):
        """内部 Quad Topic 不入回执箱，但根 Unit 终态同一拍必须收口交付包。"""
        from agent_stack.flow import quad_runner
        from agent_stack.flow import deliverables as DLV
        from agent_stack.store import delivery_outbox as O
        name = self.topic()
        result = quad_runner.run_once(name, topics=self.store,
                                      ctx=self.context(name), max_steps=40)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        t = self.store.load(name)
        self.assertEqual(t.phase, "closed")
        self.assertNotEqual(t.tag.origin, "external")
        manifest_path = DLV.delivery_dir(name) / DLV.MANIFEST
        self.assertTrue(manifest_path.is_file(), "内部 Quad Topic 关单未收口交付包")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        paths = [str(f.get("path") or "") for f in manifest.get("files") or []]
        self.assertIn("files/units/root/root.txt", paths, paths)
        self.assertEqual([r for r in O.list(topic=name, limit=10)], [])

    def test_failed_finalize_is_retried_by_runner(self):
        from agent_stack.flow import delivery_dispatch as DD, runner
        from agent_stack.store import delivery_outbox as O
        from agent_stack.store.topic import TopicStore
        store = TopicStore(root=self.home / ("recover-topics-" + self._testMethodName))
        name = "recover-" + self._testMethodName
        store.create(name, "目标：recover", self.tag_for(
            "external", submitted_by="tester", request_id="req-recover",
            reply_to="telegram:42"))
        store.set_phase(name, "closed", terminal_outcome="succeeded",
                        closed_reason="done")
        pending = store.dir(name) / "delivery-finalize-pending.json"
        marker = store.dir(name) / "delivery-finalized.json"
        with patch.object(DD, "_finalize_topic_locked",
                          side_effect=OSError("index unreadable")):
            with self.assertRaises(OSError):
                DD.finalize_topic(store, name, collect=False)
        self.assertTrue(pending.is_file())
        self.assertFalse(marker.is_file())
        saved = json.loads(pending.read_text(encoding="utf-8"))
        self.assertEqual(saved.get("attempts"), 1)
        self.assertIn("index unreadable", saved.get("last_error", ""))
        self.assertEqual(saved.get("collect"), False)
        env = {"AGENT_STACK_DELIVERY_OUTBOX": str(self.home / "recover-outbox")}
        with patch.dict(os.environ, env):
            runner.run_once(store=store)
            self.assertFalse(pending.exists())
            self.assertTrue(marker.is_file())
            rows = O.list(topic=name, limit=10)
            self.assertEqual(len(rows), 1, rows)
            self.assertEqual(rows[0].get("state"), O.DELIVERED)
            self.assertEqual(rows[0].get("request_id"), "req-recover")
            self.assertEqual(rows[0].get("reply_to"), "telegram:42")
            runner.run_once(store=store)
            self.assertEqual(len(O.list(topic=name, limit=10)), 1)

    def test_startup_reconcile_backfills_closed_topic_missing_manifest(self):
        """P0-2 启动对账：closed 且缺 manifest 的 Topic 补跑收集；
        已有清单幂等跳过，不重写。"""
        from agent_stack.flow import deliverables as DLV
        from agent_stack.flow import runner as R
        from agent_stack.store.topic import TopicStore
        self.store = TopicStore(
            root=self.home / ("recon-backfill-" + self._testMethodName))
        name = self.topic()
        self.store.set_phase(name, "closed", terminal_outcome="succeeded",
                             closed_reason="done")
        manifest = DLV.delivery_dir(name) / DLV.MANIFEST
        self.assertFalse(manifest.exists())
        n = R.reconcile_missing_delivery_manifests(self.store)
        self.assertEqual(n, 1)
        self.assertTrue(manifest.is_file())
        mtime_ns = manifest.stat().st_mtime_ns
        # 第二次：清单已存在，扫描即跳过，不重复收集/改写。
        self.assertEqual(R.reconcile_missing_delivery_manifests(self.store), 0)
        self.assertEqual(manifest.stat().st_mtime_ns, mtime_ns)

    def test_startup_reconcile_skips_open_and_workspaceless_topics(self):
        """不误伤：进行中 Topic 不碰；无 workspace 的 closed 历史 Topic
        无产物可收，跳过且不报错、不造空清单。"""
        import shutil
        from agent_stack.flow import deliverables as DLV
        from agent_stack.flow import runner as R
        from agent_stack.store.topic import TopicStore
        self.store = TopicStore(
            root=self.home / ("recon-skip-" + self._testMethodName))
        open_name = self.topic()  # received，有 workspace
        raw_name = "closed-no-workspace"
        self.store.create(raw_name, "目标：无工作区", self.tag_for("human"))
        self.store.set_phase(raw_name, "closed", terminal_outcome="failed")
        shutil.rmtree(self.store.dir(raw_name) / "workspace",
                      ignore_errors=True)
        n = R.reconcile_missing_delivery_manifests(self.store)
        self.assertEqual(n, 0)
        self.assertFalse(
            (DLV.delivery_dir(open_name) / DLV.MANIFEST).exists())
        self.assertFalse(
            (DLV.delivery_dir(raw_name) / DLV.MANIFEST).exists())

    def test_startup_reconcile_swallows_collection_errors(self):
        """对账是旁路：backfill 抛错时不向上传播，返回 0，不阻主循环。"""
        from agent_stack.flow import deliverables as DLV
        from agent_stack.flow import runner as R
        from agent_stack.store.topic import TopicStore
        self.store = TopicStore(
            root=self.home / ("recon-error-" + self._testMethodName))
        name = self.topic()
        self.store.set_phase(name, "closed", terminal_outcome="succeeded")
        with patch.object(DLV, "backfill",
                          side_effect=OSError("disk full (simulated)")):
            self.assertEqual(
                R.reconcile_missing_delivery_manifests(self.store), 0)

    def test_run_once_runs_startup_reconcile_at_most_once_per_process(self):
        """首个 tick 触发一次启动对账，后续 tick 不重复（进程内开关）。"""
        from agent_stack.flow import runner as R
        from agent_stack.store.topic import TopicStore
        old_flag = R._DELIVERY_STARTUP_RECONCILED
        R._DELIVERY_STARTUP_RECONCILED = False
        self.addCleanup(
            setattr, R, "_DELIVERY_STARTUP_RECONCILED", old_flag)
        empty = TopicStore(root=self.home / "recon-empty")
        with patch.object(
                R, "reconcile_missing_delivery_manifests",
                return_value=2) as recon:
            R.run_once(store=empty)
            R.run_once(store=empty)
        self.assertEqual(recon.call_count, 1)

    def test_console_and_cli_expose_quad_tree(self):
        from agent_stack.apps import console
        import flow
        name = self.topic()
        detail = console.topic_detail(self.store, name)
        self.assertEqual(detail["engine_version"], "quad_step_v1")
        self.assertEqual(detail["quad_tree"]["unit_id"], "root")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = flow.cmd_tree(type("Args", (), {"topic": name})(), store=self.store)
        self.assertEqual(rc, 0)
        self.assertIn("phase=INIT", buf.getvalue())

    def test_call_budget_pauses_and_resume_preserves_unit_phase(self):
        from agent_stack.flow import quad_runner
        name = self.topic()
        self.store.set_phase(name, "received", budget={"topic_max_calls": 2,
                             "topic_max_tokens": 0, "topic_max_active_wall_h": 0,
                             "max_total_units": 10})
        ctx = self.context(name)
        quad_runner.run_once(name, topics=self.store, ctx=ctx, max_steps=10)
        root = self.QuadStore(self.store, name).load("root")
        # 每个 Unit 都有探索任务；预算先卡在探索阶段。
        self.assertEqual(root.phase, "EXPLORING")
        self.assertEqual(root.usage["calls"], 2)
        self.assertEqual(self.store.load(name).phase, "paused")
        self.assertEqual(self.store.load(name).paused_by, "flow:budget")
        rev = root.rev
        self.store.set_phase(name, "running", paused_by="", paused_at_phase="",
                             control_state="active", budget_state="ok",
                             budget={"topic_max_calls": 10, "topic_max_tokens": 0,
                                     "topic_max_active_wall_h": 0, "max_total_units": 10})
        self.assertEqual(self.QuadStore(self.store, name).load("root").rev, rev)
        quad_runner.step(name, topics=self.store, ctx=ctx)
        self.assertEqual(self.QuadStore(self.store, name).load("root").phase,
                         "AGGREGATING")

    def test_token_budget_pauses_after_real_session_usage(self):
        from agent_stack.flow import quad_runner
        from agent_stack.flow.quad_runner import QuadContext
        name = self.topic()
        # planner + C1 checker 无 usage 时按估算 8000/次入账（不记 0），
        # 帽设为 16005：两次估算后剩 5，会话实际 6 顶破硬上限暂停。
        self.store.set_phase(name, "received", budget={"max_calls": 0,
                             "topic_max_tokens": 16005,
                             "topic_max_active_wall_h": 0,
                             "max_total_units": 10})
        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                match = re.search(r"写集（软建议）：\[(.*?)\]", prompt)
                for rel in (re.findall(r"'([^']+)'", match.group(1)) if match else []):
                    (cwd / rel).write_text("research\n", encoding="utf-8")
            elif role == "executor":
                (cwd / "root.txt").write_text("root\n", encoding="utf-8")
            else:
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return SimpleNamespace(rc=0, out="DONE", model="producer-x",
                                   input_tokens=3, output_tokens=3, elapsed=1.0)
        ctx = QuadContext(self.store, name, "root", self.llm_factory(), session,
                          self.checker_factory(), max_check_rounds=2,
                          max_units=10, max_depth=2)
        quad_runner.run_once(name, topics=self.store, ctx=ctx, max_steps=10)
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(root.usage["tokens_in"] + root.usage["tokens_out"],
                         16006)
        self.assertEqual(root.usage["estimated_tokens"], 16000)
        self.assertEqual(self.store.load(name).phase, "paused")

    def test_parallel_reservation_blocks_second_dispatch_and_settles(self):
        """硬预算闸负向：第一路预留占满 token 额度后，第二路并行派发
        必须 fail-closed 被拒（不能靠未结算一起冲过上限）；结算释放
        差额后额度归还、预留归零。wall 维度同理。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        self.store.set_phase(name, "received", budget={
            "topic_max_calls": 0, "topic_max_tokens": 1000,
            "topic_max_active_wall_h": 10 / 3600, "max_total_units": 10})
        ctx = self.context(name)
        root = ctx.store.load("root")
        first = QR._reserve_call(ctx, root, "executor",
                                 est_tokens=800, est_wall_s=8.0)
        self.assertEqual(first["tokens"], 800)
        usage = ctx.store.load("root").usage
        self.assertEqual(usage["reserved_tokens"], 800)
        self.assertEqual(usage["reserved_active_s"], 8.0)
        # 第二路估算 800 > 剩余 200：预留封顶到剩余仍可派发，但再来
        # 一路时剩余额度为 0，必须拒绝且不落 calls 账。
        second = QR._reserve_call(ctx, root, "executor",
                                  est_tokens=800, est_wall_s=8.0)
        self.assertEqual(second["tokens"], 200)
        calls_before = ctx.store.load("root").usage["calls"]
        with self.assertRaises(QR.QuadBudgetExceeded):
            QR._reserve_call(ctx, root, "executor",
                             est_tokens=100, est_wall_s=1.0)
        self.assertEqual(ctx.store.load("root").usage["calls"], calls_before)
        # 结算：实际小于估算，差额释放，预留归零，实际如实入账。
        QR._record_usage(ctx, root, tokens_in=100, tokens_out=50,
                         active_s=2.0, reservation=first)
        QR._record_usage(ctx, root, tokens_in=10, tokens_out=0,
                         active_s=1.0, reservation=second)
        usage = ctx.store.load("root").usage
        self.assertEqual(usage["reserved_tokens"], 0)
        self.assertEqual(usage["reserved_active_s"], 0.0)
        self.assertEqual(usage["tokens_in"] + usage["tokens_out"], 160)
        self.assertEqual(usage["active_s"], 3.0)
        # 释放后可再次派发。
        third = QR._reserve_call(ctx, root, "llm",
                                 est_tokens=100, est_wall_s=1.0)
        QR._settle_reservation(ctx, root, third, active_s=0.5)
        self.assertEqual(ctx.store.load("root").usage["reserved_tokens"], 0)

    def test_reservation_expiry_wall_clock_edges(self):
        """预留租约过期：时钟回拨不误判、过 TTL 回收、死 owner 立即回收。"""
        import os as _os
        from agent_stack.store import quad_common as QC
        live = {"created_at": 1000.0, "owner_pid": _os.getpid()}
        self.assertFalse(QC._reservation_expired(live, 1000.0 + 10))
        self.assertFalse(QC._reservation_expired(live, 1000.0 - 50))
        self.assertTrue(QC._reservation_expired(
            live, 1000.0 + QC.RESERVATION_TTL_S + 1))
        # 死 pid 立即回收仅在 POSIX 可判定：非 POSIX（如 Windows）下
        # _pid_alive fail-open 恒视为存活，只靠 TTL 回收，不做该断言。
        if os.name == "posix":
            dead = {"created_at": 1000.0, "owner_pid": 99999999}
            self.assertTrue(QC._reservation_expired(dead, 1000.0 + 1))

    def test_reservation_expiry_pid_reuse_start_token(self):
        """P1-2：pid 存活但启动令牌不一致（PID 被复用）可立即回收；
        取不到当前令牌时 fail-open（不据此判死）；无令牌旧记录保持原行为。"""
        import os as _os
        from unittest.mock import patch as _patch
        from agent_stack.store import quad_common as QC
        pid = _os.getpid()
        fresh = {"created_at": 1000.0, "owner_pid": pid}
        with _patch.object(QC, "_pid_start_token", return_value="boot-new"):
            # 令牌一致：存活且未过 TTL，不回收。
            same = dict(fresh, owner_start="boot-new")
            self.assertFalse(QC._reservation_expired(same, 1000.0 + 10))
            # 令牌不一致：旧 owner 的 pid 已被新进程复用，即使 pid 存活也回收。
            reused = dict(fresh, owner_start="boot-old")
            self.assertTrue(QC._reservation_expired(reused, 1000.0 + 10))
            # 令牌不一致但已过 TTL：TTL 先判定，结论同样是过期。
            self.assertTrue(QC._reservation_expired(
                reused, 1000.0 + QC.RESERVATION_TTL_S + 1))
        with _patch.object(QC, "_pid_start_token", return_value=None):
            # 取不到令牌（权限/ps 不可用）：fail-open，TTL 内不误杀在飞预留。
            unknown = dict(fresh, owner_start="boot-old")
            self.assertFalse(QC._reservation_expired(unknown, 1000.0 + 10))
            # 但 TTL 仍兜底。
            self.assertTrue(QC._reservation_expired(
                unknown, 1000.0 + QC.RESERVATION_TTL_S + 1))
        # 旧版本记录无 owner_start：不做令牌比对，pid 存活即保留。
        legacy = dict(fresh)
        with _patch.object(QC, "_pid_start_token", return_value="different"):
            self.assertFalse(QC._reservation_expired(legacy, 1000.0 + 10))
        # 死 pid 即便带令牌也立即回收（_pid_alive 先判）；非 POSIX 平台
        # _pid_alive fail-open 恒视为存活，跳过该断言（仍由 TTL 兜底）。
        if _os.name == "posix":
            dead = {"created_at": 1000.0, "owner_pid": 99999999,
                    "owner_start": "boot-x"}
            self.assertTrue(QC._reservation_expired(dead, 1000.0 + 1))

    def test_reservation_start_token_recorded_on_write(self):
        """预留写入时自动补 owner_start；显式传入的令牌保留；
        取不到时落空串（等价于无令牌旧记录，不阻断记账）。"""
        from unittest.mock import patch as _patch
        from agent_stack.store import quad_budget as QB
        reservations: dict = {}
        with _patch.object(QB, "_pid_start_token", return_value="tick-42"):
            QB._add_reservation(
                reservations, {},
                {"id": "r1", "owner_pid": 1234}, 10, 1.0)
        self.assertEqual(reservations["r1"]["owner_start"], "tick-42")
        self.assertEqual(reservations["r1"]["owner_pid"], 1234)
        # 显式令牌（跨进程创建）不被覆盖。
        QB._add_reservation(
            reservations, {},
            {"id": "r2", "owner_pid": 1234, "owner_start": "explicit"},
            10, 1.0)
        self.assertEqual(reservations["r2"]["owner_start"], "explicit")
        # 取不到令牌：空串且不抛。
        with _patch.object(QB, "_pid_start_token", return_value=None):
            QB._add_reservation(
                reservations, {}, {"id": "r3"}, 10, 1.0)
        self.assertEqual(reservations["r3"]["owner_start"], "")
        # 本机真实令牌：POSIX 上应为字符串；受限环境取不到时允许 None。
        from agent_stack.store import quad_common as QC
        real = QC._pid_start_token(os.getpid())
        self.assertTrue(real is None or isinstance(real, str))

    def test_settle_over_estimate_records_actual_and_pauses(self):
        """实际超过估算并越过硬上限：实际如实入账 + QuadBudgetExceeded，
        不藏账；预留同时释放干净。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        self.store.set_phase(name, "received", budget={
            "topic_max_calls": 0, "topic_max_tokens": 100,
            "topic_max_active_wall_h": 0, "max_total_units": 10})
        ctx = self.context(name)
        root = ctx.store.load("root")
        reservation = QR._reserve_call(ctx, root, "executor",
                                       est_tokens=40000, est_wall_s=300.0)
        # 估算被剩余额度封顶（小帽不误杀第一路）。
        self.assertEqual(reservation["tokens"], 100)
        with self.assertRaises(QR.QuadBudgetExceeded):
            QR._record_usage(ctx, root, tokens_in=90, tokens_out=30,
                             active_s=1.0, reservation=reservation)
        usage = ctx.store.load("root").usage
        self.assertEqual(usage["tokens_in"] + usage["tokens_out"], 120)
        self.assertEqual(usage["reserved_tokens"], 0)
        # 已越上限：新派发 fail-closed。
        with self.assertRaises(QR.QuadBudgetExceeded):
            QR._reserve_call(ctx, root, "llm", est_tokens=1, est_wall_s=0.0)

    def test_active_wall_budget_pauses_after_session(self):
        from agent_stack.flow import quad_runner
        from agent_stack.flow.quad_runner import QuadContext
        name = self.topic()
        self.store.set_phase(name, "received", budget={"topic_max_calls": 0,
                             "topic_max_tokens": 0, "topic_max_active_wall_h": 0.0001,
                             "max_total_units": 10})
        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                match = re.search(r"写集（软建议）：\[(.*?)\]", prompt)
                for rel in (re.findall(r"'([^']+)'", match.group(1)) if match else []):
                    (cwd / rel).write_text("research\n", encoding="utf-8")
            elif role == "executor":
                (cwd / "root.txt").write_text("root\n", encoding="utf-8")
            else:
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return SimpleNamespace(rc=0, out="DONE", model="producer-x", elapsed=1.0)
        ctx = QuadContext(self.store, name, "root", self.llm_factory(), session,
                          self.checker_factory(), max_check_rounds=2,
                          max_units=10, max_depth=2)
        quad_runner.run_once(name, topics=self.store, ctx=ctx, max_steps=10)
        self.assertGreaterEqual(self.QuadStore(self.store, name).load("root").usage["active_s"], 1.0)
        self.assertEqual(self.store.load(name).phase, "paused")
        self.assertEqual(self.store.load(name).budget_state, "suspended")

    def test_planner_budget_exceeded_is_not_rewrapped_as_infra(self):
        """规划调用的兜底 except 不能把预算硬闸（QuadInfra 子类）改写成普通
        QuadInfra：那会让 step 记成 infra 连败，而不是暂停预算等人工放行。"""
        from agent_stack.flow import quad_runner as QR
        budget = {"topic_max_calls": 1, "topic_max_tokens": 0,
                  "topic_max_active_wall_h": 0, "max_total_units": 10}
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        self.store.set_phase(name, "received", budget=budget)
        qs.adjust_usage("root", calls=1)  # 已用满 1 次；下一次预留即撞闸
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        ctx = self.context(name)
        with self.assertRaises(QR.QuadBudgetExceeded):
            QR._micro_planning(ctx, qs.load("root"))
        action, why = QR.step(name, topics=self.store, ctx=ctx)
        self.assertEqual(action, "stay")
        self.assertIn("budget", why)
        t = self.store.load(name)
        self.assertEqual(t.phase, "paused")
        self.assertEqual(t.paused_by, "flow:budget")
        self.assertEqual(t.budget_state, "suspended")
        root = qs.load("root")
        self.assertEqual(root.infra_streak, 0)
        self.assertEqual(root.phase, QuadPhase.MICRO_PLANNING.value)

        name2 = self.topic()
        qs2 = self.QuadStore(self.store, name2)
        self.store.set_phase(name2, "received", budget=budget)
        qs2.adjust_usage("root", calls=1)
        for phase in (QuadPhase.MICRO_PLANNING.value, QuadPhase.EXPLORING.value,
                      QuadPhase.AGGREGATING.value, QuadPhase.MACRO_PLANNING.value):
            qs2.transition("root", phase)
        ctx2 = self.context(name2)
        with self.assertRaises(QR.QuadBudgetExceeded):
            QR._macro_planning(ctx2, qs2.load("root"))

    def test_cancel_quad_child_pauses_root_without_rewriting_unit_phase(self):
        from agent_stack.flow import cancel_queue, runner
        from agent_stack.store.topic import TopicStore
        self.store = TopicStore(root=self.home / "cancel-topics")
        name = self.topic()
        q = self.QuadStore(self.store, name)
        child = q.create_children("root", [{"name": "u1", "goal": "u1"}])[0]
        req = cancel_queue.submit(self.store.dir(name) / "blackboard", child.unit_id,
                                  reason="test", by="unit-test")
        runner._route_container_phases(
            self.store, runner.Context(store=self.store, log=lambda m: None))
        self.assertEqual(self.store.load(name).phase, "paused")
        self.assertEqual(self.store.load(name).paused_by, "flow:manual")
        self.assertEqual(q.load(child.unit_id).phase, "INIT")
        rows = cancel_queue.view(self.store.dir(name) / "blackboard")
        self.assertEqual(rows[0]["status"], "done")
        self.assertEqual(rows[0]["request_id"], req["request_id"])

    def test_engine_router_rejects_legacy_topics_explicitly(self):
        from agent_stack.flow import engine_router, quad_runner
        name = self.topic()
        with patch.object(quad_runner, "step", return_value=("advance", "quad")) as qstep:
            self.assertEqual(engine_router.step(name, store=self.store),
                             ("advance", "quad"))
            qstep.assert_called_once()
        legacy = self.store.create("legacy-router", "old", self.tag_for("human"))
        self.store.set_phase(legacy.name, "received", unit_id="old-root",
                             root_topic_id="old-root")
        with self.assertRaises(engine_router.LegacyEngineRetiredError):
            engine_router.step(legacy.name, store=self.store)
        with self.assertRaises(engine_router.LegacyEngineRetiredError):
            engine_router.tree_view(legacy.name, store=self.store)

    def test_pause_cycles_recorded_on_pause_and_cleared_on_advance(self):
        """连续自暂停周期真实接线：预算暂停记 1；重复暂停不叠加；advance 清零。"""
        from agent_stack.flow import intake as INTAKE
        from agent_stack.flow import quad_runner
        name = self.topic()
        self.store.set_phase(name, "received", budget={"topic_max_calls": 2,
                             "topic_max_tokens": 0, "topic_max_active_wall_h": 0,
                             "max_total_units": 10})
        ctx = self.context(name)
        quad_runner.run_once(name, topics=self.store, ctx=ctx, max_steps=10)
        t = self.store.load(name)
        self.assertEqual(t.phase, "paused")
        self.assertEqual(t.paused_by, "flow:budget")
        self.assertEqual(
            int((t.rounds or {}).get(INTAKE.PAUSE_CYCLES, 0) or 0), 1,
            f"预算暂停未记 pause_cycles：{t.rounds}")
        # 恢复并放宽预算：下一步真 advance → 连续暂停周期清零
        self.store.set_phase(name, "running", paused_by="", paused_at_phase="",
                             control_state="active", budget_state="ok",
                             budget={"topic_max_calls": 10, "topic_max_tokens": 0,
                                     "topic_max_active_wall_h": 0, "max_total_units": 10})
        quad_runner.step(name, topics=self.store, ctx=ctx)
        t2 = self.store.load(name)
        self.assertEqual(
            int((t2.rounds or {}).get(INTAKE.PAUSE_CYCLES, 0) or 0), 0,
            f"advance 后 pause_cycles 未清零：{t2.rounds}")

        name3 = self.topic("infra")
        ctx3 = self.context(name3)
        quad_runner._pause_for_infra(ctx3, "root", 3, "测试")
        quad_runner._pause_for_infra(ctx3, "root", 3, "测试")
        t3 = self.store.load(name3)
        self.assertEqual(t3.paused_by, "flow:infra")
        self.assertEqual(
            int((t3.rounds or {}).get(INTAKE.PAUSE_CYCLES, 0) or 0), 1,
            f"重复 infra 暂停重复计周期：{t3.rounds}")

    def test_project_topic_paused_is_idempotent(self):
        """暂停投影稳态不重写 topic（updated_at/paused_at 不漂移）。"""
        from agent_stack.contracts import PausedBy
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        self.store.set_phase(name, "paused", paused_by=PausedBy.MANUAL.value,
                             paused_at_phase="received")
        ctx = self.context(name)
        QR._project_topic(ctx)
        t1 = self.store.load(name)
        with patch.object(self.store, "set_phase",
                          wraps=self.store.set_phase) as sp:
            QR._project_topic(ctx)
            QR._project_topic(ctx)
        self.assertEqual(sp.call_count, 0, "暂停投影稳态仍重写 topic")
        t2 = self.store.load(name)
        self.assertEqual((t2.paused_at, t2.updated_at),
                         (t1.paused_at, t1.updated_at))

    def test_project_topic_premarks_pending_before_terminal_finalize(self):
        """终态投影先落 pending 再翻相位：收口前被 kill 也能被对账捡起。"""
        from agent_stack.flow import quad_runner as QR
        from agent_stack.flow import delivery_dispatch as DD
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        root = qs.load("root")
        qs.transition("root", QuadPhase.FAILED.value, expected_rev=root.rev)
        ctx = self.context(name)
        pending = self.store.dir(name) / "delivery-finalize-pending.json"
        with patch.object(DD, "finalize_topic", side_effect=SystemExit("killed")):
            with self.assertRaises(SystemExit):
                QR._project_topic(ctx)
        self.assertEqual(self.store.load(name).phase, "failed")
        self.assertTrue(pending.is_file(),
                        "set_phase 后、收口前崩溃时必须已留下 pending 标记")
        out = DD.retry_pending_finalize(self.store)
        self.assertEqual(out.get("pending"), 1, out)
        self.assertFalse(pending.exists(), "对账成功后应清理 pending")
        self.assertTrue(
            (self.home / "deliverables" / name / "manifest.json").is_file())

    def test_wave_lead_and_fatal_are_deterministic(self):
        from itertools import permutations
        from agent_stack.flow import quad_runner as QR
        rows = [
            ("u1", ("stay", "子 Unit 等待依赖"), ""),
            ("u2", ("advance", "推进"), ""),
            ("u3", ("stay", "预算硬闸"), "budget"),
            ("u4", ("stay", "人工干预"), "pause"),
        ]
        leads = {QR._wave_lead(list(p))[0][0] for p in permutations(rows)}
        fatals = {QR._wave_fatal(list(p)) for p in permutations(rows)}
        self.assertEqual(leads, {"u2"}, "波首选结果随完成顺序漂移")
        self.assertEqual(fatals, {("u4", "pause")},
                         "致命 kind 裁决随完成顺序漂移（pause 优先于 budget）")
        stay_budget = [rows[0], rows[2]]
        self.assertEqual(
            {QR._wave_fatal(list(p)) for p in permutations(stay_budget)},
            {("u3", "budget")}, "单一致命 kind 裁决不稳定")

    def test_run_once_stops_on_unchanged_stay(self):
        """STAY 且树/投影/用量都没动 → 立即收手（不再空转 max_steps 次）。"""
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        self.store.set_phase(name, "paused", paused_by="flow:manual",
                             paused_at_phase="received")
        ctx = self.context(name)
        res = QR.run_once(name, topics=self.store, ctx=ctx, max_steps=10)
        self.assertEqual(res["steps"], 1, f"暂停 topic 空转：{res['steps']}")

        name2 = self.topic("gate")
        ctx2 = self.context(name2)
        with patch("agent_stack.runtime.capacity.wave_target",
                   return_value=(0, "资源闸门测试")):
            QR.step(name2, topics=self.store, ctx=ctx2)  # 首拍投影 received→running
            res2 = QR.run_once(name2, topics=self.store, ctx=ctx2, max_steps=10)
        self.assertEqual(res2["steps"], 1, f"容量闸暂缓仍空转：{res2['steps']}")
        self.assertEqual(self.store.load(name2).phase, "running")


    def test_direct_execution_mode_skips_c2_c3(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        name = self.topic()
        gates = []
        macro_prompts = []

        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                return {"execution_mode": "direct", "mode": "executing", "tasks": [
                    {"id": "build", "kind": "executor", "purpose": "build",
                     "goal": "root", "deliverable": "root.txt",
                     "write_set": ["root.txt"],
                     "verify_commands": ["test -s root.txt"]}]}
            macro_prompts.append(prompt)
            return {"subdivide": False, "reason": "leaf", "children": []}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "executor":
                (cwd / "root.txt").write_text("root\n", encoding="utf-8")
            return 0, "DONE"

        def checker(material, **kw):
            gates.append(kw.get("gate"))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = QuadContext(self.store, name, "root", llm, session, checker,
                          max_check_rounds=2, max_units=10, max_depth=2)
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=30)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        # direct 快车道：跳过 C2/C3 与执行后的宏观复审（收尾是确定性决定，
        # 根终审仍走 F1），只付 C1 计划审查 + F1 终审。
        self.assertEqual(gates, ["plan", "final"])
        self.assertEqual(macro_prompts, [], "direct 快车道不该再调 Macro-Planner")
        root = self.QuadStore(self.store, name).load("root")
        self.assertEqual(root.execution_mode, "direct")
        self.assertEqual(root.phase_mode, "REVERSE")

    def test_forward_only_container_generates_reverse_executor(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        name = self.topic()

        def llm(prompt, *, kind="", **kw):
            goal = prompt.split("目标：", 1)[1].split("\n", 1)[0].strip()
            if kind == "plan":
                if goal == "root":
                    # 正向只规划探索任务；反向整合 executor 等子节点交付后再生成。
                    return {"mode": "executing", "tasks": [
                        {"id": "research", "kind": "explorer", "purpose": "discover",
                         "goal": "root-research", "deliverable": "notes.md",
                         "write_set": ["root.research.md"], "verify_commands": []}]}
                return {"mode": "executing", "tasks": [
                    {"id": "research", "kind": "explorer", "purpose": "discover",
                     "goal": goal + "-research", "deliverable": "notes.md",
                     "write_set": [goal + ".research.md"], "verify_commands": []},
                    {"id": "build", "kind": "executor", "purpose": "build",
                     "goal": goal, "deliverable": goal + ".txt",
                     "write_set": [goal + ".txt"],
                     "verify_commands": ["test -s " + goal + ".txt"]}]}
            if goal == "root":
                return _tree([_child("u1"), _child("u2")], reason="split")
            return {"subdivide": False, "reason": "leaf", "children": []}

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            if role == "explorer":
                m = re.search(r"写集（软建议）：\[(.*?)\]", prompt)
                for rel in (re.findall(r"'([^']+)'", m.group(1)) if m else []):
                    (cwd / rel).write_text("research\n", encoding="utf-8")
            elif role == "executor":
                if "反向整合" in prompt:
                    target = cwd / "reverse" / "root" / "integration.md"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("integration\n", encoding="utf-8")
                else:
                    goal = re.search(r"本任务：(\S+)", prompt).group(1)
                    (cwd / (goal + ".txt")).write_text(goal + "\n", encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        ctx = QuadContext(self.store, name, "root", llm, session,
                          self.checker_factory(), max_check_rounds=2,
                          max_units=10, max_depth=2)
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=100)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        plan = json.loads((self.store.dir(name) / "nodes" / "root"
                           / "phase1_plan.json").read_text(encoding="utf-8"))
        self.assertTrue(any(t.get("id") == "reverse-integrate"
                            for t in plan["tasks"]), plan)
        self.assertTrue((self.store.dir(name) / "workspace" / "reverse" / "root"
                         / "integration.md").is_file())


    def test_standard_single_task_skips_redundant_c3_model_gate(self):
        from agent_stack.flow.quad_runner import QuadContext, run_once
        name = self.topic()
        gates = []

        def llm(prompt, *, kind="", **kw):
            if kind == "plan":
                return {"execution_mode": "standard", "mode": "executing",
                        "tasks": [{
                            "id": "build", "kind": "executor", "purpose": "build",
                            "goal": "root", "deliverable": "root.txt",
                            "write_set": ["root.txt"],
                            "verify_commands": ["test -s root.txt"]}]}
            return {"subdivide": False, "reason": "leaf", "children": []}

        def session(role, prompt, cwd, **kw):
            if role == "executor":
                (Path(cwd) / "root.txt").write_text("root\n", encoding="utf-8")
            elif role == "assembler":
                (Path(cwd) / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        def checker(material, **kw):
            gates.append(kw.get("gate"))
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = QuadContext(self.store, name, "root", llm, session, checker,
                          max_check_rounds=2, max_units=10, max_depth=2)
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=40)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        self.assertNotIn("assembly", gates)
        self.assertIn("execute", gates)
        self.assertIn("final", gates)

    def test_full_mode_forces_cross_family_and_single_family_warns_degrade(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        unit = qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        unit = qs.update("root", expected_rev=unit.rev, execution_mode="full")
        seen = []
        ctx = self.context(name, checker=lambda material, **kw: (
            seen.append(kw) or {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}))
        with patch.object(QR, "_available_model_families",
                          return_value={"fam-a", "fam-b"}):
            QR._check(ctx, qs.load("root"), "C1", "plan", "m", "producer")
        self.assertTrue(seen[-1]["require_independent"])
        self.assertFalse(seen[-1]["avoid_family"])
        with patch.object(QR, "_available_model_families", return_value={"fam-a"}):
            QR._check(ctx, qs.load("root"), "C1", "plan", "m", "producer")
        self.assertFalse(seen[-1]["require_independent"])
        events = [json.loads(x) for x in
                  (self.store.dir(name) / "nodes" / "root" / "events.jsonl")
                  .read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertTrue(any(e.get("event") == "unit.checker.family_degraded"
                            for e in events), events[-5:])

    def test_tier1_summary_merges_assembler_draft_and_canonical_facts(self):
        from agent_stack.flow import quad_runner as QR
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        ctx = self.context(name)
        node = self.store.dir(name) / "nodes" / "root"
        agg = node / "phase3_aggregated"
        agg.mkdir(parents=True, exist_ok=True)
        QR._write_unit_zones(
            ctx, qs.load("root"), agg=agg, manifest=[], run_rows={},
            report_text="## 结论\n确定性事实锚点", evidence_text="{}",
            assembler_draft="高密度核心结论：" + "要点" * 1200)
        summary = (node / "forward_out" / "summary.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(summary), 2048)
        self.assertIn("高密度核心结论", summary)
        self.assertIn("确定性事实锚点", summary)


    def test_cas_many_rolls_back_on_mid_batch_write_failure(self):
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        kids = qs.create_children("root", [
            {"unit_id": "a", "goal": "ga", "parent_id": "root"},
            {"unit_id": "b", "goal": "gb", "parent_id": "root"},
        ])
        revs = {u.unit_id: u.rev for u in kids}
        before = {u.unit_id: u.to_dict() for u in qs.list() if u.unit_id in revs}
        orig = qs._atomic_raw
        calls = [0]

        def flaky(path, raw):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("disk full (simulated)")
            return orig(path, raw)

        with patch.object(qs, "_atomic_raw", side_effect=flaky):
            with self.assertRaises(OSError):
                qs.cas_many(revs, {u: {"control_state": "paused"} for u in revs})
        # 第 1 次提交 a、第 2 次提交 b 失败、第 3 次回滚 a
        self.assertEqual(calls[0], 3)
        after = {u.unit_id: u.to_dict() for u in qs.list() if u.unit_id in revs}
        self.assertEqual(after, before)

    def test_cas_many_recovers_after_process_kill_mid_batch(self):
        """kill -9 打在逐文件写中途（不进 except）：下次读取按 marker 幂等回滚。"""
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        kids = qs.create_children("root", [
            {"unit_id": "a", "goal": "ga", "parent_id": "root"},
            {"unit_id": "b", "goal": "gb", "parent_id": "root"},
        ])
        before = {u.unit_id: u.to_dict() for u in qs.list()
                  if u.unit_id in {"a", "b"}}
        script = (
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[3])\n"
            "from agent_stack.store.topic import TopicStore\n"
            "from agent_stack.store.quad import QuadStore\n"
            "qs = QuadStore(TopicStore(sys.argv[1]), sys.argv[2])\n"
            "orig = qs._atomic_raw\n"
            "calls = [0]\n"
            "def flaky(path, raw):\n"
            "    calls[0] += 1\n"
            "    if calls[0] == 2:\n"
            "        os._exit(9)\n"
            "    return orig(path, raw)\n"
            "qs._atomic_raw = flaky\n"
            "qs.cas_many({'a': 0, 'b': 0},\n"
            "            {'a': {'control_state': 'paused'},\n"
            "             'b': {'control_state': 'paused'}})\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script, str(self.store.root), name,
             str(ROOT / "src")],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 9, proc.stderr)
        marker = qs.root / ".batch-transaction.json"
        self.assertTrue(marker.exists())
        # 不只是 list()：直接 load() 也必须先观察到已回滚的全旧状态
        self.assertEqual(qs.load("a").to_dict(), before["a"])
        self.assertEqual(qs.load("b").to_dict(), before["b"])
        self.assertFalse(marker.exists())
        after = {u.unit_id: u.to_dict() for u in qs.list()
                 if u.unit_id in {"a", "b"}}
        self.assertEqual(after, before)

    def test_reopen_many_rolls_back_all_units_on_mid_batch_failure(self):
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        kids = qs.create_children("root", [
            {"unit_id": "a", "goal": "ga", "parent_id": "root"},
            {"unit_id": "b", "goal": "gb", "parent_id": "root"},
        ])
        failed = {}
        for u in kids:
            rec = qs.transition(u.unit_id, QuadPhase.FAILED.value,
                                expected_rev=u.rev)
            failed[u.unit_id] = rec
        revs = {uid: rec.rev for uid, rec in failed.items()}
        epochs = {uid: rec.epoch for uid, rec in failed.items()}
        before = {u.unit_id: u.to_dict() for u in qs.list()
                  if u.unit_id in revs}
        orig = qs._atomic_raw
        calls = [0]

        def flaky(path, raw):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("disk full (simulated)")
            return orig(path, raw)

        with patch.object(qs, "_atomic_raw", side_effect=flaky):
            with self.assertRaises(OSError):
                qs.reopen_many(
                    revs, {uid: {} for uid in revs}, expected_epochs=epochs,
                    resume_phases={uid: QuadPhase.MICRO_PLANNING.value
                                   for uid in revs})
        after = {u.unit_id: u.to_dict() for u in qs.list() if u.unit_id in revs}
        self.assertEqual(after, before)
        self.assertFalse((qs.root / ".batch-transaction.json").exists())

    def _kill9_batch_half_commit(self, name, qs, before, revs, epochs,
                                 method, resume_phases):
        """子进程在批量提交写第 2 个 Unit 时 os._exit(9)（不进 except）；
        父进程随后 load/list 必须按 marker 幂等回滚到全旧状态。"""
        params = json.dumps({
            "method": method, "revs": revs, "epochs": epochs,
            "phases": resume_phases})
        script = (
            "import json, os, sys\n"
            "sys.path.insert(0, sys.argv[3])\n"
            "from agent_stack.store.topic import TopicStore\n"
            "from agent_stack.store.quad import QuadStore\n"
            "qs = QuadStore(TopicStore(sys.argv[1]), sys.argv[2])\n"
            "p = json.loads(sys.argv[4])\n"
            "orig = qs._atomic_raw\n"
            "calls = [0]\n"
            "def flaky(path, raw):\n"
            "    calls[0] += 1\n"
            "    if calls[0] == 2:\n"
            "        os._exit(9)\n"
            "    return orig(path, raw)\n"
            "qs._atomic_raw = flaky\n"
            "getattr(qs, p['method'])(\n"
            "    p['revs'], {u: {} for u in p['revs']},\n"
            "    expected_epochs=p['epochs'], resume_phases=p['phases'])\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script, str(self.store.root), name,
             str(ROOT / "src"), params],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 9, proc.stderr)
        marker = qs.root / ".batch-transaction.json"
        self.assertTrue(marker.exists())
        # 直接 load() 也必须先触发恢复并看到全旧状态。
        for uid in ("a", "b"):
            self.assertEqual(qs.load(uid).to_dict(), before[uid])
        self.assertFalse(marker.exists())
        after = {u.unit_id: u.to_dict() for u in qs.list()
                 if u.unit_id in {"a", "b"}}
        self.assertEqual(after, before)

    def test_reopen_many_recovers_after_process_kill_mid_batch(self):
        """kill -9 打在 reopen_many 逐文件写中途：marker 幂等回滚。"""
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.create_children("root", [
            {"unit_id": "a", "goal": "ga", "parent_id": "root"},
            {"unit_id": "b", "goal": "gb", "parent_id": "root"},
        ])
        failed = {}
        for u in qs.list():
            if u.unit_id not in {"a", "b"}:
                continue
            failed[u.unit_id] = qs.transition(
                u.unit_id, QuadPhase.FAILED.value, expected_rev=u.rev)
        revs = {uid: rec.rev for uid, rec in failed.items()}
        epochs = {uid: rec.epoch for uid, rec in failed.items()}
        before = {u.unit_id: u.to_dict() for u in qs.list()
                  if u.unit_id in {"a", "b"}}
        phases = {uid: QuadPhase.MICRO_PLANNING.value for uid in revs}
        self._kill9_batch_half_commit(
            name, qs, before, revs, epochs, "reopen_many", phases)

    def test_resume_many_recovers_after_process_kill_mid_batch(self):
        """kill -9 打在 resume_many 逐文件写中途：marker 幂等回滚。"""
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        qs.create_children("root", [
            {"unit_id": "a", "goal": "ga", "parent_id": "root"},
            {"unit_id": "b", "goal": "gb", "parent_id": "root"},
        ])
        paused = {}
        for u in qs.list():
            if u.unit_id not in {"a", "b"}:
                continue
            paused[u.unit_id] = qs.update(
                u.unit_id, control_state="paused",
                schedule_state="blocked", pause_id="kill-resume")
        revs = {uid: rec.rev for uid, rec in paused.items()}
        epochs = {uid: rec.epoch for uid, rec in paused.items()}
        before = {u.unit_id: u.to_dict() for u in qs.list()
                  if u.unit_id in {"a", "b"}}
        phases = {uid: QuadPhase.MICRO_PLANNING.value for uid in revs}
        self._kill9_batch_half_commit(
            name, qs, before, revs, epochs, "resume_many", phases)

    def test_corrupt_batch_transaction_marker_is_quarantined_not_fatal(self):
        name = self.topic()
        qs = self.QuadStore(self.store, name)
        kids = qs.create_children("root", [
            {"unit_id": "a", "goal": "ga", "parent_id": "root"},
        ])
        marker = qs.root / ".batch-transaction.json"
        marker.write_text("{not json", encoding="utf-8")
        units = {u.unit_id: u for u in qs.list()}
        self.assertIn("a", units)
        self.assertEqual(units["a"].rev, kids[0].rev)
        self.assertFalse(marker.exists())
        self.assertTrue(any("corrupt" in p.name for p in qs.root.glob(
            ".batch-transaction.corrupt.*.json")))

    def test_domain_branch_grounds_locally_with_research_child_units(self):
        from agent_stack.flow import quad_decomposition as QD
        from agent_stack.flow.quad_runner import run_once

        bad = {"subdivide": True, "children": [
            {"name": "a", "kind": "build"},
            {"name": "b", "kind": "build", "depends_on": ["a"]}]}
        self.assertIn("调研", QD.grounding_split_problem(bad))
        good = {"subdivide": True, "children": [
            {"name": "r", "kind": "discover"},
            {"name": "b", "kind": "build", "depends_on": ["r"]}]}
        self.assertEqual(QD.grounding_split_problem(good), "")
        no_dep = {"subdivide": True, "children": [
            {"name": "r", "kind": "discover"},
            {"name": "b", "kind": "build"}]}
        self.assertIn("依赖", QD.grounding_split_problem(no_dep))

        name = self.topic()
        surfaces = {
            "video-domain": ["video.mp4", "video-notes.md"],
            "audio-domain": ["audio.wav", "audio-notes.md"],
        }
        macro_calls: dict[str, int] = {}

        def llm(prompt, *, kind="", **kw):
            m = re.search(r"目标：([^\n]+)", prompt)
            goal = m.group(1).strip() if m else ""
            if kind == "plan":
                if goal == "root":
                    return {"mode": "exploring", "tasks": [
                        {"id": "discover", "kind": "explorer",
                         "purpose": "discover", "goal": "root-research",
                         "deliverable": "root-research.md",
                         "write_set": ["root-research.md"],
                         "verify_commands": []}]}
                if goal.endswith("-domain-research"):
                    return {"mode": "exploring", "tasks": [
                        {"id": "explore", "kind": "explorer",
                         "purpose": "discover", "goal": goal,
                         "deliverable": goal + ".md",
                         "write_set": [goal + ".md"],
                         "verify_commands": []}]}
                writes = surfaces.get(goal)
                if writes is None:
                    domain = goal.split("-domain", 1)[0]
                    writes = surfaces[domain + "-domain"]
                return {"execution_mode": "direct", "mode": "executing",
                        "tasks": [{
                            "id": "make", "kind": "executor",
                            "purpose": "build", "goal": goal,
                            "deliverable": "、".join(writes),
                            "write_set": list(writes),
                            "verify_commands": ["test -s " + writes[0]]}]}
            if kind == "macro":
                macro_calls[goal] = macro_calls.get(goal, 0) + 1
                if goal == "root":
                    return _tree([
                        {"name": "video", "goal": "video-domain",
                         "kind": "build",
                         "deliverable": "video.mp4、video-notes.md",
                         "acceptance": "video done",
                         "write_set": surfaces["video-domain"]},
                        {"name": "audio", "goal": "audio-domain",
                         "kind": "build",
                         "deliverable": "audio.wav、audio-notes.md",
                         "acceptance": "audio done",
                         "write_set": surfaces["audio-domain"]},
                    ], reason="domain split")
                if macro_calls[goal] == 1:
                    return {"subdivide": False, "reason": "clear",
                            "children": []}
                prefix = goal.split("-domain", 1)[0]
                writes = surfaces[prefix + "-domain"]
                return _tree([
                    {"name": prefix + "-research",
                     "goal": goal + "-research", "kind": "discover",
                     "deliverable": goal + "-research.md",
                     "acceptance": "local research grounded",
                     "write_set": [goal + "-research.md"]},
                    {"name": prefix + "-build",
                     "goal": goal + "-build", "kind": "build",
                     "deliverable": "、".join(writes),
                     "acceptance": "domain delivered",
                     "write_set": list(writes),
                     "depends_on": [prefix + "-research"]},
                ], reason="local grounding")
            raise AssertionError(kind)

        def session(role, prompt, cwd, **kw):
            cwd = Path(cwd)
            match = re.search(r"写集（软建议）：\[(.*?)\]", prompt)
            paths = re.findall(r"'([^']+)'", match.group(1)) if match else []
            if role in {"executor", "explorer"}:
                for rel in paths:
                    p = cwd / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(role + "\n", encoding="utf-8")
            elif role == "assembler":
                (cwd / "report.md").write_text("summary\n", encoding="utf-8")
            return 0, "DONE"

        ctx = self.context(name, max_depth=4)
        ctx.llm = llm
        ctx.session = session
        result = run_once(name, topics=self.store, ctx=ctx, max_steps=120)
        self.assertEqual(result["outcome"], "COMPLETED", result)
        units = {u.unit_id: u for u in self.QuadStore(self.store, name).list()}
        root = units["root"]
        self.assertEqual(len(root.children_ids), 2)
        for cid in root.children_ids:
            dom = units[cid]
            kids = [units[k] for k in dom.children_ids]
            self.assertTrue(any(
                str((u.spec or {}).get("kind") or "") == "discover"
                for u in kids),
                [u.spec for u in kids])
            self.assertTrue(any(
                str((u.spec or {}).get("kind") or "") == "build"
                for u in kids), [u.spec for u in kids])
            dom_events = (self.store.dir(name) / "nodes" / cid /
                          "events.jsonl").read_text(encoding="utf-8")
            self.assertIn("unit.mode.grounded_required", dom_events)
            self.assertIn("unit.grounding.rejected", dom_events)
            self.assertIn("unit.children.superseded_parent_tasks", dom_events)
        # 外部检索能力对发现型 Unit 可见（能力审计事件，web_search=True）。
        caps = []
        for path in (self.store.dir(name) / "nodes").glob("*/events.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if '"unit.session.capabilities"' in line:
                    caps.append(json.loads(line))
        self.assertTrue(any(c.get("role") == "explorer"
                            and c.get("web_search") is True for c in caps),
                        caps)


class StateMatrixTests(unittest.TestCase):
    """F2/ADR-0009：三轴状态合法性矩阵全枚举（正向 + 负向）+ 旧记录巡检。

    判断只有一处（contracts.unit.validate_state）；LEGAL_STATES 由同一规则
    展开，本套件钉住 9 phase × 4 schedule × 6 control = 216 组合的每一个：
    集合内⇒无违规、集合外⇒有违规且命中对应规则号。
    """

    def test_full_enumeration_matches_legal_states(self):
        from agent_stack.contracts import unit as CU
        phases = [p.value for p in CU.QuadPhase]
        scheds = [s.value for s in CU.ScheduleState]
        ctrls = [c.value for c in CU.ControlState]
        self.assertEqual((len(phases), len(scheds), len(ctrls)), (9, 4, 6))
        seen = 0
        for p in phases:
            for s in scheds:
                for c in ctrls:
                    seen += 1
                    bad = CU.validate_state(p, s, c)
                    legal = (p, s, c) in CU.LEGAL_STATES
                    self.assertEqual(bad == [], legal,
                                     f"{p}/{s}/{c} bad={bad} legal={legal}")
        self.assertEqual(seen, 216)
        self.assertGreater(len(CU.LEGAL_STATES), 0)
        self.assertLess(len(CU.LEGAL_STATES), 216)

    def test_known_illegal_combinations_rejected(self):
        from agent_stack.contracts import unit as CU
        cases = [
            ("EXECUTING", "ready", "paused", "R4"),
            ("EXECUTING", "running", "paused", "R6"),
            ("COMPLETED", "ready", "running", "R2"),
            ("FAILED", "blocked", "running", "R2"),
            ("EXECUTING", "done", "running", "R3"),
            ("EXECUTING", "ready", "retired", "R5"),
            ("COMPLETED", "done", "replanning", "R7"),
            ("BOGUS", "ready", "running", "R1"),
            ("EXECUTING", "bogus", "running", "R1"),
            ("EXECUTING", "ready", "bogus", "R1"),
        ]
        for p, s, c, code in cases:
            bad = CU.validate_state(p, s, c)
            self.assertTrue(any(v.startswith(code) for v in bad),
                            f"{p}/{s}/{c} 应命中 {code} -> {bad}")

    def test_known_legal_combinations_accepted(self):
        from agent_stack.contracts import unit as CU
        legal = [
            ("INIT", "ready", "running"), ("MICRO_PLANNING", "ready", "running"),
            ("EXECUTING", "running", "running"),
            ("EXECUTING", "running", "replanning"),
            ("EXECUTING", "blocked", "running"),
            ("EXECUTING", "blocked", "requested"),
            ("EXECUTING", "blocked", "pausing"),
            ("EXECUTING", "blocked", "paused"),
            ("WAITING_CHILDREN", "blocked", "running"),
            ("EXECUTING", "done", "retired"),
            ("COMPLETED", "done", "running"), ("FAILED", "done", "running"),
            ("COMPLETED", "done", "retired"),
            ("INIT", "blocked", "paused"),
            ("MACRO_PLANNING", "ready", "running"),
        ]
        for p, s, c in legal:
            self.assertEqual(CU.validate_state(p, s, c), [], f"{p}/{s}/{c}")

    def test_from_dict_stays_lenient_and_state_violations_reports(self):
        from agent_stack.contracts import unit as CU
        ok = CU.QuadUnit.from_dict({
            "unit_id": "u", "topic_id": "t", "parent_id": None, "goal": "g",
            "phase": "COMPLETED", "schedule_state": "ready"})
        self.assertEqual(ok.schedule_state, "done")  # 既有归一不变
        self.assertEqual(ok.state_violations(), [])
        legacy = CU.QuadUnit.from_dict({
            "unit_id": "u", "topic_id": "t", "parent_id": None, "goal": "g",
            "phase": "EXECUTING", "schedule_state": "ready",
            "control_state": "paused"})
        # 兼容口径：from_dict 不因新规则拒收旧记录；巡检能报出规则号，不自动改
        self.assertTrue(any("R4" in v for v in legacy.state_violations()))

    def test_audit_unit_states_reports_without_modifying(self):
        from agent_stack.contracts import unit as CU
        rows = [
            {"unit_id": "ok1", "phase": "EXECUTING",
             "schedule_state": "running", "control_state": "running"},
            {"unit_id": "ok2", "phase": "COMPLETED",
             "schedule_state": "done", "control_state": "running"},
            {"unit_id": "old_terminal_paused", "phase": "FAILED",
             "schedule_state": "done", "control_state": "paused"},
            {"unit_id": "ghost", "phase": "EXECUTING",
             "schedule_state": "done", "control_state": "running"},
            {"unit_id": "broken", "phase": "??",
             "schedule_state": "ready", "control_state": "running"},
        ]
        snap = json.loads(json.dumps(rows))
        rep = CU.audit_unit_states(rows)
        self.assertEqual(rep["checked"], 5)
        self.assertEqual([v["unit_id"] for v in rep["violations"]],
                         ["old_terminal_paused", "ghost", "broken"])
        self.assertEqual(rows, snap)  # 只报告不改


@unittest.skipIf(os.name == "nt", "POSIX 解释器归一；Windows 保留 python 原样")
class VerifyInterpreterNormalizationTests(unittest.TestCase):
    """验收命令归一只能改命令位的解释器词，不能改脚本字面量/heredoc。"""

    def test_only_command_positions_are_rewritten(self):
        from agent_stack.flow import workspace as WS
        norm = WS._normalize_verify_command
        self.assertEqual(norm("python -m unittest"), "python3 -m unittest")
        self.assertEqual(norm("pytest -q"), "python3 -m pytest -q")
        self.assertEqual(
            norm("cd sub && python -m unittest && pytest -q"),
            "cd sub && python3 -m unittest && python3 -m pytest -q")
        # 参数 / 引号内 / echo 字面量不能动
        self.assertEqual(norm("echo python pytest"),
                         "echo python pytest")
        self.assertEqual(norm("""python -c "print('python pytest')\""""),
                         """python3 -c "print('python pytest')\"""")

    def test_heredoc_body_is_never_rewritten(self):
        from agent_stack.flow import workspace as WS
        norm = WS._normalize_verify_command
        cmd = ("python - <<'PY'\n"
               "assert {'word': 'python'}['word'] == 'python'\n"
               "assert 'pytest' == 'pytest'\n"
               "PY\n"
               "echo python")
        expected = ("python3 - <<'PY'\n"
                    "assert {'word': 'python'}['word'] == 'python'\n"
                    "assert 'pytest' == 'pytest'\n"
                    "PY\n"
                    "echo python")
        self.assertEqual(norm(cmd), expected)


class CheckerUnitGoalScopeTests(unittest.TestCase):
    """子 Unit 的闸门目标必须写明授权边界，不能拿根任务书要求子单元全包。"""

    def test_child_goal_declares_scope_and_parent_brief(self):
        from types import SimpleNamespace
        from agent_stack.flow import quad_runner as QR
        root = SimpleNamespace(unit_id="root", goal="完成 alpha 和 beta 两个子项目")
        child = SimpleNamespace(unit_id="child", goal="完成 alpha 子项目")
        root_text = QR._checker_unit_goal(root, "root")
        self.assertEqual(root_text, "当前 Unit 目标：完成 alpha 和 beta 两个子项目")
        self.assertNotIn("子单元", root_text)
        child_text = QR._checker_unit_goal(child, "root")
        self.assertIn("当前 Unit 目标：完成 alpha 子项目", child_text)
        self.assertIn("子单元", child_text)
        self.assertIn("不能因为本单元未独立覆盖根任务书", child_text)
        self.assertIn("父级整合", child_text)

    def test_child_goal_is_truncated(self):
        from types import SimpleNamespace
        from agent_stack.flow import quad_runner as QR
        huge = SimpleNamespace(unit_id="c", goal="目" * 2000)
        text = QR._checker_unit_goal(huge, "root")
        self.assertIn("当前 Unit 目标：", text)
        self.assertLess(len(text), 1300)


class DeadAttemptSnapshotTests(unittest.TestCase):
    """超时/异常中断前的工作区快照：产物不再随 worktree 清理一起消失。"""

    @staticmethod
    def _ctx(td: Path):
        events = []
        topics = SimpleNamespace(dir=lambda topic: td / topic)
        ctx = SimpleNamespace(
            topics=topics, topic="t1",
            store=SimpleNamespace(
                append_event=lambda uid, ev: events.append((uid, ev))))
        return ctx, events

    def test_preserve_dead_attempt_copies_changed_files_and_manifest(self):
        from agent_stack.flow import quad_runner as QR
        from agent_stack.flow import workspace as WS
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            wd = td / "wd"
            (wd / "sub").mkdir(parents=True)
            (wd / "a.txt").write_text("partial-output", encoding="utf-8")
            (wd / "sub" / "b.txt").write_text("more", encoding="utf-8")
            ctx, events = self._ctx(td)
            u = SimpleNamespace(unit_id="u1", epoch=2)
            with patch.object(WS, "changed_files",
                              return_value=["a.txt", "sub/b.txt", "missing.txt"]):
                dest = QR._preserve_dead_attempt(
                    ctx, u, {"id": "t1"}, wd, isolated=True, reason="QueryTimeout: 900s")
            self.assertIsNotNone(dest)
            dest_path = Path(dest)
            self.assertIn("dead_attempts", str(dest_path))
            self.assertEqual((dest_path / "files" / "a.txt").read_text(
                encoding="utf-8"), "partial-output")
            self.assertEqual((dest_path / "files" / "sub" / "b.txt").read_text(
                encoding="utf-8"), "more")
            manifest = json.loads((dest_path / "manifest.json").read_text(
                encoding="utf-8"))
            self.assertEqual(manifest["task_id"], "t1")
            self.assertIn("QueryTimeout", manifest["reason"])
            self.assertIn("a.txt", manifest["copied"])
            self.assertIn("missing.txt", manifest["skipped"])
            self.assertTrue(any(ev.get("event") == "unit.task.dead_attempt.preserved"
                                for _uid, ev in events))

    def test_preserve_dead_attempt_no_changes_returns_none(self):
        from agent_stack.flow import quad_runner as QR
        from agent_stack.flow import workspace as WS
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            wd = td / "wd"
            wd.mkdir()
            ctx, events = self._ctx(td)
            u = SimpleNamespace(unit_id="u1", epoch=0)
            with patch.object(WS, "changed_files", return_value=[]):
                dest = QR._preserve_dead_attempt(ctx, u, {"id": "t1"}, wd)
            self.assertIsNone(dest)
            self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
