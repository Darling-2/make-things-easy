"""文件内容哈希的唯一实现。

为什么单独一个模块
------------------
`flow/deliverables.py`、`apps/diagnostics.py`、`store/transcripts.py` 曾各写
一份分块 sha256。三份逐字相同，但分块大小或读法一旦分叉，**同一个文件会
得到两个"事实"**——交付包说某个哈希，诊断页说另一个，而两边都不会报错。
交付/回执/证据链都以 sha256 为校验基准，这类分叉属于长期失控的第二类根源
（重复实现），必须收口到一个叶子模块。

只做**文件内容**哈希；文本/JSON 的规范化哈希属于各自领域（canonical JSON
要排序键、去空格，语义不同，不要合并）。

只依赖标准库，任何层都可以 import。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

#: 分块大小：1MiB。既不让大文件把内存吃满，也不因块太小把 IO 切碎。
CHUNK_BYTES = 1024 * 1024


def sha256_file(path: Path | str, chunk_bytes: int = CHUNK_BYTES) -> str:
    """文件内容的 sha256（十六进制小写）。读不到时抛 OSError，由调用方决定fail-open/closed。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_bytes), b""):
            h.update(chunk)
    return h.hexdigest()


__all__ = ["sha256_file", "CHUNK_BYTES"]
