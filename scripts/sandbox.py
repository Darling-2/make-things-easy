"""兼容壳 —— 实现在 `src/agent_stack/runtime/sandbox.py`。

薄壳只做转发，行为与原来完全一致；等所有调用方迁完再删。
"""

import _shell

_impl = _shell.load("agent_stack.runtime.sandbox", "_agent_stack_sandbox")

BWRAP = _impl.BWRAP
FORBIDDEN = _impl.FORBIDDEN
refuse_reason = _impl.refuse_reason
wrap = _impl.wrap


def __getattr__(name):  # PEP 562：没显式列出的名字也转发
    return getattr(_impl, name)
