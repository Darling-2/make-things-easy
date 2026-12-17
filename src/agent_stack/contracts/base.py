"""契约层的公共基座。

设计约束（沿用 v2 已验证的四条，加一条）：
1. 零依赖：只用标准库。contracts 被所有模块 import，不能引入循环。
2. 容错反序列化：忽略未知字段、缺字段用默认值。状态文件长期存在。
3. 枚举用 `str, Enum`：`json.dumps` 直接可用。
4. 不做校验：校验属于领域模块，契约只负责形状。
5. **只增不改**：新字段必须有默认值。改字段名等于让历史状态文件全部失效，
   而历史是排查的唯一依据。
"""

from __future__ import annotations

import json
from dataclasses import asdict, fields
from typing import Any

SCHEMA_VERSION = 3


def _from_dict(cls, d: Any):
    """只取自己认识的字段，其余忽略。缺的用默认值。"""
    if not isinstance(d, dict):
        return cls()
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in d.items() if k in known})


class Contract:
    """所有契约的基类：只提供 `to_dict()`，不放校验逻辑。

    校验属于领域模块（`outcome.validate` 那种），契约只负责"形状"。
    否则改一条规则就要动契约，所有使用方被迫一起升级。
    """

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return _from_dict(cls, d)


def to_json(obj) -> str:
    return json.dumps(asdict(obj), ensure_ascii=False)
