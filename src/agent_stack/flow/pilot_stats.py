"""pilot 配对统计与严格优越性门槛（eval_paper_pilot.py 的纯函数外移）。

为什么单独成模块：`src/agent_stack/flow/eval_paper_pilot.py` 负责 pilot
preflight/verdict 与判读；可独立单测的统计/渲染纯函数放在这里，避免
继续撑大单个模块，也方便测试直接钉住统计口径。
"""
from __future__ import annotations

import math
import statistics


def exact_mcnemar_p(wins: int, losses: int) -> float | None:
    """双侧精确 McNemar p 值（二项精确法，仅用不一致对）。

    b=wins（臂优题数）、c=losses（基优题数），n=b+c；
    p = 2 * Σ_{i=0}^{min(b,c)} C(n,i) / 2^n，并夹到 ≤1.0。
    n=0（没有不一致对）返回 None：无符号信息，不冒充 p=1。
    """
    b = int(wins)
    c = int(losses)
    n = b + c
    if n <= 0:
        return None
    k = min(b, c)
    # 整数组合精确求和，再转 float，避免逐项浮点累计误差
    lower_tail = sum(math.comb(n, i) for i in range(k + 1))
    p = 2.0 * lower_tail / float(1 << n)
    return min(1.0, p)


def task_outcome_signs(rows: list[dict], arm: str, base: str
                       ) -> tuple[int, int, int]:
    """按题配对的 win/loss/tie 计数（题内先对 k 次 run 的 passed 取均值）。

    每题分别求 arm/base 的 run 通过率均值（与 _paired_task_diffs 同一
    聚合 statistics.fmean），严格大于记 win、严格小于记 loss、相等记
    tie。只统计两臂都有 run 的题：缺臂不配对（口径与配对差一致）。
    """
    by_task: dict[str, dict[str, list[float]]] = {}
    for r in rows:
        by_task.setdefault(str(r.get("task") or ""), {}) \
            .setdefault(str(r.get("arm") or ""), []) \
            .append(1.0 if r.get("passed") else 0.0)
    wins = losses = ties = 0
    for task in sorted(by_task):
        per_arm = by_task[task]
        if arm not in per_arm or base not in per_arm:
            continue
        arm_mean = statistics.fmean(per_arm[arm])
        base_mean = statistics.fmean(per_arm[base])
        if arm_mean > base_mean:
            wins += 1
        elif arm_mean < base_mean:
            losses += 1
        else:
            ties += 1
    return wins, losses, ties


def pilot_verdict_word(claimable: bool, mean_diff, ci: list,
                       cost_ratio, *, go_diff: float, go_ci_lo: float,
                       max_cost_ratio: float) -> str:
    """预注册 go/no-go/inconclusive/not_claimable 词（阈值由调用方传入）。"""
    if not claimable:
        return "not_claimable"
    if (mean_diff is not None and mean_diff >= go_diff
            and ci[0] is not None and ci[0] > go_ci_lo
            and cost_ratio is not None
            and cost_ratio <= max_cost_ratio):
        return "go"
    if mean_diff is not None and mean_diff <= 0:
        return "no-go"
    return "inconclusive"


def per_family_paired(rows: list[dict], base: str, arm: str,
                      paired_bootstrap_fn) -> dict:
    """按 family 的题级配对差（复用调用方的 paired_bootstrap 实现）。"""
    fam_rows: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("family"):
            fam_rows.setdefault(str(r["family"]), []).append(r)
    per_family = {}
    for fam, rs in sorted(fam_rows.items()):
        d = next((x for x in paired_bootstrap_fn(rs, "passed", base)
                  if x["arm"] == arm), None)
        if d:
            per_family[fam] = d
    return per_family


def superiority_gate(rows: list[dict], *, base: str, arm: str,
                     verdict: dict,
                     max_cost_ratio: float) -> dict:
    """独立于 go 扩样门槛的严格优越性声称门槛。

    go 回答“要不要扩样”（点估计≥+10pp、CI 下界>−5pp、每成功成本
    ≤1.5×）；本函数回答“能否统计上宣称 arm 严格优于 base”。全部满足
    才 superiority_claim=True：
      a) verdict 的 capability_claim 为 True（复用同一口径审计）；
      b) passed 配对差 95% bootstrap CI 下界严格 > 0（不是 >−5pp 的
         非劣边界）；
      c) exact McNemar 双侧 p≤0.05（不一致对符号检验）；
      d) 每成功成本比≤max_cost_ratio。
    任一不满足都在 reasons 逐条给中文原因。
    """
    v = verdict or {}
    claimable = bool(v.get("capability_claim"))
    ci = v.get("passed_ci") or [None, None]
    ci_lo = ci[0] if isinstance(ci, (list, tuple)) and ci else None
    cost_ratio = v.get("cost_ratio")
    mean_diff = v.get("passed_diff")

    wins, losses, ties = task_outcome_signs(rows, arm, base)
    mcnemar_p = exact_mcnemar_p(wins, losses)

    reasons: list[str] = []
    if not claimable:
        blockers = v.get("claim_blockers") or []
        if blockers:
            for blocker in blockers:
                reasons.append(
                    f"口径不满足（capability_claim=false）：{blocker}")
        else:
            reasons.append("口径不满足（capability_claim=false）")

    if ci_lo is None:
        reasons.append("passed 配对差 95% CI 不可得（无配对题或 CI 缺失），"
                       "无法证明下界严格大于 0")
    elif not ci_lo > 0:
        reasons.append(
            f"passed 配对差 95% CI 下界 {ci_lo:.4f} ≤ 0"
            "（严格优越性要求下界 > 0，而非仅 > −5pp 的非劣边界）")

    if mcnemar_p is None:
        reasons.append("exact McNemar p 不可得（无不一致对，"
                       "wins+losses=0），无法做符号检验")
    elif mcnemar_p > 0.05:
        reasons.append(f"exact McNemar 双侧 p={mcnemar_p:.4f} > 0.05")

    if cost_ratio is None:
        reasons.append("每成功成本比不可得（cost_ratio=None），"
                       "无法确认成本 ≤1.5×")
    elif cost_ratio > max_cost_ratio:
        reasons.append(
            f"每成功成本比 {cost_ratio:.4f} > "
            f"{max_cost_ratio}（成本约束不满足）")

    return {
        "superiority_claim": not reasons,
        "reasons": reasons,
        "exact_mcnemar_p": mcnemar_p,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "passed_diff": mean_diff,
        "passed_ci": ci,
        "cost_ratio": cost_ratio,
        "capability_claim": claimable,
    }


def superiority_fields(gate: dict) -> dict:
    """从 superiority_gate 结果取写入 pilot_verdict 的五个字段。"""
    return {
        "superiority_claim": gate["superiority_claim"],
        "superiority_blockers": gate["reasons"],
        "exact_mcnemar_p": gate["exact_mcnemar_p"],
        "paired_wins": gate["wins"],
        "paired_losses": gate["losses"],
    }


def render_superiority_note(v: dict) -> list[str]:
    """判读报告里区分 go（扩样门槛）与 superiority_claim（严格优越性）。"""
    sup_ci = v.get("passed_ci") or [None, None]
    sup_ci_lo = sup_ci[0] if isinstance(sup_ci, (list, tuple)) and sup_ci else None
    sup_claim = v.get("superiority_claim")
    sup_p = v.get("exact_mcnemar_p")
    sup_cost = v.get("cost_ratio")
    sup_w = v.get("paired_wins")
    sup_l = v.get("paired_losses")
    sup_text = (
        "go=扩样门槛（非优越性声明）：go 仅表示点估计≥+10pp、"
        "CI 下界>−5pp、每成功成本≤1.5×，用于决定是否扩样；"
        f"superiority_claim="
        f"{str(sup_claim).lower() if sup_claim is not None else '--'}"
        " 是独立的严格优越性声明，要求 passed 配对差 95% CI 下界>0"
        f"（当前 {'--' if sup_ci_lo is None else format(sup_ci_lo, '.4f')}）、"
        f"exact McNemar p≤0.05（当前 "
        f"{'--' if sup_p is None else format(sup_p, '.4f')}）、"
        f"每成功成本比≤1.5×（当前 "
        f"{'--' if sup_cost is None else format(sup_cost, '.2f')}×）"
        + (f"；题级符号 {sup_w} 胜/{sup_l} 负"
           if sup_w is not None and sup_l is not None else "")
        + "。"
    )
    return ["", sup_text]
