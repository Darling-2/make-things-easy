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

上限保护（第四十二批评估结论：**不接 ledger_rotation 文件轮转**）：
session_items 是 SQLite 状态库不是只追加账本——多 session 共用
一个 db 文件 + WAL + 长连接，改名归档会把其他 session 一起搬走、
已打开连接继续写旧 inode、新连接建空库，seq 与隔离语义当场破裂；
跨段读要多库合并排序校验，复杂度与收益不成比例。sha256 只绑
session_id+seq+payload、与文件位置无关，完整性本身不是障碍；
真正的障碍是语义：这是工作记忆，轮转清理等于静默丢可续跑历史，
而账本轮转丢的只是计数覆盖窗口。正确的有界形态是存储层裁剪：

  · `max_items`（默认 500）：add 后裁掉最旧的，只保留最近 N 条；
  · `max_bytes`（默认 8 MiB，与账本轮转字节阈值同量级）：本
    session payload 字节合计超限裁最旧的；单条本身超限当场
    ValueError 整批不写（截断会破坏原样往返，拒绝比半份强）；
  · `max_sessions`（默认 1000）：db 内 session 数超限时在 add
    时淘汰最久未更新的其他 session（永不淘汰当前 session），
    淘汰名单记 `last_evicted_sessions` 留痕不静默——保留窗口
    即续跑窗口，被淘汰的旧会话下一轮失忆重开，与账本轮转
    保留段同取舍；
  · 三个上限显式传 None = 该维不设限，调用方自担膨胀（opt-out
    必须显式，生产包装层默认不再传 None 绕过默认上限）；
  · 裁剪/淘汰删行后 incremental_vacuum 回收页，文件不只涨不缩；
    `stats()` 给 doctor/控制台读 session 数/条数/字节真数。

淘汰/裁剪计数持久化（第四十四批）：库内 `session_items_meta`
表记累计淘汰 session 数/淘汰条目数/裁剪条目数/裁剪 payload
字节数，add 事务内与删行同账（回滚一起回滚，计数不虚增）；
`stats()` 与 doctor 只读面可读。旧库（无 meta 表）首次经
本类打开时自动迁移建表，计数从迁移时点起算
（`counters_since` 明示，迁移前历史淘汰无从追溯，不冒充
全历史）；doctor 只读不迁移，无 meta 表时计数写 null。
clear_session/pop_item 是显式操作不计入裁剪/淘汰。计数是
运维统计不是完整性证据：能写库的人能改计数，与 sha256
同口径只防静默损坏。

存量库 auto_vacuum 迁移（第四十六批）：新库建表前声明
INCREMENTAL 直接生效；存量库（auto_vacuum=NONE/FULL）只声明
pragma 不生效、incremental_vacuum 空转，必须 VACUUM 重写
一次才启用。VACUUM 是全库重写（大库耗时、需独占），**默认
不自动做**：构造器永不 VACUUM，显式维护入口
`migrate_auto_vacuum()`（CLI `scripts/session-vacuum.py`，
无 `--yes` 只 dry-run 报告）才执行。失败不丢数据：迁移前
integrity_check + 逐行 sha256 核对、默认先落一份备份副本
（0600）并核对、VACUUM 本身原子（被写锁挡下时原库不动）、
迁移后复核 auto_vacuum/行数/逐行 sha256；任一步失败明确
报告且不冒充已迁移。应在停写窗口跑（关掉长连接驱动），
活跃写者会让 VACUUM 报 locked 而不是半迁移。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

DEFAULT_MAX_ITEMS = 500
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_SESSIONS = 1000

#: 淘汰/裁剪累计计数键（meta 表，doctor 与 stats 共用单一事实源）。
SESSION_COUNTER_KEYS = ("evicted_sessions_total",
                        "evicted_items_total",
                        "trimmed_items_total",
                        "trimmed_payload_bytes_total")
_META_TABLE = "session_items_meta"


class SessionIntegrityError(RuntimeError):
    """会话项校验失败：历史被篡改或损坏，拒绝继续使用。"""


def _canonical(item: dict) -> str:
    return json.dumps(item, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _counter_value(raw) -> int | None:
    """meta 计数解析：非负整数真数，缺失/形状坏写 None。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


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
                 max_items: int | None = DEFAULT_MAX_ITEMS,
                 max_bytes: int | None = DEFAULT_MAX_BYTES,
                 max_sessions: int | None = DEFAULT_MAX_SESSIONS):
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        for name, value in (("max_items", max_items),
                            ("max_bytes", max_bytes),
                            ("max_sessions", max_sessions)):
            if value is not None and (isinstance(value, bool)
                                      or int(value) <= 0):
                raise ValueError(f"{name} 必须为正整数或 None（不设限）")
        self.session_id = sid
        self.path = Path(path)
        self.max_items = None if max_items is None else int(max_items)
        self.max_bytes = None if max_bytes is None else int(max_bytes)
        self.max_sessions = (None if max_sessions is None
                             else int(max_sessions))
        #: 最近一次 add 淘汰的 session 名单（留痕，调用方可进 meta）。
        self.last_evicted_sessions: list[str] = []
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.path), timeout=10.0,
                                   check_same_thread=False)
        # 增量 vacuum 须在建表前声明（已有库下次 VACUUM 后生效）：
        # 裁剪/淘汰删行后回收页，文件不只涨不缩。
        self._db.execute("PRAGMA auto_vacuum=INCREMENTAL")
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
        self._migrate_meta()
        self._db.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:  # noqa: swallow（权限收紧失败不阻断存储，目录权限仍是主防线）
            pass

    # -- 内部 ------------------------------------------------------------
    def _migrate_meta(self) -> None:
        """淘汰/裁剪计数 meta 表迁移：旧库无表时建表并种子
        计数 0 + counters_since=迁移时点；已有表不动（缺键
        不补 0 冒充，stats/doctor 读到缺键写 None 明示）。
        并发首开靠 INSERT OR IGNORE，先到者定 counters_since。"""
        exists = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name=?", (_META_TABLE,)).fetchone()
        self._db.execute(
            f"CREATE TABLE IF NOT EXISTS {_META_TABLE} ("
            " key TEXT PRIMARY KEY,"
            " value TEXT NOT NULL)")
        if exists:
            return
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        seeds = [(key, "0") for key in SESSION_COUNTER_KEYS]
        seeds.append(("counters_since", now))
        seeds.append(("meta_schema_version", "1"))
        self._db.executemany(
            f"INSERT OR IGNORE INTO {_META_TABLE} (key, value)"
            " VALUES (?, ?)", seeds)

    def _bump_counters(self, cur, deltas: dict) -> None:
        """add 事务内累计计数（与删行同事务，回滚一起回滚）。"""
        for key, delta in deltas.items():
            if not delta:
                continue
            cur.execute(
                f"INSERT INTO {_META_TABLE} (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=CAST("
                "CAST(value AS INTEGER)"
                " + CAST(excluded.value AS INTEGER) AS TEXT)",
                (key, str(int(delta))))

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

    def _trim_bytes(self, cur) -> tuple[int, int]:
        """本 session payload 字节合计超 max_bytes 时裁最旧的。

        单条已在入参校验不超限，故最新一条永远留得住；裁剪只
        删整行、剩余行 sha256 不变，完整性口径不受影响。
        返回 (裁剪条数, 裁剪 payload 字节数) 供计数落账。
        """
        rows = cur.execute(
            "SELECT seq, LENGTH(CAST(payload AS BLOB)) FROM session_items"
            " WHERE session_id=? ORDER BY seq",
            (self.session_id,)).fetchall()
        total = sum(int(n) for _, n in rows)
        drop: list[tuple[int, int]] = []
        for seq, n in rows:
            if total <= self.max_bytes:
                break
            drop.append((int(seq), int(n)))
            total -= int(n)
        for seq, _n in drop:
            cur.execute(
                "DELETE FROM session_items WHERE session_id=? AND seq=?",
                (self.session_id, seq))
        return len(drop), sum(n for _seq, n in drop)

    def _evict_sessions(self, cur) -> tuple[int, int]:
        """db 内 session 数超 max_sessions 时淘汰最久未更新的其他
        session（按其最新行 created_at，次序 session_id 定序）。
        当前 session 永不淘汰；名单记 last_evicted_sessions。
        返回 (淘汰 session 数, 淘汰条目数) 供计数落账。"""
        rows = cur.execute(
            "SELECT session_id, MAX(created_at) FROM session_items"
            " GROUP BY session_id").fetchall()
        excess = len(rows) - self.max_sessions
        if excess <= 0:
            return 0, 0
        others = sorted((str(sid), str(ts or "")) for sid, ts in rows
                        if str(sid) != self.session_id)
        others.sort(key=lambda kv: (kv[1], kv[0]))
        evicted_items = 0
        for sid, _ts in others[:excess]:
            cur.execute(
                "DELETE FROM session_items WHERE session_id=?", (sid,))
            evicted_items += int(cur.rowcount or 0)
            self.last_evicted_sessions.append(sid)
        return len(self.last_evicted_sessions), evicted_items

    def _vacuum_some(self) -> None:
        try:
            self._db.execute("PRAGMA incremental_vacuum(64)")
            self._db.commit()
        except sqlite3.Error:  # noqa: swallow（页回收失败不拖垮已落账的追加，下次再回收）
            pass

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
                payload = _canonical(item)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"会话项不可 JSON 序列化：{exc}") from exc
            if (self.max_bytes is not None
                    and len(payload.encode("utf-8")) > self.max_bytes):
                raise ValueError(
                    f"单条会话项 {len(payload.encode('utf-8'))} 字节"
                    f"超过 max_bytes={self.max_bytes}，整批拒绝不写"
                    "（截断会破坏原样往返）")
            payloads.append(payload)
        if not payloads:
            return 0
        self.last_evicted_sessions = []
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
                trimmed_items = 0
                trimmed_bytes = 0
                if self.max_items is not None:
                    doomed = cur.execute(
                        "SELECT COUNT(*), COALESCE(SUM(LENGTH("
                        "CAST(payload AS BLOB))), 0)"
                        " FROM session_items WHERE session_id=?"
                        " AND seq NOT IN (SELECT seq FROM session_items"
                        "  WHERE session_id=? ORDER BY seq DESC LIMIT ?)",
                        (self.session_id, self.session_id,
                         self.max_items)).fetchone()
                    cur.execute(
                        "DELETE FROM session_items WHERE session_id=?"
                        " AND seq NOT IN (SELECT seq FROM session_items"
                        "  WHERE session_id=? ORDER BY seq DESC LIMIT ?)",
                        (self.session_id, self.session_id, self.max_items))
                    trimmed_items += int(doomed[0])
                    trimmed_bytes += int(doomed[1])
                if self.max_bytes is not None:
                    n_items, n_bytes = self._trim_bytes(cur)
                    trimmed_items += n_items
                    trimmed_bytes += n_bytes
                evicted_sessions = 0
                evicted_items = 0
                if self.max_sessions is not None:
                    evicted_sessions, evicted_items = \
                        self._evict_sessions(cur)
                self._bump_counters(cur, {
                    "evicted_sessions_total": evicted_sessions,
                    "evicted_items_total": evicted_items,
                    "trimmed_items_total": trimmed_items,
                    "trimmed_payload_bytes_total": trimmed_bytes})
                self._db.commit()
                self._vacuum_some()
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
    def stats(self) -> dict:
        """上限面真数：本 session 与全库的条数/字节/session 数、
        db 文件字节（主文件+WAL/SHM），及 meta 表累计淘汰/裁剪
        计数（counters_since 起算）。读不到文件大小写 None 不写
        0；计数键缺失/形状坏写 None 不冒充 0。"""
        with self._lock:
            mine = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH("
                "CAST(payload AS BLOB))), 0) FROM session_items"
                " WHERE session_id=?", (self.session_id,)).fetchone()
            total = self._db.execute(
                "SELECT COUNT(DISTINCT session_id), COUNT(*),"
                " COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0)"
                " FROM session_items").fetchone()
            meta: dict = {}
            if self._db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name=?", (_META_TABLE,)).fetchone():
                meta = {str(k): v for k, v in self._db.execute(
                    f"SELECT key, value FROM {_META_TABLE}").fetchall()}
            row = self._db.execute("PRAGMA auto_vacuum").fetchone()
            auto_vacuum = int(row[0]) if row else None
        file_bytes: int | None = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                file_bytes += Path(str(self.path) + suffix).stat().st_size
            except FileNotFoundError:  # noqa: swallow（WAL/SHM 不存在是正常态）
                continue
            except OSError:  # noqa: swallow（大小读不到写 None 不冒充 0）
                file_bytes = None
                break
        counters = {key: _counter_value(meta.get(key))
                    for key in SESSION_COUNTER_KEYS}
        since = meta.get("counters_since")
        return {"session_id": self.session_id,
                "items": int(mine[0]), "payload_bytes": int(mine[1]),
                "sessions": int(total[0]), "total_items": int(total[1]),
                "total_payload_bytes": int(total[2]),
                "db_file_bytes": file_bytes,
                # 2=INCREMENTAL 才自动回收页；存量库 0/1 需显式
                # migrate_auto_vacuum() 迁移（构造器不自动 VACUUM）。
                "auto_vacuum": auto_vacuum,
                "max_items": self.max_items,
                "max_bytes": self.max_bytes,
                "max_sessions": self.max_sessions,
                **counters,
                "counters_since": since if isinstance(since, str)
                and since else None}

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


def default_session_items_path(env: dict | None = None) -> Path:
    """session_items 库默认定位：AGENT_STACK_SESSION_ITEMS_DB >
    HOME/.agent-stack/session-items.db（同 session_history
    ._default_path 与 doctor 口径）。"""
    e = os.environ if env is None else env
    raw = str(e.get("AGENT_STACK_SESSION_ITEMS_DB") or "").strip()
    if raw:
        return Path(raw).expanduser()
    home = str(e.get("AGENT_STACK_HOME") or e.get("HOME") or "").strip()
    base = Path(home) if home else Path.home()
    return base / ".agent-stack" / "session-items.db"


def _vacuum_snapshot(db: sqlite3.Connection, path: Path) -> dict:
    """迁移前后对照面：auto_vacuum/页数/空闲页/行数/session 数/
    文件字节。读不到文件大小写 None 不写 0。"""
    def pragma(name: str):
        row = db.execute(f"PRAGMA {name}").fetchone()
        return row[0] if row else None

    counts = db.execute(
        "SELECT COUNT(*), COUNT(DISTINCT session_id)"
        " FROM session_items").fetchone()
    file_bytes: int | None = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            file_bytes += Path(str(path) + suffix).stat().st_size
        except FileNotFoundError:  # noqa: swallow（侧文件不存在是正常态）
            continue
        except OSError:  # noqa: swallow（大小读不到写 None 不冒充 0）
            file_bytes = None
            break
    return {"auto_vacuum": pragma("auto_vacuum"),
            "page_size": pragma("page_size"),
            "page_count": pragma("page_count"),
            "freelist_count": pragma("freelist_count"),
            "items": int(counts[0]), "sessions": int(counts[1]),
            "db_file_bytes": file_bytes}


def _verify_all_digests(db: sqlite3.Connection) -> int:
    """逐行核 sha256 + 形状，返回坏行数（0 才许迁移/算迁移成功）。

    形状不对（列类型/空 session_id/非 dict payload）与摘要不符
    同计坏行：迁移不该在已损坏的历史上重写，更不该把坏行
    洗成「迁移成功」。
    """
    bad = 0
    for sid, seq, payload, digest in db.execute(
            "SELECT session_id, seq, payload, sha256"
            " FROM session_items"):
        if not isinstance(sid, str) or not sid \
                or not isinstance(seq, int) \
                or isinstance(seq, bool) \
                or not isinstance(payload, str) \
                or not isinstance(digest, str) \
                or _digest(sid, seq, payload) != digest:
            bad += 1
            continue
        try:
            if not isinstance(json.loads(payload), dict):
                bad += 1
        except ValueError:  # noqa: swallow（坏 JSON 计坏行，计数即报告）
            bad += 1
    return bad


def _make_backup(db: sqlite3.Connection, path: Path,
                 expect_items: int) -> Path:
    """迁移前备份：sqlite backup API 落唯一名副本（不覆盖旧备份）、
    0600、核 integrity + 行数。失败抛错由调用方中止迁移，
    原库未动；半成品备份删掉不留误导副本。"""
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    dest = Path(f"{path}.pre-vacuum-{stamp}.bak")
    n = 0
    while dest.exists():
        n += 1
        dest = Path(f"{path}.pre-vacuum-{stamp}-{n}.bak")
    try:
        free = shutil.disk_usage(path.parent).free
        need = path.stat().st_size
        wal = Path(str(path) + "-wal")
        if wal.exists():
            need += wal.stat().st_size
        if free < need:
            raise OSError(
                f"磁盘剩余 {free} 字节不足备份所需约 {need} 字节，"
                "中止迁移（或 --no-backup 自担）")
        out = sqlite3.connect(str(dest))
        try:
            db.backup(out)
            ok = out.execute(
                "PRAGMA integrity_check").fetchone()
            rows = out.execute(
                "SELECT COUNT(*) FROM session_items").fetchone()
        finally:
            out.close()
        if not ok or ok[0] != "ok" or int(rows[0]) != expect_items:
            raise OSError(
                f"备份核对失败（integrity={ok[0] if ok else None}，"
                f"行数 {rows[0] if rows else None} != {expect_items}），"
                "中止迁移")
        os.chmod(dest, 0o600)
    except BaseException:
        try:
            dest.unlink()
        except OSError:  # noqa: swallow（半成品删不掉不掩盖原始失败）
            pass
        raise
    return dest


def _schema_columns(db) -> list[str]:
    return [str(r[1]) for r in db.execute(
        "PRAGMA table_info(session_items)").fetchall()]


def _schema_ok(cols: list[str], report: dict) -> bool:
    required = {"session_id", "seq", "payload", "sha256", "created_at"}
    if not required.issubset(cols):
        report["error"] = ("缺 session_items 表或列不全"
                           f"（现有列 {cols or '无'}），"
                           "不是 session_items 库，未动")
        return False
    return True


def _integrity_ok(db, report: dict) -> bool:
    integrity = db.execute("PRAGMA integrity_check").fetchone()
    if not integrity or integrity[0] != "ok":
        report["error"] = (
            f"integrity_check 未过（{integrity[0] if integrity else None}），"
            "不在已损坏的库上 VACUUM，未动")
        return False
    return True


def _digest_and_snapshot_ok(db, path: Path, report: dict) -> bool:
    bad = _verify_all_digests(db)
    report["before"] = _vacuum_snapshot(db, path)
    if bad:
        report["error"] = (
            f"{bad} 行 sha256/形状核对失败，历史已损坏或被"
            "篡改，不在坏历史上迁移，未动")
        return False
    return True


def _prepare_vacuum_mode(report: dict) -> bool:
    """已是 INCREMENTAL 或模式无法识别时落报告并返回 False。"""
    mode = report["before"]["auto_vacuum"]
    if mode == 2:
        report.update(status="already_incremental",
                      would_migrate=False,
                      after=dict(report["before"]),
                      verified=True)
        return False
    if mode not in (0, 1):
        report["error"] = f"auto_vacuum={mode!r} 不认识，未动"
        return False
    return True


def _backup_before_vacuum(db, path: Path, report: dict, backup: bool) -> bool:
    if not backup:
        return True
    try:
        report["backup_path"] = str(_make_backup(
            db, path, report["before"]["items"]))
        return True
    except (OSError, sqlite3.Error) as exc:  # noqa: swallow（备份失败中止迁移是报告内容，原库未动）
        report["error"] = f"备份失败中止迁移，原库未动：{exc}"
        return False


def _run_vacuum(db, report: dict) -> bool:
    try:
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        db.execute("VACUUM")
        return True
    except sqlite3.Error as exc:  # noqa: swallow（VACUUM 失败是报告内容，原库原子未动）
        report["error"] = (
            f"VACUUM 失败，原库未动（多为活跃写者/长事务占锁，"
            f"停写窗口重试）：{exc}")
        return False


def _post_migration_problems(db, path: Path, report: dict) -> list[str]:
    report["after"] = _vacuum_snapshot(db, path)
    after_bad = _verify_all_digests(db)
    integrity = db.execute("PRAGMA integrity_check").fetchone()
    problems: list[str] = []
    if report["after"]["auto_vacuum"] != 2:
        problems.append(
            f"auto_vacuum 仍为 {report['after']['auto_vacuum']}")
    if report["after"]["items"] != report["before"]["items"] \
            or report["after"]["sessions"] \
            != report["before"]["sessions"]:
        problems.append(
            f"行数/session 数变化 {report['before']['items']}/"
            f"{report['before']['sessions']} -> "
            f"{report['after']['items']}/"
            f"{report['after']['sessions']}")
    if after_bad:
        problems.append(f"{after_bad} 行 sha256 核对失败")
    if not integrity or integrity[0] != "ok":
        problems.append("迁移后 integrity_check 未过")
    return problems


def _set_post_migration_error(report: dict, problems: list[str]) -> None:
    report["error"] = (
        "迁移后复核失败：" + "；".join(problems)
        + ("；备份在 " + report["backup_path"] + " 可恢复"
           if report["backup_path"] else "；未做备份"))


def migrate_auto_vacuum(path: Path | str, *, dry_run: bool = False,
                        backup: bool = True,
                        busy_timeout_ms: int = 5000) -> dict:
    """存量 session db auto_vacuum 迁移（显式 opt-in 维护入口）。

    把 auto_vacuum=NONE(0)/FULL(1) 的存量库迁到 INCREMENTAL(2)，
    使裁剪/淘汰后的 incremental_vacuum 真回收页。构造器永不
    自动做这件事（VACUUM 全库重写、大库耗时需独占）。

    返回报告 dict，status 取值：
      · ``not_exists``：库不存在，不建空库；
      · ``already_incremental``：已是 2，不重写、不备份；
      · ``dry_run``：只核对报告（would_migrate 明说），不动库；
      · ``migrated``：VACUUM 完成且前后核对全过；
      · ``error``：任一步失败，error 明说、原库数据不动
        （VACUUM 原子；备份已落时 backup_path 给出供恢复）。
    失败不丢数据靠四道：迁移前 integrity_check + 逐行 sha256、
    默认备份副本核对后才动、VACUUM 被写锁挡下明确报错、
    迁移后复核 auto_vacuum/行数/session 数/逐行 sha256。
    应在停写窗口跑：活跃写者/长事务会让 VACUUM 报 locked。
    """
    if isinstance(busy_timeout_ms, bool) \
            or int(busy_timeout_ms) <= 0:
        raise ValueError("busy_timeout_ms 必须为正整数")
    path = Path(path)
    report: dict = {"path": str(path), "status": "error",
                    "dry_run": bool(dry_run), "would_migrate": None,
                    "before": None, "after": None,
                    "backup_path": None, "verified": False,
                    "error": None}
    if not path.exists():
        report.update(status="not_exists", would_migrate=False)
        return report
    if path.is_dir():
        report["error"] = "路径是目录不是 SQLite 库，未动"
        return report
    db = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000,
                         isolation_level=None)
    try:
        db.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cols = _schema_columns(db)
        if not _schema_ok(cols, report):
            return report
        if not _integrity_ok(db, report):
            return report
        if not _digest_and_snapshot_ok(db, path, report):
            return report
        if not _prepare_vacuum_mode(report):
            return report
        report["would_migrate"] = True
        if dry_run:
            report.update(status="dry_run", verified=True)
            return report
        if not _backup_before_vacuum(db, path, report, backup):
            return report
        if not _run_vacuum(db, report):
            return report
        problems = _post_migration_problems(db, path, report)
        if problems:
            _set_post_migration_error(report, problems)
            return report
        report.update(status="migrated", verified=True)
        return report
    except sqlite3.Error as exc:  # noqa: swallow（库打不开/读不出是报告内容，不冒充已迁移）
        report["error"] = f"session db 打不开/读不出，未动：{exc}"
        return report
    finally:
        db.close()


__all__ = ["DEFAULT_MAX_ITEMS", "DEFAULT_MAX_BYTES",
           "DEFAULT_MAX_SESSIONS", "SESSION_COUNTER_KEYS",
           "SessionIntegrityError", "SessionItems",
           "default_session_items_path", "migrate_auto_vacuum"]
