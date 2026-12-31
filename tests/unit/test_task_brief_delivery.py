#!/usr/bin/env python3
"""任务书 + 交付标准 + 结果卡回归（零真模型、离线）。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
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


from agent_stack.contracts.brief import (  # noqa: E402
    BRIEF_SCHEMA,
    brief_prompt_text,
    brief_to_markdown,
    build_brief,
    validate_brief,
)
from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.flow import deliverables as DLV  # noqa: E402
from agent_stack.flow import delivery_standard as DS  # noqa: E402
from agent_stack.flow import task_brief as TB  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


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


def _topic(store: TopicStore, name: str, goal: str = "目标") -> QuadStore:
    store.create(name, goal, tag_for("human"))
    store.ensure_workspace(name)
    store.set_phase(name, "received", engine_version="quad_step_v1",
                    unit_id="root", root_topic_id="root")
    qs = QuadStore(store, name)
    qs.init_root("root", goal, {"root_goal": goal})
    qs.transition("root", QuadPhase.MICRO_PLANNING.value)
    qs.transition("root", QuadPhase.EXECUTING.value,
                  mode=QuadPhase.EXECUTING.value)
    return qs


def _write_aggregation(store: TopicStore, name: str, *,
                       report: str | None = None,
                       artifact: bytes = b"artifact\n",
                       phase2: str = "## Verify Output\nok\n## Diff\n",
                       task_runs: dict | None = None) -> Path:
    agg = store.dir(name) / "nodes" / "root" / "phase3_aggregated"
    agg.mkdir(parents=True, exist_ok=True)
    (agg / "a.txt").write_bytes(artifact)
    if report is None:
        report = (
            "# 交付报告 · demo\n\n## 结论\n完成\n\n## 交付物\n- `a.txt`\n\n"
            "## 验证\nok\n\n## 限制\n- 无已知未完成项\n")
    (agg / "report.md").write_text(report, encoding="utf-8")
    manifest = [{"path": "a.txt", "bytes": len(artifact),
                 "sha256": hashlib.sha256(artifact).hexdigest()}]
    evidence = {
        "scope": {"task_count": 1, "write_set": ["a.txt"]},
        "manifest": manifest,
        "task_runs": task_runs if task_runs is not None else {
            "t": {"status": "completed", "verify_ok": True}},
        "phase2": phase2,
    }
    (agg / "evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    (agg / "manifest.json").write_text(
        json.dumps({"files": manifest}, ensure_ascii=False), encoding="utf-8")
    return agg


class BriefContractTests(unittest.TestCase):
    def test_vague_goal_becomes_standard_brief(self) -> None:
        goal = ("帮我做一个能自动整理桌面文件的工具，必须跨平台，"
                "不要依赖付费服务。要求好用、有说明。")
        brief = build_brief(goal, now="2026-12-17 00:00:00")
        self.assertEqual(validate_brief(brief), [])
        self.assertEqual(brief["schema"], BRIEF_SCHEMA)
        self.assertEqual(brief["task_type"], "build_tool")
        self.assertGreaterEqual(len(brief["deliverables"]), 3)
        dims = {r["dimension"] for r in brief["quality_rubric"]}
        self.assertTrue({"correctness", "completeness", "verification",
                         "usability", "honesty"} <= dims)
        self.assertTrue(brief["assumptions"])
        self.assertTrue(brief["clarifications"])
        self.assertTrue(brief["definition_of_done"])
        self.assertTrue(any("跨平台" in x for x in brief["constraints"]),
                        brief["constraints"])
        self.assertIn("任务书", brief_to_markdown(brief))
        prompt = brief_prompt_text(brief)
        # 提示词里不能出现 "目标：" 前缀（会与 Unit 级目标锚点串线）。
        self.assertNotIn("目标：", prompt)
        self.assertIn("任务书 objective：", prompt)

    def test_code_change_type_and_determinism(self) -> None:
        goal = "修复登录接口的 bug 并补充测试，必须保持兼容"
        a = build_brief(goal, now="2026-12-17 00:00:00")
        b = build_brief(goal, now="2026-12-17 00:00:00")
        self.assertEqual(a, b)
        self.assertEqual(a["task_type"], "code_change")
        self.assertTrue(any("保持兼容" in x for x in a["constraints"]))

    def test_external_delivery_merged(self) -> None:
        brief = build_brief("写一份调研报告", delivery={
            "requirements": [{"id": "r1", "text": "必须覆盖三家竞品",
                              "cmd": _exists_cmd('report.md')}],
        }, now="2026-12-17 00:00:00")
        ids = {d["id"] for d in brief["deliverables"]}
        self.assertIn("ext:r1", ids)
        self.assertIn("delivery", brief["source"])
        plain = build_brief("写一份调研报告", delivery={"req-1": "报告非空"},
                            now="2026-12-17 00:00:00")
        self.assertIn("ext:req-1", {d["id"] for d in plain["deliverables"]})
        self.assertEqual(validate_brief(brief), [])

    def test_validate_brief_fail_closed(self) -> None:
        problems = validate_brief({"schema": BRIEF_SCHEMA})
        self.assertIn("objective.empty", problems)
        self.assertIn("deliverables.empty", problems)
        self.assertIn("quality_rubric.empty", problems)
        self.assertTrue(validate_brief("not-a-dict"))

    def test_structured_goal_extracts_explicit_deliverables_only(self) -> None:
        goal = (
            "做一支 60 秒中文介绍视频，目标是让人一次看懂项目并愿意深入了解。\n\n"
            "【项目事实】\n- 项目名：mte；定位：递归多智能体交付系统。\n"
            "- 核心机制：控制面真跑验收。\n\n"
            "【硬性交付物】\n"
            "1. 主成片：intro.mp4，横屏 16:9，时长 50–70 秒，中文音轨与字幕。\n"
            "2. 发布文案：promo.md，覆盖各平台标题与标签。\n\n"
            "【过程与质量要求】\n"
            "- 先调研对标再定内容策略，不要堆功能清单。\n"
            "- 交付前做可复核的质量自检并写入证据。\n")
        brief = build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(validate_brief(brief), [])
        names = [d["name"] for d in brief["deliverables"]]
        self.assertEqual(names, ["主成片", "发布文案"])
        self.assertTrue(all(d.get("source") == "user_goal"
                            for d in brief["deliverables"]))
        self.assertNotIn("可运行产物", names)
        # 事实/流程/质量要求由分支 Unit 自己调研，不预烘焙进 brief 提示词。
        self.assertNotIn("facts", brief)
        self.assertNotIn("user_expectations", brief)
        dims = {r["dimension"] for r in brief["quality_rubric"]}
        self.assertNotIn("experience", dims)
        prompt = brief_prompt_text(brief, limit=2600)
        self.assertLessEqual(len(prompt), 2600)
        self.assertIn("主成片", prompt)
        self.assertIn("intro.mp4", prompt)
        self.assertNotIn("用户给定事实", prompt)
        self.assertNotIn("用户期望", prompt)

    def test_brief_prompt_keeps_quality_rubric_and_dod_under_budget(self) -> None:
        brief = {
            "objective": "长目标描述" * 400,
            "task_type": "build_tool",
            "deliverables": [{
                "id": "d1", "name": "主交付物",
                "description": "说明" * 80,
                "acceptance": "DELIV-MARKER 验收"}],
            "constraints": ["CONSTRAINT-MARKER 必须保持" + "约束" * 60],
            "non_goals": ["NONGOAL-MARKER"],
            "assumptions": ["ASSUME-MARKER"],
            "definition_of_done": ["DOD-MARKER 全部产出" + "完成" * 60],
            "quality_rubric": [
                {"dimension": "correctness", "label": "正确",
                 "bar": "RUBRIC-MARKER 关键断言有证据" + "标准" * 30},
                {"dimension": "quality", "label": "质量",
                 "bar": "体验达到对标基准"},
            ],
            "clarifications": [{"question": "Q", "default_assumption": "默认"}],
        }
        for limit in (1400, 2400):
            text = brief_prompt_text(brief, limit=limit)
            self.assertLessEqual(len(text), limit)
            self.assertNotIn("省略章节", text)
            for marker in ("DELIV-MARKER", "CONSTRAINT-MARKER", "DOD-MARKER",
                           "RUBRIC-MARKER"):
                self.assertIn(marker, text, f"limit={limit} 缺 {marker}")


class BriefLifecycleTests(unittest.TestCase):
    def test_ensure_brief_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="brief-life-") as tmp:
            home = Path(tmp)
            with patch.dict(os.environ, _env(home)):
                store = TopicStore()
                store.create("b1", "做一个命令行记账工具，必须跨平台",
                             tag_for("human"))
                store.ensure_workspace("b1")
                brief = TB.ensure_brief(store, "b1")
                self.assertEqual(validate_brief(brief), [])
                path = store.dir("b1") / TB.BRIEF_JSON
                md = store.dir("b1") / TB.BRIEF_MD
                self.assertTrue(path.is_file())
                self.assertTrue(md.is_file())
                again = TB.ensure_brief(store, "b1")
                self.assertEqual(brief, again)
                events = [json.loads(x) for x in (
                    store.dir("b1") / "events.jsonl").read_text(
                        encoding="utf-8").splitlines() if x.strip()]
                created = [e for e in events
                           if e.get("event") == "topic.brief.created"]
                self.assertEqual(len(created), 1)
                self.assertEqual(TB.summary(store, "b1")["task_type"],
                                 brief["task_type"])
                self.assertIn("命令行记账工具", TB.brief_text(store, "b1"))


class DeliveryStandardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="dlv-std-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()

    def test_scorecard_ready_then_tamper_needs_work(self) -> None:
        _topic(self.store, "ok-topic", "做一个整理工具")
        TB.ensure_brief(self.store, "ok-topic")
        _write_aggregation(self.store, "ok-topic")
        card = DS.evaluate(self.store, "ok-topic")
        self.assertEqual(card["status"], "ready", card)
        self.assertEqual(card["score"], 100)
        self.assertEqual(card["failures"], [])

        agg = _write_aggregation(self.store, "ok-topic")
        # 聚合快照被改动但 manifest 仍是旧哈希 → 必须判不通过（不静默放行）。
        (agg / "a.txt").write_bytes(b"tampered\n")
        card = DS.evaluate(self.store, "ok-topic")
        self.assertEqual(card["status"], "needs_work")
        self.assertIn("artifacts", card["failures"])
        self.assertLess(card["score"], 100)
        self.assertTrue(agg.is_dir())

    def test_scorecard_discloses_weak_acceptance_without_hard_reject(self) -> None:
        _topic(self.store, "weak-acc", "写一个工具")
        TB.ensure_brief(self.store, "weak-acc")
        _write_aggregation(self.store, "weak-acc")
        node = self.store.dir("weak-acc") / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "build", "kind": "executor", "purpose": "build",
                 "goal": "g", "deliverable": "a.txt",
                 "write_set": ["a.txt"],
                 "verify_commands": ["test -f a.txt"]}]}), encoding="utf-8")
        card = DS.evaluate(self.store, "weak-acc")
        # 弱验收只披露不硬拒：评分卡仍 ready，但 F1 文本必须看到弱项。
        self.assertEqual(card["status"], "ready", card)
        row = next(c for c in card["checks"] if c["id"] == "verification")
        self.assertIn("验收强度弱", row["detail"])
        self.assertIn("root=existence", row["detail"])
        self.assertIn("验收强度弱", DS.scorecard_prompt_text(card))

        _topic(self.store, "strong-acc", "写一个工具")
        TB.ensure_brief(self.store, "strong-acc")
        _write_aggregation(self.store, "strong-acc")
        node = self.store.dir("strong-acc") / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "build", "kind": "executor", "purpose": "build",
                 "goal": "g", "deliverable": "a.txt",
                 "write_set": ["a.txt"],
                 "verify_commands": ["python3 -m pytest -q"]}]}),
            encoding="utf-8")
        strong = DS.evaluate(self.store, "strong-acc")
        row = next(c for c in strong["checks"] if c["id"] == "verification")
        self.assertIn("均 behavioral", row["detail"])

    def test_missing_section_and_no_evidence(self) -> None:
        _topic(self.store, "bad-report", "写一个工具")
        TB.ensure_brief(self.store, "bad-report")
        _write_aggregation(self.store, "bad-report",
                           report="# 报告\n\n## 结论\n好了\n")
        card = DS.evaluate(self.store, "bad-report")
        self.assertEqual(card["status"], "needs_work")
        self.assertIn("report_sections", card["failures"])

        _topic(self.store, "no-evidence", "写一个工具")
        card = DS.evaluate(self.store, "no-evidence")
        self.assertFalse(card["applicable"])
        self.assertEqual(card["status"], "not_evaluated")
        self.assertIsNone(card["score"])

    def test_save_load_and_result_card(self) -> None:
        _topic(self.store, "res-topic", "做一个整理工具")
        TB.ensure_brief(self.store, "res-topic")
        _write_aggregation(self.store, "res-topic")
        card = DS.evaluate(self.store, "res-topic")
        DS.save_scorecard(self.store, "res-topic", card)
        loaded = DS.load_scorecard(self.store, "res-topic")
        self.assertEqual(loaded["status"], "ready")
        result = DS.result_card(self.store, "res-topic")
        self.assertTrue(result["ok"])
        self.assertEqual(result["brief"]["task_type"], "build_tool")
        self.assertEqual(result["scorecard"]["status"], "ready")
        text = DS.render_result_md(result)
        self.assertIn("交付结果卡", text)
        self.assertIn("交付标准评分卡", text)
        self.assertIn("ready", text)
        self.assertIn("结局：尚未结束", text)

    def test_result_md_outcome_label_for_terminal_without_reason(self) -> None:
        # Quad 正常关单只写 terminal_outcome；空 closed_reason 不能误报未结束。
        closed = DS.render_result_md({
            "topic": "t", "goal": "g", "phase": "closed",
            "outcome": "succeeded", "closed_reason": ""})
        self.assertIn("结局：succeeded", closed)
        self.assertNotIn("尚未结束", closed)
        failed = DS.render_result_md({
            "topic": "t", "goal": "g", "phase": "failed",
            "outcome": "failed", "closed_reason": ""})
        self.assertIn("结局：failed", failed)
        quarantined = DS.render_result_md({
            "topic": "t", "goal": "g", "phase": "quarantined",
            "outcome": "", "closed_reason": ""})
        self.assertIn("结局：已结束", quarantined)
        reasoned = DS.render_result_md({
            "topic": "t", "goal": "g", "phase": "closed",
            "outcome": "succeeded", "closed_reason": "终审通过"})
        self.assertIn("结局：终审通过", reasoned)
        running = DS.render_result_md({
            "topic": "t", "goal": "g", "phase": "running",
            "outcome": "", "closed_reason": ""})
        self.assertIn("结局：尚未结束", running)

    def test_final_review_deterministic_gate_rejects_without_model(self) -> None:
        from agent_stack.flow import quad_runner as QR
        _topic(self.store, "gate-topic", "做一个整理工具")
        TB.ensure_brief(self.store, "gate-topic")
        _write_aggregation(self.store, "gate-topic",
                           report="# 报告\n\n## 结论\n只有结论\n")
        qs = QuadStore(self.store, "gate-topic")
        node = self.store.dir("gate-topic") / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": "调研", "deliverable": "研究结论",
                 "write_set": ["notes.md"], "verify_commands": []},
                {"id": "t", "kind": "executor", "purpose": "build",
                 "goal": "x", "deliverable": "a.txt",
                 "write_set": ["a.txt"], "verify_commands": [_exists_cmd('a.txt')]},
            ]}), encoding="utf-8")
        calls = []

        def checker(material, **kw):
            calls.append(material)
            return {"verdict": "pass", "reasons": [],
             "confidence": 0.9, "evidence_coverage": 0.9}

        ctx = QR.QuadContext(
            topics=self.store, topic="gate-topic", root_id="root",
            llm=lambda *a, **k: {}, session=lambda *a, **k: (0, ""),
            checker=checker, max_check_rounds=3)
        action, why = QR._final_review(ctx, qs.load("root"))
        self.assertEqual(action, "stay", why)
        self.assertEqual(calls, [], "确定性评分卡未过不应烧一次模型终审")
        root = qs.load("root")
        self.assertTrue(root.checks.get("F1", {}).get("deterministic"))
        self.assertEqual(int((root.rounds or {}).get("F1") or 0), 1)
        self.assertTrue((self.store.dir("gate-topic")
                         / DS.SCORECARD_JSON).is_file())

        # 修好报告后：评分卡 ready，终审看到任务书与评分卡并放行。
        _write_aggregation(self.store, "gate-topic")
        action, why = QR._final_review(ctx, qs.load("root"))
        self.assertEqual(action, "advance", why)
        self.assertEqual(len(calls), 1)
        self.assertIn("任务书", calls[0])
        self.assertIn("交付标准评分卡", calls[0])
        self.assertIn("ready", calls[0])

    def test_delivery_package_has_result_brief_and_scorecard(self) -> None:
        _topic(self.store, "pkg-topic", "做一个整理工具")
        TB.ensure_brief(self.store, "pkg-topic")
        _write_aggregation(self.store, "pkg-topic")
        card = DS.evaluate(self.store, "pkg-topic")
        DS.save_scorecard(self.store, "pkg-topic", card)
        self.store.set_phase("pkg-topic", "closed",
                             terminal_outcome="succeeded",
                             engine_version="quad_step_v1", unit_id="root",
                             root_topic_id="root")
        manifest = DLV.collect(self.store, "pkg-topic")
        self.assertIsNotNone(manifest)
        dest = DLV.delivery_dir("pkg-topic")
        for name in ("RESULT.md", "BRIEF.md", "scorecard.json", "README.md",
                     "manifest.json", "report.md"):
            self.assertTrue((dest / name).is_file(), name)
        self.assertEqual(manifest["result"]["path"], "RESULT.md")
        self.assertEqual(manifest["brief"]["task_type"], "build_tool")
        self.assertEqual(manifest["scorecard"]["status"], "ready")
        self.assertEqual(manifest["completeness"]["status"], "complete")
        readme = (dest / "README.md").read_text(encoding="utf-8")
        self.assertIn("RESULT.md", readme)
        self.assertIn("BRIEF.md", readme)
        self.assertIn("交付标准", readme)
        result_md = (dest / "RESULT.md").read_text(encoding="utf-8")
        self.assertIn("任务书", result_md)
        self.assertIn("a.txt", result_md)

    def test_cli_brief_and_result(self) -> None:
        _topic(self.store, "cli-topic", "做一个整理工具")
        TB.ensure_brief(self.store, "cli-topic")
        _write_aggregation(self.store, "cli-topic")
        env = {**os.environ, **_env(self.home)}
        brief = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "flow.py"), "brief",
             "cli-topic", "--json"],
            capture_output=True, text=True, encoding="utf-8", env=env,
            timeout=60)
        self.assertEqual(brief.returncode, 0, brief.stderr)
        payload = json.loads(brief.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["brief"]["task_type"], "build_tool")
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "flow.py"), "result",
             "cli-topic"],
            capture_output=True, text=True, encoding="utf-8", env=env,
            timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("交付结果卡", result.stdout)
        self.assertIn("交付标准评分卡", result.stdout)


if __name__ == "__main__":
    unittest.main()
