"""Deterministic planner evidence pack + grounded decomposition signals.

The planner is a one-shot JSON call; the highest-leverage decision
(how to split) must not rest on planner self-report alone. This pack
is bounded, relevance-ranked and hash-stamped: workspace file index,
Python import coupling graph (hubs = shared-state hotspots), test
files, sibling spec/handoff summaries and failure history. It reads
only import statements (AST), never file bodies into the prompt, so
it cannot leak secrets or blow the prompt.

``grounded_signals`` turns that evidence plus the proposed children
into objective WorkSignals inputs (coupling across child boundaries,
shared hubs, contract completeness, context load, verifiability).
The delegation economics gate blends these over planner self-report
(see quad_delegation.blend_signals): what the program can measure,
the model cannot talk its way around.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
from pathlib import Path

from agent_stack.core.repomap import LANGUAGE_BY_SUFFIX, build_repomap

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
              ".localtest", ".mypy_cache", ".pytest_cache"}
_MAX_FILES = 240
_MAX_SIBLINGS = 12
_SOURCE_SUFFIXES = {".py", ".js", ".ts", ".tsx", ".go", ".rs", ".java",
                    ".c", ".h", ".cpp", ".hpp", ".rb", ".php"}
_ENTRY_NAMES = {"main.py", "app.py", "index.js", "index.ts", "main.go",
                "main.rs", "manage.py", "cli.py", "__main__.py"}


def _iter_files(root: Path):
    try:
        paths = sorted(root.rglob("*"))
    except OSError:  # noqa: swallow（工作区不可读时证据包为空，规划仍可进行）
        return
    for path in paths:
        try:
            rel = path.relative_to(root)
        except ValueError:  # noqa: swallow（越界路径不进证据包）
            continue
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        yield path, rel.as_posix()


def _relevance(name: str, size: int) -> float:
    """截断按相关性而非字母序：源码/测试/入口优先，大文件略优先。"""
    score = 0.0
    parts = name.split("/")
    if Path(name).suffix in _SOURCE_SUFFIXES:
        score += 4.0
    if name.startswith(("src/", "tests/", "test/")) or "/test_" in name:
        score += 3.0
    if parts[-1] in _ENTRY_NAMES or parts[-1] == "__init__.py":
        score += 2.0
    if name.endswith((".md", ".toml", ".json", ".yaml", ".yml")):
        score += 1.0
    score += min(2.0, math.log10(size + 1) / 3.0)
    score -= 0.1 * len(parts)
    return score


def workspace_index(root: Path, *, max_files: int = _MAX_FILES) -> dict:
    ranked: list[tuple[float, str, int]] = []
    tests: list[str] = []
    total_files = 0
    total_bytes = 0
    for path, name in _iter_files(root):
        total_files += 1
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        total_bytes += size
        ranked.append((_relevance(name, size), name, size))
        if name.startswith("tests/") or "/test_" in name or name.startswith("test_"):
            tests.append(name)
    ranked.sort(key=lambda row: (-row[0], row[1]))
    files = [{"path": name, "bytes": size}
             for _score, name, size in ranked[:max_files]]
    digest = hashlib.sha256(
        json.dumps(files, sort_keys=True).encode()).hexdigest()[:16]
    return {"files": files, "tests": sorted(tests)[:60],
            "truncated": total_files > max_files,
            "total_files": total_files, "total_bytes": total_bytes,
            "index_sha256": digest}


def _module_name(rel: str) -> str:
    name = rel[:-3] if rel.endswith(".py") else rel
    name = name.replace("/", ".")
    return name[:-9] if name.endswith(".__init__") else name


def _index_py_files(root: Path, max_files: int) -> tuple[list[tuple[Path, str]],
                                                          dict[str, str]]:
    modules: dict[str, str] = {}
    py_files: list[tuple[Path, str]] = []
    for path, name in _iter_files(root):
        if name.endswith(".py") and len(py_files) < max_files:
            py_files.append((path, name))
            modules[_module_name(name)] = name
            if name.startswith("src/"):
                modules.setdefault(_module_name(name[4:]), name)
    return py_files, modules


def _resolve_file_imports(path: Path, name: str,
                          modules: dict[str, str]) -> set[str] | None:
    """解析单个文件的导入目标（按包名归一到仓库内模块）；坏文件返回 None。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8",
                                        errors="replace"))
    except (OSError, SyntaxError, ValueError):  # noqa: swallow（坏文件不进耦合图）
        return None
    full = _module_name(name)
    package = full.rsplit(".", 1)[0] if "." in full else ""
    targets: set[str] = set()
    for node in ast.walk(tree):
        imported: list[str] = []
        if isinstance(node, ast.Import):
            imported = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".") if package else []
                keep = parts[:len(parts) - node.level + 1] \
                    if node.level > 1 else parts
                base = ".".join([*keep, base] if base else keep)
            imported = [base] if base else []
            imported += [f"{base}.{a.name}" if base else a.name
                         for a in node.names]
        for mod in imported:
            candidate = mod
            while candidate:
                if candidate in modules and modules[candidate] != name:
                    targets.add(modules[candidate])
                    break
                candidate = candidate.rpartition(".")[0]
    return targets


def _has_multilang_source(root: Path) -> bool:
    """工作区是否包含 Python 之外的受支持源码后缀。"""
    for _path, name in _iter_files(root):
        suffix = Path(name).suffix.lower()
        if suffix in LANGUAGE_BY_SUFFIX and suffix != ".py":
            return True
    return False


def coupling_graph(root: Path, *, max_files: int = 600) -> dict:
    """Python 导入耦合图：边=模块间 import，hub=被多处依赖的共享状态。

    只解析 AST 的 import 语句，不执行、不读正文进 prompt。相对导入
    按包路径解析；解析不到的外部包不计边。返回有界摘要与每模块
    出边（供接地信号算跨子 Unit 边界耦合，内部用）。
    """
    py_files, modules = _index_py_files(root, max_files)
    edges: dict[str, list[str]] = {}
    indegree: dict[str, int] = {}
    for path, name in py_files:
        targets = _resolve_file_imports(path, name, modules)
        if targets is None:
            continue
        if targets:
            edges[name] = sorted(targets)
            for target in targets:
                indegree[target] = indegree.get(target, 0) + 1
    hubs = sorted(indegree.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    result = {"modules": len(py_files),
              "edges": sum(len(v) for v in edges.values()),
              "hubs": [{"path": p, "dependents": n} for p, n in hubs],
              "out_edges": edges}
    if _has_multilang_source(root):
        result["multilang"] = build_repomap(
            root, max_files=max_files, hub_top_k=8,
            skeleton_files=6, symbols_per_file=5,
            signature_limit=100, links_limit=20)
    return result


def _child_paths(child: dict) -> list[str]:
    paths: list[str] = []
    for key in ("write_set", "read_set"):
        raw = child.get(key)
        if isinstance(raw, list):
            paths += [str(x).replace("\\", "/").strip("/")
                      for x in raw if str(x).strip()]
    deliverable = str(child.get("deliverable") or "").strip()
    if deliverable and "/" in deliverable and " " not in deliverable:
        paths.append(deliverable.replace("\\", "/").strip("/"))
    return paths


def _covers(prefix: str, path: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _covered_edges(graph: dict, owners: list) -> list[tuple[str, str]]:
    return [(src, dst) for src, dsts in graph["out_edges"].items()
            for dst in dsts
            if any(_covers(p, src) for ps in owners for p in ps)]


def _owner_index(owners: list, path: str) -> int | None:
    return next((i for i, ps in enumerate(owners)
                 if any(_covers(p, path) for p in ps)), None)


def _count_crossing(covered: list[tuple[str, str]], owners: list) -> int:
    crossing = 0
    for src, dst in covered:
        src_owner = _owner_index(owners, src)
        dst_owner = _owner_index(owners, dst)
        if dst_owner is None or dst_owner != src_owner:
            crossing += 1
    return crossing


def _shared_state_from_hubs(graph: dict, signals: dict,
                           evidence: dict) -> None:
    hub_dependents = sum(h["dependents"] for h in graph["hubs"])
    signals["shared_state"] = round(min(
        1.0, hub_dependents / max(1, graph["edges"])), 4)
    evidence["coupling_basis"] = "no child write_set covers source"


def _maybe_shared_hub_paths(graph: dict, owners: list, signals: dict,
                           evidence: dict) -> None:
    if "shared_state" in signals:
        return
    hub_paths = {h["path"] for h in graph["hubs"]
                 if h["dependents"] >= 3}
    if not hub_paths:
        return
    shared = sum(
        1 for hub in hub_paths
        if sum(1 for ps in owners
               if any(_covers(p, hub) for p in ps)) != 1)
    signals["shared_state"] = round(shared / len(hub_paths), 4)
    evidence["shared_hubs"] = (
        f"{shared}/{len(hub_paths)} hubs not owned by "
        "exactly one child")


def _analyze_coupling(graph: dict, owners: list, signals: dict,
                      evidence: dict) -> None:
    covered = _covered_edges(graph, owners)
    if covered:
        crossing = _count_crossing(covered, owners)
        signals["coupling"] = round(crossing / len(covered), 4)
        evidence["coupling_basis"] = (
            f"{crossing}/{len(covered)} edges cross child boundary")
    else:
        _shared_state_from_hubs(graph, signals, evidence)
    _maybe_shared_hub_paths(graph, owners, signals, evidence)


def _multilang_coupling_view(graph: dict) -> dict | None:
    """把 RepoMap 的跨语言 links/hubs 转成与 Python 图同构的出边与核心节点。"""
    ml = graph.get("multilang")
    if not isinstance(ml, dict):
        return None
    adjacency: dict[str, set[str]] = {}
    for link in ml.get("links") or []:
        if not isinstance(link, dict):
            continue
        src = str(link.get("from") or "").replace("\\", "/").strip()
        dst = str(link.get("to") or "").replace("\\", "/").strip()
        if src and dst and src != dst:
            adjacency.setdefault(src, set()).add(dst)
    if not adjacency:
        return None
    hubs: list[dict] = []
    for hub in ml.get("hubs") or []:
        if not isinstance(hub, dict) or not hub.get("path"):
            continue
        try:
            dependents = int(hub.get("dependents") or 0)
        except (TypeError, ValueError):  # noqa: swallow（脏 hub 计数按零依赖处理）
            dependents = 0
        hubs.append({"path": str(hub["path"]).replace("\\", "/").strip(),
                     "dependents": dependents})
    out_edges = {src: sorted(dsts) for src, dsts in adjacency.items()}
    return {"out_edges": out_edges, "hubs": hubs,
            "edges": sum(len(dsts) for dsts in out_edges.values())}


def _interface_clarity_signals(rows: list, signals: dict,
                               evidence: dict) -> None:
    complete = sum(
        1 for c in rows
        if str(c.get("deliverable") or "").strip()
        and str(c.get("acceptance") or "").strip()
        and str(c.get("interface") or "").strip())
    signals["interface_clarity"] = round(complete / len(rows), 4)
    evidence["contract_complete"] = f"{complete}/{len(rows)}"


def _verifiability_signals(rows: list, signals: dict) -> None:
    verifiable = sum(
        1 for c in rows
        if c.get("verify_commands") or c.get("rubric")
        or any(mark in str(c.get("acceptance") or "")
               for mark in ("test", "pytest", "命令", "验收命令", "exit")))
    signals["verifiability"] = round(verifiable / len(rows), 4)


def _independent_slices_signals(rows: list, signals: dict,
                                evidence: dict) -> None:
    path_sets = [set(_child_paths(c)) for c in rows]
    disjoint = 1.0
    if len(rows) > 1 and any(path_sets):
        pairs = overlap = 0
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                pairs += 1
                if path_sets[i] & path_sets[j]:
                    overlap += 1
        disjoint = 1.0 - (overlap / pairs if pairs else 0.0)
    signals["independent_slices"] = round(
        min(1.0, 0.35 + 0.13 * len(rows)) * (0.5 + 0.5 * disjoint), 4)
    evidence["write_set_disjoint"] = round(disjoint, 4)


def grounded_signals(workspace: Path, children: list) -> dict:
    """确定性接地信号：程序能测的量，不靠 planner 自报。

    返回 WorkSignals 字段子集（测不到的字段不出现，融合时回落
    自报/默认）+ ``_evidence`` 计数。空工作区本身是证据：
    无存量耦合，coupling/shared_state 低。
    """
    rows = [c for c in (children or []) if isinstance(c, dict)]
    index = workspace_index(workspace)
    graph = coupling_graph(workspace)
    ml_view = None
    if not graph["edges"] and rows:
        ml_view = _multilang_coupling_view(graph)
    analysis_graph = graph
    if ml_view is not None:
        analysis_graph = {
            "out_edges": ml_view["out_edges"],
            "hubs": ml_view["hubs"],
            "edges": ml_view["edges"],
        }
    owners = [_child_paths(c) for c in rows]
    total_files = int(index["total_files"])
    signals: dict = {}
    evidence: dict = {
        "total_files": total_files, "total_bytes": index["total_bytes"],
        "py_modules": graph["modules"], "import_edges": graph["edges"],
        "hubs": graph["hubs"][:6], "children": len(rows),
    }
    signals["context_load"] = round(
        min(1.0, math.log10(total_files + 1) / 4.0), 4)
    if total_files == 0:
        signals["coupling"] = 0.15
        signals["shared_state"] = 0.10
        evidence["coupling_basis"] = "empty-workspace"
    elif graph["edges"] or ml_view is not None:
        _analyze_coupling(analysis_graph, owners, signals, evidence)
    if rows:
        _interface_clarity_signals(rows, signals, evidence)
        _verifiability_signals(rows, signals)
        _independent_slices_signals(rows, signals, evidence)
        path_sets = [set(_child_paths(child)) for child in rows]
        explicit_disjoint = (
            len(rows) > 1 and all(path_sets)
            and evidence.get("write_set_disjoint") == 1.0
            and signals.get("interface_clarity", 0.0) >= 0.8)
        if not graph["edges"] and ml_view is None and explicit_disjoint:
            signals["coupling"] = 0.15
            signals["shared_state"] = 0.15
            evidence["coupling_basis"] = (
                "no-import-edges+complete-disjoint-write-sets")
    signals["_evidence"] = evidence
    return signals

def evidence_pack(workspace: Path, siblings: list, failures: list) -> dict:
    sib = []
    for unit in siblings[:_MAX_SIBLINGS]:
        sib.append({
            "unit_id": unit.unit_id, "phase": unit.phase,
            "spec": {k: (unit.spec or {}).get(k) for k in
                     ("kind", "deliverable", "acceptance", "interface",
                      "budget_share", "shape")},
            "handoff_decisions": list(
                (unit.handoff or {}).get("decisions") or [])[:4],
            "failure_reason": str(unit.failure_reason or "")[:160],
        })
    graph = coupling_graph(workspace)
    coupling = {"py_modules": graph["modules"],
               "import_edges": graph["edges"],
               "hubs": graph["hubs"]}
    multilang = graph.get("multilang")
    if multilang:
        coupling["multilang"] = multilang
    return {"schema": "planner_evidence_v2",
            "workspace": workspace_index(workspace),
            "coupling": coupling,
            "siblings": sib,
            "failures": [str(f)[:200] for f in failures[:8]]}


def evidence_text(pack: dict, *, limit: int = 6000) -> str:
    """有界序列化：逐级收缩，永不硬截断 JSON 中段。"""
    pack = json.loads(json.dumps(pack, ensure_ascii=False))
    text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    if len(text) <= limit:
        return "【规划证据包】" + text
    workspace = pack.get("workspace") or {}
    files = workspace.get("files") or []
    while len(text) > limit and len(files) > 20:
        files = files[:len(files) // 2]
        workspace["files"] = files
        workspace["truncated"] = True
        text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    while len(text) > limit and len(pack.get("siblings") or []) > 2:
        pack["siblings"] = pack["siblings"][:len(pack["siblings"]) // 2]
        text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    while len(text) > limit and len(pack.get("failures") or []) > 1:
        pack["failures"] = pack["failures"][:len(pack["failures"]) // 2]
        text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    while len(text) > limit:
        ml = (pack.get("coupling") or {}).get("multilang")
        if not ml:
            break
        skeleton = ml.get("skeleton") or []
        if len(skeleton) > 1:
            ml["skeleton"] = skeleton[:max(1, len(skeleton) // 2)]
        elif any(len(entry.get("symbols") or []) > 1
                 for entry in skeleton):
            for entry in skeleton:
                syms = entry.get("symbols") or []
                if len(syms) > 1:
                    entry["symbols"] = syms[:max(1, len(syms) // 2)]
                    break
        elif len(ml.get("hubs") or []) > 1:
            ml["hubs"] = ml["hubs"][:max(1, len(ml["hubs"]) // 2)]
        elif len(ml.get("links") or []) > 1:
            ml["links"] = ml["links"][:max(1, len(ml["links"]) // 2)]
        else:
            break
        text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    if len(text) > limit:
        workspace["files"] = files[:10]
        workspace["tests"] = (workspace.get("tests") or [])[:10]
        pack["siblings"] = (pack.get("siblings") or [])[:2]
        pack["failures"] = (pack.get("failures") or [])[:1]
        ml = (pack.get("coupling") or {}).get("multilang")
        if ml:
            ml["skeleton"] = []
            ml["links"] = []
            ml["hubs"] = (ml.get("hubs") or [])[:4]
        text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    return "【规划证据包】" + text
