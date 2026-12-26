#!/usr/bin/env python3
"""打印调用策略状态，供 doctor / status 使用。

输出（制表符分隔）：
    TOP       当前**实际**会选的前三名（已跳过冷却与占用）
    COOLING   冷却中的条目数
    HELD      被占用的条目数
    TOTAL     候选总数
    COOLTOP   冷却中最靠前的那个（帮人判断"最强的现在为什么不用"）

第一版 TOP 打的是排序表表头，于是出现"TOP 显示 kimi-k3，但它正在冷却"——
看的人会以为系统在用最强的，其实早换人了。**状态输出必须反映真实选择。**
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:
    from agent_stack.llm import policy
except Exception as exc:  # noqa: BLE001
    print(f"ERR\t无法导入 policy：{type(exc).__name__}: {exc}")
    raise SystemExit(1)

snap = policy.snapshot()
ents = snap["entries"]
avail = policy.available("status-probe")

top = ", ".join(f"{e['model']}@{e['provider']}" for e in avail[:3]) or "（全在冷却/占用）"
cooling = [e for e in ents if e["cooling_for"] > 0]
held = [e for e in ents if e["held_by"]]
stale = [e for e in held if e.get("hold_stale")]

print(f"TOP\t{top}")
print(f"COOLING\t{len(cooling)}")
print(f"HELD\t{len(held)}")
if held:
    h0 = held[0]
    held_by = h0["held_by"]
    held_model = h0["model"]
    hold_age = h0["hold_age"]
    print(f"HOLDDETAIL\t{held_by} 正在用 {held_model}（会话租约），"
          f"心跳 {hold_age}s 前"
          + ("（**已卡住**，超过 90s 没续租）" if h0.get("hold_stale") else "")
          + "；租约随会话结束释放，不阻止其他 agent 之后使用")
print(f"STALE\t{len(stale)}")
print(f"TOTAL\t{len(ents)}")
aff = (policy._read().get("affinity") or {})
if aff:
    items = sorted(aff.items())[:4]
    print("AFFINITY\t" + " | ".join(f"{k}→{v.get('model')}" for k, v in items)
          + "\t（只是同一会话槽的偏好，不是占用；其他 agent 随时可用）")
if cooling:
    c0 = cooling[0]
    print(f"COOLTOP\t{c0['model']}@{c0['provider']} 还要 {c0['cooling_for']}s"
          f"（连续失败 {c0['fails']} 次）")
