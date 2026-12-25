#!/usr/bin/env python3
"""swarm 复用第十三批：A2A client 侧（gateways/external/a2a_client.py）。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * 形状不对的 card 被当能力依据 → name/url/skills/capabilities 从严校验。
  * 给没宣称某 skill 的 agent 发活 → 联网前拒绝（服务器零命中作证）。
  * 超时/HTTP 错误/RPC error 被读成"完成了" → 一律抛带 kind 的错误。
  * 结果状态被臆造映射 → state 原样保留，非 completed 进 note 明说。
  * 远端结果绕过闸门进系统 → 归一化成 NormalizedRequest 走 api.submit，
    幂等键 a2a:<card>:<task> 重放落同一 topic。
  * 默认联网 → import 零请求；AGENT_STACK_A2A_CLIENT=off 硬拉闸。
本地假 HTTP 服务器（随机端口）+ 真临时 store，不连外网。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A        # noqa: E402
from agent_stack.store.topic import TopicStore                     # noqa: E402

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


TMP = Path(tempfile.mkdtemp(prefix="stack-a2a-"))
_SANDBOX = ("LIMITS_FILE", "AUDIT_LOG", "LIFE_CFG", "HERMES_CFG",
            "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")
LIM.LIMITS_FILE = TMP / "limits.json"
LIM.AUDIT_LOG = TMP / "limits-audit.jsonl"
for _a in _SANDBOX[2:]:
    setattr(LIM, _a, TMP / f"{_a}.absent")
LIM.LIMITS_FILE.write_text(json.dumps(
    {"external": {}, "unit": {"intake_cutover": True},
     "__pad": "x" * 64}), encoding="utf-8")
os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)
os.environ.pop("AGENT_STACK_A2A_CLIENT", None)

HITS: list[tuple[str, str, dict]] = []   # (method, path, headers)
CARD_MODE = {"mode": "ok"}               # ok/noname/badjson/404


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 静默
        pass

    def _send(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        HITS.append(("GET", self.path, dict(self.headers)))
        if self.path == "/.well-known/agent-card.json":
            mode = CARD_MODE["mode"]
            if mode == "404":
                return self._send(404, b'{"error":"nope"}')
            if mode == "badjson":
                return self._send(200, b"not json{")
            card = {
                "name": "remote-scout",
                "description": "远端侦察 agent",
                "url": f"http://127.0.0.1:{self.server.server_port}/a2a",
                "version": "1.2.3",
                "capabilities": {"streaming": True},
                "defaultInputModes": ["text/plain"],
                "skills": [{"id": "research", "name": "调研",
                            "tags": ["research"]},
                           {"id": "summarize", "name": "总结"}],
            }
            if mode == "noname":
                del card["name"]
            return self._send(200, json.dumps(card).encode())
        return self._send(404, b"{}")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        HITS.append(("POST", self.path, dict(self.headers)))
        if self.path == "/slow":
            time.sleep(3)  # 慢于客户端 1s 超时，裕量防负载误判
            return self._send(200, b"{}")
        if self.path != "/a2a":
            return self._send(404, b"{}")
        req = json.loads(raw.decode())
        method = req.get("method")
        text = ""
        try:
            text = req["params"]["message"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError):
            pass
        if "boom" in text:
            body = {"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32000, "message": "远端炸了"}}
        elif method == "message/send" and "direct" in text:
            body = {"jsonrpc": "2.0", "id": req.get("id"), "result": {
                "kind": "message", "role": "agent", "messageId": "m-1",
                "parts": [{"kind": "text", "text": "直接回复内容"}]}}
        elif method == "message/send":
            body = {"jsonrpc": "2.0", "id": req.get("id"), "result": {
                "kind": "task", "id": "task-42", "contextId": "ctx-7",
                "status": {"state": "completed"},
                "artifacts": [{"artifactId": "a1", "parts": [
                    {"kind": "text", "text": "调研结论第一段"},
                    {"kind": "file", "text": "不该冒充文本"},
                    {"kind": "text", "text": "第二段"}]}]}}
        elif method == "tasks/get":
            body = {"jsonrpc": "2.0", "id": req.get("id"), "result": {
                "kind": "task", "id": req["params"]["id"],
                "status": {"state": "working",
                           "message": {"role": "agent", "parts": [
                               {"kind": "text", "text": "还在跑"}]}}}}
        else:
            body = {"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32601, "message": "method not found"}}
        return self._send(200, json.dumps(body, ensure_ascii=False).encode())


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"

print("\n[A] fetch_card：拉取与形状校验")
check("import 后零联网（服务器零命中）", HITS == [])
card = A2A.fetch_card(BASE)
check("card 拉取+校验通过", card.name == "remote-scout"
      and card.skill_ids() == ["research", "summarize"]
      and card.capabilities == {"streaming": True}
      and card.url.endswith("/a2a")
      and card.source_url.endswith("/.well-known/agent-card.json"))
card2 = A2A.fetch_card(BASE + "/.well-known/agent-card.json")
check("直接给 well-known 全路径也认", card2.name == "remote-scout")
CARD_MODE["mode"] = "noname"
exc = _raises(lambda: A2A.fetch_card(BASE))
check("缺 name 的 card 拒绝", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "bad_shape", str(exc))
CARD_MODE["mode"] = "badjson"
exc = _raises(lambda: A2A.fetch_card(BASE))
check("非 JSON 响应拒绝", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "bad_shape", str(exc))
CARD_MODE["mode"] = "404"
exc = _raises(lambda: A2A.fetch_card(BASE))
check("HTTP 404 明确报错带 status", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "http" and exc.status == 404, str(exc))
CARD_MODE["mode"] = "ok"
exc = _raises(lambda: A2A.fetch_card("file:///etc/passwd"))
check("非 http/https scheme 联网前拒绝",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url", str(exc))
exc = _raises(lambda: A2A.fetch_card("http://user:pw@127.0.0.1:9"))
check("URL 带 userinfo 拒绝", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "bad_url", str(exc))
exc = _raises(lambda: A2A.validate_card(
    {"name": "x", "skills": [{"name": "无 id"}]}))
check("skill 缺 id 拒绝", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "bad_shape", str(exc))
exc = _raises(lambda: A2A.validate_card(
    {"name": "x", "capabilities": {"streaming": "yes"}}))
check("capabilities 非布尔拒绝", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "bad_shape", str(exc))

print("\n[B] send_task / get_task：按能力发任务")
before = len(HITS)
exc = _raises(lambda: A2A.send_task(card, "干活", skill_id="coding"))
check("未声明 skill 联网前拒绝（零新命中）",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "unknown_skill"
      and len(HITS) == before, str(exc))
res = A2A.send_task(card, "调研一下 X", skill_id="research")
check("message/send 归一化（task/state/artifacts 文本）",
      res.task_id == "task-42" and res.state == "completed"
      and res.completed and res.context_id == "ctx-7"
      and res.text == "调研结论第一段\n第二段", res.text)
res_msg = A2A.send_task(card, "direct 问一句")
check("同步 Message 回复归一化为 completed",
      res_msg.state == "completed" and res_msg.text == "直接回复内容")
exc = _raises(lambda: A2A.send_task(card, "boom 一下"))
check("JSON-RPC error 明确报错不伪造",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "rpc_error"
      and "远端炸了" in str(exc), str(exc))
res_get = A2A.get_task(card, "task-42")
check("tasks/get 状态原样保留 working",
      res_get.state == "working" and not res_get.completed
      and res_get.text == "还在跑")
no_url = A2A.validate_card({"name": "only-card"})
exc = _raises(lambda: A2A.send_task(no_url, "干活"))
check("card 无 url 端点拒绝发任务",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_shape", str(exc))

print("\n[C] 鉴权/超时/拉闸")
os.environ["A2A_TEST_TOKEN"] = "tok-123"
A2A.fetch_card(BASE, token_env="A2A_TEST_TOKEN")
check("token_env → Bearer 头", HITS[-1][2].get("Authorization") == "Bearer tok-123")
exc = _raises(lambda: A2A.fetch_card(BASE, token_env="A2A_TEST_MISSING"))
check("token 环境变量缺失联网前拒绝",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "missing_token",
      str(exc))
slow = A2A.RemoteCard(name="slow", url=BASE + "/slow")
exc = _raises(lambda: A2A.send_task(slow, "干活", timeout=1))
check("超时明确报错", isinstance(exc, A2A.A2AClientError)
      and exc.kind == "timeout", str(exc))
os.environ["AGENT_STACK_A2A_CLIENT"] = "off"
before = len(HITS)
exc = _raises(lambda: A2A.fetch_card(BASE))
check("拉闸后显式调用也拒绝且零联网",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "disabled"
      and len(HITS) == before, str(exc))
os.environ.pop("AGENT_STACK_A2A_CLIENT", None)

print("\n[D] 结果归一化进 intake 并受理")
req = A2A.result_to_intake(res)
check("NormalizedRequest 形状（来源/幂等键/标注）",
      req.submitted_by == "a2a:remote-scout"
      and req.request_id == "a2a:remote-scout:task-42"
      and req.source == "a2a" and "completed" in req.note
      and req.goal.startswith("调研结论第一段"))
req_working = A2A.result_to_intake(res_get, goal="跟进远端任务 task-42 的产出")
check("非 completed 状态进 note 明说不冒充",
      "working" in req_working.note)
exc = _raises(lambda: A2A.result_to_intake(
    A2A.A2AResult(card_name="x", task_id="t", state="failed", text="")))
check("无文本结果不生成空 intake",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_shape", str(exc))
store = TopicStore(root=TMP / "topics-a2a")
(TMP / "topics-a2a").mkdir(exist_ok=True)
r1 = A2A.dispatch_result(res, store=store)
r2 = A2A.dispatch_result(res, store=store)
check("dispatch 走 api.submit 建 topic 且重放幂等",
      r1.ok and r1.created and r2.ok and not r2.created
      and r1.topic == r2.topic, f"{r1} / {r2}")

server.shutdown()
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
