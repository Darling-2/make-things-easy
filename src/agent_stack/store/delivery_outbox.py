"""外部交付回执箱 —— Topic 终态时把结果送到提交者的会话。

为什么需要它
------------
`stack_submit` 只返回受理凭据；Topic 可能在几十分钟后才关闭。外部会话
（Telegram / 企业微信 / 另一个 Hermes）没有一条可靠的"任务完成"通道，
只能反复轮询 topic 或去控制台看。这个模块把**终态交付**落成持久行：

    rows/<id>.json   一行一个回执，幂等 ID = topic|request_id|outcome
    sent/<id>.json   投递副本（默认 sink；外部按 reply_to 取回）

设计约束
--------
· **落盘优先**：先写行，再投递；进程崩溃不会丢回执。
· **幂等**：同一 topic / request_id / outcome 只入队一次；重复调用返回原行。
· **有界重试**：失败按指数退避，超过上限转 dead，保留最后错误，不静默丢。
· **两层状态**：`state` 是队列状态（queued/delivered/acked/dead），
  `outcome` 是任务结果（succeeded/partial/failed）；两者不能混。
· 不存密钥、不存完整报告；summary 有长度上限，产物只留经校验的清单引用。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.ports import filelock as FILELOCK
from agent_stack.store.jsonio import atomic_json

QUEUED = "queued"
DELIVERED = "delivered"
ACKED = "acked"
DEAD = "dead"
_STATES = {QUEUED, DELIVERED, ACKED, DEAD}
#: 记录类型标记（第九批 serde 逐面迁移）：新写带 ``_record_type``，
#: 旧行无标记兼容读但同样过校验；坏行明确 SerdeError，不再当空行
#: 静默跳过（list/prune 隔离进 corrupt_rows 留清单，不砖全箱）。
DELIVERY_RECORD = "delivery.v1"


def _validate_delivery(d: dict) -> None:
    SERDE.field_validator(
        str_fields=("id", "topic", "request_id", "idempotency_key",
                    "reply_to", "goal", "summary", "delivery_dir",
                    "created_at", "delivered_at", "acked_at", "acked_by",
                    "dead_at", "last_error", "evidence"),
        int_fields=("attempts", "max_attempts"),
        float_fields=("created_ts", "next_attempt_ts"),
        list_fields=("artifacts",),
        dict_fields=("completeness", "delivery_lease"),
        enum_fields={"state": _STATES,
                     "outcome": {"succeeded", "partial", "failed",
                                 "cancelled"}})(d)
    verify = d.get("verify")
    if verify is not None and not isinstance(verify, dict):
        raise ValueError(f"字段 verify 不是 object/null：{verify!r}")
    for i, art in enumerate(d.get("artifacts") or []):
        if not isinstance(art, dict):
            raise ValueError(f"artifacts[{i}] 不是 object：{art!r}")


SERDE.register_record(DELIVERY_RECORD, _validate_delivery)

#: list/prune 最近一次扫描隔离的坏行（path + 原因），与 quad
#: corrupt_units 同口径：隔离但留清单，不静默吞。
corrupt_rows: list[dict] = []

DEFAULT_MAX_ATTEMPTS = 8
SUMMARY_MAX_CHARS = 2400
ARTIFACT_LIMIT = 24


def root() -> Path:
    """回执箱根。环境变量供多 home / 测试隔离。"""
    return Path(os.environ.get("AGENT_STACK_DELIVERY_OUTBOX")
                or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                    / "delivery-outbox"))


def _rows_read() -> Path:
    return root() / "rows"


def _rows_dir() -> Path:
    p = _rows_read()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _sent_dir() -> Path:
    p = root() / "sent"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _atomic(path: Path, data: dict) -> dict:
    """校验+打标记后原子写，返回落盘形状。校验不过落盘前就炸。"""
    stamped = SERDE.stamp_record(DELIVERY_RECORD, data, where=str(path))
    atomic_json(path, stamped)
    return stamped


def _read(path: Path) -> dict:
    """缺失返回 {}；坏 JSON/坏字段 SerdeError（fail-closed，
    不把坏回执当不存在，更不覆盖写）。"""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SERDE.SerdeError(f"记录文件坏 JSON：{path}：{exc}") from exc
    return SERDE.check_record(DELIVERY_RECORD, data, where=str(path))


def delivery_id(topic: str, request_id: str, outcome: str) -> str:
    raw = f"{topic}|{request_id or topic}|{outcome}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def enqueue(topic: str, *, outcome: str, request_id: str = "",
            reply_to: str = "", summary: str = "",
            artifacts: list[dict] | None = None,
            verify: dict | None = None, delivery_dir: str = "",
            goal: str = "", completeness: dict | None = None,
            idempotency_key: str = "",
            max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> dict:
    """写一条回执行（幂等）。返回已存在或新建的行。"""
    topic = str(topic or "").strip()
    if not topic:
        raise ValueError("topic 不能为空")
    outcome = str(outcome or "failed").strip().lower()
    if outcome not in {"succeeded", "partial", "failed", "cancelled"}:
        outcome = "failed"
    rid = delivery_id(topic, idempotency_key or request_id, outcome)
    directory = _rows_dir()
    path = directory / f"{rid}.json"
    # 行级锁覆盖“读旧行/恢复坏行/原子创建”，避免 exists 提前返回空 dict，
    # 也避免两个进程同时把对方尚未写完的文件当成崩溃残留。
    with open(directory / f"{rid}.lock", "a+", encoding="utf-8") as lock:
        FILELOCK.lock(lock)
        try:
            if path.exists():
                try:
                    existing = _read(path)
                except SERDE.SerdeError:
                    existing = {}  # 坏行走下方隔离重建，证据不抹
                if existing.get("id") == rid:
                    return existing
                quarantine = path.with_suffix(
                    f".corrupt-{int(time.time() * 1000)}.json")
                os.replace(path, quarantine)
            row = {
                "id": rid,
                "topic": topic,
                "request_id": str(request_id or "")[:200],
                "idempotency_key": str(idempotency_key or request_id or "")[:500],
                "reply_to": str(reply_to or "")[:400],
                "outcome": outcome,
                "state": QUEUED,
                "goal": str(goal or "")[:600],
                "summary": str(summary or "")[:SUMMARY_MAX_CHARS],
                "artifacts": (artifacts or [])[:ARTIFACT_LIMIT],
                "verify": verify or None,
                "completeness": completeness or {"status": "unknown"},
                "delivery_dir": str(delivery_dir or ""),
                "created_at": _now(),
                "created_ts": time.time(),
                "attempts": 0,
                "max_attempts": max(1, int(max_attempts)),
                "next_attempt_ts": 0.0,
                "delivered_at": "",
                "acked_at": "",
                "acked_by": "",
                "dead_at": "",
                "last_error": "",
            }
            return _atomic(path, row)
        finally:
            FILELOCK.unlock(lock)


def load(item: str) -> dict:
    item = str(item or "").strip()
    if len(item) != 16 or any(c not in "0123456789abcdef" for c in item):
        raise ValueError("delivery id 无效")
    return _read(_rows_read() / f"{item}.json")


def list(*, state: str = "", reply_to: str = "", topic: str = "",
         limit: int = 200) -> list[dict]:
    rows = []
    directory = _rows_read()
    if not directory.is_dir():
        return []
    corrupt_rows.clear()
    for path in directory.glob("*.json"):
        try:
            row = _read(path)
        except SERDE.SerdeError as exc:
            corrupt_rows.append({"path": str(path), "why": str(exc)})
            continue
        if not row:
            continue
        if state and str(row.get("state") or "") != state:
            continue
        if reply_to and str(row.get("reply_to") or "") != reply_to:
            continue
        if topic and str(row.get("topic") or "") != topic:
            continue
        rows.append(row)
    rows.sort(key=lambda r: float(r.get("created_ts") or 0), reverse=True)
    return rows[:max(1, int(limit))]


def due(*, limit: int = 32) -> list[dict]:
    now = time.time()
    rows = [r for r in list(state=QUEUED, limit=10_000)
            if float(r.get("next_attempt_ts") or 0) <= now]
    rows.sort(key=lambda r: float(r.get("created_ts") or 0))
    return rows[:max(1, int(limit))]


def _update(item: str, fn) -> dict:
    # 行级锁：flow 与 CLI/dispatch 可能同时改同一行，读改写必须串行。
    lock = _rows_dir() / f"{item}.lock"
    with open(lock, "a+") as fh:
        FILELOCK.lock(fh)
        try:
            row = load(item)
            if not row:
                raise ValueError("delivery 不存在")
            fn(row)
            return _atomic(_rows_dir() / f"{item}.json", row)
        finally:
            FILELOCK.unlock(fh)


def claim(item: str, *, owner: str, ttl_s: float = 120.0) -> dict | None:
    """原子取得发送租约；已 delivered/acked/dead 或他人租约未到期返回 None。"""
    claimed = False

    def apply(row):
        nonlocal claimed
        now = time.time()
        lease = row.get("delivery_lease") or {}
        until = float(lease.get("until_ts") or 0) if isinstance(lease, dict) else 0
        if row.get("state") != QUEUED or until > now:
            return
        # claim 是显式投递（可人工重投绕过退避）；自动调度走 due() 过滤退避。
        row["delivery_lease"] = {
            "owner": str(owner), "token": uuid.uuid4().hex,
            "until_ts": now + max(5.0, ttl_s)}
        claimed = True

    row = _update(item, apply)
    return row if claimed else None


def _lease_ok(row: dict, token: str) -> bool:
    lease = row.get("delivery_lease") or {}
    return bool(token) and isinstance(lease, dict) \
        and str(lease.get("token") or "") == token \
        and float(lease.get("until_ts") or 0) >= time.time()


def release_claim(item: str, token: str = "") -> dict:
    def apply(row):
        if not token or not _lease_ok(row, token):
            return  # 空 token 不能清掉他人租约
        row.pop("delivery_lease", None)
    return _update(item, apply)


def _update_applied(item: str, fn) -> tuple[dict, bool]:
    """执行状态迁移并显式报告本次是否生效；被 fencing 拒绝时不写事件。"""
    applied = False

    def wrapped(row):
        nonlocal applied
        applied = bool(fn(row))

    row = _update(item, wrapped)
    return row, applied


def _mark_delivered(item: str, *, evidence: str = "",
                    lease_token: str = "") -> tuple[dict, bool]:
    def apply(row):
        if row.get("state") != QUEUED or not _lease_ok(row, lease_token):
            return False
        row.update(state=DELIVERED, delivered_at=_now(), last_error="",
                   next_attempt_ts=0.0, evidence=str(evidence or "")[:1000])
        row.pop("delivery_lease", None)
        return True
    return _update_applied(item, apply)


def mark_delivered(item: str, *, evidence: str = "", lease_token: str = "") -> dict:
    row, _ = _mark_delivered(item, evidence=evidence, lease_token=lease_token)
    return row


def try_mark_delivered(item: str, *, evidence: str = "",
                       lease_token: str = "") -> tuple[dict, bool]:
    return _mark_delivered(item, evidence=evidence, lease_token=lease_token)


def _mark_attempt(item: str, error: str, *, backoff_s: int | None = None,
                  lease_token: str = "") -> tuple[dict, bool]:
    def apply(row):
        if row.get("state") != QUEUED or not _lease_ok(row, lease_token):
            return False
        attempts = int(row.get("attempts") or 0) + 1
        row["attempts"] = attempts
        row["last_error"] = str(error or "")[:1000]
        row.pop("delivery_lease", None)
        if attempts >= int(row.get("max_attempts") or DEFAULT_MAX_ATTEMPTS):
            row.update(state=DEAD, dead_at=_now(), next_attempt_ts=0.0)
            return True
        delay = backoff_s if backoff_s is not None else min(
            3600, 60 * (2 ** max(0, attempts - 1)))
        row["next_attempt_ts"] = time.time() + max(1, int(delay))
        return True
    return _update_applied(item, apply)


def mark_attempt(item: str, error: str, *, backoff_s: int | None = None,
                 lease_token: str = "") -> dict:
    row, _ = _mark_attempt(item, error, backoff_s=backoff_s,
                           lease_token=lease_token)
    return row


def try_mark_attempt(item: str, error: str, *, backoff_s: int | None = None,
                     lease_token: str = "") -> tuple[dict, bool]:
    return _mark_attempt(item, error, backoff_s=backoff_s,
                         lease_token=lease_token)


def mark_dead(item: str, error: str) -> dict:
    def apply(row):
        if row.get("state") != QUEUED:
            return  # 已投递/已确认的回执不能被打成 dead
        row.update(state=DEAD, dead_at=_now(), last_error=str(error or "")[:1000],
                   next_attempt_ts=0.0)
    return _update(item, apply)


def ack(item: str, *, by: str = "external-hermes") -> dict:
    def apply(row):
        if str(row.get("state") or "") != DELIVERED:
            raise ValueError("只有已投递的回执才能确认")
        row.update(state=ACKED, acked_at=_now(), acked_by=str(by or "")[:200])
    return _update(item, apply)


def sent_path(item: str) -> Path:
    return _sent_dir() / f"{item}.json"


def save_sent(row: dict) -> Path:
    path = sent_path(str(row.get("id") or ""))
    _atomic(path, row)
    return path


def stats() -> dict:
    counts = {state: 0 for state in _STATES}
    oldest = None
    for row in list(limit=10_000):
        state = str(row.get("state") or "")
        if state in counts:
            counts[state] += 1
        if state == QUEUED:
            ts = float(row.get("created_ts") or 0)
            oldest = ts if oldest is None else min(oldest, ts)
    out = {"total": sum(counts.values()), **counts}
    out["oldest_queued_at"] = (
        datetime.fromtimestamp(oldest).strftime("%Y-%m-%d %H:%M:%S")
        if oldest else "")
    return out


def prune(*, days: int = 30) -> int:
    cutoff = time.time() - max(1, int(days)) * 86400
    removed = 0
    directory = _rows_read()
    if not directory.is_dir():
        return 0
    for path in directory.glob("*.json"):
        try:
            row = _read(path)
        except SERDE.SerdeError:  # noqa: swallow（坏行不删：prune 只清已确认/已死的旧行，坏行留现场）
            continue
        if str(row.get("state") or "") not in {ACKED, DEAD}:
            continue
        if float(row.get("created_ts") or 0) > cutoff:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed


__all__ = ["QUEUED", "DELIVERED", "ACKED", "DEAD", "ack", "claim",
           "release_claim", "delivery_id",
           "due", "enqueue", "list", "load", "mark_attempt", "mark_dead",
           "mark_delivered", "prune", "root", "save_sent", "sent_path",
           "stats"]
