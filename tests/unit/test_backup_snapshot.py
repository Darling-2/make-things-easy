#!/usr/bin/env python3
"""state.db 在线快照 —— 备份里的库必须是"验证过能打开的"。

为什么值得钉：state.db 是 hermes-gateway 正在写的活库。cp 一份"看起来
成功"的坏快照比没有备份更糟（它顶着绿色清单占着保留轮换的位置）。
这个文件钉 backup._snap_db 的三条语义：
  [A] 快照内容与源一致，integrity_check 通过
  [B] 源库在快照后继续可写（backup API 不长期持锁，网关不因备份停摆）
  [C] 坏/缺库返回 (False, 原因) 而不是抛异常——make() 靠它决定"宁可报错"
全程临时目录，不碰真 ~/.hermes。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = tempfile.mkdtemp(prefix="dbsnap-")

try:
    import backup as B

    src = Path(tmp) / "state.db"
    dst = Path(tmp) / "state.db.snap"
    con = sqlite3.connect(src)
    con.execute("CREATE TABLE t (k TEXT)")
    con.execute("INSERT INTO t VALUES ('hello')")
    con.commit()
    con.close()

    # [A] 快照一致 + integrity ok
    ok, why = B._snap_db(src, dst)
    check("[A] 快照成功", ok, why)
    snap = sqlite3.connect(dst)
    rows = snap.execute("SELECT k FROM t").fetchall()
    check("[A] 内容一致", rows == [("hello",)], str(rows))
    ic = snap.execute("PRAGMA integrity_check").fetchone()[0]
    check("[A] integrity ok", ic == "ok", str(ic))
    snap.close()

    # [B] 源库快照后仍可写（不长期持锁）
    con = sqlite3.connect(src, timeout=2)
    con.execute("INSERT INTO t VALUES ('world')")
    con.commit()
    con.close()
    check("[B] 源库快照后仍可写", True)

    # [C] 缺库/坏库 → (False, 原因)，不抛
    ok2, why2 = B._snap_db(Path(tmp) / "nope.db", Path(tmp) / "x.snap")
    check("[C] 缺库返回 False", ok2 is False and bool(why2), str((ok2, why2)))
    bad = Path(tmp) / "bad.db"
    bad.write_bytes(b"this is not a sqlite file at all ....")
    ok3, why3 = B._snap_db(bad, Path(tmp) / "y.snap")
    check("[C] 坏库返回 False", ok3 is False and bool(why3), str((ok3, why3)))

    # [D] STATE_DB 落点定义在 ~/.hermes/state.db（别默默挪走）
    check("[D] STATE_DB 指向 ~/.hermes/state.db",
          Path(B.STATE_DB).as_posix().endswith(".hermes/state.db"),
          str(B.STATE_DB))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'全部通过' if not _bad else 'FAIL'}：{_ok} 过 / {len(_bad)} 挂")
sys.exit(1 if _bad else 0)
