#!/usr/bin/env python3
"""控制台 Hermes 依赖行 + gateway/magpie 投影面（第五十一批）回归。

钉住：dependencies_view 第五项 hermes_cli（默认引擎缺失警告、
engine=command 非当前引擎不警告、probe 关零执行版本未探测、
probe 开 detected/unknown 明说，命令完整路径不进投影）；
gateway_view 复用 swarm_doctor.gateway_states 单一事实源，
endpoint 原文/host 与密钥值永不进投影（只报形状摘要与设置
与否/来源/env 名），usable/consistent 三态明说不冒充探活；
overview 第十四面 gateway 且 gateway_config_dir hermetic；
dashboard gateway 卡 + Hermes 行渲染，null 写未知不写假 0。
Node 不可用时只跑接线+数据层并明说跳过渲染段。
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
_FAKE = "x" * 24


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
print("[A] 接线：gateway 卡 + Hermes 行渲染")
for anchor, label in [
    ("function swGateway(f)", "swGateway 渲染函数"),
    ('swSafe("gateway", swGateway, d.gateway)', "renderSwarm 接 gateway 面"),
    ("gateway 配置面读不到，provider/一致性未知（不是没有配置）",
     "gateway 读不到明说"),
    ("只读配置互核不联网", "不联网口径明说"),
    ("非当前引擎", "Hermes 非当前引擎明说"),
    ("版本已探测", "Hermes detected 明说"),
    ("十五面只读投影", "十五面文案"),
]:
    check(label, text.count(anchor) >= 1, anchor)


def _hermes(face: dict) -> dict:
    return {i["name"]: i for i in face["items"]}["hermes_cli"]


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

with tempfile.TemporaryDirectory(prefix="swarm-gw-") as td:
    base = Path(td)
    cfg = base / "config"
    cfg.mkdir()
    home = base / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": ""}

    print("[B] Hermes 行：缺失/非当前引擎/未探测/detected/unknown")
    (cfg / "runtime.json").write_text(
        json.dumps({"engine": "hermes"}), encoding="utf-8")
    face = SV.dependencies_view(env, config_dir=cfg)
    row = _hermes(face)
    check("默认引擎缺失未就绪且警告",
          row["status"] == "unavailable" and row["ready"] is False
          and row["available"] is False
          and {w["code"] for w in face["warnings"]}
          >= {"hermes_cli_missing"}
          and row["details"]["command"] == "hermes"
          and row["details"]["command_source"] == "default",
          str(row))
    check("Hermes 完整路径不进投影",
          str(home) not in json.dumps(face, ensure_ascii=False))

    (cfg / "runtime.json").write_text(
        json.dumps({"engine": "command"}), encoding="utf-8")
    face = SV.dependencies_view(env, config_dir=cfg)
    row = _hermes(face)
    check("engine=command 缺失非当前引擎不警告",
          row["status"] == "not_current_engine"
          and row["ready"] is True and row["warning"] == ""
          and "hermes_cli_missing" not in
          {w["code"] for w in face["warnings"]}, str(row))

    calls = base / "hermes-calls.txt"
    exe = base / "hermes"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "with open(os.environ['FAKE_HERMES_CALLS'], 'a') as fh:\n"
        "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "print('hermes 0.9.1')\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    exe = _exe_wrap(exe)
    (cfg / "runtime.json").write_text(
        json.dumps({"engine": "hermes"}), encoding="utf-8")
    saved = os.environ.get("FAKE_HERMES_CALLS")
    os.environ["FAKE_HERMES_CALLS"] = str(calls)
    try:
        face = SV.dependencies_view(
            {**env, "HERMES_BIN": str(exe)}, config_dir=cfg)
        row = _hermes(face)
        check("默认未探测：命令在场、版本未知、零执行",
              row["status"] == "not_probed" and row["ready"] is None
              and row["version"] is None and not calls.exists()
              and row["details"]["command"] == exe.name
              and row["details"]["command_source"] == "env",
              str(row))
        face = SV.dependencies_view(
            {**env, "HERMES_BIN": str(exe)},
            probe_orca_version=True, config_dir=cfg)
        row = _hermes(face)
        check("显式 probe 跑 --version 且 detected",
              row["status"] == "detected" and row["ready"] is True
              and row["version"] == "0.9.1"
              and calls.read_text(encoding="utf-8").splitlines()
              == ["--version"], str(row))
        (base / "hermes").write_text(
            f"#!{sys.executable}\nprint('no version here')\n",
            encoding="utf-8")
        face = SV.dependencies_view(
            {**env, "HERMES_BIN": str(exe)},
            probe_orca_version=True, config_dir=cfg)
        row = _hermes(face)
        check("版本探不到 unknown 明说不冒充有版本",
              row["status"] == "unknown" and row["version"] is None
              and row["warning"]
              and "hermes_version_unknown" in
              {w["code"] for w in face["warnings"]}, str(row))
    finally:
        if saved is None:
            os.environ.pop("FAKE_HERMES_CALLS", None)
        else:
            os.environ["FAKE_HERMES_CALLS"] = saved

    print("[C] gateway 面：形状摘要/密钥存在性/一致性三态")
    gw_cfg = base / "gw-config"
    gw_cfg.mkdir()
    face = SV.gateway_view({"HOME": str(home)}, config_dir=gw_cfg)
    check("全缺失隐式 fallback 明示",
          face["registry"]["source"] == "implicit_fallback"
          and face["provider_count"] == 1
          and face["usable_count"] == 0
          and face["not_usable_count"] == 1
          and face["gateway"]["provider_declared"] is True
          and face["gateway"]["consistent"] is False
          and face["magpie"]["provider_declared"] is False
          and face["magpie"]["consistent"] is None
          and face["error"] == "", str(face["registry"]))

    secret = "sk-" + _FAKE
    (gw_cfg / "providers.json").write_text(json.dumps({
        "default": "gateway", "egress": "gateway",
        "providers": {
            "gateway": {
                "kind": "openai",
                "base_url": "https://user:" + secret
                            + "@gw.example.invalid:8443/v1"
                            + "?token=" + secret,
                "key_env": "GATEWAY_KEY", "models": []},
            "magpie": {
                "kind": "openai", "role": "provider",
                "direct": True, "dynamic": True,
                "base_url": "http://127.0.0.1:3425/v1",
                "key_env": "MAGPIE_KEY",
                "models": [{"id": "auto:planner"}]},
        }}), encoding="utf-8")
    (gw_cfg / "agents.json").write_text(json.dumps({
        "default": "cli",
        "drivers": {
            "cli": {"type": "cli"},
            "api-model": {
                "type": "api", "mode": "openai",
                "endpoint": "https://gw.example.invalid:8443/v1"
                            "/chat/completions",
                "api_key_env": "GATEWAY_KEY", "model": ""},
            "magpie": {
                "type": "api", "mode": "openai",
                "endpoint": "http://127.0.0.1:3425/v1"
                            "/chat/completions",
                "api_key_env": "MAGPIE_KEY", "model": ""},
        }}), encoding="utf-8")
    (gw_cfg / "life.json").write_text(json.dumps(
        {"gateway_url": "http://127.0.0.1:9999/v1"}),
        encoding="utf-8")
    genv = {"HOME": str(home), "GATEWAY_KEY": secret,
            "MAGPIE_KEY": secret}
    face = SV.gateway_view(genv, config_dir=gw_cfg)
    blob = json.dumps(face, ensure_ascii=False)
    prov = {r["name"]: r for r in face["providers"]}
    check("endpoint 原文/host/密钥值不进投影",
          secret not in blob and "gw.example.invalid" not in blob
          and "user:" not in blob and str(gw_cfg) not in blob, blob)
    check("endpoint 只报形状摘要且 userinfo/query 明示",
          prov["gateway"]["endpoint"]["scheme"] == "https"
          and prov["gateway"]["endpoint"]["host_kind"] == "hostname"
          and prov["gateway"]["endpoint"]["port"] == 8443
          and prov["gateway"]["endpoint"]["has_userinfo"] is True
          and prov["gateway"]["endpoint"]["has_query"] is True
          and prov["gateway"]["endpoint"]["valid"] is False,
          str(prov["gateway"]["endpoint"]))
    check("密钥只报设置与否/来源/env 名",
          prov["gateway"]["credential"]["set"] is True
          and prov["gateway"]["credential"]["source"]
          == "process_env"
          and prov["gateway"]["credential"]["key_env"]
          == "GATEWAY_KEY", str(prov["gateway"]["credential"]))
    check("magpie direct/dynamic 与一致性",
          face["magpie"]["provider_declared"] is True
          and face["magpie"]["agent_declared"] is True
          and face["magpie"]["direct"] is True
          and face["magpie"]["dynamic"] is True
          and face["magpie"]["usable"] is True
          and face["magpie"]["consistent"] is True,
          str(face["magpie"]))
    check("life 不一致与 issue 计数明说",
          face["gateway"]["life_gateway_url"]["matches_provider"]
          is False
          and face["gateway"]["consistent"] is False
          and face["issue_counts"]["warn"] >= 1
          and face["agents"]["driver_count"] == 3,
          str(face["issue_counts"]))

    (gw_cfg / "providers.json").write_text("{broken",
                                           encoding="utf-8")
    face = SV.gateway_view(genv, config_dir=gw_cfg)
    check("providers 坏配置 error issue 不冒充空配置",
          face["config"]["providers"]["error"] is True
          and face["registry"]["source"] == "implicit_fallback"
          and face["issue_counts"]["error"] >= 1,
          str(face["config"]))

    with mock.patch.object(
            SD, "gateway_states",
            side_effect=OSError("boom")):
        face = SV.gateway_view(genv, config_dir=gw_cfg)
    check("读面异常计数 null 明说",
          face["provider_count"] is None
          and face["providers"] is None
          and face["issue_counts"] is None
          and "boom" in face["error"], str(face))

    print("[D] overview 第十四面 + hermetic config_dir")
    store = TopicStore(base / "topics")
    life = base / "life"
    life.mkdir()
    ov = SV.swarm_overview(
        store, life=life,
        a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={"HOME": str(home), "PATH": "",
                          "ORCA_CLI_COMMAND": "definitely-not-orca"},
        gateway_config_dir=gw_cfg)
    check("overview 十五面含 gateway 且依赖五项",
          set(ov) == {"gates", "tool_approvals", "panel",
                      "triggers", "a2a", "a2a_push", "guardrails",
                      "orca", "audit", "session", "dependencies",
                      "gateway", "doctor_history", "handoff", "topology", "meta", "schema_version"}
          and ov["dependencies"]["count"] == 5
          and ov["gateway"]["provider_count"] == 1,
          str(sorted(ov)))

print("[E] dashboard gateway/Hermes Node 渲染")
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
        "registry": {"source": "registry", "default": "gateway",
                     "egress": "gateway", "provider_count": 2},
        "provider_count": 2, "usable_count": 1,
        "not_usable_count": 1, "unknown_usable_count": 0,
        "providers": [
            {"name": "gateway", "role": "provider",
             "direct": False, "dynamic": False, "fallback": None,
             "endpoint": {"set": True, "valid": True,
                          "scheme": "http",
                          "host_kind": "loopback", "port": 3001,
                          "path_shape": "versioned"},
             "credential": {"required": True, "set": True,
                            "source": "process_env",
                            "key_env": "GATEWAY_KEY"},
             "route": {"endpoint_provider": "gateway",
                       "via": ["self"], "usable": True},
             "issues": []},
            {"name": "magpie <b>x</b>", "role": "provider",
             "direct": True, "dynamic": True, "fallback": None,
             "endpoint": {"set": True, "valid": True,
                          "scheme": "http",
                          "host_kind": "loopback", "port": 3425,
                          "path_shape": "versioned"},
             "credential": {"required": True, "set": False,
                            "source": "none",
                            "key_env": "MAGPIE_KEY"},
             "route": {"endpoint_provider": "magpie",
                       "via": ["self"], "usable": False},
             "issues": [{"code": "provider_credential_missing",
                         "level": "warn",
                         "message": "凭据未设置 <script>alert(1)</script>",
                         "remedy": "", "scope": "magpie"}]},
        ],
        "providers_truncated": False,
        "agents": {"driver_count": 3, "drivers": []},
        "gateway": {"provider_declared": True, "usable": True,
                    "consistent": True,
                    "life_gateway_url": {"matches_provider": True},
                    "gateway_url": {"matches_provider": None}},
        "magpie": {"provider_declared": True,
                   "agent_declared": True, "direct": True,
                   "dynamic": True, "usable": False,
                   "consistent": False},
        "issue_counts": {"error": 0, "warn": 1, "info": 2},
        "issues": [{"code": "provider_credential_missing",
                    "level": "warn",
                    "message": "magpie 凭据未设置",
                    "remedy": "", "scope": "magpie"}],
        "issues_truncated": False,
        "error": "", "source": "gateway 配置互核",
    }
    dep_fixture = {
        "count": 1, "available_count": 0, "missing_count": 1,
        "ready_count": 0, "not_ready_count": 1,
        "unknown_count": 0, "warning_count": 1,
        "by_status": {"unavailable": 1},
        "items": [{"name": "hermes_cli", "label": "Hermes CLI",
                   "available": False, "ready": False,
                   "status": "unavailable", "version": None,
                   "version_source": "unavailable",
                   "warning": "默认执行引擎 Hermes 缺失",
                   "note": "默认执行引擎 Hermes 缺失",
                   "details": {"engine": "hermes",
                               "command": "hermes",
                               "command_source": "default",
                               "detected_version": None,
                               "probe_enabled": False}}],
        "warnings": [{"code": "hermes_cli_missing",
                      "message": "Hermes 缺失"}],
        "error": "", "source": "doctor 依赖探活",
    }
    test_js = r"""
const assert = require("assert");
let html = swGateway(FIXTURE);
assert.ok(html.includes("Gateway / Magpie 配置"), "gateway 卡标题");
assert.ok(html.includes("只读配置互核不联网"), "不联网口径");
assert.ok(html.includes("http://loopback:3001/versioned"),
          "endpoint 形状摘要");
assert.ok(html.includes("凭据 已设置（GATEWAY_KEY）"),
          "密钥只报设置与否");
assert.ok(html.includes("magpie &lt;b&gt;x&lt;/b&gt;"),
          "provider 名转义");
assert.ok(!html.includes("<script>alert"), "不得注入 script");
assert.ok(html.includes("magpie 凭据未设置"), "issue 明说");
html = swGateway(null);
assert.ok(html.includes("gateway 配置状态未知"), "子面缺失明说");
assert.ok(!html.includes("<b>0</b>"), "缺失不写假 0");
html = swGateway({providers: null, error: "boom <b>x</b>",
                  source: "doctor"});
assert.ok(html.includes("gateway 配置面读不到"), "读不到明说");
assert.ok(html.includes("boom &lt;b&gt;x&lt;/b&gt;"), "error 转义");
html = swDependencies(DEP_FIXTURE);
assert.ok(html.includes("Hermes CLI"), "Hermes 行");
assert.ok(html.includes("引擎 hermes"), "Hermes 引擎明说");
assert.ok(html.includes("未装/不在 PATH"), "Hermes 缺失明说");
state.lang = "en";
html = swGateway(FIXTURE);
assert.ok(html.includes("Gateway / Magpie config"), "英文标题");
assert.ok(html.includes("read-only config check"), "英文口径");
console.log("swarm gateway 渲染回归通过");
"""
    test_js = (test_js
               .replace("DEP_FIXTURE",
                        json.dumps(dep_fixture, ensure_ascii=False))
               .replace("FIXTURE",
                        json.dumps(fixture, ensure_ascii=False)))
    with tempfile.TemporaryDirectory(prefix="swarm-gw-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（gateway/Hermes/缺失/转义/英文）",
          proc.returncode == 0
          and "swarm gateway 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
