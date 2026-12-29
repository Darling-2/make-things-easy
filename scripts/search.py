#!/usr/bin/env python3
"""跨 Topic 只读 FTS5 检索 CLI（`store/global_index.py` 的薄入口）。

    agent-stack search --index            增量重建跨 Topic 索引
    agent-stack search "关键词"           只读检索（库不存在报 index_missing）
    agent-stack search --status           索引概览（未知写 unknown）
    --json 输出同名字段；失败非零退出并写 `error: <code>: <message>`。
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

from agent_stack.store import global_index as GI  # noqa: E402


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))


def _summary_view(args, db) -> int:
    """--status 或无查询无索引时打印索引概览。"""
    out = GI.summary(db_path=db)
    if args.json:
        _print_json(out)
    else:
        print(f"索引：{out['db']}")
        if out["indexed"]:
            print(f"  文件 {out['files']} 个 / Topic {out['topics']} 个，"
                  f"最近更新 {out.get('updated_at') or 'unknown'}")
        else:
            print("  尚未建立（运行 agent-stack search --index）")
    return 0


def _print_index_report(report: dict, as_json: bool) -> None:
    """打印增量索引结果。"""
    if as_json:
        _print_json(report)
        return
    print(f"索引完成：新增/更新 {report['indexed']}，"
          f"未变 {report['unchanged']}，"
          f"移除 {report['removed']}，"
          f"跳过 {report['skipped']}，"
          f"错误 {len(report['errors'])}")


def _print_search_result(out: dict, as_json: bool) -> int:
    """打印检索结果；索引缺失/失败返回 1，否则 0。"""
    if out["status"] == "error":
        print(f"error: search_failed: {out.get('error') or '未知错误'}",
              file=sys.stderr)
        return 1
    if out["status"] == "index_missing":
        print("error: index_missing: 索引尚未建立；先运行 "
              "`agent-stack search --index`", file=sys.stderr)
        return 1
    if as_json:
        _print_json(out)
        return 0
    if not out["results"]:
        print("（无命中）")
    for row in out["results"]:
        print(f"[{row['topic']}] {row['kind']}  {row['rel']}  "
              f"sha256={row['sha256'][:12]}")
        print("  " + row["snippet"].replace("\n", " ")[:300])
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agent-stack search",
                                 description="跨 Topic 只读 FTS5 检索（定型产物）")
    ap.add_argument("query", nargs="?", default="")
    ap.add_argument("--index", action="store_true", help="先增量重建索引")
    ap.add_argument("--status", action="store_true", help="只看索引概览")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--max-chars", type=int, default=3000)
    ap.add_argument("--topic", default="")
    ap.add_argument("--db", default="", help="索引库路径（默认 life/global-index.sqlite3）")
    ap.add_argument("--topics-dir", default="", help="Topic 根（默认 <home>/topics）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    db = args.db or None
    try:
        if args.status or (not args.query and not args.index):
            return _summary_view(args, db)
        index_report = None
        if args.index:
            index_report = GI.index_topics(
                args.topics_dir or None, db_path=db)
        if not args.query:
            _print_index_report(index_report, args.json)
            return 0
        out = GI.search(args.query, top_k=args.top_k,
                        max_chars=args.max_chars, topic=args.topic, db_path=db)
        if index_report is not None:
            out["index"] = index_report
        return _print_search_result(out, args.json)
    except OSError as exc:
        print(f"error: io_error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
