#!/usr/bin/env python3
"""triggers 受理账本测试（第三十四批）。

钉住的语义：每次 dispatch 结果（受理 created/duplicate、
过滤、验签/形状/intake 拒绝）只追加账本一行，带原因与
幂等键；脱敏不存正文（goal/body/title 不进账本，原因文本
过 redact）；账本关闭（env=off）dispatch 行为不变且读面
计数 null 不写 0；账本写失败明确抛错（gateway 500 让对面
重试，幂等键兜底不重复建 topic）；坏行计数跳过、窗口
截断明说；控制台 triggers 面与 swarm doctor 读三态计数。
gateway 部分真 HTTP 随机端口。全程临时目录。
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
SECRET_ENV = "TRIG_LEDGER_TEST_SECRET"
SECRET = "ledger" + "-test-" + "secret"
BODY_MARKER = "正文标记" + "XYZ" + "不应进账本"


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


TMP = Path(tempfile.mkdtemp(prefix="stack-trig-ledger-"))
LEDGER = TMP / "life" / "trigger-dispatch-events.jsonl"
os.environ[TL.LEDGER_ENV] = str(LEDGER)
os.environ["AGENT_STACK_HOME"] = str(TMP / "home")
os.environ["AGENT_STACK_TOPICS"] = str(TMP / "topics-default")
os.environ[SECRET_ENV] = SECRET
os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)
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


def mk_store(tag: str) -> TopicStore:
    root = TMP / f"topics-{tag}"
    root.mkdir(parents=True, exist_ok=True)
    return TopicStore(root=root)


def rows() -> list[dict]:
    return TL.scan_trigger_ledger(path=LEDGER)["rows"]


print("[A] 账本单元：落账/脱敏/坏行/截断/关闭")
check("账本不存在计数 0 是数过的事实",
      TL.ledger_summary(path=LEDGER)["count"] == 0
      and TL.ledger_summary(path=LEDGER)["exists"] is False)
fake_secret = "api_key=" + "x" * 24
row = TL.record_dispatch(
    trigger="unit-src", kind="webhook", outcome="rejected",
    reason_code="invalid", reason=f"形状坏 {fake_secret}",
    request_id="trigger:unit-src:evt-0", event="webhook",
    path=LEDGER)
check("record 返回脱敏行且不带正文字段",
      row is not None and fake_secret not in row["reason"]
      and "[REDACTED]" in row["reason"]
      and not ({"goal", "body", "title", "note", "meta"} & set(row)),
      f"{row}")
check("outcome 不在词表当场拒绝不落坏账",
      isinstance(_raises(lambda: TL.record_dispatch(
          trigger="x", kind="webhook", outcome="maybe",
          reason_code="error", path=LEDGER)), ValueError)
      and len(rows()) == 1)
with open(LEDGER, "a", encoding="utf-8") as f:
    f.write("{not json\n")
    f.write(json.dumps({"trigger": "x", "outcome": "maybe"}) + "\n")
summary = TL.ledger_summary(path=LEDGER)
check("坏行计数跳过不冒充没发生",
      summary["count"] == 1 and summary["bad_rows"] == 2
      and summary["by_outcome"] == {"accepted": 0, "filtered": 0,
                                     "rejected": 1,
                                     "unknown_trigger": 0,
                                     "config_error": 0,
                                     "challenge": 0}
      and summary["entry_count"] == 0
      and summary["dispatch_count"] == 1,
      f"{summary}")
check("窗口截断明说、计数只覆盖窗口",
      TL.ledger_summary(path=LEDGER, scan_limit=1)["truncated"] is True)
check("env=off 关闭：record 不写、汇总计数 null 不写 0",
      TL.record_dispatch(trigger="x", kind="webhook",
                         outcome="accepted", reason_code="created",
                         env={TL.LEDGER_ENV: "off"}) is None
      and TL.ledger_summary(env={TL.LEDGER_ENV: "off"})["count"]
      is None
      and TL.ledger_summary(
          env={TL.LEDGER_ENV: "off"})["disabled"] is True)
check("注入 env 无 home 路径无从定位写 null 不偷读真账本",
      TL.ledger_path(env={}) is None
      and TL.ledger_summary(env={})["count"] is None)
LEDGER.unlink()

print("\n[B] dispatch_event 三态落账")
store = mk_store("dispatch")
wh = TR.TriggerConfig(name="ci", kind="webhook", allow_unsigned=True)
req1, res1 = TR.dispatch_event(
    wh, {"id": "evt-1", "title": "CI 红了", "body": BODY_MARKER},
    store=store)
req2, res2 = TR.dispatch_event(
    wh, {"id": "evt-1", "title": "CI 红了", "body": BODY_MARKER},
    store=store)
check("受理 created + 重放 duplicate 两行、幂等键与 topic 留痕",
      res1.created and not res2.created
      and [r["reason_code"] for r in rows()] == ["created", "duplicate"]
      and rows()[0]["request_id"] == "trigger:ci:evt-1"
      and rows()[0]["topic_ref"] == hashlib.sha256(
          res1.topic.encode("utf-8")).hexdigest()[:16]
      and res1.topic not in LEDGER.read_text(encoding="utf-8")
      and rows()[0]["created"] is True
      and rows()[1]["created"] is False)
check("正文/标题不进账本文件",
      BODY_MARKER not in LEDGER.read_text(encoding="utf-8")
      and "CI 红了" not in LEDGER.read_text(encoding="utf-8"))

gh = TR.TriggerConfig(name="repo-issues", kind="github_issue", allow_unsigned=True)
issue = {"action": "closed", "delivery_id": "d-9",
         "issue": {"number": 7, "title": "导出按钮没反应",
                   "body": "点击后无响应，需要修复并补测试",
                   "html_url": "https://example.invalid/issues/7",
                   "labels": [], "user": {"login": "someone"},
                   "updated_at": "2026-12-22T00:00:00Z"},
         "repository": {"full_name": "Darling-2/make-things-easy"}}
req, res = TR.dispatch_event(gh, issue, store=store)
check("过滤落账：filtered + 原因明说 + 幂等键 null",
      req is None and res is None
      and rows()[-1]["outcome"] == "filtered"
      and rows()[-1]["request_id"] is None
      and rows()[-1]["event"] == "issues:closed"
      and "过滤" in rows()[-1]["reason"], f"{rows()[-1]}")

signed = TR.TriggerConfig(name="signed", kind="webhook",
                          secret_env=SECRET_ENV)
body = b'{"id":"evt-9","title":"signed event title here"}'
exc = _raises(lambda: TR.dispatch_event(
    signed, {"id": "evt-9", "title": "签名不对的事件标题"},
    body=body, signature="0" * 64, store=store))
check("验签拒绝落账 signature 且不建 topic",
      isinstance(exc, TR.TriggerError)
      and rows()[-1]["outcome"] == "rejected"
      and rows()[-1]["reason_code"] == "signature")
exc = _raises(lambda: TR.dispatch_event(
    wh, {"title": "没有事件 id 的标题啊"}, store=store))
check("形状坏掉落账 invalid 带原因",
      isinstance(exc, TR.TriggerError)
      and rows()[-1]["reason_code"] == "invalid"
      and rows()[-1]["reason"], f"{rows()[-1]}")

os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "0"
req, res = TR.dispatch_event(
    wh, {"id": "evt-quota", "title": "提交口关闭时不应受理"},
    store=store)
os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)
check("intake 拒绝落账 submit_rejected 带幂等键",
      res is not None and not res.ok
      and rows()[-1]["outcome"] == "rejected"
      and rows()[-1]["reason_code"] == "submit_rejected"
      and rows()[-1]["request_id"] == "trigger:ci:evt-quota",
      f"{res} {rows()[-1]}")

sch = TR.TriggerConfig(name="nightly", kind="schedule",
                       goal_template="夜间审计：汇总回归失败",
                       interval_minutes=1440)
req, res = TR.dispatch_event(sch, {"slot": "2026-12-22"}, store=store)
check("schedule 受理落账事件标签 schedule",
      res.ok and rows()[-1]["event"] == "schedule"
      and rows()[-1]["kind"] == "schedule")

linear = TR.TriggerConfig(name="linear-hook", kind="webhook",
                          secret_env=SECRET_ENV,
                          signature_scheme="linear")
payload = {"type": "Initiative", "action": "create",
           "webhookTimestamp": 1700000000000,
           "data": {"id": "ini-1", "name": "未知类型事件"}}
raw = json.dumps(payload).encode("utf-8")
sig = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
req, res = TR.dispatch_event(
    linear, payload, body=raw, signature=sig,
    now=1700000000, store=store)
check("未知平台类型过滤落账、标签白名单不抄原文",
      req is None and rows()[-1]["outcome"] == "filtered"
      and rows()[-1]["event"] == "linear_event", f"{rows()[-1]}")

print("\n[C] file_drop 落账与账本写失败")
inbox = TMP / "inbox"
inbox.mkdir()
(inbox / "fix-login.md").write_text("修复登录超时\n\n复现步骤见附件说明。",
                                    encoding="utf-8")
archive = TMP / "inbox-done"
fd = TR.TriggerConfig(name="inbox", kind="file_drop",
                      directory=str(inbox), archive_dir=str(archive))
before = len(rows())
results = TR.dispatch_file_drop(fd, store=mk_store("filedrop"))
check("file_drop 受理落账 + 归档照常",
      len(results) == 1 and results[0][1].ok
      and len(rows()) == before + 1
      and rows()[-1]["event"] == "file_drop"
      and rows()[-1]["request_id"].startswith("trigger:inbox:file:")
      and (archive / "fix-login.md").exists())
bad_inbox = TMP / "inbox-bad"
bad_inbox.mkdir()
(bad_inbox / "broken.json").write_text("{not json", encoding="utf-8")
exc = _raises(lambda: TR.dispatch_file_drop(
    TR.TriggerConfig(name="inbox-bad", kind="file_drop",
                     directory=str(bad_inbox)),
    store=mk_store("filedrop-bad")))
check("file_drop 坏 JSON 落账 invalid 后抛出",
      isinstance(exc, TR.TriggerError)
      and rows()[-1]["reason_code"] == "invalid"
      and rows()[-1]["trigger"] == "inbox-bad")

ledger_dir = TMP / "ledger-is-dir"
ledger_dir.mkdir()
os.environ[TL.LEDGER_ENV] = str(ledger_dir)
store_fail = mk_store("ledger-fail")
exc = _raises(lambda: TR.dispatch_event(
    wh, {"id": "evt-ledger-fail", "title": "账本写失败也要明说"},
    store=store_fail))
check("账本写失败明确抛 OSError 不静默丢账",
      isinstance(exc, OSError), f"{exc!r}")
check("受理已建 topic、重试靠幂等落回不重复建",
      len(store_fail.list()) == 1)
os.environ[TL.LEDGER_ENV] = str(LEDGER)
req, res = TR.dispatch_event(
    wh, {"id": "evt-ledger-fail", "title": "账本写失败也要明说"},
    store=store_fail)
check("账本恢复后重投 duplicate 落账、topic 仍一个",
      res.ok and not res.created and len(store_fail.list()) == 1
      and rows()[-1]["reason_code"] == "duplicate")
os.environ[TL.LEDGER_ENV] = str(ledger_dir)
exc = _raises(lambda: TR.dispatch_event(gh, issue, store=store))
os.environ[TL.LEDGER_ENV] = str(LEDGER)
check("过滤事件账本写失败同样抛错不假装过滤成功",
      isinstance(exc, OSError), f"{exc!r}")

os.environ[TL.LEDGER_ENV] = "off"
off_store = mk_store("ledger-off")
req, res = TR.dispatch_event(
    wh, {"id": "evt-off", "title": "账本关闭时受理不变"},
    store=off_store)
os.environ[TL.LEDGER_ENV] = str(LEDGER)
check("账本关闭 dispatch 受理不变且不落账",
      res.ok and res.created
      and all(r["request_id"] != "trigger:ci:evt-off"
              for r in rows()))

print("\n[D] 控制台/doctor 读计数")
summary = TL.ledger_summary(path=LEDGER)
check("汇总三态计数与逐源计数",
      summary["by_outcome"]["accepted"] >= 4
      and summary["by_outcome"]["filtered"] == 2
      and summary["by_outcome"]["rejected"] == 4
      and summary["by_trigger"]["ci"]["accepted"] == 3
      and summary["by_reason_code"]["signature"] == 1,
      f"{summary['by_outcome']} {summary['by_reason_code']}")
cfg_path = TMP / "triggers.json"
cfg_path.write_text(json.dumps({"triggers": [
    {"name": "ci", "kind": "webhook"}]}), encoding="utf-8")
view = SV.triggers_view(store, config_path=cfg_path,
                        state_path=TMP / "pump-state.json",
                        ledger_path=LEDGER)
check("控制台 triggers 面带账本计数子面",
      view["ledger"]["count"] == summary["count"]
      and view["ledger"]["by_outcome"] == summary["by_outcome"]
      and view["ledger"]["recent"][-1]["trigger"] == "ci")
ov = SV.swarm_overview(store, life=TMP / "life",
                       a2a_push_path=TMP / "no-push.jsonl",
                       trigger_ledger_path=LEDGER,
                       dependencies_env={
                           "ORCA_CLI_COMMAND": "definitely-not-orca"})
check("swarm_overview 透传账本路径",
      ov["triggers"]["ledger"]["count"] == summary["count"])
view_off = SV.triggers_view(store, config_path=cfg_path,
                            state_path=TMP / "pump-state.json",
                            ledger_path=None)
os.environ[TL.LEDGER_ENV] = "off"
view_off = SV.triggers_view(store, config_path=cfg_path,
                            state_path=TMP / "pump-state.json")
os.environ[TL.LEDGER_ENV] = str(LEDGER)
check("账本关闭控制台计数 null 明示 disabled",
      view_off["ledger"]["disabled"] is True
      and view_off["ledger"]["count"] is None)

env = {TL.LEDGER_ENV: str(LEDGER),
       "AGENT_STACK_TRIGGERS_CONFIG": str(cfg_path)}
state = SD.trigger_states(env)
check("doctor triggers 面带账本三态计数",
      state["ledger"]["count"] == summary["count"]
      and state["ledger"]["by_outcome"] == summary["by_outcome"])
check("doctor 开关清单登记 trigger_ledger 默认开/off 关",
      {s["name"]: s for s in SD.switch_states({})}["trigger_ledger"]
      ["effective"] is True
      and {s["name"]: s for s in SD.switch_states(
          {TL.LEDGER_ENV: "off"})}["trigger_ledger"]["effective"]
      is False)
check("doctor 注入 env 无 home 账本计数 null 不偷读",
      SD.trigger_states({})["ledger"]["count"] is None)
with open(LEDGER, "a", encoding="utf-8") as f:
    f.write("{bad row\n")
snap = SD.snapshot(env=env, config_dir=TMP)
check("doctor 账本坏行进 warnings",
      any(w["code"] == "trigger_ledger_bad_rows"
          for w in snap["warnings"]), f"{snap['warnings']}")
check("doctor render 明示受理账本计数",
      "受理账本" in SD.render_text(snap)
      and "过滤" in SD.render_text(snap))

print("\n[E] gateway 真 HTTP：验签拒绝/过滤/受理/账本失败")


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_ledger", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url, payload, signature):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json",
               "Content-Type": "application/json",
               "Authorization": "Bearer " + "tkn",
               "X-Signature-256": signature}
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


gw_tmp = TMP / "gateway"
gw_tmp.mkdir()
gw_ledger = gw_tmp / "ledger.jsonl"
os.environ[TL.LEDGER_ENV] = str(gw_ledger)
os.environ["AGENT_STACK_HOME"] = str(gw_tmp / "home")
os.environ["AGENT_STACK_TOPICS"] = str(gw_tmp / "topics")
os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
gw_cfg = gw_tmp / "triggers.json"
gw_cfg.write_text(json.dumps({"triggers": [
    {"name": "ci", "kind": "webhook", "secret_env": SECRET_ENV},
    {"name": "repo-issues", "kind": "github_issue",
     "secret_env": SECRET_ENV, "signature_scheme": "github"},
]}), encoding="utf-8")
gw = _load_gateway()
server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                          triggers_config=str(gw_cfg))
url = f"http://127.0.0.1:{server.server_address[1]}"
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    payload = {"id": "gw-1", "title": "网关受理的事件标题",
               "body": BODY_MARKER}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    good_sig = hmac.new(SECRET.encode(), raw,
                        hashlib.sha256).hexdigest()
    code, body = _call(url + "/v1/triggers/ci", payload, "0" * 64)
    gw_rows = TL.scan_trigger_ledger(path=gw_ledger)["rows"]
    check("gateway 验签预检拒绝 401 且落账 signature",
          code == 401 and len(gw_rows) == 1
          and gw_rows[0]["reason_code"] == "signature",
          f"{code} {gw_rows}")
    code, body = _call(url + "/v1/triggers/ci", payload, good_sig)
    gw_rows = TL.scan_trigger_ledger(path=gw_ledger)["rows"]
    check("gateway 受理 200 落账 created 且正文不进账本",
          code == 200 and body.get("ok")
          and gw_rows[-1]["reason_code"] == "created"
          and gw_rows[-1]["request_id"] == "trigger:ci:gw-1"
          and BODY_MARKER not in gw_ledger.read_text(
              encoding="utf-8"), f"{code} {body}")
    issue_raw = json.dumps(issue, ensure_ascii=False).encode("utf-8")
    gh_sig = "sha256=" + hmac.new(SECRET.encode(), issue_raw,
                                  hashlib.sha256).hexdigest()
    headers_req = urllib.request.Request(
        url + "/v1/triggers/repo-issues", data=issue_raw,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + "tkn",
                 "X-Hub-Signature-256": gh_sig}, method="POST")
    try:
        with urllib.request.urlopen(headers_req, timeout=10) as resp:
            code = int(resp.status)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
    gw_rows = TL.scan_trigger_ledger(path=gw_ledger)["rows"]
    check("gateway 过滤 202 落账 filtered",
          code == 202 and gw_rows[-1]["outcome"] == "filtered",
          f"{code} {gw_rows[-1]}")
    os.environ[TL.LEDGER_ENV] = str(ledger_dir)
    payload2 = {"id": "gw-2", "title": "账本故障时网关应回 500"}
    raw2 = json.dumps(payload2, ensure_ascii=False).encode("utf-8")
    sig2 = hmac.new(SECRET.encode(), raw2, hashlib.sha256).hexdigest()
    code, body = _call(url + "/v1/triggers/ci", payload2, sig2)
    check("gateway 账本写失败 500 明说不假装落账",
          code == 500 and "账本" in str(body.get("error") or ""),
          f"{code} {body}")
    os.environ[TL.LEDGER_ENV] = str(gw_ledger)
    code, body = _call(url + "/v1/triggers/ci", payload2, sig2)
    gw_rows = TL.scan_trigger_ledger(path=gw_ledger)["rows"]
    check("账本恢复后重投幂等落回 duplicate",
          code == 200 and body.get("ok")
          and gw_rows[-1]["reason_code"] == "duplicate",
          f"{code} {body}")
finally:
    server.shutdown()
    server.server_close()

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
for _a, _v in _real.items():
    setattr(LIM, _a, _v)
shutil.rmtree(TMP, ignore_errors=True)
if _bad:
    print("失败项：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
