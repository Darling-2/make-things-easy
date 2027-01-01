#!/usr/bin/env python3
"""A2A v1.0 标准三元 Part（Text/Data/File）与结构化 Artifact/委派契约回归。"""
from __future__ import annotations

import base64
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import a2a_delegate as AD                    # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A       # noqa: E402
from agent_stack.gateways.external import a2a_server as SRV       # noqa: E402
from agent_stack.gateways.external import a2a_wire as W           # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1
    print(f"  ✓ {name}")


print("[A] a2a_wire：标准三元 Part 编解码（v1 与 v0.2）")
sample = {"unit": "u1", "nested": {"a": [1, 2], "b": {"z": True}},
          "quote": 'x"y\nline'}
v1_text = W.text_part("说明文本", dialect="v1")
v02_text = W.text_part("说明文本", dialect="v0.2")
check("v1 TextPart 形状 {text} 无 kind",
      v1_text == {"text": "说明文本"} and "kind" not in v1_text)
check("v0.2 TextPart 形状 {kind:text,text}", v02_text == {
    "kind": "text", "text": "说明文本"})
v1_data = W.data_part(sample, dialect="v1")
v02_data = W.data_part(sample, dialect="v0.2")
check("v1 DataPart 形状 {data:dict}", v1_data == {"data": sample}
      and isinstance(v1_data["data"], dict) and "kind" not in v1_data)
check("v0.2 DataPart 形状 {kind:data,data:dict}",
      v02_data == {"kind": "data", "data": sample}
      and isinstance(v02_data["data"], dict))
check("DataPart 原生 dict 零字符串二次转义",
      v1_data["data"] is sample
      and json.loads(json.dumps(v1_data))["data"] == sample
      and isinstance(json.loads(json.dumps(v1_data))["data"], dict))
v1_file = W.file_part(name="report.md", mime_type="text/markdown",
                      uri="https://example.com/report.md", dialect="v1")
check("v1 FilePart 内层 file 元数据",
      v1_file == {"file": {"name": "report.md", "mimeType": "text/markdown",
                           "uri": "https://example.com/report.md"}})
v02_file = W.file_part(name="b.bin", mime_type="application/octet-stream",
                       data=b"\x00\x01", dialect="v0.2")
check("v0.2 FilePart 带 kind=file 且 bytes 为 base64",
      v02_file["kind"] == "file"
      and v02_file["file"]["bytes"]
      == base64.b64encode(b"\x00\x01").decode("ascii"))

mixed_v1 = [
    {"text": "第一段"},
    W.data_part({"k": 1, "nested": {"v": [1, 2]}}, dialect="v1"),
    {"file": {"name": "a.txt", "mimeType": "text/plain", "uri": "u://a"}},
    {"text": "第二段"},
]
b1 = W.extract_parts(mixed_v1)
check("v1 混合 parts 拆分为 texts/data/files",
      b1["texts"] == ["第一段", "第二段"]
      and b1["data"] == [{"k": 1, "nested": {"v": [1, 2]}}]
      and len(b1["files"]) == 1 and b1["files"][0]["name"] == "a.txt")
check("v1 提取出的 data 是 dict 而非字符串",
      isinstance(b1["data"][0], dict))
mixed_v02 = [
    {"kind": "text", "text": "说明"},
    {"kind": "data", "data": {"x": [1, 2], "ok": True}},
    {"kind": "file", "name": "top.txt", "mimeType": "text/plain",
     "uri": "https://example.com/top.txt"},
    {"kind": "file", "text": "不该冒充文本"},
    {"kind": "file", "file": {"name": "inner.txt", "uri": "u://inner"}},
]
b02 = W.extract_parts(mixed_v02)
check("v0.2 混合 parts 与顶层 file 字段容错",
      b02["texts"] == ["说明"]
      and b02["data"] == [{"x": [1, 2], "ok": True}]
      and [f.get("name") for f in b02["files"]]
      == ["top.txt", None, "inner.txt"]
      and b02["files"][0]["mimeType"] == "text/plain"
      and b02["files"][0]["uri"] == "https://example.com/top.txt",
      str(b02))
check("parts_text 只取文本不混入 DataPart/FilePart",
      W.parts_text(mixed_v02) == "说明"
      and "ok" not in W.parts_text(mixed_v02)
      and W.extract_texts(mixed_v02) == ["说明"])


def _wire_response_parts(v1: bool, text: str = "文本结论") -> list[dict]:
    if v1:
        return [
            {"text": text},
            {"data": {"files": ["out.md"], "state": "done"}},
            {"file": {"name": "out.md", "mimeType": "text/markdown",
                      "uri": "https://example.com/out.md"}},
        ]
    return [
        {"kind": "text", "text": text},
        {"kind": "data", "data": {"files": ["out.md"], "state": "done"}},
        {"kind": "file", "name": "out.md", "mimeType": "text/markdown",
         "uri": "https://example.com/out.md"},
    ]


class WireHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send_json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse(self, events):
        body = "".join(
            f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
            for e in events).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        port = self.server.server_port
        self._send_json({
            "name": "remote-structured",
            "description": "结构化工件远端",
            "url": f"http://127.0.0.1:{port}/a2a",
            "capabilities": {"streaming": True},
            "skills": [{"id": "research", "name": "调研"}],
        })

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = json.loads(raw.decode("utf-8"))
        REQUESTS.append(req)
        method = req.get("method")
        v1 = method in ("SendMessage", "SendStreamingMessage")
        req_id = req.get("id")
        if method in ("SendStreamingMessage", "message/stream"):
            if v1:
                artifact_part = {"text": "流式文本增量"}
                data_part = {"data": {"artifact": "stream", "sha": "abc"}}
                file_part = {"file": {"name": "stream.txt",
                                      "mimeType": "text/plain",
                                      "uri": "https://example.com/stream.txt"}}
                status_part = {"data": {"stage": "done"}}
                events = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {
                        "artifactUpdate": {
                            "taskId": "task-s", "contextId": "ctx-s",
                            "artifact": {"artifactId": "a-s", "parts": [
                                artifact_part, data_part, file_part]},
                            "append": False}}},
                    {"jsonrpc": "2.0", "id": req_id, "result": {
                        "statusUpdate": {
                            "taskId": "task-s", "contextId": "ctx-s",
                            "status": {
                                "state": "TASK_STATE_COMPLETED",
                                "message": {
                                    "role": "ROLE_AGENT", "messageId": "m-s",
                                    "parts": [{"text": "流式完成"},
                                              status_part]}},
                            "final": True}}},
                ]
            else:
                artifact_part = {"kind": "text", "text": "流式文本增量"}
                data_part = {"kind": "data",
                             "data": {"artifact": "stream", "sha": "abc"}}
                file_part = {"kind": "file", "name": "stream.txt",
                             "mimeType": "text/plain",
                             "uri": "https://example.com/stream.txt"}
                status_part = {"kind": "data", "data": {"stage": "done"}}
                events = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {
                        "kind": "artifact-update", "taskId": "task-s",
                        "contextId": "ctx-s", "append": False,
                        "artifact": {"artifactId": "a-s", "parts": [
                            artifact_part, data_part, file_part]}}},
                    {"jsonrpc": "2.0", "id": req_id, "result": {
                        "kind": "status-update", "taskId": "task-s",
                        "contextId": "ctx-s", "final": True,
                        "status": {
                            "state": "completed",
                            "message": {
                                "role": "agent", "messageId": "m-s",
                                "parts": [{"kind": "text", "text": "流式完成"},
                                          status_part]}}}},
                ]
            self._send_sse(events)
            return
        result = {"kind": "task", "id": "task-1", "contextId": "ctx-1",
                  "status": {"state": "TASK_STATE_COMPLETED" if v1
                             else "completed"},
                  "artifacts": [{"artifactId": "a1", "name": "result",
                                 "parts": _wire_response_parts(v1)}]}
        self._send_json({"jsonrpc": "2.0", "id": req_id,
                         "result": {"task": result} if v1 else result})


REQUESTS: list[dict] = []
server = ThreadingHTTPServer(("127.0.0.1", 0), WireHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"

try:
    print("\n[B] a2a_client：发送与解析 DataPart/FilePart（mock HTTP/SSE）")
    legacy_card = A2A.fetch_card(BASE)
    res = A2A.send_task(legacy_card, "调研结构化", skill_id="research",
                        data={"contract": {"write_set": ["src/a.py"], "n": 2}})
    sent_parts = REQUESTS[-1]["params"]["message"]["parts"]
    check("v0.2 发送 TextPart+DataPart 并列",
          len(sent_parts) == 2
          and sent_parts[0] == {"kind": "text", "text": "调研结构化"}
          and sent_parts[1] == {"kind": "data",
                                "data": {"contract": {
                                    "write_set": ["src/a.py"], "n": 2}}},
          str(sent_parts))
    check("线上传输的 DataPart 反序列化仍是原生 dict",
          isinstance(sent_parts[1]["data"], dict)
          and sent_parts[1]["data"]["contract"]["write_set"] == ["src/a.py"])
    check("A2AResult 收集 artifacts 的 DataPart/FilePart",
          res.completed and res.text == "文本结论"
          and res.data_parts == [{"files": ["out.md"], "state": "done"}]
          and len(res.file_parts) == 1
          and res.file_parts[0]["name"] == "out.md"
          and res.file_parts[0]["mimeType"] == "text/markdown",
          str(res))
    A2A.send_task(legacy_card, "纯文本任务")
    plain_parts = REQUESTS[-1]["params"]["message"]["parts"]
    check("不传 data 时 parts 仅单个 TextPart（向后兼容）",
          plain_parts == [{"kind": "text", "text": "纯文本任务"}],
          str(plain_parts))
    check("A2AResult 旧构造默认空结构化字段",
          A2A.A2AResult(card_name="x", text="t").data_parts == []
          and A2A.A2AResult(card_name="x", text="t").file_parts == [])

    v1_card = A2A.validate_card({
        "name": "v1-structured",
        "url": BASE + "/a2a",
        "protocolVersion": "1.0.1",
        "supportedInterfaces": [{
            "url": BASE + "/a2a", "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0.1"}],
        "capabilities": {"streaming": True},
        "skills": [{"id": "research", "name": "调研"}],
    })
    v1_res = A2A.send_task(v1_card, "v1 结构化", data={"unit": "u-1"})
    v1_req = REQUESTS[-1]
    check("v1 SendMessage 发 {text} 与 {data}",
          v1_req["method"] == "SendMessage"
          and v1_req["params"]["message"]["parts"] == [
              {"text": "v1 结构化"}, {"data": {"unit": "u-1"}}],
          str(v1_req))
    check("v1 响应 artifacts 的 DataPart/FilePart 被收集",
          v1_res.completed and v1_res.text == "文本结论"
          and v1_res.data_parts == [{"files": ["out.md"], "state": "done"}]
          and v1_res.file_parts and v1_res.file_parts[0]["name"] == "out.md",
          str(v1_res))

    history_task = {
        "id": "task-h", "contextId": "ctx-h",
        "status": {"state": "completed", "message": {
            "role": "agent", "parts": [
                {"kind": "text", "text": "状态文本"},
                {"kind": "data", "data": {"from": "status"}}]}},
        "history": [{"role": "agent", "parts": [
            {"kind": "text", "text": "历史文本"},
            {"kind": "data", "data": {"from": "history"}},
            {"kind": "file", "file": {"name": "h.txt"}}]}],
    }
    hist = A2A._normalize_result(legacy_card, history_task)
    check("status.message 与 history 的 data/file parts 均收集",
          hist.text == "状态文本"
          and {"from": "status"} in hist.data_parts
          and {"from": "history"} in hist.data_parts
          and hist.file_parts and hist.file_parts[0]["name"] == "h.txt",
          str(hist))

    events = []
    stream_res = A2A.send_task_stream(
        legacy_card, "流式结构化", on_event=events.append,
        data={"stream": True, "nested": {"k": [1, 2]}})
    stream_parts = REQUESTS[-1]["params"]["message"]["parts"]
    check("v0.2 流式发送 TextPart+DataPart",
          stream_parts[0] == {"kind": "text", "text": "流式结构化"}
          and stream_parts[1] == {"kind": "data",
                                  "data": {"stream": True,
                                           "nested": {"k": [1, 2]}}},
          str(stream_parts))
    check("流式事件携带 data_parts/file_parts",
          len(events) == 2
          and events[0].kind == "artifact"
          and events[0].data_parts == [{"artifact": "stream", "sha": "abc"}]
          and events[0].file_parts
          and events[0].file_parts[0]["name"] == "stream.txt"
          and events[1].kind == "status"
          and events[1].data_parts == [{"stage": "done"}],
          str(events))
    check("流式终态 A2AResult 收口结构化 parts",
          stream_res.completed and stream_res.text == "流式文本增量"
          and {"artifact": "stream", "sha": "abc"} in stream_res.data_parts
          and {"stage": "done"} in stream_res.data_parts
          and stream_res.file_parts
          and stream_res.file_parts[0]["name"] == "stream.txt",
          str(stream_res))

    v1_events = []
    v1_stream = A2A.send_task_stream(
        v1_card, "v1 流式", on_event=v1_events.append, data={"v1": True})
    check("v1 SendStreamingMessage 带 {text}+{data}",
          REQUESTS[-1]["method"] == "SendStreamingMessage"
          and REQUESTS[-1]["params"]["message"]["parts"] == [
              {"text": "v1 流式"}, {"data": {"v1": True}}],
          str(REQUESTS[-1]))
    check("v1 SSE StreamResponse 结构化 parts 收口",
          v1_stream.completed
          and {"artifact": "stream", "sha": "abc"} in v1_stream.data_parts
          and {"stage": "done"} in v1_stream.data_parts
          and v1_stream.file_parts
          and v1_stream.file_parts[0]["name"] == "stream.txt",
          str(v1_stream))

    print("\n[C] a2a_server：入站 DataPart 解析与结构化 artifacts")
    inbound = {"message": {
        "role": "user", "messageId": "m-1", "contextId": "c-1",
        "parts": [{"kind": "text", "text": "完成这件足够长的任务"},
                  {"kind": "data", "data": {"contract": {"a": 1}}}]}}
    check("parse_message 保持返回三元组向后兼容",
          SRV.parse_message(inbound)
          == ("完成这件足够长的任务", "m-1", "c-1"))
    parsed = SRV.parse_message_parts(inbound)
    check("parse_message_parts 拆出文本与 DataPart",
          parsed["text"] == "完成这件足够长的任务"
          and parsed["data_parts"] == [{"contract": {"a": 1}}]
          and parsed["file_parts"] == []
          and isinstance(parsed["data_parts"][0], dict), str(parsed))
    check("extract_message_data 原生 dict 提取",
          SRV.extract_message_data(inbound) == [{"contract": {"a": 1}}])
    only_data = {"message": {
        "role": "user", "messageId": "m-d",
        "parts": [{"kind": "data", "data": {"only": True}}]}}
    try:
        SRV.parse_message(only_data)
        check("纯 DataPart 无文本仍按旧口径拒绝", False)
    except SRV.RPCError as exc:
        check("纯 DataPart 无文本仍按旧口径拒绝",
              exc.code == SRV.ERR_INVALID_PARAMS and "文本" in exc.message)

    calls = []

    def fake_submit(goal, message_id, context_id):
        calls.append((goal, message_id, context_id))
        return {"ok": True, "topic": "t-1"}

    def fake_load(task_id):
        return {
            "id": task_id, "context_id": task_id, "state": "completed",
            "message": "done",
            "artifacts": [{
                "artifactId": "result", "name": "result",
                "text": "交付摘要正文", "summary": "一句话摘要",
                "data": {"files": ["out/a.md"], "custom": 7},
                "files": ["out/a.md", {
                    "name": "b.json",
                    "uri": "https://example.com/b.json"}],
            }]}

    send_params = {
        "message": {
            "role": "user", "messageId": "m-2", "contextId": "c-2",
            "parts": [
                {"kind": "text", "text": "请完成结构化任务"},
                {"kind": "data", "data": {
                    "contract": {"write_set": ["src/x.py"]}}}]}}
    resp = SRV.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 1, "method": "message/send",
         "params": send_params},
        submit=fake_submit, load_task=fake_load,
        cancel=lambda t: {"ok": True})
    goal, mid, cid = calls[0]
    check("submit 收到主目标文本 + 兼容附加结构化 JSON",
          goal.startswith("请完成结构化任务")
          and "[结构化契约数据]" in goal and mid == "m-2"
          and cid == "c-2", goal)
    attached = json.loads(goal.split("[结构化契约数据] ", 1)[1])
    check("附加 JSON 中 DataPart 为原生 dict 结构",
          attached["data"] == [{"contract": {"write_set": ["src/x.py"]}}]
          and isinstance(attached["data"][0], dict))
    task = resp["result"]
    parts = task["artifacts"][0]["parts"]
    check("v0.2 artifacts 同时输出 TextPart 与 DataPart",
          task.get("kind") == "task" and len(parts) == 2
          and parts[0].get("kind") == "text"
          and parts[1].get("kind") == "data", str(parts))
    text_report = parts[0]["text"]
    data_part = parts[1]["data"]
    check("TextPart 是人类可读报告（含摘要与交付清单）",
          "交付摘要正文" in text_report and "一句话摘要" in text_report
          and "out/a.md" in text_report)
    check("DataPart 含状态元数据与交付清单（原生 dict）",
          isinstance(data_part, dict)
          and data_part["state"] == "completed"
          and data_part["taskId"] == "t-1"
          and data_part["artifactId"] == "result"
          and data_part["custom"] == 7
          and [f.get("name") for f in data_part["files"]]
          == ["out/a.md", "b.json"]
          and data_part["files"][1]["uri"] == "https://example.com/b.json",
          str(data_part))
    check("parts_text 仍只取文本部分不混入 JSON",
          SRV.parts_text(parts) == text_report
          and "taskId" not in SRV.parts_text(parts))

    v1_params = {"message": {
        "role": "ROLE_USER", "messageId": "m-3", "contextId": "c-3",
        "parts": [{"text": "v1 结构化任务"},
                  {"data": {"contract": {"z": [1, 2]}}}]}}
    v1_resp = SRV.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 2, "method": "SendMessage",
         "params": v1_params},
        submit=fake_submit, load_task=fake_load,
        cancel=lambda t: {"ok": True})
    v1_task = v1_resp["result"]["task"]
    v1_parts = v1_task["artifacts"][0]["parts"]
    check("v1 artifacts parts 无 kind 前缀且含文字+data",
          v1_task["status"]["state"] == "TASK_STATE_COMPLETED"
          and len(v1_parts) == 2 and "kind" not in v1_parts[0]
          and "kind" not in v1_parts[1]
          and isinstance(v1_parts[1]["data"], dict)
          and v1_parts[1]["data"]["state"] == "completed",
          str(v1_parts))
    legacy_task = SRV.build_task(
        {"id": "t-legacy", "state": "completed",
         "artifacts": [{"artifactId": "r", "name": "result",
                        "text": "旧式摘要"}]}, v1=False)
    legacy_parts = legacy_task["artifacts"][0]["parts"]
    check("旧 {text} artifact 条目仍生成 TextPart+DataPart",
          legacy_parts[0] == {"kind": "text", "text": "旧式摘要"}
          and legacy_parts[1]["kind"] == "data"
          and legacy_parts[1]["data"]["summary"] == "旧式摘要"
          and legacy_parts[1]["data"]["state"] == "completed",
          str(legacy_parts))

    long_text = "长" * 1990
    bounded = SRV.compose_goal(long_text, [{"big": "y" * 800}], [])
    check("超长文本 + DataPart 不突破 MAX_GOAL 且文本为主",
          len(bounded) <= SRV.MAX_GOAL
          and bounded.startswith(long_text), str(len(bounded)))
    mid_goal = SRV.compose_goal("中" * 1800, [{"blob": "y" * 600}], [])
    check("预算不足时退化为可解析压缩摘要",
          len(mid_goal) <= SRV.MAX_GOAL
          and mid_goal.startswith("中" * 1800)
          and "[结构化契约数据]" in mid_goal
          and json.loads(mid_goal.split("[结构化契约数据] ", 1)[1])
          .get("truncated") is True, str(mid_goal[-160:]))
    calls.clear()
    long_params = {"message": {
        "role": "user", "messageId": "m-long", "contextId": "c-long",
        "parts": [{"kind": "text", "text": long_text},
                  {"kind": "data", "data": {"k": "v"}}]}}
    long_resp = SRV.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 3, "method": "message/send",
         "params": long_params},
        submit=fake_submit, load_task=fake_load,
        cancel=lambda t: {"ok": True})
    check("边界长度目标仍可提交且不超限",
          "result" in long_resp and len(calls[0][0]) <= SRV.MAX_GOAL
          and calls[0][0].startswith(long_text),
          str(long_resp))
    only_data_resp = SRV.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 4, "method": "message/send",
         "params": only_data},
        submit=fake_submit, load_task=fake_load,
        cancel=lambda t: {"ok": True})
    check("DataPart-only 入站明确报参数错误不静默",
          (only_data_resp.get("error") or {}).get("code")
          == SRV.ERR_INVALID_PARAMS, str(only_data_resp))
finally:
    server.shutdown()

print("\n[D] a2a_delegate：契约 DataPart、人话提示词与结构化交接")
_FAKE_KEY = "sk-" + "super-secret-key-1234567890"
UNIT = SimpleNamespace(
    unit_id="u-7", goal="实现结构化交付并回报证据", topic="topic-1",
    spec={
        "deliverable": "交付 report.md 与测试结果",
        "acceptance": "测试全绿且无裸 JSON",
        "interface": "POST /v1/a2a 接受 TextPart 与 DataPart",
        "write_set": ["src/a.py", {"path": "src/b.py", "mode": "edit"}],
        "verify_commands": [
            "python3 -m pytest tests/unit/test_a.py",
            {"cmd": "python3 -m compileall src", "timeout": 30}],
        "rubric": [{"id": "r1", "check": "断言覆盖", "weight": 0.5},
                   {"id": "r2", "check": "无泄露", "weight": 0.5}],
    },
    inherit_context={
        "parent_goal": "父目标说明",
        "child_contract": {"scope": "仅改指定文件",
                           "accept": ["测试通过", "无回归"]},
        "api_key": _FAKE_KEY,
        "headers": {"Authorization": "Bearer abcdef1234567890"},
    })
contract = AD.build_contract_data(UNIT)
check("build_contract_data 组装结构化契约字段",
      contract["schema"] == "agent-stack.a2a.delegation.v1"
      and contract["unit_id"] == "u-7"
      and contract["write_set"]
      == ["src/a.py", {"path": "src/b.py", "mode": "edit"}]
      and contract["verify_commands"][0]
      == "python3 -m pytest tests/unit/test_a.py"
      and contract["verify_commands"][1]["timeout"] == 30
      and contract["rubric"][0]["id"] == "r1"
      and contract["interface"].startswith("POST /v1/a2a")
      and contract["child_contract"]["scope"] == "仅改指定文件"
      and "inherit_context" in contract, str(contract))
check("build_contract_data 原生 dict 且可 JSON 序列化",
      isinstance(contract["verify_commands"], list)
      and isinstance(contract["verify_commands"][1], dict)
      and json.loads(json.dumps(contract)) == contract)
contract_json = json.dumps(contract, ensure_ascii=False)
check("build_contract_data 脱敏密钥与凭据",
      _FAKE_KEY not in contract_json
      and "abcdef1234567890" not in contract_json, contract_json[:300])
prompt = AD.build_prompt(UNIT, role="executor")
check("build_prompt 保留人话目标与契约章节",
      "# 委派任务（executor）" in prompt
      and "实现结构化交付并回报证据" in prompt
      and "交付 report.md 与测试结果" in prompt
      and "POST /v1/a2a 接受 TextPart 与 DataPart" in prompt)
check("build_prompt 验收命令/rubric 为列表式说明",
      "- python3 -m pytest tests/unit/test_a.py" in prompt
      and "- cmd：python3 -m compileall src" in prompt
      and "- id：r1" in prompt and "check：断言覆盖" in prompt
      and "- scope：仅改指定文件" in prompt, prompt)
check("build_prompt 无裸 JSON 倾倒且脱敏",
      '{"' not in prompt and '"write_set"' not in prompt
      and _FAKE_KEY not in prompt
      and "abcdef1234567890" not in prompt, prompt)


class DelegateHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        port = self.server.server_port
        self._send({
            "name": "remote-handoff",
            "description": "结构化交接远端",
            "url": f"http://127.0.0.1:{port}/a2a",
            "capabilities": {"streaming": False},
            "skills": [{"id": "research", "name": "调研"}],
        })

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = json.loads(raw.decode("utf-8"))
        DELEGATE_POSTS.append(req)
        self._send({"jsonrpc": "2.0", "id": req.get("id"), "result": {
            "kind": "task", "id": "task-1", "contextId": "ctx-1",
            "status": {"state": "completed"},
            "artifacts": [{"artifactId": "a1", "name": "result", "parts": [
                {"kind": "text", "text": "远端结构化结论"},
                {"kind": "data", "data": {
                    "schema": "agent-stack.a2a.handoff.v1",
                    "branch": "b1", "files": [{"name": "report.md"}]}},
                {"kind": "file", "name": "report.md",
                 "mimeType": "text/markdown",
                 "uri": "https://example.com/report.md"}]}]}})


DELEGATE_POSTS: list[dict] = []
delegate_server = ThreadingHTTPServer(("127.0.0.1", 0), DelegateHandler)
threading.Thread(target=delegate_server.serve_forever, daemon=True).start()
del_base = f"http://127.0.0.1:{delegate_server.server_port}"
try:
    cfg = AD.DelegateConfig(
        name="remote-handoff", card_url=del_base, skill="research",
        timeout_s=5, poll_attempts=0)
    outcome = AD.run_delegation(cfg, UNIT, sleep=lambda s: None)
    msg = DELEGATE_POSTS[-1]["params"]["message"]
    msg_parts = msg["parts"]
    check("委派发送同时附带 TextPart 与标准 DataPart",
          len(msg_parts) == 2
          and msg_parts[0]["kind"] == "text"
          and msg_parts[0]["text"] == prompt
          and msg_parts[1]["kind"] == "data"
          and isinstance(msg_parts[1]["data"], dict)
          and msg_parts[1]["data"]["schema"]
          == "agent-stack.a2a.delegation.v1"
          and msg_parts[1]["data"]["write_set"]
          == ["src/a.py", {"path": "src/b.py", "mode": "edit"}],
          str(msg_parts)[:400])
    check("DelegationOutcome 合并远端 DataPart 交接字段",
          outcome.ok and outcome.text == "远端结构化结论"
          and outcome.data.get("schema") == "agent-stack.a2a.handoff.v1"
          and outcome.data.get("branch") == "b1"
          and len(outcome.data_parts) == 1
          and len(outcome.file_parts) == 1
          and outcome.file_parts[0]["name"] == "report.md",
          str(outcome))
    row = outcome.ledger_row()
    check("ledger_row 含结构化计数与键名",
          row["data_parts"] == 1 and row["file_parts"] == 1
          and "branch" in row["data_keys"], str(row))

    stream_captured = {}

    def fake_stream(card, text, **kw):
        stream_captured.update(kw)
        return A2A.A2AResult(card_name="fake", task_id="task-s",
                             state="completed", text="流式远端结论")

    fake_card = SimpleNamespace(
        name="fake", supports_streaming=True, declares_oauth=False)
    stream_cfg = AD.DelegateConfig(
        name="stream-delegate", card_url="http://127.0.0.1:1",
        skill="", stream=True, timeout_s=5, poll_attempts=0)
    with patch.object(AD.A2A, "fetch_card", return_value=fake_card), \
            patch.object(AD.A2A, "send_task_stream", side_effect=fake_stream):
        stream_outcome = AD.run_delegation(
            stream_cfg, UNIT, sleep=lambda s: None)
    check("_send_or_stream 把契约 data 透传给 send_task_stream",
          stream_outcome.ok
          and stream_captured.get("data", {}).get("schema")
          == "agent-stack.a2a.delegation.v1"
          and stream_captured.get("data", {}).get("write_set")
          == contract["write_set"], str(stream_captured)[:300])
    check("DelegationOutcome 旧构造默认空结构化字段",
          AD.DelegationOutcome(ok=True).data == {}
          and AD.DelegationOutcome(ok=True).data_parts == []
          and AD.DelegationOutcome(ok=True).file_parts == [])
finally:
    delegate_server.shutdown()

print("\n[E] a2a_endpoint：终态 Topic 交付清单进入结构化 Artifact")
from agent_stack.apps import a2a_endpoint as AE                   # noqa: E402
from agent_stack.contracts import TopicPhase                      # noqa: E402
_topic = SimpleNamespace(name="t-demo", phase=TopicPhase.CLOSED.value,
                         terminal_outcome="succeeded", closed_reason="")
_payload = {
    "outcome": "succeeded", "goal": "交付综合报告",
    "summary": "## 结论\n完成交付",
    "completeness": {"status": "complete", "complete": True},
    "verify": {"ok": True, "detail": "验收通过"},
    "artifacts": [{"path": "report.md", "bytes": 12,
                   "sha256": "abc", "source": "report"}],
}
with patch.object(AE, "_delivery_payload", return_value=_payload):
    _view = AE._topic_view(_topic, store=None)
_art = (_view.get("artifacts") or [{}])[0]
check("终态视图 artifact 携带结构化 data 与 files",
      _art.get("data", {}).get("outcome") == "succeeded"
      and _art.get("data", {}).get("completeness", {}).get("status")
      == "complete"
      and _art.get("files", [{}])[0].get("path") == "report.md"
      and _art.get("summary") == "## 结论\n完成交付", str(_art))
_task = SRV.build_task(_view, v1=True, include_artifacts=True)
_parts = _task["artifacts"][0]["parts"]
_bundle = W.extract_parts(_parts)
check("服务端把端点交付清单渲染为 TextPart + DataPart",
      len(_bundle["texts"]) == 1
      and "report.md" in _bundle["texts"][0]
      and len(_bundle["data"]) == 1
      and _bundle["data"][0].get("files", [{}])[0].get("sha256") == "abc"
      and _bundle["data"][0].get("artifactCount") == 1,
      str(_bundle)[:400])

print(f"\n全部通过（{_ok} 项）")
