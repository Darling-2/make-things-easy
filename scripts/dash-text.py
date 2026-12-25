#!/usr/bin/env python3
"""dash-text.py — 终端版 agent 看板（一眼看清谁在干什么）"""
import json
import re
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现

DASH = Path(__file__).resolve().parent / "agent-dashboard.py"
HOPS = re.compile(r"\[\[hops:\d+\]\]")


def clean(s: str) -> str:
    """去掉 hops 标记，压平空白。"""
    return " ".join(HOPS.sub("", s or "").split())


def main() -> int:
    try:
        raw = PEXEC.run(
            [sys.executable, str(DASH), "--once"],
            capture_output=True, text=True, timeout=30,
        ).stdout
        d = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 取不到看板数据: {exc}", file=sys.stderr)
        return 1

    print()
    print(f"  {'Agent':<14}{'状态':<12}{'在干什么':<52}")
    print("  " + "─" * 78)
    for a in d["agents"]:
        if a["running"]:
            st = "▶ 执行中"
            cur = clean(a["current"]) or "（无 prompt）"
        elif a["pending"]:
            st = f"待处理 {a['pending']}"
            cur = clean(a["last_content"]) or "—"
        else:
            st = "空闲"
            cur = clean(a["last_content"]) or "—"
        print(f"  {a['name']:<14}{st:<12}{cur[:50]}")

    r = d["resources"]
    c = d["tasks"]["counts"]
    s = d["rsi"]
    print()
    print(f"  内存 {r['mem_avail_mb']}/{r['mem_total_mb']} MB   温度 {r['temp_c']}°C   负载 {r['load'][0]}")
    print(f"  任务  完成 {c['completed']} · 排队 {c['queued']} · 运行 {c['running']} · 失败 {c['failed']}")
    rev = "从未" if s["review_ago_min"] is None else f"{s['review_ago_min']} 分钟前"
    print(f"  RSI   {s['counter']}/{s['threshold']}   上次复查 {rev}")

    msgs = d["messages"][:5]
    if msgs:
        print()
        print("  最近消息")
        for m in msgs:
            print(f"    {m['from']:<10}→ {m['to']:<10} [{m['type']}] {clean(m['content'])[:52]}")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
