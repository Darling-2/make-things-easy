"""agent 间通信网关。

见 `queue.py` 的"范围声明"——这里放队列的数据层，
投递循环仍在 `scripts/agent-bridge.py`，迁移第 4 步再拆。
"""

from __future__ import annotations

from .queue import (  # noqa: F401
    DONE_STATES,
    LIVE_STATES,
    QueuedMessage,
    counts,
    hops_of,
    inbox,
    mark_read,
    max_depth,
    pending,
    queue_root,
    send,
    set_state,
    strip_hops,
    wake,
    with_hops,
)

__all__ = ["DONE_STATES", "LIVE_STATES", "QueuedMessage", "counts", "hops_of",
           "inbox", "mark_read", "max_depth", "pending", "queue_root", "send",
           "set_state", "strip_hops", "wake", "with_hops"]
