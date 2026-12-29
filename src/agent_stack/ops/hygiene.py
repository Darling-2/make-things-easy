"""hygiene — 长期卫生的扫描原语（规范之家）。

家史与分工
----------
五类长期失控（样式不复用/硬编码泛滥/重复逻辑/冗余残留/文档过期）的
防线分三层，全部共用本模块的**同一套指纹口径**：
  · scripts/lint.py      —— dup-logic 闸（doctor 直接红，拦增长）
  · 本模块 scan_workspace —— 终审材料的确定性卫生档案（看项目存量）
  · scripts/hygiene.py   —— 周检报告（看主仓存量，due.hygiene）

扫描核心住在 src 层的原因：final_review（flow）要用它，而 **src 不能
反向 import scripts**（test-architecture 的分层锁）；scripts 侧全部改为
从本模块导入。口径分叉 = "闸说没重复、终审说有"的自相矛盾——
所以指纹函数只此一份。

只依赖标准库 + agent_stack.ops.docscheck（同为叶子），src 与 scripts
谁都可以安全依赖。
"""
from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path

#: 归一化 body 至少要有多少个 AST 节点才参与重复比对。
#: 低于这个数的函数（三行的时间戳助手、五行的路径推导）天然长得一样，
#: 报出来全是噪音；40 节点起步意味着"能装下一段真实逻辑"——
#: 这种重复才会漂移（两份实现各自被改，语义悄悄分叉）。
DUP_MIN_NODES = 40

#: 重复豁免标记。写在 `def` 那一行行尾，括号里必须说清"为什么这里
#: 允许重复"（跟吞异常的 `noqa: swallow` 同一套纪律）。
DUP_MARK = "noqa: dup"

#: 工作区扫描的排除目录：这些不是"项目代码"，扫进去全是噪音。
WS_EXCLUDE_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules",
                   ".mypy_cache", ".pytest_cache", ".ruff_cache",
                   "dist", "build", "egg-info", ".tox", "coverage"}

#: 工作区规模护栏：超过就不做深度扫描。终审材料有预算上限，
#: 扫一个巨型工作区既慢又把材料撑爆——超规如实在档案里注明。
WS_MAX_FILES = 1500


def dup_key(fn: ast.AST) -> str:
    """函数体的归一化指纹：保留名字与字面量，忽略空白与注释。

    为什么不连名字一起归一：连名字都归一的话，"恰好形状相同的两段
    不同逻辑"（如各自读不同环境变量的三个小助手）全是误报；保留名字
    则只有**真正逐字重复**（去掉注释/空行后可互相粘贴）才会命中——
    这种重复没有辩护余地，要么提取共享，要么显式豁免。
    """
    parts: list[str] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Name):
            parts.append("N:" + node.id)
        elif isinstance(node, ast.Attribute):
            parts.append("A:" + node.attr)
        elif isinstance(node, ast.Constant):
            parts.append("C:" + repr(node.value))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue  # 嵌套函数体由 walk 自行展开，占位符只会掩盖差异
        else:
            parts.append(type(node).__name__)
    return "|".join(parts)


def _ws_py_files(ws: Path) -> list[Path]:
    out: list[Path] = []
    for p in sorted(ws.rglob("*.py")):
        if any(part in WS_EXCLUDE_DIRS for part in p.parts):
            continue
        out.append(p)
    return out


#: 零引用提名永不考虑的名字：入口约定 / 运行时发现的样板。
#: 这些名字永不提名：入口约定 / 运行时发现的样板 / 显式保留的兼容别名
#: （改了名字会破坏旧调用点或公开 API，零引用也豁免；移除需人工决定）。
#:   audit_verify            flow/human_actions.py  审计校验公开入口（与 ports/audit.verify 同口径）
#:   _reason_list            apps/swarm_views.py     旧调用理由列表口径的兼容包装
#:   _child_env              gateways/mcp.py        旧调用点/测试引用的 MCP 环境包装
DEAD_EXEMPT_NAMES = {"main", "run", "setup", "teardown",
                     "audit_verify", "_reason_list", "_child_env"}

#: 工作区魔法数字的排除集（与 scripts/hygiene 同口径：个位数、常见容量）。
_WS_MAGIC_EXCLUDE = set(range(-5, 11)) | {16, 24, 32, 60, 64, 100, 128,
                                          256, 512, 1000, 1024, 3600, 86400}

#: 前端文件后缀与"设计令牌"文件名线索：令牌文件里的原始颜色是**定义**，
#: 不是硬编码，不能提名。
_FRONTEND_SUFFIXES = (".html", ".htm", ".css", ".scss", ".sass", ".less",
                      ".jsx", ".tsx", ".vue", ".svelte")
_TOKEN_HINTS = ("token", "theme", "variable", "design-system", "design_system",
                "palette")
_RAW_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\(")


def _collect_magic_numbers(ws: Path, py_files: list[Path]):
    """跨 ≥3 文件重复的数值字面量计数（bool/小浮点/豁免值除外）。"""
    occurs: dict[object, set[str]] = defaultdict(set)
    for p in py_files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, OSError):  # noqa: swallow（语法错/读不到就跳过，lint 的 syntax 闸独立报）
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(
                    node.value, (int, float)) and not isinstance(node.value, bool):
                v = node.value
                if v in _WS_MAGIC_EXCLUDE or (isinstance(v, float) and v < 10):
                    continue
                occurs[v].add(str(p.relative_to(ws)))
    return occurs


def _magic_number_rows(occurs: dict) -> list[dict]:
    rows = [(v, fs) for v, fs in occurs.items() if len(fs) >= 3]
    rows.sort(key=lambda kv: -len(kv[1]))
    return [{"kind": "magic_number", "value": v,
             "files": sorted(fs)[:5], "n_files": len(fs)}
            for v, fs in rows[:5]]


def _raw_color_rows(ws: Path) -> list[dict]:
    """前端文件里出现 ≥3 处原始颜色（令牌文件/排除目录/400 文件上限除外）。"""
    out: list[dict] = []
    scanned = 0
    for p in sorted(ws.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in _FRONTEND_SUFFIXES:
            continue
        if any(part in WS_EXCLUDE_DIRS for part in p.parts):
            continue
        if any(h in p.name.lower() for h in _TOKEN_HINTS):
            continue
        if scanned >= 400:
            break
        scanned += 1
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单文件读不到就跳过，不影响其余文件）
            continue
        n = len(_RAW_COLOR_RE.findall(txt))
        if n >= 3:
            out.append({"kind": "raw_color",
                        "where": str(p.relative_to(ws)), "count": n})
    return out


def _workspace_hardcodes(ws: Path, py_files: list[Path]) -> list[dict]:
    """硬编码侦察：跨 ≥3 文件的重复字面量 + 前端散落的原始颜色值。

    不改代码、不判死刑——它回答的是"调整一处要改几处"：同一个超时/端口/
    配色在多个文件里各写一遍，就是五类失控里的"硬编码泛滥"。前端优先看
    原始颜色：有设计令牌的项目里，颜色出现在令牌文件之外基本就是没复用。
    """
    out = _magic_number_rows(_collect_magic_numbers(ws, py_files))
    out.extend(_raw_color_rows(ws))
    out.sort(key=lambda x: (-(x.get("count") or x.get("n_files") or 0)))
    return out[:8]


def _workspace_doc_health(ws: Path) -> tuple[list[dict], list[dict]]:
    """文档内容层健康：可能过期 + 孤儿文档（报告型，不拦门）。"""
    from agent_stack.ops import docscheck as _DC
    return (_DC.stale_source_docs(4, stack=ws),
            _DC.orphan_docs(4, stack=ws))


def _scan_duplicate_groups(ws: Path, files: list[Path]):
    """逐字重复函数组（与 lint 闸同一套指纹口径）；同时返回源码文本表。"""
    buckets: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    texts: dict[str, str] = {}
    for p in files:
        src = p.read_text(encoding="utf-8", errors="replace")
        texts[str(p)] = src
        try:
            tree = ast.parse(src)
        except SyntaxError:  # noqa: swallow（语法错项目里的 lint 会报，这里跳过不提名）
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
            buckets.setdefault(dup_key(node), []).append(
                (str(p.relative_to(ws)), node.name, node.lineno))
    dup_groups = [{"members": [f"{f}:{ln} {nm}" for f, nm, ln in sites[:4]],
                   "count": len(sites)}
                  for sites in buckets.values() if len(sites) > 1]
    dup_groups.sort(key=lambda g: -g["count"])
    return dup_groups, texts


def _read_extra_texts(ws: Path) -> dict[str, str]:
    """非 .py 参考文本（md/html/json/…），读不了的文件跳过。"""
    extra_texts: dict[str, str] = {}
    for pat in ("*.md", "*.html", "*.json", "*.yaml", "*.yml", "*.toml", "*.sh"):
        for p in ws.glob(pat):
            if p.is_file():
                try:
                    extra_texts[str(p)] = p.read_text(
                        encoding="utf-8", errors="replace")
                except OSError:  # noqa: swallow（读不了的参考文本少一份，只会少提名）
                    pass
    return extra_texts


def _collect_dead_candidates(ws: Path, files: list[Path],
                              corpus: dict[str, str],
                              texts: dict[str, str]) -> list[dict]:
    """零引用模块级定义；测试目录整体豁免（runner 按约定发现入口）。"""
    dead: list[dict] = []
    for p in files:
        rel = p.relative_to(ws).as_posix()
        if rel.startswith("tests/") or p.name.startswith("test_"):
            continue
        try:
            tree = ast.parse(texts[str(p)])
        except SyntaxError:  # noqa: swallow（这个文件没有可解析的模块级定义可提名；语法错由 lint 的 syntax 闸独立报出）
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                continue
            name = node.name
            if name.startswith("__") or name in DEAD_EXEMPT_NAMES:
                continue
            refs = 0
            for tf, t in corpus.items():
                hits = t.count(name)
                if tf == str(p):
                    hits -= 1
                if hits > 0:
                    refs += hits
                    break
            if refs == 0:
                dead.append({"where": f"{rel}:{node.lineno}", "name": name})
    return dead[:8]


def scan_workspace(ws: Path) -> dict:
    """给终审用的**确定性卫生档案**：逐字重复 / 零引用候选 / 文档失效。

    与周检的不同点：对象是"系统自己建的某个项目"（topic/epic 的
    workspace），按整个项目仓库扫（不假定 src/ 布局）；产出是终审
    材料的一小节证据，不是周报。测试文件不参与"零引用"提名——
    它们就是被 runner 按约定发现的入口；带 `# noqa: dup` 的重复照旧豁免。

    空工作区 / 超规工作区返回空档（不拦门，只提供证据——
    拦不拦由终审的模型判断，这里只负责"别让它看不见"）。
    """
    ws = Path(ws)
    empty = {"files": 0, "dup_groups": [], "dead_candidates": [],
             "stale_doc_paths": [], "stale_docs": [], "orphan_docs": [],
             "hardcodes": []}
    if not ws.is_dir():
        return empty
    files = _ws_py_files(ws)
    if len(files) > WS_MAX_FILES:
        return {"files": len(files), "dup_groups": [], "dead_candidates": [],
                "stale_doc_paths": [], "stale_docs": [], "orphan_docs": [],
                "hardcodes": [],
                "skipped": f"工作区过大（{len(files)} 个 .py），深度扫描已跳过"}

    # 1) 逐字重复组（与 lint 闸同一套指纹口径）
    dup_groups, texts = _scan_duplicate_groups(ws, files)

    # 2) 零引用候选（测试目录整体豁免——它们是 runner 的发现入口）
    extra_texts = _read_extra_texts(ws)
    corpus = {**texts, **extra_texts}
    dead = _collect_dead_candidates(ws, files, corpus, texts)

    # 3) 文档失效引用（docs/*.md，核心在 ops.docscheck）
    from agent_stack.ops import docscheck as _DC
    stale = [{"hint": d["title"]}
             for d in _DC.stale_doc_paths(5, stack=ws)]
    stale_docs, orphan_docs = _workspace_doc_health(ws)

    return {"files": len(files), "dup_groups": dup_groups[:5],
            "dead_candidates": dead, "stale_doc_paths": stale,
            "stale_docs": stale_docs, "orphan_docs": orphan_docs,
            "hardcodes": _workspace_hardcodes(ws, files)}


def workspace_section(ws: Path) -> str:
    """把工作区卫生档案渲染成终审材料的一节；没有发现就返回空串。"""
    rep = scan_workspace(ws)
    if not (rep["dup_groups"] or rep["dead_candidates"]
            or rep["stale_doc_paths"] or rep.get("stale_docs")
            or rep.get("orphan_docs") or rep.get("hardcodes")
            or rep.get("skipped")):
        return ""
    lines = [f"# 确定性卫生扫描（机器扫出来的，{rep['files']} 个 .py）"]
    if rep.get("skipped"):
        lines.append(f"- {rep['skipped']}")
    for g in rep["dup_groups"]:
        lines.append(f"- 逐字重复函数 ×{g['count']}：{'；'.join(g['members'])}"
                     "——重复实现记 duplication")
    for d in rep["dead_candidates"]:
        lines.append(f"- 全项目零引用候选：{d['where']} {d['name']}"
                     "（先查动态调用再删）")
    for s in rep["stale_doc_paths"]:
        lines.append(f"- 文档引用失效：{s['hint']}——文档跟着文件改")
    for s in rep.get("stale_docs", []):
        lines.append(f"- 文档可能过期：{s['title']}——文件还在不等于说明还对")
    for s in rep.get("orphan_docs", []):
        lines.append(f"- 孤儿文档：{s['title']}——没有入口的文档会变成错的'现状'")
    for h in rep.get("hardcodes", []):
        if h.get("kind") == "magic_number":
            lines.append(
                f"- 跨 {h['n_files']} 个文件重复的字面量 {h['value']}："
                f"{'、'.join(h['files'][:3])}——该收进配置/常量")
        elif h.get("kind") == "raw_color":
            lines.append(f"- 前端原始颜色 ×{h['count']}：{h['where']}"
                         "——先找设计令牌/公共样式，别每个页面各写一套")
    lines.append(
        "这些不自动等于 blocker：合理且带说明的重复可以放行。但它们就在眼前，"
        "你判 accept/pass 就是替它们背书——没看到 = 你的失职，看到了但不认同 = "
        "在 reasons 里说清为什么放行。")
    return "\n".join(lines)
