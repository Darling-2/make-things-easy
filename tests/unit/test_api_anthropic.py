#!/usr/bin/env python3
"""api 壳 Anthropic Messages 协议（`mode: "anthropic"`）与厂商壳预设测试。

钉住：
  · endpoint 基址/`chat/completions` 自动改写为 `/messages`；鉴权走 `x-api-key`
    （不是 Bearer），带 `anthropic-version`；
  · system 消息提到顶层 `system`；OpenAI 形状工具调用/结果与 Anthropic
    `tool_use`/`tool_result` 双向转换，上层工具循环无感；
  · usage `input_tokens/output_tokens` 正确入账；`max_tokens` 截断与空回复
    如实报错（TRUNCATED/EMPTY），不伪装成功；
  · 真 MiniMax Code 配置（最便宜 Flash 模型）可选真机冒烟：默认跳过，
    仅 `AGENT_STACK_TEST_REAL_MINIMAX=1` 时用本机 `~/.minimax/config.yaml`
    的 provider 端点/模型（密钥取真实 `MINIMAX_API_KEY`，占位 key 自动 skip）
    走一遍本壳（不打印密钥）；
  · 真 Doubao/Ark 可选冒烟：`AGENT_STACK_TEST_REAL_DOUBAO=1` + `ARK_API_KEY`
    + `DOUBAO_MODEL` 才跑（OpenAI 兼容模式）。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers.api_agent import ApiAgent  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402


@contextlib.contextmanager
def _env(**values):
    old = {k: os.environ.get(k) for k in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _FakeAnthropic(BaseHTTPRequestHandler):
    state: dict = {"replies": [], "calls": []}

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).state["calls"].append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body})
        replies = type(self).state["replies"]
        rep = replies.pop(0) if replies else {"content": [
            {"type": "text", "text": "OK"}]}
        status = int(rep.get("status") or 200)
        payload = rep.get("payload") or rep
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _serve():
    server = HTTPServer(("127.0.0.1", 0), _FakeAnthropic)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _text_reply(text: str, tin: int = 12, tout: int = 5,
                stop: str = "end_turn") -> dict:
    return {"id": "msg_1", "type": "message", "role": "assistant",
            "model": "MiniMax-M3.1-Flash",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop,
            "usage": {"input_tokens": tin, "output_tokens": tout}}


def _minimax_config() -> dict:
    """从本机 MiniMax Code 的 config.yaml 读 provider 端点/密钥/默认模型。"""
    path = Path.home() / ".minimax" / "config.yaml"
    if not path.is_file():
        return {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    base_url = api_key = ""
    default_model = ""
    in_provider = False
    in_minimax = False
    in_options = False
    for line in lines:
        if line.startswith("defaultModel:"):
            default_model = line.split(":", 1)[1].strip().strip("'\"")
            continue
        if line.startswith("provider:"):
            in_provider = True
            continue
        if in_provider and line and not line[0].isspace():
            in_provider = False
        if not in_provider:
            continue
        if re.match(r"^\s{2}minimax:\s*$", line):
            in_minimax = True
            continue
        if in_minimax and re.match(r"^\s{2}\S", line) \
                and not line.strip().startswith("minimax:"):
            in_minimax = False
        if in_minimax and re.match(r"^\s{4}options:\s*$", line):
            in_options = True
            continue
        if in_minimax and in_options:
            match = re.match(r"^\s{6}(baseURL|apiKey):\s*(.+)$", line)
            if match:
                value = match.group(2).strip().strip("'\"")
                if match.group(1) == "baseURL":
                    base_url = value
                else:
                    api_key = value
    model = default_model.split("/", 1)[1] if "/" in default_model \
        else default_model
    if not model or "flash" not in model.lower():
        model = "MiniMax-M3.1-Flash"
    return {"base_url": base_url, "api_key": api_key, "model": model}


class AnthropicProtocolTests(unittest.TestCase):
    def test_text_shape_auth_system_and_usage(self):
        server, port = _serve()
        try:
            _FakeAnthropic.state = {
                "replies": [_text_reply("HELLO-ANTHROPIC", 21, 7)],
                "calls": []}
            with tempfile.TemporaryDirectory() as td, _env(
                    TEST_ANTHROPIC_KEY="sk-test-anthropic"):
                agent = ApiAgent("anth", {
                    "mode": "anthropic",
                    "endpoint": f"http://127.0.0.1:{port}/v1",
                    "model": "MiniMax-M3.1-Flash",
                    "api_key_env": "TEST_ANTHROPIC_KEY",
                    "system_prompt": "你是测试助手",
                    "temperature": 0.2,
                    "max_tokens": 321,
                    "tools": "none", "timeout_s": 10})
                res = agent.run(RunRequest(role="executor", prompt="你好",
                                           cwd=Path(td)))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(res.out, "HELLO-ANTHROPIC")
            self.assertEqual(res.input_tokens, 21)
            self.assertEqual(res.output_tokens, 7)
            call = _FakeAnthropic.state["calls"][0]
            self.assertEqual(call["path"], "/v1/messages")
            self.assertEqual(call["headers"].get("x-api-key"),
                             "sk-test-anthropic")
            self.assertNotIn("authorization", call["headers"])
            self.assertEqual(call["headers"].get("anthropic-version"),
                             "2023-06-01")
            body = call["body"]
            self.assertEqual(body["model"], "MiniMax-M3.1-Flash")
            self.assertEqual(body["max_tokens"], 321)
            self.assertEqual(body["system"], "你是测试助手")
            self.assertEqual(body["messages"],
                             [{"role": "user", "content": "你好"}])
            self.assertAlmostEqual(body["temperature"], 0.2)
        finally:
            server.shutdown()
            server.server_close()

    def test_endpoint_rewrite_from_chat_completions(self):
        server, port = _serve()
        try:
            _FakeAnthropic.state = {"replies": [_text_reply("OK")],
                                    "calls": []}
            with tempfile.TemporaryDirectory() as td:
                agent = ApiAgent("anth", {
                    "mode": "anthropic",
                    "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                    "model": "m", "tools": "none", "timeout_s": 10})
                res = agent.run(RunRequest(role="executor", prompt="hi",
                                           cwd=Path(td)))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(_FakeAnthropic.state["calls"][0]["path"],
                             "/v1/messages")
        finally:
            server.shutdown()
            server.server_close()

    def test_tool_loop_translates_tool_use_and_tool_result(self):
        server, port = _serve()
        try:
            with tempfile.TemporaryDirectory() as td:
                (Path(td) / "a.txt").write_text("hi", encoding="utf-8")
                _FakeAnthropic.state = {
                    "replies": [
                        {"id": "msg_t", "type": "message",
                         "role": "assistant", "model": "m",
                         "content": [{"type": "tool_use", "id": "toolu_1",
                                      "name": "list_dir",
                                      "input": {"path": "."}}],
                         "stop_reason": "tool_use",
                         "usage": {"input_tokens": 10, "output_tokens": 4}},
                        _text_reply("FINAL-DONE", 15, 6)],
                    "calls": []}
                agent = ApiAgent("anth", {
                    "mode": "anthropic",
                    "endpoint": f"http://127.0.0.1:{port}/v1",
                    "model": "m", "tools": "files", "max_steps": 4,
                    "timeout_s": 10})
                res = agent.run(RunRequest(role="executor", prompt="列目录",
                                           cwd=Path(td)))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(res.out, "FINAL-DONE")
            calls = _FakeAnthropic.state["calls"]
            self.assertEqual(len(calls), 2)
            first = calls[0]["body"]
            names = [t.get("name") for t in first["tools"]]
            self.assertIn("list_dir", names)
            self.assertTrue(all("input_schema" in t for t in first["tools"]))
            second = calls[1]["body"]
            roles = [m["role"] for m in second["messages"]]
            self.assertEqual(roles, ["user", "assistant", "user"])
            assistant_blocks = second["messages"][1]["content"]
            self.assertTrue(any(b.get("type") == "tool_use"
                                and b.get("id") == "toolu_1"
                                for b in assistant_blocks))
            result_blocks = second["messages"][2]["content"]
            self.assertEqual(result_blocks[0]["type"], "tool_result")
            self.assertEqual(result_blocks[0]["tool_use_id"], "toolu_1")
            self.assertIn("a.txt", result_blocks[0]["content"])
            self.assertEqual(res.input_tokens, 25)
            self.assertEqual(res.output_tokens, 10)
        finally:
            server.shutdown()
            server.server_close()

    def test_truncated_and_empty_are_errors(self):
        server, port = _serve()
        try:
            with tempfile.TemporaryDirectory() as td:
                empty = {"id": "msg_e", "type": "message", "content": [],
                         "stop_reason": "end_turn",
                         "usage": {"input_tokens": 1, "output_tokens": 0}}
                _FakeAnthropic.state = {
                    "replies": [
                        _text_reply("半截", stop="max_tokens"),
                        _text_reply("半截", stop="max_tokens"),
                        _text_reply("半截", stop="max_tokens"),
                        empty, empty, empty],
                    "calls": []}
                agent = ApiAgent("anth", {
                    "mode": "anthropic",
                    "endpoint": f"http://127.0.0.1:{port}/v1",
                    "model": "m", "tools": "none", "timeout_s": 10})
                r1 = agent.run(RunRequest(role="executor", prompt="hi",
                                          cwd=Path(td)))
                r2 = agent.run(RunRequest(role="executor", prompt="hi",
                                          cwd=Path(td)))
            self.assertNotEqual(r1.rc, 0)
            self.assertIn("TRUNCATED", r1.error)
            self.assertNotEqual(r2.rc, 0)
            self.assertIn("EMPTY", r2.error)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_error_surfaces(self):
        server, port = _serve()
        try:
            _FakeAnthropic.state = {
                "replies": [{"status": 401, "payload": {
                    "type": "error", "error": {
                        "type": "authentication_error",
                        "message": "invalid x-api-key"}}}],
                "calls": []}
            with tempfile.TemporaryDirectory() as td:
                agent = ApiAgent("anth", {
                    "mode": "anthropic",
                    "endpoint": f"http://127.0.0.1:{port}/v1",
                    "model": "m", "tools": "none", "timeout_s": 10})
                res = agent.run(RunRequest(role="executor", prompt="hi",
                                           cwd=Path(td)))
            self.assertNotEqual(res.rc, 0)
            self.assertIn("401", res.error)
        finally:
            server.shutdown()
            server.server_close()


class RealVendorShellTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("AGENT_STACK_TEST_REAL_MINIMAX") == "1",
        "真 MiniMax 冒烟默认跳过（设 AGENT_STACK_TEST_REAL_MINIMAX=1）")
    def test_real_minimax_flash_via_shell(self):
        cfg = _minimax_config()
        env_key = (os.environ.get("MINIMAX_API_KEY") or "").strip()
        key = env_key or str(cfg.get("api_key") or "").strip()
        if not cfg.get("base_url") or not key or key in ("sk-xxx", "sk-x") \
                or len(key) < 16:
            self.skipTest(
                "MiniMax Code 本机 config.yaml 的 apiKey 是 host-managed 占位"
                "（需在 App 内运行，或提供真实 MINIMAX_API_KEY 再测）")
        with tempfile.TemporaryDirectory() as td, _env(
                MINIMAX_REAL_KEY=key):
            agent = ApiAgent("minimax", {
                "mode": "anthropic",
                "endpoint": cfg["base_url"],
                "model": cfg["model"],
                "api_key_env": "MINIMAX_REAL_KEY",
                "tools": "none", "max_tokens": 1024, "timeout_s": 120})
            res = agent.run(RunRequest(
                role="executor", prompt="只回复两个大写字母 OK，不要解释。",
                cwd=Path(td)))
        self.assertEqual(res.rc, 0, res.error)
        self.assertIn("OK", res.out.upper())
        self.assertGreater(res.input_tokens + res.output_tokens, 0)

    @unittest.skipUnless(
        os.environ.get("AGENT_STACK_TEST_REAL_DOUBAO") == "1"
        and os.environ.get("ARK_API_KEY") and os.environ.get("DOUBAO_MODEL"),
        "真 Doubao/Ark 冒烟默认跳过（设 AGENT_STACK_TEST_REAL_DOUBAO=1 + "
        "ARK_API_KEY + DOUBAO_MODEL）")
    def test_real_doubao_ark_openai_mode_via_shell(self):
        with tempfile.TemporaryDirectory() as td:
            agent = ApiAgent("doubao", {
                "mode": "openai",
                "endpoint": os.environ.get(
                    "DOUBAO_ENDPOINT",
                    "https://ark.cn-beijing.volces.com/api/v3/chat/completions"),
                "model": os.environ["DOUBAO_MODEL"],
                "api_key_env": "ARK_API_KEY",
                "tools": "none", "max_tokens": 128, "timeout_s": 120})
            res = agent.run(RunRequest(
                role="executor", prompt="只回复两个大写字母 OK，不要解释。",
                cwd=Path(td)))
        self.assertEqual(res.rc, 0, res.error)
        self.assertIn("OK", res.out.upper())


if __name__ == "__main__":
    unittest.main()
