#!/usr/bin/env python3
"""reuse-search.py — 动手之前，先把"现成的东西"摆到桌上

为什么需要它
------------
"优先复用"写在提示词里没用。agent 不查现成方案，不是因为不想，是因为
**查的成本高于直接写**：要翻好几个目录、要记得 grep 什么、要判断哪个是相关的。
只要搜索要花三次工具调用，它就会选择自己写。

所以把这件事压成一条命令：0.3 秒内告诉你「本机已有 X 个相近实现 / 有 Y 个
可装的外部 skill」，附上现成的外部检索命令。

搜索顺序（由近及远）
--------------------
1. 已装 skill —— 最省事，装上就能用
2. 本项目 —— 同一个仓库里的既有实现
3. 相邻项目 —— 这台机器上别的自建项目
4. Hermes 自带 —— 框架本身可能已经有这个能力（插件 / 工具）
5. autonomous —— 用户之前写的自主模块

用法
----
    reuse-search.py "pdf 合并"
    reuse-search.py merge pdf --limit 5
    reuse-search.py --json "webhook"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# 自己把仓库的 src/ 放进 sys.path，不依赖"agent_stack 已 editable 安装"。
#
# 实测 2026-11-01 23:06：执行者会话里跑 `python3 ~/agent-stack/scripts/reuse-search.py`
# 直接 ModuleNotFoundError: No module named 'agent_stack'——因为那次用的解释器
# 没有 editable 安装的 .pth。而本脚本是**写文件前必跑**的那个（reuse-gate hook），
# 失败一次就白烧一轮模型时间，错误还被 hook 的 `2>/dev/null || true` 吞掉。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_stack.ports import exec as PEXEC  # noqa: E402  唯一执行实现

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)

# 代码/文档后缀，避免在二进制和日志里瞎搜
INCLUDES = [
    "*.py", "*.sh", "*.md", "*.yaml", "*.yml", "*.toml",
    "*.json", "*.js", "*.ts", "*.go", "*.rs",
]
EXCLUDE_DIRS = [
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    "tests", "test", "website", "dist", "build", ".mypy_cache",
    ".next", "vendor", "third_party", "target", "coverage", "assets", "i18n",
    # .hub 里是 10 万条 skill 的索引缓存（几十 MB 的 json），
    # 搜它既慢又会把结果刷满无关条目
    ".hub", "index-cache",
    # free-llm-stack 里几个第三方克隆（1GB 级），搜它们又慢又没价值：
    # 那是别人的项目，不是这台机器上自己的实现。
    "OmniRoute", "opencode", "magpie", "dsh-our-free-model", "gpt4free",
]

# (标签, 目录列表, 说明) —— 顺序即优先级
SOURCES: list[tuple[str, list[Path], str]] = [
    ("skills", [HOME / ".hermes" / "skills"], "已装 skill，装上就能用"),
    ("本项目", [STACK], "同仓库里的既有实现"),
    ("相邻项目", [
        HOME / "free-llm-stack",
        HOME / "agent",
        HOME / "autonomous-dashboard",
        HOME / "monitoring-dashboard",
    ], "这台机器上别的自建项目"),
    ("hermes自带", [
        HOME / ".hermes" / "hermes-agent" / "plugins",
        HOME / ".hermes" / "hermes-agent" / "tools",
    ], "框架可能已经有这个能力"),
    ("autonomous", [HOME / ".hermes" / "autonomous"], "之前写的自主模块"),
]

MAX_LINE = 108

# 搜索本身失败（超时 / grep 报错）和"真的没有命中"是两件事。
# 原来两者都返回 []，上层统一渲染成"本机没有命中"——而这个脚本存在的
# 唯一目的就是阻止 agent 重复造轮子。它失败时的表现恰好是"结论：没有
# 现成的，自己写"，比不装它更糟：错误结论被当成证据。
_FAILURES: list[str] = []


def _grep_command(kws: list[str], existing: list[str],
                  includes: list[str] | None) -> list[str]:
    """组装 grep -rilE 命令（排除目录/后缀/include/关键词）。"""
    # -E 是必须的：默认 BRE 下 "|" 是字面量，多关键词会变成
    # 在找字符串 "pdf|merge"，永远搜不到东西（单关键词才碰巧能用）。
    cmd = ["grep", "-rilE", "--binary-files=without-match"]
    for d in EXCLUDE_DIRS:
        cmd.append(f"--exclude-dir={d}")
    for inc in (includes or INCLUDES):
        cmd.append(f"--include={inc}")
    cmd.append("-e")
    cmd.append("|".join(re.escape(k) for k in kws))
    cmd.extend(["--"] + existing)
    return cmd


def _grep_parse_output(where: str, r) -> list[Path]:
    """解释 grep 退出码并返回命中文件；rc 非 0/1/2 记失败并返回空。

    rc=2 常见于子目录权限不足，但 stdout 可能已有结果，不能像硬失败一样
    全丢弃——只记一条"结果可能不全"的警告。
    """
    if r.returncode == 2:
        err_first = ""
        if r.stderr:
            err_first = (r.stderr.strip().splitlines() or [""])[0][:90]
        _FAILURES.append(
            f"{where} 部分文件无权限读取，结果可能不全：{err_first or 'rc=2'}")
    elif r.returncode not in (0, 1):
        _FAILURES.append(
            f"{where} grep 返回 {r.returncode}："
            f"{(r.stderr or '').strip()[:80]}")
        return []
    return [Path(p) for p in (r.stdout or "").splitlines() if p.strip()]


def _grep_files(kws: list[str], dirs: list[Path], timeout: float,
                includes: list[str] | None = None) -> list[Path]:
    """哪些文件里出现过任意关键词（-l 只列文件名，最快）。"""
    existing = [str(d) for d in dirs if d.is_dir()]
    if not existing:
        return []
    where = "、".join(Path(d).name for d in existing[:2])
    cmd = _grep_command(kws, existing, includes)
    try:
        r = PEXEC.run(cmd, timeout=timeout)
    except OSError as exc:
        # 原实现这里有两个同类型 except（第二条不可达），统一为一条。
        _FAILURES.append(f"{where} 搜索失败：{exc}")
        return []
    if r.timed_out or r.rc == 124:
        # 超时不再抛异常（ExecPort 的契约），必须显式判断，
        # 否则"搜超时"会被当成"没搜到"，静默返回空。
        _FAILURES.append(
            f"{where} 搜索超时（{timeout}s）——结果不完整，别当成「没有」")
        return []
    return _grep_parse_output(where, r)


def _first_line(path: Path, kws: list[str]) -> str:
    """取该文件里第一处命中行，截断到可读长度。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    pat = re.compile("|".join(re.escape(k) for k in kws), re.IGNORECASE)
    for line in text.splitlines():
        if pat.search(line):
            s = " ".join(line.split())
            return s[:MAX_LINE] + ("…" if len(s) > MAX_LINE else "")
    return ""


def _short(path: Path) -> str:
    try:
        return str(path.relative_to(HOME))
    except ValueError:
        return str(path)


def search(kws: list[str], limit: int, per_source: int) -> dict:
    """并发扫各来源。

    串行扫五个目录在这台机器上要 1.2 秒（相邻项目里有几十万文件），
    并发后是"最慢的那个"而不是"总和"。闸门里会调它，所以这个差别有意义。
    """
    from concurrent.futures import ThreadPoolExecutor

    # skill 只看 SKILL.md 本体，别把整个 skills 目录（含索引缓存）翻一遍
    override = {"skills": ["SKILL.md"]}

    def _one(src):
        label, dirs, _hint = src
        return _grep_files(kws, dirs, timeout=5, includes=override.get(label))

    _FAILURES.clear()
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        found = list(pool.map(_one, SOURCES))

    out: dict = {"keywords": kws, "sources": [], "total": 0,
                 "warnings": list(_FAILURES)}
    budget = limit
    for (label, _dirs, hint), files in zip(SOURCES, found):
        if budget <= 0:
            break
        if not files:
            continue
        # skill 优先按目录名（即 skill 名）排序，名字命中比正文命中更相关
        if label == "skills":
            files.sort(key=lambda p: (
                0 if any(k.lower() in p.parent.name.lower() for k in kws) else 1, str(p)))
        files = files[:min(per_source, budget)]
        hits = [{"file": _short(f), "line": _first_line(f, kws)} for f in files]
        out["sources"].append({"label": label, "hint": hint, "hits": hits})
        out["total"] += len(hits)
        budget -= len(hits)
    return out


def render(res: dict) -> str:
    kws = " ".join(res["keywords"])
    warn = res.get("warnings") or []
    head = f"复用调研  [{kws}]  —— 先看这些，再决定要不要自己写"
    if warn:
        # 有失败就不许下"没有现成的"这个结论——把失败原因摆到最前面，
        # 让读它的 agent 知道该重试或换关键词，而不是直接自己写。
        head += "  ⚠ 部分来源未搜成功，结论不完整"
    lines = [head]
    for w in warn:
        lines.append(f"  ⚠ {w}")
    if not res["sources"]:
        lines.append("  本机没有命中。" if not warn else "  已搜到的来源里没有命中（不是全都没搜）。")
    for src in res["sources"]:
        lines.append(f"\n  {src['label']}（{src['hint']}）")
        for h in src["hits"]:
            lines.append(f"    · {h['file']}")
            if h["line"]:
                lines.append(f"      {h['line']}")
    lines.append("\n  外部通道（本机没有再往外找）：")
    lines.append(f'    hermes skills search "{kws}"     # 官方 hub / GitHub / ClawHub')
    lines.append(f'    hermes skills inspect <id>        # 装之前先看内容')
    lines.append(f'    web_search "{kws} python library"  # 或 "{kws} github"')
    lines.append("\n  结论要么「复用 X」，要么「没有合适的，自研，理由是 …」。")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="动手之前先找现成的东西")
    ap.add_argument("keywords", nargs="*", help="关键词，越具体越好")
    ap.add_argument("--limit", type=int, default=8, help="最多返回几条（默认 8）")
    ap.add_argument("--per-source", type=int, default=3, help="每个来源最多几条")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    kws = [k for k in (args.keywords or []) if k.strip()]
    if not kws:
        ap.print_help()
        return 2

    res = search(kws, args.limit, args.per_source)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
