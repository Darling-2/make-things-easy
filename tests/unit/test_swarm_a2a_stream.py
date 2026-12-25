#!/usr/bin/env python3
"""swarm 复用第十六批：A2A message/stream SSE 客户端。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * card 没声明 streaming 却发流式（或降级同步冒充）→ 联网前拒绝，
    服务器零命中作证。
  * 增量事件攒齐了才回调（假流式）→ 服务器等回调信号才发后续事件，
    回调不增量就死锁到超时。
  * artifact append 累计错位 → append 拼、非 append 覆盖、终态
    A2AResult 与同步路径同形状。
  * 断流/超时/坏 JSON/RPC error 被读成完成 → 一律抛带 kind 的错误，
    且带已收事件数（属性 + 文案）。
  * 对面回普通 JSON 冒充流式 → 明确拒绝；JSON 里是 RPC error 如实报。
本地假 SSE 服务器（随机端口），不连外网。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.gateways.external import a2a_client as A2A        # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（要的就是异常本身）
        return exc
    return None


os.environ.pop("AGENT_STACK_A2A_CLIENT", None)
HITS: list[tuple[str, dict, dict]] = []   # (path, headers, rpc body)
GATE = threading.Event()                  # 增量回调放行信号


def _sse(result: dict) -> bytes:
    body = {"jsonrpc": "2.0", "id": "x", "result": result}
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 静默
        pass

    def handle_error(self, request, client_address):  # 断流用例的残响静默
        pass

    def _begin_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def _emit(self, chunk: bytes):
        self.wfile.write(chunk)
        self.wfile.flush()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length).decode())
        HITS.append((self.path, dict(self.headers), req))
        text = req["params"]["message"]["parts"][0]["text"]
        if "json-result" in text:      # 普通 JSON 冒充流式
            body = json.dumps({"jsonrpc": "2.0", "id": "x", "result": {
                "kind": "task", "id": "t", "status": {"state": "completed"},
                "artifacts": [{"artifactId": "a", "parts": [
                    {"kind": "text", "text": "同步结果"}]}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if "json-error" in text:
            body = json.dumps({"jsonrpc": "2.0", "id": "x", "error": {
                "code": -32001, "message": "不支持流式"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if "http500" in text:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        self._begin_sse()
        task = {"kind": "task", "id": "task-9", "contextId": "ctx-3",
                "status": {"state": "working"}}
        if "断流" in text:
            self._emit(_sse(task))
            return  # 直接关连接：终态前断流
        if "慢" in text:
            self._emit(_sse(task))
            time.sleep(3)  # 慢于客户端 1s 超时，裕量防负载误判
            return
        if "坏事件" in text:
            self._emit(_sse(task))
            self._emit(b"data: not-json{\n\n")
            return
        if "rpc错" in text:
            self._emit(_sse(task))
            self._emit(b"data: " + json.dumps(
                {"jsonrpc": "2.0", "id": "x",
                 "error": {"code": -32000, "message": "远端炸了"}},
                ensure_ascii=False).encode() + b"\n\n")
            return
        if "失败终态" in text:
            self._emit(_sse(task))
            self._emit(_sse({
                "kind": "status-update", "taskId": "task-9",
                "contextId": "ctx-3", "final": True,
                "status": {"state": "failed", "message": {
                    "role": "agent", "parts": [
                        {"kind": "text", "text": "远端判定失败"}]}}}))
            return
        if "直接回复" in text:
            self._emit(_sse({
                "kind": "message", "role": "agent", "messageId": "m-9",
                "taskId": "task-9",
                "parts": [{"kind": "text", "text": "流里直接回复"}]}))
            return
        # 主线：心跳注释 + CRLF + 多行 data + append 累计 + 增量门控
        # 先清门再发首事件：清晚了会抹掉回调已设置的放行信号（竞态）
        GATE.clear()
        self._emit(b": ping\r\n\r\n")
        self._emit(_sse(task).replace(b"\n", b"\r\n"))
        if not GATE.wait(5):   # 回调没增量到达就卡死 → 客户端超时报错
            return
        self._emit(_sse({
            "kind": "status-update", "taskId": "task-9",
            "contextId": "ctx-3", "final": False,
            "status": {"state": "working", "message": {
                "role": "agent", "parts": [
                    {"kind": "text", "text": "正在写"}]}}}))
        self._emit(_sse({
            "kind": "artifact-update", "taskId": "task-9",
            "contextId": "ctx-3", "append": False, "lastChunk": False,
            "artifact": {"artifactId": "a1", "parts": [
                {"kind": "text", "text": "第一段"}]}}))
        # 多行 data：一块 JSON 拆两行，SSE 规范以 \n 拼接
        chunk = {"jsonrpc": "2.0", "id": "x", "result": {
            "kind": "artifact-update", "taskId": "task-9",
            "contextId": "ctx-3", "append": True, "lastChunk": True,
            "artifact": {"artifactId": "a1", "parts": [
                {"kind": "text", "text": "第二段"}]}}}
        raw = json.dumps(chunk, ensure_ascii=False)
        half = raw.index('"artifact"')  # 切在结构边界，拼接的 \n 是空白
        self._emit(f"event: message\nid: 7\ndata: {raw[:half]}\n"
                   f"data: {raw[half:]}\n\n".encode())
        self._emit(_sse({
            "kind": "artifact-update", "taskId": "task-9",
            "contextId": "ctx-3", "append": False, "lastChunk": True,
            "artifact": {"artifactId": "a2", "parts": [
                {"kind": "text", "text": "附录"}]}}))
        self._emit(_sse({
            "kind": "status-update", "taskId": "task-9",
            "contextId": "ctx-3", "final": True,
            "status": {"state": "completed"}}))


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"
CARD = A2A.RemoteCard(
    name="remote-stream", url=BASE + "/a2a",
    capabilities={"streaming": True},
    skills=[{"id": "research", "name": "调研", "tags": []}])

print("\n[A] 未声明 streaming / 未声明 skill：联网前拒绝")
for caps in ({}, {"streaming": False}):
    no_stream = A2A.RemoteCard(name="sync-only", url=BASE + "/a2a",
                               capabilities=caps)
    before = len(HITS)
    exc = _raises(lambda c=no_stream: A2A.send_task_stream(c, "干活"))
    check(f"capabilities={caps} 拒绝流式且零联网",
          isinstance(exc, A2A.A2AClientError) and exc.kind == "unsupported"
          and len(HITS) == before, str(exc))
before = len(HITS)
exc = _raises(lambda: A2A.send_task_stream(CARD, "干活", skill_id="coding"))
check("未声明 skill 联网前拒绝（零新命中）",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "unknown_skill"
      and len(HITS) == before, str(exc))

print("\n[B] 主线：增量回调 + append 累计 + 终态收口")
seen: list[A2A.A2AStreamEvent] = []


def _on_event(ev):
    seen.append(ev)
    GATE.set()   # 放行服务器发后续事件：证明回调是增量的


res = A2A.send_task_stream(CARD, "调研一下", skill_id="research",
                           on_event=_on_event, timeout=5)
check("请求走 message/stream 且 Accept 要 SSE",
      HITS[-1][2].get("method") == "message/stream"
      and "text/event-stream" in HITS[-1][1].get("Accept", ""))
check("事件序列归一化（task/status/artifact×3/status）",
      [e.kind for e in seen] == ["task", "status", "artifact",
                                 "artifact", "artifact", "status"],
      str([(e.kind, e.text) for e in seen]))
check("增量文本逐块报（不报累计冒充增量）",
      [e.text for e in seen if e.kind == "artifact"]
      == ["第一段", "第二段", "附录"]
      and seen[3].append is True and seen[2].append is False)
check("终态 A2AResult 与同步路径同形状（append 拼、artifact 分行）",
      res.task_id == "task-9" and res.context_id == "ctx-3"
      and res.state == "completed" and res.completed
      and res.text == "第一段第二段\n附录" and res.skill_id == "research",
      res.text)
check("末事件 final 标记透传", seen[-1].final is True
      and seen[1].final is False and seen[1].text == "正在写")

print("\n[C] 终态变体：message 直回 / failed 不抛错")
res_msg = A2A.send_task_stream(CARD, "直接回复一句", timeout=5)
check("message 事件收口为 completed",
      res_msg.state == "completed" and res_msg.text == "流里直接回复")
res_fail = A2A.send_task_stream(CARD, "失败终态", timeout=5)
check("failed 终态如实返回不伪造成功",
      res_fail.state == "failed" and not res_fail.completed
      and res_fail.text == "远端判定失败")

print("\n[D] 断流/超时/坏事件：明确报错带已收事件数")
exc = _raises(lambda: A2A.send_task_stream(CARD, "断流", timeout=5))
check("终态前断流 → stream_ended 带事件数",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "stream_ended"
      and exc.events_received == 1 and "已收 1 个事件" in str(exc), str(exc))
exc = _raises(lambda: A2A.send_task_stream(CARD, "慢任务", timeout=1))
check("超时 → timeout 带事件数",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "timeout"
      and exc.events_received == 1 and "已收 1 个事件" in str(exc), str(exc))
exc = _raises(lambda: A2A.send_task_stream(CARD, "坏事件", timeout=5))
check("坏 JSON 事件 → bad_shape 带事件数",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_shape"
      and exc.events_received == 1, str(exc))
exc = _raises(lambda: A2A.send_task_stream(CARD, "rpc错", timeout=5))
check("流内 RPC error → rpc_error 带事件数与远端文案",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "rpc_error"
      and exc.events_received == 1 and "远端炸了" in str(exc), str(exc))

print("\n[E] 非流式响应不冒充 / HTTP 错误 / 拉闸")
exc = _raises(lambda: A2A.send_task_stream(CARD, "json-result", timeout=5))
check("普通 JSON 结果拒绝冒充流式",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_shape"
      and exc.events_received == 0, str(exc))
exc = _raises(lambda: A2A.send_task_stream(CARD, "json-error", timeout=5))
check("普通 JSON 里的 RPC error 如实报",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "rpc_error"
      and "不支持流式" in str(exc), str(exc))
exc = _raises(lambda: A2A.send_task_stream(CARD, "http500", timeout=5))
check("HTTP 500 明确报错带 status",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "http"
      and exc.status == 500, str(exc))
os.environ["AGENT_STACK_A2A_CLIENT"] = "off"
before = len(HITS)
exc = _raises(lambda: A2A.send_task_stream(CARD, "干活"))
check("拉闸后流式也拒绝且零联网",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "disabled"
      and len(HITS) == before, str(exc))
os.environ.pop("AGENT_STACK_A2A_CLIENT", None)

server.shutdown()
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
