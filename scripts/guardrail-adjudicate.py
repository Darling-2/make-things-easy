#!/usr/bin/env python3
"""guardrail-adjudicate.py — guardrail 命中裁决回写入口（第六十八批）。

控制台 guardrail 账本的误报率只认显式裁决；本脚本是裁决的
生产者：把某条真命中标记为误报（false_positive）或真阳性
（confirmed）。裁决不改转录原行，追加进旁路账本
``<topic>/guardrail-adjudications.jsonl``（改判再追加、最新
生效、历史全留，目标以 key+序号+内容指纹绑定）。

用法
----
    guardrail-adjudicate.py list --topic T [--key K]
        [--unadjudicated] [--limit N] [--json]
                               列命中条目与现裁决（定位用
                               index/指纹；正文不展示）
    guardrail-adjudicate.py mark --topic T --key K
        (--index N | --fingerprint HEX)
        --verdict false_positive|confirmed|误报|真阳性
        --actor WHO [--kind KIND]... [--reason TEXT] [--json]
                               追加裁决（--kind 缺省=全部命中
                               kind；actor 必填留痕）
    guardrail-adjudicate.py batch --topic T --reason LABEL
        --verdict V --actor WHO [--kind KIND]... [--key K]
        [--contains] [--include-adjudicated] [--limit N]
        [--dry-run] [--note TEXT] [--json]
                               同理由批量标记（先 --dry-run
                               预览；已裁决默认跳过不改判，
                               整批单锁追加共享 batch_id）
    guardrail-adjudicate.py history --topic T [--json]
                               旁路账本全部裁决行（改判历史）

数据根：--root > env AGENT_STACK_TOPICS >
AGENT_STACK_HOME/topics > ~/topics（同 TopicStore 口径）。
退出码：0 成功，1 裁决被拒（目标不存在/没命中/kind 不符/
指纹对不上，不落账），2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.agents import guardrail_adjudication as GA  # noqa: E402


def _root(value: str) -> Path:
    if value:
        return Path(value)
    env = os.environ.get("AGENT_STACK_TOPICS")
    if env:
        return Path(env)
    return Path(os.environ.get("AGENT_STACK_HOME")
                or Path.home()) / "topics"


def _emit(payload, as_json: bool, lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in lines:
            print(line)


def _reconfigure_stdio() -> None:
    """强制 stdout/stderr 用 UTF-8 输出，避免中文在部分 locale 下编码失败。"""
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")


def _build_parser() -> argparse.ArgumentParser:
    """构建 list/mark/batch/history 四个子命令的参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="guardrail-adjudicate.py",
        description="guardrail 命中裁决回写（误报/真阳性，旁路账本）")
    parser.add_argument("--root", default="",
                        help="topics 数据根（缺省同 TopicStore 口径）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list", help="列命中条目与现裁决")
    p_list.add_argument("--topic", required=True)
    p_list.add_argument("--key", default="")
    p_list.add_argument("--unadjudicated", action="store_true")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--json", action="store_true")
    p_mark = sub.add_parser("mark", help="追加裁决")
    p_mark.add_argument("--topic", required=True)
    p_mark.add_argument("--key", required=True)
    p_mark.add_argument("--index", type=int, default=None)
    p_mark.add_argument("--fingerprint", default="")
    p_mark.add_argument("--verdict", required=True,
                        help="false_positive/误报 或 confirmed/真阳性")
    p_mark.add_argument("--actor", required=True, help="裁决人（留痕）")
    p_mark.add_argument("--kind", action="append", default=None,
                        help="只裁某 kind（可重复；缺省全部命中）")
    p_mark.add_argument("--reason", default="")
    p_mark.add_argument("--json", action="store_true")
    p_batch = sub.add_parser("batch", help="同理由批量标记")
    p_batch.add_argument("--topic", required=True)
    p_batch.add_argument("--reason", required=True,
                         help="理由标签（精确匹配，--contains 子串）")
    p_batch.add_argument("--verdict", required=True)
    p_batch.add_argument("--actor", required=True)
    p_batch.add_argument("--kind", action="append", default=None)
    p_batch.add_argument("--key", default="")
    p_batch.add_argument("--contains", action="store_true")
    p_batch.add_argument("--include-adjudicated", action="store_true",
                         help="已裁决为别的值也改判（默认跳过）")
    p_batch.add_argument("--limit", type=int,
                         default=GA.BATCH_LIMIT_DEFAULT)
    p_batch.add_argument("--dry-run", action="store_true")
    p_batch.add_argument("--note", default="", help="裁决理由备注")
    p_batch.add_argument("--json", action="store_true")
    p_hist = sub.add_parser("history", help="旁路账本全部裁决行")
    p_hist.add_argument("--topic", required=True)
    p_hist.add_argument("--json", action="store_true")
    return parser


def _cmd_list(args, root: Path) -> int:
    """list：列命中条目与当前裁决。"""
    hits = GA.list_hits(root, args.topic, args.key,
                        only_unadjudicated=args.unadjudicated,
                        limit=args.limit)
    lines = [
        f"{h['key']}#{h['index']} {h['at']} "
        f"kinds={','.join(h['hit_kinds'])} "
        f"verdicts={h['verdicts'] or '-'} "
        f"unadjudicated={','.join(h['unadjudicated_kinds']) or '-'} "
        f"fp={h['fingerprint'][:12]}"
        for h in hits] or ["（无命中条目）"]
    _emit({"topic": args.topic, "hits": hits}, args.json, lines)
    return 0


def _cmd_history(args, root: Path) -> int:
    """history：列旁路账本全部裁决行（含坏行计数）。"""
    rows, bad = GA.read_adjudications(root, args.topic)
    lines = [
        f"{r.get('at', '')} {r['key']}#{r['index']} "
        f"{','.join(r['kinds'])} -> {r['verdict']} "
        f"by {r.get('actor', '')}"
        + (f"（改判，前 {r['previous']}）" if r.get("previous")
           else "")
        for r in rows] or ["（账本为空）"]
    if bad:
        lines.append(f"坏行 {bad}（已跳过计数，不冒充裁决）")
    _emit({"topic": args.topic, "rows": rows, "bad_rows": bad},
          args.json, lines)
    return 0


def _cmd_batch(args, root: Path) -> int:
    """batch：同理由批量裁决；被拒返回 1（不落账）。"""
    try:
        result = GA.adjudicate_batch(
            root, args.topic, reason=args.reason,
            verdict=args.verdict, actor=args.actor,
            kinds=args.kind, key=args.key,
            match="contains" if args.contains else "exact",
            include_adjudicated=args.include_adjudicated,
            limit=args.limit, dry_run=args.dry_run,
            reason_note=args.note)
    except ValueError as exc:
        print(f"批量裁决被拒（未落账）: {exc}", file=sys.stderr)
        return 1
    head = ("dry-run 预览（零落账）" if result["dry_run"]
            else f"已批量裁决 batch={result['batch_id']}")
    lines = [f"{head}: 匹配 {result['matched_targets']}、"
             f"标记 {result['mark_targets']}、"
             f"同裁决跳过 {result['skip_same']}、"
             f"已裁决跳过 {result['skip_adjudicated']}"
             + ("、超 limit 截断" if result["truncated"] else "")]
    lines += [
        f"  {t['key']}#{t['index']} {t['action']} "
        f"kinds={','.join(t['mark_kinds'] or t['matched_kinds'])}"
        for t in result["targets"]]
    _emit(result, args.json, lines)
    return 0


def _cmd_mark(args, root: Path) -> int:
    """mark：单条裁决；被拒返回 1（不落账）。"""
    try:
        row = GA.adjudicate(
            root, args.topic, args.key, verdict=args.verdict,
            actor=args.actor, kinds=args.kind, index=args.index,
            fingerprint=args.fingerprint, reason=args.reason)
    except ValueError as exc:
        print(f"裁决被拒（未落账）: {exc}", file=sys.stderr)
        return 1
    _emit(row, args.json, [
        f"已裁决 {row['key']}#{row['index']} "
        f"{','.join(row['kinds'])} -> {row['verdict']} "
        f"by {row['actor']}"
        + (f"（改判，前 {row['previous']}）" if row["previous"]
           else "")])
    return 0


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    args = _build_parser().parse_args(argv)
    root = _root(args.root)

    if args.cmd == "list":
        return _cmd_list(args, root)
    if args.cmd == "history":
        return _cmd_history(args, root)
    if args.cmd == "batch":
        return _cmd_batch(args, root)
    return _cmd_mark(args, root)


if __name__ == "__main__":
    raise SystemExit(main())
