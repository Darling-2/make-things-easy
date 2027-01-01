"""paths.py — 根路径的唯一推导处（stack 仓库根 / life 根）。

为什么单独一个模块
------------------
`_stack_root()` 曾在 agents/base.py、agents/session.py、flow/workspace.py
三份逐字相同；`_life()` 曾在 flow/discovery.py、scripts/freeze_benchmark.py、
scripts/self_evolve.py 三份逐字相同。路径推导出错不会爆炸，只会
"写到别的目录去了"这种静默漂移——而新文件里再写一遍同款推导，正是
长期开发失控的第三类根源（重复逻辑）的实锤（2026-11-15 审计：
全仓 21 组逐字重复函数，本模块消掉其中两组）。

叶子模块：只依赖标准库，任何层都可以 import。

环境变量与**唯一优先级**（全仓配置路径都必须走这里，禁止再写
`Path(__file__).resolve().parents[N] / "config" / ...`——层级数随文件
深度变化，v6.80.1 的 drivers parents[3] 事故就是这么来的；而且那种
写法不认 env，`bin/agent-stack` 注入的 AGENT_STACK_ROOT 指向另一棵树时
会与走 stack_root() 的模块读到两份配置）：
  AGENT_STACK_ROOT     —— 显式指定仓库根（worktree 测试用它指向被测副本）
  AGENT_STACK_HOME     —— 个人目录根（默认 ~），只管 life/topics 等个人
                          目录，**不单独决定仓库根**：克隆到任意目录时
                          仓库根由源码树位置决定（旧 config.py 曾把
                          HOME 设了就推成 <home>/agent-stack，与本模块
                          分叉，已删）。隔离测试必须同时钉 ROOT
                          （tests/_fixtures.tmp_home 的既有约定）。
  AGENT_STACK_LIFE_DIR —— life 目录显式指定

仓库根优先级：AGENT_STACK_ROOT > 源码树（以 config/frozen.json 为标记；
pip 安装布局下源码树标记不存在）> <home>/agent-stack。
"""
from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    """个人目录根：AGENT_STACK_HOME 优先，否则用户主目录。"""
    return Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()


_SOURCE_ROOT: Path | None = None


def _source_root() -> Path:
    """源码树根（本文件位置决定，进程内不变）。

    `Path.resolve()` 每调用都对整条路径逐段 lstat，Windows 上尤其贵；
    config_dir 是全仓热路径（选路一次上万次），只许算一次。env 显式
    指定仍每调用求值，测试隔离改 env 立刻生效的契约不变。
    """
    global _SOURCE_ROOT
    if _SOURCE_ROOT is None:
        _SOURCE_ROOT = Path(__file__).resolve().parents[3]
    return _SOURCE_ROOT


def stack_root() -> Path:
    """agent-stack 仓库根：显式 env > 源码树 > <home>/agent-stack。

    源码树回退避免在任意 clone/worktree 里把冻结清单等安全配置读成
    不存在；旧 fail-open 曾把这个路径错误长期掩盖成“没有冻结区”。
    """
    explicit = os.environ.get("AGENT_STACK_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    source_root = _source_root()
    if (source_root / "config" / "frozen.json").is_file():
        return source_root
    return home() / "agent-stack"


def life_dir() -> Path:
    """life 目录：AGENT_STACK_LIFE_DIR 显式指定，否则 <home>/life。"""
    return Path(os.environ.get("AGENT_STACK_LIFE_DIR")
                or (home() / "life")).expanduser()


def config_dir() -> Path:
    """config/ 目录：仓库根的唯一推导（见模块头优先级）。调用时求值，
    进程内改 env（测试隔离）立刻生效，不冻结在 import 时刻。"""
    return stack_root() / "config"


def config_file(name: str) -> Path:
    """config/<name>：所有配置文件的唯一路径入口。"""
    return config_dir() / name


def hermes_dir() -> Path:
    """Hermes 个人目录 <home>/.hermes：调用时求值认 AGENT_STACK_HOME，
    不许各模块 import 时 Path.home() 冻结（隔离环境会读真 ~/.hermes）。"""
    return home() / ".hermes"


def autonomous_dir() -> Path:
    """自治运行时根（消息队列、state、logs），自包含在 AGENT_STACK_HOME 下。"""
    return hermes_dir() / "autonomous"


def topics_dir() -> Path:
    """topics 根 <home>/topics（同上，调用时求值）。"""
    return home() / "topics"


def life_json_state(life: Path | str | None = None):
    """Construct the file-backed life state for an explicit or default dir."""
    from agent_stack.ports.state import JsonState
    return JsonState(Path(life) if life else life_dir())
