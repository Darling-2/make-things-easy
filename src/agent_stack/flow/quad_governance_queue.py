"""Quad 树外治理请求队列的持久化/读取原语。

从 `flow/quad_governance.py` 抽出的低层模块：只依赖 store 与 json/fs，
不依赖 escalation/intervention，供 `quad_contracts`、`quad_escalation` 与
`quad_governance` 共用，打破相互导入环。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from agent_stack.store.jsonio import atomic_json
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import now

_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _safe_id(value: str) -> str:
    out = str(value or "").strip()
    if not _ID.fullmatch(out):
        raise ValueError(f"request_id 非法：{value!r}")
    return out


def _requests_dir(store, topic: str) -> Path:
    return Path(store.dir(topic)) / "governance" / "requests"


def _request_path(store, topic: str, request_id: str) -> Path:
    rid = _safe_id(request_id)
    return _requests_dir(store, topic) / f"{rid}.json"


def request_review(store, topic: str, unit_id: str, *, kind: str,
                   ticket: dict | None = None, reason: str = "",
                   request_id: str = "") -> dict:
    """把升级/僵局/打回触顶路由给树外 Topic Manager（持久化请求）。"""
    rid = str(request_id or "").strip()
    if not rid:
        material = {"topic": topic, "unit_id": unit_id, "kind": kind,
                    "ticket": ticket or {}, "reason": reason}
        raw = json.dumps(material, ensure_ascii=False, sort_keys=True)
        rid = f"{kind}-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    rid = _safe_id(rid)
    path = _request_path(store, topic, rid)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（损坏请求按新建重写）
            pass
    record = {
        "version": 1, "request_id": rid, "topic": topic, "unit_id": str(unit_id),
        "kind": str(kind), "ticket": dict(ticket or {}),
        "reason": str(reason or "")[:1000], "status": "pending",
        "created_at": now(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, record, indent=2, sort_keys=True, trailing_newline=True)
    try:
        qs = QuadStore(store, topic)
        if unit_id:
            qs.append_event(str(unit_id), {
                "event": "unit.manager.requested", "kind": kind,
                "request_id": rid, "why": str(reason or "")[:240]})
    except Exception:  # noqa: BLE001  # noqa: swallow（事件留痕失败不阻断请求落盘）
        pass
    return record


def list_requests(store, topic: str, *, status: str = "") -> list[dict]:
    directory = _requests_dir(store, topic)
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏请求跳过，其余照列）
            continue
        if not isinstance(row, dict):
            continue
        if status and row.get("status") != status:
            continue
        rows.append(row)
    return rows


def _update_request(store, topic: str, request_id: str, **fields) -> dict:
    path = _request_path(store, topic, request_id)
    row = {}
    if path.is_file():
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（损坏请求按新记录处理）
            row = {}
    row.update(fields)
    row["updated_at"] = now()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, row, indent=2, sort_keys=True, trailing_newline=True)
    return row


def budget_circuit_open(store, topic: str) -> str:
    """全局预算熔断 / Topic 被预算暂停 → 最终停机上报，不再自动治理。"""
    try:
        t = store.load(topic)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 Topic 按未熔断处理）
        return ""
    if str(getattr(t, "paused_by", "") or "") == "flow:budget":
        return "topic paused by budget circuit breaker"
    if str(getattr(t, "budget_state", "") or "") == "suspended":
        return "topic budget_state=suspended"
    return ""

