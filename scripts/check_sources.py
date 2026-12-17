#!/usr/bin/env python3
"""来源质量检查 —— 开放型交付的"发现"闸门。

不是判"文章写得好不好"，而是判**有没有真的看过外部世界**：
  · 至少 N 个真实 URL（不是 example.com / github.com/user/repo）；
  · 至少 N 个不同域名（防止一个站点复制五条链接冒充五个来源）；
  · 至少 N 行"同类产品/竞品"记录（表格行或列表行带 URL）；
  · 文件里必须出现本项目名（默认 agent-stack），防止把上游 Hermes 的
    数据当成本项目基线。

用法：
  python3 scripts/check_sources.py docs/research/landscape.md \
      --min-products 3 --min-urls 6 --min-domains 3 --require-text agent-stack
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+", re.I)
_BAD_RE = re.compile(
    r"\bexample\.(com|org|net)\b|"
    r"github\.com/(user|example|your[-_]?name)/|"
    r"\bTODO\b|\bFIXME\b|\bPLACEHOLDER\b|"
    r"\{[A-Za-z_][A-Za-z0-9_]*\}",
    re.I)


def _urls(text: str) -> list[str]:
    out = []
    for u in _URL_RE.findall(text):
        u = u.rstrip(".,;:!?)]}>'\"")
        if _BAD_RE.search(u):
            continue
        out.append(u)
    return out


def _domain(url: str) -> str:
    try:
        return url.split("://", 1)[1].split("/", 1)[0].lower()
    except IndexError:
        return ""


def _product_rows(text: str) -> int:
    """带 URL 的表格行/列表行，按 URL 去重。"""
    seen = set()
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if not (s.startswith(("-", "*", "|")) or s.startswith("+")):
            continue
        for u in _urls(s):
            seen.add(u)
    return len(seen)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--min-products", type=int, default=3)
    ap.add_argument("--min-urls", type=int, default=6)
    ap.add_argument("--min-domains", type=int, default=3)
    ap.add_argument("--require-text", action="append", default=[])
    args = ap.parse_args(argv)

    p = Path(args.path)
    if not p.is_file():
        print(f"FAIL: 文件不存在：{p}")
        return 1
    text = p.read_text(encoding="utf-8", errors="replace")
    urls = _urls(text)
    domains = {_domain(u) for u in urls if _domain(u)}
    products = _product_rows(text)
    errs = []
    if len(urls) < args.min_urls:
        errs.append(f"真实 URL {len(urls)} < {args.min_urls}")
    if len(domains) < args.min_domains:
        errs.append(f"不同域名 {len(domains)} < {args.min_domains}")
    if products < args.min_products:
        errs.append(f"同类产品记录 {products} < {args.min_products}")
    for need in args.require_text:
        if need and need.lower() not in text.lower():
            errs.append(f"缺少必需文本：{need}")
    if _BAD_RE.search(text):
        m = _BAD_RE.search(text)
        errs.append(f"含占位/示例内容：{m.group(0)}")

    if errs:
        print("FAIL: " + "；".join(errs))
        print(f"stats: urls={len(urls)} domains={len(domains)} products={products}")
        return 1
    print(f"PASS: urls={len(urls)} domains={len(domains)} products={products}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
