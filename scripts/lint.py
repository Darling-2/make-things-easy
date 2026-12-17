#!/usr/bin/env python3
"""lint.py — 无依赖静态检查（未定义名字 / 吞异常 / 语法 / 逐字重复函数）

为什么自己写
-----------
树莓派上没有 pyflakes / flake8 / ruff，装它们要联网且会拖依赖。
但这几类错误恰恰是我反复犯的：
  · 未定义名字（`args.cmd` 写成 `a.cmd`、调不存在的 `_sh()`）
  · 被吞的异常（`except: pass` 让 NameError 静默消失）
  · 逐字重复的函数（"感知不到已有实现，在新文件里再写一遍"——
    两份实现各自被改，语义悄悄分叉；2026-11-15 审计出 21 组后闸门化）

用标准库就能查：
  · 语法 → `py_compile`
  · 未定义名字 → `symtable`（拿到每个作用域的 global/free 标记）+ `ast`
  · 吞异常 → `ast` 找 except 体只有 pass/continue/return 且无 log/print
  · 重复函数 → 归一化 body 指纹（保留名字/字面量，去空白/注释）跨文件比对

用法
----
    lint.py                 # 检查默认目录
    lint.py --json          # 机器可读
    lint.py --paths a b     # 指定路径
退出码：0 干净；1 有问题
"""
from __future__ import annotations

import ast
import builtins
import json
import py_compile
import symtable
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HOME = Path.home()
STACK = Path(__file__).resolve().parents[1]
# 重复指纹口径住在 src/agent_stack/ops/hygiene.py（唯一出处）——
# 终审材料与周检报告用同一套；lint 只是消费方之一。
#
# ⚠ 必须先移除再置顶，不能"已在 sys.path 就跳过"：site-packages 的
# .pth 会把主仓 src **追加**在 sys.path 末尾，而 worktree 的 editable
# 安装（如 epic 切片 pip install -e）指向的路径按字母序排在更前面——
# 去重守卫看到"已在"就放弃置顶，于是主仓排 worktree 之后被劫持。
# 实锤 2026-11-16：全系统 due 任务崩 10h+，就是这一行守卫反杀。
_SRC = STACK / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))
from agent_stack.ops.hygiene import (  # noqa: E402
    DUP_MARK,
    DUP_MIN_NODES,
    dup_key as _dup_key,
)
#: 默认扫哪些目录。**`src` 必须在里面**：v3 的整个正文（contracts/core/
#: gateways/agents/flow/ops…）都住在那儿，而这里以前只列 v2 的
#: `scripts/bin/lib/plugins/hooks`——于是 `agent-stack doctor` 每轮都报
#: "静态检查"，却从没看过一行 v3 代码：未定义名字、语法错误、被吞的异常
#: 三条闸对新引擎全部是空转。2026-11-04 补上，当场扫出 30 处未声明的吞异常
#: （其中 4 处是真问题：租约续租静默失败、敲门静默失败、备份失败仍继续改
#: Hermes 配置、账本写不进无任何痕迹；见本批次提交说明）。
DEFAULT_PATHS = ["src", "scripts", "bin", "lib", "plugins", "hooks"]
BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__",
                                 "__builtins__", "__spec__", "__loader__"}
# `from __future__ import annotations` 会让 symtable 里冒出一个
# `__conditional_annotations__` 的隐式符号——这是 CPython 的实现细节，不是真未定义。
IGNORE_NAMES = {"__conditional_annotations__"}


def py_files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_file() and p.suffix == ".py":
            out.append(p)
        elif p.is_dir():
            out += sorted(p.rglob("*.py"))
    return [x for x in out if "__pycache__" not in x.parts]


# ── 1. 语法 ─────────────────────────────────────────────────
def check_syntax(p: Path) -> list[dict]:
    try:
        py_compile.compile(str(p), cfile=str(Path(tempfile.gettempdir()) / "x.pyc"),
                           doraise=True)
        return []
    except py_compile.PyCompileError as exc:
        return [{"file": str(p), "line": 0, "kind": "syntax",
                 "msg": str(exc).splitlines()[-1][:160]}]
    except Exception as exc:  # noqa: BLE001
        return [{"file": str(p), "line": 0, "kind": "syntax",
                 "msg": f"{type(exc).__name__}: {exc}"[:160]}]


# ── 2. 未定义名字 ───────────────────────────────────────────
def _module_level_names(tree: ast.Module) -> set[str]:
    """**只**收集模块作用域里定义过的名字。

    第一版用 `ast.walk(tree)` 扫了整棵树，把函数内部的局部变量
    （`for x in ...`、`with ... as f`、参数）也算成"模块级已定义"——
    于是任何与局部变量同名的未定义引用都会被漏掉。
    这是假阴性：检查看起来通过，真 bug 还在。

    现在只递归模块级的语句（if/try/for/while/with 会带来新绑定），
    遇到函数/类定义只取其名字，不进它们的 body。
    """
    names: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            return                     # 不进 body：那是另一个作用域
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        for child in ast.iter_child_nodes(node):
            # 表达式里的 Name(Store) 已在上面收集，这里只继续往下走语句
            visit(child)

    for stmt in tree.body:
        visit(stmt)
    return names


def check_undefined(p: Path) -> list[dict]:
    """用 symtable 找"引用但从未定义"的全局名。

    判据保守：只报**在模块里完全找不到定义、也不是内建**的名字，
    宁可漏报也不误报（误报会让 doctor 失去可信度）。
    """
    src = p.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src)
        st = symtable.symtable(src, str(p), "exec")
    except SyntaxError:
        return []          # 语法错由 check_syntax 报

    module_names = _module_level_names(tree)
    # 星号导入无法静态判断，出现就整体放宽
    if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
           for n in ast.walk(tree)):
        return []

    out: list[dict] = []

    def walk(table: symtable.SymbolTable) -> None:
        for sym in table.get_symbols():
            name = sym.get_name()
            if not sym.is_global() or sym.is_assigned() or sym.is_imported():
                continue
            if name in BUILTINS or name in module_names or name in IGNORE_NAMES:
                continue
            out.append({"file": str(p), "line": 0, "kind": "undefined",
                        "msg": f"引用了未定义的名字：{name}"})
        for child in table.get_children():
            walk(child)

    walk(st)
    # 去重（同一名字可能在多处作用域出现）
    seen, uniq = set(), []
    for o in out:
        if o["msg"] in seen:
            continue
        seen.add(o["msg"])
        uniq.append(o)
    return uniq


#: 吞异常白名单标记。写在 `except` 那一行行尾。
SWALLOW_MARK = "noqa: swallow"
#: 理由最短长度（括号里的字数）。低于这个数基本说不清"丢了什么"。
MIN_REASON = 8
#: 同一句理由最多允许出现在几处。超过即判定为橡皮图章。
#: 阈值不是越小越好：同一段样板代码里两三处用同一句话是诚实的
#: （它们确实丢的是同一样东西），十几处复用一句就是"先写一句到处贴"。
MAX_REASON_REUSE = 4

#: 无论重复几次都不算理由的套话。这些句子对任何异常都成立，
#: 于是"写了理由"和"没写理由"在闸门眼里没有区别。
GENERIC_REASONS = (
    "防御性清理：失败可忽略", "防御性处理", "忽略异常", "失败可忽略",
    "不影响主流程", "无关紧要", "just in case", "ignore", "defensive",
)

#: 指向别处的理由。"同上"在评审时读起来像有理由，但下一行代码被删掉后
#: 它就指向空气——而且它天生不参与复用统计（各自带后缀就成不同字符串）。
POINTER_WORDS = ("同上", "见上", "同上。", "同上，", "同前", "如前")


def _swallow_sites(src: str) -> list[tuple[int, str]]:
    """除异常被真正处理掉以外的所有 `except`。

    返回 (行号, 标记后面的理由文字)；没写标记时理由为 None。
    体里有 log/print 的不算吞异常（异常已经留下了痕迹）。
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    lines = src.splitlines()
    out: list[tuple[int, str | None]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        body = node.body or []
        trivial = all(
            isinstance(x, (ast.Pass, ast.Continue, ast.Break)) or
            (isinstance(x, ast.Return) and x.value is None)
            for x in body)
        if not trivial:
            continue
        seg = ast.get_source_segment(src, node) or ""
        if "log(" in seg or "print(" in seg:
            continue
        line_txt = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
        if SWALLOW_MARK not in line_txt:
            out.append((node.lineno, None))
            continue
        reason = line_txt.split(SWALLOW_MARK, 1)[1].strip()
        out.append((node.lineno, reason))
    return out


def _reason_inner(reason: str) -> str:
    """取括号里的正文；全角/半角都认。括号外写东西视为"贴了标记就跑"。"""
    for op, cl in (("（", "）"), ("(", ")")):
        if reason.startswith(op):
            end = reason.find(cl)
            if end > 0:
                return reason[len(op):end].strip()
            return reason[len(op):].strip()
    return ""


def check_swallowed(p: Path) -> list[dict]:
    src = p.read_text(encoding="utf-8", errors="replace")
    out = []
    for line, reason in _swallow_sites(src):
        if reason is None:
            out.append({"file": str(p), "line": line, "kind": "swallowed",
                        "msg": "except 体只有 pass/return，异常被静默吞掉"})
            continue
        inner = _reason_inner(reason)
        if not inner:
            out.append({"file": str(p), "line": line, "kind": "swallow_no_reason",
                        "msg": f"贴了 {SWALLOW_MARK} 却没写理由"
                               "（要写成 `# noqa: swallow（丢了什么、为什么可以丢）`）"})
        elif any(inner.startswith(w) for w in POINTER_WORDS):
            out.append({"file": str(p), "line": line, "kind": "swallow_pointer",
                        "msg": f"吞异常理由是指向别处的空话：{inner[:40]}——"
                               "邻行的理由会随改代码漂移失效，这一处要自己说清"})
        elif any(g in inner for g in GENERIC_REASONS):
            out.append({"file": str(p), "line": line, "kind": "swallow_generic",
                        "msg": f"吞异常理由是套话：{inner[:40]}——换成这一处"
                               "真正丢掉的东西"})
        elif len(inner) < MIN_REASON:
            out.append({"file": str(p), "line": line, "kind": "swallow_thin",
                        "msg": f"吞异常理由太短：{inner[:40]}——一句话说清"
                               "丢了什么、丢了会怎样"})
    return out


def check_reason_reuse(files: list[Path]) -> list[dict]:
    """同一句理由被大量复用 = 有人只写了一句话。

    这条闸门是 2026-11-04 补的，起因很实在：上一轮补丁把 116 处
    `except` 统一贴上"防御性清理：失败可忽略"，而当时的检查只看
    "标记在不在"，于是它一路绿灯放过了 116 处没人读过的静默失败。
    标记能伪造，逐处的话术也能伪造，**复用率**伪造不了。
    """
    seen: dict[str, list[tuple[str, int]]] = {}
    for f in files:
        src = f.read_text(encoding="utf-8", errors="replace")
        for line, reason in _swallow_sites(src):
            if reason is None:
                continue
            inner = _reason_inner(reason)
            if inner:
                seen.setdefault(inner, []).append((str(f), line))
    out = []
    for inner, sites in sorted(seen.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(sites) <= MAX_REASON_REUSE:
            continue
        where = "、".join(f"{Path(f).name}:{ln}" for f, ln in sites[:5])
        more = f"…共 {len(sites)} 处" if len(sites) > 5 else ""
        out.append({"file": sites[0][0], "line": sites[0][1], "kind": "swallow_blanket",
                    "msg": f"同一句吞异常理由被复用 {len(sites)} 次："
                           f"[{inner[:40]}] @ {where}{more}——每处各自说明"
                           "丢了什么，别贴同一句"})
    return out


# ── 4. 逐字重复函数 ─────────────────────────────────────────
#: 归一化 body 至少要有多少个 AST 节点才参与比对。
#: 低于这个数的函数（三行的时间戳助手、五行的路径推导）天然长得一样，
#: 报出来全是噪音；40 节点起步意味着"能装下一段真实逻辑"——
#: 这种重复才会漂移（两份实现各自被改，语义悄悄分叉）。
DUP_MIN_NODES = 40

#: 逐字重复组数的**天花板**（只许降不许升，与 test-layering 的 JSON 读写
#: 棘轮同一套逻辑）。2026-11-15 审计起点 6 组，当天全部清零（最后一组
#: `_topic_workspace`×3 合并进 flow/workspace.topic_workspace，v6.22.0）。
#: **0 = 全仓不允许任何逐字重复函数**：新增重复 = 这一格变红——要么提取
#: 共享，要么在 def 行写 `# noqa: dup（为什么这里必须重复）` 豁免；
#: 天花板永不往上调。
DUP_CEILING = 0


def check_duplicates(files: list[Path]) -> list[dict]:
    """跨文件逐字重复函数（≥DUP_MIN_NODES 节点），组数不许超过 DUP_CEILING。

    为什么闸的是"组数天花板"而不是"不许有重复"：已经存在的重复
    （尤其被在飞 epic 占用的那几份）不能一夜清零，但**增长必须被拦住**
    ——新增一份逐字重复，就是给未来埋一处"改了这份忘了那份"的漂移。
    """
    seen: dict[str, list[tuple[Path, str, int]]] = {}
    for f in files:
        src = f.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src)
        except SyntaxError:  # noqa: swallow（语法错已由 check_syntax 独立报出，这里跳过即可）
            continue
        lines = src.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if sum(1 for _ in ast.walk(node)) < DUP_MIN_NODES:
                continue
            def_line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
            if DUP_MARK in def_line:
                continue
            seen.setdefault(_dup_key(node), []).append((f, node.name, node.lineno))
    groups = [sites for sites in seen.values() if len(sites) > 1]
    out: list[dict] = []
    if len(groups) <= DUP_CEILING:
        # 组数在天花板内：不做任何输出。天花板的存在意义就是
        # "这份存量被显式记录并接受，别再天天红"——增长才是事故。
        return out
    for sites in sorted(groups, key=lambda s: s[0][0].name):
        where = "、".join(f"{Path(f).name}:{ln} {nm}" for f, nm, ln in sites[:5])
        out.append({
            "file": str(sites[0][0]), "line": sites[0][2], "kind": "dup-logic",
            "msg": f"逐字重复函数 ×{len(sites)}（去掉注释后可互相粘贴）：{where}"
                   "——提取到共享模块；确需重复就写 # noqa: dup（理由）",
        })
    out.append({
        "file": str(groups[0][0][0]), "line": groups[0][0][2], "kind": "dup-ceiling",
        "msg": f"逐字重复组数 {len(groups)} > 天花板 {DUP_CEILING}（只许消不许增）",
    })
    return out


def run(paths: list[Path] | None = None) -> list[dict]:
    roots = paths or [STACK / d for d in DEFAULT_PATHS]
    files = py_files(roots)
    problems: list[dict] = []
    for f in files:
        problems += check_syntax(f)
        problems += check_undefined(f)
        problems += check_swallowed(f)
    problems += check_reason_reuse(files)
    problems += check_duplicates(files)
    return problems


def main() -> int:
    args = sys.argv[1:]
    paths = None
    as_json = "--json" in args
    if "--paths" in args:
        i = args.index("--paths")
        paths = [Path(x) for x in args[i + 1:] if not x.startswith("-")]
    probs = run(paths)
    if as_json:
        print(json.dumps(probs, ensure_ascii=False, indent=2))
    else:
        if not probs:
            print(f"✓ 静态检查通过（{len(py_files(paths or [STACK / d for d in DEFAULT_PATHS]))} 个文件）")
        for x in probs:
            loc = Path(x["file"]).name + (f":{x['line']}" if x["line"] else "")
            print(f"  ✗ [{x['kind']}] {loc}  {x['msg']}")
        if probs:
            print(f"\n共 {len(probs)} 处")
    return 0 if not probs else 1


if __name__ == "__main__":
    sys.exit(main())
