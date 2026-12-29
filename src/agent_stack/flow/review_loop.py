"""通用审查循环 —— **全系统只有这一个循环实现**。

用户要的循环有五处：探索↔检查、规划↔检查、工作流↔检查、汇总↔检查、
终审↔汇总。它们在结构上是同一件事：

    生产一份材料 → 交给检查者判 → 不过就带着意见改 → 再判

差别只在**材料从哪来**和**意见怎么用**。这两件事由 `Reviewable` 的两个
方法表达。写成五份之后，加一条通用规则（比如"连续两轮同一缺陷就停下"）
要改五处，必然有一处漏掉——而漏掉的那处不会让任何测试变红。

六种结局，穷举，没有"其他"
------------------------
    PASS       通过，已执行 `accept()`
    BLOCKED    生产者改不动了（`revise()` 返回 False）
    EXHAUSTED  轮次用尽仍未通过
    INFRA      审查或返工没跑成（上游 429/超时/非 JSON），**不是产物的错**
    STALLED    缺陷重复/振荡/连续大部重叠，独立仲裁未放行或不可用
    STOPPED    进程被要求停止：这一轮的审查与返工都不再发生，**也不算上游故障**

INFRA 与 BLOCKED 必须分开：把 502 当成 reject 会让生产者被要求返工一个
本来正确的产物，白烧两轮 token（实测 2026-10-30 23:25 发生过）。
STALLED 与 EXHAUSTED 也必须分开：前者是"再说一遍也没用"，该交给人；
后者是"还没改完但预算没了"，该加预算重试。
STOPPED 与 INFRA 也必须分开：一次计划内的重启会连着打断好几轮审查，
如果都记成"上游不可用"，`_infra_gate` 就会把重启说成故障并转人工。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from agent_stack.contracts import LoopOutcome, Verdict, VerdictKind
from agent_stack.runtime import shutdown as SHUTDOWN


@runtime_checkable
class Reviewable(Protocol):
    """能被审查的东西。

    实现这五个成员就够了——不需要继承任何基类。用 Protocol 而不是 ABC，
    是因为实现方可能已经继承了别的东西（`Workstream`、`Plan` 各有所属）。
    """

    gate: str
    producer_model: str
    """写出**当前这份材料**的模型（会话实际回报的那个，不是配置里想用的）。

    为什么它是协议成员而不是可选参数：检查者的独立性完全建立在"排除生产者
    家族"上，而这个排除只有 `choose_auditor(producer_model=…)` 能做到。
    留空 = 生产者未知 = 候选没被排除，同一家模型给自己打分，而裁决上写着
    `cross_family=False`——那一刻审查还在"跑"，但它已经不是盲审了。
    所以每个 Reviewable 都必须能回答"这是谁写的"，`review_loop` 直接读它，
    缺失就抛 AttributeError 让人看见，而不是 `getattr(…, "")` 把降级咽下去。
    """

    infra: bool
    """`revise()` 期间**那次调用没跑成**（上游挂了/超时/空手而归）。

    有了它，"返工时模型没答话"不会被说成"生产者改不动了"（BLOCKED）。
    和 `producer_model` 同理：直接读，缺了就让 AttributeError 冒出来——
    静默 `getattr(…, False)` 会把这一格账记回产物头上。
    """

    def material(self) -> str:
        """检查者看到什么。**必须自足**：检查者没有工具，材料里没写的事
        它就当不存在。把"上下文在别处"当成理由，等于让检查者瞎判。"""
        ...

    def revise(self, v: Verdict) -> bool:
        """吃下意见并修改。返回"还能不能改"。

        返回 False 的两种正当理由：改不动（缺权限/缺信息）、或意见本身
        不可执行（全部是 vague defect）。两种都该停下来交给人。
        """
        ...

    def accept(self) -> None:
        """通过后的落盘动作。抛异常 = 落地失败，由调用方处理。"""
        ...


@dataclass
class LoopResult:
    outcome: str = LoopOutcome.INFRA.value
    verdict: Verdict = field(default_factory=Verdict)
    rounds: int = 0
    history: list[list[str]] = field(default_factory=list)
    arbitration: dict = field(default_factory=dict)
    #: checker 面板汇总留痕（分歧率/每位原判）；面板未开启时为空 dict。
    panel: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.outcome == LoopOutcome.PASS.value

    @property
    def infra(self) -> bool:
        return self.outcome == LoopOutcome.INFRA.value

    @property
    def stopped(self) -> bool:
        """**是我们自己要收工**：这一轮既不是产物的错，也不是上游的错。"""
        return self.outcome == LoopOutcome.STOPPED.value

    @property
    def retryable(self) -> bool:
        """值得原样重试（不是产物的错，也不是改不动）。"""
        return self.outcome in (LoopOutcome.INFRA.value,
                                LoopOutcome.EXHAUSTED.value,
                                LoopOutcome.STOPPED.value)

    def explain(self) -> str:
        v = self.verdict
        head = {
            LoopOutcome.PASS.value: "通过",
            LoopOutcome.BLOCKED.value: "生产者改不动了",
            LoopOutcome.EXHAUSTED.value: f"{self.rounds} 轮仍未通过",
            LoopOutcome.INFRA.value: "审查未跑成（上游不可用）",
            LoopOutcome.STALLED.value: "缺陷停滞，独立仲裁未放行（转人工）",
            LoopOutcome.STOPPED.value: "进程被要求停止（这一轮没审）",
        }.get(self.outcome, self.outcome)
        extra = ""
        if v.verdict and not v.passed:
            extra = f"｜判定 {v.verdict}"
            if v.reasons:
                extra += f"：{str(v.reasons[0])[:120]}"
        return f"{head}{extra}"


def _keys(v: Verdict, cwd=None) -> list[str]:
    from agent_stack.agents.checker import defect_keys
    return defect_keys(v, cwd=cwd)


def _stagnation(history: list[list[str]]) -> str:
    if not history or not history[-1]:
        return ""
    if len(history) >= 2 and history[-1] == history[-2]:
        return "repeat"
    if len(history) >= 3 and history[-1] == history[-3]:
        return "oscillation"
    if len(history) >= 3:
        recent = [set(keys) for keys in history[-3:]]
        # 连续三轮至少 70% 的同一批问题持续存在；修掉大部后剩少量不算停滞。
        common = set.intersection(*recent)
        if len(common) / max(1, max(map(len, recent))) >= 0.7:
            return "persistent"
    return ""


def _review_metrics(history: list[list[str]]) -> dict:
    """从历轮 defect key 算收敛指标。

    `fixed` 可能来自真修复，也可能来自 reviewer 换说法——它只是信号；
    真正要盯的是 `new` 是否在后续轮持续大于 0（review target drift：
    旧问题修完后 reviewer 不断制造新问题，轮次越多越不收敛）。
    """
    rows: list[dict] = []
    for i, keys in enumerate(history, 1):
        cur = set(keys)
        prev = set(history[i - 2]) if i >= 2 else set()
        rows.append({"round": i, "defects": len(cur),
                     "fixed": len(prev - cur),
                     "persistent": len(prev & cur),
                     "new": len(cur - prev)})
    return {"rounds": rows}


def record(store, topic: str, gate: str, res: LoopResult,
           target: str = "") -> None:
    """把一次审查循环的**结局**写进 topic 账本。通过与否都写。

    为什么这条必须存在：`topics/wp7e-ops-kit` 跑了 3 轮规划、被确定性闸拦过、
    被检查者打回过，但它的 `events.jsonl` 根本不存在——事后只翻账本，
    "这个 topic 从没被审过"和"审了三次都没过"长得一模一样。而
    `flow.autonomy` 挑下一个探索方向时读的正是这一页：账本里没有，
    它就会反复回到同一条旧失败上。

    事件名用 `{gate}.review`（`plan` / `discovery` / `execute` / `assembly`），
    和 `_infra_gate` 写的 `{where}.infra` 同一套 ASCII 键——中文键没法用
    `grep` 与面板查询命中，而这套账的目的就是把"审了几轮、各判了什么"
    变成可查询的数据。`target` 是工作流 id：一个 topic 里并排跑着五个部分，
    不带 id 的 `execute.review` 分不清是谁被打了回。
    """
    if store is None or not topic:
        return
    v = res.verdict
    ev = {
        "event": f"{gate}.review",
        "outcome": res.outcome,
        "rounds": res.rounds,
        "verdict": v.verdict,
        "defects": [str(x)[:160] for x in (v.defects or [])[:3]],
        "issues": [str(x.render())[:200] for x in v.actionable[:3]],
        "keys": res.history[-1] if res.history else [],
    }
    if res.arbitration:
        ev["history"] = res.history
        ev["arbitration"] = res.arbitration
    _panel = res.panel or (v.effort or {}).get("panel")
    if _panel:
        # 分歧率与每位原判进账本：checker 独立性校准的数据源。
        ev["panel"] = _panel
    if target:
        ev["target"] = target
    _m = _review_metrics(res.history)
    if _m.get("rounds"):
        ev["metrics"] = _m
    store.append_event(topic, ev)


def _out(outcome: str, verdict: Verdict, rounds: int,
         history: list[list[str]], *, panel=None, arbitration=None) -> LoopResult:
    return LoopResult(outcome=outcome, verdict=verdict, rounds=rounds,
                      history=history, panel=panel or {},
                      arbitration=arbitration or {})


def _arbitration_trace(candidate, safe: bool, stalled: str, r: int,
                      v: Verdict, af, pf) -> tuple[dict, bool]:
    """组装仲裁轨迹；真 Checker failclosed 保留原裁决时改写 safe 并并入 stamp。"""
    trace = {
        "outcome": "infra" if candidate.infra else
        "pass" if safe and candidate.passed else
        "reject" if safe else "invalid_auditor_or_downgrade",
        "auditor": candidate.auditor_model,
        "cross_family": bool(af and pf and af != pf),
        "independent": safe, "trigger": stalled,
        "round": r, "original": v.to_dict(),
        "verdict": candidate.to_dict()}
    # 真 Checker failclosed 保留原裁决时，仍记录实际失败仲裁者。
    stamp = candidate.effort.get("arbitration")
    if stamp and stamp.get("outcome") != "independent":
        trace.update(stamp)
        safe = False
    return trace, safe


def _stall_arbitration(unit: Reviewable, checker, v: Verdict, material: str,
                       history: list[list[str]], stalled: str, r: int,
                       res: LoopResult, cwd):
    """停滞时的独立仲裁。

    返回 ``(accepted, verdict, trace, stopped)``：
    - ``accepted`` 非 None 表示仲裁通过、可直接 PASS；
    - ``stopped`` 非 None 表示收到 shutdown，调用方直接返回该结果；
    - 其余情况保留原裁决并把仲裁轨迹放进 trace，由调用方落 STALLED。
    """
    from agent_stack.agents.checker import arbitration_safe, enforce_verdict
    arb = getattr(checker, "arbitrate", None)
    trace: dict = {}
    if not callable(arb):
        return None, v, trace, None
    if SHUTDOWN.requested():
        return None, v, trace, _out(
            LoopOutcome.STOPPED.value, v, res.rounds, history,
            panel=res.panel)
    accepted_candidate = None
    try:
        candidate = enforce_verdict(arb(
            material, v, producer_model=unit.producer_model,
            gate=unit.gate, round_no=r, history=[list(k) for k in history]))
        safe = arbitration_safe(v, candidate, unit.producer_model, cwd=cwd)
        from agent_stack.ops import checker as GATE
        af, pf = (GATE.model_family(m) for m in
                  (candidate.auditor_model, unit.producer_model))
        trace, safe = _arbitration_trace(
            candidate, safe, stalled, r, v, af, pf)
        if SHUTDOWN.requested():
            trace["outcome"] = "stopped"
            return None, v, trace, _out(
                LoopOutcome.STOPPED.value, v, res.rounds, history,
                arbitration=trace, panel=res.panel)
        if safe and candidate.passed:
            accepted_candidate = candidate
        elif safe and not candidate.infra:
            v = candidate
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（仲裁故障保留原裁决）
        trace = {"outcome": "infra", "auditor": "", "cross_family": False,
                 "trigger": stalled, "round": r,
                 "reason": f"{type(exc).__name__}: {exc}",
                 "original": v.to_dict()}
    if SHUTDOWN.requested():
        trace["outcome"] = "stopped"
        return None, v, trace, _out(
            LoopOutcome.STOPPED.value, v, res.rounds, history,
            arbitration=trace, panel=res.panel)
    return accepted_candidate, v, trace, None


def _stall_result(unit: Reviewable, checker, v: Verdict, material: str,
                  keys: list[str], history: list[list[str]], stalled: str,
                  r: int, res: LoopResult, cwd, log) -> LoopResult:
    accepted_candidate, v, trace, stopped = _stall_arbitration(
        unit, checker, v, material, history, stalled, r, res, cwd)
    if stopped is not None:
        return stopped
    if accepted_candidate is not None:
        unit.accept()  # 落盘异常必须向上抛，不能吞成仲裁故障。
        log(f"  ✓ 独立仲裁通过：{accepted_candidate.auditor_model}，cross_family=True")
        return _out(LoopOutcome.PASS.value, accepted_candidate, res.rounds,
                    history, arbitration=trace, panel=res.panel)
    log(f"  ⊘ 第 {r} 轮停滞（{stalled}，{len(keys)} 条）；"
        f"仲裁 outcome={trace.get('outcome', 'unavailable')} "
        f"auditor={trace.get('auditor', '')} "
        f"cross_family={trace.get('cross_family', False)}，保留原裁决交给人")
    return _out(LoopOutcome.STALLED.value, v, res.rounds, history,
                arbitration=trace, panel=res.panel)


def review_loop(unit: Reviewable, checker, *, max_rounds: int = 3,
                log=None, round_no_start: int = 1) -> LoopResult:
    """跑一次审查循环。`checker` 需要有一个 `judge(material, **kw)` 方法。

    `max_rounds` 的语义是**总轮数**，不是返工次数。第一次生产不算一轮审查，
    但这里把"生产 + 审查"算作一轮——因为对调用方来说，它关心的是
    "这件事最多花我几次审查调用"。
    """
    log = log or (lambda m: None)
    history: list[list[str]] = []
    last: Verdict = Verdict()
    res = LoopResult(history=history)
    cwd = getattr(unit, "worktree", None) or getattr(unit, "cwd", None)
    from agent_stack.agents.checker import enforce_verdict
    # checker 面板可选接线（默认关）：开关开时判位换成面板包装器，
    # 循环其余逻辑不变；关时 checker 原样，行为与接线前一致。
    from agent_stack.flow.checker_panel_wiring import maybe_wrap
    checker = maybe_wrap(checker, log=log)

    for r in range(round_no_start, round_no_start + max(1, max_rounds)):
        # **每轮开头先问该不该停**。这一轮要跑一次闸门（最坏 3 个候选模型 ×
        # 150 秒的模型调用）再起一次返工会话。编排层的波/步骤边界看不见环内
        # 的轮次，所以查在这里；`session.run` 里那道闸门是最后一层兜底。
        if SHUTDOWN.requested():
            log(f"  ⇢ 停止中：第 {r} 轮审查不跑，也不再返工"
                f"（{SHUTDOWN.reason()}）")
            return _out(LoopOutcome.STOPPED.value, last,
                        r - round_no_start, history, panel=res.panel)

        material = unit.material()
        if not str(material or "").strip():
            log("  ⊘ 材料为空，检查者无从判断")
            return _out(LoopOutcome.BLOCKED.value,
                        Verdict(verdict=VerdictKind.MANUAL.value,
                                reasons=["材料为空"]),
                        r - round_no_start, history, panel=res.panel)

        # 生产者模型必须**每轮重新读**：`revise()` 可能换了模型（会话降级、
        # 上下文交接后换人）。在循环外读一次，第二轮以后排除的就是上一任家族。
        v = checker.judge(material, gate=unit.gate, round_no=r,
                          producer_model=unit.producer_model)
        v = enforce_verdict(v)
        last = v
        res.verdict, res.rounds = v, r - round_no_start + 1
        res.panel = dict(getattr(checker, "last_panel", None) or {})
        if SHUTDOWN.requested():
            return _out(LoopOutcome.STOPPED.value, v, res.rounds, history,
                        panel=res.panel)

        # ① 上游不可用：不是产物的错，立即返回，不计失败
        if v.infra:
            log(f"  ! 第 {r} 轮审查未跑成："
                f"{str((v.reasons or ['?'])[0])[:140]}")
            return _out(LoopOutcome.INFRA.value, v, res.rounds, history,
                        panel=res.panel)

        # ② 通过
        if v.passed:
            unit.accept()
            log(f"  ✓ 第 {r} 轮审查通过")
            return _out(LoopOutcome.PASS.value, v, res.rounds, history,
                        panel=res.panel)

        # ③ 重复、A-B-A 与连续大部持续重叠：停滞前最多一次独立仲裁。
        keys = _keys(v, cwd)
        history.append(keys)
        stalled = _stagnation(history)
        if stalled:
            return _stall_result(
                unit, checker, v, material, keys, history, stalled, r, res,
                cwd, log)

        # ④ 让生产者改
        log(f"  ↻ 第 {r} 轮未通过（{v.verdict}，"
            f"{len(v.actionable)} 条可执行缺陷 / {len(v.vague)} 条模糊）")
        try:
            can = unit.revise(v)
        except Exception as exc:  # noqa: BLE001
            log(f"  ! 返工失败：{type(exc).__name__}: {exc}")
            return _out(LoopOutcome.BLOCKED.value, v, res.rounds, history,
                        panel=res.panel)
        if not can:
            # **先问是不是我们自己要收工**，再问是上游挂了还是生产者改不动。
            # 顺序错了会把一次正常重启记成"上游不可用"或"这个 agent 不行"。
            if SHUTDOWN.requested():
                log("  ⇢ 停止中：返工没跑成，本产物好坏不作结论")
                return _out(LoopOutcome.STOPPED.value, v, res.rounds, history,
                            panel=res.panel)
            # 生产者自己说"改不动"才是 BLOCKED。还有一类：返工时那次调用
            # 根本没跑成（上游挂了、或空手而归）。判成 BLOCKED 会把产物钉死
            # ——实测 2026-11-04 规划三次全被记成"计划不合格"，而真实原因是
            # 会话 420s 被杀与 rc=2。
            if unit.infra:
                log(f"  ⏸ 第 {r} 轮返工未跑成（上游不可用），本轮不判产物好坏")
                return _out(LoopOutcome.INFRA.value, v, res.rounds, history,
                            panel=res.panel)
            log("  ⊘ 生产者无法继续修改")
            return _out(LoopOutcome.BLOCKED.value, v, res.rounds, history,
                        panel=res.panel)

    log(f"  ⊘ {max_rounds} 轮用尽仍未通过")
    return _out(LoopOutcome.EXHAUSTED.value, last, res.rounds, history,
                panel=res.panel)


__all__ = ["Reviewable", "LoopResult", "review_loop", "record"]
