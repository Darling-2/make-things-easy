"""兼容壳 —— 实现在 `src/agent_stack/runtime/priv.py`。

特权动作的唯一通路。薄壳只转发，行为与原来完全一致。
"""

import _shell

_impl = _shell.load("agent_stack.runtime.priv", "_agent_stack_priv")

ALLOWED_CONTAINERS = _impl.ALLOWED_CONTAINERS
DOCKER = _impl.DOCKER
PRIV_EXEC = _impl.PRIV_EXEC
STATS_FORMAT = _impl.STATS_FORMAT
Unsupported = _impl.Unsupported
available = _impl.available
docker = _impl.docker
is_allowed_container = _impl.is_allowed_container
sudo_priv = _impl.sudo_priv


def __getattr__(name):  # PEP 562：没显式列出的名字也转发
    return getattr(_impl, name)
