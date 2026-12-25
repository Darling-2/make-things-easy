#!/usr/bin/env python3
"""控制台 overview JSON 契约版本化（第五十四批）回归。

钉住：swarm_overview 顶层首键带整数 schema_version=1 且
validate_overview 自校验全过（串行/并行两口径、JSON 往返）、
同版本加法（未知新键/新面）不破校验、删面/面改类型/meta
坏形状/计数不自洽/不可序列化逐项被 validate_overview 抓
（负向证明闸真红）、无版本遗留形状默认报错而 allow_legacy
只查核心面、高于支持版本明确拒读、坏版本五形、
overview_schema_compatibility 四态、dashboard 耗时卡带
schema 口径（v1/遗留明说/高于支持版本明说）。Node 不可用
时跳过渲染段并明说。全程临时目录 + 注入 env，不碰真账本。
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

print("[A] 接线：dashboard schema 口径")
for anchor, label in [
    ("function swPerf(meta, schemaVersion)", "耗时卡收 schemaVersion"),
    ("swPerf(d && d.meta, d && d.schema_version)",
     "renderSwarm 传顶层 schema_version"),
    ("契约 schema", "耗时卡契约版本数"),
    ("版本化前遗留形状", "遗留形状明说"),
    ("高于本页支持的 v1", "高于支持版本明说"),
]:
    check(label, text.count(anchor) >= 1, anchor)

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

FACES = ["gates", "tool_approvals", "panel", "triggers", "a2a",
         "a2a_push", "guardrails", "audit", "session",
         "dependencies", "gateway", "doctor_history", "handoff",
         "orca", "topology"]


def overview(td: str, **kw) -> dict:
    life = Path(td) / "life"
    life.mkdir(exist_ok=True)
    return SV.swarm_overview(
        TopicStore(Path(td) / "topics"), life=life,
        a2a_push_path=Path(td) / "push.jsonl",
        session_db_path=Path(td) / "no-session.db",
        dependencies_env={"ORCA_CLI_COMMAND": "definitely-not-orca"},
        gateway_config_dir=Path(td) / "config", **kw)


print("[B] 真 overview：版本首键 + 自校验 + JSON 往返")
with tempfile.TemporaryDirectory(prefix="swarm-schema-") as td:
    ov = overview(td)
    ov_par = overview(td, parallel=True)
check("schema_version=1 且为顶层首键",
      ov["schema_version"] == 1
      and SV.OVERVIEW_SCHEMA_VERSION == 1
      and list(ov)[0] == "schema_version"
      and list(ov) == ["schema_version"] + FACES + ["meta"],
      str(list(ov)))
check("真 overview 自校验全过", SV.validate_overview(ov) == [],
      str(SV.validate_overview(ov)))
check("并行 overview 自校验全过",
      ov_par["meta"]["mode"] == "parallel"
      and SV.validate_overview(ov_par) == [],
      str(SV.validate_overview(ov_par)))
roundtrip = json.loads(json.dumps(ov, ensure_ascii=False))
check("JSON 往返后仍过校验",
      SV.validate_overview(roundtrip) == []
      and roundtrip["schema_version"] == 1)
compat = SV.overview_schema_compatibility(ov)
check("compatibility=current",
      compat["status"] == "current"
      and compat["schema_version"] == 1
      and compat["supported_schema_version"] == 1, str(compat))

print("[C] 同版本加法：未知新键/新面不破校验")
added = copy.deepcopy(ov)
added["future_face"] = {"count": 3}
added["meta"]["future_key"] = "x"
added["meta"]["faces"]["future_face"] = {
    "elapsed_ms": 0.5, "ok": True, "skipped": False,
    "timed_out": False, "error": ""}
added["meta"]["face_count"] = 16
added["meta"]["ok_count"] = 16
check("加新面/新键仍过校验（消费方忽略未知键）",
      SV.validate_overview(added) == [],
      str(SV.validate_overview(added)))

print("[D] 负向：契约破坏逐项被抓")


def broken(name, mutate, needle):
    bad = copy.deepcopy(ov)
    mutate(bad)
    errors = SV.validate_overview(bad)
    check(name, any(needle in e for e in errors), str(errors))


broken("删面被抓", lambda b: b.pop("gateway"), "gateway 面缺失")
broken("面改类型被抓", lambda b: b.update(gates=[]),
       "gates 面不是 dict")
broken("topology 改类型被抓", lambda b: b.update(topology="x"),
       "topology 面不是 dict 或 null")
broken("meta 缺失被抓", lambda b: b.pop("meta"), "meta 缺失")
broken("meta.mode 坏被抓",
       lambda b: b["meta"].update(mode="turbo"), "meta.mode 非法")
broken("meta.timeout_ms 坏被抓",
       lambda b: b["meta"].update(timeout_ms=-5),
       "meta.timeout_ms 非法")
broken("face_count 不自洽被抓",
       lambda b: b["meta"].update(face_count=99), "不一致")
broken("ok_count 不自洽被抓",
       lambda b: b["meta"].update(ok_count=0), "ok_count")
broken("failed_faces 含未知面被抓",
       lambda b: b["meta"].update(failed_faces=["nope"],
                                  ok_count=13),
       "meta.faces 没有的面")
broken("slowest_face 未知被抓",
       lambda b: b["meta"].update(slowest_face="nope"),
       "slowest_face")
broken("elapsed_ms 负数被抓",
       lambda b: b["meta"]["faces"]["gates"].update(elapsed_ms=-1),
       "elapsed_ms")
broken("elapsed_ms bool 被抓",
       lambda b: b["meta"]["faces"]["gates"].update(elapsed_ms=True),
       "elapsed_ms")
broken("elapsed_ms NaN 被抓",
       lambda b: b["meta"]["faces"]["gates"].update(
           elapsed_ms=float("nan")), "elapsed_ms")
broken("面 ok 非 bool 被抓",
       lambda b: b["meta"]["faces"]["gates"].update(ok="yes"),
       "ok 不是 bool")
broken("不可序列化被抓",
       lambda b: b["gates"].update(raw=object()), "JSON 不可序列化")
check("非 dict 被抓",
      SV.validate_overview([1, 2]) != []
      and SV.overview_schema_compatibility("x")["status"]
      == "invalid")

print("[E] 遗留形状：默认报错，allow_legacy 只查核心面")
legacy = {k: copy.deepcopy(ov[k]) for k in
          ("gates", "panel", "triggers", "orca", "topology")}
check("遗留形状严格校验报错（缺版本）",
      any("缺 schema_version" in e
          for e in SV.validate_overview(legacy)),
      str(SV.validate_overview(legacy)))
check("遗留形状 allow_legacy 过（新面/meta 缺席不冒充）",
      SV.validate_overview(legacy, allow_legacy=True) == [],
      str(SV.validate_overview(legacy, allow_legacy=True)))
compat = SV.overview_schema_compatibility(legacy)
check("compatibility=legacy_unversioned",
      compat["status"] == "legacy_unversioned"
      and compat["schema_version"] is None, str(compat))
legacy_bad_meta = copy.deepcopy(legacy)
legacy_bad_meta["meta"] = {"mode": "turbo"}
check("遗留形状带坏 meta 仍被抓（有则查形状）",
      SV.validate_overview(legacy_bad_meta,
                           allow_legacy=True) != [])
check("核心面不全的无版本形状判 invalid",
      SV.overview_schema_compatibility(
          {"gates": {}})["status"] == "invalid")

print("[F] 新版与坏版本：明确拒读不硬读")
newer = copy.deepcopy(ov)
newer["schema_version"] = SV.OVERVIEW_SCHEMA_VERSION + 1
check("高于支持版本校验报错",
      any("高于本模块支持" in e
          for e in SV.validate_overview(newer)),
      str(SV.validate_overview(newer)))
compat = SV.overview_schema_compatibility(newer)
check("compatibility=newer",
      compat["status"] == "newer"
      and compat["schema_version"] == 2, str(compat))
for bad_version in (True, "1", 0, -1, 1.5):
    bad = copy.deepcopy(ov)
    bad["schema_version"] = bad_version
    check(f"坏版本 {bad_version!r} 被抓且判 invalid",
          SV.validate_overview(bad) != []
          and SV.overview_schema_compatibility(bad)["status"]
          == "invalid")

print("[G] dashboard 渲染（Node）：schema v1/遗留/新版明说")
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线断言已跑）")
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
const api = async () => null;
"""
    degraded = {"ok": False, "error": "x", "why": "x",
                "source": "swarm_overview 单面隔离"}
    fixture = {k: dict(degraded) for k in FACES}
    fixture["topology"] = None
    fixture["schema_version"] = 1
    fixture["meta"] = {
        "face_count": 14, "ok_count": 14, "failed_faces": [],
        "total_elapsed_ms": 10.0, "slowest_face": "gates",
        "faces": {k: {"elapsed_ms": 0.5, "ok": True,
                      "skipped": k == "topology", "error": ""}
                  for k in FACES},
        "source": "swarm_overview 逐面计时（串行实测）"}
    test_js = r"""
const assert = require("assert");
const d = FIXTURE;
renderSwarm(d);
let html = els["#sw-body"].innerHTML;
assert.ok(html.includes("契约 schema"), "契约版本标签");
assert.ok(html.includes("<b>v1</b>"), "schema v1 渲染");
assert.ok(!html.includes("遗留形状"), "v1 不报遗留");
assert.ok(!html.includes("高于本页支持"), "v1 不报新版");

// 遗留形状：无 schema_version 明说，不冒充当前契约
const legacy = JSON.parse(JSON.stringify(d));
delete legacy.schema_version;
renderSwarm(legacy);
html = els["#sw-body"].innerHTML;
assert.ok(html.includes("版本化前遗留形状"), "遗留明说");
assert.ok(html.includes("不是当前契约"), "遗留不冒充当前契约");

// 高于支持版本：明说明说不硬读
const newer = JSON.parse(JSON.stringify(d));
newer.schema_version = 99;
renderSwarm(newer);
html = els["#sw-body"].innerHTML;
assert.ok(html.includes("schema_version=99"), "新版版本号明说");
assert.ok(html.includes("高于本页支持的 v1"), "新版明说先升级");
assert.ok(html.includes("<b>v99</b>"), "新版版本数照报不藏");

// 英文口径
state.lang = "en";
renderSwarm(legacy);
html = els["#sw-body"].innerHTML;
assert.ok(html.includes("pre-versioning legacy shape"), "英文遗留明说");
console.log("swarm console schema 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-schema-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8",
                              errors="replace")
    check("Node 渲染回归（schema v1/遗留/新版/英文）",
          proc.returncode == 0
          and "swarm console schema 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
