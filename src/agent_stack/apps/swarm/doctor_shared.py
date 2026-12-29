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
# 账本文件面阈值（第三十七批）：扫描窗口与 trigger/push scan 默认
# 一致；警告阈值（10 MiB/50000 行）高于内置轮转阈值
# （8 MiB/10000 行，ledger_rotation），超警告阈说明轮转
# 未生效（被关/配置错误/阈值调得过大/轮转失败），doctor
# 只读不替人搬文件。
LEDGER_SCAN_WINDOW = 2000
LEDGER_WARN_BYTES = 10 * 1024 * 1024
LEDGER_WARN_LINES = 50000
# snapshot 耗时剖面慢面阈值（第五十二批）：依赖面含 Orca/Hermes
# --version 子进程（各 10 秒超时上限）、账本/session 面含文件
# 与 SQLite 扫描，正常应在 1 秒内；超阈逐面 warn 带 remedy，
# 不把慢静默。env AGENT_STACK_DOCTOR_PERF_WARN_MS 可调（慢机/
# 大账本部署放宽），写错/非正数/过大回默认并明说。
PERF_WARN_MS = 1000.0
_PERF_WARN_MS_MAX = 3600000.0
# snapshot JSON 契约版本（第五十三批）：同一版本内只做加法
# （新增面/键），已有键不删不改名不改类型；破坏性变更才升版。
# 无此字段的旧 snapshot 是版本化前遗留形状，见模块头口径。
SNAPSHOT_SCHEMA_VERSION = 1
# 内置轮转段名：.<14位时间戳>.<6位微秒>[-4位序号]，与
# ledger_rotation._ARCHIVE_SUFFIX 同口径（doctor 探测分开
# 计内置段与部署层手工归档）。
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
