"""关键路径优先调度：依赖图最长下游链进就绪评分。

此前 _ready_priority 只有 downstream 计数（能解锁多少个），
分不清"宽而浅"（解锁很多叶子）与"窄而深"（一条长链决定
总工期）：前者计数高却不决定完成时间，后者计数低却卡住
整棵树的收口。本模块补关键路径长度：从该 Unit 出发沿
dependents 边（depends_on 反向 + 子→父等待边）的最长链，
节点权重 = 剩余预算份额（share_path × 剩余比例），链长
即"这条链上还剩多少已承诺工作量"。

口径与护栏：
- 终态/retired 节点不计入、不穿越（已完成的不再被解锁，
  其父级若就绪会自己出现在 ready 里）；
- 环依赖不崩：DFS visiting 截断并标记 cycle，调度图环的
  fail-closed 仍由 _refresh_schedule 负责，本模块只保证
  评分不抛、不无限递归（显式栈/记忆化）；
- 剩余比例只在 spec.estimates.tokens 存在时按已耗估算，
  无估算按 1.0，不编造进度；
- 纯函数：输入 Unit 列表（鸭子类型），输出每 Unit 的
  {length, chain_nodes, downstream, cycle}，无 IO 无状态。
"""
from __future__ import annotations

from agent_stack.flow import budget_envelope as BE

TERMINAL_PHASES = {"COMPLETED", "FAILED"}


def _live(unit) -> bool:
    return (str(getattr(unit, "phase", "") or "") not in TERMINAL_PHASES
            and str(getattr(unit, "control_state", "") or "") != "retired")


def dependents_graph(units: list) -> dict[str, set[str]]:
    """解锁边：完成 X 能解锁谁。depends_on 反向 + 子完成解锁父。"""
    by_id = {u.unit_id: u for u in units}
    dependents: dict[str, set[str]] = {u.unit_id: set() for u in units}
    for unit in units:
        for dep in getattr(unit, "depends_on", None) or []:
            if dep in dependents:
                dependents[dep].add(unit.unit_id)
        parent = getattr(unit, "parent_id", "") or ""
        if parent in dependents:
            dependents[unit.unit_id].add(parent)
    # 只保留活节点之间的边：终态/retired 既不解锁也不被解锁
    return {uid: {x for x in nxt if x in by_id and _live(by_id[x])}
            for uid, nxt in dependents.items()
            if uid in by_id and _live(by_id[uid])}


def remaining_weight(unit, units_by_id: dict) -> float:
    """节点剩余工作量权重：份额路径 × 剩余比例（无估算=1）。"""
    share = BE.share_path(units_by_id, unit.unit_id)
    spec = getattr(unit, "spec", None) or {}
    estimates = spec.get("estimates") if isinstance(spec, dict) else None
    est_tokens = 0.0
    if isinstance(estimates, dict):
        try:
            est_tokens = float(estimates.get("tokens") or 0)
        except (TypeError, ValueError):
            est_tokens = 0.0
    if est_tokens <= 0:
        return share
    usage = getattr(unit, "usage", None) or {}
    spent = float(usage.get("tokens_in") or 0) + float(
        usage.get("tokens_out") or 0)
    remaining = 1.0 - spent / est_tokens
    # 已超估算仍留 5% 地板：节点还活着就还有收口工作，不归零
    return share * min(1.0, max(0.05, remaining))


def analyze(units: list) -> dict[str, dict]:
    """每活 Unit 的关键路径长度/链节点数/下游计数/环标记。

    length = 自身剩余权重 + 最长下游链；chain_nodes 同理计数。
    记忆化 DFS，环边截断为 0 并在环上节点标 cycle=True。
    """
    by_id = {u.unit_id: u for u in units}
    graph = dependents_graph(units)
    weights = {uid: remaining_weight(by_id[uid], by_id) for uid in graph}
    memo: dict[str, tuple[float, int]] = {}
    cycle_nodes: set[str] = set()

    def longest(uid: str, stack: tuple[str, ...]) -> tuple[float, int]:
        if uid in memo:
            return memo[uid]
        if uid in stack:
            cycle_nodes.update(stack[stack.index(uid):])
            return 0.0, 0
        best_len, best_nodes = 0.0, 0
        for nxt in graph.get(uid) or ():
            sub_len, sub_nodes = longest(nxt, stack + (uid,))
            if sub_len > best_len or (sub_len == best_len
                                      and sub_nodes > best_nodes):
                best_len, best_nodes = sub_len, sub_nodes
        result = (weights.get(uid, 0.0) + best_len, 1 + best_nodes)
        if uid not in cycle_nodes:
            memo[uid] = result
        return result

    out: dict[str, dict] = {}
    for uid in graph:
        length, nodes = longest(uid, ())
        seen: set[str] = set()
        pending = list(graph.get(uid) or ())
        while pending:
            cur = pending.pop()
            if cur in seen:
                continue
            seen.add(cur)
            pending.extend(graph.get(cur) or ())
        out[uid] = {"length": round(length, 6), "chain_nodes": nodes,
                    "downstream": len(seen),
                    "cycle": uid in cycle_nodes}
    return out


def critical_ids(ready_ids: list[str], analysis: dict[str, dict],
                 tolerance: float = 0.9) -> set[str]:
    """ready 中位于关键路径上的集合：链长 ≥ 最大链长×tolerance。

    收敛模式 wave=1 时只跑这批（整合相位由调用方另行保留）。
    无分析数据（全终态/空）返回空集，调用方回落原队列。
    """
    lengths = {uid: float((analysis.get(uid) or {}).get("length") or 0)
               for uid in ready_ids}
    top = max(lengths.values(), default=0.0)
    if top <= 0:
        return set()
    return {uid for uid, length in lengths.items()
            if length >= top * tolerance}
