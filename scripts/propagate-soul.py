#!/usr/bin/env python3
"""propagate-soul.py — 把常驻规则写进每个 profile 的 SOUL.md

为什么要单独一个脚本
--------------------
SOUL.md 是**按 profile 独立**的：`~/.hermes/SOUL.md` 是主 profile，
`~/.hermes/profiles/<name>/SOUL.md` 是各自的。它们不合并。

所以只改全局那份，worker 子 agent 完全看不到——这和"改了 config 忘了同步
profile"是同一个坑。新增 profile 之后也要重跑一次本脚本。

用法
----
    python3 propagate-soul.py            # 写入所有 profile（幂等）
    python3 propagate-soul.py --check    # 只检查，不写
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parent.parent).expanduser()
HERMES = Path(os.environ.get("AGENT_STACK_HOME")
              or Path.home()).expanduser() / ".hermes"

# 规则文件是**可插拔**的：config/soul-*.md，一个文件一条规则。
# 原来写死一个 `soul-reuse-rule.md`，想加第二条规则就得改代码——
# 而"改代码才能加规则"正是这个脚本想避免的事。
# 幂等标记用规则文件里的第一个标题行，正文改了也能认出来。
RULE_GLOB = "soul-*.md"


def targets() -> list[Path]:
    out = [HERMES / "SOUL.md"]
    prof = HERMES / "profiles"
    if prof.is_dir():
        out += [d / "SOUL.md" for d in sorted(prof.iterdir()) if d.is_dir()]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    rules: list[tuple[str, str]] = []          # (幂等标记, 正文)
    for f in sorted((STACK / "config").glob(RULE_GLOB)):
        body = f.read_text(encoding="utf-8").strip()
        marker = next((ln.strip() for ln in body.splitlines()
                       if ln.strip().startswith("#")), "")
        if not marker:
            print(f"  ! {f.name}: 没有标题行，无法做幂等标记，跳过", file=sys.stderr)
            continue
        rules.append((marker, body))
    if not rules:
        print("✗ 没有任何 config/soul-*.md 规则文件", file=sys.stderr)
        return 1

    changed = 0
    for p in targets():
        name = "主 profile" if p.parent == HERMES else p.parent.name
        if not p.exists():
            if args.check:
                print(f"  ! {name}: 没有 SOUL.md")
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("\n\n".join(b for _, b in rules) + "\n", encoding="utf-8")
            print(f"  ✓ {name}: 新建 SOUL.md 并写入 {len(rules)} 条规则")
            changed += 1
            continue

        text = p.read_text(encoding="utf-8", errors="replace")
        missing = [(m, b) for m, b in rules if m not in text]
        if not missing:
            print(f"  · {name}: {len(rules)} 条规则都在，跳过")
            continue
        if args.check:
            print(f"  ! {name}: 缺 {len(missing)} 条规则"
                  f"（{', '.join(m.lstrip('# ') for m, _ in missing)}）")
            continue
        p.write_text(text.rstrip() + "\n\n" +
                     "\n\n".join(b for _, b in missing) + "\n", encoding="utf-8")
        print(f"  ✓ {name}: 追加 {len(missing)} 条规则")
        changed += 1

    if args.check:
        return 0
    print(f"  共更新 {changed} 个 SOUL.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
