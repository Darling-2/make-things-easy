"""Topic-local FTS5 index for verified Unit artifacts and bounded parent context.

Only report/evidence artifacts are indexed. Session transcripts, prompts, logs,
environment configuration, and credentials are deliberately out of scope.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path

_ALLOWED_INDEX_NAMES = {"report.md", "evidence.json", "summary.md", "manifest.md"}
_UNIT_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _terms(text: str) -> str:
    out: list[str] = []
    for latin in re.findall(r"[A-Za-z0-9_.-]{2,}", text.lower()):
        out.append(latin)
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return " ".join(dict.fromkeys(out))


def _db(topic_dir: Path) -> Path:
    return Path(topic_dir) / "nodes" / "artifact-index.sqlite3"


def _connect(topic_dir: Path) -> sqlite3.Connection:
    path = _db(topic_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS artifacts USING fts5("
                "source_unit UNINDEXED, kind UNINDEXED, uri UNINDEXED, "
                "sha256 UNINDEXED, terms, body UNINDEXED)")
    return db


_INDEX_KINDS = frozenset({
    "report", "evidence", "summary", "manifest", "details", "contracts",
})
_MAX_INDEX_BYTES = 400_000


def _index_uri(topic_dir: Path, unit_id: str, path: Path) -> str:
    """保持旧 phase3 report/evidence URI 兼容，其余按 Unit 内相对路径唯一化。"""
    path = Path(path)
    try:
        base = (Path(topic_dir) / "nodes" / str(unit_id)).resolve()
        rel = path.resolve().relative_to(base).as_posix()
    except (OSError, ValueError):
        rel = path.name
    if rel in {"phase3_aggregated/report.md", "phase3_aggregated/evidence.json"}:
        return f"topic-artifact:{unit_id}/{path.name}"
    return f"topic-artifact:{unit_id}/{rel}"


def _index_body(topic_dir: Path, unit_id: str, uri: str, kind: str,
                body: str) -> dict:
    body = str(body or "")[:_MAX_INDEX_BYTES]
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    db = _connect(topic_dir)
    try:
        with db:
            db.execute("DELETE FROM artifacts WHERE uri=?", (uri,))
            db.execute("INSERT INTO artifacts(source_unit,kind,uri,sha256,terms,body) "
                       "VALUES(?,?,?,?,?,?)",
                       (str(unit_id), kind, uri, digest, _terms(body), body))
    finally:
        db.close()
    return {"uri": uri, "sha256": digest, "kind": kind, "source_unit": unit_id}


def _curated_path(path: Path) -> bool:
    parts = {p.lower() for p in path.parts}
    name = path.name.lower()
    if name in _ALLOWED_INDEX_NAMES:
        return True
    if name == "current.json" and "contracts" in parts:
        return True
    if path.suffix.lower() not in {".md", ".json"}:
        return False
    return ("forward_out" in parts and "details" in parts) or (
        "reverse_out" in parts and "artifacts" in parts)


def index_file(topic_dir: Path, unit_id: str, path: Path, *, kind: str) -> dict:
    """Index one allowlisted Unit report/evidence/summary/details/contract file."""
    path = Path(path)
    if not _curated_path(path) or kind not in _INDEX_KINDS:
        raise ValueError("only report.md/evidence.json/summary.md/manifest.md "
                         "and curated forward_out/details|reverse_out|contracts files "
                         "can enter the artifact index")
    if path.suffix.lower() in {".md", ".json", ".txt"}:
        raw = path.read_bytes()[:_MAX_INDEX_BYTES]
        if b"\x00" in raw[:4096]:
            raise ValueError("binary file cannot enter the artifact index")
        body = raw.decode("utf-8", errors="replace")
    else:
        raise ValueError("only text artifacts can enter the artifact index")
    uri = _index_uri(Path(topic_dir), unit_id, path)
    return _index_body(Path(topic_dir), unit_id, uri, kind, body)


def index_unit_tree(topic_dir: Path | str, unit_id: str) -> list[dict]:
    """增量索引一个 Unit 的 forward_out/reverse_out/contracts 与旧 phase3 产物。

    安全边界：只扫描白名单目录；排除 private/、会话转录、.git、密钥、超大二进制。
    """
    topic = Path(topic_dir)
    uid = str(unit_id or "").strip()
    if not uid or not _UNIT_ID.fullmatch(uid):
        return []
    base = (topic / "nodes" / uid).resolve()
    if not base.is_dir():
        return []
    candidates: list[tuple[Path, str]] = []
    for rel, kind in (
            ("forward_out/summary.md", "summary"),
            ("reverse_out/manifest.md", "manifest"),
            ("contracts/current.json", "contracts"),
            ("phase3_aggregated/report.md", "report"),
            ("phase3_aggregated/evidence.json", "evidence")):
        candidates.append((base / rel, kind))
    for sub, kind in (("forward_out/details", "details"),
                      ("reverse_out/artifacts", "details")):
        directory = base / sub
        if directory.is_dir():
            for path in sorted(directory.rglob("*")):
                if path.is_file() and path.suffix.lower() in {".md", ".json"}:
                    candidates.append((path, kind))
    refs: list[dict] = []
    for path, kind in candidates:
        try:
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(base) or not resolved.is_file():
                continue
            if resolved.stat().st_size > _MAX_INDEX_BYTES:
                continue
            if resolved.stat().st_nlink != 1:
                continue
            raw = resolved.read_bytes()
            if b"\x00" in raw[:4096]:
                continue
            body = raw.decode("utf-8", errors="replace")
            uri = _index_uri(topic, uid, resolved)
            refs.append(_index_body(topic, uid, uri, kind, body))
        except (OSError, ValueError):  # noqa: swallow（单个文件不可读/不安全时跳过，其余照索引）
            continue
    return refs


def index_topic_tree(topic_dir: Path | str) -> list[dict]:
    """扫描整个 Topic 的 Unit 目录做增量 FTS5 索引。"""
    topic = Path(topic_dir)
    nodes = topic / "nodes"
    if not nodes.is_dir():
        return []
    out: list[dict] = []
    for directory in sorted(p for p in nodes.iterdir() if p.is_dir()):
        if _UNIT_ID.fullmatch(directory.name):
            out.extend(index_unit_tree(topic, directory.name))
    return out


def retrieve(topic_dir: Path, query: str, *, top_k: int = 4,
             max_chars: int = 2500) -> list[dict]:
    """Return topic-local ranked evidence snippets with source and integrity hash."""
    path = _db(Path(topic_dir))
    terms = _terms(str(query or ""))
    if not path.is_file() or not terms:
        return []
    tokens = list(dict.fromkeys(terms.split()))[:32]
    match = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
    db = sqlite3.connect(path, timeout=5)
    try:
        rows = db.execute(
            "SELECT source_unit,kind,uri,sha256,body,bm25(artifacts) AS rank "
            "FROM artifacts WHERE terms MATCH ? ORDER BY rank LIMIT ?",
            (match, max(1, min(10, int(top_k)))))
        found = []
        used = 0
        for unit, kind, uri, digest, body, _rank in rows:
            snippet = str(body)[:min(900, max_chars - used)]
            if not snippet:
                break
            found.append({"source_unit": unit, "kind": kind, "uri": uri,
                          "sha256": digest, "snippet": snippet})
            used += len(snippet)
            if used >= max_chars:
                break
        return found
    finally:
        db.close()


def _safe_inspect_path(topic_dir: Path, unit_id: str, rel: str) -> Path:
    """校验只读检查路径：Tier 3 全树可寻址，拒绝逃逸/链接/硬链接。

    - unit_id 为具体 Unit 且 path 不以 nodes/ 开头：路径相对 nodes/<unit_id>/；
    - unit_id 为 "" / "*" / "-" 或 path 以 nodes/ 开头：路径相对整个 Topic 目录。
    """
    topic = Path(topic_dir)
    uid = str(unit_id or "").strip()
    raw = str(rel or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"path 必须是相对路径：{rel!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or not parts:
        raise ValueError(f"path 越界：{rel!r}")
    topic_wide = uid in {"", "*", "-"} or parts[0] == "nodes"
    if topic_wide:
        base = topic.resolve(strict=True)
    else:
        if not _UNIT_ID.fullmatch(uid):
            raise ValueError(f"unit_id 非法：{unit_id!r}")
        base = (topic / "nodes" / uid).resolve(strict=True)
    target = base
    for part in parts:
        target = target / part
        if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
            raise ValueError(f"path 不允许符号链接/junction：{rel!r}")
    resolved = target.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"path 逃逸只读根目录：{rel!r}")
    return resolved


def _append_audit(topic: Path, log_name: str, record: dict) -> str:
    try:
        from agent_stack.store.topic import now as _now
        record.setdefault("ts", _now())
    except Exception:  # noqa: BLE001  # noqa: swallow（审计时间戳拿不到不阻断只读查看）
        record.setdefault("ts", "")
    log_dir = topic / "transcripts"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / log_name, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
    except OSError:
        return ""
    return f"transcripts/{log_name}"


def inspect_artifact(topic_dir: Path | str, unit_id: str, path: str,
                     reason: str = "", *, caller: str = "",
                     max_chars: int = 12000) -> dict:
    """审计逃生舱：按需只读翻看深层明细或全树任意文件，并记入 transcript 审计。

    默认提示只喂策展摘要保 Attention；Agent 排错时可以显式调用本工具，
    每次调用写入 ``<topic>/transcripts/inspect.jsonl``（含调用方/理由/哈希）。
    """
    topic = Path(topic_dir)
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("inspect_artifact 必须填写 reason（为什么需要看深层文件）")
    target = _safe_inspect_path(topic, unit_id, path)
    fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError(f"只允许读取普通单链接文件：{path!r}")
        data = stream.read()
    body = data.decode("utf-8", errors="replace")
    digest = hashlib.sha256(data).hexdigest()
    audit = {
        "event": "artifact.inspect", "unit_id": str(unit_id), "path": str(path),
        "reason": reason[:500], "caller": str(caller or "")[:120],
        "bytes": len(data), "sha256": digest,
        "truncated": len(body) > int(max_chars),
    }
    audit_ref = _append_audit(topic, "inspect.jsonl", audit)
    limit = max(256, int(max_chars))
    return {
        "ok": True, "unit_id": str(unit_id), "path": str(path),
        "bytes": len(data), "sha256": digest,
        "content": body[:limit],
        "truncated": len(body) > limit,
        "audit_ref": audit_ref,
        "audit_status": "recorded" if audit_ref else "audit_unavailable",
    }


def search_archive(topic_dir: Path | str, query: str, *, top_k: int = 6,
                   max_chars: int = 4000, caller: str = "") -> dict:
    """Tier 3 全局 FTS5 搜索逃生舱：检索 Topic 工件索引并记入审计。"""
    topic = Path(topic_dir)
    rows = retrieve(topic, query, top_k=top_k, max_chars=max_chars)
    audit = {
        "event": "archive.search", "query": str(query or "")[:300],
        "top_k": int(top_k), "hits": len(rows), "caller": str(caller or "")[:120],
    }
    audit_ref = _append_audit(topic, "archive-search.jsonl", audit)
    return {"ok": True, "query": str(query or ""), "results": rows,
            "audit_ref": audit_ref,
            "audit_status": "recorded" if audit_ref else "audit_unavailable"}


__all__ = ["index_file", "index_unit_tree", "index_topic_tree", "retrieve",
           "inspect_artifact", "search_archive"]
