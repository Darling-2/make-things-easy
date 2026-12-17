"""提案与发现。

`Proposal` 是自主线内部"要改什么"的形状（v2 已有）。
`Finding` 是 v3 新增：探索者交给检查者的**证据包**。

为什么要单独一个契约：v2 的探索者直接把结论塞进 proposal 的 `problem` 字段，
检查者看到的是"应该加个 X"，看不到"为什么应该""证据在哪""还有什么替代方案"。
没有证据的判断无法被批判——检查者只能选择相信或不信，而两种都不是审查。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract
from .enums import Risk
from .task import Target


@dataclass(frozen=True)
class Proposal(Contract):
    """一次改动的方案。`kind` 决定走哪条路：

    system   → 白名单动作，执行后跑验证，不看模型判断
    manual   → 该人来（冻结区/需特权/需决策），不进实现与审计
    patch    → 常规代码改动，走 沙箱实现 → 盲审 → 风险分级落地
    """

    kind: str = "patch"
    problem: str = ""
    action: str = ""
    targets: list[Target] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    risk: str = Risk.AUTO.value
    reason: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        if isinstance(d, dict) and isinstance(d.get("targets"), list):
            d = {**d, "targets": [Target.from_dict(t) if isinstance(t, dict) else t
                                  for t in d["targets"]]}
        return _from_dict(cls, d)


@dataclass(frozen=True)
class Integration(Contract):
    """落地结论。`applied=False` 时 `why` 必须写明原因——
    "没落地"和"落地失败"是两种不同的结局，只有 `why` 能区分它们。"""

    applied: bool = False
    files: list[str] = field(default_factory=list)
    commit: str = ""
    checkpoint: str = ""
    risk: str = ""
    why: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)


@dataclass(frozen=True)
class Finding(Contract):
    """探索者的发现。这是 discovery 阶段的**唯一材料**。

    十二个字段不是装饰：检查者要批判的正是这些。
    缺 `evidence` → 无从核对；缺 `alternatives` → 无法判断是否最优；
    缺 `risks` → 检查者要自己重新想一遍，等于没给材料。
    """

    id: str = ""
    source: str = ""                 # web / github / repo / device / manager
    problem: str = ""                # 现在有什么问题
    evidence: list[str] = field(default_factory=list)     # URL / 文件:行号 / 实测数字
    proposal: str = ""               # 建议做什么
    expected_benefit: str = ""       # 做完会好多少，尽量量化
    risks: list[str] = field(default_factory=list)        # 可能弄坏什么
    alternatives: list[str] = field(default_factory=list) # 还考虑过什么，为什么不选
    effort: str = "medium"           # small / medium / large
    touched_paths: list[str] = field(default_factory=list)  # 预计会动到的文件
    #: 本轮**新发现的维度/方面**（此前未知）：探索者"认识世界"的核心产出——
    #: 新维度可能改变目标本身或最优位置（2026-11-14 用户维度类比口径）。
    new_dimensions: list[str] = field(default_factory=list)
    created_at: str = ""
    author: str = ""                 # 哪个 agent 提的
    #: 哪个**模型**产出的这条发现。立项审查要靠它排除生产者家族，
    #: 而 `author="explorer"` 只说明角色——所有探索者会话都可能落在同一家。
    producer_model: str = ""
    #: 调研途中顺带看到的、**不属于本种子方向**的其他可能性（最多 2 条）。
    #: 探索者查 A 时经常路过 B——不记下来就丢在会话里了。每条 dict：
    #: source/problem/evidence/proposal/expected_benefit/risks。由自主线
    #: 收进种子库（`autonomy.note_explorer_proposals`），检查者评估后才
    #: 可能立项——探索者也能提议 topic，但同样没有"自己说了算"的写入路径。
    extra_proposals: list[dict] = field(default_factory=list)
    #: 并行调研分片的原始结论（每片一个 explorer 会话）。合并后的字段用于
    #: 检查者/规划者快速读；这里保留每片的 scope / model / problem / evidence，
    #: 让"这条结论是谁查的、查了哪些来源"可追溯，而不是合并后成了一锅粥。
    streams: list[dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    def material(self) -> str:
        """渲染成检查者读的文本。字段缺失时显式写"未提供"，不留空白。

        留空白会让检查者以为"这一项不需要"，而"未提供"才是事实。
        """
        def lst(xs, empty="（未提供）"):
            return "\n".join(f"  - {x}" for x in xs) if xs else f"  {empty}"

        return (
            f"# 探索者发现 {self.id}\n"
            f"来源：{self.source or '未提供'}\n"
            f"作者：{self.author or '未提供'}\n\n"
            f"## 问题\n{self.problem or '（未提供）'}\n\n"
            f"## 证据\n{lst(self.evidence)}\n\n"
            f"## 建议\n{self.proposal or '（未提供）'}\n\n"
            f"## 预期收益\n{self.expected_benefit or '（未提供）'}\n\n"
            f"## 风险\n{lst(self.risks)}\n\n"
            f"## 备选方案\n{lst(self.alternatives)}\n\n"
            f"## 预计工作量\n{self.effort}\n\n"
            f"## 预计改动路径\n{lst(self.touched_paths)}\n"
            + (f"## 本轮新发现的维度（此前未知）\n{lst(self.new_dimensions, '（本轮无新维度）')}\n\n"
               if self.new_dimensions else "")
            + (("\n## 并行调研分片\n" + "\n".join(
                f"### {s.get('scope') or s.get('key') or '分片'}"
                f"（模型 {s.get('model') or '未记录'}）\n"
                f"- 问题：{str(s.get('problem') or '（未提供）')[:800]}\n"
                f"- 建议：{str(s.get('proposal') or '（未提供）')[:800]}\n"
                f"- 证据：\n" + lst(list(s.get("evidence") or [])[:12])
                for s in self.streams)) if self.streams else "")
        )
