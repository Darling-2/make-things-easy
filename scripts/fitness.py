#!/usr/bin/env python3
"""fitness.py — 给每次尝试打分，并回答"哪一次做得最好"。

为什么需要它
------------
2026-11-01 之前，`life/archive` 里只有 `verdict: pass/reject` 和
`integrated: true/false`。这能回答"这次成没成"，但回答不了三个更要紧的问题：

1. **系统在变好吗？** 十次 pass 里，是"越改越顺"还是"越改越勉强"？
2. **同类问题上次是怎么解决的？** `recall_similar()` 只按词面相似度找，
   找到的可能是"同样失败"的那次。
3. **候选该先做哪个？** 现在只看严重度和冷却，不看"这类事历史上成功率高不高"。

参考 SICA（self_improving_coding_agent）与 DGM 的做法：给每个版本/尝试一个
**可比较的分数**，档案才有排序，选择才有依据。区别是它们用 benchmark 分数，
这里没有 benchmark，所以用"审计置信度 + 是否真的落地 + 返工轮数"折算。

分数口径（0..1）
----------------
    pass            0.5   基础分（真的通过了跨家族盲审）
    + confidence*0.3      审计者的把握（0.99 比 0.6 可信）
    + integrated*0.2      真的落进仓库了（不是"通过了但没合"）
    - (rounds-1)*0.1      返工越多越不优雅（下限 0）

manual / infra / error 一律 0.0，且**不进排名**——它们不是"做得差"，
是"这件事不该由系统做"或"根本没跑成"。把 502 算成低分，会让统计变成噪声。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
LIFE = Path(HOME / "life")
ARCHIVE = LIFE / "archive"
FITNESS = LIFE / "fitness.jsonl"

ZERO_VERDICTS = frozenset({"manual", "infra", "error", "", "none"})


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def score_of(verdict: str, integrated: bool = False,
             confidence: float | None = None, rounds: int = 1,
             kind: str = "") -> float:
    """一次尝试的分数。纯函数，方便单测。"""
    v = str(verdict or "").strip().lower()
    if v in ZERO_VERDICTS or v != "pass":
        return 0.0
    try:
        conf = float(confidence) if confidence is not None else 0.7
    except (TypeError, ValueError):
        conf = 0.7
    s = 0.5 + 0.3 * _clamp(conf) + (0.2 if integrated else 0.0)
    s -= 0.1 * max(0, int(rounds or 1) - 1)
    return round(_clamp(s), 3)


def record(aid: str, problem: str, kind: str, score: float,
           verdict: str = "", integrated: bool = False,
           rounds: int = 1, path: Path | None = None) -> None:
    """追加一条分数。失败不抛（统计不该影响主流程）。

    `path` 让调用方指定落盘位置：测试会把 `life.LIFE` 指到临时目录，
    如果这里写死全局路径，测试产生的假记录会混进真实成绩单
    （实测 2026-11-01 19:04：测试写了一条 `attempt=a1, problem=p` 的 0.71 分）。
    """
    target = Path(path) if path else FITNESS
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "attempt": aid,
            "kind": kind or "",
            "problem": str(problem or "")[:200],
            "score": float(score),
            "verdict": verdict or "",
            "integrated": bool(integrated),
            "rounds": int(rounds or 1),
        }
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（统计失败不影响落地）
        pass


def load(days: int = 60) -> list[dict]:
    """读最近 N 天的记录（坏行跳过）。"""
    if not FITNESS.exists():
        return []
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out: list[dict] = []
    try:
        for line in FITNESS.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（适应度台账坏行不进近期样本，只少这一条打分的可见性）
                continue
            if str(d.get("at") or "")[:10] >= cutoff:
                out.append(d)
    except OSError:
        return []
    return out


# ── 相似度：给"同类问题"用，不追求精确 ──────────────────────────
def _grams(text: str, n: int = 2) -> set[str]:
    """中文按 n 字切片，英文按词。够用即可——这里只做粗排。"""
    t = re.sub(r"[\s，。、；：！？（）()【】\[\]\"'`]+", " ", str(text or "").lower())
    out: set[str] = set()
    for chunk in t.split():
        if re.search(r"[\u4e00-\u9fff]", chunk):
            out.update(chunk[i:i + n] for i in range(max(1, len(chunk) - n + 1)))
        elif len(chunk) > 1:
            out.add(chunk)
    return out


def similarity(a: str, b: str) -> float:
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def best_for(problem: str, k: int = 2, floor: float = 0.35) -> list[dict]:
    """历史上和这个问题最像、且分数最高的几次尝试。"""
    rows = [r for r in load() if float(r.get("score") or 0) > 0]
    scored = []
    for r in rows:
        sim = similarity(problem, r.get("problem") or "")
        if sim >= floor:
            scored.append((sim * 0.5 + float(r["score"]) * 0.5, sim, r))
    scored.sort(key=lambda x: -x[0])
    return [r for _mix, _sim, r in scored[:k]]


def best_context(problem: str, k: int = 2) -> str:
    """拼成给 propose() 看的一段话。空字符串 = 没有可参考的。"""
    hits = best_for(problem, k=k)
    if not hits:
        return ""
    lines = ["过去做过的最像的几次（分数越高说明审计越认可、越可能真的落地）："]
    for h in hits:
        lines.append(
            f"- [{h.get('score'):.2f}] {str(h.get('problem'))[:90]}"
            f"（{h.get('verdict')}，落地={'是' if h.get('integrated') else '否'}，"
            f"返工 {h.get('rounds')} 轮）")
    lines.append("**先看它们是怎么做的、当时被判了什么缺陷，不要从零重想。**")
    return "\n".join(lines) + "\n"


def kind_stats(days: int = 30) -> dict[str, dict]:
    """按 kind 统计：次数、平均分、最近一次分数。给 idle 排序用。"""
    out: dict[str, dict] = {}
    for r in load(days):
        k = str(r.get("kind") or "")
        if not k:
            continue
        s = out.setdefault(k, {"n": 0, "sum": 0.0, "last": 0.0})
        s["n"] += 1
        s["sum"] += float(r.get("score") or 0)
        s["last"] = float(r.get("score") or 0)
    for s in out.values():
        s["avg"] = round(s["sum"] / s["n"], 3) if s["n"] else 0.0
    return out


def trend(n: int = 10) -> list[float]:
    """最近 n 次（含 0 分）的分数序列，给 status 显示趋势。"""
    return [float(r.get("score") or 0) for r in load()[-n:]]


def summary() -> str:
    """一行摘要。

    **不能只报平均分。** 实测 2026-11-02：最近 10 次全是失败，摘要写的是
    「最近 8 次平均 0.00 ↓（最好 0.00 / 最差 0.00）」——三个数字全是 0，
    读的人无法判断"是系统坏了，还是这一段运气差"。一个恒为 0 的指标
    等于没有指标。现在同时给出**成功次数**和 30 天基数，一眼能看出
    "是最近这波都没成，还是整体一直不成"。
    """
    t = trend(10)
    if not t:
        return "还没有评分记录"
    avg = sum(t) / len(t)
    ok = sum(1 for x in t if x > 0)
    rows = load()
    ok_all = sum(1 for r in rows if float(r.get("score") or 0) > 0)
    arrow = "↑" if len(t) >= 2 and t[-1] > t[0] else ("↓" if len(t) >= 2 else "·")
    base = f"；30 天 {ok_all}/{len(rows)}" if rows else ""
    return (f"最近 {len(t)} 次平均 {avg:.2f} {arrow}"
            f"（成功 {ok}/{len(t)}{base}）")


def main() -> int:
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "show":
        print(summary())
        for r in load()[-10:]:
            print(f"  [{r.get('score'):.2f}] {r.get('at')} "
                  f"{str(r.get('problem'))[:60]}")
    elif cmd == "stats":
        for k, s in sorted(kind_stats().items(), key=lambda x: -x[1]["avg"]):
            print(f"  {k:<12} n={s['n']:<3} avg={s['avg']:.2f} last={s['last']:.2f}")
    elif cmd == "best" and len(sys.argv) > 2:
        print(best_context(" ".join(sys.argv[2:])) or "（没有相似的过往尝试）")
    else:
        print("用法：fitness.py [show|stats|best <问题描述>]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
