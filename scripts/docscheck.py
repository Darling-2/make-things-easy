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
from agent_stack.ops.docscheck import main as _core_main  # noqa: E402


def _measured_counts(stack: Path) -> dict[str, int]:
    """文档计数实测口径（批F）：跟踪文件 / unit 单测 / lint 覆盖文件。

    跟踪文件以 git index 为准（`git ls-files`，含已暂存的新文件）；
    无 git 时退回磁盘文件数不判（返回 -1 跳过该项，避免假红）。
    """
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(stack), "ls-files"],
                             capture_output=True, text=True, timeout=30)
        tracked = len([x for x in out.stdout.splitlines() if x.strip()]) \
            if out.returncode == 0 else -1
    except Exception:  # noqa: BLE001 # noqa: swallow（无 git 环境跳过跟踪计数）
        tracked = -1
    unit = len(list((stack / "tests" / "unit").glob("test_*.py")))
    lint_files = 0
    for d in ("src", "scripts", "bin", "lib", "plugins", "hooks"):
        base = stack / d
        if base.is_dir():
            lint_files += sum(1 for x in base.rglob("*.py")
                              if "__pycache__" not in x.parts)
    return {"tracked": tracked, "unit": unit, "lint": lint_files}


#: 文档计数权威标记（只核这三处"当前口径"，历史流水账数字不核）：
#: (文件, 正则, 实测键, 名称)。标记缺失即红——删标记不能绕过计数闸。
_COUNT_MARKERS = (
    ("docs/PUBLICATION_MANIFEST.md",
     r"当前跟踪文件总数：\*\*(\d+)\*\*", "tracked", "跟踪文件总数"),
    ("docs/TESTING-INVENTORY.md",
     r"`tests/unit/`：\*\*(\d+) 个\*\*", "unit", "tests/unit 单测数"),
    ("docs/TESTING-INVENTORY.md",
     r"lint 覆盖：\*\*(\d+) 个文件\*\*", "lint", "lint 覆盖文件数"),
)


def count_mismatches(stack: Path | None = None) -> list[str]:
    """文档当前计数 vs 磁盘/git 实测；漂移逐条报（批F 文档计数自动化）。"""
    import re
    base = Path(stack) if stack else _HERE.parent
    measured = _measured_counts(base)
    bad: list[str] = []
    for rel, pattern, key, name in _COUNT_MARKERS:
        doc = base / rel
        text = doc.read_text(encoding="utf-8", errors="replace") \
            if doc.is_file() else ""
        m = re.search(pattern, text)
        if not m:
            bad.append(f"{rel} 缺计数标记（{name}）")
        elif measured[key] >= 0 and int(m.group(1)) != measured[key]:
            bad.append(f"{name} 文档写 {m.group(1)}／实测 {measured[key]}"
                       f"（{rel}，更新标记或说明口径）")
    return bad


def main(argv: list[str]) -> int:
    rc = _core_main(argv)
    bad = count_mismatches()
    for b in bad:
        print(f"  ✗ 文档计数漂移：{b}")
    if bad:
        print(f"文档计数：{len(bad)} 项漂移（docscheck 计数闸）")
        return 1
    return rc


def __getattr__(name: str):
    # STACK/HOME 在核心是模块 __getattr__ 动态路径，import * 转发不到；
    # 壳层同样动态转发，不在 import 时冻结一份。
    return getattr(_core, name)

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
