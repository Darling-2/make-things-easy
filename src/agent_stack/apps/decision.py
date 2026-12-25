"""结构化决策请求 —— needs-human 从自由文本升级为决策 schema。

现状问题（2026-12-22 产品审计）：needs-human 条目是自由文本
problem/reason/needs，人看到的是「有问题」而不是「请决定」：
没有明确问题、没有选项与后果、没有不决定的默认结果、没有
截止。驾驶舱只能事后翻译，翻译质量取决于原文怎么写。

schema（行内 ``decision`` 字段，旧行无此字段照常兼容）::

    decision: {
      question: str,                 # 请人决定的那一句话
      options: [{label, effect}],    # 每个选项选了会发生什么
      default_if_no_decision: str,   # 不决定时系统保持什么状态
      deadline: str | null,          # 未知写 null，不编
    }

写者纪律：``decision_row`` 是唯一推荐构造入口——question 与
至少一个带 effect 的 option 必填，缺失构造即抛（与 UserError
next_cmd 同纪律）。``ask`` 把结构化行写进 needs-human 账本，
sig 由内容确定性生成，重复 ask 同一问题幂等不重复刷屏。
驾驶舱投影优先用结构化字段，旧自由文本行走翻译兜底。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from agent_stack.apps.user_error import UserError


def validate_decision(decision: object) -> list[str]:
    """返回违规清单（空=合法）。读者宽容、写者从严。"""
    if not isinstance(decision, dict):
        return ["decision 不是对象"]
    problems = []
    if not str(decision.get("question") or "").strip():
        problems.append("decision.question 为空")
    options = decision.get("options")
    if not isinstance(options, list) or not options:
        problems.append("decision.options 为空")
    else:
        for i, opt in enumerate(options):
            if not isinstance(opt, dict) \
                    or not str(opt.get("label") or "").strip() \
                    or not str(opt.get("effect") or "").strip():
                problems.append(f"decision.options[{i}] 缺 label/effect")
    if not str(decision.get("default_if_no_decision") or "").strip():
        problems.append("decision.default_if_no_decision 为空")
    return problems


def decision_row(*, question: str, options: list[dict],
                 default_if_no_decision: str, topic: str = "",
                 problem: str = "", deadline: str | None = None,
                 who: str = "system") -> dict:
    """构造一条结构化 needs-human 行；不合法直接抛，不落坏账。"""
    decision = {
        "question": str(question or "").strip(),
        "options": [{"label": str(o.get("label") or "").strip(),
                     "effect": str(o.get("effect") or "").strip()}
                    for o in options or []],
        "default_if_no_decision": str(default_if_no_decision or "").strip(),
        "deadline": deadline,
    }
    problems = validate_decision(decision)
    if problems:
        raise UserError(
            code="usage", what="决策请求不完整，未写入",
            why="; ".join(problems),
            next_cmd='python3 scripts/flow.py ask <任务> '
                     '--question "<请决定的问题>" '
                     '--option "<选项>:<后果>"')
    sig = hashlib.sha256(json.dumps(
        {"topic": topic, "question": decision["question"]},
        ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {
        "sig": sig, "topic": topic, "kind": "decision",
        "problem": str(problem or decision["question"])[:500],
        "needs": decision["question"][:500],
        "by": who, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "decision": decision,
    }


def ask(life: Path, **kwargs) -> dict:
    """把结构化决策请求写入 needs-human 账本（同 sig 幂等）。"""
    row = decision_row(**kwargs)
    life = Path(life)
    life.mkdir(parents=True, exist_ok=True)
    path = life / "needs-human.jsonl"
    existing = []
    try:
        existing = [json.loads(ln) for ln in
                    path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()]
    except (OSError, ValueError):  # noqa: swallow（账本不存在/坏行时按空账处理，ask 仍可写）
        existing = []
    if any(isinstance(r, dict) and r.get("sig") == row["sig"]
           and not r.get("resolved") for r in existing):
        return {"ok": True, "result": "already", "sig": row["sig"],
                "note": "同一决策请求已在待决定队列，不重复刷屏"}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"ok": True, "result": "asked", "sig": row["sig"],
            "question": row["decision"]["question"]}
