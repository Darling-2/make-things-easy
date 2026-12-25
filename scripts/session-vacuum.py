#!/usr/bin/env python3
"""session-vacuum.py — 存量 session_items 库 auto_vacuum 迁移
（第四十六批，显式 opt-in 维护入口）。

存量库（auto_vacuum=NONE/FULL）只声明 pragma 不生效、裁剪/
淘汰后的 incremental_vacuum 空转、文件只涨不缩；迁到
INCREMENTAL 须 VACUUM 全库重写一次。系统默认不自动做（大库
耗时、需独占），本脚本是唯一维护入口：

    session-vacuum.py                 dry-run 报告，不动库
    session-vacuum.py --yes           真迁移（默认先备份副本）
    session-vacuum.py --yes --no-backup
    session-vacuum.py --db PATH --json

库定位：--db > AGENT_STACK_SESSION_ITEMS_DB >
~/.agent-stack/session-items.db。应在停写窗口跑（关长连接
驱动）；活跃写者会让 VACUUM 报 locked、原库不动。迁移前
integrity + 逐行 sha256 核对，备份落 `<库>.pre-vacuum-*.bak`
（0600，确认无误后自行删除）；迁移后复核行数/摘要。
退出码：0 已迁移/已增量/dry-run/库不存在，1 迁移失败，
2 参数错误（写错词不假装跑了维护）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.store.session_items import (  # noqa: E402
    default_session_items_path, migrate_auto_vacuum)

_USAGE = ("用法: session-vacuum.py [--db PATH] [--yes] "
          "[--no-backup] [--json|--help]")


def _render(report: dict) -> str:
    before, after = report["before"], report["after"]
    lines = [f"session db: {report['path']}",
             f"status: {report['status']}"]
    if before:
        lines.append(
            f"迁移前: auto_vacuum={before['auto_vacuum']} "
            f"items={before['items']} sessions={before['sessions']} "
            f"page_count={before['page_count']} "
            f"freelist={before['freelist_count']} "
            f"db_file_bytes={before['db_file_bytes']}")
    if after and report["status"] == "migrated":
        lines.append(
            f"迁移后: auto_vacuum={after['auto_vacuum']} "
            f"items={after['items']} sessions={after['sessions']} "
            f"page_count={after['page_count']} "
            f"freelist={after['freelist_count']} "
            f"db_file_bytes={after['db_file_bytes']}")
    if report["backup_path"]:
        lines.append(f"备份: {report['backup_path']}"
                     "（确认无误后自行删除）")
    if report["status"] == "dry_run" and report["would_migrate"]:
        lines.append("dry-run 未动库；停写窗口内加 --yes 真迁移")
    if report["status"] == "not_exists":
        lines.append("库不存在，未建空库")
    if report["error"]:
        lines.append(f"error: {report['error']}")
    return "\n".join(lines)


def run(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    db_path: Path | None = None
    yes = no_backup = as_json = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--db" and i + 1 < len(args):
            db_path = Path(args[i + 1]).expanduser()
            i += 2
        elif arg == "--yes":
            yes = True
            i += 1
        elif arg == "--no-backup":
            no_backup = True
            i += 1
        elif arg == "--json":
            as_json = True
            i += 1
        else:
            print(_USAGE, file=sys.stderr)
            return 2
    report = migrate_auto_vacuum(
        db_path or default_session_items_path(),
        dry_run=not yes, backup=not no_backup)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_render(report))
    return 1 if report["status"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(run())
