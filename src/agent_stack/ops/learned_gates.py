"""声明式静态学习规则引擎：零 eval/exec，仅用 ast/tokenize 做确定性检查。"""

from __future__ import annotations

import ast
import fnmatch
import io
import json
import os
import re
import tokenize
from pathlib import Path

RULE_OPS = (
    "forbid_ast_call",
    "forbid_import_prefix",
    "forbid_token_regex",
    "require_ast_call_with",
)
CONFIG_VERSION = 1
REQUIRED_FIELDS = ("id", "op", "params", "fix_guide")
PROTECT_KINDS = ("try_finally", "with")
SCOPES = ("function", "file")

_MASK_TOKEN_TYPES = {tokenize.COMMENT, tokenize.STRING}
for _token_name in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"):
    _MASK_TOKEN_TYPES.add(getattr(tokenize, _token_name, -1))


class LearnedGateConfigError(ValueError):
    """学习规则配置缺失、非法或无法落盘时抛出的确定性错误。"""


def default_config_path() -> Path:
    """返回仓库根目录下 config/learned-gates.json 的路径。"""
    return Path(__file__).resolve().parents[3] / "config" / "learned-gates.json"


def _nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _str_list(value, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, list):
        return False
    if not value and not allow_empty:
        return False
    return all(
        isinstance(item, str) and item.strip() for item in value)


def _rule_label(rule) -> str:
    if isinstance(rule, dict):
        rid = str(rule.get("id") or "").strip()
        return f"规则 {rid!r}" if rid else "规则（缺 id）"
    return "规则"


def _pattern_hit(value: str, patterns) -> bool:
    for pattern in patterns or []:
        if not isinstance(pattern, str) or not pattern:
            continue
        if pattern in value or fnmatch.fnmatch(value, pattern):
            return True
    return False


def _resolved_path(path) -> str:
    try:
        return Path(path).resolve().as_posix()
    except OSError:  # noqa: swallow（路径无法解析时退回原始字符串匹配，不阻断检查）
        return str(path)


def _path_matches(path, patterns) -> bool:
    if path is None:
        return True
    if not patterns:
        return True
    resolved = _resolved_path(path)
    base = Path(resolved).name
    return _pattern_hit(resolved, patterns) or _pattern_hit(base, patterns)


def _path_allowed(path, allow_paths) -> bool:
    if not allow_paths or path is None:
        return False
    return _path_matches(path, allow_paths)


def _path_in_scope(path, scope_paths) -> bool:
    if not scope_paths:
        return True
    return _path_matches(path, scope_paths)


def _validate_params(label: str, op, params: dict) -> list[str]:
    errors: list[str] = []

    def need_str(key: str) -> str:
        value = params.get(key)
        if not _nonempty_str(value):
            errors.append(f"{label}: params.{key} 必须是非空字符串")
            return ""
        return value.strip()

    def optional_str_list(key: str) -> None:
        value = params.get(key)
        if value is None:
            return
        if not _str_list(value, allow_empty=True):
            errors.append(f"{label}: params.{key} 必须是字符串列表")

    if op == "forbid_ast_call":
        need_str("target")
        optional_str_list("allow_paths")
    elif op == "forbid_import_prefix":
        need_str("prefix")
        if not _str_list(params.get("paths")):
            errors.append(
                f"{label}: params.paths 必须是非空字符串列表（指定生效目录/文件）")
        optional_str_list("allow_paths")
    elif op == "forbid_token_regex":
        pattern = need_str("pattern")
        if pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"{label}: params.pattern 不是合法正则：{exc}")
        optional_str_list("allow_paths")
    elif op == "require_ast_call_with":
        need_str("call")
        paired = params.get("paired_call")
        if paired is not None and not _nonempty_str(paired):
            errors.append(f"{label}: params.paired_call 必须是非空字符串")
        protect = params.get("protect")
        if protect is not None and protect not in PROTECT_KINDS:
            errors.append(
                f"{label}: params.protect 只能是 {'/'.join(PROTECT_KINDS)}")
        scope = params.get("scope")
        if scope is not None and scope not in SCOPES:
            errors.append(f"{label}: params.scope 只能是 {'/'.join(SCOPES)}")
        if not _nonempty_str(paired) and protect is None:
            errors.append(
                f"{label}: params 必须声明 paired_call 或 protect 之一")
        optional_str_list("allow_paths")
    return errors


def validate_rule(rule) -> list[str]:
    """校验单条规则，返回确定性错误列表，空列表表示合法。"""
    if not isinstance(rule, dict):
        return ["规则必须是 JSON 对象"]
    label = _rule_label(rule)
    errors: list[str] = []
    for field in REQUIRED_FIELDS:
        if field not in rule:
            errors.append(f"{label}: 缺必填字段 {field}")
    if "id" in rule and not str(rule.get("id") or "").strip():
        errors.append(f"{label}: id 不能为空字符串")
    op = rule.get("op")
    if "op" in rule and op not in RULE_OPS:
        errors.append(
            f"{label}: 未知 op {op!r}，允许 {'/'.join(RULE_OPS)}")
    params = rule.get("params")
    if "params" in rule and not isinstance(params, dict):
        errors.append(f"{label}: params 必须是对象")
    if "fix_guide" in rule and not _nonempty_str(rule.get("fix_guide")):
        errors.append(f"{label}: fix_guide 不能为空")
    if errors or not isinstance(params, dict) or op not in RULE_OPS:
        return errors
    errors += _validate_params(label, op, params)
    return errors


def validate_rules(rules) -> list[str]:
    """校验规则列表，逐条带索引返回错误。"""
    if not isinstance(rules, list):
        return ["rules 必须是列表"]
    errors: list[str] = []
    for index, rule in enumerate(rules):
        for message in validate_rule(rule):
            errors.append(f"rules[{index}]: {message}")
    return errors


def validate_config(data) -> list[str]:
    """校验完整配置对象的 version 与 rules。"""
    if not isinstance(data, dict):
        return ["配置顶层必须是 JSON 对象"]
    errors: list[str] = []
    version = data.get("version", CONFIG_VERSION)
    if version != CONFIG_VERSION:
        errors.append(
            f"version 仅支持 {CONFIG_VERSION}，当前为 {version!r}")
    rules = data.get("rules")
    if not isinstance(rules, list):
        errors.append("rules 必须是列表")
    else:
        errors += validate_rules(rules)
    return errors


def load_rules(config_path=None) -> list[dict]:
    """加载规则；文件缺失返回空列表，坏 JSON 或非法规则抛 LearnedGateConfigError。"""
    path = Path(config_path) if config_path else default_config_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LearnedGateConfigError(
            f"无法读取规则配置 {path}: {exc}") from exc
    errors = validate_config(data)
    if errors:
        raise LearnedGateConfigError("; ".join(errors))
    return list(data["rules"])


def upsert_rule(config_path, rule) -> dict:
    """按 id 幂等写入规则，同 id 覆盖，原子落盘；非法规则抛错且不动旧文件。"""
    errors = validate_rule(rule)
    if errors:
        raise LearnedGateConfigError("; ".join(errors))
    path = Path(config_path) if config_path else default_config_path()
    data = {"version": CONFIG_VERSION, "rules": []}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LearnedGateConfigError(
                f"既有规则文件无法读取，拒绝覆盖: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
            raise LearnedGateConfigError("既有规则文件结构非法，拒绝覆盖")
    rid = str(rule["id"]).strip()
    rules = data["rules"]
    created = True
    for index, existing in enumerate(rules):
        if isinstance(existing, dict) and str(existing.get("id") or "").strip() == rid:
            rules[index] = rule
            created = False
            break
    else:
        rules.append(rule)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    os.replace(temporary, path)
    return {"path": str(path), "rule_id": rid, "created": created,
            "total": len(rules)}


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[(item.asname or item.name).split(".")[0]] = item.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for item in node.names:
                if item.name == "*":
                    continue
                local = item.asname or item.name
                aliases[local] = (
                    f"{module}.{item.name}" if module else item.name)
    return aliases


def _call_full_name(node: ast.Call, aliases: dict[str, str]):
    func = node.func
    if isinstance(func, ast.Attribute):
        parts: list[str] = []
        current = func
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if not isinstance(current, ast.Name):
            return None
        parts.append(current.id)
        parts.reverse()
        parts[0] = aliases.get(parts[0], parts[0])
        return ".".join(parts)
    if isinstance(func, ast.Name):
        return aliases.get(func.id, func.id)
    return None


def _exact_call(full, target: str) -> bool:
    return full is not None and full == target


def _pair_call(full, target: str) -> bool:
    if not full or not target:
        return False
    if full == target:
        return True
    if "." not in target and full.endswith("." + target):
        return True
    return False


def _prefix_match(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _mask_code(text: str) -> str:
    chars = list(text)
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    def absolute(row: int, col: int) -> int:
        if 0 < row <= len(lines):
            return offsets[row - 1] + col
        return -1

    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type not in _MASK_TOKEN_TYPES:
                continue
            begin = absolute(token.start[0], token.start[1])
            finish = absolute(token.end[0], token.end[1])
            if begin < 0 or finish < 0:
                continue
            for index in range(begin, min(finish, len(chars))):
                if chars[index] != "\n":
                    chars[index] = " "
    except tokenize.TokenError:  # noqa: swallow（词法不完整时保留原文扫描，不中断其他规则）
        return text
    return "".join(chars)


def _check_ast_call(tree: ast.AST, rule: dict, aliases: dict[str, str]):
    target = rule["params"]["target"]
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _exact_call(_call_full_name(node, aliases), target):
            hits.append((node.lineno, f"禁止调用 {target}"))
    return hits


def _check_import_prefix(tree: ast.AST, rule: dict, path):
    prefix = rule["params"]["prefix"]
    if not _path_in_scope(path, rule["params"].get("paths")):
        return []
    hits = []
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                modules.append(base)
            modules += [
                f"{base}.{item.name}" if base else item.name
                for item in node.names if item.name != "*"]
        for module in modules:
            if _prefix_match(module, prefix):
                hits.append((node.lineno,
                             f"禁止导入 {module}（前缀 {prefix}）"))
                break
    return hits


def _check_token_regex(text: str, rule: dict):
    pattern = rule["params"]["pattern"]
    masked = _mask_code(text)
    compiled = re.compile(pattern)
    hits = []
    seen_lines: set[int] = set()
    for match in compiled.finditer(masked):
        line = masked.count("\n", 0, match.start()) + 1
        if line in seen_lines:
            continue
        seen_lines.add(line)
        hits.append((line, f"代码中出现被禁模式 {pattern}"))
    return hits


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]):
    current = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def _scope_nodes(root) -> list[ast.AST]:
    if isinstance(root, ast.Module):
        return list(ast.walk(root))
    nodes: list[ast.AST] = []
    stack = list(root.body)
    while stack:
        node = stack.pop()
        nodes.append(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return nodes


def _calls_in(nodes, aliases: dict[str, str]):
    found = []
    for node in nodes:
        if isinstance(node, ast.Call):
            full = _call_full_name(node, aliases)
            if full:
                found.append((node, full))
    return found


def _has_paired(nodes, paired: str, aliases: dict[str, str]) -> bool:
    return any(_pair_call(full, paired) for _, full in _calls_in(nodes, aliases))


def _has_try_finally(nodes, paired, aliases: dict[str, str]) -> bool:
    for node in nodes:
        if not isinstance(node, ast.Try) or not node.finalbody:
            continue
        if paired is None:
            return True
        for stmt in node.finalbody:
            for inner in ast.walk(stmt):
                if isinstance(inner, ast.Call) and _pair_call(
                        _call_full_name(inner, aliases), paired):
                    return True
    return False


def _has_with(nodes) -> bool:
    return any(isinstance(node, (ast.With, ast.AsyncWith)) for node in nodes)


def _protection_desc(params: dict) -> str:
    parts = []
    if params.get("paired_call"):
        parts.append(f"配对调用 {params['paired_call']}")
    if params.get("protect") == "try_finally":
        parts.append("try/finally 保护")
    if params.get("protect") == "with":
        parts.append("with 上下文保护")
    return "、".join(parts) or "声明的保护"


def _check_require(tree: ast.AST, rule: dict, aliases: dict[str, str]):
    params = rule["params"]
    call = params["call"]
    paired = params.get("paired_call")
    protect = params.get("protect")
    scope = params.get("scope", "function")
    parents = _parent_map(tree)
    triggers = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _pair_call(_call_full_name(node, aliases), call)]
    if not triggers:
        return []
    groups: dict[object, list[ast.Call]] = {}
    for trigger in triggers:
        if scope == "file":
            key: object = tree
        else:
            key = _enclosing_function(trigger, parents) or tree
        groups.setdefault(key, []).append(trigger)
    hits = []
    for root, group in groups.items():
        nodes = _scope_nodes(root)
        protected = True
        if paired and not _has_paired(nodes, paired, aliases):
            protected = False
        if protect == "try_finally" and not _has_try_finally(
                nodes, paired, aliases):
            protected = False
        if protect == "with" and not _has_with(nodes):
            protected = False
        if protected:
            continue
        for trigger in group:
            hits.append((trigger.lineno,
                         f"调用 {call} 缺少{_protection_desc(params)}"))
    return hits


def _violation(rule: dict, path, line: int, message: str) -> dict:
    guide = str(rule.get("fix_guide") or "").strip()
    if guide and " | 修复指引: " not in message:
        message = f"{message} | 修复指引: {guide}"
    return {
        "file": str(path) if path is not None else None,
        "line": int(line or 0),
        "kind": f"learned:{rule.get('id') or 'invalid'}",
        "rule_id": str(rule.get("id") or ""),
        "msg": message,
        "fix_guide": guide,
    }


def _run_rule(text: str, path, rule: dict):
    op = rule["op"]
    if op == "forbid_token_regex":
        hits = _check_token_regex(text, rule)
    else:
        tree = ast.parse(text)
        aliases = _import_aliases(tree)
        if op == "forbid_ast_call":
            hits = _check_ast_call(tree, rule, aliases)
        elif op == "forbid_import_prefix":
            hits = _check_import_prefix(tree, rule, path)
        else:
            hits = _check_require(tree, rule, aliases)
    return [_violation(rule, path, line, message)
            for line, message in hits]


def check_source(text: str, path, rules) -> list[dict]:
    """对一段源码执行规则，返回含 kind/line/msg/fix_guide 的违规列表。"""
    if not isinstance(text, str):
        return []
    violations: list[dict] = []
    for rule in rules or []:
        errors = validate_rule(rule)
        if errors:
            rid = rule.get("id") if isinstance(rule, dict) else "invalid"
            guide = rule.get("fix_guide") if isinstance(rule, dict) else ""
            invalid = {"id": rid or "invalid", "fix_guide": guide or ""}
            violations.append(_violation(
                invalid, path, 0,
                "规则配置非法：" + "；".join(errors)))
            continue
        if _path_allowed(path, rule["params"].get("allow_paths")):
            continue
        try:
            violations.extend(_run_rule(text, path, rule))
        except (SyntaxError, ValueError, tokenize.TokenError, IndentationError):  # noqa: swallow（单条规则解析失败时跳过该规则，不影响其他规则与语法闸）
            continue
    return violations


def scan_tree(root, rules=None, *, config_path=None) -> list[dict]:
    """递归扫描目录下全部 .py 文件，返回扁平化违规列表。"""
    if rules is None:
        rules = load_rules(config_path)
    root_path = Path(root)
    violations: list[dict] = []
    if not root_path.exists():
        return violations
    for path in sorted(root_path.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单个文件不可读时跳过，不影响其余文件扫描）
            continue
        violations.extend(check_source(text, path, rules))
    return violations


__all__ = [
    "RULE_OPS",
    "CONFIG_VERSION",
    "LearnedGateConfigError",
    "default_config_path",
    "validate_rule",
    "validate_rules",
    "validate_config",
    "load_rules",
    "upsert_rule",
    "check_source",
    "scan_tree",
]
