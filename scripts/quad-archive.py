#!/usr/bin/env python3
"""quad-archive.py — Agent 可调用的 Tier 3 全树只读检索/逃生舱工具。

用法：
    python3 scripts/quad-archive.py search --topic <topic_dir> --query "关键词"
    python3 scripts/quad-archive.py inspect --topic <topic_dir> --unit <unit_id> \
        --path forward_out/details/report.md --reason "排查失败原因"
    python3 scripts/quad-archive.py index --topic <topic_dir>

所有 inspect/search 调用都会写入 `<topic_dir>/transcripts/*.jsonl` 审计。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
_SRC = _REPO / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

from agent_stack.flow import quad_artifacts as QA  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quad 全树只读检索/审计逃生舱")
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", help="全局 FTS5 搜索")
    search.add_argument("--topic", required=True, help="Topic 数据目录")
    search.add_argument("--query", required=True)
    search.add_argument("--top-k", type=int, default=6)
    search.add_argument("--max-chars", type=int, default=4000)
    search.add_argument("--caller", default="agent-cli")

    inspect = sub.add_parser("inspect", help="按需只读查看单个文件并留审计")
    inspect.add_argument("--topic", required=True)
    inspect.add_argument("--unit", default="*", help="Unit ID；'*' 表示全树路径")
    inspect.add_argument("--path", required=True)
    inspect.add_argument("--reason", required=True)
    inspect.add_argument("--caller", default="agent-cli")
    inspect.add_argument("--max-chars", type=int, default=12000)

    index = sub.add_parser("index", help="增量索引 Topic 全树白名单产物")
    index.add_argument("--topic", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "search":
            out = QA.search_archive(args.topic, args.query, top_k=args.top_k,
                                    max_chars=args.max_chars, caller=args.caller)
        elif args.command == "inspect":
            out = QA.inspect_artifact(args.topic, args.unit, args.path,
                                      args.reason, caller=args.caller,
                                      max_chars=args.max_chars)
        else:
            rows = QA.index_topic_tree(args.topic)
            out = {"ok": True, "indexed": len(rows), "refs": rows[:50]}
    except (ValueError, OSError, KeyError) as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
