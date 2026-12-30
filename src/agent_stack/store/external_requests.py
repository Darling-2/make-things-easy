"""外部请求索引：request_id 与 Topic/回执地址的持久关联。

为什么不能继续只把 request_id 写进 Topic.tag
--------------------------------------------
同名目标会复用同一个 Topic；后来的请求会覆盖 tag 里的 request_id/reply_to。
终态回执若只读 tag，先提交的人就会丢通知。本模块把“请求身份”从 Topic 的
最新标签中拆出来：

    requests[request_id] = {topic, goal_sha256, reply_to, ...}
    topics[topic] = [request_id, ...]

索引位于 topics 根目录的单个 JSON 文件，不是 Topic 目录，因此不会被
TopicStore.list() 误当成项目。更新使用进程内锁 + 跨进程文件锁 + 原子替换。
"""
from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.contracts.values import goal_sha256
from agent_stack.ports import filelock as FILELOCK
from agent_stack.store.jsonio import atomic_json

INDEX_FILE = "external-requests.json"
MAX_REQUEST_ID = 200
MAX_REPLY_TO = 400
MAX_SUBMITTED_BY = 200
_LOCK = threading.RLock()

#: 记录类型标记（第九批 serde 逐面迁移）：索引文件与每行请求都带
#: ``_record_type``；旧格式无标记兼容读但同样过校验，坏行/坏形状
#: SerdeError fail-closed，拒绝覆盖（与原 RuntimeError 同口径，
#: 只是换成统一的记录校验错误类型）。
INDEX_RECORD = "external_requests.v1"
REQUEST_RECORD = "external_request.v1"

SERDE.register_record(REQUEST_RECORD, SERDE.field_validator(
    str_fields=("request_id", "request_key", "topic", "goal_sha256",
                "reply_to", "submitted_by"),
    bool_fields=("legacy",)))


def _validate_index(d: dict) -> None:
    SERDE.field_validator(int_fields=("version",),
                          dict_fields=("requests", "topics"))(d)
    for key, row in (d.get("requests") or {}).items():
        SERDE.check_record(REQUEST_RECORD, row,
                           where=f"requests[{key!r}]")
    for topic, ids in (d.get("topics") or {}).items():
        if not isinstance(ids, list) or not all(
                isinstance(x, str) for x in ids):
            raise ValueError(f"topics[{topic!r}] 不是 str list：{ids!r}")


SERDE.register_record(INDEX_RECORD, _validate_index)


def goal_digest(goal: str) -> str:
    return goal_sha256(goal)


def _path(store) -> Path:
    return Path(store.root) / INDEX_FILE


def _empty() -> dict:
    return {"version": 1, "requests": {}, "topics": {}}


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        # 坏索引不能被当成“没有请求”后直接覆盖：那会让全部外部回执失联。
        # 交由调用方 fail-closed，人工修复后再恢复提交。
        raise SERDE.SerdeError(
            f"外部请求索引不可读，拒绝覆盖：{path}：{exc}") from exc
    except ValueError as exc:
        raise SERDE.SerdeError(
            f"外部请求索引坏 JSON，拒绝覆盖：{path}：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("requests"), dict) \
            or not isinstance(data.get("topics"), dict):
        raise SERDE.SerdeError(f"外部请求索引形状非法：{path}")
    return SERDE.check_record(INDEX_RECORD, data, where=str(path))


@contextmanager
def locked(store):
    """串行化“查重 + 创建/复用 Topic + 登记”的完整临界区。

    进程内 RLock 补足 Windows msvcrt 对同进程线程语义的差异；文件锁负责
    不同 CLI/网关进程。异常退出时不写回，避免 Topic 尚未创建就留下映射。
    """
    path = _path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with _LOCK:
        with open(lock_path, "a+", encoding="utf-8") as fh:
            FILELOCK.lock(fh)
            try:
                data = _read(path)
                yield data
                # 写前整表校验+打标记（含旧行补标记）；校验不过不落盘。
                data["requests"] = {
                    k: SERDE.stamp_record(REQUEST_RECORD, row,
                                          where=f"requests[{k!r}]")
                    for k, row in (data.get("requests") or {}).items()}
                atomic_json(path, SERDE.stamp_record(
                    INDEX_RECORD, data, where=str(path)))
            finally:
                FILELOCK.unlock(fh)


def request_key(request_id: str) -> str:
    """完整 ID 的稳定内部键；旧短 ID 仍用原文，避免升级后找不到旧记录。"""
    rid = str(request_id or "").strip()
    if not rid:
        return ""
    if len(rid) <= MAX_REQUEST_ID:
        return rid
    return "sha256:" + hashlib.sha256(rid.encode("utf-8")).hexdigest()


def validate(request_id: str, reply_to: str = "", submitted_by: str = "") -> str:
    """拒绝会被静默截断的身份/路由字段，返回规范化 request_id。"""
    rid = str(request_id or "").strip()
    if len(rid) > 4096:
        raise ValueError("request_id 过长（上限 4096 字符），拒绝截断身份")
    if len(str(reply_to or "")) > MAX_REPLY_TO:
        raise ValueError(f"reply_to 过长（上限 {MAX_REPLY_TO} 字符）")
    if len(str(submitted_by or "")) > MAX_SUBMITTED_BY:
        raise ValueError(f"submitted_by 过长（上限 {MAX_SUBMITTED_BY} 字符）")
    return rid


def get(data: dict, request_id: str) -> dict | None:
    rid = str(request_id or "").strip()
    if not rid:
        return None
    requests = data.get("requests") or {}
    row = requests.get(request_key(rid))
    if row is None and request_key(rid) != rid:
        row = requests.get(rid[:MAX_REQUEST_ID])
    return dict(row) if isinstance(row, dict) else None


def add(data: dict, *, request_id: str, topic: str, goal: str,
        reply_to: str = "", submitted_by: str = "") -> dict:
    """登记新请求；调用方必须已持有 locked() 并完成冲突检查。"""
    rid = validate(request_id, reply_to, submitted_by)
    if not rid:
        raise ValueError("request_id 不能为空")
    key = request_key(rid)
    old = get(data, rid)
    if old is not None:
        return old
    row = {
        "request_id": rid,
        "request_key": key,
        "topic": str(topic),
        "goal_sha256": goal_digest(goal),
        "reply_to": str(reply_to or ""),
        "submitted_by": str(submitted_by or ""),
    }
    data.setdefault("requests", {})[key] = row
    topics = data.setdefault("topics", {})
    ids = topics.setdefault(str(topic), [])
    if key not in ids:
        ids.append(key)
    return row


def legacy_key(topic: str, reply_to: str) -> str:
    """匿名/旧请求的稳定身份；同一接收方的连续提交视为同一通知对象。"""
    return "legacy:reply:" + hashlib.sha256(
        f"{topic}|{reply_to}".encode("utf-8")).hexdigest()


def add_legacy_reply(data: dict, *, topic: str, goal: str, reply_to: str,
                     submitted_by: str = "") -> dict | None:
    """为旧 tag 中只有 reply_to 的请求保留独立通知地址。"""
    reply_to = str(reply_to or "")
    if not reply_to:
        return None
    key = legacy_key(topic, reply_to)
    old = (data.get("requests") or {}).get(key)
    if isinstance(old, dict):
        return dict(old)
    row = {"request_id": "", "request_key": key, "topic": str(topic),
           "goal_sha256": goal_digest(goal), "reply_to": reply_to,
           "submitted_by": str(submitted_by or "")[:MAX_SUBMITTED_BY],
           "legacy": True}
    data.setdefault("requests", {})[key] = row
    ids = data.setdefault("topics", {}).setdefault(str(topic), [])
    if key not in ids:
        ids.append(key)
    return row


def find(store, request_id: str) -> dict | None:
    """只读查询单个 request_id；索引不存在视为从未受理。"""
    rid = str(request_id or "").strip()
    path = _path(store)
    if not rid or not path.exists():
        return None
    return get(_read(path), rid)


def for_topic(store, topic: str) -> list[dict]:
    """返回 Topic 的全部请求；索引不存在/为空时返回 []。

    损坏索引在这里同样 fail-closed：回执缺失不能伪装成“没有外部请求”。
    """
    path = _path(store)
    if not path.exists():
        return []
    data = _read(path)
    ids = (data.get("topics") or {}).get(str(topic)) or []
    out = []
    seen: set[str] = set()
    for rid in ids:
        # topics[] 既可能存内部 key，也可能存旧版完整短 ID；优先按 key 查，
        # 再走兼容 get，避免长 ID 哈希化后查不到。
        row = (data.get("requests") or {}).get(str(rid))
        if not isinstance(row, dict):
            row = get(data, str(rid))
        if row and str(row.get("topic") or "") == str(topic):
            identity = str(row.get("request_key") or rid)
            if identity not in seen:
                seen.add(identity)
                out.append(dict(row))
    return out


__all__ = ["INDEX_FILE", "MAX_REQUEST_ID", "MAX_REPLY_TO", "MAX_SUBMITTED_BY",
           "goal_digest", "request_key", "legacy_key", "validate", "locked", "get", "find",
           "add", "add_legacy_reply", "for_topic"]
