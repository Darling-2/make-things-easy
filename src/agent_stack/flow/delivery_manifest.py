"""交付包路径与 manifest 读取（供 deliverables / delivery_standard 共用）。

把路径与只读清单读取放在最底层，避免 `delivery_standard` 为读一份
manifest 反向依赖整个交付收集模块，形成 import cycle。
"""
from __future__ import annotations

import os
from pathlib import Path

from agent_stack.runtime.paths import home as _home
from agent_stack.store.jsonio import read_json

#: 机器清单文件名
MANIFEST = "manifest.json"


def root() -> Path:
    """交付物根。AGENT_STACK_DELIVERABLES 供测试/多 home 隔离。"""
    return Path(os.environ.get("AGENT_STACK_DELIVERABLES")
                or (_home() / "deliverables"))


def delivery_dir(topic: str) -> Path:
    return root() / str(topic or "").strip()


def load_manifest(topic: str) -> dict | None:
    d = read_json(delivery_dir(topic) / MANIFEST, None)
    return d if isinstance(d, dict) else None