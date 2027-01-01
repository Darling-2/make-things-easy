"""零 Token 验证命令可达性预检与确定性首可执行 token 重绑。"""
from __future__ import annotations

import copy
import os
import re
import shutil
import sys
from pathlib import Path

_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_META = set("|&;<>()$`\n\r")
_SHELL_KEYWORDS = {"!", "{", "}", "if", "then", "elif", "else", "fi",
                   "do", "done", "while", "until", "for", "in", "case"}
_DONE_STATUSES = {"completed", "passed", "succeeded", "done", "success"}
_WORKSPACE_DIRS = (
    "bin", "venv/bin", ".venv/bin", ".agent-stack/verify",
    "./bin", "./venv/bin", "./.venv/bin", "./.agent-stack/verify",
)
_PYTHON_NAMES = {"python", "python3", "py"}
_HINT_KEYS = ("path", "executable", "cmd", "command")

__all__ = ["probe_and_rebind_plan", "extract_tool_hints"]


def _executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        if os.name == "posix" and not os.access(path, os.X_OK):
            return False
        return True
    except OSError:  # noqa: swallow（可执行文件探测失败按不可达处理，不改动原命令）
        return False


def _unquote(text: str) -> str:
    raw = str(text or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def _quote_executable(exe: str) -> str:
    if any(ch.isspace() or ch in "\"'" for ch in exe):
        return '"' + exe.replace('"', '\\"') + '"'
    return exe


def _word_at(text: str, pos: int) -> tuple[str, int, int] | None:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    start = pos
    quote = ""
    buf: list[str] = []
    while pos < n:
        ch = text[pos]
        if quote:
            if ch == "\\" and quote == '"' and pos + 1 < n:
                buf.append(text[pos + 1])
                pos += 2
                continue
            if ch == quote:
                quote = ""
                pos += 1
                continue
            buf.append(ch)
            pos += 1
            continue
        if ch in "\"'":
            quote = ch
            pos += 1
            continue
        if ch.isspace() or ch in _SHELL_META:
            break
        if ch == "\\" and pos + 1 < n:
            buf.append(text[pos + 1])
            pos += 2
            continue
        buf.append(ch)
        pos += 1
    if quote:
        return None
    return "".join(buf), start, pos


def _first_executable(cmd: str) -> tuple[str, int, int] | None:
    pos = 0
    while True:
        found = _word_at(cmd, pos)
        if found is None:
            return None
        word, start, end = found
        if not word:
            return None
        if word == "env" or _ASSIGN.match(word):
            pos = end
            continue
        if word.lower() in _SHELL_KEYWORDS:
            return None
        return word, start, end


def _original_reachable(exe: str, workspace: Path) -> bool:
    path = Path(exe)
    if path.is_absolute():
        return _executable_file(path)
    if "/" in exe or "\\" in exe or exe.startswith("."):
        return _executable_file(workspace / exe) or _executable_file(path)
    return bool(shutil.which(exe))


def _hint_target(tool_hints: dict, exe: str, name: str,
                 stem: str, workspace: Path) -> str:
    for key in (exe, name, stem):
        if key not in tool_hints:
            continue
        value = tool_hints[key]
        if isinstance(value, dict):
            value = next((value[k] for k in _HINT_KEYS
                          if isinstance(value.get(k), str) and value[k].strip()),
                         None)
        if not isinstance(value, str) or not value.strip():
            continue
        target = _unquote(value)
        if target and _original_reachable(target, workspace):
            return target
    return ""


def _workspace_candidate(workspace: Path, name: str, stem: str) -> str:
    names = (name, stem) if stem and stem != name else (name,)
    for rel_dir in _WORKSPACE_DIRS:
        for candidate_name in names:
            if _executable_file(workspace / rel_dir / candidate_name):
                return f"{rel_dir}/{candidate_name}"
    for candidate_name in names:
        if _executable_file(workspace / candidate_name):
            return candidate_name
    return ""


def _python_fallback(workspace: Path, name: str) -> tuple[str, str]:
    if name not in _PYTHON_NAMES:
        return "", ""
    if sys.executable and _executable_file(Path(sys.executable)):
        return str(sys.executable), "sys.executable"
    for alias in ("python3", "python", "py"):
        if alias == name:
            continue
        found = shutil.which(alias)
        if found:
            return found, "which_alias"
    for alias in ("python3", "python", "py"):
        if alias == name:
            continue
        found = _workspace_candidate(workspace, alias, alias)
        if found:
            return found, "workspace_relative"
    return "", ""


def _resolve(exe: str, workspace: Path, tool_hints: dict) -> tuple[str, str]:
    name = Path(exe).name
    stem = Path(exe).stem if os.name == "nt" else name
    hint = _hint_target(tool_hints, exe, name, stem, workspace)
    if hint:
        return hint, "tool_hints"
    found = _workspace_candidate(workspace, name, stem)
    if found:
        return found, "workspace_relative"
    return _python_fallback(workspace, name)


def _rebind_command(cmd: str, workspace: Path,
                    tool_hints: dict) -> tuple[str, str]:
    found = _first_executable(cmd)
    if found is None:
        return cmd, ""
    exe, start, end = found
    if _original_reachable(exe, workspace):
        return cmd, ""
    candidate, reason = _resolve(exe, workspace, tool_hints)
    if not candidate or candidate == exe:
        return cmd, ""
    return cmd[:start] + _quote_executable(candidate) + cmd[end:], reason


def _task_done(task: dict, runs: dict) -> bool:
    if bool(task.get("completed")):
        return True
    if str(task.get("status") or "").strip().lower() in _DONE_STATUSES:
        return True
    tid = str(task.get("id") or "")
    row = runs.get(tid) if isinstance(runs, dict) else None
    if isinstance(row, dict):
        return str(row.get("status") or "").strip().lower() in _DONE_STATUSES
    return False


def _hint_text(text: str, hints: dict, workspace: Path) -> None:
    for match in re.finditer(
            r"(?<![\w./-])((?:\./|\.agent-stack/|venv/|\.venv/|bin/)"
            r"[\w./-]+|[A-Za-z_][\w-]*\.(?:py|sh|exe))", text):
        token = match.group(1)
        if _original_reachable(token, workspace):
            hints.setdefault(Path(token).name, token)
            hints.setdefault(token, token)


def extract_tool_hints(agg: Path, workspace: Path | None = None) -> dict:
    """从探索聚合报告/证据确定性提取已存在的可执行路径映射。"""
    hints: dict[str, str] = {}
    if not isinstance(agg, Path) or not agg.is_dir():
        return hints
    ws = Path(workspace) if workspace is not None else agg.parents[2] / "workspace"
    for name in ("report.md", "evidence.json", "handoff.json"):
        path = agg / name
        if not path.is_file():
            continue
        try:
            _hint_text(path.read_text(encoding="utf-8", errors="replace"),
                       hints, ws)
        except OSError:  # noqa: swallow（单份探索材料读失败时跳过该文件，其余材料仍可提取提示）
            continue
    return hints


def probe_and_rebind_plan(plan: dict, workspace: Path, *,
                          tool_hints: dict | None = None
                          ) -> tuple[dict, list[dict]]:
    """零 Token 预检未运行 executor 的 verify_commands，只重绑不可达的首可执行 token。"""
    result = copy.deepcopy(plan) if isinstance(plan, dict) else {}
    ws = Path(workspace) if workspace is not None else Path(".")
    hints = {str(k): v for k, v in (tool_hints or {}).items()
             if isinstance(k, str) and v is not None} if isinstance(
                 tool_hints, dict) else {}
    runs = result.get("task_runs")
    runs = runs if isinstance(runs, dict) else {}
    audit: list[dict] = []
    tasks = result.get("tasks")
    if not isinstance(tasks, list):
        return result, audit
    for task in tasks:
        if not isinstance(task, dict) or str(task.get("kind") or "") != "executor":
            continue
        if _task_done(task, runs):
            continue
        commands = task.get("verify_commands")
        if not isinstance(commands, list):
            continue
        tid = str(task.get("id") or "")
        for idx, raw in enumerate(commands):
            if not isinstance(raw, str) or not raw.strip():
                continue
            after, reason = _rebind_command(raw, ws, hints)
            if reason and after != raw:
                commands[idx] = after
                audit.append({"task_id": tid, "before": raw,
                              "after": after, "reason": reason})
    return result, audit
