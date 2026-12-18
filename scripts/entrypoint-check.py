#!/usr/bin/env python3
"""Entrypoint manifest check: every declared entry must exist on disk.

Entrypoints used to be discoverable only by grepping systemd units,
bin/, scripts/ and plugins. docs/ENTRYPOINTS.md is the manifest; this
check fails when a listed path disappears or a systemd unit references
a script that is not in the manifest.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "docs" / "ENTRYPOINTS.md"
_PATH = re.compile(r"`((?:bin|scripts|plugins|dashboard)/[^`\s]+)`")


def check() -> list[str]:
    problems = []
    text = MANIFEST.read_text(encoding="utf-8") if MANIFEST.is_file() else ""
    listed = set(_PATH.findall(text))
    if not listed:
        return ["docs/ENTRYPOINTS.md 缺失或无入口清单"]
    for rel in sorted(listed):
        if not (ROOT / rel).exists():
            problems.append(f"manifest 入口不存在：{rel}")
    for unit in sorted((ROOT / "deploy").rglob("*.service")) if (ROOT / "deploy").is_dir() else []:
        for rel in _PATH.findall(unit.read_text(encoding="utf-8", errors="replace")):
            if rel not in listed:
                problems.append(f"{unit.name} 引用未登记入口：{rel}")
    return problems


if __name__ == "__main__":
    found = check()
    for problem in found:
        print("✗", problem)
    print("入口清单一致" if not found else f"{len(found)} 项不一致")
    raise SystemExit(1 if found else 0)
