#!/usr/bin/env python3
"""控制台导出扫描有界化（第六十三批）回归。

钉住：doctor_history.exports 验头只做最近优先有界窗口
（同后缀普通文件按 (修改时间, 文件名) 取最近
EXPORT_SCAN_LIMIT 默认 100 个验头，参数可调），超限
truncated=true 并明说 candidate/scanned/omitted 计数，
份数/分格式/unrecognized 为窗口口径（下限）不冒充全量
数；窗口内认出的最近一份仍是全目录最近认出的一份，
窗口内零认出且超限时最近一份未知不写真零。非普通文件
（符号链接/目录）不占验头名额、全量计 unrecognized。
scan_limit 非法计数 null+error 不回默认冒充扫描过；
未配置 truncated/candidate 写 null、目录不存在真零
truncated=false。overview 透传 doctor_export_scan_limit。
dashboard 历史卡渲染 truncated 窗口口径/省略数/零认出
未知，旧响应无 truncated 键按未截断渲染。真导出文件由
swarm_doctor write_trend_export_file 落盘；Node 不可用时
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


def make_export(directory: Path, name: str, fmt: str,
                mtime: float) -> Path:
    """用 doctor 真导出落一份文件并钉修改时间。"""
    directory.mkdir(parents=True, exist_ok=True)
    trend = SD.history_trend(directory)
    outcome = SD.write_trend_export_file(
        trend, fmt, directory / name)
    assert outcome["written"], outcome
    path = directory / name
    os.utime(path, (mtime, mtime))
    return path


def make_junk(directory: Path, name: str, mtime: float) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


# 实现已拆至 views_doctor/views_overview/views_contract，接线锚点读四文件拼接
views_text = "".join((VIEWS.parent / _n).read_text(encoding="utf-8")
                 for _n in ("views.py", "views_doctor.py",
                            "views_overview.py", "views_contract.py"))
html_text = HTML.read_text(encoding="utf-8")
print("[A] 接线：有界窗口 + dashboard truncated 渲染")
check("视图有扫描上限常量与 truncated 口径",
      "EXPORT_SCAN_LIMIT = 100" in views_text
      and '"truncated"' in views_text
      and "heapq" in views_text)
check("overview 透传扫描上限",
      "doctor_export_scan_limit" in views_text
      and "export_scan_limit=doctor_export_scan_limit"
      in views_text)
check("dashboard 渲染 truncated 窗口口径",
      "e.truncated === true" in html_text
      and "导出扫描已截断（truncated）" in html_text)

with tempfile.TemporaryDirectory(prefix="swarm-exp-bound-") as td:
    base = Path(td)
    t0 = 1_700_000_000

    print("[B] 未超限：truncated=false、计数全量口径不变")
    exp = base / "under"
    make_export(exp, "a.csv", "csv", t0)
    make_export(exp, "b.jsonl", "jsonl", t0 + 3600)
    make_junk(exp, "junk.csv", t0 + 7200)
    exports = SV.doctor_history_view(
        env={}, export_dir=exp)["exports"]
    check("默认上限 100、未截断、candidate=scanned",
          exports["scan_limit"] == 100
          and exports["truncated"] is False
          and exports["candidate_count"] == 3
          and exports["scanned_count"] == 3
          and exports["omitted_count"] == 0
          and exports["count"] == 2
          and exports["unrecognized_count"] == 1
          and exports["latest"]["name"] == "b.jsonl",
          str(exports))

    print("[C] 超限最近优先：只验最近窗口、份数窗口口径")
    many = base / "many"
    # 旧→新：真导出 x3、假文件、真导出（最新）。
    make_export(many, "old1.csv", "csv", t0)
    make_export(many, "old2.csv", "csv", t0 + 100)
    make_export(many, "mid.jsonl", "jsonl", t0 + 200)
    make_junk(many, "junk.csv", t0 + 300)
    make_export(many, "new.jsonl", "jsonl", t0 + 400)
    exports = SV.doctor_history_view(
        env={}, export_dir=many, export_scan_limit=3)["exports"]
    check("超限 truncated + candidate/scanned/omitted 明说",
          exports["truncated"] is True
          and exports["scan_limit"] == 3
          and exports["candidate_count"] == 5
          and exports["scanned_count"] == 3
          and exports["omitted_count"] == 2, str(exports))
    check("份数只数窗口内认出（下限）、最近一份仍是全目录最近",
          exports["count"] == 2
          and exports["by_format"] == {"csv": 0, "jsonl": 2}
          and exports["unrecognized_count"] == 1
          and exports["latest"]["name"] == "new.jsonl",
          str(exports))
    check("note 明说截断/省略/窗口口径",
          "truncated" in exports["note"]
          and "省略 2 个较旧文件" in exports["note"]
          and "窗口口径" in exports["note"]
          and "真实值只会更多" in exports["note"],
          exports["note"])

    print("[D] 窗口内零认出且超限：最近一份未知不写真零")
    buried = base / "buried"
    make_export(buried, "real-old.csv", "csv", t0)
    make_junk(buried, "junk1.csv", t0 + 100)
    make_junk(buried, "junk2.jsonl", t0 + 200)
    exports = SV.doctor_history_view(
        env={}, export_dir=buried, export_scan_limit=2)["exports"]
    check("count 窗口零、latest null、note 明说不是零份",
          exports["truncated"] is True
          and exports["count"] == 0
          and exports["latest"] is None
          and "最近一份未知" in exports["note"]
          and "不是零份" in exports["note"]
          and "数过为零" not in exports["note"], str(exports))

    print("[E] 非普通文件不占验头名额")
    linked_dir = base / "linked"
    make_export(linked_dir, "real.csv", "csv", t0)
    (linked_dir / "dir.csv").mkdir(parents=True)
    try:
        # Windows CRT _wutime 对目录抛 PermissionError；mtime
        # 只是夹具排序意图，设不上不影响非普通文件判定。
        os.utime(linked_dir / "dir.csv", (t0 + 200, t0 + 200))
    except OSError:
        pass
    try:
        os.symlink(linked_dir / "real.csv",
                   linked_dir / "link.csv")
        linked = True
    except (OSError, NotImplementedError):
        linked = False
    if linked:
        try:
            os.utime(linked_dir / "link.csv", (t0 + 300, t0 + 300),
                     follow_symlinks=False)
        except (OSError, NotImplementedError):
            # Windows utime 不支持 follow_symlinks=False，但链接
            # 已建好，记账仍须按 linked=True（否则计数断言必红）。
            pass
    exports = SV.doctor_history_view(
        env={}, export_dir=linked_dir,
        export_scan_limit=1)["exports"]
    check("上限 1 仍验到真导出、非普通文件全量计 unrecognized",
          exports["truncated"] is False
          and exports["candidate_count"] == 1
          and exports["scanned_count"] == 1
          and exports["count"] == 1
          and exports["latest"]["name"] == "real.csv"
          and exports["unrecognized_count"] == (2 if linked else 1),
          str(exports))

    print("[F] 同刻定序与上限恰好等于候选数不截断")
    ties = base / "ties"
    make_export(ties, "a.csv", "csv", t0)
    make_export(ties, "b.csv", "csv", t0)
    make_export(ties, "c.csv", "csv", t0)
    exports = SV.doctor_history_view(
        env={}, export_dir=ties, export_scan_limit=3)["exports"]
    check("候选数等于上限不截断",
          exports["truncated"] is False
          and exports["count"] == 3
          and exports["latest"]["name"] == "c.csv", str(exports))
    exports = SV.doctor_history_view(
        env={}, export_dir=ties, export_scan_limit=2)["exports"]
    check("同刻按文件名最近优先（b/c 进窗口、a 省略）",
          exports["truncated"] is True
          and exports["count"] == 2
          and exports["latest"]["name"] == "c.csv",
          str(exports))

    print("[G] scan_limit 非法：计数未知不回默认冒充")
    # None 第六十四批起是未给参数（走 env/默认），不再非法；
    # env 透传口径见 test_swarm_console_export_env。
    for bad in (0, -1, True, "3", 1.5):
        exports = SV.doctor_history_view(
            env={}, export_dir=exp,
            export_scan_limit=bad)["exports"]
        check(f"scan_limit={bad!r} 计数 null + error 明说",
              exports["count"] is None
              and exports["scan_limit"] is None
              and exports["truncated"] is None
              and exports["candidate_count"] is None
              and "扫描上限" in exports["error"], str(exports))

    print("[H] 未配置/不存在的截断字段口径")
    exports = SV.doctor_history_view(env={})["exports"]
    check("未配置 candidate/truncated 写 null、scan_limit 报默认",
          exports["count"] is None
          and exports["scan_limit"] == 100
          and exports["candidate_count"] is None
          and exports["scanned_count"] is None
          and exports["omitted_count"] is None
          and exports["truncated"] is None, str(exports))
    exports = SV.doctor_history_view(
        env={}, export_dir=base / "no-such")["exports"]
    check("目录不存在真零 truncated=false",
          exports["count"] == 0
          and exports["candidate_count"] == 0
          and exports["scanned_count"] == 0
          and exports["omitted_count"] == 0
          and exports["truncated"] is False, str(exports))

    print("[I] overview 透传 doctor_export_scan_limit")
    life = base / "life"
    life.mkdir()
    store = TopicStore(base / "topics")
    ov = SV.swarm_overview(
        store, life=life, a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca"},
        doctor_export_dir=many, doctor_export_scan_limit=3)
    exports = ov["doctor_history"]["exports"]
    check("overview 上限生效、truncated 进投影",
          exports["truncated"] is True
          and exports["scan_limit"] == 3
          and exports["candidate_count"] == 5
          and exports["count"] == 2, str(exports))

print("[J] dashboard truncated Node 渲染（窗口口径/零认出/英文/旧形状）")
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
    truncated_face = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": True, "count": 2,
        "by_format": {"csv": 0, "jsonl": 2},
        "unrecognized_count": 1,
        "latest": {"name": "new.jsonl", "format": "jsonl",
                   "size_bytes": 647,
                   "modified_at": "2026-12-25 02:10:00 UTC",
                   "schema_version": 1},
        "scan_limit": 3, "candidate_count": 5,
        "scanned_count": 3, "omitted_count": 2,
        "truncated": True, "error": "",
        "note": "同后缀普通文件共 5 个，超扫描上限 3，"
                "只验最近 3 个（truncated）"})
    buried_face = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": True, "count": 0,
        "by_format": {"csv": 0, "jsonl": 0},
        "unrecognized_count": 2, "latest": None,
        "scan_limit": 2, "candidate_count": 3,
        "scanned_count": 2, "omitted_count": 1,
        "truncated": True, "error": "",
        "note": "窗口内尚无认出的趋势导出，最近一份未知"})
    legacy_face = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": True, "count": 1,
        "by_format": {"csv": 1, "jsonl": 0},
        "unrecognized_count": 0,
        "latest": {"name": "only.csv", "format": "csv",
                   "size_bytes": 100,
                   "modified_at": "2026-12-25 02:10:00 UTC",
                   "schema_version": 1},
        "error": "", "note": "只扫约定目录一层"})
    fixtures = {"TRUNC": truncated_face, "BURIED": buried_face,
                "LEGACY": legacy_face}
    test_js = r"""
const assert = require("assert");
let html = swDoctorHistory(TRUNC);
assert.ok(html.includes("趋势导出窗口内认出 2 份"), "窗口口径份数");
assert.ok(html.includes("导出扫描已截断（truncated）"), "截断明说");
assert.ok(html.includes("同后缀普通文件共 5 个"), "候选总数");
assert.ok(html.includes("省略 2 个较旧文件未验头"), "省略数");
assert.ok(html.includes("真实值只会更多"), "下限口径");
assert.ok(html.includes("最近一份 new.jsonl"), "最近一份照常");
html = swDoctorHistory(BURIED);
assert.ok(html.includes("趋势导出窗口内认出 0 份"), "窗口零认出");
assert.ok(html.includes("最近一份未知"), "最近未知明说");
assert.ok(html.includes("不是零份"), "不写真零");
html = swDoctorHistory(LEGACY);
assert.ok(html.includes("趋势导出 1 份"), "旧形状按未截断渲染");
assert.ok(!html.includes("已截断"), "旧形状不编截断");
state.lang = "en";
html = swDoctorHistory(TRUNC);
assert.ok(html.includes("recognized in scan window: 2"), "英文窗口口径");
assert.ok(html.includes("Export scan truncated"), "英文截断");
assert.ok(html.includes("lower bounds"), "英文下限口径");
console.log("swarm console export bound 渲染回归通过");
"""
    for key, fixture in fixtures.items():
        test_js = test_js.replace(
            key, json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-exp-bound-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（truncated/零认出/英文/旧形状）",
          proc.returncode == 0
          and "swarm console export bound 渲染回归通过"
          in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
