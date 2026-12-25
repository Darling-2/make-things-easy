#!/usr/bin/env python3
"""Orca driver 只读查询面（第二十三批，假 CLI 契约测试）。

命令面按 2026-12-22 版官方编排文档核实：task-list /
dispatch-show --task / worker-show|worker-read --dispatch /
check --peek；无 task-get / worker-list，get_task 与 workers
是明示派生。钉住：归一化形状、状态词表从严、缺 id/坏形状/
命令失败明确抛 OrcaQueryError 不拿空表冒充、peek 不带消费语义
（argv 带 --peek）、workers 空入参拒绝。真 Orca 未联调。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers.orca import (  # noqa: E402
    OrcaDriver, OrcaQueryError)

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


FAKE_ORCA = r'''
import json, os, sys
scenario = os.environ.get("FAKE_ORCA_SCENARIO", "ok")
calls_path = os.environ["FAKE_ORCA_CALLS"]
with open(calls_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
args = sys.argv[1:]

def emit(result):
    print(json.dumps({"ok": True, "result": result}))
    return 0

TASKS = [
    {"taskId": "task_1", "status": "dispatched", "taskTitle": "审计",
     "runId": "run_1", "dependsOn": []},
    {"taskId": "task_2", "status": "blocked", "title": "等凭据",
     "runId": "run_1", "dependsOn": ["task_1"], "note": "waiting"},
]
if args[:2] == ["orchestration", "task-list"]:
    if scenario == "bad_status":
        sys.exit(emit({"tasks": [{"taskId": "t", "status": "running"}]}))
    if scenario == "missing_id":
        sys.exit(emit({"tasks": [{"status": "ready"}]}))
    if scenario == "no_list":
        sys.exit(emit({"count": 2}))
    if scenario == "bare_list":
        sys.exit(emit(TASKS))
    sys.exit(emit({"tasks": TASKS}))
if args[:2] == ["orchestration", "dispatch-show"]:
    tid = args[args.index("--task") + 1]
    if tid == "task_2":
        print("error: no_dispatch: task has no dispatch", file=sys.stderr)
        sys.exit(1)
    sys.exit(emit({"dispatch": {
        "dispatchId": "disp_1", "taskId": tid, "status": "active",
        "agent": "codex", "terminalHandle": "term_9"}}))
if args[:2] == ["orchestration", "worker-show"]:
    sys.exit(emit({"worker": {
        "dispatchId": "disp_1", "taskId": "task_1", "state": "settled",
        "stopReason": "exited"}}))
if args[:2] == ["orchestration", "worker-read"]:
    if scenario == "bad_lines":
        sys.exit(emit({"lines": [1, 2]}))
    sys.exit(emit({"lines": ["line-a", "line-b", "line-c"]}))
if args[:2] == ["orchestration", "check"]:
    sys.exit(emit({"messages": [
        {"type": "heartbeat", "taskId": "task_1"}]}))
print("error: unknown_command: " + " ".join(args), file=sys.stderr)
sys.exit(2)
'''


def _driver(tmp: Path, scenario: str = "ok"):
    script = tmp / "fake_orca.py"
    script.write_text(FAKE_ORCA, encoding="utf-8")
    calls = tmp / "calls.jsonl"
    os.environ["FAKE_ORCA_CALLS"] = str(calls)
    os.environ["FAKE_ORCA_SCENARIO"] = scenario
    drv = OrcaDriver("orca-ext", {
        "command": [sys.executable, str(script)],
        "command_timeout_s": 10})
    return drv, calls


def _calls(calls: Path) -> list[list[str]]:
    if not calls.exists():
        return []
    return [json.loads(x) for x in
            calls.read_text(encoding="utf-8").splitlines() if x.strip()]


def _raises(fn) -> str:
    try:
        fn()
    except OrcaQueryError as exc:
        return str(exc)
    raise AssertionError("应抛 OrcaQueryError")


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        drv, calls = _driver(tmp)

        tasks = drv.list_tasks(tmp)
        check("list_tasks 归一化", [t["task_id"] for t in tasks]
              == ["task_1", "task_2"]
              and tasks[1]["status"] == "blocked"
              and tasks[1]["depends_on"] == ["task_1"]
              and tasks[1]["note"] == "waiting", str(tasks))

        one = drv.get_task("task_1", tmp)
        check("get_task 带 dispatch", one["dispatch"]["dispatch_id"]
              == "disp_1" and one["dispatch"]["agent"] == "codex"
              and one["dispatch"]["terminal"] == "term_9", str(one))
        two = drv.get_task("task_2", tmp)
        check("无 dispatch 不判死且明说", two["dispatch"] is None
              and "no_dispatch" in two["dispatch_error"], str(two))
        check("不存在 task 明确报错",
              "task_9" in _raises(lambda: drv.get_task("task_9", tmp)))
        check("get_task 空 id 拒绝",
              bool(_raises(lambda: drv.get_task("", tmp))))

        worker = drv.get_worker("disp_1", tmp)
        check("get_worker 状态/stopReason", worker["status"] == "settled"
              and worker["stop_reason"] == "exited", str(worker))
        read = drv.read_worker("disp_1", limit=2, cwd=tmp)
        check("read_worker limit 截断", read["lines"] == ["line-a", "line-b"],
              str(read))

        ws = drv.workers(["task_1"], tmp)
        check("workers 聚合 dispatch", len(ws) == 1
              and ws[0]["task_id"] == "task_1", str(ws))
        check("workers 空入参拒绝（无原生 worker-list）",
              bool(_raises(lambda: drv.workers([], tmp))))
        check("workers 任一失败整批报错不给半份",
              "no_dispatch" in _raises(
                  lambda: drv.workers(["task_1", "task_2"], tmp)))
        verbs = [c[1] for c in _calls(calls) if c[:1] == ["orchestration"]]
        check("命令面只用已核实只读命令",
              set(verbs) <= {"task-list", "dispatch-show", "worker-show",
                             "worker-read", "check"}, str(verbs))

        msgs = drv.peek_inbox("run_1", tmp)
        check("peek_inbox 返回消息", len(msgs) == 1
              and msgs[0]["type"] == "heartbeat", str(msgs))
        peek = [c for c in _calls(calls) if "check" in c][-1]
        check("peek argv 带 --peek 不消费", "--peek" in peek, str(peek))

        # 从严负向：坏状态/缺 id/无列表/坏行一律抛，不补默认值
        for scenario, needle in (("bad_status", "词表"),
                                 ("missing_id", "缺 task id"),
                                 ("no_list", "没有列表字段")):
            bad, _ = _driver(tmp, scenario)
            check(f"{scenario} 从严报错",
                  needle in _raises(lambda b=bad: b.list_tasks(tmp)))
        bad, _ = _driver(tmp, "bad_lines")
        check("worker-read 坏行报错",
              bool(_raises(lambda: bad.read_worker("disp_1", cwd=tmp))))
        bare, _ = _driver(tmp, "bare_list")
        check("result 裸 list 信封可读", len(bare.list_tasks(tmp)) == 2)

        missing = OrcaDriver("orca-ext", {
            "command": [str(tmp / "no-such-orca")],
            "command_timeout_s": 5})
        check("Orca 缺失明确失败不回退空表",
              "不存在" in _raises(lambda: missing.list_tasks(tmp)))

    print(f"通过 {_ok} / 失败 0")
    print("全部通过")


if __name__ == "__main__":
    main()
