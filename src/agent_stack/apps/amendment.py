"""任务书修订（amendment）——改目标/加约束的显式版本账本。

现状问题（2026-12-22 产品审计）：中途改目标没有正规路径。
改 topic.goal 只改声明不改 brief/计划；steer 只是软提示注入
后续 prompt，已完成阶段不回退、验收标准不变。人的新要求
于是无版本、无账本、终审无从对照。

语义（v1）：
- ``amend <任务> --goal "..."`` 或 ``--constraint "..."``：
  在 amendments.jsonl 追加一条版本化修订（version 递增、
  修订前后 brief 哈希、谁/何时/原因），用修订后的有效目标
  确定性重建 brief.json/BRIEF.md（validate fail-closed，
  不合法不落盘），并以 pause --instruction 等价机制暂停
  任务——恢复时按新任务书重规划（epoch+1），受影响计划
  显式失效而不是悄悄漂移。
- 原始 topic.goal 永不改写：有效目标 = 原始目标 + 全部修订，
  账本可回放，终审对照最新版 brief。
- 已交付（closed）任务拒绝修订，指向 reject 返工路径；
  已暂停任务只记账不重复暂停。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from agent_stack.apps.user_error import UserError, not_found
from agent_stack.store.topic import TopicStore

LEDGER = "amendments.jsonl"


def _path(store: TopicStore, name: str) -> Path:
    return store.dir(name) / LEDGER


def amendments(store: TopicStore, name: str) -> list[dict]:
    try:
        lines = _path(store, name).read_text(
            encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（无账本=从未修订，版本 0 是真实状态）
        return []
    out = []
    for ln in lines:
        if ln.strip():
            try:
                row = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过，其余修订照读）
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def effective_goal(store: TopicStore, name: str) -> str:
    topic = store.load(name)
    goal = topic.goal
    for row in amendments(store, name):
        if row.get("kind") == "goal" and row.get("text"):
            goal = str(row["text"])
        elif row.get("kind") == "constraint" and row.get("text"):
            goal += f"\n硬约束（修订 v{row.get('version')}）：{row['text']}"
    return goal


def _brief_hash(store: TopicStore, name: str) -> str:
    path = store.dir(name) / "brief.json"
    try:
        data = path.read_bytes()
    except OSError:  # noqa: swallow（无 brief 时哈希为空串，修订会新建）
        return ""
    return hashlib.sha256(data).hexdigest()[:16]


def amend(store: TopicStore, name: str, *, goal: str = "",
          constraint: str = "", reason: str = "",
          who: str = "human") -> dict:
    if not store.exists(name):
        raise not_found("任务", name,
                        list_cmd="python3 scripts/flow.py cockpit --all")
    goal, constraint = str(goal or "").strip(), str(constraint or "").strip()
    if bool(goal) == bool(constraint):
        raise UserError(
            code="usage", what="修订必须二选一：--goal 或 --constraint",
            why="一次修订只改一件事，账本才可回放",
            next_cmd=f'python3 scripts/flow.py amend {name} '
                     '--constraint "<新硬约束>"')
    topic = store.load(name)
    if topic.phase == "closed":
        raise UserError(
            code="invalid_state", what=f"任务 {name} 已交付，不能修订",
            why="交付证据不改写；不满意走打回返工",
            next_cmd=f'python3 scripts/flow.py reject {name} '
                     '--reason "<哪里不满意>"')
    kind, text = ("goal", goal) if goal else ("constraint", constraint)
    rows = amendments(store, name)
    version = len(rows) + 1
    prev_hash = _brief_hash(store, name)

    # 先算修订后的有效目标并重建 brief（fail-closed，不合法不落盘）
    new_goal = text if kind == "goal" else (
        effective_goal(store, name)
        + f"\n硬约束（修订 v{version}）：{text}")
    from agent_stack.contracts.brief import (
        brief_to_markdown, build_brief, validate_brief)
    brief = build_brief(new_goal, delivery=dict(topic.delivery or {}))
    problems = validate_brief(brief)
    if problems:
        raise UserError(
            code="invalid_state", what="修订后的任务书不合法，未落盘",
            why="; ".join(problems[:4]),
            next_cmd=f"python3 scripts/flow.py brief {name}")
    from agent_stack.store.jsonio import atomic_json, atomic_text
    target = store.dir(name)
    atomic_json(target / "brief.json", brief, indent=2, sort_keys=True,
                trailing_newline=True)
    atomic_text(target / "BRIEF.md", brief_to_markdown(brief))

    row = {"version": version, "kind": kind, "text": text[:2000],
           "reason": str(reason or "")[:500], "who": who,
           "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "prev_brief_hash": prev_hash,
           "new_brief_hash": _brief_hash(store, name)}
    with open(_path(store, name), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    store.append_event(name, {"event": "brief.amended",
                              "version": version, "kind": kind,
                              "who": who})

    paused = False
    note = "任务书已修订为 v%d" % version
    from agent_stack.apps import cockpit as CK
    view = CK.task_snapshot(store, name)
    if view["state"]["code"] in ("running", "queued", "blocked"):
        CK.pause_task(
            store, name, who=who,
            instruction=(f"任务书已修订 v{version}（{kind}）：{text}。"
                         "按新任务书重规划，受影响的已完成部分重新评估。"))
        paused = True
        note += "，任务已暂停，恢复时按新任务书重规划"
    return {"ok": True, "task": name, "version": version,
            "kind": kind, "paused": paused, "note": note,
            "next": f"python3 scripts/flow.py resume {name}"
                    if paused else f"python3 scripts/flow.py cockpit {name}"}
