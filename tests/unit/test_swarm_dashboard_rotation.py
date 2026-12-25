#!/usr/bin/env python3
"""dashboard 账本轮转段数/配置渲染（console.html swLedgerRotation）回归。

钉住第三十八批：受理账本子面与 A2A push 卡共用轮转渲染——开/关/
配置错误三态、段数/归档数、行数/字节阈值（0=该维不触发）、保留段
（0=不留归档）；轮转信息缺失明说未知不写 0 段，段数 null 写未知；
计数只覆盖保留段明说；配置错误原文转义。数据形状与
ledger_rotation.rotation_state / trigger_ledger.ledger_summary /
swarm_views.a2a_push_events 对齐（真落账真轮转真读面）。
不依赖浏览器/npm；Node 不可用时只跑接线+数据层并明说跳过。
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

print("[A] 接线：轮转渲染助手与两账本面调用")
for anchor, label in [
    ("function swLedgerRotation(face)", "轮转渲染助手"),
    ("body += swLedgerRotation(led);", "受理账本子面接轮转"),
    ("+ swLedgerRotation(led);", "关闭/读不到分支接轮转"),
    ("body += swLedgerRotation(f);", "push 卡接轮转"),
    ("+ swLedgerRotation(f));", "push 读不到分支接轮转"),
    ("轮转信息缺失，段数与轮转配置未知", "缺失明说"),
]:
    check(label, text.count(anchor) >= 1, anchor)

print("[B] 数据形状：真落账真轮转 → 读面段数/配置对齐渲染消费")
from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.gateways.external import trigger_ledger as TL  # noqa: E402

with tempfile.TemporaryDirectory(prefix="swarm-rotation-dash-") as td:
    base = Path(td)
    ledger = base / "life" / "trigger-dispatch-events.jsonl"
    env = {"AGENT_STACK_LEDGER_MAX_LINES": "2",
           "AGENT_STACK_LEDGER_MAX_BYTES": "0",
           "AGENT_STACK_LEDGER_KEEP_SEGMENTS": "3"}
    for i in range(5):
        TL.record_dispatch(trigger="gh-hook", kind="webhook",
                           scheme="github", outcome="accepted",
                           reason_code="created", request_id=f"req-{i}",
                           topic="t-1", created=True, event="issues",
                           path=ledger, env=env,
                           at=f"2026-12-23 01:0{i}:00")
    led = TL.ledger_summary(path=ledger, env=env)
    check("真轮转段数（5 行/阈值 2 → 3 段含 2 归档）",
          led["segments"] == 3 and led["archive_segments"] == 2
          and led["rotation"]["segments"] == 3
          and led["rotation"]["archive_segments"] == 2, str(led))
    check("轮转配置形状（开/阈值/保留/无错误）",
          led["rotation"]["enabled"] is True
          and led["rotation"]["max_lines"] == 2
          and led["rotation"]["max_bytes"] == 0
          and led["rotation"]["keep_segments"] == 3
          and led["rotation"]["error"] == "", str(led["rotation"]))
    check("跨段计数覆盖保留段全数", led["count"] == 5
          and led["total_lines"] == 5, str(led))
    off = TL.ledger_summary(path=ledger,
                            env={"AGENT_STACK_LEDGER_ROTATION": "off"})
    check("轮转关 enabled=False 段数照常数",
          off["rotation"]["enabled"] is False
          and off["segments"] == 3 and off["archive_segments"] == 2,
          str(off["rotation"]))
    bad = TL.ledger_summary(path=ledger,
                            env={"AGENT_STACK_LEDGER_MAX_LINES": "abc"})
    check("配置错误 error 明说不冒充关",
          bool(bad["rotation"]["error"])
          and "AGENT_STACK_LEDGER_MAX_LINES" in bad["rotation"]["error"],
          str(bad["rotation"]))
    never = TL.ledger_summary(path=base / "never.jsonl", env=env)
    check("账本不存在段数真零（数过为零）",
          never["segments"] == 0 and never["archive_segments"] == 0
          and never["rotation"]["segments"] == 0, str(never))
    disabled = TL.ledger_summary(
        env={"AGENT_STACK_TRIGGER_LEDGER": "off"})
    check("账本关闭段数 null 配置照常给",
          disabled["segments"] is None
          and disabled["archive_segments"] is None
          and disabled["rotation"]["enabled"] is True
          and disabled["rotation"]["segments"] is None,
          str(disabled["rotation"]))
    push = SV.a2a_push_events(path=base / "never-push.jsonl")
    check("push 面段数/配置形状对齐",
          push["segments"] == 0 and push["archive_segments"] == 0
          and push["rotation"]["enabled"] is True
          and push["rotation"]["max_lines"] == 10000, str(push))
    push_bad = SV.a2a_push_events(path=base)  # 目录读不出
    check("push 读不出段数/轮转 null（缺失明说的数据面）",
          push_bad["count"] is None and push_bad["segments"] is None
          and push_bad["archive_segments"] is None
          and push_bad["rotation"] is None, str(push_bad))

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
    rot_on = {"enabled": True, "max_lines": 10000, "max_bytes": 8388608,
              "keep_segments": 3, "error": "", "segments": 3,
              "archive_segments": 2}
    led_base = {"disabled": False, "exists": True, "count": 5,
                "bad_rows": 0, "total_lines": 5, "truncated": False,
                "error": "", "dispatch_count": 5, "entry_count": 0,
                "by_outcome": {"accepted": 5, "filtered": 0, "rejected": 0,
                               "unknown_trigger": 0, "config_error": 0,
                               "challenge": 0},
                "by_entry_outcome": {"unknown_trigger": 0,
                                     "config_error": 0, "challenge": 0},
                "by_reason_code": {"created": 5}, "by_trigger": {},
                "by_trigger_truncated": False, "recent": [],
                "latest_at": None, "source": "受理账本"}
    face_base = {"sources": [], "error": "", "recent_dispatched": [],
                 "dispatched_total": None, "source": "triggers.json"}
    on = dict(face_base, ledger=dict(led_base, segments=3,
                                     archive_segments=2, rotation=rot_on))
    off = dict(face_base, ledger=dict(
        led_base, segments=1, archive_segments=0,
        rotation=dict(rot_on, enabled=False, max_lines=0, max_bytes=0,
                      keep_segments=0, segments=1, archive_segments=0)))
    cfg_err = dict(face_base, ledger=dict(
        led_base, segments=1, archive_segments=0,
        rotation=dict(rot_on, enabled=False, segments=1,
                      archive_segments=0,
                      error="AGENT_STACK_LEDGER_MAX_LINES='abc<script>' 不是整数")))
    missing_rot = dict(face_base, ledger=dict(led_base))  # 无段数/轮转键
    null_segs = dict(face_base, ledger=dict(
        led_base, disabled=True, count=None, segments=None,
        archive_segments=None,
        rotation=dict(rot_on, segments=None, archive_segments=None)))
    push_on = {"count": 2, "task_count": 1, "terminal_tasks": 1,
               "terminal_total": 1, "bad_rows": 0, "by_kind": {},
               "by_state": {}, "terminal_counts": {}, "truncated": False,
               "by_task_truncated": False, "recent": [], "error": "",
               "segments": 2, "archive_segments": 1,
               "rotation": dict(rot_on, segments=2, archive_segments=1),
               "source": "push 账本"}
    push_bad = {"count": None, "error": "PermissionError: <denied>",
                "segments": None, "archive_segments": None,
                "rotation": None, "source": "push 账本"}
    fixtures = {"ON": on, "OFF": off, "CFGERR": cfg_err,
                "MISSING": missing_rot, "NULLSEGS": null_segs,
                "PUSH_ON": push_on, "PUSH_BAD": push_bad}
    test_js = r"""
const assert = require("assert");
const F = FIXTURES;

// 开：段数/归档/阈值/保留/覆盖口径
let html = swTriggers(F.ON);
assert.ok(html.includes("账本轮转 开"), "轮转开明说");
assert.ok(html.includes("段数 3（归档 2）"), "段数+归档数");
assert.ok(html.includes("阈值 ≥10000 行 / ≥8388608 字节"), "阈值明说");
assert.ok(html.includes("保留 3 段"), "保留段明说");
assert.ok(html.includes("计数覆盖轮转保留段"), "覆盖口径明说");

// 关：只追加 + 阈值 0/保留 0 明说不靠猜
html = swTriggers(F.OFF);
assert.ok(html.includes("账本轮转 关（只追加）"), "轮转关明说");
assert.ok(html.includes("段数 1（归档 0）"), "关时段数照常数");
assert.ok(html.includes("0（该维不触发）"), "阈值 0 明说");
assert.ok(html.includes("0 段（不留归档）"), "保留 0 明说");

// 配置错误：三态区分 + 原文转义
html = swTriggers(F.CFGERR);
assert.ok(html.includes("配置错误（本轮不轮转）"), "配置错误三态明说");
assert.ok(html.includes("轮转配置错误："), "配置错误行");
assert.ok(html.includes("abc&lt;script&gt;"), "错误原文须转义");
assert.ok(!html.includes("abc<script>"), "不得注入原始 HTML");

// 缺失：明说未知，不写 0 段/没轮转
html = swTriggers(F.MISSING);
assert.ok(html.includes("轮转信息缺失，段数与轮转配置未知"), "缺失明说");
assert.ok(!html.includes("段数 0"), "缺失不得写 0 段");

// 账本关闭：段数 null 写未知，配置照常给
html = swTriggers(F.NULLSEGS);
assert.ok(html.includes("受理账本已关闭"), "关闭明说");
assert.ok(html.includes("账本轮转 开"), "关闭时轮转配置照常给");
assert.ok(html.includes("段数 <span"), "段数 null 走未知渲染");
assert.ok(!html.includes("段数 0"), "段数 null 不得写 0");

// push 面同助手：开 + 读不到缺失明说
html = swA2aPush(F.PUSH_ON);
assert.ok(html.includes("账本轮转 开"), "push 轮转开明说");
assert.ok(html.includes("段数 2（归档 1）"), "push 段数+归档数");
html = swA2aPush(F.PUSH_BAD);
assert.ok(html.includes("回调账本读不到"), "push 读不到明说");
assert.ok(html.includes("轮转信息缺失"), "push 轮转缺失明说");
assert.ok(!html.includes("段数 0"), "push 缺失不得写 0 段");

// 英文口径抽查
state.lang = "en";
html = swTriggers(F.ON);
assert.ok(html.includes("Ledger rotation on"), "英文轮转开");
assert.ok(html.includes("segments 3"), "英文段数");
html = swTriggers(F.MISSING);
assert.ok(html.includes("Rotation info missing"), "英文缺失明说");
state.lang = "zh";
console.log("swarm dashboard 轮转渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURES", json.dumps(fixtures, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-rotation-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    check("Node 渲染回归（开/关/配置错误/缺失明说/段数 null/push 面/转义）",
          proc.returncode == 0
          and "swarm dashboard 轮转渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
