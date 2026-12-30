#!/usr/bin/env python3
"""Entrypoint manifest check: declared entries exist, referenced entries declared.

Entrypoints used to be discoverable only by grepping systemd units,
bin/, scripts/ and plugins. docs/ENTRYPOINTS.md is the manifest; this
check fails when a listed path disappears, or when bin/agent-stack /
systemd units / launchd plists reference a repo path that is not in
the manifest (reverse/orphan check, 2026-12-30 结构收敛), or when a
pyproject [project.scripts] entry does not resolve to a real
module:function or is not registered in the manifest.

systemd 单元模板在仓库根的 ``systemd/``（*.service/*.timer/*.path），
ExecStart 形如 ``%h/agent-stack/scripts/autonomy.py``——所以单元侧
按裸路径匹配，不要求反引号（旧版扫不存在的 ``deploy/`` 且只认反引号，
交叉校验从未真正跑过）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    # Windows 默认控制台是 cp1252：直接 print 中文会 UnicodeEncodeError，
    # 闸门在 CI 上会以"脚本崩了"的形式失败（2026-12-28 实锤）。
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
# manifest 里入口写在反引号里；单元文件里是裸路径。同一条路径正则，
# manifest 侧额外要求反引号，避免正文里顺带提到的路径被当成登记。
_PATH = (r"((?:bin|scripts|plugins|dashboard|lib|hooks|launchd|src)"
         r"/[A-Za-z0-9_.\-/]+|install\.sh)")
_MANIFEST_PATH = re.compile(r"`" + _PATH + r"`")
# 引用侧（bin/systemd/launchd）只认显式仓库路径：/usr/bin/python3、
# %h/.local/bin/hermes、config/*.json 运行数据不是入口。
_REF_PATH = re.compile(
    r"((?:scripts|plugins|lib|hooks|dashboard)/[A-Za-z0-9_.\-/]+"
    r"\.(?:py|sh)|scripts/priv-exec|install\.sh|bin/agent-stack)")
_UNIT_GLOBS = ("*.service", "*.timer", "*.path")
#: 本机专属引用豁免（路径 -> 理由）：发布副本刻意排除、只在部署机
#: 存在的脚本被 bin 引用时登记在此，不默默放行。2026-12-30 全量
#: 扫描 bin 引用集（scripts 39 + lib/install/plugins）全部在仓，
#: 当前无豁免条目；新增本机专属引用必须在此写明理由。
LOCAL_ONLY_REFS: dict[str, str] = {}


def _missing_bootstrap(root: Path) -> list[str]:
    """直接调用 `python3 scripts/*.py` 时不会自动带 PYTHONPATH=src。

    只有经 bin/agent-stack 启动才注入该变量；systemd 单元与手工诊断
    直接拉起脚本，缺引导会 ModuleNotFoundError: No module named 'agent_stack'。
    引导还必须出现在**首个顶层 agent_stack import 之前**：只在函数里或
    import 之后 `sys.path.insert` 仍会在启动时炸（recover.py 实测踩过）。
    """
    bad = []
    for p in sorted((root / "scripts").glob("*.py")):
        text = p.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        first_imp = None
        for idx, line in enumerate(lines):
            if re.match(r"^\s*(?:from agent_stack|import agent_stack)", line):
                first_imp = idx
                break
        if first_imp is None:
            continue
        rel = p.relative_to(root).as_posix()
        if "sys.path.insert" not in text or (
                '"src"' not in text and "'src'" not in text):
            bad.append(f"{rel} 直接 import agent_stack 但缺 src 路径引导")
            continue
        if not any("sys.path.insert" in line for line in lines[:first_imp]):
            bad.append(f"{rel} 在 sys.path 引导前就 import agent_stack"
                       "（直接运行会 ModuleNotFoundError）")
    return bad


def check(root: Path | None = None) -> list[str]:
    root = Path(root) if root is not None else ROOT
    problems = _missing_bootstrap(root)
    manifest = root / "docs" / "ENTRYPOINTS.md"
    text = manifest.read_text(encoding="utf-8") if manifest.is_file() else ""
    listed = set(_MANIFEST_PATH.findall(text))
    if not listed:
        return ["docs/ENTRYPOINTS.md 缺失或无入口清单"]
    for rel in sorted(listed):
        if not (root / rel).is_file():
            problems.append(f"manifest 入口不存在或不是文件：{rel}")
    problems += _reverse_refs(root, listed)
    problems += _pyproject_scripts(root, text)
    unit_dir = root / "systemd"
    if not unit_dir.is_dir():
        problems.append("systemd/ 缺失：单元模板目录不存在，交叉校验无从跑起")
        return problems
    units = sorted(p for glob in _UNIT_GLOBS for p in unit_dir.glob(glob))
    if not units:
        problems.append("systemd/ 下无 *.service/*.timer/*.path 单元模板")
    for unit in units:
        body = unit.read_text(encoding="utf-8", errors="replace")
        for rel in sorted(set(_REF_PATH.findall(body))):
            rel = rel.rstrip(".")
            if rel not in listed:
                problems.append(f"{unit.name} 引用未登记入口：{rel}")
            elif not (root / rel).is_file():
                problems.append(f"{unit.name} 引用的入口不存在：{rel}")
    return problems


def _reverse_refs(root: Path, listed: set[str]) -> list[str]:
    """反向校验：bin/launchd 引用的仓库路径必须存在且登记 manifest。"""
    problems: list[str] = []
    sources: list[Path] = []
    bin_cli = root / "bin" / "agent-stack"
    if bin_cli.is_file():
        sources.append(bin_cli)
    launchd = root / "launchd"
    if launchd.is_dir():
        sources += sorted(launchd.glob("*.plist*"))
    for src in sources:
        body = src.read_text(encoding="utf-8", errors="replace")
        for module in sorted(set(re.findall(
                r"-m\s+(agent_stack(?:\.[A-Za-z_][A-Za-z0-9_]*)+)", body))):
            rel = "src/" + module.replace(".", "/") + ".py"
            if not (root / rel).is_file():
                problems.append(
                    f"{src.name} 引用的模块入口不存在：{module}（{rel}）")
            elif rel not in listed:
                problems.append(
                    f"{src.name} 引用未登记模块入口：{module}（{rel}）")
        for rel in sorted(set(_REF_PATH.findall(body))):
            rel = rel.rstrip(".")
            if rel in LOCAL_ONLY_REFS:
                continue
            if not (root / rel).is_file():
                problems.append(
                    f"{src.name} 引用的入口不存在：{rel}"
                    "（本机专属请登记 LOCAL_ONLY_REFS 并写理由）")
            elif rel not in listed:
                problems.append(f"{src.name} 引用未登记入口：{rel}")
    return problems


def _pyproject_scripts(root: Path, manifest_text: str) -> list[str]:
    """pyproject [project.scripts] 入口必须可解析存在且登记 manifest。"""
    import ast as _ast
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return []
    body = pyproject.read_text(encoding="utf-8", errors="replace")
    section = re.search(r"(?ms)^\[project\.scripts\]\s*$(.*?)(?=^\[|\Z)",
                        body)
    if not section:
        return []
    problems: list[str] = []
    for name, target in re.findall(
            r'(?m)^([A-Za-z0-9_\-]+)\s*=\s*"([^"]+)"', section.group(1)):
        if name not in manifest_text:
            problems.append(f"pyproject 入口未登记 manifest：{name}")
        module, _, func = target.partition(":")
        rel = "src/" + module.replace(".", "/") + ".py"
        path = root / rel
        if not path.is_file():
            problems.append(
                f"pyproject 入口 {name} 目标模块不存在：{target}（{rel}）")
            continue
        if func:
            try:
                tree = _ast.parse(path.read_text(
                    encoding="utf-8", errors="replace"))
            except (OSError, SyntaxError):
                tree = None
            defined = {n.name for n in (tree.body if tree else [])
                       if isinstance(n, (_ast.FunctionDef,
                                         _ast.AsyncFunctionDef))}
            if func not in defined:
                problems.append(
                    f"pyproject 入口 {name} 目标函数不存在：{target}")
    return problems


if __name__ == "__main__":
    found = check()
    for problem in found:
        print("✗", problem)
    print("入口清单一致" if not found else f"{len(found)} 项不一致")
    raise SystemExit(1 if found else 0)
