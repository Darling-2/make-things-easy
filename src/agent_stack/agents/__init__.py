"""agents —— 一个角色一个模块。

分工：
  `session.py`  怎么起一个会话（唯一入口，所有角色共用）
  `shell.py`    统一执行壳：默认 CLI，壳内可换 agent / API
  `drivers/`    壳内后端：cli（Hermes/argv）· http · mailbox · api
  `context.py`  上下文预算与交接触发
  `handoff.py`  交接包生成、交接 agent 派生
  `base.py`     Agent 抽象：把 role/prompt/toolsets/act 收成一个对象
  `<role>.py`   各角色的**提示词与判据**（不写流程）

设计边界：`agents/` 不知道流程。它不知道有 topic、有阶段、有并行工作流。
一个 agent 只回答两件事："我该看什么材料"和"我产出什么形状"。
流程在 `flow/`。这条边界是"能单独测一个 agent"的前提。
"""

from __future__ import annotations

__all__ = ["base", "context", "handoff", "session",
           "assembler", "checker", "executor", "explorer", "manager",
           "planner"]
