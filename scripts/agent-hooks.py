#!/usr/bin/env python3
"""agent-hooks —— CLI 标准 hook 状态上报器的查看/安装/卸载。

    python3 scripts/agent-hooks.py status
    python3 scripts/agent-hooks.py install  [copilot|codex|all]
    python3 scripts/agent-hooks.py uninstall [copilot|codex|all]

codebuddy 的 hooks 由会话层每轮通过 `--settings` 注入，不需要安装；
copilot 写独立文件 `~/.copilot/hooks/agent-stack.json`；codex 合并进
`~/.codex/hooks.json`（只增删含本脚本标记的条目，保留其它工具条目）。
"""
from __future__ import annotations

import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.ops import agent_hooks as AH  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(AH.main())
