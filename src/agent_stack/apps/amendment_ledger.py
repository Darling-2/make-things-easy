"""任务书修订账本只读层（amendment 与 cockpit 共用，避免 import 环）。"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.store.topic import TopicStore

LEDGER = "amendments.jsonl"


def _path(store: TopicStore, name: str) -> Path:
    return store.dir(name) / LEDGER


def amendments(store: TopicStore, name: str) -> list[dict]:
    try:
        lines = _path(store, name).read_text(
            encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（无账本=从未修订，版本 0 是真实状态）
        return []
    out = []
    for ln in lines:
        if ln.strip():
            try:
                row = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过，其余修订照读）
                continue
            if isinstance(row, dict):
                out.append(row)
    return out
