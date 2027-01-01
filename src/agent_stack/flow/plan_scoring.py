"""多候选分解的确定性计划评分（纯函数，权重未校准）。

C4 此前单候选一次定生死，checker 只能否决不能比较。本模块给
候选打分供程序二选一：维度全部确定性——经济学 net（接地信号
融合后，自报压不过接地证据）、契约硬问题（非空直接淘汰）、
goal/requirement 未覆盖、写集重叠率、依赖关键路径、estimates
与信封余量、interface/acceptance 完整率。同输入同输出，同分
以决策 JSON 的 sha256 定序，保证可复现。

权重是写死的初值、**未校准**：没有预测 vs 实际的对账数据前，
分数只用于候选间比较，不用于绝对阈值放行。接线点（主线后续）：
``quad_runner._macro_planning`` 在 ``should_generate_second``
触发时生成第二候选（不同透镜 steer、只给首候选形状摘要防锚定），
两次调用都走计量缝结算，候选总成本封顶并记入 decision 账本；
Unit 终态时补预测 vs 实际一行喂 calibration 调权重。
"""
from __future__ import annotations

import hashlib
import json
import math

from agent_stack.core.workspace_paths import write_sets_overlap
from agent_stack.flow import plan_check as PC
from agent_stack.flow.quad_decomposition import TREE_SCHEMA, tree_problems
from agent_stack.flow.quad_delegation import assess, blend_signals

from agent_stack.flow.plan_weights import WEIGHTS

CLOSE_CALL_MARGIN = 0.05
UNCERTAIN_BAND = (-0.15, 0.25)


def candidate_hash(decision: dict) -> str:
    canonical = json.dumps(decision or {}, ensure_ascii=False,
                           sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _children(decision: dict) -> list[dict]:
    rows = (decision or {}).get("children")
    return [c for c in rows if isinstance(c, dict)] if isinstance(
        rows, list) else []


def _coverage_tasks(children: list[dict]) -> list[dict]:
    """把 child 契约适配成 plan_check 的 task 形状。

    goal_uncovered 只看 write_set；deliverable 点名文件时一并算
    覆盖（planner 常把产物写在 deliverable 而非 write_set）。
    """
    tasks = []
    for child in children:
        write_set = [str(p) for p in (child.get("write_set") or [])
                     if str(p).strip()]
        deliverable = str(child.get("deliverable") or "").strip()
        if deliverable and deliverable not in write_set:
            write_set.append(deliverable)
        tasks.append({
            "id": str(child.get("name") or ""),
            "goal": str(child.get("goal") or ""),
            "write_set": write_set,
            "verify_commands": [str(c) for c in
                                (child.get("verify_commands") or [])],
            "requirement_ids": child.get("requirement_ids") or [],
            "approval": child.get("approval") or "",
            "outreach": child.get("outreach") or {},
        })
    return tasks


def _overlap_rate(children: list[dict]) -> float:
    pairs = overlapping = 0
    for i, left in enumerate(children):
        for right in children[i + 1:]:
            pairs += 1
            try:
                if write_sets_overlap(left.get("write_set") or [],
                                      right.get("write_set") or []):
                    overlapping += 1
            except ValueError:
                overlapping += 1  # 非法写集按冲突计，不给免费分
    return overlapping / pairs if pairs else 0.0


def _critical_path(children: list[dict]) -> int:
    names = {str(c.get("name") or "") for c in children}
    deps = {str(c.get("name") or ""): [str(d) for d in
                                       (c.get("depends_on") or [])
                                       if str(d) in names]
            for c in children}
    memo: dict[str, int] = {}

    def depth(name: str, visiting: frozenset) -> int:
        if name in memo:
            return memo[name]
        if name in visiting:  # 环由 tree_problems 硬淘汰，这里防递归爆炸
            return 0
        value = 1 + max((depth(d, visiting | {name})
                         for d in deps.get(name, [])), default=0)
        memo[name] = value
        return value

    return max((depth(n, frozenset()) for n in names), default=0)


def _estimate_fit(children: list[dict], envelope_remaining) -> tuple:
    """estimates 合计 vs 信封余量；无估计/无信封时中性并标注。"""
    total = 0.0
    declared = 0
    for child in children:
        est = child.get("estimates") if isinstance(
            child.get("estimates"), dict) else {}
        try:
            tokens = float(est.get("tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0.0
        if tokens > 0:
            declared += 1
            total += tokens
    cap = None
    if isinstance(envelope_remaining, dict):
        raw = envelope_remaining.get("tokens")
        cap = float(raw) if isinstance(raw, (int, float)) \
            and not isinstance(raw, bool) else None
    elif isinstance(envelope_remaining, (int, float)) \
            and not isinstance(envelope_remaining, bool):
        cap = float(envelope_remaining)
    completeness = declared / len(children) if children else 0.0
    if cap is None or cap <= 0 or total <= 0:
        return 0.5 * completeness, total, completeness
    ratio = total / cap
    fit = 1.0 if ratio <= 1.0 else max(0.0, 1.0 - (ratio - 1.0))
    return fit * (0.5 + 0.5 * completeness), total, completeness


def _evidence_coverage(decision: dict, children: list) -> float:
    """证据覆盖率：有账本标注取 coverage，否则按显式 evidence_refs 引用率。"""
    ledger = decision.get("evidence_ledger")
    if isinstance(ledger, dict) and ledger.get("children"):
        return float(ledger.get("coverage") or 0.0)
    if children:
        return sum(1 for c in children if c.get("evidence_refs")) / len(children)
    return 0.0


def _interface_completeness(children: list) -> float:
    """每个子单元同时有 interface 与 acceptance 文本的比例。"""
    if not children:
        return 0.0
    return (
        sum(1 for c in children
            if str(c.get("interface") or "").strip()
            and str(c.get("acceptance") or "").strip())
        / len(children))


def score_candidate(decision: dict, grounded_signals: dict | None = None,
                    envelope_remaining=None, *, parent_goal: str = "",
                    requirements: list | None = None,
                    weights: dict | None = None) -> dict:
    """给一个 C4 候选打分。硬问题非空 → eligible=False、score=-inf。

    ``grounded_signals`` 为程序测得的接地信号（耦合图/契约完整度
    等），与 decision.signals 自报融合时接地占 0.7——自报乐观
    刷不了分。``envelope_remaining`` 为信封余量 tokens（数字或
    {tokens,...}）。返回含各维度明细，可直接落 phase4_candidates。
    """
    decision = decision if isinstance(decision, dict) else {}
    children = _children(decision)
    probe = dict(decision)
    if children:
        probe.setdefault("schema", TREE_SCHEMA)
        probe.setdefault("subdivide", True)
    hard = tree_problems(probe, parent_goal=parent_goal)
    if not children:
        hard = hard + ["候选无 children，不构成细分方案"]

    blended = blend_signals(decision.get("signals"), grounded_signals)
    econ = assess(blended)
    goal = parent_goal or str(decision.get("parent_goal")
                              or decision.get("goal") or "")
    tasks = _coverage_tasks(children)
    uncovered_goal = PC.goal_uncovered(goal, tasks) if goal else []
    reqs = requirements if requirements is not None \
        else decision.get("requirements")
    uncovered_req = PC.requirement_uncovered(reqs, tasks)
    coverage = 1.0
    if uncovered_goal or uncovered_req:
        coverage = 1.0 / (1.0 + len(uncovered_goal) + len(uncovered_req))
    overlap = _overlap_rate(children)
    path = _critical_path(children)
    fit, est_total, est_completeness = _estimate_fit(
        children, envelope_remaining)
    completeness = _interface_completeness(children)

    evidence_cov = _evidence_coverage(decision, children)
    dimensions = {
        "economics": max(0.0, min(1.0, (econ.net_value + 0.6) / 1.2)),
        "coverage": coverage,
        "write_disjoint": 1.0 - overlap,
        "critical_path": 1.0 / path if path else 0.0,
        "estimate_fit": fit,
        "contract_completeness": completeness,
        "evidence_coverage": max(0.0, min(1.0, evidence_cov)),
    }
    eligible = not hard
    active = dict(WEIGHTS)
    if isinstance(weights, dict):
        for key, value in weights.items():
            if key in active and isinstance(value, (int, float)) \
                    and not isinstance(value, bool) and value >= 0:
                active[key] = float(value)
    score = (sum(active[k] * dimensions[k] for k in active)
             if eligible else float("-inf"))
    return {
        "candidate_hash": candidate_hash(decision),
        "eligible": eligible,
        "score": round(score, 6) if eligible else score,
        "hard_problems": hard,
        "dimensions": {k: round(v, 6) for k, v in dimensions.items()},
        "weights_uncalibrated": dict(WEIGHTS),
        "weights_used": dict(active),
        "economics": {
            "net_value": econ.net_value,
            "shape": econ.shape,
            "max_children": econ.max_children,
            "blended_signals": blended,
        },
        "uncovered_goal": uncovered_goal,
        "uncovered_requirements": uncovered_req,
        "write_overlap_rate": round(overlap, 6),
        "critical_path_length": path,
        "estimates_tokens_total": est_total,
        "estimates_completeness": round(est_completeness, 6),
        "children_count": len(children),
    }


def should_generate_second(net_value, signals: dict | None = None,
                           children_count: int = 0,
                           rejected_once: bool = False) -> dict:
    """是否值得花钱生成第二候选（不常开，direct/solo 不触发）。

    触发：net 落不确定带 [-0.15, +0.25]；uncertainty 高（≥0.65）；
    children ≥3 且耦合中等（0.35..0.65）；首候选已被拒过一次。
    返回 {generate, reasons}，reasons 进 decision 账本供对账。
    """
    signals = signals if isinstance(signals, dict) else {}
    reasons: list[str] = []
    try:
        net = float(net_value)
    except (TypeError, ValueError):
        net = None
    if net is not None and math.isfinite(net) \
            and UNCERTAIN_BAND[0] <= net <= UNCERTAIN_BAND[1]:
        reasons.append(f"net_value {net} 落不确定带 {UNCERTAIN_BAND}")
    uncertainty = signals.get("uncertainty")
    if isinstance(uncertainty, (int, float)) \
            and not isinstance(uncertainty, bool) and uncertainty >= 0.65:
        reasons.append(f"uncertainty {uncertainty} 高，单候选路线风险大")
    coupling = signals.get("coupling")
    if children_count >= 3 and isinstance(coupling, (int, float)) \
            and not isinstance(coupling, bool) \
            and 0.35 <= coupling <= 0.65:
        reasons.append(
            f"children={children_count} 且 coupling {coupling} 中等，"
            "切法选择影响大")
    if rejected_once:
        reasons.append("首候选已被经济学/checker 拒过一次")
    return {"generate": bool(reasons), "reasons": reasons}


def pick_winner(scored: list[dict]) -> dict:
    """从 score_candidate 结果中选胜者；硬问题候选永不胜出。

    同分以 candidate_hash 定序（可复现）；分差 <0.05 标
    close_call，调用方应把两候选摘要都进 checker 材料。
    """
    eligible = [s for s in (scored or [])
                 if isinstance(s, dict) and s.get("eligible")]
    eligible.sort(key=lambda s: (-float(s.get("score") or 0.0),
                                 str(s.get("candidate_hash") or "")))
    if not eligible:
        return {"winner": None, "runner_up": None, "margin": None,
                "close_call": False, "eligible_count": 0}
    winner = eligible[0]
    runner = eligible[1] if len(eligible) > 1 else None
    margin = (round(float(winner["score"]) - float(runner["score"]), 6)
              if runner else None)
    return {
        "winner": winner,
        "runner_up": runner,
        "margin": margin,
        "close_call": bool(runner and margin < CLOSE_CALL_MARGIN),
        "eligible_count": len(eligible),
    }


def _finite_number(v):
    """仅接受有限数值（排除 bool/NaN/inf），其余返回 None。"""
    return float(v) if isinstance(v, (int, float)) \
        and not isinstance(v, bool) and math.isfinite(float(v)) else None


def _select_winner_runner(cands: list, winner_hash: str):
    """按 winner_hash 找胜者；runner 取第一个非胜者。"""
    winner = next((c["score"] for c in cands
                   if str(c["score"].get("candidate_hash") or "")
                   == winner_hash), None)
    runner = next((c["score"] for c in cands
                   if c["score"] is not winner), None)
    return winner, runner


def _regret_flags(*, failed: bool, runner_eligible: bool,
                  w_score, r_score, margin, w_cov, r_cov):
    """返回 (落选真优, 分差近口, 证据覆盖优势) 三个判定。"""
    regret = bool(
        failed and runner_eligible and w_score is not None
        and r_score > w_score)
    close_call = bool(
        failed and runner_eligible and margin is not None
        and margin < CLOSE_CALL_MARGIN)
    evidence_advantage = bool(
        r_cov is not None and w_cov is not None and r_cov > w_cov)
    return regret, close_call, evidence_advantage


def candidate_regret(record, outcome: str) -> dict:
    """落选候选事后价值：选中失败时落选是否本应更优（纯函数）。

    record 为 phase4_candidates.json 内容。regret 为字面口径
    （落选 eligible 且 score 高于胜者——checker 推翻/改选时才
    可能）；regret_close_call 为失败且分差在 close-call 带内
    （选择本身不确定）；runner_evidence_advantage 为落选证据
    覆盖高于胜者。三者分开记，不混成一个含糊信号。无候选
    记录/未生成返回全 None，不编造。
    """
    empty = {"candidate_margin": None, "winner_score": None,
             "runner_up_score": None, "candidate_regret": None,
             "regret_close_call": None,
             "runner_evidence_coverage": None,
             "runner_evidence_advantage": None}
    if not isinstance(record, dict) or not record.get("generated"):
        return empty
    cands = [c for c in (record.get("candidates") or [])
             if isinstance(c, dict) and isinstance(c.get("score"), dict)]
    if len(cands) < 2:
        return empty
    winner_hash = str(record.get("winner_hash") or "")
    winner, runner = _select_winner_runner(cands, winner_hash)
    if winner is None or runner is None:
        return empty
    w_score, r_score = _finite_number(winner.get("score")), \
        _finite_number(runner.get("score"))
    w_cov = _finite_number((winner.get("dimensions") or {}).get(
        "evidence_coverage"))
    r_cov = _finite_number((runner.get("dimensions") or {}).get(
        "evidence_coverage"))
    failed = str(outcome or "") == "failed"
    runner_eligible = bool(runner.get("eligible")) and r_score is not None
    margin = _finite_number(record.get("margin"))
    if margin is None and w_score is not None and r_score is not None:
        margin = round(abs(w_score - r_score), 6)
    regret, close_call, evidence_advantage = _regret_flags(
        failed=failed, runner_eligible=runner_eligible,
        w_score=w_score, r_score=r_score, margin=margin,
        w_cov=w_cov, r_cov=r_cov)
    return {
        "candidate_margin": margin,
        "winner_score": w_score,
        "runner_up_score": r_score if runner_eligible else None,
        "candidate_regret": regret,
        "regret_close_call": close_call,
        "runner_evidence_coverage": r_cov,
        "runner_evidence_advantage": evidence_advantage,
    }


__all__ = ["WEIGHTS", "CLOSE_CALL_MARGIN", "UNCERTAIN_BAND",
           "candidate_hash", "score_candidate",
           "should_generate_second", "pick_winner", "candidate_regret"]
