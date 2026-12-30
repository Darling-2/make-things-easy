"""审查结论。

v3 的核心改动：缺陷从 `list[str]` 升级为 `list[Defect]`。

v2 的实测形态（`deploy-check-20261102` / `t1-043227`，连续 8 轮）：
检查者每轮写"你改了不允许改的文件：hello.txt"，生产者每轮都改，
第 8 轮仍然是同一句。**缺陷描述没有可操作性**——它说"别改"，没说"改成什么"。
结构化缺陷强制检查者给出 `where` / `fix`，没有位置或没有修复建议的缺陷
在 `checker.normalize` 里会被降级为 `vague_defect`，不进入返工清单。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract
from .enums import DefectCategory, DefectSeverity, VerdictKind

#: 所有被承认的裁决词。写在这里而不是 `ops/checker.py` 里，是因为**有两个入口**
#: 会把模型给的 dict 变成 `Verdict`：直连 HTTP 的闸门走
#: `ops/checker.normalize()`，带只读工具的复核走 `agents/checker.to_verdict()`。
#: 词汇表各写一份必然分叉，而分叉的后果不是编译错误，是"同一份裁决在这条
#: 路上算 infra、在那条路上算 reject"（2026-11-04 实测：终审答了一段音频标签，
#: 会话入口认不出这个词 → 当成"判了不合格" → 烧一轮预算并把汇总者打回去修
#: 一个不存在的缺陷）。
#:
#: 不认的词一律归 `error`，而 `error` 一律 `infra=True`：**没作出判断不等于
#: 作出了否定的判断**。
VERDICTS = frozenset({"pass", "reject", "manual", "accept", "revise", "abandon"})


@dataclass(frozen=True)
class Defect(Contract):
    """一条可执行的缺陷。

    `fix` 的粒度要求写在 `roles/checker.md`：不是"改进错误处理"，而是
    "第 42 行的 `except:` 改成 `except OSError:` 并加一行 log"。
    粒度不到这个程度的，检查者应当把它写成 `suggestion` 而不是 `defect`。
    """

    where: str = ""                  # 文件:行号 / 段落标识 / 工作流 id
    what: str = ""                   # 具体是什么不对
    fix: str = ""                    # 具体怎么改
    category: str = DefectCategory.CORRECTNESS.value
    severity: str = DefectSeverity.BLOCKER.value
    #: 可复现步骤（V5-D3）：blocker/major 必须给
    #: {cmd, steps[], expected, actual}；控制面在评审副本里重放 cmd——
    #: 重放得出 = 可核缺陷；重放不出 = unverifiable，进抽查不进必修。
    repro: dict = field(default_factory=dict)
    repro_ok: bool | None = None     # None=未重放；True/False=重放结论
    #: 控制面分配的确定性 ID（flow/feedback_render.defect_id）：
    #: gate+round+序号+内容哈希。申辩 REBUTTAL_JSON 必须引用它；
    #: checker 自报 ID 不采信，防伪造/撞号。
    defect_id: str = ""
    #: checker 指明的归属 task（空 = 由控制面按 where/write_set 归属）。
    target_task: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)

    @property
    def actionable(self) -> bool:
        """有位置 + 有修复建议 = 可执行。缺一不可。

        `what` 是描述，不参与判定：检查者能说出"什么不对"却指不出位置，
        说明它没真正定位，把它塞进返工清单只会让生产者重新猜一遍。
        """
        return bool(self.where.strip() and self.fix.strip())

    def render(self) -> str:
        ident = f"[{self.defect_id}] " if self.defect_id else ""
        head = (f"{ident}[{self.severity}/{self.category}] "
                f"{self.where or '（无位置）'}")
        lines = [head,
                 f"    问题：{self.what or '（未说明）'}",
                 f"    修复：{self.fix or '（未给出）'}"]
        if self.repro:
            lines.append(f"    复现：{self.repro}")
        return "\n".join(lines)


@dataclass(frozen=True)
class Verdict(Contract):
    """盲审结论。`infra=True` 表示"审计没跑成"，不是"产物有问题"。

    这两者必须分开：把 502 当成 reject，会让执行者被要求返工一个本来正确的产物，
    白烧两轮 token（实测 2026-10-30 23:25 发生过）。
    """

    verdict: str = VerdictKind.ERROR.value
    defects: list[str] = field(default_factory=list)   # v2 兼容：人类可读一行式
    reasons: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    confidence: float = 0.0
    auditor_model: str = ""
    infra: bool = False
    audited_at: str = ""

    # ── v3 新增 ──────────────────────────────────────────────
    issues: list[Defect] = field(default_factory=list)  # 结构化缺陷
    suggestions: list[str] = field(default_factory=list)
    gate: str = ""                  # discovery / plan / execute / assembly / final
    round: int = 0
    cross_family: bool = False      # 审查者与生产者是否不同家族
    producer_model: str = ""
    #: 评审投入（V5-D3 深度下限）：{tool_calls, executions, output_tokens}。
    #: 低于 REVIEW_DEPTH 下限的评审是 shallow——不合格的是评审者。
    effort: dict = field(default_factory=dict)
    shallow: bool = False
    #: 动态路由（2026-11-07 用户口径"由每个 agent 自己决定接下来发给谁"）：
    #: 检查者在缺陷里发现"缺的是调研不是修改"之类的情况时，可以指名下一棒
    #: 应该由哪个角色接手（explorer/executor/...）。空 = 按原生产者返工。
    #: 引擎只在返工派发时采纳（合法角色才换人），审查权仍在检查者手里。
    route_to: str = ""
    #: checker 明确无法确认的点（ops/checker normalize 产出）：不阻塞，
    #: 但必须传到生产者面前回应，不能在 dict→Verdict 时丢弃。
    uncertainties: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        if isinstance(d, dict) and isinstance(d.get("issues"), list):
            d = {**d, "issues": [Defect.from_dict(x) if isinstance(x, dict) else x
                                 for x in d["issues"]]}
        return _from_dict(cls, d)

    @property
    def passed(self) -> bool:
        """通过 = `pass` **或** `accept`，且不是 infra。

        两套词汇必须在这里合流：
          · 盲审（`life` / `pipeline` 的 audit）用 `pass / reject / manual`
          · 交接闸门（`ops/checker.judge`）用 `accept / revise / abandon`

        只认 `pass` 的后果实测过两次：一次是闸门返回 `accept` 被
        `pipeline.classify_audit` 判成 reject（"通过"变成"不合格"）；
        另一次是 v3 的 `review_loop` 明明拿到 `accept` 却判未通过，
        于是规划被无限返工直到轮数耗尽。两次都不会让任何测试变红——
        因为测试用的是自己造的 `pass`。
        """
        # vague 缺陷（无 where/fix）不阻断 pass：它没有可执行内容，
        # 拿它烧返工轮次只会让生产者猜；分流为待补证（见 feedback_text）。
        return (self.verdict in ("pass", "accept")) and not self.infra \
            and not any(d.actionable and d.severity != "minor"
                        for d in self.issues)

    @property
    def actionable(self) -> list[Defect]:
        """可进入返工清单的缺陷。"""
        return [x for x in self.issues if x.actionable]

    @property
    def vague(self) -> list[Defect]:
        """说不出位置或修复建议的缺陷。不返工，但要记下来。"""
        return [x for x in self.issues if not x.actionable]

    def feedback_text(self) -> str:
        """给生产者的返工说明。这是生产者**唯一**会看到的审查输出。

        排序：blocker 在前。生产者一轮改不完时，先修 blocker 才有意义。
        """
        order = {DefectSeverity.BLOCKER.value: 0,
                 DefectSeverity.MAJOR.value: 1,
                 DefectSeverity.MINOR.value: 2}
        lines: list[str] = []
        if self.reasons:
            lines.append("检查者结论理由：")
            lines += [f"- {r}" for r in self.reasons]
        must = sorted(self.actionable,
                      key=lambda x: order.get(x.severity, 9))
        if must:
            lines.append("必修缺陷（逐条处理；申辩时引用 defect_id）：")
            lines += [f"{i}. {x.render()}" for i, x in enumerate(must, 1)]
        if self.vague:
            lines.append(
                "待补证缺陷（无位置或修复建议，不作为必修、不烧返工轮次）：")
            lines += [f"- {x.render()}" for x in self.vague]
        if not self.issues and self.defects:
            lines += [f"- {d}" for d in self.defects]
        if self.suggestions:
            lines.append("建议：")
            lines += [f"  - {s}" for s in self.suggestions]
        pending = self.uncertainties or self.unresolved
        if pending:
            lines.append("未决/不确定项（不阻塞，但需回应）：")
            lines += [f"  - {s}" for s in pending]
        if self.route_to:
            lines.append(
                f"检查者建议下一棒由 {self.route_to} 接手（route_to）："
                "返工前控制面先派该工种先遣侦察，结论注入返工上下文。")
        return "\n".join(lines) or "（检查者未给出具体缺陷）"


@dataclass(frozen=True)
class ReviewRound(Contract):
    """一轮审查的留痕。用于判"连续两轮缺陷完全相同"这类停滞形态。"""

    round: int = 0
    gate: str = ""
    verdict: str = ""
    auditor_model: str = ""
    defect_keys: list[str] = field(default_factory=list)  # where|what 的指纹
    at: str = ""

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)
