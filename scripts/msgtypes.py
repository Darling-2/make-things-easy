"""兼容壳 —— 实现在 `src/agent_stack/core/messages.py`。

消息类型口径的唯一来源。薄壳只转发。
"""

import _shell

_impl = _shell.load("agent_stack.core.messages", "_agent_stack_messages")

TRIGGERING = _impl.TRIGGERING


def __getattr__(name):  # PEP 562：没显式列出的名字也转发
    return getattr(_impl, name)
