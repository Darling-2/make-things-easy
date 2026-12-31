"""注释债棘轮：普通代码注释只许降不许升（工具指令与外部 URL 不计入）。"""
from __future__ import annotations

import ast
import io
import json
import re
import tokenize
from pathlib import Path

BASELINE_REL = "config/comment-baseline.json"
DEFAULT_PATHS = ("src", "scripts", "bin", "lib", "plugins", "hooks")
_ALLOW_RE = re.compile(r"noqa|type:\s*ignore|pylint|fmt:|pragma", re.I)
_URL_RE = re.compile(r"https?://", re.I)


def is_allowed_comment(text: str) -> bool:
    s = str(text or "").strip()
    if s.startswith("#!"):
        return True
    if _ALLOW_RE.search(s) or _URL_RE.search(s):
        return True
    return False


def count_text(src: str) -> int:
    """返回一段源码中普通注释 token 数（不含 docstring/指令/URL）。"""
    n = 0
    try:
        toks = tokenize.generate_tokens(io.StringIO(src).readline)
        for tok in toks:
            if tok.type == tokenize.COMMENT and not is_allowed_comment(tok.string):
                n += 1
    except (tokenize.TokenError, IndentationError, SyntaxError):  # noqa: swallow（不可分词/语法坏的源码无法统计注释，按 0 处理）
        return 0
    return n


def count_file(path: Path) -> int:
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（单个文件读不到按 0 处理，不影响其他文件计债）
        return 0
    return count_text(src)


def count_docstring_text(src: str) -> int:
    """返回"远超一行的 docstring 散文"行数：每个 docstring 首行免费，其余非空行计债。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:  # noqa: swallow（语法坏的文件无法解析 docstring，按 0 处理，由语法闸单独报）
        return 0
    total = 0
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef,
                                 ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        ds = ast.get_docstring(node, clean=False)
        if not ds:
            continue
        nonempty = sum(1 for line in ds.splitlines() if line.strip())
        total += max(0, nonempty - 1)
    return total


def count_docstring_file(path: Path) -> int:
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（单个文件读不到按 0 处理，不影响其他文件计债）
        return 0
    return count_docstring_text(src)


def _iter_py(stack: Path, paths=None):
    root = Path(stack)
    dirs = paths if paths is not None else [root / d for d in DEFAULT_PATHS]
    for d in dirs:
        d = Path(d)
        if not d.exists():
            continue
        for p in sorted(d.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                rel = p.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel = p.as_posix()
            yield p, rel


def scan(stack: Path, paths=None) -> dict[str, int]:
    out: dict[str, int] = {}
    for p, rel in _iter_py(stack, paths):
        n = count_file(p)
        if n > 0:
            out[rel] = n
    return out


def scan_docstrings(stack: Path, paths=None) -> dict[str, int]:
    out: dict[str, int] = {}
    for p, rel in _iter_py(stack, paths):
        n = count_docstring_file(p)
        if n > 0:
            out[rel] = n
    return out


def load_baseline(stack: Path) -> tuple[dict | None, str]:
    path = Path(stack) / BASELINE_REL
    if not path.is_file():
        return None, f"缺少 {BASELINE_REL}"
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # noqa: swallow（基线损坏按错误返回，由调用方报告）
        return None, f"{BASELINE_REL} 无法解析：{type(exc).__name__}"
    if not isinstance(obj, dict) or not isinstance(obj.get("files"), dict):
        return None, f"{BASELINE_REL} 缺少 files 对象"
    docs = obj.get("docstrings") if isinstance(obj.get("docstrings"), dict) else {}
    out = {"comments": {}, "docstrings": {}}
    for key, bucket in (("files", "comments"), ("docstrings", "docstrings")):
        raw = obj.get(key) if isinstance(obj.get(key), dict) else {}
        for k, v in raw.items():
            try:
                out[bucket][str(k)] = int(v)
            except (TypeError, ValueError):  # noqa: swallow（基线里的非整数脏值跳过，不因一项坏数据丢整张基线）
                continue
    return out, ""


def compare(current: dict[str, int], baseline: dict[str, int],
            *, kind: str = "comment_debt",
            label: str = "普通注释") -> list[dict]:
    problems: list[dict] = []
    for rel in sorted(current):
        cur = int(current[rel])
        old = int(baseline.get(rel, 0))
        if cur > old:
            problems.append({
                "file": rel, "line": 0, "kind": kind,
                "msg": (f"{label} {cur} 行超过基线 {old}（只许降不许升）："
                        "删除/迁移到测试/断言/ADR，或只留外部 URL 与工具指令"),
            })
    for rel in sorted(set(baseline) - set(current)):
        if int(baseline[rel]) > 0:
            problems.append({
                "file": rel, "line": 0, "kind": f"{kind}_stale",
                "msg": f"基线指向的文件已无{label}或已不存在——同步下调基线（只许降）",
            })
    return problems


def check(stack: Path, paths=None) -> list[dict]:
    baseline, why = load_baseline(stack)
    if baseline is None:
        return [{"file": str(Path(stack) / BASELINE_REL), "line": 0,
                 "kind": "comment_debt", "msg": why}]
    problems = compare(scan(stack, paths), baseline["comments"])
    problems += compare(scan_docstrings(stack, paths), baseline["docstrings"],
                        kind="docstring_debt", label="docstring 散文")
    return problems


__all__ = ["BASELINE_REL", "DEFAULT_PATHS", "is_allowed_comment",
           "count_text", "count_file", "count_docstring_text",
           "count_docstring_file", "scan", "scan_docstrings",
           "load_baseline", "compare", "check"]
