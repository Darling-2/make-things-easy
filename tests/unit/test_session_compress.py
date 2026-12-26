#!/usr/bin/env python3
"""api 壳会话压缩（`agents/session_compress.py` + `api_agent` 接线）离线测试。

钉住：
  · 默认关（`AGENT_STACK_SESSION_COMPRESS` 未设）→ 行为与 meta 不变；
  · 双阈值：主 50% 先免费修剪旧工具结果，回不到阈值内才调摘要模型；
    85% 卫生线即使冷却中也必须修剪；
  · 摘要预算 clamp(5%, 2000, 10000)；摘要模型窗口 < 主模型 / 窗口过小跳过；
  · 摘要失败/超时/空回复绝不丢消息，冷却 60→300→900 持久化；
  · 压缩后角色合法（无连续同角色）、工具调用与结果成对、尾部保留；
  · token 账本口径不变（摘要用量单列）；
  · 上游报上下文超长（413）→ 强制卫生压缩后同一步重试一次。
"""
from __future__ import annotations

import contextlib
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

from agent_stack.agents import session_compress as SC  # noqa: E402
from agent_stack.agents.drivers.api_agent import ApiAgent  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402


@contextlib.contextmanager
def _env(**values):  # noqa: dup（测试自包含环境夹具，文件可独立直跑）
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


def _big_messages() -> list[dict]:
    """4 条消息、约 3500 token（窗口 4000 的 87%，落在卫生线以上）。"""
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "x" * 4000},
        {"role": "user", "content": "z" * 8000},
        {"role": "user", "content": "last question"},
    ]


class _FakeApi(BaseHTTPRequestHandler):
    state: dict = {"replies": [], "calls": []}

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).state["calls"].append(body)
        messages = body.get("messages") or []
        first = str((messages[0] or {}).get("content") or "") \
            if messages else ""
        if "会话压缩器" in first and type(self).state.get("summary_reply"):
            rep = type(self).state["summary_reply"].pop(0)
        else:
            replies = type(self).state["replies"]
            rep = replies.pop(0) if replies else {"content": "DONE"}
        code = int(rep.get("code") or 200)
        if code >= 400:
            payload = rep.get("payload") or {
                "error": {"message": rep.get("error", "boom")}}
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        payload = {
            "id": "resp-1", "model": body.get("model") or "m",
            "choices": [{"message": rep.get("message") or {
                "content": rep.get("content", "DONE")}}],
            "usage": {"prompt_tokens": int(rep.get("tin") or 3),
                      "completion_tokens": int(rep.get("tout") or 4)},
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _serve():
    server = HTTPServer(("127.0.0.1", 0), _FakeApi)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


class SessionCompressUnitTests(unittest.TestCase):
    def test_default_off_and_budget_clamp(self):
        with _env(AGENT_STACK_SESSION_COMPRESS=None):
            self.assertFalse(SC.enabled())
        self.assertTrue(SC.enabled(True))
        self.assertTrue(SC.enabled(False) is False)
        with _env(AGENT_STACK_SESSION_COMPRESS="on"):
            self.assertTrue(SC.enabled())
        self.assertEqual(SC.summary_budget(131072), 6553)
        self.assertEqual(SC.summary_budget(10000), 2000)
        self.assertEqual(SC.summary_budget(1000000), 10000)

    def test_context_overflow_classification(self):
        self.assertTrue(SC.is_context_overflow(413, "payload too large"))
        self.assertTrue(SC.is_context_overflow(
            400, "maximum context length exceeded"))
        self.assertFalse(SC.is_context_overflow(
            504, "context deadline exceeded"))
        self.assertFalse(SC.is_context_overflow(429, "rate limited"))

    def test_trim_old_tool_results_is_free_and_never_drops_messages(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def summ(_req, _budget):
                calls.append(1)
                return "SHOULD_NOT_BE_CALLED"

            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=summ, state_root=td, now=lambda: 100.0)
            messages = [{"role": "system", "content": "sys"},
                        {"role": "user", "content": "go"}]
            for idx in range(8):
                messages.append({"role": "assistant", "content": f"call {idx}"})
                messages.append({"role": "tool", "tool_call_id": f"c{idx}",
                                 "content": "r" * 1200})
            before = SC.estimate_messages(messages)
            self.assertGreater(before, 2000)
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["action"], "trim")
            self.assertEqual(event["reason"], "below_main")
            self.assertTrue(event["changed"])
            self.assertEqual(len(out), len(messages))
            self.assertEqual(calls, [])
            self.assertEqual(comp.compressions, 0)
            self.assertEqual(comp.trims, 1)
            # 最近 4 条工具结果原文保留，更早的换占位符。
            tool_rows = [m for m in out if m["role"] == "tool"]
            self.assertEqual(tool_rows[0]["content"], SC.TRIM_PLACEHOLDER)
            self.assertEqual(tool_rows[-1]["content"], "r" * 1200)
            self.assertEqual([m["role"] for m in out],
                             [m["role"] for m in messages])

    def test_summarize_composes_legal_roles_and_keeps_tail(self):
        with tempfile.TemporaryDirectory() as td:
            seen = {}

            def summ(request, budget):
                seen["request"] = request
                seen["budget"] = budget
                return "## 目标\n完成 A\n## 下一步\n验证 B"

            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=summ, state_root=td, now=lambda: 100.0,
                protect_tail=2)
            messages = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "old " + "a" * 4000},
                {"role": "assistant", "content": "old answer " + "b" * 4000},
                {"role": "assistant", "content": "tail assistant"},
                {"role": "user", "content": "tail question"},
            ]
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["action"], "summarize")
            self.assertEqual(event["reason"], "ok")
            self.assertEqual(event["head_messages"], 1)
            self.assertEqual(event["tail_messages"], 2)
            self.assertEqual(seen["budget"], 2000)
            self.assertEqual(out[0]["content"], "sys")
            self.assertTrue(out[1]["content"].startswith(SC.SUMMARY_PREFIX))
            self.assertIn("完成 A", out[1]["content"])
            self.assertEqual(out[-1]["content"], "tail question")
            self.assertEqual(out[-2]["content"], "tail assistant")
            # 角色合法：无相邻同角色（tool 除外）。
            for left, right in zip(out, out[1:]):
                if left["role"] != "tool" and right["role"] != "tool":
                    self.assertNotEqual(left["role"], right["role"],
                                        [m["role"] for m in out])
            self.assertEqual(comp.compressions, 1)
            self.assertEqual(comp.stats()["compressions"], 1)
            self.assertEqual(comp.cooldown_until(), 0.0)
            # 摘要输入里带旧段内容，带结构化指令。
            self.assertIn("会话压缩器", seen["request"][0]["content"])
            self.assertIn("old ", seen["request"][1]["content"])

    def test_summary_merges_into_tail_user_to_avoid_consecutive_user(self):
        with tempfile.TemporaryDirectory() as td:
            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: "SUMMARY",
                state_root=td, now=lambda: 1.0, protect_tail=1)
            messages = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "old " + "a" * 9000},
                {"role": "user", "content": "tail user"},
            ]
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["action"], "summarize")
            roles = [m["role"] for m in out]
            self.assertEqual(roles, ["system", "user"])
            self.assertTrue(out[1]["content"].startswith(SC.SUMMARY_PREFIX))
            self.assertIn("tail user", out[1]["content"])

    def test_tool_call_pairing_preserved_when_tail_starts_with_tool(self):
        with tempfile.TemporaryDirectory() as td:
            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: "SUMMARY",
                state_root=td, now=lambda: 1.0, protect_tail=1)
            messages = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "old " + "a" * 9000},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": "c1", "type": "function",
                                 "function": {"name": "read_file",
                                              "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "tail result"},
            ]
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["action"], "summarize")
            self.assertEqual(out[-2]["role"], "assistant")
            self.assertEqual(out[-2]["tool_calls"][0]["id"], "c1")
            self.assertEqual(out[-1]["role"], "tool")
            self.assertEqual(out[-1]["tool_call_id"], "c1")
            self.assertEqual(out[-1]["content"], "tail result")

    def test_failure_keeps_messages_and_persists_cooldown_ladder(self):
        with tempfile.TemporaryDirectory() as td:
            def bad(_request, _budget):
                raise TimeoutError("摘要超时")

            messages = _big_messages()
            now = {"t": 1000.0}
            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=bad, state_root=td, now=lambda: now["t"])
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["reason"], "summary_failed")
            self.assertEqual(event["cooldown_s"], 60)
            self.assertTrue(event["persisted"])
            self.assertEqual(len(out), len(messages))
            state_files = list(Path(td).glob("*.json"))
            self.assertEqual(len(state_files), 1)
            state = json.loads(state_files[0].read_text(encoding="utf-8"))
            self.assertEqual(state["failures"], 1)
            self.assertEqual(state["until"], 1060.0)

            # 冷却期内：新实例（同 key）跳过摘要，不再调模型。
            calls = []
            comp2 = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: calls.append(1) or "S",
                state_root=td, now=lambda: 1010.0)
            out2, event2 = comp2.maybe_compress(messages)
            self.assertEqual(event2["reason"], "cooldown")
            self.assertEqual(calls, [])
            self.assertEqual(len(out2), len(messages))

            # 冷却期满再失败 → 300s；再期满 → 900s；之后保持 900s。
            comp3 = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=bad, state_root=td, now=lambda: 1061.0)
            _out3, event3 = comp3.maybe_compress(messages)
            self.assertEqual(event3["cooldown_s"], 300)
            self.assertEqual(event3["failures"], 2)
            comp4 = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=bad, state_root=td, now=lambda: 1362.0)
            _out4, event4 = comp4.maybe_compress(messages)
            self.assertEqual(event4["cooldown_s"], 900)
            comp5 = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=bad, state_root=td, now=lambda: 2263.0)
            _out5, event5 = comp5.maybe_compress(messages)
            self.assertEqual(event5["cooldown_s"], 900)

            # 成功后失败计数清零。
            comp6 = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: "OK",
                state_root=td, now=lambda: 3200.0)
            out6, event6 = comp6.maybe_compress(messages)
            self.assertEqual(event6["action"], "summarize")
            self.assertEqual(comp6.cooldown_until(), 0.0)
            self.assertLess(len(out6), len(messages))

    def test_empty_summary_is_failure_and_never_drops_messages(self):
        with tempfile.TemporaryDirectory() as td:
            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: "   ",
                state_root=td, now=lambda: 5.0)
            messages = _big_messages()
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["reason"], "summary_empty")
            self.assertEqual(len(out), len(messages))
            self.assertEqual(comp.failures, 1)

    def test_window_too_small_and_summary_window_smaller(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []
            small = SC.SessionCompressor(
                endpoint="http://x", model="m", window=2000,
                summarizer=lambda _r, _b: calls.append(1) or "S",
                state_root=td, now=lambda: 1.0)
            messages = _big_messages()
            out, event = small.maybe_compress(messages)
            self.assertEqual(event["reason"], "window_too_small")
            self.assertEqual(calls, [])
            self.assertEqual(len(out), len(messages))
            narrow = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: calls.append(1) or "S",
                summary_window=2000, state_root=td, now=lambda: 1.0)
            out2, event2 = narrow.maybe_compress(messages)
            self.assertEqual(event2["reason"],
                             "summary_model_window_too_small")
            self.assertEqual(calls, [])
            self.assertEqual(len(out2), len(messages))

    def test_hygiene_trims_even_in_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            messages = [{"role": "system", "content": "sys"},
                        {"role": "user", "content": "go"}]
            for idx in range(8):
                messages.append({"role": "assistant", "content": f"call {idx}"})
                size = 7000 if idx >= 6 else 1200
                messages.append({"role": "tool", "tool_call_id": f"c{idx}",
                                 "content": "r" * size})
            self.assertGreaterEqual(
                SC.estimate_messages(messages) / 4000, SC.HYGIENE_THRESHOLD)
            # 预置冷却状态（同一 key）。
            bad = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: (_ for _ in ()).throw(
                    RuntimeError("down")),
                state_root=td, now=lambda: 100.0, protect_tail=1)
            _o, first = bad.maybe_compress(messages, force_hygiene=True)
            self.assertEqual(first["reason"], "summary_failed")
            calls = []
            comp = SC.SessionCompressor(
                endpoint="http://x", model="m", window=4000,
                summarizer=lambda _r, _b: calls.append(1) or "S",
                state_root=td, now=lambda: 110.0)
            out, event = comp.maybe_compress(messages)
            self.assertEqual(event["reason"], "cooldown")
            self.assertEqual(event["action"], "trim")
            self.assertTrue(event["changed"])
            self.assertEqual(calls, [])
            self.assertEqual(len(out), len(messages))
            self.assertEqual(comp.trims, 1)


class ApiAgentCompressIntegrationTests(unittest.TestCase):
    def _agent(self, port: int, **extra) -> ApiAgent:
        opts = {"endpoint": f"http://127.0.0.1:{port}/v1", "model": "m",
                "tools": "files", "max_steps": 3, "timeout_s": 10,
                "context_window": 4000}
        opts.update(extra)
        return ApiAgent("api", opts)

    def test_off_by_default_meta_unchanged(self):
        server, port = _serve()
        try:
            _FakeApi.state = {"replies": [{"content": "DONE single"}],
                              "calls": []}
            with tempfile.TemporaryDirectory() as td:
                with _env(AGENT_STACK_SESSION_COMPRESS=None,
                          AGENT_STACK_SESSION_COMPRESS_STATE_DIR=None):
                    agent = self._agent(port)
                    res = agent.run(RunRequest(role="executor", prompt="hi",
                                               cwd=Path(td)))
            self.assertEqual(res.rc, 0, res.error)
            self.assertEqual(res.out, "DONE single")
            self.assertNotIn("session_compress", res.meta)
            self.assertEqual(len(_FakeApi.state["calls"]), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_on_compresses_between_tool_steps_and_accounts_tokens_separately(self):
        server, port = _serve()
        try:
            with tempfile.TemporaryDirectory() as td:
                cwd = Path(td) / "work"
                cwd.mkdir()
                for idx in range(120):
                    (cwd / (f"file_{idx:03d}_" + "n" * 40)).write_text(
                        "x", encoding="utf-8")
                state_dir = Path(td) / "state"
                tool_reply = {"message": {
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "list_dir",
                                     "arguments": "{\"path\": \".\"}"}}]}}
                _FakeApi.state = {
                    "replies": [tool_reply, {"content": "DONE compressed"}],
                    "summary_reply": [{"content": "## 摘要\n已列目录",
                                       "tin": 11, "tout": 7}],
                    "calls": [],
                }
                with _env(AGENT_STACK_SESSION_COMPRESS="on",
                          AGENT_STACK_SESSION_COMPRESS_STATE_DIR=str(state_dir)):
                    agent = self._agent(port)
                    res = agent.run(RunRequest(
                        role="executor", prompt="任务 " * 400, cwd=cwd))
                self.assertEqual(res.rc, 0, res.error)
                self.assertEqual(res.out, "DONE compressed")
                stats = res.meta.get("session_compress") or {}
                self.assertEqual(stats.get("compressions"), 1)
                self.assertEqual(stats.get("summary_input_tokens"), 11)
                self.assertEqual(stats.get("summary_output_tokens"), 7)
                # 主调用 2 次 × usage(3,4)；摘要用量不混进主账本。
                self.assertEqual(res.input_tokens, 6)
                self.assertEqual(res.output_tokens, 8)
                calls = _FakeApi.state["calls"]
                self.assertEqual(len(calls), 3)
                summary_call = calls[1]
                self.assertIn("会话压缩器",
                              summary_call["messages"][0]["content"])
                self.assertEqual(summary_call["max_tokens"], 2000)
                self.assertNotIn("tools", summary_call)
                joined = json.dumps(res.conversation, ensure_ascii=False)
                self.assertIn("[会话压缩摘要]", joined)
                self.assertIn("已列目录", joined)
                self.assertTrue(list(state_dir.glob("*.json")))
        finally:
            server.shutdown()
            server.server_close()

    def test_context_overflow_forces_hygiene_compress_and_retries_once(self):
        server, port = _serve()
        try:
            with tempfile.TemporaryDirectory() as td:
                cwd = Path(td) / "work"
                cwd.mkdir()
                (cwd / "a.txt").write_text("hello", encoding="utf-8")
                state_dir = Path(td) / "state"
                tool_reply = {"message": {
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "list_dir",
                                     "arguments": "{\"path\": \".\"}"}}]}}
                _FakeApi.state = {
                    "replies": [
                        tool_reply,
                        {"code": 413, "payload": {
                            "error": {"message": "context_length_exceeded"}}},
                        {"content": "DONE after compress"},
                    ],
                    "summary_reply": [{"content": "## 摘要\n目录已看"}],
                    "calls": [],
                }
                with _env(AGENT_STACK_SESSION_COMPRESS="on",
                          AGENT_STACK_SESSION_COMPRESS_STATE_DIR=str(state_dir)):
                    agent = self._agent(port)
                    res = agent.run(RunRequest(role="executor", prompt="hi",
                                               cwd=cwd))
                self.assertEqual(res.rc, 0, res.error)
                self.assertEqual(res.out, "DONE after compress")
                stats = res.meta.get("session_compress") or {}
                self.assertEqual(stats.get("compressions"), 1)
                self.assertEqual(len(_FakeApi.state["calls"]), 4)
                self.assertTrue(
                    res.conversation[0]["content"].startswith(
                        SC.SUMMARY_PREFIX))
        finally:
            server.shutdown()
            server.server_close()

    def test_context_overflow_with_failed_summary_returns_error_without_dropping(self):
        server, port = _serve()
        try:
            with tempfile.TemporaryDirectory() as td:
                cwd = Path(td) / "work"
                cwd.mkdir()
                (cwd / "a.txt").write_text("hello", encoding="utf-8")
                state_dir = Path(td) / "state"
                tool_reply = {"message": {
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "list_dir",
                                     "arguments": "{\"path\": \".\"}"}}]}}
                _FakeApi.state = {
                    "replies": [
                        tool_reply,
                        {"code": 413, "payload": {
                            "error": {"message": "context_length_exceeded"}}},
                    ],
                    "summary_reply": [{"code": 500,
                                       "payload": {"error": "summary down"}}],
                    "calls": [],
                }
                with _env(AGENT_STACK_SESSION_COMPRESS="on",
                          AGENT_STACK_SESSION_COMPRESS_STATE_DIR=str(state_dir)):
                    agent = self._agent(port)
                    res = agent.run(RunRequest(role="executor", prompt="hi",
                                               cwd=cwd))
                self.assertNotEqual(res.rc, 0)
                self.assertEqual(len(res.conversation), 3)
                stats = res.meta.get("session_compress") or {}
                self.assertEqual(stats.get("failures"), 1)
                self.assertEqual(stats.get("compressions"), 0)
                self.assertTrue(list(state_dir.glob("*.json")))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
