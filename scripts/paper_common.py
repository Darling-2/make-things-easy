#!/usr/bin/env python3
"""paper-2027 评测器族共享助手（eval_paper / react_baseline / mast_annotate 共用）。

抽出的唯一目的：消灭跨工位逐字重复（lint dup-logic 闸，天花板 0）。
这里只放"纯函数、零业务策略"的小助手；任何带策略的逻辑留在各脚本内。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


def sha256_file(p: Path) -> str:
    """文件 sha256（分块读取，内存常数）。"""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_jsonl_rows(path: str) -> list[dict]:
    """逐行 JSONL 读取（空行跳过）；空文件/无行 → ValueError（fail loud）。"""
    rows: list[dict] = []
    for ln in Path(path).read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rows.append(json.loads(ln))
    if not rows:
        raise ValueError(f"{path} 里没有 run 行")
    return rows
