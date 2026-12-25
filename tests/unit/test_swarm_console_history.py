#!/usr/bin/env python3
"""控制台 doctor 历史投影面 + dashboard 渲染（第五十七批）回归。

钉住：doctor_history_view 只读存档目录（份数/最近 level/
窗口 level 计数/趋势/警告数差真数），未配置计数 null 明说
opt-in 不冒充零份，已配置无存档真零，目录读不出来计数
null，最新坏档趋势 unknown 不拿旧档冒充，目录路径不进
投影；overview 第十四面 doctor_history 且 schema v1 同
版本加法（旧十三面缺此面仍过校验）；dashboard Doctor
历史卡渲染趋势/坏档/未配置/真零，缺失明说不写假 0。
真存档文件（严格命名）+ 真 overview，不启 HTTP；Node
不可用时只跑接线+数据层并明说跳过。
"""
from __future__ import annotations

import copy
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

from agent_stack.apps import swarm_views as SV              # noqa: E402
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


def archive(hist: Path, sec: int, level: str, warnings: int,
            schema: int = 1) -> None:
    hist.mkdir(parents=True, exist_ok=True)
    name = f"snapshot-20261225T0200{sec:02d}.000000Z.json"
    # 第五十八批收敛后与 doctor --trend 同口径严查契约：
    # 夹具须是契约合法 snapshot（面齐），缺面即坏档跳过。
    (hist / name).write_text(json.dumps({
        "schema_version": schema, "level": level,
        "switches": [], "configs": [], "dependencies": [],
        "ledger": {}, "a2a": {}, "triggers": {}, "ledgers": {},
        "session_items": {}, "model_gateway": {},
        "performance": {"faces": []},
        "warnings": [{"code": f"w{i}", "level": "warn",
                      "message": "m", "remedy": "r"}
                     for i in range(warnings)],
    }), encoding="utf-8")


text = HTML.read_text(encoding="utf-8")
print("[A] 接线：Doctor 历史卡渲染")
for anchor, label in [
    ("function swDoctorHistory(f)", "swDoctorHistory 渲染函数"),
    ('swSafe("doctor_history", swDoctorHistory, d.doctor_history)',
     "renderSwarm 接 doctor_history 面"),
    ("doctor 历史存档未配置（opt-in），存档份数/最近 level 未知",
     "未配置明说"),
    ("这一面没有数据，doctor 历史未知", "面缺失明说"),
    ("已配置存档目录但尚无存档（数过为零）", "真零明说"),
    ("十五面只读投影", "十五面文案"),
]:
    check(label, text.count(anchor) >= 1, anchor)

with tempfile.TemporaryDirectory(prefix="swarm-history-") as td:
    base = Path(td)

    print("[B] 未配置 null / 已配置无存档真零")
    face = SV.doctor_history_view(env={})
    check("未配置计数 null + opt-in 明说 + keep 默认",
          face["configured"] is False and face["count"] is None
          and face["latest"] is None and face["trend"] == "unknown"
          and face["keep"] == 20 and "opt-in" in face["note"],
          str(face))
    missing = base / "no-history"
    face = SV.doctor_history_view(env={
        "AGENT_STACK_DOCTOR_HISTORY_DIR": str(missing)})
    check("已配置目录不存在真零且不建目录",
          face["configured"] is True and face["exists"] is False
          and face["count"] == 0 and face["latest"] is None
          and face["trend"] == "insufficient_data"
          and face["level_counts"] == {"ok": 0, "warn": 0,
                                       "error": 0}
          and not missing.exists(), str(face))

    print("[C] 真存档份数/最近 level/趋势")
    hist = base / "history"
    archive(hist, 0, "ok", 1)
    archive(hist, 1, "warn", 3)
    archive(hist, 2, "error", 2)
    (hist / "notes.txt").write_text("foreign", encoding="utf-8")
    face = SV.doctor_history_view(history_dir=hist, env={})
    check("份数/最近/窗口计数真数（外来文件不计）",
          face["count"] == 3 and face["window_count"] == 3
          and face["unreadable_count"] == 0
          and face["level_counts"] == {"ok": 1, "warn": 1,
                                       "error": 1}
          and face["latest"]["level"] == "error"
          and face["latest"]["warnings_count"] == 2
          and face["latest"]["archived_at"]
          == "2026-12-25 02:00:02 UTC", str(face))
    check("趋势变差 + 警告数差 + recent 旧→新",
          face["trend"] == "worsened"
          and face["previous_level"] == "warn"
          and face["warnings_delta"] == -1
          and [r["level"] for r in face["recent"]]
          == ["ok", "warn", "error"], str(face))
    check("目录路径不进投影",
          str(hist) not in json.dumps(face, ensure_ascii=False)
          and face["dir_source"] == "param", str(face))

    hist2 = base / "history2"
    archive(hist2, 0, "error", 5)
    archive(hist2, 1, "ok", 0)
    face = SV.doctor_history_view(history_dir=hist2, env={})
    check("趋势好转", face["trend"] == "improved"
          and face["warnings_delta"] == -5, str(face))
    archive(hist2, 2, "ok", 1)
    face = SV.doctor_history_view(history_dir=hist2, env={})
    check("趋势持平", face["trend"] == "stable"
          and face["warnings_delta"] == 1, str(face))

    print("[D] 最新坏档趋势 unknown / 坏形状与新版不硬读")
    (hist / "snapshot-20261225T020003.000000Z.json").write_text(
        "{not json", encoding="utf-8")
    face = SV.doctor_history_view(history_dir=hist, env={})
    check("最新坏 JSON：level null、趋势 unknown、坏档计数",
          face["count"] == 4 and face["unreadable_count"] == 1
          and face["latest"]["level"] is None
          and face["latest"]["error"] == "bad_json"
          and face["trend"] == "unknown"
          and face["previous_level"] == "error"
          and face["warnings_delta"] is None, str(face))
    archive(hist, 4, "ok", 0, schema=99)
    face = SV.doctor_history_view(history_dir=hist, env={})
    check("最新新版 schema 不硬读",
          face["latest"]["error"] == "newer_schema"
          and face["latest"]["level"] is None
          and face["trend"] == "unknown", str(face))

    print("[E] 目录读不出来 / keep 口径")
    not_dir = base / "a-file"
    not_dir.write_text("x", encoding="utf-8")
    face = SV.doctor_history_view(history_dir=not_dir, env={})
    check("目录是文件计数 null + error",
          face["count"] is None and face["error"]
          and face["trend"] == "unknown", str(face))
    face = SV.doctor_history_view(env={
        "AGENT_STACK_DOCTOR_HISTORY_DIR": str(hist2),
        "AGENT_STACK_DOCTOR_HISTORY_KEEP": "7"})
    check("keep env 生效", face["keep"] == 7
          and face["keep_source"] == "env"
          and face["keep_error"] == "", str(face))
    face = SV.doctor_history_view(env={
        "AGENT_STACK_DOCTOR_HISTORY_DIR": str(hist2),
        "AGENT_STACK_DOCTOR_HISTORY_KEEP": "0"})
    check("keep 写错明说不静默",
          face["keep"] is None and face["keep_error"], str(face))

    print("[F] overview 第十四面 + 同版本加法 + 只读")
    store = TopicStore(base / "topics")
    life = base / "life"
    life.mkdir()
    before = sorted(str(p.relative_to(base))
                    for p in base.rglob("*"))
    ov = SV.swarm_overview(
        store, life=life, a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            "AGENT_STACK_DOCTOR_HISTORY_DIR": str(hist2)})
    after = sorted(str(p.relative_to(base)) for p in base.rglob("*"))
    check("overview 十五面含 doctor_history 且计数对齐",
          set(ov) == {"gates", "tool_approvals", "panel",
                      "triggers", "a2a", "a2a_push", "guardrails",
                      "orca", "audit", "session", "dependencies",
                      "gateway", "doctor_history", "handoff", "topology",
                      "meta", "schema_version"}
          and ov["doctor_history"]["count"] == 3
          and ov["doctor_history"]["trend"] == "stable"
          and ov["meta"]["face_count"] == 15
          and SV.validate_overview(ov) == [], str(sorted(ov)))
    check("只读不落新文件", before == after,
          str(set(after) - set(before)))
    old = copy.deepcopy(ov)
    del old["doctor_history"]
    del old["meta"]["faces"]["doctor_history"]
    old["meta"]["face_count"] = 14
    old["meta"]["ok_count"] = 14
    check("旧十三面 v1 缺新面仍过校验（同版本加法）",
          SV.validate_overview(old) == [],
          str(SV.validate_overview(old)))
    diff = SV.diff_overviews(old, ov)
    check("diff 新旧：doctor_history 按 added 报",
          diff["comparable"]
          and diff["faces"]["doctor_history"]["changed"]
          and "doctor_history" in diff["summary"]["faces_changed"],
          str(diff["summary"]))

print("[G] dashboard Doctor 历史卡 Node 渲染")
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线断言已跑）")
else:
    start = text.index("// ── Swarm 面（第二十六批")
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
        "configured": True, "count": 3, "window_count": 3,
        "unreadable_count": 0,
        "level_counts": {"ok": 1, "warn": 1, "error": 1},
        "latest": {"name": "snapshot-x.json",
                   "archived_at": "2026-12-25 02:00:02 UTC",
                   "level": "error", "warnings_count": 2,
                   "readable": True, "error": ""},
        "previous_level": "warn", "trend": "worsened",
        "trend_note": "最新 error vs 上一份可读 warn（窗口最近 3 份）",
        "warnings_delta": -1,
        "recent": [
            {"name": "snapshot-a.json", "level": "ok",
             "warnings_count": 1, "readable": True, "error": "",
             "archived_at": "2026-12-25 02:00:00 UTC"},
            {"name": "<b>snapshot-b.json</b>", "level": "error",
             "warnings_count": 2, "readable": True, "error": "",
             "archived_at": "2026-12-25 02:00:02 UTC"}],
        "recent_truncated": False, "keep": 20,
        "keep_source": "default", "keep_error": "",
        "error": "", "note": "趋势只覆盖最近 3 份窗口",
        "source": "swarm_doctor 历史存档目录",
    }
    test_js = r"""
const assert = require("assert");
let html = swDoctorHistory(FIXTURE);
assert.ok(html.includes("Doctor 历史存档"), "历史卡标题");
assert.ok(html.includes("变差"), "趋势变差");
assert.ok(html.includes("最新 error vs 上一份可读 warn"), "趋势说明");
assert.ok(html.includes("&lt;b&gt;snapshot-b.json&lt;/b&gt;"),
          "存档名转义");
html = swDoctorHistory(null);
assert.ok(html.includes("doctor 历史未知"), "子面缺失明说");
assert.ok(!html.includes("<b>0</b>"), "缺失不写假 0");
html = swDoctorHistory({configured: false, count: null,
  error: "", note: "未配置", keep_error: "",
  source: "swarm_doctor 历史存档目录"});
assert.ok(html.includes("未配置（opt-in）"), "未配置明说");
assert.ok(!html.includes("<b>0</b>"), "未配置不写假 0");
html = swDoctorHistory({configured: true, count: null,
  error: "PermissionError: <b>denied</b>", note: "",
  keep_error: "", source: "swarm_doctor 历史存档目录"});
assert.ok(html.includes("读不到"), "读不到明说");
assert.ok(html.includes("&lt;b&gt;denied&lt;/b&gt;"), "error 转义");
html = swDoctorHistory({configured: true, count: 0,
  level_counts: {ok: 0, warn: 0, error: 0}, latest: null,
  trend: "insufficient_data", trend_note: "尚无存档，无趋势可判",
  warnings_delta: null, unreadable_count: 0, recent: [],
  recent_truncated: false, keep: 20, keep_source: "default",
  keep_error: "", error: "", note: "",
  source: "swarm_doctor 历史存档目录"});
assert.ok(html.includes("尚无存档（数过为零）"), "真零明说");
assert.ok(html.includes("<b>0</b>"), "真零照常渲染");
assert.ok(html.includes("数据不足"), "趋势数据不足");
state.lang = "en";
html = swDoctorHistory(FIXTURE);
assert.ok(html.includes("Doctor history"), "英文标题");
assert.ok(html.includes("worsened"), "英文趋势");
console.log("swarm doctor history 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-history-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（趋势/未配置/读不到/真零/转义/英文）",
          proc.returncode == 0
          and "swarm doctor history 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
