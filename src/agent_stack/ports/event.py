"""EventPort —— 发事件的唯一实现。

事件是"发生了什么"，不是"该怎么做"。发布者只管写，
处理策略在消费者（supervisor / due）那边——否则发布者一改，所有消费者跟着改。

落盘形态：`~/life/events/<kind>-<ts>.json`，原子写。
supervisor 用 inotify 监听这个目录，所以**文件名必须每次不同**，
否则同名的第二次写不会触发 IN_CREATE（只有 IN_MODIFY，去重逻辑会吃掉它）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Protocol


class EventPort(Protocol):
    def emit(self, kind: str, **payload: Any) -> Path | None: ...


class FileEvent:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def emit(self, kind: str, **payload: Any) -> Path | None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            stamp = f"{int(time.time() * 1000)}-{os.getpid()}"
            p = self.root / f"{kind}-{stamp}.json"
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"event": kind, "at": time.strftime(
                "%Y-%m-%d %H:%M:%S"), **payload}, ensure_ascii=False),
                encoding="utf-8")
            os.replace(tmp, p)
            return p
        except OSError:
            return None          # 事件发不出去不能拖垮调用方


_default: EventPort = FileEvent(Path.home() / "life" / "events")


def set_default(port: EventPort) -> None:
    global _default
    _default = port


def emit(kind: str, **payload: Any) -> Path | None:
    return _default.emit(kind, **payload)
