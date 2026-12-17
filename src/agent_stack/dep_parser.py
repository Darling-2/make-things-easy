#!/usr/bin/env python3
"""Core AST-based dependency parser for agent-stack.

Detects explicit imports and implicit subprocess couplings in Python source code.
Provides cycle detection and dependency graph construction.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import NamedTuple


class ImportInfo(NamedTuple):
    """Information about an import statement."""
    module: str  # Full module name (e.g., "agent_stack.cli.main")
    alias: str | None  # Alias if any (e.g., "as foo")
    lineno: int  # Line number in source
    is_from: bool  # True for "from X import Y", False for "import X"
    names: tuple[str, ...]  # Imported names for from-import


class SubprocessCall(NamedTuple):
    """Information about a subprocess call."""
    command: str  # The command being run (first argument)
    args: tuple[str, ...]  # All arguments
    lineno: int  # Line number in source
    call_type: str  # "run", "popen", "call", "check_output", etc.


class ImplicitCoupling(NamedTuple):
    """Information about an implicit coupling via subprocess."""
    command: str  # The reconstructed command (e.g., "python -m agent_stack.foo")
    args: tuple[str, ...]  # Original arguments
    lineno: int  # Line number in source
    coupling_type: str  # "implicit_module", "implicit_script"


class DependencyResult(NamedTuple):
    """Result of dependency analysis for a single file."""
    file_path: Path
    imports: tuple[ImportInfo, ...]
    subprocess_calls: tuple[SubprocessCall, ...]  # Direct subprocess/os calls
    implicit_couplings: tuple[ImplicitCoupling, ...]  # Implicit python -m / script.py couplings
    parse_errors: tuple[str, ...]


# Patterns for detecting subprocess calls
SUBPROCESS_PATTERNS = {
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
    "subprocess.getstatusoutput",
    "subprocess.getoutput",
}

# Additional patterns for os.system, os.popen, etc.
OS_PATTERNS = {
    "os.system",
    "os.popen",
    "os.popen2",
    "os.popen3",
    "os.popen4",
}


def _get_call_name(node: ast.expr) -> str | None:
    """Extract the fully qualified name of a call target."""
    if isinstance(node, ast.Name):
        return node.id
    elif isinstance(node, ast.Attribute):
        # Build the full chain: module.submodule.function
        parts = []
        current = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
            return ".".join(reversed(parts))
    return None


def _extract_call_args(node: ast.Call) -> list[str]:
    """Extract string arguments from a call node."""
    args: list[str] = []
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            args.append(arg.value)
        elif isinstance(arg, ast.List):
            # Handle list literals like ["python", "-c", "..."]
            list_items: list[str] = []
            for elt in arg.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    list_items.append(elt.value)
            if list_items:
                args.append(" ".join(list_items))
        elif isinstance(arg, ast.JoinedStr):  # f-string
            # Try to extract the constant parts
            parts: list[str] = []
            for value in arg.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
            if parts:
                args.append("".join(parts))
    return args


def _extract_imports(tree: ast.AST) -> list[ImportInfo]:
    """Extract all import statements from an AST."""
    imports: list[ImportInfo] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(
                    ImportInfo(
                        module=alias.name,
                        alias=alias.asname,
                        lineno=node.lineno,
                        is_from=False,
                        names=(alias.name,),
                    )
                )
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names = tuple(alias.name for alias in node.names)
                imports.append(
                    ImportInfo(
                        module=node.module,
                        alias=None,  # from-imports don't have a single alias
                        lineno=node.lineno,
                        is_from=True,
                        names=names,
                    )
                )
    return imports


def _extract_subprocess_calls(tree: ast.AST) -> list[SubprocessCall]:
    """Extract subprocess and os.* calls from an AST."""
    calls: list[SubprocessCall] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        # Get the function being called as a dotted name
        func_name = _get_call_name(node.func)
        if not func_name:
            continue

        # Check subprocess patterns
        if func_name in SUBPROCESS_PATTERNS:
            args = _extract_call_args(node)
            command = args[0] if args else ""
            calls.append(
                SubprocessCall(
                    command=command,
                    args=tuple(args),
                    lineno=node.lineno,
                    call_type=func_name.split(".")[-1],
                )
            )
        # Check os patterns
        elif func_name in OS_PATTERNS:
            args = _extract_call_args(node)
            command = args[0] if args else ""
            calls.append(
                SubprocessCall(
                    command=command,
                    args=tuple(args),
                    lineno=node.lineno,
                    call_type=f"os.{func_name.split('.')[-1]}",
                )
            )

    return calls


def _detect_implicit_couplings(tree: ast.AST, file_path: Path) -> list[ImplicitCoupling]:
    """Detect implicit couplings via subprocess calls to other Python modules.

    Looks for patterns like:
    - subprocess.run(["python", "-m", "module"])
    - subprocess.Popen(["python", "script.py"])
    - os.system("python -m module")
    """
    couplings: list[ImplicitCoupling] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        func_name = _get_call_name(node.func)
        if not func_name:
            continue

        # Only check subprocess and os patterns that have arguments
        if func_name not in SUBPROCESS_PATTERNS | OS_PATTERNS:
            continue

        args = _extract_call_args(node)
        if not args:
            continue

        cmd_str = args[0]

        # Check for python -m module pattern
        m_match = re.search(r"\bpython\d*\s+-m\s+(\S+)", cmd_str)
        if m_match:
            module = m_match.group(1)
            couplings.append(
                ImplicitCoupling(
                    command=f"python -m {module}",
                    args=tuple(args),
                    lineno=node.lineno,
                    coupling_type="implicit_module",
                )
            )
            # Still check for python script.py pattern below too if applicable
            # but avoid double-counting if it's the same invocation
            continue

        # Check for python script.py pattern
        py_match = re.search(r"\bpython\d*\s+\S+\.py\b", cmd_str)
        if py_match:
            couplings.append(
                ImplicitCoupling(
                    command=cmd_str,
                    args=tuple(args),
                    lineno=node.lineno,
                    coupling_type="implicit_script",
                )
            )

    return couplings


def parse_file(file_path: Path) -> DependencyResult:
    """Parse a single Python file for dependencies.

    Returns a DependencyResult containing all extracted information.
    """
    parse_errors: list[str] = []
    imports: list[ImportInfo] = []
    subprocess_calls: list[SubprocessCall] = []
    implicit_couplings: list[ImplicitCoupling] = []

    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        parse_errors.append(f"Failed to read file: {e}")
        return DependencyResult(
            file_path=file_path,
            imports=tuple(),
            subprocess_calls=tuple(),
            implicit_couplings=tuple(),
            parse_errors=tuple(parse_errors),
        )

    try:
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError as e:
        parse_errors.append(f"Syntax error: {e}")
        return DependencyResult(
            file_path=file_path,
            imports=tuple(),
            subprocess_calls=tuple(),
            implicit_couplings=tuple(),
            parse_errors=tuple(parse_errors),
        )

    imports = _extract_imports(tree)
    subprocess_calls = _extract_subprocess_calls(tree)
    implicit_couplings = _detect_implicit_couplings(tree, file_path)

    return DependencyResult(
        file_path=file_path,
        imports=tuple(imports),
        subprocess_calls=tuple(subprocess_calls),
        implicit_couplings=tuple(implicit_couplings),
        parse_errors=tuple(parse_errors),
    )


def parse_directory(target_dir: Path, pattern: str = "**/*.py") -> list[DependencyResult]:
    """Parse all Python files in a directory.

    Returns a list of DependencyResult, one per file.
    """
    results: list[DependencyResult] = []
    for file_path in target_dir.rglob(pattern):
        if file_path.is_file():
            results.append(parse_file(file_path))
    return results


def filter_agent_stack_imports(
    results: list[DependencyResult], base_dir: Path | None = None
) -> dict[str, set[str]]:
    """Extract agent_stack internal import relationships.

    Returns a mapping from source module to set of target modules.
    Only includes imports where both source and target are under the agent_stack package.

    Args:
        results: List of DependencyResult from parse_directory
        base_dir: Base directory to compute relative paths from. If None, tries to infer
                  from common prefix containing "agent_stack".
    """
    edges: dict[str, set[str]] = {}

    # Infer base_dir if not provided: find common prefix containing "agent_stack"
    if base_dir is None:
        for result in results:
            parts = result.file_path.parts
            for i, part in enumerate(parts):
                if part == "agent_stack" and i > 0 and parts[i - 1] == "src":
                    base_dir = Path(*parts[: i + 1])
                    break
            if base_dir:
                break

    for result in results:
        # Determine the source module name from file path
        if base_dir:
            try:
                rel_path = result.file_path.relative_to(base_dir)
            except ValueError:  # noqa: swallow（relative_to 不出 base_dir 前缀=非本仓文件，跳过继续扫其余）
                continue
        else:
            # Fallback: try to find agent_stack in path
            try:
                idx = result.file_path.parts.index("agent_stack")
                if idx > 0 and result.file_path.parts[idx - 1] == "src":
                    base = Path(*result.file_path.parts[: idx + 1])
                    rel_path = result.file_path.relative_to(base)
                else:
                    continue
            except ValueError:  # noqa: swallow（找不到 src/agent_stack 前缀=仓外文件，跳过继续扫其余）
                continue

        # Convert path to module name: agents/foo.py -> agents.foo
        if rel_path.name == "__init__.py":
            src_module = ".".join(rel_path.parent.parts)
        else:
            src_module = ".".join(rel_path.with_suffix("").parts)

        if not src_module:
            continue

        for imp in result.imports:
            if imp.module.startswith("agent_stack."):
                target = imp.module.split(".", 1)[1]  # Remove "agent_stack." prefix
                edges.setdefault(src_module, set()).add(target)

    return edges


def filter_subprocess_couplings(results: list[DependencyResult]) -> list[dict]:
    """Extract subprocess couplings with context (both direct calls and implicit couplings).

    Returns a list of dicts, each containing:
    - file: source file path
    - line: line number
    - command: the command string
    - call_type: e.g., "run", "popen", "implicit_module", "implicit_script"
    - args: tuple of arguments
    """
    couplings: list[dict] = []

    for result in results:
        for call in result.subprocess_calls:
            couplings.append(
                {
                    "file": str(result.file_path),
                    "line": call.lineno,
                    "command": call.command,
                    "call_type": call.call_type,
                    "args": call.args,
                }
            )
        for coupling in result.implicit_couplings:
            couplings.append(
                {
                    "file": str(result.file_path),
                    "line": coupling.lineno,
                    "command": coupling.command,
                    "call_type": coupling.coupling_type,
                    "args": coupling.args,
                }
            )

    return couplings


def detect_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """Detect all cycles in the dependency graph using DFS.

    Returns a list of cycles, each cycle is a list of module names forming the cycle.
    """
    visited: set[str] = set()
    rec_stack: set[str] = set()
    parent: dict[str, str] = {}
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        visited.add(node)
        rec_stack.add(node)

        for neighbor in edges.get(node, set()):
            if neighbor not in edges:
                # Dependency not in graph, skip
                continue
            if neighbor not in visited:
                parent[neighbor] = node
                dfs(neighbor)
            elif neighbor in rec_stack:
                # Found a cycle, reconstruct it
                cycle = [neighbor]
                cur = node
                while cur != neighbor:
                    cycle.append(cur)
                    cur = parent.get(cur)
                    if cur is None:
                        break
                cycle.append(neighbor)
                cycle.reverse()
                if cycle not in cycles:
                    cycles.append(cycle)

        rec_stack.discard(node)

    for node in edges:
        if node not in visited:
            parent[node] = ""
            dfs(node)

    return cycles


def build_dependency_graph(results: list[DependencyResult]) -> dict[str, set[str]]:
    """Build a dependency dict from parsed results.

    Key: module name, Value: set of module names it imports (within agent_stack)
    """
    import_edges: dict[str, set[str]] = filter_agent_stack_imports(results)
    return import_edges


__all__ = [
    "ImportInfo",
    "SubprocessCall",
    "ImplicitCoupling",
    "DependencyResult",
    "parse_file",
    "parse_directory",
    "filter_agent_stack_imports",
    "filter_subprocess_couplings",
    "detect_cycles",
    "build_dependency_graph",
]