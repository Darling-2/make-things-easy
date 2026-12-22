"""serde —— 类型白名单序列化（contracts 层，零依赖）。

设计借 LangGraph checkpoint serde 的类型白名单（MIT，只借思想）：
状态文件里出现的每个非 JSON 原生类型都必须事先在**代码里**注册，
数据本身永远不能指定要 import 哪个模块、调用哪个 callable。
LangGraph 的教训是反面教材：白名单不严时，checkpoint 数据可以
导入并执行任意 callable。本模块把这条路从形状上堵死——信封里
只有注册表 tag，没有模块路径。

审计结论（2026-12-22，swarm 复用线第三批，grep 全 src）：
  * 无 pickle / marshal / shelve / yaml.load / eval / exec 动态
    加载面（runtime/ast_executor.py 是 vendoring 的 AST 白名单
    求值器，非安全边界、默认关，不在此列）。
  * 动态 import 三处均不吃外部数据：flow/roles.py 按固定
    `_RUNNABLE` 表查角色、llm/__init__.py 固定子模块元组、
    ops/checker.py 固定模块名；quad_rework 的 `__import__('uuid')`
    是字面量。角色名来自数据时也只能命中表内条目，表外抛错。
  * 真缺口在 JSON 状态读：store/ports 多处 `json.loads` 后不做
    类型校验，顶层形状对不对全靠调用方自觉。本模块 + jsonio 的
    `read_json_typed` 是收口点：带类型信封的数据必须过白名单，
    未注册 tag 明确报错（SerdeError），不静默降级成 dict。

信封形状：``{"__type__": "<tag>", "data": <JSON 值>}``。
普通 JSON 值（dict/list/str/int/float/bool/None）原样往返；
dict 里只要出现 ``__type__`` 键就按信封处理——未注册即拒绝，
想存字面 ``__type__`` 键的业务 dict 必须先注册或改键名，
这是刻意的 fail-closed，不留"看起来像信封但其实不是"的灰区。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

__all__ = ["SerdeError", "register_type", "registered_tags",
           "dumps", "loads", "encode", "decode"]

_TAG = "__type__"


class SerdeError(ValueError):
    """未注册类型 / 信封形状非法。调用方必须显式处理，不许吞成默认值
    假装读到了——坏类型是数据或攻击信号，不是"文件不存在"。"""


# tag -> (encode: obj->JSON值, decode: JSON值->obj, python type or None)
_REGISTRY: dict[str, tuple[Callable, Callable, type | None]] = {}
_BY_TYPE: dict[type, str] = {}


def register_type(tag: str, py_type: type | None,
                  encode: Callable[[Any], Any],
                  decode: Callable[[Any], Any]) -> None:
    """在代码里注册一个可序列化类型。重复注册同 tag 直接炸，
    防止两个模块悄悄把同一 tag 改成不同语义。"""
    tag = str(tag or "").strip()
    if not tag or tag == _TAG:
        raise SerdeError(f"非法 serde tag：{tag!r}")
    if tag in _REGISTRY:
        raise SerdeError(f"serde tag 重复注册：{tag!r}")
    _REGISTRY[tag] = (encode, decode, py_type)
    if py_type is not None:
        _BY_TYPE[py_type] = tag


def registered_tags() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def encode(obj: Any) -> Any:
    """Python 值 → JSON 安全值。未注册的非原生类型明确报错，
    绝不退化成 repr/str 假装存下了。"""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        if _TAG in obj:
            raise SerdeError(
                f"业务 dict 含保留键 {_TAG!r}：改键名或先 register_type")
        return {str(k): encode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [encode(v) for v in obj]
    tag = _BY_TYPE.get(type(obj))
    if tag is None:
        # 子类不自动命中：白名单按精确类型，继承关系不构成授权。
        raise SerdeError(
            f"未注册类型 {type(obj).__module__}.{type(obj).__qualname__}："
            "先在代码里 register_type，不许数据自带类型路径")
    enc, _, _ = _REGISTRY[tag]
    return {_TAG: tag, "data": encode(enc(obj))}


def decode(value: Any) -> Any:
    """JSON 值 → Python 值。信封 tag 未注册即 SerdeError，
    不 import、不调用数据指定的任何东西。"""
    if isinstance(value, list):
        return [decode(v) for v in value]
    if isinstance(value, dict):
        if _TAG in value:
            tag = value.get(_TAG)
            if set(value) != {_TAG, "data"} or not isinstance(tag, str):
                raise SerdeError(f"serde 信封形状非法：{sorted(value)!r}")
            entry = _REGISTRY.get(tag)
            if entry is None:
                raise SerdeError(
                    f"未注册 serde tag {tag!r}：拒绝按数据指定类型构造")
            _, dec, _ = entry
            return dec(decode(value["data"]))
        return {k: decode(v) for k, v in value.items()}
    return value


def dumps(obj: Any, **kw) -> str:
    kw.setdefault("ensure_ascii", False)
    return json.dumps(encode(obj), **kw)


def loads(text: str) -> Any:
    return decode(json.loads(text))


# 内置注册：只给无歧义、构造无副作用的类型。Path 只存字符串，
# 读回不触碰文件系统；datetime/date 走 ISO 格式，坏格式报错。
register_type("tuple", tuple, list, lambda v: tuple(v))
register_type("set", set, lambda v: sorted(v, key=repr),
              lambda v: set(v))
register_type("frozenset", frozenset, lambda v: sorted(v, key=repr),
              lambda v: frozenset(v))
register_type("datetime", datetime, lambda v: v.isoformat(),
              datetime.fromisoformat)
register_type("date", date, lambda v: v.isoformat(), date.fromisoformat)
# Path 是工厂类，实例精确类型是 PosixPath/WindowsPath，按平台注册。
register_type("path", type(Path()), str, Path)
