"""引擎事实源常量与判别（低层，不依赖 quad_runner）。

`quad_runner` 是顶层编排器，而 `intake` / `human_actions` /
`proposal_lineage` 只需要判断 topic 是否 Quad 引擎与 `QUAD_ENGINE` 常量；
把它们放在这里，避免这些低层模块被迫反向导入 `engine_router → quad_runner`。
`engine_router` 原样再导出这些名字，既有引用面不变。
"""
from __future__ import annotations

QUAD_ENGINE = "quad_step_v1"


class LegacyEngineRetiredError(RuntimeError):
    """Topic 不是 Quad 引擎：legacy 已删除，明确拒绝推进。"""


def engine_of(topic) -> str:
    version = str(getattr(topic, "engine_version", "") or "").strip()
    return "quad" if version == QUAD_ENGINE else "legacy"
