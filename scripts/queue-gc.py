#!/usr/bin/env python3
"""queue-gc.py — 清掉消息队列里的死水

为什么需要
----------
`message_queue/` 只写不删。三类消息永远不会被消费：

  · `status_report`（房间广播的每 agent 副本）—— bridge 只触发 request，
    所以这些消息永远是 unread。实测房间测试发 2 条，`human` 的 pending
    就变成 7，看板上全是"待处理"，其实是自己发的广播。
  · `response`（agent 的回话）—— 发起方是人时没人读。
  · 已读且已完成的历史消息。

不清理的后果不是烧 token，而是**看板读数失真**：pending 永远不为 0，
真的卡住的消息反而看不出来。而且 `agent-dashboard` 每次刷新要 stat
整个队列，几千条时明显变慢。

两段式，先"标记已读"再"删除"
----------------------------
  1. 非触发类消息（status_report / response）超过 --read-after-hours
     仍未被读 → 标成已读。它们**物理上不可能被消费**（bridge 只认
     request/task_assignment），继续算 pending 只是自欺。
  2. 超过 --days 天且不是待办的消息才删文件。

保留规则（保守）
----------------
  · request / task_assignment：只要没到 failed_terminal 就一直留着
  · 任何 state 为 claimed/running 的不动（可能正在跑）

用法
----
    queue-gc.py                 # 清理，打印结果
    queue-gc.py --dry-run       # 只看会做什么
    queue-gc.py --days 7
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

# 队列根走网关的同一份 queue_root()（认 AGENT_STACK_QUEUE / AGENT_STACK_HOME）：
# 脚本里再写一遍 `Path.home()/".hermes"/...` 会在 AGENT_STACK_HOME 隔离的
# home 里清错目录（或对着空目录说"无事可做"）。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.gateways.message.queue import queue_root  # noqa: E402

QUEUE = queue_root()
KEEP_TYPES = {"request", "task_assignment"}
KEEP_STATES = {"claimed", "running"}


def _mark_read(path: Path) -> bool:
    """把一条消息标成已读+已完成。原子写，失败返回 False。"""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（消息文件读坏就不标已读返回False，坏消息留待人工看）
        return False
    if d.get("read") and d.get("state") == "succeeded":
        return False
    d["read"] = True
    d.setdefault("state", "succeeded")
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001  # noqa: swallow（已读标记原子写失败返回False，原消息文件保持未动）
        return False


def _try_unlink(path: Path) -> bool:
    """尝试删除文件；删不掉（被搬走/权限）返回 False 交给调用方跳过。"""
    try:
        path.unlink()
        return True
    except OSError:  # noqa: swallow（删不掉就跳过这一个：多半刚被别的轮次处理，下一轮再清）
        return False


def _is_retryable_trigger(d: dict, st, cutoff: float) -> bool:
    """触发类消息是否应保留：可重试状态留；空 state 的孤儿在新文件宽限期内留。"""
    state = str(d.get("state") or "")
    if state not in ("succeeded", "failed_terminal", ""):
        return True
    if state == "" and st.st_mtime > cutoff:
        # 还新，可能只是桥还没来得及认领
        return True
    return False


def _should_mark_read(d: dict, st, read_cutoff: float) -> bool:
    """非触发类、未读且超过已读宽限期的消息，标记已读。"""
    return (d.get("type") not in KEEP_TYPES
            and not d.get("read")
            and st.st_mtime < read_cutoff)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=3.0)
    ap.add_argument("--read-after-hours", type=float, default=1.0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not QUEUE.is_dir():
        print("队列不存在，无事可做")
        return 0

    now = time.time()
    cutoff = now - args.days * 86400
    read_cutoff = now - args.read_after_hours * 3600
    removed = marked = kept = 0
    freed = 0
    per_agent: dict[str, int] = {}

    for f in QUEUE.glob("*/*.json"):
        try:
            st = f.stat()
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            # 坏文件（半截 JSON）也删掉，它只会让 bridge 每次报错
            if not args.dry_run and not _try_unlink(f):
                continue
            removed += 1
            continue

        state = str(d.get("state") or "")
        if state in KEEP_STATES:
            kept += 1
            continue

        if d.get("type") in KEEP_TYPES and _is_retryable_trigger(d, st, cutoff):
            # 触发类消息的保留命运：succeeded/failed_terminal 与旧孤儿按天数删；
            # 可重试状态与宽限期内的新孤儿留着。
            kept += 1
            continue

        # 第一段：非触发类消息标已读，让 pending 反映真实情况
        if _should_mark_read(d, st, read_cutoff):
            if args.dry_run or _mark_read(f):
                marked += 1
            kept += 1
            continue

        if st.st_mtime > cutoff:
            kept += 1
            continue

        if not args.dry_run and not _try_unlink(f):
            continue
        removed += 1
        freed += st.st_size
        per_agent[f.parent.name] = per_agent.get(f.parent.name, 0) + 1

    verb = "将删除" if args.dry_run else "已删除"
    mverb = "将标记已读" if args.dry_run else "已标记已读"
    print(f"{verb} {removed} 条，{mverb} {marked} 条，保留 {kept} 条，释放 {freed / 1024:.1f} KB")
    for name, n in sorted(per_agent.items(), key=lambda x: -x[1])[:10]:
        print(f"  {name:<14} {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
