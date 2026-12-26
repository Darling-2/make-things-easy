#!/usr/bin/env python3
"""desktop 驱动（项目自己的桌面 GUI agent 壳）离线测试。

钉住：
  · 像人一样交给桌面 App：检查后端 → 发送提示词/等待回复 → 返回回复文本；
  · 项目自己算文件改动：运行前后工作区 sha256 快照对比（新增/修改/删除）；
  · 失败如实 rc=1（权限未授予/后端异常/空回复），不伪装成功；
  · backend=command 外部 GUI 桥（stdin JSON → stdout output）可用；
  · MacBackend 权限检查 fail-closed 给明确指引（未授权不发送键鼠）；
  · drivers.build_named 支持 desktop/gui/computer_use，缺 app fail-closed。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents.drivers import desktop as DESK  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402


class _FakeGui:
    def __init__(self, *, reply="DONE", touch=None, error=None):
        self.reply = reply
        self.touch = touch
        self.error = error
        self.calls: list[dict] = []

    def check(self):
        self.calls.append({"step": "check"})

    def send_and_wait(self, app, prompt, **kw):
        self.calls.append({"step": "send", "app": app, "prompt": prompt,
                           **kw})
        if self.touch:
            self.touch(Path(kw.get("cwd") or "."))
        if self.error:
            raise DESK.DesktopError(self.error)
        return self.reply


class DesktopDriverTests(unittest.TestCase):
    def test_send_reply_and_files_changed_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "README.txt").write_text("old\n", encoding="utf-8")
            (root / "gone.txt").write_text("bye\n", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "HEAD").write_text("x", encoding="utf-8")

            def touch(cwd: Path):
                (cwd / "gui_probe.txt").write_text(
                    "GUI-OK\n", encoding="utf-8")
                (cwd / "README.txt").write_text("new\n", encoding="utf-8")
                (cwd / "gone.txt").unlink()

            fake = _FakeGui(reply="回复完成 DONE", touch=touch)
            drv = DESK.DesktopDriver("doubao-gui", {
                "type": "desktop", "app": "Doubao", "_gui_backend": fake,
                "model": "cheap"})
            res = drv.run(RunRequest(role="executor", prompt="干活",
                                     cwd=root, timeout=30))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(res.out, "回复完成 DONE")
            self.assertEqual(res.model, "cheap")
            changed = res.meta["desktop"]["files_changed"]
            self.assertEqual(changed["added"], ["gui_probe.txt"])
            self.assertEqual(changed["modified"], ["README.txt"])
            self.assertEqual(changed["deleted"], ["gone.txt"])
            self.assertEqual(changed["count"], 3)
            # .git 不进快照
            self.assertNotIn(".git/HEAD", changed["added"])
            sent = next(c for c in fake.calls if c["step"] == "send")
            self.assertEqual(sent["app"], "Doubao")
            self.assertEqual(sent["prompt"], "干活")

    def test_failure_is_rc1_and_still_reports_file_changes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def touch(cwd: Path):
                (cwd / "partial.txt").write_text("x", encoding="utf-8")

            fake = _FakeGui(touch=touch,
                            error="macOS 辅助功能权限未授予：请到系统设置")
            drv = DESK.DesktopDriver("minimax-gui", {
                "type": "desktop", "app": "MiniMax Code",
                "_gui_backend": fake})
            res = drv.run(RunRequest(role="executor", prompt="hi", cwd=root))
            self.assertEqual(res.rc, 1)
            self.assertIn("辅助功能权限未授予", res.error)
            changed = res.meta["desktop"]["files_changed"]
            self.assertEqual(changed["added"], ["partial.txt"])

    def test_empty_reply_is_failure(self):
        with tempfile.TemporaryDirectory() as td:
            fake = _FakeGui(reply="   ")
            drv = DESK.DesktopDriver("x", {"type": "desktop", "app": "Doubao",
                                           "_gui_backend": fake})
            res = drv.run(RunRequest(role="executor", prompt="hi",
                                     cwd=Path(td)))
            self.assertEqual(res.rc, 1)
            self.assertIn("没有返回可见回复文本", res.error)

    def test_command_backend_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "bridge.py"
            script.write_text(
                "import json, sys\n"
                "req = json.load(sys.stdin)\n"
                "open(req['cwd'] + '/bridge_edit.txt', 'w').write('ok')\n"
                "print(json.dumps({'output': 'BRIDGE:' + req['prompt']}))\n",
                encoding="utf-8")
            drv = DESK.DesktopDriver("gui-bridge", {
                "type": "desktop", "app": "AnyApp",
                "backend": "command",
                "command": [sys.executable, str(script)],
                "timeout_s": 20})
            res = drv.run(RunRequest(role="executor", prompt="你好",
                                     cwd=root))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(res.out, "BRIDGE:你好")
            changed = res.meta["desktop"]["files_changed"]
            self.assertEqual(changed["added"], ["bridge_edit.txt"])

    def test_mac_backend_permission_fail_closed(self):
        backend = DESK.MacBackend()
        if sys.platform == "darwin":
            trusted = DESK.ctypes.CDLL(
                "/System/Library/Frameworks/ApplicationServices.framework/"
                "ApplicationServices").AXIsProcessTrusted()
            if not trusted:
                with self.assertRaises(DESK.DesktopError) as ctx:
                    backend.check()
                self.assertIn("辅助功能", str(ctx.exception))
            self.assertEqual(
                backend._app_pattern("MiniMax Code"),
                "/Applications/MiniMax Code.app/Contents/MacOS/")
        else:
            with self.assertRaises(DESK.DesktopError) as ctx:
                backend.check()
            self.assertIn("macOS", str(ctx.exception))

    def test_registry_and_missing_app(self):
        drv = DRIVERS.build_named(
            "doubao-gui", {"type": "desktop", "app": "Doubao"})
        self.assertIsInstance(drv, DESK.DesktopDriver)
        drv2 = DRIVERS.build_named(
            "gui", {"type": "gui", "app": "MiniMax Code"})
        self.assertIsInstance(drv2, DESK.DesktopDriver)
        with self.assertRaises(ValueError):
            DRIVERS.build_named("bad", {"type": "desktop"})

    def test_snapshot_skips_symlink_and_large(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.txt").write_text("a", encoding="utf-8")
            (root / "big.bin").write_bytes(
                b"x" * (DESK._MAX_SNAPSHOT_BYTES + 1))
            target = root.parent / "outside_probe.txt"
            target.write_text("o", encoding="utf-8")
            (root / "link.txt").symlink_to(target)
            snap = DESK._snapshot(root)
            self.assertIn("a.txt", snap)
            self.assertNotIn("big.bin", snap)
            self.assertNotIn("link.txt", snap)
            target.unlink()


class _FakeToolBackend:
    """给 ComputerUseTools / ApiAgent 的假桌面后端（离线）。"""

    def __init__(self, *, error=None):
        self.error = error
        self.actions: list[tuple] = []
        self.elements = [
            {"el": "el_input", "role": "AXTextArea", "title": "",
             "value": "", "placeholder": "输入消息", "enabled": True,
             "focused": False},
            {"el": "el_send", "role": "AXButton", "title": "发送",
             "value": "", "placeholder": "", "enabled": True,
             "focused": False},
        ]

    def check(self):
        self.actions.append(("check",))
        if self.error:
            raise DESK.DesktopError(self.error)

    def list_apps(self):
        return [{"name": "MiniMax Code", "pid": 123,
                 "path": "/Applications/MiniMax Code.app"}]

    def launch(self, app, cwd):
        self.actions.append(("launch", app, str(cwd)))

    def ui_elements(self, app):
        self.actions.append(("ui", app))
        return list(self.elements)

    def press_element(self, el):
        self.actions.append(("click", el))
        return True

    def set_element_text(self, el, text):
        self.actions.append(("type", el, text))
        return True

    def press_combo(self, key):
        self.actions.append(("key", key))

    def texts(self, app):
        self.actions.append(("texts", app))
        return ["助手回复 DONE"]


class _FakeModel(BaseHTTPRequestHandler):
    state: dict = {"replies": [], "calls": []}

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).state["calls"].append(body)
        rep = type(self).state["replies"].pop(0)
        payload = {
            "id": "r", "model": "m",
            "choices": [{"message": rep}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ComputerUseAgentTests(unittest.TestCase):
    def test_tools_ui_refs_actions_and_file_diff(self):
        from agent_stack.agents import computer_use as CU
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.txt").write_text("1", encoding="utf-8")
            backend = _FakeToolBackend()
            tools = CU.ComputerUseTools(backend=backend)
            self.assertEqual(len(tools.schemas()), len(CU.TOOL_NAMES))
            self.assertIn("MiniMax Code", tools.call("desktop_apps", {}))
            ui = tools.call("desktop_ui", {"app": "MiniMax Code"})
            self.assertIn("[1] AXTextArea", ui)
            self.assertIn("placeholder='输入消息'", ui)
            self.assertIn("OK: 已点击", tools.call(
                "desktop_click", {"app": "MiniMax Code", "ref": 2}))
            self.assertIn("OK: 已写入", tools.call(
                "desktop_type", {"app": "MiniMax Code", "ref": 1,
                                 "text": "只回复 DONE"}))
            self.assertIn("OK: 已发送按键", tools.call(
                "desktop_key", {"app": "MiniMax Code", "key": "enter"}))
            self.assertIn("助手回复 DONE", tools.call(
                "desktop_texts", {"app": "MiniMax Code"}))
            self.assertIn("快照", tools.call(
                "desktop_snapshot", {"path": str(root)}, cwd=str(root)))
            (root / "new.txt").write_text("2", encoding="utf-8")
            (root / "a.txt").write_text("changed", encoding="utf-8")
            diff = json.loads(tools.call(
                "desktop_diff", {"path": str(root)}, cwd=str(root)))
            self.assertEqual(diff["added"], ["new.txt"])
            self.assertEqual(diff["modified"], ["a.txt"])
            self.assertIn(("type", "el_input", "只回复 DONE"),
                          backend.actions)
            self.assertIn(("key", "enter"), backend.actions)

    def test_permission_error_returned_as_tool_error(self):
        from agent_stack.agents import computer_use as CU
        tools = CU.ComputerUseTools(
            backend=_FakeToolBackend(error="辅助功能权限未授予"))
        out = tools.call("desktop_ui", {"app": "Doubao"})
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("辅助功能权限未授予", out)

    def test_api_agent_loop_uses_desktop_tools(self):
        from agent_stack.agents.drivers.api_agent import ApiAgent
        from agent_stack.agents.drivers.base import RunRequest
        server = HTTPServer(("127.0.0.1", 0), _FakeModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            _FakeModel.state = {
                "replies": [
                    {"role": "assistant", "content": None,
                     "tool_calls": [{
                         "id": "c1", "type": "function",
                         "function": {"name": "desktop_ui",
                                      "arguments": "{\"app\":\"MiniMax Code\"}"}}]},
                    {"role": "assistant", "content": None,
                     "tool_calls": [{
                         "id": "c2", "type": "function",
                         "function": {"name": "desktop_type",
                                      "arguments": json.dumps({
                                          "app": "MiniMax Code", "ref": 1,
                                          "text": "只回复 DONE"},
                                          ensure_ascii=False)}}]},
                    {"role": "assistant", "content": None,
                     "tool_calls": [{
                         "id": "c3", "type": "function",
                         "function": {"name": "desktop_key",
                                      "arguments": "{\"app\":\"MiniMax Code\",\"key\":\"enter\"}"}}]},
                    {"role": "assistant", "content": "DONE"}],
                "calls": []}
            backend = _FakeToolBackend()
            with tempfile.TemporaryDirectory() as td:
                agent = ApiAgent("agent", {
                    "mode": "openai",
                    "endpoint": f"http://127.0.0.1:{port}/v1",
                    "model": "m", "tools": "none",
                    "computer_use": True, "max_steps": 6,
                    "timeout_s": 10, "_gui_backend": backend})
                res = agent.run(RunRequest(role="executor", prompt="用桌面 App",
                                           cwd=Path(td)))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(res.out, "DONE")
            kinds = [a[0] for a in backend.actions]
            self.assertIn("ui", kinds)
            self.assertIn("type", kinds)
            self.assertIn("key", kinds)
            # 模型确实收到工具结果（messages 里有 role=tool 回填）
            last_msgs = _FakeModel.state["calls"][-1]["messages"]
            tool_msgs = [m for m in last_msgs if m.get("role") == "tool"]
            self.assertEqual(len(tool_msgs), 3)
            self.assertIn("AXTextArea", tool_msgs[0]["content"])
            self.assertIn("OK: 已写入", tool_msgs[1]["content"])
            # 发给模型的 tools schema 含 desktop_* 工具
            names = [t["function"]["name"]
                     for t in _FakeModel.state["calls"][0].get("tools", [])]
            self.assertIn("desktop_ui", names)
            self.assertIn("desktop_type", names)
        finally:
            server.shutdown()
            server.server_close()

    def test_computer_use_disabled_is_rejected(self):
        from agent_stack.agents.drivers.api_agent import ApiAgent
        agent = ApiAgent("agent", {"mode": "openai", "endpoint": "http://x",
                                   "model": "m", "tools": "none"})
        self.assertEqual(agent._allowed_tools(), set())
        self.assertIn("未开启", agent._tool(None, "desktop_ui", {}))


if __name__ == "__main__":
    unittest.main()
