"""探索者 —— 发现值得做的事，并给出可被批判的证据。

两种工作，共用一套提示词骨架：

1. **立项前的发现**（`discover`）：查网页 / GitHub / 本仓库 / 设备现状，
   产出一个 `Finding`。它先交给检查者判，判过了才变成 topic。
   这是用户要的那条入口：「自主探索agent发现问题，方向目标等。（跟检查agent
   讨论…如果没有问题，将目标和topic等内容发入系统）」
2. **工作流里的调研**（`prompt_body`）：规划者派了一个"研究某件事"的部分，
   产出一份报告。

为什么发现要写成结构化 `Finding` 而不是一段话
--------------------------------------------
检查者要判四件事：值不值得做、会不会弄坏系统、有没有冲突、有没有更好的做法。
这四件事各自需要不同的材料。一段话里塞不下，检查者只能选择相信或不信，
而两种都不是审查。

`evidence` 字段是硬要求：没有出处的结论，检查者无法核对，只能判 revise。
这不是苛刻——"我觉得加个缓存会更快"这种判断，不实测就是在猜。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

from agent_stack.contracts import Finding
from agent_stack.agents.base import Agent, AgentTask, common_rules
from agent_stack.core.jsonx import find_json_object
from agent_stack.runtime.paths import stack_root

EXPLORER_SYS = """你是探索者。你的任务是把事实查清楚，不是把系统改成你想要的样子。

铁律：
1. **每个结论都要有出处。** 网页给 URL，代码给 `文件:行号`，性能给实测数字。
   没有出处的判断写成"未验证的推测"，不要伪装成结论。
2. **查证优先于设计。** 第一个动作是搜，不是想。先看有没有现成方案
   （本仓库已有模块 / 开源项目 / 标准做法），再考虑自己写。
3. **必须给备选方案。** 只说"应该做 X"而不说"为什么不做 Y"，
   等于把判断责任推给检查者。
4. **说清会弄坏什么。** 任何改动都有代价，写出来。
5. 不要改任何文件。你是来查的，不是来改的（工作流里被派了写作任务除外）。

你的职责本质是**认识世界**：尽可能多和全地发现这个任务/领域的所有维度——方案、约束、现成工具、反例、边界条件、相关论文与项目。初次探索可能只覆盖已知维度的一部分；你每多发现一个此前未知的方面，后续规划与执行的天花板就更高。输出时必须在 new_dimensions 里显式列出「本轮新发现的维度/方面（此前未知的）」；没有就写空数组——不要把已知内容的复述当成新发现。"""

DISCOVER_SCHEMA = """只输出 JSON：
{
  "source": "web|github|repo|device|manager",
  "problem": "现在有什么问题（具体，可核对）",
  "evidence": ["URL / 文件:行号 / 实测数字，至少 2 条"],
  "proposal": "建议做什么",
  "new_dimensions":["本轮新发现的维度/方面（此前未知的，无则空数组）"],
 "expected_benefit": "做完会好多少（尽量量化）",
  "risks": ["可能弄坏什么"],
  "alternatives": ["还考虑过什么，为什么不选"],
  "effort": "small|medium|large",
  "touched_paths": ["预计会动到的文件"],
  "extra_proposals": [
    {"source": "…", "problem": "…", "evidence": ["…"], "proposal": "…",
     "expected_benefit": "…", "risks": ["…"]}
  ]
}
extra_proposals 可省略：只在调研途中**顺带看到**别的值得做的方向时写，
最多 2 条，写多说明主业没查完。它们会进种子库待评估，不是这次的交付物。"""


def parse_finding(raw: str, *, author: str = "explorer") -> Finding | None:
    """解析发现。字段缺失**不补默认值**——缺 `evidence` 就是缺，
    补一个空数组会让检查者以为"探索者查过了但没有证据"。"""
    body = find_json_object(raw)
    if not body:
        return None
    try:
        obj = json.loads(body)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if not str(obj.get("problem") or "").strip():
        return None

    def ls(k):
        v = obj.get(k)
        return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []

    #: 顺带提议：只留结构完整的 dict，最多 2 条（schema 的承诺，这里兜底）。
    extras = []
    for p in (obj.get("extra_proposals") or [])[:2]:
        if not isinstance(p, dict):
            continue
        if not str(p.get("problem") or "").strip():
            continue
        if not str(p.get("proposal") or "").strip():
            continue
        extras.append(p)

    return Finding(
        id=f"f-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
        source=str(obj.get("source") or "repo").strip().lower(),
        problem=str(obj.get("problem") or "").strip()[:1200],
        evidence=ls("evidence"),
        proposal=str(obj.get("proposal") or "").strip()[:1200],
        expected_benefit=str(obj.get("expected_benefit") or "").strip()[:600],
        risks=ls("risks"),
        alternatives=ls("alternatives"),
        effort=str(obj.get("effort") or "medium").strip().lower(),
        touched_paths=ls("touched_paths"),
        extra_proposals=extras,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        author=author,
    )


class Explorer(Agent):
    role = "explorer"

    # ── 工作流里的调研 ──────────────────────────────────────
    def prompt_body(self, task: AgentTask) -> str:
        parts = [
            EXPLORER_SYS,
            f"# 要查清的问题\n{task.goal}",
            f"# 工作目录\n{task.cwd}",
        ]
        if task.material:
            parts.append(f"# 已知材料\n{task.material}")
        if task.read_set:
            parts.append("# 可以读的东西\n" +
                         "\n".join(f"  - {x}" for x in task.read_set))
        if task.feedback:
            parts.append(f"# 上一轮没通过，必须补上\n{task.feedback}")
        parts.append(common_rules(task.write_set, task.verify_commands))
        return "\n\n".join(parts)

    # ── 立项前的发现 ────────────────────────────────────────
    @staticmethod
    def _resolve_explore_timeout(timeout):
        if timeout is None:
            try:
                from agent_stack import limits as L
                timeout = int(L.get("timeout_budget.explore_note_s", 900) or 900)
            except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了用出厂 900，探索照常）
                timeout = 900
        return timeout

    @staticmethod
    def _build_discover_body(seed: str, context: str, feedback: str,
                             timeout: int) -> str:
        return "\n\n".join(x for x in [
            EXPLORER_SYS,
            f"# 探索方向\n{seed}",
            # 会话有硬超时，模型不知道就会一直查。实测 2026-11-04 17:30：
            # 420 秒被 SIGTERM，输出 19 字——连"我查到了什么"都没留下。
            (f"# 时间预算\n你有约 {int(timeout)} 秒。到点前必须输出 JSON："
             "宁可只查两个来源、给一个证据稍弱的结论，也不要拖到被中断。"
             if timeout and timeout > 0 else ""),
            f"# 背景\n{context}" if context else "",
            "# 上一轮没通过，必须补上\n" + feedback if feedback else "",
            "# 你可以用的手段\n"
            "- 搜网页、查 GitHub、读本仓库代码、看设备实际状态（磁盘/内存/服务）\n"
            "- 至少要查两处独立来源，不要只看一个网页就下结论",
            f"# 输出\n{DISCOVER_SCHEMA}",
        ] if x)

    @staticmethod
    def _wrap_up_finding(session, res, work, store, timeout, log):
        # 2026-11-13 自主停摆修复：实测四种失败里三种是「调研做了、
        # 收尾没按 schema」——散文结论（11-12 18:30 一次真实的提议核伪：
        # "提议不成立，该行为 v6.2 已移除"，因格式不对被整轮丢弃）、
        # 中途叙述（13:57）、超时截断。自主立项自 11-08 起停摆，主因在此。
        # 补救：材料足够时做**一次**收尾会话，把已有调研整理成 Finding
        # JSON；仍失败才放弃。限一次防打转。
        raw = str(res.out or "")
        if len(raw) < 200:
            return None, res
        log(f"  ↻ 发现不是 JSON（{len(raw)} 字），尝试一次收尾会话")
        wrap_body = "\n\n".join([
            "这是一次调研的原始输出。你的任务**只是格式整理，不要做任何"
            "新的调研、不要使用任何工具**：把内容整理成一条 Finding，"
            "严格按下面的 schema 只输出 JSON，第一个字符必须是 `{`。",
            f"# 输出 schema\n{DISCOVER_SCHEMA}",
            "# 调研原始输出\n" + raw[:12000],
        ])
        try:
            res2 = session.run("explorer", wrap_body, work, session=None,
                               store=store, timeout=min(600, timeout or 600),
                               log_fn=log)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（收尾失败=按原路放弃，不掩盖原始失败）
            log(f"  ! 收尾会话异常：{type(exc).__name__}: {exc}")
            return None, res
        if res2.stopped or res2.deferred:
            return None, res
        f = parse_finding(res2.out, author="explorer")
        if f is None:
            return None, res
        log("  ✓ 收尾会话产出可判发现")
        return f, res2

    def discover(self, *, seed: str, context: str = "", feedback: str = "",
                 cwd=None, timeout: int | None = None, store=None,
                 tracker=None, llm=None, log=None) -> Finding | None:
        """查一件事，产出 `Finding`。失败返回 None（调用方决定是否重试）。

        `seed` 是"往哪个方向看"，不是"结论"。给结论会让探索者去凑证据。
        `feedback` 是检查者上一轮的意见——带着它重查，而不是原样重来。

        `timeout=None`（默认）时从面板 `timeout_budget.explore_note_s` 解析
        （出厂 900s，三档 1800/1200/900）。原来这里硬编码 420 且调用点都不传
        ——实测 2026-11-04 17:30：420 秒被 SIGTERM，输出只有 19 字；而面板上
        那条预算旋钮的唯一读者是已退役的 v2 脚本（旋钮在、管子没接，
        V5 蓝图 F1 接回，2026-11-06）。显式传 timeout 的调用方仍然生效。
        """
        from agent_stack.agents import session as S

        timeout = self._resolve_explore_timeout(timeout)
        log = log or (lambda m: None)
        body = self._build_discover_body(seed, context, feedback, timeout)

        from pathlib import Path
        work = Path(cwd).expanduser().resolve() if cwd else stack_root().resolve()
        res = S.run("explorer", body, work, session=None, store=store,
                    timeout=timeout, log_fn=log)
        if res.stopped or res.deferred:
            # 停止/暂缓都不是"探索没产出"，本轮没有可用发现，也不记产物失败。
            log(f"  ⇢ {res.error or '会话被打断'}：探索不产出发现")
            return None
        f = parse_finding(res.out, author="explorer")
        if f is None:
            f, res = self._wrap_up_finding(
                S, res, work, store, timeout, log)
        if f is None:
            log(f"  ! 探索未产出可用发现：{res.out[:160]}")
            return None
        # 把**实际用了哪个模型**签在发现上。`res.model` 是会话回报的，
        # 不是配置里"想用哪个"——两者在降级/换人时不一样，而立项审查要排除的
        # 是前者。没有这一签，审查者只能对"生产者未知"降级挑选。
        from dataclasses import replace
        return replace(f, producer_model=res.model or "")


__all__ = ["Explorer", "parse_finding", "EXPLORER_SYS", "DISCOVER_SCHEMA"]
