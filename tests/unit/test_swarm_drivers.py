#!/usr/bin/env python3
"""swarm 复用线驱动：Orca 可选后端 + ScriptedModel 式脚本驱动。

钉住的契约：
  · Orca 成功路径：status→run-create→task-create→worker-start→check 轮询，
    worker_done 的 outcome/files-modified 正确映射到 RunResult；
  · escalation/question 只记录进 meta 继续等，绝不误判完成、绝不擅自批准；
  · outcome=failed 如实 rc!=0；Orca 缺失/未运行明确失败，不回退别的 agent；
  · 超时 rc=124 且带 dispatch id（超时不等于 worker 失败）；
  · scripted 逐轮回复、dict 条目带 rc/files/tokens、耗尽明确失败不编造、
    每次调用被记录（内存 calls + calls_file JSONL）。
外部 CLI 用临时目录里的假可执行脚本模拟（契约测试，真 Orca 未联调）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402
from agent_stack.agents.drivers.orca import OrcaDriver, resolve_command  # noqa: E402
from agent_stack.agents.drivers.scripted import ScriptedDriver  # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


FAKE_ORCA = r'''
import json, os, sys
state_path = os.environ["FAKE_ORCA_STATE"]
scenario = os.environ.get("FAKE_ORCA_SCENARIO", "success")
try:
    state = json.loads(open(state_path, encoding="utf-8").read())
except Exception:
    state = {"calls": [], "checks": 0}
state["calls"].append(sys.argv[1:])
args = sys.argv[1:]

def emit(result):
    state_path_obj = state_path
    with open(state_path_obj, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    print(json.dumps({"ok": True, "result": result}))
    return 0

if args[:1] == ["status"]:
    if scenario == "status_fail":
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        print("error: runtime_unavailable: Orca is not running", file=sys.stderr)
        sys.exit(1)
    sys.exit(emit({"app": {"running": True}}))
if args[:2] == ["orchestration", "run-create"]:
    sys.exit(emit({"run": {"runId": "run_1"}}))
if args[:2] == ["orchestration", "task-create"]:
    sys.exit(emit({"task": {"taskId": "task_1"}}))
if args[:2] == ["orchestration", "worker-start"]:
    sys.exit(emit({"dispatch": {"dispatchId": "disp_1"}}))
if args[:2] == ["orchestration", "check"]:
    state["checks"] += 1
    n = state["checks"]
    if scenario == "never":
        sys.exit(emit({"messages": []}))
    if scenario == "failed":
        sys.exit(emit({"messages": [{
            "type": "worker_done", "taskId": "task_1",
            "dispatchId": "disp_1", "outcome": "failed",
            "subject": "Could not finish", "body": "no repo access"}]}))
    if n == 1:
        sys.exit(emit({"messages": [{
            "type": "escalation", "taskId": "task_1",
            "dispatchId": "disp_1", "subject": "Permission prompt",
            "body": "worker waits for approval"}]}))
    sys.exit(emit({"messages": [{
        "type": "worker_done", "taskId": "task_1",
        "dispatchId": "disp_1", "outcome": "succeeded",
        "subject": "Completed audit", "body": "Fixed footer; tests pass",
        "filesModified": ["src/app/settings/Billing.tsx", "README.md"]}]}))
print("error: unknown_command: " + " ".join(args), file=sys.stderr)
sys.exit(2)
'''


def _fake_orca(tmp: Path, scenario: str) -> tuple[list[str], Path]:
    script = tmp / f"fake_orca_{scenario}.py"
    script.write_text(FAKE_ORCA, encoding="utf-8")
    state = tmp / f"state_{scenario}.json"
    os.environ["FAKE_ORCA_STATE"] = str(state)
    os.environ["FAKE_ORCA_SCENARIO"] = scenario
    return [sys.executable, str(script)], state


def _req(tmp: Path, timeout: int = 10) -> RunRequest:
    return RunRequest(role="executor", prompt="审计移动端布局\n细节略",
                      cwd=tmp, timeout=timeout, topic="demo",
                      key="executor:p1")


def test_orca_success(tmp: Path) -> None:
    cmd, state = _fake_orca(tmp, "success")
    drv = OrcaDriver("orca-ext", {"command": cmd, "agent": "codex",
                                  "poll_s": 0.05, "command_timeout_s": 10})
    result = drv.run(_req(tmp))
    check("orca 成功 rc=0", result.rc == 0, f"{result.rc} {result.error}")
    check("orca 输出含 subject/body",
          "Completed audit" in result.out and "tests pass" in result.out,
          result.out)
    check("files-modified 映射",
          result.files == ["src/app/settings/Billing.tsx", "README.md"],
          str(result.files))
    check("meta 带 run/task/dispatch",
          result.meta.get("run_id") == "run_1"
          and result.meta.get("task_id") == "task_1"
          and result.meta.get("dispatch_id") == "disp_1", str(result.meta))
    notices = result.meta.get("notices") or []
    check("escalation 被记录未误判完成",
          len(notices) == 1 and notices[0]["type"] == "escalation",
          str(notices))
    calls = json.loads(state.read_text(encoding="utf-8"))["calls"]
    verbs = [c[1] if c[:1] == ["orchestration"] else c[0] for c in calls]
    check("命令序列 status→run→task→worker→check×2",
          verbs == ["status", "run-create", "task-create",
                    "worker-start", "check", "check"], str(verbs))
    worker = next(c for c in calls if "worker-start" in c)
    check("worker-start 带 agent/worktree",
          "--agent" in worker and "codex" in worker
          and "--worktree" in worker and "current" in worker, str(worker))
    check("不传跳权限参数",
          not any("dangerously" in a or "skip" in a for a in worker),
          str(worker))
    task = next(c for c in calls if "task-create" in c)
    check("spec 是提示词全文", "细节略" in " ".join(task), str(task))
    check("task-create 带 --run（真机 1.4.321 归属显式）",
          "--run" in task and "run_1" in task, str(task))
    check("worker-start 带 --run",
          "--run" in worker and "run_1" in worker, str(worker))


def test_orca_failed_outcome(tmp: Path) -> None:
    cmd, _ = _fake_orca(tmp, "failed")
    drv = OrcaDriver("orca-ext", {"command": cmd, "poll_s": 0.05,
                                  "agent": "codex"})
    result = drv.run(_req(tmp))
    check("outcome=failed rc!=0", result.rc != 0 and not result.ok)
    check("failed 原因带 body", "no repo access" in result.error,
          result.error)


def test_orca_missing_and_down(tmp: Path) -> None:
    drv = OrcaDriver("orca-ext",
                     {"command": str(tmp / "no-such-orca-binary"),
                      "agent": "codex"})
    result = drv.run(_req(tmp))
    check("Orca 缺失明确失败", result.rc != 0 and "不存在" in result.error,
          result.error)
    cmd, _ = _fake_orca(tmp, "status_fail")
    drv = OrcaDriver("orca-ext", {"command": cmd, "agent": "codex"})
    result = drv.run(_req(tmp))
    check("Orca 未运行明确失败不派活",
          result.rc != 0 and "未派发" in result.error, result.error)


def test_orca_timeout(tmp: Path) -> None:
    cmd, _ = _fake_orca(tmp, "never")
    drv = OrcaDriver("orca-ext", {"command": cmd, "poll_s": 0.05,
                                  "command_timeout_s": 5,
                                  "agent": "codex"})
    started = time.time()
    result = drv.run(_req(tmp, timeout=1))
    elapsed = time.time() - started
    check("超时 rc=124", result.rc == 124, str(result.rc))
    check("超时带 dispatch id 供恢复", "disp_1" in result.error, result.error)
    check("超时不等于 worker 失败", "不等于" in result.error, result.error)
    check("按超时等待", 0.8 <= elapsed <= 6.0, str(elapsed))


def test_orca_real_drift_fixes(tmp: Path) -> None:
    """真机 1.4.321 联调发现的差异：agent 必需 / pretty JSON / runtime 判活 /
    dispatch=null / ORCA_TERMINAL_HANDLE 注入。"""
    from agent_stack.agents.drivers.orca import (
        OrcaQueryError, _norm_dispatch, _parse_json_payload,
        _status_unavailable_reason)

    cmd, state = _fake_orca(tmp, "success")
    drv = OrcaDriver("orca-ext", {"command": cmd})
    result = drv.run(_req(tmp))
    check("缺 agent 且无 terminal → fail-fast 不调 Orca",
          result.rc != 0 and "--agent" in result.error
          and not state.exists(), result.error)

    pretty = json.dumps({"ok": True, "result": {
        "tasks": [{"id": "task_1", "status": "ready", "title": "t"}]}},
        indent=2)
    data, err = _parse_json_payload(pretty)
    check("多行 pretty JSON 可解析",
          err == "" and data and data["ok"] is True, f"{data} {err}")
    data2, _ = _parse_json_payload("hint line\n" + pretty)
    check("提示行 + pretty JSON 可解析",
          data2 and data2.get("result", {}).get("tasks"), str(data2))
    check("runtime reachable=false → 不可用原因",
          "unreachable" in _status_unavailable_reason(
              {"runtime": {"state": "not_running", "reachable": False}}))
    check("runtime ready → 可用",
          _status_unavailable_reason(
              {"runtime": {"state": "ready", "reachable": True}}) == "")
    check("老/假形状无 runtime 字段 → 不误判",
          _status_unavailable_reason({"running": True}) == "")
    try:
        _norm_dispatch({"dispatch": None}, task_id="task_1")
        raise AssertionError("dispatch=null 应报错")
    except OrcaQueryError as exc:
        check("dispatch=null 明确报未派发", "尚未派发" in str(exc), str(exc))

    # ORCA_TERMINAL_HANDLE 注入到子进程（coordinator 身份）。
    probe = tmp / "env_orca.py"
    probe.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'ok': True, 'result': {"
        "'handle': os.environ.get('ORCA_TERMINAL_HANDLE', '')}}))\n",
        encoding="utf-8")
    drv2 = OrcaDriver("orca-ext", {
        "command": [sys.executable, str(probe)],
        "terminal_handle": "term_coord_1"})
    rc, payload, err2 = drv2._call(["status", "--json"], tmp, 5)
    check("coordinator 终端身份经 env 传入",
          rc == 0 and payload.get("handle") == "term_coord_1",
          f"{rc} {payload} {err2}")


def test_orca_command_resolution() -> None:
    old = os.environ.pop("ORCA_CLI_COMMAND", None)
    try:
        check("opts.command 字符串", resolve_command({"command": "orca-x"})
              == ["orca-x"])
        check("opts.command 列表",
              resolve_command({"command": ["py", "fake.py"]})
              == ["py", "fake.py"])
        os.environ["ORCA_CLI_COMMAND"] = "/opt/orca/bin/orca"
        check("env 优先于平台默认",
              resolve_command({}) == ["/opt/orca/bin/orca"])
        del os.environ["ORCA_CLI_COMMAND"]
        default = resolve_command({})
        if sys.platform.startswith("linux"):
            check("Linux 默认 orca-ide（避开 GNOME orca）",
                  default == ["orca-ide"], str(default))
        else:
            check("非 Linux 默认 orca", default == ["orca"], str(default))
    finally:
        os.environ.pop("ORCA_CLI_COMMAND", None)
        if old is not None:
            os.environ["ORCA_CLI_COMMAND"] = old


def test_registry_builds(tmp: Path) -> None:
    cmd, _ = _fake_orca(tmp, "success")
    drv = DRIVERS.build_named("o", {"type": "orca", "command": cmd})
    check("build_named orca", isinstance(drv, OrcaDriver), str(type(drv)))
    drv = DRIVERS.build_named("s", {"type": "scripted", "script": ["x"]})
    check("build_named scripted", isinstance(drv, ScriptedDriver),
          str(type(drv)))
    try:
        DRIVERS.build_named("bogus", {"type": "nope"})
        raise AssertionError("未知类型应报错")
    except DRIVERS.DriverConfigError as exc:
        check("未知类型错误信息含新类型",
              "orca" in str(exc) and "scripted" in str(exc), str(exc))


def test_scripted(tmp: Path) -> None:
    calls_file = tmp / "calls.jsonl"
    drv = ScriptedDriver("pilot", {
        "script": ["第一轮回复",
                   {"out": "第二轮", "rc": 0, "files": ["a.md"],
                    "input_tokens": 11, "output_tokens": 22,
                    "session_id": "s-2"},
                   {"out": "", "rc": 3, "error": "模拟失败"}],
        "calls_file": str(calls_file)})
    r1 = drv.run(RunRequest(role="planner", prompt="P1", cwd=tmp,
                            topic="demo", key="planner:p1"))
    check("scripted 第一轮", r1.rc == 0 and r1.out == "第一轮回复")
    r2 = drv.run(RunRequest(role="executor", prompt="P2", cwd=tmp))
    check("scripted dict 条目",
          r2.out == "第二轮" and r2.files == ["a.md"]
          and (r2.input_tokens, r2.output_tokens) == (11, 22)
          and r2.session_id == "s-2", str(r2))
    r3 = drv.run(RunRequest(role="executor", prompt="P3", cwd=tmp))
    check("scripted 故障注入 rc 透传", r3.rc == 3 and "模拟失败" in r3.error)
    r4 = drv.run(RunRequest(role="executor", prompt="P4", cwd=tmp))
    check("脚本耗尽明确失败不编造",
          r4.rc != 0 and "耗尽" in r4.error and r4.out == "", r4.error)
    check("调用被记录", len(drv.calls) == 4
          and drv.calls[0]["prompt"] == "P1"
          and drv.calls[0]["role"] == "planner", str(drv.calls))
    rows = [json.loads(x) for x in
            calls_file.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("calls_file JSONL 落盘", len(rows) == 4
          and rows[1]["prompt"] == "P2", str(rows))
    check("remaining 归零", drv.remaining == 0)

    script_file = tmp / "script.json"
    script_file.write_text(json.dumps({"script": ["文件脚本"]}),
                           encoding="utf-8")
    drv = ScriptedDriver("pilot", {"script_file": str(script_file)})
    check("script_file 加载",
          drv.run(RunRequest(role="executor", prompt="P", cwd=tmp)).out
          == "文件脚本")
    drv = ScriptedDriver("pilot", {"script_file": str(tmp / "missing.json")})
    result = drv.run(RunRequest(role="executor", prompt="P", cwd=tmp))
    check("script_file 缺失明确失败",
          result.rc != 0 and "读不到" in result.error, result.error)
    drv = ScriptedDriver("pilot", {})
    result = drv.run(RunRequest(role="executor", prompt="P", cwd=tmp))
    check("无脚本明确失败", result.rc != 0 and "没有脚本" in result.error,
          result.error)


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            test_orca_success(tmp)
            test_orca_failed_outcome(tmp)
            test_orca_missing_and_down(tmp)
            test_orca_timeout(tmp)
            test_orca_command_resolution()
            test_registry_builds(tmp)
            test_scripted(tmp)
        print(f"全部通过（{_ok} 项）")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        os.environ.pop("FAKE_ORCA_STATE", None)
        os.environ.pop("FAKE_ORCA_SCENARIO", None)


if __name__ == "__main__":
    sys.exit(main())
