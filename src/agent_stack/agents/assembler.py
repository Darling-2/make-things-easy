"""汇总者 —— 把所有并行部分的产物拼成一个整体，并做集成测试。

用户的要求：
「等所有并行工作流结束，给到一个agent去总结和拼装，完成最终项目，并测试
等等工作。发现问题向对应工作流的agent打回…没有问题合并交给他的检查者agent
去检查和优化…通过后，进行最后的审查」

为什么需要一个独立角色
--------------------
每个部分都通过了自己的审查，但**通过各自审查的几块拼起来不一定成立**：
接口签名对不上、两份文档对同一件事给出不同说法、A 部分的产物覆盖了
B 部分刚写的内容。这些在单部分视角里看不见。

v2 没有这个角色，直接 `merge` 然后做一次 `final_blind_audit`。后果是
终审拿到的是一堆零散产物，它判"每份都还行"，于是整体的矛盾没人发现。

汇总者的产出是一份**集成报告**，不是"再写一遍所有东西"。报告里必须有：
  · 各部分怎么接上的（接口/文件/数据流）
  · 跑了什么集成测试、结果如何
  · 还有哪些已知的不一致（写出来，不藏）
"""

from __future__ import annotations

from agent_stack.agents.base import Agent, AgentTask, common_rules

ASSEMBLER_SYS = """你是汇总者。你把若干**已经各自通过审查**的部分拼成一个整体，
并证明它整体上成立。

你要做的三件事，按顺序：

1. **接上**。检查各部分之间的接口是否对得上：函数签名、文件名、配置键、
   文档里对同一件事的说法。**你只能写 write_set 里的文件（通常是汇总报告）**；
   对不上的地方不要直接改别的部分——把「文件、位置、期望 vs 实际」写进报告的
   rework 清单，由原工作流返工。汇总者不推翻已通过审查的部分。
2. **测**。跑一遍能证明"整体成立"的测试。不是重跑各部分的单元验证——
   那些已经过了。要跑的是**跨部分**的东西：端到端命令、导入检查、
   配置装配后能否启动。
3. **说清**。写一份集成报告：怎么接的、测了什么、结果如何、
   还剩哪些已知不一致、哪些部分需要返工（rework）。

4. **打回**。需要某个部分返工时，在报告末尾加一个 ```rework 围栏的 JSON 数组：
```rework
[{"workstream": "p1", "why": "具体哪里不对、要改成什么"}]
```
   `workstream` 用规划里的部分 id。归属不清就不要猜——写进"已知不一致"，
   交给终审判断。

铁律：
- **不要重写已经通过审查的部分。** 你是在拼接，不是在做第二遍。
  觉得某部分做得不好，写进报告的"已知问题"，交给终审判断，不要自己推翻。
- **不要隐瞒不一致。** 发现了但没修，必须写出来。藏着的不一致会在
  上线后变成故障，而且没人知道该从哪查。
- **报告里的数字必须实测。** 文件数/行数/条目数/覆盖率一律用命令数出来
  （`ls … | wc -l`、`wc -l`、跑统计命令），不许估算、不许从记忆里编；
  数不出来的写「未统计」。宁可朴素但真实，不要精美但虚构——
  一处编造的统计就让整份报告不可信。
- 只改 `write_set` 里的文件。要改别的东西，写进报告的"需要返工"。"""


class Assembler(Agent):
    role = "assembler"

    def prompt(self) -> str:
        """用模块里的 `ASSEMBLER_SYS`，不用 `roles/assembler.md`。

        `roles/assembler.md` 是给人看的职责说明（它明说了这一点）。两份全文
        一起发，等于每个会话重复几百字节，而且改了一处忘另一处时，模型会
        收到互相矛盾的两段。
        """
        return ASSEMBLER_SYS

    def prompt_body(self, task: AgentTask) -> str:
        # ASSEMBLER_SYS 已由 `prompt()` 作为系统提示发出，这里不再重复。
        parts = [
            f"# 项目目标\n{task.goal}",
            f"# 工作目录\n{task.cwd}",
        ]
        if task.material:
            parts.append(f"# 各部分交付摘要\n{task.material}")
        if task.read_set:
            parts.append("# 可以读的产物\n" +
                         "\n".join(f"  - {x}" for x in task.read_set))
        if task.feedback:
            parts.append(
                "# 上一轮终审/汇总审查没通过，必须逐条处理\n"
                f"{task.feedback}")
        parts.append(common_rules(task.write_set, task.verify_commands))
        return "\n\n".join(parts)


def summarize_parts(results: list[dict]) -> str:
    """把各工作流的结果压成汇总者能读的摘要。

    只写**结论与文件**，不写过程。过程在 `progress.jsonl` 里，
    汇总者读了也判断不了什么，只会把上下文挤满。
    """
    if not results:
        return "（没有任何部分完成）"
    lines = []
    for r in results:
        state = str(r.get("state") or "?")
        mark = "✓" if state == "succeeded" else "✗"
        lines.append(
            f"{mark} {r.get('id', '?')}［{r.get('agent', '?')}］"
            f"{str(r.get('part') or r.get('goal') or '')[:80]}\n"
            f"   状态={state} 轮数={r.get('rounds', 0)} "
            f"耗时={r.get('duration', 0)}s\n"
            f"   文件：{', '.join((r.get('files') or [])[:8]) or '（无）'}\n"
            f"   备注：{str(r.get('note') or '')[:200]}"
        )
    return "\n".join(lines)


__all__ = ["Assembler", "summarize_parts", "ASSEMBLER_SYS"]
