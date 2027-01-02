#!/usr/bin/env python3
"""验证命令确定性重绑与根级合同固化/隐藏判据接线单测。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts.brief import validate_brief  # noqa: E402
from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.flow import quad_runner_aggregation as QA  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402
from agent_stack.flow import workspace as WS  # noqa: E402
from agent_stack.flow import task_brief as TB  # noqa: E402
from agent_stack.flow.verify_rebind import (  # noqa: E402
    extract_tool_hints,
    probe_and_rebind_plan,
)
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

HEAVY_VAGUE = (
    "重构并升级现有平台架构，做端到端系统迁移与集成，"
    "提升整体工程质量与可维护性"
)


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


def _events(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(
        encoding="utf-8").splitlines() if x.strip()]


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _quoted_executable(exe: str) -> str:
    """与 verify_rebind._quote_executable 同口径，含空格或引号时加引号。"""
    if any(ch.isspace() or ch in "\"'" for ch in exe):
        return '"' + exe.replace('"', '\\"') + '"'
    return exe


def _plan(*commands: str, task_id: str = "build", kind: str = "executor") -> dict:
    return {"schema": "micro_plan_v2", "tasks": [{
        "id": task_id, "kind": kind, "goal": "goal",
        "deliverable": "artifact.txt", "write_set": ["artifact.txt"],
        "verify_commands": list(commands), "rubric": []}]}


def _no_python_which():
    real = shutil.which

    def fake(cmd, *args, **kwargs):
        if Path(str(cmd)).name in {"python3", "python", "py"}:
            return None
        return real(cmd, *args, **kwargs)
    return fake


class ProbeAndRebindTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="verify-rebind-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.ws = self.home / "workspace"
        self.ws.mkdir(parents=True)

    def test_env_prefix_skipped_and_tail_preserved(self) -> None:
        _executable(self.ws / "bin" / "check_tool")
        tail = ' -c "assert 1 == 1" | tee out.txt && echo done'
        cmd = "PYTHONPATH=src EXTRA='a b' check_tool" + tail
        plan = _plan(cmd)
        new_plan, audit = probe_and_rebind_plan(
            plan, self.ws, tool_hints={"check_tool": "./bin/check_tool"})
        expected = "PYTHONPATH=src EXTRA='a b' ./bin/check_tool" + tail
        self.assertEqual(new_plan["tasks"][0]["verify_commands"], [expected])
        self.assertEqual(plan["tasks"][0]["verify_commands"], [cmd])
        self.assertEqual(len(audit), 1)
        self.assertEqual(set(audit[0]), {"task_id", "before", "after", "reason"})
        self.assertEqual(audit[0]["task_id"], "build")
        self.assertEqual(audit[0]["before"], cmd)
        self.assertEqual(audit[0]["after"], expected)
        self.assertEqual(audit[0]["reason"], "tool_hints")

    def test_workspace_relative_hit(self) -> None:
        _executable(self.ws / "bin" / "lint_probe")
        _executable(self.ws / ".agent-stack" / "verify" / "check.py")
        bare = "lint_probe --strict && test -f artifact.txt"
        present = "./.agent-stack/verify/check.py --mode fast"
        plan = _plan(bare, present)
        new_plan, audit = probe_and_rebind_plan(plan, self.ws)
        cmds = new_plan["tasks"][0]["verify_commands"]
        self.assertEqual(cmds[0], "bin/lint_probe --strict && test -f artifact.txt")
        self.assertEqual(cmds[1], present)
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["reason"], "workspace_relative")

    def test_tool_hints_hit_and_unreachable_hint_ignored(self) -> None:
        _executable(self.ws / "tools" / "nested" / "probe")
        plan = _plan("probe --check", "ghost --assert")
        hints = {"probe": {"path": "./tools/nested/probe"},
                 "ghost": "./tools/missing_probe"}
        new_plan, audit = probe_and_rebind_plan(plan, self.ws, tool_hints=hints)
        self.assertEqual(new_plan["tasks"][0]["verify_commands"],
                         ["./tools/nested/probe --check", "ghost --assert"])
        self.assertEqual([a["reason"] for a in audit], ["tool_hints"])

    def test_python3_to_sys_executable(self) -> None:
        tail = ' -m unittest tests.test_x -v | tee log.txt; assert True'
        cmd = "PYTHONPATH=src python3" + tail
        with patch("agent_stack.flow.verify_rebind.shutil.which",
                   side_effect=_no_python_which()):
            new_plan, audit = probe_and_rebind_plan(_plan(cmd), self.ws)
        expected = "PYTHONPATH=src " + _quoted_executable(sys.executable) + tail
        self.assertEqual(new_plan["tasks"][0]["verify_commands"], [expected])
        self.assertEqual(audit[0]["reason"], "sys.executable")
        self.assertEqual(audit[0]["after"], expected)

    def test_python3_to_which_alias_when_no_sys_executable(self) -> None:
        alias = str(_executable(self.home / "alt" / "python"))
        tail = ' -c "assert 1"'
        with patch("agent_stack.flow.verify_rebind.shutil.which",
                   side_effect=lambda cmd, *a, **k: (
                       alias if str(cmd) == "python" else None)), \
                patch("agent_stack.flow.verify_rebind.sys.executable", ""):
            new_plan, audit = probe_and_rebind_plan(
                _plan("python3" + tail), self.ws)
        self.assertEqual(new_plan["tasks"][0]["verify_commands"],
                         [alias + tail])
        self.assertEqual(audit[0]["reason"], "which_alias")

    def test_shutil_which_hit_unchanged(self) -> None:
        cmd = 'python3 -c "from pathlib import Path; assert Path(\'done.txt\').is_file()"'
        with patch("agent_stack.flow.verify_rebind.shutil.which",
                   return_value="/usr/bin/python3"):
            new_plan, audit = probe_and_rebind_plan(_plan(cmd), self.ws)
        self.assertEqual(new_plan["tasks"][0]["verify_commands"], [cmd])
        self.assertEqual(audit, [])

    def test_args_pipes_asserts_fidelity_and_idempotency(self) -> None:
        _executable(self.ws / "bin" / "probe")
        cmd = (
            "PYTHONPATH=src probe --flag 'a b' | tee run.log && "
            "echo pipe | grep -q keep  "
        )
        cmd2 = 'python3 -c "assert 1 == 1 && assert \'keep\' in \'keep\'"'
        plan = _plan(cmd, cmd2)
        with patch("agent_stack.flow.verify_rebind.shutil.which",
                   side_effect=_no_python_which()):
            first, first_audit = probe_and_rebind_plan(
                plan, self.ws, tool_hints={})
            second, second_audit = probe_and_rebind_plan(
                first, self.ws, tool_hints={})
        self.assertEqual(len(first_audit), 2)
        after = first["tasks"][0]["verify_commands"][0]
        after2 = first["tasks"][0]["verify_commands"][1]
        self.assertTrue(after.startswith("PYTHONPATH=src bin/probe --flag 'a b' | tee run.log && "))
        self.assertTrue(after.endswith("echo pipe | grep -q keep  "))
        self.assertEqual(
            after2,
            _quoted_executable(sys.executable)
            + ' -c "assert 1 == 1 && assert \'keep\' in \'keep\'"')
        self.assertEqual(first, second)
        self.assertEqual(second_audit, [])
        self.assertEqual(plan["tasks"][0]["verify_commands"], [cmd, cmd2])

    def test_completed_and_explorer_tasks_skipped(self) -> None:
        _executable(self.ws / "bin" / "probe")
        plan = {
            "schema": "micro_plan_v2",
            "task_runs": {"done": {"status": "completed"}},
            "tasks": [
                {"id": "done", "kind": "executor",
                 "verify_commands": ["probe --assert"]},
                {"id": "explore", "kind": "explorer",
                 "verify_commands": ["probe --assert"]},
                {"id": "pending", "kind": "executor",
                 "verify_commands": ["probe --assert"]},
            ]}
        new_plan, audit = probe_and_rebind_plan(plan, self.ws)
        commands = [t["verify_commands"][0] for t in new_plan["tasks"]]
        self.assertEqual(commands, ["probe --assert", "probe --assert",
                                    "bin/probe --assert"])
        self.assertEqual([a["task_id"] for a in audit], ["pending"])

    def test_extract_tool_hints(self) -> None:
        _executable(self.ws / "venv" / "bin" / "check_it")
        agg = self.home / "topics" / "t1" / "nodes" / "root" / "phase3_aggregated"
        agg.mkdir(parents=True)
        (agg / "report.md").write_text(
            "使用 ./venv/bin/check_it 做验证", encoding="utf-8")
        hints = extract_tool_hints(agg, self.ws)
        self.assertEqual(hints["check_it"], "./venv/bin/check_it")


class MainFlowWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="verify-rebind-flow-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()

    def _topic(self, name: str, goal: str = HEAVY_VAGUE) -> QuadStore:
        self.store.create(name, goal, tag_for("human"))
        self.store.ensure_workspace(name)
        self.store.set_phase(name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        qs = QuadStore(self.store, name)
        qs.init_root("root", goal, {"root_goal": goal})
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        return qs

    def _ctx(self, name: str) -> QR.QuadContext:
        def _boom(*a, **k):
            raise AssertionError("本用例不应调用模型")
        return QR.QuadContext(
            topics=self.store, topic=name, root_id="root", llm=_boom,
            session=lambda *a, **k: (0, ""),
            checker=lambda *a, **k: {"verdict": "pass", "reasons": []},
            max_check_rounds=3)

    def _unit_events(self, name: str) -> list[dict]:
        return _events(self.store.dir(name) / "nodes" / "root" / "events.jsonl")

    def _decision(self, name: str) -> None:
        _write_json(self.store.dir(name) / "nodes" / "root"
                    / "phase4_subdivision.json",
                    {"schema": "decomposition_v2", "subdivide": False,
                     "reason": "leaf"})

    def test_root_provisional_freeze_and_holdout_in_macro_planning(self) -> None:
        name = "flow-freeze"
        qs = self._topic(name)
        provisional = TB.ensure_brief(self.store, name)
        self.assertEqual(provisional["contract_state"], "provisional")
        agg = self.store.dir(name) / "nodes" / "root" / "phase3_aggregated"
        agg.mkdir(parents=True, exist_ok=True)
        (agg / "report.md").write_text(
            "## 结论\n已确认交付边界\n"
            "## 交付物\n- 迁移方案与回滚清单\n- 回归验证报告\n"
            "## 验证\n- 全量单测通过率 100%\n"
            "## 约束\n- 必须保持公开接口不变\n"
            "## 限制\n无\n", encoding="utf-8")
        _write_json(agg / "handoff.json", {
            "decisions": ["确认交付边界：迁移方案与回滚清单"],
            "deliverables": [{"path": "docs/migration.md"}],
            "complete": True})
        self._decision(name)
        ctx = self._ctx(name)
        calls: list[str] = []
        ctx.hooks._check = lambda *a, **k: ({"verdict": "pass"}, True, False)
        with patch.object(QR, "_maybe_generate_holdout",
                          side_effect=lambda c, u: calls.append(u.unit_id) or {}):
            action, _ = QR._macro_planning(ctx, qs.load("root"))
            self.assertEqual(action, "advance")
            QR._macro_planning(ctx, ctx.store.load("root"))
        committed = TB.load_brief(self.store, name)
        self.assertEqual(committed["contract_state"], "committed")
        self.assertEqual(validate_brief(committed), [])
        self.assertEqual(committed["objective"], provisional["objective"])
        names = [d["name"] for d in committed["deliverables"]]
        self.assertIn("迁移方案与回滚清单", names)
        self.assertIn("回归验证报告", names)
        self.assertIn("必须保持公开接口不变", committed["constraints"])
        self.assertIn("全量单测通过率 100%", committed["success_metrics"])
        self.assertEqual(len([e for e in _events(
            self.store.dir(name) / "events.jsonl")
            if e.get("event") == "topic.brief.committed"]), 1)
        self.assertEqual(calls, ["root"])

    def test_macro_finish_unit_rebinds_phase1_plan_idempotently(self) -> None:
        name = "flow-rebind"
        qs = self._topic(name)
        TB.ensure_brief(self.store, name)
        TB.freeze_provisional_brief(self.store, name)
        ws = WS.topic_workspace(name)
        _executable(ws / "bin" / "probe")
        node = self.store.dir(name) / "nodes" / "root"
        cmd = 'PYTHONPATH=src probe --assert "assert 1 == 1" | tee out.txt'
        plan = _plan(cmd)
        _write_json(node / "phase1_plan.json", plan)
        self._decision(name)
        ctx = self._ctx(name)
        ctx.hooks._check = lambda *a, **k: ({"verdict": "pass"}, True, False)
        with patch("agent_stack.flow.verify_rebind.shutil.which",
                   side_effect=_no_python_which()):
            action, _ = QR._macro_planning(ctx, qs.load("root"))
            self.assertEqual(action, "advance")
            rebound = json.loads((node / "phase1_plan.json").read_text(
                encoding="utf-8"))
            self.assertEqual(rebound["tasks"][0]["verify_commands"],
                             ['PYTHONPATH=src bin/probe --assert "assert 1 == 1" | tee out.txt'])
            events = [e for e in self._unit_events(name)
                      if e.get("event") == "unit.verify.rebound"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["count"], 1)
            self.assertEqual(events[0]["tasks"], ["build"])
            self.assertEqual(events[0]["reasons"], ["workspace_relative"])
            self.assertEqual(QA._rebind_unit_plan(ctx, qs.load("root")), [])
            self.assertEqual(len([e for e in self._unit_events(name)
                                  if e.get("event") == "unit.verify.rebound"]), 1)

    def test_maybe_replan_after_exploration_rebinds_plan(self) -> None:
        name = "flow-replan-rebind"
        qs = self._topic(name)
        TB.ensure_brief(self.store, name)
        TB.freeze_provisional_brief(self.store, name)
        ws = WS.topic_workspace(name)
        _executable(ws / "bin" / "probe")
        node = self.store.dir(name) / "nodes" / "root"
        plan = _plan("python3 -c \"assert 1\"")
        plan["tasks"].insert(0, {
            "id": "discover", "kind": "explorer", "goal": "explore",
            "purpose": "discover", "deliverable": "notes.md",
            "write_set": ["notes.md"], "verify_commands": [],
            "depends_on": [], "parallel": False})
        plan["unknowns"] = ["工具路径"]
        _write_json(node / "phase1_plan.json", plan)
        _write_json(node / "task_runs.json", {"tasks": {
            "discover": {"status": "completed",
                         "output": "PLAN_CHANGE: 使用 python3 验证"}}})
        ctx = self._ctx(name)
        ctx.hooks._planner_call = lambda *a, **k: {
            "action": "confirm", "reason": "证据支持原计划"}
        with patch("agent_stack.flow.verify_rebind.shutil.which",
                   side_effect=_no_python_which()):
            changed = QR._maybe_replan_after_exploration(ctx, qs.load("root"))
        self.assertTrue(changed)
        after = json.loads((node / "phase1_plan.json").read_text(
            encoding="utf-8"))
        expected = _quoted_executable(sys.executable) + ' -c "assert 1"'
        self.assertEqual(after["tasks"][1]["verify_commands"], [expected])
        events = [e for e in self._unit_events(name)
                  if e.get("event") == "unit.verify.rebound"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reasons"], ["sys.executable"])


if __name__ == "__main__":
    unittest.main()
