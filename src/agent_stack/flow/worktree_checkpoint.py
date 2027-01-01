"""Dirty worktree timeout checkpoints and deterministic restore helpers."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from agent_stack.core.workspace_paths import (
    normalize_write_set,
    within_write_set,
)
from agent_stack.ports import gitcmd as GITCMD

CHECKPOINT_REF_PREFIX = "refs/quad/checkpoints"
CHECKPOINT_INDEX_DIR = "quad-checkpoints"
CHECKPOINT_RESUME_MARKER = "[CHECKPOINT_RESUMED]"
RESUME_FILE_CAP = 12
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_JUNK_DIRS = {
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".cache", "node_modules",
    "dist", "build", ".gradle", ".next", "vendor",
}
DEFAULT_JUNK_SUFFIXES = {
    ".pyc", ".pyo", ".tmp", ".temp", ".bak", ".swp", ".DS_Store",
}
TIMEOUT_PATTERN = re.compile(r"timeout|timed out|超时", re.I)
SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


class CheckpointError(RuntimeError):
    """Checkpoint git state is invalid."""


def _git(args: list[str], *, cwd: Path, env: dict[str, str] | None = None,
         check: bool = True, input_text: str | None = None):
    result = GITCMD.run(
        list(args), cwd=str(cwd), capture_output=True, text=True,
        env=env, no_ascend=True, input=input_text)
    if check and result.returncode != 0:
        detail = ((result.stderr or "") + (result.stdout or "")).strip()[:240]
        raise CheckpointError(f"checkpoint git {args[0]} failed: {detail}")
    return result


def _safe_component(value: object) -> str:
    text = SAFE_COMPONENT_RE.sub("_", str(value or "unknown")).strip("._")
    return text[:120] or "unknown"


def checkpoint_ref(topic: str, unit_id: str, task_id: str) -> str:
    return "/".join((
        CHECKPOINT_REF_PREFIX,
        _safe_component(topic),
        _safe_component(unit_id),
        _safe_component(task_id),
    ))


def status_path(raw: str) -> str:
    text = str(raw or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            return str(json.loads(text))
        except (ValueError, TypeError):
            return text[1:-1]
    return text


def parse_status_paths(text: str) -> list[str]:
    paths: list[str] = []
    for line in str(text or "").splitlines():
        if len(line) < 2:
            continue
        if len(line) >= 3 and line[2] == " ":
            rest = line[3:]
        elif len(line) >= 2 and line[1] == " ":
            rest = line[2:]
        else:
            continue
        if " -> " in rest:
            old, new = rest.split(" -> ", 1)
            for path in (old, new):
                path = status_path(path)
                if path:
                    paths.append(path)
        else:
            path = status_path(rest)
            if path:
                paths.append(path)
    return paths


def is_junk_path(rel: str, *, junk_dirs: set[str] | None = None,
                 junk_suffixes: set[str] | None = None) -> bool:
    dirs = {x.lower() for x in (junk_dirs or DEFAULT_JUNK_DIRS)}
    suffixes = {x.lower() for x in (junk_suffixes or DEFAULT_JUNK_SUFFIXES)}
    parts = Path(rel).parts
    if any(part.lower() in dirs for part in parts):
        return True
    name = Path(rel).name.lower()
    return any(name.endswith(suffix) for suffix in suffixes)


def is_dangling_symlink(path: Path) -> bool:
    return path.is_symlink() and not path.exists()


def filter_checkpoint_paths(wd: Path, paths: list[str], *,
                            max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
                            junk_dirs: set[str] | None = None,
                            junk_suffixes: set[str] | None = None):
    kept: list[str] = []
    skipped: list[dict[str, str]] = []
    root = Path(wd)
    for raw in paths:
        rel = status_path(raw)
        if not rel:
            continue
        if is_junk_path(rel, junk_dirs=junk_dirs, junk_suffixes=junk_suffixes):
            skipped.append({"path": rel, "reason": "junk"})
            continue
        target = root / rel
        if is_dangling_symlink(target):
            skipped.append({"path": rel, "reason": "dangling_symlink"})
            continue
        if target.is_file() and target.stat().st_size > max(0, max_file_bytes):
            skipped.append({"path": rel, "reason": "oversized"})
            continue
        if rel not in kept:
            kept.append(rel)
    return kept, skipped


def _changed_paths(wd: Path) -> list[str]:
    result = _git(["status", "--porcelain", "-uall"], cwd=wd)
    return parse_status_paths(result.stdout)


def _head_commit(wd: Path) -> str:
    result = _git(["rev-parse", "--verify", "HEAD"], cwd=wd, check=False)
    return (result.stdout or "").strip() if result.returncode == 0 else ""


def _empty_tree(wd: Path) -> str:
    result = _git(["mktree"], cwd=wd, input_text="")
    return (result.stdout or "").strip()


def _file_bytes(wd: Path, rel: str) -> int:
    target = Path(wd) / rel
    try:
        if target.is_file() and not target.is_symlink():
            return target.stat().st_size
    except OSError:  # noqa: swallow（文件不可读时按零字节统计）
        return 0
    return 0


def _numstat(wd: Path, parent: str, tree: str) -> tuple[int, int]:
    result = _git(["diff", "--numstat", parent, tree], cwd=wd, check=False)
    added = deleted = 0
    for line in (result.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        try:
            added += int(parts[0])
            deleted += int(parts[1])
        except ValueError:  # noqa: swallow（脏 numstat 行按零增量跳过）
            continue
    return added, deleted


def _diff_stat(wd: Path, parent: str, tree: str) -> str:
    result = _git(["diff", "--stat", parent, tree], cwd=wd, check=False)
    return (result.stdout or "").strip()[:6000]


def _git_common_dir(wd: Path) -> Path:
    result = _git(["rev-parse", "--git-common-dir"], cwd=wd)
    value = Path((result.stdout or "").strip())
    if not value.is_absolute():
        value = (Path(wd) / value).resolve()
    return value


def _metadata_path(wd: Path, topic: str, unit_id: str, task_id: str) -> Path:
    common = _git_common_dir(wd)
    return (common / CHECKPOINT_INDEX_DIR / _safe_component(topic)
            / _safe_component(unit_id) / f"{_safe_component(task_id)}.json")


def _read_sidecar(wd: Path, topic: str, unit_id: str, task_id: str) -> dict:
    path = _metadata_path(wd, topic, unit_id, task_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（侧车缺失或损坏时回退提交元数据）
        return {}
    return data if isinstance(data, dict) else {}


def _write_sidecar(wd: Path, topic: str, unit_id: str, task_id: str,
                   metadata: dict) -> None:
    path = _metadata_path(wd, topic, unit_id, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                    encoding="utf-8")


def _commit_message(metadata: dict) -> str:
    return "quad checkpoint\n" + json.dumps(
        metadata, ensure_ascii=False, sort_keys=True)


def _metadata_from_message(message: str) -> dict:
    text = str(message or "")
    start = text.find("{")
    if start < 0:
        return {}
    try:
        data = json.loads(text[start:])
    except ValueError:  # noqa: swallow（提交消息不是 JSON 时仅保留空元数据）
        return {}
    return data if isinstance(data, dict) else {}


def _write_index_tree(wd: Path, parent: str, files: list[str]) -> str:
    index_fd, index_name = tempfile.mkstemp(prefix="quad-checkpoint-index-")
    os.close(index_fd)
    index_path = Path(index_name)
    env = {"GIT_INDEX_FILE": str(index_path)}
    try:
        if parent:
            _git(["read-tree", parent], cwd=wd, env=env)
        else:
            _git(["read-tree", "--empty"], cwd=wd, env=env, check=False)
        _git(["--literal-pathspecs", "add", "-A", "--", *files],
             cwd=wd, env=env)
        tree = _git(["write-tree"], cwd=wd, env=env).stdout.strip()
        if not tree:
            raise CheckpointError("checkpoint tree creation returned empty")
        return tree
    finally:
        try:
            index_path.unlink(missing_ok=True)
        except OSError:  # noqa: swallow（临时索引删除失败不影响已生成的 Git 对象）
            pass


def build_diff_summary(wd: Path, parent: str, tree: str, files: list[str],
                       skipped: list[dict[str, str]]) -> dict:
    added, deleted = _numstat(wd, parent, tree)
    stat = _diff_stat(wd, parent, tree)
    bytes_total = sum(_file_bytes(wd, path) for path in files)
    return {
        "files": list(files),
        "file_count": len(files),
        "bytes": bytes_total,
        "added": added,
        "deleted": deleted,
        "stat": stat,
        "skipped": list(skipped),
    }


def save_checkpoint(wd: Path | str, topic: str, unit_id: str, task_id: str, *,
                    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
                    max_bytes: int | None = None,
                    junk_dirs: set[str] | None = None,
                    exclude_dirs: set[str] | None = None,
                    junk_suffixes: set[str] | None = None,
                    exclude_suffixes: set[str] | None = None,
                    attempt_level: int | None = None,
                    mount_count: int | None = None,
                    event_sink=None) -> dict:
    root = Path(wd)
    if max_bytes is not None:
        max_file_bytes = max_bytes
    if junk_dirs is None:
        junk_dirs = exclude_dirs
    if junk_suffixes is None:
        junk_suffixes = exclude_suffixes
    if not topic or not unit_id or not task_id:
        raise ValueError("checkpoint requires topic, unit_id and task_id")
    all_paths = _changed_paths(root)
    if not all_paths:
        result = {"saved": False, "reason": "no_changes", "ref": None,
                  "files": [], "skipped": []}
        if event_sink:
            event_sink({"event": "unit.task.checkpoint_skipped",
                        "reason": result["reason"]})
        return result
    files, skipped = filter_checkpoint_paths(
        root, all_paths, max_file_bytes=max_file_bytes,
        junk_dirs=junk_dirs, junk_suffixes=junk_suffixes)
    if not files:
        result = {"saved": False, "reason": "only_filtered_noise", "ref": None,
                  "files": [], "skipped": skipped}
        if event_sink:
            event_sink({"event": "unit.task.checkpoint_skipped",
                        "reason": result["reason"], "skipped": skipped[:12]})
        return result
    parent = _head_commit(root)
    if not parent:
        parent = _empty_tree(root)
    tree = _write_index_tree(root, parent, files)
    summary = build_diff_summary(root, parent, tree, files, skipped)
    bytes_total = int(summary["bytes"])
    added = int(summary["added"])
    deleted = int(summary["deleted"])
    stat = str(summary["stat"])
    ref = checkpoint_ref(topic, unit_id, task_id)
    previous = _read_sidecar(root, topic, unit_id, task_id)
    if mount_count is None:
        mount_count = int(previous.get("mount_count") or 0)
    metadata = {
        "version": 1,
        "topic": topic,
        "unit_id": unit_id,
        "task_id": task_id,
        "ref": ref,
        "parent": parent,
        "attempt_level": attempt_level,
        "mount_count": mount_count,
        "diff_summary": summary,
    }
    message = _commit_message(metadata)
    commit_args = ["-c", "user.name=quad-checkpoint",
                   "-c", "user.email=quad-checkpoint@local",
                   "commit-tree", tree]
    if parent and parent != tree:
        commit_args.extend(["-p", parent])
    commit = _git(commit_args + ["-m", message], cwd=root).stdout.strip()
    _git(["update-ref", "-m", f"quad checkpoint {task_id}", ref, commit],
         cwd=root)
    metadata["commit"] = commit
    _write_sidecar(root, topic, unit_id, task_id, metadata)
    result = {"saved": True, "reason": "saved", "ref": ref, "commit": commit,
              "files": files, "skipped": skipped, "bytes": bytes_total,
              "added": added, "deleted": deleted, "stat": stat,
              "diff_summary": summary, "metadata": metadata}
    if event_sink:
        event_sink({"event": "unit.task.checkpoint_saved", "ref": ref,
                    "commit": commit, "files": len(files),
                    "bytes": bytes_total, "skipped": len(skipped)})
    return result


def load_checkpoint(wd: Path | str, topic: str, unit_id: str,
                    task_id: str) -> dict | None:
    root = Path(wd)
    ref = checkpoint_ref(topic, unit_id, task_id)
    exists = _git(["rev-parse", "--verify", "--quiet", ref],
                  cwd=root, check=False)
    if exists.returncode != 0 or not (exists.stdout or "").strip():
        return None
    commit = exists.stdout.strip()
    message = _git(["log", "-1", "--format=%B", commit], cwd=root).stdout
    metadata = _metadata_from_message(message)
    sidecar = _read_sidecar(root, topic, unit_id, task_id)
    if sidecar:
        metadata.update(sidecar)
    if not metadata:
        metadata = {"version": 1, "topic": topic, "unit_id": unit_id,
                    "task_id": task_id, "ref": ref, "commit": commit,
                    "diff_summary": {}}
    metadata.setdefault("ref", ref)
    metadata.setdefault("commit", commit)
    summary = metadata.get("diff_summary") or {}
    return {
        "exists": True,
        "ref": ref,
        "commit": commit,
        "metadata": metadata,
        "files": summary.get("files") or metadata.get("files") or [],
        "diff_summary": summary,
    }


def restore_checkpoint(wd: Path | str, topic: str, unit_id: str, task_id: str, *,
                       attempt_level: int = 1, attempt: int | None = None,
                       max_mounts: int = 2, max_restores: int | None = None,
                       mount_count: int | None = None,
                       restored_count: int | None = None,
                       directional_abandoned: bool = False,
                       apply: bool = True) -> dict:
    root = Path(wd)
    if attempt is not None:
        attempt_level = attempt
    if max_restores is not None:
        max_mounts = max_restores
    if mount_count is None and restored_count is not None:
        mount_count = restored_count
    ref = checkpoint_ref(topic, unit_id, task_id)
    if directional_abandoned:
        return {"restored": False, "reason": "directional_abandoned",
                "ref": ref, "commit": None, "mount_count": 0,
                "attempt_level": attempt_level}
    if int(attempt_level or 1) >= 3:
        return {"restored": False, "reason": "attempt_level_limit",
                "ref": ref, "commit": None, "mount_count": 0,
                "attempt_level": attempt_level}
    loaded = load_checkpoint(root, topic, unit_id, task_id)
    if loaded is None:
        return {"restored": False, "reason": "missing_checkpoint", "ref": ref}
    metadata = loaded.get("metadata") or {}
    count = int(mount_count if mount_count is not None
                else metadata.get("mount_count") or 0)
    if count >= max(0, max_mounts):
        return {"restored": False, "reason": "mount_limit",
                "ref": loaded["ref"], "commit": loaded["commit"],
                "mount_count": count, "attempt_level": attempt_level}
    if not apply:
        return {"restored": False, "reason": "dry_run", "ref": loaded["ref"],
                "commit": loaded["commit"], "mount_count": count,
                "attempt_level": attempt_level}
    _git(["read-tree", "--reset", "-u", loaded["commit"]], cwd=root)
    count += 1
    metadata["mount_count"] = count
    metadata["last_attempt_level"] = attempt_level
    metadata["last_restored_commit"] = loaded["commit"]
    _write_sidecar(root, topic, unit_id, task_id, metadata)
    return {"restored": True, "reason": "restored", "ref": loaded["ref"],
            "commit": loaded["commit"], "files": loaded.get("files") or [],
            "diff_summary": loaded.get("diff_summary") or {},
            "mount_count": count, "attempt_level": attempt_level}


def _scoped_checkpoint_files(files: list[str], allowed: list[str]):
    """把检查点文件拆成写集内、写集外与非法路径三组。"""
    kept: list[str] = []
    out_of_scope: list[str] = []
    invalid: list[str] = []
    for raw in files or []:
        rel = str(raw or "").replace("\\", "/").strip()
        if not rel:
            continue
        try:
            inside = within_write_set(rel, allowed)
        except ValueError:  # noqa: swallow（检查点路径含绝对路径或 ..，不参与恢复）
            invalid.append(rel)
            continue
        if inside:
            if rel not in kept:
                kept.append(rel)
        else:
            out_of_scope.append(rel)
    return kept, out_of_scope, invalid


def restore_task_checkpoint(wd: Path | str, topic: str, unit_id: str,
                            task_id: str, *, write_set=(),
                            attempt_level: int = 1, max_mounts: int = 2,
                            mount_count: int | None = None,
                            apply: bool = True) -> dict:
    """只还原写集前缀内的检查点文件；无写集/非法/无交集/第3档/挂载满均不碰工作树，返回兼容 restore_checkpoint 的结构并附 restored_files 与 skipped_out_of_scope。"""
    root = Path(wd)
    ref = checkpoint_ref(topic, unit_id, task_id)
    level = int(attempt_level or 1)
    empty_scope = {"restored_files": [], "skipped_out_of_scope": [],
                   "invalid_paths": [], "write_set": []}
    if level >= 3:
        return {"restored": False, "reason": "attempt_level_limit",
                "ref": ref, "commit": None, "mount_count": 0,
                "attempt_level": level, **empty_scope}
    loaded = load_checkpoint(root, topic, unit_id, task_id)
    if loaded is None:
        return {"restored": False, "reason": "missing_checkpoint", "ref": ref,
                "commit": None, "mount_count": 0, "attempt_level": level,
                **empty_scope}
    metadata = loaded.get("metadata") or {}
    count = int(mount_count if mount_count is not None
                else metadata.get("mount_count") or 0)
    if count >= max(0, max_mounts):
        return {"restored": False, "reason": "mount_limit",
                "ref": loaded["ref"], "commit": loaded["commit"],
                "mount_count": count, "attempt_level": level, **empty_scope}
    try:
        allowed = normalize_write_set(write_set or [])
    except ValueError as exc:  # noqa: swallow（写集含非法相对路径时放弃恢复，避免越权 checkout）
        return {"restored": False, "reason": "invalid_write_set",
                "ref": loaded["ref"], "commit": loaded["commit"],
                "mount_count": count, "attempt_level": level,
                "error": str(exc)[:160], **empty_scope}
    summary = loaded.get("diff_summary") or {}
    all_files = list(loaded.get("files") or summary.get("files") or [])
    if not allowed:
        return {"restored": False, "reason": "write_set_unscoped",
                "ref": loaded["ref"], "commit": loaded["commit"],
                "mount_count": count, "attempt_level": level,
                "files": all_files, "diff_summary": summary, **empty_scope}
    scoped, out_of_scope, invalid = _scoped_checkpoint_files(all_files, allowed)
    if not scoped:
        return {"restored": False, "reason": "no_in_scope_files",
                "ref": loaded["ref"], "commit": loaded["commit"],
                "mount_count": count, "attempt_level": level,
                "files": all_files, "diff_summary": summary,
                "restored_files": [], "skipped_out_of_scope": out_of_scope,
                "invalid_paths": invalid, "write_set": allowed}
    if not apply:
        return {"restored": False, "reason": "dry_run",
                "ref": loaded["ref"], "commit": loaded["commit"],
                "mount_count": count, "attempt_level": level,
                "files": all_files, "diff_summary": summary,
                "restored_files": scoped, "skipped_out_of_scope": out_of_scope,
                "invalid_paths": invalid, "write_set": allowed}
    restored_files: list[str] = []
    deleted_files: list[str] = []
    for rel in scoped:
        in_commit = _git(
            ["cat-file", "-e", f"{loaded['commit']}:{rel}"],
            cwd=root, check=False)
        if in_commit.returncode == 0:
            _git(["checkout", loaded["commit"], "--", rel], cwd=root)
        else:
            target = root / rel
            if target.is_symlink() or target.is_file():
                target.unlink()
                deleted_files.append(rel)
        restored_files.append(rel)
    count += 1
    metadata["mount_count"] = count
    metadata["last_attempt_level"] = level
    metadata["last_restored_commit"] = loaded["commit"]
    _write_sidecar(root, topic, unit_id, task_id, metadata)
    return {"restored": True, "reason": "restored", "ref": loaded["ref"],
            "commit": loaded["commit"], "files": all_files,
            "restored_files": restored_files, "deleted_files": deleted_files,
            "skipped_out_of_scope": out_of_scope, "invalid_paths": invalid,
            "write_set": allowed, "diff_summary": summary,
            "mount_count": count, "attempt_level": level}


def build_resume_prompt(prompt: str, saved: dict | None) -> str:
    """把检查点 diff 摘要渲染成紧凑的 [CHECKPOINT_RESUMED] 续做提示。"""
    base = str(prompt or "")
    if not isinstance(saved, dict):
        return base
    summary = saved.get("diff_summary")
    if not isinstance(summary, dict):
        summary = {}
    files = saved.get("restored_files") or saved.get("files") \
        or summary.get("files") or []
    files = sorted({str(f) for f in files if str(f).strip()})
    added = summary.get("added")
    deleted = summary.get("deleted")
    if not files and not added and not deleted:
        return base
    if CHECKPOINT_RESUME_MARKER in base:
        return base
    counts = ""
    if isinstance(added, int) and isinstance(deleted, int) \
            and (added or deleted):
        counts = f"（约 +{added}/-{deleted} 行）"
    head = ("上一轮超时前的改动已恢复" if saved.get("restored")
            else "上一轮超时前保存的改动摘要，请先核对工作区现状")
    lines = [f"- {f}" for f in files[:RESUME_FILE_CAP]]
    if len(files) > RESUME_FILE_CAP:
        lines.append(f"- 等共 {len(files)} 个文件")
    block = (
        f"{CHECKPOINT_RESUME_MARKER} {head}{counts}，"
        "请直接基于现有改动继续完成剩余工作，不要推倒重写；"
        "已满足验收的部分保持现状，并在输出末尾说明当前进度与未完成项。"
    )
    if lines:
        block += "\n" + "\n".join(lines)
    return f"{base}\n\n{block}" if base else block


def is_timeout_failure(rc: int | str | None = 0, output: str = "",
                       error: str = "") -> bool:
    try:
        if int(rc or 0) == 124:
            return True
    except (TypeError, ValueError):  # noqa: swallow（非数字 rc 不参与退出码判断）
        pass
    text = f"{output or ''}\n{error or ''}"
    return bool(TIMEOUT_PATTERN.search(text))


def maybe_save_timeout_checkpoint(wd: Path | str, topic: str, unit_id: str,
                                  task_id: str, *, rc: int | str = 0,
                                  output: str = "", error: str = "",
                                  task: dict | None = None,
                                  attempt_level: int | None = None,
                                  event_sink=None) -> dict | None:
    if not is_timeout_failure(rc, output, error):
        return None
    task = task if isinstance(task, dict) else {}
    resolved_task_id = str(task_id or task.get("id") or "")
    if not resolved_task_id:
        return {"saved": False, "reason": "missing_task_id"}
    level = attempt_level
    if level is None:
        level = task.get("attempt_level")
    return save_checkpoint(
        wd, topic, unit_id, resolved_task_id, attempt_level=level,
        event_sink=event_sink)


filter_checkpoint_files = filter_checkpoint_paths
summarize_checkpoint_diff = build_diff_summary
diff_summary = build_diff_summary
get_checkpoint = load_checkpoint
mount_checkpoint = restore_checkpoint

__all__ = [
    "CHECKPOINT_REF_PREFIX", "DEFAULT_MAX_FILE_BYTES",
    "checkpoint_ref", "status_path", "parse_status_paths",
    "is_junk_path", "is_dangling_symlink", "filter_checkpoint_paths",
    "filter_checkpoint_files", "build_diff_summary",
    "summarize_checkpoint_diff", "diff_summary",
    "save_checkpoint", "load_checkpoint", "get_checkpoint",
    "restore_checkpoint", "mount_checkpoint",
    "restore_task_checkpoint", "build_resume_prompt",
    "CHECKPOINT_RESUME_MARKER",
    "is_timeout_failure", "maybe_save_timeout_checkpoint",
]
