"""发现（Finding）——探索者交给检查者的**证据包**。

旧 Proposal/Integration 契约已删除（2026-12-30 交互协议深化）：
全仓零实例化，life 环用裸 dict、autonomy 用 proposal dict，三套
形状并存只会误导后续 agent 以为字段已被消费。现行两套形状：
Finding（立项审查材料）+ autonomy proposal dict（入队形状），
映射在 flow/autonomy_roles.normalize_proposal。

为什么要单独一个契约：探索者直接把结论塞进 problem 字段，检查者
看到的是"应该加个 X"，看不到"为什么应该""证据在哪""还有什么替代
方案"。没有证据的判断无法被批判——检查者只能选择相信或不信，
而两种都不是审查。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract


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
