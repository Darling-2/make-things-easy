#!/usr/bin/env python3
"""控制台 doctor 历史面收敛单一事实源（第五十八批）回归。

钉住：doctor_history_view 不再自读存档判坏档，窗口读法/
坏档分类/level 计数/最新一步方向全部复用 swarm_doctor
history_trend(limit=20)，与 doctor --trend 同账；轻量窗口
（最近 20 份、recent 封顶 10）与本面形状（error 词表、
same→stable）保留，精确坏档分类带 error_code。行为变化
明说：契约不过的 current 存档判坏档跳过（此前只读顶层
会当可读）；legacy 尽力读且警告数是 doctor 有效口径
（坏行另计 malformed）；目录路径不进投影。真存档文件 +
真 history_trend 对照，不启 HTTP；Node 不可用时明说跳过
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


def _warn(code: str) -> dict:
    return {"code": code, "level": "warn",
            "message": "m", "remedy": "r"}


def write(hist: Path, sec: int, snap) -> None:
    hist.mkdir(parents=True, exist_ok=True)
    text = snap if isinstance(snap, str) else json.dumps(snap)
    (hist / _name(sec)).write_text(text, encoding="utf-8")


def valid(level: str, warnings: int, schema: int = 1) -> dict:
    """契约合法 current snapshot（面齐）。"""
    return {"schema_version": schema, "level": level,
            "switches": [], "configs": [], "dependencies": [],
            "ledger": {}, "a2a": {}, "triggers": {},
            "ledgers": {}, "session_items": {},
            "model_gateway": {}, "performance": {"faces": []},
            "warnings": [_warn(f"w{i}") for i in range(warnings)]}


def legacy(level: str, warnings: list) -> dict:
    """版本化前遗留形状：核心键齐、无 schema_version。"""
    return {"level": level, "switches": [], "configs": [],
            "dependencies": [], "ledger": {},
            "warnings": warnings}


# 实现已拆至 views_doctor/views_overview/views_contract，接线锚点读四文件拼接
views_text = "".join((VIEWS.parent / _n).read_text(encoding="utf-8")
                 for _n in ("views.py", "views_doctor.py",
                            "views_overview.py", "views_contract.py"))
print("[A] 接线：单一事实源，无第二套读法")
check("doctor_history_view 调 history_trend 窗口读法",
      "root, limit=_DOCTOR_HISTORY_WINDOW" in views_text)
check("旧自读入口已删（无 _history_entry 定义/不调 list_history）",
      "def _history_entry" not in views_text
      and "list_history(" not in views_text)

with tempfile.TemporaryDirectory(prefix="swarm-history2-") as td:
    base = Path(td)

    print("[B] 混合存档与 history_trend 同账")
    hist = base / "history"
    write(hist, 0, valid("ok", 1))
    # legacy：3 行警告 1 行坏形状，有效警告数 doctor 口径 2。
    write(hist, 1, legacy("warn", [_warn("a"), _warn("b"),
                                   {"code": "broken"}]))
    # current 契约不过（缺面）：此前控制台当可读，现判坏档。
    write(hist, 2, {"schema_version": 1, "level": "ok",
                    "warnings": []})
    write(hist, 3, "{not json")
    write(hist, 4, valid("error", 5))
    face = SV.doctor_history_view(history_dir=hist, env={})
    trend = SD.history_trend(hist, limit=20)
    check("计数与 history_trend 同账（总数/窗口/可用/legacy/坏档）",
          face["count"] == trend["archives_total"] == 5
          and face["window_count"] == trend["considered"] == 5
          and face["included_count"] == trend["included"] == 3
          and face["legacy_count"] == trend["legacy_count"] == 1
          and face["unreadable_count"] == len(trend["skipped"]) == 2,
          str(face))
    check("level 计数同账（契约坏档的 ok 不进统计）",
          face["level_counts"] == trend["level"]["counts"]
          == {"ok": 1, "warn": 1, "error": 1}, str(face))
    check("趋势取 latest_step 同账 + 警告数差 doctor 口径",
          face["trend"] == "worsened"
          and trend["level"]["latest_step"] == "worsened"
          and face["previous_level"] == "warn"
          and face["warnings_delta"] == 5 - 2, str(face))
    rows = face["recent"]
    check("recent 行序/可读/坏档分类与 skipped code 对齐",
          [r["readable"] for r in rows]
          == [True, True, False, False, True]
          and rows[2]["error"] == "bad_shape"
          and rows[2]["error_code"] == "contract_invalid"
          and rows[2]["schema_version"] == 1
          and rows[3]["error"] == "bad_json"
          and rows[3]["error_code"] == "bad_json"
          and [s["code"] for s in trend["skipped"]]
          == ["contract_invalid", "bad_json"], str(rows))
    check("legacy 行兼容状态 + 有效警告数 + 坏行另计",
          rows[1]["compatibility"] == "legacy_unversioned"
          and rows[1]["warnings_count"] == 2
          and rows[1]["warnings_malformed"] == 1
          and rows[1]["schema_version"] is None, str(rows[1]))
    check("latest 兼容状态 + archived_at 展示形保留",
          face["latest"]["compatibility"] == "current"
          and face["latest"]["archived_at"]
          == "2026-12-25 02:00:04 UTC", str(face["latest"]))
    check("目录路径不进投影、source 明说单一事实源",
          str(hist) not in json.dumps(face, ensure_ascii=False)
          and "history_trend" in face["source"], face["source"])

    print("[C] 最新契约坏档趋势 unknown（行为变化钉住）")
    write(hist, 5, {"schema_version": 1, "level": "ok",
                    "warnings": []})
    face = SV.doctor_history_view(history_dir=hist, env={})
    check("最新契约不过：level null、趋势 unknown、不冒充最新",
          face["latest"]["level"] is None
          and face["latest"]["error"] == "bad_shape"
          and face["latest"]["error_code"] == "contract_invalid"
          and face["trend"] == "unknown"
          and face["previous_level"] == "error"
          and face["warnings_delta"] is None, str(face))
    check("坏档不进 level 计数（ok 仍 1）",
          face["level_counts"] == {"ok": 1, "warn": 1,
                                   "error": 1}
          and face["unreadable_count"] == 3, str(face))

    print("[D] newer/invalid 分类映射")
    hist2 = base / "history2"
    write(hist2, 0, valid("ok", 0))
    write(hist2, 1, valid("ok", 0, schema=99))
    face = SV.doctor_history_view(history_dir=hist2, env={})
    check("newer 不硬读（error/error_code/schema 同 doctor）",
          face["latest"]["error"] == "newer_schema"
          and face["latest"]["error_code"] == "newer_schema"
          and face["latest"]["schema_version"] == 99
          and face["trend"] == "unknown", str(face["latest"]))
    write(hist2, 2, {"schema_version": "x", "level": "ok",
                     "warnings": []})
    face = SV.doctor_history_view(history_dir=hist2, env={})
    check("invalid schema 映射 bad_shape + 精确 code",
          face["latest"]["error"] == "bad_shape"
          and face["latest"]["error_code"] == "invalid_schema"
          and face["trend"] == "unknown", str(face["latest"]))

    print("[E] 轻量窗口保留：25 份只读最近 20")
    hist3 = base / "history3"
    for i in range(25):
        write(hist3, i, valid("error" if i < 5 else "ok", 0))
    face = SV.doctor_history_view(history_dir=hist3, env={})
    trend20 = SD.history_trend(hist3, limit=20)
    check("count 全量、窗口 20、recent 封顶 10 明说截断",
          face["count"] == 25 and face["window_count"] == 20
          and face["included_count"] == 20
          and len(face["recent"]) == 10
          and face["recent_truncated"] is True, str(face)[:300])
    check("窗口外 5 份 error 不进计数（与 limit=20 同账）",
          face["level_counts"] == trend20["level"]["counts"]
          == {"ok": 20, "warn": 0, "error": 0}
          and face["trend"] == "stable", str(face["level_counts"]))

    print("[F] 目录读不出来路径不泄漏")
    not_dir = base / "a-file"
    not_dir.write_text("x", encoding="utf-8")
    face = SV.doctor_history_view(history_dir=not_dir, env={})
    check("计数 null + error 明说且不带目录路径",
          face["count"] is None and face["error"]
          and str(not_dir) not in json.dumps(
              face, ensure_ascii=False), str(face))

print("[G] dashboard 历史卡 Node 渲染（error_code/legacy）")
text = HTML.read_text(encoding="utf-8")
check("dashboard 渲染 error_code 与 legacy 份数",
      "r.error_code" in text and "f.legacy_count" in text)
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
        "included_count": 2, "legacy_count": 1,
        "unreadable_count": 1,
        "level_counts": {"ok": 1, "warn": 1, "error": 0},
        "latest": {"name": "snapshot-c.json", "level": None,
                   "warnings_count": None, "readable": False,
                   "error": "bad_shape",
                   "error_code": "contract_invalid",
                   "archived_at": "2026-12-25 02:00:02 UTC"},
        "previous_level": "warn", "trend": "unknown",
        "trend_note": "最新一份存档读不出来（见 recent），趋势未知",
        "warnings_delta": None,
        "recent": [
            {"name": "snapshot-a.json", "level": "warn",
             "warnings_count": 2, "readable": True, "error": "",
             "error_code": "",
             "compatibility": "legacy_unversioned",
             "archived_at": "2026-12-25 02:00:00 UTC"},
            {"name": "snapshot-c.json", "level": None,
             "warnings_count": None, "readable": False,
             "error": "bad_shape",
             "error_code": "contract_invalid",
             "archived_at": "2026-12-25 02:00:02 UTC"}],
        "recent_truncated": False, "keep": 20,
        "keep_source": "default", "keep_error": "",
        "error": "", "note": "趋势只覆盖最近 3 份窗口",
        "source": "swarm_doctor history_trend",
    }
    test_js = r"""
const assert = require("assert");
const html = swDoctorHistory(FIXTURE);
assert.ok(html.includes("contract_invalid"), "精确坏档分类");
assert.ok(html.includes("legacy 遗留形状"), "legacy 份数明说");
assert.ok(html.includes("legacy"), "legacy 行标记");
assert.ok(html.includes("趋势未知"), "最新坏档趋势未知");
assert.ok(html.includes("history_trend"), "source 单一事实源");
console.log("swarm doctor history2 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-history2-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（error_code/legacy/趋势未知）",
          proc.returncode == 0
          and "swarm doctor history2 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
