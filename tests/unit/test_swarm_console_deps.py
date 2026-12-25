#!/usr/bin/env python3
"""控制台依赖/版本投影面 + dashboard 渲染（第四十八批）回归。

钉住：dependencies_view 复用 swarm_doctor dependency_states/
switch_states 单一事实源，Orca/Hermes/Agents SDK/OTel/tokenizer 五项
逐行报 available/ready/status/version，缺失/partial/降级/
版本未知明说不冒充就绪；endpoint 值与 origin 路径不进投影；
Orca --version 默认不探测（假 CLI 调用账本为空证），显式
probe 或 overview 查询开关开时才跑并比对 pin；overview
第十四面 dependencies；dashboard 依赖卡渲染五项/警告/缺失
三态，null 写未知不写假 0。Node 不可用时只跑接线+数据层
并明说跳过渲染段。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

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


text = HTML.read_text(encoding="utf-8")
print("[A] 接线：依赖卡渲染")
for anchor, label in [
    ("function swDependencies(f)", "swDependencies 渲染函数"),
    ('swSafe("dependencies", swDependencies, d.dependencies)', "renderSwarm 接 dependencies 面"),
    ("依赖清单缺失，状态未知（不是全部未装）", "items 缺失明说"),
    ("这一面没有数据，依赖状态未知（不是全部未装）", "面缺失明说"),
    ("版本未探测", "Orca 未探测明说"),
    ("部分安装", "OTel partial 明说"),
    ("降级字符口径", "tokenizer 降级明说"),
]:
    check(label, text.count(anchor) >= 1, anchor)


def _fake_rows(*, probe: bool, degraded: bool = True) -> list[dict]:
    """doctor dependency_states 形状的假行（origin 故意带路径）。"""
    if degraded:
        return [
            {"name": "otel_sdk", "available": True,
             "origin": "/secret/otel/__init__.py",
             "version": None, "version_source": "not_installed",
             "shape_status": "partial", "trace_ready": False,
             "metrics_ready": False, "surfaces": None,
             "distributions": {
                 "api": {"distribution": "opentelemetry-api",
                         "installed": True, "version": "1.30.0",
                         "version_source": "distribution"},
                 "sdk": {"distribution": "opentelemetry-sdk",
                         "installed": False, "version": None,
                         "version_source": "not_installed"},
                 "exporter": {
                     "distribution":
                     "opentelemetry-exporter-otlp-proto-http",
                     "installed": False, "version": None,
                     "version_source": "not_installed"}},
             "note": "OTel 部分安装，缺 sdk/exporter"},
            {"name": "tiktoken", "available": False, "origin": None,
             "version": None, "version_source": "not_installed",
             "surfaces": None, "encoding": "o200k_base",
             "note": "未装"},
            {"name": "agents_sdk", "available": True,
             "origin": "/secret/agents/__init__.py",
             "version": None, "version_source": "unknown",
             "surfaces": None, "note": "形状面未 import 不探测"},
            {"name": "orca_cli", "available": True,
             "origin": "/secret/bin/orca-ide", "note": "命令 orca-ide",
             "version": {
                 "command": "/secret/bin/orca-ide",
                 "pinned_version": "1.2.3",
                 "detected_version": "2.0.0" if probe else None,
                 "status": "drift" if probe else "not_probed",
                 "warning": "Orca 版本漂移" if probe
                 else "未跑 Orca --version，版本未知",
                 "verified_command_surface": "2026-12-22",
                 "raw": ""}},
            {"name": "hermes_cli", "available": False,
             "origin": None, "engine": "hermes",
             "command": "/secret/bin/hermes",
             "command_source": "default",
             "note": "默认执行引擎缺失：/secret/bin/hermes 不存在",
             "version": {"detected_version": None,
                         "status": "unavailable",
                         "warning": "Hermes 命令不存在",
                         "raw": ""}},
        ]
    return [
        {"name": "otel_sdk", "available": True, "origin": "/x/otel.py",
         "version": "1.30.0", "version_source": "distribution",
         "shape_status": "installed", "trace_ready": True,
         "metrics_ready": True, "surfaces": None,
         "distributions": {
             key: {"distribution": f"opentelemetry-{key}",
                   "installed": True, "version": "1.30.0",
                   "version_source": "distribution"}
             for key in ("api", "sdk", "exporter")},
         "note": "三发行包齐备"},
        {"name": "tiktoken", "available": False, "origin": None,
         "version": None, "version_source": "not_installed",
         "surfaces": None, "encoding": "cl100k_base", "note": "未装"},
        {"name": "agents_sdk", "available": True,
         "origin": "/x/agents.py", "version": "0.28.0",
         "version_source": "distribution", "surfaces": None,
         "note": "形状面未 import 不探测"},
        {"name": "orca_cli", "available": True,
         "origin": "/x/orca-ide", "note": "命令 orca-ide",
         "version": {"command": "orca-ide", "pinned_version": "1.2.3",
                     "detected_version": "1.2.3", "status": "match",
                     "warning": "",
                     "verified_command_surface": "2026-12-22",
                     "raw": ""}},
        {"name": "hermes_cli", "available": True,
         "origin": "/x/hermes", "engine": "hermes",
         "command": "/x/hermes", "command_source": "env",
         "note": "默认执行引擎；命令 /x/hermes（来源 env）",
         "version": {"detected_version": "0.9.0",
                     "status": "detected", "warning": "",
                     "raw": "hermes 0.9.0"}},
    ]


def _fake_switches(degraded: bool) -> list[dict]:
    return [
        {"name": "otel_endpoint", "effective": degraded},
        {"name": "otel_metrics_endpoint", "effective": degraded},
        {"name": "tokenizer",
         "raw": "tiktoken" if degraded else "",
         "effective": "tiktoken" if degraded else "chars"},
    ]


print("[B] 降级/partial/未探测逐项明说，敏感值不进投影")
captured = {}


def fake_deps(env=None, *, probe_orca_version=True,
              config_dir=None):
    captured["probe"] = probe_orca_version
    captured["env"] = dict(env or {})
    return _fake_rows(probe=probe_orca_version)


env = {"AGENT_STACK_OTEL_ENDPOINT": "https://secret.invalid/trace",
       "AGENT_STACK_OTEL_METRICS_ENDPOINT":
       "https://secret.invalid/metrics",
       "AGENT_STACK_TOKENIZER": "tiktoken"}
with mock.patch.object(SD, "dependency_states", fake_deps), \
        mock.patch.object(SD, "switch_states",
                          lambda e=None: _fake_switches(True)):
    face = SV.dependencies_view(env)
items = {i["name"]: i for i in face["items"]}
check("默认不探测 Orca 版本且状态明说",
      captured["probe"] is False
      and items["orca_cli"]["status"] == "not_probed"
      and items["orca_cli"]["ready"] is None
      and items["orca_cli"]["version"] is None
      and items["orca_cli"]["details"]["probe_enabled"] is False,
      str(items["orca_cli"]))
check("OTel partial 未就绪且 endpoint 只报已配置",
      items["otel_sdk"]["status"] == "partial"
      and items["otel_sdk"]["ready"] is False
      and items["otel_sdk"]["details"]["trace_endpoint_configured"]
      is True
      and items["otel_sdk"]["details"]["metrics_endpoint_configured"]
      is True
      and items["otel_sdk"]["details"]["distributions"]["api"]
      ["version"] == "1.30.0", str(items["otel_sdk"]))
check("tokenizer 显式模式缺包降级、SDK 版本未知警告",
      items["tiktoken"]["status"] == "degraded_chars"
      and items["tiktoken"]["ready"] is False
      and items["agents_sdk"]["status"] == "available"
      and items["agents_sdk"]["version"] is None
      and {w["code"] for w in face["warnings"]} == {
          "otel_no_sdk", "otel_metrics_no_sdk",
          "tokenizer_no_tiktoken", "agents_sdk_version_unknown",
          "hermes_cli_missing"},
      str(face["warnings"]))
blob = json.dumps(face, ensure_ascii=False)
check("endpoint 值与 origin 路径不进投影",
      "secret.invalid" not in blob and "/secret/" not in blob
      and "origin" not in blob, blob)
check("汇总计数与 by_status 真数",
      face["count"] == 5 and face["available_count"] == 3
      and face["missing_count"] == 2 and face["ready_count"] == 1
      and face["not_ready_count"] == 3
      and face["unknown_count"] == 1
      and face["warning_count"] == 5
      and face["by_status"] == {"not_probed": 1, "available": 1,
                                "partial": 1, "degraded_chars": 1,
                                "unavailable": 1},
      str(face))

print("[C] 齐备/match/字符口径不误报")
with mock.patch.object(
        SD, "dependency_states",
        lambda env=None, *, probe_orca_version=True, config_dir=None:
        _fake_rows(probe=True, degraded=False)), \
        mock.patch.object(SD, "switch_states",
                          lambda e=None: _fake_switches(False)):
    face = SV.dependencies_view({}, probe_orca_version=True)
items = {i["name"]: i for i in face["items"]}
check("Orca match / OTel installed / SDK 版本真数",
      items["orca_cli"]["status"] == "match"
      and items["orca_cli"]["version"] == "1.2.3"
      and items["otel_sdk"]["status"] == "installed"
      and items["otel_sdk"]["version"] == "1.30.0"
      and items["agents_sdk"]["version"] == "0.28.0", str(items))
check("字符口径包缺失仍就绪且零警告",
      items["tiktoken"]["status"] == "chars"
      and items["tiktoken"]["available"] is False
      and items["tiktoken"]["ready"] is True
      and face["warnings"] == [] and face["ready_count"] == 5,
      str(face))

def _exe_wrap(script: Path) -> Path:
    # Windows 无 shebang、PATHEXT 只认 .bat 等扩展名：假 CLI
    # 写 .bat 包装真执行同一脚本；POSIX 原样返回。
    if os.name != "nt":
        return script
    bat = script.with_name(script.name + ".bat")
    bat.write_text("@echo off\r\n"
                   f'"{sys.executable}" "%~dp0{script.name}" %*\r\n',
                   encoding="utf-8", newline="")
    return bat

with tempfile.TemporaryDirectory(prefix="swarm-deps-") as td:
    base = Path(td)
    print("[D] 真 doctor 探活：未 probe 不执行，probe 才比对")
    calls = base / "calls.txt"
    exe = base / "orca-ide"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "with open(os.environ['FAKE_ORCA_CALLS'], 'a') as fh:\n"
        "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "print('1.2.3')\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    exe = _exe_wrap(exe)
    saved_calls = os.environ.get("FAKE_ORCA_CALLS")
    os.environ["FAKE_ORCA_CALLS"] = str(calls)
    try:
        dep_env = {"ORCA_CLI_COMMAND": str(exe),
                   "AGENT_STACK_ORCA_PINNED_VERSION": "1.2.3"}
        face = SV.dependencies_view(dep_env)
        orca = {i["name"]: i for i in face["items"]}["orca_cli"]
        check("默认未探测：命令在场、版本未知、零执行",
              orca["available"] is True
              and orca["status"] == "not_probed"
              and orca["version"] is None
              and orca["details"]["command"] == exe.name
              and not calls.exists(), str(orca))
        face = SV.dependencies_view(dep_env, probe_orca_version=True)
        orca = {i["name"]: i for i in face["items"]}["orca_cli"]
        check("显式 probe 跑 --version 且 match",
              orca["status"] == "match" and orca["version"] == "1.2.3"
              and calls.read_text(encoding="utf-8").splitlines()
              == ["--version"], str(orca))
    finally:
        if saved_calls is None:
            os.environ.pop("FAKE_ORCA_CALLS", None)
        else:
            os.environ["FAKE_ORCA_CALLS"] = saved_calls

    print("[E] overview 第十四面 + probe 推导")
    store = TopicStore(base / "topics")
    life = base / "life"
    life.mkdir()
    calls.unlink()
    os.environ["FAKE_ORCA_CALLS"] = str(calls)
    try:
        ov = SV.swarm_overview(
            store, life=life,
            a2a_push_path=base / "no-push.jsonl",
            session_db_path=base / "no-session.db",
            dependencies_env=dep_env, orca_enabled=False)
        check("overview 十五面含 dependencies 且默认不执行",
              set(ov) == {"gates", "tool_approvals", "panel",
                          "triggers", "a2a", "a2a_push",
                          "guardrails", "orca", "audit", "session",
                          "dependencies", "gateway", "doctor_history", "handoff", "topology", "meta", "schema_version"}
              and ov["dependencies"]["count"] == 5
              and not calls.exists(), str(sorted(ov)))
        ov = SV.swarm_overview(
            store, life=life,
            a2a_push_path=base / "no-push.jsonl",
            session_db_path=base / "no-session.db",
            dependencies_env=dep_env, orca_enabled=True)
        orca = {i["name"]: i
                for i in ov["dependencies"]["items"]}["orca_cli"]
        check("查询开关开时依赖面探测版本",
              orca["status"] == "match"
              and calls.read_text(encoding="utf-8").splitlines()
              == ["--version"], str(orca))
    finally:
        if saved_calls is None:
            os.environ.pop("FAKE_ORCA_CALLS", None)
        else:
            os.environ["FAKE_ORCA_CALLS"] = saved_calls

print("[F] dashboard 依赖卡 Node 渲染")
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
        "count": 4, "available_count": 3, "missing_count": 1,
        "ready_count": 1, "not_ready_count": 2, "unknown_count": 1,
        "warning_count": 1,
        "by_status": {"not_probed": 1, "available": 1,
                      "partial": 1, "degraded_chars": 1},
        "items": [
            {"name": "orca_cli", "label": "Orca CLI",
             "available": True, "ready": None, "status": "not_probed",
             "version": None, "version_source": "not_probed",
             "warning": "", "note": "未跑 --version，版本未知",
             "details": {"command": "orca-ide",
                         "pinned_version": "1.2.3",
                         "detected_version": None,
                         "verified_command_surface": "2026-12-22",
                         "probe_enabled": False}},
            {"name": "agents_sdk", "label": "Agents SDK",
             "available": True, "ready": True, "status": "available",
             "version": "0.28.0", "version_source": "distribution",
             "warning": "", "note": "形状面未 import 不探测",
             "details": {"distribution": "openai-agents"}},
            {"name": "otel_sdk", "label": "OTel",
             "available": True, "ready": False, "status": "partial",
             "version": None, "version_source": "not_installed",
             "warning": "endpoint <b>已配置</b>但未就绪",
             "note": "部分安装",
             "details": {"trace_endpoint_configured": True,
                         "metrics_endpoint_configured": False,
                         "trace_ready": False, "metrics_ready": False,
                         "distributions": {
                             "api": {"installed": True,
                                     "version": "1.30.0"},
                             "sdk": {"installed": False,
                                     "version": None},
                             "exporter": {"installed": False,
                                          "version": None}}}},
            {"name": "tiktoken", "label": "Tokenizer",
             "available": False, "ready": False,
             "status": "degraded_chars", "version": None,
             "version_source": "not_installed",
             "warning": "未装 tiktoken，降级字符口径",
             "note": "未装 tiktoken，降级字符口径",
             "details": {"configured_mode": "tiktoken",
                         "encoding": "o200k_base"}},
        ],
        "warnings": [{"code": "otel_no_sdk",
                      "message": "OTel <script>alert(1)</script> 未就绪"}],
        "error": "", "source": "swarm_doctor 依赖探活",
    }
    test_js = r"""
const assert = require("assert");
let html = swDependencies(FIXTURE);
assert.ok(html.includes("依赖与版本"), "依赖卡标题");
assert.ok(html.includes("版本未探测"), "Orca 未探测明说");
assert.ok(html.includes("pin 1.2.3"), "pin 明说");
assert.ok(html.includes("0.28.0"), "SDK 版本");
assert.ok(html.includes("部分安装"), "OTel partial 明说");
assert.ok(html.includes("api 1.30.0"), "OTel api 版本");
assert.ok(html.includes("sdk 未装"), "OTel sdk 缺失明说");
assert.ok(html.includes("降级字符口径"), "tokenizer 降级明说");
assert.ok(html.includes("o200k_base"), "encoding 明说");
assert.ok(html.includes("依赖警告"), "警告清单");
assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;"),
          "警告转义");
assert.ok(!html.includes("<script>alert"), "不得注入 script");
html = swDependencies(null);
assert.ok(html.includes("依赖状态未知"), "子面缺失明说");
assert.ok(!html.includes("<b>0</b>"), "缺失不写假 0");
html = swDependencies({items: null, error: "boom <b>x</b>",
                       source: "doctor"});
assert.ok(html.includes("依赖清单缺失，状态未知"), "items 缺失明说");
assert.ok(html.includes("boom &lt;b&gt;x&lt;/b&gt;"), "error 转义");
state.lang = "en";
html = swDependencies(FIXTURE);
assert.ok(html.includes("Dependencies &amp; versions")
          || html.includes("Dependencies & versions"), "英文标题");
assert.ok(html.includes("version not probed"), "英文未探测");
console.log("swarm dependencies 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-deps-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8",
                              errors="replace")
    check("Node 渲染回归（五项/警告/缺失/转义/英文）",
          proc.returncode == 0
          and "swarm dependencies 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
