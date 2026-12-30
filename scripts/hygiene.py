#!/usr/bin/env python3
"""hygiene.py — 长期卫生周检（报告型，不拦门）。

为什么需要它
------------
放任 AI 自由迭代的项目有五类典型失控：样式不复用、硬编码泛滥、重复逻辑、
冗余残留、文档过期。这套系统已有的闸门各拦一段：
  · lint.py 的 dup-logic      —— 拦"逐字重复函数"的**增长**（天花板棘轮）
  · docscheck 的 docs-stale-path —— 拦"文档引用的文件不存在"
  · reuse-search（写文件前的 hook）—— 动手前先把现成实现摆上桌
但存量问题的侦察一直缺位：哪些代码已经死了、哪些小重复在悄悄堆积、
哪些数字被抄来抄去、三张网页各自定义了几套颜色。**闸门拦增长，
这份报告给出存量**——不修不拦，但每周有人（或某个自主线）看一眼。

四个侦察面
----------
1. 死代码候选：全仓零引用的模块级函数/类。**零引用 ≠ 删**——先查动态
   调用（getattr / 字符串派发 / runner 按命名约定发现），本报告只提名。
2. 小重复组：<40 节点的重复函数（lint 的 dup-logic 闸从 40 节点起拦，
   比它小的归这里看趋势）。
3. 魔法数字：同一字面量出现在 ≥3 个文件——多数是合法常量，但它们是
   "调整一处要改五处"的候选名单，集中放在一起才看得出来。
4. 前端样式重合：dashboard/*.html 各自定义的 CSS 变量有多少互相重复
   （重合度涨 = 新页面又在抄一套配色，该抽公共样式了）。
5. 复杂度热点：圈复杂度 ≥40 或 ≥250 行的函数，以及 ≥1500 行的模块
   （上帝函数/上帝模块的存量清单，给重构排优先级）。

用法
----
    hygiene.py                 # 全量扫描 + 落盘 + 打印摘要
    hygiene.py --summary       # 只打印一行摘要（doctor 用）
    hygiene.py --json          # 机器可读全文
退出码：0 正常（**有发现也算正常**——这是侦察报告，不是拦截闸门；
只有脚本自己跑挂了才非 0）。
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    # Windows 默认控制台 cp1252 打印中文会崩（同 entrypoint-check）。
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

from agent_stack.ports import state as PSTATE  # noqa: E402  唯一状态实现
from agent_stack.runtime.paths import life_dir  # noqa: E402
# 扫描原语与指纹口径的唯一出处（src 层；lint 闸/终审材料/本报告共用）。
from agent_stack.ops import hygiene as OH  # noqa: E402

#: 死代码扫描的定义点：模块级实体才算（函数内嵌套定义不计）。
DEAD_SCAN_ROOTS = ("src/agent_stack", "scripts")
#: 死代码引用计数的范围：全仓文本（含测试/配置/文档/脚本——
#: 字符串派发的调用点也是文本）。docs 里被提到也算"有人看"。
DEAD_REF_GLOBS = (
    "src/**/*.py", "scripts/*.py", "bin/*", "lib/*.py", "plugins/**/*.py",
    "hooks/*.sh", "tests/*.py", "tests/unit/*.py", "config/*.json",
    "config/**/*.yaml", "*.md", "*.sh", "docs/*.md", "dashboard/*.html",
)
#: 这些名字永不提名：入口约定 / 运行时发现的样板（清单在 OH.DEAD_EXEMPT_NAMES，
#: 与工作区扫描共用一套）。

#: 魔法数字扫描的排除集：个位数、倍率、常见容量——它们出现在任何文件
#: 都不构成"抄来抄去"的信号。
MAGIC_EXCLUDE = set(range(-5, 11)) | {16, 24, 32, 60, 64, 100, 128, 256,
                                      512, 1000, 1024, 3600, 86400}

#: CSS 变量定义：`--xxx: 值;`（同时捕获取值——只比名字会把
#: 各页主题里的同名不同值误报成"抄同一套配色"）。
CSS_VAR_RE = re.compile(r"(--[a-z][a-z0-9-]*)\s*:\s*([^;}\n]+)")


def _repo_texts(stack: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for pat in DEAD_REF_GLOBS:
        for p in stack.glob(pat):
            if "__pycache__" in p.parts or not p.is_file():
                continue
            try:
                out[str(p)] = p.read_text(encoding="utf-8", errors="replace")
            except OSError:  # noqa: swallow（读不了的文件少一份参考文本，只会少提一个候选，不会误删）
                continue
    return out


def dead_code(stack: Path) -> list[dict]:
    """全仓零引用的模块级函数/类（候选名单，不是死刑判决）。"""
    texts = _repo_texts(stack)
    defs: list[tuple[str, str, int, str]] = []
    for root in DEAD_SCAN_ROOTS:
        for p in sorted((stack / root).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:  # noqa: swallow（语法错的文件没有可用 AST；lint 的 syntax 闸会独立报出）
                continue
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                    name = node.name
                    if name.startswith("__") or name in OH.DEAD_EXEMPT_NAMES:
                        continue
                    defs.append((str(p), name, node.lineno,
                                 type(node).__name__))

    out: list[dict] = []
    for f, name, ln, kind in defs:
        refs = 0
        for tf, t in texts.items():
            hits = t.count(name)
            if tf == f:
                hits -= 1  # 自己的定义行不算引用
            if hits > 0:
                refs += hits
                break
        if refs == 0:
            out.append({
                "file": str(Path(f).relative_to(stack)), "line": ln,
                "kind": kind, "name": name,
                "note": "全仓零文本引用——先查动态调用（getattr/字符串派发/"
                        "runner 约定发现）再决定删不删",
            })
    return out


def small_dups(stack: Path) -> list[dict]:
    """<40 节点的重复函数组（lint 闸从 40 起拦，小的在这里看趋势）。"""
    buckets: dict[str, list[tuple[str, str, int, int]]] = defaultdict(list)
    for root in DEAD_SCAN_ROOTS:
        for p in sorted((stack / root).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:  # noqa: swallow（同 dead_code：语法错文件没有 AST，lint 独立报）
                continue
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                n = sum(1 for _ in ast.walk(node))
                if not (12 <= n < OH.DUP_MIN_NODES):
                    continue
                key = OH.dup_key(node)
                buckets[key].append((str(p), node.name, node.lineno, n))
    groups = [sites for sites in buckets.values() if len(sites) > 1]
    groups.sort(key=lambda s: -s[0][3])
    out: list[dict] = []
    for sites in groups[:10]:
        out.append({
            "members": [f"{Path(f).name}:{ln} {nm} ({n}节点)"
                        for f, nm, ln, n in sites[:5]],
            "count": len(sites),
        })
    return out


def magic_numbers(stack: Path) -> list[dict]:
    """同一字面量出现在 ≥3 个文件（top 12，按覆盖文件数倒序）。"""
    occurs: dict[object, set[str]] = defaultdict(set)
    for root in DEAD_SCAN_ROOTS:
        for p in sorted((stack / root).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:  # noqa: swallow（同 dead_code：语法错文件没有 AST，lint 独立报）
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(
                        node.value, (int, float)):
                    v = node.value
                    if v in MAGIC_EXCLUDE or (isinstance(v, float) and v < 10):
                        continue
                    occurs[v].add(str(p))
    rows = [(v, fs) for v, fs in occurs.items() if len(fs) >= 3]
    rows.sort(key=lambda kv: -len(kv[1]))
    return [{
        "value": v,
        "files": sorted(Path(f).name for f in fs),
        "n_files": len(fs),
    } for v, fs in rows[:12]]


def css_overlap(stack: Path) -> list[dict]:
    """dashboard/*.html 两两之间「同名且同值」的 CSS 变量重合。

    只比名字会把各页主题里的同名不同值（如 --bg 深浅不同）当成重复；
    只有名字和取值都一致才说明在抄同一套 token。
    """
    pages: dict[str, dict[str, str]] = {}
    for p in sorted((stack / "dashboard").glob("*.html")):
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单页读不了就跳过它，重合度按剩余页面算）
            continue
        pages[p.name] = {
            m.group(1): re.sub(r"\s+", " ", m.group(2)).strip()
            for m in CSS_VAR_RE.finditer(txt)}
    names = sorted(pages)
    out: list[dict] = []
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = pages[names[i]], pages[names[j]]
            same_name = set(a) & set(b)
            same_pair = {k for k in same_name if a[k] == b[k]}
            # 两侧都必须有变量定义：只判 len(a) 会在 b 为空时除零
            # （console.html 引用公共样式、自身定义 0 个变量即触发过）。
            if a and b and same_pair and (
                    len(same_pair) / min(len(a), len(b)) >= 0.3):
                out.append({
                    "pair": f"{names[i]} × {names[j]}",
                    "shared_vars": len(same_pair),
                    "shared_same_value": sorted(same_pair),
                    "same_name_diff_value": sorted(same_name - same_pair),
                    "smaller_total": min(len(a), len(b)),
                    "hint": ("同名同值的变量该抽进一份公共样式；"
                             "同名不同值是各页主题差异，不算抄袭"),
                })
    return out


#: 复杂度热点阈值：圈复杂度 ≥40 或函数体 ≥250 行（Top 10 提名，只侦察不拦门）。
COMPLEXITY_THRESHOLD = 40
LONG_FUNCTION_LINES = 250
#: 文件规模硬闸阈值（2026-12-30 结构收敛：此前 3000 行闸在巨石拆完后
#: 已无牙——14 个文件贴在外部 Archify 1500 阈值内侧、autonomy 涨到
#: 1583 无人拦。阈值与 Archify 口径统一为 1500 并入仓为 CI 闸；
#: 豁免只登记 ≥1500 的存量文件，上限=登记时实际行数，只许降。）
GOD_FILE_LINES = 1500


def complexity_hotspots(stack: Path) -> list[dict]:
    """上帝函数 / 上帝模块候选：圈复杂度与函数长度双视角。

    与 lint 的 dup-logic 一样只管增长、不替存量判死刑：这里把最值得
    拆分的 10 个函数与 ≥1500 行的文件列出来，供每周卫生复核与重构排序，
    不设硬门禁（存量 224 个 >30 复杂度的函数不可能一天清零）。
    """
    rows: list[dict] = []
    god_files: list[dict] = []
    for root in DEAD_SCAN_ROOTS:
        for p in sorted((stack / root).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(src)
            except (OSError, SyntaxError):  # noqa: swallow（读不了/语法错的文件无 AST，lint 独立报）
                continue
            rel = str(p.relative_to(stack))
            lines = len(src.splitlines())
            if lines >= GOD_FILE_LINES:
                god_files.append({"file": rel, "lines": lines})
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                comp = 1 + sum(
                    isinstance(x, (ast.If, ast.For, ast.AsyncFor, ast.While,
                                   ast.Try, ast.ExceptHandler, ast.With,
                                   ast.AsyncWith, ast.BoolOp, ast.IfExp,
                                   ast.comprehension))
                    for x in ast.walk(node))
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                if comp >= COMPLEXITY_THRESHOLD or length >= LONG_FUNCTION_LINES:
                    rows.append({
                        "file": rel, "line": node.lineno, "name": node.name,
                        "complexity": comp, "lines": length,
                    })
    rows.sort(key=lambda r: (-r["complexity"], -r["lines"]))
    god_files.sort(key=lambda r: -r["lines"])
    return {
        "over_30": sum(1 for r in rows if r["complexity"] > 30),
        "top": rows[:10],
        "god_files": god_files,
    }


def stale_doc_paths(stack: Path) -> list[dict]:
    """docs 引用但仓库不存在的文件（复用 docscheck 的同款检查）。"""
    import docscheck
    return docscheck.stale_doc_paths(20, stack=stack)


def stale_source_docs(stack: Path) -> list[dict]:
    """文档引用的代码在它之后改过（内容层过期候选，报告型）。"""
    import docscheck
    return docscheck.stale_source_docs(10, stack=stack)


def orphan_docs(stack: Path) -> list[dict]:
    """docs 下没有入口引用的页面（归档候选，报告型）。"""
    import docscheck
    return docscheck.orphan_docs(10, stack=stack)


# ── 工作区扫描（scan_workspace / workspace_section）──────────
# 2026-11-15 晋升到 src/agent_stack/ops/hygiene.py（终审材料也要用，
# 而 src 不能反向 import scripts——扫描原语必须住 src 层）。
# 本模块经顶部导入的 `OH` 使用同一套实现，口径不分叉。
def collect() -> dict:
    sections = {
        "dead_code": dead_code(STACK),
        "small_dups": small_dups(STACK),
        "magic_numbers": magic_numbers(STACK),
        "css_overlap": css_overlap(STACK),
        "complexity_hotspots": complexity_hotspots(STACK),
        "stale_doc_paths": stale_doc_paths(STACK),
        "stale_docs": stale_source_docs(STACK),
        "orphan_docs": orphan_docs(STACK),
    }
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        **{k: v for k, v in sections.items()},
    }


def _summary(rep: dict) -> str:
    return (f"✓ 长期卫生：死代码候选 {len(rep['dead_code'])} / "
            f"小重复组 {len(rep['small_dups'])} / "
            f"魔法数字 {len(rep['magic_numbers'])} / "
            f"样式重合 {len(rep['css_overlap'])} 对 / "
            f"复杂度热点 {rep['complexity_hotspots']['over_30']} 处 / "
            f"上帝模块 {len(rep['complexity_hotspots']['god_files'])} 个 / "
            f"文档失效 {len(rep['stale_doc_paths'])} / "
            f"文档过期候选 {len(rep['stale_docs'])} / "
            f"孤儿文档 {len(rep['orphan_docs'])}"
            "（报告型侦察，不拦门；--json 看全文）")



#: 上帝文件增长闸（批F）：存量豁免名单在 config/god-file-exemptions.json
#: （{文件: {max_lines, reason}}）。新文件 ≥GOD_FILE_LINES、或存量文件
#: 超过豁免上限增长，hygiene 直接红——拆分速度跑不过增长速度的根治。
#: 豁免只能调低或删行（拆小了就收紧），调高必须在 reason 里说明并人审。
def god_file_violations(stack: Path) -> list[dict]:
    cfg_path = stack / "config" / "god-file-exemptions.json"
    try:
        exemptions = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 # noqa: swallow（豁免表读不到按空表：所有上帝文件都红，fail-closed）
        exemptions = {}
    if not isinstance(exemptions, dict):
        exemptions = {}
    bad: list[dict] = []
    for root in DEAD_SCAN_ROOTS:
        for p in sorted((stack / root).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                lines = len(p.read_text(encoding="utf-8",
                                        errors="replace").splitlines())
            except OSError:  # noqa: swallow（读不了的文件 lint 独立报）
                continue
            rel = p.relative_to(stack).as_posix()
            ex = exemptions.get(rel)
            cap = ex.get("max_lines") if isinstance(ex, dict) else None
            if lines < GOD_FILE_LINES and cap is None:
                continue
            if not isinstance(cap, int) or lines > cap:
                bad.append({"file": rel, "lines": lines,
                            "exempt_cap": cap,
                            "why": "新上帝文件无豁免" if cap is None
                            else f"存量上帝文件增长超豁免上限 {cap}"})
            elif cap > lines + 30:
                # 棘轮只许降：文件已拆小而上限还停在旧高位 = 豁免失效
                # （此前 doctor 上限 7265/实际 1074 这类脱节无人报）。
                bad.append({"file": rel, "lines": lines,
                            "exempt_cap": cap,
                            "why": f"豁免上限 {cap} 高出实际 {lines} 超 30 行，"
                                   "请收紧或删除该豁免条目"})
    for rel in exemptions:
        if not (stack / rel).exists():
            bad.append({"file": rel, "lines": 0, "exempt_cap": None,
                        "why": "豁免条目指向不存在的文件，请删除"})
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(prog="hygiene")
    ap.add_argument("--summary", action="store_true", help="只打印一行摘要")
    ap.add_argument("--json", action="store_true", help="机器可读全文")
    ap.add_argument("--workspace", metavar="DIR",
                    help="扫描指定项目工作区（终审卫生档案），打印那一节材料")
    args = ap.parse_args()

    god_bad = god_file_violations(STACK)
    for v in god_bad:
        print(f"  ✗ 上帝文件增长闸：{v['file']} {v['lines']} 行"
              f"（{v['why']}；拆分或在 config/god-file-exemptions.json"
              f" 写明理由调豁免）")
    if args.workspace:
        sec = OH.workspace_section(Path(args.workspace))
        print(sec or f"✓ 工作区干净（无重复/零引用/文档失效发现）")
        return 1 if god_bad else 0

    rep = collect()
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 1 if god_bad else 0
    if not args.summary:
        # 报告落盘走 PSTATE（JSON 读写棘轮认它；直接 write_text 会撑红 L2）
        name = f"hygiene/report-{datetime.now().strftime('%Y%m%d')}.json"
        PSTATE.JsonState(life_dir()).write(name, rep)
        for kind, rows in (("死代码候选", rep["dead_code"]),
                           ("小重复组", rep["small_dups"]),
                           ("魔法数字", rep["magic_numbers"]),
                           ("样式重合", rep["css_overlap"]),
                           ("文档失效", rep["stale_doc_paths"]),
                           ("文档过期候选", rep["stale_docs"]),
                           ("孤儿文档", rep["orphan_docs"])):
            print(f"\n[{kind}] {len(rows)} 项")
            for r in rows[:6]:
                print(f"  · {json.dumps(r, ensure_ascii=False)[:150]}")
        print(f"\n全文落盘：~/life/{name}")
    print(_summary(rep))
    return 1 if god_bad else 0


if __name__ == "__main__":
    sys.exit(main())
