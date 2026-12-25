#!/usr/bin/env python3
"""swarm 复用第四十四批：session 淘汰/裁剪计数持久化。

钉住：库内 meta 表累计淘汰 session/淘汰条目/裁剪条目/裁剪
字节，add 事务内与删行同账（失败回滚计数不虚增）、跨重开
累计不清零；旧库（无 meta 表）doctor 只读面计数 null 明说
未迁移不冒充 0，首次经 SessionItems 打开自动迁移、历史行
原样、计数从迁移时点起算（counters_since 明示）；clear/pop
显式操作不计入；计数形状坏 stats/doctor 写 null + warn。
全程临时目录 + 真 sqlite，不起服务、不连网。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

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
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _env(tmp: Path, db_path: Path) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
            "AGENT_STACK_SESSION_ITEMS_DB": str(db_path),
            "HOME": str(tmp / "home")}


tmp = Path(tempfile.mkdtemp(prefix="swarm-session-evict-"))

print("\n[A] 新库迁移种子与条数裁剪计数")
db = tmp / "a.db"
s = SessionItems("a", db, max_items=2, max_bytes=None,
                 max_sessions=None)
st = s.stats()
check("新库计数种子全 0 + counters_since 明示",
      st["evicted_sessions_total"] == 0
      and st["evicted_items_total"] == 0
      and st["trimmed_items_total"] == 0
      and st["trimmed_payload_bytes_total"] == 0
      and bool(st["counters_since"]), str(st))
s.add_items([{"n": i} for i in range(5)])
st = s.stats()
check("条数裁剪计数（裁 3 条、字节真数）",
      st["trimmed_items_total"] == 3
      and st["trimmed_payload_bytes_total"] == 21
      and st["items"] == 2, str(st))
s.add_items([{"n": 5}, {"n": 6}])
check("裁剪计数累计不清零", s.stats()["trimmed_items_total"] == 5)
since = s.stats()["counters_since"]
s.close()
s = SessionItems("a", db, max_items=2, max_bytes=None,
                 max_sessions=None)
check("重开累计保留、counters_since 不重置",
      s.stats()["trimmed_items_total"] == 5
      and s.stats()["counters_since"] == since)
check("pop/clear 显式操作不计入裁剪",
      s.pop_item() == {"n": 6} and s.clear_session() == 1
      and s.stats()["trimmed_items_total"] == 5)
s.close()

print("\n[B] 字节裁剪与 session 淘汰计数")
db2 = tmp / "b.db"
b = SessionItems("bytes", db2, max_items=None, max_bytes=120,
                 max_sessions=None)
for i in range(6):
    b.add_items([{"role": "user", "content": f"第{i}条" + "x" * 20}])
st = b.stats()
check("字节裁剪计数条数与字节一致",
      st["trimmed_items_total"] == 6 - b.count()
      and st["trimmed_payload_bytes_total"] > 0
      and st["payload_bytes"] <= 120, str(st))
b.close()
db3 = tmp / "c.db"
for sid in ("s1", "s2", "s3"):
    x = SessionItems(sid, db3, max_sessions=3)
    x.add_items([{"role": "user", "content": sid},
                 {"role": "assistant", "content": sid + "!"}])
    x.close()
raw = sqlite3.connect(str(db3))
for sid, ts in (("s1", "2026-01-01"), ("s2", "2026-01-02"),
                ("s3", "2026-01-03")):
    raw.execute("UPDATE session_items SET created_at=? || ' 00:00:00'"
                " WHERE session_id=?", (ts, sid))
raw.commit()
raw.close()
s4 = SessionItems("s4", db3, max_sessions=3)
s4.add_items([{"role": "user", "content": "s4"}])
st = s4.stats()
check("淘汰计数（1 session / 2 条目）+ 名单留痕",
      s4.last_evicted_sessions == ["s1"]
      and st["evicted_sessions_total"] == 1
      and st["evicted_items_total"] == 2, str(st))
s5 = SessionItems("s5", db3, max_sessions=3)
s5.add_items([{"role": "user", "content": "s5"}])
check("淘汰计数跨实例累计",
      s5.stats()["evicted_sessions_total"] == 2
      and s5.stats()["evicted_items_total"] == 4)
s4.close()
s5.close()

print("\n[C] 旧库迁移：doctor 先 null、打开后起算")
db4 = tmp / "old.db"
raw = sqlite3.connect(str(db4))
raw.execute(
    "CREATE TABLE session_items (session_id TEXT NOT NULL,"
    " seq INTEGER NOT NULL, payload TEXT NOT NULL,"
    " sha256 TEXT NOT NULL, created_at TEXT NOT NULL,"
    " PRIMARY KEY (session_id, seq))")
# 旧行 payload 不必过 sha 校验（doctor 不验、迁移不读 payload）
raw.executemany(
    "INSERT INTO session_items VALUES (?,?,?,?,?)",
    [("old", i, '{"n":%d}' % i, "0" * 64, "2026-01-01 00:00:00")
     for i in (1, 2, 3)])
raw.commit()
raw.close()
env = _env(tmp, db4)
face = SD.session_states(env)
check("旧库无 meta 表：计数 null + 未迁移 info，不冒充 0",
      face["meta_table_exists"] is False
      and face["evicted_sessions_total"] is None
      and face["trimmed_items_total"] is None
      and face["counters_since"] is None
      and any(i["code"] == "session_items_counters_not_migrated"
              and i["level"] == "info" for i in face["issues"]),
      str(face["issues"]))
raw = sqlite3.connect(str(db4))
tables = {r[0] for r in raw.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
raw.close()
check("doctor 只读不迁移（meta 表仍不存在）",
      "session_items_meta" not in tables)
old = SessionItems("new", db4, max_items=1, max_bytes=None,
                   max_sessions=None)
old.add_items([{"n": 1}, {"n": 2}])
st = old.stats()
check("打开自动迁移：计数从迁移时点起算、旧行原样保留",
      st["trimmed_items_total"] == 1
      and st["total_items"] == 4
      and bool(st["counters_since"]), str(st))
old.close()
face = SD.session_states(env)
check("迁移后 doctor 读计数真数 + counters_since",
      face["meta_table_exists"] is True
      and face["trimmed_items_total"] == 1
      and face["evicted_sessions_total"] == 0
      and bool(face["counters_since"]), str(face))

print("\n[D] 事务同账与计数形状坏")
db5 = tmp / "d.db"
t = SessionItems("t", db5, max_items=1, max_bytes=None,
                 max_sessions=None)
t.add_items([{"n": 1}])
raw = sqlite3.connect(str(db5))
raw.execute(
    "CREATE TRIGGER boom BEFORE UPDATE ON session_items_meta"
    " BEGIN SELECT RAISE(ABORT, 'boom'); END")
raw.commit()
raw.close()
try:
    t.add_items([{"n": 2}])
    check("计数落账失败整批回滚", False, "未抛错")
except sqlite3.Error:
    check("计数落账失败整批回滚（条目与计数都不虚增）",
          t.get_items() == [{"n": 1}]
          and t.stats()["trimmed_items_total"] == 0)
raw = sqlite3.connect(str(db5))
raw.execute("DROP TRIGGER boom")
raw.execute("UPDATE session_items_meta SET value='abc'"
            " WHERE key='trimmed_items_total'")
raw.commit()
raw.close()
check("计数形状坏 stats 写 null 不冒充 0",
      t.stats()["trimmed_items_total"] is None
      and t.stats()["evicted_sessions_total"] == 0)
t.close()
face = SD.session_states(_env(tmp, db5))
check("计数形状坏 doctor null + warn",
      face["trimmed_items_total"] is None
      and any(i["code"] == "session_items_counter_bad_shape"
              and i["level"] == "warn" for i in face["issues"]),
      str(face["issues"]))

print("\n[E] doctor render 与不存在真零")
store = TopicStore(tmp / "topics")
cfg = tmp / "config"
cfg.mkdir()
snap = SD.snapshot(store=store, env=_env(tmp, db3), config_dir=cfg)
text = SD.render_text(snap)
check("render 带累计淘汰/裁剪与起算时点",
      "累计淘汰 2 session/4 条" in text and "起算" in text, text[-400:])
snap = SD.snapshot(store=store, env=_env(tmp, tmp / "none.db"),
                   config_dir=cfg)
face = snap["session_items"]
check("库不存在计数真零、meta 表不存在明示",
      face["exists"] is False
      and face["evicted_sessions_total"] == 0
      and face["trimmed_items_total"] == 0
      and face["meta_table_exists"] is False
      and face["counters_since"] is None)

print(f"\n{_ok} 通过 / {len(_bad)} 失败")
if _bad:
    print("失败：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
