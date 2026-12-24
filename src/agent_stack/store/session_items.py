"""session_items —— 可续跑的对话项存储（Session 四方法协议）。

设计借 OpenAI Agents SDK 的 Sessions（MIT）：`get_items / add_items /
pop_item / clear_session` 四个方法就是全部协议面，Runner 每轮把历史
读出来拼进上下文、把新项追加回去。本模块用标准库 sqlite3 实现同一
形状，零第三方依赖；条目是任意 JSON 可序列化 dict（消息/工具调用/
工具结果都行），本层不解释条目语义。

与 `store/transcripts.py` 的分工（别混）：
  · transcripts 是**审计转录**：只追加、脱敏、截断、带产物捕获，
    给人复盘和控制台看，写失败不许拖垮会话（永不抛）。
  · session_items 是**工作记忆**：给下一轮续跑读的，必须原样往返；
    读到坏数据宁可明确报错，也不能把篡改/损坏的历史悄悄喂给模型。

完整性：Agents SDK 文档自承其 SQLiteSession 不防篡改（能写库文件
就能改历史）。本项目补上：每条存 sha256(session_id + seq + payload)，
读（get/pop）时逐条校验，不符抛 `SessionIntegrityError` 且不返回
任何条目、不删除坏行（留现场供取证）。注意这是**篡改可检测**，
不是加密：能改库的人也能重算哈希；它防的是静默损坏与顺手改写，
不防有完整文件系统权限的攻击者——那是沙箱与文件权限的职责。

条数上限：`max_items` 给出时 add 后裁掉最旧的，只保留最近 N 条
（上下文窗口装不下无限历史，裁剪必须发生在存储层而不是靠调用方
记得）。`max_items=None` 表示不裁剪，调用方自担膨胀。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

DEFAULT_MAX_ITEMS = 500


class SessionIntegrityError(RuntimeError):
    """会话项校验失败：历史被篡改或损坏，拒绝继续使用。"""


def _canonical(item: dict) -> str:
    return json.dumps(item, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _digest(session_id: str, seq: int, payload: str) -> str:
    h = hashlib.sha256()
    h.update(session_id.encode("utf-8"))
    h.update(b"\x00")
    h.update(str(seq).encode("ascii"))
    h.update(b"\x00")
    h.update(payload.encode("utf-8"))
    return h.hexdigest()


class SessionItems:
    """一个 session 的对话项存储。同一 db 文件可放多个 session，
    按 session_id 严格隔离（seq、裁剪、清空都只作用于本 session）。"""

    def __init__(self, session_id: str, path: Path | str, *,
                 max_items: int | None = DEFAULT_MAX_ITEMS):
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        if max_items is not None and int(max_items) <= 0:
            raise ValueError("max_items 必须为正整数或 None（不裁剪）")
        self.session_id = sid
        self.path = Path(path)
        self.max_items = None if max_items is None else int(max_items)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.path), timeout=10.0,
                                   check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=10000")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS session_items ("
            " session_id TEXT NOT NULL,"
            " seq INTEGER NOT NULL,"
            " payload TEXT NOT NULL,"
            " sha256 TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " PRIMARY KEY (session_id, seq))")
        self._db.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:  # noqa: swallow（权限收紧失败不阻断存储，目录权限仍是主防线）
            pass

    # -- 内部 ------------------------------------------------------------
    def _verify(self, seq: int, payload: str, digest: str) -> dict:
        if _digest(self.session_id, seq, payload) != digest:
            raise SessionIntegrityError(
                f"session {self.session_id!r} 第 {seq} 条校验失败："
                "历史可能被篡改或损坏，拒绝返回")
        try:
            item = json.loads(payload)
        except ValueError as exc:
            raise SessionIntegrityError(
                f"session {self.session_id!r} 第 {seq} 条不是合法 JSON"
            ) from exc
        if not isinstance(item, dict):
            raise SessionIntegrityError(
                f"session {self.session_id!r} 第 {seq} 条不是对象")
        return item

    # -- 四方法协议 --------------------------------------------------------
    def get_items(self, limit: int | None = None) -> list[dict]:
        """按时间顺序返回条目；给 limit 时只返回最近 limit 条。

        任一条校验失败整批抛错、一条不返回——半份被篡改的历史
        比没有历史更危险。
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT seq, payload, sha256 FROM session_items"
                " WHERE session_id=? ORDER BY seq",
                (self.session_id,)).fetchall()
        items = [self._verify(seq, payload, digest)
                 for seq, payload, digest in rows]
        if limit is not None:
            n = int(limit)
            if n <= 0:
                return []
            items = items[-n:]
        return items

    def add_items(self, items: list[dict]) -> int:
        """追加条目并按 max_items 裁剪最旧的。返回实际追加条数。

        条目必须是 JSON 可序列化的 dict；形状不对当场 ValueError，
        不写一半（整批一个事务）。
        """
        batch = list(items or [])
        payloads: list[str] = []
        for item in batch:
            if not isinstance(item, dict):
                raise ValueError(f"会话项必须是 dict，收到 {type(item).__name__}")
            try:
                payloads.append(_canonical(item))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"会话项不可 JSON 序列化：{exc}") from exc
        if not payloads:
            return 0
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            cur = self._db.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                row = cur.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM session_items"
                    " WHERE session_id=?", (self.session_id,)).fetchone()
                seq = int(row[0])
                for payload in payloads:
                    seq += 1
                    cur.execute(
                        "INSERT INTO session_items"
                        " (session_id, seq, payload, sha256, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (self.session_id, seq, payload,
                         _digest(self.session_id, seq, payload), now))
                if self.max_items is not None:
                    cur.execute(
                        "DELETE FROM session_items WHERE session_id=?"
                        " AND seq NOT IN (SELECT seq FROM session_items"
                        "  WHERE session_id=? ORDER BY seq DESC LIMIT ?)",
                        (self.session_id, self.session_id, self.max_items))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return len(payloads)

    def pop_item(self) -> dict | None:
        """弹出并返回最近一条；空 session 返回 None。

        校验失败抛错且**不删除**坏行——pop 不是销毁证据的后门。
        """
        with self._lock:
            row = self._db.execute(
                "SELECT seq, payload, sha256 FROM session_items"
                " WHERE session_id=? ORDER BY seq DESC LIMIT 1",
                (self.session_id,)).fetchone()
            if row is None:
                return None
            seq, payload, digest = row
            item = self._verify(seq, payload, digest)
            self._db.execute(
                "DELETE FROM session_items WHERE session_id=? AND seq=?",
                (self.session_id, seq))
            self._db.commit()
            return item

    def clear_session(self) -> int:
        """清空本 session 全部条目，返回删除条数。不影响其他 session。"""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM session_items WHERE session_id=?",
                (self.session_id,))
            self._db.commit()
            return int(cur.rowcount or 0)

    # -- 辅助 --------------------------------------------------------------
    def count(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM session_items WHERE session_id=?",
                (self.session_id,)).fetchone()
        return int(row[0])

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> "SessionItems":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


__all__ = ["DEFAULT_MAX_ITEMS", "SessionIntegrityError", "SessionItems"]
