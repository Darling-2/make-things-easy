"""进展账本与停滞检测（借鉴 Magentic-One 的 Task/Progress 双账本）。

Magentic-One 的 lead 用 progress ledger 判断是否停滞并触发重规划；
这里做确定性版本：从 attempt 行与事件指纹推导停滞信号，
只给建议动作（continue/replan/escalate），不直接改状态。
"""
from __future__ import annotations

from collections import Counter


_SUCCESS_OUTCOMES = {"pass", "success", "accepted"}


def _recent_rows(rows: list[dict], window: int) -> list[dict]:
    """只保留 dict 行并取最近 window 条（window 至少为 1）。"""
    return [r for r in (rows or []) if isinstance(r, dict)][-max(1, window):]


def _last_success_index(outcomes: list[str]):
    """最后一次成功 outcome 的下标；没有成功返回 None。"""
    last_ok = None
    for i, outcome in enumerate(outcomes):
        if outcome in _SUCCESS_OUTCOMES:
            last_ok = i
    return last_ok


def _active_fingerprints(recent: list[dict], outcomes: list[str],
                         last_ok) -> list[str]:
    """最后一次成功之后仍失败的行的缺陷指纹（成功行跳过）。"""
    if last_ok is not None:
        active_rows = recent[(last_ok + 1):]
        active_outcomes = outcomes[(last_ok + 1):]
    else:
        active_rows = recent
        active_outcomes = outcomes
    fingerprints = []
    for row, outcome in zip(active_rows, active_outcomes):
        if outcome in _SUCCESS_OUTCOMES:
            continue
        fp = str(row.get("defect_fingerprint") or row.get("fingerprint") or "")
        if fp:
            fingerprints.append(fp)
    return fingerprints


def _build_stall_reasons(*, repeated: list[str], n: int, successes: int,
                         tokens: int) -> list[str]:
    reasons: list[str] = []
    if repeated:
        reasons.append("repeated_defect>=3")
    if n >= 4 and successes == 0:
        reasons.append("no_success_in_window")
    if tokens > 0 and successes == 0 and n >= 4:
        reasons.append("budget_burn_without_success")
    return reasons


def _decide_action(reasons: list[str], stall: bool) -> str:
    if "repeated_defect>=3" in reasons and "no_success_in_window" in reasons:
        return "escalate"
    if stall:
        return "replan"
    return "continue"


def assess(rows: list[dict], *, window: int = 8) -> dict:
    """rows: attempt ledger 行（旧→新）。返回停滞评估。"""
    recent = _recent_rows(rows, window)
    if not recent:
        return {"action": "continue", "stall": False, "reasons": ["no_data"],
                "n": 0, "success_rate": None}
    outcomes = [str(r.get("outcome") or "") for r in recent]
    successes = sum(1 for o in outcomes if o in _SUCCESS_OUTCOMES)
    # 只看「最近一次成功之后」仍活跃的失败：历史里同关三次失败后来已通过
    # 不应继续被当成停滞；pass 行本身也不携带缺陷指纹。
    last_ok = _last_success_index(outcomes)
    fingerprints = _active_fingerprints(recent, outcomes, last_ok)
    repeated = [fp for fp, c in Counter(fingerprints).items() if c >= 3]
    tokens = sum(int(r.get("tokens") or 0) for r in recent)
    reasons = _build_stall_reasons(
        repeated=repeated, n=len(recent), successes=successes,
        tokens=tokens)
    stall = bool(reasons)
    action = _decide_action(reasons, stall)
    return {"action": action, "stall": stall, "reasons": reasons,
            "n": len(recent),
            "success_rate": round(successes / len(recent), 3),
            "tokens": tokens, "repeated_fingerprints": repeated[:4]}


def novelty(problem: str, existing: list[str], *, threshold: float = 0.72) -> dict:
    """提议新颖性检查（借鉴 AI Scientist 的 novelty check，本地确定性版）。

    与已有提议做 token Jaccard 相似度；过高视为重复提议。
    中文按单字切分，英文按词切分，避免引入分词依赖。
    """
    def toks(text: str) -> set[str]:
        text = str(text or "").lower()
        out: set[str] = set()
        word = ""
        for ch in text:
            if ch.isascii() and (ch.isalnum() or ch == "_"):
                word += ch
            else:
                if word:
                    out.add(word)
                    word = ""
                if ch.strip() and not ch.isascii():
                    out.add(ch)
        if word:
            out.add(word)
        return out

    mine = toks(problem)
    if not mine:
        return {"novel": False, "max_similarity": 1.0, "reason": "empty"}
    best = 0.0
    for other in existing or []:
        theirs = toks(other)
        if not theirs:
            continue
        sim = len(mine & theirs) / len(mine | theirs)
        best = max(best, sim)
    return {"novel": best < threshold, "max_similarity": round(best, 3),
            "reason": "duplicate" if best >= threshold else "ok"}
