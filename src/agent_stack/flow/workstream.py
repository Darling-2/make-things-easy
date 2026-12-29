"""并行工作流 —— 一个部分从开工到合并的完整过程。

用户的描述：
「去交给对应agent。比如交给探索agent什么工作，执行agent什么工作等等。
可以自由选择发送agent目标和内容，然后每个agent也跟其他agent一样，
先检查者agent沟通，审核，优化等等。」

一轮工作流的形状
----------------
    worktree 里开工
      → agent.act()          （角色由 `Workstream.agent` 决定，流程不写角色分支）
      → 控制面跑 verify      （不通过直接返工，不浪费一次审查）
      → 检查者审产物         （不过 → 带着意见返工 → 再审）
      → 提交 + 合并          （只在审查通过后）

三个"不"
--------
1. **验证不过不进审查**。一条能失败的验证命令已经证明产物不对，
   再花一次模型调用去"判断对不对"是浪费。
2. **审查不过不提交**。执行者自己不 commit，所以未通过的产物永远
   进不了分支历史。
3. **合并只在最后**。合并是唯一不可逆的动作（进主线），
   放在所有闸门之后。

与 v2 的差别
------------
v2 的 `run_one()` 把"执行 + 验证 + 盲审 + 返工 + 提交 + 合并"写在一个
200 行的函数里，返工用 `while rounds < MAX` 内联。v3 把返工交给
`review_loop`，这里只描述"一步做什么"。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent_stack.contracts import (
    ReviewGate,
    Verdict,
    Workstream,
    WorkstreamResult,
    WorkstreamState,
)
from agent_stack.flow import workspace as WS
# topic 工作区推导的唯一出处（原三份逐字重复之一，2026-11-15 收编）。
from agent_stack.flow.workspace import topic_workspace as _topic_workspace
from agent_stack.flow.unit_acceptance import acceptance_strength as _ua_strength
from agent_stack.flow.roles import UnknownRole, agent_for
from agent_stack.flow.review_loop import record, review_loop
from agent_stack.runtime import shutdown as SHUTDOWN
from agent_stack.store.topic import TopicStore

# 汇总者打回一个工作流时，runner 把打回理由写进该工作流的 `evidence`，
# 前缀就是这个常量。重跑时 `run()` 据此把理由还原成执行者的初始 feedback。
# 写者（runner）与读者（这里）共用同一个常量，避免两边各写一个字符串而分叉。
REWORK_PREFIX = "汇总打回："
#: 人工介入写进 evidence 的前缀。和汇总打回走**同一扇门**（都是"带着意见
#: 重跑"），但留痕必须能分辨是谁说的：事后要回答"这个结果是汇总让它改的，
#: 还是人让它改的"。两句话进同一个字段，前缀就是唯一能分辨的地方。
HUMAN_PREFIX = "人工介入："
#: BLOCKED/STALLED 工作流被 runner 重排重做时写进 evidence 的前缀
#: （2026-11-15 用户口径"失败不跳过"）。和前两个走同一扇门（带着失败
#: 原因重跑），但账本上必须能分辨"这是汇总要它改"还是"这是它自己上一棒
#: 没接住、系统按预算给了它再一次机会"。
REOPEN_PREFIX = "失败重排："
_PREFIXES = (REWORK_PREFIX, HUMAN_PREFIX, REOPEN_PREFIX)


def _rework_reason(evidence: str) -> str:
    """从 workstream 的 evidence 里取出"打回意见"；不是打回就返回空。"""
    e = str(evidence or "")
    for p in _PREFIXES:
        if e.startswith(p):
            return e[len(p):].strip()
    return ""


def impl_budget() -> int:
    """一次执行/汇总会话的时间预算（秒）。面板 `timeout_budget.implement_s`。

    以前 `AgentTask` 的 timeout 是 0 = 不限时。实测 2026-11-04：一个管理者
    会话跑了 68 分钟、占 350MB；执行者同样可能无限期占着一个并发槽。
    "时间是预算"是这套系统的既定原则（见 README 第 2 条），没有预算的
    会话等于把这条原则漏在了最贵的那一类调用上。
    """
    try:
        from agent_stack import limits as L
        v = int(L.get("timeout_budget.implement_s", 7200) or 7200)
        return max(300, min(21600, v))
    except Exception:  # noqa: BLE001
        return 7200


def outreach_action(ws) -> dict:
    """工作流当前的外部联系动作（审批与执行共用同一份形状）。"""
    outreach = ws.outreach if isinstance(ws.outreach, dict) else {}
    try:
        min_records = int(outreach.get("min_records") or 0)
    except (TypeError, ValueError):
        min_records = 0
    return {
        "requirement_ids": list(ws.requirement_ids or []),
        "recipients": list(outreach.get("recipients") or []),
        "channel": str(outreach.get("channel") or ""),
        "subject": str(outreach.get("subject") or ""),
        "body": str(outreach.get("body") or ""),
        "min_records": min_records,
    }


def _outreach_verify_cmd(outreach: dict) -> str:
    """外部联系的证据检查。控制面执行，不采信模型自述。

    至少要求：每条记录有收件人/时间/状态/审批 id；状态为 replied 时必须有
    reply_evidence；不得出现 example.com/TODO 收件人。未回复写 pending 是
    合法的——它证明"发出去了"，不证明"对方回了"。
    """
    try:
        need = max(1, int((outreach or {}).get("min_records") or 1))
    except (TypeError, ValueError):
        need = 1
    return (
        "python3 -c \"import json; "
        "p='outreach/evidence.jsonl'; "
        "rows=[json.loads(l) for l in open(p, encoding='utf-8') if l.strip()]; "
        f"assert len(rows)>={need}, f'need {need} records, got {{len(rows)}}'; "
        "assert all(r.get('recipient') and r.get('sent_at') and r.get('status') "
        "for r in rows), 'missing recipient/sent_at/status'; "
        "assert all(r.get('approval_id') for r in rows), 'missing approval_id'; "
        "assert not any(r.get('status')=='replied' and not r.get('reply_evidence') "
        "for r in rows), 'replied without reply_evidence'\""
    )


def _upstream_excerpt(out: str) -> str:
    """上游故障时给运维留的一句话证据。

    为什么要有：账本里以前只有"上游不可用"四个字，真实原因（429 限流 /
    没有可用 provider key / 超时）只落在 `~/.hermes/state/model-policy.json`
    的 `last_fail` 里。实测（2026-11-04 09:15–09:34 两条 `running.infra`）
    要定位 topic 为什么卡住，得把整个 home 目录 grep 一遍才知道是 llmhub
    把三次重试全打了回来。
    """
    return " ".join(str(out or "").split())[:160]


def _plan_commitments(ws) -> str:
    """把计划里的方案五要素渲染成执行者/检查者都能看的承诺。

    计划期写的边界场景、清理与文档影响不能只给计划审查看——真正动手的
    人看不到，就等于计划只写给裁判、没写给生产者。这里统一渲染成一段
    材料，执行者照做、检查者照判。
    """
    rows: list[str] = []
    if ws.edge_cases:
        rows.append("边界/异常场景：" + "；".join(ws.edge_cases[:8]))
    if ws.ui_impact:
        rows.append("UI/交互改动：" + str(ws.ui_impact)[:500])
    if ws.human_decisions:
        rows.append("需要人工决策的节点：" + "；".join(ws.human_decisions[:6]))
    if ws.docs_impact:
        rows.append("文档影响：" + str(ws.docs_impact)[:400])
    if ws.cleanup:
        rows.append("旧实现清理：" + str(ws.cleanup)[:400])
    if ws.shared_context:
        rows.append("跨部分共享约定（必须遵守，别自己另定一套）："
                    + str(ws.shared_context)[:1200])
    if not rows:
        return ""
    return ("# 计划约定的边界、清理与文档要求（照它做，检查者也会照它判）\n"
            + "\n".join(f"- {x}" for x in rows))


# ── 一个可审的工作单元 ──────────────────────────────────────
def _falsify_probe(ws_dict: dict, wt, *, timeout: int) -> tuple[bool, str]:
    """变异验收（2026-11-14，用户认可的报告建议）：把产物弄坏，重跑同一套
    验收命令。弄坏了还能过 = 判据偏弱（`test -s` 这类只查存在/格式的闸，
    查不出内容坏了）——MAST 说的"任务验证"失败类，也是 plan.review 通过率
    低的直接原因之一。便宜：纯本地 shell，无模型调用；只动 write_set 里
    第一个存在的文件、字节级还原；AGENT_STACK_VERIFY_FALSIFY=0 关闭。
    返回 (是否弱, 原因串)。
    """
    # 2026-11-14 用户口径：不主动创造失败。默认关闭；弱判据由 plan_check
    # 的静态增强兜底（test -s → 追加 grep 内容检查）。需要实验时显式 =1。
    if os.environ.get("AGENT_STACK_VERIFY_FALSIFY", "0") != "1":
        return False, ""
    root = Path(wt).resolve()
    target = None
    for rel in (ws_dict.get("write_set") or []):
        f = (root / rel).resolve()
        if not f.is_relative_to(root) or f.is_symlink():
            continue
        if f.is_file() and f.stat().st_size <= 5 * 1024 * 1024:
            target = f
            break
    if target is None:
        return False, ""
    backup = target.read_bytes()
    garbage = (b"FALSIFY-PROBE: artifact deliberately corrupted to test "
               b"the verify gate.\n") * 8
    try:
        target.write_bytes(garbage)
        ok2, _ = WS.verify(ws_dict, str(root), timeout=timeout)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探针自身失败=没有弱验收结论，按强处理）
        return False, f"探针异常 {type(exc).__name__}"
    finally:
        target.write_bytes(backup)
    if ok2:
        cmds = str((ws_dict.get("verify_commands") or ["?"])[0])[:80]
        return True, (f"产物 {target.name} 被覆写为垃圾后，验收命令仍全部通过"
                      f"（首条：{cmds}）——判据只查存在/格式，查不出内容损坏")
    return False, ""


#: 同缺陷循环止损的触发点：返工第几轮起，若审查仍打在与上一轮相同的位置，
#: `revise()` 换家族模型重开会话。这是**触发器不是上限**（不拦任何一轮，
#: 预算仍由 review_loop 独管），所以不用计数字面量，也过 flow_budget 的
#: 私藏上限扫描。
SAME_DEFECT_STUCK_AT = 2


@dataclass
class WorkUnit:
    """一个工作流的产物 + 它的返工方式。

    `material()` 是检查者看到的全部。**必须自足**：检查者没有工具，
    材料里没写的事它就当不存在。
    """

    ws: Workstream
    agent: object
    store: TopicStore
    worktree: Path
    topic: str = ""
    gate: str = ReviewGate.EXECUTE.value

    feedback: str = ""
    verify_ok: bool = False
    verify_detail: str = ""
    last_model: str = ""
    accepted: bool = False
    committed: bool = False
    rounds: int = 0
    #: 变异验收（2026-11-14）：产物被故意破坏后验收命令仍全部通过 →
    #: 判据偏弱。非空 = 弱验收的原因串，进审查材料让检查者裁决。
    verify_weak: str = ""
    #: 审查协议成员：`revise()` 期间那次执行没跑成（上游不可用）。
    infra: bool = False
    #: 同上，但原因是**进程被要求停止**：会话没起或被打断。
    #: 这一格不进 `infra`，否则一次重启会在账本里留下"上游不可用 N 次"。
    stopped: bool = False
    #: 上一轮审查打在哪些位置（where 归一后）。连续两轮打在同一处 = 同缺陷
    #: 循环，`revise()` 据此换家族模型重开会话，不再让亲和链原地烧预算。
    last_defect_wheres: frozenset = field(default_factory=frozenset)
    log: object = None

    # ── 审查材料 ──────────────────────────────────────────
    def material(self) -> str:
        parts = [
            f"# 任务目标\n{self.ws.goal}",
        ]
        _commit = _plan_commitments(self.ws)
        if _commit:
            parts.append(_commit)
        try:
            from agent_stack.flow import features as FEATURES
            _ledger = FEATURES.section(self.store, self.topic)
            if _ledger:
                parts.append(_ledger)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到只少一节材料，不拦审查）
            (self.log or (lambda m: None))(
                f"  ! 功能账本读取失败：{type(exc).__name__}")
        parts += [
            "# 允许修改的文件\n" +
            ("\n".join(f"- {x}" for x in self.ws.write_set) or "（空）"),
            f"# 上一轮审查意见及生产者修复/反驳的事实\n{self.feedback or '（首轮）'}",
            f"# 验收命令与真实输出\n{self.verify_detail or '（未执行）'}",
            # 弱验收提示（2026-11-21 验收强度分级）：验收命令只验存在性
            # （test -f/ls 类）= "能用"未被运行级判据证明——检查者必须把
            # 逻辑正确性/实际可用性裁定责任接过来，不能因验收过就放行。
            (
                lambda _s: (
                    f"\n# ⚠ 验收强度（{_s}）\n本单元的验收命令是**存在性/"
                    f"弱判据**（{'无验收命令' if _s == 'none' else 'test -f/ls 类'}）"
                    "——它们只证明「文件在」，不证明「产物能用」。逻辑正确性、"
                    "内容真实性、实际可用性**全部由你裁定**；验收命令全绿不构成"
                    "放行理由。纯文档单元可按内容质量直接判。\n"
                    if _s in ("existence", "none", "mixed") else "")
            )(_ua_strength(self.ws.verify_commands)),
            (f"\n# ⚠ 变异验收（falsify）\n{self.verify_weak}\n"
             "以上说明：产物被故意破坏后，验收命令**仍然全部通过**——验收判据"
             "偏弱（只查存在/格式，查不出内容坏了）。请在缺陷中指出验收命令"
             "该如何加强（fix 里给出能被破坏检测到的更强命令），或判定产物"
             "实际不合格。\n" if self.verify_weak else ""),
            f"# 产物内容\n{WS.collect_changes(self.worktree, self.ws.write_set)}",
            "\n# 判这一份产物时要回答的四件事\n"
            "1. 是否真的达成目标（不是「改了文件」，是「问题被解决了」）\n"
            "2. 是否完整（声明的写集是否都覆盖了，有没有只做一半）\n"
            "3. 有没有更简单/更该复用的做法\n"
            "4. 能不能交给下一环节\n\n"
            "# 判定口径\n"
            "- 验证命令通过**不等于**自动通过：产物逻辑错仍要 reject\n"
            "- **内容真实性**：产物里的事实性声明（外链/用户名/数字/统计/"
            "引用/能力宣称）要么能在上面材料或验证输出里核对，要么明显是"
            "当场可实测的（命令给出来）。核对不了又没有出处的 → reject，"
            "缺陷指名条目（fix：删掉或换成可核对的）。**宁可朴素但真实，"
            "不要精美但虚构**——汇总报告里编造统计数字与交付页里挂陌生人的"
            "主页是同一类造假（2026-11-21 实弹实锤）\n"
            "- 但**不要**因为风格、措辞、缺注释而 reject\n"
            "- reject 时缺陷必须带 `where`（文件:行号）与 `fix`（具体怎么改），"
            "没有位置的缺陷不会被返工，等于没提\n",
        ]
        return "\n\n".join(parts)

    # ── 返工 ──────────────────────────────────────────────
    def revise(self, v: Verdict) -> bool:
        """带着意见重跑一轮。返回 False = 改不动。

        这里不再数自己的上限：`rounds` 里还含着验证重跑那几次，拿它跟一个
        写死的 6 比，等于让验证环节偷偷吃掉审查预算——验证重跑 3 次之后
        `rounds` 已经是 4，面板给的 6 轮审查只能真正用上 2 轮，第 3 轮
        报出来的是"生产者改不动了"（BLOCKED），而事实是"预算被常数拦死"
        （EXHAUSTED）。唯一的审查轮数上限是 `review_loop(max_rounds=…)`，
        验证环另有自己的 `guard`。（`tests/unit/test_flow_budget.py` [C2b] 钉住这条。）
        """
        log = self.log or (lambda m: None)
        self.rounds += 1
        fb = v.feedback_text()
        self.feedback = fb
        log(f"  ↻ {self.ws.id} 返工（第 {self.rounds} 次）")
        # 动态路由（2026-11-07 用户口径"由每个 agent 自己决定接下来发给谁"）：
        # 检查者发现"缺的是调研不是修改"时可以指名下一棒（verdict.route_to）。
        # 只有合法可派角色才换人，且每轮独立评估——下一轮检查者可以再改主意。
        agent = self.agent
        _rt = str(getattr(v, "route_to", "") or "").strip().lower()
        if _rt and _rt != self.ws.agent:
            # 用模块级 agent_for（与派发路径同一个名字）：函数内再 import 一遍
            # 会把名字变成局部变量，测试补丁（monkeypatch 模块属性）拦不住它，
            # 两处"角色 → Agent 实例"也各走各的。
            try:
                agent = agent_for(_rt)
                log(f"  ⇢ 动态路由：检查者指派 {_rt} 接手本轮（原 {self.ws.agent}）")
                # 换人必须进账本：事后翻账本（autopsy/控制台/教训提炼）只认
                # events.jsonl，不认 log 行。没有这条事件，"这一棒曾交给谁"
                # 在任何账本视图里都长成原 agent——路由等于没发生过。
                self.store.append_event(self.topic, {
                    "event": "execute.routed", "id": self.ws.id,
                    "from": self.ws.agent, "to": _rt, "round": self.rounds})
            except UnknownRole:
                log(f"  ! 检查者指派的 {_rt} 不是可派角色，按原生产者返工")
        # **同缺陷循环止损**：返工走的是"续会话 + 亲和同模型"（act 不钉
        # model），模型的写作习惯（比如免费模型把表格行写成 `||` 开头）会
        # 原样再犯——审查者盯着同一处反复打回，预算烧光也出不了头。实测
        # 2026-11-15：explore_otlp_standards 连续 4 轮被"表格截断"打回，
        # 文件其实是完整的，是 `||` 畸形表格被误读；续的同一个会话同一个
        # 模型，怪癖在旧上下文里改不掉。第二轮起记住缺陷位置；再一轮还
        # 打在同一处（where 归一后相交），就换家族模型并重开会话——新鲜
        # 眼睛不带畸形产物，选人模式与 worktree 重建路径一致。
        import re as _re
        wheres = frozenset(
            _re.sub(r":\d+(-\d+)?$", "",
                    str(getattr(i, "where", "") or "").strip())
            for i in (v.actionable or [])
            if str(getattr(i, "severity", "")) != "minor"
            and str(getattr(i, "where", "") or "").strip())
        stuck = bool(wheres and wheres & (self.last_defect_wheres or frozenset())
                     and self.rounds >= SAME_DEFECT_STUCK_AT)
        _alt_model = ""
        _fresh = ""
        if stuck:
            try:
                from agent_stack.gateways.model import policy
                from agent_stack.agents.session import ROLE_KIND
                from agent_stack.ops.checker import model_family
                _c = policy.available(
                    exclude_family=model_family(self.last_model
                                                or self.ws.model or ""),
                    provider="gateway",
                    kind=ROLE_KIND.get(str(self.ws.agent or ""), ""))
                if _c:
                    _alt_model = str(_c[0].get("model") or "")
                    _fresh = ("连续两轮同类缺陷未修复：换家族模型重开——"
                              "旧上下文里带着改不掉的畸形产物")
                    log(f"  ⇢ 同缺陷循环止损：{self.ws.id} 换家族模型"
                        f" {_alt_model} 重开")
            except Exception:  # noqa: BLE001  # noqa: swallow（选不出备选就按原路续会话返工）
                pass
        self.last_defect_wheres = wheres
        res = agent.act(self._task(feedback=fb), store=self.store, log=log,
                        model=_alt_model, fresh_reason=_fresh)
        self.last_model = res.model or self.last_model
        if getattr(res, "deferred", False):
            self.rounds -= 1
            self.infra = True
            return False
        if res.stopped:
            self.stopped = True
            if res.rc == SHUTDOWN.STOPPED_RC:
                # 会话**一次都没起**，这一轮没花钱，不该留在账上。
                # 被打断的那轮不退：它真的跑了一段、真的烧了 token。
                self.rounds -= 1
            return False
        if res.blocked:
            log(f"  ⊘ {self.ws.id} 执行者报告 BLOCKED：{res.reason[:160]}")
            return False
        if WS.is_upstream_failure(res.rc, res.out):
            self.infra = True
            return False
        # 返工后立刻重跑验证：不过就再走一轮，不浪费审查
        ok, detail = WS.verify(self.ws.to_dict(), self.worktree,
                               timeout=WS.topic_verify_timeout(
                                   self.store, self.topic))
        self.verify_ok, self.verify_detail = ok, detail
        if not ok:
            log(f"  ✗ {self.ws.id} 返工后验证仍不过：{detail[:160]}")
        return True

    def accept(self) -> None:
        if not self.verify_ok:
            raise RuntimeError("验收命令未通过，不能以模型意见覆盖确定性失败")
        self.accepted = True

    @property
    def producer_model(self) -> str:
        """这份产物的**实际**生产者模型（审查者靠它排除同家族）。

        取 `last_model` 而不是第一个：返工可能换了模型（交接后新会话换人），
        审查要排除的是"最后写下这些内容的那一家人"。
        """
        return self.last_model

    # ── 内部 ──────────────────────────────────────────────
    def _task(self, feedback: str = ""):
        from agent_stack.agents.base import AgentTask
        material_parts = [_plan_commitments(self.ws)]
        try:
            from agent_stack.flow import features as FEATURES
            material_parts.append(
                FEATURES.executor_section(self.store, self.topic, self.ws.id))
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到不拦开工：任务书本身仍自足）
            (self.log or (lambda m: None))(
                f"  ! 功能账本读取失败（开工）：{type(exc).__name__}")
        return AgentTask(
            goal=self.ws.goal, cwd=self.worktree,
            write_set=self.ws.write_set, read_set=self.ws.read_set,
            verify_commands=self.ws.verify_commands,
            material="\n\n".join(x for x in material_parts if x),
            feedback=feedback,
            difficulty=self.ws.difficulty,
            timeout=impl_budget(), time_budget=impl_budget(),
            session=(self.topic, f"{self.ws.agent}:{self.ws.id}"),
            task_id=f"{self.topic}-{self.ws.id}",
            topic=self.topic, workstream=self.ws.id,
        )


# ── 跑一个工作流 ────────────────────────────────────────────
def _claim_external_approval(topic: str, ws: Workstream, store: TopicStore,
                             log):
    """外部联系审批闸：未批/被拒/被他人认领时返回早退结果。"""
    if str(ws.approval or "") != "external_contact":
        return ws, {}, "", None
    from agent_stack.store.outbox import Outbox
    box = Outbox(store)
    approval_item = box.approved_for(topic, ws.id, action=outreach_action(ws))
    if not approval_item:
        rejected = box.rejected_for(topic, ws.id, action=outreach_action(ws))
        state = (WorkstreamState.CANCELLED.value if rejected
                 else WorkstreamState.AWAITING_APPROVAL.value)
        note = ("用户拒绝了外部联系审批，不发送" if rejected
                else "等待用户审批外部联系，未起会话")
        store.update_workstream(topic, ws.id, state=state, evidence=note)
        log(f"  {'⊘' if rejected else '⏸'} {ws.id} {note}")
        return ws, {}, "", WorkstreamResult(
            id=ws.id, part=ws.part, agent=ws.agent, state=state,
            rounds=0, note=note, files=list(ws.write_set))
    try:
        claimed = box.claim_execution(
            topic, str(approval_item.get("id") or ""),
            owner=f"workstream:{ws.id}")
    except ValueError as exc:
        note = f"外部联系审批已被另一执行者认领，未起会话：{exc}"
        store.update_workstream(
            topic, ws.id, state=WorkstreamState.AWAITING_APPROVAL.value,
            evidence=note)
        log(f"  ⏸ {ws.id} {note}")
        return ws, {}, "", WorkstreamResult(
            id=ws.id, part=ws.part, agent=ws.agent,
            state=WorkstreamState.AWAITING_APPROVAL.value,
            rounds=0, note=note, files=list(ws.write_set))
    claim_token = str(
        (claimed.get("execution_lease") or {}).get("token") or "")
    cmd = _outreach_verify_cmd(ws.outreach)
    if cmd not in (ws.verify_commands or []):
        ws = replace(ws, verify_commands=[*list(ws.verify_commands), cmd])
        store.update_workstream(topic, ws.id,
                                verify_commands=list(ws.verify_commands))
    log(f"  ✓ {ws.id} 已获外部联系审批 id={approval_item.get('id')}")
    return ws, approval_item, claim_token, None


def _prepare_worktree(topic: str, ws: Workstream, workspace: Path,
                      store: TopicStore, t0: float, log):
    """建工作树；基建失败返回早退结果（PENDING+infra）。"""
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        WS.ensure_git(workspace)
        return WS.make_worktree(workspace, topic, ws.id), None
    except Exception as exc:  # noqa: BLE001
        log(f"  ✗ {ws.id} 建 worktree 失败（基建）：{exc}")
        store.update_workstream(topic, ws.id, state=WorkstreamState.PENDING.value)
        return None, _res(ws, WorkstreamState.PENDING.value, t0,
                          note=f"建 worktree 失败（基建）：{exc}", infra=True)


def _initial_feedback(ws: Workstream, unit: WorkUnit, seed_feedback: str,
                      approval_item: dict, log) -> tuple[str, str]:
    """组装重跑/人工/驳回/审批意见，并选出种子重跑要换的模型。"""
    seed = _rework_reason(ws.evidence)
    if seed_feedback:
        seed = (seed + "\n\n" if seed else "") + seed_feedback
        log(f"  ↻ {ws.id} 带人工意见重跑：{seed_feedback[:120]}")
    if seed:
        log(f"  ↻ {ws.id} 带打回意见重跑：{seed[:120]}")
    prev = [str(d).strip() for d in (ws.last_defects or []) if str(d).strip()]
    if prev:
        seed = (seed + "\n\n" if seed else "") + \
            "上一轮这一部分被检查者驳回，缺陷如下（别再犯同样的）：\n" + \
            "\n".join(f"- {d}" for d in prev[:6])
        log(f"  ↻ {ws.id} 带上一轮驳回意见重跑（{len(prev[:6])} 条）")
    if seed:
        unit.feedback = seed
    if approval_item:
        action = approval_item.get("action") or {}
        unit.feedback = (
            (unit.feedback + "\n\n") if unit.feedback else ""
        ) + (
            "# 已获用户审批（external_contact）\n"
            f"approval_id={approval_item.get('id')}\n"
            "只能按下面的审批动作发送，不得自行扩大收件人或改写正文：\n"
            + json.dumps(action, ensure_ascii=False, indent=1)[:4000]
            + "\n\n每发一条，必须追加一行到 outreach/evidence.jsonl："
            '{"recipient":"...","channel":"...","sent_at":"...",'
            '"status":"sent|pending|replied","message_id":"...",'
            f'"approval_id":"{approval_item.get("id")}",'
            '"reply_evidence":"..."}。'
            "未收到回复写 pending，**不得写 replied**；不得编造回复或截图。"
            "写完后运行控制面验收命令。"
        )
    retry_model = ""
    if ws.model and seed:
        from agent_stack.gateways.model import policy
        from agent_stack.agents.session import ROLE_KIND
        from agent_stack.ops.checker import model_family
        candidates = policy.available(
            exclude_family=model_family(ws.model), provider="gateway",
            kind=ROLE_KIND.get(str(ws.agent or ""), ""))
        if candidates:
            retry_model = str(candidates[0].get("model") or "")
    return retry_model, seed


def _verify_and_probe(topic: str, ws: Workstream, unit: WorkUnit, wt,
                      store: TopicStore, log):
    """初始验证 + 变异验收；返回 (ok, detail)。"""
    ok, detail = WS.verify(ws.to_dict(), wt,
                           timeout=WS.topic_verify_timeout(store, topic))
    unit.verify_ok, unit.verify_detail = ok, detail
    log(f"  {'✓' if ok else '✗'} {ws.id} 验证：{detail[:200]}")
    if ok:
        weak, fwhy = _falsify_probe(
            ws.to_dict(), wt,
            timeout=WS.topic_verify_timeout(store, topic))
        if weak:
            unit.verify_weak = fwhy
            store.append_event(topic, {"event": "verify.weak", "id": ws.id,
                                       "why": fwhy[:200]})
            log(f"  ⚠ {ws.id} weak_verify：{fwhy[:160]}")
    return ok, detail

def _handle_noop_round(topic: str, ws: Workstream, unit: WorkUnit, r,
                       detail: str, noop: int, switch_model: str,
                       store: TopicStore, t0: float, log):
    """返工空转止损：更新连续空转计数/换家族模型，必要时返回早退结果。"""
    _noop = (float(getattr(r, "elapsed", 0) or 0) < 25
             and len((r.out or "").strip()) < 600)
    try:
        if not WS.changed_files(unit.worktree):
            _noop = True
    except Exception:  # noqa: BLE001  # noqa: swallow（变更读不出=按旧判据）
        pass
    if not _noop:
        return 0, switch_model, None
    noop += 1
    if noop == 1:
        try:
            from agent_stack.gateways.model import policy as _PNOOP
            _PNOOP.fail(unit.last_model or "", "gateway",
                        reason="noop 空转止损 cool=600")
        except Exception:  # noqa: BLE001  # noqa: swallow（供给状态写不进=退回待办照旧）
            pass
        _alts = None
        try:
            from agent_stack.gateways.model import policy
            from agent_stack.agents.session import ROLE_KIND
            from agent_stack.ops.checker import model_family
            _c = policy.available(
                exclude_family=model_family(unit.last_model or ""),
                provider="gateway",
                kind=ROLE_KIND.get(str(ws.agent or ""), ""))
            _alts = [str(x.get("model") or "") for x in (_c or [])
                     if x.get("model")]
        except Exception:  # noqa: BLE001  # noqa: swallow（选不出备选就原模型再试）
            _alts = None
        switch_model = _alts[0] if _alts else ""
        if _alts is not None and not _alts:
            log(f"  ⊘ {ws.id} 返工轮空转"
                f"（{float(getattr(r, 'elapsed', 0) or 0):.0f}s/"
                f"{len((r.out or '').strip())}字）且无备选家族，"
                "立即止损退回待办")
            store.update_workstream(
                topic, ws.id, state=WorkstreamState.PENDING.value,
                evidence=f"返工空转且无备选家族（快速止损）：{detail[:200]}")
            return noop, switch_model, _res(
                ws, WorkstreamState.PENDING.value, t0,
                note="返工空转且无备选家族（快速止损）", unit=unit, infra=True)
        log(f"  ↻ {ws.id} 返工轮空转"
            f"（{float(getattr(r, 'elapsed', 0) or 0):.0f}s/"
            f"{len((r.out or '').strip())}字），下一轮换 "
            f"{switch_model or '（无备选，原模型）'}")
    elif noop >= 2:
        log(f"  ⊘ {ws.id} 连续 {noop} 轮返工空转，快速止损判 stalled")
        store.update_workstream(
            topic, ws.id, state=WorkstreamState.STALLED.value,
            evidence=f"连续 {noop} 轮返工空转（快速止损）：{detail[:240]}")
        return noop, switch_model, _res(
            ws, WorkstreamState.STALLED.value, t0,
            note=f"连续 {noop} 轮返工空转（快速止损）：{detail[:160]}",
            unit=unit)
    return noop, switch_model, None


def _run_initial_guard(topic: str, ws: Workstream, store: TopicStore,
                       unit: WorkUnit, res, t0: float, log):
    """首轮执行结果的状态闸；需早退时返回结果，否则 None。"""
    if getattr(res, "deferred", False):
        unit.rounds = 0
        log(f"  ⏸ {ws.id} API/资源饱和，本轮不计失败：{res.reason[:160]}")
        store.update_workstream(topic, ws.id, state=WorkstreamState.PENDING.value)
        return _res(ws, WorkstreamState.PENDING.value, t0,
                    note=f"API/资源饱和，暂缓执行：{res.reason[:160]}",
                    unit=unit, infra=True)
    if res.stopped:
        if res.rc == SHUTDOWN.STOPPED_RC:
            unit.rounds = 0
        log(f"  ⇢ {ws.id} 停止中：这一轮不算产物好坏")
        store.update_workstream(topic, ws.id, state=WorkstreamState.PENDING.value)
        return _res(ws, WorkstreamState.PENDING.value, t0,
                    note="停止中：这一轮未起会话或会话被打断",
                    unit=unit, stopped=True)
    if res.blocked:
        log(f"  ⊘ {ws.id} 执行者报告 BLOCKED：{res.reason[:160]}")
        store.update_workstream(topic, ws.id, state=WorkstreamState.BLOCKED.value,
                                evidence=res.reason[:300])
        return _res(ws, WorkstreamState.BLOCKED.value, t0,
                    note=f"BLOCKED：{res.reason[:200]}", unit=unit)
    if WS.is_upstream_failure(res.rc, res.out):
        ex = _upstream_excerpt(res.out)
        log(f"  ! {ws.id} 上游不可用，本轮不计失败：{ex}")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.PENDING.value)
        return _res(ws, WorkstreamState.PENDING.value, t0,
                    note=f"执行者这次没跑成（上游不可用）：{ex[:120]}", unit=unit,
                    infra=True)
    return None


def _rework_act_guard(topic: str, ws: Workstream, store: TopicStore,
                      unit: WorkUnit, r, guard: int, t0: float, log):
    """返工轮的结果状态闸；需早退时返回结果，否则 None。"""
    if getattr(r, "deferred", False):
        unit.rounds -= 1
        log(f"  ⏸ {ws.id} 返工暂缓，本轮不计失败：{r.reason[:160]}")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.PENDING.value)
        return _res(ws, WorkstreamState.PENDING.value, t0,
                    note=f"API/资源饱和，暂缓返工：{r.reason[:160]}",
                    unit=unit, infra=True)
    if r.stopped:
        if r.rc == SHUTDOWN.STOPPED_RC:
            unit.rounds -= 1
        log(f"  ⇢ {ws.id} 停止中：返工不再起会话")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.PENDING.value)
        return _res(ws, WorkstreamState.PENDING.value, t0,
                    note=f"停止中：验证返工第 {guard} 次未起会话",
                    unit=unit, stopped=True)
    if r.blocked:
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.BLOCKED.value)
        return _res(ws, WorkstreamState.BLOCKED.value, t0,
                    note=f"验证不过且执行者 BLOCKED：{r.reason[:160]}",
                    unit=unit)
    if WS.is_upstream_failure(r.rc, r.out):
        ex = _upstream_excerpt(r.out)
        log(f"  ! {ws.id} 返工途中上游不可用，不再重验：{ex}")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.PENDING.value)
        return _res(ws, WorkstreamState.PENDING.value, t0,
                    note=f"返工第 {guard} 次没跑成（上游不可用）：{ex[:120]}",
                    unit=unit, infra=True)
    return None


def _reverify_rework(topic: str, ws: Workstream, store: TopicStore,
                     unit: WorkUnit, wt: Path, detail: str, t0: float, log):
    """返工后重跑验证；环境不可执行时返回早退结果 (ok, detail, early)。"""
    ok, detail = WS.verify(ws.to_dict(), wt,
                           timeout=WS.topic_verify_timeout(store, topic))
    if "||VERIFY_ENV" in detail:
        ex = detail.split("||VERIFY_ENV")[0]
        log(f"  ! {ws.id} 验证命令不可执行（环境问题），不记产物：{ex[:120]}")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.PENDING.value)
        return (False, detail,
                _res(ws, WorkstreamState.PENDING.value, t0,
                     note=f"verify 命令不可执行（环境）：{ex[:120]}",
                     unit=unit, infra=True))
    unit.verify_ok, unit.verify_detail = ok, detail
    log(f"  {'✓' if ok else '✗'} {ws.id} 重验：{detail[:160]}")
    return ok, detail, None


def _review_workstream(topic: str, ws: Workstream, store: TopicStore,
                       unit: WorkUnit, checker, max_review_rounds: int,
                       t0: float, log):
    """执行审查循环；通过返回 None，否则返回早退结果。"""
    store.update_workstream(topic, ws.id,
                            state=WorkstreamState.REVIEWING.value)
    loop = review_loop(unit, checker, max_rounds=max_review_rounds, log=log)
    record(store, topic, unit.gate, loop, target=ws.id)
    log(f"  · {ws.id} 审查：{loop.explain()}")

    if not loop.passed:
        if loop.stopped:
            store.update_workstream(topic, ws.id,
                                    state=WorkstreamState.PENDING.value)
            return _res(ws, WorkstreamState.PENDING.value, t0,
                        note="停止中：审查未跑完", unit=unit, stopped=True)
        if loop.infra:
            store.update_workstream(topic, ws.id,
                                    state=WorkstreamState.PENDING.value)
            return _res(ws, WorkstreamState.PENDING.value, t0,
                        note="审查这次没跑成（上游不可用）", unit=unit,
                        infra=True)
        state = (WorkstreamState.BLOCKED.value if loop.outcome == "blocked"
                 else WorkstreamState.STALLED.value
                 if loop.outcome == "stalled"
                 else WorkstreamState.BLOCKED.value)
        store.update_workstream(topic, ws.id, state=state,
                                last_defects=[d.render() for d in loop.verdict.issues][:6])
        return _res(ws, state, t0, note=loop.explain(), unit=unit)
    return None


def _commit_and_merge(topic: str, ws: Workstream, store: TopicStore,
                      unit: WorkUnit, wt: Path, workspace: Path,
                      t0: float, log):
    """提交并合并 worktree；失败返回早退结果，成功返回 None。"""
    task = ws.to_dict()
    cok, cwhy = WS.commit_worktree(wt, task)
    if not cok:
        log(f"  ✗ {ws.id} 提交失败：{cwhy}")
        store.update_workstream(topic, ws.id, state=WorkstreamState.BLOCKED.value,
                                evidence=cwhy[:300])
        return _res(ws, WorkstreamState.BLOCKED.value, t0,
                    note=f"提交失败：{cwhy}", unit=unit)
    unit.committed = True
    mok, mwhy = WS.merge(topic, task, workspace)
    if not mok:
        log(f"  ✗ {ws.id} 合并失败：{mwhy}")
        store.update_workstream(topic, ws.id, state=WorkstreamState.BLOCKED.value,
                                evidence=mwhy[:300])
        return _res(ws, WorkstreamState.BLOCKED.value, t0,
                    note=f"合并失败：{mwhy}", unit=unit)
    return None


def _mark_approval_outbox(topic: str, store: TopicStore, approval_item,
                          approval_claim_token, log) -> None:
    if not approval_item:
        return
    try:
        from agent_stack.store.outbox import Outbox
        Outbox(store).mark_executed(
            topic, str(approval_item.get("id") or ""),
            evidence="workstream succeeded; outreach/evidence.jsonl verified",
            claim_token=approval_claim_token)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow
        log(f"  ! 审批包执行标记失败（不影响交付）：{type(exc).__name__}")


def _finish_workstream(topic: str, ws: Workstream, store: TopicStore,
                       unit: WorkUnit, wt: Path, t0: float,
                       approval_item, approval_claim_token,
                       log) -> WorkstreamResult:
    store.update_workstream(topic, ws.id, state=WorkstreamState.SUCCEEDED.value,
                            rounds=sum(int(v) for v in (unit.rounds or {}).values()), evidence="验证+审查通过",
                            worktree=str(wt), model=unit.last_model)
    _mark_approval_outbox(topic, store, approval_item,
                          approval_claim_token, log)
    store.append_event(topic, {"event": "workstream.succeeded", "id": ws.id,
                               "rounds": unit.rounds})
    log(f"  ✓ {ws.id} 完成（{unit.rounds} 轮，{round(time.time() - t0, 1)}s）")
    return _res(ws, WorkstreamState.SUCCEEDED.value, t0,
                note="验证+审查通过", unit=unit)


def run(*, topic: str, ws: Workstream, store: TopicStore,
        checker=None, ws_root: Path | None = None,
        max_review_rounds: int = 3, log=None,
        seed_feedback: str = "") -> WorkstreamResult:
    """跑一个工作流：开工 → 验证 → 审查 → 提交 → 合并。

    `seed_feedback`：人工介入的原话（或任何"开跑前就该看到"的意见）。
    它和汇总打回意见合并成同一个 `seed`——执行者只需要一个"为什么重跑"，
    分两个字段会让其中一段在某条路径上被漏掉。
    """
    from agent_stack.agents.checker import Checker

    log = log or (lambda m: None)
    t0 = time.time()
    store = store or TopicStore()
    checker = checker or Checker(gate=ReviewGate.EXECUTE.value, log=log)
    workspace = Path(ws_root or _topic_workspace(topic))

    ws, approval_item, approval_claim_token, early = _claim_external_approval(
        topic, ws, store, log)
    if early is not None:
        return early
    store.update_workstream(topic, ws.id, state=WorkstreamState.RUNNING.value)

    wt, early = _prepare_worktree(topic, ws, workspace, store, t0, log)
    if early is not None:
        return early
    try:
        agent = agent_for(ws.agent)
    except UnknownRole as exc:
        log(f"  ✗ {ws.id} 无法开工：{exc}")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.BLOCKED.value)
        return _res(ws, WorkstreamState.BLOCKED.value, t0, note=str(exc))

    unit = WorkUnit(ws=ws, agent=agent, store=store,
                    worktree=wt, topic=topic, log=log)
    retry_model, task_feedback = _initial_feedback(
        ws, unit, seed_feedback, approval_item, log)
    res = unit.agent.act(unit._task(feedback=task_feedback), store=store,
                         log=log, model=retry_model,
                         fresh_reason="这一部分重建了 worktree，开新一轮")
    unit.last_model = res.model or ""
    unit.rounds = 1

    early = _run_initial_guard(topic, ws, store, unit, res, t0, log)
    if early is not None:
        return early

    ok, detail = _verify_and_probe(topic, ws, unit, wt, store, log)
    guard = 0
    noop = 0
    switch_model = ""
    while not ok and guard < 3:
        guard += 1
        fb = f"验证命令没有通过，必须让它通过：\n{detail}"
        unit.feedback = fb
        r = unit.agent.act(unit._task(feedback=fb), store=store, log=log,
                           model=switch_model)
        unit.rounds += 1
        unit.last_model = r.model or unit.last_model
        early = _rework_act_guard(topic, ws, store, unit, r, guard, t0, log)
        if early is not None:
            return early
        noop, switch_model, early = _handle_noop_round(
            topic, ws, unit, r, detail, noop, switch_model, store, t0, log)
        if early is not None:
            return early
        ok, detail, early = _reverify_rework(
            topic, ws, store, unit, wt, detail, t0, log)
        if early is not None:
            return early
    if not ok:
        log(f"  ⊘ {ws.id} 验证连续 {guard} 轮不过，判 stalled")
        store.update_workstream(topic, ws.id,
                                state=WorkstreamState.STALLED.value,
                                evidence=detail[:300])
        return _res(ws, WorkstreamState.STALLED.value, t0,
                    note=f"验证连续 {guard} 轮不过：{detail[:160]}", unit=unit)

    if str(getattr(ws, "flow", "") or "") == "direct":
        store.update_workstream(
            topic, ws.id, state=WorkstreamState.SUCCEEDED.value,
            rounds=sum(int(v) for v in (unit.rounds or {}).values()), evidence=f"直传流转：验证通过（{detail[:160]}）",
            worktree=str(wt), model=unit.last_model)
        store.append_event(topic, {"event": "execute.flow_direct",
                                   "id": ws.id, "verify": detail[:160]})
        log(f"  ⇢ {ws.id} 直传流转：验证通过即交接（审查合并到下游/终审）")
        return _res(ws, WorkstreamState.SUCCEEDED.value, t0,
                    note=f"直传流转：{detail[:120]}", unit=unit)

    early = _review_workstream(topic, ws, store, unit, checker,
                               max_review_rounds, t0, log)
    if early is not None:
        return early
    early = _commit_and_merge(topic, ws, store, unit, wt, workspace, t0, log)
    if early is not None:
        return early
    return _finish_workstream(topic, ws, store, unit, wt, t0,
                              approval_item, approval_claim_token, log)


def _res(ws: Workstream, state: str, t0: float, *, note: str,
         unit: WorkUnit | None = None,
         infra: bool = False,
         stopped: bool = False) -> WorkstreamResult:
    """装配一份工作流结论。

    `unit` 带着"跑了几个真轮次、由哪个模型产出"这两件事。不带它时只能写
    `rounds=0, model=""`——而这两格是要进汇总材料与终审留痕的，写 0 就是
    谎报"一遍就过"，写空就等于告诉终审"生产者是谁我不知道"。
    """
    return WorkstreamResult(id=ws.id, part=ws.part, agent=ws.agent,
                            state=state, rounds=(unit.rounds if unit else 0),
                            duration=round(time.time() - t0, 1), note=note,
                            files=list(ws.write_set),
                            model=(unit.last_model if unit else ""),
                            infra=infra, stopped=stopped)


__all__ = ["WorkUnit", "run"]
