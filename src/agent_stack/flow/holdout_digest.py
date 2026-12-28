"""Holdout 验收命令集的确定性摘要（final_verify 与 task_brief 共用）。

独立成模块以避免 `final_verify ↔ task_brief` 的 import 环。
"""
from __future__ import annotations

import hashlib
import json

def holdout_sha256(commands: list[str]) -> str:
    payload = json.dumps(list(commands), ensure_ascii=False,
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
