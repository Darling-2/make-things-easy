#!/usr/bin/env python3
"""bootstrap —— 新用户一键入口（薄壳，实现在 apps/bootstrap.py）。

    python3 scripts/bootstrap.py            # 探测 + 生成配置
    python3 scripts/bootstrap.py --check    # 只读预演
    python3 scripts/bootstrap.py --force    # agents.json 先备份再生成
    python3 scripts/bootstrap.py --json     # 机器可读

零第三方依赖、跨平台；不装 Hermes、不 enable 自治。
"""
from __future__ import annotations

import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

from agent_stack.apps.bootstrap import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
