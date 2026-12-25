#!/usr/bin/env python3
"""swarm 复用第四十二批：session_items 上限保护（不接文件轮转）。

评估结论钉住：session_items 是 SQLite 多 session 共库的工作记忆，
不接 ledger_rotation 改名归档（会搬走其他 session/连接写旧
inode）；有界形态是存储层裁剪——条数/字节/session 数三上限，
生产包装层默认不再传 None 绕过默认上限，淘汰留痕不静默，
裁剪后剩余行 sha256 完整性口径不变。
全程临时目录 + 真 sqlite，不起服务、不连网。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.agents.drivers.session_history import (  # noqa: E402
    SessionHistoryDriver, maybe_wrap)
from agent_stack.store.session_items import (  # noqa: E402
    DEFAULT_MAX_BYTES, DEFAULT_MAX_ITEMS, DEFAULT_MAX_SESSIONS,
    SessionIntegrityError, SessionItems)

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


tmp = tempfile.mkdtemp(prefix="swarm-session-ledger-")
db = Path(tmp) / "sessions.db"

print("\n[A] 默认上限与包装层不再绕过")
s = SessionItems("a", db)
check("存储层默认 500 条/8MiB/1000 session",
      (s.max_items, s.max_bytes, s.max_sessions)
      == (DEFAULT_MAX_ITEMS, DEFAULT_MAX_BYTES, DEFAULT_MAX_SESSIONS)
      == (500, 8 * 1024 * 1024, 1000))
s.close()


class _Inner:
    name = "fake"

    def run(self, req):  # pragma: no cover - 本测试不真跑驱动
        raise AssertionError


wrapped = SessionHistoryDriver(_Inner(), db)
check("包装层默认上限与存储层一致（不再 None 绕过）",
      (wrapped.max_items, wrapped.max_bytes, wrapped.max_sessions)
      == (500, DEFAULT_MAX_BYTES, DEFAULT_MAX_SESSIONS))
wrapped2 = maybe_wrap(_Inner(), {"session_items": str(db),
                                 "session_items_max_items": 7,
                                 "session_items_max_bytes": 4096})
check("maybe_wrap opts 上限解析透传",
      wrapped2.max_items == 7 and wrapped2.max_bytes == 4096
      and wrapped2.max_sessions == DEFAULT_MAX_SESSIONS)
try:
    maybe_wrap(_Inner(), {"session_items": True,
                          "session_items_max_items": "x"})
    check("opts 上限写错明确报错", False, "未抛错")
except ValueError:
    check("opts 上限写错明确报错", True)
for kwargs in ({"max_bytes": 0}, {"max_sessions": -1},
               {"max_bytes": True}):
    try:
        SessionItems("bad", db, **kwargs)
        check(f"非法上限 {kwargs} 报错", False, "未抛错")
    except ValueError:
        check(f"非法上限 {kwargs} 报错", True)

print("\n[B] 字节上限裁最旧、单条超限整批拒绝")
b = SessionItems("bytes", db, max_items=None, max_bytes=120,
                 max_sessions=None)
for i in range(6):
    b.add_items([{"role": "user", "content": f"第{i}条" + "x" * 20}])
items = b.get_items()
check("字节超限裁最旧、保留最近且合计不超限",
      0 < len(items) < 6
      and items[-1]["content"].startswith("第5条")
      and b.stats()["payload_bytes"] <= 120,
      f"len={len(items)} bytes={b.stats()['payload_bytes']}")
before = b.count()
try:
    b.add_items([{"role": "user", "content": "好"},
                 {"role": "user", "content": "y" * 500}])
    check("单条超限整批拒绝", False, "未抛错")
except ValueError:
    check("单条超限整批拒绝且不写一半", b.count() == before)
other = SessionItems("other", db, max_items=None, max_bytes=120,
                     max_sessions=None)
other.add_items([{"role": "user", "content": "别人的"}])
check("字节裁剪只作用本 session",
      other.get_items()[0]["content"] == "别人的"
      and b.count() == before)

print("\n[C] session 数上限 LRU 淘汰留痕")
db2 = Path(tmp) / "many.db"
for sid in ("s1", "s2", "s3"):
    x = SessionItems(sid, db2, max_sessions=3)
    x.add_items([{"role": "user", "content": sid}])
    x.close()
# 人工拉开更新时间，避免同秒定序靠 session_id 的偶然性掩盖 LRU
raw = sqlite3.connect(str(db2))
raw.execute("UPDATE session_items SET created_at='2026-01-01 00:00:00'"
            " WHERE session_id='s1'")
raw.execute("UPDATE session_items SET created_at='2026-01-02 00:00:00'"
            " WHERE session_id='s2'")
raw.execute("UPDATE session_items SET created_at='2026-01-03 00:00:00'"
            " WHERE session_id='s3'")
raw.commit()
raw.close()
s4 = SessionItems("s4", db2, max_sessions=3)
s4.add_items([{"role": "user", "content": "s4"}])
check("超限淘汰最久未更新的其他 session 并留痕",
      s4.last_evicted_sessions == ["s1"]
      and s4.stats()["sessions"] == 3
      and s4.get_items()[0]["content"] == "s4")
s2 = SessionItems("s2", db2, max_sessions=3)
check("未淘汰 session 历史原样", s2.get_items()[0]["content"] == "s2")
s1 = SessionItems("s1", db2, max_sessions=None)
check("被淘汰 session 失忆重开（保留窗口取舍）", s1.get_items() == [])
s4.add_items([{"role": "assistant", "content": "续"}])
check("未超限 add 不淘汰、名单重置", s4.last_evicted_sessions == [])

print("\n[D] 显式 None opt-out 与完整性不受裁剪影响")
free = SessionItems("free", db2, max_items=None, max_bytes=None,
                    max_sessions=None)
free.add_items([{"role": "user", "content": "z" * 5000}] * 3)
check("三维显式 None 不设限（调用方自担）", free.count() == 3)
raw = sqlite3.connect(str(db))
raw.execute("UPDATE session_items SET payload=? WHERE session_id='bytes'"
            " AND seq=(SELECT MAX(seq) FROM session_items"
            "          WHERE session_id='bytes')",
            ('{"content":"篡改","role":"user"}',))
raw.commit()
raw.close()
try:
    b.get_items()
    check("裁剪后剩余行篡改仍被 sha256 检出", False, "未抛错")
except SessionIntegrityError:
    check("裁剪后剩余行篡改仍被 sha256 检出", True)

print("\n[E] stats 与 auto_vacuum")
st = s4.stats()
check("stats 真数（session/条数/字节/文件大小）",
      st["sessions"] >= 3 and st["items"] == 2
      and st["payload_bytes"] > 0
      and isinstance(st["db_file_bytes"], int)
      and st["db_file_bytes"] > 0, str(st))
raw = sqlite3.connect(str(Path(tmp) / "fresh.db"))
fresh = SessionItems("f", Path(tmp) / "fresh.db")
mode = raw.execute("PRAGMA auto_vacuum").fetchone()[0]
check("新库 auto_vacuum=INCREMENTAL(2)", mode == 2, f"mode={mode}")
fresh.close()
raw.close()

for store in (b, other, s4, s2, s1, free):
    store.close()

print(f"\n{_ok} 通过 / {len(_bad)} 失败")
if _bad:
    print("失败：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
