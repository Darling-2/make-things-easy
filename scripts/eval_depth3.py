#!/usr/bin/env python3
"""B3-D 薄驱动 —— 跑 N 轮 depth≥3 确定性台并输出摘要（复用测试内函数）。

用法：python3 scripts/eval_depth3.py [轮数=3]
  · 压测：场景 1（全链成功）跑 N 轮，逐轮断言 + 时间戳/unit_id 归一后
    canonical 对比（确定性结论）；
  · 单轮：六场景各跑一遍，输出场景×结果表（通过/失败/耗时）。
零真模型调用（全剧本注入面）；每场景独立 fresh HOME；单场景 ≤60s 红线
超时即判设计问题（不调大超时）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT / "tests", ROOT / "tests" / "unit"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import test_depth3_bench as B  # noqa: E402

SCENARIOS = [
    ("S2 升级收敛", B.scenario_escalation),
    ("S3 新颖闸", B.scenario_novelty),
    ("S4 微修闸", B.scenario_microfix),
    ("S5 预算回压", B.scenario_budget),
    ("S6 崩溃恢复", B.scenario_crash),
]


def main(argv: list[str]) -> int:
    rounds = int(argv[1]) if len(argv) > 1 else 3
    rounds = max(1, rounds)
    print("=" * 62)
    print(f"depth3 确定性台 eval：压测 {rounds} 轮 + 六场景单轮"
          "（零真模型，剧本注入）")
    print("=" * 62)

    rows: list[tuple[str, int, int, float, list[str]]] = []
    caps: list[str] = []
    for i in range(1, rounds + 1):
        rec = B.Checks(f"S1 round{i}")
        out = B.scenario_full_chain(rec)
        caps.append(out["capture"])
        rows.append((f"S1 全链成功 round{i}", rec.passed, len(rec.failed),
                     out["seconds"], rec.failed))
        print(f"  round{i}: 通过 {rec.passed} / 失败 {len(rec.failed)} "
              f"({out['seconds']:.1f}s)")
    deterministic = len(set(caps)) == 1

    for name, fn in SCENARIOS:
        rec = B.Checks(name)
        t0 = time.time()
        fn(rec)
        rows.append((name, rec.passed, len(rec.failed), time.time() - t0,
                     rec.failed))

    print("\n" + "=" * 62)
    print("场景 × 结果：")
    print(f"  {'场景':<22}{'通过':>6}{'失败':>6}{'耗时':>10}")
    for name, ok, bad, secs, fails in rows:
        mark = "✓" if not fails else "✗"
        print(f"  {mark} {name:<20}{ok:>6}{bad:>6}{secs:>9.1f}s")
        for f in fails:
            print(f"      ✗ {f}")
    print("-" * 62)
    print(f"确定性对比：{'一致' if deterministic else '不一致'}"
          + ("" if deterministic else f"（{B.first_diff(caps)}）"))
    total_bad = sum(bad for _, _, bad, _, _ in rows)
    print(f"总计：通过 {sum(ok for _, ok, _, _, _ in rows)} / "
          f"失败 {total_bad}；轮数 {rounds}")
    if total_bad or not deterministic:
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
