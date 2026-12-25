#!/usr/bin/env python3
"""分解质量事后评分：对账账本 → 分桶报告（只读）+ 权重建议账本。

用法：
  python3 scripts/decomposition-review.py --topic-dir ~/topics/<topic>
  python3 scripts/decomposition-review.py --attempts a/attempts.jsonl \
      --attempts b/attempts.jsonl --md report.md \
      --suggestions-ledger ~/life/weight-suggestions.jsonl

n<20 只报告不调权重；达标建议只落账本 pending_review，
永不自动改 plan_scoring 权重。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.flow import calibration as CAL
from agent_stack.flow.attempt_ledger import read_attempts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="分解质量事后评分报告")
    ap.add_argument("--topic-dir", action="append", default=[],
                    help="topic 目录（含 attempts.jsonl），可重复")
    ap.add_argument("--attempts", action="append", default=[],
                    help="attempts.jsonl 文件路径，可重复")
    ap.add_argument("--min-n", type=int, default=CAL.MIN_N)
    ap.add_argument("--md", default="", help="markdown 报告输出路径")
    ap.add_argument("--suggestions-ledger", default="",
                    help="权重建议账本 jsonl（达标才落，幂等）")
    args = ap.parse_args(argv)
    rows: list[dict] = []
    for d in args.topic_dir:
        rows.extend(read_attempts(d))
    for f in args.attempts:
        rows.extend(read_attempts(Path(f).parent)
                    if Path(f).name == "attempts.jsonl" else
                    [json.loads(x) for x in
                     Path(f).read_text(encoding="utf-8").splitlines()
                     if x.strip()])
    if not args.topic_dir and not args.attempts:
        ap.error("至少给一个 --topic-dir 或 --attempts")
    report = CAL.decomposition_review(rows, min_n=args.min_n)
    text = CAL.render_decomposition_review(report)
    if args.md:
        Path(args.md).write_text(text, encoding="utf-8")
    else:
        print(text)
    if args.suggestions_ledger:
        result = CAL.append_weight_suggestions(
            args.suggestions_ledger, report)
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
