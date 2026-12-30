#!/usr/bin/env python3
"""控制台导出扫描上限 env 透传（第六十四批）回归。

钉住：export_scan_limit/doctor_export_scan_limit 参数
默认 None=未给，逐级按参数 > env
AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT > 默认
EXPORT_SCAN_LIMIT=100 解析，env 与 dependencies_env
同包读（overview 注入保 hermetic）；来源进
exports.scan_limit_source（param/env/default）明说。
env 写错（非整数/<1）同参数非法口径：导出计数 null +
error 明说 env 名与原值、scan_limit 写 null，不静默回
默认冒充扫描过；参数给定时 env 不咨询（写错不毒化），
参数非法压过合法 env 仍未知；env 空白视为未设、带空白
可解析、注入整数值照认。dashboard 历史卡渲染上限与
来源，旧响应无来源键不编来源，env 写错走未知路径明说
error。真导出文件由 swarm_doctor write_trend_export_file
落盘；Node 不可用时明说跳过渲染段。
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

ENV = "AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT"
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
print("[A] 接线：env 常量 + 解析收口 + dashboard 来源渲染")
check("视图有扫描上限 env 常量与解析收口",
      f'EXPORT_SCAN_LIMIT_ENV = "{ENV}"' in views_text
      and "_export_scan_limit_config" in views_text
      and '"scan_limit_source"' in views_text)
check("参数默认 None=未给、overview 透传不变",
      "export_scan_limit: int | None = None" in views_text
      and "doctor_export_scan_limit: int | None = None"
      in views_text
      and "export_scan_limit=doctor_export_scan_limit"
      in views_text)
check("dashboard 渲染上限来源",
      "e.scan_limit_source" in html_text
      and "扫描上限" in html_text)

with tempfile.TemporaryDirectory(prefix="swarm-exp-env-") as td:
    base = Path(td)
    t0 = 1_700_000_000
    many = base / "many"
    # 旧→新：真导出 x3、假文件、真导出（最新），共 5 候选。
    make_export(many, "old1.csv", "csv", t0)
    make_export(many, "old2.csv", "csv", t0 + 100)
    make_export(many, "mid.jsonl", "jsonl", t0 + 200)
    make_junk(many, "junk.csv", t0 + 300)
    make_export(many, "new.jsonl", "jsonl", t0 + 400)

    print("[B] env 生效：上限/来源/截断同参数口径")
    exports = SV.doctor_history_view(
        env={ENV: "3"}, export_dir=many)["exports"]
    check("env 上限 3 生效、来源 env、窗口计数",
          exports["scan_limit"] == 3
          and exports["scan_limit_source"] == "env"
          and exports["truncated"] is True
          and exports["candidate_count"] == 5
          and exports["scanned_count"] == 3
          and exports["omitted_count"] == 2
          and exports["count"] == 2
          and exports["latest"]["name"] == "new.jsonl",
          str(exports))
    exports = SV.doctor_history_view(
        env={ENV: 2}, export_dir=many)["exports"]
    check("env 注入整数值照认",
          exports["scan_limit"] == 2
          and exports["scan_limit_source"] == "env"
          and exports["scanned_count"] == 2, str(exports))
    exports = SV.doctor_history_view(
        env={ENV: " 4 "}, export_dir=many)["exports"]
    check("env 带空白可解析",
          exports["scan_limit"] == 4
          and exports["scan_limit_source"] == "env",
          str(exports))

    print("[C] 参数 > env：参数生效、env 写错不毒化")
    exports = SV.doctor_history_view(
        env={ENV: "3"}, export_dir=many,
        export_scan_limit=2)["exports"]
    check("参数压过 env、来源 param",
          exports["scan_limit"] == 2
          and exports["scan_limit_source"] == "param"
          and exports["scanned_count"] == 2, str(exports))
    exports = SV.doctor_history_view(
        env={ENV: "abc"}, export_dir=many,
        export_scan_limit=2)["exports"]
    check("参数给定时 env 写错不咨询、不毒化",
          exports["scan_limit"] == 2
          and exports["scan_limit_source"] == "param"
          and exports["error"] == ""
          and exports["count"] == 1, str(exports))

    print("[D] 默认：无 env/空白 env 回默认 100 并明说来源")
    for env in ({}, {ENV: ""}, {ENV: "   "}):
        exports = SV.doctor_history_view(
            env=env, export_dir=many)["exports"]
        check(f"env={env!r} 默认上限 100、来源 default",
              exports["scan_limit"] == 100
              and exports["scan_limit_source"] == "default"
              and exports["truncated"] is False
              and exports["count"] == 4, str(exports))

    print("[E] env 非法：计数未知明说 env 名与原值不回默认")
    for bad in ("abc", "1.5", "1_0", "true", "0", "-1",
                True, 0):
        exports = SV.doctor_history_view(
            env={ENV: bad}, export_dir=many)["exports"]
        check(f"env={bad!r} 计数 null + error 明说",
              exports["count"] is None
              and exports["scan_limit"] is None
              and exports["scan_limit_source"] == "env"
              and exports["truncated"] is None
              and exports["candidate_count"] is None
              and ENV in exports["error"]
              and repr(bad).strip("'") in exports["error"],
              str(exports))
    exports = SV.doctor_history_view(env={ENV: "abc"})["exports"]
    check("未配置目录 + env 写错仍明说 error",
          exports["count"] is None
          and exports["scan_limit"] is None
          and exports["scan_limit_source"] == "env"
          and ENV in exports["error"], str(exports))

    print("[F] 参数非法压过合法 env 仍未知")
    exports = SV.doctor_history_view(
        env={ENV: "3"}, export_dir=many,
        export_scan_limit=0)["exports"]
    check("参数 0 来源 param、计数未知不拿 env 兜底",
          exports["count"] is None
          and exports["scan_limit"] is None
          and exports["scan_limit_source"] == "param"
          and "scan_limit=0" in exports["error"],
          str(exports))

    print("[G] overview 同包 env 透传")
    life = base / "life"
    life.mkdir()
    store = TopicStore(base / "topics")
    ov = SV.swarm_overview(
        store, life=life, a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            "AGENT_STACK_DOCTOR_EXPORT_DIR": str(many),
            ENV: "3"})
    exports = ov["doctor_history"]["exports"]
    check("overview env 上限生效、来源 env",
          exports["scan_limit"] == 3
          and exports["scan_limit_source"] == "env"
          and exports["truncated"] is True
          and exports["count"] == 2, str(exports))
    ov = SV.swarm_overview(
        store, life=life, a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            "AGENT_STACK_DOCTOR_EXPORT_DIR": str(many),
            ENV: "abc"})
    exports = ov["doctor_history"]["exports"]
    check("overview env 写错整页照常、导出计数未知明说",
          ov["meta"]["failed_faces"] == []
          and exports["count"] is None
          and exports["scan_limit_source"] == "env"
          and ENV in exports["error"], str(exports))
    ov = SV.swarm_overview(
        store, life=life, a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            ENV: "abc"},
        doctor_export_dir=many, doctor_export_scan_limit=2)
    exports = ov["doctor_history"]["exports"]
    check("overview 参数压过坏 env",
          exports["scan_limit"] == 2
          and exports["scan_limit_source"] == "param"
          and exports["error"] == "", str(exports))

print("[H] dashboard 上限来源 Node 渲染（env/默认/旧形状/写错/英文）")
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
    env_face = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": True, "count": 2,
        "by_format": {"csv": 0, "jsonl": 2},
        "unrecognized_count": 1,
        "latest": {"name": "new.jsonl", "format": "jsonl",
                   "size_bytes": 647,
                   "modified_at": "2026-12-25 02:10:00 UTC",
                   "schema_version": 1},
        "scan_limit": 3, "scan_limit_source": "env",
        "candidate_count": 5, "scanned_count": 3,
        "omitted_count": 2, "truncated": True, "error": "",
        "note": "同后缀普通文件共 5 个，超扫描上限 3"})
    default_face = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": True, "count": 1,
        "by_format": {"csv": 1, "jsonl": 0},
        "unrecognized_count": 0,
        "latest": {"name": "only.csv", "format": "csv",
                   "size_bytes": 100,
                   "modified_at": "2026-12-25 02:10:00 UTC",
                   "schema_version": 1},
        "scan_limit": 100, "scan_limit_source": "default",
        "candidate_count": 1, "scanned_count": 1,
        "omitted_count": 0, "truncated": False, "error": "",
        "note": "只扫约定目录一层"})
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
    bad_env_face = dict(base_face, exports={
        "configured": True, "dir_source": "env",
        "exists": True, "count": None,
        "by_format": {"csv": None, "jsonl": None},
        "unrecognized_count": None, "latest": None,
        "scan_limit": None, "scan_limit_source": "env",
        "candidate_count": None, "scanned_count": None,
        "omitted_count": None, "truncated": None,
        "error": "导出扫描上限须为 ≥1 的整数（env "
                 + ENV + "='abc'），导出份数/最近一份未知",
        "note": "只扫约定目录一层"})
    fixtures = {"ENVFACE": env_face, "DEFFACE": default_face,
                "LEGACY": legacy_face, "BADENV": bad_env_face}
    test_js = r"""
const assert = require("assert");
let html = swDoctorHistory(ENVFACE);
assert.ok(html.includes("扫描上限 3（env）"), "env 来源明说");
html = swDoctorHistory(DEFFACE);
assert.ok(html.includes("扫描上限 100（默认）"), "默认来源明说");
html = swDoctorHistory(LEGACY);
assert.ok(html.includes("趋势导出 1 份"), "旧形状照常渲染");
assert.ok(!html.includes("扫描上限"), "旧形状不编来源");
html = swDoctorHistory(BADENV);
assert.ok(html.includes("趋势导出份数/最近一份未知"), "写错未知明说");
assert.ok(html.includes("AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT"),
  "error 带 env 名");
assert.ok(!html.includes("趋势导出 0 份"), "不写真零");
state.lang = "en";
html = swDoctorHistory(ENVFACE);
assert.ok(html.includes("scan limit 3 (env)"), "英文来源明说");
console.log("swarm console export env 渲染回归通过");
"""
    for key, fixture in fixtures.items():
        test_js = test_js.replace(
            key, json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-exp-env-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（env/默认/旧形状/写错/英文）",
          proc.returncode == 0
          and "swarm console export env 渲染回归通过"
          in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
