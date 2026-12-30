#!/usr/bin/env python3
"""控制台 doctor 历史面趋势告警摘要（第五十九批）回归。

钉住：doctor_history_view 带 alerts 摘要，判定/进度/reasons
直接取 swarm_doctor history_trend(limit=20) 的 alerts 同账
不重判；阈值默认 doctor 常量（连续 worsened ≥1 步、新
error code 持续 ≥3 份）、参数可调并明说来源，控制台只
报告不作 CLI 退出码闸。未配置/目录读不出/无可用样本/
最新坏档/阈值非法时 status=unknown、triggered=null，
不冒充未触发（最新坏档保留上一份可读 reasons/进度并
明说口径）。dashboard 历史卡渲染触发/未触发/未知三态与
进度、阈值口径，子键缺失写未知。真存档文件 + 真
history_trend 对照，不启 HTTP；Node 不可用时明说跳过
渲染段。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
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


_T0 = datetime(2026, 12, 25, 2, 0, 0)


def _name(sec: int) -> str:
    stamp = (_T0 + timedelta(seconds=sec)).strftime(
        "%Y%m%dT%H%M%S.000000Z")
    return f"snapshot-{stamp}.json"


def write(hist: Path, sec: int, snap) -> None:
    hist.mkdir(parents=True, exist_ok=True)
    text = snap if isinstance(snap, str) else json.dumps(snap)
    (hist / _name(sec)).write_text(text, encoding="utf-8")


def valid(level: str, warnings: list | None = None) -> dict:
    """契约合法 current snapshot（面齐）。"""
    return {"schema_version": 1, "level": level,
            "switches": [], "configs": [], "dependencies": [],
            "ledger": {}, "a2a": {}, "triggers": {},
            "ledgers": {}, "session_items": {},
            "model_gateway": {}, "performance": {"faces": []},
            "warnings": warnings or []}


def warn(code: str, level: str = "error") -> dict:
    return {"code": code, "level": level,
            "message": "m", "remedy": "r"}


# 实现已拆至 views_doctor/views_overview/views_contract，接线锚点读四文件拼接
views_text = "".join((VIEWS.parent / _n).read_text(encoding="utf-8")
                 for _n in ("views.py", "views_doctor.py",
                            "views_overview.py", "views_contract.py"))
html_text = HTML.read_text(encoding="utf-8")
print("[A] 接线：alerts 同账组装 + dashboard 告警卡")
check("视图组装 history_trend alerts 不重判",
      "_history_alerts_summary(" in views_text
      and "trend_data.get(\"alerts\")" in views_text)
check("阈值默认取 doctor 常量",
      "TREND_ALERT_DEFAULT_WORSENED_STEPS" in views_text
      and "TREND_ALERT_DEFAULT_ERROR_STREAK" in views_text)
check("dashboard 告警卡接进历史面",
      "function swDoctorAlerts(f)" in html_text
      and html_text.count("swDoctorAlerts(f)") >= 2)

with tempfile.TemporaryDirectory(prefix="swarm-alerts-") as td:
    base = Path(td)

    print("[B] 连续 worsened 触发（默认阈值）与同账")
    hist = base / "worsened"
    write(hist, 0, valid("ok"))
    write(hist, 1, valid("warn", [warn("w1", "warn")]))
    face = SV.doctor_history_view(history_dir=hist, env={})
    alerts = face["alerts"]
    trend = SD.history_trend(hist, limit=20)
    check("触发/status/reasons 与 history_trend 同账",
          alerts["status"] == "triggered"
          and alerts["triggered"] is True
          and trend["alerts"]["triggered"] is True
          and alerts["reasons"] == trend["alerts"]["reasons"]
          and any("连续 worsened 1 步" in r
                  for r in alerts["reasons"]), str(alerts))
    check("进度/阈值/来源/只报告口径明说",
          alerts["worsened"]["observed_steps"] == 1
          and alerts["worsened"]["threshold"] == 1
          and alerts["worsened"]["triggered"] is True
          and alerts["new_error_codes"]["longest_new_streak"] == 0
          and alerts["thresholds"] == {"worsened_steps": 1,
                                       "error_code_streak": 3}
          and alerts["threshold_source"] == "doctor 默认阈值"
          and "窗口最近 20 份" in alerts["note"]
          and "不是 doctor --trend-alert 退出码闸"
          in alerts["note"], str(alerts))
    check("目录路径不进投影",
          str(hist) not in json.dumps(face, ensure_ascii=False))

    print("[C] 新 error code 持续触发（参数阈值隔离 worsened）")
    hist2 = base / "persistent"
    write(hist2, 0, valid("warn", [warn("boom", "warn")]))
    for sec in (1, 2, 3):
        write(hist2, sec, valid("error", [warn("boom")]))
    face = SV.doctor_history_view(
        history_dir=hist2, env={}, alert_worsened_steps=2)
    alerts = face["alerts"]
    codes = alerts["new_error_codes"]["codes"]
    check("error 持续 3 份触发、worsened 尾部 0/2 未触发",
          alerts["status"] == "triggered"
          and alerts["worsened"]["observed_steps"] == 0
          and alerts["worsened"]["triggered"] is False
          and alerts["new_error_codes"]["triggered"] is True
          and alerts["new_error_codes"]["longest_new_streak"] == 3
          and len(codes) == 1 and codes[0]["code"] == "boom"
          and codes[0]["streak"] == 3
          and codes[0]["is_new_error"] is True
          and codes[0]["previously_seen_as_warn"] is True
          and codes[0]["triggered"] is True, str(alerts))
    # 第六十一批来源逐项标：只给 worsened 参数、error 仍
    # doctor 默认，混合来源明说（此前笼统写参数阈值）。
    check("参数阈值来源明说",
          alerts["thresholds"] == {"worsened_steps": 2,
                                   "error_code_streak": 3}
          and alerts["threshold_source"] == "参数+doctor 默认阈值"
          and "≥2 步" in alerts["note"], str(alerts["note"]))

    print("[D] 未触发进度（首份 error 不算新）")
    hist3 = base / "calm"
    write(hist3, 0, valid("error", [warn("old")]))
    write(hist3, 1, valid("error", [warn("old")]))
    face = SV.doctor_history_view(history_dir=hist3, env={})
    alerts = face["alerts"]
    check("not_triggered + 进度 0/1、0/3 + 非新明说",
          alerts["status"] == "not_triggered"
          and alerts["triggered"] is False
          and alerts["reasons"] == []
          and alerts["worsened"]["observed_steps"] == 0
          and alerts["new_error_codes"]["longest_new_streak"] == 0
          and alerts["new_error_codes"]["codes"][0]["is_new_error"]
          is False, str(alerts))

    print("[E] 未知口径：未配置/空目录/读不出/最新坏档/阈值非法")
    face = SV.doctor_history_view(env={})
    check("未配置告警未知 + 阈值口径照报",
          face["alerts"]["status"] == "unknown"
          and face["alerts"]["triggered"] is None
          and face["alerts"]["worsened"]["observed_steps"] is None
          and "未配置存档目录" in face["alerts"]["note"]
          and "不是未触发" in face["alerts"]["note"],
          str(face["alerts"]))
    empty = base / "empty"
    empty.mkdir()
    face = SV.doctor_history_view(history_dir=empty, env={})
    check("已配置无存档：计数真零但告警未知不冒充未触发",
          face["count"] == 0
          and face["alerts"]["status"] == "unknown"
          and face["alerts"]["triggered"] is None
          and "无可用存档样本" in face["alerts"]["note"],
          str(face["alerts"]))
    not_dir = base / "a-file"
    not_dir.write_text("x", encoding="utf-8")
    face = SV.doctor_history_view(history_dir=not_dir, env={})
    check("目录读不出告警未知且路径不泄漏",
          face["alerts"]["status"] == "unknown"
          and face["alerts"]["triggered"] is None
          and str(not_dir) not in json.dumps(
              face, ensure_ascii=False), str(face["alerts"]))
    # 最新坏档：上一份可读已触发，当前状态仍未知。
    write(hist, 2, "{not json")
    face = SV.doctor_history_view(history_dir=hist, env={})
    alerts = face["alerts"]
    check("最新坏档：status unknown、保留上一份 reasons/进度",
          face["trend"] == "unknown"
          and alerts["status"] == "unknown"
          and alerts["triggered"] is None
          and alerts["reasons"]
          and alerts["worsened"]["observed_steps"] == 1
          and "只覆盖到上一份可读" in alerts["note"],
          str(alerts))
    face = SV.doctor_history_view(
        history_dir=hist2, env={}, alert_error_streak=0)
    check("阈值非法：告警未知带 errors、其余面照常",
          face["count"] == 4 and face["latest"]["level"] == "error"
          and face["alerts"]["status"] == "unknown"
          and face["alerts"]["triggered"] is None
          and any("error_code_streak" in e
                  for e in face["alerts"]["errors"]),
          str(face["alerts"]))

    print("[F] 窗口截断：首份 error 新旧未知随摘要明说")
    hist4 = base / "truncated"
    for sec in range(25):
        write(hist4, sec, valid("error", [warn("old")]))
    face = SV.doctor_history_view(history_dir=hist4, env={})
    code = face["alerts"]["new_error_codes"]["codes"][0]
    check("截断口径保留（非新/新旧未知/持续下限）",
          face["window_count"] == 20
          and code["is_new_error"] is False
          and code["new_unknown_due_truncation"] is True
          and code["streak_is_lower_bound"] is True
          and code["streak"] == 20
          and face["alerts"]["status"] == "not_triggered",
          str(code))

print("[G] dashboard 告警卡 Node 渲染（三态/进度/转义/英文）")
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线断言已跑）")
else:
    start = html_text.index("// ── Swarm 面（第二十六批")
    end = html_text.index("let REFRESH_INFLIGHT", start)
    segment = html_text[start:end]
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
    base_face = {
        "configured": True, "count": 4, "window_count": 4,
        "included_count": 4, "legacy_count": 0,
        "unreadable_count": 0,
        "level_counts": {"ok": 0, "warn": 1, "error": 3},
        "latest": {"name": "snapshot-d.json", "level": "error",
                   "warnings_count": 1, "readable": True,
                   "error": "", "error_code": "",
                   "archived_at": "2026-12-25 02:00:03 UTC"},
        "previous_level": "error", "trend": "stable",
        "trend_note": "最新 error vs 上一份可读 error",
        "warnings_delta": 0, "recent": [],
        "recent_truncated": False, "keep": 20,
        "keep_source": "default", "keep_error": "",
        "error": "", "note": "趋势只覆盖最近 4 份窗口",
        "source": "swarm_doctor history_trend",
    }
    triggered = dict(base_face, alerts={
        "status": "triggered", "triggered": True,
        "thresholds": {"worsened_steps": 2,
                       "error_code_streak": 3},
        "threshold_source": "参数阈值",
        "reasons": ["新 error code boom<script> 持续 3 份 ≥ 阈值 3"],
        "errors": [],
        "worsened": {"triggered": False, "observed_steps": 1,
                     "threshold": 2, "broken_by_skipped": False,
                     "steps": []},
        "new_error_codes": {
            "triggered": True, "threshold": 3,
            "longest_new_streak": 3,
            "codes": [{"code": "boom<script>", "streak": 3,
                       "threshold": 3, "is_new_error": True,
                       "new_unknown_due_truncation": False,
                       "streak_is_lower_bound": False,
                       "previously_seen_as_warn": True,
                       "triggered": True}],
            "codes_total": 1, "codes_omitted": 0},
        "note": "阈值：连续 worsened ≥2 步、新 error code 持续 "
                "≥3 份（参数阈值，窗口最近 20 份）；控制台只"
                "报告，不是 doctor --trend-alert 退出码闸"})
    calm = dict(base_face, alerts={
        "status": "not_triggered", "triggered": False,
        "thresholds": {"worsened_steps": 1,
                       "error_code_streak": 3},
        "threshold_source": "doctor 默认阈值",
        "reasons": [], "errors": [],
        "worsened": {"triggered": False, "observed_steps": 0,
                     "threshold": 1, "broken_by_skipped": True,
                     "steps": []},
        "new_error_codes": {
            "triggered": False, "threshold": 3,
            "longest_new_streak": 1, "codes": [],
            "codes_total": 0, "codes_omitted": 0},
        "note": "阈值口径（doctor 默认阈值）"})
    unknown = dict(base_face, configured=False, count=None,
                   latest=None, trend="unknown",
                   note="doctor 历史存档未配置（opt-in）",
                   alerts={
                       "status": "unknown", "triggered": None,
                       "thresholds": {"worsened_steps": 1,
                                      "error_code_streak": 3},
                       "threshold_source": "doctor 默认阈值",
                       "reasons": [], "errors": [],
                       "worsened": {"triggered": None,
                                    "observed_steps": None,
                                    "threshold": 1,
                                    "broken_by_skipped": None,
                                    "steps": []},
                       "new_error_codes": {
                           "triggered": None, "threshold": 3,
                           "longest_new_streak": None,
                           "codes": [], "codes_total": None,
                           "codes_omitted": None},
                       "note": "未配置存档目录，趋势告警未知"
                               "（不是未触发）"})
    fixtures = {"TRIG": triggered, "CALM": calm, "UNK": unknown,
                "MISSING": base_face}
    test_js = r"""
const assert = require("assert");
let html = swDoctorHistory(TRIG);
assert.ok(html.includes("趋势告警触发"), "触发态");
assert.ok(html.includes("连续 worsened 1/2 步"), "worsened 进度");
assert.ok(html.includes("新 error code 持续最长 3/3 份"), "error 进度");
assert.ok(html.includes("boom&lt;script&gt;"), "code/reason 转义");
assert.ok(!html.includes("boom<script>"), "无未转义注入");
assert.ok(html.includes("此前 warn 升级"), "warn 升级明说");
assert.ok(html.includes("不是 doctor --trend-alert 退出码闸"),
          "只报告口径");
html = swDoctorHistory(CALM);
assert.ok(html.includes("趋势告警未触发"), "未触发态");
assert.ok(html.includes("连续 worsened 0/1 步"), "未触发进度");
assert.ok(html.includes("升档步跨坏存档断开"), "坏档断开明说");
html = swDoctorHistory(UNK);
assert.ok(html.includes("趋势告警未知（不是未触发）"), "未知态");
assert.ok(html.includes("连续 worsened 未知/1 步"), "未知进度不写 0");
html = swDoctorHistory(MISSING);
assert.ok(html.includes("趋势告警数据缺失，未知"), "子键缺失未知");
state.lang = "en";
html = swDoctorHistory(TRIG);
assert.ok(html.includes("Trend alert triggered"), "英文触发态");
assert.ok(html.includes("longest new error-code streak 3/3"),
          "英文进度");
console.log("swarm console alerts 渲染回归通过");
"""
    for key, fixture in fixtures.items():
        test_js = test_js.replace(
            key, json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-alerts-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（三态/进度/转义/英文）",
          proc.returncode == 0
          and "swarm console alerts 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
