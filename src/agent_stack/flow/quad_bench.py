"""Quad vs single-lead 同预算基准骨架。

目的不是用 MBPP 分数证明多 agent，而是测分解真正可能赢/输的任务族：
可并行 breadth、强耦合 negative control、接口演化、故障注入、长上下文。
隐藏验收不进入 prompt；每个 arm 共享 token/wall/tool-call 上限与初始状态。
当前提供可复现的 manifest、fake harness 与配对统计；真实 adapter 必须把
模型、供给快照、attempt ledger 与隐藏验收结果写回同一行，不能只报平均分。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

#: Q1 与 eval_paper 的现役 Quad 臂同名（同预算账本口径）；fake 模式
#: 只验证 harness 形状，不代表能力（见 fake_run）。
ARMS = ("single_lead", "quad_direct", "quad_adaptive", "flat_fanout", "Q1")
FAMILIES = ("parallel_breadth", "coupled_negative", "interface_evolution",
            "fault_injection", "long_context")


def validate_manifest(data: dict) -> list[str]:
    problems = []
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not tasks:
        return ["manifest.tasks 必须是非空数组"]
    budget = data.get("budget") or {}
    for key in ("tokens", "wall_s", "tool_calls"):
        if not isinstance(budget.get(key), (int, float)) or budget[key] <= 0:
            problems.append(f"budget.{key} 必须是正数")
    seen = set()
    for task in tasks:
        if not isinstance(task, dict):
            problems.append("task 必须是对象")
            continue
        tid = str(task.get("id") or "")
        if not tid or tid in seen:
            problems.append(f"task id 缺失或重复：{tid!r}")
        seen.add(tid)
        if task.get("family") not in FAMILIES:
            problems.append(f"{tid}: family 不在 {FAMILIES}")
        if not str(task.get("prompt") or "").strip():
            problems.append(f"{tid}: prompt 为空")
        if not str(task.get("hidden_acceptance") or "").strip():
            problems.append(f"{tid}: hidden_acceptance 为空")
        if str(task.get("hidden_acceptance") or "") in str(task.get("prompt") or ""):
            problems.append(f"{tid}: 隐藏验收泄漏进 prompt")
    return problems


def fake_run(manifest: dict, arms: list[str]) -> list[dict]:
    """确定性 harness 自检；分数只验证账本形状，不代表能力。"""
    rows = []
    budget = manifest["budget"]
    for task in manifest["tasks"]:
        for arm in arms:
            digest = hashlib.sha256(
                f"{task['id']}|{arm}".encode()).hexdigest()
            score = int(digest[:4], 16) / 65535
            rows.append({
                "schema": "quad_bench_result_v1", "task_id": task["id"],
                "family": task["family"], "arm": arm, "mode": "fake",
                "score": round(score, 4), "passed": score >= 0.5,
                "tokens": min(int(budget["tokens"]), 1000 + int(digest[4:8], 16) % 9000),
                "wall_s": min(float(budget["wall_s"]), 1 + int(digest[8:12], 16) % 60),
                "tool_calls": min(int(budget["tool_calls"]), int(digest[12:14], 16) % 40),
                "budget": budget, "model": "fake", "supply_snapshot": "fake",
                "failure_reason": "" if score >= 0.5 else "fake_hidden_acceptance",
            })
    return rows


def command_run(manifest: dict, arms: list[str], adapter_cmd: str) -> list[dict]:
    """真实 adapter：每 arm 在隔离临时工作区跑外部命令，隐藏验收后置执行。

    adapter 命令模板可用 {arm} {task_id} {workspace} {prompt_file}；
    它只拿到 prompt，拿不到 hidden_acceptance。结果行记录 wall 与
    验收成败；tokens/tool_calls 由 adapter 在 workspace 写
    bench_usage.json（{tokens, tool_calls, model}）时采信，否则记 null，
    不把未知写成 0。
    """
    rows = []
    budget = manifest["budget"]
    for task in manifest["tasks"]:
        for arm in arms:
            started = time.monotonic()
            failure = ""
            with tempfile.TemporaryDirectory(prefix="quad-bench-") as td:
                ws = Path(td)
                for rel, content in (task.get("setup_files") or {}).items():
                    target = ws / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(str(content), encoding="utf-8")
                prompt_file = ws / "prompt.md"
                prompt_file.write_text(str(task["prompt"]), encoding="utf-8")
                cmd = (adapter_cmd.replace("{arm}", arm)
                       .replace("{task_id}", task["id"])
                       .replace("{workspace}", str(ws))
                       .replace("{prompt_file}", str(prompt_file)))
                try:
                    proc = subprocess.run(cmd, shell=True, cwd=ws,
                                          timeout=float(budget["wall_s"]),
                                          capture_output=True, text=True)
                    if proc.returncode != 0:
                        failure = f"adapter rc={proc.returncode}: {proc.stderr[-200:]}"
                except subprocess.TimeoutExpired:
                    failure = "adapter timeout"
                usage = {}
                usage_file = ws / "bench_usage.json"
                if usage_file.is_file():
                    try:
                        usage = json.loads(usage_file.read_text(encoding="utf-8"))
                    except ValueError:
                        usage = {}
                passed = False
                if not failure:
                    verify = subprocess.run(
                        str(task["hidden_acceptance"]), shell=True, cwd=ws,
                        timeout=120, capture_output=True, text=True)
                    passed = verify.returncode == 0
                    if not passed:
                        failure = "hidden_acceptance_failed"
                rows.append({
                    "schema": "quad_bench_result_v1", "task_id": task["id"],
                    "family": task["family"], "arm": arm, "mode": "command",
                    "score": 1.0 if passed else 0.0, "passed": passed,
                    "tokens": usage.get("tokens"),
                    "wall_s": round(time.monotonic() - started, 3),
                    "tool_calls": usage.get("tool_calls"),
                    "budget": budget, "model": usage.get("model", "unknown"),
                    "supply_snapshot": usage.get("supply_snapshot", "unknown"),
                    "failure_reason": failure,
                })
    return rows


def paired_summary(rows: list[dict], baseline: str = "single_lead") -> dict:
    by_task: dict[str, dict[str, dict]] = {}
    for row in rows:
        by_task.setdefault(str(row["task_id"]), {})[str(row["arm"])] = row
    out = {}
    for arm in sorted({str(r["arm"]) for r in rows}):
        arm_rows = [r for r in rows if r["arm"] == arm]
        diffs = [float(v[arm]["score"]) - float(v[baseline]["score"])
                 for v in by_task.values() if arm in v and baseline in v]
        out[arm] = {
            "n": len(arm_rows),
            "pass_rate": round(sum(bool(r["passed"]) for r in arm_rows)
                               / len(arm_rows), 4) if arm_rows else 0,
            "mean_score": round(statistics.fmean(
                float(r["score"]) for r in arm_rows), 4) if arm_rows else 0,
            "mean_tokens": (round(statistics.fmean(
                float(r["tokens"]) for r in arm_rows
                if isinstance(r.get("tokens"), (int, float))), 1)
                if any(isinstance(r.get("tokens"), (int, float))
                       for r in arm_rows) else None),
            "paired_score_diff_vs_baseline": (
                round(statistics.fmean(diffs), 4) if diffs else None),
            "paired_n": len(diffs),
        }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quad/single 同预算基准")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--arms", default="single_lead,quad_adaptive")
    parser.add_argument("--mode", choices=("fake", "command"), default="fake")
    parser.add_argument("--adapter-cmd", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    problems = validate_manifest(manifest)
    if problems:
        print(json.dumps({"ok": False, "problems": problems},
                         ensure_ascii=False, indent=2))
        return 2
    arms = [x.strip() for x in args.arms.split(",") if x.strip()]
    if any(x not in ARMS for x in arms):
        print(json.dumps({"ok": False, "problems": [f"未知 arm：{arms}"]},
                         ensure_ascii=False))
        return 2
    if args.mode == "command" and not args.adapter_cmd:
        print(json.dumps({"ok": False, "problems": ["command 模式必须给 --adapter-cmd"]},
                         ensure_ascii=False))
        return 2
    rows = (command_run(manifest, arms, args.adapter_cmd)
            if args.mode == "command" else fake_run(manifest, arms))
    result = {"ok": True, "mode": args.mode, "rows": rows,
              "summary": paired_summary(rows)}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
