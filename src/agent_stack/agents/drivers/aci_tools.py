import ast
import fnmatch
import json
import os
import re
import tempfile
from pathlib import Path

from agent_stack.core.repomap import LANGUAGE_BY_SUFFIX, extract_symbols
from agent_stack.core.velocity_control import (
    adaptive_step_extension,
    extend_step_budget,
    velocity_halt_signal,
)

MAX_TOOL_OUTPUT = 8 * 1024
MAX_SEARCH_MATCHES = 50
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
BINARY_SNIFF_BYTES = 8192
MAX_PAGE_LINES = 400
SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".localtest", ".mypy_cache", ".pytest_cache", ".tox",
}
STEP_BUDGETS = {"lite": 16, "medium": 32, "heavy": 64}


def _prop(kind, desc):
    return {"type": kind, "description": desc}


def _schema(name, desc, props, required):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props,
                       "required": required}}}


SCHEMAS = {
    "edit_file": _schema(
        "edit_file", "对文件做唯一精确字符串替换并原子落盘；.py/.json 落盘前语法预检",
        {"path": _prop("string", "相对工作目录的文件路径"),
         "old_text": _prop("string", "必须唯一命中的原文片段"),
         "new_text": _prop("string", "替换后的文本")},
        ["path", "old_text", "new_text"]),
    "outline_file": _schema(
        "outline_file",
        "提取代码文件符号大纲：Python 为类/函数/异步函数签名与起止行，"
        "TS/JS/Go/Rust/C/C++ 为顶层符号与起止行",
        {"path": _prop("string",
                       "相对工作目录的文件路径（.py/.ts/.js/.go/.rs/.c/.cpp 等）")},
        ["path"]),
    "search_code": _schema(
        "search_code", "用正则跨文件搜索代码，返回文件路径、行号与上下文",
        {"pattern": _prop("string", "Python 正则表达式"),
         "path": _prop("string", "搜索根目录或文件，默认当前目录"),
         "path_glob": _prop("string", "可选文件名通配，如 *.py"),
         "context_lines": _prop("integer", "匹配行上下文行数，默认 2")},
        ["pattern"]),
}

HELP = (
    "\n## 增量编辑、分页读取与代码检索\n"
    '  {"tool": "edit_file", "args": {"path": "相对路径", "old_text": "唯一原文", "new_text": "新文本"}}\n'
    '  {"tool": "outline_file", "args": {"path": "相对路径"}}\n'
    '  {"tool": "search_code", "args": {"pattern": "正则", "path_glob": "*.py", "context_lines": 2}}\n'
    "  read_file 可传 start_line/end_line 按行区间分页读取（行号从 1 开始）。\n"
)


def resolve_max_steps(explicit, depth_tier, default=8):
    if explicit:
        return max(1, int(explicit))
    tier = str(depth_tier or "").strip().lower()
    return STEP_BUDGETS.get(tier, max(1, default))


DIFFICULTY_TIER_ALIASES = {"light": "lite", "normal": "medium",
                          "heavy": "heavy"}
OUTLINE_SYMBOL_LANGS = ("typescript", "javascript", "go", "rust", "c", "cpp")
OUTLINE_LANG_LABEL = "TypeScript/JavaScript/Go/Rust/C/C++"


def request_depth_tier(req):
    depth = str(getattr(req, "depth_tier", "") or "").strip().lower()
    if depth in STEP_BUDGETS:
        return depth
    difficulty = str(getattr(req, "difficulty", "") or "").strip().lower()
    return DIFFICULTY_TIER_ALIASES.get(difficulty, "")


def request_step_budget(req, explicit, configured=8):
    tier = request_depth_tier(req)
    if explicit:
        return resolve_max_steps(explicit, tier, configured)
    if tier in STEP_BUDGETS:
        return STEP_BUDGETS[tier]
    return resolve_max_steps(None, None, configured)


def adaptive_step_budget(req, explicit, configured=8, samples=None, **kwargs):
    """Return (steps, extension_decision); no samples keeps fixed budget behavior."""
    base = request_step_budget(req, explicit, configured)
    if not samples:
        return base, None
    return extend_step_budget(base, samples, **kwargs)


def velocity_step_decision(current_steps, samples, **kwargs):
    """Return (steps, decision); a detected spin keeps the budget flat and escalates."""
    steps = max(0, int(current_steps or 0))
    halt = velocity_halt_signal(samples, **kwargs)
    if halt is not None:
        return steps, halt
    return extend_step_budget(current_steps, samples, **kwargs)


def step_progress_sample(name, args, result, *, ok=None):
    """Build one objective progress sample from a single tool call outcome."""
    text = str(result or "")
    success = (not text.startswith("ERROR")) if ok is None else bool(ok)
    canon = _canon_args(args)[:120]
    sample = {
        "passed_checks_delta": 1 if success else 0,
        "error_reduction": 0,
        "errors_delta": 0 if success else 1,
        "artifacts_delta": 1 if (
            success and name in ("edit_file", "write_file")) else 0,
        "probes_passed": 1 if (
            success and name in ("run_command", "run_script")) else 0,
        "invalid_calls": 0,
    }
    if not success:
        sample["failure_fingerprints"] = [f"{name}:{canon}:{text[:80]}"]
    return sample


def extend_steps_on_progress(steps, samples, *, batch=4, **kwargs):
    """Extend the loop step limit by one batch while the progress slope is positive."""
    current = max(0, int(steps or 0))
    if not samples:
        return current
    decision = adaptive_step_extension(samples, batch=batch, **kwargs)
    if decision.get("action") == "extend":
        return current + int(decision.get("extra_steps") or 0)
    return current


def _canon_args(args):
    try:
        return json.dumps(args or {}, sort_keys=True, ensure_ascii=False,
                          default=str)
    except (TypeError, ValueError):
        return str(args)


def _repeat_correction(name, args):
    detail = _canon_args(args)
    if len(detail) > 200:
        detail = detail[:200] + "…"
    return (f"检测到连续 3 次相同的失败工具调用 {name}({detail})。"
            "请停止原样重试：先读取相关文件或报错定位根因，更换参数或策略；"
            "若该工具无法完成目标，改用其他工具或输出 BLOCKED 说明原因。")


class RepeatGuard:
    def __init__(self):
        self._key = None
        self._count = 0
        self._warned = False

    def reset(self):
        self._key = None
        self._count = 0
        self._warned = False

    def observe(self, name, args, result):
        if not str(result or "").startswith("ERROR"):
            self.reset()
            return ""
        key = (str(name), _canon_args(args))
        if key != self._key:
            self._key, self._count, self._warned = key, 1, False
        else:
            self._count += 1
        if self._count >= 3 and not self._warned:
            self._warned = True
            return _repeat_correction(name, args)
        return ""


def _line_number(text, pos):
    return text.count("\n", 0, pos) + 1


def _find_positions(text, needle):
    positions, start = [], 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            break
        positions.append(idx)
        start = idx + 1
    return positions


def _candidate_lines(text, anchor):
    if len(anchor) < 4:
        return []
    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        if anchor in line:
            rows.append(f"  L{n}: {line.strip()[:160]}")
            if len(rows) >= 5:
                break
    return rows


def _no_match_message(text, old_text):
    first = old_text.splitlines()[0].strip() if old_text.splitlines() else ""
    candidates = _candidate_lines(text, first)
    if candidates:
        return ("ERROR: old_text 未精确命中，最接近的候选行：\n"
                + "\n".join(candidates)
                + "\n请核对缩进、空白与换行后重试，文件未被修改。")
    return ("ERROR: old_text 未精确命中，文件未被修改。"
            f"首行锚点：{first[:80]!r}")


def _multi_match_message(text, positions):
    lines = text.splitlines()
    locs = []
    for pos in positions[:10]:
        n = _line_number(text, pos)
        snippet = lines[n - 1].strip()[:160] if 1 <= n <= len(lines) else ""
        locs.append(f"  L{n}: {snippet}")
    extra = f"\n  …另有 {len(positions) - 10} 处命中" if len(positions) > 10 else ""
    return (f"ERROR: old_text 命中 {len(positions)} 处，要求唯一精确匹配；候选：\n"
            + "\n".join(locs) + extra
            + "\n请扩大 old_text 上下文使其唯一，文件未被修改。")


def _error_context(path, content, lineno, msg, kind):
    lines = content.splitlines()
    if not lineno or lineno < 1 or lineno > len(lines):
        return f"ERROR: 写入被拒绝：{kind} 校验失败 {path.name}: {msg}"
    rows = []
    for n in range(max(1, lineno - 2), min(len(lines), lineno + 2) + 1):
        mark = ">>" if n == lineno else "  "
        rows.append(f"{mark} L{n}: {lines[n - 1][:160]}")
    return (f"ERROR: 写入被拒绝：{kind} 语法校验失败 "
            f"{path.name}:{lineno}: {msg}\n" + "\n".join(rows))


def _precheck(path, content):
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(content, filename=str(path))
        except SyntaxError as exc:
            return _error_context(path, content, exc.lineno,
                                 exc.msg or "语法错误", "Python")
    elif suffix == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return _error_context(path, content, exc.lineno, exc.msg, "JSON")
    return None


def _atomic_write(path, content):
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:  # noqa: swallow（读不到旧文件权限时退回默认 0o644）
        mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=".aci-edit-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:  # noqa: swallow（临时文件清理失败不掩盖原始写入异常）
            pass
        raise


def edit_file(path, old_text, new_text):
    if not isinstance(path, str) or not path.strip():
        return "ERROR: edit_file 需要非空 path"
    if not isinstance(old_text, str) or not isinstance(new_text, str):
        return "ERROR: edit_file 需要字符串 old_text/new_text"
    if old_text == "":
        return "ERROR: old_text 不能为空"
    target = Path(path)
    if not target.is_file():
        return f"ERROR: 不是文件：{path}"
    try:
        text = target.read_bytes().decode("utf-8")
    except OSError as exc:
        return f"ERROR: 读取文件失败：{exc}"
    except UnicodeDecodeError as exc:
        return f"ERROR: 文件不是 UTF-8 文本：{exc}"
    positions = _find_positions(text, old_text)
    if not positions:
        return _no_match_message(text, old_text)
    if len(positions) > 1:
        return _multi_match_message(text, positions)
    if old_text == new_text:
        return f"OK: 替换前后内容相同，未改写 {target.name}"
    start = positions[0]
    updated = text[:start] + new_text + text[start + len(old_text):]
    rejected = _precheck(target, updated)
    if rejected:
        return rejected
    try:
        _atomic_write(target, updated)
    except OSError as exc:
        return f"ERROR: 原子写入失败：{exc}"
    return (f"OK: 已编辑 {target.name} "
            f"（{len(old_text)} 字符 -> {len(new_text)} 字符）")


def read_page(path, start_line=None, end_line=None,
              max_lines=MAX_PAGE_LINES, max_chars=MAX_TOOL_OUTPUT):
    try:
        start = int(start_line) if start_line is not None else 1
        end = int(end_line) if end_line is not None else 0
    except (TypeError, ValueError):  # noqa: swallow（分页参数非整数时返回参数错误）
        return "ERROR: start_line/end_line 必须是整数"
    start = max(1, start)
    if end and end < start:
        return f"ERROR: end_line({end}) 小于 start_line({start})"
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        return f"ERROR: 无法打开文件：{exc}"
    rows, total, truncated = [], 0, False
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace",
                       newline="") as fh:
            fd = -1
            for lineno, raw_line in enumerate(fh, 1):
                if lineno < start:
                    continue
                if end and lineno > end:
                    break
                rendered = f"{lineno:>6}\t{raw_line.rstrip(chr(13) + chr(10))}"
                if len(rows) >= max_lines or total + len(rendered) > max_chars:
                    truncated = True
                    break
                rows.append(rendered)
                total += len(rendered) + 1
    except OSError as exc:
        return f"ERROR: 分页读取失败：{exc}"
    finally:
        if fd >= 0:
            os.close(fd)
    if not rows:
        if truncated:
            return "…（单行即超过输出上限，请缩小 end_line 区间或减小行长）"
        return f"（第 {start} 行起没有可显示的内容，文件可能短于该区间）"
    output = "\n".join(rows)
    if truncated:
        output += "\n…（达到分页上限，可缩小区间或用 end_line 继续读取）"
    return output


def _signature(node):
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(base) for base in node.bases)
        return f"{node.name}({bases})" if bases else node.name
    return f"{node.name}({ast.unparse(node.args)})"


def _outline_structured(target, lang):
    try:
        source = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"ERROR: 读取文件失败：{exc}"
    try:
        symbols = extract_symbols(source, lang)
    except Exception as exc:  # noqa: swallow（多语言符号提取器异常时返回错误，不拖垮工具循环）
        return f"ERROR: 符号提取失败：{exc}"
    if not symbols:
        return f"（{target.name} 没有可提取的符号）"
    lines = [f"{target.name}: {len(symbols)} 个符号"]
    for sym in symbols:
        end = sym.get("end") or sym.get("line")
        lines.append(f'{sym.get("kind") or "symbol"} {sym.get("name")} '
                     f'[{sym.get("line")}-{end}]')
    return "\n".join(lines)


def _outline_other_language(target, suffix):
    lang = LANGUAGE_BY_SUFFIX.get(suffix)
    if lang not in OUTLINE_SYMBOL_LANGS:
        return (f"outline_file 目前仅支持 Python(.py) 及 "
                f"{OUTLINE_LANG_LABEL} 等已注册语言：{target.name}")
    return _outline_structured(target, lang)


def outline_file(path):
    target = Path(path)
    if not target.is_file():
        return f"ERROR: 不是文件：{path}"
    if target.suffix.lower() != ".py":
        return _outline_other_language(target, target.suffix.lower())
    try:
        source = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"ERROR: 读取文件失败：{exc}"
    try:
        tree = ast.parse(source, filename=str(target))
    except SyntaxError as exc:
        return (f"ERROR: 语法错误，无法提取轮廓：{exc.msg} "
                f"（第 {exc.lineno} 行）")
    rows = []

    def walk(node, depth):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef,
                                  ast.AsyncFunctionDef)):
                rows.append((depth, child))
                walk(child, depth + 1)

    walk(tree, 0)
    if not rows:
        return f"（{target.name} 没有类或函数定义）"
    lines = [f"{target.name}: {len(rows)} 个定义"]
    for depth, node in rows:
        if isinstance(node, ast.ClassDef):
            kind = "class"
        elif isinstance(node, ast.AsyncFunctionDef):
            kind = "async def"
        else:
            kind = "def"
        end_line = getattr(node, "end_lineno", None) or node.lineno
        lines.append("  " * depth + f"{kind} {_signature(node)} "
                    f"[{node.lineno}-{end_line}]")
    return "\n".join(lines)


def _rel_label(full, root_path, single_file):
    if single_file:
        return Path(full).name
    return os.path.relpath(full, root_path).replace(os.sep, "/")


def _merge_windows(hits, n_lines, context):
    windows = []
    for idx in hits:
        lo, hi = max(0, idx - context), min(n_lines, idx + context + 1)
        if windows and lo <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], hi))
        else:
            windows.append((lo, hi))
    return windows


def _search_targets(root_path):
    """Return searchable files under root_path without following symlinks."""
    if root_path.is_file():
        return [str(root_path)]
    files = []
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS
                       and not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                files.append(full)
    return files


def _search_prepare(pattern, context_lines, root, cwd):
    """Validate search arguments and return regex, context, paths, files and error."""
    if not pattern:
        return None, 0, None, False, [], "ERROR: search_code 需要 pattern"
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return None, 0, None, False, [], f"ERROR: 非法正则表达式：{exc}"
    try:
        context = int(context_lines)
    except (TypeError, ValueError):  # noqa: swallow（上下文行数非法时返回参数错误）
        return None, 0, None, False, [], "ERROR: context_lines 必须是整数"
    context = max(0, context)
    root_path = Path(root)
    cwd_path = Path(cwd).resolve() if cwd else None
    if cwd_path:
        try:
            resolved = root_path.resolve()
        except OSError as exc:
            return None, 0, None, False, [], f"ERROR: 搜索路径无效：{exc}"
        if resolved != cwd_path and cwd_path not in resolved.parents:
            return None, 0, None, False, [], "ERROR: 搜索路径超出工作目录边界"
    if not root_path.exists():
        return None, 0, None, False, [], f"ERROR: 搜索路径不存在：{root}"
    single_file = root_path.is_file()
    return regex, context, root_path, single_file, _search_targets(root_path), None


def _search_file_blocks(full, rel, regex, path_glob, sensitive_fn,
                        context, max_blocks):
    """Return hit count and formatted context blocks for one candidate file."""
    try:
        data = Path(full).read_bytes()
    except OSError:  # noqa: swallow（单个文件不可读时跳过，继续搜索其余文件）
        return 0, []
    if len(data) > MAX_SEARCH_FILE_BYTES or \
            b"\x00" in data[:BINARY_SNIFF_BYTES]:
        return 0, []
    if path_glob and not (fnmatch.fnmatchcase(rel, path_glob)
                          or fnmatch.fnmatchcase(Path(full).name, path_glob)):
        return 0, []
    if sensitive_fn is not None:
        try:
            if sensitive_fn(Path(rel)):
                return 0, []
        except Exception:  # noqa: swallow（敏感判定异常按跳过处理，避免读入受保护文件）
            return 0, []
    lines = data.decode("utf-8", "replace").splitlines()
    hits = [i for i, line in enumerate(lines) if regex.search(line)]
    if not hits:
        return 0, []
    blocks = []
    hit_set = set(hits)
    for lo, hi in _merge_windows(hits, len(lines), context):
        if len(blocks) >= max_blocks:
            break
        body = []
        for i in range(lo, hi):
            mark = ">" if i in hit_set else " "
            body.append(f"{mark} {i + 1:>5}: {lines[i][:200]}")
        blocks.append(f"{rel}:{lo + 1}\n" + "\n".join(body))
    return len(hits), blocks


def _render_search_output(blocks, hit_total, max_matches, max_chars):
    """Render search blocks with match-limit and character-limit notices."""
    output, total = [], 0
    char_capped = False
    for block in blocks:
        if total + len(block) > max_chars:
            char_capped = True
            break
        output.append(block)
        total += len(block) + 1
    if len(blocks) >= max_matches:
        output.append(f"…（达到 {max_matches} 个上下文块上限，更多结果未显示）")
    if char_capped:
        output.append("…（结果过长已截断，请缩小路径、glob 或上下文行数）")
    return f"找到 {hit_total} 处匹配\n" + "\n--\n".join(output)


def search_code(pattern, path_glob="", context_lines=2, root=".",
                cwd=None, sensitive_fn=None, max_matches=MAX_SEARCH_MATCHES,
                max_chars=MAX_TOOL_OUTPUT):
    """Search files by regex and return bounded context blocks with line numbers."""
    regex, context, root_path, single_file, files, error = _search_prepare(
        pattern, context_lines, root, cwd)
    if error:
        return error
    blocks, hit_total = [], 0
    for full in files:
        if len(blocks) >= max_matches:
            break
        rel = _rel_label(full, root_path, single_file)
        hit_count, new_blocks = _search_file_blocks(
            full, rel, regex, path_glob, sensitive_fn, context,
            max_matches - len(blocks))
        if hit_count:
            hit_total += hit_count
            blocks.extend(new_blocks)
    if not blocks:
        return "（无匹配）"
    return _render_search_output(blocks, hit_total, max_matches, max_chars)
