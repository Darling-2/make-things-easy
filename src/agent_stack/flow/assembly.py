"""汇总拼装 —— 把已通过审查的各个部分拼成一个整体，并证明它整体成立。

用户的要求：
「等所有并行工作流结束，给到一个agent去总结和拼装，完成最终项目，并测试
等等工作。发现问题向对应工作流的agent打回…没有问题合并交给他的检查者agent
去检查和优化，提意见等等。」

关键设计：**汇总者也在 worktree 里干活**
--------------------------------------
看起来多余（各部分都已经合并进主线了），但少了这一步就有两个洞：
1. 汇总者会直接改主线工作区，绕过 write_set 与越界检查；
2. 汇总出问题时没有可回滚的边界——它的改动已经和主线混在一起。

所以汇总同样走"建 worktree → 干活 → 验证 → 审查 → 提交 → 合并"。
复用 `flow/workspace.py`，不另写一套。

"发现问题向对应工作流的agent打回"怎么实现
----------------------------------------
汇总者在报告里写 `rework: [{workstream, why}]`。流程读到之后：
  · 把这些工作流的状态改回 `pending`
  · 带上汇总者的意见重跑那几个工作流
  · 重跑完成后重新汇总
这条路径由 `runner` 驱动，`assembly` 只负责**产出**这份清单。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_stack.contracts import (
    ReviewGate,
    Verdict,
    WorkstreamResult,
    WorkstreamState,
)
from agent_stack.agents.assembler import summarize_parts
from agent_stack.flow import workspace as WS
# topic 工作区推导的唯一出处（原三份逐字重复之一，2026-11-15 收编）。
from agent_stack.flow.workspace import topic_workspace as _topic_workspace
from agent_stack.flow.review_loop import LoopResult, record, review_loop
from agent_stack.store.topic import TopicStore

ASSEMBLY_WRITE = ["ASSEMBLY-REPORT.md"]


@dataclass
class AssemblyUnit:
    goal: str
    results: list[WorkstreamResult] = field(default_factory=list)
    agent: object = None
    worktree: Path = Path(".")
    topic: str = ""
    store: object = None
    log: object = None
    gate: str = ReviewGate.ASSEMBLY.value

    report: str = ""
    verify_detail: str = ""
    feedback: str = ""
    accepted: bool = False
    rounds: int = 0
    #: 审查协议成员：`revise()` 期间那次执行没跑成（上游不可用）。
    infra: bool = False
    #: 执行被**我们自己的停止**打断（会话没起，或被子进程收到 SIGTERM 打死）。
    stopped: bool = False
    #: API/资源闸暂缓：这次汇总没跑，不能记产品失败或烧轮次。
    deferred: bool = False
    #: 写出**当前这份**汇总报告的模型（会话实际回报的那个）。
    producer_model: str = ""

    def material(self) -> str:
        parts = [
            f"# 项目目标\n{self.goal}",
            f"# 各部分交付情况\n{summarize_parts([r.to_dict() for r in self.results])}",
        ]
        try:
            from agent_stack.flow import features as FEATURES
            _ledger = FEATURES.section(self.store, self.topic)
            if _ledger:
                parts.append(_ledger)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到只少一节材料，不拦汇总审查）
            (self.log or (lambda m: None))(
                f"  ! 功能账本读取失败（汇总）：{type(exc).__name__}")
        parts += [
            f"# 汇总产物\n{WS.collect_changes(self.worktree, ASSEMBLY_WRITE)}",
            f"# 集成测试输出\n{self.verify_detail or '（未执行）'}",
            "\n# 判这一份汇总时要回答的四件事\n"
            "1. 各部分是否真的接上了（接口/文件名/说法是否一致）\n"
            "2. 集成测试是否真的证明了「整体成立」，还是只重跑了各部分\n"
            "3. 有没有把**没验证**的东西当成已验证的写进报告\n"
            "4. 还有哪些已知不一致被藏着\n\n"
            "# 判定口径\n"
            "- 汇总报告说「已完成」但没给测试证据 → revise\n"
            "- 功能账本里 blocked/cancelled 的部分，报告必须逐条说明少给了什么；"
            "声称全部完成 → revise\n"
            "- 汇总者改动了不属于它的文件 → revise，并指出是哪个\n",
        ]
        return "\n\n".join(parts)

    def revise(self, v: Verdict) -> bool:
        """带着意见重汇总一次。

        轮数由 `review_loop(max_rounds=…)` 管（读面板 `flow.review_rounds`），
        这里不再私藏第二道上限：原来实现里写死 `>= 3`，面板调到 6 也只会有
        3 次，而报出来的结局是"生产者改不动了"——把预算拦断伪装成产物不行。
        """
        if self.agent is None:
            return False
        self.rounds += 1
        self.feedback = v.feedback_text()
        (self.log or (lambda m: None))(f"  ↻ 汇总返工（第 {self.rounds} 次）")
        res = self.agent.act(self._task(feedback=self.feedback),
                             store=self.store, log=self.log)
        # 返工可能换了模型（会话降级、上下文交接后换人）。审查要排除的是
        # **写下当前这一版的人**，所以这里跟着更新，不能停在第一版。
        self.producer_model = res.model or self.producer_model
        if getattr(res, "deferred", False):
            self.rounds -= 1
            self.infra = True
            self.deferred = True
            return False
        if res.stopped:
            self.stopped = True
            return False
        if WS.is_upstream_failure(res.rc, res.out):
            # 这次返工没跑成。返回 True 会让审查循环拿**同一份**材料再判一次，
            # 两轮同缺陷 → STALLED → 产物被钉死；而事实是模型没答话。
            self.infra = True
            return False
        ok, detail = WS.verify(
            {"verify_commands": _assembly_verify()}, self.worktree,
            timeout=WS.topic_verify_timeout(self.store, self.topic))
        self.verify_detail = detail
        return True

    def accept(self) -> None:
        self.accepted = True

    def _task(self, feedback: str = ""):
        from agent_stack.agents.base import AgentTask
        material_parts = [summarize_parts([r.to_dict() for r in self.results])]
        try:
            from agent_stack.flow import features as FEATURES
            material_parts.append(FEATURES.section(self.store, self.topic))
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到不拦汇总开工）
            (self.log or (lambda m: None))(
                f"  ! 功能账本读取失败（汇总开工）：{type(exc).__name__}")
        return AgentTask(
            goal=self.goal, cwd=self.worktree,
            write_set=ASSEMBLY_WRITE,
            read_set=[f for r in self.results for f in (r.files or [])][:40],
            verify_commands=_assembly_verify(),
            feedback=feedback,
            material="\n\n".join(x for x in material_parts if x),
            timeout=_budget(), time_budget=_budget(),
            session=(self.topic, "assembler:assembly"),
            task_id=f"{self.topic}-assembly", topic=self.topic,
            workstream="assembly",
        )


def _budget() -> int:
    from agent_stack.flow.workstream import impl_budget
    return impl_budget()


def _assembly_verify() -> list[str]:
    """汇总的验收：报告存在、非空、有标题、且写明了测试结果。

    `grep -q` 能失败，所以这是一条真验证，不是 `test -s` 那种弱判据。

    Windows 没有 `test`/`grep`：照搬会让汇总**永远过不了**，流程在
    assembling ↔ tail_planning 之间打转直到预算耗尽。这里用当前解释器
    做同样三条判断（不是放宽——空文件、无标题、无验证字样一样失败）。
    """
    if os.name == "nt":
        return [
            ('python -c "import os,sys;sys.exit(0 if '
             "os.path.isfile(r'ASSEMBLY-REPORT.md') and "
             "os.path.getsize(r'ASSEMBLY-REPORT.md')>0 else 1)\""),
            ('python -c "import re,sys;sys.exit(0 if '
             "re.search(r'^#{1,3} ',"
             "open(r'ASSEMBLY-REPORT.md',encoding='utf-8').read(),re.M) "
             'else 1)"'),
            ('python -c "import re,sys;sys.exit(0 if '
             "re.search('测试|验证|test',"
             "open(r'ASSEMBLY-REPORT.md',encoding='utf-8').read()) "
             'else 1)"'),
        ]
    return [
        "test -s ASSEMBLY-REPORT.md",
        "grep -Eq '^#{1,3} ' ASSEMBLY-REPORT.md",
        "grep -Eqi '测试|验证|test' ASSEMBLY-REPORT.md",
    ]


@dataclass
class AssemblyResult:
    ok: bool = False
    report: str = ""
    rework: list[dict] = field(default_factory=list)
    note: str = ""
    loop: object = None
    #: **是我们自己要收工**，不是汇总做错了：runner 靠它决定
    #: 不烧 `assembly_rounds`、不记上游故障。
    stopped: bool = False
    #: API/资源闸暂缓：runner 应停留且不烧 assembly 轮次。
    deferred: bool = False
    #: 汇总者用的模型。终审要把它一起排除出裁判候选：汇总报告本身就是
    #: 这份材料的一半，让同家族来判"整体自洽"等于让它给自己写的结论打分。
    producer_model: str = ""


def parse_rework(report: str) -> list[dict]:
    """从汇总报告里读出"要打回哪些工作流"。

    约定：报告末尾有一段 ```rework 围栏的 JSON 数组。
    为什么用围栏而不是让检查者单独输出：汇总者是**生产者**，它知道
    哪部分有问题；让检查者去猜"该打回谁"会把判断责任错位。
    """
    import re
    m = re.search(r"```rework\s*(.+?)```", report or "", re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(1).strip())
    except ValueError:
        return []
    if not isinstance(arr, list):
        return []
    return [x for x in arr if isinstance(x, dict) and x.get("workstream")][:8]


def run(*, topic: str, goal: str, results: list[WorkstreamResult],
        store: TopicStore, agent=None, checker=None, ws_root: Path | None = None,
        max_rounds: int = 3, seed_feedback: str = "", log=None) -> AssemblyResult:
    """汇总 → 审查 → 提交 → 合并。返回是否需要打回。

    `seed_feedback`：终审打回时带回来的意见。非空说明这一轮汇总不是从头
    再来，而是**针对终审指出的问题修**——把它作为第一轮 feedback 喂给汇总者，
    否则汇总者不知道终审为什么打回，只会原样再汇总一遍。
    """
    from agent_stack.agents.assembler import Assembler
    from agent_stack.agents.checker import Checker

    log = log or (lambda m: None)
    store = store or TopicStore()
    agent = agent or Assembler()
    checker = checker or Checker(gate=ReviewGate.ASSEMBLY.value, log=log)

    ok_results = [r for r in results
                  if r.state == WorkstreamState.SUCCEEDED.value]
    if not ok_results:
        return AssemblyResult(ok=False, note="没有任何部分成功，无法汇总")

    workspace = Path(ws_root or _topic_workspace(topic))
    t0 = time.time()
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        WS.ensure_git(workspace)
        wt = WS.make_worktree(workspace, topic, "assembly")
    except Exception as exc:  # noqa: BLE001
        return AssemblyResult(ok=False, note=f"建汇总 worktree 失败：{exc}")

    unit = AssemblyUnit(goal=goal, results=ok_results, agent=agent,
                        worktree=wt, topic=topic, store=store, log=log,
                        feedback=seed_feedback)

    # 第一轮。带终审意见时，把它作为初始 feedback 喂给汇总者。
    if seed_feedback:
        log(f"  ↻ 针对终审打回的意见重新汇总：{seed_feedback[:120]}")
    # 汇总 worktree 同样是每轮重建的（①），续上一轮的会话就是把一段描述
    # 已消失文件的记忆交给下一个汇总者——和工作流那边同一个坑，同修。
    res = agent.act(unit._task(feedback=seed_feedback), store=store, log=log,
                    fresh_reason="汇总重建了 worktree，开新一轮")
    unit.producer_model = res.model or ""
    if getattr(res, "deferred", False):
        log(f"  ⏸ API/资源饱和，汇总暂缓：{res.reason[:160]}")
        return AssemblyResult(ok=False, loop=LoopResult(), deferred=True,
                              note=f"API/资源饱和，暂缓汇总：{res.reason[:160]}",
                              producer_model=unit.producer_model)
    if res.stopped:
        return AssemblyResult(ok=False, stopped=True,
                              note="停止中：汇总者这一轮未起会话",
                              producer_model=unit.producer_model)
    if res.blocked:
        return AssemblyResult(ok=False, note=f"汇总者 BLOCKED：{res.reason[:200]}")
    if WS.is_upstream_failure(res.rc, res.out):
        # `LoopResult()` 默认 outcome 就是 INFRA：runner 据此**不烧
        # assembly_rounds**，改数连续次数。以前只有一句中文 note，runner 靠
        # `"上游" in note` 认——措辞一改账就记错。
        ex = " ".join(str(res.out or "").split())[:160]
        log(f"  ! 汇总者上游不可用，不进验证：{ex}")
        return AssemblyResult(ok=False, loop=LoopResult(),
                              note=f"汇总者这次没跑成（上游不可用）：{ex[:120]}")

    ok, detail = WS.verify(
        {"verify_commands": _assembly_verify()}, wt,
        timeout=WS.topic_verify_timeout(store, topic))
    unit.verify_detail = detail
    log(f"  {'✓' if ok else '✗'} 汇总验证：{detail[:200]}")

    if not ok:
        # 报告没写出来 → 直接返工一次，不进审查
        unit.revise(Verdict(verdict="reject",
                            issues=[], reasons=[detail]))
        if unit.deferred:
            return AssemblyResult(ok=False, loop=LoopResult(), deferred=True,
                                  note=f"API/资源饱和，暂缓汇总：{detail[:160]}",
                                  producer_model=unit.producer_model)
        ok, detail = WS.verify(
            {"verify_commands": _assembly_verify()}, wt,
            timeout=WS.topic_verify_timeout(store, topic))
        unit.verify_detail = detail
        if unit.stopped:
            # 报告没写出来是因为**我们在收工**，不是因为汇总者做不出来。
            # 不判在这里，runner 会照样烧掉一轮 assembly_rounds。
            return AssemblyResult(ok=False, stopped=True, note="停止中：汇总未跑完",
                                  producer_model=unit.producer_model)
        if not ok:
            return AssemblyResult(ok=False, note=f"汇总报告未产出：{detail[:200]}")

    # 审查
    loop = review_loop(unit, checker, max_rounds=max_rounds, log=log)
    record(store, topic, unit.gate, loop)
    log(f"  · 汇总审查：{loop.explain()}")

    report = ""
    try:
        report = (wt / ASSEMBLY_WRITE[0]).read_text(encoding="utf-8",
                                                    errors="replace")
    except OSError:  # noqa: swallow（汇总报告可能压根没写出来；没有不等于坏）
        pass

    if not loop.passed:
        return AssemblyResult(ok=False, report=report, loop=loop,
                              note=loop.explain(), stopped=loop.stopped,
                              deferred=unit.deferred,
                              producer_model=unit.producer_model)

    # 提交 + 合并
    task = {"id": "assembly", "goal": f"汇总 {topic}",
            "write_set": ASSEMBLY_WRITE}
    cok, cwhy = WS.commit_worktree(wt, task)
    if not cok:
        return AssemblyResult(ok=False, report=report,
                              note=f"汇总提交失败：{cwhy}")
    mok, mwhy = WS.merge(topic, task, workspace)
    if not mok:
        return AssemblyResult(ok=False, report=report,
                              note=f"汇总合并失败：{mwhy}")

    log(f"  ✓ 汇总完成（{round(time.time() - t0, 1)}s）")
    return AssemblyResult(ok=True, report=report, loop=loop,
                          rework=parse_rework(report), note="汇总通过",
                          producer_model=unit.producer_model)


__all__ = ["AssemblyUnit", "AssemblyResult", "run", "parse_rework",
           "ASSEMBLY_WRITE"]
