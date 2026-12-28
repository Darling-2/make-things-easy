"""进展账本与停滞检测（借鉴 Magentic-One 的 Task/Progress 双账本）。

Magentic-One 的 lead 用 progress ledger 判断是否停滞并触发重规划；
这里做确定性版本：从 attempt 行与事件指纹推导停滞信号，
只给建议动作（continue/replan/escalate），不直接改状态。
"""
from __future__ import annotations

from collections import Counter


def assess(rows: list[dict], *, window: int = 8) -> dict:
    """rows: attempt ledger 行（旧→新）。返回停滞评估。"""
    recent = [r for r in (rows or []) if isinstance(r, dict)][-max(1, window):]
    if not recent:
        return {"action": "continue", "stall": False, "reasons": ["no_data"],
                "n": 0, "success_rate": None}
    outcomes = [str(r.get("outcome") or "") for r in recent]
    successes = sum(1 for o in outcomes if o in {"pass", "success", "accepted"})
    # 只看「最近一次成功之后」仍活跃的失败：历史里同关三次失败后来已通过
    # 不应继续被当成停滞；pass 行本身也不携带缺陷指纹。
    last_ok = None
    for i, outcome in enumerate(outcomes):
        if outcome in {"pass", "success", "accepted"}:
            last_ok = i
    active_rows = recent[(last_ok + 1):] if last_ok is not None else recent
    fingerprints = []
    for row, outcome in zip(active_rows, outcomes[(last_ok + 1):] if last_ok is not None else outcomes):
        if outcome in {"pass", "success", "accepted"}:
            continue
        fp = str(row.get("defect_fingerprint") or row.get("fingerprint") or "")
        if fp:
            fingerprints.append(fp)
    repeated = [fp for fp, c in Counter(fingerprints).items() if c >= 3]
    tokens = sum(int(r.get("tokens") or 0) for r in recent)
    reasons: list[str] = []
    if repeated:
        reasons.append("repeated_defect>=3")
    if len(recent) >= 4 and successes == 0:
        reasons.append("no_success_in_window")
    if tokens > 0 and successes == 0 and len(recent) >= 4:
        reasons.append("budget_burn_without_success")
    stall = bool(reasons)
    action = "continue"
    if "repeated_defect>=3" in reasons and "no_success_in_window" in reasons:
        action = "escalate"
    elif stall:
        action = "replan"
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
