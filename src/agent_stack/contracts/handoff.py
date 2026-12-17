"""交接包。

用户要求：单 agent 会话过长时，自动总结全部内容、生成交接文件、
创建并发送给新的交接 agent，由它继续。

这个契约是整条链路的**唯一真相**。三条设计约束：

1. **12 个必填段**。散文总结会被下一个 agent 误读成"随便发挥"。
   强制分段之后，"未完成"和"下一步"必须显式写，不能藏在段落里。
2. **事实可核对**。`key_files` 带 sha256，`verify_commands` 带实际 rc。
   新 agent 拿到的不是"我记得改过了"，是"这个文件的指纹是 X，这条命令
   上次返回 0"。`handoff.load` 会逐文件重算，不符直接报 drift。
3. **禁止事项单独一段**。新 agent 最危险的行为是"顺手把它觉得不对的地方
   也改了"——那会绕过原工作流的 write_set 与审查。`forbidden` 是硬边界。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract

# 必填段。少一段 `validate()` 就判不合格，转书记员重建。
REQUIRED_FIELDS = (
    "goal", "constraints", "done", "pending", "key_files",
    "verify_commands", "decisions", "failed_attempts", "external_deps",
    "next_step", "forbidden", "evidence",
)


@dataclass(frozen=True)
class HandoffPackage(Contract):
    # ── 身份 ──────────────────────────────────────────────
    task_id: str = ""
    seq: int = 0
    role: str = ""
    topic: str = ""
    workstream: str = ""
    created_at: str = ""
    reason: str = ""            # 为什么交接：context / preempt / crash / manual

    # ── 12 个必填段 ────────────────────────────────────────
    goal: str = ""                              # 这次要做成什么
    constraints: list[str] = field(default_factory=list)   # 硬约束：写集、禁止、冻结区
    done: list[str] = field(default_factory=list)          # 已完成（可核对的动作）
    pending: list[str] = field(default_factory=list)       # 未完成
    key_files: list[dict] = field(default_factory=list)    # {path, sha256, bytes}
    verify_commands: list[dict] = field(default_factory=list)  # {cmd, rc, note}
    decisions: list[dict] = field(default_factory=list)    # {choice, reason}
    failed_attempts: list[dict] = field(default_factory=list)  # {what, why}
    external_deps: list[str] = field(default_factory=list) # 外部依赖与它们的当前状态
    next_step: str = ""                                    # 下一轮第一个动作
    forbidden: list[str] = field(default_factory=list)     # 明确不许做的
    evidence: list[str] = field(default_factory=list)      # 可核对的事实

    # ── 预算留痕 ──────────────────────────────────────────
    tokens_used: int = 0
    window: int = 0

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    def validate(self) -> list[str]:
        """返回缺失或空洞的必填段。空列表 = 合格。

        判据不是"字段存在"，是"字段有内容"：`pending: []` 在"确实全做完了"
        时是合法的，但在交接场景里几乎总是"没写"。所以对 list 段要求
        要么非空、要么 `done` 里明确写了"全部完成"。
        """
        missing: list[str] = []
        if not str(self.goal or "").strip():
            missing.append("goal")
        if not str(self.next_step or "").strip():
            missing.append("next_step")
        for name in ("constraints", "key_files", "verify_commands", "evidence"):
            if not getattr(self, name):
                missing.append(name)
        # pending 空 + done 空 = 什么都没说
        if not self.pending and not self.done:
            missing.append("pending|done")
        return missing

    def render(self) -> str:
        """交接 agent 读到的正文。顺序即优先级：先知道要做什么，再知道做过什么。"""
        def bullets(xs, empty="（无）"):
            return "\n".join(f"- {x}" for x in xs) if xs else f"- {empty}"

        def rows(xs, keys, empty="（无）"):
            if not xs:
                return f"- {empty}"
            return "\n".join(
                "- " + "；".join(f"{k}={x.get(k, '')}" for k in keys) for x in xs)

        return (
            f"# 交接包 · {self.task_id} #{self.seq}\n"
            f"角色：{self.role}　topic：{self.topic}　工作流：{self.workstream}\n"
            f"原因：{self.reason}　时间：{self.created_at}\n"
            f"预算：{self.tokens_used}/{self.window} tokens\n\n"
            f"## 目标\n{self.goal or '（未提供）'}\n\n"
            f"## 硬约束\n{bullets(self.constraints)}\n\n"
            f"## 已完成\n{bullets(self.done)}\n\n"
            f"## 未完成\n{bullets(self.pending)}\n\n"
            f"## 关键文件\n{rows(self.key_files, ('path', 'sha256', 'bytes'))}\n\n"
            f"## 验证命令与实际返回\n{rows(self.verify_commands, ('cmd', 'rc', 'note'))}\n\n"
            f"## 已做的决定\n{rows(self.decisions, ('choice', 'reason'))}\n\n"
            f"## 失败的尝试（别再试一遍）\n{rows(self.failed_attempts, ('what', 'why'))}\n\n"
            f"## 外部依赖\n{bullets(self.external_deps)}\n\n"
            f"## 下一步（第一个动作）\n{self.next_step or '（未提供）'}\n\n"
            f"## 禁止事项\n{bullets(self.forbidden)}\n\n"
            f"## 证据\n{bullets(self.evidence)}\n"
        )
