#!/usr/bin/env python3
"""dep_check — 依赖静态分析与架构检查工具。

功能：
- 扫描指定目录下的 Python 源码
- 检测显式 import 依赖（agent_stack 内部）
- 检测隐式 subprocess 耦合（python -m、subprocess.run 等）
- 输出依赖图、循环检测、耦合报告
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Ensure src is on path
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

from agent_stack.dep_parser import (
    parse_directory,
    filter_agent_stack_imports,
    filter_subprocess_couplings,
    DependencyResult,
)


def detect_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """Detect all cycles in the graph using DFS. Returns list of cycles."""
    visited: set[str] = set()
    rec_stack: set[str] = set()
    parent: dict[str, str] = {}
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:  # noqa: dup（与 depgraph.py 的 DFS 同形但语义不同：这里带 rec_stack/parent 找环，那边只求可达序——合并会互相牵制签名）
        visited.add(node)
        rec_stack.add(node)
        for neighbor in edges.get(node, []):
            if neighbor not in visited:
                parent[neighbor] = node
                dfs(neighbor)
            elif neighbor in rec_stack:
                # Found a cycle, reconstruct it
                cycle = [neighbor]
                cur = node
                while cur != neighbor:
                    cycle.append(cur)
                    cur = parent[cur]
                cycle.append(neighbor)
                cycle.reverse()
                if cycle not in cycles:
                    cycles.append(cycle)
        rec_stack.remove(node)

    for node in edges:
        if node not in visited:
            parent[node] = ""
            dfs(node)
    return cycles


def print_import_graph(edges: dict[str, set[str]], cycles: list[list[str]]) -> None:
    """Print the import dependency graph."""
    print("=== agent_stack 内部 Import 依赖图 ===")
    if not edges:
        print("  (无内部依赖)")
        return

    for src in sorted(edges.keys()):
        targets = sorted(edges[src])
        for tgt in targets:
            marker = " ⚠" if any(src in c and tgt in c for c in cycles) else ""
            print(f"  {src} --> {tgt}{marker}")

    if cycles:
        print("\n=== 循环依赖检测 ===")
        for i, cycle in enumerate(cycles, 1):
            cycle_str = " -> ".join(cycle)
            print(f"  循环 {i}: {cycle_str}")
    else:
        print("\n=== 循环依赖检测 ===")
        print("  ✓ 无循环依赖")


def print_subprocess_couplings(couplings: list[dict]) -> None:
    """Print detected subprocess couplings."""
    print("\n=== 隐式 Subprocess 耦合 ===")
    if not couplings:
        print("  (未检测到 subprocess 耦合)")
        return

    # Group by call type
    by_type: dict[str, list[dict]] = {}
    for c in couplings:
        by_type.setdefault(c["call_type"], []).append(c)

    for call_type, items in sorted(by_type.items()):
        print(f"\n  [{call_type}] ({len(items)} 处)")
        for c in items:
            file_short = c["file"].replace(str(_ROOT) + "/", "")
            print(f"    {file_short}:{c['line']}  {c['command']}")


def print_summary(results: list[DependencyResult]) -> None:
    """Print parsing summary."""
    total_files = len(results)
    files_with_errors = sum(1 for r in results if r.parse_errors)
    total_imports = sum(len(r.imports) for r in results)
    total_subprocess = sum(len(r.subprocess_calls) for r in results)

    print("\n=== 扫描摘要 ===")
    print(f"  扫描文件数:     {total_files}")
    print(f"  解析错误文件:   {files_with_errors}")
    print(f"  发现 import:    {total_imports}")
    print(f"  发现 subprocess: {total_subprocess}")

    if files_with_errors:
        print("\n=== 解析错误详情 ===")
        for r in results:
            if r.parse_errors:
                file_short = str(r.file_path).replace(str(_ROOT) + "/", "")
                for err in r.parse_errors:
                    print(f"  {file_short}: {err}")


def _resolve_target(target: str) -> Path | None:
    """解析扫描目标目录；hyphen 路径不存在时回退到下划线目录。

    不存在且无回退目录时打印错误并返回 None（调用方退出码 1）。
    """
    target_path = Path(target)
    if not target_path.is_dir():
        # Try replacing hyphen with underscore
        alt_path = Path(str(target_path).replace("agent-stack", "agent_stack"))
        if alt_path.is_dir():
            return alt_path
        print(f"错误: 目标目录不存在: {target_path}", file=sys.stderr)
        return None
    return target_path.resolve()


def _show_flags(args) -> tuple[bool, bool]:
    """根据命令行参数计算 import / subprocess 两块的显示开关。"""
    show_imports = args.check_imports or args.cycles or args.graph or not (
        args.check_subprocess
    )
    show_subprocess = args.check_subprocess or not (
        args.check_imports or args.cycles or args.graph
    )
    return show_imports, show_subprocess


def _print_cycles_only(cycles: list[list[str]]) -> None:
    if cycles:
        for i, cycle in enumerate(cycles, 1):
            print(" -> ".join(cycle))
    else:
        print("无循环依赖")


def _print_mermaid(import_edges: dict[str, set[str]]) -> None:
    print("flowchart TD")
    for src, targets in sorted(import_edges.items()):
        for tgt in sorted(targets):
            print(f"    {src.replace('.', '_')} --> {tgt.replace('.', '_')}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="agent-stack 依赖静态分析工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python3 scripts/dep_check.py --target src/agent_stack --check-imports
  python3 scripts/dep_check.py --target src/agent_stack --json
  python3 scripts/dep_check.py --target src/agent_stack --graph
  python3 scripts/dep_check.py --target src/agent_stack --cycles
""",
    )
    parser.add_argument(
        "--target",
        default="src/agent_stack",
        help="目标扫描目录 (默认: src/agent_stack)",
    )
    parser.add_argument(
        "--check-imports",
        action="store_true",
        help="检查并显示内部 import 依赖与循环",
    )
    parser.add_argument(
        "--check-subprocess",
        action="store_true",
        help="检查并显示隐式 subprocess 耦合",
    )
    parser.add_argument(
        "--graph",
        action="store_true",
        help="输出依赖图 (mermaid 格式)",
    )
    parser.add_argument(
        "--cycles",
        action="store_true",
        help="仅输出循环依赖",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读的 JSON",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="仅输出错误与摘要",
    )

    args = parser.parse_args()

    # Fallback: convert hyphen to underscore for backward compatibility
    target_dir = _resolve_target(args.target)
    if target_dir is None:
        return 1

    # Parse all files
    results = parse_directory(target_dir)

    # Extract data
    import_edges = filter_agent_stack_imports(results, base_dir=target_dir)
    subprocess_couplings = filter_subprocess_couplings(results)
    cycles = detect_cycles(import_edges)

    # JSON output
    if args.json:
        output = {
            "import_edges": {k: sorted(v) for k, v in import_edges.items()},
            "cycles": cycles,
            "subprocess_couplings": subprocess_couplings,
            "summary": {
                "files_scanned": len(results),
                "files_with_errors": sum(1 for r in results if r.parse_errors),
                "total_imports": sum(len(r.imports) for r in results),
                "total_subprocess": sum(len(r.subprocess_calls) for r in results),
            },
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    # Default: show everything unless filtered
    show_imports, show_subprocess = _show_flags(args)

    if args.cycles:
        _print_cycles_only(cycles)
        return 0

    if args.graph:
        # Output mermaid format
        _print_mermaid(import_edges)
        return 0

    if not args.quiet:
        if show_imports:
            print_import_graph(import_edges, cycles)
        if show_subprocess:
            print_subprocess_couplings(subprocess_couplings)

    print_summary(results)

    # Exit with error if cycles found and --check-imports specified
    if args.check_imports and cycles:
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())