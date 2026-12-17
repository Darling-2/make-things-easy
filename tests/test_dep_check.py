#!/usr/bin/env python3
"""dep_parser 与 dep_check 单元测试：覆盖 AST 解析、import 提取、subprocess 检测、循环依赖检测。

本文件既可作为独立测试运行器运行，也可通过 `python3 -m unittest tests.test_dep_check` 发现并执行。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

# 导入被测模块
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SRC_DIR))

from agent_stack.dep_parser import (
    parse_file,
    parse_directory,
    filter_agent_stack_imports,
    filter_subprocess_couplings,
    ImportInfo,
    SubprocessCall,
    ImplicitCoupling,
    DependencyResult,
)

# Import dep_check functions directly since it's a script
import importlib.util
spec = importlib.util.spec_from_file_location("dep_check", SCRIPTS_DIR / "dep_check.py")
dep_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dep_check)


def _write_temp_file(tmpdir: Path, name: str, content: str) -> Path:
    """在临时目录写入文件并返回路径。"""
    file_path = tmpdir / name
    file_path.write_text(content, encoding="utf-8")
    return file_path


# --- Test functions (kept for standalone runner) ---

def test_parse_file_basic_imports() -> None:
    """基础 import 解析：import、from-import、别名。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        code = """
import os
import sys as system
from agent_stack.cli import main
from agent_stack.agents import planner, coder as c
from agent_stack import config
"""
        f = _write_temp_file(tmpdir, "test.py", code)
        result = parse_file(f)

        assert len(result.parse_errors) == 0, f"解析错误: {result.parse_errors}"
        assert len(result.imports) == 5, f"应有 5 个 import，实际 {len(result.imports)}"

        # 检查各 import
        mods = [imp.module for imp in result.imports]
        assert "os" in mods
        assert "sys" in mods
        assert "agent_stack.cli" in mods
        assert "agent_stack.agents" in mods
        assert "agent_stack" in mods

        # 检查别名
        sys_imp = next(imp for imp in result.imports if imp.module == "sys")
        assert sys_imp.alias == "system"

        # 检查 from-import 的 names
        agents_imp = next(imp for imp in result.imports if imp.module == "agent_stack.agents")
        assert agents_imp.is_from
        assert "planner" in agents_imp.names
        assert "coder" in agents_imp.names


def test_parse_file_subprocess_detection() -> None:
    """subprocess 调用检测：run、Popen、check_output 等。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        code = """
import subprocess
import os

subprocess.run(["python", "-m", "agent_stack.agents.coder"])
subprocess.Popen(["echo", "hello"])
subprocess.check_output(["ls", "-la"])
os.system("python script.py")
os.popen("cat file.txt")
"""
        f = _write_temp_file(tmpdir, "test.py", code)
        result = parse_file(f)

        assert len(result.parse_errors) == 0
        # 现在 subprocess_calls 只包含直接调用，不包含隐式耦合
        assert len(result.subprocess_calls) == 5, f"应检测到 5 个直接 subprocess 调用，实际 {len(result.subprocess_calls)}"

        # 检查调用类型
        types = {call.call_type for call in result.subprocess_calls}
        assert "run" in types
        assert "Popen" in types
        assert "check_output" in types
        assert "os.system" in types
        assert "os.popen" in types


def test_parse_file_implicit_couplings() -> None:
    """隐式耦合检测：python -m module、python script.py。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        code = """
import subprocess

# 隐式模块调用
subprocess.run(["python", "-m", "agent_stack.agents.planner"])
subprocess.run(["python3", "-m", "agent_stack.flow.autonomy"])

# 隐式脚本调用
subprocess.run(["python", "scripts/deploy.py"])
subprocess.run(["python3", "/path/to/script.py"])
"""
        f = _write_temp_file(tmpdir, "test.py", code)
        result = parse_file(f)

        assert len(result.parse_errors) == 0

        # 隐式耦合现在在 implicit_couplings 中
        assert len(result.implicit_couplings) == 4, f"应有 4 个隐式耦合，实际 {len(result.implicit_couplings)}"

        modules = [c.command for c in result.implicit_couplings if c.coupling_type == "implicit_module"]
        assert "python -m agent_stack.agents.planner" in modules
        assert "python -m agent_stack.flow.autonomy" in modules

        scripts = [c.command for c in result.implicit_couplings if c.coupling_type == "implicit_script"]
        assert any("deploy.py" in s for s in scripts)
        assert any("script.py" in s for s in scripts)

        # 直接 subprocess 调用也应该存在（4 个）
        assert len(result.subprocess_calls) == 4


def test_parse_directory_multiple_files() -> None:
    """多文件目录扫描。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        # 创建模拟 agent_stack 结构
        (tmpdir / "agents").mkdir()
        (tmpdir / "flow").mkdir()

        _write_temp_file(tmpdir, "agents/planner.py", "from agent_stack.cli import main\n")
        _write_temp_file(tmpdir, "agents/coder.py", "import agent_stack.config\n")
        _write_temp_file(tmpdir, "flow/autonomy.py", "import subprocess\nsubprocess.run(['python', '-m', 'agent_stack.agents.coder'])\n")

        results = parse_directory(tmpdir)

        assert len(results) == 3
        total_imports = sum(len(r.imports) for r in results)
        assert total_imports == 3


def test_filter_agent_stack_imports() -> None:
    """agent_stack 内部 import 关系提取。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        # 模拟 src/agent_stack 结构
        src_agent_stack = tmpdir / "src" / "agent_stack"
        (src_agent_stack / "agents").mkdir(parents=True)
        (src_agent_stack / "cli").mkdir(parents=True)

        _write_temp_file(src_agent_stack, "agents/planner.py", "from agent_stack.cli import main\nfrom agent_stack.config import Config\n")
        _write_temp_file(src_agent_stack, "cli/main.py", "import agent_stack.agents.planner\n")

        results = parse_directory(src_agent_stack)
        edges = filter_agent_stack_imports(results, base_dir=src_agent_stack)

        # planner -> cli, config
        assert "agents.planner" in edges
        assert "cli" in edges["agents.planner"]
        assert "config" in edges["agents.planner"]

        # cli.main -> agents.planner
        assert "cli.main" in edges
        assert "agents.planner" in edges["cli.main"]


def test_filter_subprocess_couplings() -> None:
    """subprocess 耦合信息提取（包含直接调用和隐式耦合）。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        code = """
import subprocess
subprocess.run(["python", "-m", "agent_stack.agents.coder"])
"""
        f = _write_temp_file(tmpdir, "test.py", code)
        results = parse_directory(tmpdir)
        couplings = filter_subprocess_couplings(results)

        # 应该有 1 个直接调用 + 1 个隐式耦合 = 2 个
        assert len(couplings) == 2, f"应有 2 个耦合，实际 {len(couplings)}"

        # 找到隐式耦合
        implicit = [c for c in couplings if c["call_type"] == "implicit_module"]
        assert len(implicit) == 1
        c = implicit[0]
        assert "agent_stack.agents.coder" in c["command"]
        assert c["line"] == 3


def test_detect_cycles_no_cycle() -> None:
    """无循环依赖时的检测。"""
    edges = {
        "a": {"b"},
        "b": {"c"},
        "c": set(),
    }
    cycles = dep_check.detect_cycles(edges)
    assert cycles == [], f"应无循环，实际: {cycles}"


def test_detect_cycles_simple_cycle() -> None:
    """简单双向循环检测。"""
    edges = {
        "a": {"b"},
        "b": {"a"},
    }
    cycles = dep_check.detect_cycles(edges)
    assert len(cycles) == 1
    # 循环应包含 a->b->a
    cycle = cycles[0]
    assert cycle[0] == cycle[-1]  # 首尾相同
    assert "a" in cycle and "b" in cycle


def test_detect_cycles_three_node_cycle() -> None:
    """三节点循环检测。"""
    edges = {
        "a": {"b"},
        "b": {"c"},
        "c": {"a"},
    }
    cycles = dep_check.detect_cycles(edges)
    assert len(cycles) == 1
    cycle = cycles[0]
    assert len(cycle) == 4  # a->b->c->a (首尾相同)


def test_detect_cycles_multiple_cycles() -> None:
    """多个独立循环检测。"""
    edges = {
        "a": {"b"},
        "b": {"a"},      # 循环 1
        "c": {"d"},
        "d": {"c"},      # 循环 2
        "e": {"f"},
        "f": set(),      # 无循环
    }
    cycles = dep_check.detect_cycles(edges)
    assert len(cycles) == 2


def test_dep_check_json_output() -> None:
    """dep_check JSON 输出格式验证。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        src = tmpdir / "src" / "agent_stack"
        (src / "agents").mkdir(parents=True)
        _write_temp_file(src, "agents/planner.py", "from agent_stack.cli import main\n")

        # 直接调用内部逻辑
        from agent_stack.dep_parser import parse_directory, filter_agent_stack_imports, filter_subprocess_couplings
        results = parse_directory(src)
        edges = filter_agent_stack_imports(results, base_dir=src)
        couplings = filter_subprocess_couplings(results)
        cycles = dep_check.detect_cycles(edges)

        output = {
            "import_edges": {k: sorted(v) for k, v in edges.items()},
            "cycles": cycles,
            "subprocess_couplings": couplings,
            "summary": {
                "files_scanned": len(results),
                "files_with_errors": sum(1 for r in results if r.parse_errors),
                "total_imports": sum(len(r.imports) for r in results),
                "total_subprocess": sum(len(r.subprocess_calls) + len(r.implicit_couplings) for r in results),
            },
        }

        json_str = json.dumps(output, ensure_ascii=False, indent=2)
        parsed = json.loads(json_str)

        assert "import_edges" in parsed
        assert "cycles" in parsed
        assert "subprocess_couplings" in parsed
        assert "summary" in parsed
        assert parsed["summary"]["files_scanned"] == 1


def test_parse_file_syntax_error() -> None:
    """语法错误文件的处理。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        _write_temp_file(tmpdir, "bad.py", "def foo(:\n    pass\n")
        result = parse_file(tmpdir / "bad.py")

        assert len(result.parse_errors) == 1
        assert "Syntax error" in result.parse_errors[0]


def test_parse_file_read_error() -> None:
    """读取错误文件的处理。"""
    result = parse_file(Path("/nonexistent/path/file.py"))
    assert len(result.parse_errors) == 1
    assert "Failed to read file" in result.parse_errors[0]


# --- unittest.TestCase wrappers for `python3 -m unittest` discovery ---

class TestDepParserBasicImports(unittest.TestCase):
    def test_parse_file_basic_imports(self):
        test_parse_file_basic_imports()


class TestDepParserSubprocessDetection(unittest.TestCase):
    def test_parse_file_subprocess_detection(self):
        test_parse_file_subprocess_detection()


class TestDepParserImplicitCouplings(unittest.TestCase):
    def test_parse_file_implicit_couplings(self):
        test_parse_file_implicit_couplings()


class TestDepParserDirectory(unittest.TestCase):
    def test_parse_directory_multiple_files(self):
        test_parse_directory_multiple_files()


class TestFilterAgentStackImports(unittest.TestCase):
    def test_filter_agent_stack_imports(self):
        test_filter_agent_stack_imports()


class TestFilterSubprocessCouplings(unittest.TestCase):
    def test_filter_subprocess_couplings(self):
        test_filter_subprocess_couplings()


class TestCycleDetection(unittest.TestCase):
    def test_detect_cycles_no_cycle(self):
        test_detect_cycles_no_cycle()

    def test_detect_cycles_simple_cycle(self):
        test_detect_cycles_simple_cycle()

    def test_detect_cycles_three_node_cycle(self):
        test_detect_cycles_three_node_cycle()

    def test_detect_cycles_multiple_cycles(self):
        test_detect_cycles_multiple_cycles()


class TestDepCheckJSONOutput(unittest.TestCase):
    def test_dep_check_json_output(self):
        test_dep_check_json_output()


class TestParseErrors(unittest.TestCase):
    def test_parse_file_syntax_error(self):
        test_parse_file_syntax_error()

    def test_parse_file_read_error(self):
        test_parse_file_read_error()


# --- Standalone runner ---

def main() -> int:
    print("=" * 60)
    print("dep_parser / dep_check 单元测试")
    print("=" * 60)

    tests = [
        test_parse_file_basic_imports,
        test_parse_file_subprocess_detection,
        test_parse_file_implicit_couplings,
        test_parse_directory_multiple_files,
        test_filter_agent_stack_imports,
        test_filter_subprocess_couplings,
        test_detect_cycles_no_cycle,
        test_detect_cycles_simple_cycle,
        test_detect_cycles_three_node_cycle,
        test_detect_cycles_multiple_cycles,
        test_dep_check_json_output,
        test_parse_file_syntax_error,
        test_parse_file_read_error,
    ]

    failed = 0
    for test in tests:
        try:
            test()
            print(f"  ✓ {test.__name__}")
        except AssertionError as e:
            print(f"  ✗ {test.__name__}: 断言失败 - {e}")
            failed += 1
        except Exception as e:
            print(f"  ✗ {test.__name__}: 意外错误 - {e}")
            import traceback
            traceback.print_exc()
            failed += 1

    print("=" * 60)
    if failed:
        print(f"失败: {failed}/{len(tests)}")
        return 1
    else:
        print(f"全部通过: {len(tests)} 个测试")
        return 0


if __name__ == "__main__":
    sys.exit(main())