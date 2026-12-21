#!/usr/bin/env python3
"""Tests for profile_for() from agent-bridge.py.

profile_for(agent: str) -> str
  - 现有 profile 目录 -> 返回 agent 名
  - 不存在           -> 回退到 'default' 并打日志
"""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

# Stub 依赖较重的模块，使 agent-bridge 能在隔离环境里被 import。
# `agent_stack.core` 也要 stub——bridge 顶层 `from agent_stack.core import
# capabilities`，只 stub 父包不够（Python 不会再去找子模块）。
#
# 反过来，**父包 `agent_stack` 不能 stub**：bridge 还有
# `from agent_stack.ops import engine`（"该拉起哪个推进器"的唯一事实源），
# 而 MagicMock 当父包时它的 `__path__` 也是假的，找 `ops` 直接 TypeError。
# ops.engine 只依赖标准库，让它走真 import 更便宜也更诚实。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
for _mod in [
    "agent_stack.core",
    "agent_stack.core.capabilities",
    "agent_stack.ports",
    "agent_stack.ports.exec",
    "sandbox",
    "agent_communication",
    "topic",
    "delegation",
    "scheduler",
]:
    sys.modules.setdefault(_mod, MagicMock())

# profile_for() 只看 ~/.hermes/profiles/<agent> 是否存在。测试用临时 HOME
# 自己造 worker/life，这样不依赖跑测试那台机器的 profile，worktree 里也能过。
_FAKE_HOME = Path(tempfile.mkdtemp())
for _name in ("worker", "life"):
    (_FAKE_HOME / ".hermes" / "profiles" / _name).mkdir(parents=True)
os.environ["HOME"] = str(_FAKE_HOME)
# Windows 的 Path.home() 认 USERPROFILE，不认 HOME：只设 HOME 会让这个
# 夹具在 Windows 上仍指向真实用户目录（profile_for 于是永远找不到 worker）。
os.environ["USERPROFILE"] = str(_FAKE_HOME)
# home 路径收敛后 profile_for 走 paths.hermes_dir()，认 AGENT_STACK_HOME
# 优先于 HOME（run-local 隔离注入它）；不钉住就会读隔离 home 而非夹具。
os.environ["AGENT_STACK_HOME"] = str(_FAKE_HOME)

import importlib.util

_BRIDGE = Path(__file__).resolve().parent.parent / "scripts" / "agent-bridge.py"
_spec = importlib.util.spec_from_file_location("agent_bridge", _BRIDGE)
_m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_m)

profile_for = _m.profile_for


def test_normal_profile_generation():
    """正常 profile 生成：已有 profile 目录返回同名。"""
    assert profile_for("worker") == "worker", \
        f"worker -> {profile_for('worker')!r}"
    assert profile_for("life") == "life", \
        f"life -> {profile_for('life')!r}"


def test_empty_input_default_value():
    """未知角色落到 'worker'，不再落到内置 default。

    依据：`~/.hermes/profiles/` 里没有 default 目录，它是 hermes 的内置配置，
    sync-profile.py 只写真实存在的 profile。落到内置配置上等于这个会话
    拿不到限额面板的 turns/auxiliary/fallback_providers——是静默降级。
    """
    assert profile_for("nonexistent_agent_xyz") == "worker", \
        f"nonexistent -> {profile_for('nonexistent_agent_xyz')!r}"


def test_no_worker_falls_back_to_builtin():
    """连 worker 都没有时退回内置 default，但这是明说的兜底路径。"""
    empty_home = Path(tempfile.mkdtemp())
    (empty_home / ".hermes" / "profiles").mkdir(parents=True)
    old_home = os.environ["HOME"]
    old_profile = os.environ.get("USERPROFILE", "")
    try:
        os.environ["HOME"] = str(empty_home)
        os.environ["USERPROFILE"] = str(empty_home)
        os.environ["AGENT_STACK_HOME"] = str(empty_home)
        assert profile_for("whoever") == "default", \
            f"no worker profile -> {profile_for('whoever')!r}"
    finally:
        os.environ["HOME"] = old_home
        os.environ["USERPROFILE"] = old_profile
        os.environ["AGENT_STACK_HOME"] = str(_FAKE_HOME)


def test_exception_input_handling():
    """异常输入处理：非法/空字符串不抛异常，返回合理值。"""
    result = profile_for("")
    assert result in ("", "worker", "default"), f"empty-string -> {result!r}"

    # 给个包含特殊字符的名字，也不应崩溃，只会回退到 worker
    assert profile_for("../etc/passwd") == "worker", \
        f"traversal -> {profile_for('../etc/passwd')!r}"


if __name__ == "__main__":
    test_normal_profile_generation()
    test_empty_input_default_value()
    test_no_worker_falls_back_to_builtin()
    test_exception_input_handling()
    print("All assertions passed")
