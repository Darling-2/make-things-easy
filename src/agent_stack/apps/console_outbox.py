"""控制台「外部回执箱」只读视图（store/delivery_outbox 的网页投影）。

为什么单独一个模块
------------------
`console_core._outbox_items` 读的是**待人工审批的外部动作**（store/outbox.py
的 awaiting_approval）；而这里是 Topic 终态后把结果送回原会话的**投递回执**
（store/delivery_outbox.py）。两者名字像、状态机完全不同，混在一个函数里
会让"待批准"和"投递失败/死信"互相冒充。

两层状态别混（与 delivery_outbox 模块头一致）
---------------------------------------------
- ``state`` 是投递队列状态：queued / sending / delivered / acked / dead；
- ``outcome`` 是任务结果：succeeded / partial / failed / cancelled。

网页要的 pending/sent/failed/dead 是给人看的归并桶，原始计数同时返回，
不把归并后的数字当成唯一事实：

- pending = queued + sending（还没送达，含退避等待与崩溃恢复中的 sending）；
- sent    = delivered + acked（已投递/已被外部确认）；
- failed  = outcome == failed（**任务结果**失败；这些行可能仍在重试，
  也可能已转 dead，所以与 dead 重叠是正常的，UI 必须写明口径）；
- dead    = state == dead（重试耗尽或不可重试错误，等人工 redrive）。

读不到就写 None，不写 0
-----------------------
回执箱目录不存在 = 从未投递过，是**真零**（root_exists=False，计数 0）；
目录在但 stats/list 抛错（权限、坏行风暴、store 导入失败）时对应计数为
None 并带 unreadable，前端显示「未知」而不是"0 条死信"。
"""
from __future__ import annotations

import time

#: 网页归并桶 → 队列状态集合。
_BUCKET_STATES = {
    "pending": ("queued", "sending"),
    "sent": ("delivered", "acked"),
    "dead": ("dead",),
}
#: 任务结果桶（outcome）。
_OUTCOMES = ("succeeded", "partial", "failed", "cancelled")

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_TOPIC_LEN = 200
#: 单行字段截断，避免把完整 summary/错误正文塞进列表接口。
_CLIP = {"summary": 240, "goal": 160, "last_error": 240,
         "reply_to": 160, "id": 32, "topic": 120}


def _clip(value, n: int) -> str:
    text = str(value or "")
    return text[:n] if len(text) > n else text


def _row_view(r: dict) -> dict:
    """一条回执的列表行（只留排障需要的字段，截断长文本）。"""
    return {
        "id": _clip(r.get("id"), _CLIP["id"]),
        "topic": _clip(r.get("topic"), _CLIP["topic"]),
        "outcome": str(r.get("outcome") or ""),
        "state": str(r.get("state") or ""),
        "attempts": r.get("attempts"),
        "max_attempts": r.get("max_attempts"),
        "reply_to": _clip(r.get("reply_to"), _CLIP["reply_to"]),
        "created_at": str(r.get("created_at") or ""),
        "delivered_at": str(r.get("delivered_at") or ""),
        "acked_at": str(r.get("acked_at") or ""),
        "dead_at": str(r.get("dead_at") or ""),
        "last_error": _clip(r.get("last_error"), _CLIP["last_error"]),
        "error_category": str(r.get("last_error_category") or ""),
        "duplicate_risk": bool(r.get("duplicate_risk")),
        "recovered_claims": r.get("recovered_claims"),
        "summary": _clip(r.get("summary"), _CLIP["summary"]),
        "goal": _clip(r.get("goal"), _CLIP["goal"]),
    }


def _counts_from_stats(stats: dict | None, rows: list[dict] | None) -> dict | None:
    """把 store.stats() 与全量行归并成网页计数。

    stats 读失败时返回 None（调用方置 unreadable）；outcome 计数只依赖
    全量行，行扫描失败时也是 None——两组来源分开，不互相编零。
    """
    if stats is None and rows is None:
        return None

    def _int(key: str):
        if stats is None:
            return None
        value = stats.get(key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(
            value, bool) else None

    queued = _int("queued")
    sending = _int("sending")
    delivered = _int("delivered")
    acked = _int("acked")
    dead = _int("dead")

    def _sum(a, b):
        if a is None or b is None:
            return None
        return a + b

    outcomes = None
    if rows is not None:
        outcomes = {k: 0 for k in _OUTCOMES}
        for r in rows:
            oc = str(r.get("outcome") or "")
            if oc in outcomes:
                outcomes[oc] += 1

    return {
        "total": _int("total"),
        "queued": queued,
        "sending": sending,
        "delivered": delivered,
        "acked": acked,
        "dead": dead,
        # 归并桶：任一分量读不到，桶也不假装是 0。
        "pending": _sum(queued, sending),
        "sent": _sum(delivered, acked),
        "failed": outcomes["failed"] if outcomes is not None else None,
        "partial": outcomes["partial"] if outcomes is not None else None,
        "outcomes": outcomes,
        "oldest_pending_at": (str(stats.get("oldest_queued_at") or "")
                              if stats is not None else "") or None,
        "dead_by_category": (stats.get("dead_by_error_category") or {})
        if stats is not None else {},
        "oldest_dead_age_s": stats.get("oldest_dead_age_s")
        if stats is not None else None,
        "newest_dead_age_s": stats.get("newest_dead_age_s")
        if stats is not None else None,
        "clock_jumps": stats.get("clock_jumps") if stats is not None else None,
    }


def delivery_outbox_view(*, limit: int = DEFAULT_LIMIT,
                         bucket: str = "all",
                         topic: str = "") -> dict:
    """只读回执箱视图：状态/结果统计 + 最近投递记录。

    参数
    ----
    limit: 最近记录条数，钳到 1..MAX_LIMIT；非法值回落默认。
    bucket: all/pending/sent/dead 之一，非法值回落 all（服务端白名单，
      不把任意查询值透传给 store）。
    topic: 可选精确主题过滤（与 store.list(topic=...) 同口径）。

    返回永远是 dict（HTTP 层不抛 500）；读失败时 ``ok=False`` 且
    对应计数为 None、recent 为空、unreadable 带异常类型。
    """
    from agent_stack.store import delivery_outbox as OUT

    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = DEFAULT_LIMIT
    lim = max(1, min(MAX_LIMIT, lim))
    if bucket not in ("all", *_BUCKET_STATES):
        bucket = "all"
    topic = str(topic or "").strip()[:MAX_TOPIC_LEN]

    root = OUT.root()
    out: dict = {
        "ok": True,
        "root": str(root),
        "root_exists": bool(root.exists()),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "bucket": bucket,
        "topic": topic,
        "limit": lim,
        "counts": None,
        "recent": [],
        "recent_total": 0,
        "recent_truncated": False,
        "corrupt_rows": [],
        "unreadable": "",
    }

    errors: list[str] = []
    stats = None
    try:
        stats = OUT.stats()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（回执统计读不到：计数 None + 错误串，不拖垮列表）
        errors.append(f"stats: {type(exc).__name__}: {exc}")

    rows: list[dict] | None = None
    try:
        # 全量扫描：outcome 计数与桶过滤都需要全集；store 自身有上限与
        # 坏行隔离，list 是只读入口（隔离移动是 store 既有行为）。
        rows = OUT.list(limit=10_000)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（行扫描失败：recent 空，错误透给前端）
        errors.append(f"list: {type(exc).__name__}: {exc}")

    if rows is not None:
        states = _BUCKET_STATES.get(bucket)
        filtered = []
        for r in rows:
            if topic and str(r.get("topic") or "") != topic:
                continue
            if states is not None and str(r.get("state") or "") not in states:
                continue
            filtered.append(r)
        # OUT.list 已按 created_ts 倒序；过滤不改变相对顺序。
        out["recent_total"] = len(filtered)
        out["recent_truncated"] = len(filtered) > lim
        out["recent"] = [_row_view(r) for r in filtered[:lim]]
        # 坏行隔离清单（list 扫描时填充的模块级全局）；只给路径/原因，
        # 不回传文件内容。
        out["corrupt_rows"] = [
            {"path": str(x.get("path") or ""), "why": str(x.get("why") or "")}
            for x in (getattr(OUT, "corrupt_rows", []) or [])
        ][:20]

    out["counts"] = _counts_from_stats(stats, rows)
    if errors:
        out["ok"] = False
        out["unreadable"] = "；".join(errors)
    return out
