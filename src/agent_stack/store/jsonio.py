"""jsonio —— 原子读写 JSON/文本的唯一实现。

为什么单独一个模块
------------------
回执箱（`store/delivery_outbox.py`）、外部请求索引、外部 agent 信箱
（`agents/drivers/mailbox.py`）与流程记录都需要"写一半崩掉也不能留下坏
JSON/半截文本"。两份逐字相同的 `_atomic` 会被 lint 的重复检查拦下——
它拦得对：这类写盘原语一旦分叉，"一边 fsync 了、另一边没有"不会在测试里
显形，只会在掉电后出现一份读不出来的账。

本模块收口两件事：
  · 写：临时文件 → fsync → `os.replace` → `fsync_dir`（目录项也刷盘，
    见 `ports.state.fsync_dir`）；失败清理临时文件并抛出。
  · 读：缺失/损坏按调用方给的默认值返回，不把半截文件当事实。

只依赖标准库与 ports.state；`store`/`agents`/`flow`/`gateways` 都可以
向下 import 它。
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from agent_stack.ports.state import fsync_dir


def atomic_text(path: Path | str, text: str) -> None:
    """原子写文本：临时文件 → fsync → `os.replace` → `fsync_dir`。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(str(text))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise
    fsync_dir(target.parent)


def atomic_json(path: Path | str, data, *, indent: int | None = 1,
                sort_keys: bool = False,
                trailing_newline: bool = False) -> None:
    """原子写 JSON。格式参数供调用方保持既有文件形状（indent/排序/换行）。"""
    body = json.dumps(data, ensure_ascii=False, indent=indent,
                      sort_keys=sort_keys)
    if trailing_newline:
        body += "\n"
    atomic_text(path, body)


def read_json(path: Path | str, default=None, *, errors: str = "strict"):
    """容错读 JSON：缺失/读不了/坏 JSON 返回 default（不抛异常）。

    `errors` 供历史文件用 `errors="replace"` 的调用方保持口径；默认 strict
    与 marker/回执箱的原读法一致（解码失败同样落入 default）。
    """
    try:
        return json.loads(Path(path).read_text(encoding="utf-8", errors=errors))
    except (OSError, ValueError):
        return default


def read_json_object(path: Path | str) -> dict:
    """容错读 JSON **对象**：缺失/损坏/顶层不是 object 一律 {}。"""
    data = read_json(path, {})
    return data if isinstance(data, dict) else {}


def read_json_typed(path: Path | str, default=None):
    """白名单类型读 JSON（contracts.serde）：缺失/坏 JSON 返回 default，
    但**未注册类型信封明确抛 SerdeError**——那是数据指定了代码里
    没授权的类型，不能和"文件不存在"混为一谈静默吞掉。
    普通 JSON（无信封）与 read_json 行为一致。"""
    from agent_stack.contracts.serde import SerdeError, loads
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return default
    try:
        return loads(text)
    except SerdeError:
        raise
    except ValueError:
        return default


def atomic_json_typed(path: Path | str, data, **kw) -> None:
    """白名单类型写 JSON：未注册类型在落盘前就报错，不写半截。"""
    from agent_stack.contracts.serde import encode
    atomic_json(path, encode(data), **kw)


__all__ = ["atomic_json", "atomic_json_typed", "atomic_text",
           "read_json", "read_json_object", "read_json_typed"]
