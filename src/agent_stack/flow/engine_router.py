"""按 Topic.engine_version 选择执行引擎；旧在飞任务不迁移状态。"""

from __future__ import annotations

from agent_stack.contracts import FlowAction
from agent_stack.store.topic import TopicStore


QUAD_ENGINE = "quad_step_v1"
LEGACY_UNIT_ENGINE = "unit_runner_v1"


def engine_of(topic) -> str:
    version = str(getattr(topic, "engine_version", "") or "").strip()
    if version == QUAD_ENGINE:
        return "quad"
    if str(getattr(topic, "unit_id", "") or "").strip():
        return "legacy_unit"
    return "legacy_classic"


def step(name: str, *, store: TopicStore | None = None) -> tuple[str, str]:
    store = store or TopicStore()
    topic = store.load(name)
    engine = engine_of(topic)
    if engine == "quad":
        from agent_stack.flow import quad_runner
        return quad_runner.step(name, topics=store)
    if engine == "legacy_unit":
        from agent_stack.flow import unit_runner
        # **必须把调用方的 store 传下去。** 用裸 `unit_runner.step(name)` 时
        # 它会自己新建 TopicStore()，注入型调用方（测试 / 多 home / 运维脚本）
        # 看到的是两份账本：路由在一份上，推进写到另一份（甚至真实 ~/topics）。
        return unit_runner.step(
            name, unit_runner.default_context(name, store=store))
    return FlowAction.DONE.value, "经典 Topic 不参与 Unit 引擎"


def tree_view(name: str, *, store: TopicStore | None = None) -> dict:
    store = store or TopicStore()
    topic = store.load(name)
    if engine_of(topic) == "quad":
        from agent_stack.flow import quad_runner
        return quad_runner.tree_view(name, topics=store)
    from agent_stack.flow import unit_runner
    return unit_runner.tree_view(name, store=store)


__all__ = ["QUAD_ENGINE", "LEGACY_UNIT_ENGINE", "engine_of", "step", "tree_view"]
