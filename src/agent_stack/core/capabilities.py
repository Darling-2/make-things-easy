"""角色能力注册表 —— **只有一份**。

为什么要有这个模块
------------------
用户 2026-11-02：「让所有 agent 都能调用工具和修改文件，不限制他的能力。
比如探索者等也可以写探索报告，这是例子，需要泛化理解。」

在此之前，"某个角色能用哪些工具"散落在三处，而且互相矛盾：
  · `scripts/pipeline.py` 的 ROLE_TOOLSETS —— executor 只有 4 个，planner 多两个，
    checker/scribe 掉进默认值，**根本没有 explorer**；
  · `scripts/life.py` 的 ROLE_SESSIONS —— propose/audit 只有 terminal,file；
  · 两份提示词各自再描述一遍"你没有工具"。
于是同一个角色在两条线里能力不同，加一个角色要改三处，漏一处就静默降级。

这里统一成一条规则：**所有角色默认同一套完整工具集**。
角色之间的差别只在**写到哪**（life 的可写目录）和**提示词怎么说**，
不在"能不能用工具"。能力不是权限边界——真正的边界是 worktree + 验证 +
盲审 + 合并（角色口径见仓库根 AGENTS.md §2）。

只依赖标准库：这个模块会被 life / flow / 测试同时 import，
不能把任何第三方依赖带进加载期。
"""
from __future__ import annotations

import os
from pathlib import Path

# 所有角色的默认工具集。
#
# 任务角色线（pipeline + life + bridge）以这里为**唯一来源**。
# 各入口仍保留显式环境变量覆盖（AGENT_STACK_TOOLSETS / AGENT_BRIDGE_TOOLSETS），
# 那是运维压成本的手段，不是角色能力定义。
#
# 例外：pipeline 的**盲审**（audit/plan_review）是控制面直接组装的裁决调用，
# 不是任务角色——它刻意不拿工具，因为执行过程不在它的输入里。给它工具而
# 不隐藏执行记录，会破坏"独立判断"这条边界。life 的 audit 走的是带工具
# 会话，但 attempts/ 被 --tmpfs 遮掉（见 scripts/life.py）。
FULL_TOOLSETS = (
    "terminal,file,skills,web,search,memory,todo,vision,"
    "code_execution,session_search,delegation"
)

# 管理者是**只读复核**角色：它要核对事实（读文件、查网页、检索），
# 但没有任何改系统 / 跑命令 / 派活的通道。
#
# 这不是提示词里的"请不要改"，是工具集边界：`terminal` / `code_execution`
# 能重启服务、`delegation` 能派一个带工具的 agent——给了它们，"只读"就只是
# 一句口头约定。审计的盲审路径也不给工具；管理者不同，它**需要读仓库**
# 才能核对"这个函数到底存不存在"，所以给只读工具，不给执行工具。
#
# **`checker` 不在这里，是刻意的。** 这个名字在两个流程里指的不是同一件事：
#   · v2 的 `role=checker` 是一种**任务角色**（`TASK_TYPE["checker"]="review"`），
#     它的产物是一份评审报告，提示词要求"用工具真的去看、跑只读命令、结论带
#     file:line"——terminal 是它取证的手，映射成只读会**降低**在跑的循环的
#     评审质量，而且是静默降低。
#   · v3 的终审/复核走 `Checker.inspect()`，那是**只判不改**的会话，
#     由调用点显式要 `REVIEW_TOOLSETS`（见 `agents/checker.py`）。
# 区分依据是"这次会话在流程里的位置"，不是角色名。想给某个角色加只读，
# 先确认它不会因为拿不到 terminal 而再也拿不出证据。
#
# 刻意不给 memory / vision / session_search：管理者是一次性复核会话，
# 不需要跨会话记忆或读图；它们只会把系统提示撑大，而辅助模型窗口一小，
# 就会把整轮判成 "conversation too long"（辅助模型窗口小，多一轮历史就溢出）。
REVIEW_TOOLSETS = "file,web,search"

# 可执行评审（V5 蓝图 D3，2026-11-06）：终审/复核在**产物快照副本**里跑
# （隔离见 agents/checker.inspect 的说明），因此审查者可以有手——能执行、
# 能装依赖进副本、能跑端到端。真实工作区不动；结论里的 repro 会被控制面
# 在同一份副本里重放校验。
REVIEW_EXEC_TOOLSETS = "terminal,file,web,search,code_execution"

# 深度下限（V5 设计值，非实测；会话中位 2 次工具调用 / 524 输出 token 的
# 直接对策）。低于下限的评审判 shallow_review——不合格的是评审者，重派
# 而不是放行。放 checker 模块常量而不是面板旋钮：它们是"评审算不算数"
# 的定义的一部分，改动应走测试而不是滑块。
REVIEW_DEPTH = {"min_tool_calls": 12, "min_exec": 1, "min_output_tokens": 1500}

# 角色 → 提示词文件（相对仓库根）。
# propose/audit/implement 的提示词在 life.py 里内联生成（要拼发现、产物、
# 事实基线），没有独立 md，登记成 None 表示"不由本模块提供"。
ROLE_PROMPTS: dict[str, str | None] = {
    "planner": "roles/planner.md",
    "executor": "roles/executor.md",
    "explorer": "roles/explorer.md",
    "checker": "roles/checker.md",
    "scribe": "roles/scribe.md",
    "manager": "roles/manager.md",
    "propose": None,
    "audit": None,
    "implement": None,
}

#: **真正的工作流 agent**：能被规划者派成一个部分、有独立会话/写集/审查环。
#: 这是控制台“角色”页与拓扑图的唯一口径。
AGENT_ROLES = {"explorer", "planner", "executor", "checker", "assembler"}

#: 系统机制，不是可派 agent：
#:   · manager  —— 体检/提议（只读复核，不接项目工作流）
#:   · handoff  —— 上下文超限时的程序化交接（总结、造包、派生新会话）
#:   · scribe   —— 历史角色，职责已并入 assembler 的多来源汇编/交付报告
#: 它们可以有自己的提示词和会话，但不进工作流清单、不画进 agent 拓扑。
SERVICE_ROLES = {"manager", "handoff", "scribe"}

PIPELINE_ROLES = {"planner", "executor", "explorer", "checker", "assembler"}
LIFE_ROLES = {"propose", "audit", "explore", "implement"}
MANAGER_ROLES = {"manager"}
ALL_ROLES = PIPELINE_ROLES | LIFE_ROLES | MANAGER_ROLES | SERVICE_ROLES

# 环境变量覆盖沿用旧语义：运维可以现场调，不用改代码。
# **在调用时读**，不是 import 时读——测试要能改完环境变量立刻生效，
# 而模块级常量会让"改了 env 却没变"看起来像 bug。
ENV_OVERRIDE = "AGENT_STACK_TOOLSETS"


def role_toolsets(role: str) -> str:
    """这个**角色**默认能用的工具集。

    已知角色和未知角色**返回同一套**。未知角色不降级是刻意的：
    新增角色时最坏的情况是"提示词没写"，不该是"能力悄悄少一半"——
    后者不会报错，只会让新角色看起来"什么都做不了"。

    唯一例外是管理者：它是**只读复核**角色，工具集刻意不含 terminal /
    code_execution / delegation（见 REVIEW_TOOLSETS 的说明，以及为什么
    `checker` **不在**那里）。

    注意：这是**按角色名**的默认值。"某一次会话该不该只读"是流程位置决定
    的，不是名字决定的，所以只读复核会话由调用点显式传 `toolsets`
    （`agents/checker.py:inspect`），不改这里的映射。
    """
    override = os.environ.get(ENV_OVERRIDE, "").strip()
    if override:
        return override
    if str(role) == "manager":
        return REVIEW_TOOLSETS
    return FULL_TOOLSETS


def session_capabilities(role: str, toolsets: str | None = None) -> dict:
    """本次会话的能力画像（审计可见）：工具集 + 是否具备外部检索。

    统一从角色能力表派生，不靠角色提示词自述；具体驱动是否支持由
    运行时兜底，但控制面/审计能明确看到该 Unit 的探索者有没有 web/search。
    """
    ts = str(role_toolsets(role) if toolsets is None else toolsets)
    names = {x.strip() for x in ts.split(",") if x.strip()}
    return {
        "role": str(role),
        "toolsets": ts,
        "web_search": bool(names & {"web", "search"}),
        "terminal": "terminal" in names,
    }


def role_prompt(role: str, stack: Path | str) -> str:
    """读角色提示词。没有登记或文件缺失 → 空串（调用方拼接时自然跳过）。

    找不到文件不抛异常：提示词是"怎么说"，能力是"能不能做"。
    缺提示词的角色仍然能干活，只是少一段角色说明。
    """
    rel = ROLE_PROMPTS.get(str(role))
    if not rel:
        return ""
    try:
        p = Path(stack) / rel
        if p.is_file():
            return p.read_text(encoding="utf-8")
    except OSError:
        return ""
    return ""


def can_delegate(role: str) -> bool:
    """任务角色都能派子 agent；管理者不能（它没有 delegation 工具）。

    防炸不靠"关掉这个能力"，靠两道真闸：嵌套深度 ≤3（进程树判定，
    环境变量伪造不了）与并发上限。把能力关掉只会让角色退化成串行，
    而串行并不更安全，只是更慢。管理者是例外：它要是能派活，
    "只读复核"就变成了"换个 agent 去改"，而且它的判断会被子 agent 的过程污染。
    """
    return str(role) != "manager"
