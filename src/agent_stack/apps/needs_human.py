"""待人工清单读取（console 与 diagnostics 共用，避免 import 环）。"""
from __future__ import annotations

import json
import time
from collections import deque

from agent_stack.runtime.paths import life_dir
from agent_stack.store.topic import TopicStore


def _needs_human_skip(d, nowkey: str) -> bool:
    """非对象行/已解决/snooze 未到的行不进清单。"""
    if not isinstance(d, dict):
        return True  # 非对象行不是待办，不能让它拖垮第一屏
    if d.get("resolved"):
        return True
    until = str(d.get("snooze_until") or "")
    if until and until > nowkey:
        return True
    return False


def _clip_str_list(values, limit: int, width: int) -> list[str]:
    """字符串列表投影：去空白项、截断、限量。"""
    return [str(x)[:width] for x in (values or []) if str(x).strip()][:limit]


def _build_needs_human_item(d: dict, nowkey: str, seq: int, HA):
    """把一条未解决、未 snooze 的账本行投影成清单条目；跳过返回 None。"""
    if _needs_human_skip(d, nowkey):
        return None
    return {"id": HA.item_id(d, seq),
            "at": d.get("at") or "", "first_seen": d.get("first_seen") or "",
            "problem": str(d.get("problem") or "")[:160],
            "reason": str(d.get("reason") or "")[:300],
            "needs": str(d.get("needs") or "")[:200],
            "topic": d.get("topic") or "",
            "kind": str(d.get("kind") or ""),
            "by": str(d.get("by") or ""),
            "sig": str(d.get("sig") or ""),
            "blocked_by": str(d.get("blocked_by") or "")[:200],
            # 决策证据随行：人拍板时要看到 evidence/risks/options，
            # 此前投影直接丢弃，清单只是"看得懂的通知"。
            "evidence": _clip_str_list(d.get("evidence"), 6, 300),
            "risks": _clip_str_list(d.get("risks"), 6, 200),
            "options": [o for o in (d.get("options") or [])
                        if isinstance(o, dict)][:6]}


def _attach_human_actions(kept: list, HA) -> None:
    """只读透出可执行动作（编号/口径与 CLI needs-human 同源）。"""
    # retry 只在关联 topic 确可恢复时出现。
    store = TopicStore() if any(i.get("topic") for i in kept) else None
    for it in kept:
        it["actions"] = HA.actions_for(it, store)


def needs_human(*, limit: int = 12) -> dict:
    """待人工清单——控制台第一屏必须回答的就是"要不要我出手"。

    数据只有一个来源：`~/life/needs-human.jsonl`。账本会持续增长，因此逐行
    流式全扫来保证计数完整，内存只保留最新 `limit` 条；读不到时 count=None，
    不能把未知冒充成零。
    """
    from collections import deque

    from agent_stack.flow import human_actions as HA

    out: dict = {"count": None, "items": [], "unreadable": ""}
    p = life_dir() / "needs-human.jsonl"
    try:
        nowkey = time.strftime("%Y-%m-%d %H:%M")
        pending = 0
        items = deque(maxlen=max(1, int(limit)))
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                try:
                    d = json.loads(ln)
                except ValueError:  # noqa: swallow（写了一半的 JSON 坏行跳过）
                    continue
                item = _build_needs_human_item(
                    d, nowkey, pending + 1, HA)
                if item is None:
                    continue
                pending += 1
                items.append(item)
        out["count"] = pending
        kept = list(items)
        _attach_human_actions(kept, HA)
        out["items"] = kept
    except FileNotFoundError:  # noqa: swallow（没有这本账 = 确实没有待人工）
        out["count"] = 0
    except OSError as exc:
        out["unreadable"] = f"{type(exc).__name__}: {exc}"
    return out
