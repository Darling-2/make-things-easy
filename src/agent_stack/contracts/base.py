"""契约层的公共基座。

设计约束（沿用 v2 已验证的四条，加一条）：
1. 零依赖：只用标准库。contracts 被所有模块 import，不能引入循环。
2. 容错反序列化：未知字段不进已知形状、但原样保留在 `_extra` 并由
   `to_dict()` 写回（前向兼容：新版写的数据被旧版读—改—写不丢字段，
   与 QuadUnit.extra 同口径）；缺字段用默认值。状态文件长期存在。
3. 枚举用 `str, Enum`：`json.dumps` 直接可用。
4. 不做校验：校验属于领域模块，契约只负责形状。
5. **只增不改**：新字段必须有默认值。改字段名等于让历史状态文件全部失效，
   而历史是排查的唯一依据。
"""

from __future__ import annotations

import copy
import json
from dataclasses import asdict, fields, is_dataclass, replace as _dc_replace
from typing import Any

SCHEMA_VERSION = 3


def _plain(value):
    """to_dict 的递归展开：嵌套 Contract 走它自己的 to_dict（含其
    未知字段保留），其余深拷贝，避免调用方改返回值污染契约内部。"""
    if isinstance(value, Contract):
        return value.to_dict()
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return copy.deepcopy(value)


def _from_dict(cls, d: Any):
    """已知字段进形状、缺的用默认值；未知字段保留待 to_dict 写回。

    以前未知字段直接丢弃：新版给账本加一个字段，旧版进程读—改—写
    一轮就把它抹掉（Workstream save_workstreams 即整表经 to_dict）。
    """
    if not isinstance(d, dict):
        return cls()
    known = {f.name for f in fields(cls)}
    obj = cls(**{k: v for k, v in d.items() if k in known})
    extra = {k: v for k, v in d.items() if k not in known}
    if extra:
        object.__setattr__(obj, "_extra", extra)
    return obj


class Contract:
    """所有契约的基类：只提供 `to_dict()`，不放校验逻辑。

    校验属于领域模块（`outcome.validate` 那种），契约只负责"形状"。
    否则改一条规则就要动契约，所有使用方被迫一起升级。
    """

    def to_dict(self) -> dict:
        # 未知字段先铺、已知字段覆盖：_extra 里若混入同名键（手工构造
        # 或旧数据），以当前已知形状为准，不许它冒充字段值。
        out = {k: _plain(v)
               for k, v in (getattr(self, "_extra", None) or {}).items()}
        for f in fields(self):
            out[f.name] = _plain(getattr(self, f.name))
        return out

    @classmethod
    def from_dict(cls, d):
        return _from_dict(cls, d)

    def __replace__(self, **changes):
        """copy.replace 时未知字段跟随（dataclasses.replace 不走这里，
        那条路仍会丢 _extra——已知字段形状不受影响）。"""
        obj = _dc_replace(self, **changes)
        extra = getattr(self, "_extra", None)
        if extra:
            object.__setattr__(obj, "_extra", dict(extra))
        return obj


def to_json(obj) -> str:
    data = obj.to_dict() if isinstance(obj, Contract) else (
        asdict(obj) if is_dataclass(obj) else obj)
    return json.dumps(data, ensure_ascii=False)
