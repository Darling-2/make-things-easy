#!/usr/bin/env python3
"""交付物回填/索引重建 —— 把已交付 topic 的最终产物集中到 ~/deliverables/。

用法：
  python3 scripts/collect_deliverables.py                 # 补缺 + 重建索引
  python3 scripts/collect_deliverables.py --index         # 只重建索引
  python3 scripts/collect_deliverables.py --all           # 全部已交付重收一遍
  python3 scripts/collect_deliverables.py --topic NAME    # 只收一个（可加 --force）

due 任务 deliverables（every_h=24）自动跑补缺——正常情况下交付钩子在
关闭时就收集了，这里只兜底（钩子失败/手工关闭的 topic）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import deliverables as DLV  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--index", action="store_true", help="只重建索引，不回填")
    ap.add_argument("--all", action="store_true", help="已有交付也重收（换清单格式时用）")
    ap.add_argument("--topic", default="", help="只处理一个 topic（可尚未结束，需 --force）")
    ap.add_argument("--force", action="store_true", help="允许重收/收在飞快照")
    a = ap.parse_args()
    store = TopicStore()
    if a.index:
        idx = DLV.rebuild_index()
        print(f"索引重建：{idx['count']} 个交付")
        return 0
    if a.topic:
        t = store.load(a.topic)
        if not store.exists(a.topic):
            print(f"topic 不存在：{a.topic}", file=sys.stderr)
            return 1
        if t.phase != "closed" and not a.force:
            print(f"{a.topic} 还没交付（phase={t.phase}）；要收快照加 --force",
                  file=sys.stderr)
            return 1
        m = DLV.collect(store, a.topic, log=print)
        print(f"{'已收集' if m else '没有 workspace，未收集'}：{a.topic}")
        return 0 if m else 1
    n = DLV.backfill(store, force=a.all, log=print)
    print(f"回填 {n} 个（其余已收集）" if not a.all else f"重收 {n} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
