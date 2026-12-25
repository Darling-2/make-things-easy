#!/usr/bin/env python3
"""控制台 overview 逐面耗时/错误隔离（第五十二批）回归。

钉住：十四面逐个计时进顶层 meta（elapsed_ms/ok/skipped/error、
total/slowest/failed_faces）；单面投影抛错只降级该面（ok=False
+ 脱敏 error、计数缺席不写假 0），其余面照常给数；未选主题
topology skipped 不冒充跑过；KeyboardInterrupt 不吞；dashboard
耗时条渲染失败面/未跑/meta 缺失未知，单卡渲染抛错只降级该卡。
Node 不可用时跳过渲染段并明说。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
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

print("[A] 接线：dashboard 耗时条/单卡隔离")
for anchor, label in [
    ("function swPerf(meta, schemaVersion)", "耗时条渲染函数"),
    ("function swSafe(key, fn, face)", "单卡渲染隔离函数"),
    ("swPerf(d && d.meta, d && d.schema_version)", "renderSwarm 渲染 meta"),
    ('swSafe("gates", swGates, d.gates)', "renderSwarm 逐卡隔离"),
    ("sw-failed", "失败面标红样式"),
]:
    check(label, text.count(anchor) >= 1, anchor)

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

FACES = ["gates", "tool_approvals", "panel", "triggers", "a2a",
         "a2a_push", "guardrails", "audit", "session",
         "dependencies", "gateway", "doctor_history", "handoff",
         "orca", "topology"]


def overview(td: str) -> dict:
    life = Path(td) / "life"
    life.mkdir(exist_ok=True)
    return SV.swarm_overview(
        TopicStore(Path(td) / "topics"), life=life,
        a2a_push_path=Path(td) / "push.jsonl",
        session_db_path=Path(td) / "no-session.db",
        dependencies_env={"ORCA_CLI_COMMAND": "definitely-not-orca"},
        gateway_config_dir=Path(td) / "config")


print("[B] 正常 overview：meta 逐面耗时齐全")
with tempfile.TemporaryDirectory(prefix="swarm-perf-") as td:
    ov = overview(td)
meta = ov["meta"]
check("schema_version + 十五面 + meta",
          sorted(ov) == sorted(["schema_version"] + FACES + ["meta"]),
      str(sorted(ov)))
check("meta faces 恰十五面", sorted(meta["faces"]) == sorted(FACES),
      str(sorted(meta["faces"])))
check("每面 elapsed_ms 为非负数",
      all(isinstance(meta["faces"][k]["elapsed_ms"], (int, float))
          and meta["faces"][k]["elapsed_ms"] >= 0 for k in FACES))
check("正常全 ok、无失败面",
      meta["failed_faces"] == [] and meta["ok_count"] == 15
      and meta["face_count"] == 15
      and all(meta["faces"][k]["ok"] for k in FACES))
check("total = 各面耗时和（串行口径）",
      abs(meta["total_elapsed_ms"]
          - sum(meta["faces"][k]["elapsed_ms"] for k in FACES)) < 0.01,
      str(meta["total_elapsed_ms"]))
check("slowest 是耗时最大面",
      meta["faces"][meta["slowest_face"]]["elapsed_ms"]
      == max(meta["faces"][k]["elapsed_ms"] for k in FACES
             if not meta["faces"][k]["skipped"]))
check("未选主题 topology skipped 且值 None",
      ov["topology"] is None
      and meta["faces"]["topology"]["skipped"] is True
      and meta["slowest_face"] != "topology")
check("meta source 明说串行实测非端到端",
      "串行" in meta["source"] and "非端到端" in meta["source"])

print("[C] 单面异常隔离：只降级该面，其余照常")
fake_secret = "sk-" + "x" * 24
orig_panel, orig_gateway = SV.panel_summary, SV.gateway_view


def _boom_panel(store, name=""):
    raise RuntimeError(f"panel broken {fake_secret}")


def _boom_gateway(env=None, *, config_dir=None):
    raise ValueError("gateway <b>broken</b>")


SV.panel_summary, SV.gateway_view = _boom_panel, _boom_gateway
try:
    with tempfile.TemporaryDirectory(prefix="swarm-perf-") as td:
        ov = overview(td)
finally:
    SV.panel_summary, SV.gateway_view = orig_panel, orig_gateway
meta = ov["meta"]
check("失败面清单按面序", meta["failed_faces"] == ["panel", "gateway"],
      str(meta["failed_faces"]))
check("ok_count 扣失败面", meta["ok_count"] == 13)
check("降级面 ok=False + error 带类型名",
      ov["panel"]["ok"] is False
      and ov["panel"]["error"].startswith("RuntimeError: panel broken")
      and ov["gateway"]["error"].startswith("ValueError:"))
check("异常文本脱敏（假密钥不进投影）",
      fake_secret not in json.dumps(ov, ensure_ascii=False))
check("降级面计数缺席不写假 0",
      "count" not in ov["panel"]
      and "provider_count" not in ov["gateway"])
check("meta error 与降级面一致",
      meta["faces"]["panel"]["error"] == ov["panel"]["error"]
      and meta["faces"]["panel"]["ok"] is False)
check("其余面照常给数（gates 真零/audit 真零）",
      ov["gates"]["count"] == 0 and ov["audit"]["count"] == 0
      and meta["faces"]["gates"]["ok"] is True)

print("[D] 慢面耗时实测 + 进程级信号不吞")
orig_panel = SV.panel_summary


def _slow_panel(store, name=""):
    time.sleep(0.2)
    return {"count": 0, "source": "slow"}


SV.panel_summary = _slow_panel
try:
    with tempfile.TemporaryDirectory(prefix="swarm-perf-") as td:
        ov = overview(td)
finally:
    SV.panel_summary = orig_panel
check("慢面 elapsed_ms 实测 >=150ms",
      ov["meta"]["faces"]["panel"]["elapsed_ms"] >= 150,
      str(ov["meta"]["faces"]["panel"]["elapsed_ms"]))
check("慢面数据照常透传", ov["panel"]["count"] == 0)


def _interrupt(store, name=""):
    raise KeyboardInterrupt


SV.panel_summary = _interrupt
try:
    with tempfile.TemporaryDirectory(prefix="swarm-perf-") as td:
        try:
            overview(td)
            raised = False
        except KeyboardInterrupt:
            raised = True
finally:
    SV.panel_summary = orig_panel
check("KeyboardInterrupt 上抛不吞", raised)

print("[E] dashboard 渲染（Node）：耗时条/失败面/单卡隔离")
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
    degraded = {"ok": False, "error": "RuntimeError: <b>boom</b>",
                "why": "RuntimeError: <b>boom</b>",
                "source": "swarm_overview 单面隔离"}
    fixture = {k: dict(degraded) for k in FACES}
    fixture["gates"] = {"count": 0, "overdue_count": 0, "items": [],
                        "source": "gate 账本"}
    fixture["topology"] = None
    fixture["meta"] = {
        "face_count": 14, "ok_count": 2,
        "failed_faces": ["panel", "gateway"],
        "total_elapsed_ms": 123.456, "slowest_face": "panel",
        "faces": {k: {"elapsed_ms": 1.5, "ok": k not in
                      ("panel", "gateway"),
                      "skipped": k == "topology",
                      "error": "RuntimeError: <b>boom</b>"
                      if k in ("panel", "gateway") else ""}
                  for k in FACES},
        "source": "swarm_overview 逐面计时（串行实测）"}
    test_js = r"""
const assert = require("assert");
const d = FIXTURE;
renderSwarm(d);
let html = els["#sw-body"].innerHTML;
assert.ok(html.includes("投影耗时与隔离"), "耗时条标题");
assert.ok(html.includes("123.5 ms"), "总耗时渲染");
assert.ok(html.includes("panel <b>1.5 ms</b> 失败"), "失败面 chip");
assert.ok(html.includes("sw-failed"), "失败面标红");
assert.ok(html.includes("topology <b>未跑</b>"), "未跑面不写 0ms");
assert.ok(html.includes("投影失败，该面计数未知（其余面照常）"),
          "失败面明说其余照常");
assert.ok(html.includes("&lt;b&gt;boom&lt;/b&gt;"), "error 转义");
assert.ok(!html.includes("<b>boom</b>"), "error 不注入");
assert.ok(html.includes("没有待裁决 gate（数过为零）"),
          "其余面照常渲染真零");
for (const t of ["工具审批", "Orca 编排查询", "Gateway / Magpie 配置",
                 "Unit 拓扑投影"])
  assert.ok(html.includes(t), "降级面卡片仍在: " + t);

// meta 缺失：写未知不冒充全快
const noMeta = JSON.parse(JSON.stringify(d));
delete noMeta.meta;
renderSwarm(noMeta);
html = els["#sw-body"].innerHTML;
assert.ok(html.includes("耗时数据缺失，各面快慢未知"), "meta 缺失明说");

// 单卡渲染抛错（panel recent 含 null 行）：只降级该卡
const badCard = JSON.parse(JSON.stringify(d));
badCard.panel = { count: 1, recent: [null], source: "panel" };
renderSwarm(badCard);
html = els["#sw-body"].innerHTML;
assert.ok(html.includes("这一面渲染失败，数据未知"), "单卡渲染隔离明说");
assert.ok(html.includes("没有待裁决 gate（数过为零）"),
          "单卡抛错其余面照常");
console.log("swarm console perf 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-perf-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8",
                              errors="replace")
    check("Node 渲染回归（耗时条/失败/未跑/meta 缺失/单卡隔离）",
          proc.returncode == 0
          and "swarm console perf 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
