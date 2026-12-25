#!/usr/bin/env python3
"""swarm 复用第四十六批：存量 session db auto_vacuum 迁移。

存量库 auto_vacuum=NONE/FULL 时 pragma 声明不生效、
incremental_vacuum 空转；迁移须 VACUUM 全库重写，默认不自动
做，显式 opt-in 入口 migrate_auto_vacuum / scripts/
session-vacuum.py（无 --yes 只 dry-run）。失败不丢数据：
迁移前 integrity+逐行 sha256、默认备份核对、被写锁挡下原库
不动、迁移后复核。doctor 对存量库记 info 指入口。
全程临时目录 + 真 sqlite + 真 CLI 子进程，不连网。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.apps import swarm_doctor as SD  # noqa: E402
from agent_stack.store.session_items import (  # noqa: E402
    SessionItems, migrate_auto_vacuum)

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _digest(sid: str, seq: int, payload: str) -> str:
    h = hashlib.sha256()
    h.update(sid.encode("utf-8"))
    h.update(b"\x00")
    h.update(str(seq).encode("ascii"))
    h.update(b"\x00")
    h.update(payload.encode("utf-8"))
    return h.hexdigest()


def _legacy_db(path: Path, *, mode: str = "NONE",
               filler: int = 300) -> None:
    """存量库形状：auto_vacuum 非增量 + WAL + 真摘要行 + 空闲页。"""
    db = sqlite3.connect(str(path))
    db.execute(f"PRAGMA auto_vacuum={mode}")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        "CREATE TABLE session_items (session_id TEXT NOT NULL,"
        " seq INTEGER NOT NULL, payload TEXT NOT NULL,"
        " sha256 TEXT NOT NULL, created_at TEXT NOT NULL,"
        " PRIMARY KEY (session_id, seq))")
    rows = []
    for sid, n in (("a", 3), ("b", 2)):
        for seq in range(1, n + 1):
            payload = json.dumps(
                {"role": "user", "content": f"{sid}-{seq}"},
                ensure_ascii=False, sort_keys=True,
                separators=(",", ":"))
            rows.append((sid, seq, payload,
                         _digest(sid, seq, payload),
                         "2026-12-23 10:00:00"))
    db.executemany("INSERT INTO session_items VALUES (?,?,?,?,?)",
                   rows)
    # 填充后删掉，造空闲页（迁移后应回收）
    db.executemany(
        "INSERT INTO session_items VALUES ('filler', ?, ?, ?,"
        " '2026-12-23 10:00:00')",
        [(i, json.dumps({"x": "y" * 900}), "0" * 64)
         for i in range(1, filler + 1)])
    db.commit()
    db.execute("DELETE FROM session_items WHERE session_id='filler'")
    db.commit()
    db.close()


def _mode(path: Path) -> int:
    db = sqlite3.connect(str(path))
    try:
        return int(db.execute("PRAGMA auto_vacuum").fetchone()[0])
    finally:
        db.close()


tmp = Path(tempfile.mkdtemp(prefix="swarm-session-vacuum-"))

print("\n[A] dry-run 只报告不动库")
db = tmp / "legacy.db"
_legacy_db(db)
check("存量库 auto_vacuum=0 前提", _mode(db) == 0)
rep = migrate_auto_vacuum(db, dry_run=True)
check("dry_run 报告 would_migrate 且核对过",
      rep["status"] == "dry_run" and rep["would_migrate"] is True
      and rep["verified"] is True
      and rep["before"]["items"] == 5
      and rep["before"]["sessions"] == 2
      and rep["before"]["freelist_count"] > 0, str(rep))
check("dry_run 后仍 0 且无备份文件",
      _mode(db) == 0
      and not list(tmp.glob("legacy.db.pre-vacuum-*.bak")))

print("\n[B] 真迁移：备份+核对+页回收+历史原样")
rep = migrate_auto_vacuum(db)
check("migrated 且前后核对全过",
      rep["status"] == "migrated" and rep["verified"] is True
      and rep["before"]["auto_vacuum"] == 0
      and rep["after"]["auto_vacuum"] == 2
      and rep["after"]["items"] == rep["before"]["items"] == 5
      and rep["after"]["sessions"] == 2
      and rep["after"]["freelist_count"] == 0
      and rep["after"]["page_count"] < rep["before"]["page_count"],
      str(rep))
backup = Path(rep["backup_path"])
check("备份存在且 0600",
      backup.exists()
      and (os.name != "posix" or stat.S_IMODE(backup.stat().st_mode) == 0o600))
check("备份是迁移前形状（auto_vacuum=0、行数同）",
      _mode(backup) == 0
      and sqlite3.connect(str(backup)).execute(
          "SELECT COUNT(*) FROM session_items").fetchone()[0] == 5)
s = SessionItems("a", db)
check("迁移后历史原样续跑 + stats 报 auto_vacuum=2",
      [i["content"] for i in s.get_items()] == ["a-1", "a-2", "a-3"]
      and s.stats()["auto_vacuum"] == 2)
s.add_items([{"role": "assistant", "content": "续"}])
check("迁移后追加正常", s.count() == 4)
s.close()

print("\n[C] 已增量不重写 / 库不存在不建空库 / FULL 也迁")
rep = migrate_auto_vacuum(db)
check("已增量 already_incremental 不再备份",
      rep["status"] == "already_incremental"
      and rep["would_migrate"] is False
      and rep["backup_path"] is None
      and len(list(tmp.glob("legacy.db.pre-vacuum-*.bak"))) == 1)
missing = tmp / "missing.db"
rep = migrate_auto_vacuum(missing)
check("库不存在 not_exists 且不建文件",
      rep["status"] == "not_exists" and not missing.exists())
full = tmp / "full.db"
_legacy_db(full, mode="FULL", filler=10)
check("FULL 存量前提 auto_vacuum=1", _mode(full) == 1)
rep = migrate_auto_vacuum(full, backup=False)
check("FULL 迁到增量、--no-backup 不落备份",
      rep["status"] == "migrated" and _mode(full) == 2
      and rep["backup_path"] is None
      and not list(tmp.glob("full.db.pre-vacuum-*.bak")))

print("\n[D] 失败不丢数据：写锁 / 篡改 / 非 session 库")
locked = tmp / "locked.db"
_legacy_db(locked, filler=10)
other = sqlite3.connect(str(locked), timeout=5.0)
other.execute("BEGIN IMMEDIATE")
other.execute(
    "INSERT INTO session_items VALUES ('a', 99, '{}', ?,"
    " '2026-12-23 11:00:00')", ("0" * 64,))
rep = migrate_auto_vacuum(locked, busy_timeout_ms=200)
check("活跃写者占锁迁移明确失败",
      rep["status"] == "error" and bool(rep["error"]), str(rep))
other.rollback()
other.close()
check("锁失败后原库不动（仍 0、行数原样）",
      _mode(locked) == 0
      and sqlite3.connect(str(locked)).execute(
          "SELECT COUNT(*) FROM session_items").fetchone()[0] == 5)
rep = migrate_auto_vacuum(locked)
check("停写后重试迁移成功", rep["status"] == "migrated")

tampered = tmp / "tampered.db"
_legacy_db(tampered, filler=10)
raw = sqlite3.connect(str(tampered))
raw.execute("UPDATE session_items SET payload=? WHERE session_id='a'"
            " AND seq=1", ('{"content":"篡改","role":"user"}',))
raw.commit()
raw.close()
rep = migrate_auto_vacuum(tampered)
check("篡改行迁移前核对挡下、不动库不备份",
      rep["status"] == "error" and "sha256" in rep["error"]
      and _mode(tampered) == 0
      and not list(tmp.glob("tampered.db.pre-vacuum-*.bak")),
      str(rep))

text_db = tmp / "text.db"
text_db.write_text("not sqlite", encoding="utf-8")
rep = migrate_auto_vacuum(text_db)
check("非 SQLite 明确失败且文件原样",
      rep["status"] == "error"
      and text_db.read_text(encoding="utf-8") == "not sqlite")
other_db = tmp / "other.db"
raw = sqlite3.connect(str(other_db))
raw.execute("CREATE TABLE other (x)")
raw.commit()
raw.close()
rep = migrate_auto_vacuum(other_db)
check("缺 session_items 表拒绝迁移",
      rep["status"] == "error" and "session_items" in rep["error"])

print("\n[E] CLI：无 --yes dry-run / --yes 真迁 / 退出码")
cli_db = tmp / "cli.db"
_legacy_db(cli_db, filler=10)
script = str(Path(ROOT) / "scripts" / "session-vacuum.py")
run = subprocess.run([sys.executable, script, "--db", str(cli_db)],
                     capture_output=True, text=True)
check("CLI 默认 dry-run 退出 0 不动库",
      run.returncode == 0 and "dry_run" in run.stdout
      and _mode(cli_db) == 0, run.stdout + run.stderr)
run = subprocess.run(
    [sys.executable, script, "--db", str(cli_db),
     "--yes", "--json"], capture_output=True, text=True)
parsed = json.loads(run.stdout) if run.stdout.strip() else {}
check("CLI --yes --json 真迁移",
      run.returncode == 0 and parsed.get("status") == "migrated"
      and _mode(cli_db) == 2, run.stdout + run.stderr)
run = subprocess.run([sys.executable, script, "--bogus"],
                     capture_output=True, text=True)
check("CLI 未知参数退出 2", run.returncode == 2)
run = subprocess.run(
    [sys.executable, script, "--db", str(tampered), "--yes"],
    capture_output=True, text=True)
check("CLI 迁移失败退出 1 明说 error",
      run.returncode == 1 and "error" in run.stdout,
      run.stdout + run.stderr)

print("\n[F] doctor 存量库 info 指入口、迁移后消失")
doc_db = tmp / "doctor.db"
_legacy_db(doc_db, filler=10)
env = {"HOME": str(tmp), "AGENT_STACK_SESSION_ITEMS_DB": str(doc_db)}
s = SD.session_states(env)
check("doctor 存量库记 auto_vacuum info 带入口 remedy",
      any(i["code"] == "session_items_auto_vacuum_not_incremental"
          and i["level"] == "info"
          and "session-vacuum.py" in i["remedy"]
          for i in s["issues"]), str(s["issues"]))
migrate_auto_vacuum(doc_db)
s = SD.session_states(env)
check("迁移后 doctor 该 info 消失且 auto_vacuum=2",
      s["auto_vacuum"] == 2
      and not any(i["code"]
                  == "session_items_auto_vacuum_not_incremental"
                  for i in s["issues"]))

print(f"\n{_ok} 通过 / {len(_bad)} 失败")
if _bad:
    print("失败：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
