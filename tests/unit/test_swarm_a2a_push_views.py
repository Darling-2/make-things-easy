#!/usr/bin/env python3
"""swarm 复用第十九批：A2A push 回调消费面。

钉住的语义：
  * 控制台投影 a2a_push_events：最近事件/按 task 分组/终态计数，
    只读；账本不存在 count 0 是事实，读不出来 error+null 不冒充
    空账本，坏行计数不静默，窗口截断与 by_task 封顶明说。
  * 终态按每 task 最新一条判：final 后续跑（非 final）不算终态，
    与轮询互斥提示同口径。
  * supervisor 提示巡检开关默认关（关时不读账本、零提示），开时
    只对 final task 产提示、seen 去重只提示一次，且纯留痕——
    函数不写任何文件、不改推进。
全程临时目录 + 真账本文件（record_push_event 真落账）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.gateways.external import a2a_push as PUSH  # noqa: E402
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
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


TMP = Path(tempfile.mkdtemp(prefix="stack-a2a-push-views-"))
LEDGER = TMP / "a2a-push-events.jsonl"
os.environ.pop(PUSH.HINTS_ENV, None)

print("[A] 空账本与读不出来")
empty = SV.a2a_push_events(path=LEDGER)
check("账本不存在 count 0、recent/by_task 空、latest_at null",
      empty["count"] == 0 and empty["recent"] == []
      and empty["by_task"] == {} and empty["latest_at"] is None
      and empty["ledger_exists"] is False
      and empty["terminal_counts"] == {}, str(empty))
broken = SV.a2a_push_events(path=TMP)          # 目录当账本：读不出来
check("账本读不出来 error 明说、count null 不冒充空",
      broken["count"] is None and broken["error"]
      and broken["recent"] is None, str(broken))

print("[B] 落账后投影：最近/分组/终态计数")
# task-1: working → completed(final)；task-2: failed(final)；
# task-3: completed(final) 后又 working（续跑，不算终态）；
# task-4: artifact-update 非 final。
for payload in (
        {"kind": "status-update", "taskId": "task-1", "contextId": "c1",
         "status": {"state": "working"}},
        {"kind": "status-update", "taskId": "task-1", "contextId": "c1",
         "final": True,
         "status": {"state": "completed",
                    "message": {"parts": [
                        {"kind": "text", "text": "查完了"}]}}},
        {"kind": "task", "id": "task-2", "contextId": "c2",
         "status": {"state": "failed"}},
        {"kind": "status-update", "taskId": "task-3", "final": True,
         "status": {"state": "completed"}},
        {"kind": "status-update", "taskId": "task-3",
         "status": {"state": "working"}},
        {"kind": "artifact-update", "taskId": "task-4",
         "artifact": {"artifactId": "art-1", "parts": [
             {"kind": "text", "text": "x" * 500}]}}):
    PUSH.record_push_event(payload, path=LEDGER)
# 坏行两条：非 JSON + 缺 task_id，计数不静默。
with open(LEDGER, "a", encoding="utf-8") as f:
    f.write("not json\n")
    f.write(json.dumps({"kind": "task", "state": "completed"}) + "\n")

view = SV.a2a_push_events(path=LEDGER, recent=3)
check("count 只数有效行、坏行单计数",
      view["count"] == 6 and view["bad_rows"] == 2
      and view["total_lines"] == 8 and view["truncated"] is False,
      str(view))
check("按 kind/state 计数",
      view["by_kind"] == {"status-update": 4, "task": 1,
                          "artifact-update": 1}
      and view["by_state"] == {"working": 2, "completed": 2,
                               "failed": 1}, str(view))
check("终态计数按 final 事件 state 分",
      view["terminal_counts"] == {"completed": 2, "failed": 1}
      and view["terminal_total"] == 3, str(view["terminal_counts"]))
check("终态 task 按最新一条判（续跑的 task-3 不算）",
      view["task_count"] == 4 and view["terminal_tasks"] == 2,
      str(view))
t1 = view["by_task"]["task-1"]
check("by_task 分组：事件数/final 数/最新状态/context",
      t1["events"] == 2 and t1["final_events"] == 1
      and t1["latest_state"] == "completed" and t1["terminal"] is True
      and t1["context_id"] == "c1"
      and t1["states"] == {"working": 1, "completed": 1}, str(t1))
check("by_task 最近活动在前",
      list(view["by_task"]) == ["task-4", "task-3", "task-2", "task-1"],
      str(list(view["by_task"])))
check("recent 尾部三条、文本只给预览截断",
      len(view["recent"]) == 3
      and view["recent"][-1]["task_id"] == "task-4"
      and view["recent"][-1]["text_chars"] == 500
      and len(view["recent"][-1]["text_preview"]) == 200,
      str(view["recent"]))
check("latest_at 是最后一条 received_at",
      view["latest_at"] == view["recent"][-1]["received_at"]
      and view["latest_at"], str(view["latest_at"]))

capped = SV.a2a_push_events(path=LEDGER, scan_limit=2, max_tasks=1)
check("窗口截断与 by_task 封顶明说、计数是窗口内的",
      capped["truncated"] is True and capped["count"] == 0
      and capped["bad_rows"] == 2, str(capped))
capped2 = SV.a2a_push_events(path=LEDGER, max_tasks=2)
check("by_task 封顶保留最近活动、task_count 仍是全量",
      capped2["by_task_truncated"] is True
      and list(capped2["by_task"]) == ["task-4", "task-3"]
      and capped2["task_count"] == 4, str(capped2))

print("[C] 轮询互斥提示纯逻辑")
hints = PUSH.poll_exclusion_hints(path=LEDGER)
check("只提示最新 final 的 task（task-1/task-2）",
      [h["task_id"] for h in hints] == ["task-1", "task-2"]
      and hints[0]["state"] == "completed"
      and hints[1]["state"] == "failed"
      and "不改推进" in hints[0]["hint"], str(hints))
check("开关默认关、真值才开",
      PUSH.hints_enabled({}) is False
      and PUSH.hints_enabled({PUSH.HINTS_ENV: "off"}) is False
      and PUSH.hints_enabled({PUSH.HINTS_ENV: "1"}) is True
      and PUSH.hints_enabled({PUSH.HINTS_ENV: " TRUE "}) is True)

print("[D] supervisor 巡检接线（只留痕）")
spec = importlib.util.spec_from_file_location(
    "supervisor_push_views", ROOT / "scripts" / "supervisor.py")
SUP = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SUP)
os.environ[PUSH.LEDGER_ENV] = str(LEDGER)
seen: set = set()
check("开关关时零提示（不读账本）",
      SUP._a2a_push_hints_once(seen) == [] and seen == set())
os.environ[PUSH.HINTS_ENV] = "1"
before = sorted(str(p.relative_to(TMP)) for p in TMP.rglob("*"))
fresh = SUP._a2a_push_hints_once(seen)
check("开关开时产两条提示",
      [h["task_id"] for h in fresh] == ["task-1", "task-2"], str(fresh))
check("seen 去重：同终态只提示一次",
      SUP._a2a_push_hints_once(seen) == [])
PUSH.record_push_event(
    {"kind": "status-update", "taskId": "task-4", "final": True,
     "status": {"state": "completed"}}, path=LEDGER)
fresh2 = SUP._a2a_push_hints_once(seen)
check("新终态只提示新增一条",
      [h["task_id"] for h in fresh2] == ["task-4"], str(fresh2))
after = sorted(str(p.relative_to(TMP)) for p in TMP.rglob("*"))
check("提示巡检不落新文件（纯留痕由调用方记日志）",
      before == after, str(set(after) - set(before)))
os.environ.pop(PUSH.HINTS_ENV, None)
os.environ.pop(PUSH.LEDGER_ENV, None)

print("[E] 汇总入口带 push 面且只读")
store = TopicStore(TMP / "topics")
store.create("t1", "goal", tag_for("human"))
before = sorted(str(p.relative_to(TMP)) for p in TMP.rglob("*"))
ov = SV.swarm_overview(store, "t1", life=TMP / "life",
                       a2a_push_path=LEDGER,
                       dependencies_env={
                           "ORCA_CLI_COMMAND": "definitely-not-orca"})
after = sorted(str(p.relative_to(TMP)) for p in TMP.rglob("*"))
check("汇总含 a2a_push 面、计数与直读一致",
      ov["a2a_push"]["count"] == 7
      and ov["a2a_push"]["terminal_tasks"] == 3, str(ov["a2a_push"]))
check("投影只读不落新文件", before == after,
      str(set(after) - set(before)))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
