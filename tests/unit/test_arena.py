#!/usr/bin/env python3
"""Arena / Best-of-N：候选门槛、执行过滤选择、盲测视图与 Quad task 级接线（不调真实模型）。"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import arena as AR  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402


class ArenaPolicyTests(unittest.TestCase):
    def test_requested_k_gates(self):
        self.assertEqual(AR.requested_k({"verify_commands": ["pytest -q"]},
                                        "explorer"), 1)
        self.assertEqual(AR.requested_k({"verify_commands": []}, "executor"), 1)
        self.assertEqual(AR.requested_k(
            {"verify_commands": ["pytest -q"], "arena_k": "x"}, "executor"), 1)
        self.assertEqual(AR.requested_k(
            {"verify_commands": ["true"], "arena_k": 3}, "executor"), 1)
        with mock.patch.dict(os.environ, {AR._EXPERIMENT_ENV: "1"}):
            self.assertEqual(AR.requested_k(
                {"verify_commands": ["pytest -q"], "arena_k": 3}, "executor"), 3)
            self.assertEqual(AR.requested_k(
                {"verify_commands": ["pytest -q"], "arena_k": 99}, "executor"),
                AR.MAX_K)
        self.assertEqual(AR.requested_k(
            {"verify_commands": ["grep -q x a.md"]}, "executor",
            environ={AR._K_ENV: "4", AR._EXPERIMENT_ENV: "1"}), 4)
        self.assertEqual(len(AR.lenses(4)), 4)

    def test_default_is_single_path_and_micro_plan_rejects_arena_k(self):
        from agent_stack.flow import quad_decomposition as QD
        task = {"id": "t1", "kind": "executor", "purpose": "build",
                "deliverable": "source file", "write_set": ["src/app.py"],
                "verify_commands": ["python -m unittest"], "arena_k": 2}
        with mock.patch.dict(os.environ):
            os.environ.pop(AR._EXPERIMENT_ENV, None)
            self.assertFalse(AR.experiment_enabled())
            self.assertEqual(AR.requested_k(task, "executor"), 1)
            problems = QD.micro_problems(
                {"schema": QD.MICRO_SCHEMA, "tasks": [task]}, [task])
        self.assertTrue(any("arena_k>1" in problem for problem in problems))

    def test_blind_order_and_anonymous_view(self):
        labels = [f"c{i}" for i in range(1, 6)]
        a = AR.blind_order(labels, seed="s1")
        b = AR.blind_order(labels, seed="s1")
        self.assertEqual(a, b)
        self.assertEqual(sorted(a), sorted(labels))
        cands = [{"label": "c1", "verify_ok": True, "changed_files": ["a"],
                  "model": "cheap-1", "branch": "b1"},
                 {"label": "c2", "verify_ok": False, "changed_files": [],
                  "model": "cheap-2"}]
        view = AR.anonymous_view(cands, seed="s1")
        self.assertEqual(len(view), 2)
        for row in view:
            self.assertNotIn("model", row)
            self.assertNotIn("branch", row)
            self.assertIn("display", row)

    def test_select_prefers_verified_then_minimal_change(self):
        cands = [
            {"label": "c1", "verify_ok": True, "changed_files": ["a", "b", "c"]},
            {"label": "c2", "verify_ok": True, "changed_files": ["a"]},
            {"label": "c3", "verify_ok": False, "changed_files": []},
        ]
        sel = AR.select(cands, seed="x")
        self.assertEqual(sel["winner_label"], "c2")
        self.assertEqual(sel["survivors"], ["c1", "c2"])
        self.assertEqual(sel["rejected"], ["c3"])

    def test_judge_prompt_and_flag(self):
        view = [{"display": "A", "verify_ok": True,
                 "changed_files_count": 1, "summary": "done",
                 "model": "SECRET", "branch": "b"}]
        prompt = AR.build_judge_prompt(view, goal="做一个工具")
        self.assertIn("盲测裁判", prompt)
        self.assertIn("display", prompt)
        self.assertNotIn("SECRET", prompt)
        self.assertFalse(AR.judge_enabled(environ={}))
        self.assertTrue(AR.judge_enabled(environ={AR._JUDGE_ENV: "1"}))

    def test_select_all_failed_and_blind_judge(self):
        failed = AR.select([{"label": "c1", "verify_ok": False}])
        self.assertIsNone(failed["winner"])
        self.assertEqual(failed["reason"], "all_failed")

        seen = []

        def judge(view):
            seen.append(view)
            return view[0]["display"]

        cands = [{"label": "c1", "verify_ok": True, "changed_files": ["a"]},
                 {"label": "c2", "verify_ok": True, "changed_files": ["a"]}]
        sel = AR.select(cands, judge=judge, seed="seed-1")
        self.assertTrue(sel["judge_used"])
        self.assertEqual(len(seen), 1)
        self.assertTrue(all("model" not in row for row in seen[0]))
        self.assertIn(sel["winner_label"], {"c1", "c2"})
        bad = AR.select(cands, judge=lambda v: (_ for _ in ()).throw(ValueError("x")))
        self.assertFalse(bad["judge_used"])
        self.assertEqual(bad["winner_label"], "c1")


class ArenaRunnerTests(unittest.TestCase):
    def _ctx(self):
        events = []
        store = SimpleNamespace(append_event=lambda uid, ev: events.append(ev))
        return SimpleNamespace(topic="demo", store=store), events

    def test_arena_runs_k_and_selects_minimal_winner(self):
        with tempfile.TemporaryDirectory() as td:
            node = Path(td)

            def fake_shared(ctx, u, role, task, base_ref, feedback_root, wt,
                            verify_timeout_s=120, *, isolated=False,
                            branch="", arena_note=""):
                label = str(task["id"]).rsplit("-", 1)[-1]
                table = {"c1": (True, ["a", "b", "c"]),
                         "c2": (True, ["a"]),
                         "c3": (False, [])}
                ok, files = table[label]
                return {"task_id": task["id"], "cwd": str(wt),
                        "base_ref": base_ref, "output": f"out-{label}",
                        "model": f"cheap-{label}", "verify_ok": ok,
                        "verify": "ok" if ok else "fail", "committed": ok,
                        "isolated": True, "branch": branch,
                        "worktree_path": str(wt), "changed_files": files}

            removed = []

            def fake_make(ws, topic, unit_id, task_id):
                return Path(td) / f"tree-{task_id}", f"branch/{task_id}"

            def fake_remove(ws, path, branch):
                removed.append(str(path))

            ctx, events = self._ctx()
            u = SimpleNamespace(unit_id="u1", epoch=0)
            task = {"id": "t1", "goal": "g",
                    "verify_commands": ["pytest -q"]}
            with mock.patch.object(QR, "_node_dir", return_value=node), \
                 mock.patch.object(QR.GITCMD, "run", return_value=SimpleNamespace(
                     returncode=0, stdout="base123\n", stderr="")), \
                 mock.patch.object(QR, "_run_shared_task", side_effect=fake_shared), \
                 mock.patch("agent_stack.flow.workspace.make_isolated_tree",
                            side_effect=fake_make), \
                 mock.patch("agent_stack.flow.workspace.remove_isolated_tree",
                            side_effect=fake_remove), \
                 mock.patch("agent_stack.runtime.capacity.priority_scope",
                            side_effect=lambda *a, **k: contextlib.nullcontext()):
                res = QR._run_arena_phase_task(ctx, u, "executor", task,
                                               Path(td), Path(td), 30, 3)
            self.assertTrue(res["verify_ok"])
            self.assertEqual(res["task_id"], "t1")
            self.assertEqual(res["arena"]["label"], "c2")
            self.assertEqual(res["arena"]["k"], 3)
            self.assertEqual(len(removed), 2)
            self.assertTrue(any("tree-t1-c2" in p for p in removed) is False)
            self.assertTrue(any(e.get("event") == "unit.arena.scored" for e in events))
            rec = json.loads((node / "arena-t1.json").read_text(encoding="utf-8"))
            self.assertEqual(rec["selected"], "c2")
            self.assertEqual(len(rec["candidates"]), 3)

    def test_arena_all_failed_cleans_up_and_does_not_pick(self):
        with tempfile.TemporaryDirectory() as td:
            removed = []

            def fake_shared(ctx, u, role, task, base_ref, feedback_root, wt,
                            verify_timeout_s=120, *, isolated=False,
                            branch="", arena_note=""):
                return {"task_id": task["id"], "cwd": str(wt),
                        "base_ref": base_ref, "output": "", "model": "m",
                        "verify_ok": False, "verify": "fail",
                        "committed": False, "isolated": True,
                        "branch": branch, "worktree_path": str(wt),
                        "changed_files": []}

            ctx, events = self._ctx()
            u = SimpleNamespace(unit_id="u1", epoch=0)
            task = {"id": "t2", "goal": "g",
                    "verify_commands": ["pytest -q"]}
            with mock.patch.object(QR, "_node_dir", return_value=Path(td)), \
                 mock.patch.object(QR.GITCMD, "run", return_value=SimpleNamespace(
                     returncode=0, stdout="base\n", stderr="")), \
                 mock.patch.object(QR, "_run_shared_task", side_effect=fake_shared), \
                 mock.patch("agent_stack.flow.workspace.make_isolated_tree",
                            side_effect=lambda ws, topic, uid, tid: (
                                Path(td) / f"tree-{tid}", f"branch/{tid}")), \
                 mock.patch("agent_stack.flow.workspace.remove_isolated_tree",
                            side_effect=lambda ws, p, b: removed.append(str(p))), \
                 mock.patch("agent_stack.runtime.capacity.priority_scope",
                            side_effect=lambda *a, **k: contextlib.nullcontext()):
                res = QR._run_arena_phase_task(ctx, u, "executor", task,
                                               Path(td), Path(td), 30, 2)
            self.assertFalse(res["verify_ok"])
            self.assertFalse(res["committed"])
            self.assertEqual(len(removed), 2)
            self.assertTrue(any(e.get("event") == "unit.arena.scored"
                                and e.get("selected") == "" for e in events))

    def test_arena_optional_blind_judge_uses_anonymous_display(self):
        with tempfile.TemporaryDirectory() as td:
            seed = "demo:u1:t1:0"
            order = AR.blind_order(["c1", "c2"], seed)
            picked = "A"

            def fake_shared(ctx, u, role, task, base_ref, feedback_root, wt,
                            verify_timeout_s=120, *, isolated=False,
                            branch="", arena_note=""):
                label = str(task["id"]).rsplit("-", 1)[-1]
                return {"task_id": task["id"], "cwd": str(wt),
                        "base_ref": base_ref, "output": f"out-{label}",
                        "model": f"cheap-{label}", "verify_ok": True,
                        "verify": "ok", "committed": True, "isolated": True,
                        "branch": branch, "worktree_path": str(wt),
                        "changed_files": ["a"] if label == "c1" else ["a", "b"]}

            ctx, events = self._ctx()
            # fake ctx needs topic; same as _ctx
            u = SimpleNamespace(unit_id="u1", epoch=0, goal="g")
            task = {"id": "t1", "goal": "do it",
                    "verify_commands": ["pytest -q"]}
            seen_prompts = []

            def fake_llm(ctx_, u_, prompt, **kw):
                seen_prompts.append(prompt)
                return {"display": picked, "why": "ok"}

            with mock.patch.object(QR, "_node_dir", return_value=Path(td)), \
                 mock.patch.object(QR.GITCMD, "run", return_value=SimpleNamespace(
                     returncode=0, stdout="base\n", stderr="")), \
                 mock.patch.object(QR, "_run_shared_task", side_effect=fake_shared), \
                 mock.patch.object(QR, "_call_llm", side_effect=fake_llm), \
                 mock.patch("agent_stack.flow.workspace.make_isolated_tree",
                            side_effect=lambda ws, topic, uid, tid: (
                                Path(td) / f"tree-{tid}", f"branch/{tid}")), \
                 mock.patch("agent_stack.flow.workspace.remove_isolated_tree"), \
                 mock.patch("agent_stack.runtime.capacity.priority_scope",
                            side_effect=lambda *a, **k: contextlib.nullcontext()), \
                 mock.patch.dict(os.environ, {AR._JUDGE_ENV: "1"}):
                res = QR._run_arena_phase_task(ctx, u, "executor", task,
                                               Path(td), Path(td), 30, 2)
            self.assertTrue(res["verify_ok"])
            self.assertEqual(res["arena"]["label"], order[0])
            self.assertTrue(any("盲测裁判" in p for p in seen_prompts))
            self.assertTrue(all("cheap-" not in p for p in seen_prompts))
            rec = json.loads((Path(td) / "arena-t1.json").read_text(encoding="utf-8"))
            self.assertTrue(rec["judge_used"])

    def test_phase_task_hook_uses_arena_when_env_set(self):
        ctx, _ = self._ctx()
        u = SimpleNamespace(unit_id="u1", epoch=0)
        task = {"id": "t3", "goal": "g",
                "verify_commands": ["grep -q x a.md"]}
        sentinel = {"arena": True}
        with mock.patch.dict(os.environ, {AR._K_ENV: "3",
                         AR._EXPERIMENT_ENV: "1"}), \
             mock.patch.object(QR, "_run_arena_phase_task",
                               return_value=sentinel) as fake:
            out = QR._run_phase_task(ctx, u, "executor", task, Path("."),
                                     Path("."), 30, False)
        self.assertEqual(out, sentinel)
        self.assertEqual(fake.call_args.args[-1], 3)

    def test_phase_task_forces_single_without_experiment_opt_in(self):
        ctx, _ = self._ctx()
        u = SimpleNamespace(unit_id="u1", epoch=0)
        task = {"id": "t4", "goal": "g", "write_set": ["src/app.py"],
                "verify_commands": ["grep -q x a.md"]}
        sentinel = {"single": True}
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ):
            os.environ.pop(AR._EXPERIMENT_ENV, None)
            with mock.patch.object(AR, "requested_k", return_value=3), \
                 mock.patch.object(QR, "_run_arena_phase_task") as arena, \
                 mock.patch.object(QR, "_run_shared_task",
                                   return_value=sentinel), \
                 mock.patch.object(QR.GITCMD, "run", return_value=SimpleNamespace(
                     returncode=0, stdout="base\n", stderr="")), \
                 mock.patch("agent_stack.runtime.capacity.priority_scope",
                            side_effect=lambda *a, **k: contextlib.nullcontext()):
                out = QR._run_phase_task(
                    ctx, u, "executor", task, Path(td) / "workspace",
                    Path(td), 30, False)
        self.assertEqual(out, sentinel)
        arena.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
