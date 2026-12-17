"""升级闭环（B3-A）—— impasse 判定 → 新颖闸 → 计数器与事件留痕。

依据：修订版 §5.7（Soar impasse→子目标→chunking+HiP-LR 局部恢复）
+ §B4（escalation owner 与计数器）。升级路径（任务书 §4）：叶子
blocked/stalled → can_repair_locally → repair（L0/L1 计 repair_round）；
不可局部修 → parent escalation → accept_replan 新颖闸；ping-pong
（同指纹）→ 拒收只计 rejected 事件；预算耗尽 → quarantine 判定输入。
全部动作带事件留痕（escalation.replanned / escalation.rejected /
escalation.repaired），全部经 CAS（fail-closed，绝不静默覆盖）。

纪律（B3-A 任务书钉死）：
  - 本模块不 import unit_runner / runner / console（防环 + 纯函数性）。
    unit_runner 的 _flow_rounds / _limits_safe / _cas 语义在此**等价实现**
    并注释对齐——签名钉死的七个函数 + 两个私有等价件，不多不少。
  - max_replan 只数**被接受**的 replan（limits.pipeline.max_replan 现役
    口径被本批语义钉死为"被接受 replan 计数"）；被新颖闸拒收的指纹
    **不入 plan_fp_history**，只留 escalation.rejected 事件带原因。
  - extra 走 transition_topic 的**设值**语义：读当前值 +1 再传入
    （extra 是设值不是增量，store 层没有 bump-extra 这件事）。
  - CAS 两道：expected_rev 锁外乐观比对（不符 raise StoreConflictError，
    调用方重读账本处理重入——本层不重试硬塞）；transition_topic 锁内
    phase 比对是第二道闸（store/topic.py transition_topic，B2/R5）。
    残余窗口：rev 比对与 transition 之间非原子（不能改 store 层），
    phase CAS + 事件全量留痕保证可审计，调用方按冲突语义重入。
  - 垃圾账防御：计数器位（escalation_round/repair_round）出现垃圾串/
    None/inf 时按 0 计、预算读取不崩（独立负向 D1 修复，_round_int）；
    bool/数字串按 int() 自然语义——与 test_b3_negative [A20]-[A23]
    在册断言逐条对齐。
"""

from __future__ import annotations

import hashlib
from typing import Any

from agent_stack.contracts.ag_contract import canonical_json
from agent_stack.flow.plan_check import norm_rel
from agent_stack.store.topic import StoreConflictError, TopicStore

__all__ = [
    "impasse_of", "plan_fingerprint", "accept_replan", "accept_repair",
    "can_repair_locally", "route_defect", "escalation_budget_left",
]


# ── limits 等价件（不 import unit_runner 防环；注释对齐）──────────────
def _limits_safe() -> dict:
    """limits.load_safe 的防环薄封装（不 import unit_runner/runner/console）：
    这一层是升级闸的心脏，一次坏配置不该让编排整体抛异常。"""
    from agent_stack import limits as L
    return L.load_safe()


#: runner.DEFAULTS 的同数字兜底（flow/runner.py:72-79）。unit_runner 的
#: _flow_rounds 第三档是 import runner.DEFAULTS——本模块禁 import runner，
#: 故以字面常量对齐（SAFE_FALLBACK["flow"] 与 DEFAULTS 逐行相等，
#: limits.py:721-722 注释钉住这个相等关系，此档实际不可达，纯防御）。
_FLOW_FALLBACK: dict[str, int] = {
    "discovery_rounds": 3, "plan_rounds": 3, "review_rounds": 3,
    "running_rounds": 5, "assembly_rounds": 3, "final_rounds": 2,
    "assembly_rework": 2, "infra_rounds": 3,
}


def _flow_rounds(name: str) -> int:
    """flow.* 轮数预算。unit_runner._flow_rounds（unit_runner.py:125-131）
    的等价实现（防环不 import）：面板覆盖 ⇒ SAFE_FALLBACK ⇒ 与
    runner.DEFAULTS 同数字的兜底。B3-A 七函数现役不消费 flow.* 轮数，
    本件随层落位，供 round2 升级梯子（L0/L1 档位）取用。
    """
    v = (_limits_safe().get("flow") or {}).get(name)
    if v is None:
        v = _FLOW_FALLBACK.get(name, 3)
    return int(v)


def _budget_knobs() -> tuple[int, int]:
    """(max_replan, max_repair) 读数。

    max_replan = pipeline.max_replan（任务级重规划次数，limits.py:108
    RANGE (0,10) / 现役 3）——B3 起语义钉死为**被接受的** replan 计数；
    max_repair = unit.max_repair（unit 段，limits.py:743 / 现役 3）。
    缺键按 0（未配 = 不限量一侧的反面：预算缺了就该 fail-closed，
    与 _UNIT_GATE_DEFAULTS "预算=0 不是不限量"同口径）。
    """
    lim = _limits_safe()
    max_replan = int((lim.get("pipeline") or {}).get("max_replan") or 0)
    max_repair = int((lim.get("unit") or {}).get("max_repair") or 0)
    return max_replan, max_repair


# ── impasse 判定（纯函数）────────────────────────────────────────────
def impasse_of(ws_state: str, progress_stalled: bool,
               contract_violation: bool) -> str:
    """四类僵局判定；无 impasse 返回 ""（B3-A 任务书签名逐字）。

    优先级：blocked > contract_violation > no_progress > conflict：
      blocked            ws_state == "blocked"（外部等待/检查者判死，
                         WorkstreamState.BLOCKED 同词）——最硬，压过一切
      contract_violation contract_violation=True——动契约不属于局部微修
      no_progress        progress_stalled=True（连续零产出且无新产出；
                         stall_rounds 的计数判定由调用方完成，本层只认结论）
      conflict           ws_state == "conflict"（与其他单元/系统模块冲突，
                         DefectCategory.CONFLICT 同词）
    其余状态（running / pending / 空串 / 未知名）→ ""（没有僵局）。
    ws_state 未知值不猜（fail-closed 的另一面：不虚构 impasse）。
    """
    s = str(ws_state or "").strip().lower()
    if s == "blocked":
        return "blocked"
    if contract_violation:
        return "contract_violation"
    if progress_stalled:
        return "no_progress"
    if s == "conflict":
        return "conflict"
    return ""


# ── 计划指纹（纯函数）────────────────────────────────────────────────
def _norm_cmd(c: Any) -> str:
    """verify_commands 元素归一：str 直用；dict 取 cmd。

    与 unit_runner._acceptance_cmds（unit_runner.py:377-391）同口径。
    """
    if isinstance(c, dict):
        return str(c.get("cmd") or "").strip()
    return str(c or "").strip()


def plan_fingerprint(units: list[dict]) -> str:
    """计划指纹 = sha256(canonical(逐单元 {write_set,depends_on,verify_commands}))。

    输入形状同 unit plan units（unit_runner._plan_shape 宽容提取的 units），
    只取三键（B3-A 任务书钉死，canonical_json 复用 contracts→contracts）：
      write_set        norm_rel 归一 + 去重 + 排序（./ 前缀与形态漂移不 sensitive）
      depends_on       去空 + 排序
      verify_commands   _norm_cmd 归一 + 去空 + 排序（str 直用、dict 取 cmd）
    单元行按 canonical_json 排序：plan 里单元顺序漂移不改变指纹。
    unit_id 不参与——新颖闸判的是**策略**变没变（写什么、依赖序、怎么验），
    改名不是新策略：unit_id 全换了而三键没变 → 同指纹 → 拒收（ping-pong 闸）。
    空/坏形状元素跳过（宽容提取，与 unit_runner._plan_shape 同兜底口径）。
    """
    rows: list[dict] = []
    for u in (units or []):
        if not isinstance(u, dict):
            continue
        ws = sorted({norm_rel(str(x)) for x in (u.get("write_set") or [])
                     if str(x or "").strip()})
        deps = sorted({str(d).strip() for d in (u.get("depends_on") or [])
                       if str(d or "").strip()})
        vc = sorted({_norm_cmd(c) for c in (u.get("verify_commands") or [])
                     if _norm_cmd(c)})
        rows.append({"write_set": ws, "depends_on": deps,
                     "verify_commands": vc})
    rows.sort(key=canonical_json)
    return hashlib.sha256(canonical_json(rows).encode("utf-8")).hexdigest()


# ── 新颖闸 + 计数（CAS 写路径）───────────────────────────────────────
def accept_replan(store: TopicStore, topic_name: str, plan_units: list[dict],
                  expected_rev: int) -> dict:
    """父容器收下一次重规划：新颖闸 → CAS → 计数与留痕（签名逐字）。

    新颖闸：fp ∈ topic.plan_fp_history → 拒收，返回
    {"accepted": False, "reason": "no_strategy_change", "fingerprint": fp}
    + escalation.rejected 事件（带原因）。被拒指纹不入 history——
    history 只收被接受的策略，max_replan 也只数被接受的 replan。

    接受路径（StoreConflictError 上抛，调用方重读账本处理重入）：
      1. expected_rev 与账本实际 rev 锁外乐观比对，不符 → StoreConflictError；
      2. transition_topic CAS（expected_phase=当前 phase，锁内第二道闸；
         同相转移 = 只递 rev 不动相位），extra 设值语义：
         escalation_round=当前值+1、plan_fp=fp、plan_fp_history=旧表+[fp]；
      3. escalation.replanned 事件（带 fingerprint/round/rev）。
    返回 {"accepted": True, "round": n, "fingerprint": fp}。
    """
    fp = plan_fingerprint(plan_units)
    topic = store.load(topic_name)
    history = [str(x) for x in (topic.plan_fp_history or [])
               if isinstance(x, str) and str(x).strip()]
    if fp in history:
        store.append_event(topic_name, {
            "event": "escalation.rejected", "reason": "no_strategy_change",
            "fingerprint": fp,
        })
        return {"accepted": False, "reason": "no_strategy_change",
                "fingerprint": fp}
    rev_now = int(topic.rev or 0)
    if rev_now != int(expected_rev):
        raise StoreConflictError(
            f"topic {topic_name} replan CAS 冲突：expected_rev={expected_rev!r} "
            f"actual={rev_now}（锁外乐观比对不符，调用方重读账本再决定，"
            f"不重试硬塞）")
    rnd = int(topic.escalation_round or 0) + 1
    meta = store.transition_topic(
        topic_name, topic.phase, topic.phase,
        escalation_round=rnd, plan_fp=fp, plan_fp_history=history + [fp])
    store.append_event(topic_name, {
        "event": "escalation.replanned", "fingerprint": fp, "round": rnd,
        "rev": int(meta.get("rev") or 0),
    })
    return {"accepted": True, "round": rnd, "fingerprint": fp}


def accept_repair(store: TopicStore, topic_name: str,
                  expected_rev: int) -> dict:
    """局部修复被接受：CAS + repair_round+1 + escalation.repaired 事件。

    只动本单元的 repair_round 计数器——**不触碰任何叶子**（叶子的
    rework_round 属于 B3-B bounce 的账，两条计数分开记，修订版 §B4）。
    CAS 语义同 accept_replan：expected_rev 不符 → StoreConflictError 上抛。
    返回 {"accepted": True, "round": n}。
    """
    topic = store.load(topic_name)
    rev_now = int(topic.rev or 0)
    if rev_now != int(expected_rev):
        raise StoreConflictError(
            f"topic {topic_name} repair CAS 冲突：expected_rev={expected_rev!r} "
            f"actual={rev_now}（锁外乐观比对不符，调用方重读账本再决定，"
            f"不重试硬塞）")
    rnd = int(topic.repair_round or 0) + 1
    meta = store.transition_topic(
        topic_name, topic.phase, topic.phase, repair_round=rnd)
    store.append_event(topic_name, {
        "event": "escalation.repaired", "round": rnd,
        "rev": int(meta.get("rev") or 0),
    })
    return {"accepted": True, "round": rnd}


# ── 缺陷路由（纯函数）────────────────────────────────────────────────
def _defect_where(defect: Any) -> str:
    """defect["where"] 归一（plan_check.norm_rel 复用）；坏形状 → ""。"""
    if not isinstance(defect, dict):
        return ""
    return norm_rel(str(defect.get("where") or ""))


def _defect_categories(defect: Any) -> str:
    """category 归一成小写串（str 直用；list/tuple 空格连接），
    供「是否 contract 相关」的子串判定（B3-A 任务书钉死：不含 "contract"）。"""
    if not isinstance(defect, dict):
        return ""
    c = defect.get("category")
    if isinstance(c, (list, tuple)):
        return " ".join(str(x).lower() for x in c)
    return str(c or "").lower()


def can_repair_locally(defect: dict, ws_write_set: list[str]) -> bool:
    """缺陷能否本单元就地修（L0/L1）：where 归一后 ∈ 本单元写集
    ∧ 无需改契约（category 不含 "contract"）（签名逐字）。

    where 缺失 → False（指不出位置 = 不可执行，Defect.actionable 同口径）；
    category 缺失按「无契约含义」算——契约相关必须**明说**，不猜。
    """
    where = _defect_where(defect)
    if not where:
        return False
    ws = {norm_rel(str(x)) for x in (ws_write_set or [])
          if str(x or "").strip()}
    if where not in ws:
        return False
    return "contract" not in _defect_categories(defect)


def route_defect(defect: dict, units: list[dict]) -> str:
    """缺陷归属：where 归一 ∈ 谁的 write_set → 该单元 unit_id（签名逐字）。

    多个命中 → 按写集最长匹配（B3-A 任务书字面口径：命中单元里
    write_set 最长者赢——写集最长者对这条路径承载的依赖/验收最多，
    归属判定的信息量最大）；同长按 unit_id 字典序兜底
    （确定输出，乱序输入同结果）。unit_id 为空的单元不参与路由
    （路由到 "" 与"无人认领"语义冲突）。无人认领 → ""（调用方交
    checker/仲裁，B3-A 任务书钉死）。defect 无 where → ""（无锚点不猜）。
    """
    where = _defect_where(defect)
    if not where:
        return ""
    hits: list[tuple[int, str]] = []
    for u in (units or []):
        if not isinstance(u, dict):
            continue
        uid = str(u.get("unit_id") or "")
        if not uid:
            continue
        ws = {norm_rel(str(x)) for x in (u.get("write_set") or [])
              if str(x or "").strip()}
        if where in ws:
            hits.append((-len(ws), uid))
    if not hits:
        return ""
    hits.sort()
    return hits[0][1]


# ── 预算余量（修订版 §B4，quarantine 判定输入）───────────────────────
def _round_int(v: Any) -> int:
    """计数器位防御性解析（独立负向 D1 修复）：垃圾账不炸预算读取。

    escalation_budget_left 是 quarantine 判定输入——手工改账塞进 meta 的
    垃圾（escalation_round="x" 之类）必须按 0 计，绝不能让 int("x") 的
    ValueError 顺着预算读取炸上去。口径与 tests/unit/test_b3_negative.py
    [A20]-[A22] 的在册断言逐条对齐（那里的断言是本 helper 的语义钉）：
      bool      int() 自然语义（True→1 / False→0）——[A20]「True 按 1
                计入」钉死，不特判
      int       直用（负数合法：[A23] repair_round=-5 冲抵断言钉死）
      数字串    int("3")→3 ——[A21] 钉死
      None      int(None) 的 TypeError 按 0 ——[A22] 钉死
      垃圾串    int("x") 的 ValueError 按 0 ——D1 本体（修复点）
      OverflowError 一并捕：int(float("inf")) 会从这里逃逸，与 budget.py
                在册 D2 同病（json.loads 原生接受 Infinity）——此处先堵，
                纯防御，无在册断言依赖 inf 行为
    """
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return 0


def escalation_budget_left(topic: Any) -> tuple[int, int]:
    """(max_replan - escalation_round, max_repair - repair_round)，clamp ≥0。

    双零 = 耗尽（供 quarantine 判定，修订版 §B4）。读数见 _budget_knobs；
    接受 Topic 契约实例或同形 dict。超额计数（手工改账 / 口径切换）
    不产生负额度——负数预算会写出"还欠两轮"这种没人消费的语义。
    计数器位经 _round_int 防御性解析：垃圾串/None/inf 坏账按 0 计，
    读取不崩（独立负向 D1 修复），bool/数字串按 int() 自然语义。
    """
    if isinstance(topic, dict):
        esc = _round_int(topic.get("escalation_round"))
        rep = _round_int(topic.get("repair_round"))
    else:
        esc = _round_int(getattr(topic, "escalation_round", 0))
        rep = _round_int(getattr(topic, "repair_round", 0))
    max_replan, max_repair = _budget_knobs()
    return (max(0, max_replan - esc), max(0, max_repair - rep))
