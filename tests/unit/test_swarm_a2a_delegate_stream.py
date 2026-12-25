#!/usr/bin/env python3
"""swarm 复用第十七批：a2a_delegate 流式选项 + submitted_by 构造器。

钉住的语义：
  · 配置 stream=true 且 card 声明 streaming → 真走 message/stream，
    增量事件计数（总数+按 kind）进委派记录 ledger_row；
  · stream=true 但 card 未声明 → 回退同步 send + 有界轮询，
    stream_fallback 留痕，不拿同步冒充流式（服务器方法序列作证）；
  · stream 缺省/false → 同步路径不变，记录里 stream_* 如实为关；
  · stream 非布尔配置当场拒绝；流式断流 ok=False 且已收事件数进记录；
  · result_to_intake submitted_by 走 a2a_subject 构造器：合法名与
    手拼逐字节一致，非法 card 名回退 fallback_name 并留痕，
    双非法/无回退明确报错不伪造主体。
本地假 HTTP/SSE 服务器（随机端口），不连外网。
"""
from __future__ import annotations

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

from agent_stack.flow import a2a_delegate as AD              # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A  # noqa: E402

_ok = 0


def check(name: str, cond, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1
    print(f"  ✓ {name}")


os.environ.pop("AGENT_STACK_A2A_CLIENT", None)
METHODS: list[str] = []
STATE = {"streaming": True, "mode": "ok"}  # mode: ok/working/drop


def _sse(result: dict) -> bytes:
    body = {"jsonrpc": "2.0", "id": "x", "result": result}
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({
            "name": "remote-scout", "description": "远端侦察",
            "url": f"http://127.0.0.1:{self.server.server_port}/a2a",
            "capabilities": {"streaming": STATE["streaming"]},
            "skills": [{"id": "research", "name": "调研"}]})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = json.loads(raw.decode())
        method = req.get("method") or ""
        METHODS.append(method)
        if method == "message/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse({
                "kind": "task", "id": "task-s1", "contextId": "ctx-s",
                "status": {"state": "working"}}))
            self.wfile.write(_sse({
                "kind": "artifact-update", "taskId": "task-s1",
                "contextId": "ctx-s", "append": False,
                "artifact": {"artifactId": "a1", "parts": [
                    {"kind": "text", "text": "流式产物前半"}]}}))
            if STATE["mode"] == "drop":
                return  # 终态前断流
            self.wfile.write(_sse({
                "kind": "artifact-update", "taskId": "task-s1",
                "contextId": "ctx-s", "append": True,
                "artifact": {"artifactId": "a1", "parts": [
                    {"kind": "text", "text": "后半"}]}}))
            self.wfile.write(_sse({
                "kind": "status-update", "taskId": "task-s1",
                "contextId": "ctx-s", "final": True,
                "status": {"state": "completed"}}))
            return
        if method == "tasks/get":
            state, text = "completed", "轮询拿到的产物"
        elif STATE["mode"] == "working":
            state, text = "working", ""
        else:
            state, text = "completed", "同步产物"
        self._send({"jsonrpc": "2.0", "id": req.get("id"), "result": {
            "kind": "task", "id": "task-1", "contextId": "ctx-1",
            "status": {"state": state},
            "artifacts": [{"parts": [{"kind": "text", "text": text}]}]
            if text else []}})


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_port
threading.Thread(target=server.serve_forever, daemon=True).start()

UNIT = SimpleNamespace(unit_id="root", goal="做一次外部调研",
                       spec={}, inherit_context={})


def cfg(**kw) -> AD.DelegateConfig:
    base = dict(name="remote-research",
                card_url=f"http://127.0.0.1:{port}", skill="research",
                goal_contains=["外部调研"], timeout_s=5,
                poll_attempts=3, poll_interval_s=0)
    base.update(kw)
    return AD.DelegateConfig(**base)


print("[A] stream=true + card 声明 streaming → 真流式 + 事件计数进记录")
STATE.update(streaming=True, mode="ok")
METHODS.clear()
out = AD.run_delegation(cfg(stream=True), UNIT)
check("流式委派成功", out.ok and out.text == "流式产物前半后半",
      f"{out.ok} {out.why} {out.text!r}")
check("服务器只收到 message/stream", METHODS == ["message/stream"],
      str(METHODS))
row = out.ledger_row()
check("记录 stream_used 且事件计数 4（task1+artifact2+status1）",
      row["stream_requested"] and row["stream_used"]
      and row["stream_events"] == 4
      and row["stream_event_kinds"] == {"task": 1, "artifact": 2,
                                        "status": 1}
      and row["stream_fallback"] == "" and row["polls"] == 0, str(row))

print("[B] stream=true + card 未声明 → 回退同步+轮询并留痕")
STATE.update(streaming=False, mode="working")
METHODS.clear()
out = AD.run_delegation(cfg(stream=True), UNIT)
check("回退后经轮询成功", out.ok and out.text == "轮询拿到的产物",
      f"{out.ok} {out.why}")
check("服务器收到 send+get、无 stream",
      METHODS == ["message/send", "tasks/get"], str(METHODS))
row = out.ledger_row()
check("记录留痕 stream_fallback 且未冒充流式",
      row["stream_requested"] and not row["stream_used"]
      and row["stream_events"] == 0
      and "未声明" in row["stream_fallback"]
      and "回退同步" in row["stream_fallback"]
      and row["polls"] == 1, str(row))

print("[C] stream 缺省 → 同步不变；非布尔配置拒绝")
STATE.update(streaming=True, mode="ok")
METHODS.clear()
out = AD.run_delegation(cfg(), UNIT)
check("缺省走同步", out.ok and METHODS == ["message/send"], str(METHODS))
row = out.ledger_row()
check("记录 stream_* 如实为关",
      not row["stream_requested"] and not row["stream_used"]
      and row["stream_events"] == 0 and row["stream_fallback"] == "",
      str(row))
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "d.json"
    p.write_text(json.dumps({"delegates": [{
        "name": "x", "card_url": "http://a", "unit_ids": ["root"],
        "stream": "yes"}]}), encoding="utf-8")
    try:
        AD.load_delegates(p)
        check("stream 非布尔拒绝", False)
    except AD.A2ADelegateConfigError:
        check("stream 非布尔拒绝", True)
    p.write_text(json.dumps({"delegates": [{
        "name": "x", "card_url": "http://a", "unit_ids": ["root"],
        "stream": True}]}), encoding="utf-8")
    check("stream=true 配置解析", AD.load_delegates(p)[0].stream is True)

print("[D] 流式断流 → ok=False 且已收事件数进记录")
STATE.update(streaming=True, mode="drop")
out = AD.run_delegation(cfg(stream=True), UNIT)
row = out.ledger_row()
check("断流明确失败不伪造完成",
      not out.ok and out.error_kind == "stream_ended", str(row))
check("已收 2 个事件如实进记录",
      row["stream_used"] and row["stream_events"] == 2, str(row))

print("[E] submitted_by 走 a2a_subject：合法一致/非法回退/双非法报错")
res = A2A.A2AResult(card_name="remote-scout", task_id="task-42",
                    state="completed", text="远端结论")
req = A2A.result_to_intake(res)
check("合法名与手拼逐字节一致", req.submitted_by == "a2a:remote-scout"
      and "submitted_by_fallback" not in req.meta, req.submitted_by)
bad = A2A.A2AResult(card_name="Remote Scout", task_id="task-43",
                    state="completed", text="远端结论")
req = A2A.result_to_intake(bad, fallback_name="remote-research")
check("非法 card 名回退本地名", req.submitted_by == "a2a:remote-research",
      req.submitted_by)
check("回退留痕 note+meta",
      "回退" in req.note
      and req.meta.get("submitted_by_fallback") == "a2a:remote-research"
      and req.meta.get("card_name") == "Remote Scout", req.note)
for fb, why in (("", "无回退名"), ("bad name", "回退名也非法")):
    try:
        A2A.result_to_intake(bad, fallback_name=fb)
        check(f"双非法明确报错：{why}", False)
    except A2A.A2AClientError as exc:
        check(f"双非法明确报错：{why}", exc.kind == "bad_shape", str(exc))

server.shutdown()
print(f"\n全部通过（{_ok} 项）")
