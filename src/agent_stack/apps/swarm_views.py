"""兼容薄壳（B7）：实现已物理迁至 `agent_stack.apps.swarm.views`。

做法是 **模块别名**：本模块执行后把自己的 `sys.modules` 条目换成实现模块，
`from agent_stack.apps import swarm_views` 拿到的就是真实现对象——属性、
私有名、`mock.patch.object(...)` 改的都是同一份，不会出现「patch 薄壳、
实现里还是原函数」的假绿/假红。新代码请直接
`from agent_stack.apps.swarm import views`。
"""
from __future__ import annotations

import importlib
import sys

_impl = importlib.import_module("agent_stack.apps.swarm.views")
sys.modules[__name__] = _impl
