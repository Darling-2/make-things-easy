#!/usr/bin/env python3
"""控制台 overview 并行投影（第五十三批）回归。

钉住：开关 AGENT_STACK_CONSOLE_PARALLEL 默认关=串行旧口径
（mode=serial/workers=1/timeout=None）；开时有界线程池真并发
（两慢面墙钟小于串行和）、单面超时截断降级明说（timed_out、
计数缺席不写假 0、其余面照常、overview 按时返回）、排队未
启动面取消明说、结果与 failed_faces 恒按面序与完成序无关、
异常隔离与 KeyboardInterrupt 上抛口径不变、配置写错回默认
并在 meta 明说、store 面各用独立 TopicStore 实例；dashboard
耗时条渲染并行模式/墙钟/超时截断/配置错误。Node 不可用时
跳过渲染段并明说。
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

print("[A] 接线：dashboard 并行口径渲染")
for anchor, label in [
    ('meta.mode === "parallel"', "并行模式判定"),
    ("整页墙钟", "墙钟渲染"),
    ("超时截断", "超时 chip 文案"),
    ("parallel_config_error", "配置错误渲染"),
]:
    check(label, text.count(anchor) >= 1, anchor)

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

FACES = ["gates", "tool_approvals", "panel", "triggers", "a2a",
         "a2a_push", "guardrails", "audit", "session",
         "dependencies", "gateway", "doctor_history", "handoff",
         "orca", "topology"]
BASE_ENV = {"ORCA_CLI_COMMAND": "definitely-not-orca"}


def overview(td: str, env: dict | None = None, **kw) -> dict:
    life = Path(td) / "life"
    life.mkdir(exist_ok=True)
    return SV.swarm_overview(
        TopicStore(Path(td) / "topics"), life=life,
        a2a_push_path=Path(td) / "push.jsonl",
        session_db_path=Path(td) / "no-session.db",
        dependencies_env={**BASE_ENV, **(env or {})},
        gateway_config_dir=Path(td) / "config", **kw)


print("[B] 默认串行：旧口径不变")
with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
    ov = overview(td)
meta = ov["meta"]
check("mode=serial/workers=1/timeout=None",
      meta["mode"] == "serial" and meta["workers"] == 1
      and meta["timeout_ms"] is None)
check("无超时面、配置无错",
      meta["timed_out_faces"] == []
      and meta["parallel_config_error"] == ""
      and all(meta["faces"][k]["timed_out"] is False for k in FACES))
check("wall 墙钟为非负数且不小于最慢面",
      meta["wall_elapsed_ms"] >= 0
      and meta["wall_elapsed_ms"]
      >= meta["faces"][meta["slowest_face"]]["elapsed_ms"] - 1)
check("串行 source 旧文案", "串行" in meta["source"])

print("[C] env 开并行：默认 workers/timeout，面序稳定")
with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
    ov = overview(td, {"AGENT_STACK_CONSOLE_PARALLEL": "on"})
meta = ov["meta"]
check("mode=parallel/workers=4/timeout=5000",
      meta["mode"] == "parallel" and meta["workers"] == 4
      and meta["timeout_ms"] == 5000)
check("结果键序=schema_version+面序+meta",
          list(ov) == ["schema_version"] + FACES + ["meta"],
      str(list(ov)))
check("faces 键序=面序", list(meta["faces"]) == FACES)
check("并行全 ok、topology skipped",
      meta["failed_faces"] == [] and meta["ok_count"] == 15
      and ov["topology"] is None
      and meta["faces"]["topology"]["skipped"] is True)
check("并行 source 明示 workers/超时",
      "并行" in meta["source"] and "workers=4" in meta["source"]
      and "5000" in meta["source"])

print("[D] 真并发：两慢面墙钟小于串行和")
orig_panel, orig_gateway = SV.panel_summary, SV.gateway_view


def _slow_panel(store, name=""):
    time.sleep(1.0)
    return {"count": 7, "source": "slow panel"}


def _slow_gateway(env=None, *, config_dir=None):
    time.sleep(1.0)
    return {"provider_count": 3, "source": "slow gateway"}


SV.panel_summary, SV.gateway_view = _slow_panel, _slow_gateway
try:
    with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
        started = time.perf_counter()
        ov = overview(td, parallel=True, parallel_workers=4)
        wall = time.perf_counter() - started
finally:
    SV.panel_summary, SV.gateway_view = orig_panel, orig_gateway
check("两 1.0s 慢面并行墙钟 <1.6s（串行须 >2.0s）",
      wall < 1.6, f"{wall:.3f}s")
check("慢面数据照常透传",
      ov["panel"]["count"] == 7 and ov["gateway"]["provider_count"] == 3)
check("各面耗时和 > 墙钟（分开报不混）",
      ov["meta"]["total_elapsed_ms"] > ov["meta"]["wall_elapsed_ms"] + 200,
      f"total={ov['meta']['total_elapsed_ms']} "
      f"wall={ov['meta']['wall_elapsed_ms']}")

print("[E] 单面超时截断：降级明说、按时返回、其余照常")


def _hang_panel(store, name=""):
    time.sleep(3.0)
    return {"count": 9, "source": "hang panel"}


SV.panel_summary = _hang_panel
try:
    with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
        started = time.perf_counter()
        ov = overview(td, parallel=True, parallel_workers=4,
                      parallel_timeout_ms=150)
        wall = time.perf_counter() - started
finally:
    SV.panel_summary = orig_panel
meta = ov["meta"]
check("overview 按时返回（<1.5s，不等 3s 慢面跑完）",
      wall < 1.5, f"{wall:.3f}s")
check("超时面进 failed 与 timed_out 清单",
      meta["failed_faces"] == ["panel"]
      and meta["timed_out_faces"] == ["panel"]
      and meta["faces"]["panel"]["timed_out"] is True
      and meta["faces"]["panel"]["ok"] is False)
check("降级面 error 明说超时截断与后台命运",
      ov["panel"]["ok"] is False
      and "TimeoutError" in ov["panel"]["error"]
      and "150" in ov["panel"]["error"]
      and "截断" in ov["panel"]["error"]
      and "后台" in ov["panel"]["error"])
check("超时面计数缺席不写假 0", "count" not in ov["panel"])
check("其余面照常给数（gates 真零）",
      ov["gates"]["count"] == 0 and meta["ok_count"] == 14)
check("超时面 elapsed 实测 >=100ms",
      meta["faces"]["panel"]["elapsed_ms"] >= 100,
      str(meta["faces"]["panel"]["elapsed_ms"]))

print("[F] 排队未启动面取消明说（workers=1）")
orig_gates = SV.pending_gates


def _slow_gates(*, life=None):
    time.sleep(2.0)
    return {"count": 0, "source": "slow gates"}


SV.pending_gates = _slow_gates
try:
    with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
        started = time.perf_counter()
        ov = overview(td, parallel=True, parallel_workers=1,
                      parallel_timeout_ms=150)
        wall = time.perf_counter() - started
finally:
    SV.pending_gates = orig_gates
meta = ov["meta"]
check("单 worker 堵死仍按时返回（<1.0s，不等 2s 面）",
      wall < 1.0, f"{wall:.3f}s")
check("排队面超时且明说未启动已取消",
      any("未启动已取消" in (ov[k].get("error") or "")
          for k in FACES if isinstance(ov[k], dict)),
      str(meta["timed_out_faces"]))
check("timed_out 清单恒按面序",
      meta["timed_out_faces"]
      == [k for k in FACES if k in meta["timed_out_faces"]])

print("[G] 异常隔离面序 + 进程级信号不吞（并行）")


def _boom_panel(store, name=""):
    time.sleep(0.2)  # 晚于 gateway 完成，验 failed 序与完成序无关
    raise RuntimeError("panel broken")


def _boom_gateway(env=None, *, config_dir=None):
    raise ValueError("gateway broken")


SV.panel_summary, SV.gateway_view = _boom_panel, _boom_gateway
try:
    with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
        ov = overview(td, parallel=True)
finally:
    SV.panel_summary, SV.gateway_view = orig_panel, orig_gateway
check("failed 清单按面序非完成序",
      ov["meta"]["failed_faces"] == ["panel", "gateway"],
      str(ov["meta"]["failed_faces"]))
check("并行异常面无超时标记",
      ov["meta"]["timed_out_faces"] == [])


def _interrupt(store, name=""):
    raise KeyboardInterrupt


SV.panel_summary = _interrupt
try:
    with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
        try:
            overview(td, parallel=True)
            raised = False
        except KeyboardInterrupt:
            raised = True
finally:
    SV.panel_summary = orig_panel
check("KeyboardInterrupt 并行上抛不吞", raised)

print("[H] 配置写错回默认明说；参数覆盖 env")
with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
    ov = overview(td, parallel=True, parallel_workers=99,
                  parallel_timeout_ms=5)
meta = ov["meta"]
check("workers/timeout 越界回默认 4/5000",
      meta["workers"] == 4 and meta["timeout_ms"] == 5000)
check("config_error 明说两处原值",
      "workers=99" in meta["parallel_config_error"]
      and "timeout_ms=5" in meta["parallel_config_error"],
      meta["parallel_config_error"])
with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
    ov = overview(td, {"AGENT_STACK_CONSOLE_PARALLEL": "on",
                       "AGENT_STACK_CONSOLE_PARALLEL_WORKERS": "abc",
                       "AGENT_STACK_CONSOLE_PARALLEL_TIMEOUT_MS": "250"})
meta = ov["meta"]
check("env workers 非数回默认、timeout 生效",
      meta["workers"] == 4 and meta["timeout_ms"] == 250
      and "abc" in meta["parallel_config_error"])
with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
    ov = overview(td, {"AGENT_STACK_CONSOLE_PARALLEL": "on"},
                  parallel=False)
check("参数 parallel=False 覆盖 env 开",
      ov["meta"]["mode"] == "serial")

print("[I] store 面独立实例（并行）/ 注入实例（串行）")
seen: dict = {}


def _capture_panel(store, name=""):
    seen["store"] = store
    return {"count": 0, "source": "capture"}


SV.panel_summary = _capture_panel
try:
    with tempfile.TemporaryDirectory(prefix="swarm-par-") as td:
        life = Path(td) / "life"
        life.mkdir()
        injected = TopicStore(Path(td) / "topics")
        SV.swarm_overview(
            injected, life=life,
            a2a_push_path=Path(td) / "push.jsonl",
            session_db_path=Path(td) / "no-session.db",
            dependencies_env=dict(BASE_ENV),
            gateway_config_dir=Path(td) / "config", parallel=True)
        par_store = seen["store"]
        SV.swarm_overview(
            injected, life=life,
            a2a_push_path=Path(td) / "push.jsonl",
            session_db_path=Path(td) / "no-session.db",
            dependencies_env=dict(BASE_ENV),
            gateway_config_dir=Path(td) / "config")
        ser_store = seen["store"]
finally:
    SV.panel_summary = orig_panel
check("并行 store 独立实例同 root",
      par_store is not injected and par_store.root == injected.root)
check("串行 store 用注入实例", ser_store is injected)

print("[J] dashboard 渲染（Node）：并行耗时条")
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
    degraded = {"ok": False, "error": "TimeoutError: panel 面投影超过 "
                "150 ms 已截断", "why": "TimeoutError",
                "source": "swarm_overview 并行投影"}
    fixture = {k: {"count": 0, "source": k} for k in FACES}
    fixture["panel"] = dict(degraded)
    fixture["gates"] = {"count": 0, "overdue_count": 0, "items": [],
                        "source": "gate 账本"}
    fixture["topology"] = None
    fixture["meta"] = {
        "face_count": 14, "ok_count": 13,
        "failed_faces": ["panel"], "timed_out_faces": ["panel"],
        "mode": "parallel", "workers": 4, "timeout_ms": 150,
        "parallel_config_error": "workers=99 超出 1..14，回默认 4",
        "total_elapsed_ms": 900.0, "wall_elapsed_ms": 160.0,
        "slowest_face": "panel",
        "faces": {k: {"elapsed_ms": 150.0 if k == "panel" else 1.0,
                      "ok": k != "panel",
                      "skipped": k == "topology",
                      "timed_out": k == "panel",
                      "error": degraded["error"] if k == "panel" else ""}
                  for k in FACES},
        "source": "swarm_overview 逐面计时（并行实测）"}
    test_js = r"""
const assert = require("assert");
renderSwarm(FIXTURE);
const html = els["#sw-body"].innerHTML;
assert.ok(html.includes("各面耗时和（并行）"), "并行耗时和标签");
assert.ok(html.includes("900.0 ms"), "各面耗时和渲染");
assert.ok(html.includes("整页墙钟"), "墙钟标签");
assert.ok(html.includes("160.0 ms"), "墙钟渲染");
assert.ok(html.includes("并行 workers"), "workers 标签");
assert.ok(html.includes("单面超时"), "单面超时标签");
assert.ok(html.includes("panel <b>150.0 ms</b> 超时截断"),
          "超时 chip 明说");
assert.ok(html.includes("并行配置写错，已回默认"), "配置错误明说");
assert.ok(html.includes("workers=99"), "配置错误原值");
assert.ok(html.includes("TimeoutError"), "超时 error 渲染");
console.log("swarm console parallel 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-par-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8",
                              errors="replace")
    check("Node 渲染回归（并行/墙钟/超时/配置错误）",
          proc.returncode == 0
          and "swarm console parallel 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
