"""结构化决策请求 —— 人工 ask 入口（形状在 flow.human_decision）。

schema 与校验的单一事实源在 ``flow/human_decision.py``：
系统写者（discovery/quad_governance/decision_gate 镜像等）
在 flow 层，不能 import apps，形状必须下沉。本模块只留
人工入口：``decision_row`` 构造整行、``ask`` 落账。

落账纪律（批3 加固）：走 JsonState.update_lines 的 flock
读改写事务——此前直接 open append，与 human_actions 的
整表重写并发时会被 replace 覆盖、静默丢待办；行带
first_seen（等待时长有据）；topic 给定时校验存在，
不存在直接 UserError，不给不存在的任务挂待决。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from agent_stack.apps.user_error import UserError
from agent_stack.flow.human_decision import build_decision, validate_decision

__all__ = ["validate_decision", "decision_row", "ask"]


def decision_row(*, question: str, options: list[dict],
                 default_if_no_decision: str, topic: str = "",
                 problem: str = "", deadline: str | None = None,
                 who: str = "system") -> dict:
    """构造一条结构化 needs-human 行；不合法直接抛，不落坏账。"""
    try:
        decision = build_decision(
            question=question, options=options,
            default_if_no_decision=default_if_no_decision,
            deadline=deadline)
    except ValueError as exc:
        raise UserError(
            code="usage", what="决策请求不完整，未写入",
            why=str(exc),
            next_cmd='python3 scripts/flow.py ask <任务> '
                     '--question "<请决定的问题>" '
                     '--option "<选项>:<后果>"') from exc
    sig = hashlib.sha256(json.dumps(
        {"topic": topic, "question": decision["question"]},
        ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "sig": sig, "topic": topic, "kind": "decision",
        "problem": str(problem or decision["question"])[:500],
        "needs": decision["question"][:500],
        "by": who, "at": at, "first_seen": at,
        "decision": decision,
    }


def ask(life: Path, *, store=None, **kwargs) -> dict:
    """把结构化决策请求写入 needs-human 账本（同 sig 幂等）。

    topic 非空时校验任务存在（store 可注入供测试）；不存在
    抛 UserError not_found，不落账。
    """
    row = decision_row(**kwargs)
    topic = str(row.get("topic") or "").strip()
    if topic:
        if store is None:
            from agent_stack.store.topic import TopicStore
            store = TopicStore()
        if not store.exists(topic):
            raise UserError(
                code="not_found", what=f"任务 {topic} 不存在",
                why="决策请求挂在不存在的任务上，人点了也无处生效",
                next_cmd="python3 scripts/flow.py cockpit")
    from agent_stack.ports import state as PSTATE
    life = Path(life)
    life.mkdir(parents=True, exist_ok=True)
    outcome = {"result": "asked"}

    def mut(rows):
        if any(isinstance(r, dict) and r.get("sig") == row["sig"]
               and not r.get("resolved") for r in rows):
            outcome["result"] = "already"
            return None  # 不写：同问题已在队列，不重复刷屏
        return [*rows, row]

    PSTATE.JsonState(life).update_lines("needs-human.jsonl", mut)
    if outcome["result"] == "already":
        return {"ok": True, "result": "already", "sig": row["sig"],
                "note": "同一决策请求已在待决定队列，不重复刷屏"}
    return {"ok": True, "result": "asked", "sig": row["sig"],
            "question": row["decision"]["question"]}
