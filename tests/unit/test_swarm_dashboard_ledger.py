#!/usr/bin/env python3
"""dashboard triggers 账本子面渲染（console.html swTriggerLedger）回归。

钉住第三十六批：触发源卡内渲染受理账本子面——三态计数/逐源/最近行；
关闭/读不到/子面缺失计数未知不写假 0；账本不存在与存在但空两种真零
明说区分；尝试数口径、窗口截断、逐源封顶明说；created 两形与无幂等
键明说；用户文本（源名/原因/幂等键）转义不注入。数据形状与
trigger_ledger.ledger_summary / swarm_views.triggers_view 对齐（真落账
真读面）。不依赖浏览器/npm；Node 不可用时只跑接线+数据层并明说跳过。
"""
from __future__ import annotations

import json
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
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


text = HTML.read_text(encoding="utf-8")

print("[A] 接线：账本子面函数与触发源卡调用")
for anchor, label in [
    ("function swTriggerLedger(led)", "账本子面渲染函数"),
    ("body += swTriggerLedger(f.ledger);", "触发源卡接账本子面"),
    ("受理账本（dispatch 流水）", "子面标题"),
    ("AGENT_STACK_TRIGGER_LEDGER=off", "关闭口径明说"),
]:
    check(label, text.count(anchor) >= 1, anchor)

print("[B] 数据形状：真落账 → triggers_view.ledger 对齐渲染消费")
from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.gateways.external import trigger_ledger as TL  # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

with tempfile.TemporaryDirectory(prefix="swarm-ledger-dash-") as td:
    base = Path(td)
    ledger = base / "life" / "trigger-dispatch-events.jsonl"
    TL.record_dispatch(trigger="gh-hook", kind="webhook", scheme="github",
                       outcome="accepted", reason_code="created",
                       request_id="req-1", topic="t-1", created=True,
                       event="issues", path=ledger,
                       at="2026-12-23 01:00:00")
    TL.record_dispatch(trigger="gh-hook", kind="webhook", scheme="github",
                       outcome="accepted", reason_code="duplicate",
                       request_id="req-1", topic="t-1", created=False,
                       event="issues", path=ledger,
                       at="2026-12-23 01:01:00")
    TL.record_dispatch(trigger="slack-hook", kind="webhook",
                       scheme="slack", outcome="filtered",
                       reason_code="filtered", reason="message 未开启",
                       event="message", path=ledger,
                       at="2026-12-23 01:02:00")
    TL.record_dispatch(trigger="slack-hook", kind="webhook",
                       scheme="slack", outcome="rejected",
                       reason_code="signature", reason="签名不对",
                       path=ledger, at="2026-12-23 01:03:00")
    TL.record_entry(trigger="nope-hook", outcome="unknown_trigger",
                    reason="未知触发源", event="gateway_entry",
                    path=ledger, at="2026-12-23 01:04:00")
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("{坏行不是 json\n")
    store = TopicStore(base / "topics")
    view = SV.triggers_view(store, config_path=base / "no-triggers.json",
                            state_path=base / "no-pump.json",
                            ledger_path=ledger)
    led = view["ledger"]
    check("三态+入口计数真数", led["count"] == 5
          and led["dispatch_count"] == 4 and led["entry_count"] == 1
          and led["by_outcome"] == {"accepted": 2, "filtered": 1,
                                    "rejected": 1, "unknown_trigger": 1,
                                    "config_error": 0, "challenge": 0}
          and led["by_entry_outcome"] == {"unknown_trigger": 1,
                                          "config_error": 0,
                                          "challenge": 0}, str(led))
    check("坏行计数", led["bad_rows"] == 1 and led["exists"] is True)
    check("逐源计数+最近结果",
          led["by_trigger"]["gh-hook"]["total"] == 2
          and led["by_trigger"]["slack-hook"]["latest_outcome"]
          == "rejected"
          and led["by_trigger"]["slack-hook"]["latest_reason_code"]
          == "signature", str(led["by_trigger"]))
    check("最近行形状（created 两形/无幂等键 null）",
          [r["created"] for r in led["recent"]]
          == [True, False, None, None, None]
          and led["recent"][-1]["outcome"] == "unknown_trigger"
          and led["recent"][-1]["request_id"] is None
          and led["recent"][0]["topic_ref"], str(led["recent"]))
    missing = TL.ledger_summary(path=base / "never.jsonl")
    check("账本不存在 exists=False count=0（真零）",
          missing["exists"] is False and missing["count"] == 0
          and missing["dispatch_count"] == 0
          and missing["entry_count"] == 0
          and missing["by_outcome"] == {"accepted": 0, "filtered": 0,
                                        "rejected": 0,
                                        "unknown_trigger": 0,
                                        "config_error": 0,
                                        "challenge": 0})
    off = TL.ledger_summary(env={"AGENT_STACK_TRIGGER_LEDGER": "off"})
    check("关闭 disabled=True count=None（不写 0）",
          off["disabled"] is True and off["count"] is None
          and off["by_outcome"] is None)
    unreadable = TL.ledger_summary(path=base)  # 目录读不出
    check("读不出 error+count=None（不冒充空账本）",
          unreadable["count"] is None and bool(unreadable["error"]),
          str(unreadable))

print("[C] 真实渲染函数（Node）")
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线+数据层已跑）")
else:
    start = text.index("// ── Swarm 面（第二十六批）")
    end = text.index("let REFRESH_INFLIGHT", start)
    segment = text[start:end]
    harness = r"""
const esc = (s) => String(s == null ? "" : s).replace(/[&<>\"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const state = { lang: "zh", topics: [], swarm: null, swarmAt: 0, swarmTopic: "" };
const tr = (zh, en) => state.lang === "en" ? en : zh;
const when = (s) => String(s || "").replace(/^\d{4}-/, "");
const els = {};
function $(sel) {
  if (!els[sel]) els[sel] = { innerHTML: "", textContent: "", value: "",
                              onclick: null, onchange: null };
  return els[sel];
}
async function loadTopics() {}
let apiImpl = async () => null;
const api = (path) => apiImpl(path);
"""
    base_face = {"sources": [], "error": "", "recent_dispatched": [],
                 "dispatched_total": None, "source": "triggers.json + 受理账本"}
    full = dict(base_face, ledger={
        "disabled": False, "exists": True, "count": 5, "bad_rows": 2,
        "total_lines": 3000, "truncated": True, "error": "",
        "dispatch_count": 4, "entry_count": 1,
        "by_outcome": {"accepted": 2, "filtered": 1, "rejected": 1,
                       "unknown_trigger": 1, "config_error": 0,
                       "challenge": 0},
        "by_entry_outcome": {"unknown_trigger": 1, "config_error": 0,
                             "challenge": 0},
        "by_reason_code": {"created": 1, "duplicate": 1, "filtered": 1,
                           "signature": 1, "unknown_trigger": 1},
        "by_trigger": {
            "gh-hook": {"trigger": "gh-hook", "total": 3, "accepted": 2,
                        "filtered": 1, "rejected": 0,
                        "latest_at": "2026-12-23 01:02:00",
                        "latest_outcome": "filtered",
                        "latest_reason_code": "filtered"},
            "evil<script>": {"trigger": "evil<script>", "total": 2,
                             "accepted": 0, "filtered": 0, "rejected": 1,
                             "unknown_trigger": 1, "config_error": 0,
                             "challenge": 0,
                             "latest_at": "2026-12-23 01:04:00",
                             "latest_outcome": "unknown_trigger",
                             "latest_reason_code": "unknown_trigger"}},
        "by_trigger_truncated": True,
        "recent": [
            {"at": "2026-12-23 01:00:00", "trigger": "gh-hook",
             "kind": "webhook", "scheme": "github", "event": "issues",
             "outcome": "accepted", "reason_code": "created",
             "reason": "", "request_id": "req-1",
             "topic_ref": "abc123", "created": True},
            {"at": "2026-12-23 01:01:00", "trigger": "gh-hook",
             "kind": "webhook", "scheme": "github", "event": "issues",
             "outcome": "accepted", "reason_code": "duplicate",
             "reason": "", "request_id": "req-1",
             "topic_ref": "abc123", "created": False},
            {"at": "2026-12-23 01:03:00", "trigger": "evil<script>",
             "kind": "webhook", "scheme": "slack", "event": "",
             "outcome": "rejected", "reason_code": "signature",
             "reason": "签名不对 <b>x</b>", "request_id": None,
             "topic_ref": None, "created": None},
            {"at": "2026-12-23 01:04:00", "trigger": "nope-hook",
             "kind": "", "scheme": "", "event": "gateway_entry",
             "outcome": "unknown_trigger",
             "reason_code": "unknown_trigger", "reason": "未知触发源",
             "request_id": None, "topic_ref": None, "created": None}],
        "latest_at": "2026-12-23 01:04:00", "source": "受理账本"})
    disabled = dict(base_face, ledger={
        "disabled": True, "exists": None, "count": None, "bad_rows": None,
        "total_lines": None, "truncated": None, "error": "",
        "by_outcome": None, "by_reason_code": None, "by_trigger": None,
        "by_trigger_truncated": None, "recent": None, "latest_at": None,
        "source": "受理账本"})
    unreadable = dict(base_face, ledger={
        "disabled": False, "exists": None, "count": None, "bad_rows": None,
        "total_lines": None, "truncated": None,
        "error": "PermissionError: <denied>", "by_outcome": None,
        "by_reason_code": None, "by_trigger": None,
        "by_trigger_truncated": None, "recent": None, "latest_at": None,
        "source": "受理账本"})
    missing_face = dict(base_face)  # 无 ledger 键：子面缺失
    never = dict(base_face, ledger={
        "disabled": False, "exists": False, "count": 0, "bad_rows": 0,
        "total_lines": 0, "truncated": False, "error": "",
        "dispatch_count": 0, "entry_count": 0,
        "by_outcome": {"accepted": 0, "filtered": 0, "rejected": 0,
                       "unknown_trigger": 0, "config_error": 0,
                       "challenge": 0},
        "by_entry_outcome": {"unknown_trigger": 0, "config_error": 0,
                             "challenge": 0},
        "by_reason_code": {}, "by_trigger": {},
        "by_trigger_truncated": False, "recent": [], "latest_at": None,
        "source": "受理账本"})
    empty = dict(base_face, ledger=dict(never["ledger"], exists=True))
    fixtures = {"FULL": full, "DISABLED": disabled,
                "UNREADABLE": unreadable, "MISSING": missing_face,
                "NEVER": never, "EMPTY": empty}
    test_js = r"""
const assert = require("assert");
const F = FIXTURES;

// 全量：三态/逐源/最近行/口径/截断封顶/转义
let html = swTriggers(F.FULL);
assert.ok(html.includes("受理账本（dispatch 流水）"), "子面标题");
assert.ok(html.includes("<b>5</b>"), "账本总行数");
assert.ok(html.includes("dispatch 尝试"), "尝试标签");
assert.ok(html.includes("dispatch 计数是尝试数"), "尝试数口径明说");
assert.ok(html.includes("入口层"), "入口层计数面");
assert.ok(html.includes("未知触发源"), "入口三态标签");
assert.ok(html.includes("入口层（未进 dispatch）"), "入口行明说未进 dispatch");
assert.ok(html.includes("只统计尾部窗口"), "窗口截断明说");
assert.ok(html.includes("共 3000 行"), "截断带总行数");
assert.ok(html.includes("逐源分组已封顶"), "逐源封顶明说");
assert.ok(html.includes("gh-hook") && html.includes("最近 过滤/filtered"),
          "逐源行+最近结果");
assert.ok(html.includes("新建 topic"), "created=true 明说");
assert.ok(html.includes("幂等落回（未重复建）"), "created=false 明说");
assert.ok(html.includes("无幂等键"), "request_id null 明说");
assert.ok(html.includes("topic#abc123"), "topic 指纹展示");
assert.ok(html.indexOf("nope-hook") < html.indexOf("签名不对")
          && html.indexOf("签名不对") < html.indexOf("幂等落回"),
          "最近行新在前（reverse）");
assert.ok(html.includes("evil&lt;script&gt;"), "源名须转义");
assert.ok(!html.includes("evil<script>"), "不得注入原始 HTML");
assert.ok(html.includes("签名不对 &lt;b&gt;x&lt;/b&gt;"), "原因须转义");

// 关闭：计数未知不写 0
html = swTriggers(F.DISABLED);
assert.ok(html.includes("受理账本已关闭"), "关闭明说");
assert.ok(html.includes("计数未知，不写 0"), "关闭不写假 0");
assert.ok(!html.includes("<b>0</b>"), "关闭不得渲染 0 计数");

// 读不到：计数未知+错误转义
html = swTriggers(F.UNREADABLE);
assert.ok(html.includes("受理账本读不到，计数未知"), "读不到明说");
assert.ok(html.includes("PermissionError: &lt;denied&gt;"), "错误须转义");
assert.ok(!html.includes("<b>0</b>"), "读不到不得渲染 0 计数");

// 子面缺失：明说没有数据
html = swTriggers(F.MISSING);
assert.ok(html.includes("受理账本这一子面没有数据，计数未知"), "子面缺失明说");
assert.ok(!html.includes("<b>0</b>"), "子面缺失不得渲染 0 计数");

// 真零两形：不存在 vs 存在但空，0 照常渲染且文案区分
html = swTriggers(F.NEVER);
assert.ok(html.includes("账本文件还不存在——从未 dispatch（数过为零）"),
          "不存在真零明说");
assert.ok(html.includes("<b>0</b>"), "真零计数照常渲染");
html = swTriggers(F.EMPTY);
assert.ok(html.includes("账本里还没有 dispatch 记录（数过为零）"),
          "存在但空真零明说");

// 英文口径抽查
state.lang = "en";
html = swTriggers(F.DISABLED);
assert.ok(html.includes("Dispatch ledger is off"), "英文关闭明说");
html = swTriggers(F.NEVER);
assert.ok(html.includes("never dispatched (counted zero)"), "英文真零明说");
state.lang = "zh";
console.log("swarm dashboard 账本子面渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURES", json.dumps(fixtures, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-ledger-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    check("Node 渲染回归（三态/逐源/最近/缺失明说/真零/转义）",
          proc.returncode == 0
          and "swarm dashboard 账本子面渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
