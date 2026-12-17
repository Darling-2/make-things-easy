#!/usr/bin/env python3
"""model-stats.py — 模型稳定性实账：谁在用、成功率多少、失败原因是什么。

数据来源只有一个：`~/.hermes/state/llm/calls.jsonl`（每次真发一次 HTTP 就一行）。
不是估的、不是配置里的纸面参数，是**实际发生过的调用**。

为什么需要它
------------
`config/model-rank.json` 是静态能力榜，它不知道某个模型这两天一直在 502/429。
于是"纸面很强、实际打不通"的模型会一直排在候选表头，每次调用都先撞它一遍
再降级——撞一次就是几秒到几十秒。这张表就是把这个盲区摊开给人看。

用法
----
    model-stats.py               # 最近 7 天
    model-stats.py --hours 24    # 最近一天
    model-stats.py --json        # 给程序用
    model-stats.py --why 429     # 只看含 429 的模型
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.llm import usage  # noqa: E402

# 成功率低于这个值就标红：候选排序会把它往后压（见 policy._by_reliability）
BAD = 0.8
# 判稳定性最少样本数（和 policy.MIN_RELI_SAMPLES 保持一致）
MIN_N = 4


def collect(hours: float) -> list[dict]:
    win = hours * 3600
    rows = []
    for e in usage.by_model(win):
        model = str(e.get("model") or "")
        errs = dict(e.get("errors") or {})
        rows.append({
            "model": model,
            "provider": str(e.get("provider") or ""),
            "calls": int(e.get("calls") or 0),
            "ok_rate": float(e.get("ok_rate") or 0.0),
            "avg_ms": int(e.get("avg_ms") or 0),
            "p95_ms": int(e.get("p95_ms") or 0),
            "e429": errs.get("HTTP 429", 0),
            "e5xx": sum(v for k, v in errs.items()
                        if k in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504")),
            "other": sum(v for k, v in errs.items()
                         if k not in ("HTTP 429", "HTTP 500", "HTTP 502",
                                      "HTTP 503", "HTTP 504")),
            "errors": errs,
        })
    rows.sort(key=lambda r: (-r["calls"], r["model"]))
    return rows


def render(rows: list[dict], hours: float) -> str:
    if not rows:
        return "（账本里没有调用记录）"
    head = (f"{'模型':<40}{'调用':>5}{'成功':>7}{'429':>5}{'5xx':>5}"
            f"{'其他':>5}{'p95':>7}  判定")
    out = [f"最近 {hours:.0f} 小时的模型实账（{len(rows)} 个模型）", head, "-" * len(head)]
    for r in rows:
        if r["calls"] < MIN_N:
            verdict = "样本不足"
        elif r["ok_rate"] < BAD:
            verdict = "↓ 会被压后"
        else:
            verdict = "正常"
        out.append(
            f"{r['model'][:38]:<40}{r['calls']:>5}{r['ok_rate'] * 100:>6.0f}%"
            f"{r['e429']:>5}{r['e5xx']:>5}{r['other']:>5}"
            f"{r['p95_ms']:>6}ms  {verdict}")
    n429 = sum(r["e429"] for r in rows)
    bad = [r["model"] for r in rows if r["calls"] >= MIN_N and r["ok_rate"] < BAD]
    out.append("")
    out.append(f"合计 429 {n429} 次｜样本足够且成功率 < {int(BAD * 100)}% 的："
               f"{', '.join(bad) if bad else '无'}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=168)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--why", default="",
                    help="只看失败原因里含这个关键字的模型（如 429 / 502）")
    a = ap.parse_args()
    rows = collect(a.hours)
    if a.why:
        rows = [r for r in rows if any(a.why in k for k in r["errors"])]
    if a.json:
        print(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "hours": a.hours, "models": rows},
                         ensure_ascii=False, indent=1))
        return 0
    print(render(rows, a.hours))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
