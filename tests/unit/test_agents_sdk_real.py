#!/usr/bin/env python3
"""真 OpenAI Agents SDK 联调（默认跳过，
`AGENT_STACK_TEST_REAL_AGENTS_SDK=1` 时运行）。

真实证明线批次3（2026-12-30）：此前 Agents SDK driver 只连过
手写假模块。本测试装真包 ``openai-agents``（pyproject
``agents`` extra），经我方 driver + ``base_url`` 配置面真跑
SDK，验证五面兼容矩阵（core/handoff/as_tool/guardrails/
session）与 Chat Completions 请求形状。

上游是**本地假上游**（本文件内标准库 HTTP server，脚本化
回复）：它证明真 SDK 形状与 driver 接线（端点路径、model、
鉴权头、tool call 转移、session 历史回放），**不证明**真
模型质量、真 OpenAI 云端或 magpie 真供给——那些仍未联调。
假上游明示，不冒充真证明。

前置：``pip install 'agent-stack[agents]'``（或
``pip install openai-agents``）。缺包/缺开关 skip 并说明，
不假绿。密钥只用测试占位值经环境变量传入，不进仓库。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

_ENV_FLAG = "AGENT_STACK_TEST_REAL_AGENTS_SDK"
_KEY_ENV = "MTE_TEST_REAL_SDK_KEY"
_FAKE_KEY = "fake-key-local-upstream"
_MODEL = "fake-local-model"


def _sdk_available() -> bool:
    try:
        import agents  # noqa: F401
    except ImportError:
        return False
    return True


class _FakeUpstream:
    """OpenAI 兼容假上游：记录请求，按脚本队列回 chat completion。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # 静默
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(
                    int(self.headers["Content-Length"])))
                outer.requests.append({
                    "path": self.path, "body": body,
                    "authorization":
                        self.headers.get("Authorization", "")})
                msg = outer.script.pop(0) if outer.script else {
                    "role": "assistant", "content": "done"}
                resp = {
                    "id": "chatcmpl-fake-upstream",
                    "object": "chat.completion", "created": 1,
                    "model": body.get("model", _MODEL),
                    "choices": [{
                        "index": 0, "message": msg,
                        "finish_reason": "tool_calls"
                        if msg.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": 11,
                              "completion_tokens": 7,
                              "total_tokens": 18}}
                data = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = (
            f"http://127.0.0.1:{self._server.server_address[1]}/v1")
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _sdk_available(),
    "真 Agents SDK 联调默认跳过（设 "
    "AGENT_STACK_TEST_REAL_AGENTS_SDK=1 且已装 openai-agents）")
class RealAgentsSdkTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in
                       (_KEY_ENV, "OPENAI_API_KEY", "OPENAI_BASE_URL")}
        os.environ[_KEY_ENV] = _FAKE_KEY
        os.environ.pop("OPENAI_BASE_URL", None)
        self.upstream = _FakeUpstream().__enter__()
        self.addCleanup(self.upstream.__exit__)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, opts, prompt="说一句无害的话"):
        from agent_stack.agents.drivers.base import RunRequest
        from agent_stack.agents.drivers.openai_agents import (
            OpenAIAgentsDriver)
        merged = {"model": _MODEL, "base_url": self.upstream.base_url,
                  "api_key_env": _KEY_ENV, **opts}
        return OpenAIAgentsDriver("oa-real", merged).run(RunRequest(
            role="executor", prompt=prompt, cwd=ROOT))

    def test_compatibility_matrix_five_surfaces(self):
        import agents
        from agent_stack.agents.drivers.openai_agents import (
            sdk_compatibility)
        compat = sdk_compatibility(agents)
        self.assertTrue(compat["version"], compat)
        self.assertEqual(compat["missing"], [], compat)
        self.assertEqual(
            set(compat["surfaces"]),
            {"core", "handoff", "as_tool", "guardrails", "session"})

    def test_bare_run_via_base_url(self):
        self.upstream.script.append(
            {"role": "assistant", "content": "hello-from-fake-upstream"})
        r = self._run({})
        self.assertEqual(r.rc, 0, r.error)
        self.assertEqual(r.out, "hello-from-fake-upstream")
        self.assertEqual((r.input_tokens, r.output_tokens), (11, 7))
        self.assertEqual(r.meta.get("base_url"), self.upstream.base_url)
        self.assertEqual(r.meta.get("api_style"), "chat_completions")
        self.assertIs(r.meta.get("tracing_disabled"), True)
        self.assertEqual(r.meta.get("guardrails"), "both")
        self.assertNotIn(_FAKE_KEY, json.dumps(r.meta))
        req = self.upstream.requests[-1]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["body"].get("model"), _MODEL)
        self.assertEqual(req["authorization"], f"Bearer {_FAKE_KEY}")
        contents = [m.get("content")
                    for m in req["body"].get("messages", [])]
        self.assertIn("说一句无害的话", contents)

    def test_handoff_and_as_tool(self):
        # 主 agent 先调 as_tool 问 researcher，再 handoff 给 reviewer
        self.upstream.script.extend([
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_tool", "type": "function", "function": {
                    "name": "ask_researcher",
                    "arguments": json.dumps({"input": "查一下"})}}]},
            {"role": "assistant", "content": "research-answer"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_handoff", "type": "function", "function": {
                    "name": "transfer_to_reviewer",
                    "arguments": "{}"}}]},
            {"role": "assistant", "content": "reviewed-ok"},
        ])
        r = self._run({
            "handoffs": [{"name": "reviewer", "instructions": "复核",
                          "tool_name": "transfer_to_reviewer",
                          "tool_description": "交给复核者",
                          "input_filter": "strip_tools"}],
            "tools": [{"name": "researcher", "instructions": "调研",
                       "tool_name": "ask_researcher",
                       "tool_description": "问调研者"}]})
        self.assertEqual(r.rc, 0, r.error)
        self.assertEqual(r.out, "reviewed-ok")
        self.assertEqual(r.meta.get("final_agent"), "reviewer")
        self.assertEqual(r.meta.get("handoff_events"), [
            {"to": "reviewer", "tool": "transfer_to_reviewer"}])
        # 子 agent 未写 model 回落主模型，不漏 SDK 默认模型名
        models = {q["body"].get("model")
                  for q in self.upstream.requests}
        self.assertEqual(models, {_MODEL})

    def test_session_history_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts = {"session": {"id": "real-slot",
                                "path": str(Path(tmp) / "s.db")}}
            self.upstream.script.append(
                {"role": "assistant", "content": "first-answer"})
            r1 = self._run(opts, prompt="first-question")
            self.assertEqual(r1.rc, 0, r1.error)
            self.assertEqual(r1.session_id, "real-slot")
            self.upstream.script.append(
                {"role": "assistant", "content": "second-answer"})
            r2 = self._run(opts, prompt="second-question")
            self.assertEqual(r2.rc, 0, r2.error)
            self.assertEqual(r2.out, "second-answer")
            messages = self.upstream.requests[-1]["body"]["messages"]
            contents = [m.get("content") for m in messages]
            self.assertIn("first-question", contents)
            self.assertIn("first-answer", contents)
            self.assertIn("second-question", contents)


if __name__ == "__main__":
    unittest.main()
