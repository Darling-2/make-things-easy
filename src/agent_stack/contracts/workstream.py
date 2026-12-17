"""并行工作流。

这是 v3 与 v2 在"任务"上的核心差别。

v2 的任务是**线性清单**：planner 给 t1/t2/t3，schedule() 分波次，
每波跑完再跑下一波。它能表达"t2 依赖 t1"，但表达不了"这三件事是同一个
项目的三个部分，各自有自己的审查循环，互不阻塞"。

v3 的工作流是**独立的可交付单元**：
  · 有 `part`（哪个部分）
  · 有 `agent`（谁负责——流程不写死角色分支）
  · 有**自己的检查循环**（不通过就自己返工，不牵连别人）
  · 有 `depends_on`（只在真正有前后关系时才串行）

"按部分分解"的直接后果：一个 4 部分的项目，4 个 agent 同时开工，
最慢的那个决定总时长；而 v2 的波次分解里，波次宽度受写集不相交约束，
经常退化成串行。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract
from .enums import WorkstreamState


@dataclass(frozen=True)
class Workstream(Contract):
    id: str = ""
    topic: str = ""
    part: str = ""                  # 项目里的哪个部分
    agent: str = "executor"         # 由哪个角色负责（数据，不是分支）
    goal: str = ""
    write_set: list[str] = field(default_factory=list)
    read_set: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    #: 工作流形状策略（2026-11-14 任务适配口径）：
    #:   "direct" = 直传流转——依赖进入 REVIEWING（验证通过、产物已在共享
    #:   worktree）即满足，不等 checker；审查合并到下游与终审。
    #:   ""（默认）= 依赖须 checker 通过（passed）才交接。
    flow: str = ""
    #: 阶段号（计划声明 staged 时）：全部已规划部分完成后回规划者基于
    #: 事实再规划（多次汇总+多次规划拆分）。
    stage: int = 0
    difficulty: str = "normal"
    #: 交付契约里的需求 id（epic 的 r1/r2…）。计划必须把它们映射到部分，
    #: 终审按这个映射回查每条需求的验收命令与证据。
    requirement_ids: list[str] = field(default_factory=list)
    #: ── 方案五要素（v6.23，外部经验"方案期"内化）──────────────
    #: 边界场景的处理策略。执行者要照它做，检查者要照它判；空 = 计划
    #: 没写（规划闸会作为 advisory 交给计划审查，不静默放行）。
    edge_cases: list[str] = field(default_factory=list)
    #: UI/交互改动思路。涉及前端文件（html/css/jsx/tsx/vue/svelte）时必填。
    ui_impact: str = ""
    #: 需要人工决策的节点（没有就写"无"）。计划期把"该问人"的地方摆出来，
    #: 避免执行到一半才发现方向要人拍板。
    human_decisions: list[str] = field(default_factory=list)
    #: 文档影响：要更新哪份文档，或"无（理由）"。代码变了文档不跟着变
    #: 是五类长期失控之一，计划期就把它写成可验收的事项。
    docs_impact: str = ""
    #: 旧实现清理：替换方案后删掉哪些旧代码/多余兜底，或"无（理由）"。
    #: 不留投机性 fallback 与并列旧实现。
    cleanup: str = ""
    #: 跨部分共享约定（v6.24，Cognition 多智能体口径）：接口签名、命名、
    #: 数据形状、样式令牌等**并行部分必须共同遵守**的决定。计划期写一次，
    #: 每个执行者/检查者都读到同一份——不让并行 agent 各自做隐式决定。
    shared_context: str = ""
    #: 非空 = 这个部分在做**动作**而不是只写文件。目前只有
    #: `external_contact`：向第三方发消息/邮件/私信/表单/投稿/约采访。
    #: 这类部分在批准前不会起会话；批准后才允许执行，且必须留下证据。
    approval: str = ""
    #: 外部联系的动作内容（收件人、渠道、主题、正文、最少记录数）。
    #: 审批包按它的规范 JSON 计算哈希；内容一变旧批准自动失效。
    outreach: dict = field(default_factory=dict)
    state: str = WorkstreamState.PENDING.value
    rounds: int = 0
    branch: str = ""
    worktree: str = ""
    evidence: str = ""
    #: 实际写出这一部分产物的模型（会话回报的那个）。进账本而不是只留在内存：
    #: 终审要按它排除生产者家族，而 topic 可能在汇总/终审之前重启过——
    #: 重启后拿不到生产者名字，跨家族就只能"降级通过"，那正是审计要防的静默失效。
    model: str = ""
    last_defects: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    # ── 递归三角单元字段（B0b，W2 契约层迁移）──────────────────
    #: 全部带默认值，默认值语义 = "本批无单元行为"：旧代码路径完全不变。
    #: 现有 `rounds: int` 保留不动；autonomy.py 的双形兼容代码本批不动（B2 统一）。
    unit_id: str = ""
    role_phase: str = "explorer"          # explorer|executor
    control_state: str = "active"
    resume_phase: str = ""
    terminal_outcome: str = ""
    rev: int = 0
    dispatch_id: str = ""
    dispatch_pins: dict = field(default_factory=dict)
    digest_ref: str = ""
    contract_pins: dict = field(default_factory=dict)
    supplement_rounds: int = 0
    rework_round: int = 0
    promoted_to_topic_id: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    @property
    def done(self) -> bool:
        return self.state in WorkstreamState.terminal()

    @property
    def ok(self) -> bool:
        return self.state in WorkstreamState.successful()


@dataclass(frozen=True)
class WorkstreamResult(Contract):
    """一个工作流跑完的结论。汇总者读的就是这个。"""

    id: str = ""
    part: str = ""
    agent: str = ""
    state: str = ""
    rounds: int = 0
    duration: float = 0.0
    note: str = ""
    files: list[str] = field(default_factory=list)
    commit: str = ""
    #: 实际产出这份东西的模型（`AgentResult.model`，不是"配置里想用的模型"）。
    #: 终审要靠它排除生产者家族——没有这个字段，"跨家族审查"只是一个承诺。
    model: str = ""
    #: **这次执行压根没跑成**（上游 429/5xx、会话起不来）。它不是"做错了"：
    #: runner 要靠它决定"这一轮不计入 running_rounds，改记连续次数"。
    #: 没有这个字段时，runner 只能去嗅 `note` 里的中文——一句话改了措辞，
    #: 账就记错了。
    infra: bool = False
    #: **进程被要求停止**，这一轮没起会话（或会话被停止信号打死）。
    #: 和 `infra` 一样不记产物失败，但**不算上游故障次数**：把我们自己叫的停
    #: 记进"上游连续不可用"，会让一次正常重启变成一条转人工的假警报。
    stopped: bool = False

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)
