#!/usr/bin/env python3
"""Slack attachments 附件面提取测试（第三十二批）。

钉住的语义：event 带 attachments 时逐个提取 pretext/title/
text/fields，attachment 内嵌 blocks 走同一 blocks 提取；
fallback 是摘要，只在该附件提取不到其它文本时才用，不与
title/text 重复。正文优先链与 blocks 同口径：blocks >
attachments > text，纯 attachments 无 text 也能受理，提取
为空回退下一面；已知形状坏掉（attachments 非列表、文本
字段非字符串、fields 形状不对）明确拒绝，不因有 blocks/
text 兜底静默忽略。真 Slack 未联调，形状按 Slack 附件
公开文档钉住；gateway 部分真 HTTP 随机端口。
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

SECRET_ENV = "TRIG_SLACK_ATT_TEST_SECRET"
SECRET = "slack-attachments-test-secret"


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


def _cfg() -> TR.TriggerConfig:
    return TR.TriggerConfig(name="slack-hook", kind="webhook",
                            secret_env=SECRET_ENV,
                            signature_scheme="slack")


def _event(**event_over) -> dict:
    event = {"type": "app_mention", "user": "U1", "channel": "C1",
             "ts": "1700000000.1"}
    event.update(event_over)
    return {"type": "event_callback", "event_id": "EvAtt",
            "team_id": "T1", "event": event}


def _rich(*inline) -> dict:
    return {"type": "rich_text", "elements": [
        {"type": "rich_text_section", "elements": list(inline)}]}


_ALERT = {
    "fallback": "支付链路延迟告警摘要",
    "color": "danger",
    "pretext": "值班告警转发",
    "title": "支付链路 P99 延迟超阈值",
    "title_link": "https://example.invalid/alert/42",
    "text": "近 10 分钟 P99 升至 2.3s，请排查网关连接池",
    "fields": [
        {"title": "服务", "value": "pay-gateway", "short": True},
        {"title": "区域", "value": "ap-southeast-1", "short": True},
        {"title": "值班", "value": "<@U9>"},
    ],
    "footer": "alertmanager",
    "ts": 1700000000,
}


def unit_checks() -> None:
    cfg = _cfg()
    print("[A] 附件提取与纯 attachments 受理")
    req = TR.normalize(cfg, _event(attachments=[dict(_ALERT)]))
    check("纯 attachments 无 text 受理，pretext/title/链接/text/fields 入正文",
          req is not None
          and "值班告警转发" in req.goal
          and "支付链路 P99 延迟超阈值 "
              "(https://example.invalid/alert/42)" in req.goal
          and "排查网关连接池" in req.goal
          and "服务：pay-gateway" in req.goal
          and "区域：ap-southeast-1" in req.goal
          and "值班：<@U9>" in req.goal
          and req.request_id == "trigger:slack-hook:EvAtt",
          f"{req}")
    check("fallback 摘要不与 title/text 重复、footer 元数据不入正文",
          "支付链路延迟告警摘要" not in req.goal
          and "alertmanager" not in req.goal)
    check("meta.body_source=attachments 留痕",
          req.meta["body_source"] == "attachments")
    text = TR.extract_slack_attachments_text([dict(_ALERT)])
    check("提取按序拼行：pretext/title/text/fields",
          text.splitlines() == [
              "值班告警转发",
              "支付链路 P99 延迟超阈值 "
              "(https://example.invalid/alert/42)",
              "近 10 分钟 P99 升至 2.3s，请排查网关连接池",
              "服务：pay-gateway", "区域：ap-southeast-1",
              "值班：<@U9>"], repr(text))
    req = TR.normalize(cfg, _event(type="message",
                                   attachments=[dict(_ALERT)]))
    check("message 纯 attachments 受理，标题取首行",
          req is not None and req.goal.startswith("值班告警转发"),
          f"{req}")

    print("[B] 优先链 blocks > attachments > text")
    req = TR.normalize(cfg, _event(
        text="<@UBOT> 兜底短文本",
        attachments=[{"title": "附件里的完整任务说明"}]))
    check("attachments 提取优先于 text 兜底",
          req is not None and "附件里的完整任务说明" in req.goal
          and "兜底短文本" not in req.goal
          and req.meta["body_source"] == "attachments", f"{req}")
    req = TR.normalize(cfg, _event(
        text="text 兜底",
        attachments=[{"title": "附件标题不应胜过 blocks"}],
        blocks=[_rich({"type": "text", "text": "blocks 里的任务说明"})]))
    check("blocks 优先于 attachments",
          req is not None and "blocks 里的任务说明" in req.goal
          and "附件标题不应胜过" not in req.goal
          and req.meta["body_source"] == "blocks", f"{req}")
    req = TR.normalize(cfg, _event(
        attachments=[{"title": "blocks 为空时附件面接手"}],
        blocks=[{"type": "divider"}]))
    check("blocks 提取为空回退 attachments",
          req is not None and "blocks 为空时附件面接手" in req.goal
          and req.meta["body_source"] == "attachments", f"{req}")
    req = TR.normalize(cfg, _event(text="只有 text 的旧形状任务"))
    check("无 attachments 旧行为不变，body_source=text",
          req is not None and "只有 text" in req.goal
          and req.meta["body_source"] == "text")

    print("[C] fallback 摘要与内嵌 blocks")
    req = TR.normalize(cfg, _event(
        attachments=[{"fallback": "只有摘要的附件任务",
                      "color": "good"}]))
    check("附件只有 fallback 时用摘要受理",
          req is not None and "只有摘要的附件任务" in req.goal
          and req.meta["body_source"] == "attachments", f"{req}")
    req = TR.normalize(cfg, _event(attachments=[
        {"fallback": "第一附件摘要",
         "blocks": [_rich({"type": "text",
                           "text": "内嵌 blocks 的任务说明"})]},
        {"fallback": "第二附件只有摘要"}]))
    check("内嵌 blocks 优先于 fallback、逐附件独立取舍",
          req is not None and "内嵌 blocks 的任务说明" in req.goal
          and "第一附件摘要" not in req.goal
          and "第二附件只有摘要" in req.goal, f"{req}")
    check("内嵌 blocks 提取为空回退该附件结构化字段",
          TR.extract_slack_attachments_text([
              {"title": "结构化标题接手",
               "blocks": [{"type": "divider"}]}])
          == "结构化标题接手")
    check("fields 单边 title/value 照常拼行",
          TR.extract_slack_attachments_text([
              {"fields": [{"title": "只有标题"},
                          {"value": "只有值"}]}])
          == "只有标题\n只有值")
    check("title_link 与 title 相同不重复拼链接",
          TR.extract_slack_attachments_text([
              {"title": "https://example.invalid/x",
               "title_link": "https://example.invalid/x"}])
          == "https://example.invalid/x")

    print("[D] 提取为空回退 text / 都空拒绝")
    req = TR.normalize(cfg, _event(
        text="text 兜底任务说明",
        attachments=[{"color": "good"}, {}]))
    check("attachments 无文本回退 text 受理",
          req is not None and "text 兜底任务说明" in req.goal
          and req.meta["body_source"] == "text", f"{req}")
    req = TR.normalize(cfg, _event(
        text="text 兜底任务说明",
        attachments=[{"title": "<@UBOT>"}]))
    check("attachments 只有 @提及回退 text",
          req is not None and "text 兜底任务说明" in req.goal)
    check("纯 attachments 只有 color 无正文拒绝",
          _raises(lambda: TR.normalize(
              cfg, _event(attachments=[{"color": "danger"}]))))
    check("attachments 空列表且无 text 拒绝",
          _raises(lambda: TR.normalize(cfg, _event(attachments=[]))))

    print("[E] 形状坏掉明确拒绝（不编造、不静默忽略）")
    bad_atts = [
        ("attachments 不是列表", {"title": "x"}),
        ("附件不是对象", ["title"]),
        ("title 非字符串", [{"title": 42}]),
        ("text 非字符串", [{"text": ["列表", "正文"]}]),
        ("fallback 非字符串", [{"fallback": {"x": 1}}]),
        ("pretext 非字符串", [{"pretext": True}]),
        ("title_link 非字符串", [{"title": "x", "title_link": 7}]),
        ("fields 不是列表", [{"fields": "x"}]),
        ("field 不是对象", [{"fields": ["服务"]}]),
        ("field title 非字符串",
         [{"fields": [{"title": 1, "value": "v"}]}]),
        ("field value 非字符串",
         [{"fields": [{"title": "t", "value": ["v"]}]}]),
        ("field short 非布尔",
         [{"fields": [{"title": "t", "value": "v",
                       "short": "yes"}]}]),
        ("field 缺 title 与 value", [{"fields": [{"short": True}]}]),
        ("内嵌 blocks 形状坏",
         [{"blocks": [{"type": "section", "text": "纯字符串"}]}]),
        ("内嵌 blocks 优先时坏字段仍拒绝",
         [{"title": 42,
           "blocks": [_rich({"type": "text", "text": "真任务"})]}]),
    ]
    for name, bad in bad_atts:
        check(f"坏形状拒绝：{name}",
              _raises(lambda bad=bad: TR.normalize(
                  cfg, _event(attachments=bad))))
    check("有 text 兜底时坏 attachments 仍拒绝不静默忽略",
          _raises(lambda: TR.normalize(
              cfg, _event(text="兜底任务说明在此",
                          attachments="坏形状"))))
    check("有 blocks 时坏 attachments 仍拒绝不静默忽略",
          _raises(lambda: TR.normalize(
              cfg, _event(
                  blocks=[_rich({"type": "text", "text": "真任务"})],
                  attachments=[{"title": 42}]))))
    check("bot 消息带坏 attachments 先过滤不报错（过滤先于提取）",
          TR.normalize(cfg, _event(bot_id="B1",
                                   attachments="坏形状")) is None)


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_slack_attachments",
        ROOT / "scripts" / "agent-gateway.py")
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
    print("[F] gateway 纯 attachments 受理 / 坏 attachments 400（真 HTTP）")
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
            payload = _event(attachments=[dict(_ALERT)])
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(url + "/v1/triggers/slack-hook",
                                  payload=payload,
                                  extra=slack_headers(raw))
            check("gateway 纯 attachments 受理 200 带幂等键",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:slack-hook:EvAtt", f"{code} {body}")
            payload = _event(attachments="坏形状")
            payload["event_id"] = "EvBadAtt"
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, _, _ = _call(url + "/v1/triggers/slack-hook",
                               payload=payload,
                               extra=slack_headers(raw))
            check("gateway 坏 attachments 400 不误受理", code == 400,
                  f"{code}")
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
