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


class DesktopError(RuntimeError):
    """桌面驱动失败（权限/找不到输入框/超时等），调用方按失败处理。"""


def _snapshot(root: Path) -> dict[str, str]:
    """工作区文件快照：相对路径 → sha256（跳过 VCS/依赖目录/超大/链接）。"""
    out: dict[str, str] = {}
    base = Path(root)
    if not base.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_size > _MAX_SNAPSHOT_BYTES:
                    continue
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:  # noqa: swallow（单个文件不可读：跳过它，其余照快照）
                continue
            out[path.relative_to(base).as_posix()] = digest
    return out


def _diff(before: dict[str, str], after: dict[str, str]) -> dict:
    added = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    modified = sorted(k for k in set(before) & set(after)
                      if before[k] != after[k])
    return {"added": added, "modified": modified, "deleted": deleted,
            "count": len(added) + len(modified) + len(deleted)}


# ── macOS 后端（AX + CGEvent，纯 ctypes 标准库）────────────────
def _load_macos_frameworks():
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/"
                     "CoreFoundation")
    app = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/"
                      "ApplicationServices")
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/"
                     "CoreGraphics")
    c_void_p = ctypes.c_void_p
    cf.CFStringCreateWithCString.argtypes = [c_void_p, ctypes.c_char_p,
                                             ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = c_void_p
    cf.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p,
                                      ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFArrayGetCount.argtypes = [c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = c_void_p
    cf.CFGetTypeID.argtypes = [c_void_p]
    cf.CFGetTypeID.restype = ctypes.c_size_t
    cf.CFStringGetTypeID.restype = ctypes.c_size_t
    cf.CFArrayGetTypeID.restype = ctypes.c_size_t
    cf.CFBooleanGetTypeID.restype = ctypes.c_size_t
    cf.CFBooleanGetValue.argtypes = [c_void_p]
    cf.CFBooleanGetValue.restype = ctypes.c_bool
    cf.CFRetain.argtypes = [c_void_p]
    cf.CFRetain.restype = c_void_p
    cf.CFRelease.argtypes = [c_void_p]
    app.AXIsProcessTrusted.restype = ctypes.c_bool
    app.AXUIElementCreateApplication.argtypes = [ctypes.c_int]
    app.AXUIElementCreateApplication.restype = c_void_p
    app.AXUIElementCopyAttributeValue.argtypes = [
        c_void_p, c_void_p, ctypes.POINTER(c_void_p)]
    app.AXUIElementCopyAttributeValue.restype = ctypes.c_int
    app.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
    app.AXUIElementSetAttributeValue.restype = ctypes.c_int
    app.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
    app.AXUIElementPerformAction.restype = ctypes.c_int
    cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, ctypes.c_uint16,
                                             ctypes.c_bool]
    cg.CGEventCreateKeyboardEvent.restype = c_void_p
    cg.CGEventSetFlags.argtypes = [c_void_p, ctypes.c_uint64]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, c_void_p]
    return cf, app, cg


class MacBackend:
    """macOS 系统框架驱动：AXUIElement 读/写控件 + CGEvent 发键鼠。"""

    def __init__(self, opts: dict | None = None) -> None:
        self.opts = dict(opts or {})
        self._libs = None

    def _ensure(self):
        if self._libs is None:
            if sys.platform != "darwin":
                raise DesktopError(
                    "desktop 驱动默认后端只支持 macOS；其他平台请配置 "
                    "backend: command 外部 GUI 桥")
            self._libs = _load_macos_frameworks()
        return self._libs

    def _cfstr(self, text: str):
        cf = self._ensure()[0]
        return cf.CFStringCreateWithCString(None, str(text).encode("utf-8"),
                                            _CF_UTF8)

    def _ax_str(self, el, attr: str) -> str:
        cf, app, _cg = self._ensure()
        key = self._cfstr(attr)
        val = ctypes.c_void_p()
        try:
            err = app.AXUIElementCopyAttributeValue(el, key,
                                                   ctypes.byref(val))
        finally:
            cf.CFRelease(key)
        if err != 0 or not val.value:
            return ""
        try:
            if cf.CFGetTypeID(val) != cf.CFStringGetTypeID():
                return ""
            buf = ctypes.create_string_buffer(8192)
            if cf.CFStringGetCString(val, buf, len(buf), _CF_UTF8):
                return buf.value.decode("utf-8", "replace")
            return ""
        finally:
            cf.CFRelease(val)

    def _ax_bool(self, el, attr: str) -> bool:
        cf, app, _cg = self._ensure()
        key = self._cfstr(attr)
        val = ctypes.c_void_p()
        try:
            err = app.AXUIElementCopyAttributeValue(el, key,
                                                   ctypes.byref(val))
        finally:
            cf.CFRelease(key)
        if err != 0 or not val.value:
            return False
        try:
            if cf.CFGetTypeID(val) == cf.CFBooleanGetTypeID():
                return bool(cf.CFBooleanGetValue(val))
            return False
        finally:
            cf.CFRelease(val)

    def _ax_elements(self, el, attr: str) -> list:
        cf, app, _cg = self._ensure()
        key = self._cfstr(attr)
        val = ctypes.c_void_p()
        try:
            err = app.AXUIElementCopyAttributeValue(el, key,
                                                   ctypes.byref(val))
        finally:
            cf.CFRelease(key)
        if err != 0 or not val.value:
            return []
        out: list = []
        try:
            if cf.CFGetTypeID(val) != cf.CFArrayGetTypeID():
                return []
            count = int(cf.CFArrayGetCount(val))
            for idx in range(min(count, MAX_SCAN_NODES)):
                item = cf.CFArrayGetValueAtIndex(val, idx)
                if item:
                    cf.CFRetain(item)
                    out.append(item)
            return out
        finally:
            cf.CFRelease(val)

    def _scan(self, pid: int, *, want_inputs: bool = False) -> dict:
        _cf, app, _cg = self._ensure()
        root = app.AXUIElementCreateApplication(int(pid))
        if not root:
            raise DesktopError(f"无法连接 App（pid={pid}）：进程不存在或未授权")
        texts: list[str] = []
        inputs: list[dict] = []
        elements: list[dict] = []
        nodes = 0
        seen: set[str] = set()
        queue: list[tuple[object, int]] = [(root, 0)]
        while queue and nodes < MAX_SCAN_NODES:
            el, depth = queue.pop(0)
            nodes += 1
            role = self._ax_str(el, "AXRole")
            title = self._ax_str(el, "AXTitle")
            value = self._ax_str(el, "AXValue")
            placeholder = (self._ax_str(el, "AXPlaceholderValue")
                           or self._ax_str(el, "AXDescription")).strip()
            if role in ("AXTextArea", "AXTextField", "AXSearchField",
                        "AXButton", "AXLink", "AXCheckBox", "AXComboBox",
                        "AXPopUpButton") or role in _TEXT_ROLES:
                elements.append({
                    "el": el, "role": role, "title": title.strip(),
                    "value": value.strip()[:400],
                    "placeholder": placeholder,
                    "enabled": self._ax_bool(el, "AXEnabled"),
                    "focused": self._ax_bool(el, "AXFocused")})
            if role in _TEXT_ROLES:
                text = (value or title).strip()
                if text and text not in seen:
                    seen.add(text)
                    texts.append(text)
            elif want_inputs and role in _INPUT_ROLES:
                if self._ax_bool(el, "AXEnabled") or not placeholder:
                    inputs.append({"el": el, "role": role, "value": value,
                                   "placeholder": placeholder,
                                   "focused": self._ax_bool(el, "AXFocused")})
            if depth < MAX_SCAN_DEPTH:
                for child in self._ax_elements(el, "AXChildren"):
                    queue.append((child, depth + 1))
        return {"texts": texts, "inputs": inputs, "elements": elements,
                "nodes": nodes}

    def check(self) -> None:
        _cf, app, _cg = self._ensure()
        if not app.AXIsProcessTrusted():
            raise DesktopError(
                "macOS 辅助功能权限未授予：请到 系统设置 → 隐私与安全性 → "
                "辅助功能，勾选运行 agent-stack 的宿主（终端 / Python / "
                "Electron 宿主）后重试；未授权时不会发送任何键鼠事件")

    def _app_pattern(self, app: str) -> str:
        raw = str(app or "").strip()
        name = Path(raw).name
        if name.endswith(".app"):
            name = name[:-4]
        return f"/Applications/{name}.app/Contents/MacOS/"

    def _pid(self, app: str) -> int:
        pattern = self._app_pattern(app)
        try:
            out = subprocess.run(["pgrep", "-f", pattern],
                                 capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise DesktopError(f"查找 App 进程失败：{exc}") from exc
        for line in out.splitlines():
            if line.strip().isdigit():
                return int(line.strip())
        raise DesktopError(f"App 未运行：{app}（先 open -a {app} 或检查名称）")

    def launch(self, app: str, cwd: Path) -> None:
        target = str(app)
        if not target.startswith("/") and not target.endswith(".app"):
            target = f"/Applications/{target}.app"
        args = ["open", "-a", target]
        if cwd and Path(cwd).is_dir():
            args.append(str(cwd))
        try:
            proc = subprocess.run(args, capture_output=True, text=True,
                                  timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DesktopError(f"启动 App 失败：{exc}") from exc
        if proc.returncode != 0:
            raise DesktopError(
                f"启动 App 失败（{target}）："
                f"{(proc.stderr or proc.stdout or '').strip()[:200]}")
        time.sleep(float(self.opts.get("launch_wait_s") or 2.0))

    def _press(self, key: str, flags: int = 0) -> None:
        cf, _app, cg = self._ensure()
        code = _KEYCODES.get(str(key).lower())
        if code is None:
            raise DesktopError(f"不支持的按键：{key!r}")
        for down in (True, False):
            ev = cg.CGEventCreateKeyboardEvent(None, code, down)
            if not ev:
                raise DesktopError("创建键盘事件失败")
            if flags:
                cg.CGEventSetFlags(ev, flags)
            cg.CGEventPost(0, ev)
            cf.CFRelease(ev)
            time.sleep(0.03)

    def press_combo(self, combo: str) -> None:
        """执行如 `cmd+n` / `cmd+shift+o` / `enter` 的组合键。"""
        parts = [p.strip().lower() for p in str(combo or "").split("+")
                 if p.strip()]
        if not parts:
            return
        flags = 0
        key = parts[-1]
        for mod in parts[:-1]:
            flags |= {"cmd": _CMD_FLAG, "command": _CMD_FLAG,
                      "shift": _SHIFT_FLAG, "alt": _ALT_FLAG,
                      "option": _ALT_FLAG, "ctrl": _CTRL_FLAG,
                      "control": _CTRL_FLAG}.get(mod, 0)
        self._press(key, flags)

    def _paste(self, text: str) -> None:
        try:
            subprocess.run(["pbcopy"], input=text.encode("utf-8"),
                           timeout=5, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DesktopError(f"写剪贴板失败：{exc}") from exc
        self.press_combo("cmd+v")

    def prepare(self, app: str, new_chat_keys: str = "") -> list[str]:
        pid = self._pid(app)
        self.launch(app, Path(""))
        if new_chat_keys:
            for combo in str(new_chat_keys).split(","):
                if combo.strip():
                    self.press_combo(combo.strip())
                    time.sleep(0.6)
        return self._scan(pid)["texts"]

    def list_apps(self) -> list[dict]:
        try:
            out = subprocess.run(["ps", "-eo", "pid=,args="],
                                 capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):  # noqa: swallow（列进程失败=空清单，不阻断工具面）
            return []
        rows: list[dict] = []
        seen: set[str] = set()
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            args = parts[1]
            if "/Contents/MacOS/" not in args:
                continue
            if "Helper" in args or "Framework" in args:
                continue
            app_path = args.split("/Contents/MacOS/", 1)[0]
            name = Path(app_path).name
            if name.endswith(".app"):
                name = name[:-4]
            if name in seen:
                continue
            seen.add(name)
            rows.append({"name": name, "pid": int(parts[0]),
                         "path": app_path})
        return rows

    def ui_elements(self, app: str) -> list[dict]:
        pid = self._pid(app)
        return self._scan(pid, want_inputs=True)["elements"]

    def texts(self, app: str) -> list[str]:
        pid = self._pid(app)
        return self._scan(pid)["texts"]

    def set_element_text(self, el, text: str) -> bool:
        """给 AX 元素写文本：AXSetValue 优先，失败聚焦+剪贴板粘贴。"""
        _cf, app_lib, _cg = self._ensure()
        key = self._cfstr("AXValue")
        val = self._cfstr(text)
        try:
            err = app_lib.AXUIElementSetAttributeValue(el, key, val)
        finally:
            _cf.CFRelease(key)
            _cf.CFRelease(val)
        if err == 0:
            time.sleep(0.2)
            return True
        fkey = self._cfstr("AXFocused")
        true_val = ctypes.c_void_p.in_dll(_cf, "kCFBooleanTrue").value
        try:
            app_lib.AXUIElementSetAttributeValue(el, fkey, true_val)
        finally:
            _cf.CFRelease(fkey)
        time.sleep(0.2)
        self._paste(text)
        return True

    def press_element(self, el) -> bool:
        _cf, app_lib, _cg = self._ensure()
        action = self._cfstr("AXPress")
        try:
            err = app_lib.AXUIElementPerformAction(el, action)
        finally:
            _cf.CFRelease(action)
        if err == 0:
            time.sleep(0.2)
            return True
        fkey = self._cfstr("AXFocused")
        true_val = ctypes.c_void_p.in_dll(_cf, "kCFBooleanTrue").value
        try:
            return app_lib.AXUIElementSetAttributeValue(el, fkey,
                                                        true_val) == 0
        finally:
            _cf.CFRelease(fkey)

    def send_prompt(self, app: str, prompt: str, input_hint: str = "") -> None:
        pid = self._pid(app)
        scan = self._scan(pid, want_inputs=True)
        inputs = scan["inputs"]
        if not inputs:
            raise DesktopError(
                f"在 {app} 窗口里找不到可编辑输入框（AXTextArea/AXTextField）；"
                "请确认窗口已打开且 App 暴露辅助功能树")
        chosen = None
        hint = str(input_hint or "").strip().lower()
        if hint:
            for item in inputs:
                hay = (item["placeholder"] + " " + item["value"]).lower()
                if hint in hay:
                    chosen = item
                    break
        if chosen is None:
            textareas = [i for i in inputs if i["role"] == "AXTextArea"]
            chosen = (textareas or inputs)[0]
        self.set_element_text(chosen["el"], prompt)

    def submit(self, submit_key: str = "enter") -> None:
        self.press_combo(submit_key or "enter")

    def wait_reply(self, app: str, prompt: str, timeout_s: float,
                   settle_s: float, poll_s: float,
                   baseline: list[str] | None = None,
                   completion_regex: str = "") -> str:
        pid = self._pid(app)
        base = set(baseline or [])
        prompt_s = str(prompt or "").strip()
        deadline = time.time() + max(1.0, float(timeout_s))
        last_text = ""
        stable_since = time.time()
        import re
        pattern = re.compile(completion_regex) if completion_regex else None
        while time.time() < deadline:
            scan = self._scan(pid)
            fresh = [t for t in scan["texts"]
                     if t not in base and t.strip() != prompt_s
                     and prompt_s not in t]
            joined = "\n".join(fresh).strip()
            if joined and joined != last_text:
                last_text = joined
                stable_since = time.time()
            elif joined and (time.time() - stable_since) >= settle_s:
                return joined
            if joined and pattern is not None and pattern.search(joined):
                return joined
            time.sleep(max(0.05, float(poll_s)))
        if last_text:
            raise DesktopError(
                f"等待回复稳定超时（{timeout_s:.0f}s），已读到部分文本："
                f"{last_text[:200]}")
        raise DesktopError(
            f"等待回复超时（{timeout_s:.0f}s）：窗口内没有出现新回复文本")

    def send_and_wait(self, app: str, prompt: str, *, input_hint: str = "",
                      timeout_s: float = DEFAULT_TIMEOUT_S,
                      settle_s: float = DEFAULT_SETTLE_S,
                      poll_s: float = DEFAULT_POLL_S,
                      submit_key: str = "enter",
                      new_chat_keys: str = "",
                      completion_regex: str = "") -> str:
        baseline = self.prepare(app, new_chat_keys)
        self.send_prompt(app, prompt, input_hint)
        self.submit(submit_key)
        return self.wait_reply(app, prompt, timeout_s, settle_s, poll_s,
                               baseline=baseline,
                               completion_regex=completion_regex)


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
