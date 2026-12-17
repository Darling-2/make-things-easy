"""人工介入 —— 人给正在跑的 topic 补一句话，系统带着这句话重跑。

为什么它是一个契约而不是一个 API 参数
------------------------------------
介入有**生命周期**：人提交 → 流程在阶段边界取用 → 注入给生产者 → 留痕。
它必须能跨进程重启（推进器随时可能被 systemd 重启），所以它得落盘；
它必须能被审计（事后要回答"这条结果是谁改的、改在哪一轮"），所以它有 id、
作者、作用域、应用时刻。一个 HTTP 参数表达不了这些。

四个作用域（`scope`）
--------------------
| scope | 打回哪里 | 谁读这句话 |
|---|---|---|
| `plan` | PLANNING | 规划者（下一次规划调用的 feedback） |
| `workstream` | RUNNING，指定 ws | 该工作流的执行者 |
| `assembly` | ASSEMBLING | 汇总者（seed_feedback） |
| `final` | ASSEMBLING（终审打回） | 汇总者，附带"人认为终审该看到什么" |
| `topic` | 不换阶段 | 当前阶段的生产者（只补一句话） |

`mode` 只有两种，区别在**要不要重跑**：
  · `steer`（默认）：换阶段 + 清轮数 + 带意见重跑。人会用它纠正方向。
  · `note`：只把话交给当前阶段的生产者，不动阶段与轮数。人会用它补充约束。

为什么"清轮数"是必须的
----------------------
`rounds` 是"同一件事反复没进展"的探测仪。人既然给了一个新方向，旧方向的
失败次数就不再适用于新方向；不清零的话，一个已经跑了 2/3 轮上限的 topic
会在人介入后**下一轮就判死**——介入反而加速了失败。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract
from .enums import InterventionMode, InterventionScope


@dataclass(frozen=True)
class Intervention(Contract):
    """一条人工意见。

    `target`：`scope=workstream` 时是工作流 id；其余作用域留空。
    `applied_at` / `applied_phase`：流程**取用**它的那一刻。为空 = 还没被取用。
    `delivered_at`：真正交给生产者的那一刻。和 `applied_at` 分开记，是因为
    "取用了但生产者这次没跑成（上游 429）"必须能看出来——否则人会以为
    自己的意见已经被采纳，而实际上一个字都没进模型。
    """

    id: str = ""
    topic: str = ""
    scope: str = InterventionScope.TOPIC.value
    target: str = ""
    prompt: str = ""
    author: str = "human"
    mode: str = InterventionMode.STEER.value
    created_at: str = ""
    applied_at: str = ""
    applied_phase: str = ""
    delivered_at: str = ""
    #: 应用后 topic 回到了哪个阶段（人要知道"我这句话把它打回哪了"）。
    rewind_to: str = ""
    #: 这句话落进了 `meta.json` 的哪个反馈槽（`plan` / `workstream:p1` /
    #: `assembly` / 阶段名）。送达时按它清槽并回填 `delivered_at`。
    feedback_key: str = ""
    #: 被拒的原因（scope/target 不合法等）。留痕比抛异常更适合网页端。
    error: str = ""
    tags: list[str] = field(default_factory=list)

    @property
    def pending(self) -> bool:
        return not self.applied_at and not self.error

    @property
    def delivered(self) -> bool:
        return bool(self.delivered_at)

