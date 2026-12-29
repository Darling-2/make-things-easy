"""checker 面板接线 —— 把 checker_panel 拓扑接进 review_loop 判位。

为什么单独一个模块而不是塞进 review_loop：review_loop 是全系统
唯一的审查循环，它的职责是轮次/停滞/结局穷举；"一轮判位派几位
checker、怎么汇总"是判位内部的事。塞进去会让循环同时懂拓扑、
选模排除与预算计数。包装器形态（PanelChecker 包住原 checker，
对外仍是 judge()/arbitrate() 两个方法）让 review_loop 只加一个
最小调用点：开关开时把 checker 换成包装器，其余逻辑逐字节不变。

开关（默认关，关时行为与接线前一致）
----------------------------------
- ``AGENT_STACK_CHECKER_PANEL=off|majority|mixture|debate``
  （未设 = off；写错词日志警告并按 off 处理——笔误不能悄悄把
  单 checker 变成 N 倍调用烧预算，这与 guardrails 接线的
  "笔误不能悄悄关护栏"方向相反，因为这里默认态是关。）
- ``AGENT_STACK_CHECKER_PANEL_N``：面板人数，默认 3，上限 7。
- ``AGENT_STACK_CHECKER_PANEL_MAX_CALLS``：单轮判位调用上限，
  默认 majority/mixture = N、debate = 2N+1（首轮 + 复判 + 裁判）。
  触顶时少派成员/跳过复判并在留痕里标注，不超支。

成员多样性复用现有选模面，不新造：第一位走原 checker.judge
（它内部已排除生产者家族）；后续成员走 ops.checker.judge 并用
``exclude_family_extra`` 逐个排除前面成员的家族——与 arbitrate
保证独立仲裁者是同一机制。候选池不够时后续成员会 infra，
面板按有效票汇总并留痕，不假装凑齐了独立审查。

面板结论是证据不是权威（checker_panel 模块头）：汇总 Verdict
仍回 review_loop 走 enforce_verdict 与确定性验证闸；pass 带硬
缺陷的降级、平票 manual、全 infra 归 infra 都在拓扑层已定。
分歧率与每位原判进 Verdict.effort["panel"]，review_loop.record
再把它写进 topic 账本事件，供 checker 独立性校准。

F1 终审面板（第七批）
--------------------
``AGENT_STACK_F1_PANEL=off|majority|mixture|debate`` 专属开关，
默认关——不继承 review_loop 的开关：终审是交付前最后一道，
多派终审员的成本/延迟要单独决策，笔误口径同上（写错按 off）。
人数/调用上限复用 ``AGENT_STACK_CHECKER_PANEL_N/MAX_CALLS``。
Quad F1 的判位是 dict 形状（ops.checker.judge），
``run_panel_dict`` 做 dict↔Verdict 适配后复用同一 PanelChecker；
面板结论仍回 _check 走低置信降级与确定性交付闸（评分卡在
面板之前已先判，面板 pass 不替代它）。

预算信封记账：_check 派发前已预留第 1 次调用；面板额外成员
先按 topic 预算信封剩余额度算 allowance（``panel_allowance``），
额度不够就少派并留痕 budget_capped，实际额外调用数事后由
调用方 adjust_usage 记入 root usage（calls 维；token 实际未知
沿用既有口径写 0，预留只作并行闸）——面板不再是预算账外调用。
"""
from __future__ import annotations

import os

from agent_stack.contracts import Verdict, VerdictKind
from agent_stack.flow import checker_panel as PANEL

__all__ = ["PanelChecker", "panel_mode", "maybe_wrap",
           "f1_panel_mode", "panel_allowance", "run_panel_dict"]

_MODES = ("majority", "mixture", "debate")
_MAX_N = 7


def panel_mode(log=None) -> str:
    """读开关。返回 off/majority/mixture/debate；写错词按 off。"""
    raw = os.environ.get("AGENT_STACK_CHECKER_PANEL", "").strip().lower()
    if not raw or raw == "off":
        return "off"
    if raw in _MODES:
        return raw
    if log:
        log(f"  ! AGENT_STACK_CHECKER_PANEL 不认识 {raw!r}，"
            f"按 off 处理（可选 off/majority/mixture/debate）")
    return "off"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:  # noqa: swallow（坏值回默认，开关面不因笔误崩流程）
        return default


def maybe_wrap(checker, log=None):
    """开关开且尚未包装时返回 PanelChecker，否则原样返回。"""
    mode = panel_mode(log=log)
    if mode == "off" or isinstance(checker, PanelChecker):
        return checker
    n = max(1, min(_MAX_N, _env_int("AGENT_STACK_CHECKER_PANEL_N", 3)))
    default_cap = 2 * n + 1 if mode == "debate" else n
    cap = max(1, _env_int("AGENT_STACK_CHECKER_PANEL_MAX_CALLS",
                          default_cap))
    if log:
        log(f"  ⇢ checker 面板开启：{mode} × {n}（单轮调用上限 {cap}）")
    return PanelChecker(checker, mode=mode, n=n, max_calls=cap, log=log)


class PanelChecker:
    """包住原 checker 的面板判位。对外形状与 Checker 一致。"""

    def __init__(self, base, *, mode: str, n: int = 3,
                 max_calls: int | None = None, log=None,
                 judge_fn=None):
        if mode not in _MODES:
            raise ValueError(f"未知面板拓扑：{mode!r}")
        self.base = base
        self.mode = mode
        self.n = max(1, min(_MAX_N, int(n)))
        self.max_calls = max(1, int(max_calls)) if max_calls else (
            2 * self.n + 1 if mode == "debate" else self.n)
        self._log = log or (lambda m: None)
        # judge_fn(material, *, exclude_families, gate, round_no,
        # producer_model) -> Verdict。测试注入假 checker 走这里；
        # 生产默认走 ops.checker.judge + to_verdict（见 _member）。
        self._judge_fn = judge_fn
        self.last_panel: dict = {}
        self.calls = 0          # 本轮判位已花调用数（预算计数面）

    # ── 成员派发 ──────────────────────────────────────────
    def _member(self, material, *, index, exclude_families, gate,
                round_no, producer_model, extra="") -> Verdict:
        """派一位成员。第一位走原 checker（保持原判位行为），
        后续成员排除已用家族；extra 是 debate 复判时附的他人缺陷。"""
        self.calls += 1
        text = material + extra if extra else material
        if self._judge_fn is not None:
            return self._judge_fn(
                text, exclude_families=tuple(exclude_families),
                gate=gate, round_no=round_no,
                producer_model=producer_model)
        if index == 0 and not extra:
            return self.base.judge(text, gate=gate, round_no=round_no,
                                   producer_model=producer_model)
        from agent_stack.agents.checker import to_verdict
        from agent_stack.ops import checker as GATE
        raw = GATE.judge(
            text, gate=gate, producer_model=producer_model,
            exclude_family_extra=",".join(sorted(exclude_families)))
        return to_verdict(raw, gate=gate, round_no=round_no)

    def _family(self, model: str) -> str:
        from agent_stack.ops import checker as GATE
        return GATE.model_family(model or "")

    def judge(self, material: str, *, producer_model: str = "",
              goal: str = "", evidence: str = "",
              history: list[str] | None = None,
              round_no: int = 0, gate: str = "") -> Verdict:
        self.calls = 0
        votes: list = []
        used_families: set = set()
        capped = False
        for i in range(self.n):
            if self.calls >= self.max_calls:
                capped = True
                break
            v = self._member(material, index=i,
                             exclude_families=used_families, gate=gate,
                             round_no=round_no,
                             producer_model=producer_model)
            fam = self._family(v.auditor_model)
            if fam:
                used_families.add(fam)
            votes.append(PANEL.PanelVote(
                checker_id=v.auditor_model or f"panel-{i}", verdict=v))

        if self.mode == "majority":
            panel = PANEL.majority_vote(votes)
        elif self.mode == "mixture":
            panel = PANEL.mixture_aggregate(votes)
        else:
            panel = self._debate(material, votes, used_families,
                                 gate=gate, round_no=round_no,
                                 producer_model=producer_model)
        panel.meta.update({"mode": self.mode, "requested_n": self.n,
                           "calls": self.calls,
                           "max_calls": self.max_calls,
                           "budget_capped": capped or
                           bool(panel.meta.get("budget_capped"))})
        self.last_panel = panel.to_dict()
        self._log(f"  ⇢ 面板 {self.mode}：{panel.conclusion}"
                  f"（有效票 {panel.valid_votes}/{len(votes)}，"
                  f"分歧率 {panel.disagreement_rate}，"
                  f"调用 {self.calls}/{self.max_calls}）")
        return self._to_verdict(panel, gate=gate, round_no=round_no,
                                producer_model=producer_model)

    def _debate(self, material, votes, used_families, *, gate,
                round_no, producer_model):
        capped = {"hit": False}

        def revise(vote, others_defects):
            if self.calls >= self.max_calls:
                capped["hit"] = True
                return vote          # 预算触顶：保留原判，不烧调用
            lines = "\n".join(
                f"- [{d.defect.severity}] {d.defect.where}: "
                f"{d.defect.what}" for d in others_defects)
            extra = ("\n\n# 其他检查者指出的缺陷（复判参考）\n"
                     + (lines or "（无）")
                     + "\n请结合以上缺陷重新判定同一材料。")
            v = self._member(material, index=1,
                             exclude_families=used_families, gate=gate,
                             round_no=round_no,
                             producer_model=producer_model, extra=extra)
            return PANEL.PanelVote(
                checker_id=vote.checker_id + "#revise", verdict=v)

        def judge(revised, second):
            if self.calls >= self.max_calls:
                capped["hit"] = True
                return "manual"      # 没预算裁决：交人，不猜
            v = self._member(material, index=1,
                             exclude_families=used_families, gate=gate,
                             round_no=round_no,
                             producer_model=producer_model,
                             extra="\n\n# 你是面板裁判：复判后仍有分歧，"
                                   "请独立判定同一材料。")
            return PANEL.normalize_word(v)

        panel = PANEL.debate_judge(votes, revise, judge=judge)
        panel.meta["budget_capped"] = capped["hit"]
        return panel

    def _to_verdict(self, panel, *, gate, round_no,
                    producer_model) -> Verdict:
        issues = [d.defect for d in panel.defects]
        valid = [v for v in panel.votes if v.word != "infra"]
        # cross_family 只在全体有效票都跨家族时才敢写 True：
        # 面板里有一位同家族，整体就不是纯盲审，账本不能谎报。
        cross = bool(valid) and all(v.verdict.cross_family
                                    for v in valid)
        auditors = ",".join(sorted({v.checker_id for v in panel.votes}))
        kind = {"pass": VerdictKind.PASS.value,
                "reject": VerdictKind.REJECT.value,
                "manual": VerdictKind.MANUAL.value}.get(
                    panel.conclusion, VerdictKind.INFRA.value)
        reasons = []
        if panel.conclusion == "infra":
            reasons = ["checker 面板全员未判成（infra），不是产物的问题"]
        elif panel.meta.get("tie"):
            reasons = [f"checker 面板平票（分歧率 "
                       f"{panel.disagreement_rate}），交人工/控制面裁决"]
        return Verdict(
            verdict=kind, issues=issues,
            defects=[f"{d.where}: {d.what}" for d in issues],
            reasons=reasons, confidence=panel.confidence,
            auditor_model=f"panel[{self.mode}]:{auditors}",
            infra=panel.conclusion == "infra",
            gate=gate, round=round_no, cross_family=cross,
            producer_model=producer_model,
            effort={"panel": panel.to_dict(), "panel_calls": self.calls})

    def arbitrate(self, material: str, verdict: Verdict, *,
                  producer_model: str, gate: str, round_no: int,
                  history: list[list[str]]) -> Verdict:
        """停滞仲裁透传原 checker：仲裁的独立性机制已成熟，
        面板不重复造；原 checker 没有 arbitrate 时原样返回。"""
        arb = getattr(self.base, "arbitrate", None)
        if not callable(arb):
            return verdict
        return arb(material, verdict, producer_model=producer_model,
                   gate=gate, round_no=round_no, history=history)


# ── F1 终审面板 ──────────────────────────────────────────────

def f1_panel_mode(log=None) -> str:
    """F1 专属开关。默认 off，不继承 review_loop 面板开关。"""
    raw = os.environ.get("AGENT_STACK_F1_PANEL", "").strip().lower()
    if not raw or raw == "off":
        return "off"
    if raw in _MODES:
        return raw
    if log:
        log(f"  ! AGENT_STACK_F1_PANEL 不认识 {raw!r}，"
            f"按 off 处理（可选 off/majority/mixture/debate）")
    return "off"


def _panel_shape(mode: str) -> tuple[int, int]:
    n = max(1, min(_MAX_N, _env_int("AGENT_STACK_CHECKER_PANEL_N", 3)))
    default_cap = 2 * n + 1 if mode == "debate" else n
    cap = max(1, _env_int("AGENT_STACK_CHECKER_PANEL_MAX_CALLS",
                          default_cap))
    return n, cap


def panel_allowance(*, caps_calls: int, spent_calls: int,
                    requested_extra: int) -> dict:
    """预算信封剩余额度 → 面板额外成员可派几次。

    caps_calls=0 表示无硬上限（与 _budgets 口径一致），全额放行；
    有上限时 spent 已含 _check 预留的第 1 次，剩余额度封顶额外
    成员——超预算少派而不是先派后爆。返回留痕形状供账本事件。
    """
    requested = max(0, int(requested_extra))
    if caps_calls <= 0:
        return {"allowed_extra": requested, "capped": False,
                "remaining_calls": None}
    remaining = max(0, int(caps_calls) - int(spent_calls))
    allowed = min(requested, remaining)
    return {"allowed_extra": allowed, "capped": allowed < requested,
            "remaining_calls": remaining}


def _parse_exclude_families(exclude_families: str) -> set[str]:
    """逗号分隔的家族排除串 -> 去空白集合。"""
    return {x.strip() for x in str(exclude_families or "").split(",")
            if x.strip()}


def _panel_cap(mode: str, allowance: dict | None) -> tuple[int, int]:
    """面板席位数与预算信封收紧后的最大调用数。"""
    n, cap = _panel_shape(mode)
    if allowance is not None:
        cap = min(cap, 1 + max(0, int(allowance.get("allowed_extra") or 0)))
    return n, cap


def _apply_budget_capped(effort: dict,
                          allowance: dict | None) -> dict:
    """触顶时在 effort.panel.meta 留痕；未触顶原样返回。"""
    if allowance is None or not allowance.get("capped"):
        return effort
    meta = dict((effort.get("panel") or {}).get("meta") or {})
    meta["budget_capped"] = True
    meta["budget_allowance"] = allowance
    effort["panel"] = {**(effort.get("panel") or {}), "meta": meta}
    return effort


def _min_evidence_coverage(raws: list[dict]) -> float | None:
    """有效非 infra 票的 evidence_coverage 最小值；无有效数值返回 None。

    面板里一位没看够证据，整体覆盖就不能按最高的那位报（_check 低
    覆盖降级靠它）。bool 不算数值（True 会被误当 1）。
    """
    covs = [float(r["evidence_coverage"]) for r in raws
            if isinstance(r.get("evidence_coverage"), (int, float))
            and not isinstance(r.get("evidence_coverage"), bool)
            and not r.get("infra")]
    return min(covs) if covs else None


def _panel_output(v, producer_model: str, effort: dict) -> dict:
    """把 PanelVerdict 展平成与单判位同形状的 dict。"""
    return {
        "verdict": v.verdict, "infra": bool(v.infra),
        "reasons": list(v.reasons or []),
        "issues": [{"where": d.where, "what": d.what, "fix": d.fix,
                    "severity": d.severity, "category": d.category,
                    "repro": dict(getattr(d, "repro", None) or {}),
                    "target_task": str(
                        getattr(d, "target_task", "") or "")}
                   for d in (v.issues or [])],
        "defects": list(v.defects or []),
        "suggestions": list(getattr(v, "suggestions", None) or []),
        "uncertainties": list(getattr(v, "uncertainties", None) or []),
        "route_to": str(getattr(v, "route_to", "") or ""),
        "confidence": v.confidence,
        "auditor_model": v.auditor_model,
        "cross_family": bool(v.cross_family),
        "producer_model": producer_model,
        "effort": effort,
    }


def run_panel_dict(judge_dict, material: str, *, mode: str,
                   producer_model: str = "", gate: str = "final",
                   exclude_families: str = "",
                   allowance: dict | None = None, log=None) -> dict:
    """dict 判位（ops.checker.judge 形状）的面板汇总。

    judge_dict(material, exclude_families_csv) -> dict 裁决。
    第 1 位不额外排除（调用方 kwargs 已含生产者家族排除），后续
    成员把已用家族并入 exclude_families。allowance 限制额外
    调用数（预算信封），触顶少派并在 effort.panel 留痕。
    返回 dict 与单判位同形状 + effort{panel, panel_calls}，
    调用方据 panel_calls-1 记额外调用账。
    """
    from agent_stack.agents.checker import to_verdict
    n, cap = _panel_cap(mode, allowance)
    base_excl = _parse_exclude_families(exclude_families)
    raws: list[dict] = []

    def judge_fn(text, *, exclude_families, gate, round_no,
                 producer_model):
        excl = sorted(base_excl | set(exclude_families))
        raw = judge_dict(text, ",".join(excl))
        raw = raw if isinstance(raw, dict) else {}
        raws.append(raw)
        return to_verdict(raw, gate=gate or "final", round_no=round_no)

    panel = PanelChecker(None, mode=mode, n=n, max_calls=cap,
                         log=log, judge_fn=judge_fn)
    v = panel.judge(material, producer_model=producer_model, gate=gate)
    effort = _apply_budget_capped(dict(v.effort or {}), allowance)
    out = _panel_output(v, producer_model, effort)
    cov = _min_evidence_coverage(raws)
    if cov is not None:
        out["evidence_coverage"] = cov
    return out
