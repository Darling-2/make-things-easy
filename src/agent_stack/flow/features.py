"""feature ledger —— 长任务的"功能清单 + 通过状态"。

为什么需要它
------------
长任务最难的不是"写不出代码"，而是**跨会话失去真相**：新会话看到
目录里有文件、报告里写着"已完成"，就以为目标达成了；实际上某项功能
只做了一半。Anthropic 的长任务 harness 用一份 `feature_list.json`
解决这件事：初始化时把每条功能都标成 failing，编码 agent 每次只挑
一条做，做完并**真实验证**后才允许改成 passing。

本模块把这套口径落到 topic 上：
  · 计划被接受时，按 workstream 建账，全部 `failing`；
  · 工作流状态变化时，由控制面**从状态机事实**同步（不是模型自报）；
  · 执行者/检查者/终审都读到同一份账本；
  · 终审前，未完成且未明示取消的功能是 blocker。

与 `workstreams.json` 的分工：那是调度状态（pending/running/…），
这是**交付真相**（哪些可交付单元真的过了验证）。两者由同一份状态
推导，不各写一套；`sync()` 是唯一推导处。
"""

from __future__ import annotations

from pathlib import Path

from agent_stack.contracts import WorkstreamState
from agent_stack.store.topic import now

#: 账本行数上限：防止反复重规划把同一 topic 的账本撑爆。
MAX_FEATURES = 200


def _status_of(state: str) -> str:
    """工作流状态 → 功能状态。只有 succeeded 才算 passing。"""
    if state == WorkstreamState.SUCCEEDED.value:
        return "passing"
    if state == WorkstreamState.BLOCKED.value:
        return "blocked"
    if state in (WorkstreamState.STALLED.value,
                 WorkstreamState.CANCELLED.value):
        return "cancelled"
    return "failing"


def _row(ws) -> dict:
    return {
        "id": str(getattr(ws, "id", "") or ""),
        "part": str(getattr(ws, "part", "") or ""),
        "goal": str(getattr(ws, "goal", "") or "")[:500],
        "verify_commands": list(getattr(ws, "verify_commands", None) or []),
        "requirement_ids": list(getattr(ws, "requirement_ids", None) or []),
        "status": "failing",
        "evidence": "",
        "rounds": int(getattr(ws, "rounds", 0) or 0),
        "model": str(getattr(ws, "model", "") or ""),
        "updated_at": now(),
    }


def seed(workstreams, existing: dict | None = None) -> dict:
    """按当前计划建账；已有的同 id 行保留状态，新行全部 failing。

    为什么保留：重规划只应该改拆分，不应该把"已经验证通过的功能"
    退回 failing——那会让下一个 agent 重做已完成的工作。
    """
    old = {}
    for row in ((existing or {}).get("features") or []):
        if isinstance(row, dict) and row.get("id"):
            old[str(row["id"])] = row
    rows: list[dict] = []
    seen: set[str] = set()
    for ws in workstreams:
        row = _row(ws)
        fid = row["id"]
        if not fid or fid in seen:
            continue
        seen.add(fid)
        prev = old.get(fid)
        if prev:
            # 计划没变的部分保留已经通过的事实；但如果拆分的验收命令
            # 变了，旧通过不再成立——退回 failing，别拿旧证据冒充新产物。
            same_verify = (list(prev.get("verify_commands") or [])
                           == row["verify_commands"])
            if same_verify and prev.get("status") in (
                    "passing", "blocked", "cancelled"):
                row["status"] = str(prev["status"])
                row["evidence"] = str(prev.get("evidence") or "")
        rows.append(row)
    # 计划里已经移除的旧功能：不静默删除，标成 cancelled，让终审看见
    # "这一版不交付它"，而不是让它从账本里凭空消失。
    for fid, prev in old.items():
        if fid in seen:
            continue
        prev = dict(prev)
        prev["status"] = "cancelled"
        prev["evidence"] = "计划重排后移除（未交付）"
        prev["updated_at"] = now()
        rows.append(prev)
    return {"version": 1, "updated_at": now(), "features": rows[:MAX_FEATURES]}


def sync(store, topic: str, workstreams=None) -> dict:
    """从工作流状态机同步账本并落盘。返回最新账本。

    这是**唯一**的状态推导处：不做事件钩子，避免"某个 return 路径忘了
    更新"导致账本与状态机分叉。材料每次构建时同步一次，代价是读一个
    JSON；换来的是永远与事实一致。
    """
    wss = list(workstreams if workstreams is not None
               else store.load_workstreams(topic))
    old = store.load_feature_list(topic)
    ledger = seed(wss, old)
    by_id = {str(x.get("id")): x for x in ledger["features"]}
    changed: list[dict] = []
    st_flips: list[dict] = []
    for w in wss:
        row = by_id.get(str(getattr(w, "id", "") or ""))
        if row is None:
            continue
        status = _status_of(str(getattr(w, "state", "") or ""))
        evidence = str(getattr(w, "evidence", "") or "")[:600]
        if row.get("status") != status or row.get("evidence") != evidence:
            flipped = row.get("status") != status
            row["status"] = status
            row["evidence"] = evidence
            row["rounds"] = int(getattr(w, "rounds", 0) or 0)
            row["model"] = str(getattr(w, "model", "") or "")
            row["updated_at"] = now()
            changed.append({"id": row["id"], "status": status})
            if flipped:
                st_flips.append({"id": row["id"], "status": status})
    if changed:
        store.save_feature_list(topic, ledger)
    if st_flips:
        # 事件只报状态翻转：evidence 单独翻新（派发/被打回每轮改写）会把
        # 时间线刷成噪声（2026-11-20 实锤：SSO 63 条事件 22 条是 status
        # 不变的 evidence 抖动）。账本文件永远全量落盘，事件只挑信号。
        store.append_event(topic, {"event": "features.updated",
                                   "changed": st_flips[:20]})
    return ledger


def counts(ledger: dict) -> dict:
    out = {"passing": 0, "failing": 0, "blocked": 0, "cancelled": 0}
    for row in (ledger or {}).get("features") or []:
        status = str(row.get("status") or "failing")
        out[status] = out.get(status, 0) + 1
    return out


def summary_line(ledger: dict) -> str:
    c = counts(ledger)
    return (f"功能账本：passing {c['passing']} / failing {c['failing']} / "
            f"blocked {c['blocked']} / cancelled {c['cancelled']}")


def section(store, topic: str, *, limit: int = 20) -> str:
    """给检查者/终审看的功能账本节；全通过也返回（那是交付证据）。"""
    ledger = sync(store, topic)
    rows = ledger.get("features") or []
    if not rows:
        return ""
    lines = [f"# 功能账本（程序从工作流状态推导，不是模型自述）\n"
             f"{summary_line(ledger)}"]
    bad = [r for r in rows if str(r.get("status")) != "passing"]
    for r in bad[:limit]:
        reason = str(r.get("evidence") or "")[:200]
        lines.append(f"- [{r.get('status')}] {r.get('id')} "
                     f"{str(r.get('part') or '')[:60]}"
                     + (f" —— {reason}" if reason else ""))
    if len(bad) > limit:
        lines.append(f"- …还有 {len(bad) - limit} 项未通过")
    lines.append(
        "终审口径：`failing` = 未完成且没有明示取消，属于 blocker；"
        "`blocked`/`cancelled` 只能在报告逐条说明后按部分交付处理；"
        "`passing` 由 succeeded 状态推导（其前提是控制面验收已通过）。")
    return "\n".join(lines)


def executor_section(store, topic: str, current_id: str) -> str:
    """执行者开局看到的账本：自己那一项 + 全局未通过项（不含全部细节）。"""
    ledger = sync(store, topic)
    rows = ledger.get("features") or []
    if not rows:
        return ""
    mine = next((r for r in rows
                 if str(r.get("id")) == str(current_id)), None)
    lines = ["# 功能账本（这是跨会话的交付真相，先读再动手）",
             summary_line(ledger)]
    if mine:
        lines.append(
            f"- 你这一项：{mine.get('id')} [{mine.get('status')}] "
            f"{str(mine.get('part') or '')[:80]}")
    others = [r for r in rows
              if str(r.get("status")) != "passing"
              and str(r.get("id")) != str(current_id)]
    if others:
        lines.append("- 其他未通过项（不要替别人做，也不要假设它们已完成）："
                     + "、".join(f"{r.get('id')}({r.get('status')})"
                                 for r in others[:8]))
    lines.append("把这一项做完并用控制面验收命令证明通过；不要凭文件存在"
                 "就宣称完成，也不要改自己 write_set 之外的产物。")
    return "\n".join(lines)


def final_problems(ledger: dict) -> list[str]:
    """终审前的确定性检查：账本里不允许"未完成却像已完成"。

    `passing` 由 succeeded 状态推导——那一步的前提就是控制面验收通过，
    所以这里不再重复要求 evidence（历史 topic/测试夹具可能没写这一格）。
    真正的 blocker 只有 `failing`：既没完成，也没被明示取消。
    """
    probs: list[str] = []
    for row in (ledger or {}).get("features") or []:
        fid = str(row.get("id") or "?")
        status = str(row.get("status") or "failing")
        if status == "failing":
            probs.append(f"{fid}: 功能仍是 failing（未完成且没有明示取消）")
    return probs


def path_for(store, topic: str) -> Path:
    """账本路径（给需要直接读文件的调用方/测试用）。"""
    return store.dir(topic) / "feature-list.json"


__all__ = ["seed", "sync", "counts", "summary_line", "section",
           "executor_section", "final_problems", "path_for", "MAX_FEATURES"]
