#!/usr/bin/env python3
"""swarm doctor session_items 库面（第四十三批）测试。

钉住：大小（主库/WAL/SHM 分开）/session 数/条目数/payload
字节/单 session 最大值真数、默认上限口径（500 条/8 MiB/
1000 session，超默认只明说可能 opts 覆盖/opt-out/存量）、
路径口径（AGENT_STACK_SESSION_ITEMS_DB > HOME/.agent-stack，
注入 env 无 home 时 null 不偷读、~ 按注入 HOME 展开）、
只读不落文件（不存在不建目录/库、已 checkpoint immutable
打开字节不变、活跃 WAL mode=ro 不新建文件、非空 WAL 缺
-shm 计数 null 不新建 -shm 也不漏读）、坏形状行计数、
读不出 error 进 warnings 且计数 null、snapshot/render 集成。
全程临时目录 + 注入 env，不联网、不碰真 home。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.session_items import SessionItems     # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _env(tmp: Path, **extra) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
            "HOME": str(tmp / "home"), **extra}


def _codes(snap: dict) -> set:
    return {w["code"] for w in snap["warnings"]}


def _raw_db(path: Path, rows: list[tuple]) -> None:
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE session_items (session_id TEXT NOT NULL,"
        " seq INTEGER NOT NULL, payload TEXT NOT NULL,"
        " sha256 TEXT NOT NULL, created_at TEXT NOT NULL,"
        " PRIMARY KEY (session_id, seq))")
    db.executemany("INSERT INTO session_items VALUES (?,?,?,?,?)",
                   rows)
    db.commit()
    db.close()


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        # ── 不存在：真零 + 默认上限 + 不建目录/库 ──
        snap = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)
        s = snap["session_items"]
        check("不存在：exists False/大小 session 条目全真零",
              s["exists"] is False and s["db_file_bytes"] == 0
              and s["sessions"] == 0 and s["total_items"] == 0
              and s["total_payload_bytes"] == 0
              and s["bad_shape_rows"] == 0)
        check("默认上限口径 500/8MiB/1000 + opts 可覆盖明说",
              s["default_caps"] == {"max_items": 500,
                                    "max_bytes": 8 * 1024 * 1024,
                                    "max_sessions": 1000}
              and "per-driver opts" in s["caps_note"]
              and s["integrity_verified"] is False)
        check("不存在零 issues 不误报", s["issues"] == [])
        check("只读不建 .agent-stack 目录/库",
              not (tmp / "home" / ".agent-stack").exists())
        check("render 不存在明说 + 默认上限",
              "session_items 库: 不存在" in SD.render_text(snap)
              and "默认上限 500 条" in SD.render_text(snap))
        json.dumps(snap, ensure_ascii=False)
        check("snapshot 含 session_items 面且可 JSON 序列化",
              "session_items" in snap)

        # ── 真库真数 + immutable 只读字节不变 ──
        db_path = tmp / "db" / "session-items.db"
        a = SessionItems("a", db_path)
        a.add_items([{"role": "user", "content": "你好"},
                     {"role": "assistant", "content": "hello"}])
        a.close()
        b = SessionItems("b", db_path)
        b.add_items([{"role": "user", "content": "x" * 100}])
        stats = b.stats()
        b.close()
        env = _env(tmp, AGENT_STACK_SESSION_ITEMS_DB=str(db_path))
        before = {p.name: p.read_bytes()
                  for p in db_path.parent.iterdir() if p.is_file()}
        s = SD.session_states(env)
        after = {p.name: p.read_bytes()
                 for p in db_path.parent.iterdir() if p.is_file()}
        check("真数：session/条目/payload/单 session 最大",
              s["sessions"] == 2 and s["total_items"] == 3
              and s["total_payload_bytes"]
              == stats["total_payload_bytes"]
              and s["max_items_per_session"] == 2
              and s["max_payload_bytes_per_session"]
              == stats["payload_bytes"], str(s))
        check("大小分开报且合计 = stats 口径",
              s["db_file_bytes"] == s["size_bytes"] + s["wal_bytes"]
              + s["shm_bytes"]
              and s["size_bytes"] == db_path.stat().st_size
              and s["journal_mode"] == "wal"
              and s["auto_vacuum"] == 2
              and s["allocated_bytes"]
              == s["page_size"] * s["page_count"])
        check("已 checkpoint immutable 打开，文件集/字节不变",
              s["read_mode"] == "immutable" and before == after,
              f"{sorted(before)} -> {sorted(after)}")
        check("阈值内无 issues 不误报", s["issues"] == [])
        text = SD.render_text(SD.snapshot(
            store=store, env=env, config_dir=cfg_dir))
        check("render 真数行",
              "session_items 库: 大小" in text
              and "session 2、条目 3" in text
              and "单 session 最大 2 条" in text)

        # ── 路径口径 ──
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB="~/custom.db"))
        check("DB env 优先且 ~ 按注入 HOME 展开",
              s["path"] == str(tmp / "home" / "custom.db")
              and s["path_source"] == "env")
        s = SD.session_states({})
        check("注入 env 无 DB/HOME 路径计数全 null 不偷读",
              s["path"] is None and s["exists"] is None
              and s["sessions"] is None and s["total_items"] is None
              and s["db_file_bytes"] is None
              and s["default_caps"]["max_items"] == 500)

        # ── 活跃 WAL：mode=ro 读到未 checkpoint 行，不新建文件 ──
        live_path = tmp / "live" / "session-items.db"
        live = SessionItems("live", live_path)
        live.add_items([{"role": "user", "content": "wal"}])
        names_before = sorted(p.name for p in live_path.parent.iterdir())
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(live_path)))
        names_after = sorted(p.name for p in live_path.parent.iterdir())
        check("活跃 WAL 读到行 + mode=ro + 不新建文件",
              s["read_mode"] == "ro" and s["sessions"] == 1
              and s["total_items"] == 1 and s["wal_bytes"] > 0
              and names_before == names_after,
              f"{names_before} -> {names_after} {s['error']}")

        # ── 非空 WAL 缺 -shm：计数 null，不新建 -shm 不漏读 ──
        copy_path = tmp / "copy" / "session-items.db"
        copy_path.parent.mkdir()
        shutil.copy(live_path, copy_path)
        shutil.copy(str(live_path) + "-wal", str(copy_path) + "-wal")
        live.close()
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(copy_path)))
        check("WAL 缺 -shm：error/计数 null/大小照常/不新建 -shm",
              bool(s["error"]) and "缺 -shm" in s["error"]
              and s["sessions"] is None and s["total_items"] is None
              and s["wal_bytes"] > 0
              and not Path(str(copy_path) + "-shm").exists())
        snap = SD.snapshot(store=store, config_dir=cfg_dir, env=_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(copy_path)))
        warn = next((w for w in snap["warnings"]
                     if w["code"] == "session_items_unreadable"), None)
        check("读不出进 warnings error 级带 remedy",
              warn is not None and warn["level"] == "error"
              and snap["level"] == "error")

        # ── 坏形状行 + 超默认上限 ──
        raw_path = tmp / "raw.db"
        rows = [("s0", i, '{"role":"user"}', "x" * 64,
                 "2026-12-23 10:00:00") for i in range(1, 502)]
        rows += [(f"s{i}", 1, '{"role":"user"}', "x" * 64,
                  "2026-12-23 10:00:00") for i in range(1, 1001)]
        rows.append(("", 1, b"\x00\x01", "x" * 64,
                     "2026-12-23 10:00:00"))
        _raw_db(raw_path, rows)
        snap = SD.snapshot(store=store, config_dir=cfg_dir, env=_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(raw_path)))
        s = snap["session_items"]
        check("超默认上限真数（session/单 session 条数）",
              s["sessions"] == 1002 and s["total_items"] == 1502
              and s["max_items_per_session"] == 501
              and s["sessions_over_default_max_items"] == 1)
        check("坏形状行计数（空 session_id/blob payload）",
              s["bad_shape_rows"] == 1)
        codes = _codes(snap)
        check("超默认上限/坏形状进 warnings 且明说 opts 口径",
              "session_items_over_default_caps" in codes
              and "session_items_bad_shape_rows" in codes
              and any("per-driver opts" in w["message"]
                      for w in snap["warnings"]
                      if w["code"]
                      == "session_items_over_default_caps"))

        # ── 接近默认上限只记 info 不进 warnings ──
        near_path = tmp / "near.db"
        _raw_db(near_path,
                [(f"s{i}", 1, "{}", "x" * 64, "2026-12-23 10:00:00")
                 for i in range(900)])
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(near_path)))
        check("接近默认上限 info issue",
              any(i["code"] == "session_items_near_default_caps"
                  and i["level"] == "info" for i in s["issues"]))

        # ── 读不出形状：目录/非 SQLite/缺表/孤儿侧文件 ──
        dir_path = tmp / "dir.db"
        dir_path.mkdir()
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(dir_path)))
        check("路径是目录 error 计数 null",
              bool(s["error"]) and s["sessions"] is None
              and s["db_file_bytes"] is None)
        text_path = tmp / "text.db"
        text_path.write_text("not sqlite", encoding="utf-8")
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(text_path)))
        check("非 SQLite error 计数 null 大小照常",
              bool(s["error"]) and s["sessions"] is None
              and s["size_bytes"] == text_path.stat().st_size)
        empty_path = tmp / "empty.db"
        db = sqlite3.connect(empty_path)
        db.execute("CREATE TABLE other (x)")
        db.commit()
        db.close()
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(empty_path)))
        check("缺 session_items 表 error 不冒充空库",
              bool(s["error"]) and "缺 session_items" in s["error"]
              and s["sessions"] is None)
        orphan = tmp / "orphan.db"
        Path(str(orphan) + "-wal").write_bytes(b"wal")
        s = SD.session_states(_env(
            tmp, AGENT_STACK_SESSION_ITEMS_DB=str(orphan)))
        check("孤儿侧文件 error 计数 null",
              bool(s["error"]) and s["exists"] is False
              and s["sessions"] is None and s["wal_bytes"] == 3)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
