"""Quad vs single-lead 同预算基准骨架。

目的不是用 MBPP 分数证明多 agent，而是测分解真正可能赢/输的任务族：
可并行 breadth、强耦合 negative control、接口演化、故障注入、长上下文。
隐藏验收不进入 prompt；每个 arm 共享 token/wall/tool-call 上限与初始状态。
当前提供可复现的 manifest、fake harness 与配对统计；真实 adapter 必须把
模型、供给快照、attempt ledger 与隐藏验收结果写回同一行，不能只报平均分。

报告口径（equal-budget audit，本模块是单一事实源，eval_paper 复用）：
  · fake 行只验证 harness 形状，``capability_claim`` 恒 False；
  · fake/未知模式行混入 live 报告 → 拒绝出报告（ReportRefusedError）；
  · 已知 budget_tokens 在同题各臂间不一致 → 拒绝出结论（同上）；
  · ``capability_claim`` 仅当全部行 live + 同预算（已知正数且一致）
    + 隐藏验收逐行齐全（hidden_acceptance_passed 为 bool）时才为 True；
    其余情况报告只能作描述性汇总，结论 withheld 并逐条点名原因。
单行永远不自称 capability_claim——同预算是跨臂属性，只能由报告层判定。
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


class ReportRefusedError(ValueError):
    """报告口径违规（fake 混入 live / 已知预算不一致）：拒绝出结论。

    与"证据不齐"（预算未知、隐藏验收缺失、纯 fake）区分：后者仍可出
    描述性汇总，只是 capability_claim=False、结论 withheld；前者说明
    数据本身不可比，继续汇总只会产出误导性数字，必须 fail-closed。
    """


def row_mode(row: dict) -> str:
    """单行模式归一：``fake`` / ``live`` / ``unknown``（fail-closed）。

    任一 fake 标记（mode/executor=fake、fake=True、model 以 fake 开头）
    都判 fake——标着 live 却带 fake 标记的行按 fake 处理，不给它混进
    live 报告的机会。quad_bench 的 command 模式是真 adapter 执行，
    归 live；无任何标记的历史行归 unknown（不冒充 live）。
    """
    mode = str(row.get("mode") or row.get("executor") or "").strip().lower()
    model = str(row.get("model") or "").strip().lower()
    if mode == "fake" or row.get("fake") is True or model.startswith("fake"):
        return "fake"
    if mode in ("live", "command"):
        return "live"
    return "unknown"


def row_budget_tokens(row: dict) -> int | None:
    """单行 budget_tokens：顶层字段优先，其次 budget.tokens。

    只认正整数（bool 不是 int、0/负数=不限或未配、非整数一律未知）；
    未知返回 None——读不到的数写 null 不写 0，同预算判定不拿未知充数。
    """
    raw = row.get("budget_tokens")
    if raw is None and isinstance(row.get("budget"), dict):
        raw = row["budget"].get("tokens")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if float(raw) != val or val <= 0:
        return None
    return val


def _row_task(row: dict) -> str:
    return str(row.get("task") or row.get("task_id") or "")


def _row_label(row: dict) -> str:
    return (f"{_row_task(row) or '?'}/{row.get('arm') or '?'}"
            f"/k{row.get('k', '-')}")


def equal_budget_audit(rows: list[dict]) -> dict:
    """同预算 + 模式纯度 + 隐藏验收齐全性的确定性审计（纯函数）。

    返回字段：
      mode            fake / live / unknown / mixed / empty
      consistent      无硬违规（fake/未知混入 live、已知预算同题跨臂
                      或同题同臂内不一致）——False 时报告必须拒绝
      equal_budget    全部行预算已知正数且同题各臂一致
      hidden_complete 全部行 hidden_acceptance_passed 为 bool
      capability_claim 仅 live + equal_budget + hidden_complete 时 True
      problems        硬违规逐条点名（consistent=False 的原因）
      withheld_reasons 结论 withheld 的原因（证据不齐/纯 fake 等）
      budgets_by_arm  {arm: [已知预算…]}（排序去重）
    预算按题比较：逐题预算可以不同（难题给多），但同题各臂必须相同，
    否则臂间差异无法归因于编排层。
    """
    rows = list(rows or [])
    modes = [row_mode(r) for r in rows]
    problems: list[str] = []
    withheld: list[str] = []
    if not rows:
        return {"mode": "empty", "consistent": True, "equal_budget": False,
                "hidden_complete": False, "capability_claim": False,
                "conclusion_allowed": False, "problems": [],
                "withheld_reasons": ["no_rows: 无任何 run 行"],
                "budgets_by_arm": {}, "n": 0, "n_live": 0, "n_fake": 0,
                "n_unknown_mode": 0, "n_hidden_present": 0}
    n_live = modes.count("live")
    n_fake = modes.count("fake")
    n_unknown = modes.count("unknown")
    if n_live and (n_fake or n_unknown):
        bad = [_row_label(r) for r, m in zip(rows, modes) if m != "live"]
        problems.append(
            "fake_or_unknown_mixed_into_live: live 报告混入非 live 行 "
            + ", ".join(bad[:8])
            + (f" 等 {len(bad)} 行" if len(bad) > 8 else ""))
        mode = "mixed"
    elif n_live:
        mode = "live"
    elif n_fake and not n_unknown:
        mode = "fake"
    elif n_unknown and not n_fake:
        mode = "unknown"
    else:
        mode = "mixed"
        problems.append(
            "fake_and_unknown_mixed: fake 行与未知模式行混杂，口径不可比")
    # 预算：同题同臂内必须单一、同题跨臂必须一致、全部已知才算同预算。
    by_task_arm: dict[tuple[str, str], set[int]] = {}
    budgets_by_arm: dict[str, set[int]] = {}
    n_budget_known = 0
    for r in rows:
        budget = row_budget_tokens(r)
        arm = str(r.get("arm") or "")
        budgets_by_arm.setdefault(arm, set())
        if budget is None:
            continue
        n_budget_known += 1
        by_task_arm.setdefault((_row_task(r), arm), set()).add(budget)
        budgets_by_arm[arm].add(budget)
    for (task, arm), vals in sorted(by_task_arm.items()):
        if len(vals) > 1:
            problems.append(
                f"budget_mismatch: {task}/{arm} 同臂内 budget_tokens "
                f"不一致 {sorted(vals)}")
    tasks = sorted({_row_task(r) for r in rows})
    for task in tasks:
        per_arm = {arm: sorted(vals) for (t, arm), vals
                   in sorted(by_task_arm.items()) if t == task}
        distinct = {v for vals in per_arm.values() for v in vals}
        if len(distinct) > 1:
            problems.append(
                f"budget_mismatch: task={task} 各臂 budget_tokens 不一致 "
                + ", ".join(f"{a}={v}" for a, v in per_arm.items()))
    equal_budget = (n_budget_known == len(rows) and not problems)
    if n_budget_known < len(rows):
        missing = [_row_label(r) for r in rows
                   if row_budget_tokens(r) is None]
        withheld.append(
            "budget_tokens_unknown: 以下行预算未知/不限，无法证明同预算 "
            + ", ".join(missing[:8])
            + (f" 等 {len(missing)} 行" if len(missing) > 8 else ""))
    n_hidden = sum(1 for r in rows
                   if isinstance(r.get("hidden_acceptance_passed"), bool))
    hidden_complete = n_hidden == len(rows)
    if not hidden_complete:
        missing = [_row_label(r) for r in rows
                   if not isinstance(r.get("hidden_acceptance_passed"), bool)]
        withheld.append(
            "hidden_acceptance_missing: 以下行无隐藏验收结果 "
            + ", ".join(missing[:8])
            + (f" 等 {len(missing)} 行" if len(missing) > 8 else ""))
    if mode == "fake":
        withheld.append(
            "mode=fake: fake 数据只验证 harness/账本形状，不是能力分数")
    elif mode == "unknown":
        withheld.append(
            "mode=unknown: 行无 live 标记，不能作能力结论")
    # token usage 明确未知（adapter 没回账）时同预算只是名义帽，
    # 实测成本不可比——只在行显式标 token_usage_known=False 时 withheld，
    # 历史行无此字段不追溯判死。
    n_usage_unknown = sum(1 for r in rows
                          if r.get("token_usage_known") is False)
    if n_usage_unknown:
        withheld.append(
            f"token_usage_unknown: {n_usage_unknown} 行 token usage 未知，"
            "实测成本不可比")
    consistent = not problems
    capability = bool(consistent and mode == "live" and equal_budget
                      and hidden_complete and not n_usage_unknown)
    return {"mode": mode, "consistent": consistent,
            "equal_budget": bool(equal_budget),
            "hidden_complete": bool(hidden_complete),
            "capability_claim": capability,
            "conclusion_allowed": capability,
            "problems": problems,
            "withheld_reasons": [] if capability else withheld,
            "budgets_by_arm": {a: sorted(v)
                               for a, v in sorted(budgets_by_arm.items())},
            "n": len(rows), "n_live": n_live, "n_fake": n_fake,
            "n_unknown_mode": n_unknown, "n_hidden_present": n_hidden}


def require_reportable(rows: list[dict]) -> dict:
    """报告生成前的强制闸：硬违规抛 ReportRefusedError，否则返回审计。"""
    audit = equal_budget_audit(rows)
    if not audit["consistent"]:
        raise ReportRefusedError(
            "拒绝出结论（报告口径违规）：" + "；".join(audit["problems"]))
    return audit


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
                "fake": True, "capability_claim": False,
                "score": round(score, 4), "passed": score >= 0.5,
                "hidden_acceptance_passed": score >= 0.5,
                "tokens": min(int(budget["tokens"]), 1000 + int(digest[4:8], 16) % 9000),
                "wall_s": min(float(budget["wall_s"]), 1 + int(digest[8:12], 16) % 60),
                "tool_calls": min(int(budget["tool_calls"]), int(digest[12:14], 16) % 40),
                "budget": budget, "budget_tokens": int(budget["tokens"]),
                "model": "fake", "supply_snapshot": "fake",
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
                hidden = None
                if not failure:
                    verify = subprocess.run(
                        str(task["hidden_acceptance"]), shell=True, cwd=ws,
                        timeout=120, capture_output=True, text=True)
                    passed = verify.returncode == 0
                    hidden = passed
                    if not passed:
                        failure = "hidden_acceptance_failed"
                tokens = usage.get("tokens")
                rows.append({
                    "schema": "quad_bench_result_v1", "task_id": task["id"],
                    "family": task["family"], "arm": arm, "mode": "command",
                    "fake": False,
                    # 单行不自称能力结论：同预算是跨臂属性，报告层判定。
                    "capability_claim": False,
                    "score": 1.0 if passed else 0.0, "passed": passed,
                    # adapter 先崩则隐藏验收没跑：None，不冒充失败/通过。
                    "hidden_acceptance_passed": hidden,
                    "tokens": tokens,
                    "token_usage_known": isinstance(tokens, (int, float))
                    and not isinstance(tokens, bool),
                    "wall_s": round(time.monotonic() - started, 3),
                    "tool_calls": usage.get("tool_calls"),
                    "budget": budget, "budget_tokens": int(budget["tokens"]),
                    "model": usage.get("model", "unknown"),
                    "supply_snapshot": usage.get("supply_snapshot", "unknown"),
                    "failure_reason": failure,
                })
    return rows


def paired_summary(rows: list[dict], baseline: str = "single_lead") -> dict:
    # 报告口径闸：fake 混入 live / 已知预算不一致时拒绝汇总出结论，
    # 不让不可比数据先算出平均分再被引用。纯 fake/证据不齐仍可汇总，
    # 但 bench_report 会把 capability_claim=False 与 withheld 原因带上。
    require_reportable(rows)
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


def bench_report(rows: list[dict], baseline: str = "single_lead") -> dict:
    """带口径审计的报告：硬违规抛 ReportRefusedError，余者如实标注。

    ``capability_claim`` 仅 live+同预算+隐藏验收齐全（且 token usage
    已知）时 True；fake 报告明确 mode=fake / capability_claim=False，
    结论 withheld 原因逐条列出，不与 summary 数字分离传播。
    """
    audit = require_reportable(rows)
    return {"mode": audit["mode"], "fake": audit["mode"] == "fake",
            "capability_claim": audit["capability_claim"],
            "conclusion_allowed": audit["conclusion_allowed"],
            "equal_budget": audit,
            "summary": paired_summary(rows, baseline)}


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
    try:
        report = bench_report(rows)
    except ReportRefusedError as exc:
        print(json.dumps({"ok": False, "mode": args.mode,
                          "capability_claim": False,
                          "problems": [str(exc)]},
                         ensure_ascii=False, indent=2))
        return 2
    result = {"ok": True, "mode": args.mode, "rows": rows,
              "fake": report["fake"],
              "capability_claim": report["capability_claim"],
              "conclusion_allowed": report["conclusion_allowed"],
              "equal_budget": report["equal_budget"],
              "summary": report["summary"]}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
