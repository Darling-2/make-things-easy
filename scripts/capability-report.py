#!/usr/bin/env python3
"""能力账本聚合报告：分散账本 → 一份只读 markdown。

用法：
  python3 scripts/capability-report.py --topic-dir ~/topics/<topic>
  python3 scripts/capability-report.py --topic-dir a --topic-dir b \
      --md report.md --json report.json

聚合 attempt/对账/证据覆盖/verify_tier/恢复采纳/收敛历史/
每成功成本趋势；无数据显式标注，只读不写账本。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.flow import calibration as CAL
from agent_stack.flow.capability_report import (
    build_report, collect_topic, render_report)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="能力账本聚合报告")
    ap.add_argument("--topic-dir", action="append", default=[],
                    help="topic 目录（含 attempts.jsonl/nodes），可重复")
    ap.add_argument("--min-n", type=int, default=CAL.MIN_N)
    ap.add_argument("--md", default="", help="markdown 报告输出路径")
    ap.add_argument("--json", default="", help="json 报告输出路径")
    args = ap.parse_args(argv)
    if not args.topic_dir:
        ap.error("至少给一个 --topic-dir")
    report = build_report([collect_topic(d) for d in args.topic_dir],
                          min_n=args.min_n)
    text = render_report(report)
    if args.md:
        Path(args.md).write_text(text, encoding="utf-8")
    else:
        print(text)
    if args.json:
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
