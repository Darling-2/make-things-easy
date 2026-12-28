"""Quad 唯一引擎路由。

legacy Unit 引擎（unit_runner）与经典相位机均已删除（用户确认无在跑任务）。
非 Quad Topic 不再被任何推进器接管：step/tree_view 明确抛错，绝不静默
当作完成或空树——账本保留，推进拒绝，原因写清。
"""

from __future__ import annotations

from agent_stack.store.topic import TopicStore
from agent_stack.flow.engine_const import (
    QUAD_ENGINE,
    LegacyEngineRetiredError,
    engine_of,
)


def _require_quad(topic, name: str) -> None:
    if engine_of(topic) != "quad":
        raise LegacyEngineRetiredError(
            f"Topic {name} 的引擎已退役删除"
            f"（engine_version={getattr(topic, 'engine_version', '') or '空'}）："
            "legacy Unit/经典引擎不再存在，只保留账本；"
            "新任务请以 Quad 重新提交")


def step(name: str, *, store: TopicStore | None = None) -> tuple[str, str]:
    store = store or TopicStore()
    _require_quad(store.load(name), name)
    from agent_stack.flow import quad_runner
    return quad_runner.step(name, topics=store)


def tree_view(name: str, *, store: TopicStore | None = None) -> dict:
    store = store or TopicStore()
    _require_quad(store.load(name), name)
    from agent_stack.flow import quad_runner
    return quad_runner.tree_view(name, topics=store)


__all__ = ["QUAD_ENGINE", "LegacyEngineRetiredError", "engine_of",
           "step", "tree_view"]
