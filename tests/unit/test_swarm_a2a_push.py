#!/usr/bin/env python3
"""swarm 复用第十八批：A2A push notification 服务端+客户端。

钉住的语义：
  * card 未声明 pushNotifications 却带 push 配置发任务 → 联网前
    拒绝（假服务器零命中），不假装远端会回调。
  * push url 非法 / token_env 指向空变量 → 联网前拒绝。
  * 声明了 push → configuration.pushNotificationConfig 带
    url+token（token 只从环境读）真发到远端。
  * gateway POST /v1/a2a/push 鉴权同现有面（无 token 401）、
    四种回调形状归一化进账本、形状非法 400 不落账、重放
    duplicate 不重复 append、文本密钥形状脱敏后落账。
假远端服务器 + 真 gateway（随机端口）双向，全程临时目录。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.external import a2a_client as A2A        # noqa: E402
from agent_stack.gateways.external import a2a_push as PUSH         # noqa: E402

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


TMP = Path(tempfile.mkdtemp(prefix="stack-a2a-push-"))
os.environ.pop("AGENT_STACK_A2A_CLIENT", None)
LEDGER = TMP / "a2a-push-events.jsonl"
os.environ[PUSH.LEDGER_ENV] = str(LEDGER)
os.environ["AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS"] = "1"
os.environ[PUSH.SENT_TASKS_ENV] = str(TMP / "a2a-sent-tasks.json")
# 本文件先钉旧回调形状；归属白名单的强制拒绝在新增专项用例中验证。
os.environ[PUSH.REQUIRE_OWNERSHIP_ENV] = "off"
PUSH_TOKEN = "push-" + "tok" * 4          # 动态构造避 privacy-scan 字面
os.environ["TEST_A2A_PUSH_TOKEN"] = PUSH_TOKEN
os.environ.pop("TEST_A2A_PUSH_MISSING", None)

# ── 假远端 A2A server：记录 message/send 参数 ─────────────────
REMOTE_HITS: list[dict] = []


class RemoteHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        REMOTE_HITS.append(payload)
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"),
                           "result": {"kind": "task", "id": "task-1",
                                      "contextId": "ctx-1",
                                      "status": {"state": "working"}}}
                          ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


remote = ThreadingHTTPServer(("127.0.0.1", 0), RemoteHandler)
threading.Thread(target=remote.serve_forever, daemon=True).start()
REMOTE_URL = f"http://127.0.0.1:{remote.server_address[1]}/a2a"

# ── 真 gateway（push 接收侧）──────────────────────────────────
spec = importlib.util.spec_from_file_location(
    "agent_gateway_push", ROOT / "scripts" / "agent-gateway.py")
GW = importlib.util.module_from_spec(spec)
spec.loader.exec_module(GW)
gateway = GW.create_server("127.0.0.1", 0, token=PUSH_TOKEN, verbose=False)
threading.Thread(target=gateway.serve_forever, daemon=True).start()
PUSH_URL = f"http://127.0.0.1:{gateway.server_address[1]}/v1/a2a/push"


def _post(url, payload, token=""):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url, method="POST", headers=headers,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def card(push: bool) -> A2A.RemoteCard:
    return A2A.validate_card({
        "name": "remote-x", "url": REMOTE_URL,
        "capabilities": {"pushNotifications": push},
        "skills": [{"id": "research", "name": "research"}]})


# ── 客户端：未声明 push 联网前拒绝 ────────────────────────────
exc = _raises(lambda: A2A.send_task(
    card(False), "查一下", push_notification={"url": PUSH_URL}))
check("card 未声明 push → unsupported 联网前拒绝",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "unsupported",
      str(exc))
check("拒绝时远端零命中", REMOTE_HITS == [], str(REMOTE_HITS))

exc = _raises(lambda: A2A.send_task(
    card(True), "查一下", push_notification={"url": "ftp://x/y"}))
check("push url 非 http → bad_url 拒绝",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url", str(exc))

exc = _raises(lambda: A2A.send_task(
    card(True), "查一下",
    push_notification={"url": PUSH_URL,
                       "token_env": "TEST_A2A_PUSH_MISSING"}))
check("token_env 空变量 → missing_token 拒绝",
      isinstance(exc, A2A.A2AClientError)
      and exc.kind == "missing_token", str(exc))
check("三连拒绝远端仍零命中", REMOTE_HITS == [], str(REMOTE_HITS))

# ── 客户端：声明 push 真带配置发送 ────────────────────────────
result = A2A.send_task(
    card(True), "查一下", skill_id="research",
    push_notification={"url": PUSH_URL,
                       "token_env": "TEST_A2A_PUSH_TOKEN"})
check("带 push 发送成功、状态原样 working",
      result.task_id == "task-1" and result.state == "working", str(result))
sent = REMOTE_HITS[-1]["params"]
cfg = sent.get("configuration", {}).get("pushNotificationConfig", {})
check("pushNotificationConfig 带 url+token",
      cfg.get("url") == PUSH_URL and cfg.get("token") == PUSH_TOKEN,
      str(cfg))

A2A.send_task(card(True), "不带 push")
check("不带 push 时无 configuration（行为不变）",
      "configuration" not in REMOTE_HITS[-1]["params"],
      str(REMOTE_HITS[-1]["params"]))

# ── 服务端：鉴权同现有面 ──────────────────────────────────────
event = {"kind": "status-update", "taskId": "task-1",
         "contextId": "ctx-1", "final": True,
         "status": {"state": "completed",
                    "message": {"role": "agent", "parts": [
                        {"kind": "text", "text": "查完了"}]}}}
code, _ = _post(PUSH_URL, event)
check("无 token 回调 → 401", code == 401, str(code))
code, _ = _post(PUSH_URL, event, token="wrong-" + "tok")
check("错 token 回调 → 401", code == 403 or code == 401, str(code))
check("未授权回调不落账", not LEDGER.exists())

# ── 服务端：归一化落账 + 重放幂等 ─────────────────────────────
code, body = _post(PUSH_URL, event, token=PUSH_TOKEN)
check("status-update 回调受理 200",
      code == 200 and body.get("state") == "completed"
      and body.get("final") is True and body.get("duplicate") is False,
      str(body))
code, body2 = _post(PUSH_URL, event, token=PUSH_TOKEN)
check("重放同事件 duplicate 不重复落账",
      code == 200 and body2.get("duplicate") is True
      and body2.get("event_id") == body.get("event_id"), str(body2))
rows = PUSH.read_push_events(task_id="task-1")
check("账本一行、文本归一化",
      len(rows) == 1 and rows[0]["text"] == "查完了"
      and rows[0]["kind"] == "status-update", str(rows))

# ── 服务端：其余形状 + 脱敏 + 非法拒绝 ────────────────────────
secret = "sk-" + "a" * 24
code, _ = _post(PUSH_URL, {
    "kind": "artifact-update", "taskId": "task-1",
    "artifact": {"artifactId": "art-1", "parts": [
        {"kind": "text", "text": f"结果 {secret}"}]}}, token=PUSH_TOKEN)
check("artifact-update 受理", code == 200, str(code))
rows = PUSH.read_push_events(task_id="task-1")
check("落账文本密钥已脱敏",
      len(rows) == 2 and secret not in rows[1]["text"]
      and "[REDACTED]" in rows[1]["text"], str(rows))

code, body = _post(PUSH_URL, {"jsonrpc": "2.0", "result": {
    "kind": "task", "id": "task-2",
    "status": {"state": "failed"}}}, token=PUSH_TOKEN)
check("JSON-RPC envelope 的 task 形状受理",
      code == 200 and body.get("state") == "failed", str(body))

before = len(PUSH.read_push_events(limit=1000))
for name, bad in (
        ("kind 不认识", {"kind": "mystery", "taskId": "t"}),
        ("缺 taskId", {"kind": "status-update",
                       "status": {"state": "working"}}),
        ("status 缺 state", {"kind": "status-update", "taskId": "t",
                             "status": {}})):
    code, _ = _post(PUSH_URL, bad, token=PUSH_TOKEN)
    check(f"非法回调 400：{name}", code == 400, str(code))
check("非法回调一律不落账",
      len(PUSH.read_push_events(limit=1000)) == before)

# ── 工作流 B：v1 camelCase、taskId 归属、per-task 凭据、SSRF 开关 ──
owned_path = TMP / "owned-sent-tasks.json"
owned_secret = "owned-" + "sec" * 5
PUSH.record_sent_task(
    "task-owned",
    push_config={
        "url": PUSH_URL,
        "authentication": {"schemes": ["Bearer"]},
    },
    credential=owned_secret,
    path=owned_path)
registry_raw = owned_path.read_text(encoding="utf-8")
check("发送账本只存凭据哈希不存明文",
      owned_secret not in registry_raw
      and PUSH._credential_digest(owned_secret) in registry_raw,
      registry_raw)

camel_payload = {
    "statusUpdate": {
        "taskId": "task-owned",
        "status": {"state": "completed"},
        "final": True,
    }
}
camel_row = PUSH.normalize_push_event(camel_payload)
check("v1 statusUpdate 嵌套事件归一为 status-update",
      camel_row["kind"] == "status-update"
      and camel_row["task_id"] == "task-owned"
      and camel_row["state"] == "completed", str(camel_row))
owned_event = PUSH.record_push_event(
    camel_payload,
    path=TMP / "owned-events.jsonl",
    require_task_ownership=True,
    allowed_task_ids={"task-owned"},
    expected_credentials={
        "task-owned": {
            "credential_sha256": PUSH._credential_digest(owned_secret),
            "schemes": ["Bearer"],
        }},
    auth_header=f"Bearer {owned_secret}")
check("归属+凭据正确的 v1 回调落账",
      owned_event.get("duplicate") is False
      and owned_event["task_id"] == "task-owned", str(owned_event))

try:
    PUSH.record_push_event(
        {"statusUpdate": {"taskId": "unknown-task",
                           "status": {"state": "completed"}}},
        path=TMP / "owned-events.jsonl",
        require_task_ownership=True,
        allowed_task_ids={"task-owned"},
        expected_credentials={
            "task-owned": {
                "credential_sha256": PUSH._credential_digest(owned_secret)}},
        auth_header=f"Bearer {owned_secret}")
    raise AssertionError("未知 taskId 应被归属白名单拒绝")
except PUSH.A2APushError as exc:
    check("未知 taskId 归属失败 → 403", exc.status_code == 403, str(exc))

try:
    PUSH.record_push_event(
        camel_payload,
        path=TMP / "owned-events.jsonl",
        require_task_ownership=True,
        allowed_task_ids={"task-owned"},
        expected_credentials={
            "task-owned": {
                "credential_sha256": PUSH._credential_digest(owned_secret)}},
        auth_header="Bearer wrong-secret")
    raise AssertionError("错误凭据应被拒绝")
except PUSH.A2APushError as exc:
    check("per-task 凭据失败 → 401", exc.status_code == 401, str(exc))

v1_config = A2A._push_config(card(True), {
    "id": "push-config-1",
    "taskId": "task-owned",
    "url": PUSH_URL,
    "authentication": {
        "schemes": ["Bearer"],
        "credentials_env": "TEST_A2A_PUSH_TOKEN",
    },
})
check("客户端 v1 push 配置带 id/taskId/authentication",
      v1_config["id"] == "push-config-1"
      and v1_config["taskId"] == "task-owned"
      and v1_config["authentication"]["schemes"] == ["Bearer"]
      and v1_config["authentication"]["credentials"] == PUSH_TOKEN
      and "token" not in v1_config, str(v1_config))
legacy_config = A2A._push_config(card(True), {
    "url": PUSH_URL, "token_env": "TEST_A2A_PUSH_TOKEN"})
check("旧 push 形状仍输出顶层 token",
      legacy_config.get("token") == PUSH_TOKEN
      and "authentication" not in legacy_config, str(legacy_config))

os.environ["AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS"] = "0"
try:
    A2A._validate_push_url("http://127.0.0.1:8080/push")
    raise AssertionError("默认拒绝 loopback push URL")
except A2A.A2AClientError as exc:
    check("loopback push URL 默认 SSRF 拒绝",
          exc.kind == "push_url_blocked", str(exc))
finally:
    os.environ["AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS"] = "1"

remote.shutdown()
gateway.shutdown()
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
