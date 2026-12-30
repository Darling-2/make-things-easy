"""agent_hooks —— CLI 标准 hook 状态上报器的安装/检查（加法、可卸载）。

接入方式（各 CLI 的差异收口在这里）
-----------------------------------
  · codebuddy：会话层每轮用 `--settings <inline JSON>` 注入（见
    `agents/session.py::_SessionExecutor.build`）；本模块提供 payload 构造，
    **不写用户的全局 settings**，避免和 Orca 等其它工具的 hook 相互覆盖。
  · copilot：`~/.copilot/hooks/agent-stack.json`（独立文件，不碰 orca.json）；
    命令用 `bash`（Copilot 文档：只给 bash 在 Windows 也走 bash）。
  · codex：合并进 `~/.codex/hooks.json` 的对应事件列表；只增删含本脚本
    标记的条目，其它条目（如 Orca）原样保留，重复安装幂等。

所有命令都是**无环境门控也能安全执行**：hook 脚本自己检查
`AGENT_STACK_LIVE_LEDGER/TOKEN`，不是 agent-stack 起的会话只排空 stdin 后
立即退出（不写任何文件，stdout 恒 `{}`）。
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

from agent_stack.runtime.paths import home as _home
from agent_stack.runtime.paths import stack_root as _stack_root
from agent_stack.store.jsonio import atomic_json, read_json_object

MARKER = "agent-session-hook.py"
COPILOT_FILE = "agent-stack.json"

#: 各 CLI 真正声明支持的 hook 事件集合（与 Orca 已安装配置一致，避免塞未知键）。
CODEBUDDY_EVENTS = (
    "SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse",
    "PostToolUse", "PostToolUseFailure", "PermissionRequest", "Stop",
    "StopFailure", "Notification",
)
CODEX_EVENTS = (
    "SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
    "PostToolUse", "SubagentStart", "SubagentStop", "Stop",
)
COPILOT_EVENTS = (
    "SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse",
    "PostToolUse", "PostToolUseFailure", "subagentStart", "SubagentStop",
    "PreCompact", "Stop", "ErrorOccurred", "PermissionRequest", "Notification",
)

_HOOK_TIMEOUT_S = 5


def hook_script_path(stack: Path | str | None = None) -> Path:
    root = Path(stack) if stack is not None else _stack_root()
    return root / "hooks" / "agent-session-hook.py"


def hook_command(script_path: Path | str, python_exe: str | None = None,
                 *, event: str = "") -> str:
    """拼出一条 hook command 字符串；POSIX 上带事件名环境兜底。"""
    py = str(python_exe or sys.executable or "python3")
    script = str(script_path)
    if os.name == "nt":
        cmd = f'"{py}" "{script}"'
        return cmd
    cmd = f"{shlex.quote(py)} {shlex.quote(script)}"
    if event:
        # 有些 CLI（Copilot）payload 里没有事件名，靠这个环境变量兜底。
        cmd = f"AGENT_STACK_HOOK_EVENT={shlex.quote(event)} {cmd}"
    return cmd


def codebuddy_settings_payload(script_path: Path | str | None = None,
                               python_exe: str | None = None,
                               *, stack: Path | str | None = None) -> dict:
    """CodeBuddy `--settings` 需要的额外设置 JSON 对象（含 hooks）。"""
    sp = Path(script_path) if script_path else hook_script_path(stack)
    hooks: dict[str, list] = {}
    for ev in CODEBUDDY_EVENTS:
        cmd = hook_command(sp, python_exe, event=ev)
        hooks[ev] = [{"hooks": [{"type": "command", "command": cmd}]}]
    return {"hooks": hooks}


def copilot_hook_payload(script_path: Path | str | None = None,
                         python_exe: str | None = None,
                         *, stack: Path | str | None = None) -> dict:
    """Copilot 独立 hook 文件内容（`~/.copilot/hooks/agent-stack.json`）。"""
    sp = Path(script_path) if script_path else hook_script_path(stack)
    hooks: dict[str, list] = {}
    for ev in COPILOT_EVENTS:
        cmd = hook_command(sp, python_exe, event=ev)
        hooks[ev] = [{"type": "command", "bash": cmd,
                      "timeoutSec": _HOOK_TIMEOUT_S}]
    return {"version": 1, "hooks": hooks}


def _ours(entry: object) -> bool:
    """条目里是否含我们的 hook 脚本标记（group 或单条 command 均识别）。"""
    if isinstance(entry, dict):
        if MARKER in str(entry.get("command") or ""):
            return True
        if MARKER in str(entry.get("bash") or ""):
            return True
        for sub in entry.get("hooks") or []:
            if _ours(sub):
                return True
    return False


def _strip_ours(groups: list) -> list:
    return [g for g in groups if not _ours(g)]


def _codex_path(home: Path) -> Path:
    return home / ".codex" / "hooks.json"


def _copilot_path(home: Path) -> Path:
    return home / ".copilot" / "hooks" / COPILOT_FILE


def install_codex(*, home: Path | str | None = None,
                  script_path: Path | str | None = None,
                  python_exe: str | None = None,
                  stack: Path | str | None = None) -> dict:
    h = Path(home) if home is not None else _home()
    sp = Path(script_path) if script_path else hook_script_path(stack)
    path = _codex_path(h)
    data = read_json_object(path)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    for ev in CODEX_EVENTS:
        groups = hooks.get(ev) if isinstance(hooks.get(ev), list) else []
        groups = _strip_ours(groups)
        cmd = hook_command(sp, python_exe, event=ev)
        groups.append({"hooks": [{"type": "command", "command": cmd,
                                  "timeout": _HOOK_TIMEOUT_S}]})
        hooks[ev] = groups
    data["hooks"] = hooks
    atomic_json(path, data, indent=2, trailing_newline=True)
    return {"cli": "codex", "path": str(path), "events": len(CODEX_EVENTS)}


def uninstall_codex(*, home: Path | str | None = None) -> dict:
    h = Path(home) if home is not None else _home()
    path = _codex_path(h)
    if not path.is_file():
        return {"cli": "codex", "path": str(path), "removed": 0}
    data = read_json_object(path)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    removed = 0
    for ev in list(hooks.keys()):
        groups = hooks.get(ev)
        if isinstance(groups, list):
            kept = _strip_ours(groups)
            removed += len(groups) - len(kept)
            if kept:
                hooks[ev] = kept
            else:
                hooks.pop(ev, None)
    data["hooks"] = hooks
    atomic_json(path, data, indent=2, trailing_newline=True)
    return {"cli": "codex", "path": str(path), "removed": removed}


def install_copilot(*, home: Path | str | None = None,
                    script_path: Path | str | None = None,
                    python_exe: str | None = None,
                    stack: Path | str | None = None) -> dict:
    h = Path(home) if home is not None else _home()
    sp = Path(script_path) if script_path else hook_script_path(stack)
    path = _copilot_path(h)
    payload = copilot_hook_payload(sp, python_exe)
    atomic_json(path, payload, indent=2, trailing_newline=True)
    return {"cli": "copilot", "path": str(path),
            "events": len(COPILOT_EVENTS)}


def uninstall_copilot(*, home: Path | str | None = None) -> dict:
    h = Path(home) if home is not None else _home()
    path = _copilot_path(h)
    try:
        path.unlink()
        return {"cli": "copilot", "path": str(path), "removed": 1}
    except FileNotFoundError:
        return {"cli": "copilot", "path": str(path), "removed": 0}


def status(*, home: Path | str | None = None,
           stack: Path | str | None = None) -> dict:
    """只读检查各 CLI 接入状态（不创建目录/文件）。"""
    h = Path(home) if home is not None else _home()
    sp = hook_script_path(stack)
    codex_data = read_json_object(_codex_path(h))
    codex_hooks = codex_data.get("hooks") if isinstance(codex_data.get("hooks"), dict) else {}
    codex_hits = sum(1 for groups in codex_hooks.values()
                     if isinstance(groups, list) and any(_ours(g) for g in groups))
    copilot_file = _copilot_path(h)
    copilot_data = read_json_object(copilot_file) if copilot_file.is_file() else {}
    copilot_hooks = copilot_data.get("hooks") if isinstance(copilot_data.get("hooks"), dict) else {}
    copilot_hits = sum(1 for groups in copilot_hooks.values()
                       if isinstance(groups, list) and any(_ours(g) for g in groups))
    return {
        "script": str(sp),
        "script_exists": sp.is_file(),
        "codebuddy": {"mode": "injected_per_run",
                      "events": len(CODEBUDDY_EVENTS)},
        "copilot": {"installed": copilot_hits > 0,
                    "path": str(copilot_file), "events": copilot_hits},
        "codex": {"installed": codex_hits > 0,
                  "path": str(_codex_path(h)), "events": codex_hits},
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "status"
    targets = args[1:] or ["all"]
    if cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if cmd not in ("install", "uninstall"):
        print("usage: agent-hooks [status|install|uninstall] [copilot|codex|all]")
        return 2
    out: list[dict] = []
    fn = {"install": {"copilot": install_copilot, "codex": install_codex},
          "uninstall": {"copilot": uninstall_copilot, "codex": uninstall_codex}}[cmd]
    names = list(fn) if "all" in targets else targets
    for name in names:
        if name not in fn:
            print(f"unknown target: {name}", file=sys.stderr)
            return 2
        out.append(fn[name]())
    if "install" in cmd:
        print(json.dumps({"installed": out,
                          "codebuddy": "auto (--settings per run)"},
                         ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"uninstalled": out}, ensure_ascii=False, indent=2))
    return 0


__all__ = [
    "MARKER", "CODEX_EVENTS", "COPILOT_EVENTS", "CODEBUDDY_EVENTS",
    "hook_script_path", "hook_command", "codebuddy_settings_payload",
    "copilot_hook_payload", "install_codex", "uninstall_codex",
    "install_copilot", "uninstall_copilot", "status", "main",
]
