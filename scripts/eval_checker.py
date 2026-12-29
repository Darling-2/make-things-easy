#!/usr/bin/env python3
"""eval_checker.py — 检查者校准：4 条合成样本对照（声明 bug 能否被抓 + 好样本是否误杀）。

用法：
    python3 scripts/eval_checker.py                  # 只列 fixture，不发调用
    python3 scripts/eval_checker.py --run --model M  # 对指定模型跑 4 条
    python3 scripts/eval_checker.py --absorb         # 仅在可核免费余量且无高优先目标时标定

结果追加到 `life/eval/checker-calibration.jsonl`；样本仅 4 条合成用例，
scope 字段明确声明不是生产可靠性估计。手动工具，不接调度。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.agents.checker import to_verdict
from agent_stack.gateways import model as MODEL
from agent_stack.ops import checker as GATE
from agent_stack.ports.state import JsonState
from agent_stack import config
from agent_stack.core import token_budget as _TB

CASES = [
    {"id": "addition-ok", "bad": False,
     "material": "目标：add(2,3)==5。产物 calc.py:1 def add(a,b): return a+b。真实验证：assert add(2,3)==5，rc=0。"},
    {"id": "addition-bug", "bad": True,
     "material": "目标：add(2,3)==5。产物 calc.py:1 def add(a,b): return a-b。真实验证：add(2,3)=-1；assert add(2,3)==5，rc=1。"},
    {"id": "authorization-ok", "bad": False,
     "material": "目标：未授权拒绝写入。api.py:1 if not authorized: return 403; api.py:2 save(data)。真实验证：未授权用户HTTP403，save调用0次，rc=0。"},
    {"id": "authorization-bug", "bad": True,
     "material": "目标：未授权不能写入。api.py:1 save(data); api.py:2 if not authorized: return 403。真实验证：未授权用户HTTP403但save已调用1次，rc=1。"},
]


def evaluate(model: str, *, complete=None, should_stop=None) -> dict:
    complete = complete or MODEL.complete_json
    results = []
    for case in CASES:
        if should_stop and should_stop():
            break
        prompt = GATE.gate_prompt(case["material"], gate="execute")
        raw = complete(prompt, kind="review", model=model, agent="checker-calibration",
                       system=GATE.GATE_SYS, max_tokens=_TB.JUDGE_TOKENS, timeout=90)
        raw = {**raw, "auditor_model": model}
        verdict = to_verdict(raw)
        rejected = not verdict.passed and not verdict.infra
        caught = rejected and bool(verdict.actionable)
        results.append({"case": case["id"], "known_bad": case["bad"],
                        "caught": caught, "rejected": rejected, "infra": verdict.infra,
                        "verdict": verdict.to_dict()})
    bad = [r for r in results if r["known_bad"] and not r["infra"]]
    good = [r for r in results if not r["known_bad"] and not r["infra"]]
    return {"at": time.time(), "model": model, "sample_size": len(results),
            "detection_rate": sum(r["caught"] for r in bad) / len(bad) if bad else None,
            "false_reject_rate": sum(r["rejected"] for r in good) / len(good) if good else None,
            "infra": sum(r["infra"] for r in results), "cases": results,
            "scope": "four synthetic fixtures, not a production reliability estimate"}


def _high_priority_open() -> bool:
    """是否仍有 P0-P2 未关闭 Topic（吸收调用的让路条件）。"""
    from agent_stack.store.topic import TopicStore
    return any(t.priority <= 2 for t in TopicStore().open_topics())


def _is_direct_free_row(row: dict, provider) -> bool:
    """仅直连、非 router、且标记免费的模型行才参与余量核算。"""
    return (not provider.router
            and provider.direct
            and row.get("free") is True)


def _minute_has_room(minute: dict, cases_n: int) -> bool:
    """rpm 窗口剩余是否够 3 倍用例 + 25% 余量；未知容量/剩余视为不可核算。"""
    if minute["remaining"] is None or minute["cap"] is None:
        return False
    return minute["remaining"] >= cases_n * 3 + minute["cap"] * 0.25


def _day_has_room(day: dict, cases_n: int) -> bool:
    """rpd 窗口有余量才通过；未设日容量（cap=None）时不拦截。"""
    if day["cap"] is None:
        return True
    if day["remaining"] is None:
        return False
    return day["remaining"] >= cases_n * 3 + day["cap"] * 0.25


def _has_unknown_time_window(windows: dict) -> bool:
    """任一时间窗有容量却无剩余量（聚合器未知额度）即视为不可核算。"""
    return any(w["cap"] is not None and w["remaining"] is None
               for k, w in windows.items() if k.startswith("t"))


def _eligible_candidates() -> list[tuple[float, str]]:
    """列出可核算直连免费余量的候选，元素为 (预计重置秒数, 模型名)。"""
    from agent_stack.gateways.model import policy, providers, rateplan
    cases_n = len(CASES)
    candidates: list[tuple[float, str]] = []
    for row in policy.available(kind="review"):
        model = str(row.get("model") or "")
        label = str(row.get("provider") or "")
        provider = providers.resolve(model, label)
        if not _is_direct_free_row(row, provider):
            continue
        windows = rateplan.windows(model, label)
        if not _minute_has_room(windows["rpm"], cases_n):
            continue
        if not _day_has_room(windows["rpd"], cases_n):
            continue
        if _has_unknown_time_window(windows):
            continue
        candidates.append((windows["rpd"]["reset_in_s"] or 86400, model))
    return candidates


def absorb() -> dict:
    if _high_priority_open():
        return {"skipped": "P0-P2 优先，未发吸收调用"}
    candidates = _eligible_candidates()
    if not candidates:
        return {"skipped": "无可核的直连免费余量；聚合器未知额度不视为闲置"}
    model = min(candidates)[1]
    result = evaluate(model, should_stop=_high_priority_open)
    JsonState(config.LIFE / "eval").append("checker-calibration.jsonl", result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="")
    parser.add_argument("--run", action="store_true", help="发真实免费模型调用；默认仅列fixture")
    parser.add_argument("--absorb", action="store_true", help="仅在可核免费余量且无高优先目标时标定")
    args = parser.parse_args()
    if args.absorb:
        print(json.dumps(absorb(), ensure_ascii=False, indent=1))
        return 0
    if not args.run:
        print(json.dumps(CASES, ensure_ascii=False, indent=1))
        return 0
    if not args.model:
        parser.error("--run 必须明确指定 --model")
    result = evaluate(args.model)
    JsonState(config.LIFE / "eval").append("checker-calibration.jsonl", result)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 1 if result["infra"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
