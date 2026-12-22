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
           "dumps", "loads", "encode", "decode",
           "RECORD_KEY", "register_record", "registered_records",
           "stamp_record", "check_record", "field_validator"]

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


# ── 记录类型白名单（第八批：store 读面逐面迁移）──────────────────
# 整文件信封会打断直读 meta.json/unit.json 的旧读者（v2 脚本、看板），
# 故记录面用带内标记：新写带 ``_record_type``，旧读者忽略多余字段；
# 旧格式（无标记）兼容读，但同样过校验器——坏字段明确报错，不静默
# 当空账。标记与期望类型不符（串文件/伪造）一律 SerdeError。
RECORD_KEY = "_record_type"

# tag -> validate(dict)（抛 ValueError/SerdeError 表示记录不合法）
_RECORDS: dict[str, Callable] = {}


def register_record(tag: str, validate: Callable) -> None:
    """在代码里注册一个记录类型及其校验器。重复注册直接炸，
    与 register_type 同纪律：同一 tag 不许悄悄换语义。"""
    tag = str(tag or "").strip()
    if not tag or tag == _TAG:
        raise SerdeError(f"非法 record tag：{tag!r}")
    if tag in _RECORDS:
        raise SerdeError(f"record tag 重复注册：{tag!r}")
    _RECORDS[tag] = validate


def registered_records() -> tuple[str, ...]:
    return tuple(sorted(_RECORDS))


def check_record(tag: str, d: Any, *, where: str = "") -> dict:
    """校验一条记录 dict 并原样返回。无标记=旧格式兼容读（仍校验）；
    标记不符/未注册 tag/字段不合法一律 SerdeError，带 where 定位。"""
    validate = _RECORDS.get(tag)
    if validate is None:
        raise SerdeError(f"未注册 record tag {tag!r}（{where or tag}）")
    if not isinstance(d, dict):
        raise SerdeError(
            f"记录不是 object：{where or tag} 实际 {type(d).__name__}")
    marker = d.get(RECORD_KEY)
    if marker is not None and marker != tag:
        raise SerdeError(
            f"记录类型标记不符：{where or tag} 期望 {tag!r} 实际 {marker!r}")
    try:
        validate(d)
    except SerdeError:
        raise
    except ValueError as exc:
        raise SerdeError(f"记录校验失败：{where or tag}：{exc}") from exc
    return d


def stamp_record(tag: str, d: dict, *, where: str = "") -> dict:
    """写前校验 + 打类型标记，返回新 dict（不改入参）。
    校验不过在落盘前就炸，不写半截坏账。"""
    check_record(tag, d, where=where)
    return {**d, RECORD_KEY: tag}


def field_validator(*, str_fields=(), int_fields=(), float_fields=(),
                    bool_fields=(), dict_fields=(), list_fields=(),
                    int_or_dict_fields=(), enum_fields=None) -> Callable:
    """按字段类型表生成记录校验器：只查**出现**的字段（缺字段=旧格式
    补默认的既有纪律），未知字段放行（v2 共存/前向兼容）。
    int 排除 bool（bool 是 int 子类，True 当 rev 是数据坏了）。"""
    enums = dict(enum_fields or {})

    def validate(d: dict) -> None:
        for key in str_fields:
            if key in d and not isinstance(d[key], str):
                raise ValueError(f"字段 {key} 不是 str：{d[key]!r}")
        for key in int_fields:
            if key in d and (isinstance(d[key], bool)
                             or not isinstance(d[key], int)):
                raise ValueError(f"字段 {key} 不是 int：{d[key]!r}")
        for key in float_fields:
            if key in d and (isinstance(d[key], bool)
                             or not isinstance(d[key], (int, float))):
                raise ValueError(f"字段 {key} 不是 number：{d[key]!r}")
        for key in bool_fields:
            if key in d and not isinstance(d[key], bool):
                raise ValueError(f"字段 {key} 不是 bool：{d[key]!r}")
        for key in dict_fields:
            if key in d and not isinstance(d[key], dict):
                raise ValueError(f"字段 {key} 不是 object：{d[key]!r}")
        for key in list_fields:
            if key in d and not isinstance(d[key], list):
                raise ValueError(f"字段 {key} 不是 list：{d[key]!r}")
        for key in int_or_dict_fields:
            # 历史两形字段（如 workstream.rounds：int 计数 / dict 分相位）
            if key in d and not (isinstance(d[key], dict)
                                 or (isinstance(d[key], int)
                                     and not isinstance(d[key], bool))):
                raise ValueError(f"字段 {key} 不是 int/object：{d[key]!r}")
        for key, allowed in enums.items():
            if key in d and d[key] not in allowed:
                raise ValueError(f"字段 {key} 值非法：{d[key]!r}")

    return validate
