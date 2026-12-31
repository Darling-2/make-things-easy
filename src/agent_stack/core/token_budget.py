"""token_budget —— 全系统 max_tokens 预算的单一事实源（纯常量 + 纯函数）。

为什么收口到 core：推理模型的 reasoning tokens 计入 max_tokens，这条事实
先在规划（16384）与 checker（8192）两处被实测撞出来并各自写死，其余调用点
（lessons 700、manager 1200/1600、discuss 1200 覆盖 judge 默认、handoff
走 complete_json 默认 1500、planner 7200、strategy 2500、网关默认
1500/2000）仍停留在非推理模型的口径——预算被 reasoning 烧完时表现为
空 content / 截断 JSON，又被误判成"模型能力不行"并打进冷却。

口径：
  · max_tokens 是**上限不是花费**：非推理模型到 EOS 就停，多给不花钱；
    真正的代价只有失控长输出，而那由 timeout 与尝试预算封顶。
  · 每个角色一档，数值只在这里改；调用点引用常量，不再写裸数字。
  · 预算仍可能不够（材料更大 / reasoning 更长）：空响应与截断必须能被
    区分（gateway 的 EMPTY / TRUNCATED 标记、驱动层的同名错误），并由
    `escalate()` 有界升档重试一次，而不是同预算原地重试或换一圈候选
    把健康模型逐个打进冷却。升档上限 ESCALATION_CAP，不无界。
  · 反过来预算也可能超过小模型的输出上限（HTTP 400 提到 max_tokens）：
    `shrink()` 有界降档重试一次。两条路都在网关/驱动的重试环里封顶。

本模块零依赖（core 层），gateways/agents/flow/ops 都能引用而不成环。
"""
from __future__ import annotations

PROBE_TOKENS = 4
TEXT_TOKENS = 4096
JSON_TOKENS = 8192
JUDGE_TOKENS = 8192
PLAN_TOKENS = 16384
HANDOFF_TOKENS = 8192
MANAGER_TOKENS = 8192
LESSON_TOKENS = 8192
STRATEGY_TOKENS = 8192
ADVISOR_TOKENS = 1024
SMOKE_TOKENS = 80
API_AGENT_TOKENS = 16384

ESCALATION_CAP = 32768
SHRINK_FLOOR = 1024


def escalate(current: int) -> int:
    """空/截断后的一次升档：至少到 JSON 档、至少翻倍、封顶 ESCALATION_CAP。

    返回值 == current 表示已无可升（调用方应停止重试、如实报错）。
    """
    cur = int(current or 0)
    if cur >= ESCALATION_CAP:
        return cur
    return min(ESCALATION_CAP, max(cur * 2, JSON_TOKENS))


def shrink(current: int) -> int:
    """上游以 max_tokens 超限拒收时的一次降档：减半、地板 SHRINK_FLOOR。

    返回值 == current 表示已无可降（调用方应停止重试、如实报错）。
    """
    cur = int(current or 0)
    if cur <= SHRINK_FLOOR:
        return cur
    return max(SHRINK_FLOOR, cur // 2)


def is_token_limit_error(text: str) -> bool:
    """HTTP 400 类错误串是否在说"max_tokens 超过模型输出上限"。

    只认同时出现 400 与 token 上限措辞的——普通参数错误降档重试只会
    再错一次、白烧尝试预算。
    """
    low = str(text or "").lower()
    if "400" not in low:
        return False
    return any(mark in low for mark in (
        "max_tokens", "max_completion_tokens", "output token",
        "maximum output", "too large", "exceeds the maximum"))


__all__ = [
    "PROBE_TOKENS", "TEXT_TOKENS", "JSON_TOKENS", "JUDGE_TOKENS",
    "PLAN_TOKENS", "HANDOFF_TOKENS", "MANAGER_TOKENS", "LESSON_TOKENS",
    "STRATEGY_TOKENS", "ADVISOR_TOKENS", "SMOKE_TOKENS",
    "API_AGENT_TOKENS", "ESCALATION_CAP",
    "SHRINK_FLOOR", "escalate", "shrink", "is_token_limit_error",
]
