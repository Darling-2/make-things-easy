#!/usr/bin/env python3
"""Slack slash command 测试（第三十一批 slack_slash_commands）。

钉住的语义：命令白名单默认关（不写/空 = 不受理，旧行为不变）；
form-encoded 投递验签同 v0 口径（签名覆盖 form 原始字节）；
归一化取 command/text/user/channel，幂等键 = trigger_id；
response_url 不回发也不落账（不进 reply_to/meta/note），
gateway 一律 ephemeral 应答明说受理结果；未开启/不在白名单/
空 text 过滤明说未建 topic，缺关键字段形状坏掉明确拒绝；
非 slack 源声明白名单、命令名非法、重复、形状不对配置期拒绝。
真 Slack 未联调，字段形状按公开文档钉住；gateway 部分真 HTTP
随机端口。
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
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.apps import swarm_doctor as DOC                   # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402

_ok = 0
_bad: list[str] = []

SECRET_ENV = "TRIG_SLACK_SLASH_TEST_SECRET"
SECRET = "-".join(["slack", "slash", "test", "secret"])
RESPONSE_URL = "https://hooks.slack.example/commands/T1/123/abc"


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
              secret_env=SECRET_ENV, signature_scheme="slack",
              slack_slash_commands=("/agent",))
    kw.update(over)
    return TR.TriggerConfig(**kw)


def _form(**over) -> dict:
    form = {"token": "legacy-verification-token",
            "team_id": "T1", "team_domain": "acme",
            "channel_id": "C1", "channel_name": "general",
            "user_id": "U1", "user_name": "alice",
            "command": "/agent",
            "text": "修复支付链路延迟并汇总根因",
            "response_url": RESPONSE_URL,
            "trigger_id": "123.456.abc",
            "api_app_id": "A1"}
    form.update(over)
    return form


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
    os.environ[SECRET_ENV] = SECRET
    print("[A] 配置开关默认关 + 白名单解析")
    check("默认 slack_slash_commands 空 = 不受理",
          _cfg(slack_slash_commands=()).slack_slash_commands == ())
    check("配置不写 = 默认关",
          _load([_slack_row()])[0].slack_slash_commands == ())
    check("配置空列表 = 默认关",
          _load([_slack_row(slack_slash_commands=[])])[0]
          .slack_slash_commands == ())
    check("配置白名单解析",
          _load([_slack_row(slack_slash_commands=["/agent", "/ops-2"])])[0]
          .slack_slash_commands == ("/agent", "/ops-2"))

    print("[B] 配置期拒绝（负向）")
    check("非 slack 源声明白名单拒绝假装生效",
          _raises(lambda: TR.TriggerConfig(
              name="lin", kind="webhook", secret_env=SECRET_ENV,
              signature_scheme="linear",
              slack_slash_commands=("/agent",))))
    check("通用 webhook 声明白名单拒绝",
          _raises(lambda: TR.TriggerConfig(
              name="plain", kind="webhook",
              slack_slash_commands=("/agent",))))
    check("非 slack 源不声明不误伤",
          TR.TriggerConfig(name="plain", kind="webhook", allow_unsigned=True)
          .slack_slash_commands == ())
    check("命令名缺斜杠拒绝",
          _raises(lambda: _cfg(slack_slash_commands=("agent",))))
    check("命令名大写拒绝",
          _raises(lambda: _cfg(slack_slash_commands=("/Agent",))))
    check("命令名带空格拒绝",
          _raises(lambda: _cfg(slack_slash_commands=("/agent ops",))))
    check("命令名只有斜杠拒绝",
          _raises(lambda: _cfg(slack_slash_commands=("/",))))
    check("重复命令拒绝",
          _raises(lambda: _cfg(
              slack_slash_commands=("/agent", "/agent"))))
    check("配置字符串写法拒绝（要列表）",
          _raises(lambda: _load([_slack_row(
              slack_slash_commands="/agent")])))
    check("配置布尔开关写法拒绝（白名单不是布尔）",
          _raises(lambda: _load([_slack_row(
              slack_slash_commands=True)])))
    check("配置列表非字符串元素拒绝",
          _raises(lambda: _load([_slack_row(
              slack_slash_commands=[1])])))

    print("[C] form 解析与归一化")
    raw = urllib.parse.urlencode(_form()).encode("utf-8")
    parsed = TR.parse_slack_slash_form(raw)
    check("form 解码字段齐全",
          parsed["command"] == "/agent"
          and parsed["text"] == "修复支付链路延迟并汇总根因"
          and parsed["trigger_id"] == "123.456.abc")
    dup = TR.parse_slack_slash_form(b"command=%2Fagent&command=%2Fops&text=")
    check("form 同名取首个、空值保留",
          dup == {"command": "/agent", "text": ""})
    check("form 非 UTF-8 明确拒绝",
          _raises(lambda: TR.parse_slack_slash_form(b"text=\xff\xfe")))

    cfg = _cfg()
    req = TR.normalize_slack_slash(cfg, _form())
    check("白名单命令受理", req is not None)
    check("幂等键 = trigger_id",
          req.request_id == "trigger:slack-hook:123.456.abc")
    check("目标含 text 原文", "修复支付链路延迟" in req.goal)
    check("meta 记 command/user/channel",
          req.meta.get("command") == "/agent"
          and req.meta.get("user_id") == "U1"
          and req.meta.get("user_name") == "alice"
          and req.meta.get("channel_id") == "C1"
          and req.meta.get("channel_name") == "general"
          and req.meta.get("event_type") == "slash_command")
    check("note 记命令/频道/用户",
          "/agent" in req.note and "general" in req.note
          and "alice" in req.note)
    check("response_url 不落账（reply_to/meta/note/goal 均无）",
          RESPONSE_URL not in req.reply_to
          and RESPONSE_URL not in json.dumps(req.meta)
          and RESPONSE_URL not in req.note
          and RESPONSE_URL not in req.goal)
    check("旧式 token 不落账",
          "legacy-verification-token"
          not in json.dumps(req.meta) and "legacy" not in req.note)
    check("normalize 分发认 slash form",
          TR.normalize(cfg, _form()) is not None)
    check("normalize 分发 Events API 形状不变",
          TR.normalize(cfg, {
              "type": "event_callback", "event_id": "Ev1",
              "team_id": "T1",
              "event": {"type": "app_mention", "user": "U1",
                        "channel": "C1", "ts": "1.1",
                        "text": "<@UBOT> 修复支付链路延迟"}}) is not None)

    print("[D] 过滤明说（未开启/不在白名单/空 text）")
    off = _cfg(slack_slash_commands=())
    check("默认关：slash 过滤 None 不报错",
          TR.normalize_slack_slash(off, _form()) is None)
    check("默认关过滤原因明说未开启",
          "未开启" in TR.filter_reason(off, _form())
          and "slack_slash_commands" in TR.filter_reason(off, _form()))
    check("不在白名单过滤 None",
          TR.normalize_slack_slash(cfg, _form(command="/ops")) is None)
    check("不在白名单原因明说",
          "/ops" in TR.filter_reason(cfg, _form(command="/ops"))
          and "白名单" in TR.filter_reason(cfg, _form(command="/ops")))
    check("空 text 过滤 None",
          TR.normalize_slack_slash(cfg, _form(text="  ")) is None)
    check("空 text 原因给用法",
          "用法" in TR.filter_reason(cfg, _form(text=""))
          and "/agent" in TR.filter_reason(cfg, _form(text="")))
    check("受理 form 无过滤原因", TR.filter_reason(cfg, _form()) == "")

    print("[E] 形状坏掉明确拒绝")
    for field_name in ("command", "user_id", "channel_id", "trigger_id"):
        check(f"缺 {field_name} 拒绝",
              _raises(lambda f=field_name: TR.normalize_slack_slash(
                  cfg, _form(**{f: ""}))))
    check("command 不是斜杠命令拒绝",
          _raises(lambda: TR.normalize_slack_slash(
              cfg, _form(command="agent"))))

    print("[F] 验签同 v0 口径（覆盖 form 原始字节）")
    ts = str(int(time.time()))
    sig = "v0=" + _digest(f"v0:{ts}:".encode() + raw)
    check("form 原文 v0 验签通过",
          TR.verify_webhook_signature(cfg, raw, sig, timestamp=ts))
    check("form 篡改验签失败",
          not TR.verify_webhook_signature(
              cfg, raw + b"&text=x", sig, timestamp=ts))
    old_ts = str(int(time.time()) - 3600)
    old_sig = "v0=" + _digest(f"v0:{old_ts}:".encode() + raw)
    check("超 5 分钟窗拒绝防重放",
          not TR.verify_webhook_signature(
              cfg, raw, old_sig, timestamp=old_ts))
    check("裸 hex 形状拒绝（不跨变体兜底）",
          not TR.verify_webhook_signature(
              cfg, raw, _digest(raw), timestamp=ts))


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_slack_slash", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call_form(url, form, *, extra):
    data = urllib.parse.urlencode(form).encode("utf-8")
    headers = {"Accept": "application/json",
               "Content-Type": "application/x-www-form-urlencoded",
               "Authorization": "Bearer tkn", **extra(data)}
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
    print("[G] gateway ephemeral 应答（真 HTTP）")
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
            _slack_row(slack_slash_commands=["/agent"]),
            _slack_row(name="slack-off"),
            {"name": "plain-hook", "kind": "webhook", "allow_unsigned": True},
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

        def topic_count() -> int:
            from agent_stack.store.topic import TopicStore
            return len(TopicStore().list())

        try:
            code, body = _call_form(
                url + "/v1/triggers/slack-hook", _form(), extra=headers)
            check("白名单命令受理 ephemeral 200",
                  code == 200
                  and body.get("response_type") == "ephemeral",
                  f"{code} {body}")
            check("ephemeral 明说已受理 + request_id + 不回发",
                  "已受理" in str(body.get("text") or "")
                  and "trigger:slack-hook:123.456.abc"
                  in str(body.get("text") or "")
                  and "不会回发" in str(body.get("text") or ""),
                  f"{body}")
            check("受理真建 topic", topic_count() == 1,
                  f"topics={topic_count()}")
            code, body = _call_form(
                url + "/v1/triggers/slack-hook", _form(), extra=headers)
            check("同 trigger_id 重投 ephemeral 明说未重复建",
                  code == 200 and "未重复建" in str(body.get("text") or "")
                  and topic_count() == 1, f"{code} {body}")
            code, body = _call_form(
                url + "/v1/triggers/slack-off",
                _form(trigger_id="999.1"), extra=headers)
            check("未开启源 ephemeral 明说未开启、未建 topic",
                  code == 200
                  and body.get("response_type") == "ephemeral"
                  and "未开启" in str(body.get("text") or "")
                  and topic_count() == 1, f"{code} {body}")
            code, body = _call_form(
                url + "/v1/triggers/slack-hook",
                _form(text="", trigger_id="999.2"), extra=headers)
            check("空 text ephemeral 给用法、未建 topic",
                  code == 200 and "用法" in str(body.get("text") or "")
                  and topic_count() == 1, f"{code} {body}")
            code, body = _call_form(
                url + "/v1/triggers/slack-hook",
                _form(command="/ops", trigger_id="999.3"), extra=headers)
            check("不在白名单 ephemeral 明说、未建 topic",
                  code == 200 and "白名单" in str(body.get("text") or "")
                  and topic_count() == 1, f"{code} {body}")

            def bad_headers(raw: bytes) -> dict:
                ts = str(int(time.time()))
                return {"X-Slack-Signature": "v0=" + "0" * 64,
                        "X-Slack-Request-Timestamp": ts}

            code, body = _call_form(
                url + "/v1/triggers/slack-hook",
                _form(trigger_id="999.4"), extra=bad_headers)
            check("坏签名 401 不受理",
                  code == 401 and topic_count() == 1, f"{code} {body}")
            code, body = _call_form(
                url + "/v1/triggers/plain-hook", _form(), extra=headers)
            check("form 喂非 slack 源 415",
                  code == 415 and topic_count() == 1, f"{code} {body}")
            code, body = _call_form(
                url + "/v1/tasks", _form(), extra=headers)
            check("form 喂非 triggers 路由 415",
                  code == 415, f"{code} {body}")
            code, body = _call_form(
                url + "/v1/triggers/slack-hook",
                _form(user_id="", trigger_id="999.5"), extra=headers)
            check("缺 user_id 形状坏掉 400",
                  code == 400 and topic_count() == 1, f"{code} {body}")
        finally:
            server.shutdown()
            server.server_close()

        print("[H] doctor triggers 面记白名单")
        states = DOC.trigger_states(env={
            SECRET_ENV: SECRET,
            "AGENT_STACK_TRIGGERS_CONFIG": str(cfg_path)})
        rows = {r["name"]: r for r in states["sources"]}
        check("doctor 行记 slack_slash_commands",
              rows["slack-hook"]["slack_slash_commands"] == ["/agent"]
              and rows["slack-off"]["slack_slash_commands"] == []
              and rows["plain-hook"]["slack_slash_commands"] is None,
              f"{rows}")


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
