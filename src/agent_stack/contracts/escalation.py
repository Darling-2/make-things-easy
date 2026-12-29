"""升级信封 —— 一个单元把自己扛不动的问题交给上级的正式契约。

依据：修订版 §3.3（字段逐字）+ §5.7（Soar impasse→子目标→chunking）
+ §B4（escalation owner 与计数器）。B3-A 任务书钉死字段表：
  from_unit / to_unit / origin_unit_id / impasse_type / defect /
  defect_fingerprint / plan_fingerprint / action / boundary_info /
  evidence_sha256 / round

为什么是契约而不是函数参数
--------------------------
升级要跨进程重启（推进器随时可能被 systemd 重启）、要被仲裁者复读、
要在事件流里留痕——一个瞬时参数表达不了这些。与 Intervention 同一条
理由：它有生命周期与审计责任。它本身**不落盘**：落盘的是 topic 账本
里的计数器（escalation_round / repair_round / plan_fp / plan_fp_history，
contracts/topic.py B0b 字段）与 events.jsonl 里的 escalation.* 事件；
信封形状存在是为了让升级在信封层可校验、可转发、可回放。

impasse 四类（Soar 僵局的最小映射，修订版 §5.7）：
  blocked            外部等待 / 检查者判死——最硬的一类
  contract_violation 契约被违反——动契约不属于局部文本可修
  no_progress        连续零产出（stalled 且无新产出）
  conflict           与其他单元 / 系统模块冲突（DefectCategory.CONFLICT 同词）
判定优先级与触发条件在 flow.escalation.impasse_of：
blocked > contract_violation > no_progress > conflict。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Contract

#: impasse_type 词表（修订版 §5.7 四类）。空串不算合法值：一条升级
#: 说不出自己卡在哪类僵局，等于没有升级理由。
IMPASSE_TYPES = ("blocked", "no_progress", "contract_violation", "conflict")

#: action 词表（升级梯子两级，修订版 §B4）：repair = 局部就地修
#: （L0/L1，计 repair_round）；replan = 重规划（过新颖闸后计
#: escalation_round）。
ACTIONS = ("repair", "replan")

_HEX = "0123456789abcdef"


@dataclass(frozen=True)
class Escalation(Contract):
    """一次升级请求。字段 = 修订版 §3.3 逐字（B3-A 任务书钉死）。

    全字段带默认值：from_dict 对缺字段的历史/外部 payload 补默认
    （contracts/base.py 只取认识字段纪律），校验交给本模块的 validate。
    """

    from_unit: str = ""          # 发起升级的单元 id（叶子或子容器）
    to_unit: str = ""            # 接收方（父容器；空 = 尚未路由，交 checker/仲裁）
    origin_unit_id: str = ""     # 最初发现僵局的单元（穿透转发时与 from_unit 不同）
    impasse_type: str = ""       # IMPASSE_TYPES 四选一
    defect: dict = field(default_factory=dict)   # Defect.to_dict() 形状（where/what/fix/category）
    defect_fingerprint: str = "" # sha256(canonical_json(defect))——同缺陷幂等去重键
    plan_fingerprint: str = ""   # flow.escalation.plan_fingerprint(units)——新颖闸比较键
    action: str = ""             # ACTIONS 二选一：repair | replan
    boundary_info: dict = field(default_factory=dict)   # 边界信息（§B4 owner/计数器判定输入）
    evidence_sha256: str = ""    # 证据原文 sha256（ag_contract.sha256_hex 口径，小写 hex）
    round: int = 0               # 本单元已发生的升级轮数（这是第几轮升级）

    @classmethod
    def from_dict(cls, d):
        from .base import _from_dict
        return _from_dict(cls, d)


def _bad_enum_problem(value, allowed: tuple, code: str) -> str | None:
    """枚举字段校验：非 str 或不在词表时返回违规串。"""
    if not isinstance(value, str) or value not in allowed:
        return f"escalation.{code}:{value!r}"
    return None


def _dict_fields_problems(d: dict) -> list[str]:
    """defect / boundary_info 必须是 dict。"""
    out: list[str] = []
    for key in ("defect", "boundary_info"):
        if not isinstance(d.get(key), dict):
            out.append(f"escalation.{key}_not_a_dict")
    return out


def _optional_str_fields_problems(d: dict) -> list[str]:
    """可缺省的字符串字段：给出时必须是 str（None 表示未携带）。"""
    out: list[str] = []
    for key in ("from_unit", "to_unit", "origin_unit_id",
                "defect_fingerprint", "plan_fingerprint", "evidence_sha256"):
        v = d.get(key)
        if v is not None and not isinstance(v, str):
            out.append(f"escalation.{key}_not_a_str")
    return out


def _evidence_problem(ev) -> str | None:
    """evidence_sha256 非空时必须是 64 位小写 hex。"""
    if isinstance(ev, str) and ev:
        if len(ev) != 64 or any(c not in _HEX for c in ev):
            return "escalation.bad_evidence_sha256"
    return None


def validate(esc) -> list[str]:
    """fail-closed 校验：返回违规码列表（稳定、带原因码），空 = 合法。

    接受 Escalation 实例或同形 dict（黑板落盘回读的都是 dict，升级闸
    必须能直接吃 payload）。形状都认不出 → 本身即违规，不猜。
    只钉**词表与形状**（impasse_type / action 词表、计数非负、dict 键、
    evidence_sha256 小写 64 hex——大写 hex 拒，与交付账本 sha 纪律同口径）；
    "该不该升级 / 归谁"是业务判定，属于 flow 层，契约层只保证说话的
    形状不撒谎。
    """
    d = esc.to_dict() if isinstance(esc, Contract) else esc
    if not isinstance(d, dict):
        return ["escalation.bad_shape"]
    out: list[str] = []

    impasse = _bad_enum_problem(
        d.get("impasse_type"), IMPASSE_TYPES, "bad_impasse_type")
    if impasse:
        out.append(impasse)
    action = _bad_enum_problem(d.get("action"), ACTIONS, "bad_action")
    if action:
        out.append(action)

    rnd = d.get("round")
    if isinstance(rnd, bool) or not isinstance(rnd, int) or rnd < 0:
        out.append("escalation.bad_round")

    out.extend(_dict_fields_problems(d))
    out.extend(_optional_str_fields_problems(d))

    evidence = _evidence_problem(d.get("evidence_sha256"))
    if evidence:
        out.append(evidence)
    return out


__all__ = ["Escalation", "IMPASSE_TYPES", "ACTIONS", "validate"]
