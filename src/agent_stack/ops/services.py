"""Cross-platform user service abstraction.

The production control plane used to assume Linux systemd user units.  This
module is the only place that knows how to translate the small service contract
into ``systemctl --user``, ``launchctl`` and Windows Task Scheduler calls.

The design rules are deliberately conservative:

* a failed query is ``None``/unknown, never a confident ``False`` or ``0``;
* action failures return ``(False, reason)`` instead of raising into callers;
* generated unit files are deterministic and idempotent;
* platform-specific code is isolated so the engine and scripts stay small.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from agent_stack.ports import process as _process  # noqa: F401  再导出保面（tests patch S._process.alive）
from agent_stack.runtime.paths import home as _runtime_home

__all__ = [
    "ServiceStatus",
    "available",
    "backend_name",
    "bus_env",
    "diagnose",
    "exec_start",
    "failed_units",
    "has_bus",
    "install",
    "is_active",
    "is_enabled",
    "label",
    "list_installed",
    "main_pid",
    "pid_state",
    "reload",
    "reset_failed",
    "restart",
    "show_property",
    "start",
    "status",
    "stop",
    "unit_file",
    "uninstall",
]

_RunFn = Callable[..., tuple[int, str]]
_UNIT_SUFFIXES = (".service", ".timer", ".path", ".socket", ".target")
_LAUNCHD_PREFIX = "com.agent-stack."
_WINDOWS_TASK_PREFIX = "AgentStack\\"


@dataclass
class ServiceStatus:
    """Normalized service state.

    ``installed``/``enabled``/``active``/``main_pid`` are ``None`` when the
    backend could not be queried.  A known stopped/disabled unit uses
    ``False``/``0``; unknown is never folded into a negative answer.
    """

    unit: str
    backend: str
    installed: bool | None = None
    enabled: bool | None = None
    active: bool | None = None
    main_pid: int | None = None
    detail: str = ""
    substate: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Paths and low-level command execution
# ---------------------------------------------------------------------------


def _home() -> Path:
    return _runtime_home()


def _config_home() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) if xdg else _home() / ".config"


def _systemd_dir() -> Path:
    return _config_home() / "systemd" / "user"


def _launchd_dir() -> Path:
    return _home() / "Library" / "LaunchAgents"


def _logs_dir(base: str, log_dir: str | Path | None = None) -> Path:
    if log_dir is not None:
        path = Path(log_dir)
    elif sys.platform == "darwin":
        path = _home() / "Library" / "Logs" / "agent-stack"
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        root = Path(local) if local else _home() / "AppData" / "Local"
        path = root / "agent-stack" / "logs"
    else:
        path = _home() / ".local" / "state" / "agent-stack" / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _windows_state_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else _home() / "AppData" / "Local"
    return root / "agent-stack"


def _windows_service_dir(*, create: bool = True) -> Path:
    path = _windows_state_root() / "services"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _windows_run_dir(*, create: bool = True) -> Path:
    path = _windows_state_root() / "run"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _pid_file(base: str) -> Path:
    return _windows_run_dir(create=False) / f"{base}.pid"


def _service_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if sys.platform == "linux":
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            uid = os.getuid() if hasattr(os, "getuid") else None
            if uid is not None:
                candidate = Path(f"/run/user/{uid}")
                if candidate.is_dir():
                    runtime = str(candidate)
        if runtime:
            env.setdefault("XDG_RUNTIME_DIR", runtime)
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def _exec(argv: list[str], timeout: float = 15.0,
          env: dict[str, str] | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [str(x) for x in argv],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env or _service_env(),
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _exec2(argv: list[str], timeout: float = 15.0,
           run: _RunFn | None = None,
           env: dict[str, str] | None = None) -> tuple[int, str]:
    if run is not None:
        try:
            # 注入的旧测试 runner 常把第二参命名为 ``t``，必须位置传参，
            # 不能用 timeout= 关键字。
            result = run([str(x) for x in argv], timeout)
        except Exception as exc:  # noqa: BLE001 - injected test/exec boundary
            return -1, f"{type(exc).__name__}: {exc}"
        if isinstance(result, tuple) and len(result) >= 2:
            return int(result[0]), str(result[1] or "")
        return -1, f"invalid runner result: {result!r}"
    rc, out, err = _exec(argv, timeout=timeout, env=env)
    if rc != 0 and err and not out:
        return rc, err
    return rc, out


def _fail(reason: str) -> tuple[bool, str]:
    return False, reason


def _ok(message: str = "ok") -> tuple[bool, str]:
    return True, message


def _command_error(backend: str, argv: list[str], rc: int,
                   out: str, err: str) -> str:
    detail = (err or out or f"exit {rc}").strip().replace("\n", " ")
    return f"{backend} {' '.join(str(x) for x in argv[:3])} failed: {detail}"


# ---------------------------------------------------------------------------
# Unit naming
# ---------------------------------------------------------------------------


def _split_unit(unit: str) -> tuple[str, str]:
    """Return ``(short_base, known_suffix)``.

    Windows task names and macOS reverse-DNS labels are accepted as inputs.
    A path unit (``agent-bridge.path``) keeps its suffix because it is a
    distinct systemd unit kind.
    """
    raw = str(unit or "").strip()
    normalized = raw.replace("\\", "/")
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1]
    if normalized.startswith(_LAUNCHD_PREFIX):
        normalized = normalized[len(_LAUNCHD_PREFIX):]
    for suffix in _UNIT_SUFFIXES:
        if normalized.endswith(suffix):
            return normalized[: -len(suffix)], suffix
    return normalized, ""


def _base(unit: str) -> str:
    return _split_unit(unit)[0]


def label(unit: str, backend: str | None = None) -> str:
    """Canonical backend-specific service identifier.

    ``backend`` is mainly for tests that inject a Linux command runner while
    executing on macOS/Windows.  Production callers use the native backend.
    """
    backend = backend or backend_name()
    base, suffix = _split_unit(unit)
    if backend == "systemd":
        return base + (suffix or ".service")
    if backend == "launchd":
        return _LAUNCHD_PREFIX + base
    if backend == "windows_task":
        return _WINDOWS_TASK_PREFIX + base
    return base


def unit_file(unit: str) -> Path | None:
    """Expected installed unit file path (may not exist yet)."""
    if sys.platform == "linux":
        return _systemd_dir() / label(unit)
    if sys.platform == "darwin":
        return _launchd_dir() / f"{label(unit)}.plist"
    if sys.platform == "win32":
        return _windows_service_dir(create=False) / f"{_base(unit)}.xml"
    return None


def _argv_sidecar(unit: str) -> Path | None:
    if sys.platform != "win32":
        return None
    return _windows_service_dir(create=False) / f"{_base(unit)}.argv.json"


# ---------------------------------------------------------------------------
# Backend availability and bus environment
# ---------------------------------------------------------------------------


def backend_name() -> str:
    if sys.platform == "linux":
        return "systemd"
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform == "win32":
        return "windows_task"
    return "unsupported"


def available() -> tuple[bool, str]:
    backend = backend_name()
    if backend == "systemd":
        if shutil.which("systemctl"):
            return True, ""
        return False, "systemctl not found"
    if backend == "launchd":
        if shutil.which("launchctl"):
            return True, ""
        return False, "launchctl not found"
    if backend == "windows_task":
        if shutil.which("schtasks"):
            return True, ""
        return False, "schtasks not found"
    return False, f"unsupported platform: {sys.platform}"


def has_bus(*, run: _RunFn | None = None) -> bool:
    """Whether the native user service manager is reachable."""
    backend = backend_name()
    if backend == "systemd":
        return _linux_has_bus(run=run)
    if backend in ("launchd", "windows_task"):
        ok, _ = available()
        return ok
    return False


def bus_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for user service commands.

    Linux gets the user runtime socket; other platforms only apply caller
    overrides and never inject a nonexistent systemd socket path.
    """
    env = _service_env()
    if base:
        env.update({str(k): str(v) for k, v in base.items()})
    return env


# ---------------------------------------------------------------------------
# Linux systemd implementation
# ---------------------------------------------------------------------------


def _linux_has_bus(*, run: _RunFn | None = None) -> bool:
    rc, out = _exec2(
        ["systemctl", "--user", "is-system-running"],
        timeout=10,
        run=run,
    )
    if rc == -1:
        return False
    if rc == 0:
        return True
    # "degraded" means the bus answers; a failed unit does not mean the bus is
    # absent.  Connection errors are the only unknown-bus shape.
    text = (out or "").lower()
    if any(x in text for x in (
        "failed to connect", "not defined", "no such file", "dbus",
        "could not be found", "access denied",
    )):
        return False
    return out in (
        "offline", "degraded", "initializing", "stopping",
        "aborted", "maintenance",
    )


def _linux_enabled_state(unit: str, *, run: _RunFn | None = None) -> bool | None:
    name = _linux_label(unit)
    rc, out = _exec2(
        ["systemctl", "--user", "is-enabled", name],
        timeout=10,
        run=run,
    )
    text = (out or "").strip()
    if rc == -1:
        return None
    if not text or any(x in text.lower() for x in (
        "failed to connect", "connection reset", "no such file",
        "not defined", "access denied",
    )):
        return None
    if text in ("enabled", "enabled-runtime", "static", "alias"):
        return True
    if text in ("disabled", "masked", "not-found", "indirect"):
        return False
    # Unknown state output must not be guessed as disabled.
    return None


def _linux_active_state(unit: str, *, run: _RunFn | None = None) -> bool | None:
    name = _linux_label(unit)
    rc, out = _exec2(
        ["systemctl", "--user", "is-active", name],
        timeout=10,
        run=run,
    )
    text = (out or "").strip()
    if rc == -1:
        return None
    if not text or any(x in text.lower() for x in (
        "failed to connect", "connection reset", "no such file",
        "not defined", "access denied",
    )):
        return None
    if text in ("active", "activating", "reloading"):
        return True
    if text in (
        "inactive", "failed", "deactivating", "deactivated", "not-found",
    ):
        return False
    return None


def _linux_show(unit: str, prop: str, *, run: _RunFn | None = None,
                timeout: float = 10.0) -> tuple[int, str]:
    name = _linux_label(unit)
    return _exec2(
        ["systemctl", "--user", "show", "-p", prop, "--value", name],
        timeout=timeout,
        run=run,
    )


def _linux_pid_state(unit: str, *, run: _RunFn | None = None
                     ) -> tuple[int | None, bool]:
    rc, out = _linux_show(unit, "MainPID", run=run)
    if rc != 0:
        return None, False
    text = (out or "").strip()
    if not text or not text.isdigit():
        return None, True
    pid = int(text)
    return (pid if pid > 0 else None), True


def _linux_exec_start(unit: str, *, run: _RunFn | None = None) -> str | None:
    rc, out = _linux_show(unit, "ExecStart", run=run)
    if rc != 0 or not out:
        return None
    return out.strip()


def _linux_label(unit: str) -> str:
    return label(unit, "systemd")


def _linux_unit_file(unit: str) -> Path:
    return _systemd_dir() / _linux_label(unit)


def _systemd_quote(value: str) -> str:
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _linux_unit_content(
    unit: str,
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    log_dir: Path | None,
    description: str,
) -> str:
    name = _linux_label(unit)
    lines = [
        "[Unit]",
        f"Description={description}",
        "After=network.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={cwd}",
    ]
    for key, value in sorted(env.items()):
        lines.append(f"Environment={key}={_systemd_quote(value)}")
    lines += [
        f"ExecStart={shlex.join(argv)}",
        "Restart=on-failure",
        "RestartSec=5",
        "TimeoutStopSec=20",
    ]
    if log_dir is not None:
        base = _base(unit)
        lines += [
            f"StandardOutput=append:{log_dir / f'{base}.out.log'}",
            f"StandardError=append:{log_dir / f'{base}.err.log'}",
        ]
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines)


def _linux_install(
    unit: str,
    argv: list[str],
    *,
    cwd: str | Path,
    env: dict[str, str] | None = None,
    log_dir: str | Path | None = None,
    restart: bool = True,
    description: str = "",
    run: _RunFn | None = None,
) -> tuple[bool, str]:
    if not argv or not all(str(x).strip() for x in argv):
        return _fail("install requires a non-empty argv")
    workdir = Path(cwd).expanduser().resolve()
    if not workdir.is_dir():
        return _fail(f"working directory does not exist: {workdir}")

    base = _base(unit)
    target = _linux_unit_file(unit)
    target.parent.mkdir(parents=True, exist_ok=True)
    effective_env = {
        "PYTHONUNBUFFERED": "1",
        "AGENT_STACK_ROOT": str(workdir),
    }
    src = workdir / "src"
    if (src / "agent_stack").is_dir():
        effective_env["PYTHONPATH"] = str(src)
    effective_env.update(env or {})
    logs = _logs_dir(base, log_dir) if log_dir is not None else None
    content = _linux_unit_content(
        unit, [str(x) for x in argv], workdir, effective_env, logs,
        description or f"agent-stack service {base}",
    )
    target.write_text(content, encoding="utf-8")

    rc, out, err = _exec(
        ["systemctl", "--user", "daemon-reload"], timeout=15
    ) if run is None else (*_exec2(
        ["systemctl", "--user", "daemon-reload"], run=run
    ), "")
    if rc != 0:
        return _fail(_command_error("systemd", ["daemon-reload"], rc, out, err))

    enable_cmd = ["systemctl", "--user", "enable"]
    if restart:
        enable_cmd.append("--now")
    enable_cmd.append(_linux_label(unit))
    rc, out, err = _exec(enable_cmd, timeout=20) if run is None else (
        *_exec2(enable_cmd, run=run), ""
    )
    if rc != 0:
        return _fail(_command_error("systemd", enable_cmd, rc, out, err))
    return _ok(f"installed and enabled {_linux_label(unit)}")


def _linux_action(unit: str, action: str, *, run: _RunFn | None = None
                  ) -> tuple[bool, str]:
    name = _linux_label(unit)
    if action == "start":
        cmd = ["systemctl", "--user", "start", name]
    elif action == "stop":
        cmd = ["systemctl", "--user", "stop", name]
    elif action == "restart":
        cmd = ["systemctl", "--user", "restart", name]
    elif action == "reset-failed":
        cmd = ["systemctl", "--user", "reset-failed", name]
    else:
        return _fail(f"unsupported systemd action: {action}")
    rc, out, err = _exec(cmd, timeout=30) if run is None else (
        *_exec2(cmd, run=run), ""
    )
    if rc != 0:
        return _fail(_command_error("systemd", cmd, rc, out, err))
    return _ok(out or f"{action} {name}")


def _linux_uninstall(unit: str, *, run: _RunFn | None = None
                     ) -> tuple[bool, str]:
    name = _linux_label(unit)
    rc, out, err = _exec(
        ["systemctl", "--user", "disable", "--now", name], timeout=20
    ) if run is None else (*_exec2(
        ["systemctl", "--user", "disable", "--now", name], run=run
    ), "")
    # A missing unit is an idempotent uninstall success.
    if rc != 0 and "not-found" not in f"{out} {err}".lower():
        return _fail(_command_error("systemd", ["disable"], rc, out, err))
    path = _linux_unit_file(unit)
    if path.exists():
        path.unlink()
    reload_rc, reload_out, reload_err = _exec(
        ["systemctl", "--user", "daemon-reload"], timeout=15
    ) if run is None else (*_exec2(
        ["systemctl", "--user", "daemon-reload"], run=run
    ), "")
    if reload_rc != 0:
        return _fail(_command_error(
            "systemd", ["daemon-reload"], reload_rc, reload_out, reload_err
        ))
    return _ok(f"uninstalled {name}")


def _linux_list_installed() -> list[str]:
    directory = _systemd_dir()
    if not directory.is_dir():
        return []
    return sorted(
        p.name for p in directory.iterdir()
        if p.is_file() and p.suffix in _UNIT_SUFFIXES
        and (p.name.startswith("agent-") or p.name.startswith("hermes-"))
    )


def _linux_failed_units(*, run: _RunFn | None = None) -> list[str]:
    rc, out = _exec2(
        ["systemctl", "--user", "list-units", "--state=failed",
         "--no-legend", "--plain"],
        timeout=15,
        run=run,
    )
    if rc != 0:
        return []
    names: list[str] = []
    for line in out.splitlines():
        token = line.strip().split()[0] if line.strip() else ""
        if token and token.endswith((".service", ".timer", ".path", ".socket")):
            names.append(token)
    return sorted(set(names))


# ---------------------------------------------------------------------------
# macOS launchd implementation
# ---------------------------------------------------------------------------


def _mac_uid() -> str:
    return str(os.getuid()) if hasattr(os, "getuid") else str(os.geteuid())


def _mac_label(unit: str) -> str:
    # Explicit backend so cross-backend tests on Windows/Linux still render
    # the launchd identifier instead of the host backend's label.
    return label(unit, "launchd")


def _mac_plist_path(unit: str) -> Path:
    return _launchd_dir() / f"{_mac_label(unit)}.plist"


def _mac_launchctl(args: list[str], *, run: _RunFn | None = None
                   ) -> tuple[int, str, str]:
    cmd = ["launchctl"] + args
    if run is None:
        return _exec(cmd, timeout=15)
    rc, out = _exec2(cmd, run=run)
    return rc, out, ""


def _mac_is_disabled(label_name: str, *, run: _RunFn | None = None
                     ) -> bool | None:
    rc, out, err = _mac_launchctl(
        ["print-disabled", f"gui/{_mac_uid()}"], run=run
    )
    if rc != 0:
        return None
    pattern = re.compile(
        r'^\s*"([^"]+)"\s*=>\s*(disabled|enabled)\b', re.MULTILINE
    )
    for found_label, state in pattern.findall(out):
        if found_label == label_name:
            return state == "disabled"
    # An explicit enabled state is absent means launchd reports it enabled.
    return False


def _mac_print(unit: str, *, run: _RunFn | None = None
               ) -> tuple[int, str, str]:
    return _mac_launchctl(
        ["print", f"gui/{_mac_uid()}/{_mac_label(unit)}"], run=run
    )


def _mac_parse_print(output: str) -> dict[str, Any]:
    state = ""
    pid: int | None = None
    last_exit: int | None = None
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("state ="):
            state = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("pid ="):
            value = stripped.split("=", 1)[1].strip()
            if value.isdigit() and int(value) > 0:
                pid = int(value)
        elif stripped.startswith("last exit code ="):
            value = stripped.split("=", 1)[1].strip()
            if value.lstrip("-").isdigit():
                last_exit = int(value)
    return {"state": state, "pid": pid, "last_exit": last_exit}


def _mac_exec_start(unit: str) -> str | None:
    path = _mac_plist_path(unit)
    if not path.is_file():
        return None
    try:
        data = plistlib.loads(path.read_bytes())
    except Exception:  # noqa: BLE001  # noqa: swallow（生成的 plist 损坏时按无法解析处理，exec_start 返回 None 不抛错）
        return None
    args = data.get("ProgramArguments")
    if not isinstance(args, list) or not args:
        return None
    return shlex.join(str(x) for x in args)


def _mac_write_plist(
    unit: str,
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    log_dir: Path,
) -> Path:
    path = _mac_plist_path(unit)
    path.parent.mkdir(parents=True, exist_ok=True)
    base = _base(unit)
    plist = {
        "Label": _mac_label(unit),
        "ProgramArguments": [str(x) for x in argv],
        "WorkingDirectory": str(cwd),
        "EnvironmentVariables": {str(k): str(v) for k, v in env.items()},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(log_dir / f"{base}.out.log"),
        "StandardErrorPath": str(log_dir / f"{base}.err.log"),
    }
    with path.open("wb") as handle:
        plistlib.dump(plist, handle, fmt=plistlib.FMT_XML)
    return path


def _mac_bootout(unit: str, *, run: _RunFn | None = None
                 ) -> tuple[bool, str]:
    label_name = _mac_label(unit)
    rc, out, err = _mac_launchctl(
        ["bootout", f"gui/{_mac_uid()}/{label_name}"], run=run
    )
    text = f"{out} {err}".lower()
    if rc == 0 or any(x in text for x in (
        "could not find service", "no such process", "no service found",
        "not loaded", "does not exist",
    )):
        return True, "not loaded"
    return _fail(_command_error("launchd", ["bootout"], rc, out, err))


def _mac_install(
    unit: str,
    argv: list[str],
    *,
    cwd: str | Path,
    env: dict[str, str] | None = None,
    log_dir: str | Path | None = None,
    restart: bool = True,
    description: str = "",
    run: _RunFn | None = None,
) -> tuple[bool, str]:
    if not argv or not all(str(x).strip() for x in argv):
        return _fail("install requires a non-empty argv")
    workdir = Path(cwd).expanduser().resolve()
    if not workdir.is_dir():
        return _fail(f"working directory does not exist: {workdir}")

    base = _base(unit)
    logs = _logs_dir(base, log_dir)
    effective_env = {
        "PYTHONUNBUFFERED": "1",
        "AGENT_STACK_ROOT": str(workdir),
    }
    src = workdir / "src"
    if (src / "agent_stack").is_dir():
        effective_env["PYTHONPATH"] = str(src)
    effective_env.update(env or {})
    path = _mac_write_plist(unit, argv, workdir, effective_env, logs)

    # Idempotent reinstall: remove the old loaded instance before bootstrap.
    ok, message = _mac_bootout(unit, run=run)
    if not ok:
        return _fail(message)
    label_name = _mac_label(unit)
    rc, out, err = _mac_launchctl(
        ["bootstrap", f"gui/{_mac_uid()}", str(path)], run=run
    )
    if rc != 0:
        # Already bootstrapped can happen if bootout raced; kickstart is the
        # idempotent recovery path.
        if "already bootstrapped" in f"{out} {err}".lower():
            rc, out, err = _mac_launchctl(
                ["kickstart", "-k", f"gui/{_mac_uid()}/{label_name}"],
                run=run,
            )
        if rc != 0:
            return _fail(_command_error("launchd", ["bootstrap"], rc, out, err))
    if restart:
        rc, out, err = _mac_launchctl(
            ["kickstart", "-k", f"gui/{_mac_uid()}/{label_name}"], run=run
        )
        if rc != 0 and "could not find service" not in f"{out} {err}".lower():
            return _fail(_command_error("launchd", ["kickstart"], rc, out, err))
    return _ok(f"installed and loaded {label_name}")


def _mac_action(unit: str, action: str, *, run: _RunFn | None = None
                ) -> tuple[bool, str]:
    label_name = _mac_label(unit)
    target = f"gui/{_mac_uid()}/{label_name}"
    if action == "start":
        print_rc, print_out, print_err = _mac_print(unit, run=run)
        if print_rc == 0:
            cmd = ["kickstart", target]
        else:
            path = _mac_plist_path(unit)
            if not path.is_file():
                return _fail(f"plist not installed: {path}")
            cmd = ["bootstrap", f"gui/{_mac_uid()}", str(path)]
    elif action == "stop":
        cmd = ["bootout", target]
    elif action == "restart":
        print_rc, _, _ = _mac_print(unit, run=run)
        if print_rc != 0:
            path = _mac_plist_path(unit)
            if not path.is_file():
                return _fail(f"plist not installed: {path}")
            cmd = ["bootstrap", f"gui/{_mac_uid()}", str(path)]
        else:
            cmd = ["kickstart", "-k", target]
    elif action == "reset-failed":
        cmd = ["kickstart", "-k", target]
    else:
        return _fail(f"unsupported launchd action: {action}")

    rc, out, err = _mac_launchctl(cmd, run=run)
    text = f"{out} {err}".lower()
    if rc != 0 and action in ("stop", "start") and any(
        x in text for x in ("could not find service", "no such process",
                            "no service found", "not loaded")
    ):
        return _ok("not loaded")
    if rc != 0:
        return _fail(_command_error("launchd", cmd, rc, out, err))
    return _ok(out or f"{action} {label_name}")


def _mac_uninstall(unit: str, *, run: _RunFn | None = None
                   ) -> tuple[bool, str]:
    ok, message = _mac_bootout(unit, run=run)
    if not ok:
        return _fail(message)
    path = _mac_plist_path(unit)
    if path.exists():
        path.unlink()
    return _ok(f"uninstalled {_mac_label(unit)}")


def _mac_list_installed() -> list[str]:
    directory = _launchd_dir()
    if not directory.is_dir():
        return []
    return sorted(
        p.stem for p in directory.glob(f"{_LAUNCHD_PREFIX}*.plist")
        if p.is_file()
    )


def _mac_failed_units(*, run: _RunFn | None = None) -> list[str]:
    failed: list[str] = []
    for label_name in _mac_list_installed():
        rc, out, _ = _mac_launchctl(
            ["print", f"gui/{_mac_uid()}/{label_name}"], run=run
        )
        if rc != 0:
            continue
        parsed = _mac_parse_print(out)
        # launchd keeps the last exit code even after a successful restart.
        # Only report a job that is not currently running and has a nonzero
        # last result; a running KeepAlive job has recovered.
        if (parsed["state"] != "running" and parsed["last_exit"] not in (None, 0)):
            failed.append(label_name.removeprefix(_LAUNCHD_PREFIX))
    return sorted(set(failed))


# ---------------------------------------------------------------------------
# Unified status and actions
# ---------------------------------------------------------------------------


def _status_linux(unit: str, *, run: _RunFn | None = None) -> ServiceStatus:
    base = _base(unit)
    path = _linux_unit_file(unit)
    installed = path.is_file()
    enabled = _linux_enabled_state(unit, run=run)
    active = _linux_active_state(unit, run=run)
    pid, pid_queried = _linux_pid_state(unit, run=run)
    if not pid_queried and not installed:
        # A query failure while the file is absent is still unknown, but the
        # file itself is a local fact.  Keep installed=True if it exists.
        detail = "systemd status query failed"
    elif active is None or enabled is None or not pid_queried:
        detail = "systemd bus unavailable or output unrecognized"
    elif installed:
        detail = "installed"
    else:
        detail = "unit not installed"
    substate = ""
    if active is True:
        _, raw = _exec2(
            ["systemctl", "--user", "is-active", _linux_label(unit)],
            timeout=10, run=run,
        )
        substate = raw.strip()
    return ServiceStatus(
        unit=base, backend="systemd", installed=installed, enabled=enabled,
        active=active, main_pid=pid if active is True else None,
        detail=detail, substate=substate,
    )


def _status_macos(unit: str, *, run: _RunFn | None = None) -> ServiceStatus:
    base = _base(unit)
    path = _mac_plist_path(unit)
    installed = path.is_file()
    enabled: bool | None = False if not installed else None
    if installed:
        disabled = _mac_is_disabled(_mac_label(unit), run=run)
        enabled = None if disabled is None else not disabled

    active: bool | None = None
    pid: int | None = None
    substate = ""
    detail = "plist not installed"
    # Query launchd even when the plist is absent: it can still be loaded after
    # an external file deletion, and a definite "not found" is different from
    # a backend/permission failure.
    rc, out, err = _mac_print(unit, run=run)
    if rc == 0:
        parsed = _mac_parse_print(out)
        substate = parsed["state"]
        active = parsed["state"] == "running"
        pid = parsed["pid"] if active else None
        detail = "loaded" if active else "not running"
    else:
        text = f"{out} {err}".lower()
        if any(x in text for x in (
            "could not find service", "no such process",
            "no service found", "not loaded", "no such service",
        )):
            active = False
            detail = "not loaded" if installed else "plist not installed"
        else:
            detail = f"launchctl print failed: {(err or out).strip()}"
    return ServiceStatus(
        unit=base, backend="launchd", installed=installed, enabled=enabled,
        active=active, main_pid=pid, detail=detail, substate=substate,
    )


def _status_windows(unit: str, *, run: _RunFn | None = None) -> ServiceStatus:
    base = _base(unit)
    path = _windows_xml_path(unit)
    installed = path.is_file()
    query = _windows_query(unit, run=run)
    enabled = query.get("enabled")
    active: bool | None = None
    pid: int | None = None
    substate = query.get("status", "")
    detail = ""

    if not query["exists"]:
        if query.get("error") == "task not found":
            installed = installed or False
            active = False
            enabled = False if enabled is None else enabled
            detail = "task not registered"
        else:
            detail = query.get("error") or "schtasks query failed"
    else:
        status = (query.get("status") or "").strip()
        if status.lower() == "running":
            pid = _windows_pid(unit)
            if pid is not None:
                active = True
                detail = "running"
            else:
                active = None
                detail = "task reports Running but PID is unavailable or stale"
        elif status.lower() in ("ready", "disabled", "stopped"):
            active = False
            detail = status or "not running"
        else:
            active = None
            detail = f"unrecognized task status: {status!r}"
    return ServiceStatus(
        unit=base, backend="windows_task", installed=installed,
        enabled=enabled, active=active, main_pid=pid, detail=detail,
        substate=substate,
    )


def reload(*, run: _RunFn | None = None) -> tuple[bool, str]:
    """Reload service definitions for the current backend.

    systemd: ``systemctl --user daemon-reload`` (real failure is returned,
    never reported as success). launchd: plists are registered with
    ``bootstrap`` and re-read on ``bootout``/``bootstrap``; Task Scheduler:
    XML is submitted with ``schtasks``. Those backends have no global
    daemon-reload, so the operation is a documented no-op (True) rather than
    a fake failure or a hardcoded Linux command.
    """
    backend = backend_name()
    try:
        if backend != "systemd":
            if backend in ("launchd", "windows_task"):
                return _ok(f"{backend} 无 daemon-reload（单元按注册/提交生效）")
            return _fail(f"unsupported service backend: {backend}")
        cmd = ["systemctl", "--user", "daemon-reload"]
        if run is None:
            rc, out, err = _exec(cmd, timeout=15)
        else:
            rc, out = _exec2(cmd, timeout=15, run=run)
            err = ""
        if rc != 0:
            return _fail(_command_error("systemd", cmd, rc, out, err))
        return _ok("systemd daemon-reload ok")
    except Exception as exc:  # noqa: BLE001 - service boundary returns result
        return _fail(f"reload failed: {type(exc).__name__}: {exc}")


def status(unit: str) -> ServiceStatus:
    """Return normalized status; never raises for a missing backend."""
    base = _base(unit)
    backend = backend_name()
    try:
        if backend == "systemd":
            return _status_linux(unit)
        if backend == "launchd":
            return _status_macos(unit)
        if backend == "windows_task":
            return _status_windows(unit)
    except Exception as exc:  # noqa: BLE001 - status must be a result, not crash
        return ServiceStatus(
            unit=base, backend=backend, installed=None, enabled=None,
            active=None, main_pid=None,
            detail=f"status probe failed: {type(exc).__name__}: {exc}",
        )
    return ServiceStatus(
        unit=base, backend=backend, installed=None, enabled=None,
        active=None, main_pid=None,
        detail=f"unsupported platform: {sys.platform}",
    )


def is_active(unit: str) -> bool:
    """True only when the native backend definitively reports running."""
    return status(unit).active is True


def is_enabled(unit: str) -> bool:
    """True only when the native backend definitively reports enabled."""
    return status(unit).enabled is True


def main_pid(unit: str) -> int | None:
    return status(unit).main_pid


def pid_state(unit: str, *, run: _RunFn | None = None
              ) -> tuple[int | None, bool]:
    """Return ``(pid, queried)``.

    ``queried=False`` means the backend could not answer; callers must not
    interpret the PID as a known stopped process.  The ``run`` injection is
    only used by the Linux implementation/tests.
    """
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_pid_state(unit, run=run)
        st = status(unit)
        if st.active is True:
            # Task Scheduler can report Running while the PID file is stale;
            # that is an unknown PID, not a known stopped process.
            return st.main_pid, st.main_pid is not None
        if st.active is False:
            return None, True
        return None, False
    except Exception:  # noqa: BLE001  # noqa: swallow（后端查询异常时按未能查询处理，调用方不会把未知 PID 当成已停止）
        return None, False


def exec_start(unit: str) -> str | None:
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_exec_start(unit)
        if backend == "launchd":
            return _mac_exec_start(unit)
        if backend == "windows_task":
            return _windows_exec_start(unit)
    except Exception:  # noqa: BLE001  # noqa: swallow（读取启动命令失败时返回 None，展示层按未知处理不伪造）
        return None
    return None


def show_property(unit: str, prop: str, *, run: _RunFn | None = None
                  ) -> str | None:
    """Read a raw systemd property.  Other backends return ``None``."""
    if backend_name() != "systemd":
        return None
    rc, out = _linux_show(unit, prop, run=run)
    return out if rc == 0 else None


def install(
    unit: str,
    *,
    argv: list[str],
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    log_dir: str | Path | None = None,
    restart: bool = True,
    description: str = "",
    run: _RunFn | None = None,
) -> tuple[bool, str]:
    """Install and optionally start a user service.

    ``cwd`` defaults to the current working directory.  ``argv`` is the exact
    command line executed by the service.
    """
    if not argv:
        return _fail("install requires a non-empty argv")
    workdir = Path(cwd or os.getcwd()).expanduser().resolve()
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_install(
                unit, argv, cwd=workdir, env=env, log_dir=log_dir,
                restart=restart, description=description, run=run,
            )
        if backend == "launchd":
            return _mac_install(
                unit, argv, cwd=workdir, env=env, log_dir=log_dir,
                restart=restart, description=description, run=run,
            )
        if backend == "windows_task":
            return _windows_install(
                unit, argv, cwd=workdir, env=env, log_dir=log_dir,
                restart=restart, description=description, run=run,
            )
    except Exception as exc:  # noqa: BLE001 - action boundary
        return _fail(f"{backend} install failed: {type(exc).__name__}: {exc}")
    return _fail(f"unsupported platform: {sys.platform}")


def start(unit: str) -> tuple[bool, str]:
    return _dispatch_action(unit, "start")


def stop(unit: str) -> tuple[bool, str]:
    return _dispatch_action(unit, "stop")


def restart(unit: str) -> tuple[bool, str]:
    return _dispatch_action(unit, "restart")


def reset_failed(unit: str) -> tuple[bool, str]:
    return _dispatch_action(unit, "reset-failed")


def _dispatch_action(unit: str, action: str, *,
                     run: _RunFn | None = None) -> tuple[bool, str]:
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_action(unit, action, run=run)
        if backend == "launchd":
            return _mac_action(unit, action, run=run)
        if backend == "windows_task":
            return _windows_action(unit, action, run=run)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"{backend} {action} failed: {type(exc).__name__}: {exc}")
    return _fail(f"unsupported platform: {sys.platform}")


def uninstall(unit: str) -> tuple[bool, str]:
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_uninstall(unit)
        if backend == "launchd":
            return _mac_uninstall(unit)
        if backend == "windows_task":
            return _windows_uninstall(unit)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"{backend} uninstall failed: {type(exc).__name__}: {exc}")
    return _fail(f"unsupported platform: {sys.platform}")


def list_installed() -> list[str]:
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_list_installed()
        if backend == "launchd":
            return _mac_list_installed()
        if backend == "windows_task":
            return _windows_list_installed()
    except OSError:  # noqa: swallow（枚举已安装服务失败时返回空列表，state/doctor 按未安装显示）
        return []
    return []


def failed_units(*, run: _RunFn | None = None) -> list[str]:
    backend = backend_name()
    try:
        if backend == "systemd":
            return _linux_failed_units(run=run)
        if backend == "launchd":
            return _mac_failed_units(run=run)
        if backend == "windows_task":
            return _windows_failed_units(run=run)
    except Exception:  # noqa: BLE001  # noqa: swallow（failed_units 属诊断增强，后端查询失败时返回空列表不阻断 doctor/状态总览）
        return []
    return []


def diagnose() -> dict[str, Any]:
    """Machine-readable backend diagnostic snapshot."""
    available_ok, available_reason = available()
    installed = list_installed()
    units: list[dict[str, Any]] = []
    for unit in installed:
        try:
            units.append(status(unit).to_dict())
        except Exception as exc:  # noqa: BLE001
            units.append({
                "unit": _base(unit), "backend": backend_name(),
                "installed": None, "enabled": None, "active": None,
                "main_pid": None, "detail": f"status failed: {exc}",
                "substate": "",
            })
    return {
        "backend": backend_name(),
        "available": available_ok,
        "reason": available_reason,
        "has_bus": has_bus(),
        "unit_dir": str(unit_file(installed[0]) if installed else ""),
        "installed": installed,
        "failed": failed_units(),
        "units": units,
    }


# 依赖方向：Windows 实现位于 services_windows.py，本模块在文件尾导入它并
# 调用 _bind_services 注入自身；后者不导入本模块，调用时读属性以保留测试
# patch 面。本模块再导出 Windows 面，保证 services._windows_* 属性面不变。
from . import services_windows as _services_windows  # noqa: E402
from .services_windows import (  # noqa: F401, E402  再导出保面
    _WINDOWS_NS,
    _WINDOWS_TASK_XML_VERSION,
    _windows_sam_user,
    _windows_user,
    _windows_task_name,
    _windows_xml_path,
    _windows_quote,
    _windows_runner_argv,
    _windows_action_arguments,
    _windows_xml,
    _windows_query,
    _windows_pid,
    _windows_install,
    _windows_action,
    _windows_uninstall,
    _windows_list_installed,
    _windows_failed_units,
    _windows_exec_start,
)

_services_windows._bind_services(sys.modules[__name__])
