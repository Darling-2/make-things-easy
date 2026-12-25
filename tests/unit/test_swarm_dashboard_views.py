#!/usr/bin/env python3
"""dashboard swarm 十四面渲染（console.html #p-swarm）回归。

钉住：导航/tab/section/命令面板/setTab/定时刷新接线齐全；真实渲染
函数在 Node 中执行——null/缺失写「未知」不写假 0、Orca disabled/
unavailable 明说、push 账本读不到明说、真零照常显示 0、用户文本
转义不注入。数据形状与 apps/swarm_views.swarm_overview 十四面键对齐。
不依赖浏览器/npm；Node 不可用时只跑接线断言并明说跳过渲染段。
"""
from __future__ import annotations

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

print("[A] 接线：导航/tab/section/面板/刷新")
for anchor, label in [
    ('data-tab="swarm"', "侧栏导航项"),
    ('id="p-swarm"', "页面 section"),
    ('id="sw-body"', "渲染容器"),
    ('id="sw-topic"', "拓扑主题选择"),
    ('swarm: "Swarm 面"', "TAB_CN 登记（setTab 闸/深链白名单）"),
    ('["swarm", "Swarm 面"', "命令面板页面表"),
    ('if (tab === "swarm") loadSwarm();', "setTab 触发加载"),
    ('state.tab === "swarm" && Date.now() - state.swarmAt >= 15000',
     "定时刷新（15 秒节律）"),
    ('"/api/console/swarm"', "数据路由"),
]:
    check(label, text.count(anchor) >= 1, anchor)

print("[B] 数据形状：overview 十四面键与渲染消费对齐")
from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

with tempfile.TemporaryDirectory(prefix="swarm-dash-") as td:
    store = TopicStore(Path(td) / "topics")
    life = Path(td) / "life"
    life.mkdir()
    overview = SV.swarm_overview(store, life=life,
                                 a2a_push_path=Path(td) / "push.jsonl",
                                 session_db_path=Path(td) / "no-session.db",
                                 dependencies_env={
                                     "ORCA_CLI_COMMAND":
                                     "definitely-not-orca"})
check("overview 恰 schema_version+十五面+meta",
      sorted(overview) == sorted([
          "schema_version",
          "gates", "tool_approvals", "panel", "triggers", "a2a",
          "a2a_push", "guardrails", "orca", "audit", "session",
          "dependencies", "gateway", "doctor_history", "handoff", "topology", "meta"]),
      str(sorted(overview)))
check("未选主题 topology 为 None（渲染写未知）",
      overview["topology"] is None)
check("Orca 默认 disabled 且 count 为 None（不写假 0）",
      overview["orca"]["status"] == "disabled"
      and overview["orca"]["count"] is None)

print("[C] 真实渲染函数（Node）")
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
let apiImpl = async () => null;
const api = (path) => apiImpl(path);
"""
    fixture_empty = {
        "gates": {"count": 0, "overdue_count": 0, "items": [],
                  "source": "gate 账本"},
        "tool_approvals": {"count": 1, "overdue_count": 0,
                           "by_category": {"write": 1},
                           "by_tool": {"shell": 1},
                           "items": [{"gate_id": "g1", "tool": "shell",
                                      "category": "write",
                                      "arguments_summary": "rm <b>x</b>",
                                      "role": "executor", "topic": "t1",
                                      "unit_id": "u1", "decider": "human",
                                      "wait_seconds": None,
                                      "overdue": False}],
                           "source": "tool_approval 子集"},
        "panel": {"count": 0, "bad_rows": 0, "avg_disagreement": None,
                  "max_disagreement": None, "unanimous": 0, "recent": [],
                  "source": "panel 字段"},
        "triggers": {"sources": None, "error": "config broken",
                     "recent_dispatched": [], "dispatched_total": 0,
                     "source": "triggers.json"},
        "a2a": {"started": 0, "completed": 0, "failed": 0,
                "config_error": 0, "count": 0, "success_rate": None,
                "in_flight_or_lost": 0, "by_delegate": {}, "recent": [],
                "source": "a2a 事件"},
        "a2a_push": {"count": None, "error": "PermissionError: denied",
                     "recent": None, "by_task": None, "source": "push 账本"},
        "guardrails": {"scanned_entries": 0, "bad_rows": 0,
                       "input_prescreen": 0, "output_tripwire": 0,
                       "replay_prescreen": 0, "total_hits": 0,
                       "hit_rate": None, "by_reason": {}, "by_role": {},
                       "recent": [], "source": "转录 meta"},
        "orca": {"enabled": False, "available": False,
                 "status": "disabled", "count": None, "by_status": None,
                 "tasks": None, "workers": None, "error": "",
                 "why": "开关 AGENT_STACK_ORCA_CONSOLE_QUERY 未开",
                 "source": "orca 查询"},
        "audit": {"count": 0, "total_lines": 0, "bad_rows": 0,
                  "ledger_exists": False, "action_counts": {},
                  "result_counts": {}, "unknown_actions": {},
                  "unknown_results": {}, "recent": [],
                  "segments": 0, "archive_segments": 0,
                  "rotation": {"enabled": True, "max_lines": 10000,
                               "max_bytes": 8388608,
                               "keep_segments": 3, "error": "",
                               "segments": 0, "archive_segments": 0},
                  "error": "", "source": "审计账本"},
        "session": {"exists": False, "sessions": 0, "total_items": 0,
                    "db_file_bytes": 0, "total_payload_bytes": 0,
                    "evicted_sessions_total": 0,
                    "evicted_items_total": 0,
                    "trimmed_items_total": 0,
                    "trimmed_payload_bytes_total": 0,
                    "counters_since": None, "meta_table_exists": False,
                    "bad_shape_rows": 0,
                    "default_caps": {"max_items": 500,
                                     "max_bytes": 8388608,
                                     "max_sessions": 1000},
                    "error": "", "source": "session_items 库"},
        "dependencies": {"count": 4, "available_count": 0,
                         "missing_count": 4, "ready_count": 1,
                         "not_ready_count": 3, "unknown_count": 0,
                         "warning_count": 0,
                         "by_status": {"unavailable": 1, "missing": 2,
                                       "chars": 1},
                         "items": [], "warnings": [], "error": "",
                         "source": "swarm_doctor 依赖探活"},
        "gateway": {"registry": {"source": "registry",
                                 "default": "gateway",
                                 "egress": None,
                                 "provider_count": 0},
                    "provider_count": 0, "usable_count": 0,
                    "not_usable_count": 0,
                    "unknown_usable_count": 0,
                    "providers": [], "providers_truncated": False,
                    "agents": {"driver_count": 0, "drivers": []},
                    "gateway": {"provider_declared": False,
                                "usable": False,
                                "consistent": False},
                    "magpie": {"provider_declared": False,
                               "agent_declared": False,
                               "usable": None,
                               "consistent": None},
                    "issue_counts": {"error": 0, "warn": 0,
                                     "info": 0},
                    "issues": [], "issues_truncated": False,
                    "error": "", "source": "gateway 配置互核"},
        "doctor_history": {"configured": False, "count": None,
                           "latest": None, "trend": "unknown",
                           "trend_note": "未配置存档目录，趋势未知",
                           "warnings_delta": None,
                           "unreadable_count": None,
                           "level_counts": {"ok": None, "warn": None,
                                            "error": None},
                           "recent": [], "recent_truncated": False,
                           "keep": 20, "keep_source": "default",
                           "keep_error": "", "error": "",
                           "note": "doctor 历史存档未配置（opt-in）",
                           "source": "swarm_doctor 历史存档目录"},
        "topology": None,
    }
    fixture_full = json.loads(json.dumps(fixture_empty))
    fixture_full["orca"] = {
        "enabled": True, "available": True, "status": "ok", "count": 2,
        "by_status": {"pending": 1, "dispatched": 1},
        "tasks": [{"task_id": "task-1", "status": "dispatched",
                   "title": "修 <script>alert(1)</script>", "run_id": "r1",
                   "depends_on": [], "note": ""}],
        "tasks_truncated": True,
        "workers": {"dispatched_tasks": 1, "probed": 1,
                    "with_dispatch": 0, "errors": 1, "truncated": False,
                    "by_status": {}, "by_agent": {},
                    "items": [{"task_id": "task-1", "dispatch_id": None,
                               "status": None, "agent": None,
                               "error": "dispatch not found"}]},
        "error": "", "why": "", "source": "orca 查询"}
    fixture_full["topology"] = {
        "ok": True, "name": "t1", "projection": None,
        "projection_why": "根不唯一", "unit_count": 3,
        "phases": {"EXECUTING": 3}, "edges": [{"src": "a", "dst": "b"}],
        "nodes": [{"unit_id": "root", "parent_id": "",
                   "phase": "EXECUTING", "execution_mode": "standard",
                   "control_state": "running", "depends_on": []}],
        "source": "quad 记录"}
    test_js = r"""
const assert = require("assert");
const empty = FIXTURE_EMPTY;
renderSwarm(empty);
let html = els["#sw-body"].innerHTML;
// 十四面标题齐全
for (const t of ["工具审批", "待裁决 gate", "Orca 编排查询", "A2A push 回调",
                 "A2A 远端委派", "Checker 面板分歧", "触发源",
                 "Guardrail 命中", "审计账本", "Session 历史库", "依赖与版本",
                 "Gateway / Magpie 配置", "Doctor 历史存档",
                 "Unit 拓扑投影"])
  assert.ok(html.includes(t), "缺面: " + t);
// null/缺失明说，不写假 0
assert.ok(html.includes("查询开关未开"), "orca disabled 须明说");
assert.ok(html.includes("task 数未知，不写 0"), "orca disabled 计数未知");
assert.ok(html.includes("回调账本读不到，计数未知"), "push 读不到须明说");
assert.ok(html.includes("触发源配置读不到，清单未知"), "triggers 坏配置须明说");
assert.ok(html.includes("未选主题，拓扑未知"), "topology 未选须明说");
assert.ok(html.includes("等待时长未知"), "wait null 写未知");
assert.ok(html.includes("无样本"), "均值/成功率/命中率无样本不写 0");
// 真零照常显示
assert.ok(html.includes("没有待裁决 gate（数过为零）"), "gate 真零明说");
assert.ok(html.includes("<b>0</b>"), "真零计数照常渲染");
// 用户文本转义
assert.ok(html.includes("rm &lt;b&gt;x&lt;/b&gt;"), "参数摘要须转义");
assert.ok(!html.includes("rm <b>x</b>"), "不得注入原始 HTML");

const full = FIXTURE_FULL;
renderSwarm(full);
html = els["#sw-body"].innerHTML;
assert.ok(html.includes("修 &lt;script&gt;"), "orca task 标题须转义");
assert.ok(!html.includes("<script>alert"), "不得注入 script");
assert.ok(html.includes("dispatch 读不到"), "worker 行内 error 明说");
assert.ok(html.includes("task 清单已封顶"), "封顶明说");
assert.ok(html.includes("流语法投影画不出"), "投影失败降级明说");
assert.ok(html.includes("根不唯一"), "投影失败原因透传");

// loadSwarm：读取失败不冒充空数据；成功后渲染并记时间
(async () => {
  apiImpl = async () => null;
  state.swarm = null;
  await loadSwarm();
  assert.ok(els["#sw-body"].innerHTML.includes("读取失败；不是没有数据"),
            "首读失败明说");
  apiImpl = async () => empty;
  await loadSwarm();
  assert.ok(state.swarm === empty && state.swarmAt > 0, "成功记快照与时间");
  assert.ok(els["#sw-body"].innerHTML.includes("工具审批"), "成功后渲染十四面");
  // 已有快照时再失败：保留旧画面，只在 meta 明说
  apiImpl = async () => { throw new Error("down"); };
  await loadSwarm();
  assert.ok(els["#sw-body"].innerHTML.includes("工具审批"), "失败保留旧快照画面");
  assert.ok(els["#sw-meta"].textContent.includes("读取失败"), "meta 明说失败");
  console.log("swarm dashboard 渲染回归通过");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    test_js = (test_js
               .replace("FIXTURE_EMPTY", json.dumps(fixture_empty,
                                                    ensure_ascii=False))
               .replace("FIXTURE_FULL", json.dumps(fixture_full,
                                                   ensure_ascii=False)))
    with tempfile.TemporaryDirectory(prefix="swarm-dash-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    check("Node 渲染回归（十四面/null 明说/真零/转义/失败保留）",
          proc.returncode == 0
          and "swarm dashboard 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
