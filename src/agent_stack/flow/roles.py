"""角色 → 可执行 Agent 的**唯一映射点**。

为什么单独一个模块，而不是留在 `flow/workstream.py` 里：
`workstream.py` 在模块级 import `flow.workspace`，而 workspace 需要 `fcntl`
——于是"派活的角色清单是否闭合"这种纯逻辑问题，只有在 Linux 上才测得动。
把映射点拆出来之后，`tests/unit/test_role_dispatch.py` 在任何平台都能钉住
这条不变量：**规划者能派的名字 == 流程能跑起来的类**。

这条不变量失守过一次，而且是以最难看见的方式：`contracts.AgentRole`、
`roles/scribe.md`、`core.capabilities.ROLE_PROMPTS`、`limits` 的并发表、
`agents.planner.DISPATCHABLE` 五处都写着 scribe，只有映射表里没有；
`agent_for` 于是回落成一个**裸 `Agent()`**，三层深之后 `prompt_body()`
抛裸 `NotImplementedError`（无消息），`scripts/flow.py` 的兜底只印类型名，
journal 里剩一行 `本轮异常（NotImplementedError: ）`。
实测 2026-11-04 06:30:59，topic `wp7e-entrypoints-docs` 的 p4
（`agent="scribe"`）就是这么把一轮打死的。
"""

from __future__ import annotations

import importlib

_RUNNABLE: dict[str, tuple[str, str]] = {
    "assembler": ("agent_stack.agents.assembler", "Assembler"),
    "executor": ("agent_stack.agents.executor", "Executor"),
    "explorer": ("agent_stack.agents.explorer", "Explorer"),
    "planner": ("agent_stack.agents.planner", "Planner"),
}


class UnknownRole(ValueError):
    """规划者派了一个**流程跑不起来**的角色。

    带上角色名和能派清单：这条消息会进工作流的 `note`、进账本，也会被打进
    journal——它是这次事故里唯一缺的那句话。
    """


def runnable_roles() -> tuple[str, ...]:
    """这张表里真能实例化出 Agent 的角色。**规划期的闸用它，不是用枚举。**"""
    return tuple(sorted(_RUNNABLE))


def agent_for(role: str):
    """角色 → Agent 实例。不在表里就抛，不回落成裸 `Agent()`。

    回落等于把"这个角色没实现"推迟到三层深、并且丢掉角色名。加一个角色 =
    往 `_RUNNABLE` 加一行 + 一个 `agents/<role>.py`，别处不用动。
    """
    key = str(role or "executor")
    spec = _RUNNABLE.get(key)
    if spec is None:
        raise UnknownRole(
            f"角色 {key!r} 没有可执行实现；能派：{'、'.join(runnable_roles())}")
    mod_name, cls_name = spec
    try:
        cls = getattr(importlib.import_module(mod_name), cls_name)
    except (ImportError, AttributeError) as exc:
        raise UnknownRole(
            f"角色 {key!r} 登记在表里但加载失败（{mod_name}.{cls_name}）：{exc}"
        ) from exc
    return cls()


__all__ = ["agent_for", "runnable_roles", "UnknownRole"]
