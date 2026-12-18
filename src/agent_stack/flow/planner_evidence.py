"""Deterministic planner evidence pack.

The planner is a one-shot JSON call without tools; stuffing only a
one-level filename list made the highest-leverage decision the least
informed. This pack is bounded, sorted and hash-stamped: workspace file
index, test files, sibling spec/handoff summaries and failure history.
It never reads file bodies, so it cannot leak secrets or blow the
prompt; paths carry sizes so the planner can judge where interfaces live.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
              ".localtest", ".mypy_cache", ".pytest_cache"}
_MAX_FILES = 240
_MAX_SIBLINGS = 12


def workspace_index(root: Path, *, max_files: int = _MAX_FILES) -> dict:
    files: list[dict] = []
    tests: list[str] = []
    truncated = False
    try:
        paths = sorted(root.rglob("*"))
    except OSError:  # noqa: swallow（工作区不可读时证据包为空，规划仍可进行）
        paths = []
    for path in paths:
        try:
            rel = path.relative_to(root)
        except ValueError:  # noqa: swallow（越界路径不进证据包）
            continue
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if not path.is_file():
            continue
        name = rel.as_posix()
        if len(files) >= max_files:
            truncated = True
            break
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        files.append({"path": name, "bytes": size})
        if name.startswith("tests/") or "/test_" in name or name.startswith("test_"):
            tests.append(name)
    digest = hashlib.sha256(
        json.dumps(files, sort_keys=True).encode()).hexdigest()[:16]
    return {"files": files, "tests": tests[:60], "truncated": truncated,
            "index_sha256": digest}


def evidence_pack(workspace: Path, siblings: list, failures: list) -> dict:
    sib = []
    for unit in siblings[:_MAX_SIBLINGS]:
        sib.append({
            "unit_id": unit.unit_id, "phase": unit.phase,
            "spec": {k: (unit.spec or {}).get(k) for k in
                     ("kind", "deliverable", "acceptance", "interface",
                      "budget_share")},
            "handoff_decisions": list(
                (unit.handoff or {}).get("decisions") or [])[:4],
            "failure_reason": str(unit.failure_reason or "")[:160],
        })
    return {"schema": "planner_evidence_v1",
            "workspace": workspace_index(workspace),
            "siblings": sib,
            "failures": [str(f)[:200] for f in failures[:8]]}


def evidence_text(pack: dict, *, limit: int = 6000) -> str:
    text = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    if len(text) <= limit:
        return "【规划证据包】" + text
    pack = json.loads(text)
    files = pack["workspace"]["files"]
    while len(json.dumps(pack, ensure_ascii=False)) > limit and len(files) > 20:
        files = files[: len(files) // 2]
        pack["workspace"]["files"] = files
        pack["workspace"]["truncated"] = True
    return "【规划证据包】" + json.dumps(
        pack, ensure_ascii=False, sort_keys=True)[:limit]
