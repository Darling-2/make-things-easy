"""Windows Task Scheduler wrapper for a long-running agent-stack process.

The task action is intentionally simple:

1. write the child PID to ``%LOCALAPPDATA%\\agent-stack\\run\\<base>.pid``;
2. append child stdout/stderr to per-service logs;
3. wait for the child and propagate its exit code.

The PID file is removed only when it still belongs to this wrapper's child.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _state_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else Path.home() / "AppData" / "Local"
    return root / "agent-stack"


def pid_path(base: str) -> Path:
    return _state_root() / "run" / f"{base}.pid"


def _parse_args(argv: list[str]) -> tuple[str, Path, list[str]]:
    """Parse ``<base> --log-dir <dir> -- <child>``.

    ``argparse.REMAINDER`` greedily consumes options after the first
    positional, while the required interface places ``--log-dir`` after
    ``base``.  Parse the small fixed grammar manually so the child's own
    ``--`` arguments are never interpreted by this wrapper.
    """
    if not argv:
        raise SystemExit("missing service base")
    base = argv[0]
    rest = list(argv[1:])
    separator_index = next(
        (i for i, token in enumerate(rest) if token == "--"), None
    )
    if separator_index is None:
        options = rest
        command: list[str] = []
    else:
        options = rest[:separator_index]
        command = rest[separator_index + 1:]

    log_dir: str | None = None
    i = 0
    while i < len(options):
        token = options[i]
        if token == "--log-dir":
            if i + 1 >= len(options):
                raise SystemExit("--log-dir requires a value")
            log_dir = options[i + 1]
            i += 2
        elif token.startswith("--log-dir="):
            log_dir = token.split("=", 1)[1]
            i += 1
        else:
            raise SystemExit(f"unknown wrapper argument: {token}")

    if log_dir is None:
        raise SystemExit("missing required --log-dir")
    if not command:
        raise SystemExit("missing child command after --")
    return base, Path(log_dir), command


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    try:
        base, log_dir, command = _parse_args(raw_args)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    log_dir.mkdir(parents=True, exist_ok=True)
    run_dir = _state_root() / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    pid_file = pid_path(base)

    out_path = log_dir / f"{base}.out.log"
    err_path = log_dir / f"{base}.err.log"
    out_handle = None
    err_handle = None
    child: subprocess.Popen | None = None
    written_pid: int | None = None

    try:
        # Line-buffered text files make crash logs visible without waiting for
        # a large buffer to flush.  The task scheduler itself does not provide
        # a convenient per-task stdout file.
        out_handle = out_path.open("a", encoding="utf-8", errors="replace",
                                   buffering=1)
        err_handle = err_path.open("a", encoding="utf-8", errors="replace",
                                   buffering=1)
        child = subprocess.Popen(
            command,
            stdout=out_handle,
            stderr=err_handle,
            cwd=os.getcwd(),
            env=os.environ.copy(),
        )
        written_pid = child.pid
        pid_file.write_text(str(child.pid), encoding="utf-8")
        return int(child.wait())
    except FileNotFoundError as exc:
        message = f"service_runner: command not found: {exc}\n"
        try:
            with err_path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(message)
        except OSError:  # noqa: swallow（日志文件不可写时保留 127 退出码，不再覆盖子进程错误）
            pass
        return 127
    except Exception as exc:  # noqa: BLE001 - propagate a deterministic failure
        message = f"service_runner: failed to start/wait: {type(exc).__name__}: {exc}\n"
        try:
            with err_path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(message)
        except OSError:  # noqa: swallow（错误日志不可写时仍传播原始启动失败退出码）
            pass
        return 1
    finally:
        if written_pid is not None and pid_file.is_file():
            try:
                current = pid_file.read_text(encoding="utf-8").strip()
                if current == str(written_pid):
                    pid_file.unlink()
            except OSError:  # noqa: swallow（PID 文件清理失败不改变子进程退出码）
                pass
        for handle in (out_handle, err_handle):
            if handle is not None:
                try:
                    handle.close()
                except OSError:  # noqa: swallow（关闭日志句柄失败不影响已传播的退出码）
                    pass


if __name__ == "__main__":
    raise SystemExit(main())
