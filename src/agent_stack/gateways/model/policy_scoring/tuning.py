"""模型租约、亲和等待、冷却台阶等面板可调策略常量与解释函数。

从 policy.py 抽出；保留在既有 policy_scoring 包内，避免新增模型目录顶层实现模块。
"""

from __future__ import annotations






# 租约 = **心跳式**，不是"最长 20 分钟"。
#
# 为什么改：原来只有 pid 存活 + 20 分钟 TTL 两个条件，于是出现一种情况——
# 进程还活着（比如 bridge 卡住、或某个 shell 替 agent 持有），但会话早就
# 不干活了，优质模型被长期占着，别的 agent 只能用次一档的。
#
# 用户的要求：**只有正在干活的会话才占模型**；停掉的会话不能一直占着优质模型，
# 但也不能删它的会话状态（它可能随时重启）。
#
# 所以：持有者每 HOLD_HEARTBEAT 秒续一次；超过 HOLD_TTL 没续就自动释放。
# 进程死了也立刻释放（pid 检查）。**只释放"模型使用权"，不碰会话本身。**
HOLD_TTL = 120              # 2 分钟没心跳 → 释放（心跳间隔的 4 倍，容忍抖动）
HOLD_HEARTBEAT = 30         # 建议续租间隔
STALE_AFTER = 90            # 超过这个时长没心跳，状态里标为 stale（只是提示）

# ── 模型亲和 ────────────────────────────────────────────────
# 用户的要求：**重启时优先用回原来的模型**，因为切换一次代价很大
# （上下文要重新 prime、tokenizer 不同、缓存全失效）。
#
# 所以除了"按能力排序选"，还记一条"这个角色上次用的是谁"。
# 下次同样的角色来要模型，先试那个；它只是在冷却的话**宁可等一会儿**
# 也不切走——等 20 秒比切一次便宜。
AFFINITY_MAX_WAIT = 45      # 首选模型冷却剩余 ≤ 这个值就等它，不切换
AFFINITY_TTL = 12 * 3600    # 亲和保留 12 小时：同一工作流内够粘，跨项目会自然轮换
                            # （30 天会把整个角色永久钉在一个模型上，700+ 免费池
                            #   实际只用得到 3~5 个，额度很快打满）
COOLDOWN_STEPS = (45, 120, 240, 420)
STATE_NAME = "model-policy.json"


def _affinity_wait() -> int:
    """首选模型最多愿意等多久（秒）——面板值优先，模块常量只是退路。

    这个数决定"等原模型"还是"切走"，直接影响长回合并上下文要不要白白重
    prime。写死在源码里就等于编译期决定了 agent 的耐心，面板必须调得动。
    """
    try:
        from agent_stack import limits as _L
        v = _L.overlay_models_policy().get("affinity_max_wait")
        if v is not None:
            return max(0, int(v))
    except Exception:  # noqa: BLE001  面板不可用时保持既有策略  # noqa: swallow（面板不可用时保持既有策略）
        pass
    return AFFINITY_MAX_WAIT


def _cooldown_steps() -> tuple[int, ...]:
    """失败退避台阶。面板给的是"秒"列表，长度不限——台阶越多，越往后越耐心。"""
    try:
        from agent_stack import limits as _L
        v = _L.overlay_models_policy().get("cooldown_steps")
        if isinstance(v, (list, tuple)) and v:
            return tuple(max(1, int(x)) for x in v)
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时保持既有冷却表）
        pass
    return COOLDOWN_STEPS
