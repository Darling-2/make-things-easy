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
  claim 即计一次 attempt（崩溃重投也消耗配额，毒行终会 dead）；
  claim 默认尊重退避，人工强制重投显式 `force=True`。
· **坏行隔离**：schema 不合格的行移入 `rows/quarantine/` 并留状态
  墓碑，不毒死整队列扫描；终态墓碑阻止重 enqueue 复活重投。
· **两层状态**：`state` 是队列状态（queued/sending/delivered/acked/dead），
  `outcome` 是任务结果（succeeded/partial/failed）；两者不能混。
  `sending` 是发送中的中间态：claim 进入、成功转 delivered、失败回 queued；
  进程在发送中崩溃（租约过期）留下的 sending 行会被重新接管，并在行上
  打 `duplicate_risk=True` / `recovered_claims` / `duplicate_notice`
  ——外部据此知道"这条可能是重复投递"，按 id 幂等去重（at-least-once）。
· 不存密钥、不存完整报告；summary 有长度上限，产物只留经校验的清单引用。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import home as _home
from agent_stack.store.jsonio import atomic_json, read_json_object

QUEUED = "queued"
SENDING = "sending"
DELIVERED = "delivered"
ACKED = "acked"
DEAD = "dead"
_STATES = {QUEUED, SENDING, DELIVERED, ACKED, DEAD}
#: 崩溃重投提示（写进行与 sent 副本，外部按 id 幂等去重）。
DUPLICATE_NOTICE = ("上一条发送尝试未落账（发送中崩溃/租约过期），"
                    "本回执可能是重复投递；请按 id 幂等去重")
#: 记录类型标记（第九批 serde 逐面迁移）：新写带 ``_record_type``，
#: 旧行无标记兼容读但同样过校验；坏行明确 SerdeError，不再当空行
#: 静默跳过（list/prune 隔离进 corrupt_rows 留清单，不砖全箱）。
DELIVERY_RECORD = "delivery.v1"


def _validate_delivery(d: dict) -> None:
    SERDE.field_validator(
        str_fields=("id", "topic", "request_id", "idempotency_key",
                    "reply_to", "goal", "summary", "delivery_dir",
                    "created_at", "delivered_at", "acked_at", "acked_by",
                    "dead_at", "last_error", "evidence", "payload_sha256",
                    "sending_at", "last_recovery_at", "duplicate_notice",
                    "last_error_category", "last_clock_jump_at"),
        int_fields=("attempts", "max_attempts", "recovered_claims",
                    "clock_jump_count"),
        float_fields=("created_ts", "next_attempt_ts",
                      "last_retry_after_s", "dead_ts"),
        bool_fields=("duplicate_risk",),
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

#: 错误分类：可重试、不可重试、受 Retry-After/限流约束的延迟重试。
ERROR_RETRYABLE = "retryable"
ERROR_NON_RETRYABLE = "non_retryable"
ERROR_DELAYED = "delayed"
#: wall clock 与单调钟漂移超过该秒数才记为“大跳变”；只观测/留痕，
#: 不改动既有 claim/退避状态机。
DEFAULT_CLOCK_JUMP_THRESHOLD_S = 300.0
_CLOCK_STATE_LOCK = threading.Lock()
_last_clock_pair: tuple[float, float] | None = None
clock_jump_count = 0
last_clock_jump: dict | None = None


def parse_retry_after(value, *, now: float | None = None) -> float | None:
    """解析 HTTP ``Retry-After``：数字秒或 HTTP-date；非法/过去返回 0。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            seconds = float(text)
        except ValueError:
            try:
                dt = parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            current = time.time() if now is None else float(now)
            seconds = (dt.timestamp() - current)
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _header_value(headers, name: str) -> str:
    if headers is None:
        return ""
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return str(value or "")
    return ""


_NON_RETRYABLE_STATUS = frozenset({400, 401, 403, 404, 410, 415, 422})
_RETRYABLE_STATUS = frozenset({408, 409, 425, 500, 502, 503, 504})
_DELAYED_TOKENS = ("retry-after", "too many requests", "rate limit",
                   "rate limited", "429")
_NON_RETRYABLE_TOKENS = (
    "400 bad request", "401 unauthorized", "403 forbidden",
    "404 not found", "410 gone", "415 unsupported media",
    "422 unprocessable", "invalid request", "bad request",
    "unauthorized", "forbidden", "not found")


def _error_status_code(error, status_code):
    if status_code is not None or error is None:
        return status_code
    status = getattr(error, "status_code", None)
    return getattr(error, "status", None) if status is None else status


def _error_retry_after_value(error, headers, retry_after):
    if retry_after:
        return retry_after
    value = _header_value(headers, "Retry-After")
    if value or error is None:
        return value
    value = _header_value(getattr(error, "headers", None), "Retry-After")
    if value:
        return value
    return (getattr(error, "retry_after", None)
            or getattr(error, "retry_after_s", None))


def _classify_error_category(status, lowered: str,
                             retry_after_s) -> str:
    if retry_after_s is not None or status == 429:
        return ERROR_DELAYED
    if isinstance(status, int) and status in _NON_RETRYABLE_STATUS:
        return ERROR_NON_RETRYABLE
    if isinstance(status, int) and status in _RETRYABLE_STATUS:
        return ERROR_RETRYABLE
    if any(token in lowered for token in _DELAYED_TOKENS):
        return ERROR_DELAYED
    if any(token in lowered for token in _NON_RETRYABLE_TOKENS):
        return ERROR_NON_RETRYABLE
    return ERROR_RETRYABLE


def classify_delivery_error(error=None, *, status_code: int | None = None,
                            headers=None, retry_after=None,
                            error_text: str = "") -> dict:
    """把一次投递失败分成 retryable/non_retryable/delayed。

    优先级：显式 Retry-After > 显式 HTTP 状态 > 错误文本启发式 >
    默认 retryable（保留旧的指数退避语义，不把未知错误误判成毒信）。
    返回 ``{category, retry_after_s, status_code}``。
    """
    status = _error_status_code(error, status_code)
    retry_value = _error_retry_after_value(error, headers, retry_after)
    retry_after_s = parse_retry_after(retry_value)
    text = error_text or ""
    if error is not None and not text:
        text = f"{type(error).__name__}: {error}"
    category = _classify_error_category(status, text.lower(), retry_after_s)
    if category == ERROR_DELAYED and retry_after_s is None:
        retry_after_s = 1.0
    return {"category": category, "retry_after_s": retry_after_s,
            "status_code": int(status) if isinstance(status, int) else None}


# 兼容任务描述/外部调用可能使用的短名。
classify_error = classify_delivery_error


def detect_wall_clock_jump(*, now: float | None = None,
                           monotonic_now: float | None = None,
                           threshold_s: float =
                           DEFAULT_CLOCK_JUMP_THRESHOLD_S,
                           reset: bool = False) -> dict:
    """比较相邻 wall/monotonic 增量，检测系统时钟大跳变。

    仅更新进程内观测状态并返回结果；不修改 outbox 状态机。持久行可
    在 claim/mark_attempt 时另行记录 ``clock_jump_count``。
    """
    global _last_clock_pair, clock_jump_count, last_clock_jump
    with _CLOCK_STATE_LOCK:
        if reset:
            _last_clock_pair = None
            clock_jump_count = 0
            last_clock_jump = None
        wall = time.time() if now is None else float(now)
        mono = time.monotonic() if monotonic_now is None \
            else float(monotonic_now)
        result = {
            "detected": False, "threshold_s": float(threshold_s),
            "wall_delta_s": None, "monotonic_delta_s": None,
            "drift_s": None, "count": clock_jump_count,
        }
        if _last_clock_pair is not None:
            prev_wall, prev_mono = _last_clock_pair
            wall_delta = wall - prev_wall
            mono_delta = mono - prev_mono
            drift = abs(wall_delta - mono_delta)
            result.update({
                "wall_delta_s": wall_delta,
                "monotonic_delta_s": mono_delta,
                "drift_s": drift,
            })
            if drift >= float(threshold_s):
                clock_jump_count += 1
                last_clock_jump = {
                    "at": _now(), "wall_delta_s": wall_delta,
                    "monotonic_delta_s": mono_delta, "drift_s": drift,
                    "count": clock_jump_count,
                }
                result["detected"] = True
                result["count"] = clock_jump_count
        _last_clock_pair = (wall, mono)
        if last_clock_jump:
            result["last_jump"] = dict(last_clock_jump)
        return result


def clock_guard_status() -> dict:
    with _CLOCK_STATE_LOCK:
        return {
            "clock_jumps": clock_jump_count,
            "last_clock_jump": dict(last_clock_jump or {}),
        }


def dead_letter_metrics(*, limit: int = 10_000) -> dict:
    """死信告警指标：总数、错误分类分布、最老/最新死信时间。

    只读统计，不改变 dead 行；供 diagnostics 汇总/告警使用。
    """
    dead = dead_letters(limit=limit)
    by_category: dict[str, int] = {}
    oldest_ts = None
    newest_ts = None
    for row in dead:
        category = str(row.get("last_error_category") or "unknown")
        by_category[category] = by_category.get(category, 0) + 1
        ts = _num(row.get("dead_ts"))
        if ts is None:
            # 旧行只有格式化 dead_at；无法可靠转 epoch 时不猜年龄。
            continue
        oldest_ts = ts if oldest_ts is None else min(oldest_ts, ts)
        newest_ts = ts if newest_ts is None else max(newest_ts, ts)
    now = time.time()
    return {
        "dead_letters": len(dead),
        "dead_by_error_category": by_category,
        "oldest_dead_age_s": (now - oldest_ts) if oldest_ts is not None
        else None,
        "newest_dead_age_s": (now - newest_ts) if newest_ts is not None
        else None,
        "clock_jumps": clock_jump_count,
    }


def root() -> Path:
    """回执箱根。环境变量供多 home / 测试隔离。"""
    return Path(os.environ.get("AGENT_STACK_DELIVERY_OUTBOX")
                or (_home() / "delivery-outbox"))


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


def _quarantine_dir() -> Path:
    p = _rows_read() / "quarantine"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _num(value) -> float | None:
    """有限数值才算数；bool/字符串/NaN/inf 一律视为类型损坏。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _schema_problem(row: dict, expect_id: str = "",
                    *, allow_legacy_id: bool = False) -> str:
    """行 schema 校验。返回问题描述，空串=合格。

    旧实现只看 id 是否相等：`attempts="x"` 这类类型损坏行能混进
    队列，之后 `float()/int()` 在 list/due/stats 里抛错，**一行坏
    毒死整队列扫描**。校验在读入口做，坏行隔离而不是抛错。
    """
    if not isinstance(row, dict) or not row:
        return "empty_or_not_object"
    rid = str(row.get("id") or "")
    id_problem = _id_schema_problem(rid, expect_id, allow_legacy_id)
    if id_problem:
        return id_problem
    if str(row.get("state") or "") not in _STATES:
        return "bad_state"
    if not str(row.get("topic") or "").strip():
        return "bad_topic"
    return _numeric_schema_problem(row)


_NUMERIC_FIELDS = ("attempts", "max_attempts", "next_attempt_ts", "created_ts")


def _id_schema_problem(rid: str, expect_id: str,
                       allow_legacy_id: bool) -> str:
    """id 形状与文件名一致性；legacy 行只要求非空。返回问题码或空串。"""
    if allow_legacy_id:
        # 旧账行 id 不是 16 位 hex（如 a/b）：只认 id 与文件名一致，
        # 兼容读进 list；新行 id 仍由 delivery_id 生成 16 位 hex。
        if not rid:
            return "bad_id"
    elif len(rid) != 16 or any(c not in "0123456789abcdef" for c in rid):
        return "bad_id"
    if expect_id and rid != expect_id:
        return "id_mismatch"
    return ""


def _numeric_schema_problem(row: dict) -> str:
    """数值字段类型与 attempts/max_attempts 取值范围校验。"""
    for key in _NUMERIC_FIELDS:
        if key in row and _num(row.get(key)) is None:
            return f"bad_{key}"
    attempts = _num(row.get("attempts"))
    if attempts is not None and attempts < 0:
        return "negative_attempts"
    max_attempts = _num(row.get("max_attempts"))
    if max_attempts is not None and max_attempts < 1:
        return "bad_max_attempts"
    return ""


def _quarantine_row(path: Path, row: dict, problem: str) -> dict:
    """把坏行移进 rows/quarantine/ 并留状态墓碑，返回墓碑 dict。

    旧实现把坏行改名留在 rows/ 里，仍匹配 `*.json` glob 成幽灵行；
    且已 delivered/dead 的行损坏后重 enqueue 会重置 queued 复活
    重投。墓碑保留损坏前可读的 state（读不出记 unknown），enqueue
    见墓碑按状态决定：终态不复活、unknown fail-closed。
    """
    qdir = _quarantine_dir()
    stamp = int(time.time() * 1000)
    dest = qdir / f"{path.stem}.corrupt-{stamp}.json"
    try:
        os.replace(path, dest)
    except OSError:
        dest = path  # 移不走也留墓碑；list 会再次尝试隔离
    tombstone = {
        "id": path.stem,
        "state": str(row.get("state") or "") if isinstance(row, dict) else "",
        "topic": str(row.get("topic") or "") if isinstance(row, dict) else "",
        "quarantined_at": _now(),
        "problem": problem,
        "corrupt_file": dest.name,
    }
    if tombstone["state"] not in _STATES:
        tombstone["state"] = "unknown"
    # 墓碑不是 delivery 记录（state 可为 unknown）：不走 _atomic 的
    # 记录校验/打标记，免得 unknown 墓碑在落盘前被 enum 校验打回、
    # 隔离动作本身崩掉。原子写仍走 jsonio 同一地基。
    atomic_json(qdir / f"{path.stem}.tombstone.json", tombstone)
    return tombstone


def _tombstone(item: str) -> dict:
    return read_json_object(
        _rows_read() / "quarantine" / f"{item}.tombstone.json")


def _payload_fingerprint(fields: dict) -> str:
    """入队 payload 指纹：同 id 异 payload 必须显形，不能静默吞。

    只含身份性字段（收件人/目标/交付目录）；summary 是可再生
    文本，重复入队改摘要按旧口径幂等返回原行，不算冲突。
    """
    body = json.dumps(fields, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _fingerprint_fields(topic: str, outcome: str, request_id: str,
                        reply_to: str, artifacts, verify,
                        completeness, delivery_dir: str, goal: str) -> dict:
    # 指纹只含身份性字段。artifacts/verify/completeness 是证据字段：
    # 重复入队省略证据（None/空）是合法重试，不算冲突；但两边都
    # 给了且不一致时在 enqueue 里单独判冲突（见 _evidence_conflict）。
    return {
        "topic": topic, "outcome": outcome,
        "request_id": str(request_id or "")[:200],
        "reply_to": str(reply_to or "")[:400],
        "delivery_dir": str(delivery_dir or ""),
        "goal": str(goal or "")[:600],
    }


def _evidence_conflict(existing: dict, artifacts, verify,
                       completeness) -> bool:
    """证据字段两边都非空且不一致 → 冲突；任一省略不算。"""
    pairs = ((existing.get("artifacts"), (artifacts or [])[:ARTIFACT_LIMIT]),
             (existing.get("verify"), verify or None),
             (existing.get("completeness"),
              completeness or {"status": "unknown"}))
    for old, new in pairs:
        if old and new and old != new:
            # completeness 的 unknown 是缺省占位，不与真实值冲突。
            if old == {"status": "unknown"} or new == {"status": "unknown"}:
                continue
            return True
    return False


def delivery_id(topic: str, request_id: str, outcome: str) -> str:
    raw = f"{topic}|{request_id or topic}|{outcome}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _existing_delivery(path: Path, rid: str, fingerprint: str,
                       artifacts, verify, completeness):
    """处理已存在的行：兼容则返回旧行，损坏/墓碑需处置则返回结果或 None 重建。"""
    try:
        existing = _read(path)
        problem = _schema_problem(existing, rid)
    except SERDE.SerdeError as exc:
        # serde 坏行（类型漂移/标记串文件/坏 JSON）：抢救可读字段供墓碑
        # 判原状态，证据文件隔离保留不抹。
        existing = read_json_object(path)
        problem = f"serde:{exc}"[:300]
    if not problem:
        old_fp = str(existing.get("payload_sha256") or "")
        if not old_fp:
            # 旧行无指纹：按行内字段现算比对，口径一致。
            old_fp = _payload_fingerprint(_fingerprint_fields(
                str(existing.get("topic") or ""),
                str(existing.get("outcome") or ""),
                str(existing.get("request_id") or ""),
                str(existing.get("reply_to") or ""),
                existing.get("artifacts"),
                existing.get("verify"),
                existing.get("completeness"),
                str(existing.get("delivery_dir") or ""),
                str(existing.get("goal") or "")))
        if old_fp != fingerprint or _evidence_conflict(
                existing, artifacts, verify, completeness):
            raise ValueError(
                f"delivery {rid} 已存在且 payload 不同"
                "（reply_to/goal/证据字段不一致）；"
                "同 id 异 payload 不静默覆盖，换 request_id/"
                "idempotency_key 或先处理旧行")
        return existing
    tombstone = _quarantine_row(path, existing, problem)
    corrupt_rows.append({"path": str(path), "why": problem})
    state = tombstone["state"]
    if state in {DELIVERED, ACKED, DEAD}:
        # 终态行损坏：墓碑即事实，绝不重置 queued 复活重投。
        return {**existing, "id": rid, "state": state,
                "quarantined": True, "quarantine_problem": problem}
    if state == "unknown":
        raise ValueError(
            f"delivery {rid} 行损坏且原状态不可读，已隔离到 "
            f"rows/quarantine/（{problem}）；拒绝按新行复活，"
            "请人工确认是否已投递后再处理墓碑")
    if state == SENDING:
        raise ValueError(
            f"delivery {rid} 原状态为 sending（可能已发出），"
            f"行损坏已隔离到 rows/quarantine/（{problem}）；"
            "拒绝按新行复活重投，请人工确认后处理墓碑")
    # state=queued 的坏行：尚未投递过，按新行重建安全。
    return None


def _tombstone_block(rid: str, topic: str, outcome: str):
    tombstone = _tombstone(rid)
    if not tombstone:
        return None
    state = str(tombstone.get("state") or "unknown")
    if state in {DELIVERED, ACKED, DEAD}:
        return {"id": rid, "topic": topic, "state": state,
                "outcome": outcome, "quarantined": True,
                "quarantine_problem": str(tombstone.get("problem") or "")}
    if state == "unknown":
        raise ValueError(
            f"delivery {rid} 有状态未知的隔离墓碑；"
            "拒绝复活，请人工确认后处理 rows/quarantine/")
    if state == SENDING:
        raise ValueError(
            f"delivery {rid} 有 sending 隔离墓碑（可能已发出）；"
            "拒绝复活重投，请人工确认后处理 rows/quarantine/")
    return None


def _new_row(topic: str, *, outcome: str, request_id: str,
             idempotency_key: str, reply_to: str, summary: str,
             artifacts, verify, delivery_dir: str, goal: str,
             completeness, max_attempts: int, rid: str,
             fingerprint: str) -> dict:
    return {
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
        "payload_sha256": fingerprint,
    }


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
    fingerprint = _payload_fingerprint(_fingerprint_fields(
        topic, outcome, request_id, reply_to, artifacts, verify,
        completeness, delivery_dir, goal))
    directory = _rows_dir()
    path = directory / f"{rid}.json"
    # 行级锁覆盖“读旧行/恢复坏行/原子创建”，避免 exists 提前返回空 dict，
    # 也避免两个进程同时把对方尚未写完的文件当成崩溃残留。
    with open(directory / f"{rid}.lock", "a+", encoding="utf-8") as lock:
        FILELOCK.lock(lock)
        try:
            if path.exists():
                handled = _existing_delivery(
                    path, rid, fingerprint, artifacts, verify, completeness)
                if handled is not None:
                    return handled
            else:
                blocked = _tombstone_block(rid, topic, outcome)
                if blocked is not None:
                    return blocked
            row = _new_row(
                topic, outcome=outcome, request_id=request_id,
                idempotency_key=idempotency_key, reply_to=reply_to,
                summary=summary, artifacts=artifacts, verify=verify,
                delivery_dir=delivery_dir, goal=goal,
                completeness=completeness, max_attempts=max_attempts,
                rid=rid, fingerprint=fingerprint)
            return _atomic(path, row)
        finally:
            FILELOCK.unlock(lock)


def load(item: str) -> dict:
    item = str(item or "").strip()
    if len(item) != 16 or any(c not in "0123456789abcdef" for c in item):
        raise ValueError("delivery id 无效")
    return _read(_rows_read() / f"{item}.json")


def _is_hex_id(stem: str) -> bool:
    return len(stem) == 16 and all(c in "0123456789abcdef" for c in stem)


def _read_lenient(path: Path, stem: str) -> tuple[dict, str]:
    """读一行并判坏：返回 (row, problem)，problem 空串=合格。

    serde 坏行（类型漂移/标记串文件/坏 JSON）抢救可读字段供墓碑
    判原状态；schema 坏行（id 不符/state 非法/数值损坏）同口径。
    """
    try:
        row = _read(path)
    except SERDE.SerdeError as exc:
        return read_json_object(path), f"serde:{exc}"[:300]
    return row, _schema_problem(row, stem)


def _scan_rows() -> list[dict]:
    """扫全部行；坏行逐行隔离，不毒死全队。

    16 位 hex 的正式行坏了：行级锁内复核后移 quarantine + 留墓碑，
    并记进 ``corrupt_rows`` 清单（隔离但不静默）。非 hex 文件名
    分两种：id 与文件名一致的旧账行兼容读（坏了只记 corrupt_rows、
    不搬动——旧账处置归人工）；其余（如人工放的说明文件）直接
    跳过，不隔离、不记坏。
    """
    directory = _rows_read()
    corrupt_rows.clear()
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("*.json")):
        stem = path.stem
        if not _is_hex_id(stem):
            try:
                row = _read(path)
                problem = _schema_problem(row, stem, allow_legacy_id=True)
            except SERDE.SerdeError as exc:
                row = read_json_object(path)
                problem = f"serde:{exc}"[:300]
            if str(row.get("id") or "") != stem:
                continue  # 不是回执行（人工文件），跳过不记坏
            if problem:
                corrupt_rows.append({"path": str(path), "why": problem})
                continue
            rows.append(row)
            continue
        row, problem = _read_lenient(path, stem)
        if problem:
            with open(directory / f"{stem}.lock", "a+",
                      encoding="utf-8") as lock:
                FILELOCK.lock(lock)
                try:
                    if not path.exists():
                        continue
                    # 锁内复核：并发 enqueue/_update 刚修好的行不误隔离
                    row, problem = _read_lenient(path, stem)
                    if problem:
                        _quarantine_row(path, row, problem)
                        corrupt_rows.append(
                            {"path": str(path), "why": problem})
                        continue
                finally:
                    FILELOCK.unlock(lock)
        if row:
            rows.append(row)
    return rows


def list(*, state: str = "", reply_to: str = "", topic: str = "",
         limit: int = 200) -> list[dict]:
    rows = []
    for row in _scan_rows():
        if state and str(row.get("state") or "") != state:
            continue
        if reply_to and str(row.get("reply_to") or "") != reply_to:
            continue
        if topic and str(row.get("topic") or "") != topic:
            continue
        rows.append(row)
    rows.sort(key=lambda r: _num(r.get("created_ts")) or 0.0, reverse=True)
    return rows[:max(1, int(limit))]


def due(*, limit: int = 32) -> list[dict]:
    """到期待投递的行：queued（到退避点）与租约过期的 sending（崩溃恢复）。"""
    now = time.time()
    rows = []
    for r in _scan_rows():
        state = str(r.get("state") or "")
        if state == QUEUED:
            if (_num(r.get("next_attempt_ts")) or 0.0) <= now:
                rows.append(r)
        elif state == SENDING:
            lease = r.get("delivery_lease") or {}
            until = _num(lease.get("until_ts")) if isinstance(lease, dict) else None
            if until is not None and until <= now:
                rows.append(r)
    rows.sort(key=lambda r: _num(r.get("created_ts")) or 0.0)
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
            problem = _schema_problem(row, item)
            if problem:
                raise ValueError(
                    f"delivery {item} 行损坏（{problem}），拒绝在其上"
                    "做状态迁移；list/enqueue 会隔离它并留墓碑")
            fn(row)
            return _atomic(_rows_dir() / f"{item}.json", row)
        finally:
            FILELOCK.unlock(fh)


def _lease_until(row: dict) -> float:
    """读取当前发送租约到期时间；租约损坏按 0（视为已过期）。"""
    lease = row.get("delivery_lease") or {}
    if isinstance(lease, dict):
        return _num(lease.get("until_ts")) or 0.0
    return 0.0


def _mark_recovered_claim(row: dict) -> None:
    """过期 sending 被接管：打重复风险标记并累计恢复次数。"""
    row["duplicate_risk"] = True
    row["recovered_claims"] = int(
        _num(row.get("recovered_claims")) or 0) + 1
    row["duplicate_notice"] = DUPLICATE_NOTICE
    row["last_recovery_at"] = _now()


def _mark_clock_jump(row: dict, clock_jump: dict) -> None:
    """墙钟跳变只留痕，不改变 claim/退避状态机。"""
    if not clock_jump.get("detected"):
        return
    row["clock_jump_count"] = int(
        _num(row.get("clock_jump_count")) or 0) + 1
    row["last_clock_jump_at"] = _now()


def _mark_attempts_exhausted(row: dict) -> None:
    """claim 预增后仍达上限：转 dead 并清租约/发送时间。"""
    row.update(state=DEAD, dead_at=_now(), next_attempt_ts=0.0,
               last_error=str(row.get("last_error") or
                              "attempts 已达上限（claim 后未落账）")[:1000])
    row.pop("delivery_lease", None)
    row.pop("sending_at", None)


def _backoff_blocked(row: dict, state: str, now: float, force: bool) -> bool:
    """queued 且未强制、退避时间未到 → 本次 claim 应拒绝。"""
    return (state == QUEUED and not force
            and (_num(row.get("next_attempt_ts")) or 0.0) > now)


def claim(item: str, *, owner: str, ttl_s: float = 120.0,
          force: bool = False) -> dict | None:
    """原子取得发送租约并进入 `sending`；不可用返回 None。

    可接管的只有两类：`queued`（到退避点，或 `force=True`）与**租约过期的
    `sending`**（上一个发送者崩溃、结果未知）。后者接管时给行打
    `duplicate_risk=True` / `recovered_claims++` / `duplicate_notice`
    ——本次投递可能是重复，外部按 id 幂等去重。

    三条收紧（审计确认的毒行/绕退避窗口）：
    · **claim 即计一次 attempt**（预增）：发送后崩溃、租约到期重投
      也消耗配额，反复崩溃的毒行 attempts 单调增长、终会 dead，
      不再热重试永生。`mark_attempt` 不再重复计数；显式
      `release_claim`（确认没发）才退回这一次。
    · **尊重退避**：`next_attempt_ts` 未到默认拒绝 claim，自动与
      人工路径同口径；人工强制重投显式传 `force=True`。
    · attempts 已达上限（上次 claim 后崩溃）→ 本次 claim 直接转
      dead 并返回 None，不再多发一次。
    """
    claimed = False
    clock_jump = detect_wall_clock_jump()

    def apply(row):
        nonlocal claimed
        now = time.time()
        state = str(row.get("state") or "")
        until = _lease_until(row)
        recovered = False
        if state == SENDING:
            if until > now:
                return          # 别人正在发，租约未到期
            recovered = True    # 发送中崩溃：租约过期，结果未知
        elif state != QUEUED:
            return
        attempts = int(_num(row.get("attempts")) or 0)
        max_attempts = int(_num(row.get("max_attempts"))
                           or DEFAULT_MAX_ATTEMPTS)
        if recovered:
            _mark_recovered_claim(row)
        # 只留痕，不改变 claim/退避状态机；人工/对账可据此判断
        # next_attempt_ts 是否因墙钟回拨/跳变而失真。
        _mark_clock_jump(row, clock_jump)
        if attempts >= max_attempts:
            _mark_attempts_exhausted(row)
            return
        if _backoff_blocked(row, state, now, force):
            return
        row["attempts"] = attempts + 1
        row["state"] = SENDING
        row["sending_at"] = _now()
        row["delivery_lease"] = {
            "owner": str(owner), "token": uuid.uuid4().hex,
            "until_ts": now + max(5.0, ttl_s)}
        claimed = True

    row = _update(item, apply)
    return row if claimed else None


def _lease_ok(row: dict, token: str) -> bool:
    lease = row.get("delivery_lease") or {}
    if not token or not isinstance(lease, dict):
        return False
    return hmac.compare_digest(str(lease.get("token") or ""), str(token)) \
        and (_num(lease.get("until_ts")) or 0.0) >= time.time()


def release_claim(item: str, token: str = "") -> dict:
    """释放租约并退回 claim 预增的那一次 attempt（确认未发送）。"""
    def apply(row):
        if not token or not _lease_ok(row, token):
            return  # 空 token 不能清掉他人租约
        row.pop("delivery_lease", None)
        row.pop("sending_at", None)
        if row.get("state") == SENDING:
            row["state"] = QUEUED
        if row.get("state") == QUEUED:
            row["attempts"] = max(
                0, int(_num(row.get("attempts")) or 0) - 1)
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
        # 兼容旧行（queued + 有效租约）与新行（sending）。
        if row.get("state") not in (SENDING, QUEUED) \
                or not _lease_ok(row, lease_token):
            return False
        row.update(state=DELIVERED, delivered_at=_now(), last_error="",
                   next_attempt_ts=0.0, evidence=str(evidence or "")[:1000],
                   last_error_category="")
        row.pop("last_retry_after_s", None)
        row.pop("delivery_lease", None)
        row.pop("sending_at", None)
        return True
    return _update_applied(item, apply)


def mark_delivered(item: str, *, evidence: str = "", lease_token: str = "") -> dict:
    row, _ = _mark_delivered(item, evidence=evidence, lease_token=lease_token)
    return row


def try_mark_delivered(item: str, *, evidence: str = "",
                       lease_token: str = "") -> tuple[dict, bool]:
    return _mark_delivered(item, evidence=evidence, lease_token=lease_token)


def _mark_attempt(item: str, error: str, *, backoff_s: int | None = None,
                  lease_token: str = "",
                  error_category: str | None = None,
                  retry_after_s: float | None = None,
                  status_code: int | None = None,
                  headers=None,
                  error_obj=None) -> tuple[dict, bool]:
    classification = classify_delivery_error(
        error_obj if error_obj is not None else error,
        status_code=status_code, headers=headers,
        retry_after=retry_after_s, error_text=str(error or ""))
    category = error_category or classification["category"]
    server_delay = classification["retry_after_s"]
    if retry_after_s is not None and server_delay is None:
        server_delay = parse_retry_after(retry_after_s)

    def apply(row):
        if row.get("state") not in (SENDING, QUEUED) \
                or not _lease_ok(row, lease_token):
            return False
        # attempts 已在 claim 时预增，这里只落结果不重复计数；
        # 否则"claim 计数 + 失败计数"会让配额消耗翻倍。
        attempts = int(_num(row.get("attempts")) or 0)
        row["last_error"] = str(error or "")[:1000]
        row["last_error_category"] = str(category or "")
        if server_delay is not None:
            row["last_retry_after_s"] = float(server_delay)
        row.pop("delivery_lease", None)
        row.pop("sending_at", None)
        if category == ERROR_NON_RETRYABLE:
            # 4xx 鉴权/请求形状/不存在等错误重试不会改变结果，直接死信；
            # 仍保留 attempts/last_error 供人工排障与 redrive。
            row.update(state=DEAD, dead_at=_now(), dead_ts=time.time(),
                       next_attempt_ts=0.0)
            return True
        if attempts >= int(_num(row.get("max_attempts"))
                           or DEFAULT_MAX_ATTEMPTS):
            row.update(state=DEAD, dead_at=_now(), dead_ts=time.time(),
                       next_attempt_ts=0.0)
            return True
        if backoff_s is not None:
            delay = max(1, int(backoff_s))
        else:
            # 指数退避 + ±25% jitter：多行同时失败时不打在同一秒重试
            # （重试风暴）；上限仍夹在 3600s。显式 backoff_s 由调用方
            # 决定，不叠加 jitter（测试/人工退避要可预期）。
            base = min(3600, 60 * (2 ** max(0, attempts - 1)))
            delay = min(3600, max(1, int(round(
                base * random.uniform(0.75, 1.25)))))
        if category == ERROR_DELAYED and server_delay is not None:
            # 服务端明确给出 Retry-After 时，不被本地指数退避缩短。
            delay = max(delay, math.ceil(float(server_delay)))
        row["state"] = QUEUED
        row["next_attempt_ts"] = time.time() + max(1, int(delay))
        return True
    return _update_applied(item, apply)


def mark_attempt(item: str, error: str, *, backoff_s: int | None = None,
                 lease_token: str = "",
                 error_category: str | None = None,
                 retry_after_s: float | None = None,
                 status_code: int | None = None,
                 headers=None, error_obj=None) -> dict:
    row, _ = _mark_attempt(
        item, error, backoff_s=backoff_s, lease_token=lease_token,
        error_category=error_category, retry_after_s=retry_after_s,
        status_code=status_code, headers=headers, error_obj=error_obj)
    return row


def try_mark_attempt(item: str, error: str, *, backoff_s: int | None = None,
                     lease_token: str = "",
                     error_category: str | None = None,
                     retry_after_s: float | None = None,
                     status_code: int | None = None,
                     headers=None, error_obj=None) -> tuple[dict, bool]:
    return _mark_attempt(
        item, error, backoff_s=backoff_s, lease_token=lease_token,
        error_category=error_category, retry_after_s=retry_after_s,
        status_code=status_code, headers=headers, error_obj=error_obj)


def mark_dead(item: str, error: str, *, lease_token: str = "") -> dict:
    """把一行打成 dead。必须持有有效发送租约。

    旧签名无 token：任何调用方都能在别人发送途中把行打成 dead，
    发送方随后 mark_delivered 被 fencing 拒绝，回执实际发了却
    记 dead。兼容口径：仓内无旧调用方；外部调用方先 `claim`
    拿 token 再 mark_dead（人工处置同理，claim 即处置权）。
    无/错 token 一律抛 ValueError，不静默无-op。
    """
    applied = False

    def apply(row):
        nonlocal applied
        if row.get("state") not in (QUEUED, SENDING):
            return  # 已投递/已确认的回执不能被打成 dead
        if not _lease_ok(row, lease_token):
            raise ValueError(
                "mark_dead 需要有效 lease_token（先 claim 取得处置权）")
        row.update(state=DEAD, dead_at=_now(), dead_ts=time.time(),
                   last_error=str(error or "")[:1000],
                   next_attempt_ts=0.0)
        if not row.get("last_error_category"):
            row["last_error_category"] = ERROR_NON_RETRYABLE
        row.pop("delivery_lease", None)
        row.pop("sending_at", None)
        applied = True
    row = _update(item, apply)
    if not applied and row.get("state") in (QUEUED, SENDING):
        raise ValueError("mark_dead 未生效：租约无效或已过期")
    return row


def dead_letters(*, limit: int = 100) -> list[dict]:
    """死信列表（按 dead_at 倒序）：供运维查询/对账，不改变行状态。"""
    rows = list(state=DEAD, limit=max(1, int(limit)))
    rows.sort(key=lambda r: _num(r.get("dead_at")) or 0.0, reverse=True)
    return rows


def redrive(item: str, *, extra_attempts: int = 1) -> dict:
    """把 dead 行重放回 queued：保留原 attempts 历史，只新增若干次配额。

    仅 DEAD 可重放（其余状态抛 ValueError）。重放后立即可被 claim
    （next_attempt_ts=0）；原 attempts 保留不归零，因此下次 claim 计数
    继续递增；max_attempts 提到 attempts+extra_attempts 给重放机会，
    失败后仍会按既有阈值回到 DEAD。redrive_count/last_redrive_at 留痕。
    """
    extra = max(1, int(extra_attempts))

    def apply(row):
        if str(row.get("state") or "") != DEAD:
            raise ValueError(
                f"只有 dead 行可以重放（当前 state={row.get('state')}）")
        attempts = int(_num(row.get("attempts")) or 0)
        max_attempts = int(_num(row.get("max_attempts"))
                           or DEFAULT_MAX_ATTEMPTS)
        row["max_attempts"] = max(max_attempts, attempts) + extra
        row["state"] = QUEUED
        row["next_attempt_ts"] = 0.0
        row.pop("delivery_lease", None)
        row.pop("sending_at", None)
        row["redrive_count"] = int(_num(row.get("redrive_count")) or 0) + 1
        row["last_redrive_at"] = _now()
        if row.get("dead_at"):
            row["last_dead_at"] = row["dead_at"]
    return _update(item, apply)


def ack(item: str, *, by: str = "external-hermes") -> dict:
    def apply(row):
        if str(row.get("state") or "") != DELIVERED:
            raise ValueError("只有已投递的回执才能确认")
        row.update(state=ACKED, acked_at=_now(), acked_by=str(by or "")[:200])
    return _update(item, apply)


def sent_path(item: str) -> Path:
    item = str(item or "").strip()
    if len(item) != 16 or any(c not in "0123456789abcdef" for c in item):
        raise ValueError("delivery id 无效")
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
        if state in (QUEUED, SENDING):
            ts = _num(row.get("created_ts")) or 0.0
            oldest = ts if oldest is None else min(oldest, ts)
    out = {"total": sum(counts.values()), **counts}
    out["oldest_queued_at"] = (
        datetime.fromtimestamp(oldest).strftime("%Y-%m-%d %H:%M:%S")
        if oldest else "")
    out.update(dead_letter_metrics())
    out.update(clock_guard_status())
    return out


def prune(*, days: int = 30) -> int:
    """只清已确认/已死的旧行。坏行不删、不搬（留现场供人工处置，
    记进 corrupt_rows）；隔离动作归 list/enqueue 的扫描路径。"""
    cutoff = time.time() - max(1, int(days)) * 86400
    removed = 0
    directory = _rows_read()
    corrupt_rows.clear()
    if not directory.is_dir():
        return 0
    for path in sorted(directory.glob("*.json")):
        stem = path.stem
        try:
            row = _read(path)
            problem = _schema_problem(
                row, stem, allow_legacy_id=not _is_hex_id(stem))
        except SERDE.SerdeError as exc:  # noqa: swallow（坏行不删：prune 只清已确认/已死的旧行，坏行留现场）
            corrupt_rows.append({"path": str(path), "why": str(exc)})
            continue
        if problem:
            if _is_hex_id(stem) or str(row.get("id") or "") == stem:
                corrupt_rows.append({"path": str(path), "why": problem})
            continue
        if str(row.get("state") or "") not in {ACKED, DEAD}:
            continue
        if (_num(row.get("created_ts")) or 0.0) > cutoff:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed


__all__ = ["QUEUED", "SENDING", "DELIVERED", "ACKED", "DEAD",
           "ERROR_RETRYABLE", "ERROR_NON_RETRYABLE", "ERROR_DELAYED",
           "ack", "claim", "classify_delivery_error", "classify_error",
           "parse_retry_after", "detect_wall_clock_jump",
           "clock_guard_status", "dead_letter_metrics", "dead_letters",
           "release_claim", "delivery_id", "redrive", "due", "enqueue",
           "list", "load", "mark_attempt", "mark_dead", "mark_delivered",
           "prune", "root", "save_sent", "sent_path", "stats"]
