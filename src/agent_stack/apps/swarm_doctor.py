"""兼容薄壳（B7）：实现已物理迁至 `agent_stack.apps.swarm.doctor`。

模块别名薄壳：执行后 `sys.modules[本模块名]` 即实现模块对象，
`from agent_stack.apps import swarm_doctor` 与 `mock.patch.object`
都作用在同一份实现上（patch 不会打在空壳上）。新代码请直接
`from agent_stack.apps.swarm import doctor`。
"""
from __future__ import annotations

import importlib
import sys

_impl = importlib.import_module("agent_stack.apps.swarm.doctor")
sys.modules[__name__] = _impl
