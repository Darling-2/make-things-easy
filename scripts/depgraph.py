#!/usr/bin/env python3
"""Dependency graph generator for workstreams.

Parses workstreams.json from a topic directory and outputs a mermaid flowchart
with nodes as workstream IDs and edges as depends_on relationships.
Includes cycle detection annotations.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def parse_workstreams(topic_dir: Path) -> list[dict]:
    """Parse workstreams.json from topic directory."""
    workstreams_path = topic_dir / "workstreams.json"
    if not workstreams_path.is_file():
        raise FileNotFoundError(f"workstreams.json not found in {topic_dir}")
    with workstreams_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("workstreams", [])


def build_graph(workstreams: list[dict]) -> tuple[dict[str, list[str]], set[str]]:
    """Build adjacency list and set of all node IDs."""
    nodes = {ws["id"] for ws in workstreams}
    edges: dict[str, list[str]] = {nid: [] for nid in nodes}
    for ws in workstreams:
        src = ws["id"]
        for dep in ws.get("depends_on", []):
            if dep in nodes:
                edges[src].append(dep)
    return edges, nodes


def detect_cycles(edges: dict[str, list[str]]) -> list[list[str]]:
    """Detect all cycles in the graph using DFS. Returns list of cycles (each as list of node IDs)."""
    visited: set[str] = set()
    rec_stack: set[str] = set()
    parent: dict[str, str] = {}
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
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


def generate_mermaid(workstreams: list[dict], edges: dict[str, list[str]], cycles: list[list[str]]) -> str:
    """Generate mermaid flowchart text."""
    lines = ["flowchart TD"]
    # Add nodes with labels
    for ws in workstreams:
        nid = ws["id"]
        label = ws.get("part", nid)
        # Escape special characters for mermaid
        label = label.replace('"', '\\"')
        lines.append(f'    {nid}["{label}"]')
    # Add edges
    for src, deps in edges.items():
        for dst in deps:
            lines.append(f"    {src} --> {dst}")
    # Add cycle annotations
    if cycles:
        lines.append("")
        lines.append("    %% Cycle detection annotations")
        for i, cycle in enumerate(cycles, 1):
            cycle_str = " -> ".join(cycle)
            lines.append(f'    style cycle{i} fill:#ffcccc,stroke:#ff0000,stroke-width:2px')
            lines.append(f'    classDef cycle{i} fill:#ffcccc,stroke:#ff0000,stroke-width:2px')
            # Add a clickable note for the cycle
            lines.append(f'    click cycle{i} "javascript:alert(\'Cycle detected: {cycle_str}\')"')
            # Apply class to nodes in cycle
            for node in cycle[:-1]:  # exclude the duplicate closing node
                lines.append(f"    class {node} cycle{i}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate mermaid flowchart from workstreams.json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=True,
        epilog="""
Examples:
  python3 scripts/depgraph.py --topic ~/topics/wp7e-ops-kit
  python3 scripts/depgraph.py --topic ./my-topic
""",
    )
    parser.add_argument(
        "--topic",
        required=True,
        help="Path to topic directory containing workstreams.json",
    )
    args = parser.parse_args()

    topic_dir = Path(args.topic).resolve()
    if not topic_dir.is_dir():
        print(f"Error: Topic directory does not exist: {topic_dir}", file=sys.stderr)
        return 1

    try:
        workstreams = parse_workstreams(topic_dir)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as e:
        print(f"Error: Invalid JSON in workstreams.json: {e}", file=sys.stderr)
        return 1

    if not workstreams:
        print("flowchart TD\n    %% No workstreams found")
        return 0

    edges, _ = build_graph(workstreams)
    cycles = detect_cycles(edges)
    mermaid = generate_mermaid(workstreams, edges, cycles)
    print(mermaid)
    return 0


if __name__ == "__main__":
    sys.exit(main())