"""人的验收 —— accept / reject 交付，不满意有正规打回路径。

现状问题（2026-12-22 产品审计）：交付包齐全、结果卡能看，但
**没有人的验收动作**——closed 后 intervene 被拒，不满意只能
新开 topic，旧交付与返工无血缘，系统也不知道这次交付到底
被接受了没有（校准/自进化拿不到人的结局信号）。

语义：
- ``accept <任务> [--note]``：记录验收收据（谁、何时、备注），
  写 topic 事件 + acceptance.jsonl 账本。幂等：重复 accept
  返回 already，不重复记账。
- ``reject <任务> --reason "..."``：记录打回收据，并经正常
  intake 立一个**链接原交付的返工任务**：目标包含原目标、
  打回原因、原交付位置，要求在原成果上修正而非从零重做。
  原任务保持 closed（交付证据不被改写——终态锁纪律），
  血缘记在双方账本：原任务记 rework_task，返工任务 goal
  与事件记 rework_of。重复 reject 同一原因幂等返回已有返工。

为什么不原地重开：COMPLETED Unit 的终态锁是交付证据的自保
支点（store.quad.reopen_many 只放行 FAILED），为验收打回
凿穿它会让所有已交付证据可被悄悄改写。链接返工保留证据、
保留血缘、走同一条 intake/预算/验证链，是产品与安全同向
的选择。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from agent_stack.apps.user_error import UserError, not_found
from agent_stack.store.topic import TopicStore

LEDGER = "acceptance.jsonl"


def _ledger_path(store: TopicStore, name: str) -> Path:
    return store.dir(name) / LEDGER


def _rows(store: TopicStore, name: str) -> list[dict]:
    path = _ledger_path(store, name)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（账本不存在=尚无收据，pending 是真实状态）
        return []
    out = []
    for ln in lines:
        if ln.strip():
            try:
                row = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过，其余收据照读；整账不因一行坏掉）
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def _append(store: TopicStore, name: str, row: dict) -> None:
    path = _ledger_path(store, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _require_closed(store: TopicStore, name: str):
    if not store.exists(name):
        raise not_found("任务", name,
                        list_cmd="python3 scripts/flow.py cockpit --all")
    topic = store.load(name)
    if topic.phase != "closed":
        raise UserError(
            code="invalid_state",
            what=f"任务 {name} 还没交付，不能验收",
            why=f"当前阶段 {topic.phase}；验收只对已完成交付开放",
            next_cmd=f"python3 scripts/flow.py watch {name}")
    return topic


def status(store: TopicStore, name: str) -> dict:
    """验收状态：accepted / rejected / pending + 收据清单。"""
    if not store.exists(name):
        raise not_found("任务", name,
                        list_cmd="python3 scripts/flow.py cockpit --all")
    rows = _rows(store, name)
    state = "pending"
    for row in rows:
        if row.get("action") == "accept":
            state = "accepted"
        elif row.get("action") == "reject":
            state = "rejected"
    return {"task": name, "acceptance": state, "receipts": rows}


def accept(store: TopicStore, name: str, *, note: str = "",
           who: str = "human") -> dict:
    topic = _require_closed(store, name)
    rows = _rows(store, name)
    if any(r.get("action") == "accept" for r in rows):
        return {"ok": True, "task": name, "action": "accept",
                "result": "already",
                "note": "已验收过，收据已在账本，不重复记账"}
    row = {"action": "accept", "who": who,
           "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "note": str(note or "")[:500], "goal": topic.goal[:200]}
    _append(store, name, row)
    store.append_event(name, {"event": "delivery.accepted", "who": who,
                              "note": row["note"]})
    return {"ok": True, "task": name, "action": "accept",
            "result": "accepted", "receipt": row}


def reject(store: TopicStore, name: str, *, reason: str,
           who: str = "human") -> dict:
    topic = _require_closed(store, name)
    reason = str(reason or "").strip()
    if not reason:
        raise UserError(
            code="usage", what="打回必须说明原因",
            why="没有原因的返工等于让系统猜哪里不满意",
            next_cmd=f'python3 scripts/flow.py reject {name} '
                     '--reason "<哪里不满意、要改成什么样>"')
    fingerprint = hashlib.sha256(
        (name + "\n" + reason).encode("utf-8")).hexdigest()[:12]
    rows = _rows(store, name)
    for row in rows:
        if (row.get("action") == "reject"
                and row.get("fingerprint") == fingerprint):
            return {"ok": True, "task": name, "action": "reject",
                    "result": "already",
                    "rework_task": row.get("rework_task", ""),
                    "note": "同一原因已打回过，返工任务已存在"}
    from agent_stack.flow import intake
    from agent_stack.flow import deliverables as DLV
    delivery_dir = str(DLV.delivery_dir(name))
    goal = (
        f"返工任务（原任务 {name} 的交付被打回）。\n"
        f"原目标：{topic.goal}\n"
        f"打回原因：{reason}\n"
        f"原交付位置：{delivery_dir}（先读 RESULT.md 与 files/，"
        "在原成果上修正，不要从零重做；修正后重新验证并说明"
        "与原交付的差异）")
    rework_name = f"{name}-rework-{fingerprint[:6]}"
    result = intake.submit(goal, origin="human", submitted_by=who,
                           channel="acceptance-reject",
                           name=rework_name, store=store)
    rework = result.topic.name
    row = {"action": "reject", "who": who,
           "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "reason": reason[:1000], "fingerprint": fingerprint,
           "rework_task": rework, "delivery_dir": delivery_dir}
    _append(store, name, row)
    store.append_event(name, {"event": "delivery.rejected", "who": who,
                              "reason": reason[:500],
                              "rework_task": rework})
    store.append_event(rework, {"event": "delivery.rework_of",
                                "original_task": name, "who": who,
                                "reason": reason[:500]})
    return {"ok": True, "task": name, "action": "reject",
            "result": "rejected", "rework_task": rework,
            "receipt": row,
            "next": f"python3 scripts/flow.py watch {rework}"}
