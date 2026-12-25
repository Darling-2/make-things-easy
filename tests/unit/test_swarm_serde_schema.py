#!/usr/bin/env python3
"""swarm 复用第三批：serde 类型白名单 + schema 校验补全。

钉住的语义（新闸门配负向测试，AGENTS.md §7.4）：
  * serde：注册类型往返；未注册 tag / 未注册 Python 类型 / 信封
    形状非法一律 SerdeError，不 import 数据指定的任何东西；
    业务 dict 含保留键 __type__ 拒绝编码（fail-closed 无灰区）。
  * jsonio 接线：read_json_typed 缺失/坏 JSON 返回 default，
    未注册信封明确抛错不吞。
  * schema：additionalProperties=false 拦截拼错键名、pattern/
    数值界/长度界生效、旧子集行为不变；config_cli 的 schema
    层有 schema 文件才校验、无则不报 schema 问题（内建校验
    如 runtime sandbox 枚举与 schema 无关、始终生效）、
    schema 本身坏要报。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import serde                     # noqa: E402
from agent_stack.contracts.port import validate_json_schema  # noqa: E402
from agent_stack.store import jsonio                       # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}")
        print(f"✗ {name} {detail}")
    return bool(cond)


def raises(fn) -> bool:
    try:
        fn()
    except serde.SerdeError:
        return True
    return False


print("[A] serde 白名单往返与拒绝")
check("普通 JSON 原样往返",
      serde.loads(serde.dumps({"a": [1, "x", None, True]}))
      == {"a": [1, "x", None, True]})
check("tuple 往返", serde.loads(serde.dumps((1, 2))) == (1, 2))
check("set 往返", serde.loads(serde.dumps({3, 1})) == {1, 3})
check("datetime 往返",
      serde.loads(serde.dumps(datetime(2026, 12, 22, 4, 0)))
      == datetime(2026, 12, 22, 4, 0))
check("date 不被 datetime 吞",
      type(serde.loads(serde.dumps(date(2026, 12, 22)))) is date)
check("Path 往返", serde.loads(serde.dumps(Path("a/b"))) == Path("a/b"))
check("嵌套信封往返",
      serde.loads(serde.dumps({"when": (date(2026, 1, 1),)}))
      == {"when": (date(2026, 1, 1),)})
check("未注册 tag 拒绝（负向）",
      raises(lambda: serde.loads(
          '{"__type__": "os.system", "data": "echo pwned"}')))
check("模块路径式 tag 拒绝（负向）",
      raises(lambda: serde.loads(
          '{"__type__": "subprocess.Popen", "data": [["id"]]}')))
check("信封多键拒绝（负向）",
      raises(lambda: serde.loads(
          '{"__type__": "tuple", "data": [1], "extra": 1}')))
check("未注册 Python 类型拒绝编码（负向）",
      raises(lambda: serde.dumps(object())))
check("业务 dict 保留键拒绝编码（负向）",
      raises(lambda: serde.dumps({"__type__": "tuple", "data": []})))
check("重复注册 tag 炸（负向）",
      raises(lambda: serde.register_type("tuple", tuple, list, tuple)))


class _Point:
    def __init__(self, x=0, y=0):
        self.x, self.y = x, y


serde.register_type("test.point", _Point,
                    lambda p: [p.x, p.y],
                    lambda v: _Point(v[0], v[1]))
_pt = serde.loads(serde.dumps(_Point(3, 4)))
check("自定义注册类型往返", (_pt.x, _pt.y) == (3, 4))

print("[B] jsonio 接线")
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "state.json"
    check("缺失文件返回 default",
          jsonio.read_json_typed(p, {"d": 1}) == {"d": 1})
    p.write_text("{坏 json", encoding="utf-8")
    check("坏 JSON 返回 default", jsonio.read_json_typed(p, None) is None)
    jsonio.atomic_json_typed(p, {"at": datetime(2026, 12, 22)})
    check("typed 写后 typed 读往返",
          jsonio.read_json_typed(p) == {"at": datetime(2026, 12, 22)})
    p.write_text('{"__type__": "evil", "data": 1}', encoding="utf-8")
    check("未注册信封明确抛错不吞（负向）",
          raises(lambda: jsonio.read_json_typed(p, {})))
    check("旧 read_json 行为不变（信封当普通 dict）",
          jsonio.read_json(p) == {"__type__": "evil", "data": 1})

print("[C] schema 子集补全")
S = {"type": "object", "additionalProperties": False,
     "required": ["name"],
     "properties": {
         "name": {"type": "string", "pattern": "^[a-z]+$",
                  "minLength": 2, "maxLength": 5},
         "port": {"type": "integer", "minimum": 1, "maximum": 65535},
         "ratio": {"type": "number", "exclusiveMinimum": 0,
                   "exclusiveMaximum": 1},
         "tags": {"type": "array", "items": {"type": "string"},
                  "minItems": 1, "maxItems": 3},
         "mode": {"const": "auto"}}}
check("合法值通过",
      validate_json_schema({"name": "abc", "port": 80, "ratio": 0.5,
                            "tags": ["x"], "mode": "auto"}, S) == [])
check("拼错键名被 additionalProperties 拦截（负向）",
      any("未声明字段" in p for p in validate_json_schema(
          {"name": "abc", "prot": 80}, S)))
check("pattern 拦截（负向）",
      validate_json_schema({"name": "ABC"}, S) != [])
check("minLength 拦截（负向）",
      validate_json_schema({"name": "a"}, S) != [])
check("maximum 拦截（负向）",
      validate_json_schema({"name": "abc", "port": 70000}, S) != [])
check("exclusiveMinimum 边界拦截（负向）",
      validate_json_schema({"name": "abc", "ratio": 0}, S) != [])
check("maxItems 拦截（负向）",
      validate_json_schema(
          {"name": "abc", "tags": ["a", "b", "c", "d"]}, S) != [])
check("const 拦截（负向）",
      validate_json_schema({"name": "abc", "mode": "off"}, S) != [])
check("type 列表",
      validate_json_schema("x", {"type": ["string", "array"]}) == []
      and validate_json_schema(1, {"type": ["string", "array"]}) != [])
check("additionalProperties dict 校验额外键",
      validate_json_schema({"a": 1, "b": "x"},
                           {"type": "object",
                            "properties": {"a": {"type": "integer"}},
                            "additionalProperties": {"type": "integer"}}
                           ) != [])
check("旧子集行为不变（enum/required/items）",
      validate_json_schema({"k": "v"},
                           {"type": "object", "required": ["k", "z"],
                            "properties": {"k": {"enum": ["a"]}}}) != []
      and validate_json_schema([1, 2], {"items": {"type": "integer"}})
      == [])

print("[D] config_cli schema 路径")
from agent_stack.apps.config_cli import validate as cfg_validate  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    cfg = Path(td) / "config"
    cfg.mkdir()
    (cfg / "runtime.json").write_text(
        json.dumps({"engine": "hermes", "sandbox": "bogus"}),
        encoding="utf-8")
    # 可靠性口径：runtime sandbox 枚举是内建校验，无 schema 文件
    # 也报（非法值不再静默当 auto）；schema 层则无文件不报。
    probs = cfg_validate(Path(td))
    check("无 schema 文件：内建 sandbox 校验仍报、"
          "不报 schema 问题（负向）",
          any("sandbox 只许 auto/required/off" in p for p in probs)
          and not any("schema 校验" in p for p in probs),
          str(probs))
    (cfg / "schemas").mkdir()
    (cfg / "schemas" / "runtime.schema.json").write_text(
        json.dumps({"type": "object", "additionalProperties": False,
                    "properties": {
                        "engine": {"type": "string"},
                        "sandbox": {"enum": ["auto", "required", "off"]}}}),
        encoding="utf-8")
    probs = cfg_validate(Path(td))
    check("有 schema 时非法值被 schema 层报、内建层仍报（负向）",
          any("runtime.json" in p and "schema 校验" in p
              for p in probs)
          and any("sandbox 只许 auto/required/off" in p
                  for p in probs),
          str(probs))
    (cfg / "runtime.json").write_text(
        json.dumps({"engine": "hermes", "sandbox": "auto"}),
        encoding="utf-8")
    check("有 schema 时合法值通过", cfg_validate(Path(td)) == [])
    (cfg / "schemas" / "runtime.schema.json").write_text(
        "{坏", encoding="utf-8")
    check("schema 本身坏要报不静默跳过（负向）",
          any("schema 不可解析" in p for p in cfg_validate(Path(td))))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：", _bad)
    raise SystemExit(1)
print("全部通过")
