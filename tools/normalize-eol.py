#!/usr/bin/env python3
"""把工作区里的文本文件统一成 LF。修复工具；判定部分被 `tests/test-eol.py` 当闸门复用。

为什么需要：目标环境是 Linux，`.gitattributes` 声明 `eol=lf`，
但 Windows 上的编辑器（和 `Write` 工具）默认写 CRLF。一旦 CRLF 进了
`bin/agent-stack` 的 shebang，运行时就变成：

    env: $'bash\\r': No such file or directory

—— 一个字节的差异让整个 CLI 不可执行，而错误信息完全不提换行符。

用法：
    python tools/normalize-eol.py          # 检查并修复
    python tools/normalize-eol.py --check  # 只检查，有问题退出码 1

`eol=lf` 只在 **git 写出文件时**起作用。我们往树莓派部署走的是 tar/scp，
不经过 git 的换行符转换，所以那一行拦不住任何一次部署——2026-11-04 实测
设备上有 6 个文件是 CRLF，而 `--check` 从来没被任何地方调用过。这就是
"声明了但没人执行"的形状，因此判定抽成 `crlf_files()` 交给测试当闸门。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUFFIXES = {".py", ".sh", ".md", ".json", ".yaml", ".yml", ".service",
            ".path", ".timer", ".toml", ".cfg", ".txt", ".gitkeep"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".localtest",
             "dashboard/vendor"}


def targets(root: Path = ROOT) -> list[Path]:
    out: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix not in SUFFIXES:
            continue
        rel = p.relative_to(root).as_posix()
        if any(rel.startswith(s) or f"/{s}/" in f"/{rel}" for s in SKIP_DIRS):
            continue
        out.append(p)
    # `bin/agent-stack` 没有后缀，单独加
    b = root / "bin" / "agent-stack"
    if b.is_file():
        out.append(b)
    return out


def crlf_files(root: Path = ROOT) -> list[str]:
    """带 CRLF 的文本文件（相对路径）。修复与检查共用这一份判定。

    单独提出来是为了让 `tests/test-eol.py` 能拿同一个函数当闸门用，
    而不是另抄一遍后缀表——两处清单迟早分叉，而分叉的结果是"检查通过、
    文件仍是 CRLF"，那正是这个工具存在的理由要防的事。
    """
    bad: list[str] = []
    for p in targets(root):
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\r\n" in raw:
            bad.append(p.relative_to(root).as_posix())
    return bad


def main(argv: list[str]) -> int:
    check_only = "--check" in argv
    bad: list[Path] = []
    for rel in crlf_files():
        bad.append(rel)
        if not check_only:
            p = ROOT / rel
            p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n"))

    if bad:
        verb = "需要修复" if check_only else "已修复"
        print(f"{verb} {len(bad)} 个文件：")
        for x in bad[:20]:
            print(f"  {x}")
        return 1 if check_only else 0
    print("全部是 LF")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
