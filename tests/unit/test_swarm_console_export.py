#!/usr/bin/env python3
"""控制台 doctor 历史面导出状态（第六十二批）回归。

钉住：doctor_history_view 带 exports 摘要——趋势导出无
登记表，控制台只扫约定目录一层（export_dir 参数 > env
AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫），逐个验
.csv/.jsonl 文件头认出真趋势导出，报份数/分格式计数/
最近一份（文件名/格式/大小/修改时间/schema 版本），
目录路径不进投影。验不过的同后缀文件单列 unrecognized、
符号链接不跟随、子目录不扫。未配置计数 null 明说未知、
目录不存在真零、读不出来 null+error；历史未配置但导出
目录已配置时 exports 照常给数。note 明说只扫该目录、
导出到别处不可见。dashboard 历史卡渲染份数/最近一份/
未知/真零，子键缺失写未知。真导出文件由 swarm_doctor
write_trend_export_file 落盘，不启 HTTP；Node 不可用时
明说跳过渲染段。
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
from agent_stack.store.topic import TopicStore               # noqa: E402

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


def make_export(hist: Path, name: str, fmt: str,
                mtime: float | None = None) -> Path:
    """用 doctor 真导出落一份文件到 hist/name。"""
    hist.mkdir(parents=True, exist_ok=True)
    trend = SD.history_trend(hist)
    outcome = SD.write_trend_export_file(trend, fmt, hist / name)
    assert outcome["written"], outcome
    path = hist / name
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# 实现已拆至 views_doctor/views_overview/views_contract，接线锚点读四文件拼接
views_text = "".join((VIEWS.parent / _n).read_text(encoding="utf-8")
                 for _n in ("views.py", "views_doctor.py",
                            "views_overview.py", "views_contract.py"))
html_text = HTML.read_text(encoding="utf-8")
print("[A] 接线：exports 扫描 + dashboard 导出卡")
check("视图扫约定目录并验文件头",
      "_doctor_exports_status(" in views_text
      and "_probe_export_file(" in views_text
      and "AGENT_STACK_DOCTOR_EXPORT_DIR" in views_text)
check("overview 透传导出目录",
      "doctor_export_dir" in views_text
      and "export_dir=doctor_export_dir" in views_text)
check("dashboard 导出卡接进历史面两条路径",
      "function swDoctorExports(f)" in html_text
      and html_text.count("swDoctorExports(f)") >= 2)

with tempfile.TemporaryDirectory(prefix="swarm-export-") as td:
    base = Path(td)

    print("[B] 未配置：计数未知不写假 0")
    face = SV.doctor_history_view(env={})
    exports = face["exports"]
    check("未配置 exports 未知 + 口径明说",
          exports["configured"] is False
          and exports["dir_source"] == "not_configured"
          and exports["count"] is None
          and exports["by_format"] == {"csv": None,
                                       "jsonl": None}
          and exports["unrecognized_count"] is None
          and exports["latest"] is None
          and "不是零份" in exports["note"]
          and "导出到别处" in exports["note"], str(exports))

    print("[C] 存档目录同扫：真导出认出、假文件不冒充")
    hist = base / "hist"
    hist.mkdir()
    make_export(hist, "trend-old.csv", "csv", mtime=1_700_000_000)
    make_export(hist, "trend-new.jsonl", "jsonl",
                mtime=1_700_003_600)
    (hist / "junk.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (hist / "bad.jsonl").write_text(
        json.dumps({"kind": "nope",
                    "export_schema_version": 1}) + "\n",
        encoding="utf-8")
    (hist / "note.txt").write_text("x", encoding="utf-8")
    nested = hist / "nested"
    nested.mkdir()
    make_export(nested, "deep.csv", "csv")
    try:
        os.symlink(hist / "trend-old.csv", hist / "link.csv")
        linked = True
    except OSError:
        linked = False
    face = SV.doctor_history_view(history_dir=hist, env={})
    exports = face["exports"]
    check("同扫认出 2 份、分格式计数、最近一份按 mtime",
          exports["configured"] is True
          and exports["dir_source"] == "history_dir"
          and exports["exists"] is True
          and exports["count"] == 2
          and exports["by_format"] == {"csv": 1, "jsonl": 1}
          and exports["latest"]["name"] == "trend-new.jsonl"
          and exports["latest"]["format"] == "jsonl"
          and exports["latest"]["schema_version"] == 1
          and exports["latest"]["size_bytes"] > 0
          and exports["latest"]["modified_at"], str(exports))
    check("假 csv/坏 jsonl/符号链接计 unrecognized，txt 与子目录不扫",
          exports["unrecognized_count"] == (3 if linked else 2),
          str(exports))
    check("同扫口径与别处不可见明说、目录路径不进投影",
          "与存档目录同目录扫描" in exports["note"]
          and "份数不是全部导出数" in exports["note"]
          and str(hist) not in json.dumps(face,
                                          ensure_ascii=False))

    print("[D] 导出目录 env/参数：历史未配置照常给数")
    exp = base / "exports"
    make_export(exp, "only.csv", "csv")
    face = SV.doctor_history_view(
        env={"AGENT_STACK_DOCTOR_EXPORT_DIR": str(exp)})
    exports = face["exports"]
    check("env 导出目录生效、历史计数仍未知",
          face["count"] is None
          and exports["dir_source"] == "env"
          and exports["count"] == 1
          and exports["latest"]["name"] == "only.csv",
          str(exports))
    other = base / "other"
    make_export(other, "a.jsonl", "jsonl")
    make_export(other, "b.jsonl", "jsonl")
    face = SV.doctor_history_view(
        env={"AGENT_STACK_DOCTOR_EXPORT_DIR": str(exp)},
        export_dir=other)
    check("参数压过 env",
          face["exports"]["dir_source"] == "param"
          and face["exports"]["count"] == 2
          and face["exports"]["by_format"]["jsonl"] == 2,
          str(face["exports"]))

    print("[E] 真零与读不出：不存在/空目录/是文件")
    face = SV.doctor_history_view(
        env={}, export_dir=base / "no-such")
    exports = face["exports"]
    check("目录不存在真零且不建目录",
          exports["exists"] is False and exports["count"] == 0
          and exports["by_format"] == {"csv": 0, "jsonl": 0}
          and exports["latest"] is None
          and not (base / "no-such").exists(), str(exports))
    empty = base / "empty"
    empty.mkdir()
    face = SV.doctor_history_view(env={}, export_dir=empty)
    check("空目录真零 + 尚无认出明说",
          face["exports"]["count"] == 0
          and "数过为零" in face["exports"]["note"],
          str(face["exports"]))
    not_dir = base / "a-file"
    not_dir.write_text("x", encoding="utf-8")
    face = SV.doctor_history_view(env={}, export_dir=not_dir)
    exports = face["exports"]
    check("目录是文件读不出：计数 null + error、路径不泄漏",
          exports["count"] is None and exports["error"]
          and str(not_dir) not in json.dumps(
              face, ensure_ascii=False), str(exports))

    print("[F] 文件头识别边界")
    edge = base / "edge"
    edge.mkdir()
    # CSV 只有表头无数据行：形状对、版本未知写 null。
    (edge / "header-only.csv").write_text(
        "export_schema_version,kind,index,name,timestamp\n",
        encoding="utf-8")
    # 大写后缀真导出照认。
    make_export(edge, "UPPER.CSV", "csv")
    # 名为 .csv 的目录不冒充。
    (edge / "dir.csv").mkdir()
    face = SV.doctor_history_view(env={}, export_dir=edge)
    exports = face["exports"]
    check("表头-only 认出版本 null、大写后缀认出、目录不认",
          exports["count"] == 2
          and exports["unrecognized_count"] == 1
          and exports["by_format"] == {"csv": 2, "jsonl": 0},
          str(exports))
    latest = exports["latest"]
    check("最近一份 schema 版本为真数或 null 不编造",
          latest["schema_version"] in (1, None), str(latest))

    print("[G] overview 同包 env 透传导出目录")
    life = base / "life"
    life.mkdir()
    store = TopicStore(base / "topics")
    ov = SV.swarm_overview(
        store, life=life, a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            "AGENT_STACK_DOCTOR_EXPORT_DIR": str(exp)})
    check("overview doctor_history.exports 给数",
          ov["doctor_history"]["exports"]["count"] == 1
          and ov["doctor_history"]["exports"]["dir_source"]
          == "env", str(ov["doctor_history"].get("exports")))

print("[H] dashboard 导出卡 Node 渲染（份数/最近/未知/真零/转义/英文）")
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
        "configured": True, "count": 2, "window_count": 2,
        "included_count": 2, "legacy_count": 0,
        "unreadable_count": 0,
        "level_counts": {"ok": 2, "warn": 0, "error": 0},
        "latest": {"name": "snapshot-b.json", "level": "ok",
                   "warnings_count": 0, "readable": True,
                   "error": "", "error_code": "",
                   "archived_at": "2026-12-25 02:00:01 UTC"},
        "previous_level": "ok", "trend": "stable",
        "trend_note": "最新 ok vs 上一份可读 ok",
        "warnings_delta": 0, "recent": [],
        "recent_truncated": False, "keep": 20,
        "keep_source": "default", "keep_error": "",
        "error": "", "note": "趋势只覆盖最近 2 份窗口",
        "source": "swarm_doctor history_trend",
    }
    with_exports = dict(base_face, exports={
        "configured": True, "dir_source": "history_dir",
        "exists": True, "count": 2,
        "by_format": {"csv": 1, "jsonl": 1},
        "unrecognized_count": 1,
        "latest": {"name": "trend<script>.jsonl",
                   "format": "jsonl", "size_bytes": 647,
                   "modified_at": "2026-12-25 02:10:00 UTC",
                   "schema_version": 1},
        "error": "",
        "note": "与存档目录同目录扫描；导出到别处的文件"
                "控制台看不见，份数不是全部导出数"})
    zero = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": False, "count": 0,
        "by_format": {"csv": 0, "jsonl": 0},
        "unrecognized_count": 0, "latest": None, "error": "",
        "note": "约定导出目录不存在，数过为零。"})
    unknown = dict(base_face, configured=False, count=None,
                   latest=None, trend="unknown",
                   note="doctor 历史存档未配置（opt-in）",
                   exports={
                       "configured": False,
                       "dir_source": "not_configured",
                       "exists": None, "count": None,
                       "by_format": {"csv": None, "jsonl": None},
                       "unrecognized_count": None, "latest": None,
                       "error": "",
                       "note": "导出目录未配置，份数未知"
                               "（不是零份）"})
    fixtures = {"WITH": with_exports, "ZERO": zero,
                "UNK": unknown, "MISSING": base_face}
    test_js = r"""
const assert = require("assert");
let html = swDoctorHistory(WITH);
assert.ok(html.includes("趋势导出 2 份"), "份数");
assert.ok(html.includes("csv 1 · jsonl 1"), "分格式");
assert.ok(html.includes("trend&lt;script&gt;.jsonl"), "文件名转义");
assert.ok(!html.includes("trend<script>"), "无未转义注入");
assert.ok(html.includes("导出 schema v1"), "schema 版本");
assert.ok(html.includes("未认出为趋势导出"), "unrecognized 明说");
assert.ok(html.includes("份数不是全部导出数"), "别处不可见口径");
html = swDoctorHistory(ZERO);
assert.ok(html.includes("趋势导出 0 份"), "真零渲染");
assert.ok(html.includes("数过为零"), "真零明说");
html = swDoctorHistory(UNK);
assert.ok(html.includes("趋势导出份数/最近一份未知（不是零份）"),
          "未知态不写假 0");
html = swDoctorHistory(MISSING);
assert.ok(html.includes("趋势导出状态数据缺失，未知"), "子键缺失未知");
state.lang = "en";
html = swDoctorHistory(WITH);
assert.ok(html.includes("Trend exports: 2"), "英文份数");
assert.ok(html.includes("not counted"), "英文 unrecognized");
console.log("swarm console export 渲染回归通过");
"""
    for key, fixture in fixtures.items():
        test_js = test_js.replace(
            key, json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-export-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（份数/最近/未知/真零/转义/英文）",
          proc.returncode == 0
          and "swarm console export 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
