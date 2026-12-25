#!/usr/bin/env python3
"""triggers 受理账本入口层测试（第三十六批）。

钉住的语义：gateway 入口层结果进同一受理账本，但用单独
ENTRY_OUTCOMES 词表（unknown_trigger 未知/非 HTTP 类源、
config_error 触发配置坏、challenge Slack url_verification
验签后应答），不混进 dispatch 三态；汇总 by_outcome 六键
补零且和 = count，by_entry_outcome/entry_count/
dispatch_count 分开读。脱敏不存正文：payload 正文与
challenge 值都不进账本。开关同账本（env=off 入口响应不变
且不落账）；账本写失败入口回 500 明说（challenge 不应答，
让 Slack 重验）。form 喂非 slack 源、challenge 形状坏是
已知源拒绝，记既有 rejected/invalid。gateway 真 HTTP
随机端口，全程临时目录。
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
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.apps import swarm_doctor as SD                    # noqa: E402
from agent_stack.apps import swarm_views as SV                     # noqa: E402
from agent_stack.gateways.external import trigger_ledger as TL     # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402
from agent_stack.store.topic import TopicStore                     # noqa: E402

_ok = 0
_bad: list[str] = []
SECRET_ENV = "TRIG_LEDGER_ENTRY_TEST_SECRET"
SECRET = "ledger-entry" + "-test-" + "secret"
BODY_MARKER = "入口正文标记" + "XYZ" + "不应进账本"
CHALLENGE_MARKER = "challenge" + "-value-" + "XYZ" + "-不应进账本"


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


TMP = Path(tempfile.mkdtemp(prefix="stack-trig-ledger-entry-"))
LEDGER = TMP / "life" / "trigger-dispatch-events.jsonl"
os.environ[TL.LEDGER_ENV] = str(LEDGER)
os.environ["AGENT_STACK_HOME"] = str(TMP / "home")
os.environ["AGENT_STACK_TOPICS"] = str(TMP / "topics")
os.environ[SECRET_ENV] = SECRET
os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
_SANDBOX = ("LIMITS_FILE", "AUDIT_LOG", "LIFE_CFG", "HERMES_CFG",
            "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")
_real = {a: getattr(LIM, a) for a in _SANDBOX}
LIM.LIMITS_FILE = TMP / "limits.json"
LIM.AUDIT_LOG = TMP / "limits-audit.jsonl"
for _a in _SANDBOX[2:]:
    setattr(LIM, _a, TMP / f"{_a}.absent")
LIM.LIMITS_FILE.write_text(json.dumps(
    {"external": {}, "unit": {"intake_cutover": True},
     "__pad": "x" * 64}), encoding="utf-8")


def rows() -> list[dict]:
    return TL.scan_trigger_ledger(path=LEDGER)["rows"]


print("[A] 账本单元：入口词表/配对校验/汇总分开读")
row = TL.record_entry(trigger="probe-src", outcome="unknown_trigger",
                      reason="没有这个触发源：probe-src",
                      event="gateway_entry", path=LEDGER)
check("record_entry 落账入口行、无幂等键/topic/created",
      row is not None and row["outcome"] == "unknown_trigger"
      and row["reason_code"] == "unknown_trigger"
      and row["request_id"] is None and row["topic_ref"] is None
      and row["created"] is None, f"{row}")
check("入口 outcome 不在词表当场拒绝",
      isinstance(_raises(lambda: TL.record_entry(
          trigger="x", outcome="accepted", path=LEDGER)), ValueError)
      and len(rows()) == 1)
check("dispatch outcome 带入口原因码拒绝不落坏账",
      isinstance(_raises(lambda: TL.record_dispatch(
          trigger="x", kind="webhook", outcome="rejected",
          reason_code="challenge", path=LEDGER)), ValueError)
      and len(rows()) == 1)
check("入口 outcome 与原因码不同名拒绝",
      isinstance(_raises(lambda: TL.record_dispatch(
          trigger="x", kind="", outcome="challenge",
          reason_code="config_error", path=LEDGER)), ValueError)
      and len(rows()) == 1)
TL.record_dispatch(trigger="ci", kind="webhook", outcome="accepted",
                   reason_code="created", request_id="trigger:ci:e1",
                   event="webhook", path=LEDGER)
summary = TL.ledger_summary(path=LEDGER)
check("汇总六键补零和=count、入口/dispatch 分开读",
      summary["count"] == 2 and summary["entry_count"] == 1
      and summary["dispatch_count"] == 1
      and summary["by_outcome"] == {
          "accepted": 1, "filtered": 0, "rejected": 0,
          "unknown_trigger": 1, "config_error": 0, "challenge": 0}
      and summary["by_entry_outcome"] == {
          "unknown_trigger": 1, "config_error": 0, "challenge": 0}
      and summary["by_trigger"]["probe-src"]["unknown_trigger"] == 1
      and summary["by_trigger"]["probe-src"]["total"] == 1,
      f"{summary}")
check("env=off 入口同样关闭：不写、汇总入口计数 null",
      TL.record_entry(trigger="x", outcome="challenge",
                      env={TL.LEDGER_ENV: "off"}) is None
      and TL.ledger_summary(env={TL.LEDGER_ENV: "off"})["entry_count"]
      is None
      and TL.ledger_summary(env={TL.LEDGER_ENV: "off"})
      ["by_entry_outcome"] is None)
LEDGER.unlink()

print("\n[B] gateway 真 HTTP：入口三态/已知源入口拒绝")


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_ledger_entry",
        ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url, payload, headers=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else json.dumps(
        payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": ctype,
            "Authorization": "Bearer " + "tkn"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(text)
        except ValueError:
            return int(exc.code), {}


def _slack_sig(raw: bytes) -> dict:
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(
        SECRET.encode(), b"v0:" + ts.encode() + b":" + raw,
        hashlib.sha256).hexdigest()
    return {"X-Slack-Signature": sig,
            "X-Slack-Request-Timestamp": ts}


gw_cfg = TMP / "triggers.json"
GOOD_CFG = {"triggers": [
    {"name": "ci", "kind": "webhook", "secret_env": SECRET_ENV},
    {"name": "slack-hook", "kind": "webhook",
     "secret_env": SECRET_ENV, "signature_scheme": "slack"},
    {"name": "nightly", "kind": "schedule",
     "goal_template": "夜间审计", "interval_minutes": 1440},
]}
gw_cfg.write_text(json.dumps(GOOD_CFG), encoding="utf-8")
gw = _load_gateway()
server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                          triggers_config=str(gw_cfg))
url = f"http://127.0.0.1:{server.server_address[1]}"
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    code, body = _call(url + "/v1/triggers/nope-src",
                       {"id": "x1", "title": BODY_MARKER})
    check("未知触发源 404 落账 unknown_trigger、正文不进账本",
          code == 404 and len(rows()) == 1
          and rows()[-1]["outcome"] == "unknown_trigger"
          and rows()[-1]["trigger"] == "nope-src"
          and rows()[-1]["kind"] == ""
          and rows()[-1]["event"] == "gateway_entry"
          and BODY_MARKER not in LEDGER.read_text(encoding="utf-8"),
          f"{code} {rows()}")
    code, body = _call(url + "/v1/triggers/nightly",
                       {"id": "x2", "title": "定时源不认 HTTP"})
    check("非 HTTP 类源打路由 404 落账 unknown_trigger 带 kind",
          code == 404 and rows()[-1]["outcome"] == "unknown_trigger"
          and rows()[-1]["trigger"] == "nightly"
          and rows()[-1]["kind"] == "schedule"
          and "schedule" in rows()[-1]["reason"], f"{code} {rows()[-1]}")
    code, body = _call(url + "/v1/triggers/ci", None,
                       raw=b"command=%2Fagent&text=hi",
                       ctype="application/x-www-form-urlencoded")
    check("form 喂非 slack 源 415 落账 rejected/invalid",
          code == 415 and rows()[-1]["outcome"] == "rejected"
          and rows()[-1]["reason_code"] == "invalid"
          and rows()[-1]["trigger"] == "ci", f"{code} {rows()[-1]}")

    challenge_payload = {"type": "url_verification",
                         "challenge": CHALLENGE_MARKER}
    raw = json.dumps(challenge_payload).encode("utf-8")
    code, body = _call(url + "/v1/triggers/slack-hook", None,
                       headers=_slack_sig(raw), raw=raw)
    check("challenge 验签后应答 200 落账 challenge、值不进账本",
          code == 200 and body.get("challenge") == CHALLENGE_MARKER
          and rows()[-1]["outcome"] == "challenge"
          and rows()[-1]["reason_code"] == "challenge"
          and rows()[-1]["event"] == "url_verification"
          and rows()[-1]["scheme"] == "slack"
          and CHALLENGE_MARKER not in LEDGER.read_text(
              encoding="utf-8"), f"{code} {rows()[-1]}")
    bad_challenge = {"type": "url_verification"}
    raw = json.dumps(bad_challenge).encode("utf-8")
    code, body = _call(url + "/v1/triggers/slack-hook", None,
                       headers=_slack_sig(raw), raw=raw)
    check("challenge 形状坏 400 落账 rejected/invalid 不冒充应答",
          code == 400 and rows()[-1]["outcome"] == "rejected"
          and rows()[-1]["reason_code"] == "invalid",
          f"{code} {rows()[-1]}")
    raw = json.dumps(challenge_payload).encode("utf-8")
    code, body = _call(url + "/v1/triggers/slack-hook", None,
                       headers={"X-Slack-Signature": "v0=" + "0" * 64,
                                "X-Slack-Request-Timestamp":
                                str(int(time.time()))}, raw=raw)
    check("challenge 坏签名 401 只记 signature 不记 challenge",
          code == 401 and rows()[-1]["reason_code"] == "signature"
          and sum(1 for r in rows()
                  if r["outcome"] == "challenge") == 1,
          f"{code} {rows()[-1]}")

    payload = {"id": "gw-entry-1", "title": "入口批受理对照事件"}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sig = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    code, body = _call(url + "/v1/triggers/ci", payload,
                       headers={"X-Signature-256": sig})
    check("dispatch 受理照常 created、与入口行同账分开计",
          code == 200 and rows()[-1]["outcome"] == "accepted",
          f"{code} {body}")

    gw_cfg.write_text("{not json " + BODY_MARKER, encoding="utf-8")
    code, body = _call(url + "/v1/triggers/ci",
                       {"id": "x3", "title": BODY_MARKER})
    check("配置坏 500 落账 config_error、正文不进账本",
          code == 500 and rows()[-1]["outcome"] == "config_error"
          and rows()[-1]["trigger"] == "ci"
          and rows()[-1]["kind"] == ""
          and BODY_MARKER not in LEDGER.read_text(encoding="utf-8"),
          f"{code} {rows()[-1]}")
    gw_cfg.write_text(json.dumps(GOOD_CFG), encoding="utf-8")

    summary = TL.ledger_summary(path=LEDGER)
    check("汇总入口三态与 dispatch 分开、六键和=count",
          summary["by_entry_outcome"] == {
              "unknown_trigger": 2, "config_error": 1, "challenge": 1}
          and summary["entry_count"] == 4
          and summary["dispatch_count"] == summary["count"] - 4
          and sum(summary["by_outcome"].values()) == summary["count"]
          and summary["by_outcome"]["accepted"] == 1
          and summary["by_outcome"]["rejected"] == 3,
          f"{summary['by_outcome']}")

    print("\n[C] 账本关闭/写失败：入口响应口径")
    before = len(rows())
    os.environ[TL.LEDGER_ENV] = "off"
    code, body = _call(url + "/v1/triggers/nope-src",
                       {"id": "x4", "title": "关闭时未知源"})
    raw = json.dumps(challenge_payload).encode("utf-8")
    code2, body2 = _call(url + "/v1/triggers/slack-hook", None,
                         headers=_slack_sig(raw), raw=raw)
    os.environ[TL.LEDGER_ENV] = str(LEDGER)
    check("账本关闭入口响应不变且不落账",
          code == 404 and code2 == 200
          and body2.get("challenge") == CHALLENGE_MARKER
          and len(rows()) == before, f"{code} {code2}")

    ledger_dir = TMP / "ledger-is-dir"
    ledger_dir.mkdir()
    os.environ[TL.LEDGER_ENV] = str(ledger_dir)
    code, body = _call(url + "/v1/triggers/nope-src",
                       {"id": "x5", "title": "账本故障未知源"})
    raw = json.dumps(challenge_payload).encode("utf-8")
    code2, body2 = _call(url + "/v1/triggers/slack-hook", None,
                         headers=_slack_sig(raw), raw=raw)
    gw_cfg.write_text("{bad config", encoding="utf-8")
    code3, body3 = _call(url + "/v1/triggers/ci",
                         {"id": "x6", "title": "账本故障配置坏"})
    gw_cfg.write_text(json.dumps(GOOD_CFG), encoding="utf-8")
    os.environ[TL.LEDGER_ENV] = str(LEDGER)
    check("账本写失败入口回 500 明说、challenge 不应答",
          code == 500 and "账本" in str(body.get("error") or "")
          and code2 == 500 and "challenge" not in body2
          and code3 == 500
          and "账本" in str(body3.get("error") or ""),
          f"{code} {code2} {code3} {body2}")
    check("账本故障期间无新行、恢复后未知源照常落账",
          len(rows()) == before
          and _call(url + "/v1/triggers/nope-src",
                    {"id": "x7", "title": "恢复后探测"})[0] == 404
          and rows()[-1]["outcome"] == "unknown_trigger")
finally:
    server.shutdown()
    server.server_close()

print("\n[D] 控制台/doctor 读入口计数")
store = TopicStore(root=TMP / "topics")
view = SV.triggers_view(store, config_path=gw_cfg,
                        state_path=TMP / "pump-state.json",
                        ledger_path=LEDGER)
check("控制台 triggers 面账本带入口计数",
      view["ledger"]["by_entry_outcome"]["challenge"] == 1
      and view["ledger"]["entry_count"] >= 4)
env = {TL.LEDGER_ENV: str(LEDGER),
       "AGENT_STACK_TRIGGERS_CONFIG": str(gw_cfg)}
state = SD.trigger_states(env)
check("doctor triggers 面账本带入口计数",
      state["ledger"]["by_entry_outcome"]["unknown_trigger"] >= 2
      and state["ledger"]["dispatch_count"] >= 1)
snap = SD.snapshot(env=env, config_dir=TMP)
rendered = SD.render_text(snap)
check("doctor render 明示入口层计数",
      "入口层" in rendered and "未知源" in rendered
      and "challenge" in rendered, rendered[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
for _a, _v in _real.items():
    setattr(LIM, _a, _v)
shutil.rmtree(TMP, ignore_errors=True)
if _bad:
    print("失败项：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
