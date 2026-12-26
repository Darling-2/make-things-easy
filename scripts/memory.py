#!/usr/bin/env python3
"""有界用户画像 / 长期记忆 CLI（`store/user_memory.py` 的薄入口）。

    agent-stack memory status
    agent-stack memory get USER|MEMORY
    agent-stack memory write USER|MEMORY --content "..." | --file F | --stdin

超限写入报错（`error: memory_limit: ...`）不截断、不静默淘汰。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.store import user_memory as UM  # noqa: E402


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agent-stack memory",
                                 description="有界用户画像/长期记忆（USER.md/MEMORY.md）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="两份记忆的字符数/上限/状态")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn="status")

    p = sub.add_parser("get", help="读一份记忆")
    p.add_argument("kind")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn="get")

    p = sub.add_parser("write", help="整份写入（超限报错，不截断）")
    p.add_argument("kind")
    p.add_argument("--content", default=None)
    p.add_argument("--file", default="")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn="write")

    args = ap.parse_args(argv)
    try:
        if args.fn == "status":
            out = UM.status()
            if args.json:
                _print_json(out)
            else:
                for kind, row in out["items"].items():
                    print(f"{kind:<7} {row['chars']:>5}/{row['limit']}  "
                          f"{row['status']:<10} {row['path']}")
                print(f"注入开关（AGENT_STACK_PROFILE_INJECT）："
                      f"{'on' if out['inject_enabled'] else 'off'}")
            return 0
        if args.fn == "get":
            out = UM.read(args.kind)
            if args.json:
                _print_json(out)
            else:
                print(out["content"])
            return 0
        if args.file:
            content = Path(args.file).read_text(encoding="utf-8")
        elif args.content is not None:
            content = args.content
        elif args.stdin:
            content = sys.stdin.read()
        else:
            print("error: content_required: write 需要 --content / --file / --stdin",
                  file=sys.stderr)
            return 1
        out = UM.write(args.kind, content)
        if args.json:
            _print_json(out)
        else:
            print(f"已写入 {out['kind']}：{out['chars']}/{out['limit']} 字符")
        return 0
    except UM.MemoryLimitError as exc:
        print(f"error: {exc.code}: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"error: invalid_argument: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
