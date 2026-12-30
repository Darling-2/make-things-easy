#!/usr/bin/env python3
"""coverage-gate.py — tests/run-local.py 子进程链的 src/agent_stack 覆盖率采集与只增不减棘轮。

薄壳：核心实现在 `src/agent_stack/apps/coverage_gate.py`（纯 stdlib，执行走
ExecPort）。运行期零第三方依赖；`coverage` 只在 CI 测试步骤临时安装。

用法：
    python3 scripts/coverage-gate.py                       # 采集 + 棘轮（需已装 coverage）
    python3 scripts/coverage-gate.py --from-json cov.json  # 离线评估已有 coverage JSON（零依赖）
    python3 scripts/coverage-gate.py --update-baseline --from-json cov.json  # 显式更新基线
    python3 scripts/coverage-gate.py --help
"""
from __future__ import annotations

import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
# ⚠ 先移除再置顶：editable/.pth 可能把主仓 src 排在 worktree 前面。
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

from agent_stack.apps.coverage_gate import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
