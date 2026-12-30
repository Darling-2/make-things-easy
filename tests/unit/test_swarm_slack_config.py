#!/usr/bin/env python3
"""Slack 受理类型开关测试（第二十八批 slack_events）。

钉住的语义：app_mention/message 两类独立开关，默认两类都受理
（旧行为不变）；关掉的类型结构合法但不受理，过滤返回 None，
gateway 202 且 note 明说哪类被关；未知类型/空集/重复/非 slack
源声明/形状不对都在配置期拒绝，不假装生效。真 Slack 未联调，
形状按公开文档钉住；gateway 部分真 HTTP 随机端口。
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

SECRET_ENV = "TRIG_SLACK_CFG_TEST_SECRET"
SECRET = "slack-cfg-test-" + "s3cr3t-value"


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


def _cfg(**over) -> TR.TriggerConfig:
    kw = dict(name="slack-hook", kind="webhook",
              secret_env=SECRET_ENV, signature_scheme="slack")
    kw.update(over)
    return TR.TriggerConfig(**kw)


def _event(event_type: str = "app_mention", **event_over) -> dict:
    event = {"type": event_type, "user": "U1", "channel": "C1",
             "ts": "1700000000.1",
             "text": "<@UBOT> 修复支付链路延迟并汇总根因"}
    event.update(event_over)
    return {"type": "event_callback", "event_id": "Ev123",
            "team_id": "T1", "event": event}


def _load(rows: list) -> list:
    with tempfile.TemporaryDirectory() as raw_tmp:
        p = Path(raw_tmp) / "triggers.json"
        p.write_text(json.dumps({"triggers": rows}), encoding="utf-8")
        return TR.load_triggers(p)


def _slack_row(**over) -> dict:
    row = {"name": "slack-hook", "kind": "webhook",
           "secret_env": SECRET_ENV, "signature_scheme": "slack"}
    row.update(over)
    return row


def unit_checks() -> None:
    print("[A] 默认两类都受理（旧行为不变）")
    cfg = _cfg()
    check("默认 slack_events 两类全开",
          cfg.slack_events == ("app_mention", "message"))
    check("默认 app_mention 受理",
          TR.normalize(cfg, _event("app_mention")) is not None)
    check("默认 message 受理",
          TR.normalize(cfg, _event("message")) is not None)
    loaded = _load([_slack_row()])
    check("配置不写 slack_events = 两类全开",
          loaded[0].slack_events == TR.SLACK_EVENT_TYPES)

    print("[B] 独立开关过滤")
    mention_only = _cfg(slack_events=("app_mention",))
    check("只开 app_mention：mention 受理",
          TR.normalize(mention_only, _event("app_mention")) is not None)
    check("只开 app_mention：message 过滤 None 不报错",
          TR.normalize(mention_only, _event("message")) is None)
    check("过滤原因明说哪类被关",
          "message" in TR.filter_reason(mention_only, _event("message"))
          and "slack_events" in TR.filter_reason(
              mention_only, _event("message")))
    message_only = _cfg(slack_events=("message",))
    check("只开 message：message 受理、mention 过滤",
          TR.normalize(message_only, _event("message")) is not None
          and TR.normalize(message_only, _event("app_mention")) is None)
    check("关掉的类型不因正文为空变 400（先过滤后拼目标）",
          TR.normalize(mention_only,
                       _event("message", text="")) is None)
    check("bot 过滤原因明说",
          "bot" in TR.filter_reason(cfg, _event(bot_id="B1")))
    check("非消息事件过滤原因明说类型",
          "reaction_added" in TR.filter_reason(
              cfg, _event("reaction_added")))
    check("受理事件无过滤原因",
          TR.filter_reason(cfg, _event()) == "")
    check("非 slack 源 filter_reason 空串走通用文案",
          TR.filter_reason(TR.TriggerConfig(name="p", kind="webhook", allow_unsigned=True),
                           _event("message")) == "")

    print("[C] 配置解析两种写法")
    check("列表写法只开 app_mention",
          _load([_slack_row(slack_events=["app_mention"])])[0]
          .slack_events == ("app_mention",))
    check("对象写法关 message（缺省类保持开）",
          _load([_slack_row(slack_events={"message": False})])[0]
          .slack_events == ("app_mention",))
    check("对象写法关 app_mention",
          _load([_slack_row(slack_events={"app_mention": False})])[0]
          .slack_events == ("message",))
    check("对象写法两类显式开",
          _load([_slack_row(slack_events={"app_mention": True,
                                          "message": True})])[0]
          .slack_events == TR.SLACK_EVENT_TYPES)
    check("列表写法顺序不影响受理",
          TR.normalize(_load([_slack_row(
              slack_events=["message", "app_mention"])])[0],
              _event("message")) is not None)

    print("[D] 配置期拒绝（负向）")
    check("未知类型拒绝",
          _raises(lambda: _cfg(slack_events=("reaction_added",))))
    check("空集拒绝（全关用 enabled=false）",
          _raises(lambda: _cfg(slack_events=())))
    check("重复声明拒绝",
          _raises(lambda: _cfg(
              slack_events=("message", "message"))))
    check("非 slack 源声明非默认拒绝假装生效",
          _raises(lambda: TR.TriggerConfig(
              name="lin", kind="webhook", secret_env=SECRET_ENV,
              signature_scheme="linear",
              slack_events=("app_mention",))))
    check("通用 webhook 声明非默认拒绝",
          _raises(lambda: TR.TriggerConfig(
              name="plain", kind="webhook",
              slack_events=("message",))))
    check("非 slack 源不声明（默认值）不误伤",
          TR.TriggerConfig(name="plain", kind="webhook", allow_unsigned=True)
          .slack_events == TR.SLACK_EVENT_TYPES)
    check("配置列表空集拒绝",
          _raises(lambda: _load([_slack_row(slack_events=[])])))
    check("配置对象两类全关拒绝",
          _raises(lambda: _load([_slack_row(
              slack_events={"app_mention": False,
                            "message": False})])))
    check("配置对象未知键拒绝",
          _raises(lambda: _load([_slack_row(
              slack_events={"reaction_added": True})])))
    check("配置对象非布尔开关拒绝",
          _raises(lambda: _load([_slack_row(
              slack_events={"message": "off"})])))
    check("配置字符串写法拒绝（要列表或对象）",
          _raises(lambda: _load([_slack_row(
              slack_events="app_mention")])))
    check("配置列表非字符串元素拒绝",
          _raises(lambda: _load([_slack_row(slack_events=[1])])))
    check("配置未知类型拒绝",
          _raises(lambda: _load([_slack_row(
              slack_events=["app_home_opened"])])))


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_slack_cfg", ROOT / "scripts" / "agent-gateway.py")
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
            return int(resp.status), json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(raw)
        except ValueError:
            return int(exc.code), {}


def gateway_checks() -> None:
    print("[E] gateway 202 过滤明说（真 HTTP）")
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
            _slack_row(slack_events=["app_mention"]),
        ]}), encoding="utf-8")
        gw = _load_gateway()
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                                  triggers_config=str(cfg_path))
        url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def headers(raw: bytes) -> dict:
            ts = str(int(time.time()))
            return {"X-Slack-Signature":
                    "v0=" + _digest(f"v0:{ts}:".encode() + raw),
                    "X-Slack-Request-Timestamp": ts}

        try:
            payload = _event("message",
                             text="频道里随口一句不该建任务的话")
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(url + "/v1/triggers/slack-hook",
                               payload=payload, extra=headers(raw))
            check("message 关掉走 202 过滤",
                  code == 202 and body.get("filtered") is True,
                  f"{code} {body}")
            check("202 note 明说 message 未开启",
                  "message" in str(body.get("note") or "")
                  and "slack_events" in str(body.get("note") or ""),
                  f"{body}")
            payload = _event("app_mention")
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(url + "/v1/triggers/slack-hook",
                               payload=payload, extra=headers(raw))
            check("app_mention 开着照常受理 200",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:slack-hook:Ev123", f"{code} {body}")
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
