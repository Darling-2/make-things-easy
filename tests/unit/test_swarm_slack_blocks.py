#!/usr/bin/env python3
"""Slack blocks 富文本提取测试（第三十一批）。

钉住的语义：event 带 blocks 时从 rich_text/section/header/
context 提取文本拼正文，优先于 text 兜底字段；纯 blocks 无
text 也能受理；已知形状坏掉（blocks 非列表、文本对象/内联
元素字段类型不对）明确拒绝不编造、不因有 text 兜底静默
忽略；未知 block/内联类型跳过，提取为空回退 text，两者都
空才拒绝。真 Slack 未联调，形状按 Block Kit 公开文档钉住；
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

SECRET_ENV = "TRIG_SLACK_BLOCKS_TEST_SECRET"
SECRET = "slack-blocks-test-secret"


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
    return {"type": "event_callback", "event_id": "EvBlocks",
            "team_id": "T1", "event": event}


def _rich(*inline) -> dict:
    return {"type": "rich_text", "elements": [
        {"type": "rich_text_section", "elements": list(inline)}]}


def unit_checks() -> None:
    cfg = _cfg()
    print("[A] rich_text 提取与纯 blocks 受理")
    blocks = [_rich({"type": "user", "user_id": "UBOT"},
                    {"type": "text", "text": " 修复支付链路延迟"},
                    {"type": "text", "text": "，参考 "},
                    {"type": "link", "url": "https://example.invalid/run",
                     "text": "运行手册"},
                    {"type": "text", "text": " "},
                    {"type": "emoji", "name": "rotating_light"})]
    req = TR.normalize(cfg, _event(blocks=blocks))
    check("纯 blocks 无 text 受理，@机器人剥掉、链接/emoji 还原",
          req is not None and "修复支付链路延迟" in req.goal
          and "运行手册 (https://example.invalid/run)" in req.goal
          and ":rotating_light:" in req.goal
          and "<@UBOT>" not in req.goal
          and req.request_id == "trigger:slack-hook:EvBlocks",
          f"{req}")
    check("meta.body_source=blocks 留痕",
          req.meta["body_source"] == "blocks")
    req = TR.normalize(cfg, _event(
        text="<@UBOT> 兜底短文本",
        blocks=[_rich({"type": "text", "text": "blocks 里的完整任务说明"})]))
    check("blocks 提取优先于 text 兜底",
          req is not None and "blocks 里的完整任务说明" in req.goal
          and "兜底短文本" not in req.goal
          and req.meta["body_source"] == "blocks", f"{req}")
    req = TR.normalize(cfg, _event(text="只有 text 的旧形状任务"))
    check("无 blocks 旧行为不变，body_source=text",
          req is not None and "只有 text" in req.goal
          and req.meta["body_source"] == "text")

    print("[B] section/header/context/list/quote/preformatted")
    blocks = [
        {"type": "header",
         "text": {"type": "plain_text", "text": "发布窗口确认"}},
        {"type": "section",
         "text": {"type": "mrkdwn", "text": "*目标*：今晚完成灰度"},
         "fields": [{"type": "mrkdwn", "text": "负责人 <@U9>"},
                    {"type": "plain_text", "text": "频道 <#C9>"}]},
        {"type": "divider"},
        {"type": "rich_text", "elements": [
            {"type": "rich_text_list", "style": "ordered", "elements": [
                {"type": "rich_text_section", "elements": [
                    {"type": "text", "text": "先跑回归"}]},
                {"type": "rich_text_section", "elements": [
                    {"type": "text", "text": "再发公告"}]}]},
            {"type": "rich_text_quote", "elements": [
                {"type": "text", "text": "客户原话：别再延迟"}]},
            {"type": "rich_text_preformatted", "elements": [
                {"type": "text", "text": "make deploy ENV=prod"}]}]},
        {"type": "context", "elements": [
            {"type": "mrkdwn", "text": "来自值班表"},
            {"type": "image", "image_url": "https://example.invalid/a.png",
             "alt_text": "拓扑图"}]},
    ]
    text = TR.extract_slack_blocks_text(blocks)
    check("多 block 按序拼行：header/section/fields/list/quote/code/context",
          text.splitlines() == [
              "发布窗口确认", "*目标*：今晚完成灰度", "负责人 <@U9>",
              "频道 <#C9>", "1. 先跑回归", "2. 再发公告",
              "> 客户原话：别再延迟", "make deploy ENV=prod",
              "来自值班表 拓扑图"], repr(text))
    req = TR.normalize(cfg, _event(type="message", blocks=blocks))
    check("message 纯 blocks 受理，标题取首行",
          req is not None and req.goal.startswith("发布窗口确认"),
          f"{req}")

    print("[C] 内联元素词表")
    blocks = [_rich(
        {"type": "broadcast", "range": "here"},
        {"type": "text", "text": " 请 "},
        {"type": "usergroup", "usergroup_id": "S1"},
        {"type": "text", "text": " 在 "},
        {"type": "date", "timestamp": 1700000000,
         "format": "{date}", "fallback": "2023-11-14"},
        {"type": "text", "text": " 前确认 "},
        {"type": "channel", "channel_id": "C2"},
        {"type": "link", "url": "https://example.invalid/x"})]
    check("broadcast/usergroup/date/channel/裸 link 还原",
          TR.extract_slack_blocks_text(blocks)
          == "@here 请 <!subteam^S1> 在 2023-11-14 前确认 "
             "<#C2>https://example.invalid/x",
          repr(TR.extract_slack_blocks_text(blocks)))

    print("[D] 提取为空回退 text / 两者都空拒绝")
    req = TR.normalize(cfg, _event(
        text="text 兜底任务说明",
        blocks=[{"type": "divider"},
                {"type": "actions", "elements": []}]))
    check("blocks 无文本回退 text 受理",
          req is not None and "text 兜底任务说明" in req.goal
          and req.meta["body_source"] == "text", f"{req}")
    req = TR.normalize(cfg, _event(
        text="text 兜底任务说明",
        blocks=[_rich({"type": "user", "user_id": "UBOT"})]))
    check("blocks 只有 @提及回退 text",
          req is not None and "text 兜底任务说明" in req.goal)
    check("纯 blocks 只有 divider 无正文拒绝",
          _raises(lambda: TR.normalize(
              cfg, _event(blocks=[{"type": "divider"}]))))
    check("blocks 空列表且无 text 拒绝",
          _raises(lambda: TR.normalize(cfg, _event(blocks=[]))))
    check("未知 block 类型跳过不编造、空提取拒绝",
          _raises(lambda: TR.normalize(
              cfg, _event(blocks=[{"type": "future_widget",
                                   "text": "不该被编造进正文"}]))))
    req = TR.normalize(cfg, _event(blocks=[
        {"type": "future_widget", "text": "不该被编造进正文"},
        _rich({"type": "text", "text": "真任务在 rich_text 里"},
              {"type": "future_inline", "text": "也不编造"})]))
    check("未知类型混排跳过，已知文本照常提取",
          req is not None and "真任务在 rich_text 里" in req.goal
          and "不该被编造" not in req.goal
          and "也不编造" not in req.goal, f"{req}")

    print("[E] 形状坏掉明确拒绝（不编造、不静默忽略）")
    bad_blocks = [
        ("blocks 不是列表", "rich_text"),
        ("block 不是对象", ["rich_text"]),
        ("block 缺 type", [{"elements": []}]),
        ("rich_text 缺 elements", [{"type": "rich_text"}]),
        ("rich_text_section elements 非列表",
         [{"type": "rich_text", "elements": [
             {"type": "rich_text_section", "elements": "x"}]}]),
        ("内联 text 非字符串",
         [_rich({"type": "text", "text": 42})]),
        ("内联 link 缺 url", [_rich({"type": "link", "text": "x"})]),
        ("内联 user 缺 user_id", [_rich({"type": "user"})]),
        ("broadcast range 不在词表",
         [_rich({"type": "broadcast", "range": "planet"})]),
        ("section 缺 text/fields", [{"type": "section"}]),
        ("section text 不是文本对象",
         [{"type": "section", "text": "纯字符串"}]),
        ("section fields 非列表",
         [{"type": "section", "fields": "x"}]),
        ("header text.text 非字符串",
         [{"type": "header",
           "text": {"type": "plain_text", "text": ["x"]}}]),
        ("context elements 非列表",
         [{"type": "context", "elements": "x"}]),
        ("rich_text_list style 不在词表",
         [{"type": "rich_text", "elements": [
             {"type": "rich_text_list", "style": "roman",
              "elements": []}]}]),
        ("rich_text_list item 非 section",
         [{"type": "rich_text", "elements": [
             {"type": "rich_text_list", "elements": [
                 {"type": "rich_text_quote", "elements": []}]}]}]),
    ]
    for name, bad in bad_blocks:
        check(f"坏形状拒绝：{name}",
              _raises(lambda bad=bad: TR.normalize(
                  cfg, _event(blocks=bad))))
    check("有 text 兜底时坏 blocks 仍拒绝不静默忽略",
          _raises(lambda: TR.normalize(
              cfg, _event(text="兜底任务说明在此", blocks="坏形状"))))
    check("text 非字符串拒绝不拿 repr 拼正文",
          _raises(lambda: TR.normalize(
              cfg, _event(text=["列表", "正文"]))))
    check("bot 消息带坏 blocks 先过滤不报错（过滤先于提取）",
          TR.normalize(cfg, _event(bot_id="B1", blocks="坏形状")) is None)


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_slack_blocks",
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
    print("[F] gateway 纯 blocks 受理 / 坏 blocks 400（真 HTTP）")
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
            payload = _event(blocks=[_rich(
                {"type": "user", "user_id": "UBOT"},
                {"type": "text", "text": " 纯 blocks 任务：汇总昨夜告警"})])
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body, _ = _call(url + "/v1/triggers/slack-hook",
                                  payload=payload,
                                  extra=slack_headers(raw))
            check("gateway 纯 blocks 受理 200 带幂等键",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:slack-hook:EvBlocks", f"{code} {body}")
            payload = _event(blocks="坏形状")
            payload["event_id"] = "EvBad"
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, _, _ = _call(url + "/v1/triggers/slack-hook",
                               payload=payload,
                               extra=slack_headers(raw))
            check("gateway 坏 blocks 400 不误受理", code == 400,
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
