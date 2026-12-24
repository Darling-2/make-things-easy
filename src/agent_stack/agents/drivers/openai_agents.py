"""openai_agents —— OpenAI Agents SDK 作可选执行后端。

定位：与 cli / http / mailbox / api 并列的一种 driver，让一个 Unit
可以跑在 Agents SDK（openai/openai-agents-python，MIT，OpenAI Swarm
的官方生产后继）上。它是**可选依赖**：模块 import 时不 import SDK，
核心零依赖定位不受影响；只有配置里显式选了这个 driver 且真正 run
时才惰性 import，缺失就明确失败并给出安装命令，绝不静默换一家
执行、绝不伪造结果。

为什么只作 driver、不作编排层：SDK 的 handoff 是模型驱动的自由
转移，本项目的权威在控制面（拆分/预算/验证/合并/交付）。所以
handoff 在这里被关进一轮 driver 调用内部——转移只影响"这一轮
谁在说话"，不等于 Unit 完成，更不等于交付；轮次结果仍要过
确定性验证与独立 checker。配置了 handoffs 才建，不配就没有。

配置（config/agents.json 的驱动条目，注册见 drivers/__init__.py）::

    {"type": "openai_agents", "model": "gpt-...",
     "agent_name": "executor",            # 可选，默认用角色名
     "instructions": "……",                # 可选，追加到角色说明后
     "handoffs": [{"name": "reviewer",    # 可选，driver 内转移目标
                   "instructions": "……", "model": "…"}],
     "max_turns": 10,                     # 可选，SDK 轮次上限
     "api_key_env": "OPENAI_API_KEY"}     # 可选，只查存在性不读值进日志

密钥口径：SDK 自己读环境变量，本模块不持有、不记录密钥值；
`api_key_env` 只做存在性预检，让"没配密钥"在发请求前就明确失败，
而不是等 SDK 抛一串堆栈。模型端点不内置：用 SDK 默认或其环境
变量配置（与 http driver"不替调用方猜供应商"同一口径）。

已知限制（未联调项，见交付报告）：真 SDK 未在本仓环境实跑；
`RunRequest.timeout` 无法强制中断同步的 `Runner.run_sync`，
超时只能靠 SDK 自身与调用方预算闸，meta 里如实标注。
"""
from __future__ import annotations

import json
import os
import time

from agent_stack.agents.drivers.base import RunRequest, RunResult

INSTALL_HINT = "pip install openai-agents"


class OpenAIAgentsDriver:
    """Agents SDK 驱动。构造参数来自 config/agents.json 的驱动条目。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.model = str(opts.get("model") or "").strip()
        self.agent_name = str(opts.get("agent_name") or "").strip()
        self.instructions = str(opts.get("instructions") or "")
        raw_handoffs = opts.get("handoffs") or []
        self.handoffs = [h for h in raw_handoffs if isinstance(h, dict)] \
            if isinstance(raw_handoffs, list) else []
        try:
            self.max_turns = max(1, int(opts.get("max_turns") or 10))
        except (TypeError, ValueError):  # noqa: swallow（坏配置回落默认轮次，不砸会话）
            self.max_turns = 10
        self.api_key_env = str(opts.get("api_key_env") or "").strip()

    # ── 构造 SDK Agent ──────────────────────────────────────────
    def _agent(self, sdk, req: RunRequest):
        instructions = (
            f"你是本系统的一个执行角色（role={req.role}）。"
            f"工作目录：{req.cwd}。只完成下面这一轮任务并给出结果；"
            "你的输出会被控制面独立验证，自报完成不算证据。")
        if self.instructions:
            instructions += "\n" + self.instructions
        handoffs = []
        for h in self.handoffs:
            hname = str(h.get("name") or "").strip()
            if not hname:
                continue
            handoffs.append(sdk.Agent(
                name=hname,
                instructions=str(h.get("instructions") or ""),
                model=str(h.get("model") or "").strip() or None))
        return sdk.Agent(
            name=self.agent_name or req.role or "agent",
            instructions=instructions,
            model=(req.model or self.model) or None,
            handoffs=handoffs)

    def run(self, req: RunRequest) -> RunResult:
        t0 = time.monotonic()
        if self.api_key_env and not os.environ.get(self.api_key_env):
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=(f"环境变量 {self.api_key_env} 未设置："
                       "Agents SDK driver 需要它提供 API 密钥"),
                meta={"driver": "openai_agents", "api_key_missing": True})
        try:
            import agents as sdk
        except ImportError:
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=(f"OpenAI Agents SDK 未安装（可选依赖）：{INSTALL_HINT}；"
                       "未静默换用其他 driver"),
                meta={"driver": "openai_agents", "sdk_missing": True})
        try:
            agent = self._agent(sdk, req)
            result = sdk.Runner.run_sync(agent, req.prompt,
                                         max_turns=self.max_turns)
        except Exception as exc:  # noqa: BLE001  # SDK 异常映射为明确失败，不冒泡砸流程
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=f"Agents SDK 运行失败：{type(exc).__name__}: {exc}",
                meta={"driver": "openai_agents"})
        out = getattr(result, "final_output", "")
        if not isinstance(out, str):
            try:
                out = json.dumps(out, ensure_ascii=False)
            except (TypeError, ValueError):  # noqa: swallow（非 JSON 输出转 str 留痕）
                out = str(out)
        tin, tout, usage_known = self._usage(result)
        last = getattr(result, "last_agent", None)
        meta = {"driver": "openai_agents",
                "usage_known": usage_known,
                "timeout_enforced": False,
                "final_agent": str(getattr(last, "name", "") or "")}
        if not out.strip():
            return RunResult(rc=1, out=out, model=req.model or self.model,
                             input_tokens=tin, output_tokens=tout,
                             elapsed=time.monotonic() - t0,
                             error="Agents SDK 返回空输出", meta=meta)
        return RunResult(rc=0, out=out, model=req.model or self.model,
                         input_tokens=tin, output_tokens=tout,
                         elapsed=time.monotonic() - t0, meta=meta)

    @staticmethod
    def _usage(result) -> tuple:
        """读 SDK usage。读不到写 0 且 usage_known=False，不编数。"""
        usage = getattr(getattr(result, "context_wrapper", None),
                        "usage", None)
        if usage is None:
            return 0, 0, False
        try:
            tin = int(getattr(usage, "input_tokens", 0) or 0)
            tout = int(getattr(usage, "output_tokens", 0) or 0)
        except (TypeError, ValueError):  # noqa: swallow（坏用量当未知，不编数）
            return 0, 0, False
        return max(0, tin), max(0, tout), True


__all__ = ["OpenAIAgentsDriver", "INSTALL_HINT"]
