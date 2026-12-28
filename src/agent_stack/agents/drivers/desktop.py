"""desktop —— 桌面 GUI agent 壳：像人一样打开 App、输入提示词、读回复、看文件改动。

为什么在项目里做（而不是依赖某个外部 computer-use）
--------------------------------------------------
厂商桌面 agent（Trae CN / 豆包 / MiniMax Code 等）往往只有 GUI，没有
headless CLI/API。项目自己的壳要能把角色交给它们，就必须自己具备桌面
驱动能力：打开/激活 App、在输入框写提示词并提交、读窗口里的回复文本、
对比工作区前后文件快照报告改动。本模块只用 Python 标准库 + macOS 系统
框架（ctypes → ApplicationServices 辅助功能 AX + CoreGraphics 键鼠事件），
不引入第三方依赖，也不调用 Trae/任何厂商的 computer-use 运行时。

边界与安全
----------
- macOS 需要给运行 agent-stack 的宿主进程授予「辅助功能」权限（系统设置 →
  隐私与安全性 → 辅助功能）。未授权时 `check()` 立即 fail-closed 报错并给
  指引，不假装执行。
- 只操作配置指定的 App 窗口；不读取密码框/不点系统弹窗；回复文本取自
  AXStaticText，输入框只写 AXTextArea/AXTextField。
- 文件改动由项目自己算：运行前后对 `req.cwd` 做 sha256 快照对比（跳过
  `.git`/`node_modules` 等与 >2MB 文件），写入 `meta.desktop.files_changed`；
  不靠 App 自报。
- 非 macOS / 无权限环境可用 `backend: "command"` 接任意外部 GUI 桥：
  命令收到 stdin JSON `{app, prompt, cwd, role}`，stdout 回
  `{output: "..."}`；或测试注入 `_gui_backend`。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from agent_stack.agents.drivers.base import Driver, RunRequest, RunResult

PROTOCOL = "agent-stack/desktop@1"
DEFAULT_TIMEOUT_S = 300.0
DEFAULT_SETTLE_S = 2.0
DEFAULT_POLL_S = 0.8
MAX_SCAN_NODES = 1200
MAX_SCAN_DEPTH = 22
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
              ".idea", ".vscode", ".pytest_cache", ".mypy_cache"}
_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
_INPUT_ROLES = ("AXTextArea", "AXTextField", "AXSearchField")
_TEXT_ROLES = ("AXStaticText", "AXHeading")
_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
    "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16,
    "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
    "9": 25, "7": 26, "8": 28, "0": 29, "o": 31, "u": 32, "i": 34,
    "p": 35, "return": 36, "enter": 36, "l": 37, "j": 38, "k": 40,
    "n": 45, "m": 46, "tab": 48, "space": 49, "escape": 53, "esc": 53,
}
_CMD_FLAG = 1 << 20
_SHIFT_FLAG = 1 << 17
_ALT_FLAG = 1 << 19
_CTRL_FLAG = 1 << 18
_CF_UTF8 = 0x08000100


from agent_stack.agents.gui_backend import (  # noqa: F401  re-export 兼容旧导入路径
    _CF_UTF8,
    _CMD_FLAG,
    _CTRL_FLAG,
    _INPUT_ROLES,
    _KEYCODES,
    _MAX_SNAPSHOT_BYTES,
    _SKIP_DIRS,
    _TEXT_ROLES,
    _ALT_FLAG,
    _SHIFT_FLAG,
    DesktopError,
    MacBackend,
    _diff,
    _load_macos_frameworks,
    _snapshot,
)


class CommandBackend:
    """外部 GUI 桥：命令收 stdin JSON，stdout 回 `{output: ...}`。"""

    def __init__(self, opts: dict | None = None) -> None:
        self.opts = dict(opts or {})
        self.command = self.opts.get("command") or ""
        if isinstance(self.command, str):
            self.command = shlex.split(self.command) if self.command else []
        if not self.command:
            raise DesktopError("backend=command 需要 opts.command")

    def check(self) -> None:
        if not self.command or not shutil.which(str(self.command[0])) \
                and not Path(str(self.command[0])).is_file():
            raise DesktopError(f"外部 GUI 桥命令不存在：{self.command[:1]}")

    def send_and_wait(self, app: str, prompt: str, *, input_hint: str = "",
                      timeout_s: float = DEFAULT_TIMEOUT_S,
                      settle_s: float = DEFAULT_SETTLE_S,
                      poll_s: float = DEFAULT_POLL_S,
                      submit_key: str = "enter",
                      new_chat_keys: str = "",
                      completion_regex: str = "",
                      cwd: str = "", role: str = "") -> str:
        payload = json.dumps({"app": app, "prompt": prompt, "cwd": cwd,
                              "role": role, "input_hint": input_hint,
                              "new_chat_keys": new_chat_keys,
                              "submit_key": submit_key,
                              "timeout_s": timeout_s,
                              "completion_regex": completion_regex},
                             ensure_ascii=False)
        try:
            proc = subprocess.run(self.command, input=payload,
                                  capture_output=True, text=True,
                                  timeout=max(5.0, float(timeout_s) + 10),
                                  cwd=cwd or None)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DesktopError(f"外部 GUI 桥执行失败：{exc}") from exc
        if proc.returncode != 0:
            raise DesktopError(
                f"外部 GUI 桥返回 rc={proc.returncode}："
                f"{(proc.stderr or proc.stdout or '').strip()[:300]}")
        try:
            data = json.loads((proc.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise DesktopError(
                f"外部 GUI 桥输出不是 JSON：{(proc.stdout or '')[:200]}"
            ) from exc
        output = data.get("output") if isinstance(data, dict) else None
        if not isinstance(output, str) or not output.strip():
            raise DesktopError("外部 GUI 桥没有返回 output 文本")
        return output


class DesktopDriver(Driver):
    """把一轮任务交给桌面 GUI App：打开→输入→等回复→报告文件改动。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        self.name = name
        self.opts = dict(opts or {})
        self.app = str(self.opts.get("app") or "").strip()
        if not self.app:
            raise ValueError(f"desktop 驱动 {name!r} 需要 app（App 名称/路径）")
        self.backend_name = str(
            self.opts.get("backend")
            or ("command" if self.opts.get("command") else "macos")
        ).strip().lower()
        self.model = str(self.opts.get("model") or "")
        self.timeout_s = float(self.opts.get("timeout_s") or DEFAULT_TIMEOUT_S)
        self.settle_s = float(self.opts.get("settle_s") or DEFAULT_SETTLE_S)
        self.poll_s = float(self.opts.get("poll_s") or DEFAULT_POLL_S)
        self.input_hint = str(self.opts.get("input_hint") or "")
        self.new_chat_keys = str(self.opts.get("new_chat_keys") or "")
        self.submit_key = str(self.opts.get("submit_key") or "enter")
        self.completion_regex = str(self.opts.get("completion_regex") or "")
        self._fake = self.opts.get("_gui_backend")

    def _backend(self):
        if self._fake is not None:
            return self._fake
        if self.backend_name == "command":
            return CommandBackend(self.opts)
        return MacBackend(self.opts)

    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        cwd = Path(req.cwd)
        before = _snapshot(cwd)
        meta: dict = {"protocol": PROTOCOL, "backend": self.backend_name,
                      "app": self.app}
        timeout_s = float(req.timeout or self.timeout_s)
        try:
            backend = self._backend()
            backend.check()
            reply = backend.send_and_wait(
                self.app, req.prompt,
                input_hint=self.input_hint,
                timeout_s=timeout_s,
                settle_s=self.settle_s,
                poll_s=self.poll_s,
                submit_key=self.submit_key,
                new_chat_keys=self.new_chat_keys,
                completion_regex=self.completion_regex,
                cwd=str(cwd), role=req.role)
            if not isinstance(reply, str) or not reply.strip():
                raise DesktopError("桌面 App 没有返回可见回复文本")
        except Exception as exc:  # noqa: BLE001（桌面失败统一转 rc=1，不中断流程）
            after = _snapshot(cwd)
            changes = _diff(before, after)
            meta["desktop"] = {
                "app": self.app, "files_changed": changes,
                "error": f"{type(exc).__name__}: {exc}"[:300]}
            return RunResult(
                rc=1, out="", model=self.model,
                elapsed=round(time.time() - started, 1),
                error=f"桌面 agent 失败：{type(exc).__name__}: {exc}",
                conversation=[], meta=meta)
        after = _snapshot(cwd)
        changes = _diff(before, after)
        meta["desktop"] = {
            "app": self.app, "model": self.model,
            "reply_chars": len(reply.strip()),
            "files_changed": changes}
        return RunResult(
            rc=0, out=reply.strip(), model=self.model,
            elapsed=round(time.time() - started, 1),
            conversation=[], meta=meta)


__all__ = ["DesktopDriver", "DesktopError", "MacBackend", "CommandBackend",
           "PROTOCOL", "_snapshot", "_diff"]
