"""topic 与它的标签。

v2 的 topic 只有 name / goal / paused / role。来源（人还是自主）从未被记录，
于是"人的任务要抢占一切"这条规则无处落地——系统分不清哪个是人的。
v3 把 origin 与 priority 做成 topic 的必填字段，优先级由 origin 推导，
不允许调用方自己传一个数字（自报优先级等于没有优先级）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract
from .enums import Origin, PRIORITY_OF, TopicPhase


@dataclass(frozen=True)
class TopicTag(Contract):
    """来源标签。`submitted_by` 是具体的人/agent 名，用于回溯。"""

    origin: str = Origin.HUMAN.value
    submitted_by: str = ""
    channel: str = ""            # cli / telegram / external-hermes / conductor / manager
    note: str = ""
    #: 外部提交的幂等键与回传地址。空 = 不需要外部回传。
    #: `reply_to` 是外部入口自己的会话标识（如 telegram:chat、wecom:user、
    #: external-hermes:session）；系统不解释它的语义，只原样带回。
    request_id: str = ""
    reply_to: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    @property
    def priority(self) -> int:
        """优先级**只由 origin 决定**，不接受外部传入。"""
        return PRIORITY_OF.get(self.origin, PRIORITY_OF[Origin.AUTONOMOUS.value])


@dataclass(frozen=True)
class Topic(Contract):
    name: str = ""
    goal: str = ""
    phase: str = TopicPhase.RECEIVED.value
    tag: TopicTag = field(default_factory=TopicTag)
    created_at: str = ""
    updated_at: str = ""

    # 抢占留痕：被谁暂停、暂停时在哪个阶段。
    # `paused_at` 单独存一份而**不**复用 `updated_at`：账本里任何一次写都会刷
    # updated_at，拿它当"停了多久"的起点，等于允许任何一个后来者替这个 topic
    # 把冷却时钟拨回零——冷却就变成摆设。写 PAUSED 时由 store 打戳。
    paused_by: str = ""
    paused_at_phase: str = ""
    paused_at: str = ""

    # 各阶段轮数，用于判停滞（不是总轮数——"规划跑了 9 轮"和"执行跑了 9 轮"
    # 是两种完全不同的病）
    rounds: dict = field(default_factory=dict)

    parent: str = ""             # fork 自哪个 topic
    finding_id: str = ""         # 自主来源：对应哪条 Finding
    final_commit: str = ""
    closed_reason: str = ""

    #: 判死时**处在哪个阶段**。`closed_reason` 是一句给人看的话，从它反推
    #: 阶段等于读中文句子猜状态；而"人看完之后放回去"必须知道该回到哪一步
    #: （见 `flow.intake.retry`）。所以这是账本里的一格，不是日志里的一句。
    failed_at_phase: str = ""

    #: 自动复盘重试计数（高自主：failed 的 topic 由自主线带教训重试，
    #: 超过面板 autonomy.auto_retry_max 次才真正转人工）。人 `flow retry`
    #: 不消耗也不清零这个计数——人放回是人看到的希望，与机器的自救分开记。
    auto_retries: int = 0
    #: 指数冷却（跳过续做策略）：重试额度用尽又无可交付时，重置计数并拉长
    #: 下次自愈的等待——failed 不再是"等人"的终点，只是慢下来的自愈。
    auto_backoff_s: int = 0
    #: failed 教训提炼的时间戳（一条失败只"吃透"一次，不重复烧模型）。
    auto_lesson_at: str = ""

    #: 阶梯救援已用过的时间戳（V5-D4：每 topic 一次，防无限续命）。
    ascent_done: str = ""
    ascent_phases: dict = field(default_factory=dict)
    recovery_resets: int = 0
    recovery_replanned: bool = False
    quarantine_reason: str = ""

    #: 队列调序戳：人（或外部工具）把它提前时打的时间戳。同优先级内
    #: boost 过的排最前、按戳倒序（后提前的更靠前）；空 = 默认先进先出。
    #: 只动排序不动优先级——"调换顺序"是同档内的自由，不是插队到别的档。
    queue_boost: str = ""
    #: 上一次真正开始推进的时间（同优先级轮转用）。空 = 从未跑过，
    #: 排序时回落到 created_at。没有它，FIFO 会让一个卡住的老 topic
    #: 永久占住单通道调度器。
    last_started_at: str = ""

    #: 汇总这一轮实际用的模型。终审要靠它把汇总者的家族也排除出裁判候选——
    #: 汇总报告本身就是被审材料的一半。进账本而不是只留在内存：topic 可能
    #: 在汇总之后、终审之前重启，那时内存里的东西全没了，而"少排一个家族"
    #: 在裁决日志里只表现为一句降级。
    assembly_model: str = ""

    #: **待交付**的人工意见。键是反馈槽（`plan` / `workstream:p1` / `assembly` /
    #: 阶段名），值是原话。生产者开跑前读它、跑成后清它——它是队列不是历史，
    #: 历史在 `interventions/` 与 `events.jsonl` 里。
    #: 放在 topic 账本里而不是进程内存：推进器随时会被 systemd 重启，而
    #: "人说过的话"不能因为一次重启就消失。
    human_feedback: dict = field(default_factory=dict)

    #: **待交付的检查者意见**（键同上：`plan` / `discovering` / `assembly`）。
    #: 它和 `human_feedback` 分家，因为两者的生命周期相反：人的话取走即清
    #: （说过了），检查者的话要**留到那一条缺陷被判通过为止**。合成一条队列
    #: 会让"人说过但没送到"和"检查者说过但还没修好"变成同一格账，而这两件事
    #: 的处置完全不同（前者要重发，后者要接着改）。
    #: 存盘而不是放内存：推进器每个 tick 都可能换一班进程，而
    #: "上一轮检查者挑了什么"正是下一轮规划者唯一缺的那句话。
    review_feedback: dict = field(default_factory=dict)

    #: 交付契约（Epic 切片写入）。空 = 普通 topic，不启用真实世界交付闸门。
    #: 形状：
    #:   {"project": {"name","root","cli"},
    #:    "requirements": [{id, text, req_class, priority, cmd, approval,
    #:                      min_evidence, steps, persona}],
    #:    "open_ended": bool, "source_epic": str, "milestone": str}
    #: 它把「这条 topic 原本要交付什么」从一句目标文本变成可执行、可回查的账。
    delivery: dict = field(default_factory=dict)

    # ── 递归三角单元字段（B0b，W2 契约层迁移）──────────────────
    #: 全部带默认值，默认值语义 = "本批无单元行为"：旧代码路径完全不变，
    #: from_dict 对不含这些字段的旧 meta.json 补默认（contracts/base.py 的
    #: 只取认识字段/缺省补默认机制），downgrade 删键后重读也不炸。
    engine_version: str = ""     # quad_step_v1 | unit_runner_v1 | 空=旧在飞
    unit_id: str = ""            # 全局单元 id，B2 起生成；本批恒空
    root_topic_id: str = ""      # 根 Topic 全局 id；本批恒空（parent :58 不复用）
    unit_kind: str = "container"
    depth: int = 0
    control_state: str = "active"        # active|paused|suspended|quarantined
    resume_phase: str = ""
    terminal_outcome: str = ""           # succeeded|partial|failed|cancelled
    rev: int = 0                         # CAS 用，本批恒 0（B1/B2 接线）
    children: list = field(default_factory=list)          # 子 Topic 名列表（B2 起消费）
    blackboard: str = ""
    epoch: int = 0
    escalation_round: int = 0
    repair_round: int = 0
    plan_fp: str = ""
    plan_fp_history: list = field(default_factory=list)
    planner_phase: str = "head"
    degraded: list = field(default_factory=list)
    budget: dict = field(default_factory=dict)            # 仅根：{max_calls,max_tokens,max_active_wall_h,max_total_units}
    budget_state: str = "ok"
    suspend_ts: float = 0.0
    total_units: int = 0
    skeleton_version: int = 0
    skeleton_hash: str = ""
    roster: list = field(default_factory=list)            # [UnitRosterEntry dict]，修订版 B2

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        if isinstance(d, dict) and isinstance(d.get("tag"), dict):
            d = {**d, "tag": TopicTag.from_dict(d["tag"])}
        return _from_dict(cls, d)

    @property
    def priority(self) -> int:
        return self.tag.priority

    @property
    def is_human(self) -> bool:
        return self.tag.origin == Origin.HUMAN.value

    def bump(self, phase: str) -> int:
        """某阶段轮数 +1，返回新值。纯函数式地返回，不改自身（frozen）。"""
        return int(self.rounds.get(phase, 0)) + 1
