#!/usr/bin/env python3
"""多语言 RepoMap 与 planner_evidence 跨语言接线的自包含单测。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.core import repomap as RM  # noqa: E402
from agent_stack.flow import planner_evidence as PE  # noqa: E402


def write_file(ws: Path, rel: str, text: str) -> Path:
    path = ws / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def symbols_of(repo: dict, rel: str) -> list[dict]:
    for entry in repo["skeleton"]:
        if entry["path"] == rel:
            return entry["symbols"]
    return []


def names(symbols: list[dict]) -> list[str]:
    return [s["name"] for s in symbols]


class LanguageDetectionTests(unittest.TestCase):
    def test_suffix_detection_and_unknown(self):
        self.assertEqual(RM.detect_language("a.tsx"), "typescript")
        self.assertEqual(RM.detect_language("a.rs"), "rust")
        self.assertEqual(RM.detect_language("a.hpp"), "cpp")
        self.assertIsNone(RM.detect_language("a.txt"))
        self.assertIsNone(RM.detect_language("a"))


class PythonExtractionTests(unittest.TestCase):
    def test_imports_symbols_spans_and_comment_strings(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "pkg/__init__.py", "")
            write_file(ws, "pkg/thing.py", "class Thing:\n    pass\n")
            write_file(ws, "a.py", (
                "import os\n"
                "from .pkg import thing\n"
                "# def ignored():\n"
                'x = "def fake()"\n'
                "def run(x: int) -> str:\n"
                "    return x\n"
                "class Svc:\n"
                "    def handle(self):\n"
                "        return 1\n"))
            repo = RM.build_repomap(ws)
            self.assertEqual(repo["languages"], {"python": 3})
            targets = {e["to"] for e in repo["links"]}
            self.assertIn("pkg/thing.py", targets)
            self.assertIn("pkg/__init__.py", targets)
            syms = symbols_of(repo, "a.py")
            by_name = {s["name"]: s for s in syms}
            self.assertEqual(names(syms), ["run", "Svc", "handle"])
            self.assertEqual(by_name["run"]["kind"], "function")
            self.assertEqual((by_name["run"]["line"],
                              by_name["run"]["end"],
                              by_name["run"]["span"]), (5, 6, 2))
            self.assertEqual(by_name["Svc"]["kind"], "class")
            self.assertEqual((by_name["Svc"]["line"],
                              by_name["Svc"]["end"]), (7, 9))
            self.assertEqual(by_name["handle"]["kind"], "method")
            self.assertEqual(by_name["handle"]["line"], 8)
            self.assertTrue(all(s["exported"] for s in syms))
            self.assertNotIn("fake", by_name)


class TypeScriptExtractionTests(unittest.TestCase):
    def test_imports_exports_interfaces_and_methods(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "foo.ts", "export class Foo {}\n")
            write_file(ws, "mod.ts", (
                'import { Foo } from "./foo";\n'
                'const hidden = "// not a comment";\n'
                "export interface Bar {\n"
                "  x: number;\n"
                "}\n"
                "export function greet(a: number): string {\n"
                "  return String(a);\n"
                "}\n"
                "export class Impl {\n"
                "  method() {\n"
                "    return 1;\n"
                "  }\n"
                "}\n"))
            repo = RM.build_repomap(ws)
            self.assertIn(
                {"from": "mod.ts", "to": "foo.ts"}, repo["links"])
            syms = symbols_of(repo, "mod.ts")
            by_name = {s["name"]: s for s in syms}
            self.assertEqual(by_name["Bar"]["kind"], "interface")
            self.assertEqual(by_name["greet"]["kind"], "function")
            self.assertEqual(by_name["Impl"]["kind"], "class")
            self.assertEqual(by_name["method"]["kind"], "method")
            self.assertEqual(by_name["Bar"]["line"], 3)
            self.assertEqual(by_name["greet"]["line"], 6)
            self.assertTrue(by_name["Bar"]["exported"])
            self.assertTrue(by_name["method"]["exported"])


class GoExtractionTests(unittest.TestCase):
    def test_import_block_receiver_method_and_exported(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "srv.go", (
                "package main\n"
                "import (\n"
                '  "fmt"\n'
                '  "strings"\n'
                ")\n"
                "func (s *Server) Handle() {\n"
                '  fmt.Println(strings.ToUpper("x"))\n'
                "}\n"
                "type Config struct {\n"
                "  Port int\n"
                "}\n"))
            repo = RM.build_repomap(ws)
            self.assertEqual(repo["languages"], {"go": 1})
            syms = symbols_of(repo, "srv.go")
            by_name = {s["name"]: s for s in syms}
            self.assertEqual(by_name["Handle"]["kind"], "method")
            self.assertEqual(by_name["Config"]["kind"], "type")
            self.assertTrue(by_name["Handle"]["exported"])
            self.assertTrue(by_name["Config"]["exported"])
            self.assertEqual(by_name["Handle"]["line"], 6)


class RustExtractionTests(unittest.TestCase):
    def test_use_mod_crate_resolution_and_pub(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "util/helper.rs", "pub fn helper() {}\n")
            write_file(ws, "data.rs", "pub fn load() {}\n")
            write_file(ws, "lib.rs", (
                "use crate::util::helper;\n"
                "mod data;\n"
                "pub fn run() {\n"
                "  helper();\n"
                "}\n"
                "pub struct Item {}\n"))
            repo = RM.build_repomap(ws)
            targets = {(e["from"], e["to"]) for e in repo["links"]}
            self.assertIn(("lib.rs", "util/helper.rs"), targets)
            self.assertIn(("lib.rs", "data.rs"), targets)
            syms = symbols_of(repo, "lib.rs")
            by_name = {s["name"]: s for s in syms}
            self.assertEqual(by_name["run"]["kind"], "fn")
            self.assertEqual(by_name["Item"]["kind"], "struct")
            self.assertTrue(by_name["run"]["exported"])
            self.assertFalse(by_name["data"]["exported"])


class CppExtractionTests(unittest.TestCase):
    def test_include_resolution_function_class_method(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "local.h", "int local();\n")
            write_file(ws, "hdr.h", (
                '#include "local.h"\n'
                "int add(int a, int b) {\n"
                "  return a + b;\n"
                "}\n"
                "class Widget {\n"
                "public:\n"
                "  void ping() {}\n"
                "};\n"))
            repo = RM.build_repomap(ws)
            self.assertIn(
                {"from": "hdr.h", "to": "local.h"}, repo["links"])
            syms = symbols_of(repo, "hdr.h")
            by_name = {s["name"]: s for s in syms}
            self.assertEqual(by_name["add"]["kind"], "function")
            self.assertEqual(by_name["Widget"]["kind"], "class")
            self.assertEqual(by_name["ping"]["kind"], "method")
            self.assertEqual(by_name["add"]["line"], 2)
            self.assertEqual(by_name["Widget"]["line"], 5)


class UnknownAndEmptyTests(unittest.TestCase):
    def test_unknown_suffix_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "notes.txt", "import weird\n")
            write_file(ws, "data.json", '{"a": 1}\n')
            repo = RM.build_repomap(ws)
            self.assertEqual(repo["modules"], 0)
            self.assertEqual(repo["languages"], {})
            self.assertEqual(repo["skeleton"], [])

    def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as td:
            repo = RM.build_repomap(Path(td))
            self.assertEqual(repo["modules"], 0)
            self.assertEqual(repo["edges"], 0)
            self.assertEqual(repo["hubs"], [])


class CouplingAndCapsTests(unittest.TestCase):
    def test_indegree_hubs_deterministic(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "hub.py", "def core():\n    pass\n")
            for i in range(3):
                write_file(ws, f"user{i}.py", "import hub\n")
            first = RM.build_repomap(ws)
            second = RM.build_repomap(ws)
            self.assertEqual(json.dumps(first, sort_keys=True),
                             json.dumps(second, sort_keys=True))
            self.assertEqual(first["edges"], 3)
            self.assertEqual(first["hubs"][0],
                             {"path": "hub.py", "dependents": 3})

    def test_symbol_and_file_caps(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            body = "".join(
                f"def long_function_name_{i}(arg_{i}: int) -> int:\n"
                f"    return arg_{i}\n"
                for i in range(40))
            write_file(ws, "big.py", body)
            for i in range(12):
                write_file(ws, f"m{i}.py", "x = 1\n")
            repo = RM.build_repomap(
                ws, max_files=10, skeleton_files=2,
                symbols_per_file=3, signature_limit=20)
            self.assertTrue(repo["truncated"])
            self.assertEqual(repo["modules"], 10)
            for entry in repo["skeleton"]:
                self.assertLessEqual(len(entry["symbols"]), 3)
                for sym in entry["symbols"]:
                    self.assertLessEqual(len(sym["signature"]), 20)

    def test_json_serializable_and_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for i in range(30):
                write_file(ws, f"m{i}.ts",
                           f"export function f{i}() {{ return {i}; }}\n")
            repo = RM.build_repomap(ws)
            text = json.dumps(repo, ensure_ascii=False)
            self.assertTrue(text)
            json.loads(text)


class PurePythonCompatibilityTests(unittest.TestCase):
    def test_coupling_graph_exact_legacy_shape(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "a.py",
                        "import b\n\ndef run():\n    return b.x\n")
            write_file(ws, "b.py", "x = 1\n")
            graph = PE.coupling_graph(ws)
            self.assertEqual(set(graph),
                             {"modules", "edges", "hubs", "out_edges"})
            self.assertEqual(graph["modules"], 2)
            self.assertEqual(graph["edges"], 1)
            self.assertEqual(graph["hubs"],
                             [{"path": "b.py", "dependents": 1}])
            self.assertEqual(graph["out_edges"], {"a.py": ["b.py"]})
            self.assertNotIn("multilang", graph)

    def test_evidence_pack_exact_legacy_serialization(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "a.py",
                        "import b\n\ndef run():\n    return b.x\n")
            write_file(ws, "b.py", "x = 1\n")
            pack = PE.evidence_pack(ws, [], [])
            self.assertEqual(pack["schema"], "planner_evidence_v2")
            self.assertEqual(set(pack["coupling"]),
                             {"py_modules", "import_edges", "hubs"})
            self.assertEqual(pack["coupling"]["py_modules"], 2)
            expected = (
                '{"coupling": {"hubs": [{"dependents": 1, '
                '"path": "b.py"}], "import_edges": 1, "py_modules": 2}, '
                '"failures": [], "schema": "planner_evidence_v2", '
                '"siblings": [], "workspace": {"files": ['
                '{"bytes": 36, "path": "a.py"}, '
                '{"bytes": 6, "path": "b.py"}], '
                '"index_sha256": "a5f29b5db9f5c089", "tests": [], '
                '"total_bytes": 42, "total_files": 2, '
                '"truncated": false}}')
            actual = json.dumps(pack, sort_keys=True, ensure_ascii=False)
            self.assertEqual(actual, expected)
            text = PE.evidence_text(pack, limit=6000)
            self.assertEqual(text, "【规划证据包】" + expected)
            json.loads(text.split("【规划证据包】", 1)[1])

    def test_large_pure_python_pack_stays_valid_json(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for i in range(300):
                write_file(ws, f"mod{i:03d}.py", "x=1\n")
            pack = PE.evidence_pack(ws, [], [])
            text = PE.evidence_text(pack, limit=2000)
            payload = json.loads(text.split("【规划证据包】", 1)[1])
            self.assertNotIn("multilang", payload["coupling"])


class MixedStackWiringTests(unittest.TestCase):
    def test_coupling_graph_and_pack_carry_multilang(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "a.py", "import b\n")
            write_file(ws, "b.py", "x = 1\n")
            write_file(ws, "svc.ts",
                        'import { x } from "./b";\n'
                        "export class Svc {\n"
                        "  run() { return x; }\n"
                        "}\n")
            write_file(ws, "b.ts", "export const x = 1;\n")
            write_file(ws, "main.go",
                        "package main\n"
                        'import "fmt"\n'
                        "func main() { fmt.Println(\"hi\") }\n")
            graph = PE.coupling_graph(ws)
            self.assertIn("multilang", graph)
            ml = graph["multilang"]
            self.assertGreaterEqual(ml["modules"], 4)
            self.assertIn("typescript", ml["languages"])
            self.assertIn("go", ml["languages"])
            self.assertGreaterEqual(ml["edges"], 2)
            self.assertTrue(ml["skeleton"])
            pack = PE.evidence_pack(ws, [], [])
            self.assertEqual(pack["schema"], "planner_evidence_v2")
            self.assertIn("multilang", pack["coupling"])
            self.assertEqual(pack["coupling"]["py_modules"], 2)
            self.assertTrue(pack["coupling"]["multilang"]["skeleton"])
            text = PE.evidence_text(pack, limit=4000)
            payload = json.loads(text.split("【规划证据包】", 1)[1])
            self.assertIn("multilang", payload["coupling"])

    def test_non_python_only_project(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            write_file(ws, "app.ts", "export function boot() {}\n")
            graph = PE.coupling_graph(ws)
            self.assertEqual(graph["modules"], 0)
            self.assertEqual(graph["edges"], 0)
            self.assertEqual(graph["out_edges"], {})
            self.assertIn("multilang", graph)
            self.assertEqual(graph["multilang"]["languages"],
                             {"typescript": 1})

    def test_evidence_text_bounded_under_tight_limit(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for i in range(40):
                write_file(ws, f"src/f{i}.ts", (
                    f"export class Service{i} {{\n"
                    f"  methodA{i}(a: number): number {{ return a; }}\n"
                    f"  methodB{i}(b: string): string {{ return b; }}\n"
                    "}\n"))
            pack = PE.evidence_pack(ws, [], [])
            text = PE.evidence_text(pack, limit=1500)
            payload = json.loads(text.split("【规划证据包】", 1)[1])
            self.assertIsInstance(payload, dict)
            self.assertLessEqual(len(text), 1500 + 60)


if __name__ == "__main__":
    unittest.main()
