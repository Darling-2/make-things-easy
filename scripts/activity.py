#!/usr/bin/env python3
"""activity.py — 命令行看"哪个 agent 刚才干了什么、内容是什么"。

数据来自会话库的 messages 表（只读）：assistant 行的 tool_calls 带参数，
紧随其后的 tool 行带结果。逻辑在 `agent_stack.apps.activity`，
这个文件只是壳——**同一份数据**同时供看板 `/api/activity` 和 Telegram 使用。

用法
----
    agent-stack activity                  # 最近 3 小时，40 条
    agent-stack activity --minutes 30     # 只看最近半小时
    agent-stack activity --agent worker   # 只看某个 agent
    agent-stack activity --json           # 给程序用
    agent-stack activity --watch 5        # 每 5 秒重画（终端实时）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.apps import activity as A  # noqa: E402

STACK = Path(__file__).resolve().parent.parent


def _snapshot(args) -> dict:
    cur = A.current()
    if args.agent:
        cur = [c for c in cur if c["agent"] == args.agent]
    ev = A.feed(limit=args.limit, minutes=args.minutes)
    if args.agent:
        ev = [e for e in ev if e["agent"] == args.agent]
    return {"now": time.strftime("%Y-%m-%d %H:%M:%S"), "current": cur, "events": ev}


def _print(args) -> None:
    d = _snapshot(args)
    if args.json:
        print(json.dumps(d, ensure_ascii=False, indent=1))
        return
    print(f"\n活动流 · {d['now']}")
    if d["current"]:
        print("─" * 78)
        for c in d["current"]:
            model = (c["model"] or "—").split("/")[-1][:26]
            print(f"  {c['agent']:<10} {model:<26} 最近动作 {c['last_at']}"
                  f"  in={c['tokens_in']} out={c['tokens_out']}")
    print("─" * 78)
    if d["events"]:
        print(A.render(d["events"], limit=args.limit))
    else:
        print("  （这段时间没有任何动作）")
    print()


def main() -> int:
    ap = argparse.ArgumentParser(prog="activity")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--minutes", type=int, default=180)
    ap.add_argument("--agent", default="", help="只看某个 profile（worker/life/…）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--watch", type=float, default=0,
                    help="每隔 N 秒重画一次（0 = 只打印一次）")
    args = ap.parse_args()
    if args.watch <= 0:
        _print(args)
        return 0
    try:
        while True:
            print("\033[2J\033[H", end="")     # 清屏 + 光标归位
            _print(args)
            time.sleep(max(1.0, args.watch))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
