#!/usr/bin/env python3
"""integration_harness —— 本地离线联调 harness（独立原型，不改仓库源码）。

目标：用标准库 + 仓库现有模块，在本机临时目录里把几条跨组件协议链路串起来：
  1. gateway Agent Card 发布/鉴权声明/缺失必填面 503；
  2. Slack Events API / Slash Command 与 GitHub webhook 的 v0 / sha256
     验签、challenge、event_id / X-GitHub-Delivery 重放幂等；
  3. A2A client（拉卡 → message/send → tasks/get → pushNotificationConfig）
     与 gateway /v1/a2a/push 回调接收、duplicate 判重；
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
os.environ["AGENT_STACK_TRIGGER_LEDGER"] = str(TMP / "trigger-ledger.jsonl")
os.environ["AGENT_STACK_LEDGER_ROTATION"] = "off"
os.environ.pop("AGENT_STACK_A2A_CLIENT", None)
os.environ["HARNESS_SLACK_SECRET"] = "slack-test-secret"
os.environ["HARNESS_GH_SECRET"] = "gh-test-secret"
os.environ["HARNESS_GW_TOKEN"] = "gateway-test-token"

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A        # noqa: E402
from agent_stack.gateways.external import a2a_push as PUSH         # noqa: E402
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


def run_gateway_checks(gw_url: str, token: str) -> None:
    print("[1] Agent Card / 鉴权声明")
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
    check("card 没有冒充未实现的任务协议能力",
          isinstance(body, dict) and "capabilities" not in body,
          str(body))

    print("[2] Slack Events API / Slash Command")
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

    print("[3] GitHub webhook 签名与 delivery 幂等")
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
    rows = PUSH.read_push_events(limit=10)
    check("push 账本只留一行", len(rows) == 1, str(len(rows)))


def run_outbox_checks() -> None:
    print("[5] outbox 幂等/退避/死信")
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
        run_outbox_checks()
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
