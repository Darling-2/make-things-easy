"""兼容薄壳：账本轮转实现已迁至 `agent_stack.gateways.ledger_rotation`。

保留旧导入路径供既有调用方/测试使用；新代码请直接使用
`agent_stack.gateways.ledger_rotation`，避免 message 网关反向依赖
external 包形成导入环。
"""
from __future__ import annotations

import os  # noqa: F401  (旧测试会 patch ROT.os.replace)

from agent_stack.gateways.ledger_rotation import *  # noqa: F401,F403
