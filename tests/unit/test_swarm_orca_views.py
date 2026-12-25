#!/usr/bin/env python3
"""Orca 查询面接控制台投影（第二十四批，假 CLI 契约测试）。

钉住：开关默认关时一条 CLI 都不发（假 CLI 调用账本为空证）、
写错词按关、显式 enabled 覆盖 env；开关开时 task 状态计数
（词表补零）+ dispatched worker 摘要（单 task dispatch 读不到
记行内 error 不判死整面）；Orca 缺失/坏形状明说 unavailable
且计数全 None 不写 0；封顶 truncated 明说；swarm_overview
默认带 disabled 的 orca 面且不调 CLI。真 Orca 未联调。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


FAKE_ORCA = r'''
import json, os, sys
scenario = os.environ.get("FAKE_ORCA_SCENARIO", "ok")
with open(os.environ["FAKE_ORCA_CALLS"], "a", encoding="utf-8") as fh:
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
    {"taskId": "task_3", "status": "completed", "title": "已交付",
     "runId": "run_1", "dependsOn": []},
    {"taskId": "task_4", "status": "dispatched", "title": "刚派发",
     "runId": "run_2", "dependsOn": []},
    {"taskId": "task_5", "status": "pending", "title": "排队",
     "runId": "run_2", "dependsOn": ["task_3"]},
]
if args[:2] == ["orchestration", "task-list"]:
    if scenario == "empty":
        sys.exit(emit({"tasks": []}))
    if scenario == "bad_status":
        sys.exit(emit({"tasks": [{"taskId": "t", "status": "running"}]}))
    if scenario == "down":
        print("error: not_running: Orca is not running", file=sys.stderr)
        sys.exit(1)
    sys.exit(emit({"tasks": TASKS}))
if args[:2] == ["orchestration", "dispatch-show"]:
    tid = args[args.index("--task") + 1]
    if tid == "task_4":
        print("error: no_dispatch: task has no dispatch", file=sys.stderr)
        sys.exit(1)
    sys.exit(emit({"dispatch": {
        "dispatchId": "disp_1", "taskId": tid, "status": "active",
        "agent": "codex", "terminalHandle": "term_9"}}))
print("error: unknown_command: " + " ".join(args), file=sys.stderr)
sys.exit(2)
'''


def _opts(tmp: Path, scenario: str = "ok") -> tuple[dict, Path]:
    script = tmp / "fake_orca.py"
    script.write_text(FAKE_ORCA, encoding="utf-8")
    calls = tmp / "calls.jsonl"
    os.environ["FAKE_ORCA_CALLS"] = str(calls)
    os.environ["FAKE_ORCA_SCENARIO"] = scenario
    return {"command": [sys.executable, str(script)],
            "command_timeout_s": 10}, calls


def _calls(calls: Path) -> list[list[str]]:
    if not calls.exists():
        return []
    return [json.loads(x) for x in
            calls.read_text(encoding="utf-8").splitlines() if x.strip()]


def main() -> None:
    env_key = SV.ORCA_QUERY_ENV
    saved = os.environ.pop(env_key, None)
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # 默认关：不调 CLI、计数 None 不写 0
            opts, calls = _opts(tmp)
            out = SV.orca_tasks(opts=opts, cwd=tmp)
            check("默认关 status=disabled 且计数全 None",
                  out["status"] == "disabled" and out["enabled"] is False
                  and out["available"] is False
                  and out["count"] is None and out["by_status"] is None
                  and out["tasks"] is None and out["workers"] is None,
                  str(out))
            check("默认关一条 CLI 都不发", _calls(calls) == [],
                  str(_calls(calls)))
            check("disabled why 点名开关", env_key in out["why"], out["why"])

            # 写错词按关；显式 False 覆盖 env 开
            os.environ[env_key] = "maybe"
            out = SV.orca_tasks(opts=opts, cwd=tmp)
            check("开关写错词按关不调 CLI",
                  out["status"] == "disabled" and _calls(calls) == [])
            os.environ[env_key] = "1"
            out = SV.orca_tasks(enabled=False, opts=opts, cwd=tmp)
            check("显式 enabled=False 覆盖 env 开",
                  out["status"] == "disabled" and _calls(calls) == [])

            # env 开：状态计数 + worker 摘要
            out = SV.orca_tasks(opts=opts, cwd=tmp)
            check("开关开 status=ok", out["status"] == "ok"
                  and out["available"] is True and out["count"] == 5,
                  str(out))
            check("by_status 词表补零真计数",
                  out["by_status"] == {"pending": 1, "ready": 0,
                                       "dispatched": 2, "completed": 1,
                                       "failed": 0, "blocked": 1},
                  str(out["by_status"]))
            check("tasks 行不带 raw 且字段齐",
                  len(out["tasks"]) == 5
                  and all("raw" not in t for t in out["tasks"])
                  and out["tasks"][1]["depends_on"] == ["task_1"]
                  and out["tasks_truncated"] is False, str(out["tasks"]))
            w = out["workers"]
            check("worker 摘要只探 dispatched",
                  w["dispatched_tasks"] == 2 and w["probed"] == 2
                  and w["with_dispatch"] == 1 and w["errors"] == 1
                  and w["truncated"] is False, str(w))
            check("worker by_status/by_agent 只数读到的",
                  w["by_status"] == {"active": 1}
                  and w["by_agent"] == {"codex": 1}, str(w))
            bad_row = [i for i in w["items"]
                       if i["task_id"] == "task_4"][0]
            check("单 task dispatch 读不到记行内 error 不判死整面",
                  bad_row["dispatch_id"] is None
                  and "no_dispatch" in bad_row["error"]
                  and out["status"] == "ok", str(bad_row))
            verbs = [c[1] for c in _calls(calls)
                     if c[:1] == ["orchestration"]]
            check("只发只读命令 task-list/dispatch-show",
                  set(verbs) == {"task-list", "dispatch-show"}
                  and verbs.count("dispatch-show") == 2, str(verbs))

            # 封顶明说
            out = SV.orca_tasks(enabled=True, opts=opts, cwd=tmp,
                                limit=2, worker_limit=1)
            check("tasks/workers 封顶 truncated 明说",
                  len(out["tasks"]) == 2 and out["tasks_truncated"] is True
                  and out["workers"]["probed"] == 1
                  and out["workers"]["truncated"] is True
                  and out["count"] == 5, str(out))

            # 空列表是真数过的 0，不是 unavailable
            opts_empty, _ = _opts(tmp, "empty")
            out = SV.orca_tasks(enabled=True, opts=opts_empty, cwd=tmp)
            check("Orca 真空列表 count=0 与 unavailable 区分",
                  out["status"] == "ok" and out["count"] == 0
                  and out["tasks"] == []
                  and out["workers"]["dispatched_tasks"] == 0, str(out))

            # 缺失/未运行/坏形状：unavailable + 计数 None
            out = SV.orca_tasks(
                enabled=True, cwd=tmp,
                opts={"command": [str(tmp / "no-such-orca")],
                      "command_timeout_s": 5})
            check("Orca 缺失 unavailable 计数 None 不写 0",
                  out["status"] == "unavailable"
                  and out["available"] is False
                  and out["count"] is None and out["by_status"] is None
                  and out["workers"] is None
                  and "不存在" in out["error"], str(out))
            for scenario, needle in (("down", "not_running"),
                                     ("bad_status", "词表")):
                opts_bad, _ = _opts(tmp, scenario)
                out = SV.orca_tasks(enabled=True, opts=opts_bad, cwd=tmp)
                check(f"{scenario} unavailable 明说原因",
                      out["status"] == "unavailable"
                      and out["count"] is None
                      and needle in out["error"], str(out))

            # overview：默认 disabled 不调 CLI；显式开带汇总
            os.environ.pop(env_key, None)
            opts, calls = _opts(tmp)
            if calls.exists():
                calls.unlink()
            store = TopicStore(tmp / "topics")
            overview = SV.swarm_overview(
                store, life=tmp / "life", orca_opts=opts,
                orca_cwd=tmp,
                dependencies_env={
                    "ORCA_CLI_COMMAND": "definitely-not-orca"})
            check("overview 默认 orca 面 disabled 且不调 CLI",
                  overview["orca"]["status"] == "disabled"
                  and _calls(calls) == [], str(overview["orca"]))
            overview = SV.swarm_overview(
                store, life=tmp / "life", orca_enabled=True,
                orca_opts=opts, orca_cwd=tmp,
                dependencies_env={
                    "ORCA_CLI_COMMAND": "definitely-not-orca"},
                dependency_probe_orca_version=False)
            check("overview 显式开带 orca 汇总",
                  overview["orca"]["status"] == "ok"
                  and overview["orca"]["count"] == 5,
                  str(overview["orca"]))
    finally:
        os.environ.pop(env_key, None)
        if saved is not None:
            os.environ[env_key] = saved
        os.environ.pop("FAKE_ORCA_CALLS", None)
        os.environ.pop("FAKE_ORCA_SCENARIO", None)

    print(f"通过 {_ok} / 失败 0")
    print("全部通过")


if __name__ == "__main__":
    main()
