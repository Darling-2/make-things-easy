#!/usr/bin/env python3
"""safe_edit.py — 脚本化修改的唯一入口：命中必须恰好一次

为什么必须存在
-------------
我在这个项目里犯过两次同类错误：
  · `t.replace('args.cmd == "pause"', ...)` —— 文件里实际是 `a.cmd`，
    替换**静默不生效**，命令全部 rc=1 且无输出；
  · 引号写错导致 SyntaxError，因为放在 `&&` 链里还中断了后续命令。

裸 `str.replace` 的问题是：**不命中时它不报错**。改代码的人以为改好了。

约定
----
所有脚本化修改都走 `replace_once()`：
  · 命中 0 次 → 抛错（说明假设错了）
  · 命中 >1 次 → 抛错（说明锚点不够唯一，可能改错地方）
  · 恰好 1 次 → 替换并返回新文本

用法
----
    from safe_edit import replace_once
    t = replace_once(text, old, new, label="pause 分支")

命令行（给 shell 用）：
    safe_edit.py --file x.py --old "..." --new "..." [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


class EditError(RuntimeError):
    pass


def replace_once(text: str, old: str, new: str, label: str = "") -> str:
    n = text.count(old)
    if n == 0:
        raise EditError(f"锚点未命中（0 次）{('：' + label) if label else ''}\n"
                        f"  锚点前 60 字：{old[:60]!r}")
    if n > 1:
        raise EditError(f"锚点命中 {n} 次，不够唯一{('：' + label) if label else ''}\n"
                        f"  请扩大上下文再改")
    return text.replace(old, new, 1)


def edit_file(path: Path, old: str, new: str, label: str = "",
              dry_run: bool = False) -> str:
    text = path.read_text(encoding="utf-8")
    out = replace_once(text, old, new, label)
    if not dry_run:
        path.write_text(out, encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(prog="safe_edit")
    ap.add_argument("--file", required=True)
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--label", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    try:
        edit_file(Path(a.file), a.old, a.new, a.label, a.dry_run)
    except EditError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2
    print("✓ 已替换（命中 1 次）" + ("（dry-run，未写盘）" if a.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
