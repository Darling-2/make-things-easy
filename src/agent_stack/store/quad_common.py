"""Quad store 的低层公共件：记录校验、指纹与预留租约判定。

这些函数不依赖 `QuadStore` 实例，供 `store/quad.py` 及其子域 mixin
共享；从 `agent_stack.store.quad` 继续可导入同名符号（兼容旧引用）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from agent_stack.contracts import serde as SERDE
from agent_stack.contracts.unit import QuadUnit


_ID = re.compile(r"^[A-Za-z0-9_-]+$")

#: 记录类型标记（第八批 serde 逐面迁移）：unit.json 新写带
#: ``_record_type``，旧格式兼容读但过校验（枚举/容器 from_dict 已查，
#: 这里补 str/int/bool 字段类型——rev="x" 以前能读进来到 CAS 才炸）。
UNIT_RECORD = "quad_unit.v1"


def _validate_unit(d: dict) -> None:
    SERDE.field_validator(
        str_fields=("unit_id", "topic_id", "goal", "session_affinity",
                    "mode", "worktree", "failure_reason", "pause_id",
                    "active_attempt_id", "superseded_by", "last_infra_at",
                    "execution_mode", "phase_mode"),
        int_fields=("rev", "created_seq", "epoch", "infra_streak"),
        bool_fields=("macro_subdivision_used", "replan_pending"),
    )(d)
    if d.get("parent_id") is not None and \
            not isinstance(d.get("parent_id"), str):
        raise ValueError(f"字段 parent_id 不是 str/None：{d['parent_id']!r}")
    QuadUnit.from_dict(d)  # 枚举域 + 容器形状（既有校验，复用不重写）


SERDE.register_record(UNIT_RECORD, _validate_unit)

#: 预算预留租约 TTL：派发（会话/LLM/审查）正常远短于此；超过即视为
#: owner 已死或失联，预留可回收。回收时按估算 token 入账（fail-closed：
#: 反复杀进程不能成为绕过 token 上限的通道），calls 预留时已入账。
RESERVATION_TTL_S = 2 * 3600.0
#: 已结算预留 id 的保留上限（幂等判重用），超出丢最旧。
_SETTLED_KEEP = 512


def _pid_alive(pid: object) -> bool:
    """owner pid 是否还活着。判不了（非 POSIX/形状坏）按活着处理，
    只靠 TTL 回收——宁可晚回收，不误杀在飞派发的预留。"""
    try:
        pid_i = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    if pid_i <= 0 or pid_i == os.getpid() or os.name != "posix":
        return True
    try:
        os.kill(pid_i, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _reservation_expired(entry: dict, now_ts: float) -> bool:
    """预留租约是否过期（TTL 或 owner 进程已死）。

    时钟假设：`created_at` 与 `now_ts` 都是 wall clock（time.time()）。
    NTP 回拨会造成负年龄——这里夹到 0，不因回拨误判提前过期；向前跳跃
    仍可能提前触发 TTL（已知取舍：跨进程无法读单调钟；owner_pid 存活 +
    续期/结算在正常路径下很快释放）。PID 复用导致的延迟回收交给 TTL。
    """
    try:
        created = float(entry.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0.0
    age = max(0.0, float(now_ts) - created) if created > 0 else 0.0
    if created > 0 and age > RESERVATION_TTL_S:
        return True
    return not _pid_alive(entry.get("owner_pid"))


def _prune_settled(settled: dict) -> dict:
    if len(settled) <= _SETTLED_KEEP:
        return settled
    items = sorted(settled.items(),
                   key=lambda kv: float((kv[1] or {}).get("at") or 0)
                   if isinstance(kv[1], dict) else 0.0)
    return dict(items[-_SETTLED_KEEP:])


def _json_fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()
