#!/usr/bin/env python3
"""equal-budget pilot 任务集校验：schema/难度分层/初始隐藏验收全失败。

每题在临时目录铺 setup_files 后跑 hidden_acceptance，必须非零退出
（已解题/恒真验收会让 passed 主指标失效）。--timeout 防性能题
初始实现两两比较拖死校验（超时记为初始失败但单独标注）。
两份任务集（equal-budget / quad-bench）须同 id 同 hidden 同 setup。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent_stack.ports import exec as PEXEC  # noqa: E402 唯一执行实现
DIFFICULTY_BUDGETS = {"easy": 200000, "medium": 300000, "hard": 500000}
FAMILIES = ("parallel_breadth", "coupled_negative", "interface_evolution",
            "fault_injection", "long_context", "refactor", "debug",
            "long_horizon", "integration", "performance")


def load(path: Path) -> list[dict]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    tasks = doc.get("tasks") if isinstance(doc, dict) else None
    if not isinstance(tasks, list) or not tasks:
        raise ValueError(f"{path} 里没有 tasks[]")
    return tasks


def _task_field_problems(t: dict, tid: str, *, prompt_key: str) -> list[str]:
    """单题除 id 去重外的字段校验；返回该题的错误信息列表。"""
    problems: list[str] = []
    if t.get("family") not in FAMILIES:
        problems.append(f"{tid}: family 不在 {FAMILIES}")
    diff = str(t.get("difficulty") or "")
    if diff not in DIFFICULTY_BUDGETS:
        problems.append(f"{tid}: difficulty 必须是 {sorted(DIFFICULTY_BUDGETS)}")
    elif int(t.get("budget_tokens") or 0) != DIFFICULTY_BUDGETS[diff]:
        problems.append(
            f"{tid}: budget_tokens={t.get('budget_tokens')} 与难度 "
            f"{diff} 帽 {DIFFICULTY_BUDGETS[diff]} 不一致")
    steps = t.get("estimated_steps")
    if not isinstance(steps, int) or isinstance(steps, bool) or steps < 1:
        problems.append(f"{tid}: estimated_steps 必须是正整数")
    prompt = str(t.get(prompt_key) or "")
    if not prompt.strip():
        problems.append(f"{tid}: {prompt_key} 为空")
    hidden = str(t.get("hidden_acceptance") or "")
    if not hidden.strip():
        problems.append(f"{tid}: hidden_acceptance 为空")
    elif hidden.strip() in prompt:
        problems.append(f"{tid}: 隐藏验收泄漏进 prompt")
    setup = t.get("setup_files") or {}
    if not isinstance(setup, dict):
        problems.append(f"{tid}: setup_files 必须是 object")
    else:
        for rel in setup:
            if Path(str(rel)).is_absolute() or ".." in Path(str(rel)).parts:
                problems.append(f"{tid}: setup_files 路径逃逸：{rel!r}")
    return problems


def schema_problems(tasks: list[dict], *, prompt_key: str) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for t in tasks:
        tid = str(t.get("id") or "")
        if not tid or tid in seen:
            problems.append(f"task id 缺失或重复：{tid!r}")
        seen.add(tid)
        problems.extend(_task_field_problems(t, tid, prompt_key=prompt_key))
    return problems


def initial_failures(tasks: list[dict], *, timeout: float = 30.0) -> list[dict]:
    """逐题铺 setup 跑 hidden：返回 [{id, rc, timed_out}]，rc!=0 才合格。"""
    rows = []
    for t in tasks:
        with tempfile.TemporaryDirectory(prefix="pilot-task-") as td:
            ws = Path(td)
            for rel, content in (t.get("setup_files") or {}).items():
                target = ws / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(content), encoding="utf-8")
            proc = PEXEC.run(str(t["hidden_acceptance"]), shell=True,
                             cwd=str(ws), timeout=timeout)
            rows.append({"id": t["id"],
                         "rc": None if proc.timed_out else proc.rc,
                         "timed_out": bool(proc.timed_out)})
    return rows


def _sync_problems(tasks: list[dict], bench: list[dict]) -> list[str]:
    """两份任务集（equal-budget / quad-bench）的 id 集合与逐题字段同步检查。"""
    by_id = {t["id"]: t for t in tasks}
    bench_by_id = {t["id"]: t for t in bench}
    problems: list[str] = []
    if set(by_id) != set(bench_by_id):
        problems.append("两份任务集 id 集合不一致")
    for tid in sorted(set(by_id) & set(bench_by_id)):
        t, b = by_id[tid], bench_by_id[tid]
        for key in ("family", "difficulty", "budget_tokens",
                    "hidden_acceptance", "setup_files"):
            if t.get(key) != b.get(key):
                problems.append(f"{tid}: 两份任务集 {key} 不同步")
        if t.get("goal") != b.get("prompt"):
            problems.append(f"{tid}: goal/prompt 不同步")
    return problems


def _initial_failures_report(tasks: list[dict], timeout: float) -> list[str]:
    """逐题跑初始隐藏验收并打印结果；返回初始就通过（不合格）的 id 列表。"""
    rows = initial_failures(tasks, timeout=timeout)
    bad: list[str] = []
    for r in rows:
        mark = "超时" if r["timed_out"] else f"rc={r['rc']}"
        ok = r["timed_out"] or r["rc"] != 0
        print(f"{'✓' if ok else '✗'} {r['id']}: 初始隐藏验收 {mark}"
              f"{'（失败，合格）' if ok else '（已通过，不合格）'}")
        if not ok:
            bad.append(r["id"])
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--task", default=str(ROOT / "eval/equal-budget-pilot.json"))
    ap.add_argument("--bench", default=str(ROOT / "eval/quad-bench-pilot.json"))
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--skip-initial", action="store_true",
                    help="只查 schema/同步，不跑初始隐藏验收")
    a = ap.parse_args(argv)
    tasks = load(Path(a.task))
    bench = load(Path(a.bench))
    problems = schema_problems(tasks, prompt_key="goal")
    problems += schema_problems(bench, prompt_key="prompt")
    problems += _sync_problems(tasks, bench)
    fams = Counter(t["family"] for t in tasks)
    diffs = Counter(t["difficulty"] for t in tasks)
    print(f"任务集：{len(tasks)} 题，family={dict(sorted(fams.items()))}")
    print(f"难度：{dict(sorted(diffs.items()))}，单臂帽合计 "
          f"{sum(int(t['budget_tokens']) for t in tasks)} token")
    for p in problems:
        print(f"✗ {p}", file=sys.stderr)
    if problems:
        return 1
    if not a.skip_initial:
        bad = _initial_failures_report(tasks, a.timeout)
        if bad:
            print(f"✗ 初始已解题：{bad}", file=sys.stderr)
            return 1
    print("✓ pilot 任务集校验通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
