"""Quad vs single-lead 同预算基准（equal-budget）。

目的不是用玩具题证明多 agent，而是测分解真正可能赢/输的任务族：
可并行 breadth、强耦合 negative control、接口演化、故障注入、
长上下文。纪律（缺一不可，否则数字没有资格叫 equal-budget）：

- 隐藏验收不进入 prompt，run 后在工作区后置执行；
- 每臂同 token/wall/tool-call 预算帽，超支 = censored 且按失败计
  （intention-to-treat），不删除、不事后剔题；
- 成本由控制面计量（eval_paper 的 meter/账本），外部 adapter
  自报 usage 只作参考且必须标注 usage_source=self_reported，
  缺失记 null + usage_unknown，不把未知写成 0；
- 两臂交错执行（ABBA，seed 钉死）防供给漂移与时段效应；
- 主指标 = 隐藏验收通过率的题级配对差 + bootstrap 95% CI；
  同题多次重复先题内取均值，题数才是有效样本（伪重复不冒充 n）；
- capability_claim 只在真实模式、全行用量已知、模型一致、
  题数达门槛时为真；fake 永远为假。

真实臂实现见 scripts/eval_paper.py（Q1 Quad 臂 + S1 单 lead 臂，
共用 session driver/供给/预算执法）；本模块是 manifest、外部
adapter 与配对统计的共享底座。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

ARMS = ("single_lead", "quad_direct", "quad_adaptive", "flat_fanout", "Q1")
FAMILIES = ("parallel_breadth", "coupled_negative", "interface_evolution",
            "fault_injection", "long_context")
#: capability_claim 的最小题数：低于此只能叫 smoke/pilot 管道验证。
MIN_TASKS_FOR_CLAIM = 10
_BOOTSTRAP_N = 10000
_BOOTSTRAP_SEED = 20271117


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_manifest(data: dict) -> list[str]:
    problems = []
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not tasks:
        return ["manifest.tasks 必须是非空数组"]
    budget = data.get("budget") or {}
    for key in ("tokens", "wall_s", "tool_calls"):
        if not _is_number(budget.get(key)) or budget[key] <= 0:
            problems.append(f"budget.{key} 必须是正数")
    reps = data.get("repetitions", 1)
    if not isinstance(reps, int) or isinstance(reps, bool) or reps < 1:
        problems.append("repetitions 必须是 ≥1 的整数")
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
        prompt = str(task.get("prompt") or task.get("goal") or "")
        if not prompt.strip():
            problems.append(f"{tid}: prompt 为空")
        hidden = task.get("hidden_acceptance")
        hidden_text = hidden if isinstance(hidden, str) else json.dumps(
            hidden, ensure_ascii=False) if hidden else ""
        if not hidden_text.strip():
            problems.append(f"{tid}: hidden_acceptance 为空")
        elif hidden_text.strip() and hidden_text.strip() in prompt:
            problems.append(f"{tid}: 隐藏验收泄漏进 prompt")
        setup = task.get("setup_files") or {}
        if not isinstance(setup, dict):
            problems.append(f"{tid}: setup_files 必须是对象")
        else:
            for rel in setup:
                parts = Path(str(rel)).parts
                if Path(str(rel)).is_absolute() or ".." in parts:
                    problems.append(f"{tid}: setup_files 路径逃逸工作区：{rel!r}")
    return problems


def _task_prompt(task: dict) -> str:
    return str(task.get("prompt") or task.get("goal") or "")


def _hidden_cmds(task: dict) -> list[str]:
    raw = task.get("hidden_acceptance")
    if isinstance(raw, str) and raw.strip():
        return [raw]
    if isinstance(raw, list):
        return [str(c) for c in raw if str(c).strip()]
    return []


def fake_run(manifest: dict, arms: list[str]) -> list[dict]:
    """确定性 harness 自检；分数只验证账本形状，不代表能力。"""
    rows = []
    budget = manifest["budget"]
    reps = int(manifest.get("repetitions") or 1)
    for rep in range(reps):
        for task in manifest["tasks"]:
            for arm in arms:
                digest = hashlib.sha256(
                    f"{task['id']}|{arm}|{rep}".encode()).hexdigest()
                score = int(digest[:4], 16) / 65535
                rows.append({
                    "schema": "quad_bench_result_v1", "task_id": task["id"],
                    "family": task["family"], "arm": arm, "mode": "fake",
                    "rep": rep, "score": round(score, 4),
                    "passed": score >= 0.5,
                    "tokens": min(int(budget["tokens"]),
                                  1000 + int(digest[4:8], 16) % 9000),
                    "wall_s": min(float(budget["wall_s"]),
                                  1 + int(digest[8:12], 16) % 60),
                    "tool_calls": min(int(budget["tool_calls"]),
                                      int(digest[12:14], 16) % 40),
                    "budget": budget, "model": "fake",
                    "supply_snapshot": "fake", "usage_source": "fake",
                    "usage_unknown": False, "censored": False,
                    "capability_claim": False,
                    "failure_reason": "" if score >= 0.5
                    else "fake_hidden_acceptance",
                })
    return rows


def _run_order(tasks: list, arms: list[str], reps: int) -> list[tuple]:
    """ABBA 交错：同一题两臂相邻、顺序逐题翻转，防时段/供给漂移。"""
    order = []
    for rep in range(reps):
        for index, task in enumerate(tasks):
            seq = list(arms) if (index + rep) % 2 == 0 else list(reversed(arms))
            for arm in seq:
                order.append((rep, task, arm))
    return order


def command_run(manifest: dict, arms: list[str], adapter_cmd: str) -> list[dict]:
    """真实外部 adapter：隔离工作区、隐藏验收后置、预算硬执法。

    adapter 模板可用 {arm} {task_id} {workspace} {prompt_file}，
    只拿到 prompt。tokens/tool_calls 由 adapter 写 bench_usage.json
    自报——标注 usage_source=self_reported；超预算帽（token/tool/
    wall）即 censored 且 passed=False（ITT），缺失用量记 null +
    usage_unknown，该行不支撑 capability_claim。
    """
    rows = []
    budget = manifest["budget"]
    reps = int(manifest.get("repetitions") or 1)
    for rep, task, arm in _run_order(manifest["tasks"], arms, reps):
        started = time.monotonic()
        failure = ""
        censored = False
        with tempfile.TemporaryDirectory(prefix="quad-bench-") as td:
            ws = Path(td)
            for rel, content in (task.get("setup_files") or {}).items():
                target = (ws / rel).resolve()
                if not str(target).startswith(str(ws.resolve())):
                    failure = f"setup_files 路径逃逸：{rel!r}"
                    break
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(content), encoding="utf-8")
            prompt_file = ws / "prompt.md"
            prompt_file.write_text(_task_prompt(task), encoding="utf-8")
            cmd = (adapter_cmd.replace("{arm}", arm)
                   .replace("{task_id}", task["id"])
                   .replace("{workspace}", str(ws))
                   .replace("{prompt_file}", str(prompt_file)))
            if not failure:
                try:
                    proc = subprocess.run(
                        cmd, shell=True, cwd=ws,
                        timeout=float(budget["wall_s"]),
                        capture_output=True, text=True)
                    if proc.returncode != 0:
                        failure = (f"adapter rc={proc.returncode}: "
                                   f"{proc.stderr[-200:]}")
                except subprocess.TimeoutExpired:
                    failure = "adapter timeout"
                    censored = True
            usage = {}
            usage_file = ws / "bench_usage.json"
            if usage_file.is_file():
                try:
                    usage = json.loads(usage_file.read_text(encoding="utf-8"))
                except ValueError:
                    usage = {}
            tokens = usage.get("tokens") if _is_number(usage.get("tokens")) else None
            tool_calls = (usage.get("tool_calls")
                          if _is_number(usage.get("tool_calls")) else None)
            wall_s = round(time.monotonic() - started, 3)
            # 预算硬执法：超支不截断成“刚好达标”，如实 censored+失败。
            if tokens is not None and tokens > float(budget["tokens"]):
                censored = True
                failure = failure or (
                    f"budget_exceeded tokens={tokens}>{budget['tokens']}")
            if tool_calls is not None and tool_calls > float(budget["tool_calls"]):
                censored = True
                failure = failure or (
                    f"budget_exceeded tool_calls={tool_calls}"
                    f">{budget['tool_calls']}")
            if wall_s > float(budget["wall_s"]):
                censored = True
                failure = failure or "budget_exceeded wall_s"
            passed = False
            if not failure:
                passed = True
                for verify_cmd in _hidden_cmds(task):
                    verify = subprocess.run(
                        verify_cmd, shell=True, cwd=ws,
                        timeout=120, capture_output=True, text=True)
                    if verify.returncode != 0:
                        passed = False
                        failure = "hidden_acceptance_failed"
                        break
            rows.append({
                "schema": "quad_bench_result_v1", "task_id": task["id"],
                "family": task["family"], "arm": arm, "mode": "command",
                "rep": rep, "score": 1.0 if passed else 0.0,
                "passed": passed, "tokens": tokens, "wall_s": wall_s,
                "tool_calls": tool_calls, "budget": budget,
                "model": usage.get("model", "unknown"),
                "supply_snapshot": usage.get("supply_snapshot", "unknown"),
                "usage_source": "self_reported" if usage else "missing",
                "usage_unknown": tokens is None,
                "censored": censored, "capability_claim": False,
                "failure_reason": failure,
            })
    return rows


def _bootstrap_ci(diffs: list[float], *, seed: int = _BOOTSTRAP_SEED) -> list:
    if not diffs:
        return [None, None]
    if len(diffs) == 1:
        return [round(diffs[0], 4), round(diffs[0], 4)]
    rng = random.Random(seed)
    means = []
    n = len(diffs)
    for _ in range(_BOOTSTRAP_N):
        means.append(statistics.fmean(diffs[rng.randrange(n)]
                                      for _ in range(n)))
    means.sort()
    return [round(means[int(0.025 * (len(means) - 1))], 4),
            round(means[int(0.975 * (len(means) - 1))], 4)]


def paired_summary(rows: list[dict], baseline: str = "single_lead") -> dict:
    """题级配对汇总：同题多 rep 先取均值，题数才是有效样本。

    每臂给 pass_rate、配对差 + bootstrap CI、每成功成本、censored
    与用量未知计数；另给 _claim 判定这批数据有无资格支撑能力
    主张（真实模式/用量全已知/模型一致/题数达门槛）。
    """
    by_task: dict[str, dict[str, list[dict]]] = {}
    for row in rows:
        by_task.setdefault(str(row["task_id"]), {}).setdefault(
            str(row["arm"]), []).append(row)
    out: dict = {}
    for arm in sorted({str(r["arm"]) for r in rows}):
        arm_rows = [r for r in rows if r["arm"] == arm]
        diffs = []
        for per_arm in by_task.values():
            if arm in per_arm and baseline in per_arm:
                diffs.append(
                    statistics.fmean(float(r["score"]) for r in per_arm[arm])
                    - statistics.fmean(float(r["score"])
                                       for r in per_arm[baseline]))
        known_tokens = [float(r["tokens"]) for r in arm_rows
                        if _is_number(r.get("tokens"))]
        successes = sum(bool(r["passed"]) for r in arm_rows)
        out[arm] = {
            "n": len(arm_rows),
            "n_tasks": len({str(r["task_id"]) for r in arm_rows}),
            "pass_rate": round(successes / len(arm_rows), 4) if arm_rows else 0,
            "mean_score": round(statistics.fmean(
                float(r["score"]) for r in arm_rows), 4) if arm_rows else 0,
            "mean_tokens": (round(statistics.fmean(known_tokens), 1)
                            if known_tokens else None),
            "tokens_per_success": (round(sum(known_tokens) / successes, 1)
                                   if known_tokens and successes else None),
            "censored": sum(bool(r.get("censored")) for r in arm_rows),
            "usage_unknown": sum(bool(r.get("usage_unknown"))
                                 for r in arm_rows),
            "paired_score_diff_vs_baseline": (
                round(statistics.fmean(diffs), 4) if diffs else None),
            "paired_diff_ci95": _bootstrap_ci(diffs),
            "paired_n": len(diffs),
        }
    # per-family 配对差（breadth 应赢、coupled 不应输太多——诊断面）
    families: dict[str, dict] = {}
    for family in sorted({str(r.get("family") or "") for r in rows}):
        fam_rows = [r for r in rows if str(r.get("family") or "") == family]
        fam_tasks: dict[str, dict[str, list[dict]]] = {}
        for row in fam_rows:
            fam_tasks.setdefault(str(row["task_id"]), {}).setdefault(
                str(row["arm"]), []).append(row)
        fam_out = {}
        for arm in sorted({str(r["arm"]) for r in fam_rows}):
            if arm == baseline:
                continue
            diffs = [
                statistics.fmean(float(r["score"]) for r in per[arm])
                - statistics.fmean(float(r["score"]) for r in per[baseline])
                for per in fam_tasks.values()
                if arm in per and baseline in per]
            fam_out[arm] = {
                "paired_n": len(diffs),
                "paired_score_diff_vs_baseline": (
                    round(statistics.fmean(diffs), 4) if diffs else None),
                "paired_diff_ci95": _bootstrap_ci(diffs),
            }
        families[family] = fam_out
    models = {str(r.get("model") or "unknown") for r in rows}
    n_tasks = len(by_task)
    reasons = []
    if any(r.get("mode") == "fake" for r in rows):
        reasons.append("fake 模式不代表能力")
    if any(r.get("usage_unknown") for r in rows):
        reasons.append("存在用量未知的行，成本不可比")
    if len(models) > 1:
        reasons.append(f"臂间模型不一致：{sorted(models)}")
    if n_tasks < MIN_TASKS_FOR_CLAIM:
        reasons.append(
            f"题数 {n_tasks} < {MIN_TASKS_FOR_CLAIM}，只能叫 smoke/pilot")
    out["_families"] = families
    out["_claim"] = {"capability_claim": not reasons, "reasons": reasons,
                     "n_tasks": n_tasks, "models": sorted(models),
                     "baseline": baseline}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quad/single 同预算基准")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--arms", default="single_lead,quad_adaptive")
    parser.add_argument("--mode", choices=("fake", "command"), default="fake")
    parser.add_argument("--adapter-cmd", default="")
    parser.add_argument("--baseline", default="single_lead")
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
        print(json.dumps({"ok": False,
                          "problems": ["command 模式必须给 --adapter-cmd"]},
                         ensure_ascii=False))
        return 2
    rows = (command_run(manifest, arms, args.adapter_cmd)
            if args.mode == "command" else fake_run(manifest, arms))
    result = {"ok": True, "mode": args.mode, "rows": rows,
              "summary": paired_summary(rows, baseline=args.baseline)}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
