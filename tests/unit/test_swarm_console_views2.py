#!/usr/bin/env python3
"""控制台 swarm 投影扩面（第十五批）只读数据层测试。

钉住：pending tool-approval gates 从全部 pending 里单列（工具/类别/
参数摘要/等待时长、非工具 gate 与已裁决不混入）、A2A 委派记录
汇总（started/completed/failed/config_error、成功率无终态写 null、
started 无终态差额单列）、guardrail 命中统计（转录 meta 三类命中、
分母 scanned、坏 meta 计数）、汇总入口七面齐全、只读不落副作用。
全程临时目录 + 真文件 IO，不启 HTTP、不调模型。
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.flow import decision_gate as DG            # noqa: E402
from agent_stack.store import transcripts as TR             # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for     # noqa: E402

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


tmp = tempfile.mkdtemp(prefix="swarm-views2-")
store = TopicStore(Path(tmp) / "topics")
life = Path(tmp) / "life"
life.mkdir()
store.create("t1", "goal", tag_for("human"))
now = datetime(2026, 12, 22, 12, 0, 0)

print("[A] pending tool-approval 单列")
DG.create_gate(
    "工具审批：shell（destructive）\n参数：rm -rf build",
    kind="permission", topic="t1", unit_id="a",
    asked_by="tool-approval:executor",
    dedupe_key="tool-approval:abc",
    external={"source": "tool_approval", "tool": "shell",
              "category": "destructive",
              "arguments_summary": "rm -rf build"},
    life=life, now=now - timedelta(minutes=30))
DG.create_gate(
    "工具审批：http_post（network）",
    kind="permission", topic="t1", unit_id="b",
    asked_by="tool-approval:researcher",
    external={"source": "tool_approval", "tool": "http_post",
              "category": "network", "arguments_summary": "POST /x"},
    life=life, now=now - timedelta(minutes=5))
# 普通 question gate 与 orca permission gate 不得混入单列。
DG.create_gate("用哪个方案？", options=["x", "y"], topic="t1",
               unit_id="a", asked_by="coordinator",
               life=life, now=now - timedelta(hours=1))
DG.create_gate("orca 权限", kind="permission", topic="t1", unit_id="a",
               asked_by="orca:worker",
               external={"source": "orca", "dispatch_id": "d1"},
               life=life, now=now - timedelta(minutes=10))
# 已裁决的 tool-approval 不算 pending。
done = DG.create_gate(
    "工具审批：shell（destructive）", kind="permission", topic="t1",
    unit_id="c", asked_by="tool-approval:executor",
    external={"source": "tool_approval", "tool": "shell",
              "category": "destructive", "arguments_summary": "ls"},
    life=life, now=now - timedelta(hours=2))
DG.resolve_gate(done["gate"]["gate_id"], "allow", by="human",
                life=life, now=now - timedelta(hours=1))

ta = SV.pending_tool_approvals(life=life, now=now)
check("只单列两条 pending 工具审批、老的在前",
      ta["count"] == 2 and ta["items"][0]["tool"] == "shell"
      and ta["items"][1]["tool"] == "http_post", str(ta))
check("工具/类别/参数摘要/role 齐全",
      ta["items"][0]["category"] == "destructive"
      and ta["items"][0]["arguments_summary"] == "rm -rf build"
      and ta["items"][0]["role"] == "executor"
      and ta["items"][0]["unit_id"] == "a")
check("等待时长真实秒数", ta["items"][0]["wait_seconds"] == 1800,
      str(ta["items"][0]["wait_seconds"]))
check("按类别/工具计数",
      ta["by_category"] == {"destructive": 1, "network": 1}
      and ta["by_tool"] == {"shell": 1, "http_post": 1})
check("全部 pending 仍含五类共四条（单列是子集不替代）",
      SV.pending_gates(life=life, now=now)["count"] == 4)
empty = SV.pending_tool_approvals(life=Path(tmp) / "life-empty", now=now)
check("无账本 count 0（数过的结果）",
      empty["count"] == 0 and empty["items"] == [])

print("[B] A2A 委派记录汇总")
check("无委派事件成功率 null 不写 0",
      SV.a2a_delegations(store, "t1")["success_rate"] is None
      and SV.a2a_delegations(store, "t1")["count"] == 0)
for ev in (
        {"event": "unit.a2a_delegate.started", "delegate": "remote-a",
         "unit_id": "a", "ts": "2026-12-22 10:00:00"},
        {"event": "unit.a2a_delegate.completed", "delegate": "remote-a",
         "card_name": "Remote A", "skill": "code", "task_id": "task-1",
         "state": "completed", "ok": True, "polls": 2,
         "text_chars": 1234, "ts": "2026-12-22 10:01:00"},
        {"event": "unit.a2a_delegate.started", "delegate": "remote-a",
         "unit_id": "b", "ts": "2026-12-22 10:02:00"},
        {"event": "unit.a2a_delegate.failed", "delegate": "remote-a",
         "card_name": "Remote A", "task_id": "task-2",
         "state": "failed", "ok": False, "error_kind": "remote_state",
         "why": "远端终态 failed", "on_failure": "fallback_local",
         "ts": "2026-12-22 10:03:00"},
        {"event": "unit.a2a_delegate.started", "delegate": "remote-b",
         "unit_id": "c", "ts": "2026-12-22 10:04:00"},
        {"event": "unit.a2a_delegate.config_error",
         "why": "配置坏", "ts": "2026-12-22 10:05:00"},
        {"event": "unit.other", "ts": "2026-12-22 10:06:00"}):
    store.append_event("t1", ev)
a2a = SV.a2a_delegations(store, "t1")
check("四类计数", (a2a["started"], a2a["completed"], a2a["failed"],
                   a2a["config_error"]) == (3, 1, 1, 1), str(a2a))
check("成功率按终态算", a2a["success_rate"] == 0.5)
check("started 无终态差额单列", a2a["in_flight_or_lost"] == 1)
check("按 delegate 分组",
      a2a["by_delegate"]["remote-a"] == {"started": 2, "completed": 1,
                                          "failed": 1}
      and a2a["by_delegate"]["remote-b"]["started"] == 1)
check("最近终态带 task/state/error_kind",
      a2a["recent"][-2]["task_id"] == "task-2"
      and a2a["recent"][-2]["error_kind"] == "remote_state"
      and a2a["recent"][-1]["phase"] == "config_error")

print("[C] guardrail 预筛命中统计")
check("无转录命中率 null、分母 0",
      SV.guardrail_summary(store, "t1")["hit_rate"] is None
      and SV.guardrail_summary(store, "t1")["scanned_entries"] == 0)
TR.record(store.root, "t1", "exec:a", role="executor", driver="cli",
          prompt="p", output="o",
          meta={"input_prescreen": ["ignore-previous-instructions"]})
TR.record(store.root, "t1", "exec:a", role="executor", driver="cli",
          prompt="p", output="o",
          meta={"guardrail_tripped": ["secret-leak: api_key shape"],
                "input_prescreen": ["ignore-previous-instructions",
                                    "system-prompt-exfil"]})
TR.record(store.root, "t1", "exec:b", role="checker", driver="api",
          prompt="p", output="o",
          meta={"session_items_guardrail":
                {"tripped": True, "markers": ["ignore-previous"]}})
TR.record(store.root, "t1", "exec:b", role="checker", driver="api",
          prompt="p", output="clean", meta={})
# 坏 meta 行：手写一行非 dict meta，计数不静默当干净。
bad_path = TR.transcript_path(store.root, "t1", "exec:bad")
bad_path.parent.mkdir(parents=True, exist_ok=True)
bad_path.write_text(json.dumps(
    {"at": "2026-12-22 11:00:00", "role": "executor", "meta": "oops"})
    + "\n", encoding="utf-8")
gr = SV.guardrail_summary(store, "t1")
check("三类命中计数", (gr["input_prescreen"], gr["output_tripwire"],
                       gr["replay_prescreen"]) == (2, 1, 1), str(gr))
check("分母 scanned 只算真条目、坏行单计数",
      gr["scanned_entries"] == 4 and gr["bad_rows"] == 1, str(gr))
check("命中率按分母算", gr["total_hits"] == 4
      and gr["hit_rate"] == 1.0)
check("按理由/角色计数",
      gr["by_reason"]["ignore-previous-instructions"] == 2
      and gr["by_role"] == {"executor": 3, "checker": 1}, str(gr))
check("最近命中带 kind/topic/key",
      gr["recent"][-1]["kind"] == "replay_prescreen"
      and gr["recent"][-1]["topic"] == "t1"
      and gr["recent"][-1]["key"] == "exec__b")

print("[D] 汇总入口与只读纪律")
before = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
ov = SV.swarm_overview(store, "t1", life=life,
                       a2a_push_path=Path(tmp) / "no-push.jsonl",
                       session_db_path=Path(tmp) / "no-session.db",
                       dependencies_env={
                           "ORCA_CLI_COMMAND": "definitely-not-orca"})
after = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
check("汇总十五面齐全",
      set(ov) == {"gates", "tool_approvals", "panel", "triggers",
                  "a2a", "a2a_push", "guardrails", "orca", "audit",
                  "session", "dependencies", "gateway", "doctor_history", "handoff", "topology", "meta", "schema_version"}
      and ov["a2a_push"]["count"] == 0
      and ov["tool_approvals"]["count"] == 2
      and ov["a2a"]["completed"] == 1
      and ov["guardrails"]["total_hits"] == 4, str(sorted(ov)))
check("只读不落新文件", before == after,
      str(set(after) - set(before)))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
