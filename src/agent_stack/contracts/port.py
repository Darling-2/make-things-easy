"""Typed Unit port 的最小可验证契约（contracts 层，零依赖）。

旧 interface 是自由文本，只能给人看，不能证明消费者可以提前开工。
port_v2 只覆盖最有价值的三类：JSON schema 子集、Python 符号签名、
文件存在+哈希。CLI/HTTP 必须用 contract verify command 证明，不解析散文。
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path

PORT_SCHEMA = "port_v2"
_KINDS = {"json", "file", "python", "cli", "http", "text"}


def _first_truthy_str(*values, default: str = "") -> str:
    """返回第一个真值字段的 str 形式（`or` 短路语义），否则 default。"""
    for value in values:
        if value:
            return str(value)
    return default


def _port_interface(raw: dict) -> dict:
    """取 interface 副本；顶层 schema 折进 interface（否则校验会放行）。"""
    interface = dict(raw.get("interface")) if isinstance(
        raw.get("interface"), dict) else {}
    # 顶层 schema（JSON schema 子集）是常见写法：不折进 interface
    # 就会被丢掉，validate_port_artifact 拿空 interface 校验等于放行。
    if isinstance(raw.get("schema"), dict):
        interface.setdefault("schema", raw["schema"])
    return interface


def _port_kind(raw: dict, interface: dict) -> str:
    """kind 归一为小写并限定在封闭词表内，非法值回退 text。"""
    kind = str(raw.get("kind") or interface.get("kind") or "text").lower()
    return kind if kind in _KINDS else "text"


def _port_commands(raw: dict, interface: dict) -> list:
    """verify_commands 取顶层优先、interface 兜底；过滤空串并截断前 8 条。"""
    cmds = raw.get("verify_commands") or interface.get("verify_commands") or []
    if not isinstance(cmds, list):
        return []
    return [str(x) for x in cmds if str(x).strip()][:8]


def normalize_port(raw) -> dict:
    if isinstance(raw, str):
        return {"schema": PORT_SCHEMA, "name": raw.strip(), "kind": "text",
                "version": "1", "artifact": "", "producer_task": "",
                "verify_commands": [], "interface": {}, "description": ""}
    raw = raw if isinstance(raw, dict) else {}
    interface = _port_interface(raw)
    return {
        "schema": PORT_SCHEMA,
        "name": _first_truthy_str(raw.get("name"), raw.get("key")).strip(),
        "kind": _port_kind(raw, interface),
        "version": _first_truthy_str(
            raw.get("version"), interface.get("version"), default="1"),
        "artifact": _first_truthy_str(
            raw.get("artifact"), interface.get("artifact")),
        "producer_task": _first_truthy_str(
            raw.get("producer_task"), interface.get("producer_task")),
        "verify_commands": _port_commands(raw, interface),
        "interface": interface,
        # 描述性字段保真：消费者靠 description 判断要不要提前开工，
        # 丢掉它 port 就只剩名字。未知键仍不透传（形状封闭）。
        "description": _first_truthy_str(
            raw.get("description"), interface.get("description"))[:600],
    }


def normalize_ports(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    return [normalize_port(x) for x in raw[:32]]


def port_fingerprint(port: dict) -> str:
    material = json.dumps(normalize_port(port), ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def _json_type_ok(value, expected: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
    }.get(expected, True)


def _schema_type_problem(value, schema: dict, path: str) -> str | None:
    """type 校验：返回首个不匹配问题；None 表示通过。"""
    expected = schema.get("type")
    if isinstance(expected, list):
        if not any(_json_type_ok(value, str(t)) for t in expected):
            return (f"{path}: 期望 {'|'.join(map(str, expected))}，"
                    f"实际 {type(value).__name__}")
        return None
    if expected and not _json_type_ok(value, str(expected)):
        return f"{path}: 期望 {expected}，实际 {type(value).__name__}"
    return None


def _validate_string(value: str, schema: dict, path: str,
                     problems: list[str]) -> None:
    """字符串关键字：pattern / minLength / maxLength。"""
    pattern = schema.get("pattern")
    if pattern:
        try:
            if not re.search(str(pattern), value):
                problems.append(f"{path}: 不匹配 pattern {pattern!r}")
        except re.error as exc:
            problems.append(f"{path}: schema pattern 非法：{exc}")
    if isinstance(schema.get("minLength"), int) \
            and len(value) < schema["minLength"]:
        problems.append(f"{path}: 长度 {len(value)} < "
                        f"minLength {schema['minLength']}")
    if isinstance(schema.get("maxLength"), int) \
            and len(value) > schema["maxLength"]:
        problems.append(f"{path}: 长度 {len(value)} > "
                        f"maxLength {schema['maxLength']}")


def _validate_number(value, schema: dict, path: str,
                     problems: list[str]) -> None:
    """数值关键字：minimum / maximum / exclusiveMinimum / exclusiveMaximum。"""
    for key, cmp_, label in (
            ("minimum", lambda v, b: v < b, "< minimum"),
            ("maximum", lambda v, b: v > b, "> maximum"),
            ("exclusiveMinimum", lambda v, b: v <= b,
             "<= exclusiveMinimum"),
            ("exclusiveMaximum", lambda v, b: v >= b,
             ">= exclusiveMaximum")):
        bound = schema.get(key)
        if isinstance(bound, (int, float)) \
                and not isinstance(bound, bool) and cmp_(value, bound):
            problems.append(f"{path}: {value} {label} {bound}")


def _validate_object(value: dict, schema: dict, path: str,
                     problems: list[str]) -> None:
    """对象关键字：required / properties / additionalProperties / min/maxProperties。"""
    for key in schema.get("required") or []:
        if key not in value:
            problems.append(f"{path}: 缺少必填字段 {key}")
    props = schema.get("properties") if isinstance(
        schema.get("properties"), dict) else {}
    for key, child in props.items():
        if key in value:
            problems.extend(validate_json_schema(
                value[key], child, f"{path}.{key}"))
    additional = schema.get("additionalProperties", True)
    extra = [k for k in value if k not in props]
    if additional is False:
        for key in extra:
            problems.append(f"{path}: 未声明字段 {key}"
                            "（additionalProperties=false）")
    elif isinstance(additional, dict):
        for key in extra:
            problems.extend(validate_json_schema(
                value[key], additional, f"{path}.{key}"))
    if isinstance(schema.get("minProperties"), int) \
            and len(value) < schema["minProperties"]:
        problems.append(f"{path}: 字段数 {len(value)} < "
                        f"minProperties {schema['minProperties']}")
    if isinstance(schema.get("maxProperties"), int) \
            and len(value) > schema["maxProperties"]:
        problems.append(f"{path}: 字段数 {len(value)} > "
                        f"maxProperties {schema['maxProperties']}")


def _validate_array(value: list, schema: dict, path: str,
                    problems: list[str]) -> None:
    """数组关键字：items / minItems / maxItems。"""
    if isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            problems.extend(validate_json_schema(
                item, schema["items"], f"{path}[{i}]"))
    if isinstance(schema.get("minItems"), int) \
            and len(value) < schema["minItems"]:
        problems.append(f"{path}: 项数 {len(value)} < "
                        f"minItems {schema['minItems']}")
    if isinstance(schema.get("maxItems"), int) \
            and len(value) > schema["maxItems"]:
        problems.append(f"{path}: 项数 {len(value)} > "
                        f"maxItems {schema['maxItems']}")


def validate_json_schema(value, schema: dict, path: str = "$") -> list[str]:
    """JSON Schema 子集校验（零依赖，不引 pydantic/jsonschema）。

    支持：type（单值或列表）、enum、const、required、properties、
    additionalProperties（false 拦截未声明键 / dict 校验额外键）、
    items、pattern、minLength/maxLength、minimum/maximum、
    exclusiveMinimum/exclusiveMaximum（数值形）、minItems/maxItems、
    minProperties/maxProperties。不支持的关键字忽略（向后兼容：
    旧 schema 行为不变），但 additionalProperties=false 是硬拦截，
    这是配置面防"拼错键名被静默忽略"的关键一刀。
    """
    problems: list[str] = []
    if not isinstance(schema, dict) or not schema:
        return problems
    type_problem = _schema_type_problem(value, schema, path)
    if type_problem is not None:
        return [type_problem]
    if "const" in schema and value != schema["const"]:
        problems.append(f"{path}: 期望 const {schema['const']!r}，"
                        f"实际 {value!r}")
    if "enum" in schema and value not in (schema.get("enum") or []):
        problems.append(f"{path}: 不在 enum {schema.get('enum')!r}")
    if isinstance(value, str):
        _validate_string(value, schema, path, problems)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        _validate_number(value, schema, path, problems)
    if isinstance(value, dict):
        _validate_object(value, schema, path, problems)
    if isinstance(value, list):
        _validate_array(value, schema, path, problems)
    return problems


def _validate_json_artifact(target: Path, interface: dict) -> list[str]:
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"JSON artifact 不可解析：{exc}"]
    schema = interface.get("schema") if isinstance(
        interface.get("schema"), dict) else interface
    return validate_json_schema(value, schema)


def _validate_python_artifact(target: Path, interface: dict) -> list[str]:
    try:
        tree = ast.parse(target.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        return [f"Python artifact 不可解析：{exc}"]
    symbols = {n.name: n for n in tree.body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef))}
    problems = []
    for spec in interface.get("symbols") or []:
        if isinstance(spec, str):
            name, params = spec, None
        elif isinstance(spec, dict):
            name, params = str(spec.get("name") or ""), spec.get("params")
        else:
            continue
        node = symbols.get(name)
        if node is None:
            problems.append(f"Python symbol 不存在：{name}")
        elif params is not None and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            actual = [a.arg for a in node.args.posonlyargs + node.args.args]
            if actual != [str(x) for x in params]:
                problems.append(
                    f"Python symbol {name} 参数 {actual} != {list(params)}")
    return problems


def validate_port_artifact(port: dict, workspace: Path | str | None) -> list[str]:
    """校验 artifact 真满足 port；自由文本 port 不能证明提前就绪。"""
    p = normalize_port(port)
    if p["kind"] == "text" and not p["interface"]:
        return ["自由文本 interface 不能触发提前 READY"]
    artifact = p["artifact"]
    if not artifact:
        return ["typed port 缺少 artifact"]
    if workspace is None:
        return ["typed port 缺少 workspace，无法校验 artifact"]
    root = Path(workspace).resolve()
    target = (root / artifact).resolve()
    if not target.is_relative_to(root):
        return ["artifact 路径逃逸 workspace"]
    if not target.is_file():
        return [f"artifact 不存在：{artifact}"]
    interface = p["interface"]
    if p["kind"] == "json":
        return _validate_json_artifact(target, interface)
    if p["kind"] == "python":
        return _validate_python_artifact(target, interface)
    if p["kind"] in {"cli", "http"} and not p["verify_commands"]:
        return [f"{p['kind']} port 必须声明 contract verify_commands"]
    return []
