"""gateways —— 系统模块的对外通道。

**一个子包 = 一条出口**，这是这个目录存在的全部理由：

| 子包 | 出口 | 对端 |
|---|---|---|
| `model/` | 模型供应商网关 | FreeLLMAPI / llmhub / 各免费供应商 |
| `message/` | agent 间通信网关 | 各 agent 的会话与消息队列 |
| `external/` | 外部接入网关 | 外部 Hermes、CLI、Telegram |

三条出口的共同点：**它们都是副作用**。所以它们都在 `ports/` 之上，
都被注入点（`set_runner` / `set_llm` / `queue_root`）包住，
测试里能整体替换掉。

不放在这里的：`runtime/`（沙箱、特权、容量）不是出口，是**执行环境**；
`agents/` 不是出口，是**使用者**。
"""

from __future__ import annotations

__all__ = ["model", "message", "external"]
