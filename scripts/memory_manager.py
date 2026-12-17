#!/usr/bin/env python3
"""长期记忆库管理（用户口径 2026-11-14：系统要有自己的长期记忆库与管理）。

knowledge/ 是系统的长期记忆：教训、好奇、领域事实、系统状态卡。本工具
提供四项管理能力（全部只读或写派生文件，不碰记忆条目本体）：

  --index    生成/刷新 INDEX.md（标题/字数，按日期倒序）
  --search K [K…]   关键词检索（标题+正文，输出命中行）
  --stale    陈旧检测：条目正文引用的 scripts/xxx.py、tests/xxx.py
             是否还存在（orphan 检测——知识库里的"它还有价值吗"类条目
             依赖这个判断）
  --stats    记忆库统计（总量/类型分布/最旧最新/字数）

条目命名约定：YYYYMMDD-HHMM-<slug>.md（slug 里 kind 前缀：domain/skill/
orphan/curiosity…）。STATUS.md（系统状态卡）由 flow 启动时刷新，不在
本工具职责内。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KNOWLEDGE = Path(os.environ.get("AGENT_STACK_KNOWLEDGE")
                 or (Path(os.environ.get("AGENT_STACK_LIFE_DIR")
                          or (Path(os.environ.get("AGENT_STACK_HOME")
                              or Path.home()) / "life")) / "knowledge"))


def _entries() -> list[Path]:
    return sorted(KNOWLEDGE.glob("*.md"))


def _title(text: str) -> str:
    for ln in text.splitlines():
        if ln.startswith("#"):
            return ln.lstrip("# ").strip()
    return "（无标题）"


def cmd_index() -> int:
    rows = []
    for f in _entries():
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（读不出一个记忆条目就少一条索引行：索引每次 --index 全量重建，不会带病扩散）
            continue
        rows.append((f.name, _title(text), len(text)))
    rows.sort(reverse=True)
    out = ["# 记忆库索引（自动生成，勿手改）\n",
           f"条目 {len(rows)} 个 · 生成工具 scripts/memory_manager.py --index\n",
           "| 文件 | 标题 | 字数 |", "|---|---|---|"]
    for name, title, size in rows:
        out.append(f"| [{name}]({name}) | {title[:60]} | {size} |")
    (KNOWLEDGE / "INDEX.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"INDEX.md 已生成（{len(rows)} 条目）")
    return 0


def cmd_search(terms: list[str]) -> int:
    hits = 0
    for f in _entries():
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（读不出条目就跳过搜索：少搜一个文件，不影响其余条目的命中结果）
            continue
        for i, ln in enumerate(text.splitlines(), 1):
            if all(t.lower() in ln.lower() or t.lower() in text.lower()
                   for t in terms):
                print(f"  {f.name}:{i}: {ln.strip()[:120]}")
                hits += 1
                if hits >= 40:
                    print("  …（截断）")
                    return 0
    print(f"命中 {hits} 行（terms={terms}）")
    return 0


def cmd_stale() -> int:
    stale = 0
    for f in _entries():
        if f.name == "INDEX.md":
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（读不出条目跳过陈旧检查：该条目本次漏检、下次扫描再补，此命令只读无副作用）
            continue
        for m in re.finditer(r"(scripts|tests)/[\w\-]+\.py", text):
            ref = m.group(0)
            if not (ROOT / ref).is_file():
                print(f"  陈旧引用：{f.name} → {ref}")
                stale += 1
    print(f"陈旧引用 {stale} 处（引用的脚本/测试已不存在——条目该更新了）")
    return 0


def cmd_stats() -> int:
    kinds: dict[str, int] = {}
    total = 0
    newest = oldest = ""
    for f in _entries():
        if f.name == "INDEX.md":
            continue
        total += 1
        m = re.match(r"\d{8}-\d{4}-([\w]+)-", f.name)
        kind = m.group(1) if m else "other"
        kinds[kind] = kinds.get(kind, 0) + 1
        day = f.name[:8]
        if not oldest or day < oldest:
            oldest = day
        if day > newest:
            newest = day
    print(f"条目 {total} ｜ 类型分布 {kinds} ｜ 最早 {oldest} ｜ 最新 {newest}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", action="store_true")
    ap.add_argument("--search", nargs="+")
    ap.add_argument("--stale", action="store_true")
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args()
    if a.index:
        return cmd_index()
    if a.search:
        return cmd_search(a.search)
    if a.stale:
        return cmd_stale()
    if a.stats:
        return cmd_stats()
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
