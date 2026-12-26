"""跨 Topic 只读 FTS5 检索索引（旁路，不阻塞主链）。

为什么需要它
------------
Topic 级 FTS5（`flow/quad_artifacts.py`）只能搜当前 Topic 的 Unit 工件；
"上次那个同类任务怎么失败的、哪份报告写过这个结论"跨 Topic 不可见。
这里建一份**只读旁路**索引：显式调用才重建（`index_topics`），检索永远
只读打开（`mode=ro`），失败不抛异常。

索引范围（安全边界）
--------------------
只索引每个 Topic 的**定型产物**：`RESULT.md`、`BRIEF.md`、
`phase3_aggregated/report.md`、`phase3_aggregated/evidence.json`。
**不索引**会话转录、提示词、日志、`private/`、`.git`、密钥、二进制；
跳过符号链接/硬链接/超大文件；读不了的文件进 `errors` 不中断其余索引。
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from pathlib import Path

from agent_stack.runtime.paths import life_dir, topics_dir as _topics_dir

DB_ENV = "AGENT_STACK_GLOBAL_INDEX"
MAX_INDEX_BYTES = 400_000
MAX_TOP_K = 20
MAX_SNIPPET_CHARS = 900

_ALLOWED = (
    ("RESULT.md", "result"),
    ("BRIEF.md", "brief"),
    ("phase3_aggregated/report.md", "report"),
    ("phase3_aggregated/evidence.json", "evidence"),
)
_KIND_OF = dict(_ALLOWED)


def index_path() -> Path:
    raw = os.environ.get(DB_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return life_dir() / "global-index.sqlite3"


def _terms(text: str) -> str:
    """与 quad_artifacts 同口径的中英文切词（英文词 + 中文二元组）。"""
    out: list[str] = []
    for latin in re.findall(r"[A-Za-z0-9_.-]{2,}", str(text or "").lower()):
        out.append(latin)
    for run in re.findall(r"[\u3400-\u9fff]+", str(text or "")):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return " ".join(dict.fromkeys(out))


def _connect_writer(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=10000")
    db.execute(
        "CREATE TABLE IF NOT EXISTS files("
        "topic TEXT NOT NULL, rel TEXT NOT NULL, sha256 TEXT NOT NULL, "
        "size INTEGER NOT NULL, mtime REAL NOT NULL, indexed_at REAL NOT NULL, "
        "PRIMARY KEY(topic, rel))")
    db.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS documents USING fts5("
        "topic UNINDEXED, rel UNINDEXED, kind UNINDEXED, uri UNINDEXED, "
        "sha256 UNINDEXED, updated_at UNINDEXED, terms, body UNINDEXED)")
    return db


def _safe_candidate(topic_dir: Path, rel: str) -> tuple[Path | None, str]:
    path = topic_dir / rel
    try:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            return None, "symlink"
        if not path.is_file():
            return None, "missing"
        resolved = path.resolve()
        base = topic_dir.resolve()
        if base not in resolved.parents:
            return None, "escape"
        st = resolved.stat()
        if st.st_size > MAX_INDEX_BYTES:
            return None, "too_large"
        if st.st_nlink != 1:
            return None, "hardlink"
        return resolved, ""
    except OSError as exc:  # noqa: swallow（单个候选不可读：跳过它，其余 Topic 照索引）
        return None, f"{type(exc).__name__}: {exc}"


def index_topics(topics_dir: Path | str | None = None, *,
                 db_path: Path | str | None = None,
                 now: float | None = None) -> dict:
    """增量重建跨 Topic 索引（只读旁路，不阻塞主链）。"""
    topics = Path(topics_dir) if topics_dir is not None else topics_dir_path()
    dbp = Path(db_path) if db_path is not None else index_path()
    ts = float(now if now is not None else time.time())
    report = {"db": str(dbp), "topics": 0, "indexed": 0, "unchanged": 0,
              "removed": 0, "skipped": 0, "errors": [], "status": "ok"}
    if not topics.is_dir():
        report["status"] = "topics_missing"
        return report
    db = _connect_writer(dbp)
    seen: set[tuple[str, str]] = set()
    try:
        for topic_dir in sorted(topics.iterdir()):
            if topic_dir.name.startswith(".") or topic_dir.is_symlink() \
                    or not topic_dir.is_dir():
                continue
            report["topics"] += 1
            for rel, kind in _ALLOWED:
                path, why = _safe_candidate(topic_dir, rel)
                if path is None:
                    if why not in ("missing",):
                        report["skipped"] += 1
                        if why not in ("symlink", "hardlink", "too_large",
                                       "escape"):
                            report["errors"].append(
                                {"topic": topic_dir.name, "rel": rel,
                                 "reason": why})
                    continue
                try:
                    raw = path.read_bytes()
                except OSError as exc:  # noqa: swallow（单文件读失败：记录后继续索引其余）
                    report["errors"].append(
                        {"topic": topic_dir.name, "rel": rel,
                         "reason": f"{type(exc).__name__}: {exc}"})
                    continue
                if b"\x00" in raw[:4096]:
                    report["skipped"] += 1
                    continue
                body = raw.decode("utf-8", errors="replace")
                digest = hashlib.sha256(raw).hexdigest()
                key = (topic_dir.name, rel)
                seen.add(key)
                row = db.execute(
                    "SELECT sha256 FROM files WHERE topic=? AND rel=?",
                    key).fetchone()
                if row and row[0] == digest:
                    report["unchanged"] += 1
                    continue
                uri = f"global-artifact:{topic_dir.name}/{rel}"
                with db:
                    db.execute("DELETE FROM documents WHERE topic=? AND rel=?",
                               key)
                    db.execute(
                        "INSERT INTO documents(topic,rel,kind,uri,sha256,"
                        "updated_at,terms,body) VALUES(?,?,?,?,?,?,?,?)",
                        (topic_dir.name, rel, kind, uri, digest, ts,
                         _terms(body), body))
                    db.execute(
                        "INSERT INTO files(topic,rel,sha256,size,mtime,indexed_at) "
                        "VALUES(?,?,?,?,?,?) ON CONFLICT(topic,rel) DO UPDATE SET "
                        "sha256=excluded.sha256, size=excluded.size, "
                        "mtime=excluded.mtime, indexed_at=excluded.indexed_at",
                        (topic_dir.name, rel, digest, len(raw),
                         float(path.stat().st_mtime), ts))
                report["indexed"] += 1
        existing = db.execute("SELECT topic, rel FROM files").fetchall()
        for topic_name, rel in existing:
            if (topic_name, rel) in seen:
                continue
            with db:
                db.execute("DELETE FROM documents WHERE topic=? AND rel=?",
                           (topic_name, rel))
                db.execute("DELETE FROM files WHERE topic=? AND rel=?",
                           (topic_name, rel))
            report["removed"] += 1
    except sqlite3.Error as exc:
        report["status"] = "error"
        report["errors"].append({"topic": "*", "rel": "*",
                                 "reason": f"sqlite: {exc}"})
    finally:
        db.close()
    return report


def topics_dir_path() -> Path:
    return _topics_dir()


def _snippet(body: str, tokens: list[str], max_chars: int) -> str:
    text = str(body or "")
    if not text:
        return ""
    low = text.lower()
    pos = -1
    for token in tokens:
        idx = low.find(str(token).lower())
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    limit = max(80, min(MAX_SNIPPET_CHARS, int(max_chars)))
    if pos < 0:
        piece = text[:limit]
        return piece + ("…" if len(text) > limit else "")
    start = max(0, pos - min(120, limit // 4))
    piece = text[start:start + limit]
    prefix = "…" if start > 0 else ""
    suffix = "…" if start + limit < len(text) else ""
    return prefix + piece + suffix


def search(query: str, *, top_k: int = 5, max_chars: int = 3000,
           topic: str = "", db_path: Path | str | None = None) -> dict:
    """只读跨 Topic 检索：返回按相关度排序的片段 + 来源 + 完整性哈希。"""
    dbp = Path(db_path) if db_path is not None else index_path()
    text = str(query or "").strip()
    out = {"query": text, "db": str(dbp), "results": [],
           "status": "ok", "indexed": False}
    if not dbp.is_file():
        out["status"] = "index_missing"
        return out
    terms = _terms(text)
    tokens = list(dict.fromkeys(terms.split()))[:32]
    if not tokens:
        out["status"] = "empty_query"
        out["indexed"] = True
        return out
    out["indexed"] = True
    match = " OR ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)
    k = max(1, min(MAX_TOP_K, int(top_k or 5)))
    budget = max(200, int(max_chars or 3000))
    try:
        db = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:  # noqa: swallow（只读检索打不开库：返回错误状态，不抛不写）
        out["status"] = "error"
        out["error"] = f"sqlite: {exc}"
        return out
    try:
        if topic:
            rows = db.execute(
                "SELECT topic,rel,kind,uri,sha256,body,bm25(documents) AS rank "
                "FROM documents WHERE terms MATCH ? AND topic=? "
                "ORDER BY rank LIMIT ?", (match, str(topic), k)).fetchall()
        else:
            rows = db.execute(
                "SELECT topic,rel,kind,uri,sha256,body,bm25(documents) AS rank "
                "FROM documents WHERE terms MATCH ? ORDER BY rank LIMIT ?",
                (match, k)).fetchall()
    except sqlite3.Error as exc:  # noqa: swallow（索引损坏/表缺失：返回错误状态，调用方降级为空结果）
        out["status"] = "error"
        out["error"] = f"sqlite: {exc}"
        return out
    finally:
        db.close()
    used = 0
    for topic_name, rel, kind, uri, digest, body, _rank in rows:
        remaining = budget - used
        if remaining <= 0:
            break
        snippet = _snippet(str(body or ""), tokens, remaining)
        if not snippet:
            continue
        out["results"].append({
            "topic": topic_name, "rel": rel, "kind": kind, "uri": uri,
            "sha256": digest, "snippet": snippet})
        used += len(snippet)
    return out


def summary(*, db_path: Path | str | None = None) -> dict:
    """索引概览：文件数、Topic 数、最近更新时间；库不存在写 unknown 不写 0。"""
    dbp = Path(db_path) if db_path is not None else index_path()
    if not dbp.is_file():
        return {"db": str(dbp), "indexed": False, "files": None,
                "topics": None, "updated_at": None, "status": "unknown"}
    try:
        db = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:  # noqa: swallow（只读概览打不开库：返回 unknown，不编数字）
        return {"db": str(dbp), "indexed": False, "files": None,
                "topics": None, "updated_at": None, "status": "unknown",
                "error": f"sqlite: {exc}"}
    try:
        files = int(db.execute("SELECT count(*) FROM files").fetchone()[0])
        topics = int(db.execute(
            "SELECT count(DISTINCT topic) FROM files").fetchone()[0])
        updated = db.execute("SELECT max(indexed_at) FROM files").fetchone()[0]
    except sqlite3.Error as exc:  # noqa: swallow（只读概览查询失败：返回 unknown，不编数字）
        return {"db": str(dbp), "indexed": False, "files": None,
                "topics": None, "updated_at": None, "status": "unknown",
                "error": f"sqlite: {exc}"}
    finally:
        db.close()
    return {"db": str(dbp), "indexed": True, "files": files,
            "topics": topics,
            "updated_at": (time.strftime("%Y-%m-%d %H:%M:%S",
                                         time.localtime(float(updated)))
                           if updated else None),
            "status": "ok"}


__all__ = [
    "DB_ENV", "MAX_INDEX_BYTES", "index_path", "index_topics", "search",
    "summary", "topics_dir_path",
]
