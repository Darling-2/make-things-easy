"""life.py 拆分模块的宿主访问器。

life.py 可能被以 `life`、`lf` 等不同模块名加载（测试用 spec_from_file_location）。
life.py 启动时把自身 globals 字典包成 GlobalsProxy 注册到这里；拆分出的函数
通过 host().NAME 动态读取宿主全局量，从而保留测试对 life 模块属性的 monkeypatch。
"""

from __future__ import annotations

_HOST = None


class GlobalsProxy:
    __slots__ = ("_g",)

    def __init__(self, g):
        self._g = g

    def __getattr__(self, name):
        try:
            return self._g[name]
        except KeyError:
            raise AttributeError(name) from None


def bind(host_obj) -> None:
    global _HOST
    _HOST = host_obj


def host():
    if _HOST is None:
        raise RuntimeError("life_runtime.host() 尚未由 life.py 绑定")
    return _HOST
