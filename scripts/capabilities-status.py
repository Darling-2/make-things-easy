#!/usr/bin/env python3
"""能力绑定状态：每个域现在由谁提供、外部软件是否可用、是否降级。

只读：不写状态、不发模型请求。输出 TSV（默认）或 JSON（--json）：

    domain  mode  provider  kind  fallback  probe_ok  probe_state  reason

用法：
    python3 scripts/capabilities-status.py
    python3 scripts/capabilities-status.py --json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.runtime import capability_host as CH  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    force = "--force" in argv
    try:
        rows = CH.matrix(force_probe=force)
    except Exception as exc:  # noqa: BLE001
        print(f"能力绑定读取失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    print("domain\tmode\tprovider\tkind\tfallback\tprobe_ok\tprobe_state\treason")
    for r in rows:
        p = r.get("probe") or {}
        print("\t".join([
            str(r.get("domain") or ""),
            str(r.get("mode") or ""),
            str(r.get("provider") or "-"),
            str(r.get("kind") or ""),
            "1" if r.get("fallback") else "0",
            "1" if p.get("ok") else "0",
            str(p.get("state") or "-"),
            str(r.get("reason") or ""),
        ]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
