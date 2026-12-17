"""契约层统一出口。

**旧 import 路径继续可用**：`from agent_stack.contracts import Task, Verdict`
在 v2 代码里出现几十次，改成包之后由这里 re-export，调用方一行都不用改。
这是"搬"而不是"改"，迁移期的回归面因此为零。

新增契约（v3）：Finding / Topic / TopicTag / Workstream / WorkstreamResult /
Defect / ReviewRound / HandoffPackage。
"""

from __future__ import annotations

from .base import SCHEMA_VERSION, Contract, _from_dict, to_json
from .brief import (
    BRIEF_SCHEMA,
    TASK_TYPES,
    TaskBrief,
    brief_prompt_text,
    brief_summary,
    brief_to_markdown,
    build_brief,
    detect_task_type,
    validate_brief,
)
from .enums import (
    P0,
    P1,
    P2,
    P3,
    PHASE_ORDER,
    PRIORITY_OF,
    TERMINAL_PHASES,
    AgentRole,
    DefectCategory,
    DefectSeverity,
    FlowAction,
    InterventionMode,
    InterventionScope,
    LoopOutcome,
    MessageType,
    Origin,
    PausedBy,
    ReviewGate,
    Risk,
    TaskState,
    TopicPhase,
    VerdictKind,
    WorkstreamState,
)
from .handoff import REQUIRED_FIELDS, HandoffPackage
from .intervention import Intervention
from .proposal import Finding, Integration, Proposal
from .records import (
    DueTask,
    Event,
    Health,
    LedgerEntry,
    Message,
    ModelRef,
)
from .review import VERDICTS, Defect, ReviewRound, Verdict
from .task import Target, Task
from .topic import Topic, TopicTag
from .workstream import Workstream, WorkstreamResult
# epic 数据类已随 epic 退役（2026-11-19，Git 历史可查）。

ALL = (
    # v2 原有（顺序保持不变：`tests/test-contracts.py` 遍历它做往返测试）
    Task, Proposal, Verdict, Integration, Message, Event, Health,
    ModelRef, DueTask, LedgerEntry, Target,
    # v3 新增
    Finding, Topic, TopicTag, Workstream, WorkstreamResult,
    Defect, ReviewRound, HandoffPackage, Intervention,
)
"""全部契约。往返测试遍历这个元组。"""

__all__ = [
    "SCHEMA_VERSION", "Contract", "_from_dict", "to_json", "ALL",
    # enums
    "P0", "P1", "P2", "P3", "PHASE_ORDER", "PRIORITY_OF", "TERMINAL_PHASES",
    "AgentRole", "DefectCategory", "DefectSeverity", "FlowAction", "LoopOutcome",
    "MessageType", "Origin", "PausedBy", "ReviewGate", "Risk", "TaskState", "TopicPhase",
    "VerdictKind", "WorkstreamState", "InterventionMode", "InterventionScope",
    # contracts
    "REQUIRED_FIELDS", "HandoffPackage", "Finding", "Integration", "Proposal",
    "DueTask", "Event", "Health", "LedgerEntry", "Message", "ModelRef",
    "Defect", "ReviewRound", "Verdict", "Target", "Task", "Topic", "TopicTag",
    "Workstream", "WorkstreamResult", "VERDICTS", "Intervention",
    # 任务书（模糊目标 → 可验收交付合同）
    "BRIEF_SCHEMA", "TASK_TYPES", "TaskBrief", "build_brief",
    "validate_brief", "brief_to_markdown", "brief_prompt_text",
    "brief_summary", "detect_task_type",
]
