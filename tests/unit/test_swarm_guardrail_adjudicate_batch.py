#!/usr/bin/env python3
"""guardrail 裁决批量面（第六十九批）回归。

钉住：同理由精确/子串匹配、dry-run 预览零落账、整批单锁
追加共享 batch_id 审计、已裁决默认跳过不静默改判（同裁决/
别裁决分开计数）、include_adjudicated 才改判且 previous
留痕、超 limit/无可标记整批拒绝零落账、坏参数拒绝、CLI
batch 与退出码、控制台账本合并批量裁决误报率真数。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "guardrail-adjudicate.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import guardrail_adjudication as GA   # noqa: E402
from agent_stack.apps import swarm_views as SV                # noqa: E402
from agent_stack.store import transcripts as TR               # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for       # noqa: E402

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


tmp = tempfile.mkdtemp(prefix="swarm-guardrail-batch-")
store = TopicStore(Path(tmp) / "topics")
store.create("t1", "goal", tag_for("human"))


def record(key, meta, at=""):
    TR.record(store.root, "t1", key, role="executor", driver="cli",
              prompt="p", output="o", meta=meta)


print("[A] 接线锚点")
check("批量 API 在", callable(GA.plan_batch)
      and callable(GA.adjudicate_batch) and callable(GA.reasons_of))
check("CLI batch 子命令在",
      "batch" in CLI.read_text(encoding="utf-8"))

print("[B] 同理由匹配与 dry-run 预览")
record("exec:a", {"input_prescreen": ["prompt-injection: quote"]})  # 0
record("exec:a", {"input_prescreen": ["prompt-injection: quote"],
                  "guardrail_tripped": ["secret-leak: y"]})          # 1
record("exec:b", {"input_prescreen": ["prompt-injection: other"]})  # b0
record("exec:b", {})                                                 # b1 干净
record("exec:b", {"session_items_guardrail":
                  {"tripped": True, "markers": 2}})                  # b2
plan = GA.plan_batch(store.root, "t1",
                     reason="prompt-injection: quote",
                     verdict="误报", actor="op-1")
check("精确匹配两条、双命中只标匹配 kind",
      plan["matched_targets"] == 2 and plan["mark_targets"] == 2
      and plan["targets"][1]["mark_kinds"] == ["input_prescreen"]
      and plan["truncated"] is False, str(plan))
check("dry-run 零落账（账本未建）",
      not GA.ledger_path(store.root, "t1").exists())
plan_c = GA.plan_batch(store.root, "t1", reason="prompt-injection:",
                       verdict="fp", actor="op", match="contains")
check("子串匹配四条（含 other 与回放合成标签）",
      plan_c["matched_targets"] == 4)
plan_r = GA.plan_batch(store.root, "t1",
                       reason="prompt-injection: markers=2",
                       verdict="confirmed", actor="op")
check("回放合成标签可匹配",
      plan_r["matched_targets"] == 1
      and plan_r["targets"][0]["matched_kinds"] == ["replay_prescreen"])
check("list_hits 带理由标签",
      GA.list_hits(store.root, "t1")[0]["reasons"] ==
      {"input_prescreen": ["prompt-injection: quote"]})

print("[C] 整批落账与审计")
result = GA.adjudicate_batch(store.root, "t1",
                             reason="prompt-injection: quote",
                             verdict="误报", actor="op-1",
                             reason_note="引用安全讨论批量")
rows, bad = GA.read_adjudications(store.root, "t1")
check("整批两行、共享 batch_id、选择器审计",
      result["written_rows"] == 2 and len(rows) == 2 and bad == 0
      and len({r["batch"]["id"] for r in rows}) == 1
      and rows[0]["batch"]["reason_selector"] ==
      "prompt-injection: quote" and rows[0]["batch"]["size"] == 2
      and rows[0]["reason"] == "引用安全讨论批量", str(rows))
adj = SV.guardrail_summary(store, "t1")["ledger"]["adjudication"]
check("控制台合并：批量误报进误报率分母",
      adj["marked_false_positive_events"] == 2
      and adj["adjudicated_events"] == 2
      and adj["false_positive_rate"] == 1.0, str(adj))

print("[D] 已裁决默认跳过、显式才改判")
plan2 = GA.plan_batch(store.root, "t1",
                      reason="prompt-injection: quote",
                      verdict="误报", actor="op-1")
check("同裁决 skip_same 不重复落账",
      plan2["mark_targets"] == 0 and plan2["skip_same"] == 2)
try:
    GA.adjudicate_batch(store.root, "t1",
                        reason="prompt-injection: quote",
                        verdict="误报", actor="op-1")
    check("无可标记整批拒绝", False)
except ValueError:
    check("无可标记整批拒绝", True)
plan3 = GA.plan_batch(store.root, "t1",
                      reason="prompt-injection: quote",
                      verdict="真阳性", actor="op-2")
check("别裁决 skip_adjudicated 不静默改判",
      plan3["mark_targets"] == 0 and plan3["skip_adjudicated"] == 2)
result3 = GA.adjudicate_batch(store.root, "t1",
                              reason="prompt-injection: quote",
                              verdict="真阳性", actor="op-2",
                              include_adjudicated=True)
rows, _ = GA.read_adjudications(store.root, "t1")
check("include_adjudicated 改判 previous 留痕、新 batch",
      result3["written_rows"] == 2 and len(rows) == 4
      and rows[-1]["previous"] == {"input_prescreen": "false_positive"}
      and rows[-1]["batch"]["id"] != rows[0]["batch"]["id"])
adj = SV.guardrail_summary(store, "t1")["ledger"]["adjudication"]
check("改判后最新 confirmed 生效",
      adj["confirmed_events"] == 2
      and adj["marked_false_positive_events"] == 0, str(adj))

print("[E] 拒绝面零落账")
rows_before, _ = GA.read_adjudications(store.root, "t1")


def rejected(name, **kw):
    try:
        GA.adjudicate_batch(store.root, "t1", **kw)
    except ValueError:
        check(name, True)
    else:
        check(name, False, "未拒绝")


rejected("超 limit 整批拒绝", reason="prompt-injection:",
         verdict="fp", actor="op", match="contains", limit=1,
         include_adjudicated=True)
rejected("坏裁决词拒绝", reason="x", verdict="maybe", actor="op")
rejected("无 actor 拒绝", reason="x", verdict="fp", actor=" ")
rejected("空选择器拒绝", reason=" ", verdict="fp", actor="op")
rejected("坏 match 拒绝", reason="x", verdict="fp", actor="op",
         match="regex")
rejected("坏 kind 拒绝", reason="x", verdict="fp", actor="op",
         kinds=["nope"])
rejected("坏 limit 拒绝", reason="x", verdict="fp", actor="op",
         limit=0)
rejected("无匹配拒绝", reason="不存在的理由", verdict="fp", actor="op")
rows_after, _ = GA.read_adjudications(store.root, "t1")
check("拒绝全程零落账", len(rows_after) == len(rows_before))
dry = GA.adjudicate_batch(store.root, "t1",
                          reason="prompt-injection: other",
                          verdict="fp", actor="op", dry_run=True)
rows_after, _ = GA.read_adjudications(store.root, "t1")
check("dry_run 回预览零落账", dry["dry_run"] is True
      and dry["written_rows"] == 0 and dry["mark_targets"] == 1
      and len(rows_after) == len(rows_before))

print("[F] CLI batch 子进程")


def cli(*args):
    return subprocess.run(
        [sys.executable, str(CLI), "--root", str(store.root), *args],
        capture_output=True, text=True, timeout=60)


proc = cli("batch", "--topic", "t1", "--reason",
           "prompt-injection: other", "--verdict", "误报",
           "--actor", "cli-op", "--dry-run", "--json")
payload = json.loads(proc.stdout) if proc.stdout else {}
check("CLI batch --dry-run --json", proc.returncode == 0
      and payload.get("dry_run") is True
      and payload.get("mark_targets") == 1,
      proc.stdout + proc.stderr)
proc = cli("batch", "--topic", "t1", "--reason",
           "prompt-injection: other", "--verdict", "误报",
           "--actor", "cli-op", "--json")
payload = json.loads(proc.stdout) if proc.stdout else {}
check("CLI batch 落账带 batch_id", proc.returncode == 0
      and payload.get("written_rows") == 1
      and bool(payload.get("batch_id")), proc.stdout + proc.stderr)
proc = cli("batch", "--topic", "t1", "--reason", "不存在",
           "--verdict", "fp", "--actor", "cli-op")
check("CLI batch 无匹配退出 1", proc.returncode == 1
      and "未落账" in proc.stderr, proc.stdout + proc.stderr)
proc = cli("batch", "--topic", "t1", "--reason", "x",
           "--verdict", "fp")
check("CLI batch 缺 actor 参数错误退出 2", proc.returncode == 2)

shutil.rmtree(tmp, ignore_errors=True)
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败:", _bad)
    raise SystemExit(1)
print("全部通过")
