"""CLI 命令（status/observe/audit/integrate/revert/run）与单实例锁（自 scripts/life.py 拆出）。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

from agent_stack.apps.life_runtime import host as _H


def revert(attempt_id: str) -> int:
    """回滚某次自动落地。落错东西的时候要能一条命令退回去。"""
    st = _H().load_state()
    rec = next((x for x in (st.get("integrated") or []) if x.get("attempt") == attempt_id), None)
    if not rec:
        print(f"没有 attempt {attempt_id} 的落地记录")
        return 1
    # revert 要落新提交：身份显式给（硬化关全局配置，不靠用户 gitconfig）
    r = _H()._gitrun(
        ["-c", "user.name=life", "-c", "user.email=life@local",
         "revert", "--no-edit", rec["commit"]], cwd=_H().STACK)
    if r.returncode != 0:
        print(f"回滚失败：{(r.stderr or r.stdout)[:200]}")
        return 1
    st["integrated"].remove(rec)
    st["last_integrated_at"] = st["integrated"][-1]["at"] if st["integrated"] else None
    _H().save_state(st)
    print(f"已回滚 {rec['commit']}（{', '.join(rec.get('files') or [])}）")
    return 0


def cmd_status() -> None:
    st = _H().load_state()
    print(f"循环轮次   {st.get('cycles', 0)}")
    print(f"上次运行   {st.get('last_run') or '从未'}")
    print(f"上次落地   {st.get('last_integrated_at') or '从未'}")
    integ = st.get("integrated") or []
    print(f"累计落地   {len(integ)} 次")
    for x in integ[-3:]:
        print(f"  · {x.get('at')}  {x.get('commit')}  {x.get('problem')}")
    arch = sorted(_H().ARCHIVE.glob("*.jsonl")) if _H().ARCHIVE.is_dir() else []
    n = sum(1 for f in arch for _ in f.read_text(encoding="utf-8", errors="replace").splitlines())
    print(f"档案记录   {n} 条（{len(arch)} 天）")
    if arch:
        last = arch[-1].read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if last:
            try:
                r = json.loads(last[-1])
                print(f"最近一次   {r.get('verdict')} / 落地={r.get('integrated')} / {r.get('problem')}")
            except Exception:  # noqa: BLE001  # noqa: swallow（最后一行解析不了就不打印"最近一次"这一格，不编内容）
                pass


def acquire_lock():
    """单实例锁。

    systemd 单元里已经有 flock，但**手动跑 life.py 会绕过它**——实测中
    手动一轮和服务一轮同时开跑，写进同一个 attempt 目录，互相踩。
    锁放在脚本里，两条路径才都管得住。
    """
    try:
        _H().LIFE.mkdir(parents=True, exist_ok=True)
        fh = (_H().LIFE / ".lock").open("a+")
    except Exception:  # noqa: BLE001  # noqa: swallow（life锁文件建不起来返回degraded，本轮不与服务轮次抢跑）
        return "degraded"
    try:
        _H().FILELOCK.lock(fh, exclusive=True, blocking=False)
        return fh
    except OSError:
        fh.close()
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="自主循环：观察→提议→实现→盲审→集成")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status")
    sub.add_parser("observe")
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--seed", default="", help="人工指定问题：标题|证据|验收标准")
    r.add_argument("--force", action="store_true",
                   help="无视用户活跃与预算，强制跑一轮（排障用）")
    a = sub.add_parser("audit")
    a.add_argument("attempt")
    i = sub.add_parser("integrate")
    i.add_argument("attempt")
    rv = sub.add_parser("revert", help="回滚某次自动落地")
    rv.add_argument("attempt")

    args = ap.parse_args()

    for d in (_H().FINDINGS, _H().PROPOSALS, _H().ATTEMPTS, _H().ARCHIVE, _H().MEMORY):
        d.mkdir(parents=True, exist_ok=True)

    if args.cmd == "status":
        _H().cmd_status()
        return 0
    if args.cmd == "observe":
        facts = _H().observe()
        for f in _H().derive_findings(facts):
            print(f"[{f['severity']}] {f['title']}")
            print(f"   证据：{f['evidence'][:200]}")
            print(f"   验收：{f['measurable']}")
        return 0
    if args.cmd == "revert":
        return _H().revert(args.attempt)
    if args.cmd == "audit":
        v = _H().audit(args.attempt)
        print(json.dumps(v, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "integrate":
        d = _H().ATTEMPTS / args.attempt
        prop = json.loads((d / "proposal.json").read_text(encoding="utf-8"))
        v = json.loads((d / "verdict.json").read_text(encoding="utf-8"))
        print(json.dumps(_H().integrate(args.attempt, v, prop), ensure_ascii=False, indent=2))
        return 0

    lock = _H().acquire_lock()
    if lock is None:
        print("另一个 life 循环正在跑，本轮跳过（它会跑完）")
        return 0
    try:
        res = _H().run(dry_run=getattr(args, "dry_run", False),
                  seed=getattr(args, "seed", ""),
                  if_idle=not getattr(args, "force", False))
        print(json.dumps({k: v for k, v in res.items() if k != "proposal"},
                         ensure_ascii=False, indent=2))
    finally:
        if lock != "degraded":
            try:
                lock.close()
            except Exception:  # noqa: BLE001  # noqa: swallow（锁关不掉留给进程退出收尸，不影响已经跑完的这一轮）
                pass
    return 0
