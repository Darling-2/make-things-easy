"""session_history —— 给无状态外部驱动接上可续跑对话项存储。

外部驱动（http/api/mailbox）的续跑靠对方运行时给的 session_id
（RunRequest.resume）；对方不给、或给了但重启就丢时，下一轮就是
失忆新开。本包装层把 `store/session_items.py`（Session 四方法
协议 + 完整性校验）接在驱动外侧：

  · 开关：驱动 opts 里 `session_items: true`（或给路径字符串）
    才启用，默认关、关时与未接线逐字节一致；
  · 会话键：req.resume 非空用它（对方运行时持有状态时只记录
    不回放，避免历史喂两遍）；为空用 `topic:key:role` 槽位键，
    下一轮同槽位读回历史拼进提示词前缀；
  · 历史完整性校验失败（篡改/损坏）→ 本轮明确失败、不调用驱动，
    绝不把坏历史喂给模型；
  · 每轮成功后追加 user/assistant 两项（驱动交回 conversation
    时以它为准），失败轮次不入历史（错误回复不是对话事实）。
"""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from agent_stack.agents.drivers.base import RunRequest, RunResult
from agent_stack.store.session_items import SessionIntegrityError, SessionItems

_HISTORY_HEAD = "【此前对话（系统保存的历史，仅供续跑参考）】"


def _default_path() -> Path:
    env = os.environ.get("AGENT_STACK_SESSION_ITEMS_DB", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".agent-stack" / "session-items.db"


def session_key(req: RunRequest) -> str:
    if req.resume:
        return f"resume:{req.resume}"
    return f"slot:{req.topic}:{req.key}:{req.role}"


def render_history(items: list[dict]) -> str:
    lines = [_HISTORY_HEAD]
    for item in items:
        role = str(item.get("role") or "?")
        content = str(item.get("content") or "")
        if content:
            lines.append(f"[{role}] {content}")
    return "\n".join(lines)


class SessionHistoryDriver:
    """包装任意 Driver，附加对话项存取。name 透传内层驱动。"""

    def __init__(self, inner, path: Path | str | None = None, *,
                 max_items: int | None = None):
        self.inner = inner
        self.name = getattr(inner, "name", "driver")
        self.path = Path(path) if path else _default_path()
        self.max_items = max_items

    def run(self, req: RunRequest) -> RunResult:
        store = SessionItems(session_key(req), self.path,
                             max_items=self.max_items)
        try:
            try:
                items = store.get_items()
            except SessionIntegrityError as exc:
                return RunResult(
                    rc=1, error=f"会话历史完整性校验失败，拒绝续跑：{exc}",
                    meta={"session_items": "integrity_error"})
            effective = req
            replayed = 0
            if items and not req.resume:
                replayed = len(items)
                effective = replace(
                    req, prompt=render_history(items) + "\n\n" + req.prompt)
            result = self.inner.run(effective)
            if result.ok:
                if result.conversation:
                    store.add_items([dict(c) for c in result.conversation
                                     if isinstance(c, dict)])
                else:
                    store.add_items([
                        {"role": "user", "content": req.prompt},
                        {"role": "assistant", "content": result.out},
                    ])
            result.meta = {**result.meta,
                           "session_items_replayed": replayed,
                           "session_items_total": store.count()}
            return result
        finally:
            store.close()


def maybe_wrap(driver, opts: dict):
    """opts.session_items 为真才包装；字符串值当 db 路径。"""
    flag = (opts or {}).get("session_items")
    if not flag:
        return driver
    path = flag if isinstance(flag, str) and flag not in ("true", "1") else None
    return SessionHistoryDriver(driver, path)


__all__ = ["SessionHistoryDriver", "maybe_wrap", "render_history",
           "session_key"]
