#!/usr/bin/env python3
"""真实证明线批次2：A2A v1 三处断裂修复的真 HTTP loopback 回归。

审计（2026-12-30）确认的断裂，修复前任一联调结论都会被误判：
  1. delegate 用小写状态精确比较，v1 TASK_STATE_* 不进轮询、
     TASK_STATE_COMPLETED 被判未知失败；
  2. 流式硬编码 message/stream 且不带 A2A-Version 头；
  3. client 只 POST card.url，纯 v1 card（端点只在
     supportedInterfaces）被判只能发现。
另：capabilities.extensions 数组整卡拒绝、服务端
pushNotificationConfig 静默忽略。

本文件用真 loopback HTTP（v1 方言全程）+ 双 gateway 实例互打
钉住修复。远端仍是本地服务，不是真第三方 agent——真远端
stream/push 回调仍未证明（见 docs/STATUS_ZH.md §8）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import isolated_agents_config          # noqa: E402

from agent_stack.flow import a2a_delegate as AD       # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A  # noqa: E402
from agent_stack.gateways.external import a2a_server as SRV  # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1
    print(f"  ✓ {name}")


# ── v1 远端（真 HTTP，只说 v1 方言）──────────────────────────────
REQUESTS: list[dict] = []
MODE = {"mode": "working_then_done"}


def _task(state: str, text: str = "") -> dict:
    task = {"id": "task-1", "contextId": "ctx-1",
            "status": {"state": state}}
    if text:
        task["artifacts"] = [{"artifactId": "a1", "name": "result",
                              "parts": [{"text": text}]}]
    return task


class V1Remote(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        if self.path == "/.well-known/agent-card.json":
            # 纯 v1 card：无旧 url 字段，端点只在 supportedInterfaces；
            # capabilities 带真实 v1 的 extensions 数组。
            self._send({
                "name": "v1-remote",
                "description": "纯 v1 远端",
                "protocolVersion": "1.0.1",
                "supportedInterfaces": [{
                    "url": base + "/rpc",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0.1"}],
                "capabilities": {
                    "streaming": True,
                    "extensions": [{
                        "uri": "https://example.com/ext/trace",
                        "description": "trace 扩展",
                        "required": False}]},
                "defaultInputModes": ["text"],
                "defaultOutputModes": ["text"],
                "skills": [{"id": "research", "name": "research",
                            "tags": []}],
                "securityRequirements": [],
            })
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        REQUESTS.append({
            "path": self.path,
            "method": payload.get("method"),
            "a2a_version": self.headers.get("A2A-Version"),
        })
        method = payload.get("method")
        if method == "SendStreamingMessage":
            events = [
                {"jsonrpc": "2.0", "id": payload.get("id"),
                 "result": {"task": _task("TASK_STATE_WORKING")}},
                {"jsonrpc": "2.0", "id": payload.get("id"),
                 "result": {"statusUpdate": {
                     "taskId": "task-1", "contextId": "ctx-1",
                     "status": {"state": "TASK_STATE_COMPLETED",
                                "message": {
                                    "messageId": "m2",
                                    "role": "ROLE_AGENT",
                                    "parts": [{"text": "流式产物"}]}},
                     "final": True}}},
            ]
            body = "".join(
                f"data: {json.dumps(e)}\n\n" for e in events).encode()
            self._send(body, ctype="text/event-stream")
            return
        if method == "SendMessage":
            state = ("TASK_STATE_WORKING"
                     if MODE["mode"] == "working_then_done"
                     else "TASK_STATE_INPUT_REQUIRED")
            result = {"task": _task(state)}
        elif method == "GetTask":
            result = _task("TASK_STATE_COMPLETED", "远端产物文本")
        else:
            result = {"error": {"code": -32601,
                                "message": f"unknown {method}"}}
            self._send({"jsonrpc": "2.0", "id": payload.get("id"),
                        **result})
            return
        self._send({"jsonrpc": "2.0", "id": payload.get("id"),
                    "result": result})


server = ThreadingHTTPServer(("127.0.0.1", 0), V1Remote)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{port}"
UNIT = SimpleNamespace(unit_id="root", goal="做一次外部调研",
                       spec={}, topic="t1", inherit_context={})

try:
    print("[A] 纯 v1 card：extensions 容忍 + supportedInterfaces 选端点")
    card = A2A.fetch_card(BASE)
    check("带 extensions 的 v1 card 可解析",
          card.capabilities.get("extensions")
          and card.supports_streaming)
    check("task_endpoint 选 supportedInterfaces 的 /rpc",
          card.task_endpoint() == BASE + "/rpc", card.task_endpoint())
    sent = A2A.send_task(card, "调研任务文本")
    check("send 打到 /rpc 且方法为 SendMessage 带版本头",
          REQUESTS[-1] == {"path": "/rpc", "method": "SendMessage",
                           "a2a_version": "1.0.1"}, str(REQUESTS[-1]))
    check("v1 状态原样保留且 completed 判定归一",
          sent.state == "TASK_STATE_WORKING" and not sent.completed)

    print("[B] delegate：TASK_STATE_WORKING 进轮询、COMPLETED 采信")
    REQUESTS.clear()
    cfg = AD.DelegateConfig(name="v1", card_url=BASE, poll_attempts=3,
                            poll_interval_s=0.01, timeout_s=10)
    out = AD.run_delegation(cfg, UNIT, sleep=lambda s: None)
    check("轮询到终态且 ok", out.ok and out.polls == 1
          and out.text == "远端产物文本", str(out))
    check("轮询走 GetTask", [r["method"] for r in REQUESTS]
          == ["SendMessage", "GetTask"], str(REQUESTS))

    print("[C] delegate：TASK_STATE_INPUT_REQUIRED 转可恢复")
    MODE["mode"] = "input_required"
    with tempfile.TemporaryDirectory() as raw:
        os.environ["AGENT_STACK_HOME"] = raw
        out = AD.run_delegation(cfg, UNIT, sleep=lambda s: None)
    check("recoverable 且 error_kind 归一",
          out.recoverable and out.error_kind == "input_required",
          str(out))
    MODE["mode"] = "working_then_done"

    print("[D] 流式：SendStreamingMessage + A2A-Version 头")
    REQUESTS.clear()
    events = []
    result = A2A.send_task_stream(card, "流式调研任务",
                                  on_event=events.append)
    check("流式方法/版本头/端点随 v1 方言",
          REQUESTS[-1] == {"path": "/rpc",
                           "method": "SendStreamingMessage",
                           "a2a_version": "1.0.1"}, str(REQUESTS[-1]))
    check("流式终态归一 completed 且文本到达",
          result.completed and "流式产物" in result.text, str(result))
    check("事件逐个回调", len(events) == 2, str(events))

    print("[E] capabilities 安全字段仍取严")
    for bad in ({"streaming": "true"}, {"pushNotifications": 1},
                {"extensions": [{"required": True}]},
                {"extensions": "x"}):
        try:
            A2A.validate_card({"name": "x", "capabilities": bad})
            raise SystemExit(f"坏 capabilities 未被拒绝：{bad}")
        except A2A.A2AClientError:
            pass
    check("streaming/push 非布尔、extensions 坏形状整卡拒绝", True)

    print("[F] 服务端 pushNotificationConfig 显式拒绝不静默")
    resp = SRV.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
         "params": {"message": {"messageId": "m1", "role": "ROLE_USER",
                                "parts": [{"text": "一个足够长的任务"}]},
                    "configuration": {"pushNotificationConfig": {
                        "url": "http://127.0.0.1:9/cb"}}}},
        submit=lambda *a: {"ok": True, "topic": "t"},
        load_task=lambda tid: {"id": tid, "state": "submitted"},
        cancel=lambda tid: {"ok": True})
    check("返回 UnsupportedOperation -32004",
          (resp.get("error") or {}).get("code") == -32004, str(resp))
finally:
    server.shutdown()

print("[G] 双 gateway 实例 loopback 互打（v1 全程）")
spec = importlib.util.spec_from_file_location(
    "agent_gateway", ROOT / "scripts" / "agent-gateway.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)
with isolated_agents_config(), tempfile.TemporaryDirectory() as raw:
    tmp = Path(raw)
    os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
    os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
    os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
    os.environ["AGENT_STACK_CARD_DESCRIPTION"] = "双 gateway 联调"
    os.environ["A2A_DUAL_TOKEN"] = "dual-tkn"
    servers = []
    try:
        urls = []
        for _ in range(2):
            srv = gw.create_server("127.0.0.1", 0, "dual-tkn",
                                   verbose=False)
            threading.Thread(target=srv.serve_forever,
                             daemon=True).start()
            servers.append(srv)
            urls.append(f"http://127.0.0.1:{srv.server_address[1]}")
        os.environ["AGENT_STACK_CARD_URL"] = urls[1]
        # A 侧 client 拉 B 的 card 并委派：任务 submitted 后有界
        # 轮询耗尽（无引擎推进），证明 TASK_STATE_SUBMITTED 进
        # 轮询而非判未知失败；随后 get_task 状态一致。
        cfg = AD.DelegateConfig(
            name="gw-b", card_url=urls[1], token_env="A2A_DUAL_TOKEN",
            poll_attempts=2, poll_interval_s=0.01, timeout_s=10)
        out = AD.run_delegation(cfg, UNIT, sleep=lambda s: None)
        check("双 gateway 委派进轮询（poll_exhausted 非未知状态）",
              out.error_kind == "poll_exhausted" and out.polls == 2
              and out.state == "TASK_STATE_SUBMITTED", str(out))
        card_b = A2A.fetch_card(urls[1], token_env="A2A_DUAL_TOKEN")
        check("B 的 card 端点选 /v1/a2a",
              card_b.task_endpoint() == urls[1] + "/v1/a2a",
              card_b.task_endpoint())
        got = A2A.get_task(card_b, out.task_id,
                           token_env="A2A_DUAL_TOKEN")
        check("get_task 跨实例状态一致",
              got.task_id == out.task_id
              and got.state == "TASK_STATE_SUBMITTED", str(got))
    finally:
        for srv in servers:
            srv.shutdown()

print(f"\n全部通过（{_ok} 项）")
