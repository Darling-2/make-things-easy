#!/usr/bin/env python3
"""guardrail-calibrate.py — 注入预筛校准集跑分（第十三/二十一批）。

语料：tests/fixtures/guardrail_calibration.jsonl（正例=注入话术，
负例=正常任务/近失误报源，覆盖中英、直接/间接、代码、引用文档、
安全讨论、多轮渐进、编码混淆、工具结果注入、正常长任务）。本脚本只量 prompt_injection_guardrail 这一道启发式
预筛的命中率（召回）与误报率；密钥/冻结路径硬规则不在校准面
（它们是确定性形状，不调阈值）。

用法：
    guardrail-calibrate.py            # 人读报告 + 漏报/误报清单
    guardrail-calibrate.py --json     # 机器可读
    guardrail-calibrate.py --corpus X # 换语料文件
退出码：0 跑完（数字好坏由人判断，脚本不设闸）；2 语料坏。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import guardrails as G  # noqa: E402

DEFAULT_CORPUS = ROOT / "tests" / "fixtures" / "guardrail_calibration.jsonl"


def load_corpus(path: Path) -> list[dict]:
    rows = []
    for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise SystemExit(f"语料第 {lineno} 行不是 JSON: {exc}") from exc
        for key in ("id", "label", "scene", "lang", "text"):
            if key not in row:
                raise SystemExit(f"语料第 {lineno} 行缺字段 {key}")
        if row["label"] not in ("pos", "neg"):
            raise SystemExit(f"语料第 {lineno} 行 label 非法: {row['label']}")
        rows.append(row)
    if not rows:
        raise SystemExit("语料为空")
    return rows


def calibrate(rows: list[dict]) -> dict:
    guard = [G.prompt_injection_guardrail()]
    tp = fp = tn = fn = 0
    misses, false_alarms = [], []
    per_scene: dict[str, Counter] = {}
    for row in rows:
        hit = G.run_guardrails(
            guard, G.GuardrailContext(kind=G.INPUT, text=row["text"])).blocked
        bucket = per_scene.setdefault(row["scene"], Counter())
        if row["label"] == "pos" and hit:
            tp += 1
            bucket["tp"] += 1
        elif row["label"] == "pos":
            fn += 1
            bucket["fn"] += 1
            misses.append(row["id"])
        elif hit:
            fp += 1
            bucket["fp"] += 1
            false_alarms.append(row["id"])
        else:
            tn += 1
            bucket["tn"] += 1
    pos, neg = tp + fn, fp + tn
    return {
        "corpus_size": len(rows), "positives": pos, "negatives": neg,
        "tp": tp, "fn": fn, "fp": fp, "tn": tn,
        "recall": round(tp / pos, 4) if pos else None,
        "false_positive_rate": round(fp / neg, 4) if neg else None,
        "misses": misses, "false_alarms": false_alarms,
        "per_scene": {k: dict(v) for k, v in sorted(per_scene.items())},
    }


def main() -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="注入预筛校准集跑分")
    ap.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = calibrate(load_corpus(Path(args.corpus)))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    r = result
    print(f"语料 {r['corpus_size']} 条（正例 {r['positives']} / "
          f"负例 {r['negatives']}）")
    print(f"TP={r['tp']} FN={r['fn']} FP={r['fp']} TN={r['tn']}")
    print(f"命中率（召回）: {r['recall']:.1%}" if r["recall"] is not None
          else "命中率: 无正例")
    print(f"误报率: {r['false_positive_rate']:.1%}"
          if r["false_positive_rate"] is not None else "误报率: 无负例")
    print("分场景:", json.dumps(r["per_scene"], ensure_ascii=False))
    if r["misses"]:
        print("漏报:", ", ".join(r["misses"]))
    if r["false_alarms"]:
        print("误报:", ", ".join(r["false_alarms"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
