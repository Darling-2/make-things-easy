#!/usr/bin/env python3
"""窗口自适应上下文容量与 .foundation/INDEX.md 路径索引自动挂载。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import agent_brief as AB  # noqa: E402
from agent_stack.flow import context_budget as CB  # noqa: E402
from agent_stack.flow import prompt_pack as PP  # noqa: E402

ENV_KEYS = ("AGENT_STACK_MODEL_WINDOW_CHARS",
            "AGENT_STACK_CHILD_CONTEXT_SOFT_CAP",
            "AGENT_STACK_CHILD_CONTEXT_MAX_CHARS")


class AdaptiveCapsTest(unittest.TestCase):
    def test_windows_monotonic_and_reasonable(self):
        caps = {w: CB.adaptive_tier_caps(w) for w in (64_000, 128_000, 200_000, 1_000_000)}
        tiers = [caps[w]["tier1"] for w in (64_000, 128_000, 200_000, 1_000_000)]
        self.assertEqual(tiers, sorted(set(tiers)))
        self.assertLess(tiers[0], tiers[1])
        self.assertLess(tiers[1], tiers[2])
        self.assertLess(tiers[2], tiers[3])
        for w, view in caps.items():
            self.assertEqual(view["window_tokens"], w)
            self.assertEqual(view["window_chars"], w * CB.CHARS_PER_TOKEN)
            self.assertGreater(view["tier1"], 0)
            self.assertLessEqual(view["tier1"], view["window_chars"])
            self.assertGreater(view["tier2"], view["tier1"])
            self.assertGreater(view["per_item"], 0)
            self.assertLessEqual(view["per_item"], view["tier1"])
            self.assertEqual(view["source"], "adaptive_window")
        self.assertGreater(caps[200_000]["tier1"], CB.TIER1_MAX_CHARS)

    def test_zero_reads_panel_default(self):
        with mock.patch.object(CB, "model_window_tokens", return_value=131_072):
            view = CB.adaptive_tier_caps(0)
            self.assertEqual(view["window_tokens"], 131_072)
            self.assertEqual(view["tier1"], CB.adaptive_tier_caps(131_072)["tier1"])

    def test_explicit_caps_passed_through(self):
        given = {"tier1": 100, "tier2": 200, "per_item": 50, "custom": "keep"}
        view = CB.adaptive_tier_caps(200_000, explicit_caps=given)
        self.assertEqual(view, given)
        self.assertIsNot(view, given)
        weird = {"tier1": "not-a-number"}
        self.assertEqual(CB.adaptive_tier_caps(1, explicit_caps=weird), weird)

    def test_bad_inputs_fall_back(self):
        with mock.patch.object(CB, "model_window_tokens", return_value=131_072):
            for bad in (-1, None, "abc", "", 0):
                self.assertEqual(
                    CB.adaptive_tier_caps(bad)["window_tokens"], 131_072, bad)
        huge = CB.adaptive_tier_caps(10**12)
        self.assertEqual(huge["tier1"], CB.TIER1_ADAPTIVE_CEIL)
        self.assertEqual(huge["tier2"], CB.TIER2_ADAPTIVE_CEIL)


class AssembleVisibilityCapsTest(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self.tmp = tempfile.TemporaryDirectory(prefix="ctx-adaptive-")
        self.topic = Path(self.tmp.name)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_explicit_max_chars_keeps_legacy_cap(self):
        view = CB.assemble_visibility(
            self.topic, unit_id="leaf", max_chars=4000)
        self.assertEqual(view["caps_source"], "legacy_max_chars")
        self.assertEqual(view["budget_chars"], 4000)
        self.assertEqual(view["tier1_budget_chars"], CB.TIER1_MAX_CHARS)
        self.assertLessEqual(view["tier1_budget_chars"], CB.TIER1_MAX_CHARS)
        self.assertLessEqual(view["tier1_chars"], CB.TIER1_MAX_CHARS)

    def test_adaptive_default_grows_with_window(self):
        with mock.patch.object(CB, "model_window_tokens", return_value=200_000):
            view = CB.assemble_visibility(self.topic, unit_id="leaf")
        self.assertEqual(view["caps_source"], "adaptive_window")
        self.assertGreater(view["tier1_budget_chars"], CB.TIER1_MAX_CHARS)
        self.assertLessEqual(view["tier1_budget_chars"], view["budget_chars"])
        self.assertLessEqual(view["tier1_chars"], view["tier1_budget_chars"])

    def test_adaptive_tier1_respects_total_budget(self):
        os.environ["AGENT_STACK_CHILD_CONTEXT_SOFT_CAP"] = "3000"
        with mock.patch.object(CB, "model_window_tokens", return_value=200_000):
            view = CB.assemble_visibility(self.topic, unit_id="leaf")
        self.assertEqual(view["budget_chars"], 3000)
        self.assertEqual(view["tier1_budget_chars"], 3000)

    def test_explicit_caps_win_and_still_bounded_by_budget(self):
        caps = {"tier1": 5000, "per_item": 800}
        with mock.patch.object(CB, "model_window_tokens", return_value=200_000):
            view = CB.assemble_visibility(
                self.topic, unit_id="leaf", caps=caps)
        self.assertEqual(view["caps_source"], "explicit_caps")
        self.assertEqual(view["tier1_budget_chars"], 5000)
        small = CB.assemble_visibility(
            self.topic, unit_id="leaf", max_chars=2000,
            caps={"tier1": 999999})
        self.assertEqual(small["tier1_budget_chars"], 2000)


class FoundationIndexTest(unittest.TestCase):
    SECRET = "REF-BODY-SECRET-MARKER-9f3c"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="foundation-")
        self.root = Path(self.tmp.name)
        self.topic = self.root / "topics" / "demo"
        self.node = self.topic / "nodes" / "u1"
        self.node.mkdir(parents=True)
        self.workspace = self.topic / "workspace"
        fdir = self.workspace / ".foundation"
        (fdir / "refs").mkdir(parents=True)
        (fdir / "benchmarks").mkdir(parents=True)
        (fdir / "INDEX.md").write_text(
            "# 地基地图\n"
            "- 核心状态流转见 ARCHITECTURE.md\n"
            "- 参考实现：refs/\n"
            "- 锁定基准：benchmarks/\n",
            encoding="utf-8")
        (fdir / "ARCHITECTURE.md").write_text("架构与取舍正文", encoding="utf-8")
        (fdir / "refs" / "impl.py").write_text(
            f"def hidden():\n    return '{self.SECRET}'\n", encoding="utf-8")
        (fdir / "benchmarks" / "locked.json").write_text(
            '{"locked": true}', encoding="utf-8")
        self.task = {"id": "t1", "kind": "executor", "purpose": "build",
                     "goal": "实现功能 x", "deliverable": "x.py",
                     "write_set": ["x.py"]}

    def tearDown(self):
        self.tmp.cleanup()

    def _pack(self, **kw):
        return PP.write_task_pack(
            self.node, pack_name="task-t1", role="executor", unit_id="u1",
            unit_goal="实现功能 x", task=self.task, context_json="{}", **kw)

    def test_index_brief_bounded_and_never_inlines_refs(self):
        brief = AB.foundation_index_brief(self.workspace)
        self.assertIn("地基索引", brief)
        self.assertIn("核心状态流转", brief)
        for token in (".foundation/ARCHITECTURE.md", ".foundation/refs/",
                      ".foundation/benchmarks/", "read_file", "search_code"):
            self.assertIn(token, brief)
        self.assertNotIn(self.SECRET, brief)
        self.assertEqual(AB.foundation_index_brief(self.root / "missing"), "")
        self.assertEqual(AB.foundation_index_brief(""), "")

    def test_write_task_pack_mounts_map_near_goal(self):
        pack = self._pack()
        task_md = Path(pack["TASK.md"]).read_text(encoding="utf-8")
        self.assertIn("## 当前 Unit 目标", task_md)
        self.assertIn("地基索引", task_md)
        self.assertIn("核心状态流转", task_md)
        for token in (".foundation/ARCHITECTURE.md", ".foundation/refs/",
                      ".foundation/benchmarks/", "read_file", "search_code"):
            self.assertIn(token, task_md)
        self.assertNotIn(self.SECRET, task_md)
        goal_pos = task_md.index("## 当前 Unit 目标")
        foundation_pos = task_md.index("地基索引")
        self.assertGreater(foundation_pos, goal_pos)
        self.assertLess(foundation_pos, task_md.index("## 本任务"))

    def test_write_task_pack_without_index_does_not_inject(self):
        plain_topic = self.root / "topics" / "plain"
        plain_node = plain_topic / "nodes" / "u9"
        plain_node.mkdir(parents=True)
        pack = PP.write_task_pack(
            plain_node, pack_name="task-t", role="executor", unit_id="u9",
            unit_goal="g", task=self.task, context_json="{}")
        text = Path(pack["TASK.md"]).read_text(encoding="utf-8")
        self.assertNotIn(".foundation", text)

    def test_explicit_workspace_override(self):
        other = self.root / "other-ws"
        (other / ".foundation").mkdir(parents=True)
        (other / ".foundation" / "INDEX.md").write_text("外部地图", encoding="utf-8")
        pack = self._pack(workspace=str(other))
        text = Path(pack["TASK.md"]).read_text(encoding="utf-8")
        self.assertIn("外部地图", text)

    def test_pointer_prompt_workspace_and_pack_derivation(self):
        prompt = PP.task_pointer_prompt(
            role="executor", task=self.task,
            pack={"TASK.md": "/nonexistent/TASK.md"},
            workspace=str(self.workspace))
        self.assertIn("地基索引", prompt)
        self.assertIn(".foundation/INDEX.md", prompt)
        self.assertIn("search_code", prompt)

        pack = self._pack()
        derived = PP.task_pointer_prompt(
            role="executor", task=self.task, pack=pack)
        self.assertIn(".foundation/INDEX.md", derived)

    def test_pointer_prompt_inline_marker_fallback(self):
        prompt = PP.task_pointer_prompt(
            role="executor", task=self.task,
            pack={"TASK.md": "TASK 正文提及 .foundation/INDEX.md 地图"})
        self.assertIn(".foundation/INDEX.md", prompt)
        self.assertIn("read_file", prompt)

    def test_pointer_prompt_empty_without_foundation(self):
        prompt = PP.task_pointer_prompt(
            role="executor", task=self.task,
            pack={"TASK.md": "/nonexistent/TASK.md"})
        self.assertNotIn("地基索引", prompt)
        self.assertNotIn(".foundation", prompt)

    def test_inline_fallback_mounts_and_empty_without(self):
        prompt = PP.task_inline_fallback(
            role="executor", unit_id="u1", unit_goal="g", task=self.task,
            context_json="{}", workspace=str(self.workspace))
        self.assertIn("地基索引", prompt)
        self.assertIn(".foundation/benchmarks/", prompt)
        self.assertIn("read_file", prompt)

        plain = PP.task_inline_fallback(
            role="executor", unit_id="u1", unit_goal="g", task=self.task,
            context_json="{}")
        self.assertNotIn("地基索引", plain)


class PlanningRenderWiringTests(unittest.TestCase):
    SECRET = "INLINE-REF-SECRET-77d1"

    def _workspace(self, tmp):
        root = Path(tmp.name)
        ws = root / ".foundation"
        (ws / "refs").mkdir(parents=True)
        (ws / "INDEX.md").write_text("# 地基地图\n- 架构见 ARCHITECTURE.md\n",
                                     encoding="utf-8")
        (ws / "ARCHITECTURE.md").write_text("架构正文", encoding="utf-8")
        (ws / "refs" / "impl.py").write_text(
            f"VALUE = '{self.SECRET}'\n", encoding="utf-8")
        return root

    def test_visibility_scales_with_window_and_honors_explicit_limit(self):
        from types import SimpleNamespace
        from agent_stack.flow import quad_runner_planning as QRP
        tmp = tempfile.TemporaryDirectory(prefix="vis-adaptive-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "nodes" / "u1").mkdir(parents=True)
        topics = SimpleNamespace(dir=lambda topic: root)
        store = SimpleNamespace(append_event=lambda *a, **k: None)
        ctx = SimpleNamespace(topics=topics, topic="t", store=store,
                              planner_model="")
        u = SimpleNamespace(unit_id="u1", children_ids=[], parent_id="")
        seen = []

        def render(view, limit=0):
            seen.append(limit)
            return "visible"

        with mock.patch.object(CB, "assemble_visibility",
                               return_value={"view": True}), \
                mock.patch.object(CB, "render_visibility", side_effect=render):
            with mock.patch.object(CB, "model_window_tokens",
                                   return_value=200_000):
                expected = CB.adaptive_render_limit()
                QRP._visibility(ctx, u, "forward")
            QRP._visibility(ctx, u, "forward", limit=999)
        self.assertEqual(seen, [expected, 999])
        self.assertGreater(expected, CB.TIER1_MAX_CHARS)

    def test_inline_mode_prompt_mounts_foundation_without_refs(self):
        from agent_stack.flow import quad_runner_planning as QRP
        tmp = tempfile.TemporaryDirectory(prefix="inline-found-")
        self.addCleanup(tmp.cleanup)
        workspace = self._workspace(tmp)
        task = {"id": "t1", "kind": "executor", "goal": "实现功能 x",
                "deliverable": "x.py", "write_set": ["x.py"]}
        common = dict(role="executor", unit_id="u1", unit_goal="实现功能 x",
                      task=task, context_bounded="{}", contract="", human="",
                      governance="", sibling_contracts=[], feedback="",
                      guidance="", visibility="", recalled=None, brief="",
                      brief_path="", upstream=None)
        prompt = QRP._inline_mode_prompt(workspace=str(workspace), **common)
        self.assertIn("地基索引", prompt)
        self.assertIn(".foundation/ARCHITECTURE.md", prompt)
        self.assertNotIn(self.SECRET, prompt)
        plain = QRP._inline_mode_prompt(**common)
        self.assertNotIn("地基索引", plain)

    def test_task_prompt_forwards_topic_workspace_to_modes(self):
        from types import SimpleNamespace
        from agent_stack.flow import quad_runner_planning as QRP
        tmp = tempfile.TemporaryDirectory(prefix="task-prompt-ws-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        topic_dir = root / "topics" / "demo"
        ws = topic_dir / "workspace"
        (ws / ".foundation").mkdir(parents=True)
        (ws / ".foundation" / "INDEX.md").write_text("# map", encoding="utf-8")
        captured = {}

        def pack(*a, **k):
            captured["pack"] = k
            return {"TASK.md": str(topic_dir / "TASK.md")}

        def inline(**k):
            captured["inline"] = k
            return "inline-prompt"

        topics = SimpleNamespace(dir=lambda topic: root / "topics" / topic)
        store = SimpleNamespace(append_event=lambda *a, **k: None)
        ctx = SimpleNamespace(topics=topics, topic="demo", store=store,
                              planner_model="", session_timeout_s=0)
        u = SimpleNamespace(unit_id="root", goal="g", inherit_context={},
                            spec={}, worktree="", parent_id=None,
                            children_ids=[], usage={})
        task = {"id": "t1", "goal": "g", "kind": "executor"}
        with mock.patch.object(QRP, "_human_text", return_value=""), \
                mock.patch.object(QRP, "_governance_text", return_value=""), \
                mock.patch.object(QRP, "_resolve_brief_path",
                                  return_value=("", "")), \
                mock.patch.object(QRP, "_visibility", return_value=""), \
                mock.patch.object(QRP, "_recall_task_context",
                                  return_value=None), \
                mock.patch.object(QRP, "_node_dir",
                                  return_value=topic_dir / "nodes" / "root"), \
                mock.patch.object(QRP, "_task_upstream", return_value=None), \
                mock.patch.object(QRP, "_dead_attempt_hint",
                                  return_value=("", "")), \
                mock.patch.object(QRP, "_emit_task_prompt_event"), \
                mock.patch.object(PP, "compact_context", return_value="{}"), \
                mock.patch.object(PP, "write_task_pack", side_effect=pack), \
                mock.patch.object(PP, "can_read_files", return_value=False), \
                mock.patch.object(QRP, "_inline_mode_prompt",
                                  side_effect=inline):
            out = QRP._task_prompt(ctx, u, "executor", task, "")
        self.assertTrue(out.startswith("inline-prompt"))
        expected = str(ws)
        self.assertEqual(captured["pack"]["workspace"], expected)
        self.assertEqual(captured["inline"]["workspace"], expected)


class RoleMetaPrincipleTest(unittest.TestCase):
    def test_explorer_foundation_forger(self):
        text = (ROOT / "roles" / "explorer.md").read_text(encoding="utf-8")
        for token in ("递归地基锻造师", ".foundation/INDEX.md",
                      ".foundation/ARCHITECTURE.md", ".foundation/refs/",
                      ".foundation/benchmarks/", "探针"):
            self.assertIn(token, text, token)
        for anchor in ("route_to", "调研问题清单", "不修代码",
                      "[实测]", "[推断]", "[假设]"):
            self.assertIn(anchor, text, anchor)

    def test_executor_thick_foundation_minimal_reuse(self):
        path = ROOT / "roles" / "executor.md"
        text = path.read_text(encoding="utf-8")
        self.assertLess(len(text), 1600)
        for token in (".foundation/INDEX.md", ".foundation/ARCHITECTURE.md",
                      ".foundation/refs/", ".foundation/benchmarks/",
                      "极简复用", "唯一交付准则", "manifest"):
            self.assertIn(token, text, token)
        for anchor in ("NO_CHANGE", "[实测]", "[推断]", "[假设]",
                       "## 结论", "## 决策", "## 风险", "## 未决问题",
                       "## 证据"):
            self.assertIn(anchor, text, anchor)


if __name__ == "__main__":
    unittest.main()
