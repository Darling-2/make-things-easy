#!/usr/bin/env python3
"""triggers 签名变体测试（GitHub / Slack v0 / Linear，按源声明）。

钉住的语义：scheme 声明后头形状从严（不跨变体兜底）、Slack
timestamp 5 分钟窗与 Linear webhookTimestamp 60 秒窗防重放、
声明 scheme 没配 secret_env 配置期就炸、密钥只读环境变量、
gateway 按 scheme 选签名头。真平台未联调，形状按各平台公开
文档用本地 HMAC 钉住；gateway 部分真 HTTP 随机端口。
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

SECRET_ENV = "TRIG_SIG_TEST_SECRET"
SECRET = "-".join(["sig", "test", "value"])
NOW = 1_800_000_000.0
BODY = json.dumps({"id": "evt-1", "title": "处理告警事件",
                   "body": "先定位再修复并汇总"}).encode("utf-8")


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


def unit_checks() -> None:
    os.environ[SECRET_ENV] = SECRET
    print("[A] 配置期校验")
    check("未知 scheme 配置期拒绝",
          _raises(lambda: _cfg("gitlab")))
    check("声明 scheme 没配 secret_env 拒绝（不降级不验）",
          _raises(lambda: TR.TriggerConfig(
              name="x", kind="webhook", signature_scheme="slack")))
    check("schedule 声明 scheme 拒绝（假装生效）",
          _raises(lambda: TR.TriggerConfig(
              name="x", kind="schedule", goal_template="跑巡检任务汇总",
              secret_env=SECRET_ENV, signature_scheme="github")))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "triggers.json"
        path.write_text(json.dumps({"triggers": [
            {"name": "sl", "kind": "webhook", "secret_env": SECRET_ENV,
             "signature_scheme": "slack"}]}), encoding="utf-8")
        loaded = TR.load_triggers(path)
        check("load_triggers 解析 signature_scheme",
              len(loaded) == 1 and loaded[0].signature_scheme == "slack")

    print("[B] GitHub 变体")
    gh = _cfg("github", "github_issue")
    check("sha256=<hex> 通过",
          TR.verify_webhook_signature(gh, BODY, f"sha256={_digest(BODY)}"))
    check("裸 hex 拒绝（形状从严）",
          not TR.verify_webhook_signature(gh, BODY, _digest(BODY)))
    check("sha1= 前缀拒绝",
          not TR.verify_webhook_signature(gh, BODY, f"sha1={_digest(BODY)}"))
    check("错误签名拒绝",
          not TR.verify_webhook_signature(gh, BODY, "sha256=" + "0" * 64))
    check("篡改 body 拒绝",
          not TR.verify_webhook_signature(
              gh, BODY + b" ", f"sha256={_digest(BODY)}"))

    print("[C] Slack v0 变体")
    sl = _cfg("slack")
    ts = str(int(NOW))
    sig = "v0=" + _digest(f"v0:{ts}:".encode() + BODY)
    check("v0 签名 + 新鲜 timestamp 通过",
          TR.verify_webhook_signature(sl, BODY, sig, timestamp=ts,
                                      now=NOW))
    old_ts = str(int(NOW) - 301)
    old_sig = "v0=" + _digest(f"v0:{old_ts}:".encode() + BODY)
    check("timestamp 超 5 分钟窗拒绝（防重放）",
          not TR.verify_webhook_signature(sl, BODY, old_sig,
                                          timestamp=old_ts, now=NOW))
    fut_ts = str(int(NOW) + 301)
    fut_sig = "v0=" + _digest(f"v0:{fut_ts}:".encode() + BODY)
    check("timestamp 未来超窗拒绝",
          not TR.verify_webhook_signature(sl, BODY, fut_sig,
                                          timestamp=fut_ts, now=NOW))
    check("缺 timestamp 拒绝",
          not TR.verify_webhook_signature(sl, BODY, sig, now=NOW))
    check("timestamp 非数字拒绝",
          not TR.verify_webhook_signature(sl, BODY, sig,
                                          timestamp="soon", now=NOW))
    check("无 v0= 前缀拒绝",
          not TR.verify_webhook_signature(sl, BODY, sig[3:],
                                          timestamp=ts, now=NOW))
    check("签名串不带 timestamp 的旧式 HMAC 拒绝",
          not TR.verify_webhook_signature(
              sl, BODY, "v0=" + _digest(BODY), timestamp=ts, now=NOW))

    print("[D] Linear 变体")
    ln = _cfg("linear")
    fresh = json.dumps({"id": "evt-2", "title": "处理 Linear 事件",
                        "body": "定位并修复问题",
                        "webhookTimestamp": int(NOW * 1000)}
                       ).encode("utf-8")
    check("裸 hex + 新鲜 webhookTimestamp 通过",
          TR.verify_webhook_signature(ln, fresh, _digest(fresh), now=NOW))
    check("sha256= 前缀拒绝（Linear 是裸 hex）",
          not TR.verify_webhook_signature(
              ln, fresh, f"sha256={_digest(fresh)}", now=NOW))
    stale = json.dumps({"id": "evt-3", "title": "处理 Linear 事件",
                        "body": "定位并修复问题",
                        "webhookTimestamp": int((NOW - 61) * 1000)}
                       ).encode("utf-8")
    check("webhookTimestamp 超 60 秒窗拒绝（防重放）",
          not TR.verify_webhook_signature(ln, stale, _digest(stale),
                                          now=NOW))
    check("缺 webhookTimestamp 拒绝（不是 Linear 形状）",
          not TR.verify_webhook_signature(ln, BODY, _digest(BODY),
                                          now=NOW))
    check("非 JSON body 拒绝",
          not TR.verify_webhook_signature(ln, b"not json",
                                          _digest(b"not json"), now=NOW))

    print("[E] 通用口径与 fail-closed")
    generic = _cfg("")
    check("通用：裸 hex 通过（旧行为不变）",
          TR.verify_webhook_signature(generic, BODY, _digest(BODY)))
    check("通用：sha256= 前缀通过（旧行为不变）",
          TR.verify_webhook_signature(generic, BODY,
                                      f"sha256={_digest(BODY)}"))
    os.environ.pop(SECRET_ENV, None)
    check("密钥环境变量缺失：三变体全拒绝",
          not TR.verify_webhook_signature(gh, BODY,
                                          f"sha256={_digest(BODY)}")
          and not TR.verify_webhook_signature(sl, BODY, sig,
                                              timestamp=ts, now=NOW)
          and not TR.verify_webhook_signature(ln, fresh, _digest(fresh),
                                              now=NOW))
    os.environ[SECRET_ENV] = SECRET
    check("dispatch_event slack 坏签名抛 TriggerError 不受理",
          _raises(lambda: TR.dispatch_event(
              sl, {"id": "e", "title": "处理告警事件", "body": "定位修复"},
              body=BODY, signature="v0=" + "0" * 64, timestamp=ts,
              now=NOW)))


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_sig", ROOT / "scripts" / "agent-gateway.py")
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
        return int(exc.code), {}, data


def gateway_checks() -> None:
    print("[F] gateway 按 scheme 选头（真 HTTP）")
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
        try:
            # 第二十七批起平台源只认平台 payload 形状，这里用真
            # Slack event_callback 形状（通用形状会被 400 拒绝）。
            payload = {"type": "event_callback", "event_id": "sl-1",
                       "team_id": "T1",
                       "event": {"type": "app_mention", "user": "U1",
                                 "channel": "C1", "ts": "1700000000.1",
                                 "text": "<@UBOT> 处理 Slack 告警："
                                         "支付链路延迟升高，先定位再修复"}}
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            ts = str(int(time.time()))
            sig = "v0=" + _digest(f"v0:{ts}:".encode() + raw)
            code, body, _ = _call(
                url + "/v1/triggers/slack-hook", payload=payload,
                extra={"X-Slack-Signature": sig,
                       "X-Slack-Request-Timestamp": ts})
            check("slack 头验签通过受理 200",
                  code == 200 and body.get("ok"), f"{code} {body}")
            code, _, _ = _call(
                url + "/v1/triggers/slack-hook", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}"})
            check("slack 源只认 Slack 头，GitHub 头不兜底 401",
                  code == 401, f"{code}")
            old_ts = str(int(time.time()) - 3600)
            old_sig = "v0=" + _digest(f"v0:{old_ts}:".encode() + raw)
            code, _, _ = _call(
                url + "/v1/triggers/slack-hook", payload=payload,
                extra={"X-Slack-Signature": old_sig,
                       "X-Slack-Request-Timestamp": old_ts})
            check("slack 过期 timestamp 401", code == 401, f"{code}")

            lpayload = {"action": "create", "type": "Issue",
                        "data": {"id": "ln-1", "title": "处理 Linear 事件",
                                 "description": "定位并修复线上问题",
                                 "identifier": "ENG-1"},
                        "webhookTimestamp": int(time.time() * 1000)}
            lraw = json.dumps(lpayload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(
                url + "/v1/triggers/linear-hook", payload=lpayload,
                extra={"Linear-Signature": _digest(lraw),
                       "Linear-Delivery": "ln-delivery-1"})
            check("linear 头验签通过受理 200",
                  code == 200 and body.get("ok"), f"{code} {body}")
            code, _, _ = _call(
                url + "/v1/triggers/linear-hook", payload=lpayload,
                extra={"Linear-Signature": f"sha256={_digest(lraw)}"})
            check("linear 带前缀签名 401", code == 401, f"{code}")

            gpayload = {"action": "opened",
                        "issue": {"number": 7, "title": "处理 GitHub 事件",
                                  "body": "定位并修复线上问题",
                                  "labels": [], "user": {"login": "dev"},
                                  "html_url": "https://example.invalid/i/7",
                                  "updated_at": "2026-12-22T00:00:00Z"},
                        "repository": {"full_name": "o/r"}}
            graw = json.dumps(gpayload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(
                url + "/v1/triggers/gh-hook", payload=gpayload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(graw)}"})
            check("github 头验签通过受理 200",
                  code == 200 and body.get("ok"), f"{code} {body}")
            code, _, _ = _call(
                url + "/v1/triggers/gh-hook", payload=gpayload,
                extra={"X-Signature": _digest(graw)})
            check("github 源只认 X-Hub-Signature-256，通用头不兜底 401",
                  code == 401, f"{code}")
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
