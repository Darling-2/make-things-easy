#!/usr/bin/env python3
"""SQLite FTS artifact retrieval tests; no provider or external service."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from agent_stack.contracts.unit import QuadUnit  # noqa: E402
from agent_stack.flow import field_guide as FG  # noqa: E402
from agent_stack.flow import quad_artifacts as QA  # noqa: E402
from agent_stack.flow import quad_checker_material as QCM  # noqa: E402


class QuadArtifactTests(unittest.TestCase):
    def test_ranked_retrieval_keeps_source_and_hash_with_cjk_terms(self):
        with tempfile.TemporaryDirectory(prefix="quad-artifacts-") as tmp:
            topic = Path(tmp)
            source = topic / "nodes" / "child_a" / "phase3_aggregated"
            source.mkdir(parents=True)
            report = source / "report.md"
            report.write_text("修复并行任务写集冲突；验证 C2 返工两轮后通过。", encoding="utf-8")
            ref = QA.index_file(topic, "child_a", report, kind="report")
            rows = QA.retrieve(topic, "并行写集冲突", top_k=2, max_chars=500)
            self.assertEqual(rows[0]["uri"], "topic-artifact:child_a/report.md")
            self.assertEqual(rows[0]["sha256"], ref["sha256"])
            self.assertIn("并行任务写集冲突", rows[0]["snippet"])

    def test_rejects_logs_and_session_files(self):
        with tempfile.TemporaryDirectory(prefix="quad-artifacts-") as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("private", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "only report.md"):
                QA.index_file(Path(tmp), "u1", path, kind="report")

    def test_inspect_artifact_is_read_only_audited_escape_hatch(self):
        with tempfile.TemporaryDirectory(prefix="quad-inspect-") as tmp:
            topic = Path(tmp)
            detail = topic / "nodes" / "u1" / "forward_out" / "details" / "report.md"
            detail.parent.mkdir(parents=True)
            detail.write_text("深层明细", encoding="utf-8")
            out = QA.inspect_artifact(topic, "u1",
                                      "forward_out/details/report.md",
                                      "排查验收失败原因", caller="tester")
            self.assertTrue(out["ok"])
            self.assertIn("深层明细", out["content"])
            audit = topic / "transcripts" / "inspect.jsonl"
            self.assertTrue(audit.is_file())
            self.assertIn("排查验收失败原因", audit.read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                QA.inspect_artifact(topic, "u1", "../u2/secret.txt", "越界")
            with self.assertRaises(ValueError):
                QA.inspect_artifact(topic, "u1",
                                    "forward_out/details/report.md", "")
            # Tier 3：全树任意节点文件只读可寻址（topic 级路径）。
            other = topic / "nodes" / "u2" / "forward_out" / "details" / "report.md"
            other.parent.mkdir(parents=True)
            other.write_text("其他分支深层明细", encoding="utf-8")
            deep = QA.inspect_artifact(topic, "*", "nodes/u2/forward_out/details/report.md",
                                       "跨模块深层冲突排查")
            self.assertIn("其他分支深层明细", deep["content"])

    def test_search_archive_is_global_fts5_audited_tool(self):
        with tempfile.TemporaryDirectory(prefix="quad-search-") as tmp:
            topic = Path(tmp)
            source = topic / "nodes" / "u1" / "forward_out"
            source.mkdir(parents=True)
            report = source / "summary.md"
            report.write_text("并行写集冲突与早发布接口验证。", encoding="utf-8")
            QA.index_file(topic, "u1", report, kind="report")
            out = QA.search_archive(topic, "并行写集冲突", top_k=3, caller="tester")
            self.assertTrue(out["ok"])
            self.assertEqual(out["results"][0]["source_unit"], "u1")
            self.assertTrue((topic / "transcripts" / "archive-search.jsonl").is_file())

    def test_index_unit_tree_covers_details_manifest_contracts_and_audits(self):
        with tempfile.TemporaryDirectory(prefix="quad-tree-index-") as tmp:
            topic = Path(tmp)
            base = topic / "nodes" / "u1"
            (base / "forward_out" / "details").mkdir(parents=True)
            (base / "reverse_out").mkdir(parents=True)
            (base / "contracts").mkdir(parents=True)
            (base / "private").mkdir(parents=True)
            (base / "forward_out" / "details" / "design.md").write_text(
                "鉴权令牌刷新采用双令牌轮换设计。", encoding="utf-8")
            (base / "reverse_out" / "manifest.md").write_text(
                "交付清单：auth 模块与 refresh_token 接口。", encoding="utf-8")
            (base / "contracts" / "current.json").write_text(
                '{"contracts":[{"interface_name":"auth_token"}]}', encoding="utf-8")
            (base / "private" / "draft.md").write_text(
                "私有草稿不应进入索引：鉴权令牌刷新", encoding="utf-8")
            refs = QA.index_unit_tree(topic, "u1")
            uris = {r["uri"] for r in refs}
            self.assertIn("topic-artifact:u1/forward_out/details/design.md", uris)
            self.assertIn("topic-artifact:u1/reverse_out/manifest.md", uris)
            self.assertIn("topic-artifact:u1/contracts/current.json", uris)
            self.assertFalse(any("private/" in u for u in uris), uris)
            found = QA.search_archive(topic, "鉴权令牌刷新", top_k=5)
            self.assertTrue(any("forward_out/details/design.md" in r["uri"]
                                for r in found["results"]), found)
            detail = QA.inspect_artifact(topic, "u1",
                                         "forward_out/details/design.md",
                                         "核对令牌刷新设计")
            self.assertIn("双令牌轮换", detail["content"])
            audit = (topic / "transcripts" / "inspect.jsonl").read_text(encoding="utf-8")
            self.assertIn("核对令牌刷新设计", audit)


class FieldGuideTests(unittest.TestCase):
    """探索产出 → 下游共享 Field Guide 的确定性交接。"""

    def _topic(self, tmp: str) -> Path:
        topic = Path(tmp) / "topic"
        topic.mkdir(parents=True, exist_ok=True)
        return topic

    def _explorer(self, topic: Path, body: str, *, node: str = "u1",
                  task_id: str = "t1", status: str = "completed",
                  verify_ok=True, deliverable: str = "research.md：调研") -> Path:
        nd = topic / "nodes" / node
        nd.mkdir(parents=True, exist_ok=True)
        plan = {"tasks": [{
            "id": task_id, "kind": "explorer", "goal": "调研环境与方案",
            "deliverable": deliverable,
            "write_set": ["research.md", "notes/"]}]}
        (nd / "phase1_plan.json").write_text(
            json.dumps(plan), encoding="utf-8")
        (nd / "task_runs.json").write_text(
            json.dumps({"tasks": {task_id: {
                "status": status, "verify_ok": verify_ok,
                "committed": verify_ok}}}), encoding="utf-8")
        ws = topic / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "research.md").write_text(body, encoding="utf-8")
        return ws

    def test_builds_bounded_digest_only_from_completed_explorers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="field-guide-") as tmp:
            topic = self._topic(tmp)
            body = (
                "# 调研报告\n> 角色：explorer 元数据\n\n"
                "## 0. 硬结论（TL;DR）\n"
                "### 0.1 工具链与 verify 兼容性（已实测）\n"
                "- 控制面 verify 沙箱看不到 /opt/homebrew；用 ./tools/bin/ffprobe 相对路径\n"
                "- 许可证风险：系统语音仅个人非商业用途；可选 Apache-2.0 方案\n"
                "## 2. 对标案例\n"
                "- 开场 3 秒给钩子，信息阶梯一次讲清核心机制\n"
                "## 5. 风险与限制\n"
                "- 音质与观感需要独立自检，不能只看格式通过\n")
            ws = self._explorer(topic, body)
            failed = topic / "nodes" / "u2"
            failed.mkdir(parents=True)
            (failed / "phase1_plan.json").write_text(json.dumps({"tasks": [{
                "id": "t1", "kind": "explorer", "deliverable": "failed.md"}]}),
                encoding="utf-8")
            (failed / "task_runs.json").write_text(json.dumps({"tasks": {
                "t1": {"status": "failed", "verify_ok": False}}}), encoding="utf-8")
            (ws / "failed.md").write_text(
                "## 结论\n- 未验证假事实不应进入指南\n", encoding="utf-8")
            outside = Path(tmp) / "outside.md"
            outside.write_text("## 结论\n- 工作区外秘密不应进入指南\n", encoding="utf-8")
            plan_path = topic / "nodes" / "u1" / "phase1_plan.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            plan["tasks"].append({
                "id": "t2", "kind": "explorer",
                "deliverable": "../outside.md", "outputs": ["../outside.md"]})
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            runs_path = topic / "nodes" / "u1" / "task_runs.json"
            runs = json.loads(runs_path.read_text(encoding="utf-8"))
            runs["tasks"]["t2"] = {"status": "completed", "verify_ok": True}
            runs_path.write_text(json.dumps(runs), encoding="utf-8")
            retired = topic / "nodes" / "u3"
            retired.mkdir(parents=True)
            (retired / "unit.json").write_text(json.dumps(
                {"control_state": "retired", "superseded_by": "u1"}),
                encoding="utf-8")
            (retired / "phase1_plan.json").write_text(json.dumps({"tasks": [{
                "id": "t1", "kind": "explorer", "deliverable": "retired.md"}]}),
                encoding="utf-8")
            (retired / "task_runs.json").write_text(json.dumps({"tasks": {
                "t1": {"status": "completed", "verify_ok": True}}}),
                encoding="utf-8")
            (ws / "retired.md").write_text(
                "## 结论\n- 退役分支旧事实不应进入指南\n", encoding="utf-8")

            info = FG.build_guide(topic, ws, max_chars=1200)
            text = str(info.get("text") or "")
            self.assertTrue(text, info)
            self.assertLessEqual(len(text), 1200)
            self.assertIn("tools/bin/ffprobe", text)
            self.assertIn("Apache-2.0", text)
            self.assertIn("开场 3 秒给钩子", text)
            self.assertIn("research.md", text)
            self.assertNotIn("元数据", text)
            self.assertNotIn("未验证假事实", text)
            self.assertNotIn("工作区外秘密", text)
            self.assertNotIn("退役分支旧事实", text)
            guide_file = topic / FG.GUIDE_FILE
            self.assertTrue(guide_file.is_file())
            self.assertEqual(guide_file.read_text(encoding="utf-8"), text)
            snippet = FG.for_unit(topic, ws, limit=400)
            self.assertLessEqual(len(snippet), 400)
            self.assertIn("Field Guide", snippet)

    def test_ignores_failed_or_unverified_explorer_outputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="field-guide-failed-") as tmp:
            topic = self._topic(tmp)
            ws = self._explorer(topic, "## 结论\n- 草稿结论\n",
                                status="failed", verify_ok=False)
            self.assertEqual(FG.build_guide(topic, ws).get("text"), "")
            ws = self._explorer(topic, "## 结论\n- 未验结论\n",
                                status="completed", verify_ok=False)
            self.assertEqual(FG.build_guide(topic, ws).get("text"), "")
            self.assertFalse((topic / FG.GUIDE_FILE).exists())

    def test_context_text_includes_discovered_field_guide(self) -> None:
        with tempfile.TemporaryDirectory(prefix="field-guide-context-") as tmp:
            topic = self._topic(tmp)
            ws = self._explorer(
                topic, "## 0. 硬结论\n### 0.1 工具链\n"
                       "- verify 沙箱看不到 /opt/homebrew；改用 ./tools/bin/ffprobe\n")
            unit = QuadUnit(unit_id="root", topic_id="topic", parent_id=None,
                            goal="目标", worktree=str(ws),
                            inherit_context={"child_contract": {"kind": "build"}})
            context = QCM._context_text(unit)
            self.assertIn("Field Guide", context)
            self.assertIn("tools/bin/ffprobe", context)
            self.assertIn("child_contract", context)


if __name__ == "__main__":
    unittest.main(verbosity=2)
