#!/usr/bin/env python3
"""控制台审计投影面 + dashboard 渲染（第四十三批）回归。

钉住：audit_ledger 只读跨轮转保留段拼读，尾部窗口
action/result 分布真数（词表补零 + unknown 桶、词表外原值
明示、坏行计 bad_rows 不进分布），最近行只透传白名单字段
且 who/target/detail 过 redact 脱敏截断（额外键不整包
透传）；账本不存在计数/分布真零，段读不出来计数全 null
+ error 明说不冒充空账本；overview 第十四面 audit；dashboard
审计卡渲染分布/最近行/词表外/读不到三态，缺失明说不写
假 0。真 append_audit_row 真轮转真读面，不启 HTTP；Node
不可用时只跑接线+数据层并明说跳过渲染段。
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
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.flow import human_actions as HA            # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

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
print("[A] 接线：审计卡渲染")
for anchor, label in [
    ("function swAudit(f)", "swAudit 渲染函数"),
    ('swSafe("audit", swAudit, d.audit)', "renderSwarm 接审计面"),
    ("审计账本读不到，计数/分布未知", "审计读不到明说"),
    ("这一面没有数据，审计计数未知", "审计面缺失明说"),
    ("词表外 action", "词表外 action 明示"),
    ("审计账本还不存在——从未落过审计（数过为零）", "真零明说"),
]:
    check(label, text.count(anchor) >= 1, anchor)

_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
         ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ENVS}


def set_rot(**kw) -> None:
    for k in _ENVS:
        os.environ.pop(k, None)
    os.environ[ROT.MAX_BYTES_ENV] = "0"      # 只看行数维，确定性触发
    os.environ.update(kw)


try:
    with tempfile.TemporaryDirectory(prefix="swarm-audit-") as td:
        base = Path(td)

        print("[B] 空账本真零 + 分布补零")
        set_rot()
        empty = SV.audit_ledger(life=base / "life-empty")
        check("无账本计数/段数真零（数过的结果）",
              empty["count"] == 0 and empty["recent"] == []
              and empty["total_lines"] == 0 and empty["bad_rows"] == 0
              and empty["ledger_exists"] is False
              and empty["segments"] == 0
              and empty["archive_segments"] == 0
              and empty["error"] == "", str(empty))
        check("分布词表补零 + unknown 桶",
              empty["action_counts"]["resolve"] == 0
              and empty["action_counts"]["gate_create"] == 0
              and empty["action_counts"]["unknown"] == 0
              and empty["result_counts"]["ok"] == 0
              and empty["unknown_actions"] == {}
              and empty["unknown_results"] == {},
              str(empty["action_counts"]))

        print("[C] 真落账分布/最近行脱敏白名单")
        life = base / "life"
        life.mkdir()
        secret = "sk-" + "a" * 24
        HA.append_audit_row(life, {
            "who": "human", "at": "2026-12-23 10:00:00",
            "action": "resolve", "target": "H1-abc123",
            "result": "ok", "detail": "已处理"})
        HA.append_audit_row(life, {
            "who": "system", "at": "2026-12-23 10:01:00",
            "action": "gate_create", "target": "gate-1",
            "result": "ok", "detail": f"note 里带了 {secret}",
            "extra_secret_field": secret})
        HA.append_audit_row(life, {
            "who": "human", "at": "2026-12-23 10:02:00",
            "action": "weird_action", "target": "x",
            "result": "weird_result", "detail": ""})
        with (life / HA.AUDIT_FILE).open("a", encoding="utf-8") as fh:
            fh.write("{坏行\n")
            fh.write(json.dumps(["非对象行"]) + "\n")
        face = SV.audit_ledger(life=life)
        check("窗口真数：valid 3 / bad 2 / total 5",
              face["count"] == 3 and face["valid_rows"] == 3
              and face["bad_rows"] == 2 and face["total_lines"] == 5
              and face["ledger_exists"] is True, str(face))
        check("分布真数 + unknown 桶",
              face["action_counts"]["resolve"] == 1
              and face["action_counts"]["gate_create"] == 1
              and face["action_counts"]["unknown"] == 1
              and face["result_counts"]["ok"] == 2
              and face["result_counts"]["unknown"] == 1,
              str(face["action_counts"]))
        check("词表外原值明示",
              face["unknown_actions"] == {"weird_action": 1}
              and face["unknown_results"] == {"weird_result": 1},
              str(face["unknown_actions"]))
        blob = json.dumps(face, ensure_ascii=False)
        check("最近行脱敏：密钥不外泄、额外键不透传",
              secret not in blob and "[REDACTED]" in blob
              and "extra_secret_field" not in blob, blob[:400])
        check("最近行白名单字段齐全、账本顺序",
              [r["action"] for r in face["recent"]] ==
              ["resolve", "gate_create", "weird_action"]
              and set(face["recent"][0]) ==
              {"who", "at", "action", "target", "result", "detail"},
              str(face["recent"]))

        print("[D] 窗口截断 + 真轮转跨段")
        face = SV.audit_ledger(life=life, scan_limit=2, recent=1)
        check("尾部窗口：分布只覆盖窗口、truncated 明说",
              face["truncated"] is True and face["count"] == 0
              and face["bad_rows"] == 2
              and len(face["recent"]) == 0, str(face))
        set_rot(**{ROT.MAX_LINES_ENV: "2", ROT.KEEP_SEGMENTS_ENV: "3"})
        life2 = base / "life-rot"
        life2.mkdir()
        for i in range(5):
            HA.append_audit_row(life2, {
                "who": "human", "at": f"2026-12-23 10:0{i}:00",
                "action": "snooze", "target": f"H{i}",
                "result": "ok", "detail": ""})
        face = SV.audit_ledger(life=life2)
        check("真轮转跨段读全（5 行/多段）",
              face["count"] == 5 and face["total_lines"] == 5
              and face["segments"] >= 2
              and face["archive_segments"] >= 1
              and face["action_counts"]["snooze"] == 5, str(face))

        print("[E] 读不出来 null + overview 第十四面 + 只读")
        life3 = base / "life-bad"
        (life3 / HA.AUDIT_FILE).mkdir(parents=True)
        face = SV.audit_ledger(life=life3)
        check("段是目录读不出来：计数/分布/最近行全 null + error",
              face["count"] is None and face["action_counts"] is None
              and face["result_counts"] is None
              and face["recent"] is None and face["segments"] is None
              and face["error"], str(face))
        store = TopicStore(base / "topics")
        before = sorted(str(p.relative_to(base))
                        for p in base.rglob("*"))
        ov = SV.swarm_overview(store, life=life,
                               a2a_push_path=base / "no-push.jsonl",
                               session_db_path=base / "no-session.db",
                               dependencies_env={
                                   "ORCA_CLI_COMMAND":
                                   "definitely-not-orca"})
        after = sorted(str(p.relative_to(base)) for p in base.rglob("*"))
        check("overview 十五面含 audit 且计数对齐",
              set(ov) == {"gates", "tool_approvals", "panel",
                          "triggers", "a2a", "a2a_push", "guardrails",
                          "orca", "audit", "session", "dependencies", "gateway", "doctor_history", "handoff", "topology", "meta", "schema_version"}
              and ov["audit"]["count"] == 3, str(sorted(ov)))
        check("只读不落新文件", before == after,
              str(set(after) - set(before)))
finally:
    for k, v in _ORIG.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

print("[F] dashboard 审计卡 Node 渲染")
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线断言已跑）")
else:
    start = text.index("// ── Swarm 面（第二十六批）")
    end = text.index("let REFRESH_INFLIGHT", start)
    segment = text[start:end]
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
    fixture = {
        "count": 2, "total_lines": 2, "bad_rows": 1,
        "ledger_exists": True, "truncated": False,
        "action_counts": {"resolve": 1, "unknown": 1},
        "result_counts": {"ok": 1, "error": 1},
        "unknown_actions": {"weird_action": 1},
        "unknown_results": {},
        "unknown_actions_truncated": False,
        "unknown_results_truncated": False,
        "recent": [
            {"who": "human", "at": "2026-12-23 10:00:00",
             "action": "resolve", "target": "H1-<b>x</b>",
             "result": "ok", "detail": "已处理"},
            {"who": "system", "at": "2026-12-23 10:01:00",
             "action": "weird_action", "target": "gate-1",
             "result": "error", "detail": "失败 <script>alert(1)</script>"},
        ],
        "segments": 1, "archive_segments": 0,
        "rotation": {"enabled": True, "max_lines": 10000,
                     "max_bytes": 8388608, "keep_segments": 3,
                     "error": "", "segments": 1,
                     "archive_segments": 0},
        "error": "", "source": "审计账本",
    }
    test_js = r"""
const assert = require("assert");
let html = swAudit(FIXTURE);
assert.ok(html.includes("审计账本"), "审计卡标题");
assert.ok(html.includes("resolve"), "分布 chip");
assert.ok(html.includes("词表外 action"), "词表外明示");
assert.ok(html.includes("weird_action×1"), "词表外原值计数");
assert.ok(html.includes("H1-&lt;b&gt;x&lt;/b&gt;"), "target 转义");
assert.ok(!html.includes("<script>alert"), "detail 不注入");
assert.ok(html.indexOf("weird_action") < html.indexOf("H1-"),
          "最近行新在前");
html = swAudit(null);
assert.ok(html.includes("审计计数未知"), "子面缺失明说");
assert.ok(!html.includes("<b>0</b>"), "缺失不写假 0");
html = swAudit({count: null, error: "PermissionError: denied",
                source: "审计账本"});
assert.ok(html.includes("审计账本读不到，计数/分布未知"), "读不到明说");
assert.ok(html.includes("PermissionError: denied"), "错误原文透传");
assert.ok(!html.includes("<b>0</b>"), "读不到不写假 0");
html = swAudit({count: 0, total_lines: 0, bad_rows: 0,
                ledger_exists: false, action_counts: {},
                result_counts: {}, unknown_actions: {},
                unknown_results: {}, recent: [], segments: 0,
                archive_segments: 0, rotation: null, error: "",
                source: "审计账本"});
assert.ok(html.includes("从未落过审计（数过为零）"), "真零明说");
assert.ok(html.includes("<b>0</b>"), "真零照常渲染");
state.lang = "en";
html = swAudit(FIXTURE);
assert.ok(html.includes("Audit ledger"), "英文标题");
console.log("swarm audit dashboard 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-audit-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（分布/词表外/脱敏转义/缺失明说/真零）",
          proc.returncode == 0
          and "swarm audit dashboard 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
