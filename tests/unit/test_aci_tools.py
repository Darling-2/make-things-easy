import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agent_stack.agents.drivers import aci_tools as ACI
from agent_stack.agents.drivers.api_agent import ApiAgent
from agent_stack.agents.drivers.base import RunRequest


def write_file(root, name, content):
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    return path


class EditFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_unique_replace(self):
        p = write_file(self.root, "a.txt", "one\ntwo\nthree\n")
        out = ACI.edit_file(str(p), "two", "TWO")
        self.assertTrue(out.startswith("OK"), out)
        self.assertEqual(p.read_text(encoding="utf-8"), "one\nTWO\nthree\n")

    def test_zero_hit_reports_candidates(self):
        p = write_file(self.root, "a.py", "def foo():\n    return 1\n")
        out = ACI.edit_file(str(p), "foo()\n    return 2", "x")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("未精确命中", out)
        self.assertIn("L1", out)
        self.assertEqual(p.read_text(encoding="utf-8"), "def foo():\n    return 1\n")

    def test_multiple_hits_reports_line_numbers(self):
        p = write_file(self.root, "a.txt", "x\nx\nx\n")
        out = ACI.edit_file(str(p), "x", "y")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("3 处", out)
        self.assertIn("L1", out)
        self.assertIn("L2", out)
        self.assertIn("L3", out)
        self.assertEqual(p.read_text(encoding="utf-8"), "x\nx\nx\n")

    def test_python_syntax_reject_keeps_file(self):
        original = "def ok():\n    return 1\n"
        p = write_file(self.root, "a.py", original)
        out = ACI.edit_file(str(p), "return 1", "return (:")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("Python", out)
        self.assertIn("L1", out)
        self.assertEqual(p.read_text(encoding="utf-8"), original)

    def test_json_syntax_reject_keeps_file(self):
        original = '{"a": 1}\n'
        p = write_file(self.root, "a.json", original)
        out = ACI.edit_file(str(p), '"a": 1', '"a":')
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("JSON", out)
        self.assertEqual(p.read_text(encoding="utf-8"), original)

    def test_utf8_and_atomic_content(self):
        p = write_file(self.root, "u.txt", "中文：旧值\n")
        out = ACI.edit_file(str(p), "旧值", "新值🎉")
        self.assertTrue(out.startswith("OK"), out)
        self.assertEqual(p.read_text(encoding="utf-8"), "中文：新值🎉\n")
        leftovers = [n for n in os.listdir(self.root) if n.startswith(".aci-edit-")]
        self.assertEqual(leftovers, [])

    def test_bad_arguments(self):
        self.assertTrue(ACI.edit_file("", "a", "b").startswith("ERROR"))
        self.assertTrue(ACI.edit_file(str(Path(self.root) / "missing"), "a", "b").startswith("ERROR"))
        p = write_file(self.root, "a.txt", "a")
        self.assertTrue(ACI.edit_file(str(p), "", "b").startswith("ERROR"))
        self.assertTrue(ACI.edit_file(str(p), "a", 1).startswith("ERROR"))

    def test_noop_same_text(self):
        p = write_file(self.root, "a.txt", "same\n")
        out = ACI.edit_file(str(p), "same", "same")
        self.assertTrue(out.startswith("OK"), out)


class ReadPageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.path = write_file(
            self.root, "lines.txt",
            "\n".join(f"line-{i}" for i in range(1, 11)) + "\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_range_with_numbers(self):
        out = ACI.read_page(str(self.path), 2, 4)
        self.assertIn("line-2", out)
        self.assertIn("line-4", out)
        self.assertNotIn("line-1", out)
        self.assertNotIn("line-5", out)

    def test_start_only(self):
        out = ACI.read_page(str(self.path), 8, None)
        self.assertIn("line-8", out)
        self.assertIn("line-10", out)
        self.assertNotIn("line-7", out)

    def test_bad_range(self):
        self.assertTrue(ACI.read_page(str(self.path), "x", None).startswith("ERROR"))
        self.assertTrue(ACI.read_page(str(self.path), 5, 2).startswith("ERROR"))

    def test_beyond_eof(self):
        out = ACI.read_page(str(self.path), 99, 100)
        self.assertIn("没有可显示", out)

    def test_large_file_tail(self):
        big = write_file(self.root, "big.txt",
                         "\n".join(f"L{i}" for i in range(1, 5001)) + "\n")
        out = ACI.read_page(str(big), 4990, 5000, max_lines=400)
        self.assertIn("L5000", out)
        self.assertNotIn("L4989", out)

    def test_output_cap(self):
        p = write_file(self.root, "long.txt",
                       "\n".join("x" * 40 for _ in range(5)) + "\n")
        out = ACI.read_page(str(p), 1, 5, max_chars=100)
        self.assertIn("分页上限", out)


class OutlineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_python_symbols(self):
        src = (
            "class Outer:\n"
            "    def method(self, x):\n"
            "        async def inner(self):\n"
            "            return x\n"
            "    async def run(self):\n"
            "        pass\n"
        )
        p = write_file(self.root, "m.py", src)
        out = ACI.outline_file(str(p))
        self.assertIn("class Outer", out)
        self.assertIn("def method(self, x)", out)
        self.assertIn("async def inner", out)
        self.assertIn("async def run", out)
        self.assertIn("[1-", out)
        self.assertIn("  def method", out)
        self.assertIn("    async def inner", out)

    def test_non_python_unsupported(self):
        p = write_file(self.root, "a.txt", "hello")
        out = ACI.outline_file(str(p))
        self.assertIn("仅支持 Python", out)

    def test_multilang_symbols(self):
        cases = {
            "a.ts": (
                "export function foo(a: number): number {\n"
                "  return a + 1\n}\n\n"
                "export class Bar {\n"
                "  run(): void {}\n}\n",
                ["function foo [1-3]", "class Bar [5-7]"]),
            "a.tsx": (
                "export function Foo() {\n  return <div/>;\n}\n",
                ["function Foo [1-3]"]),
            "a.js": (
                "function foo() {\n  return 1;\n}\n",
                ["function foo [1-3]"]),
            "a.go": (
                "package main\n\nfunc Foo() int {\n"
                "\treturn 1\n}\n\n"
                "type Bar struct {\n\tX int\n}\n",
                ["func Foo [3-5]", "type Bar [7-9]"]),
            "a.rs": (
                "pub fn foo() -> i32 {\n    1\n}\n\n"
                "struct Bar {\n    x: i32,\n}\n",
                ["fn foo [1-3]", "struct Bar [5-7]"]),
            "a.c": (
                "int foo(int x) {\n    return x;\n}\n\n"
                "struct Bar {\n    int x;\n};\n",
                ["function foo [1-3]", "class Bar [5-7]"]),
            "a.h": (
                "int foo(int x) { return x; }\n",
                ["function foo [1-1]"]),
            "a.cpp": (
                "int foo(int x) {\n    return x;\n}\n\n"
                "class Bar {\npublic:\n    int run();\n};\n",
                ["function foo [1-3]", "class Bar [5-8]"]),
            "a.hpp": (
                "class Bar {\npublic:\n    int run();\n};\n",
                ["class Bar [1-4]"]),
        }
        for name, (src, expected) in cases.items():
            with self.subTest(file=name):
                p = write_file(self.root, name, src)
                out = ACI.outline_file(str(p))
                for fragment in expected:
                    self.assertIn(fragment, out, out)

    def test_multilang_empty_symbols(self):
        p = write_file(self.root, "a.go", "package main\n")
        out = ACI.outline_file(str(p))
        self.assertIn("没有可提取的符号", out)

    def test_syntax_error(self):
        p = write_file(self.root, "bad.py", "def broken(:\n")
        out = ACI.outline_file(str(p))
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("语法错误", out)

    def test_empty_file(self):
        p = write_file(self.root, "empty.py", "")
        out = ACI.outline_file(str(p))
        self.assertIn("没有类或函数", out)


class SearchCodeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_basic_match_and_context(self):
        write_file(self.root, "a.py",
                   "before\nTARGET = 1\nafter\n")
        out = ACI.search_code("TARGET", root=self.root, cwd=self.root,
                             context_lines=1)
        self.assertIn("a.py", out)
        self.assertIn("TARGET = 1", out)
        self.assertIn("before", out)
        self.assertIn("after", out)

    def test_invalid_regex(self):
        out = ACI.search_code("(", root=self.root)
        self.assertTrue(out.startswith("ERROR"), out)

    def test_no_match(self):
        write_file(self.root, "a.py", "nothing here")
        self.assertEqual(ACI.search_code("ZZZ", root=self.root), "（无匹配）")

    def test_skip_git_and_cache_dirs(self):
        write_file(self.root, ".git/hooks/x.py", "SECRETMARK")
        write_file(self.root, "__pycache__/x.py", "SECRETMARK")
        write_file(self.root, "real.py", "SECRETMARK")
        out = ACI.search_code("SECRETMARK", root=self.root, cwd=self.root)
        self.assertIn("real.py", out)
        self.assertNotIn(".git", out)
        self.assertNotIn("__pycache__", out)

    def test_glob_filter(self):
        write_file(self.root, "a.py", "MARK")
        write_file(self.root, "b.txt", "MARK")
        out = ACI.search_code("MARK", path_glob="*.py", root=self.root)
        self.assertIn("a.py", out)
        self.assertNotIn("b.txt", out)

    def test_binary_skipped(self):
        p = Path(self.root) / "bin.dat"
        p.write_bytes(b"\x00\x01MARK\x00")
        self.assertEqual(ACI.search_code("MARK", root=self.root), "（无匹配）")

    def test_cwd_boundary(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        out = ACI.search_code("x", root=outside.name, cwd=self.root)
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("边界", out)

    def test_symlink_file_not_followed(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / "outside-marker.txt"
        target.write_text("OUTSIDE_MARK", encoding="utf-8")
        link = Path(self.root) / "link.txt"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前平台不支持符号链接")
        out = ACI.search_code("OUTSIDE_MARK", root=self.root, cwd=self.root)
        self.assertNotIn("OUTSIDE_MARK", out)

    def test_max_matches_cap(self):
        for i in range(60):
            write_file(self.root, f"f{i}.py", "MATCH\n")
        out = ACI.search_code("MATCH", root=self.root, max_matches=50)
        self.assertIn("上限", out)


class BudgetAndGuardTests(unittest.TestCase):
    def test_tier_budgets(self):
        self.assertEqual(ACI.resolve_max_steps(None, "lite", 8), 16)
        self.assertEqual(ACI.resolve_max_steps(None, "medium", 8), 32)
        self.assertEqual(ACI.resolve_max_steps(None, "heavy", 8), 64)

    def test_default_and_unknown(self):
        self.assertEqual(ACI.resolve_max_steps(None, None, 8), 8)
        self.assertEqual(ACI.resolve_max_steps(None, "weird", 8), 8)
        self.assertEqual(ACI.resolve_max_steps("", "heavy", 8), 64)

    def test_explicit_wins(self):
        self.assertEqual(ACI.resolve_max_steps(5, "heavy", 8), 5)
        self.assertEqual(ACI.resolve_max_steps("12", "lite", 8), 12)
        self.assertEqual(ACI.resolve_max_steps(0, "heavy", 8), 64)

    def test_guard_three_identical_failures(self):
        g = ACI.RepeatGuard()
        self.assertEqual(g.observe("edit_file", {"p": "a"}, "ERROR: x"), "")
        self.assertEqual(g.observe("edit_file", {"p": "a"}, "ERROR: x"), "")
        correction = g.observe("edit_file", {"p": "a"}, "ERROR: x")
        self.assertIn("edit_file", correction)
        self.assertEqual(g.observe("edit_file", {"p": "a"}, "ERROR: x"), "")

    def test_guard_success_resets(self):
        g = ACI.RepeatGuard()
        g.observe("f", {"a": 1}, "ERROR: x")
        g.observe("f", {"a": 1}, "ERROR: x")
        self.assertEqual(g.observe("f", {"a": 1}, "OK"), "")
        self.assertEqual(g.observe("f", {"a": 1}, "ERROR: x"), "")
        self.assertEqual(g.observe("f", {"a": 1}, "ERROR: x"), "")
        self.assertIn("f", g.observe("f", {"a": 1}, "ERROR: x"))

    def test_guard_different_args_resets(self):
        g = ACI.RepeatGuard()
        g.observe("f", {"a": 1}, "ERROR: x")
        g.observe("f", {"a": 1}, "ERROR: x")
        self.assertEqual(g.observe("f", {"a": 2}, "ERROR: x"), "")

    def test_guard_only_error_prefix(self):
        g = ACI.RepeatGuard()
        for _ in range(5):
            self.assertEqual(g.observe("f", {}, "OK: done"), "")


class RequestBudgetTests(unittest.TestCase):
    def _req(self, difficulty="normal", depth_tier=None):
        return SimpleNamespace(difficulty=difficulty, depth_tier=depth_tier)

    def test_difficulty_clues(self):
        self.assertEqual(
            ACI.request_step_budget(self._req("light"), None, 8), 16)
        self.assertEqual(
            ACI.request_step_budget(self._req("normal"), None, 8), 32)
        self.assertEqual(
            ACI.request_step_budget(self._req("heavy"), None, 8), 64)

    def test_depth_tier_precedence_and_fallback(self):
        self.assertEqual(ACI.request_step_budget(
            self._req("heavy", "lite"), None, 8), 16)
        self.assertEqual(ACI.request_step_budget(
            self._req("normal", "medium"), None, 8), 32)
        self.assertEqual(ACI.request_step_budget(
            self._req("weird", "unknown"), None, 8), 8)
        self.assertEqual(ACI.request_step_budget(
            self._req("heavy", "unknown"), None, 8), 64)

    def test_explicit_wins_with_resolve_semantics(self):
        self.assertEqual(ACI.request_step_budget(
            self._req("heavy"), 3, 8), 3)
        self.assertEqual(ACI.request_step_budget(
            self._req("lite"), "12", 8), 12)
        self.assertEqual(ACI.request_step_budget(
            self._req("heavy"), 0, 8), 64)
        self.assertEqual(ACI.request_step_budget(
            self._req("heavy"), "", 8), 64)

    def test_configured_fallback(self):
        self.assertEqual(ACI.request_step_budget(
            self._req("unknown"), None, 20), 20)
        self.assertEqual(ACI.request_step_budget(
            self._req("", "unknown"), None, 20), 20)


class ReadFileSchemaTests(unittest.TestCase):
    def setUp(self):
        self.agent = ApiAgent("x", {"tools": "files", "tool_approval": False})

    def test_pagination_properties(self):
        schemas = self.agent._tool_schemas(["read_file"])
        read_file = next(s for s in schemas
                         if s["function"]["name"] == "read_file")
        parameters = read_file["function"]["parameters"]
        props = parameters["properties"]
        self.assertEqual(props["start_line"]["type"], "integer")
        self.assertEqual(props["end_line"]["type"], "integer")
        self.assertIn("分页", props["start_line"]["description"])
        self.assertIn("分页", props["end_line"]["description"])
        self.assertEqual(parameters["required"], ["path"])
        self.assertNotIn("start_line", parameters["required"])
        self.assertNotIn("end_line", parameters["required"])


class ApiWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.agent = ApiAgent("x", {"tools": "files", "tool_approval": False})
        self.req = RunRequest(role="executor", prompt="p", cwd=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_allowed_and_schema_and_help(self):
        allowed = self.agent._allowed_tools()
        self.assertIn("edit_file", allowed)
        self.assertIn("outline_file", allowed)
        self.assertIn("search_code", allowed)
        schemas = self.agent._tool_schemas(allowed)
        names = {s["function"]["name"] for s in schemas}
        self.assertIn("edit_file", names)
        self.assertIn("outline_file", names)
        self.assertIn("search_code", names)
        self.assertIn("edit_file", self.agent._tool_help(allowed))

    def test_edit_through_tool(self):
        write_file(self.root, "a.txt", "old\n")
        out = self.agent._tool(self.req, "edit_file",
                               {"path": "a.txt", "old_text": "old",
                                "new_text": "new"})
        self.assertTrue(out.startswith("OK"), out)
        self.assertEqual((Path(self.root) / "a.txt").read_text(), "new\n")

    def test_outline_through_tool(self):
        write_file(self.root, "m.py", "def f():\n    pass\n")
        out = self.agent._tool(self.req, "outline_file", {"path": "m.py"})
        self.assertIn("def f", out)

    def test_search_through_tool(self):
        write_file(self.root, "m.py", "NEEDLE = 1\n")
        out = self.agent._tool(self.req, "search_code",
                               {"pattern": "NEEDLE", "path_glob": "*.py"})
        self.assertIn("NEEDLE", out)

    def test_paged_read_through_tool(self):
        write_file(self.root, "l.txt",
                   "\n".join(f"L{i}" for i in range(1, 9)) + "\n")
        out = self.agent._tool(self.req, "read_file",
                               {"path": "l.txt", "start_line": 2, "end_line": 4})
        self.assertIn("L2", out)
        self.assertNotIn("L5", out)

    def test_legacy_read_unchanged(self):
        write_file(self.root, "l.txt", "hello\n")
        out = self.agent._tool(self.req, "read_file", {"path": "l.txt"})
        self.assertEqual(out, "hello\n")

    def test_large_file_still_rejected_without_pagination(self):
        write_file(self.root, "big.txt", "x" * (256 * 1024 + 10))
        out = self.agent._tool(self.req, "read_file", {"path": "big.txt"})
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("上限", out)

    def test_edit_sensitive_blocked(self):
        write_file(self.root, ".env", "SECRET=1\n")
        out = self.agent._tool(self.req, "edit_file",
                               {"path": ".env", "old_text": "SECRET=1",
                                "new_text": "SECRET=2"})
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertEqual((Path(self.root) / ".env").read_text(), "SECRET=1\n")

    def test_edit_path_escape_blocked(self):
        out = self.agent._tool(self.req, "edit_file",
                               {"path": "../outside.txt", "old_text": "a",
                                "new_text": "b"})
        self.assertTrue(out.startswith("ERROR"), out)

    def test_edit_symlink_blocked(self):
        target = write_file(self.root, "ok.txt", "hi\n")
        link = Path(self.root) / "link.txt"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("当前平台不支持符号链接")
        out = self.agent._tool(self.req, "edit_file",
                               {"path": "link.txt", "old_text": "hi",
                                "new_text": "ho"})
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertEqual(target.read_text(), "hi\n")

    def test_search_skips_sensitive_files(self):
        write_file(self.root, ".env", "SECRETMARK\n")
        out = self.agent._tool(self.req, "search_code",
                               {"pattern": "SECRETMARK"})
        self.assertNotIn("SECRETMARK", out)

    def test_depth_budget_wiring(self):
        heavy = ApiAgent("x", {"tools": "files", "depth_tier": "heavy"})
        self.assertEqual(heavy.max_steps, 64)
        explicit = ApiAgent("x", {"tools": "files", "depth_tier": "heavy",
                                  "max_steps": 3})
        self.assertEqual(explicit.max_steps, 3)
        plain = ApiAgent("x", {"tools": "files"})
        self.assertEqual(plain.max_steps, 8)

    def _run_to_cap(self, agent, difficulty):
        req = RunRequest(role="executor", prompt="p", cwd=self.root,
                         difficulty=difficulty)
        agent._call_step = lambda *a, **k: (None, {})
        agent._process_step_outcome = (
            lambda *a, **k: ("", [], None, 0, 0, ""))
        return agent.run(req)

    def test_run_dynamic_steps_by_difficulty(self):
        for difficulty, budget in (("light", 16), ("normal", 32),
                                   ("heavy", 64)):
            agent = ApiAgent("x", {"tools": "files", "tool_approval": False,
                                   "endpoint": "http://127.0.0.1:9/v1",
                                   "model": "m"})
            res = self._run_to_cap(agent, difficulty)
            self.assertEqual(res.meta["steps"], budget, res.error)
            self.assertIn(f"max_steps={budget}", res.error)

    def test_run_explicit_steps_override_difficulty(self):
        agent = ApiAgent("x", {"tools": "files", "tool_approval": False,
                               "endpoint": "http://127.0.0.1:9/v1",
                               "model": "m", "max_steps": 3})
        res = self._run_to_cap(agent, "heavy")
        self.assertEqual(res.meta["steps"], 3)
        self.assertIn("max_steps=3", res.error)

    def test_repeat_note_appends_user_message(self):
        messages = []
        for _ in range(3):
            self.agent._note_failure_repeat(
                "edit_file", {"path": "a.txt"}, "ERROR: boom", messages)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["role"], "user")
        self.assertIn("连续 3 次", messages[0]["content"])


class ApiResilientStepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-steps-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_positive_progress_extends_tool_loop_budget(self):
        from agent_stack.agents.drivers.base import RunResult
        agent = ApiAgent("x", {"tools": "files", "tool_approval": False,
                               "endpoint": "http://127.0.0.1:9/v1",
                               "model": "m", "max_steps": 3})
        calls = {"n": 0}
        agent._call_step = lambda *a, **k: (None, {})

        def outcome(req, res, **kw):
            calls["n"] += 1
            messages = kw.get("messages") or []
            agent._note_failure_repeat(
                "edit_file", {"path": "x.py"}, "OK: 写入", messages)
            terminal = None
            if calls["n"] >= 5:
                terminal = RunResult(rc=0, out="done", model="m")
            return ("", messages, terminal, 0, 0, "")

        agent._process_step_outcome = outcome
        req = RunRequest(role="executor", prompt="p", cwd=self.root,
                         difficulty="heavy")
        res = agent.run(req)
        self.assertEqual(res.rc, 0, res.error)
        self.assertEqual(res.out, "done")
        self.assertEqual(calls["n"], 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
