#!/usr/bin/env python3
"""swarm 复用第四批：handoff 协议层接线（quad_handoff + Orca 去重）。

钉住的语义：
  * build_handoff 附加 payload 投影，既有字段语义不变；complete 与
    outcome 口径一致，不伪造双 ID。
  * 父级裁剪开关默认关、写错词按关；开时 parent_context 裁剪留痕，
    必留字段（文件/决策）在 context 里。
  * Orca worker_done 同批重复投递只认第一次（哪怕重复那条 outcome
    不同也不翻案），重复记进 meta.duplicate_worker_done；
    先到非法 outcome 不挡后续合法信号；跨 run() 同键也去重。
外部 CLI 用假可执行脚本模拟（契约测试，真 Orca 未联调）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers.base import RunRequest      # noqa: E402
from agent_stack.agents.drivers.orca import OrcaDriver      # noqa: E402
from agent_stack.flow import quad_handoff as QH             # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


REPORT = ("## 结论\n### 决策\n- 采用接口 A\n### 假设\n- 上游稳定\n"
          "## 交付物\n- a.md\n## 验证\n- test 通过\n"
          "## 限制\n### 风险\n- 限流未知\n### 未决问题\n- 是否需要缓存")

print("[A] build_handoff payload 投影")
h = QH.build_handoff(REPORT, manifest=[{"path": "a.md", "sha256": "x",
                                        "bytes": 3}],
                     task_runs={"build": {"status": "completed",
                                          "verify": "ok"}},
                     from_unit="child-1", to_unit="parent-1")
check("既有字段不变", h["decisions"] == ["采用接口 A"]
      and h["complete"] is True and h["schema"] == "unit_handoff_v1")
p = h["payload"]
check("payload 身份与 outcome", p["from_unit"] == "child-1"
      and p["to_unit"] == "parent-1" and p["outcome"] == "succeeded", str(p))
check("payload 文件/决策/风险直传", p["files_modified"] == ["a.md"]
      and p["decisions"] == ["采用接口 A"] and p["risks"] == ["限流未知"])
check("不伪造双 ID", p["task_id"] == "" and p["dispatch_id"] == "")
h2 = QH.build_handoff("## 结论\n- 还没干完")
check("未 complete 时 outcome=in_progress",
      h2["payload"]["outcome"] == "in_progress" and h2["complete"] is False)
p2 = QH.build_payload(h, from_unit="x")
check("build_payload 可单独调用", p2["from_unit"] == "x"
      and p2["files_modified"] == ["a.md"])

print("[B] 父级裁剪开关与 parent_context")
os.environ.pop(QH.ENV_HANDOFF_FILTER, None)
check("开关默认关", QH.handoff_filter_enabled() is False)
os.environ[QH.ENV_HANDOFF_FILTER] = "banana"
check("开关写错词按关（负向）", QH.handoff_filter_enabled() is False)
os.environ[QH.ENV_HANDOFF_FILTER] = "on"
check("开关显式开", QH.handoff_filter_enabled() is True)
os.environ.pop(QH.ENV_HANDOFF_FILTER, None)

big = QH.build_handoff(
    "## 结论\n### 决策\n- 决策甲\n## 限制\n### 风险\n"
    + "\n".join(f"- 风险{i} " + "x" * 200 for i in range(8)),
    manifest=[{"path": "a.md"}], from_unit="c", to_unit="p")
ctx, trace = QH.parent_context(big, summary="摘要" * 100, budget_chars=800)
check("裁剪 context 含必留决策/文件", "决策甲" in ctx and "a.md" in ctx, ctx[:200])
check("裁剪留痕 dropped 非空", len(trace["dropped"]) > 0, str(trace))
check("留痕字符口径", trace["budget_chars"] == 800
      and trace["rendered_chars"] == len(ctx))
ctx2, trace2 = QH.parent_context(h, summary="短摘要")
check("预算内不裁", trace2["dropped"] == [] and "采用接口 A" in ctx2)
# 旧 handoff（无 payload 键）也能组装
old = {k: v for k, v in h.items() if k != "payload"}
ctx3, _ = QH.parent_context(old, from_unit="child-1", to_unit="parent-1")
check("无 payload 的旧 handoff 可裁剪", "child-1" in ctx3 and "决策" in ctx3)

print("[C] Orca worker_done 去重")
FAKE = r'''
import json, os, sys
scenario = os.environ.get("FAKE_ORCA_SCENARIO", "dup")
args = sys.argv[1:]
def emit(result):
    print(json.dumps({"ok": True, "result": result})); return 0
if args[:1] == ["status"]:
    sys.exit(emit({"app": {"running": True}}))
if args[:2] == ["orchestration", "run-create"]:
    sys.exit(emit({"run": {"runId": "run_1"}}))
if args[:2] == ["orchestration", "task-create"]:
    sys.exit(emit({"task": {"taskId": "task_1"}}))
if args[:2] == ["orchestration", "worker-start"]:
    sys.exit(emit({"dispatch": {"dispatchId": "disp_1"}}))
if args[:2] == ["orchestration", "check"]:
    done = {"type": "worker_done", "taskId": "task_1",
            "dispatchId": "disp_1", "outcome": "succeeded",
            "subject": "Done", "body": "first wins",
            "filesModified": ["a.py"]}
    if scenario == "dup":
        again = dict(done, outcome="failed", body="second must not flip",
                     filesModified=["evil.py"])
        sys.exit(emit({"messages": [done, again, dict(done)]}))
    if scenario == "bad_first":
        bad = dict(done, outcome="blocked", body="malformed first")
        sys.exit(emit({"messages": [bad, done]}))
    sys.exit(emit({"messages": [done]}))
sys.exit(2)
'''


def run_orca(tmp: Path, scenario: str, drv=None):
    script = tmp / "fake_orca.py"
    script.write_text(FAKE, encoding="utf-8")
    os.environ["FAKE_ORCA_SCENARIO"] = scenario
    drv = drv or OrcaDriver("orca-ext", {
        "command": [sys.executable, str(script)], "agent": "codex",
        "poll_s": 0.05, "command_timeout_s": 10})
    req = RunRequest(role="executor", prompt="干活", cwd=tmp, timeout=10)
    return drv, drv.run(req)


with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    drv, r = run_orca(tmp, "dup")
    check("重复投递只认第一次 rc=0", r.rc == 0, f"{r.rc} {r.error}")
    check("结果不被重复条翻案", "first wins" in r.out
          and "second" not in r.out and r.files == ["a.py"],
          f"{r.out} {r.files}")
    dups = r.meta.get("duplicate_worker_done") or []
    check("重复记进 meta（2 条）", len(dups) == 2
          and dups[0]["outcome"] == "failed"
          and dups[0]["dispatch_id"] == "disp_1", str(dups))
    # 跨 run() 同键：同一驱动再跑，fake 仍投同一 task/dispatch，
    # 账本已认领 → 全部算重复、无合法认领 → 不伪造成功（超时判）。
    # 用短 timeout 验证它不会把重复当新完成返回 rc=0。
    script = tmp / "fake_orca.py"
    req = RunRequest(role="executor", prompt="再干", cwd=tmp, timeout=1)
    r2 = drv.run(req)
    check("跨 run 同键不重复认领（不伪造成功）", r2.rc != 0, f"{r2.rc} {r2.out}")

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    _, r = run_orca(tmp, "bad_first")
    check("先到非法 outcome 不挡合法信号", r.rc == 0 and "first wins" in r.out,
          f"{r.rc} {r.error} {r.out}")
    check("非法条不记为重复", not (r.meta.get("duplicate_worker_done") or []),
          str(r.meta))

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    _, r = run_orca(tmp, "single")
    check("单条 worker_done 照常", r.rc == 0
          and r.meta.get("duplicate_worker_done") == [], str(r.meta))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：", _bad)
    sys.exit(1)
print("全部通过")
