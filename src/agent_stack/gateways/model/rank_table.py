"""模型排序表读取与家族归一（低层，不依赖 policy / providers）。

从 `gateways/model/policy.py` 抽出：`policy.entries()`、`providers.family()` 与
`catalog` 等共用同一张 `config/model-rank.json` 与同一套家族别名归一，避免
`providers → policy → providers` 的导入环。缓存键包含路径 + mtime_ns + size，
换表（`AGENT_STACK_RANK`）或重写文件都会立即失效。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ... import config

_rank_cache: tuple[tuple, list[dict]] | None = None


def _rank_path() -> Path:
    """排序表的位置。默认 `config/model-rank.json`。

    `AGENT_STACK_RANK` 可以指到别处——两个真实用途：
      1. 在 worktree 里跑测试时，读**分支**的表而不是部署仓库的；
      2. 用一份候选表做灰度，不改线上那份。
    """
    p = os.environ.get("AGENT_STACK_RANK")
    return Path(p) if p else (config.CONFIG / "model-rank.json")
def _norm_group(e: dict) -> str:
    """家族归一的组键：忽略大小写与所有分隔符。

    `group` 的定义是"同一个模型的不同供应商行"，但表里同一个底座模型
    会被写成多种形式：`gptoss120b` / `gpt oss 120b`、
    `agenttools` / `agent-tools`、`metaai` / `meta-ai`。它们必须归到
    同一个键上，否则 `family` 归一就是漏的。
    """
    raw = str(e.get("group") or e.get("model") or "")
    return "".join(ch for ch in raw.lower() if ch.isalnum())


def _canonical_families(rows: list[dict]) -> None:
    """按归一 group 投票选家族名（票数优先、短名/字典序兜底），原地写回。"""
    votes: dict[str, dict[str, int]] = {}
    for e in rows:
        fam = str(e.get("family") or "").strip()
        if not fam:
            continue
        v = votes.setdefault(_norm_group(e), {})
        v[fam] = v.get(fam, 0) + 1
    canon = {k: sorted(v.items(),
                       key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]
             for k, v in votes.items()}
    for e in rows:
        fam = canon.get(_norm_group(e))
        if fam:
            e["family"] = fam


def _group_buckets(rows: list[dict]):
    """按 group 分桶并保序（首次出现顺序），返回 (buckets, order)。"""
    buckets: dict[str, list[dict]] = {}
    order: list[str] = []
    for e in rows:
        g = str(e.get("group") or e["model"])
        if g not in buckets:
            buckets[g] = []
            order.append(g)
        buckets[g].append(e)
    return buckets, order


def _entry_alive(x: dict) -> bool:
    return bool(x.get("alive", True))


def _entry_sort_key(m: dict):
    """组内排序：可用在前，再按分数降序。"""
    return (0 if _entry_alive(m) else 1,
            -float(m.get("score") or 0))


def _group_sort_key(g: str, buckets: dict):
    """组间排序：含可用成员的组优先，再按组内最高分降序。"""
    members = buckets[g]
    any_alive = any(_entry_alive(m) for m in members)
    best = max(float(m.get("score") or 0) for m in members)
    return (0 if any_alive else 1, -best, g)


def entries() -> list[dict]:
    """按能力从高到低返回条目。同 group（同模型不同供应商）相邻。

    缓存按路径 + mtime_ns + size 失效——改 json / 换表后不用重启进程。
    """
    global _rank_cache
    p = _rank_path()
    try:
        st = p.stat()
        sig = (str(p), st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001  # noqa: swallow（没有排序表就退回空）
        return []
    if _rank_cache and _rank_cache[0] == sig:
        return _rank_cache[1]
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（坏文件当空，别让调用方崩）
        return []
    rows = [e for e in (d.get("entries") or []) if e.get("model")]

    # ── 家族别名归一（2026-11-02）──────────────────────────────
    #
    # 为什么必须在**读表时**做：跨家族盲审拿 `family` 做排除。表里同一个
    # 底座模型的不同行把 family 写成了不同形式，排除就等于没排除——
    # 实测 `gpt-oss-120b` 的 family 是 `gpt-oss`，而 `GPT OSS 120B` 是
    # `gpt oss 120b`、`openai/gpt-oss-120b` 甚至被 providers 判成 `openai`。
    # 结果是执行者用 gpt-oss、裁判仍可能是同一个底座，自我偏好直接回来。
    #
    # 口径：同一个归一化 group 内取**出现最多**的 family；票数相同取更短的
    # 写法（`mistral` 胜过 `ministral-14b-latest`），仍并列取字典序。
    # 这样任何别名组合都会收敛到**同一个字符串**，而不是"各自看着都对、
    # 互相却不相等"。
    #
    # **只改内存返回值，不改文件**：`model-rank.json` 由探测脚本重建，
    # 手工修一次下次又漂；归一必须跟着代码走。
    _canonical_families(rows)

    # 排序契约（2026-10-31 定）：**以 group 为单位，可用性优先，再按分数**。
    #
    # 为什么按 group 而不是按条目排：同一个模型的网关版和 AMD 版必须相邻
    # （先试另一家供应商再降级）。按条目排会让"一个可用一个不可用"的组被
    # 拆成两段——第一版就是这样，测试立刻抓到了。
    #
    # 为什么可用性压过分数：实测 28 个候选里 13 个不可用（502/HTML/超时），
    # 而它们恰好占着分数榜前几名。只按分数排，每次运行都要先在死模型上
    # 浪费一次调用才知道它挂了——一晚就是这么烧掉额度的。
    #
    # `alive` 是上次探测的快照（probe 脚本写入）。没探测过的按"可用"处理
    # （乐观），由运行时冷却兜底。
    buckets, order = _group_buckets(rows)

    grouped: list[dict] = []
    # 组间：可用性优先、再按组内最高分；组内可用在前、再按分数。
    for g in sorted(order, key=lambda g: _group_sort_key(g, buckets)):
        grouped.extend(sorted(buckets[g], key=_entry_sort_key))
    _rank_cache = (sig, grouped)
    return grouped
