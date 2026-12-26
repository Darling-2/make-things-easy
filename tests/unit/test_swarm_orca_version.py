#!/usr/bin/env python3
"""Orca 版本 pin 与契约漂移检测（第四十七批，假 CLI）。

钉住：命令面只核实到 2026-12-22 版文档、无已核实发布版本号
故不编造默认 pin；--version 探测与 pin 比对 match/drift/
unpinned/unknown/unavailable 五态，drift/未 pin/未知明说
警告进 driver meta 与 doctor warnings 不静默；漂移只警告
不拦派发；version_check=false 明示 disabled。真 Orca 未联调。
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers.base import RunRequest       # noqa: E402
from agent_stack.agents.drivers.orca import (                # noqa: E402
    OrcaDriver, parse_orca_version, probe_orca_version)
from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0


def check(name: str, cond, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


def _exe_wrap(script: Path) -> Path:
    # Windows 无 shebang、PATHEXT 只认 .bat 等扩展名：假 CLI
    # 写 .bat 包装真执行同一脚本；POSIX 原样返回。
    if os.name != "nt":
        return script
    bat = script.with_name(script.name + ".bat")
    bat.write_text("@echo off\r\n"
                   f'"{sys.executable}" "%~dp0{script.name}" %*\r\n',
                   encoding="utf-8", newline="")
    return bat

FAKE_ORCA = r'''
import json, os, sys
args = sys.argv[1:]
ver = os.environ.get("FAKE_ORCA_VERSION", "1.2.3")
if args == ["--version"]:
    if ver == "garbage":
        print("orca desktop (experimental)")
    elif ver == "json":
        print(json.dumps({"version": "v2.0.0"}))
    elif ver == "fail":
        print("error: unknown_command: --version", file=sys.stderr)
        sys.exit(2)
    else:
        print(f"orca {ver}")
    sys.exit(0)
def emit(result):
    print(json.dumps({"ok": True, "result": result})); return 0
if args[:1] == ["status"]:
    sys.exit(emit({"running": True}))
if args[:2] == ["orchestration", "run-create"]:
    sys.exit(emit({"runId": "run_1"}))
if args[:2] == ["orchestration", "task-create"]:
    sys.exit(emit({"taskId": "task_1"}))
if args[:2] == ["orchestration", "worker-start"]:
    sys.exit(emit({"dispatchId": "disp_1"}))
if args[:2] == ["orchestration", "check"]:
    sys.exit(emit({"messages": [{
        "type": "worker_done", "taskId": "task_1",
        "dispatchId": "disp_1", "outcome": "succeeded",
        "subject": "done", "body": "ok"}]}))
print("error: unknown", file=sys.stderr); sys.exit(2)
'''


def _script(tmp: Path) -> Path:
    script = tmp / "fake_orca.py"
    script.write_text(FAKE_ORCA, encoding="utf-8")
    return script


def _driver(tmp: Path, version: str, **opts):
    os.environ["FAKE_ORCA_VERSION"] = version
    return OrcaDriver("orca-ext", {
        "command": [sys.executable, str(_script(tmp))], "agent": "codex",
        "command_timeout_s": 10, "poll_s": 0.05, **opts})


def main() -> None:
    # ── 版本解析 ──
    check("裸 semver", parse_orca_version("orca 1.2.3") == "1.2.3")
    check("v 前缀", parse_orca_version("v0.9.1-beta.2") == "0.9.1-beta.2")
    check("JSON version", parse_orca_version(
        '{"version": "v2.0.0"}') == "2.0.0")
    check("解析不出空串", parse_orca_version("orca desktop") == ""
          and parse_orca_version("") == "")

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cmd = [sys.executable, str(_script(tmp))]

        # ── probe 五态 ──
        os.environ["FAKE_ORCA_VERSION"] = "1.2.3"
        st = probe_orca_version(cmd, "1.2.3")
        check("match", st["status"] == "match" and not st["warning"]
              and st["detected_version"] == "1.2.3")
        st = probe_orca_version(cmd, "v1.2.3")
        check("pin v 前缀归一", st["status"] == "match")
        st = probe_orca_version(cmd, "1.2.4")
        check("drift 明说", st["status"] == "drift"
              and "漂移" in st["warning"]
              and "1.2.4" in st["warning"]
              and "1.2.3" in st["warning"])
        st = probe_orca_version(cmd)
        check("unpinned 明说不编造 pin", st["status"] == "unpinned"
              and st["pinned_version"] is None
              and "未 pin" in st["warning"]
              and st["verified_command_surface"] == "2026-12-22")
        os.environ["FAKE_ORCA_VERSION"] = "garbage"
        st = probe_orca_version(cmd, "1.2.3")
        check("unknown 解析不出", st["status"] == "unknown"
              and st["detected_version"] is None
              and bool(st["warning"]))
        os.environ["FAKE_ORCA_VERSION"] = "fail"
        st = probe_orca_version(cmd, "1.2.3")
        check("unknown 命令失败", st["status"] == "unknown")
        st = probe_orca_version(["definitely-not-orca-xyz"], "1.2.3")
        check("unavailable 缺失", st["status"] == "unavailable"
              and st["detected_version"] is None)
        os.environ["FAKE_ORCA_VERSION"] = "json"
        st = probe_orca_version(cmd, "2.0.0")
        check("JSON 形状 match", st["status"] == "match")

        # ── driver run meta：漂移警告不拦派发 ──
        req = RunRequest(role="executor", prompt="做事", cwd=tmp,
                         timeout=30)
        res = _driver(tmp, "9.9.9", pinned_version="1.2.3").run(req)
        check("漂移仍派发成功", res.rc == 0, res.error)
        check("meta 漂移警告", res.meta["orca_version"]["status"]
              == "drift" and "漂移" in res.meta["orca_version_warning"])
        res = _driver(tmp, "1.2.3").run(req)
        check("未 pin 警告进 meta", res.rc == 0
              and res.meta["orca_version"]["status"] == "unpinned"
              and bool(res.meta["orca_version_warning"]))
        res = _driver(tmp, "1.2.3", pinned_version="1.2.3").run(req)
        check("match 无警告键", res.rc == 0
              and res.meta["orca_version"]["status"] == "match"
              and "orca_version_warning" not in res.meta)
        drv = _driver(tmp, "1.2.3", version_check=False)
        check("version_check 关明示 disabled",
              drv.version_state()["status"] == "disabled")
        # env pin
        os.environ["AGENT_STACK_ORCA_PINNED_VERSION"] = "1.2.3"
        try:
            drv = _driver(tmp, "1.2.3")
            check("env pin 生效", drv.version_state()["status"]
                  == "match")
            drv = _driver(tmp, "1.2.3", pinned_version="3.0.0")
            check("opts pin 优先 env",
                  drv.version_state()["status"] == "drift")
        finally:
            del os.environ["AGENT_STACK_ORCA_PINNED_VERSION"]

        # ── doctor 面 ──
        exe = tmp / "orca-ide"
        exe.write_text(f"#!{sys.executable}\n" + FAKE_ORCA,
                       encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
        exe = _exe_wrap(exe)
        os.environ["FAKE_ORCA_VERSION"] = "1.2.3"
        deps = {d["name"]: d for d in SD.dependency_states(
            {"ORCA_CLI_COMMAND": str(exe)})}
        ver = deps["orca_cli"]["version"]
        check("doctor 未 pin 状态", deps["orca_cli"]["available"]
              and ver["status"] == "unpinned"
              and ver["detected_version"] == "1.2.3")
        deps = {d["name"]: d for d in SD.dependency_states(
            {"ORCA_CLI_COMMAND": str(exe),
             "AGENT_STACK_ORCA_PINNED_VERSION": "2.0.0"})}
        check("doctor drift 状态",
              deps["orca_cli"]["version"]["status"] == "drift")
        deps = {d["name"]: d for d in SD.dependency_states(
            {"ORCA_CLI_COMMAND": "definitely-not-orca-xyz",
             "AGENT_STACK_ORCA_PINNED_VERSION": "1.2.3"})}
        check("doctor 缺失 unavailable 不冒充",
              deps["orca_cli"]["version"]["status"] == "unavailable"
              and deps["orca_cli"]["version"]["detected_version"]
              is None
              and deps["orca_cli"]["version"]["pinned_version"]
              == "1.2.3")

        store = TopicStore(tmp / "topics")
        snap = SD.snapshot(store=store, config_dir=tmp,
                           env={"ORCA_CLI_COMMAND": str(exe),
                                "HOME": str(tmp)})
        codes = {w["code"] for w in snap["warnings"]}
        check("doctor 未 pin 进 warnings",
              "orca_version_unpinned" in codes, str(codes))
        text = SD.render_text(snap)
        check("render 版本状态行", "orca_cli" in text
              and "unpinned" in text and "未 pin" in text)
        snap = SD.snapshot(
            store=store, config_dir=tmp,
            env={"ORCA_CLI_COMMAND": str(exe), "HOME": str(tmp),
                 "AGENT_STACK_ORCA_PINNED_VERSION": "1.2.3"})
        codes = {w["code"] for w in snap["warnings"]}
        check("doctor match 无版本警告",
              not any(c.startswith("orca_version_") for c in codes),
              str(codes))

    print(f"全部通过（{_ok} 项）")


if __name__ == "__main__":
    main()
