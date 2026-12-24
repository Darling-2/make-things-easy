"""agent 间消息、事件、健康快照、模型引用、到期任务、账本条目。

这些是 v2 已有且形状稳定的契约，原样保留（只把 `_from_dict` 改成继承来的）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract
from .enums import MessageType, TaskState


@dataclass(frozen=True)
class Message(Contract):
    id: str = ""
    type: str = MessageType.RESPONSE.value
    sender: str = ""
    recipient: str = ""
    content: str = ""
    timestamp: str = ""
    depth: int = 0
    topic: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    @property
    def triggering(self) -> bool:
        return self.type in MessageType.triggering()


@dataclass(frozen=True)
class Event(Contract):
    """`~/life/events/*.json` 的内容。supervisor 用 inotify 监听这个目录。

    约定：**只写"发生了什么"，不写"该怎么处理"**。处理策略在消费者那边，
    否则发布者一改，所有消费者都要跟着改。
    """

    event: str = ""
    at: str = ""
    payload: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d):
        if not isinstance(d, dict):
            return cls()
        # 两种写法都要能读：
        #   扁平  {"event": "x", "rc": 1}            ← 发布方手写的
        #   嵌套  {"event": "x", "payload": {"rc":1}} ← to_dict() 产出的
        # 只认扁平会让往返不相等（payload 被套成 {"payload": {...}}）。
        if isinstance(d.get("payload"), dict):
            # 嵌套 payload 与扁平键并存时两者都保留（扁平键覆盖同名：
            # 它是发布方在 payload 之外显式补的）；以前扁平键被整批丢掉。
            payload = dict(d["payload"])
            payload.update({k: v for k, v in d.items()
                            if k not in ("event", "kind", "at", "payload")})
        else:
            payload = {k: v for k, v in d.items()
                       if k not in ("event", "kind", "at")}
        return cls(event=str(d.get("event") or d.get("kind") or ""),
                   at=str(d.get("at") or ""), payload=payload)


@dataclass(frozen=True)
class Health(Contract):
    mem_total_mb: int = 0
    mem_avail_mb: int = 0
    disk_free_mb: int = 0
    load1: float = 0.0
    temp_c: float = 0.0
    queue_pending: int = 0
    queue_triggering: int = 0
    at: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)


@dataclass(frozen=True)
class ModelRef(Contract):
    model: str = ""
    provider: str = "gateway"
    score: float = 0.0
    tier: str = ""
    family: str = ""
    within_cap: bool = True

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    @property
    def key(self) -> str:
        return f"{self.provider}::{self.model}"


@dataclass(frozen=True)
class DueTask(Contract):
    name: str = ""
    reason: str = ""
    every_h: float = 0.0
    cmd: list[str] = field(default_factory=list)
    timeout: int = 1800

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)


@dataclass(frozen=True)
class LedgerEntry(Contract):
    task_id: str = ""
    state: str = TaskState.PENDING.value
    goal: str = ""
    write_set: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    attempts: int = 0
    note: str = ""
    updated_at: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)
