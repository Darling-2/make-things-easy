#!/usr/bin/env python3
"""build_graph — 构建 agent_stack 模块关系图谱。

从依赖分析结果生成节点关系图谱，支持多种输出格式：
- Mermaid 流程图（可视化）
- JSON（机器可读，供后续处理）
- DOT/GraphViz（可导入图工具）
- 文本摘要（控制台快速查看）

用法：
  python3 scripts/build_graph.py --target src/agent-stack --format mermaid
  python3 scripts/build_graph.py --target src/agent-stack --format json --output graph.json
  python3 scripts/build_graph.py --target src/agent-stack --format dot --output graph.dot
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Ensure src is on path
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "scripts"))

from agent_stack.dep_parser import (
    parse_directory,
    filter_agent_stack_imports,
    filter_subprocess_couplings,
    DependencyResult,
)
from dep_check import detect_cycles


class GraphNode:
    """图节点：代表一个模块。"""
    def __init__(self, name: str, layer: str = "", file_count: int = 0, line_count: int = 0):
        self.name = name
        self.layer = layer
        self.file_count = file_count
        self.line_count = line_count
        self.imports_from: set[str] = set()    # 被谁 import
        self.imports_to: set[str] = set()      # import 谁
        self.subprocess_couplings: list[dict] = []  # subprocess 耦合

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "layer": self.layer,
            "file_count": self.file_count,
            "line_count": self.line_count,
            "imports_from": sorted(self.imports_from),
            "imports_to": sorted(self.imports_to),
            "subprocess_couplings": self.subprocess_couplings,
        }


def _get_layer_name(module: str) -> str:
    """从模块名推断层级（agent_stack 的分层架构）。"""
    layers = ["contracts", "ports", "runtime", "gateways", "agents", "flow", "apps", "cli"]
    parts = module.split(".")
    if parts[0] in layers:
        return parts[0]
    return "unknown"


def build_graph(results: list[DependencyResult], target_dir: Path) -> dict[str, GraphNode]:
    """从分析结果构建模块图谱。"""
    nodes: dict[str, GraphNode] = {}

    # 1. 从 import 边构建基础图
    import_edges = filter_agent_stack_imports(results, base_dir=target_dir)
    for src, targets in import_edges.items():
        if src not in nodes:
            nodes[src] = GraphNode(src, layer=_get_layer_name(src))
        for tgt in targets:
            if tgt not in nodes:
                nodes[tgt] = GraphNode(tgt, layer=_get_layer_name(tgt))
            nodes[src].imports_to.add(tgt)
            nodes[tgt].imports_from.add(src)

    # 2. 添加 subprocess 耦合信息
    couplings = filter_subprocess_couplings(results)
    for c in couplings:
        # 尝试从文件路径推断源模块
        file_path = Path(c["file"])
        try:
            rel_path = file_path.relative_to(target_dir)
            if rel_path.name == "__init__.py":
                src_module = ".".join(rel_path.parent.parts)
            else:
                src_module = ".".join(rel_path.with_suffix("").parts)
        except ValueError:
            src_module = "external"

        if src_module not in nodes:
            nodes[src_module] = GraphNode(src_module, layer=_get_layer_name(src_module))

        # 提取目标模块（如果是 python -m xxx）
        if c["call_type"] == "implicit_module":
            # command 格式: "python -m agent_stack.agents.planner"
            parts = c["command"].split()
            if len(parts) >= 3 and parts[1] == "-m":
                target = parts[2]
                if target.startswith("agent_stack."):
                    target = target.split(".", 1)[1]
                if target not in nodes:
                    nodes[target] = GraphNode(target, layer=_get_layer_name(target))
                nodes[src_module].subprocess_couplings.append({
                    "type": "implicit_module",
                    "target": target,
                    "line": c["line"],
                    "command": c["command"],
                })

    # 3. 统计文件数和行数
    for result in results:
        try:
            rel_path = result.file_path.relative_to(target_dir)
            if rel_path.name == "__init__.py":
                module = ".".join(rel_path.parent.parts)
            else:
                module = ".".join(rel_path.with_suffix("").parts)
        except ValueError:  # noqa: swallow（relative_to 不出 root=仓外文件，不入图继续扫）
            continue

        if module in nodes:
            nodes[module].file_count += 1
            try:
                lines = result.file_path.read_text(encoding="utf-8", errors="replace").count("\n") + 1
                nodes[module].line_count += lines
            except OSError:  # noqa: swallow（行数统计读不动=文件消失/权限，缺行数不影响图结构）
                pass

    return nodes


def output_mermaid(nodes: dict[str, GraphNode], cycles: list[list[str]]) -> str:
    """输出 Mermaid 流程图格式。"""
    lines = ["flowchart TD"]

    # 节点定义（按层分组）
    layers_order = ["contracts", "ports", "runtime", "gateways", "agents", "flow", "apps", "cli", "unknown"]
    for layer in layers_order:
        layer_nodes = [n for n in nodes.values() if n.layer == layer]
        if not layer_nodes:
            continue
        lines.append(f"    subgraph {layer} [\"{layer}\"]")
        for node in sorted(layer_nodes, key=lambda x: x.name):
            node_id = node.name.replace(".", "_")
            label = f"{node.name}\\n({node.file_count}文件, {node.line_count}行)"
            lines.append(f'        {node_id}["{label}"]')
        lines.append("    end")

    # Import 边
    lines.append("")
    lines.append("    %% Import 依赖")
    for node in nodes.values():
        src_id = node.name.replace(".", "_")
        for tgt in sorted(node.imports_to):
            tgt_id = tgt.replace(".", "_")
            # 检查是否在循环中
            in_cycle = any(src in c and tgt in c for c in cycles for src, tgt in zip(c, c[1:]))
            style = " -.-> " if in_cycle else " --> "
            lines.append(f"    {src_id}{style}{tgt_id}")

    # Subprocess 耦合边
    has_subprocess = False
    for node in nodes.values():
        if node.subprocess_couplings:
            has_subprocess = True
            break
    if has_subprocess:
        lines.append("")
        lines.append("    %% Subprocess 隐式耦合")
        for node in nodes.values():
            src_id = node.name.replace(".", "_")
            for c in node.subprocess_couplings:
                tgt = c["target"]
                tgt_id = tgt.replace(".", "_")
                lines.append(f"    {src_id} ..> {tgt_id}")

    # 循环标注
    if cycles:
        lines.append("")
        lines.append("    %% 循环依赖标注")
        for i, cycle in enumerate(cycles, 1):
            for node_name in cycle[:-1]:  # 排除重复的首尾节点
                node_id = node_name.replace(".", "_")
                lines.append(f"    class {node_id} cycle{i}")
            lines.append(f"    classDef cycle{i} fill:#ffcccc,stroke:#ff0000,stroke-width:2px")

    return "\n".join(lines)


def output_json(nodes: dict[str, GraphNode], cycles: list[list[str]]) -> str:
    """输出 JSON 格式。"""
    output = {
        "nodes": {name: node.to_dict() for name, node in sorted(nodes.items())},
        "cycles": cycles,
        "layers": sorted(set(n.layer for n in nodes.values())),
    }
    return json.dumps(output, ensure_ascii=False, indent=2)


def output_dot(nodes: dict[str, GraphNode], cycles: list[list[str]]) -> str:
    """输出 DOT/GraphViz 格式。"""
    lines = ['digraph agent_stack {', '    rankdir=TB;', '    node [shape=box, style=filled, fillcolor=lightblue];']

    # 节点
    for node in nodes.values():
        node_id = node.name.replace(".", "_")
        label = f"{node.name}\\n({node.file_count} files, {node.line_count} lines)"
        fill = "lightcoral" if any(node.name in c for c in cycles) else "lightblue"
        lines.append(f'    {node_id} [label="{label}", fillcolor={fill}];')

    # Import 边
    lines.append("    // Import dependencies")
    for node in nodes.values():
        src_id = node.name.replace(".", "_")
        for tgt in sorted(node.imports_to):
            tgt_id = tgt.replace(".", "_")
            style = "dashed" if any(src in c and tgt in c for c in cycles for src, tgt in zip(c, c[1:])) else "solid"
            lines.append(f'    {src_id} -> {tgt_id} [style={style}];')

    # Subprocess 耦合边
    lines.append("    // Subprocess couplings")
    for node in nodes.values():
        src_id = node.name.replace(".", "_")
        for c in node.subprocess_couplings:
            tgt = c["target"]
            tgt_id = tgt.replace(".", "_")
            lines.append(f'    {src_id} -> {tgt_id} [style=dotted, color=red, label="subprocess"];')

    lines.append("}")
    return "\n".join(lines)


def output_text(nodes: dict[str, GraphNode], cycles: list[list[str]]) -> str:
    """输出文本摘要格式。"""
    lines = ["agent_stack 模块关系图谱", "=" * 50, ""]

    # 按层显示
    layers_order = ["contracts", "ports", "runtime", "gateways", "agents", "flow", "apps", "cli", "unknown"]
    for layer in layers_order:
        layer_nodes = [n for n in nodes.values() if n.layer == layer]
        if not layer_nodes:
            continue
        lines.append(f"[{layer}]")
        for node in sorted(layer_nodes, key=lambda x: x.name):
            lines.append(f"  {node.name}  ({node.file_count}文件, {node.line_count}行)")
            if node.imports_to:
                lines.append(f"    import -> {', '.join(sorted(node.imports_to))}")
            if node.imports_from:
                lines.append(f"    imported by <- {', '.join(sorted(node.imports_from))}")
            if node.subprocess_couplings:
                for c in node.subprocess_couplings:
                    lines.append(f"    subprocess ~> {c['target']} (line {c['line']}, {c['type']})")
        lines.append("")

    # 循环
    if cycles:
        lines.append("循环依赖:")
        for i, cycle in enumerate(cycles, 1):
            lines.append(f"  循环 {i}: {' -> '.join(cycle)}")
    else:
        lines.append("✓ 无循环依赖")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="构建 agent_stack 模块关系图谱",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python3 scripts/build_graph.py --target src/agent_stack --format mermaid
  python3 scripts/build_graph.py --target src/agent_stack --format json --output graph.json
  python3 scripts/build_graph.py --target src/agent_stack --format dot --output graph.dot
  python3 scripts/build_graph.py --target src/agent_stack --format text
""",
    )
    parser.add_argument(
        "--target",
        default="src/agent_stack",
        help="目标扫描目录 (默认: src/agent_stack)",
    )
    parser.add_argument(
        "--format",
        choices=["mermaid", "json", "dot", "text"],
        default="text",
        help="输出格式 (默认: text)",
    )
    parser.add_argument(
        "--output", "-o",
        help="输出文件路径 (默认: stdout)",
    )
    parser.add_argument(
        "--include-external",
        action="store_true",
        help="包含外部依赖节点",
    )

    args = parser.parse_args()

    # Fallback: convert hyphen to underscore for backward compatibility
    target_path = Path(args.target)
    if not target_path.is_dir():
        # Try replacing hyphen with underscore
        alt_path = Path(str(target_path).replace("agent-stack", "agent_stack"))
        if alt_path.is_dir():
            target_path = alt_path
        else:
            print(f"错误: 目标目录不存在: {target_path}", file=sys.stderr)
            return 1
    else:
        target_path = target_path.resolve()
    target_dir = target_path

    # Parse all files
    results = parse_directory(target_dir)

    # Build graph
    nodes = build_graph(results, target_dir)

    # Detect cycles
    import_edges = filter_agent_stack_imports(results, base_dir=target_dir)
    cycles = detect_cycles(import_edges)

    # Generate output
    if args.format == "mermaid":
        output = output_mermaid(nodes, cycles)
    elif args.format == "json":
        output = output_json(nodes, cycles)
    elif args.format == "dot":
        output = output_dot(nodes, cycles)
    else:
        output = output_text(nodes, cycles)

    # Write output
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"图谱已写入: {args.output}")
    else:
        print(output)

    return 0


if __name__ == "__main__":
    sys.exit(main())