"""Quad-Step Unit 契约：九态、合法转移与树形调度字段。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class QuadPhase(str, Enum):
    INIT = "INIT"
    MICRO_PLANNING = "MICRO_PLANNING"
    EXPLORING = "EXPLORING"
    EXECUTING = "EXECUTING"
    AGGREGATING = "AGGREGATING"
    MACRO_PLANNING = "MACRO_PLANNING"
    WAITING_CHILDREN = "WAITING_CHILDREN"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ScheduleState(str, Enum):
    READY = "ready"
    BLOCKED = "blocked"
    RUNNING = "running"
    DONE = "done"


class ControlState(str, Enum):
    RUNNING = "running"
    REQUESTED = "requested"
    PAUSING = "pausing"
    PAUSED = "paused"
    REPLANNING = "replanning"
    RETIRED = "retired"


ALLOWED_TRANSITIONS = {
    QuadPhase.INIT.value: {QuadPhase.MICRO_PLANNING.value, QuadPhase.FAILED.value},
    QuadPhase.MICRO_PLANNING.value: {
        QuadPhase.EXPLORING.value, QuadPhase.EXECUTING.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.EXPLORING.value: {
        QuadPhase.AGGREGATING.value, QuadPhase.FAILED.value,
    },
    QuadPhase.EXECUTING.value: {
        QuadPhase.AGGREGATING.value, QuadPhase.WAITING_CHILDREN.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.AGGREGATING.value: {
        QuadPhase.MACRO_PLANNING.value, QuadPhase.FAILED.value,
    },
    QuadPhase.MACRO_PLANNING.value: {
        QuadPhase.WAITING_CHILDREN.value, QuadPhase.EXECUTING.value, QuadPhase.COMPLETED.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.WAITING_CHILDREN.value: {
        QuadPhase.EXECUTING.value, QuadPhase.FAILED.value,
    },
    QuadPhase.COMPLETED.value: set(),
    QuadPhase.FAILED.value: set(),
}


@dataclass(frozen=True)
class QuadUnit:
    unit_id: str
    topic_id: str
    parent_id: str | None
    goal: str
    phase: str = QuadPhase.INIT.value
    inherit_context: dict = field(default_factory=dict)
    children_ids: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    session_affinity: str = ""
    schedule_state: str = ScheduleState.READY.value
    blocked_by: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    rounds: dict = field(default_factory=dict)
    mode: str = ""
    worktree: str = ""
    producer_models: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"calls": 0, "tokens_in": 0,
                                                     "tokens_out": 0, "active_s": 0.0})
    rev: int = 0
    created_seq: int = 0
    failure_reason: str = ""
    macro_subdivision_used: bool = False
    control_state: str = ControlState.RUNNING.value
    epoch: int = 0
    pause_id: str = ""
    active_attempt_id: str = ""
    replan_pending: bool = False
    superseded_by: str = ""
    infra_streak: int = 0
    last_infra_at: str = ""
    context_handoff: dict = field(default_factory=dict)
    session_usage: dict = field(default_factory=dict)
    #: 弹性执行模式：direct = 单会话探+写+自测（跳过 C2/C3 冗余审查，只留客观校验）；
    #: standard = 默认完整闸门；full = 强制走完 C1→Explore→C2→C3→C4。
    execution_mode: str = "standard"
    #: 双相流转模式：FORWARD（正向探索/拆解）⇄ REVERSE（反向构建/逐层收敛）。
    phase_mode: str = "FORWARD"
    #: Unit 工作契约（kind/deliverable/acceptance/interface/budget/risk/ports）。
    #: 旧记录缺失时为空 dict，调度/验证不得把缺失猜成已声明。
    spec: dict = field(default_factory=dict)
    #: 完成交接（decisions/assumptions/risks/open_questions/evidence）。
    handoff: dict = field(default_factory=dict)
    #: 未知字段保留（前向兼容：新版写的数据被旧版读改写不丢字段）。
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "QuadUnit":
        defaults = {
            "unit_id": "", "topic_id": "", "parent_id": None, "goal": "",
            "phase": QuadPhase.INIT.value, "inherit_context": {},
            "children_ids": [], "depends_on": [], "session_affinity": "",
            "schedule_state": ScheduleState.READY.value, "blocked_by": [],
            "checks": {}, "rounds": {}, "mode": "", "worktree": "",
            "producer_models": [],
            "usage": {"calls": 0, "tokens_in": 0, "tokens_out": 0, "active_s": 0.0},
            "rev": 0, "created_seq": 0, "failure_reason": "",
            "macro_subdivision_used": False,
            "control_state": ControlState.RUNNING.value, "epoch": 0,
            "pause_id": "", "active_attempt_id": "", "replan_pending": False,
            "superseded_by": "", "infra_streak": 0, "last_infra_at": "",
            "context_handoff": {}, "session_usage": {},
            "execution_mode": "standard", "phase_mode": "FORWARD",
            "spec": {}, "handoff": {},
        }
        if not isinstance(d, dict):
            raise ValueError(f"Unit 记录不是 dict：{type(d).__name__}")
        values = {k: d.get(k, default) for k, default in defaults.items()}
        # 枚举域校验：坏数据在入口拒绝，不进调度层靠散落 if 兜底。
        if values["phase"] not in {p.value for p in QuadPhase}:
            raise ValueError(f"Unit phase 非法：{values['phase']!r}")
        if values["schedule_state"] not in {p.value for p in ScheduleState}:
            raise ValueError(
                f"Unit schedule_state 非法：{values['schedule_state']!r}")
        if values["control_state"] not in {p.value for p in ControlState}:
            raise ValueError(
                f"Unit control_state 非法：{values['control_state']!r}")
        for key in ("children_ids", "depends_on", "blocked_by",
                    "producer_models"):
            if not isinstance(values[key], list):
                raise ValueError(f"Unit {key} 不是 list")
        for key in ("inherit_context", "checks", "rounds", "usage",
                    "context_handoff", "session_usage", "spec", "handoff"):
            if not isinstance(values[key], dict):
                raise ValueError(f"Unit {key} 不是 dict")
        # 轴间不变量：终态不得 ready；retired 不得 ready。
        if values["phase"] in {QuadPhase.COMPLETED.value,
                               QuadPhase.FAILED.value} and \
                values["schedule_state"] == ScheduleState.READY.value:
            values["schedule_state"] = ScheduleState.DONE.value
        extra = {k: v for k, v in d.items() if k not in defaults}
        return cls(**values, extra=extra)

    def to_dict(self) -> dict:
        # extra 先铺、已知字段覆盖：extra 里混入同名键不许冒充字段值
        # （手工构造 QuadUnit(extra={"phase": ...}) 曾能改写 phase）。
        return {
            **{k: v for k, v in (self.extra or {}).items()},
            "unit_id": self.unit_id, "topic_id": self.topic_id,
            "parent_id": self.parent_id, "goal": self.goal,
            "phase": self.phase, "inherit_context": self.inherit_context,
            "children_ids": self.children_ids, "depends_on": self.depends_on,
            "session_affinity": self.session_affinity,
            "schedule_state": self.schedule_state,
            "blocked_by": self.blocked_by, "checks": self.checks,
            "rounds": self.rounds, "mode": self.mode,
            "worktree": self.worktree, "producer_models": self.producer_models,
            "usage": self.usage,
            "rev": self.rev,
            "created_seq": self.created_seq,
            "failure_reason": self.failure_reason,
            "macro_subdivision_used": self.macro_subdivision_used,
            "control_state": self.control_state, "epoch": self.epoch,
            "pause_id": self.pause_id, "active_attempt_id": self.active_attempt_id,
            "replan_pending": self.replan_pending, "superseded_by": self.superseded_by,
            "infra_streak": self.infra_streak, "last_infra_at": self.last_infra_at,
            "context_handoff": self.context_handoff, "session_usage": self.session_usage,
            "execution_mode": self.execution_mode, "phase_mode": self.phase_mode,
            "spec": self.spec, "handoff": self.handoff,
        }

    @property
    def terminal(self) -> bool:
        return self.phase in {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}

    def can_transition(self, to_phase: str) -> bool:
        return str(to_phase) in ALLOWED_TRANSITIONS.get(self.phase, set())
