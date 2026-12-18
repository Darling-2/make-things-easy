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

环境变量（与历史行为逐字一致，一个都没改）：
  AGENT_STACK_ROOT     —— 显式指定仓库根（worktree 测试用它指向被测副本）
  AGENT_STACK_HOME     —— 个人目录根（默认 ~）；stack 仓库与 life 都在它下面
  AGENT_STACK_LIFE_DIR —— life 目录显式指定
"""
from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    """个人目录根：AGENT_STACK_HOME 优先，否则用户主目录。"""
    return Path(os.environ.get("AGENT_STACK_HOME") or Path.home())


def stack_root() -> Path:
    """agent-stack 仓库根：显式 env > 源码树 > <home>/agent-stack。

    源码树回退避免在任意 clone/worktree 里把冻结清单等安全配置读成
    不存在；旧 fail-open 曾把这个路径错误长期掩盖成“没有冻结区”。
    """
    explicit = os.environ.get("AGENT_STACK_ROOT")
    if explicit:
        return Path(explicit)
    source_root = Path(__file__).resolve().parents[3]
    if (source_root / "config" / "frozen.json").is_file():
        return source_root
    return home() / "agent-stack"


def life_dir() -> Path:
    """life 目录：AGENT_STACK_LIFE_DIR 显式指定，否则 <home>/life。"""
    return Path(os.environ.get("AGENT_STACK_LIFE_DIR") or (home() / "life"))
