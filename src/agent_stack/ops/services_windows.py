"""Windows Task Scheduler 服务后端实现（从 ops/services.py 拆出）。

2026-12-30 深度合并后 ``ops/services.py`` 为 1683 行，超过 1500 行上帝文件
闸（origin/main 的结构接力批已把豁免清空）。按平台实现切出 Windows 块，
公共面仍由 ``ops/services.py`` 在文件尾再导出（``_windows_*`` 属性面不变，
测试照旧 patch ``services._windows_user`` / ``services._home``）。

依赖方向说明（避免顶层 import 环）：本模块的共享 helper（``_base`` /
``_exec2`` / ``_fail`` / ``_argv_sidecar`` / ``_pid_file`` 等）来自
``ops.services``。services 在文件尾才导入本模块，届时共享面已全部定义；
本模块不导入 ``ops.services``：services 在文件尾导入本模块后调用
``_bind_services`` 注入自身模块对象，本模块在调用时读属性，因此测试在
services 模块上做的 monkeypatch 依然生效，依赖方向只有 services → 本模块。
"""

from __future__ import annotations

import csv
import getpass
import io
import json
import os
import shlex
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import ctypes

_S: Any = None


def _bind_services(module: Any) -> None:
    """Bind the ``ops.services`` module for patch-visible attribute reads."""
    global _S
    _S = module


_WINDOWS_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_WINDOWS_TASK_XML_VERSION = "1.4"


# ---------------------------------------------------------------------------
# Windows Task Scheduler implementation
# ---------------------------------------------------------------------------


def _windows_sam_user() -> str:
    """Return the SAM account (domain/user) via Win32 GetUserNameExW.

    The test harness strips USERNAME/USERDOMAIN from subprocess environments;
    Task Scheduler needs a resolvable account for real schtasks runs, so query
    the Win32 identity directly instead of relying on env vars.
    """
    if sys.platform != "win32":
        return ""
    try:
        import ctypes

        secur32 = ctypes.WinDLL("secur32", use_last_error=True)
        size = ctypes.c_ulong(257)
        buf = ctypes.create_unicode_buffer(257)
        # NameSamCompatible = 2 -> DOMAIN\user (or MACHINE\user locally)
        if secur32.GetUserNameExW(2, buf, ctypes.byref(size)):
            return buf.value
    except Exception:  # noqa: BLE001  # noqa: swallow（无 Win32 会话时回落环境变量）
        pass
    return ""


def _windows_user() -> str:
    domain = os.environ.get("USERDOMAIN") or ""
    user = os.environ.get("USERNAME") or _windows_sam_user()
    if not user:
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001  # noqa: swallow（Windows 缺 pwd 时 getpass 不可用）
            user = ""
    if domain and "\\" not in user and "@" not in user:
        return f"{domain}\\{user}"
    return user


def _windows_task_name(unit: str) -> str:
    return _S._WINDOWS_TASK_PREFIX + _S._base(unit)


def _windows_xml_path(unit: str) -> Path:
    return _S._windows_service_dir(create=False) / f"{_S._base(unit)}.xml"


def _windows_quote(value: str) -> str:
    return '"' + str(value).replace('"', r'\"') + '"'


def _windows_runner_argv(
    unit: str,
    argv: list[str],
    log_dir: Path,
) -> list[str]:
    base = _S._base(unit)
    return [
        "-m", "agent_stack.ops.service_runner", base,
        "--log-dir", str(log_dir), "--", *[str(x) for x in argv],
    ]


def _windows_action_arguments(
    unit: str,
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    log_dir: Path,
) -> tuple[str, str, str]:
    """Return ``(command, arguments, working_directory)`` for Task Scheduler."""
    python = sys.executable or "python.exe"
    runner = _windows_runner_argv(unit, argv, log_dir)
    src = cwd / "src"
    prefixes: list[str] = []
    if (src / "agent_stack").is_dir():
        # The task scheduler does not inherit the dev shell's PYTHONPATH.
        # A cmd wrapper is the portable way to set it before Python starts.
        prefixes.append(
            f'set "PYTHONPATH={src};%PYTHONPATH%"'
        )
    for key, value in sorted(env.items()):
        prefixes.append(f'set "{key}={value}"')
    python_cmd = _windows_quote(python)
    python_args = " ".join(_windows_quote(x) for x in runner)
    command = os.environ.get("COMSPEC", "cmd.exe")
    arguments = " && ".join(prefixes + [f"{python_cmd} {python_args}"])
    return command, f"/c {arguments}", str(cwd)


def _windows_xml(
    unit: str,
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    log_dir: Path,
    description: str,
) -> str:
    ET.register_namespace("", _WINDOWS_NS)
    root = ET.Element(f"{{{_WINDOWS_NS}}}Task", {
        "version": _WINDOWS_TASK_XML_VERSION,
    })
    reg = ET.SubElement(root, f"{{{_WINDOWS_NS}}}RegistrationInfo")
    desc = ET.SubElement(reg, f"{{{_WINDOWS_NS}}}Description")
    desc.text = description

    triggers = ET.SubElement(root, f"{{{_WINDOWS_NS}}}Triggers")
    logon = ET.SubElement(triggers, f"{{{_WINDOWS_NS}}}LogonTrigger")
    logon_enabled = ET.SubElement(logon, f"{{{_WINDOWS_NS}}}Enabled")
    logon_enabled.text = "true"
    user_id = ET.SubElement(logon, f"{{{_WINDOWS_NS}}}UserId")
    user_id.text = _S._windows_user()  # 经 services 模块取属性：测试 patch S._windows_user 生效

    principals = ET.SubElement(root, f"{{{_WINDOWS_NS}}}Principals")
    principal = ET.SubElement(principals, f"{{{_WINDOWS_NS}}}Principal", {
        "id": "Author",
    })
    p_user = ET.SubElement(principal, f"{{{_WINDOWS_NS}}}UserId")
    p_user.text = _S._windows_user()
    logon_type = ET.SubElement(principal, f"{{{_WINDOWS_NS}}}LogonType")
    logon_type.text = "InteractiveToken"
    run_level = ET.SubElement(principal, f"{{{_WINDOWS_NS}}}RunLevel")
    run_level.text = "LeastPrivilege"

    settings = ET.SubElement(root, f"{{{_WINDOWS_NS}}}Settings")
    values = {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "AllowHardTerminate": "true",
        "StartWhenAvailable": "true",
        "RunOnlyIfNetworkAvailable": "false",
        "AllowStartOnDemand": "true",
        "Enabled": "true",
        "Hidden": "false",
        "RunOnlyIfIdle": "false",
        "WakeToRun": "false",
        "ExecutionTimeLimit": "PT0S",
        "Priority": "7",
    }
    for tag, text in values.items():
        element = ET.SubElement(settings, f"{{{_WINDOWS_NS}}}{tag}")
        element.text = text
    idle = ET.SubElement(settings, f"{{{_WINDOWS_NS}}}IdleSettings")
    for tag, text in (("StopOnIdleEnd", "false"), ("RestartOnIdle", "false")):
        el = ET.SubElement(idle, f"{{{_WINDOWS_NS}}}{tag}")
        el.text = text
    restart = ET.SubElement(settings, f"{{{_WINDOWS_NS}}}RestartOnFailure")
    interval = ET.SubElement(restart, f"{{{_WINDOWS_NS}}}Interval")
    interval.text = "PT1M"
    count = ET.SubElement(restart, f"{{{_WINDOWS_NS}}}Count")
    count.text = "3"

    actions = ET.SubElement(root, f"{{{_WINDOWS_NS}}}Actions", {
        "Context": "Author",
    })
    exec_action = ET.SubElement(actions, f"{{{_WINDOWS_NS}}}Exec")
    command, arguments, working_dir = _windows_action_arguments(
        unit, argv, cwd, env, log_dir
    )
    cmd_el = ET.SubElement(exec_action, f"{{{_WINDOWS_NS}}}Command")
    cmd_el.text = command
    args_el = ET.SubElement(exec_action, f"{{{_WINDOWS_NS}}}Arguments")
    args_el.text = arguments
    wd_el = ET.SubElement(exec_action, f"{{{_WINDOWS_NS}}}WorkingDirectory")
    wd_el.text = working_dir

    return ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")


def _windows_query(unit: str, *, run: _S._RunFn | None = None
                   ) -> dict[str, Any]:
    task_name = _windows_task_name(unit)
    rc, out = _S._exec2(
        ["schtasks", "/Query", "/TN", task_name, "/FO", "CSV", "/V"],
        timeout=15,
        run=run,
    )
    result: dict[str, Any] = {
        "exists": False,
        "status": "",
        "enabled": None,
        "last_result": None,
        "error": "",
        "rc": rc,
    }
    combined = f"{out}".lower()
    if rc != 0:
        if any(x in combined for x in (
            "does not exist", "cannot find", "unable to find",
            "无法找到", "不存在",
        )):
            result["error"] = "task not found"
            return result
        result["error"] = out or f"schtasks exited {rc}"
        return result

    try:
        rows = list(csv.DictReader(io.StringIO(out)))
    except csv.Error as exc:  # noqa: BLE001 - malformed output is unknown
        result["error"] = f"invalid schtasks CSV: {exc}"
        return result
    if not rows:
        result["error"] = "empty schtasks CSV"
        return result
    row = rows[0]

    def value(*names: str) -> str:
        normalized = {
            (k or "").strip().lower(): (v or "").strip() for k, v in row.items()
        }
        for name in names:
            key = name.lower()
            if key in normalized:
                return normalized[key]
        return ""

    status = value("Status", "状态")
    state = value("Scheduled Task State", "计划任务状态", "任务状态")
    last_result_raw = value("Last Result", "上次结果", "最后结果")
    result["exists"] = True
    result["status"] = status
    if state:
        result["enabled"] = state.lower() != "disabled" and "禁用" not in state
    elif status:
        result["enabled"] = status.lower() != "disabled" and "禁用" not in status
    if last_result_raw.lstrip("-").isdigit():
        result["last_result"] = int(last_result_raw)
    return result


def _windows_pid(unit: str) -> int | None:
    path = _S._pid_file(_S._base(unit))
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text.isdigit():
        return None
    pid = int(text)
    return pid if _S._process.alive(pid) else None


def _windows_install(
    unit: str,
    argv: list[str],
    *,
    cwd: str | Path,
    env: dict[str, str] | None = None,
    log_dir: str | Path | None = None,
    restart: bool = True,
    description: str = "",
    run: _S._RunFn | None = None,
) -> tuple[bool, str]:
    if not argv or not all(str(x).strip() for x in argv):
        return _S._fail("install requires a non-empty argv")
    workdir = Path(cwd).expanduser().resolve()
    if not workdir.is_dir():
        return _S._fail(f"working directory does not exist: {workdir}")

    base = _S._base(unit)
    logs = _S._logs_dir(base, log_dir)
    effective_env = {
        "PYTHONUNBUFFERED": "1",
        "AGENT_STACK_ROOT": str(workdir),
    }
    src = workdir / "src"
    if (src / "agent_stack").is_dir():
        effective_env["PYTHONPATH"] = str(src)
    effective_env.update(env or {})

    xml_path = _windows_xml_path(unit)
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    xml_text = _windows_xml(
        unit, argv, workdir, effective_env, logs,
        description or f"agent-stack service {base}",
    )
    # schtasks /Create /XML rejects UTF-8 ("unable to switch the encoding");
    # Task Scheduler expects UTF-16 with BOM, so the declaration must match.
    xml_text = xml_text.replace(
        "encoding='utf-8'", "encoding='utf-16'", 1
    )
    xml_path.write_bytes(xml_text.encode("utf-16"))
    sidecar = _S._argv_sidecar(unit)
    if sidecar is not None:
        sidecar.write_text(json.dumps(
            {"argv": [str(x) for x in argv], "cwd": str(workdir),
             "env": effective_env, "log_dir": str(logs)},
            ensure_ascii=False, indent=2,
        ), encoding="utf-8")

    task_name = _windows_task_name(unit)
    rc, out = _S._exec2(
        ["schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"],
        timeout=20,
        run=run,
    )
    if rc != 0:
        return _S._fail(_S._command_error(
            "windows_task", ["schtasks", "/Create"], rc, out, ""
        ))
    if restart:
        start_ok, start_msg = _windows_action(unit, "start", run=run)
        if not start_ok:
            return _S._fail(start_msg)
    return _S._ok(f"installed {task_name}")


def _windows_action(unit: str, action: str, *, run: _S._RunFn | None = None
                    ) -> tuple[bool, str]:
    task_name = _windows_task_name(unit)
    if action == "start":
        cmd = ["schtasks", "/Run", "/TN", task_name]
    elif action == "stop":
        cmd = ["schtasks", "/End", "/TN", task_name]
    elif action == "restart":
        end_rc, end_out = _S._exec2(
            ["schtasks", "/End", "/TN", task_name], timeout=20, run=run
        )
        if end_rc != 0:
            # A task that is already stopped makes End fail; Run is still the
            # meaningful restart path.
            text = end_out.lower()
            if "not running" not in text and "无法" not in end_out:
                return _S._fail(_S._command_error(
                    "windows_task", ["schtasks", "/End"], end_rc, end_out, ""
                ))
        cmd = ["schtasks", "/Run", "/TN", task_name]
    elif action == "reset-failed":
        cmd = ["schtasks", "/End", "/TN", task_name]
    else:
        return _S._fail(f"unsupported windows_task action: {action}")

    rc, out = _S._exec2(cmd, timeout=20, run=run)
    if rc != 0:
        return _S._fail(_S._command_error("windows_task", cmd, rc, out, ""))
    return _S._ok(out or f"{action} {task_name}")


def _windows_uninstall(unit: str, *, run: _S._RunFn | None = None
                       ) -> tuple[bool, str]:
    task_name = _windows_task_name(unit)
    rc, out = _S._exec2(
        ["schtasks", "/Delete", "/TN", task_name, "/F"], timeout=20, run=run
    )
    if rc != 0 and "does not exist" not in out.lower():
        return _S._fail(_S._command_error(
            "windows_task", ["schtasks", "/Delete"], rc, out, ""
        ))
    xml_path = _windows_xml_path(unit)
    if xml_path.exists():
        xml_path.unlink()
    sidecar = _S._argv_sidecar(unit)
    if sidecar and sidecar.exists():
        sidecar.unlink()
    pid_path = _S._pid_file(_S._base(unit))
    if pid_path.exists():
        pid_path.unlink()
    return _S._ok(f"uninstalled {task_name}")


def _windows_list_installed() -> list[str]:
    directory = _S._windows_service_dir()
    if not directory.is_dir():
        return []
    return sorted(f"{_S._WINDOWS_TASK_PREFIX}{p.stem}"
                  for p in directory.glob("*.xml") if p.is_file())


def _windows_failed_units(*, run: _S._RunFn | None = None) -> list[str]:
    rc, out = _S._exec2(
        ["schtasks", "/Query", "/FO", "CSV", "/V"], timeout=20, run=run
    )
    if rc != 0:
        return []
    try:
        rows = list(csv.DictReader(io.StringIO(out)))
    except csv.Error:  # noqa: BLE001  # noqa: swallow（schtasks CSV 残缺时按无失败单元处理，不阻断诊断）
        return []
    failed: list[str] = []
    for row in rows:
        normalized = {(k or "").lower(): (v or "") for k, v in row.items()}
        task = normalized.get("taskname") or normalized.get("任务名") or ""
        if not task.lower().startswith(_S._WINDOWS_TASK_PREFIX.lower()):
            continue
        result = normalized.get("last result") or normalized.get("上次结果") or ""
        status = normalized.get("status") or normalized.get("状态") or ""
        try:
            code = int(result)
        except ValueError:  # noqa: swallow（Last Result 非数字时不能判定为失败，跳过该行）
            continue
        # 267011 = SCHED_S_TASK_HAS_NOT_RUN: no execution result yet.
        if code not in (0, 267011) and status.lower() != "running":
            failed.append(task.removeprefix(_S._WINDOWS_TASK_PREFIX))
    return sorted(set(failed))


def _windows_exec_start(unit: str) -> str | None:
    sidecar = _S._argv_sidecar(unit)
    if sidecar and sidecar.is_file():
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            argv = data.get("argv")
            if isinstance(argv, list) and argv:
                return shlex.join(str(x) for x in argv)
        except (json.JSONDecodeError, OSError):  # noqa: swallow（sidecar 损坏时退回解析 XML，不能让 exec_start 抛异常） BLE001
            pass
    xml_path = _windows_xml_path(unit)
    if not xml_path.is_file():
        return None
    try:
        root = ET.parse(xml_path).getroot()
    except ET.ParseError:  # noqa: swallow（任务 XML 损坏时 exec_start 返回 None，调用方按启动命令未知展示）
        return None
    ns = f"{{{_WINDOWS_NS}}}"
    command = root.find(f".//{ns}Exec/{ns}Command")
    arguments = root.find(f".//{ns}Exec/{ns}Arguments")
    parts = []
    if command is not None and command.text:
        parts.append(command.text)
    if arguments is not None and arguments.text:
        parts.append(arguments.text)
    return " ".join(parts) or None


