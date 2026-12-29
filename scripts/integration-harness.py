#!/usr/bin/env python3
"""integration_harness —— 本地离线联调 harness（独立原型，不改仓库源码）。

目标：用标准库 + 仓库现有模块，在本机临时目录里把几条跨组件协议链路串起来：
  1. gateway Agent Card 发布/鉴权声明/缺失必填面 503；
  2. Slack Events API / Slash Command 与 GitHub webhook 的 v0 / sha256
     验签、challenge、event_id / X-GitHub-Delivery 重放幂等；
  3. A2A client（拉卡 → message/send → tasks/get → pushNotificationConfig）
     与 gateway /v1/a2a/push 回调接收、duplicate 判重，以及 gateway
     A2A 服务端 JSON-RPC 入口（SendMessage/GetTask/CancelTask/ListTasks）
     的自环联调；
  4. transactional outbox 的幂等入队、claim 预增 attempts、指数退避、
     重试上限转 dead。
无外网、无第三方依赖、不提交、不写仓库文件；运行结束清理临时目录。
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.environ.get("AGENT_STACK_REPO")
             or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(ROOT / "src"))

TMP = Path(tempfile.mkdtemp(prefix="stack-integration-harness-"))
os.environ["AGENT_STACK_HOME"] = str(TMP / "home")
os.environ["AGENT_STACK_TOPICS"] = str(TMP / "topics")
os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
os.environ["AGENT_STACK_A2A_PUSH_LEDGER"] = str(TMP / "a2a-push.jsonl")
os.environ["AGENT_STACK_A2A_SENT_TASKS"] = str(TMP / "a2a-sent-tasks.json")
# 离线 harness 的回调 URL 是随机回环端口；生产默认 SSRF 拒绝由单测覆盖。
os.environ["AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS"] = "1"
os.environ["AGENT_STACK_TRIGGER_LEDGER"] = str(TMP / "trigger-ledger.jsonl")
os.environ["AGENT_STACK_LEDGER_ROTATION"] = "off"
os.environ.pop("AGENT_STACK_A2A_CLIENT", None)
os.environ["HARNESS_SLACK_SECRET"] = "slack-test-secret"
os.environ["HARNESS_GH_SECRET"] = "gh-test-secret"
os.environ["HARNESS_GW_TOKEN"] = "gateway-test-token"

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways import mcp as MCP                        # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A        # noqa: E402
from agent_stack.gateways.external import a2a_push as PUSH         # noqa: E402
from agent_stack.gateways.external import agent_card as CARD       # noqa: E402
from agent_stack.store import delivery_outbox as OUTBOX            # noqa: E402

OK = 0
BAD: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global OK
    if cond:
        OK += 1
        print(f"  ok  {name}")
    else:
        BAD.append(name)
        print(f"  FAIL {name}: {detail}")
    return bool(cond)


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_harness", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _json_call(url, *, method="POST", payload=None, raw=None, headers=None,
               token=""):
    """返回 (status, json_or_text, elapsed_s)。"""
    data = raw if raw is not None else (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None else None)
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw_body = resp.read()
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        status = int(exc.code)
    elapsed = time.monotonic() - started
    text = raw_body.decode("utf-8", "replace")
    try:
        return status, json.loads(text or "{}"), elapsed
    except ValueError:
        return status, text, elapsed


class FakeA2A(BaseHTTPRequestHandler):
    hits: list[dict] = []

    def log_message(self, *args):
        pass

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.strip("/") == ".well-known/agent-card.json":
            base = f"http://127.0.0.1:{self.server.server_address[1]}"
            self._send_json({
                "name": "remote-harness",
                "description": "offline fake A2A agent",
                "url": base + "/rpc",
                "version": "1.0.0",
                "capabilities": {"streaming": False,
                                 "pushNotifications": True},
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["text/plain"],
                "skills": [{"id": "analyze", "name": "analyze",
                            "tags": ["analysis"]}],
            })
            return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.hits.append(payload)
        method = payload.get("method")
        if method == "message/send":
            self._send_json({"jsonrpc": "2.0", "id": payload.get("id"),
                             "result": {"kind": "task", "id": "task-h1",
                                        "contextId": "ctx-h1",
                                        "status": {"state": "working"}}})
            return
        if method == "tasks/get":
            self._send_json({"jsonrpc": "2.0", "id": payload.get("id"),
                             "result": {"kind": "task", "id": "task-h1",
                                        "contextId": "ctx-h1",
                                        "status": {"state": "completed",
                                                   "message": {
                                                       "role": "agent",
                                                       "parts": [{
                                                           "kind": "text",
                                                           "text": "analyzed"}]}},
                                        "artifacts": []}})
            return
        self._send_json({"jsonrpc": "2.0", "id": payload.get("id"),
                         "error": {"code": -32601, "message": "unknown"}})


def _slack_sig(secret: str, ts: str, raw: bytes) -> str:
    base = b"v0:" + ts.encode() + b":" + raw
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def _gh_sig(secret: str, raw: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw,
                                hashlib.sha256).hexdigest()


def _check_agent_card(gw_url: str, token: str) -> None:
    """[1] Agent Card 缺省 503、声明 bearer 后 200 且字段完整。"""
    os.environ.pop("AGENT_STACK_CARD_DESCRIPTION", None)
    os.environ.pop("AGENT_STACK_CARD_URL", None)
    code, body, _ = _json_call(gw_url + "/.well-known/agent-card.json",
                               method="GET", token=token)
    check("缺少 description/url 时 card 明确 503 不编造", code == 503,
          f"{code} {body}")
    os.environ["AGENT_STACK_CARD_DESCRIPTION"] = "harness gateway"
    os.environ["AGENT_STACK_CARD_URL"] = gw_url
    os.environ["AGENT_STACK_CARD_SECURITY"] = "bearer"
    code, body, _ = _json_call(gw_url + "/.well-known/agent-card.json",
                               method="GET", token=token)
    check("声明 bearer 且 gateway 配 token 时 card 200",
          code == 200 and body.get("securitySchemes", {}).get(
              "bearer", {}).get("scheme") == "bearer", f"{code} {body}")
    check("card 声明已实现的 JSON-RPC 任务入口且不冒充流式/push",
          isinstance(body, dict)
          and body.get("capabilities") == {}
          and body.get("supportedInterfaces") == [{
              "url": gw_url + "/v1/a2a",
              "protocolBinding": "JSONRPC",
              "protocolVersion": CARD.A2A_PROTOCOL_VERSION}],
          str({k: body.get(k) for k in
               ("capabilities", "supportedInterfaces", "url")}))
    check("card 含 v1.0.1 必填发现字段并保留旧 url/security",
          body.get("protocolVersion") == CARD.A2A_PROTOCOL_VERSION
          and isinstance(body.get("defaultInputModes"), list)
          and isinstance(body.get("defaultOutputModes"), list)
          and isinstance(body.get("skills"), list)
          and body.get("url") == gw_url
          and isinstance(body.get("securityRequirements"), list)
          and body.get("securityRequirements") == body.get("security"),
          str(body))


def _check_slack(gw_url: str, token: str) -> None:
    """[2] Slack URL 校验、事件幂等、坏签名 401、slash form。"""
    slack_ts = str(int(time.time()))
    challenge_body = json.dumps({"type": "url_verification",
                                 "challenge": "harness-challenge"}).encode()
    code, body, _ = _json_call(
        gw_url + "/v1/triggers/slack-hook", raw=challenge_body, token=token,
        headers={"Content-Type": "application/json",
                 "X-Slack-Request-Timestamp": slack_ts,
                 "X-Slack-Signature": _slack_sig(
                     os.environ["HARNESS_SLACK_SECRET"], slack_ts,
                     challenge_body)})
    check("url_verification 验签后回 challenge",
          code == 200 and body.get("challenge") == "harness-challenge",
          f"{code} {body}")
    event = {"type": "event_callback", "event_id": "Ev-harness-1",
             "team_id": "T1", "event": {
                 "type": "app_mention", "user": "U1", "channel": "C1",
                 "ts": "1.1", "text": "<@U1> 汇总构建失败原因"}}
    raw = json.dumps(event, ensure_ascii=False).encode("utf-8")
    sig = _slack_sig(os.environ["HARNESS_SLACK_SECRET"], slack_ts, raw)
    hdrs = {"X-Slack-Request-Timestamp": slack_ts, "X-Slack-Signature": sig}
    code1, body1, el1 = _json_call(gw_url + "/v1/triggers/slack-hook",
                                   raw=raw, token=token, headers=hdrs)
    check("合法 Slack event_callback 受理并建 topic",
          code1 == 200 and body1.get("created") is True, f"{code1} {body1}")
    check("Slack Events 响应在 3 秒确认窗内", el1 < 3.0, f"{el1:.3f}s")
    code2, body2, _ = _json_call(gw_url + "/v1/triggers/slack-hook",
                                 raw=raw, token=token, headers=hdrs)
    check("同 event_id 重投命中幂等（created=False）",
          code2 == 200 and body2.get("created") is False
          and body2.get("topic") == body1.get("topic"),
          f"{code2} {body2}")
    bad_code, bad_body, _ = _json_call(
        gw_url + "/v1/triggers/slack-hook", raw=raw, token=token,
        headers={"X-Slack-Request-Timestamp": slack_ts,
                 "X-Slack-Signature": "v0=dead"})
    check("Slack 签名不符 fail-closed 401", bad_code == 401,
          f"{bad_code} {bad_body}")
    form = urllib.parse.urlencode({
        "command": "/agent", "text": "检查发布流水线",
        "user_id": "U1", "channel_id": "C1", "trigger_id": "trig-1"})
    form_raw = form.encode()
    code, body, _ = _json_call(
        gw_url + "/v1/triggers/slack-hook", raw=form_raw, token=token,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "X-Slack-Request-Timestamp": slack_ts,
                 "X-Slack-Signature": _slack_sig(
                     os.environ["HARNESS_SLACK_SECRET"], slack_ts, form_raw)})
    check("Slack slash form 验签后 ephemeral 明说",
          code == 200 and body.get("response_type") == "ephemeral",
          f"{code} {body}")


def _check_github(gw_url: str, token: str) -> None:
    """[3] GitHub webhook 验签、delivery 幂等、坏签名 401。"""
    gh = {"action": "opened", "repository": {"full_name": "acme/repo"},
          "issue": {"number": 7, "title": "修复 CI 失败",
                    "body": "失败日志见附件", "updated_at": "2026-12-29T00:00:00Z",
                    "user": {"login": "octo"}, "labels": []}}
    gh_raw = json.dumps(gh, ensure_ascii=False).encode()
    gh_hdrs = {"X-Hub-Signature-256": _gh_sig(
        os.environ["HARNESS_GH_SECRET"], gh_raw),
        "X-GitHub-Event": "issues", "X-GitHub-Delivery": "delivery-1"}
    code, body, _ = _json_call(gw_url + "/v1/triggers/gh-hook", raw=gh_raw,
                               token=token, headers=gh_hdrs)
    check("GitHub issues 验签受理", code == 200 and body.get("created"),
          f"{code} {body}")
    code2, body2, _ = _json_call(gw_url + "/v1/triggers/gh-hook", raw=gh_raw,
                                 token=token, headers=gh_hdrs)
    check("同 X-GitHub-Delivery 重投幂等",
          code2 == 200 and body2.get("created") is False,
          f"{code2} {body2}")
    code3, _, _ = _json_call(
        gw_url + "/v1/triggers/gh-hook", raw=gh_raw, token=token,
        headers={"X-Hub-Signature-256": "sha256=dead",
                 "X-GitHub-Event": "issues",
                 "X-GitHub-Delivery": "delivery-1"})
    check("GitHub 签名不符 401", code3 == 401, str(code3))


def run_gateway_checks(gw_url: str, token: str) -> None:
    print("[1] Agent Card / 鉴权声明")
    _check_agent_card(gw_url, token)
    print("[2] Slack Events API / Slash Command")
    _check_slack(gw_url, token)
    print("[3] GitHub webhook 签名与 delivery 幂等")
    _check_github(gw_url, token)


def run_a2a_checks(gw_url: str, remote_url: str, token: str) -> None:
    print("[4] A2A client ↔ push receiver")
    card = A2A.fetch_card(remote_url)
    check("fetch_card 校验并通过", card.name == "remote-harness",
          card.name)
    before = len(FakeA2A.hits)
    try:
        A2A.send_task(card, "analyze", skill_id="missing")
        raised = False
    except A2A.A2AClientError as exc:
        raised = exc.kind == "unknown_skill"
    check("未声明 skill 联网前拒绝",
          raised and len(FakeA2A.hits) == before, str(len(FakeA2A.hits)))
    push_url = gw_url + "/v1/a2a/push"
    result = A2A.send_task(
        card, "analyze build logs", skill_id="analyze",
        push_notification={"url": push_url,
                           "token_env": "HARNESS_GW_TOKEN"})
    check("message/send 归一化 working 状态",
          result.state == "working" and result.task_id == "task-h1",
          str(result))
    sent = next((h for h in FakeA2A.hits
                 if h.get("method") == "message/send"
                 and h.get("params", {}).get("configuration")), {})
    pcfg = (sent.get("params", {}).get("configuration", {})
            .get("pushNotificationConfig", {}))
    check("pushNotificationConfig 带 url+token",
          pcfg.get("url") == push_url
          and pcfg.get("token") == token, str(pcfg))
    got = A2A.get_task(card, "task-h1")
    check("tasks/get 归一化 completed+text",
          got.completed and got.text == "analyzed", str(got))
    push_body = {"kind": "status-update", "taskId": "task-h1",
                 "contextId": "ctx-h1",
                 "status": {"state": "completed"}}
    code, body, _ = _json_call(push_url, payload=push_body, token=token)
    check("gateway push 回调验权后落账",
          code == 200 and body.get("duplicate") is False, f"{code} {body}")
    code2, body2, _ = _json_call(push_url, payload=push_body, token=token)
    check("push 同事件重放 duplicate 不重复落账",
          code2 == 200 and body2.get("duplicate") is True,
          f"{code2} {body2}")
    code3, _, _ = _json_call(push_url, payload=push_body)
    check("push 回调无 token 401", code3 == 401, str(code3))
    unknown_body = {
        "statusUpdate": {
            "taskId": "task-not-sent",
            "status": {"state": "completed"},
        }
    }
    code4, body4, _ = _json_call(
        push_url, payload=unknown_body, token=token)
    check("未归属 taskId 的 v1 回调 403",
          code4 == 403 and "taskId" in str(body4), f"{code4} {body4}")
    camel_body = {
        "statusUpdate": {
            "taskId": "task-h1",
            "contextId": "ctx-h1",
            "status": {"state": "completed"},
        }
    }
    code5, body5, _ = _json_call(
        push_url, payload=camel_body, token=token)
    check("v1 statusUpdate 嵌套事件可受理并幂等",
          code5 == 200 and body5.get("duplicate") is True,
          f"{code5} {body5}")
    rows = PUSH.read_push_events(limit=10)
    check("push 账本只留一行", len(rows) == 1, str(len(rows)))


def run_a2a_server_checks(gw_url: str, token: str) -> None:
    print("[7] A2A server JSON-RPC 任务入口")
    saved = {k: os.environ.get(k) for k in (
        "AGENT_STACK_CARD_DESCRIPTION", "AGENT_STACK_CARD_URL",
        "AGENT_STACK_CARD_A2A_URL")}
    os.environ["AGENT_STACK_CARD_DESCRIPTION"] = "integration-harness A2A server"
    os.environ["AGENT_STACK_CARD_URL"] = gw_url
    os.environ.pop("AGENT_STACK_CARD_A2A_URL", None)
    try:
        card = A2A.fetch_card(gw_url, token_env="HARNESS_GW_TOKEN")
        check("card 声明 /v1/a2a JSONRPC 接口",
              card.supported_interfaces == [{
                  "url": gw_url + "/v1/a2a",
                  "protocolBinding": "JSONRPC",
                  "protocolVersion": CARD.A2A_PROTOCOL_VERSION}],
              str(card.supported_interfaces))
        sent = A2A.send_task(card, "集成 harness A2A 服务端任务",
                             token_env="HARNESS_GW_TOKEN")
        check("client send_task 走服务端 v1 SendMessage",
              bool(sent.task_id) and sent.state == "TASK_STATE_SUBMITTED",
              str(sent))
        got = A2A.get_task(card, sent.task_id, token_env="HARNESS_GW_TOKEN")
        check("client get_task 轮询任务状态",
              got.task_id == sent.task_id
              and got.state == "TASK_STATE_SUBMITTED", str(got))
        code, body, _ = _json_call(
            gw_url + "/v1/a2a",
            payload={"jsonrpc": "2.0", "id": 2, "method": "CancelTask",
                     "params": {"id": sent.task_id}}, token=token)
        state = ((body.get("result") or {}).get("status")
                 or {}).get("state") if isinstance(body, dict) else ""
        check("CancelTask 关闭任务返回 CANCELED",
              state == "TASK_STATE_CANCELED", f"{code} {body}")
        code, body, _ = _json_call(
            gw_url + "/v1/a2a",
            payload={"jsonrpc": "2.0", "id": 3, "method": "ListTasks",
                     "params": {"pageSize": 10}}, token=token)
        result = (body or {}).get("result") or {} \
            if isinstance(body, dict) else {}
        check("ListTasks 返回 tasks/nextPageToken/pageSize/totalSize",
              code == 200
              and isinstance(result.get("tasks"), list)
              and result.get("nextPageToken") == ""
              and result.get("pageSize") == 10
              and isinstance(result.get("totalSize"), int),
              f"{code} {str(body)[:200]}")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _outbox_backoff_and_dead_checks() -> None:
    row = OUTBOX.enqueue("topic-h", outcome="succeeded", request_id="r1",
                         reply_to="local", summary="done", max_attempts=3)
    check("首次入队 queued attempts=0",
          row.get("state") == OUTBOX.QUEUED and row.get("attempts") == 0,
          str(row))
    same = OUTBOX.enqueue("topic-h", outcome="succeeded", request_id="r1",
                          reply_to="local", summary="done", max_attempts=3)
    check("同幂等键重复入队返回同一行", same.get("id") == row.get("id"),
          f"{same.get('id')} vs {row.get('id')}")
    item = row["id"]
    c1 = OUTBOX.claim(item, owner="harness")
    check("claim 预增 attempts 并进入 sending",
          c1 and c1.get("attempts") == 1 and c1.get("state") == OUTBOX.SENDING,
          str(c1))
    token1 = (c1 or {}).get("delivery_lease", {}).get("token", "")
    r1 = OUTBOX.mark_attempt(item, "boom", lease_token=token1)
    check("失败回 queued 并设置退避时间",
          r1.get("state") == OUTBOX.QUEUED and r1.get("attempts") == 1
          and (r1.get("next_attempt_ts") or 0) > time.time(),
          str(r1))
    early = OUTBOX.claim(item, owner="harness")
    check("退避未到非强制 claim 拒绝", early is None, str(early))
    c2 = OUTBOX.claim(item, owner="harness", force=True)
    token2 = (c2 or {}).get("delivery_lease", {}).get("token", "")
    OUTBOX.mark_attempt(item, "boom2", lease_token=token2)
    c3 = OUTBOX.claim(item, owner="harness", force=True)
    token3 = (c3 or {}).get("delivery_lease", {}).get("token", "")
    r3 = OUTBOX.mark_attempt(item, "boom3", lease_token=token3)
    check("超过 max_attempts 转 dead 保留 last_error",
          r3.get("state") == OUTBOX.DEAD and r3.get("attempts") == 3
          and r3.get("last_error") == "boom3" and r3.get("dead_at"),
          str(r3))


def _outbox_error_classification_checks() -> None:
    rate_row = OUTBOX.enqueue(
        "topic-h-rate", outcome="failed", request_id="r-rate",
        reply_to="local", summary="rate", max_attempts=5)
    rate_claim = OUTBOX.claim(rate_row["id"], owner="harness")
    before_rate = time.time()
    rate_out = OUTBOX.mark_attempt(
        rate_row["id"], "rate limited",
        lease_token=rate_claim["delivery_lease"]["token"],
        status_code=429, headers={"Retry-After": "30"})
    check("429 Retry-After 分类为延迟退避",
          rate_out.get("state") == OUTBOX.QUEUED
          and rate_out.get("last_error_category")
          == OUTBOX.ERROR_DELAYED
          and float(rate_out.get("last_retry_after_s") or 0) == 30.0
          and float(rate_out.get("next_attempt_ts") or 0)
          >= before_rate + 29, str(rate_out))

    bad_row = OUTBOX.enqueue(
        "topic-h-4xx", outcome="failed", request_id="r-4xx",
        reply_to="local", summary="bad", max_attempts=5)
    bad_claim = OUTBOX.claim(bad_row["id"], owner="harness")
    bad_out = OUTBOX.mark_attempt(
        bad_row["id"], "forbidden",
        lease_token=bad_claim["delivery_lease"]["token"],
        status_code=403)
    check("403 不可重试错误立即 dead",
          bad_out.get("state") == OUTBOX.DEAD
          and bad_out.get("last_error_category")
          == OUTBOX.ERROR_NON_RETRYABLE
          and bool(bad_out.get("dead_ts")), str(bad_out))

    metrics = OUTBOX.dead_letter_metrics()
    check("死信指标含分类、年龄与时钟跳变计数",
          metrics.get("dead_letters") >= 2
          and metrics["dead_by_error_category"].get(
              OUTBOX.ERROR_NON_RETRYABLE) >= 1
          and "oldest_dead_age_s" in metrics
          and "clock_jumps" in metrics, str(metrics))


def _outbox_clock_jump_check() -> None:
    OUTBOX.detect_wall_clock_jump(
        reset=True, now=1000.0, monotonic_now=100.0)
    jump = OUTBOX.detect_wall_clock_jump(
        now=1600.0, monotonic_now=101.0)
    clock_row = OUTBOX.enqueue(
        "topic-h-clock", outcome="failed", request_id="r-clock",
        reply_to="local", summary="clock")
    clock_claim = OUTBOX.claim(clock_row["id"], owner="harness")
    check("墙钟大跳变只留痕不改状态机",
          jump.get("detected") is True
          and clock_claim is not None
          and clock_claim.get("state") == OUTBOX.SENDING
          and clock_claim.get("clock_jump_count") == 1,
          f"{jump} {clock_claim}")


def run_outbox_checks() -> None:
    print("[5] outbox 幂等/退避/死信")
    _outbox_backoff_and_dead_checks()
    _outbox_error_classification_checks()
    _outbox_clock_jump_check()


def run_protocol_compat_checks() -> None:
    print("[6] A2A v1.0.1 / MCP 2026-07-28 离线协议面")
    v1_card = CARD.descriptor_to_card({
        "name": "harness-v1",
        "url": "http://127.0.0.1:1/rpc",
        "description": "offline",
        "supported_interfaces": [{
            "url": "http://127.0.0.1:1/rpc",
        }],
    })
    check("Agent Card 显式接口补全并通过一致性",
          v1_card["protocolVersion"] == CARD.A2A_PROTOCOL_VERSION
          and v1_card["supportedInterfaces"][0]["protocolBinding"]
          == CARD.A2A_JSONRPC_BINDING
          and CARD.card_field_consistency_problems(v1_card) == [],
          str(v1_card))

    remote_v1 = A2A.validate_card({
        "name": "harness-remote-v1",
        "url": "http://127.0.0.1:1/rpc",
        "protocolVersion": "1.0.1",
        "supportedInterfaces": [{
            "url": "http://127.0.0.1:1/rpc",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0.1",
        }],
        "skills": [],
    })
    check("client v1 方法/版本头协商",
          A2A._rpc_method(remote_v1, "message/send") == "SendMessage"
          and A2A._rpc_headers(remote_v1)["A2A-Version"] == "1.0.1",
          str(remote_v1))

    mode, version = MCP._normalize_protocol(
        "harness-mcp", {"protocol": "2026-07-28"})
    check("MCP 2026-07-28 归一为 stateless",
          mode == MCP.PROTOCOL_MODE_STATELESS
          and version == MCP.STATELESS_PROTOCOL_VERSION,
          f"{mode} {version}")
    cfg = MCP.load_mcp_servers({"mcp_servers": {"harness-http": {
        "url": "http://127.0.0.1:1/mcp",
        "protocol": "stateless",
    }}})["harness-http"]
    client = MCP.McpHttpClient(cfg)
    headers = client._request_headers(
        rpc_method="tools/call", rpc_name="echo")
    meta = client._request_meta("tools/call", {"name": "echo"})["_meta"]
    check("stateless 每请求头和 _meta 齐备且无 session",
          headers["MCP-Protocol-Version"] == MCP.STATELESS_PROTOCOL_VERSION
          and headers["Mcp-Method"] == "tools/call"
          and headers["Mcp-Name"] == "echo"
          and "Mcp-Session-Id" not in headers
          and meta["io.modelcontextprotocol/protocolVersion"]
          == MCP.STATELESS_PROTOCOL_VERSION,
          f"{headers} {meta}")


def main() -> int:
    LIM.LIMITS_FILE = TMP / "limits.json"
    LIM.AUDIT_LOG = TMP / "limits-audit.jsonl"
    for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                 "HERMES_WORKER", "HERMES_MANAGER"):
        setattr(LIM, attr, TMP / f"{attr}.absent")
    LIM.LIMITS_FILE.write_text(json.dumps(
        {"external": {}, "unit": {"intake_cutover": True},
         "__pad": "x" * 64}), encoding="utf-8")
    cfg_path = TMP / "triggers.json"
    cfg_path.write_text(json.dumps({"triggers": [
        {"name": "slack-hook", "kind": "webhook",
         "secret_env": "HARNESS_SLACK_SECRET", "signature_scheme": "slack",
         "slack_slash_commands": ["/agent"]},
        {"name": "gh-hook", "kind": "webhook",
         "secret_env": "HARNESS_GH_SECRET", "signature_scheme": "github",
         "github_events": ["issues"]},
    ]}), encoding="utf-8")
    remote = ThreadingHTTPServer(("127.0.0.1", 0), FakeA2A)
    threading.Thread(target=remote.serve_forever, daemon=True).start()
    remote_url = f"http://127.0.0.1:{remote.server_address[1]}"
    GW = _load_gateway()
    token = os.environ["HARNESS_GW_TOKEN"]
    gateway = GW.create_server("127.0.0.1", 0, token=token, verbose=False,
                               triggers_config=str(cfg_path))
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    gw_url = f"http://127.0.0.1:{gateway.server_address[1]}"
    try:
        run_gateway_checks(gw_url, token)
        run_a2a_checks(gw_url, remote_url, token)
        run_a2a_server_checks(gw_url, token)
        run_outbox_checks()
        run_protocol_compat_checks()
    finally:
        remote.shutdown()
        remote.server_close()
        gateway.shutdown()
        gateway.server_close()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\nPASS {OK} / FAIL {len(BAD)}")
    if BAD:
        print("失败项：" + ", ".join(BAD))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
