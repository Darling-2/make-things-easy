#!/usr/bin/env python3
"""控制台 decision 投影 expired/轮转段数面（第四十一批）回归。

钉住：pending_gates 一次全量读派生 pending 清单（口径不变）+
gate_counts 全状态计数（词表外 unknown 明示）+ expired 墓碑清单
（新在前封顶明说、带过期理由）+ segments/archive_segments/
rotation 透传；账本不存在计数/段数真零，段读不出来计数全 null
+ error 明说不冒充空账本（tool_approvals 同账本同口径）；
dashboard gates 卡渲染 expired/轮转/读不到三态，缺失明说不写
假 0。真 gate 真轮转真读面，不启 HTTP、不调模型；Node 不可用
时只跑接线+数据层并明说跳过渲染段。
"""
from __future__ import annotations

import json
import os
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
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.flow import decision_gate as DG            # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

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
print("[A] 接线：gates 卡 expired/轮转/读不到渲染")
for anchor, label in [
    ("已过期 gate（轮转清理，阻塞已解除）", "expired 墓碑段标题"),
    ("expired 墓碑清单缺失，未知", "expired 清单缺失明说"),
    ("全状态计数缺失，未知", "gate_counts 缺失明说"),
    ("decision 账本读不到，待裁决/过期计数未知", "gates 读不到明说"),
    ("decision 账本读不到，待审批计数未知", "tool_approvals 读不到明说"),
    ("body += swLedgerRotation(f);", "gates 卡接轮转渲染"),
]:
    check(label, text.count(anchor) >= 1, anchor)

_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
         ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ENVS}
T0 = datetime(2026, 12, 23, 10, 0, 0)


def set_rot(**kw) -> None:
    for k in _ENVS:
        os.environ.pop(k, None)
    os.environ[ROT.MAX_BYTES_ENV] = "0"      # 只看行数维，确定性触发
    os.environ.update(kw)


try:
    with tempfile.TemporaryDirectory(prefix="swarm-decision-") as td:
        base = Path(td)

        print("[B] 空账本真零 + 全状态计数")
        set_rot()
        empty = SV.pending_gates(life=base / "life-empty", now=T0)
        check("无账本计数/段数真零（数过的结果）",
              empty["count"] == 0 and empty["items"] == []
              and empty["gate_count"] == 0
              and empty["gate_counts"] == {"pending": 0, "resolved": 0,
                                            "cancelled": 0, "expired": 0,
                                            "unknown": 0}
              and empty["expired_count"] == 0
              and empty["expired_items"] == []
              and empty["expired_truncated"] is False
              and empty["segments"] == 0
              and empty["archive_segments"] == 0
              and empty["error"] == "", str(empty))
        check("轮转配置透传（默认开/阈值/保留段）",
              empty["rotation"]["enabled"] is True
              and empty["rotation"]["max_lines"] == 10000
              and empty["rotation"]["keep_segments"] == 3
              and empty["rotation"]["segments"] == 0,
              str(empty["rotation"]))

        life = base / "life"
        life.mkdir()
        g1 = DG.create_gate("用哪个方案？", options=["x", "y"],
                            topic="t1", unit_id="a", life=life,
                            now=T0 - timedelta(hours=2))["gate"]["gate_id"]
        g2 = DG.create_gate("新问题", options=["继续", "暂停"],
                            topic="t1", unit_id="b", life=life,
                            now=T0 - timedelta(minutes=5))["gate"]["gate_id"]
        g3 = DG.create_gate("已裁决的问题", options=["a", "b"],
                            topic="t1", unit_id="c", life=life,
                            now=T0)["gate"]["gate_id"]
        DG.resolve_gate(g3, "a", life=life, now=T0)
        g4 = DG.create_gate("已取消的问题", options=["a", "b"],
                            topic="t1", unit_id="d", life=life,
                            now=T0)["gate"]["gate_id"]
        DG.cancel_gate(g4, reason="不再成立", life=life, now=T0)
        face = SV.pending_gates(life=life, now=T0)
        check("pending 口径不变（老的在前/等待时长）",
              face["count"] == 2
              and [i["gate_id"] for i in face["items"]] == [g1, g2]
              and face["items"][0]["wait_seconds"] == 7200, str(face))
        check("gate_counts 全状态真数",
              face["gate_count"] == 4
              and face["gate_counts"] == {"pending": 2, "resolved": 1,
                                           "cancelled": 1, "expired": 0,
                                           "unknown": 0},
              str(face["gate_counts"]))
        check("单段账本段数（1 段 0 归档）",
              face["segments"] == 1 and face["archive_segments"] == 0
              and face["rotation"]["segments"] == 1, str(face))

        print("[C] 词表外 status 计 unknown，不进 pending 清单")
        with (life / DG.GATES_FILE).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"gate_id": "gate-weird",
                                 "question": "怪状态？",
                                 "status": "weird"}) + "\n")
        face = SV.pending_gates(life=life, now=T0)
        check("unknown 明示且 pending 不变",
              face["gate_counts"]["unknown"] == 1
              and face["gate_count"] == 5 and face["count"] == 2,
              str(face["gate_counts"]))

        print("[D] 真轮转清理 → expired 墓碑面")
        life2 = base / "life2"
        life2.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "1", ROT.KEEP_SEGMENTS_ENV: "1"})
        ids = []
        for unit in ("a", "b", "c", "d"):
            ids.append(DG.create_gate(f"问题 {unit}", options=["a", "b"],
                                      topic="t1", unit_id=unit,
                                      life=life2, now=T0)["gate"]["gate_id"])
        face = SV.pending_gates(life=life2, now=T0)
        check("清理段 pending 过期计数（a/b 过期，c/d 仍 pending）",
              face["expired_count"] == 2 and face["count"] == 2
              and face["gate_counts"]["expired"] == 2
              and face["gate_counts"]["pending"] == 2,
              str(face["gate_counts"]))
        check("expired 清单新在前带过期理由",
              [i["gate_id"] for i in face["expired_items"]]
              == [ids[1], ids[0]]
              and "轮转清理过期" in face["expired_items"][0]["expired_note"]
              and face["expired_items"][0]["question"] == "问题 b"
              and face["expired_items"][0]["expired_at"],
              str(face["expired_items"]))
        check("段数透传（归档 1 + 现役 1，配置同口径）",
              face["segments"] == 2 and face["archive_segments"] == 1
              and face["rotation"]["max_lines"] == 1
              and face["rotation"]["keep_segments"] == 1, str(face))
        capped = SV.pending_gates(life=life2, now=T0, expired_limit=1)
        check("expired 封顶明说（计数全量、清单截断）",
              capped["expired_count"] == 2
              and len(capped["expired_items"]) == 1
              and capped["expired_truncated"] is True, str(capped))

        print("[E] 账本读不出来：计数 null + error，不冒充空账本")
        life3 = base / "life3"
        (life3 / DG.GATES_FILE).mkdir(parents=True)   # 段是目录，读不出
        bad = SV.pending_gates(life=life3, now=T0)
        check("gates 面全 null + error 原文",
              bad["count"] is None and bad["items"] is None
              and bad["overdue_count"] is None
              and bad["gate_count"] is None
              and bad["gate_counts"] is None
              and bad["expired_count"] is None
              and bad["expired_items"] is None
              and bad["segments"] is None
              and bad["archive_segments"] is None
              and bad["rotation"] is None and bad["error"], str(bad))
        bad_ta = SV.pending_tool_approvals(life=life3, now=T0)
        check("tool_approvals 同账本同口径",
              bad_ta["count"] is None and bad_ta["items"] is None
              and bad_ta["by_category"] is None and bad_ta["error"],
              str(bad_ta))
        store = TopicStore(base / "topics")
        ov = SV.swarm_overview(store, "", life=life3,
                               a2a_push_path=base / "no-push.jsonl",
                               trigger_ledger_path=base / "no-ledger.jsonl",
                               dependencies_env={
                                   "ORCA_CLI_COMMAND":
                                   "definitely-not-orca"})
        check("汇总入口读不到不抛、两面明说",
              ov["gates"]["count"] is None
              and ov["tool_approvals"]["count"] is None, str(ov["gates"]))
        ov2 = SV.swarm_overview(store, "", life=life2,
                                a2a_push_path=base / "no-push.jsonl",
                                trigger_ledger_path=base / "no-ledger.jsonl",
                                dependencies_env={
                                    "ORCA_CLI_COMMAND":
                                    "definitely-not-orca"})
        check("汇总入口带 expired/段数面",
              ov2["gates"]["expired_count"] == 2
              and ov2["gates"]["segments"] == 2, str(ov2["gates"]))

        print("[F] 只读纪律")
        before = sorted(str(p.relative_to(base))
                        for p in base.rglob("*"))
        SV.pending_gates(life=life2, now=T0)
        SV.pending_tool_approvals(life=life2, now=T0)
        after = sorted(str(p.relative_to(base)) for p in base.rglob("*"))
        check("投影不落新文件", before == after,
              str(set(after) - set(before)))

    print("[G] 真实渲染函数（Node）")
    node = shutil.which("node")
    if not node:
        print("  跳过：Node.js 不可用；渲染段未执行（接线+数据层已跑）")
    else:
        start = text.index("// ── Swarm 面（第二十六批）")
        end = text.index("let REFRESH_INFLIGHT", start)
        segment = text[start:end]
        harness = r"""
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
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
        rot = {"enabled": True, "max_lines": 1, "max_bytes": 0,
               "keep_segments": 1, "error": "", "segments": 2,
               "archive_segments": 1}
        normal = {
            "count": 1, "overdue_count": 0, "gate_count": 3,
            "gate_counts": {"pending": 1, "resolved": 0, "cancelled": 0,
                            "expired": 2, "unknown": 0},
            "expired_count": 2, "expired_truncated": True,
            "items": [{"kind": "question", "question": "继续吗？",
                       "topic": "t1", "unit_id": "d", "decider": "human",
                       "wait_seconds": 60, "overdue": False,
                       "options": [{"id": "a", "label": "继续"}]}],
            "expired_items": [{
                "kind": "blocker", "question": "问题 <b>?</b>",
                "topic": "t1", "unit_id": "b", "asked_by": "coord",
                "expired_at": "2026-12-23 10:00:00",
                "expired_note": "轮转清理过期：阻塞解除"}],
            "segments": 2, "archive_segments": 1, "rotation": rot,
            "error": "", "source": "decision 账本"}
        bad_face = {"count": None, "items": None, "overdue_count": None,
                    "gate_count": None, "gate_counts": None,
                    "expired_count": None, "expired_items": None,
                    "segments": None, "archive_segments": None,
                    "rotation": None,
                    "error": "IsADirectoryError: <denied>",
                    "source": "decision 账本"}
        missing = {"count": 0, "items": [], "overdue_count": 0,
                   "source": "decision 账本"}   # 旧形状：无新面键
        ta_bad = {"count": None, "items": None, "overdue_count": None,
                  "by_category": None, "by_tool": None,
                  "error": "IsADirectoryError: <denied>",
                  "source": "tool_approval 子集"}
        fixtures = {"NORMAL": normal, "BAD": bad_face,
                    "MISSING": missing, "TA_BAD": ta_bad}
        test_js = r"""
const assert = require("assert");
const F = FIXTURES;

// 正常：expired 计数/墓碑/封顶/轮转段数 + 转义
let html = swGates(F.NORMAL);
assert.ok(html.includes("已过期"), "expired 计数标签");
assert.ok(html.includes("已过期 gate（轮转清理，阻塞已解除）"), "墓碑段标题");
assert.ok(html.includes("问题 &lt;b&gt;?&lt;/b&gt;"), "问题须转义");
assert.ok(!html.includes("问题 <b>"), "不得注入原始 HTML");
assert.ok(html.includes("轮转清理过期：阻塞解除"), "过期理由明说");
assert.ok(html.includes("expired 清单已封顶"), "封顶明说");
assert.ok(html.includes("账本轮转 开"), "轮转开明说");
assert.ok(html.includes("段数 2（归档 1）"), "段数+归档数");
assert.ok(html.includes("expired <b>2</b>"), "gate_counts chips");

// 读不到：明说未知，不写没有待裁决/假 0，错误转义
html = swGates(F.BAD);
assert.ok(html.includes("decision 账本读不到"), "读不到明说");
assert.ok(html.includes("IsADirectoryError: &lt;denied&gt;"), "错误原文转义");
assert.ok(!html.includes("没有待裁决 gate（数过为零）"), "读不到不得冒充真零");
assert.ok(html.includes("轮转信息缺失"), "轮转缺失明说");
html = swToolApprovals(F.TA_BAD);
assert.ok(html.includes("待审批计数未知"), "tool_approvals 读不到明说");
assert.ok(!html.includes("没有待审批的工具调用（数过为零）"),
  "tool_approvals 读不到不得冒充真零");

// 旧形状缺新面：明说缺失，不写假 0；pending 真零照常
html = swGates(F.MISSING);
assert.ok(html.includes("没有待裁决 gate（数过为零）"), "pending 真零照常");
assert.ok(html.includes("全状态计数缺失，未知"), "gate_counts 缺失明说");
assert.ok(html.includes("expired 墓碑清单缺失，未知"), "expired 缺失明说");
assert.ok(html.includes("轮转信息缺失"), "轮转缺失明说");

// 英文口径抽查
state.lang = "en";
html = swGates(F.NORMAL);
assert.ok(html.includes("Expired gates (rotation cleanup"), "英文墓碑标题");
html = swGates(F.BAD);
assert.ok(html.includes("Decision ledger unreadable"), "英文读不到明说");
state.lang = "zh";
console.log("swarm console decision 渲染回归通过");
"""
        test_js = test_js.replace(
            "FIXTURES", json.dumps(fixtures, ensure_ascii=False))
        with tempfile.TemporaryDirectory(prefix="swarm-decision-js-") as td:
            script = Path(td) / "test.js"
            script.write_text(harness + segment + test_js,
                              encoding="utf-8")
            proc = subprocess.run([node, str(script)],
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
        check("Node 渲染回归（expired/轮转/读不到/缺失明说/转义）",
              proc.returncode == 0
              and "swarm console decision 渲染回归通过" in proc.stdout,
              (proc.stdout + proc.stderr)[-800:])
finally:
    for k, v in _ORIG.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
