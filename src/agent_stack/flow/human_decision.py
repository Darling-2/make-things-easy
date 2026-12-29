"""结构化决策形状 —— needs-human 行内 ``decision`` 字段的单一事实源。

为什么在 flow 层：写者横跨 flow（discovery 个人提案、
quad_governance 治理停机、decision_gate 镜像）、apps
（life_archive、人工 ask）与 scripts（security-audit、
patch-selfheal）。分层方向 contracts→…→flow→apps，flow 不能
import apps；形状构造若留在 apps/decision，flow 写者就只能
继续写自由文本——这正是此前 decision_row 零系统写者的根源。
本模块只管形状（零 IO、零依赖），落账仍由各写者走既有账本
路径；apps/decision 的 decision_row/ask 改为复用这里。

schema（行内 ``decision`` 字段，旧行无此字段照常兼容）::

    decision: {
      question: str,                 # 请人决定的那一句话
      options: [{id, label, effect}],# 选了会发生什么；id 是落账键
      default_if_no_decision: str,   # 不决定时系统保持什么状态
      deadline: str | None,          # 未知写 None，不编
    }

纪律：写者从严——question、至少一个带 effect 的 option、
default 必填，缺失构造即抛 ValueError，不落坏账；读者宽容——
validate_decision 对旧行（option 无 id）不判违规，投影层给
旧选项补确定性 id 供点选落账。
"""

from __future__ import annotations


def validate_decision(decision: object) -> list[str]:
    """返回违规清单（空=合法）。读者宽容、写者从严。"""
    if not isinstance(decision, dict):
        return ["decision 不是对象"]
    problems = []
    if not str(decision.get("question") or "").strip():
        problems.append("decision.question 为空")
    options = decision.get("options")
    if not isinstance(options, list) or not options:
        problems.append("decision.options 为空")
    else:
        seen_ids = set()
        for i, opt in enumerate(options):
            if not isinstance(opt, dict) \
                    or not str(opt.get("label") or "").strip() \
                    or not str(opt.get("effect") or "").strip():
                problems.append(f"decision.options[{i}] 缺 label/effect")
                continue
            oid = str(opt.get("id") or "").strip()
            if oid:
                if any(c.isspace() for c in oid):
                    problems.append(
                        f"decision.options[{i}].id 含空白：{oid!r}")
                elif oid in seen_ids:
                    problems.append(f"decision.options id 重复：{oid}")
                seen_ids.add(oid)
    if not str(decision.get("default_if_no_decision") or "").strip():
        problems.append("decision.default_if_no_decision 为空")
    return problems


def build_decision(*, question: str, options: list[dict],
                   default_if_no_decision: str,
                   deadline: str | None = None) -> dict:
    """构造合法 decision 字段；不合法直接抛 ValueError。

    option 未给 id 时按序补 ``opt1/opt2/…``——id 是人点选后
    落进 ``resolved.choice`` 的键，必须稳定存在，不能靠 label
    文案匹配（文案会改、会重名）。
    """
    normalized = []
    for i, opt in enumerate(options or []):
        opt = opt if isinstance(opt, dict) else {}
        normalized.append({
            "id": str(opt.get("id") or "").strip() or f"opt{i + 1}",
            "label": str(opt.get("label") or "").strip(),
            "effect": str(opt.get("effect") or "").strip(),
        })
    decision = {
        "question": str(question or "").strip(),
        "options": normalized,
        "default_if_no_decision":
            str(default_if_no_decision or "").strip(),
        "deadline": deadline or None,
    }
    problems = validate_decision(decision)
    if problems:
        raise ValueError("决策请求不完整：" + "; ".join(problems))
    return decision


def choice_ids(decision: object) -> list[str]:
    """decision 里全部可落账的 choice id（旧行无 id 按序补）。"""
    if not isinstance(decision, dict):
        return []
    out = []
    for i, opt in enumerate(decision.get("options") or []):
        if isinstance(opt, dict):
            out.append(str(opt.get("id") or "").strip()
                       or f"opt{i + 1}")
    return out
