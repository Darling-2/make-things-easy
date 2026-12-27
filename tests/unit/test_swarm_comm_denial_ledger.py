#!/usr/bin/env python3
"""通信拒绝真账本（第六十八批）回归。

钉住：queue.send 矩阵拒绝先落拒绝账本再抛
CommunicationDenied（消息不入队不敲门、正文只存指纹、
脱敏截断、分类走 flows.deny_category 单一事实源），账本
与队列同根、env 可关/改落点、轮转共用 ledger_rotation
跨段读；落账失败挂 ledger_error 照常拒绝不放行。控制台
handoff 面真账 count 与存量复核 denied 并列不相加，矩阵
未启用 denied 写未知、真账照常给，关闭/无从定位/读不出
count 写 null、账本不存在写 0 只表示账上没有。doctor
账本面第五本账 denial + 开关面 + 坏行 warnings。dashboard
真账子面五态渲染，Node 不可用时明说跳过渲染段。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# console 已拆 html/css/js（main 结构）：接线断言读三件套拼接，
# Swarm 页 section 在 html、样式在 css、渲染在 js。
class _ConsoleAssets:
    def read_text(self, encoding="utf-8"):
        return "".join((ROOT / "dashboard" / name).read_text(
            encoding=encoding)
            for name in ("console.html", "console.css", "console.js"))


HTML = _ConsoleAssets()
VIEWS = ROOT / "src" / "agent_stack" / "apps" / "swarm" / "views.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.apps import swarm_views as SV               # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.gateways.message import denial_ledger as DL  # noqa: E402
from agent_stack.gateways.message import queue as Q          # noqa: E402
from agent_stack.gateways.message.flows import (             # noqa: E402
    CommunicationPolicy, deny_category)
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []

_ENVS = ("AGENT_STACK_COMM_FLOWS", DL.LEDGER_ENV,
         ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
         ROT.KEEP_SEGMENTS_ENV)
_saved = {k: os.environ.get(k) for k in _ENVS}
for _k in _ENVS:
    os.environ.pop(_k, None)


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def denied_send(*args, **kw):
    try:
        Q.send(*args, **kw)
    except Q.CommunicationDenied as exc:
        return exc
    return None


tmp = Path(tempfile.mkdtemp(prefix="swarm-comm-denial-"))
store = TopicStore(tmp / "topics")
qroot = tmp / "queue"
pol = CommunicationPolicy(["coordinator>worker",
                           "worker>coordinator", "coordinator>@all"])

print("[A] 接线锚点")
views_src = VIEWS.read_text(encoding="utf-8")
html = HTML.read_text(encoding="utf-8")
check("flows 分类单一事实源 + 账本模块",
      deny_category("未声明的通信边: a > b") == "undeclared_edge"
      and (ROOT / "src/agent_stack/gateways/message"
           / "denial_ledger.py").exists())
check("控制台真账子面 + dashboard 渲染",
      '"denial_ledger"' in views_src
      and "function swDenialLedger(dl)" in html
      and "swDenialLedger(comm ? comm.denial_ledger : null)" in html)

print("[B] 拒绝落账：分类/脱敏/不入队")
secret = "sk-" + "a" * 24
exc = denied_send("worker", f"正文 {secret}", sender="trigger:nightly",
                  root=qroot, policy=pol)
check("未声明边拒绝带分类、无落账错误",
      exc is not None and exc.category == "undeclared_edge"
      and exc.ledger_error == "")
check("消息不入队不敲门",
      Q.inbox("worker", root=qroot) == []
      and not (qroot / ".wake").exists())
ledger_file = qroot / DL.LEDGER_NAME
raw = ledger_file.read_text(encoding="utf-8")
row = json.loads(raw)
check("账本与队列同根、正文只存指纹不存原文",
      row["sender"] == "trigger:nightly"
      and row["sender_kind"] == "trigger"
      and row["recipient_kind"] == "local"
      and row["category"] == "undeclared_edge"
      and secret not in raw and "正文" not in raw
      and row["content_ref"] and row["content_chars"] > 0)
exc2 = denied_send("@all", "done", sender="worker",
                   type="worker_done", root=qroot, policy=pol)
exc3 = denied_send("worker", "hi", sender="worker",
                   root=qroot, policy=pol)
exc4 = denied_send("worker", "hi", sender="a2a:",
                   root=qroot, policy=pol)
summary = DL.denial_summary(queue_root=qroot, env={})
check("完成类群发/自发/主体非法逐类落账",
      exc2.category == "completion_group"
      and exc3.category == "self_send"
      and exc4.category == "invalid_subject"
      and summary["count"] == 4
      and summary["by_category"]["completion_group"] == 1
      and summary["by_category"]["empty_endpoint"] == 0
      and summary["directions"].get("local->group:all") == 1,
      str(summary["by_category"]))
check("recent 不含正文、路径汇总带定位",
      all("content" not in r for r in summary["recent"])
      and summary["path"] == str(ledger_file)
      and summary["exists"] is True and summary["bad_rows"] == 0)

print("[C] 放行/矩阵关不建账本，env 开关与改落点")
q2 = tmp / "q2"
Q.send("worker", "hi", sender="coordinator", root=q2, policy=pol)
check("声明边放行不落拒绝账",
      not (q2 / DL.LEDGER_NAME).exists()
      and len(Q.inbox("worker", root=q2)) == 1)
Q.send("anyone", "done", sender="whoever", type="worker_done",
       root=q2)
check("矩阵关行为不变、不建账本",
      not (q2 / DL.LEDGER_NAME).exists())
os.environ[DL.LEDGER_ENV] = "off"
try:
    exc_off = denied_send("worker", "x", sender="trigger:nightly",
                          root=q2, policy=pol)
finally:
    os.environ.pop(DL.LEDGER_ENV, None)
check("账本关闭：照常拒绝不落账",
      exc_off is not None and exc_off.ledger_error == ""
      and not (q2 / DL.LEDGER_NAME).exists())
custom = tmp / "elsewhere" / "denials.jsonl"
os.environ[DL.LEDGER_ENV] = str(custom)
try:
    denied_send("worker", "x", sender="trigger:nightly",
                root=q2, policy=pol)
finally:
    os.environ.pop(DL.LEDGER_ENV, None)
check("env 改落点：账落自定义路径、队列根无账本",
      custom.exists() and not (q2 / DL.LEDGER_NAME).exists()
      and DL.denial_summary(env={DL.LEDGER_ENV: str(custom)})
      ["count"] == 1)
os.environ["AGENT_STACK_COMM_FLOWS"] = "coordinator>worker"
try:
    exc_env = denied_send("planner", "x", sender="worker", root=q2)
finally:
    os.environ.pop("AGENT_STACK_COMM_FLOWS", None)
check("env 矩阵拒绝同样落账",
      exc_env is not None
      and DL.denial_summary(queue_root=q2, env={})["count"] == 1)

print("[D] 落账失败不掩盖拒绝、不放行")
blocker = tmp / "blocker"
blocker.mkdir()
os.environ[DL.LEDGER_ENV] = str(blocker)  # 路径是目录，append 必失败
try:
    exc_fail = denied_send("worker", "x", sender="trigger:nightly",
                           root=q2, policy=pol)
finally:
    os.environ.pop(DL.LEDGER_ENV, None)
check("落账失败挂 ledger_error、拒绝照常、消息不入队",
      exc_fail is not None and exc_fail.ledger_error
      and exc_fail.category == "undeclared_edge"
      and len(Q.inbox("worker", root=q2)) == 1)

print("[E] 轮转共用 ledger_rotation、跨段读")
q3 = tmp / "q3"
os.environ[ROT.MAX_LINES_ENV] = "2"
os.environ[ROT.MAX_BYTES_ENV] = "0"
os.environ[ROT.KEEP_SEGMENTS_ENV] = "1"
try:
    for i in range(5):
        denied_send("worker", f"x{i}", sender="trigger:nightly",
                    root=q3, policy=pol)
finally:
    for k in (ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
              ROT.KEEP_SEGMENTS_ENV):
        os.environ.pop(k, None)
rot = DL.denial_summary(queue_root=q3, env={})
check("轮转归档+保留段跨段计数",
      rot["archive_segments"] >= 1
      and rot["segments"] == rot["archive_segments"] + 1
      and rot["count"] == rot["total_lines"]
      and 2 <= rot["count"] <= 5
      and rot["rotation"]["enabled"] is True,
      str({k: rot[k] for k in ("count", "total_lines", "segments")}))

print("[F] 读面五态：不存在/关闭/无从定位/读不出/坏行")
none_sum = DL.denial_summary(queue_root=tmp / "nope", env={})
check("账本不存在 count 真零（账上没有）",
      none_sum["exists"] is False and none_sum["count"] == 0
      and none_sum["by_category"]["undeclared_edge"] == 0)
off_sum = DL.denial_summary(queue_root=qroot,
                            env={DL.LEDGER_ENV: "off"})
check("关闭 count null + disabled 明示",
      off_sum["disabled"] is True and off_sum["count"] is None
      and off_sum["by_category"] is None)
unconf = DL.denial_summary(env={})
check("无从定位 count null + unconfigured 分开报",
      unconf["unconfigured"] is True
      and unconf["disabled"] is False and unconf["count"] is None)
bad_sum = DL.denial_summary(env={DL.LEDGER_ENV: str(blocker)})
check("读不出来 count null + error 明说",
      bad_sum["count"] is None and bad_sum["error"]
      and bad_sum["exists"] is None)
q4 = tmp / "q4"
q4.mkdir()
(q4 / DL.LEDGER_NAME).write_text(
    "not-json\n" + json.dumps({"category": "nope",
                               "sender": "a"}) + "\n"
    + json.dumps({"category": "self_send", "sender": "a",
                  "recipient": "a", "sender_kind": "local",
                  "recipient_kind": "local", "type": "request",
                  "at": "2026-12-24 00:00:00"}) + "\n",
    encoding="utf-8")
bad_rows = DL.denial_summary(queue_root=q4, env={})
check("坏行计数跳过、有效行照常",
      bad_rows["count"] == 1 and bad_rows["bad_rows"] == 2
      and bad_rows["by_category"]["self_send"] == 1)

print("[G] 控制台：真账与复核并列不相加")
# 存量里放一条按当前矩阵会被拒的消息（矩阵关时入队），
# 真账已有 4 条历史拒绝：两数必须分开报。
Q.send("planner", "存量", sender="worker", root=qroot)
face = SV.handoff_ledger(store, queue_root=qroot, policy=pol, env={})
comm = face["comm"]
check("真账 count 与复核 denied 分开报",
      comm["denial_ledger"]["count"] == 4
      and comm["denied"] == 1
      and comm["denial_ledger"]["by_category"]
      ["undeclared_edge"] == 1
      and "path" not in comm["denial_ledger"]
      and "不相加" in face["note"],
      str(comm.get("denial_ledger")))
face_off = SV.handoff_ledger(store, queue_root=qroot, env={})
check("矩阵未启用 denied 未知、真账照常给",
      face_off["comm"]["denied"] is None
      and face_off["comm"]["denial_ledger"]["count"] == 4)
face_unconf = SV.handoff_ledger(store, env={})
check("队列未配置真账 unconfigured 计数 null",
      face_unconf["comm"]["denial_ledger"]["unconfigured"] is True
      and face_unconf["comm"]["denial_ledger"]["count"] is None)

print("[H] doctor 第五本账 + 开关 + warnings")
denv = {"AGENT_STACK_QUEUE": str(qroot),
        "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
        "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
        "AGENT_STACK_LIFE_DIR": str(tmp / "life")}
state = SD.ledger_states(env=denv)
names = [r["name"] for r in state["ledgers"]]
drow = next(r for r in state["ledgers"] if r["name"] == "denial")
check("账本面五行含 denial、分类分布随行",
      names == ["trigger", "push", "decision", "audit", "denial"]
      and drow["valid_rows"] == 4
      and drow["by_category"]["completion_group"] == 1
      and "五本账共用内置轮转" in state["note"])
sw = {s["name"]: s for s in SD.switch_states(denv)}
check("开关面 comm_denial_ledger 默认开",
      sw["comm_denial_ledger"]["effective"] is True
      and "五本账共用" in sw["ledger_rotation"]["note"])
snap = SD.snapshot(env={**denv, "AGENT_STACK_COMM_DENIAL_LEDGER":
                        str(q4 / DL.LEDGER_NAME)})
codes = {w["code"] for w in snap["warnings"]}
check("坏行进 doctor warnings",
      "denial_ledger_bad_rows" in codes, str(sorted(codes)))

print("[I] dashboard Node 渲染")
node = shutil.which("node")
if not node:
    print("  - node 不可用，明说跳过渲染段")
else:
    fixture = face
    start = html.index("// ── Swarm 面（第二十六批")
    end = html.index("let REFRESH_INFLIGHT", start)
    segment = html[start:end]
    harness = r"""
const els = {};
function mkEl() { return { innerHTML: "", textContent: "", value: "",
  dataset: {}, style: {}, classList: { toggle() {}, add() {}, remove() {} },
  querySelectorAll: () => [], querySelector: () => null }; }
global.document = { querySelector: (s) => els[s] || (els[s] = mkEl()),
  querySelectorAll: () => [] };
const $ = (s) => document.querySelector(s);
const $$ = () => [];
const esc = (v) => String(v ?? "").replace(/&/g, "&amp;")
  .replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const state = { lang: "zh", topics: [], swarmTopic: "", swarm: null,
  swarmAt: 0, tab: "swarm" };
const tr = (zh, en) => state.lang === "en" ? en : zh;
const when = (t) => t || "";
let apiImpl = async () => null;
const api = (p) => apiImpl(p);
const loadTopics = async () => {};
"""
    script = harness + segment + r"""
const fixture = JSON.parse(process.argv[2]);
const out = swHandoff(fixture);
const missing = swDenialLedger(null);
const off = swDenialLedger({disabled: true, count: null});
const unconf = swDenialLedger({unconfigured: true, count: null});
const unreadable = swDenialLedger({count: null, error: "boom<x>"});
const zero = swDenialLedger({count: 0, exists: false, bad_rows: 0,
  segments: 0, by_category: {}, directions: {}, recent: []});
state.lang = "en";
const en = swHandoff(fixture);
console.log(JSON.stringify({out, missing, off, unconf, unreadable,
  zero, en}));
"""
    js = tmp / "render.js"
    js.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(js), json.dumps(fixture)],
                          capture_output=True, text=True, timeout=60)
    check("node 渲染不抛", proc.returncode == 0, proc.stderr[-400:])
    if proc.returncode == 0:
        r = json.loads(proc.stdout)
        check("渲染真账/复核并列",
              "拒绝真账" in r["out"] and "真拒绝尝试" in r["out"]
              and "复核会被拒" in r["out"]
              and "undeclared_edge" in r["out"])
        check("缺失/关闭/无从定位/读不出写未知、转义",
              "历史拒绝未知" in r["missing"]
              and "已关闭" in r["off"]
              and "无从定位" in r["unconf"]
              and "boom&lt;x&gt;" in r["unreadable"])
        check("账本不存在真零口径明说",
              "账上为零" in r["zero"])
        check("英文渲染", "Denial ledger" in r["en"]
              and "denied attempts" in r["en"])

for _k, _v in _saved.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
