#!/usr/bin/env python3
"""``agent-stack mcp tools|call`` 入口组合根（第十四批）。

为什么不直接 ``python3 -m agent_stack.gateways.mcp_tools``：
CLI/Hermes agent 调 MCP 工具走这条子进程命令，工具执行前审批
（``AGENT_STACK_TOOL_APPROVAL``，默认关）需要 decision gate sink
装进**这个**进程——gate 账本是文件面（``~/life/decision-gates.jsonl``），
跨进程建 gate + 轮询裁决成立。gateways 层不能 import agents/flow，
故装配放 scripts 组合根：装 sink、把审批 hook 注入 mcp_tools，
再委托其 main。开关关时不装任何东西，行为与直跑模块一致。

审批上下文从会话 env 读（session.py 注入，沙箱白名单已放行）：
``AGENT_STACK_TOPIC`` / ``AGENT_STACK_SESSION_KEY`` / ``AGENT_STACK_SELF``。
缺失时 gate 绑 task_id 兜底，仍可裁决，只是控制台归属弱一档。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))


def install_approval() -> bool:
    """开关开才装 sink + hook。返回是否已装（关时 False 零变化）。"""
    from agent_stack.agents import tool_approval as TA
    if not TA.enabled():
        return False
    from agent_stack.flow import decision_gate as DG
    from agent_stack.gateways import mcp_tools as MT

    DG.install_tool_approval_sink()

    def hook(namespaced: str, arguments: dict) -> dict:
        outcome = TA.request_approval(namespaced, arguments, context={
            "topic": os.environ.get("AGENT_STACK_TOPIC", ""),
            "key": os.environ.get("AGENT_STACK_SESSION_KEY", ""),
            "role": os.environ.get("AGENT_STACK_SELF", "") or "cli"})
        return outcome.to_dict()

    MT.APPROVAL_HOOK = hook
    return True


def main(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    install_approval()
    from agent_stack.gateways import mcp_tools as MT
    return MT.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
