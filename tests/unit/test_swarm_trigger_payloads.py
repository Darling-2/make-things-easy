#!/usr/bin/env python3
"""triggers 平台 payload 归一化测试（Slack/Linear/GitHub，验签后）。

钉住的语义：声明 signature_scheme 后只认该平台事件形状，
通用 {id,title,body} 喂给平台源明确拒绝不误受理；结构合法
但不受理的事件（Slack bot/非消息、Linear remove/非 Issue、
GitHub ping/未处理类型/不受理 action）过滤返回 None；
Slack url_verification 验签后应答 challenge 不建 topic；
幂等键取平台稳定标识。真平台未联调，形状按公开文档钉住；
gateway 部分真 HTTP 随机端口。
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402

_ok = 0
_bad: list[str] = []

SECRET_ENV = "TRIG_PAYLOAD_TEST_SECRET"
SECRET = "-".join(["payload", "test", "value"])
GENERIC = {"id": "evt-1", "title": "处理告警事件", "body": "先定位再修复"}


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn) -> bool:
    try:
        fn()
    except TR.TriggerError:
        return True
    return False


def _digest(data: bytes) -> str:
    return hmac.new(SECRET.encode(), data, hashlib.sha256).hexdigest()


def _cfg(scheme: str, kind: str = "webhook") -> TR.TriggerConfig:
    return TR.TriggerConfig(name=f"src-{scheme or 'generic'}", kind=kind,
                            secret_env=SECRET_ENV,
                            signature_scheme=scheme)


def _slack_event(**event_over) -> dict:
    event = {"type": "app_mention", "user": "U1", "channel": "C1",
             "ts": "1700000000.1",
             "text": "<@UBOT> 修复支付链路延迟\n先定位根因再给方案"}
    event.update(event_over)
    return {"type": "event_callback", "event_id": "Ev123",
            "team_id": "T1", "event": event}


def _linear(**over) -> dict:
    payload = {"action": "create", "type": "Issue",
               "data": {"id": "issue-uuid-1", "title": "修复登录超时",
                        "description": "用户反馈登录转圈，先定位再修复",
                        "identifier": "ENG-42",
                        "url": "https://example.invalid/ENG-42",
                        "updatedAt": "2026-12-22T01:00:00Z",
                        "state": {"name": "Todo"},
                        "team": {"key": "ENG"}},
               "webhookTimestamp": int(time.time() * 1000)}
    payload.update(over)
    return payload


def unit_checks() -> None:
    print("[A] Slack 归一化")
    sl = _cfg("slack")
    req = TR.normalize(sl, _slack_event())
    check("app_mention 受理：目标剥 @提及、幂等键=event_id",
          req is not None and "修复支付链路延迟" in req.goal
          and "<@UBOT>" not in req.goal
          and req.request_id == "trigger:src-slack:Ev123",
          f"{req}")
    check("meta/note 带平台标识，reply_to 不编造 URL",
          req.meta["platform"] == "slack"
          and req.meta["channel"] == "C1" and req.meta["user"] == "U1"
          and "Slack app_mention" in req.note and req.reply_to == "")
    msg = TR.normalize(sl, _slack_event(type="message",
                                        text="跑一次全量回归并汇总失败"))
    check("message 事件受理", msg is not None and "全量回归" in msg.goal)
    check("bot 消息过滤（防自触发回环）",
          TR.normalize(sl, _slack_event(bot_id="B1")) is None)
    check("message_changed 子类型过滤",
          TR.normalize(sl, _slack_event(type="message",
                                        subtype="message_changed")) is None)
    check("非消息事件（reaction_added）过滤不报错",
          TR.normalize(sl, _slack_event(type="reaction_added")) is None)
    check("通用形状喂 slack 源明确拒绝",
          _raises(lambda: TR.normalize(sl, dict(GENERIC))))
    no_id = _slack_event()
    del no_id["event_id"]
    check("缺 event_id 拒绝（无法幂等）",
          _raises(lambda: TR.normalize(sl, no_id)))
    check("只有 @提及无正文拒绝",
          _raises(lambda: TR.normalize(sl, _slack_event(text="<@UBOT> "))))
    challenge = {"type": "url_verification", "challenge": "abc123"}
    check("url_verification 取 challenge 应答",
          TR.platform_challenge(sl, challenge) == "abc123")
    check("url_verification 不走任务归一化",
          _raises(lambda: TR.normalize(sl, challenge)))
    check("url_verification 缺 challenge 拒绝",
          _raises(lambda: TR.platform_challenge(
              sl, {"type": "url_verification"})))
    check("非 slack 源不认 challenge 形状",
          TR.platform_challenge(_cfg("linear"), challenge) is None)

    print("[B] Linear 归一化")
    ln = _cfg("linear")
    req = TR.normalize(ln, _linear())
    check("Issue create 受理：标题/正文/identifier/url 映射",
          req is not None and "修复登录超时" in req.goal
          and "ENG-42" in req.note
          and req.reply_to == "https://example.invalid/ENG-42"
          and req.meta["state"] == "Todo" and req.meta["team"] == "ENG",
          f"{req}")
    check("幂等键 = data.id+action+updatedAt",
          req.request_id
          == "trigger:src-linear:issue-uuid-1:create:2026-12-22T01:00:00Z")
    delivered = TR.normalize(ln, {**_linear(), "delivery_id": "del-9"})
    check("投递 id 优先作幂等键",
          delivered.request_id == "trigger:src-linear:del-9")
    check("Issue update 受理",
          TR.normalize(ln, _linear(action="update")) is not None)
    check("Issue remove 过滤不建任务",
          TR.normalize(ln, _linear(action="remove")) is None)
    check("非 Issue 类型（Comment）过滤",
          TR.normalize(ln, _linear(type="Comment")) is None)
    check("通用形状喂 linear 源明确拒绝",
          _raises(lambda: TR.normalize(ln, dict(GENERIC))))
    bad = _linear()
    bad["data"] = {"id": "x"}
    check("Issue 缺 title 拒绝",
          _raises(lambda: TR.normalize(ln, bad)))

    print("[C] GitHub 归一化")
    gh = _cfg("github")
    issue_payload = {
        "action": "opened",
        "issue": {"number": 7, "title": "修复导出崩溃", "body": "复现步骤见内",
                  "labels": [], "user": {"login": "dev"},
                  "html_url": "https://example.invalid/i/7",
                  "updated_at": "2026-12-22T00:00:00Z"},
        "repository": {"full_name": "o/r"}}
    req = TR.normalize(gh, issue_payload)
    check("issues 事件受理（形状推断）",
          req is not None and "修复导出崩溃" in req.goal
          and req.reply_to == "https://example.invalid/i/7")
    check("issues 不受理 action 过滤",
          TR.normalize(gh, {**issue_payload, "action": "closed"}) is None)
    pr_payload = {
        "github_event": "pull_request", "action": "opened",
        "number": 12,
        "pull_request": {"number": 12, "title": "加导出重试",
                         "body": "失败自动重试三次",
                         "user": {"login": "dev"},
                         "html_url": "https://example.invalid/pr/12",
                         "updated_at": "2026-12-22T02:00:00Z"},
        "repository": {"full_name": "o/r"}}
    req = TR.normalize(gh, pr_payload)
    check("pull_request opened 受理，幂等键带 pr 号",
          req is not None and "加导出重试" in req.goal
          and "#pr12:opened:" in req.request_id, f"{req}")
    check("pull_request closed 过滤（actions 口径）",
          TR.normalize(gh, {**pr_payload, "action": "closed"}) is None)
    push_payload = {
        "github_event": "push", "ref": "refs/heads/main",
        "after": "abc123", "deleted": False,
        "head_commit": {"message": "修复导出崩溃\n\n空指针守卫",
                        "url": "https://example.invalid/c/abc123"},
        "commits": [{"message": "修复导出崩溃\n\n空指针守卫"}],
        "pusher": {"name": "dev"},
        "repository": {"full_name": "o/r"}}
    req = TR.normalize(gh, push_payload)
    check("push 受理：标题取 head commit 首行、幂等键带 after",
          req is not None and "修复导出崩溃" in req.goal
          and req.request_id.endswith(":abc123")
          and req.meta["commits"] == 1, f"{req}")
    check("push 删分支过滤",
          TR.normalize(gh, {**push_payload, "deleted": True}) is None)
    check("ping 过滤（端点探活不建任务）",
          TR.normalize(gh, {"zen": "Keep it logically awesome.",
                            "hook_id": 1}) is None)
    check("未处理事件类型（star）过滤不报错",
          TR.normalize(gh, {"github_event": "star", "action": "created",
                            "repository": {"full_name": "o/r"}}) is None)
    check("通用形状喂 github 源明确拒绝",
          _raises(lambda: TR.normalize(gh, dict(GENERIC))))
    check("pull_request 缺 repository 拒绝",
          _raises(lambda: TR.normalize(
              gh, {k: v for k, v in pr_payload.items()
                   if k != "repository"})))

    print("[D] 配置与分发口径")
    check("github_issue + slack scheme 配置期拒绝（形状对不上）",
          _raises(lambda: TR.TriggerConfig(
              name="x", kind="github_issue", secret_env=SECRET_ENV,
              signature_scheme="slack")))
    generic = TR.TriggerConfig(name="plain", kind="webhook", allow_unsigned=True)
    req = TR.normalize(generic, dict(GENERIC))
    check("空 scheme 通用形状行为不变",
          req is not None and req.request_id == "trigger:plain:evt-1")


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_payloads", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url, *, payload, extra):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json",
               "Content-Type": "application/json",
               "Authorization": "Bearer tkn", **extra}
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode()), data
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(raw), data
        except ValueError:
            return int(exc.code), {}, data


def gateway_checks() -> None:
    print("[E] gateway 平台形状（真 HTTP，验签后归一化）")
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
        os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
        os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
        os.environ[SECRET_ENV] = SECRET
        LIM.LIMITS_FILE = tmp / "limits.json"
        LIM.AUDIT_LOG = tmp / "limits-audit.jsonl"
        for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                     "HERMES_WORKER", "HERMES_MANAGER"):
            setattr(LIM, attr, tmp / f"{attr}.absent")
        LIM.LIMITS_FILE.write_text(json.dumps(
            {"external": {}, "unit": {"intake_cutover": True},
             "__pad": "x" * 64}), encoding="utf-8")
        cfg_path = tmp / "triggers.json"
        cfg_path.write_text(json.dumps({"triggers": [
            {"name": "slack-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "slack"},
            {"name": "linear-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "linear"},
            {"name": "gh-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "github"},
        ]}), encoding="utf-8")
        gw = _load_gateway()
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                                  triggers_config=str(cfg_path))
        url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def slack_headers(raw: bytes) -> dict:
            ts = str(int(time.time()))
            return {"X-Slack-Signature":
                    "v0=" + _digest(f"v0:{ts}:".encode() + raw),
                    "X-Slack-Request-Timestamp": ts}

        try:
            payload = {"type": "url_verification", "challenge": "chal-1"}
            raw = json.dumps(payload).encode("utf-8")
            code, body, _ = _call(url + "/v1/triggers/slack-hook",
                                  payload=payload,
                                  extra=slack_headers(raw))
            check("slack url_verification 验签后应答 challenge 200",
                  code == 200 and body.get("challenge") == "chal-1",
                  f"{code} {body}")
            code, _, _ = _call(url + "/v1/triggers/slack-hook",
                               payload=payload,
                               extra={"X-Slack-Signature": "v0=" + "0" * 64,
                                      "X-Slack-Request-Timestamp":
                                      str(int(time.time()))})
            check("challenge 坏签名 401 不应答", code == 401, f"{code}")

            payload = _slack_event()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(url + "/v1/triggers/slack-hook",
                                  payload=payload,
                                  extra=slack_headers(raw))
            check("slack app_mention 受理 200 带幂等键",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:slack-hook:Ev123", f"{code} {body}")
            raw = json.dumps(GENERIC, ensure_ascii=False).encode("utf-8")
            code, _, _ = _call(url + "/v1/triggers/slack-hook",
                               payload=dict(GENERIC),
                               extra=slack_headers(raw))
            check("slack 源收到通用形状 400 不误受理",
                  code == 400, f"{code}")

            payload = _linear()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(
                url + "/v1/triggers/linear-hook", payload=payload,
                extra={"Linear-Signature": _digest(raw),
                       "Linear-Delivery": "ln-del-1"})
            check("linear Issue create 受理 200，幂等键=投递 id",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:linear-hook:ln-del-1", f"{code} {body}")
            payload = _linear(action="remove")
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(
                url + "/v1/triggers/linear-hook", payload=payload,
                extra={"Linear-Signature": _digest(raw)})
            check("linear remove 过滤 202 明说",
                  code == 202 and body.get("filtered"), f"{code} {body}")

            payload = {"ref": "refs/heads/main", "after": "def456",
                       "deleted": False,
                       "head_commit": {"message": "补导出重试测试",
                                       "url": "https://example.invalid/c/1"},
                       "commits": [{"message": "补导出重试测试"}],
                       "pusher": {"name": "dev"},
                       "repository": {"full_name": "o/r"}}
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(
                url + "/v1/triggers/gh-hook", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "push",
                       "X-GitHub-Delivery": "gh-del-1"})
            check("github push 受理 200（事件类型走头注入）",
                  code == 200 and body.get("ok")
                  and body.get("request_id") == "trigger:gh-hook:gh-del-1",
                  f"{code} {body}")
            payload = {"zen": "Keep it logically awesome.", "hook_id": 1}
            raw = json.dumps(payload).encode("utf-8")
            code, body, _ = _call(
                url + "/v1/triggers/gh-hook", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "ping"})
            check("github ping 过滤 202", code == 202
                  and body.get("filtered"), f"{code} {body}")
            raw = json.dumps(GENERIC, ensure_ascii=False).encode("utf-8")
            code, _, _ = _call(
                url + "/v1/triggers/gh-hook", payload=dict(GENERIC),
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}"})
            check("github 源收到通用形状 400 不误受理",
                  code == 400, f"{code}")
        finally:
            server.shutdown()
            server.server_close()


def main() -> int:
    unit_checks()
    gateway_checks()
    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
