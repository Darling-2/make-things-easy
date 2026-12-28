#!/usr/bin/env python3
"""Entrypoint manifest check: every declared entry must exist on disk.

Entrypoints used to be discoverable only by grepping systemd units,
bin/, scripts/ and plugins. docs/ENTRYPOINTS.md is the manifest; this
check fails when a listed path disappears or a systemd unit references
a script that is not in the manifest.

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
_PATH = r"((?:bin|scripts|plugins|dashboard)/[A-Za-z0-9_.\-/]+)"
_MANIFEST_PATH = re.compile(r"`" + _PATH + r"`")
# 单元侧 bin/ 只认仓库自己的 bin/agent-stack：ExecStart 里的
# /usr/bin/python3、%h/.local/bin/hermes 不是仓库入口。
_UNIT_PATH = re.compile(
    r"((?:scripts|plugins|dashboard)/[A-Za-z0-9_.\-/]+|bin/agent-stack)")
_UNIT_GLOBS = ("*.service", "*.timer", "*.path")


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
        if not (root / rel).exists():
            problems.append(f"manifest 入口不存在：{rel}")
    unit_dir = root / "systemd"
    if not unit_dir.is_dir():
        problems.append("systemd/ 缺失：单元模板目录不存在，交叉校验无从跑起")
        return problems
    units = sorted(p for glob in _UNIT_GLOBS for p in unit_dir.glob(glob))
    if not units:
        problems.append("systemd/ 下无 *.service/*.timer/*.path 单元模板")
    for unit in units:
        body = unit.read_text(encoding="utf-8", errors="replace")
        for rel in sorted(set(_UNIT_PATH.findall(body))):
            rel = rel.rstrip(".")
            if rel not in listed:
                problems.append(f"{unit.name} 引用未登记入口：{rel}")
            elif not (root / rel).exists():
                problems.append(f"{unit.name} 引用的入口不存在：{rel}")
    return problems


if __name__ == "__main__":
    found = check()
    for problem in found:
        print("✗", problem)
    print("入口清单一致" if not found else f"{len(found)} 项不一致")
    raise SystemExit(1 if found else 0)
