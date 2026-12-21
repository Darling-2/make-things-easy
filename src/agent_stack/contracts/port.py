"""Typed Unit port 的最小可验证契约（contracts 层，零依赖）。

旧 interface 是自由文本，只能给人看，不能证明消费者可以提前开工。
port_v2 只覆盖最有价值的三类：JSON schema 子集、Python 符号签名、
文件存在+哈希。CLI/HTTP 必须用 contract verify command 证明，不解析散文。
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

PORT_SCHEMA = "port_v2"
_KINDS = {"json", "file", "python", "cli", "http", "text"}


def normalize_port(raw) -> dict:
    if isinstance(raw, str):
        return {"schema": PORT_SCHEMA, "name": raw.strip(), "kind": "text",
                "version": "1", "artifact": "", "producer_task": "",
                "verify_commands": [], "interface": {}, "description": ""}
    raw = raw if isinstance(raw, dict) else {}
    interface = dict(raw.get("interface")) if isinstance(
        raw.get("interface"), dict) else {}
    # 顶层 schema（JSON schema 子集）是常见写法：不折进 interface
    # 就会被丢掉，validate_port_artifact 拿空 interface 校验等于放行。
    if isinstance(raw.get("schema"), dict):
        interface.setdefault("schema", raw["schema"])
    kind = str(raw.get("kind") or interface.get("kind") or "text").lower()
    if kind not in _KINDS:
        kind = "text"
    cmds = raw.get("verify_commands") or interface.get("verify_commands") or []
    return {
        "schema": PORT_SCHEMA,
        "name": str(raw.get("name") or raw.get("key") or "").strip(),
        "kind": kind,
        "version": str(raw.get("version") or interface.get("version") or "1"),
        "artifact": str(raw.get("artifact") or interface.get("artifact") or ""),
        "producer_task": str(raw.get("producer_task")
                             or interface.get("producer_task") or ""),
        "verify_commands": [str(x) for x in cmds if str(x).strip()][:8]
        if isinstance(cmds, list) else [],
        "interface": interface,
        # 描述性字段保真：消费者靠 description 判断要不要提前开工，
        # 丢掉它 port 就只剩名字。未知键仍不透传（形状封闭）。
        "description": str(raw.get("description")
                           or interface.get("description") or "")[:600],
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


def validate_json_schema(value, schema: dict, path: str = "$") -> list[str]:
    problems: list[str] = []
    if not isinstance(schema, dict) or not schema:
        return problems
    expected = str(schema.get("type") or "")
    if expected and not _json_type_ok(value, expected):
        return [f"{path}: 期望 {expected}，实际 {type(value).__name__}"]
    if "enum" in schema and value not in (schema.get("enum") or []):
        problems.append(f"{path}: 不在 enum {schema.get('enum')!r}")
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                problems.append(f"{path}: 缺少必填字段 {key}")
        props = schema.get("properties") if isinstance(
            schema.get("properties"), dict) else {}
        for key, child in props.items():
            if key in value:
                problems.extend(validate_json_schema(
                    value[key], child, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            problems.extend(validate_json_schema(
                item, schema["items"], f"{path}[{i}]"))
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
        try:
            value = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return [f"JSON artifact 不可解析：{exc}"]
        schema = interface.get("schema") if isinstance(
            interface.get("schema"), dict) else interface
        return validate_json_schema(value, schema)
    if p["kind"] == "python":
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
    if p["kind"] in {"cli", "http"} and not p["verify_commands"]:
        return [f"{p['kind']} port 必须声明 contract verify_commands"]
    return []
