"""全部枚举值。集中在一处，避免"同一个概念两套词表"。

v2 的实测教训：`pipeline` 用 pass/reject/manual，`life` 用 accept/revise/abandon，
一道返回 `accept` 的闸被算成 reject，而**没有任何测试变红**。
所以这里只有一套词表，跨模块只认这里的值。
"""

from __future__ import annotations

from enum import Enum


class TaskState(str, Enum):
    """账本里一个任务的终态/中间态。

    `stalled` 单独一档：它和 `failed_retryable` 的处置不同——
    重试不会变好，必须换策略或交给人（实测：同一目标连跑 6 轮全空）。
    """

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED_RETRYABLE = "failed_retryable"
    STALLED = "stalled"
    PAUSED = "paused"

    @classmethod
    def terminal(cls) -> set[str]:
        return {cls.SUCCEEDED.value, cls.PAUSED.value}


class Risk(str, Enum):
    """落地风险分级。A 直接落；B 先检查点再落、失败回滚；C 拒绝。"""

    AUTO = "auto"
    GUARDED = "guarded"
    DEFER = "defer"


class MessageType(str, Enum):
    """消息类型。**只有前两种会真的拉起会话**。"""

    REQUEST = "request"
    TASK_ASSIGNMENT = "task_assignment"
    RESPONSE = "response"
    STATUS_REPORT = "status_report"
    BROADCAST = "broadcast"

    @classmethod
    def triggering(cls) -> set[str]:
        return {cls.REQUEST.value, cls.TASK_ASSIGNMENT.value}


class VerdictKind(str, Enum):
    PASS = "pass"
    REJECT = "reject"
    MANUAL = "manual"
    INFRA = "infra"      # 审计根本没跑成（上游 429/超时/非 JSON）
    ERROR = "error"      # 未分类异常


class Origin(str, Enum):
    """topic 的来源。决定优先级，也决定要不要走 discovery。

    `human` 独占 P0：人提交的目标抢占一切在飞工作流。
    `external` 是外部 Hermes 提交，比人低一档但比自主高——
    它有具体的发起者，不是系统自己找的活。
    """

    HUMAN = "human"
    EXTERNAL = "external"
    MANAGER = "manager"
    AUTONOMOUS = "autonomous"


# 数值越小越优先。0 = 抢占一切。
# 2026-11-05 起 external 与 human **同档 P0**（用户的队列设计：两条正式入口
# 都是最高优先，进入同一优先队列，同档内按创建先后排、可手动调序）。
# origin 仍保留区分（介入措辞、账本统计、外部额度），只影响排序的不再分档。
PRIORITY_OF = {
    Origin.HUMAN.value: 0,
    Origin.EXTERNAL.value: 0,
    Origin.MANAGER.value: 2,
    Origin.AUTONOMOUS.value: 3,
}

P0 = 0
P1 = 1
P2 = 2
P3 = 3


class AgentRole(str, Enum):
    """角色的**历史词表**，不等于"可派工作流角色"。

    当前可派角色以 `flow.roles.runnable_roles()` / `agents.planner.DISPATCHABLE`
    为准：explorer / planner / executor / assembler。checker 由控制面调用；
    manager 是系统体检/提议；handoff 是程序化交接机制；scribe 已并入
    assembler 的多来源汇编/交付报告。保留枚举值只为读懂历史账本与旧配置。
    """

    EXPLORER = "explorer"
    PLANNER = "planner"
    EXECUTOR = "executor"
    CHECKER = "checker"
    ASSEMBLER = "assembler"
    MANAGER = "manager"
    HANDOFF = "handoff"
    SCRIBE = "scribe"


class TopicPhase(str, Enum):
    """topic 生命周期。阶段是数据，runner 用 {phase: handler} 表驱动。"""

    RECEIVED = "received"
    TAGGED = "tagged"
    DISCOVERING = "discovering"
    PLANNING = "planning"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    ASSEMBLING = "assembling"
    MERGING = "merging"
    FINAL_REVIEW = "final_review"
    CLOSED = "closed"
    PAUSED = "paused"
    FAILED = "failed"
    QUARANTINED = "quarantined"
    # v2 遗留：`meta.json` 里没有 `phase` 字段的 topic 一律归到这一档。
    #
    # 为什么不默认成 RECEIVED：v2 的 12 个历史 topic 会被全部当成"新任务"，
    # v3 一上线就去重跑它们——而它们的状态、账本、工作区都是 v2 的形状，
    # 重跑必然出错，且会把生产数据搅乱。归到 legacy 之后，它们仍然在
    # `topics` 列表里可见（历史没丢），但 `open_topics` 不会选中它们。
    LEGACY = "legacy"

    # ── B2 容器相位（递归三角单元，修订版 §B1–B3）────────────────
    # 只增不改：以下 7 个值是容器 topic（unit_kind=container）自己的
    # 子流水线，**不进 PHASE_ORDER**——它们与上面的经典主线并行存在，
    # 排进主线等于宣称经典 runner 会在这些相位间逐级推进，而 round1
    # 的消费者（unit_runner 编排）在 round2 才落地。
    # 也**不进 TERMINAL_PHASES**：这些相位不是终态，最终由 unit_runner
    # （round2）按 CONTAINER_HANDLERS 消费并收敛到经典主线或终态。
    # 安全性依据：`flow/runner.py:1450-1464` 的 step() 对 HANDLERS 表
    # 查不到的相位一律返回 DONE 不推进、不抛异常——旧 runner 不会重跑
    # 带这些相位值的 topic，新值对生产行为零影响。
    SKELETON_PLANNING = "skeleton_planning"    # 骨架规划（U2 分解闸挂点）
    EXPANDING = "expanding"                    # 递归展开子单元
    RESEARCH_DISPATCHING = "research_dispatching"  # explorer 两阶段派发（D7）
    INTERFACE_REFINING = "interface_refining"  # 接口/契约精炼（探索回执 → 签约定稿）
    EXECUTION_DISPATCHING = "execution_dispatching"  # executor 两阶段派发（D6 信封）
    MERGED_VERIFY = "merged_verify"            # 合并复验（D5 微修闸挂点）
    TAIL_PLANNING = "tail_planning"            # 收尾规划（补缺口/微修配额）


# 正常推进顺序。PAUSED / FAILED 是旁路，不在这条线上。
PHASE_ORDER = (
    TopicPhase.RECEIVED,
    TopicPhase.TAGGED,
    TopicPhase.DISCOVERING,
    TopicPhase.PLANNING,
    TopicPhase.DISPATCHED,
    TopicPhase.RUNNING,
    TopicPhase.ASSEMBLING,
    TopicPhase.MERGING,
    TopicPhase.FINAL_REVIEW,
    TopicPhase.CLOSED,
)

TERMINAL_PHASES = {TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                   TopicPhase.QUARANTINED.value, TopicPhase.LEGACY.value}


class WorkstreamState(str, Enum):
    """一个并行工作流的状态。

    `REVISING` 与 `RUNNING` 分开：前者是"吃了检查意见在改"，后者是"第一次做"。
    合并成一个会让"这轮为什么重跑"无从判断，也让返工预算无法单独计数。
    """

    PENDING = "pending"
    RUNNING = "running"
    VERIFYING = "verifying"
    REVIEWING = "reviewing"
    REVISING = "revising"
    #: 外部联系等待用户审批。**不是终态，也不烧 running_rounds**：
    #: 它和 pending 一样会留在队列里，但只要审批未决就不起会话、不计失败。
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    BLOCKED = "blocked"      # 检查者判死，或改不动了
    STALLED = "stalled"      # 连续零产出，重试不会变好
    CANCELLED = "cancelled"

    # ── B2 单元角色相位（递归三角单元，修订版 §B1–B3）────────────
    # 只增不改：explorer 两阶段派发的两个角色态。**不进 terminal()**——
    # 它们不是终态：exploring 由 unit_runner（round2）派发并等待回执，
    # explorer_check 是探索回执交检查的过渡态，之后经 turnaround 切到
    # executor 侧（D7 链上下文注入即发生在 exploring 之前）。
    # 状态只能由控制面经 store.transition_workstream（CAS）转移——
    # 单元不自写终态（修订版 D8 所有权纪律）。
    EXPLORING = "exploring"        # explorer 派发在飞
    EXPLORER_CHECK = "explorer_check"  # 探索回执待检查/turnaround 判定

    @classmethod
    def terminal(cls) -> set[str]:
        return {cls.SUCCEEDED.value, cls.BLOCKED.value,
                cls.STALLED.value, cls.CANCELLED.value}

    @classmethod
    def successful(cls) -> set[str]:
        return {cls.SUCCEEDED.value}


class ReviewGate(str, Enum):
    """检查者的四个判位 + 终审。与 `roles/checker.md` 的四判位一一对应。

    每个 gate 的判据不同：探索后判"值不值得做"，规划后判"拆得对不对"，
    执行后判"产物对不对"，终审判"整体自洽不自洽"。用同一个提示词判这四件事，
    结果是四件都判得含糊。
    """

    DISCOVERY = "discovery"
    PLAN = "plan"
    EXECUTE = "execute"
    ASSEMBLY = "assembly"
    #: 宏观决策闸：判“该不该继续拆 / 该不该收尾”，不是终审。
    #: 终审只在根节点交付前跑一次（FINAL）。
    MACRO = "macro"
    FINAL = "final"


class DefectCategory(str, Enum):
    """缺陷分类。检查者必须选一个，不允许"其他"。

    强制分类的作用不是统计，是**让检查者说清自己在担心什么**：
    说"质量不行"是无效判断，说"correctness: 第 42 行漏了 None 判断"才是可执行的。
    """

    CORRECTNESS = "correctness"
    SECURITY = "security"
    COUPLING = "coupling"
    TESTABILITY = "testability"
    SCOPE = "scope"          # 越界修改 / 目标被缩小
    PERFORMANCE = "performance"
    DOCS = "docs"
    CONFLICT = "conflict"    # 与其他 topic / 系统模块冲突
    # 长期卫生两类（2026-11-15，验收四标准内化）：重复实现与该复用没复用。
    # 没有这两个类目时，检查者只能把它们塞进 correctness/scope——
    # 分类失真，且"重复造轮子"在账本里不可检索、不可追踪趋势。
    DUPLICATION = "duplication"  # 逐字重复的已有实现（跟 lint 的 dup-logic 同源）
    REUSE = "reuse"              # 该用现成基建/组件却自己写了一套


class DefectSeverity(str, Enum):
    BLOCKER = "blocker"      # 不修不能过
    MAJOR = "major"          # 应该修，但可以带伤通过并记录
    MINOR = "minor"          # 建议


class LoopOutcome(str, Enum):
    """review_loop 的六种结局。穷举，没有"其他"。

    `STOPPED` 与 `INFRA` 的分工：INFRA 说"这次没判成，稍后重试可能就好"；
    STOPPED 说"**是我们自己要收工**，这一轮审查压根没发生"。合成一格的话，
    退出那一刻的停止会在账本里留下"上游不可用 N 次"的假记录，而运维会照着
    它去查一个根本没事的模型网关。
    """

    PASS = "pass"
    BLOCKED = "blocked"        # 生产者改不动了
    EXHAUSTED = "exhausted"    # 轮次用尽仍未通过
    INFRA = "infra"            # 审查没跑成，不是产物的错
    STALLED = "stalled"        # 连续两轮缺陷完全相同，返工无意义
    STOPPED = "stopped"        # 进程被要求停止：不再起审查，也不再返工


class FlowAction(str, Enum):
    """runner 每轮返回的动作。让"下一步做什么"可断言。"""

    ADVANCE = "advance"      # 进入下一阶段
    STAY = "stay"            # 留在本阶段再来一轮
    PAUSE = "pause"          # 让位给更高优先级
    ABORT = "abort"          # 终止本 topic
    DONE = "done"            # 已关闭


class PausedBy(str, Enum):
    """`topic.paused_by` 的词表。

    抢占留痕和"系统自己按下的暂停"共用同一个字段，所以**恢复规则必须能只从这个
    值里分辨两者**——否则要么人在等时 topic 被冷却拖住，要么对着一个死上游每
    60 秒重启一次会话：
      · `p0`（或抢占者 topic 的名字）→ 人来了让路，人走了立刻接上，**不看冷却**。
      · `upstream` / `budget` → 自暂停，受 `flow.resume_cooldown_s` 管。

    为什么带 `flow:` 前缀：抢占留痕写的是**抢占者的 topic 名**，而名字来自
    `slug(目标)`——`store._safe` 只留字母数字和 `-_.`，**留不下冒号**。所以
    "以 `flow:` 开头"就是一个不会和任何 topic 名相撞的命名空间。裸写
    `"upstream"` 的话，一个目标里带 "upstream" 这个词的 P0 会让整批被抢占的
    topic 误判成"自暂停"，从而被冷却按住 15 分钟——人的任务等在最前面。
    """

    UPSTREAM = "flow:upstream"    # 上游连续不可用（不是产物的错，不判 failed）
    BUDGET = "flow:budget"        # 一次 run_topic 的步数用尽（可能绕进了环）
    INFRA = "flow:infra"          # 连续基础设施失败，熔断后再冷却恢复
    FAIR = "flow:fair"            # 同优先级时间片用尽：让别的 topic 也跑一轮
    P0 = "flow:p0"                # 让位给更高优先级；`intake.pause_lower` 写具体名字
    #: 推进器路由容器时抛了非 CAS 异常 → 暂停等冷却后由 resume_paused 重试。
    #: 必须进 cooldown()：resume_paused 的 else 分支按"抢占者 topic 名"解释
    #: paused_by，而 topic 名留不下冒号——漏登记就会被当成"抢占者不在场"
    #: 而在下一拍无条件放回，暂停只活一拍、每个 tick 对着坏容器重撞一次。
    UNIT_ERROR = "unit:error"
    #: **人按下的暂停**。它和 upstream/budget 的区别是"不会自己醒"：
    #: 人停下一条 topic 通常是因为看到了系统看不到的东西，自动恢复会把
    #: 他的判断覆盖掉。恢复只有一个入口：控制台/CLI 的 resume。
    MANUAL = "flow:manual"

    @classmethod
    def cooldown(cls) -> set[str]:
        """受自暂停冷却管的那几个值。P0 抢占不在其中。"""
        return {cls.UPSTREAM.value, cls.BUDGET.value, cls.FAIR.value,
                cls.INFRA.value, cls.UNIT_ERROR.value}


class InterventionScope(str, Enum):
    """人工介入的作用域。每个作用域对应一个"打回哪里 + 谁读这句话"。

    它是枚举而不是自由字符串：网页端传错一个字母，`flow/intervention.py`
    会拒收并留痕，而不是静默地把一句话塞给错的角色。
    """

    PLAN = "plan"
    WORKSTREAM = "workstream"
    ASSEMBLY = "assembly"
    FINAL = "final"
    TOPIC = "topic"

    @classmethod
    def values(cls) -> set[str]:
        return {x.value for x in cls}


class InterventionMode(str, Enum):
    """`steer` = 换阶段 + 清轮数 + 带意见重跑；`note` = 只补一句话。"""

    STEER = "steer"
    NOTE = "note"

    @classmethod
    def values(cls) -> set[str]:
        return {x.value for x in cls}
