"""Quad Unit 干预归档/清理原语（从 `flow/quad_intervention.py` 抽出）。

只依赖 store/ports/jsonio；供 `quad_intervention`、`quad_escalation` 与
`quad_contracts` 共用，避免子域模块反向导入干预模块形成环。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import stat
from pathlib import Path

from agent_stack.ports import gitcmd as GITCMD
from agent_stack.ports.state import fsync_dir
from agent_stack.store.jsonio import atomic_json
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicStore


def _atomic_json(path: Path, data: dict) -> None:
    atomic_json(path, data, indent=2, sort_keys=True, trailing_newline=True)


def _node_dir(store: TopicStore, topic: str, unit_id: str) -> Path:
    return store.dir(topic) / "nodes" / unit_id


_LIVE_FILES = (
    "phase1_plan.json", "phase1_knowledge.md", "phase2_deliverable.md",
    "phase4_subdivision.json", "task_runs.json", "phase1_warnings.json",
    "visibility_forward.json", "visibility_reverse.json",
)
_LIVE_DIRS = ("checks", "phase3_aggregated", "blackboard", "handoffs",
              "task_feedback", "private", "forward_out", "reverse_out",
              "contracts")


def _copy_file(src: Path, dst: Path) -> bool:
    metadata = src.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def _copy_tree_safe(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for child in sorted(src.iterdir()):
        metadata = child.lstat()
        target = dst / child.name
        if stat.S_ISDIR(metadata.st_mode):
            _copy_tree_safe(child, target)
        elif stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
            _copy_file(child, target)


def _copy_live_files(node: Path, archive: Path) -> None:
    """复制 unit/events/阶段文件、目录与反馈 txt 到归档目录。"""
    for name in ("unit.json", "events.jsonl", *_LIVE_FILES):
        src = node / name
        if src.is_file():
            _copy_file(src, archive / name)
    for name in _LIVE_DIRS:
        src = node / name
        if src.is_dir() and not src.is_symlink():
            _copy_tree_safe(src, archive / name)
    for src in node.glob("*_feedback.txt"):
        if src.is_file():
            _copy_file(src, archive / src.name)


def _extract_write_set(node: Path) -> list[str]:
    """从 phase1_plan.json 提取任务 write_set；读不出时为空列表。"""
    plan_path = node / "phase1_plan.json"
    write_set: list[str] = []
    if plan_path.is_file():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            for task in plan.get("tasks") or plan.get("units") or plan.get("parts") or []:
                if isinstance(task, dict):
                    write_set.extend(str(x) for x in (task.get("write_set") or []))
        except (OSError, ValueError):
            write_set = []
    return write_set


def _copy_write_set_files(wt: Path, write_set: list[str],
                          archive: Path) -> None:
    """把 write_set 中的文件按相对路径复制进 archive/files，拒绝逃逸路径。"""
    for rel in sorted(set(write_set)):
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            continue
        src = wt / rel_path
        try:
            src.resolve().relative_to(wt.resolve())
        except (OSError, ValueError):  # noqa: swallow（单个链接目标不可解析时跳过，绝不复制逃逸文件）
            continue
        if src.is_file() and not src.is_symlink() and src.stat().st_nlink == 1:
            _copy_file(src, archive / "files" / rel_path)


def _archive_worktree(unit, node: Path, archive: Path) -> None:
    """归档 git HEAD/diff 与 write_set 实际改动文件。"""
    wt = Path(unit.worktree)
    head = GITCMD.run(["rev-parse", "HEAD"], cwd=str(wt),
                      capture_output=True, text=True)
    diff = GITCMD.run(["diff", "--binary", "HEAD"], cwd=str(wt),
                      capture_output=True, text=True)
    (archive / "worktree.head").write_text(
        (head.stdout or "").strip() + "\n", encoding="utf-8")
    (archive / "worktree.patch").write_text(diff.stdout or "", encoding="utf-8")
    write_set = _extract_write_set(node)
    _copy_write_set_files(wt, write_set, archive)


def _write_archive_manifest(archive: Path) -> None:
    """遍历归档目录生成文件清单并 fsync 目录。"""
    manifest = []
    for path in sorted(p for p in archive.rglob("*") if p.is_file()):
        manifest.append({"path": str(path.relative_to(archive)),
                         "bytes": path.stat().st_size,
                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    _atomic_json(archive / "manifest.json", {"files": manifest})
    fsync_dir(archive)


def _archive_unit(store: TopicStore, topic: str, unit_id: str,
                  request: dict) -> Path:
    qs = QuadStore(store, topic)
    unit = qs.load(unit_id)
    node = _node_dir(store, topic, unit_id)
    archive = node / "interventions" / request["request_id"] / "archive" / unit_id
    archive.mkdir(parents=True, exist_ok=True)
    _copy_live_files(node, archive)
    if unit.worktree and Path(unit.worktree).is_dir():
        _archive_worktree(unit, node, archive)
    _atomic_json(archive / "request.json", request)
    _write_archive_manifest(archive)
    return archive


def _clean_live(store: TopicStore, topic: str, unit_id: str) -> None:
    node = _node_dir(store, topic, unit_id)
    for name in _LIVE_FILES:
        (node / name).unlink(missing_ok=True)
    for name in _LIVE_DIRS:
        path = node / name
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.exists():
            shutil.rmtree(path)
    for path in node.glob("*_feedback.txt"):
        path.unlink(missing_ok=True)

