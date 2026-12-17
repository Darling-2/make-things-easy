"""store —— 领域对象的持久化。

与 `ports/` 的区别：`ports` 是**IO 原语**（跑命令、原子写 JSON、取时间）；
`store` 是**领域对象的读写**（topic、工作流、发现、交接包）。

为什么要分开：把"topic 长什么样、写哪个文件、怎么加锁"塞进 `ports/`，
会让端口层依赖 `contracts`，而端口层现在是唯一不依赖任何领域概念的地方
（`tests/test-layering.py` L4 锁着这条）。保持它干净，测试才能只注入
一个假的 exec 就把整个执行路径替换掉。
"""

from __future__ import annotations

__all__ = ["topic", "handoff"]
