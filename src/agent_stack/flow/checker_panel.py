"""checker 面板拓扑 —— 多个 checker 裁决的确定性汇总。

思想来源（只借拓扑，不抄代码）：kyegomez/swarms（Apache-2.0）的
MajorityVoting / DebateWithJudge / MixtureOfAgents 三种聚合形状，
以及 OpenAI Agents SDK 的 guardrail 思路里"多路判断并行、程序熔断"
的那一半。本项目不引入这两个框架：面板是纯逻辑，输入是已经拿到的
`contracts.Verdict`，输出是汇总证据。

**面板结论是证据，不是权威。** 最终闸门仍是确定性验证
（verify_commands / verify-before-merge）+ 控制面落权；面板说 pass
不能绕过验收命令，面板说 reject 也只是把缺陷清单交给返工路由。
这条边界写在这里，是为了防止以后有人把投票结果当成交付许可。

三拓扑的分工
------------
- `majority_vote`：多 checker 独立判同一材料，多数决。平票不判
  pass（fail-closed，归 manual 交控制面/人），infra 票不计入
  分母但留痕——"没判成"不等于"判了反对"，也不能稀释分歧率。
- `debate_judge`：第一轮有分歧时，每位 checker 看到其他人的缺陷
  清单后复判（复判函数由调用方注入，本模块不调模型）；复判后仍
  分歧且调用方给了 judge 函数，才由 judge 在证据上裁一刀。
  judge 说 pass 但并集里有 blocker/major 缺陷时降级 manual：
  裁判不能把没修的硬缺陷判没。
- `mixture_aggregate`：MixtureOfAgents 式聚合——结论仍按多数，
  但缺陷取**全并集**（少数派指出的缺陷不因投票输掉而消失），
  置信度取全体均值。适合终审这种"宁可多看一条缺陷"的场合。

裁决词归一：现有两套词汇（pass/reject/manual 与
accept/revise/abandon，见 contracts/review.py）在面板入口合流为
pass / reject / manual / infra 四格；不认的词归 infra，与
`Verdict.passed` 的口径一致（没作出判断 ≠ 作出了否定判断）。

接线点（本模块不直接改调用方）：`flow/review_loop.py` 的单
checker 判位可换成"并行派 N 个 checker → 本模块汇总 → 以
PanelVerdict.defects 构造返工清单"；F1 终审适合 mixture；
分歧率应进 attempt 账本做 checker 独立性校准（分歧率长期为 0
说明面板是同源复读，不是独立审查）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from agent_stack.contracts import Defect, Verdict

__all__ = ["PanelVote", "PanelDefect", "PanelVerdict",
           "majority_vote", "debate_judge", "mixture_aggregate",
           "normalize_word"]

_PASS = frozenset({"pass", "accept"})
_REJECT = frozenset({"reject", "revise", "abandon"})
_SEVERITY_RANK = {"blocker": 3, "major": 2, "minor": 1}


def normalize_word(v: Verdict) -> str:
    """把一份 Verdict 归一到 pass / reject / manual / infra 四格。"""
    if v.infra:
        return "infra"
    w = str(v.verdict or "").strip().lower()
    if w in _PASS:
        # 与 Verdict.passed 同口径：pass 带 blocker/major 不是 pass。
        if any(d.severity != "minor" for d in v.issues):
            return "reject"
        return "pass"
    if w in _REJECT:
        return "reject"
    if w == "manual":
        return "manual"
    return "infra"          # error / 不认的词：没判成，不是判反对


@dataclass(frozen=True)
class PanelVote:
    """一位 checker 的一票。`verdict` 是原判，留痕不改写。"""

    checker_id: str
    verdict: Verdict
    weight: float = 1.0

    @property
    def word(self) -> str:
        return normalize_word(self.verdict)

    @property
    def confidence(self) -> float:
        try:
            c = float(self.verdict.confidence)
        except (TypeError, ValueError):  # noqa: swallow（坏置信度当 0，不编数）
            return 0.0
        return min(1.0, max(0.0, c))


@dataclass(frozen=True)
class PanelDefect:
    """并集里的一条缺陷 + 有几位 checker 独立指出了它。"""

    defect: Defect
    supporters: int = 1
    supporter_ids: tuple = ()


@dataclass
class PanelVerdict:
    """面板汇总。`conclusion` 是证据结论，不是交付许可（见模块头）。"""

    conclusion: str                     # pass / reject / manual / infra
    topology: str                       # majority / debate / mixture
    disagreement_rate: float = 0.0      # 1 - 胜方票数占比（有效票内）
    confidence: float = 0.0
    defects: list = field(default_factory=list)      # list[PanelDefect]
    votes: list = field(default_factory=list)        # list[PanelVote] 原判留痕
    valid_votes: int = 0
    infra_votes: int = 0
    rounds: int = 1
    meta: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "conclusion": self.conclusion,
            "topology": self.topology,
            "disagreement_rate": round(self.disagreement_rate, 4),
            "confidence": round(self.confidence, 4),
            "valid_votes": self.valid_votes,
            "infra_votes": self.infra_votes,
            "rounds": self.rounds,
            "defects": [
                {"where": d.defect.where, "what": d.defect.what,
                 "fix": d.defect.fix, "category": d.defect.category,
                 "severity": d.defect.severity,
                 "supporters": d.supporters,
                 "supporter_ids": list(d.supporter_ids)}
                for d in self.defects],
            "votes": [
                {"checker_id": v.checker_id, "word": v.word,
                 "verdict": v.verdict.verdict,
                 "confidence": v.confidence, "weight": v.weight,
                 "auditor_model": v.verdict.auditor_model}
                for v in self.votes],
            "meta": dict(self.meta),
        }


def _defect_key(d: Defect) -> tuple:
    # 同一缺陷的判据：位置 + 分类 + 描述归一。描述只做空白/大小写
    # 归一，不做语义合并——把两条不同的缺陷并成一条比重复列一条更糟。
    what = " ".join(str(d.what or "").split()).lower()
    return (str(d.where or "").strip(), str(d.category or ""), what)


def _union_defects(votes: Iterable[PanelVote]) -> list:
    """缺陷全并集去重：同键保留最高 severity，记支持者。"""
    merged: dict = {}
    order: list = []
    for v in votes:
        seen_here = set()
        for d in v.verdict.issues:
            k = _defect_key(d)
            if k in seen_here:
                continue            # 同一位 checker 重复列不刷支持数
            seen_here.add(k)
            if k not in merged:
                merged[k] = [d, []]
                order.append(k)
            cur = merged[k][0]
            if _SEVERITY_RANK.get(d.severity, 0) > \
                    _SEVERITY_RANK.get(cur.severity, 0):
                merged[k][0] = d
            merged[k][1].append(v.checker_id)
    out = [PanelDefect(defect=merged[k][0],
                       supporters=len(merged[k][1]),
                       supporter_ids=tuple(merged[k][1]))
           for k in order]
    # blocker 在前、同级支持者多的在前：返工清单的阅读顺序即优先级。
    out.sort(key=lambda p: (-_SEVERITY_RANK.get(p.defect.severity, 0),
                            -p.supporters))
    return out


def _tally(votes: list, weighted: bool) -> tuple:
    """有效票计票。返回 (胜方词或 '', 胜方占比, 是否平票)。"""
    scores: dict = {}
    total = 0.0
    for v in votes:
        w = max(0.0, float(v.weight)) if weighted else 1.0
        scores[v.word] = scores.get(v.word, 0.0) + w
        total += w
    if not scores or total <= 0:
        return "", 0.0, False
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    tie = len(ranked) > 1 and ranked[0][1] == ranked[1][1]
    return ranked[0][0], ranked[0][1] / total, tie


def _weight(v, weighted: bool) -> float:
    """加权时取非负权重，否则每票权重 1。"""
    return max(0.0, float(v.weight)) if weighted else 1.0


def _confidence(conf_pool: list, weighted: bool) -> float:
    """胜方（或指定）票的加权平均置信度；空池/零权重记 0。"""
    if not conf_pool:
        return 0.0
    wsum = sum(_weight(v, weighted) for v in conf_pool)
    if wsum <= 0:
        return 0.0
    return sum(v.confidence * _weight(v, weighted)
               for v in conf_pool) / wsum


def _panel_meta(meta: Optional[dict], weighted: bool, tie: bool,
                downgraded: bool, winner: str, share: float) -> dict:
    m = dict(meta or {})
    m.update({"weighted": weighted, "tie": tie,
              "pass_downgraded_by_defects": downgraded,
              "winner": winner, "winner_share": round(share, 4)})
    return m


def _panel(votes: list, topology: str, *, weighted: bool = False,
           defect_votes: Optional[list] = None,
           confidence_votes: Optional[list] = None,
           rounds: int = 1, meta: Optional[dict] = None) -> PanelVerdict:
    valid = [v for v in votes if v.word != "infra"]
    infra = len(votes) - len(valid)
    defects = _union_defects(defect_votes if defect_votes is not None
                             else valid)
    if not valid:
        # 全 infra / 无票：面板没判成。归 infra 让调用方走重试/降级，
        # 绝不归 pass，也不伪装成 reject 让生产者白返工。
        return PanelVerdict(conclusion="infra", topology=topology,
                            defects=defects, votes=list(votes),
                            valid_votes=0, infra_votes=infra,
                            rounds=rounds, meta=dict(meta or {}))
    winner, share, tie = _tally(valid, weighted)
    conclusion = "manual" if tie else winner
    # pass 守卫：并集里有 blocker/major 时，多数 pass 也不能成立——
    # 少数派指出的硬缺陷不会因为投票输掉就消失（与 Verdict.passed
    # 同口径，只是证据面从一位 checker 扩到全并集）。
    hard = [d for d in defects if d.defect.severity != "minor"]
    downgraded = False
    if conclusion == "pass" and hard:
        conclusion = "reject"
        downgraded = True
    conf_pool = confidence_votes if confidence_votes is not None else \
        [v for v in valid if v.word == winner]
    confidence = _confidence(conf_pool, weighted)
    m = _panel_meta(meta, weighted, tie, downgraded, winner, share)
    return PanelVerdict(
        conclusion=conclusion, topology=topology,
        disagreement_rate=round(1.0 - share, 4),
        confidence=round(confidence, 4), defects=defects,
        votes=list(votes), valid_votes=len(valid), infra_votes=infra,
        rounds=rounds, meta=m)


def majority_vote(votes: Iterable[PanelVote], *,
                  weighted: bool = False) -> PanelVerdict:
    """多数决。平票 → manual；全 infra → infra；pass 带硬缺陷 → reject。"""
    return _panel(list(votes), "majority", weighted=weighted)


def mixture_aggregate(votes: Iterable[PanelVote], *,
                      weighted: bool = False) -> PanelVerdict:
    """MixtureOfAgents 式：结论按多数，缺陷全并集，置信度全体均值。

    与 majority 的差别在证据面：infra 票携带的缺陷也进并集（判位
    没跑完不等于它已经指出的缺陷不存在），置信度不只算胜方。
    """
    vs = list(votes)
    valid = [v for v in vs if v.word != "infra"]
    return _panel(vs, "mixture", weighted=weighted,
                  defect_votes=vs, confidence_votes=valid)


def _revise_valid(valid: list,
                  revise: Callable[[PanelVote, list], PanelVote]) -> list:
    """每位有效 checker 收到其他人的缺陷并集后复判。"""
    revised: list = []
    for v in valid:
        others = [o for o in valid if o is not v]
        revised.append(revise(v, _union_defects(others)))
    return revised


def _normalize_judge_word(word: str) -> str:
    """裁判词归一到 pass/reject/manual；非法词交人（manual）。"""
    if word in _PASS:
        return "pass"
    if word in _REJECT:
        return "reject"
    if word != "manual":
        return "manual"
    return word


def _apply_judge_verdict(second: PanelVerdict, revised: list,
                         judge: Callable[[list, PanelVerdict], str]) -> None:
    """裁判给结论；pass 但并集有硬缺陷时降级 manual 并留痕。"""
    word = str(judge(revised, second) or "").strip().lower()
    word = _normalize_judge_word(word)
    hard = [d for d in second.defects if d.defect.severity != "minor"]
    second.meta["judge_word"] = word
    if word == "pass" and hard:
        second.conclusion = "manual"
        second.meta["judge_pass_blocked_by_defects"] = True
    else:
        second.conclusion = word


def debate_judge(votes: Iterable[PanelVote],
                 revise: Callable[[PanelVote, list], PanelVote],
                 *, judge: Optional[Callable[[list, PanelVerdict], str]]
                 = None, weighted: bool = False) -> PanelVerdict:
    """两轮辩论 + 可选裁判。

    第一轮一致（分歧率 0）直接收口，不烧复判预算。有分歧时，每位
    有效 checker 收到**其他人**的缺陷并集后复判（`revise` 由调用方
    注入，负责真正调模型；本模块只编排）。复判后仍平票/分歧且给了
    `judge`，由 judge 在二轮证据上给结论词；judge 给 pass 但并集
    有硬缺陷时降级 manual 并留痕。infra 票不进辩论（没判成的人
    没有立场可辩），但其原判仍在留痕里。
    """
    vs = list(votes)
    first = _panel(vs, "debate", weighted=weighted, rounds=1)
    if first.valid_votes == 0 or first.disagreement_rate == 0.0:
        first.meta["debate_skipped"] = (
            "no_valid_votes" if first.valid_votes == 0 else "unanimous")
        return first
    valid = [v for v in vs if v.word != "infra"]
    revised = _revise_valid(valid, revise)
    second = _panel(revised, "debate", weighted=weighted, rounds=2)
    second.votes = vs + revised          # 两轮原判都留痕
    second.infra_votes = first.infra_votes
    second.meta["first_round"] = {
        "conclusion": first.conclusion,
        "disagreement_rate": first.disagreement_rate}
    if judge is not None and (second.meta.get("tie")
                              or second.disagreement_rate > 0):
        _apply_judge_verdict(second, revised, judge)
    return second
