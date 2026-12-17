"""Topic-local FTS5 index for verified Unit artifacts and bounded parent context.

Only report/evidence artifacts are indexed. Session transcripts, prompts, logs,
environment configuration, and credentials are deliberately out of scope.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path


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


def index_file(topic_dir: Path, unit_id: str, path: Path, *, kind: str) -> dict:
    """Index one allowlisted completed Unit report/evidence file by content hash."""
    path = Path(path)
    if path.name not in {"report.md", "evidence.json"} or kind not in {"report", "evidence"}:
        raise ValueError("only report.md and evidence.json can enter the artifact index")
    body = path.read_text(encoding="utf-8", errors="replace")[:100_000]
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    uri = f"topic-artifact:{unit_id}/{path.name}"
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


__all__ = ["index_file", "retrieve"]
