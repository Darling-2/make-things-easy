#!/usr/bin/env python3
"""docscheck.py — 兼容薄壳。核心住在 src/agent_stack/ops/docscheck.py。

为什么要搬
----------
2026-10 从 life.py 抽出来成为 scripts 叶子；2026-11-15 终审材料
（final_review → ops/hygiene.scan_workspace）也要用 stale-doc 检查，
而 **src 不能反向 import scripts**（test-architecture 的分层锁）——
所以核心晋升到 src/agent_stack/ops/，这里转发全部旧名字，
旧导入方（life / explorer / hygiene / test-autonomy-hardening 的
`docscheck.STACK` 断言）一行不用改。
"""
from __future__ import annotations

import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
# ⚠ 先移除再置顶（与 lint.py 同一教训）：.pth 已把主仓 src 追加在末尾时，
# "已在就跳过"的守卫会放弃置顶，主仓排在 worktree editable 之后被劫持
# （2026-11-16 实锤）。
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

# 通配转发：核心在 ops 层继续长出新检查（如 stale_source_docs）时，
# 旧导入方自动跟上——显式清单式转发会在每次核心加函数时漏一个
# （2026-11-16 实锤：hygiene 调 docscheck.stale_source_docs 被 AttributeError 绊倒）。
from agent_stack.ops import docscheck as _core  # noqa: E402
from agent_stack.ops.docscheck import *  # noqa: E402,F401,F403  转发旧名
from agent_stack.ops.docscheck import main  # noqa: E402,F401  下划线外仍确保 main 可用


def __getattr__(name: str):
    # STACK/HOME 在核心是模块 __getattr__ 动态路径，import * 转发不到；
    # 壳层同样动态转发，不在 import 时冻结一份。
    return getattr(_core, name)

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
