"""swarm doctor 共享常量与小工具（只依赖标准库与 runtime.paths）。

本模块由 `apps/swarm/doctor.py` 拆分而来，供各 doctor_* 子模块复用；
`doctor.py` 仍显式 re-export 这些名字，保持原有公共/测试引用面不变。
"""

from __future__ import annotations

import re
from pathlib import Path

from agent_stack.runtime.paths import config_dir as _paths_config_dir

_TRUTHY = ("1", "on", "true", "yes")
_PANEL_MODES = ("majority", "mixture", "debate")
_MAX_TOPICS_SCAN = 80
LEDGER_SCAN_WINDOW = 2000
LEDGER_WARN_BYTES = 10 * 1024 * 1024
LEDGER_WARN_LINES = 50000
PERF_WARN_MS = 1000.0
_PERF_WARN_MS_MAX = 3600000.0
SNAPSHOT_SCHEMA_VERSION = 1
_BUILTIN_ARCHIVE_SUFFIX = re.compile(r"\.\d{14}\.\d{6}(-\d{4})?$")
_ARCHIVE_SUFFIX = re.compile(
    r"\.\d{14}\.\d{6}(-\d{4})?"
    r"|(\.\d+)+(\.(gz|bz2|xz|zst))?"
    r"|\.\d{4}-\d{2}-\d{2}([.-].*)?"
    r"|\.(gz|bz2|xz|zst)$")


def _raw(env: dict, name: str) -> str:
    return str(env.get(name) or "").strip()


def _truthy(env: dict, name: str) -> bool:
    return _raw(env, name).lower() in _TRUTHY


def _config_path(env: dict, env_name: str, filename: str,
                 config_dir: Path | None) -> Path:
    raw = _raw(env, env_name)
    if raw:
        return Path(raw).expanduser()
    base = config_dir or _paths_config_dir()
    return base / filename
