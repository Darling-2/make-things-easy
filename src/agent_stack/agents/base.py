"""Agent 抽象 —— 一个角色怎么"干一轮活"。

边界（这条边界是"能单独测一个 agent"的前提）：
  · `agents/` **不知道流程**。它不知道有 topic、有阶段、有并行工作流。
  · 一个 agent 只回答两件事："我该看什么材料"（`prompt_body`）和
    "我的输出是什么形状"（`parse`）。
  · 什么时候叫它、叫几轮、不过怎么办——那是 `flow/` 的事。

上下文交接放在这里，不放在流程里。理由：交接是**角色的属性**，不是流程的
属性。任何角色跑长了都会超窗口，让每个流程分支各自记得调一次交接，
必然有一处漏掉。放在 `act()` 里，所有角色自动获得这个能力。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# 根路径推导的唯一出处（原三份逐字重复的 _stack_root 之一，2026-11-15 收编）。
from agent_stack.runtime.paths import stack_root as _stack_root

# ── 输入 / 输出 ─────────────────────────────────────────────
@dataclass(frozen=True)
class AgentTask:
    """交给一个 agent 的一轮工作。"""

    goal: str = ""
    cwd: Path = Path(".")
    write_set: list[str] = field(default_factory=list)
    read_set: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    feedback: str = ""              # 上一轮检查意见（返工时唯一新增的输入）
    material: str = ""              # 额外材料（探索发现 / 计划 / 产物摘要）
    difficulty: str = "normal"
    timeout: int = 0
    #: 这次会话的**时间预算**（秒），会写进提示词。0 = 不告诉模型。
    #: 为什么要告诉它：会话有硬超时，而模型不知道——实测 2026-11-04 17:30
    #: 的探索会话跑满 420 秒被 SIGTERM，输出只有 19 字。一个知道"还有 2 分钟"
    #: 的 agent 会先给结论再补证据；不知道的会一直查到被杀。
    time_budget: int = 0
    session: tuple[str, str] | None = None   # (topic, key)
    task_id: str = ""               # 交接包用它做文件名
    topic: str = ""
    workstream: str = ""


@dataclass(frozen=True)
class AgentResult:
    rc: int = 1
    out: str = ""
    model: str = ""
    session_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    elapsed: float = 0.0

    # 解析出来的语义
    done: bool = False
    blocked: bool = False
    reason: str = ""                # BLOCKED 的原因 / 失败原因
    questions: list[str] = field(default_factory=list)
    handed_off: bool = False        # 这一轮是否发生了交接
    #: **进程正在停止**，这一轮根本没跑（或被停止信号打死）。
    #: 和 `blocked` / `rc!=0` 都不同：它不携带任何关于产物的信息，
    #: 调用方要用它来"不记缺陷、不重试、马上收手"。见 `runtime/shutdown.py`。
    stopped: bool = False
    #: 资源/API 闸暂缓：本轮没跑，调用方应退回待办而不记产物失败。
    deferred: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.blocked


# ── 输出解析 ────────────────────────────────────────────────
_BLOCKED_RE = re.compile(r"^\s*BLOCKED\s*[:：]\s*(.+)$", re.M)
_QUESTION_RE = re.compile(r"^\s*QUESTION\s*[:：]\s*(.+)$", re.M)
_DONE_RE = re.compile(r"^\s*DONE\s*$", re.M)


def parse_output(out: str) -> tuple[bool, bool, str, list[str]]:
    """从 agent 输出里读收尾约定。返回 `(done, blocked, reason, questions)`。

    只看**最后 5 行**：正文里提到 "BLOCKED:" 是在讨论这个词，不是在用它。
    v2 的实测坑：任务正文写着"最后一行写 DONE 或 BLOCKED: <原因>"，
    而提示词本身进了会话记录，于是一个 grep 全文的解析器把提示词里的
    示例当成了结论，每个任务都被判 BLOCKED。
    """
    tail = "\n".join((out or "").strip().splitlines()[-5:])
    m = _BLOCKED_RE.search(tail)
    if m:
        return False, True, m.group(1).strip()[:300], []
    qs = [x.strip()[:300] for x in _QUESTION_RE.findall(tail)][:2]
    return bool(_DONE_RE.search(tail)), False, "", qs


# ── Agent ───────────────────────────────────────────────────
class Agent:
    """角色基类。子类只实现 `prompt_body()`，其余全部继承。

    继承而不是各自实现，是为了让"预算检查 / 交接 / 输出解析"只有一份。
    v2 里这三个能力在每个调用点各写一遍，于是 `life` 那条路从来没做过
    交接、`bridge` 那条路从来没解析过 BLOCKED。
    """

    role: str = ""

    # ── 子类实现 ──────────────────────────────────────────
    def prompt_body(self, task: AgentTask) -> str:
        raise NotImplementedError

    # ── 共用 ──────────────────────────────────────────────
    def prompt(self) -> str:
        """角色说明（`roles/<role>.md`）。缺失时返回空串，不抛。"""
        from agent_stack.core import capabilities as CAP
        return CAP.role_prompt(self.role, _stack_root())

    def toolsets(self) -> str:
        from agent_stack.core import capabilities as CAP
        return CAP.role_toolsets(self.role)

    def _maybe_handoff(self, *, task, store, llm, log, toolsets: str,
                       sandbox: bool, model: str, sid: str, budget,
                       topic: str, key: str):
        """预算超限时做上下文交接；返回 AgentResult（已交接/转人工/停止）。

        未超限（或无需交接）返回 None，由调用方继续正常一轮。
        """
        from agent_stack.agents import handoff as HF
        from agent_stack.agents import session as S

        if not budget.should_handoff:
            return None
        # 交接次数闸：同一个槽位反复交接说明任务本身在膨胀（或交接
        # 出的新会话还是装不下），到顶按**预算问题**报 BLOCKED——
        # 预算问题的处置是转人工，不是让"交接-超限-再交接"滚成
        # 死循环烧额度。只数真交接（note=="handoff"）；worktree 重建、
        # 续会话失败换新都不算（它们不是超限引起的）。
        cap = _flow_limit("max_handoffs", 3)
        done = HF.handoff_count(store, topic, key) if task.session else 0
        if done >= cap:
            log(f"  ⊘ {self.role} 交接已达上限（{done}/{cap}），"
                f"转人工而不是再交接一次")
            return AgentResult(
                rc=1, blocked=True, reason=(
                    f"CONTEXT_LIMIT：上下文已超限，这个会话槽已交接 {done} 次"
                    f"（上限 {cap}）。由恢复流程重新拆分未完成目标。"))
        log(f"  ⇢ {self.role} 需要交接：{budget.explain()}")

        def _self_resume(sid_: str, prompt_: str, timeout_: int):
            # handoff 是程序不是 agent（用户口径 2026-11-07）：程序
            # 给**旧会话本人**发总结指令（resume 同一槽位=旧 sid，
            # 角色不变）。它跑不成时 summarize 自会退回读库压缩。
            r = S.run(self.role, prompt_, task.cwd, timeout=timeout_,
                      session=task.session, store=store, log_fn=log,
                      toolsets=toolsets, sandbox=sandbox)
            return r.out if (r is not None and not r.stopped
                             and not r.deferred) else None

        pkg = HF.summarize(
            role=self.role, task_id=task.task_id or key or self.role,
            topic=task.topic or topic, workstream=task.workstream,
            session_id=sid, goal=task.goal,
            constraints=[f"只能改：{', '.join(task.write_set) or '（未指定）'}"],
            write_set=task.write_set, cwd=task.cwd,
            verify_commands=task.verify_commands,
            seq=HF.next_seq(task.task_id or key or self.role),
            reason="context", tokens_used=budget.input_tokens,
            window=budget.window, llm=llm, resume=_self_resume, log=log)
        HF.save(pkg)
        # session=task.session：新会话 id 记到**同一个 (topic,key) 槽**，
        # 顶掉那条超限的旧 id。少了这一步，下一轮 store.get 拿到的还是
        # 旧 id → 再判超限 → 再交接，就是"交接死循环"，活永远干不完。
        rotated = HF.rotate(role=self.role, cwd=task.cwd, pkg=pkg,
                            store=store, log=log,
                            difficulty=task.difficulty,
                            timeout=task.timeout,
                            session=task.session,
                            toolsets=toolsets,
                            model=model, sandbox=sandbox)
        # rotate 的提示词已要求新 agent"从 next_step 开始执行"，所以
        # 这一轮**是有产出的**：按正常一轮解析它的收尾约定。硬编码
        # done=False 会把新 agent 真的干完了也判成"只是交底"，白白
        # 让工作流多跑一轮验证/返工。
        if rotated.deferred:
            return AgentResult(
                rc=rotated.rc, out=rotated.out, model=rotated.model,
                session_id=rotated.session_id, elapsed=rotated.elapsed,
                handed_off=True, deferred=True,
                reason=rotated.error or "API 饱和：交接后暂缓")
        done, blocked, reason, qs = parse_output(rotated.out)
        if rotated.stopped:
            # 摘要跑完之后才收到停止：新会话没起来，交接包已经落盘。
            # 这一样不算白做（包是给下一班人看的），但绝不能把
            # "没人接手"报成正常一轮。
            return AgentResult(
                rc=rotated.rc, out=rotated.out, model=rotated.model,
                session_id=rotated.session_id, elapsed=rotated.elapsed,
                handed_off=True, stopped=True,
                reason="停止中：交接包已写好，但下一班人没起来")
        return AgentResult(
            rc=rotated.rc, out=rotated.out, model=rotated.model,
            session_id=rotated.session_id,
            input_tokens=rotated.input_tokens,
            output_tokens=rotated.output_tokens,
            elapsed=rotated.elapsed, handed_off=True,
            done=done, blocked=blocked, reason=reason, questions=qs,
        )

    def act(self, task: AgentTask, *, store=None, tracker=None, llm=None,
            log=None, fresh_reason: str = "", toolsets: str | None = None,
            model: str = "", sandbox: bool = False) -> AgentResult:
        """干一轮。**内部会先判上下文预算，需要就交接。**

        `fresh_reason` 非空 = 这一轮**不续上一段记忆**，开一条新会话记进
        同一个 `(topic,key)` 槽，并把这句原因写进账本的 note。用在
        "工作目录被重建"的边界上：`make_worktree` 会 `remove --force` +
        `rmtree` + `worktree add -B`，上一轮没提交的东西已经从磁盘上消失，
        续它的会话等于把"描述一批不存在的文件"的记忆交给下一个 agent
        （实测 2026-11-04 08:07，交接包的 `done` 写着"创建了 engine.md"，
        同一份包的 `key_files` 写着 `bytes=0`）。留空 = 照常续会话。

        `toolsets` 按**这次会话**覆盖角色默认工具集（只读复核用它）。
        覆盖会一路带到交接后的新会话——换人不换权限。
        `None` = 角色默认；**空串不行**，hermes 表达不了"零工具"，
        见 `agents/session.py:run` 的说明。

        `sandbox=True` 时正常会话、摘要 resume 与交接都强制走 bwrap；缺沙箱
        由 session 层 fail-closed，不允许调用方用快照副本冒充 OS 隔离。

        `model` 钉死用哪个模型跑这一轮（终审按"跨家族"挑出来的裁判用它）。
        不钉时走 `llm.policy` 的默认链——那条链按角色与难度选人，**不认识
        生产者是谁**，所以它完全可能挑中和生产者同家族的模型。审查者要的是
        "不是那一家人"，这件事只能由调用方算好再传进来。
        """
        from agent_stack.agents import context as CTX
        from agent_stack.agents import session as S
        from agent_stack.ports import session as PSESSION
        from agent_stack.runtime import shutdown as SHUTDOWN

        log = log or (lambda m: None)
        # **停止中连交接都不做**。交接要跑一次摘要（模型调用）再起一条新会话，
        # 而那条新会话一定会被 `session.run` 的闸门拦下——白等一次摘要，
        # 还把"这一轮为什么没跑成"糊成"交接失败"。
        if SHUTDOWN.requested():
            log(f"  ⇢ 停止中：{self.role} 这一轮不跑，也不交接"
                f"（{SHUTDOWN.reason()}）")
            return AgentResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
                               reason=f"停止中：{SHUTDOWN.reason()}")
        _ts = self.toolsets() if toolsets is None else toolsets
        tracker = tracker or CTX.tracker()
        # 统一存储类型：调用方可能传 TopicStore（管 topic）而不是
        # SessionStore（管会话）。传错时退化成默认根目录，不抛 AttributeError。
        store = PSESSION.as_session_store(store)

        topic, key = task.session or ("", "")
        fresh = bool(fresh_reason)
        sid = "" if fresh else ((store.get(topic, key) if task.session else ""))

        # ① 预算检查：超了就先交接，本轮直接在新会话里接着干
        if sid:
            b = tracker.budget(sid)
            handoff_result = self._maybe_handoff(
                task=task, store=store, llm=llm, log=log,
                toolsets=_ts, sandbox=sandbox, model=model, sid=sid,
                budget=b, topic=topic, key=key)
            if handoff_result is not None:
                return handoff_result

        # ② 正常一轮
        body = self.prompt_body(task)
        if task.time_budget and task.time_budget > 0:
            body += (f"\n\n## 时间预算\n你有约 {int(task.time_budget)} 秒。"
                     "到点前必须交出**可用的部分结果**（该输出的 JSON / DONE / "
                     "BLOCKED 先写出来），不要为了查全而拖到被强制中断——"
                     "被中断的一轮等于什么都没做。")
        # 有界用户画像/长期记忆（默认关，见 store/user_memory.py）：会话开始
        # 冻结一次快照注入；关着时返回空串，提示词与接线前一致。
        from agent_stack.store import user_memory as UM
        memory_block = UM.prompt_block()
        if memory_block:
            body += "\n\n" + memory_block
        sysmsg = self.prompt()
        # 角色提示词只许出现**一份**。`S.run` 在"新开一条会话"时自己会拼
        # （新会话没有身份就说明不了它是谁），续会话时不拼（记忆里已经有了，
        # 再塞一遍等于每轮重复几百字节）。所以 fresh 的这条路交给它拼，
        # 这里再拼就是两份。
        prompt = body if (fresh and sysmsg) else (
            f"{sysmsg}\n\n---\n\n{body}" if sysmsg else body)
        res = S.run(self.role, prompt, task.cwd, timeout=task.timeout,
                    difficulty=task.difficulty, session=task.session,
                    store=store, toolsets=_ts, model=model, log_fn=log,
                    fresh=fresh, fresh_note=fresh_reason, sandbox=sandbox)
        if res.deferred:
            return AgentResult(rc=res.rc, model=res.model, session_id=res.session_id,
                               elapsed=res.elapsed, deferred=True,
                               reason=res.error or "API 饱和：暂缓新会话")
        if res.stopped:
            # 被停止信号打死的会话**不解析收尾约定**：半截输出里可能正好有一行
            # `DONE`，那也只是模型在自言自语，不是"活干完了"。
            return AgentResult(rc=res.rc, out=res.out, model=res.model,
                               session_id=res.session_id, elapsed=res.elapsed,
                               stopped=True,
                               reason=f"停止中：会话被打断（rc={res.rc}）")
        done, blocked, reason, qs = parse_output(res.out)
        return AgentResult(
            rc=res.rc, out=res.out, model=res.model, session_id=res.session_id,
            input_tokens=res.input_tokens, output_tokens=res.output_tokens,
            elapsed=res.elapsed, done=done, blocked=blocked, reason=reason,
            questions=qs, handed_off=False,
        )


def _flow_limit(key: str, fallback: int) -> int:
    """读统一控制面板的 `flow.*` 旋钮（调用时读，改完下一轮 act 生效）。

    读不到/类型不对就退回出厂值，绝不抛：act() 是所有角色的热路径，
    一次面板故障不该变成全线 BLOCKED。
    """
    try:
        from agent_stack import limits as L
        v = L.get(f"flow.{key}", None)
        return int(v)
    except (TypeError, ValueError):  # noqa: try-except（值类型坏 = 当没配）
        return fallback
    except Exception:  # noqa: BLE001（面板模块本身坏了 = 当没配）
        return fallback


# ── 公共提示词片段 ──────────────────────────────────────────
def common_rules(write_set: list[str], verify_commands: list[str]) -> str:
    """所有执行类角色共用的硬约束。写成函数而不是各自复制。

    v2 里这段在 `exec_prompt` 与 `role_task_prompt` 各写一遍，
    两版措辞不同、要求也不同（一版要求"最后一行 DONE"，另一版没提）。
    """
    ws = "\n".join(f"  - {x}" for x in write_set) or "  （未指定）"
    vc = "\n".join(f"  - {x}" for x in verify_commands) or "  （无）"
    return (
        f"## 允许修改的文件（只能改这些）\n{ws}\n\n"
        f"## 完成后这些命令必须全部通过（由控制面执行，不是你自测）\n{vc}\n\n"
        "## 做事顺序（重要）\n"
        "- **先写出能过验证的一版产物**，再回头补细节。空转翻文件是最贵的失败模式。\n"
        "- 写集里如果是**新建文件**，不要去找它——直接创建。\n"
        "- 该读的读：定位到具体文件就打开看，但不要通读整个仓库。\n"
        "- 没有把握就写 `BLOCKED: <原因>`，别靠猜。\n\n"
        "最后一行写 `DONE` 或 `BLOCKED: <原因>`。"
    )
