"""零依赖多语言仓库地图：跨语言导入边、顶层符号骨架与入度枢纽。"""
from __future__ import annotations

import ast
import posixpath
import re
from collections import defaultdict
from pathlib import Path

LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
}

_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".localtest", ".mypy_cache", ".pytest_cache", "target", "dist",
    "build", ".gradle",
}

_MAX_IMPORT_SPECS = 60
_HEADER_LINES = 8
_BLOCK_SCAN_LINES = 400

_JS_FROM_RE = re.compile(r"\bfrom\s*['\"`][^'\"`]+['\"`]")
_JS_SIDE_RE = re.compile(r"\bimport\s+['\"`][^'\"`]+['\"`]")
_JS_DYNAMIC_RE = re.compile(r"\bimport\s*\(\s*['\"`][^'\"`]+['\"`]")
_GO_BLOCK_RE = re.compile(r"import\s*\(([\s\S]*?)\)")
_GO_SINGLE_RE = re.compile(
    r"^\s*import\s+(?:[A-Za-z_][\w.]*\s+)?['\"`]([^'\"`]+)['\"`]",
    re.MULTILINE,
)
_GO_STRING_RE = re.compile(r"['\"`]([^'\"`]+)['\"`]")
_RUST_USE_RE = re.compile(r"\buse\s+([\s\S]*?);")
_RUST_MOD_RE = re.compile(r"\bmod\s+([A-Za-z_]\w*)\s*;")
_RUST_EXTERN_RE = re.compile(r"\bextern\s+crate\s+([A-Za-z_]\w*)")
_C_INCLUDE_RE = re.compile(
    r"^\s*#\s*include\s*[<\"]([^>\"]+)[>\"]", re.MULTILINE)

_JS_TOP_RULES = [
    ("function", 1, None, re.compile(
        r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+"
        r"([A-Za-z_$][\w$]*)")),
    ("class", 1, None, re.compile(
        r"^(?:export\s+)?(?:abstract\s+)?class\s+"
        r"([A-Za-z_$][\w$]*)")),
    ("interface", 1, None, re.compile(
        r"^(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")),
    ("type", 1, None, re.compile(
        r"^(?:export\s+)?(?:type|enum)\s+([A-Za-z_$][\w$]*)")),
    ("const", 1, None, re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)")),
]

_TOP_RULES = {
    "javascript": _JS_TOP_RULES,
    "typescript": _JS_TOP_RULES,
    "go": [
        ("func", 2, 1, re.compile(
            r"^func\s+(?:\(([^)]*)\)\s*)?([A-Za-z_]\w*)")),
        ("type", 1, None, re.compile(
            r"^type\s+([A-Za-z_]\w*)")),
        ("var", 1, None, re.compile(
            r"^(?:var|const)\s+([A-Za-z_]\w*)")),
    ],
    "rust": [
        ("fn", 1, None, re.compile(
            r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+|"
            r"extern\s+\"[^\"]*\"\s+)?fn\s+([A-Za-z_]\w*)")),
        ("struct", 1, None, re.compile(
            r"^(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|union)\s+"
            r"([A-Za-z_]\w*)")),
        ("impl", 1, None, re.compile(
            r"^(?:pub\s+)?impl\s+([A-Za-z_]\w*)")),
        ("mod", 1, None, re.compile(
            r"^(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)")),
        ("type", 1, None, re.compile(
            r"^(?:pub\s+)?type\s+([A-Za-z_]\w*)")),
    ],
    "c": [
        ("class", 1, None, re.compile(
            r"^(?:template\s*<[\s\S]*?>\s*)?"
            r"(?:class|struct)\s+(?:[A-Za-z_]\w*(?:\s*<[^>]*>)?\s*:\s*"
            r"[^{]+?)?([A-Za-z_]\w*)")),
        ("function", 1, None, re.compile(
            r"^(?!(?:if|for|while|switch|return|sizeof)\b)"
            r"[A-Za-z_][\w:<>*,&\s]*?([A-Za-z_]\w*)\s*\([^;{}]*\)\s*"
            r"(?:const|noexcept|override|final|throw\s*\([^)]*\)|"
            r"=\s*(?:default|delete))*\s*\{")),
    ],
    "cpp": [
        ("class", 1, None, re.compile(
            r"^(?:template\s*<[\s\S]*?>\s*)?"
            r"(?:class|struct)\s+(?:[A-Za-z_]\w*(?:\s*<[^>]*>)?\s*:\s*"
            r"[^{]+?)?([A-Za-z_]\w*)")),
        ("function", 1, None, re.compile(
            r"^(?!(?:if|for|while|switch|return|sizeof)\b)"
            r"[A-Za-z_][\w:<>*,&\s]*?([A-Za-z_]\w*)\s*\([^;{}]*\)\s*"
            r"(?:const|noexcept|override|final|throw\s*\([^)]*\)|"
            r"=\s*(?:default|delete))*\s*\{")),
    ],
}

_JS_METHOD_RE = re.compile(
    r"^\s+(?:(?:public|private|protected|readonly|static|async|get|"
    r"set|abstract|override)\s+)*([A-Za-z_$][\w$]*)\s*"
    r"(?:<[^>]*>)?\s*\(")

_METHOD_RULES = {
    "javascript": _JS_METHOD_RE,
    "typescript": _JS_METHOD_RE,
    "rust": re.compile(
        r"^\s+(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+)?fn\s+"
        r"([A-Za-z_]\w*)"),
    "cpp": re.compile(
        r"^\s+(?:template\s*<[^>]*>\s*)?"
        r"(?:virtual|static|explicit|inline|constexpr)\s*"
        r"[\w:<>*&\s]*?([A-Za-z_]\w*)\s*\([^;{]*\)"),
    "c": re.compile(
        r"^\s+(?:static\s+|inline\s+)*[\w:<>*&\s]*?"
        r"([A-Za-z_]\w*)\s*\([^;{]*\)"),
}

_CLASS_KINDS = {"class", "interface", "struct", "trait", "impl", "enum"}
_CONTROL_NAMES = {"if", "for", "while", "switch", "return", "sizeof",
                  "catch", "else"}


def detect_language(path: str | Path) -> str | None:
    """按后缀返回语言标识，未知后缀返回 None。"""
    return LANGUAGE_BY_SUFFIX.get(Path(path).suffix.lower())


def _step_line_comment(src: str, i: int, out: list[str], keep_strings: bool) -> tuple[int, str]:
    """Consume one character of a line comment and return next index and state."""
    c = src[i]
    if c == "\n":
        out.append(c)
        return i + 1, "code"
    out.append(c if keep_strings else " ")
    return i + 1, "line"


def _step_block_comment(src: str, i: int, out: list[str], keep_strings: bool,
                        depth: int) -> tuple[int, int, str]:
    """Consume one character of a nested block comment and return index, depth and state."""
    n = len(src)
    c = src[i]
    nxt = src[i + 1] if i + 1 < n else ""
    if c == "*" and nxt == "/":
        out.extend((" ", " "))
        depth = max(0, depth - 1)
        return i + 2, depth, "code" if depth == 0 else "block"
    if c == "/" and nxt == "*":
        out.extend((" ", " "))
        return i + 2, depth + 1, "block"
    out.append(c if (keep_strings or c == "\n") else " ")
    return i + 1, depth, "block"


def _closing_quote_len(src: str, i: int, quote: str, triple: bool) -> int:
    """Return the closing quote delimiter length at i for the active string."""
    if triple and src.startswith(quote * 3, i):
        return 3
    if not triple and src[i] == quote:
        return 1
    return 0


def _step_string(src: str, i: int, out: list[str], quote: str, triple: bool,
                 raw: bool, keep_strings: bool) -> tuple[int, str, bool]:
    """Consume one string character and return next index, state and raw flag."""
    n = len(src)
    c = src[i]
    if not raw and c == "\\" and i + 1 < n:
        out.append(c if keep_strings else " ")
        nxt_c = src[i + 1]
        out.append(nxt_c if (keep_strings or nxt_c == "\n") else " ")
        return i + 2, "string", raw
    close_len = _closing_quote_len(src, i, quote, triple)
    if close_len == 3:
        out.extend((quote, quote, quote) if keep_strings else (" ", " ", " "))
        return i + 3, "code", raw
    if close_len == 1:
        out.append(c if keep_strings else " ")
        return i + 1, "code", raw
    if c == "\n" and not triple:
        out.append(c)
        return i + 1, "code", raw
    out.append(c if (keep_strings or c == "\n") else " ")
    return i + 1, "string", raw


def _is_python_raw_prefix(src: str, i: int) -> bool:
    """Return True when the Python string quote at i carries a raw prefix."""
    if i <= 0:
        return False
    if src[i - 1] in "rR":
        return True
    return i >= 2 and src[i - 2] in "rR" and src[i - 1] in "bBuUfF"


def _step_code(src: str, i: int, out: list[str], lang: str,
               keep_strings: bool) -> tuple[int, str, str, bool, bool]:
    """Consume one code character and return index, state, quote, triple, raw."""
    n = len(src)
    c = src[i]
    nxt = src[i + 1] if i + 1 < n else ""
    if lang == "python" and c == "#":
        out.append(" ")
        return i + 1, "line", "", False, False
    if c == "/" and nxt == "/":
        out.extend((" ", " "))
        return i + 2, "line", "", False, False
    if c == "/" and nxt == "*":
        out.extend((" ", " "))
        return i + 2, "block", "", False, False
    if c in ('"', "'", "`"):
        quote = c
        triple = src.startswith(c * 3, i)
        raw = lang == "python" and _is_python_raw_prefix(src, i)
        out.append(c if keep_strings else " ")
        return i + 1, "string", quote, triple, raw
    out.append(c)
    return i + 1, "code", "", False, False


def mask_source(src: str, lang: str, *, keep_strings: bool = False) -> str:
    """把注释与字符串遮蔽为空白并保留换行，使行号不发生漂移。"""
    out: list[str] = []
    i = 0
    n = len(src)
    state = "code"
    quote = ""
    triple = False
    raw = False
    depth = 0
    while i < n:
        if state == "line":
            i, state = _step_line_comment(src, i, out, keep_strings)
        elif state == "block":
            i, depth, state = _step_block_comment(src, i, out, keep_strings, depth)
        elif state == "string":
            i, state, raw = _step_string(src, i, out, quote, triple, raw, keep_strings)
        else:
            i, state, quote, triple, raw = _step_code(src, i, out, lang, keep_strings)
    return "".join(out)

def _compact(text: str, limit: int) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    return collapsed[:limit]


def _header_span(lines: list[str], start: int) -> tuple[str, int]:
    """聚合多行函数签名，并通过花括号或分号确定结束行。"""
    joined: list[str] = []
    brace_line: int | None = None
    semi_line: int | None = None
    end = start + 1
    for j in range(start, min(len(lines), start + _HEADER_LINES)):
        joined.append(lines[j])
        if brace_line is None and "{" in lines[j]:
            brace_line = j
        if brace_line is None and semi_line is None and ";" in lines[j]:
            semi_line = j
            break
        if brace_line is not None:
            break
    header = " ".join(s.strip() for s in joined)
    if brace_line is not None:
        depth = 0
        started = False
        for j in range(start, min(len(lines), start + _BLOCK_SCAN_LINES)):
            for ch in lines[j]:
                if ch == "{":
                    depth += 1
                    started = True
                elif ch == "}":
                    depth -= 1
            if started and depth == 0:
                end = j + 1
                break
    elif semi_line is not None:
        end = semi_line + 1
    return header, end


def _symbol(name: str, kind: str, line: int, end: int,
            signature: str, exported: bool) -> dict:
    return {
        "name": name,
        "kind": kind,
        "line": line + 1,
        "end": end,
        "span": max(1, end - line),
        "signature": signature,
        "exported": bool(exported),
    }


def _python_package(rel: str) -> str:
    stem = rel[:-3] if rel.endswith(".py") else rel
    if stem.endswith("/__init__"):
        return stem[: -len("/__init__")].replace("/", ".")
    return posixpath.dirname(stem).replace("/", ".")


def _python_imports(src: str, rel: str) -> list[str]:
    try:
        tree = ast.parse(src)
    except SyntaxError:  # noqa: swallow（语法损坏的 Python 文件无法提取导入，按空列表跳过）
        return []
    package = _python_package(rel)
    parts = package.split(".") if package else []
    specs: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            specs.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                keep = (parts[:len(parts) - node.level + 1]
                        if node.level > 1 else parts)
                base = ".".join([*keep, base] if base else keep)
            if base:
                specs.append(base)
            for alias in node.names:
                specs.append(f"{base}.{alias.name}" if base else alias.name)
    return _dedupe(specs)


def _py_signature(node: ast.AST) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    args = ast.unparse(node.args)
    sig = f"def {node.name}({args})"
    if getattr(node, "returns", None) is not None:
        sig += f" -> {ast.unparse(node.returns)}"
    return sig


def _python_symbols(src: str) -> list[dict]:
    try:
        tree = ast.parse(src)
    except SyntaxError:  # noqa: swallow（语法损坏的 Python 文件无法提取符号，按空列表跳过）
        return []
    out: list[dict] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "async_function" if isinstance(
                node, ast.AsyncFunctionDef) else "function"
            out.append(_symbol(
                node.name, kind, node.lineno - 1,
                getattr(node, "end_lineno", node.lineno),
                _compact(_py_signature(node), 160),
                not node.name.startswith("_")))
        elif isinstance(node, ast.ClassDef):
            out.append(_symbol(
                node.name, "class", node.lineno - 1,
                getattr(node, "end_lineno", node.lineno),
                _compact(_py_signature(node), 160),
                not node.name.startswith("_")))
            for method in node.body:
                if isinstance(method, (ast.FunctionDef,
                                       ast.AsyncFunctionDef)):
                    out.append(_symbol(
                        method.name, "method", method.lineno - 1,
                        getattr(method, "end_lineno", method.lineno),
                        _compact(_py_signature(method), 160),
                        not method.name.startswith("_")))
    return out


def _js_imports(text: str) -> list[str]:
    specs: list[str] = []
    for regex in (_JS_FROM_RE, _JS_SIDE_RE, _JS_DYNAMIC_RE):
        for match in regex.finditer(text):
            quoted = match.group(0)
            inner = re.search(r"['\"`]([^'\"`]+)['\"`]", quoted)
            if inner:
                specs.append(inner.group(1))
    return _dedupe(specs)


def _go_imports(text: str) -> list[str]:
    specs: list[str] = []
    for block in _GO_BLOCK_RE.findall(text):
        specs.extend(_GO_STRING_RE.findall(block))
    for match in _GO_SINGLE_RE.finditer(text):
        specs.append(match.group(1))
    return _dedupe(specs)


def _rust_imports(text: str) -> list[str]:
    specs: list[str] = []
    for match in _RUST_USE_RE.finditer(text):
        path = re.sub(r"\s+", "", match.group(1))
        if path:
            specs.append(path)
    for match in _RUST_MOD_RE.finditer(text):
        specs.append(match.group(1))
    for match in _RUST_EXTERN_RE.finditer(text):
        specs.append(match.group(1))
    return _dedupe(specs)


def _c_imports(text: str) -> list[str]:
    return _dedupe(_C_INCLUDE_RE.findall(text))


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out[:_MAX_IMPORT_SPECS]


def _exported(lang: str, name: str, header: str) -> bool:
    if lang in ("javascript", "typescript"):
        return "export" in header
    if lang == "go":
        return name[:1].isupper()
    if lang == "rust":
        return header.lstrip().startswith("pub")
    if lang in ("c", "cpp"):
        return not re.search(r"\bstatic\b", header)
    return True


def _top_symbols(lines: list[str], lang: str) -> list[dict]:
    rules = _TOP_RULES.get(lang, [])
    out: list[dict] = []
    for i, line in enumerate(lines):
        if line[:1] in (" ", "\t"):
            continue
        for kind, name_group, receiver_group, pattern in rules:
            match = pattern.match(line)
            if not match:
                continue
            name = match.group(name_group)
            if name in _CONTROL_NAMES:
                continue
            header, end = _header_span(lines, i)
            if kind == "func" and receiver_group is not None and \
                    match.group(receiver_group):
                kind = "method"
            out.append(_symbol(
                name, kind, i, end, _compact(header, 160),
                _exported(lang, name, header)))
            break
    return out


def _class_ranges(symbols: list[dict]) -> list[tuple[int, int, bool]]:
    ranges: list[tuple[int, int, bool]] = []
    for sym in symbols:
        if sym["kind"] in _CLASS_KINDS:
            ranges.append((sym["line"] - 1, sym["end"] - 1,
                           sym["exported"]))
    return ranges


def _method_symbols(lines: list[str], lang: str,
                    ranges: list[tuple[int, int, bool]]) -> list[dict]:
    pattern = _METHOD_RULES.get(lang)
    if pattern is None or not ranges:
        return []
    out: list[dict] = []
    for start, end, class_exported in ranges:
        for i in range(start, end + 1):
            if i >= len(lines):
                break
            line = lines[i]
            if i == start and "{" in line:
                tail = line[line.index("{") + 1:]
                match = pattern.search(tail)
                if match and match.group(1) not in _CONTROL_NAMES:
                    header, span_end = _header_span(lines, i)
                    name = match.group(1)
                    exported = (class_exported
                                if lang in ("javascript", "typescript")
                                else _exported(lang, name, header))
                    out.append(_symbol(
                        name, "method", i, span_end,
                        _compact(header, 160), exported))
                continue
            if not line[:1] in (" ", "\t"):
                continue
            match = pattern.search(line)
            if not match:
                continue
            name = match.group(1)
            if name in _CONTROL_NAMES:
                continue
            header, span_end = _header_span(lines, i)
            exported = (class_exported
                        if lang in ("javascript", "typescript")
                        else _exported(lang, name, header))
            out.append(_symbol(
                name, "method", i, span_end, _compact(header, 160),
                exported))
    return out


def _regex_symbols(src: str, lang: str) -> list[dict]:
    masked = mask_source(src, lang, keep_strings=False)
    lines = masked.splitlines()
    symbols = _top_symbols(lines, lang)
    symbols.extend(_method_symbols(lines, lang, _class_ranges(symbols)))
    symbols.sort(key=lambda s: (s["line"], s["name"]))
    deduped: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for sym in symbols:
        key = (sym["line"], sym["name"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(sym)
    return deduped


def extract_imports(src: str, lang: str, rel: str = "") -> list[str]:
    """提取单文件导入说明符，Python 走 AST，其余语言走词法状态机。"""
    if lang == "python":
        return _python_imports(src, rel)
    if lang in ("javascript", "typescript"):
        return _js_imports(mask_source(src, lang, keep_strings=True))
    if lang == "go":
        return _go_imports(mask_source(src, lang, keep_strings=True))
    if lang == "rust":
        return _rust_imports(mask_source(src, lang, keep_strings=True))
    if lang in ("c", "cpp"):
        return _c_imports(mask_source(src, lang, keep_strings=True))
    return []


def extract_symbols(src: str, lang: str) -> list[dict]:
    """提取顶层函数/类/接口与类内方法的签名和起止行。"""
    if lang == "python":
        return _python_symbols(src)
    if lang in _TOP_RULES:
        return _regex_symbols(src, lang)
    return []


def _iter_source_files(root: Path, max_files: int):
    try:
        candidates = sorted(root.rglob("*"))
    except OSError:  # noqa: swallow（工作区不可枚举时返回空文件流，证据包仍可生成）
        return
    count = 0
    for path in candidates:
        try:
            rel = path.relative_to(root)
        except ValueError:  # noqa: swallow（越界路径不属于该工作区，跳过）
            continue
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        lang = detect_language(path)
        if lang is None:
            continue
        yield path, rel.as_posix(), lang
        count += 1
        if count >= max_files:
            return


def _stem_of(rel: str) -> str:
    for ext in sorted(LANGUAGE_BY_SUFFIX, key=len, reverse=True):
        if rel.endswith(ext):
            return rel[: -len(ext)]
    return rel


def _build_index(files: list[dict]):
    stems: dict[str, list[str]] = defaultdict(list)
    dirs: set[str] = set()
    paths: set[str] = set()
    lang_of: dict[str, str] = {}
    for item in files:
        rel = item["path"]
        paths.add(rel)
        lang_of[rel] = item["lang"]
        stem = _stem_of(rel)
        stems[stem].append(rel)
        parent = posixpath.dirname(stem)
        if parent:
            dirs.add(parent)
        base = posixpath.basename(stem)
        if base in ("__init__", "index"):
            stems[parent].append(rel)
    return stems, dirs, paths, lang_of


def _match_relative(target: str, paths: set[str],
                    preferred_ext: str | None = None) -> str | None:
    if target in paths:
        return target
    exts = ([preferred_ext] if preferred_ext else [])
    exts.extend(ext for ext in LANGUAGE_BY_SUFFIX
                if ext != preferred_ext)
    for ext in exts:
        if target + ext in paths:
            return target + ext
        index_path = posixpath.join(target, "index" + ext)
        if index_path in paths:
            return index_path
    init_path = posixpath.join(target, "__init__.py")
    if init_path in paths:
        return init_path
    return None


def _resolve_spec(spec: str, importer: str, lang: str,
                  stems: dict[str, list[str]], dirs: set[str],
                  paths: set[str], lang_of: dict[str, str]) -> str | None:
    spec = spec.strip().strip("'\"`")
    if not spec or spec.startswith(("http://", "https://")):
        return None
    imp_dir = posixpath.dirname(importer)
    if spec.startswith(".") or \
            Path(spec).suffix.lower() in LANGUAGE_BY_SUFFIX:
        target = posixpath.normpath(posixpath.join(imp_dir, spec))
        preferred = Path(importer).suffix.lower()
        return _match_relative(target, paths, preferred)
    normalized = spec
    if lang == "python" and "." in normalized and "/" not in normalized:
        normalized = normalized.replace(".", "/")
    elif lang == "rust":
        normalized = normalized.replace("::", "/")
        if normalized.startswith("crate/"):
            normalized = normalized[len("crate/"):]
        elif normalized.startswith("self/"):
            normalized = posixpath.join(imp_dir, normalized[len("self/"):])
        elif normalized.startswith("super/"):
            while normalized.startswith("super/"):
                normalized = normalized[len("super/"):]
                imp_dir = posixpath.dirname(imp_dir)
            normalized = posixpath.join(imp_dir, normalized)
    hits: list[str] = []
    if "/" in normalized:
        for key, rels in stems.items():
            if key == normalized or key.endswith("/" + normalized):
                hits.extend(rels)
    else:
        base = normalized
        for key, rels in stems.items():
            if posixpath.basename(key) != base:
                continue
            if posixpath.dirname(key) == imp_dir:
                hits.extend(rels)
    hits = sorted(set(hits))
    if len(hits) == 1:
        return hits[0]
    same_lang = [hit for hit in hits if lang_of.get(hit) == lang]
    if len(same_lang) == 1:
        return same_lang[0]
    return None


def _empty_map() -> dict:
    return {
        "modules": 0,
        "edges": 0,
        "languages": {},
        "hubs": [],
        "links": [],
        "skeleton": [],
        "truncated": False,
    }


def build_repomap(root: str | Path, *, max_files: int = 400,
                  hub_top_k: int = 12, skeleton_files: int = 12,
                  symbols_per_file: int = 10,
                  signature_limit: int = 160,
                  links_limit: int = 50) -> dict:
    """扫描工作区生成跨语言模块、解析边、入度枢纽与有界符号骨架。"""
    root = Path(root)
    files: list[dict] = []
    truncated = False
    for path, rel, lang in _iter_source_files(root, max_files):
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（无读取权限的源文件跳过，不影响其他模块）
            continue
        files.append({
            "path": rel,
            "lang": lang,
            "imports": extract_imports(src, lang, rel),
            "symbols": extract_symbols(src, lang),
        })
        if len(files) >= max_files:
            truncated = True
    if not files:
        return _empty_map()
    stems, dirs, paths, lang_of = _build_index(files)
    indegree: dict[str, int] = defaultdict(int)
    links: list[dict] = []
    seen_edges: set[tuple[str, str]] = set()
    for item in files:
        source = item["path"]
        for spec in item["imports"]:
            target = _resolve_spec(
                spec, source, item["lang"], stems, dirs, paths, lang_of)
            if target is None or target == source:
                continue
            edge = (source, target)
            if edge in seen_edges:
                continue
            seen_edges.add(edge)
            indegree[target] += 1
            links.append({"from": source, "to": target})
    hubs = sorted(
        indegree.items(), key=lambda kv: (-kv[1], kv[0])
    )[:hub_top_k]
    ranked = sorted(
        files, key=lambda item: (-indegree.get(item["path"], 0),
                                 item["path"]))
    skeleton: list[dict] = []
    for item in ranked:
        if len(skeleton) >= skeleton_files:
            break
        symbols = item["symbols"][:symbols_per_file]
        if not symbols:
            continue
        skeleton.append({
            "path": item["path"],
            "lang": item["lang"],
            "symbols": [
                {**sym, "signature": sym["signature"][:signature_limit]}
                for sym in symbols
            ],
        })
    languages: dict[str, int] = defaultdict(int)
    for item in files:
        languages[item["lang"]] += 1
    return {
        "modules": len(files),
        "edges": len(links),
        "languages": dict(sorted(languages.items())),
        "hubs": [{"path": path, "dependents": count}
                 for path, count in hubs],
        "links": links[:links_limit],
        "skeleton": skeleton,
        "truncated": truncated,
    }
