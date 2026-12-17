"""unit_runner —— 容器 Topic 的相位编排主干（B2/R2-A，新增）。

地位与边界
----------
经典主线（``flow/runner.py``）的镜像但**独立实现**：不 import runner 的
HANDLERS、不共享其 Context。经典主线继续服务扁平 topic；本模块只服务
**递归三角单元**的容器 Topic（B0b 新增 phase 枚举的那条链），两条编排
互不调用。生产接线（intake 入口、fail-closed 三条件闸）在 round3。

一切相位推进走 ``store.transition_topic`` CAS（expected_phase 必填），
绝不 ``set_phase`` 盲写——唯一的例外是**子 Topic 创建时的字段盖章**
（parent/depth/unit_kind/unit_id 写进刚 create 出来的 received meta，
phase 值不变，不是相位推进），已在代码处注明。

叶子执行**委托现役** ``flow/workstream.py`` 的 ``run``（不重实现叶子引擎）；
装配尾部链委托 ``flow.assembly / merged_verify / final_review``；
探索链上下文与角色切换委托 R2-B ``flow/turnaround``（pinned API：
build_chain_context / explorer_precheck / explorer_check / switch_role /
supplement_allowed）——**缺失时 fail-closed 停在本相位留痕**，不做任何
降级实现（任务书纪律）。

D8 父控产物：unit_runner 自建的单元目录按
``<worktrees>/<root_topic>/<branch>/<unit>`` 布局，经
``workspace.make_worktree(base=...)``（本轮 additive 参数）落位；
叶子 worktree 由 WSR.run 内部现役路径建（偏离登记 R2-A-D1）。

红线：生产配置（unit.* 全关、b3_gate_passed=false）下本模块零调用零影响
——golden rc=0；llm 调用全部走 ``UnitContext.llm`` 注入面（测试剧本化）；
``research_dispatching`` / ``execution_dispatching`` 生产与 TEST 同路径
（B2.1 接线）：每 tick 内联真实会话（explorer 经 agents.session；叶子
委托 WSR.run，自带 infra/重试/交付闸），无 TEST/生产分叉、无 env 闸。
"""

from __future__ import annotations

import hashlib
import re
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent_stack.contracts import (
    FlowAction,
    TopicPhase,
    Workstream,
    WorkstreamResult,
    WorkstreamState,
)
from agent_stack.contracts import ag_contract as AG
from agent_stack.flow import unit_acceptance as ACCEPTANCE
from agent_stack.flow.blackboard import Blackboard
from agent_stack.flow.decompose import cohesion_check
from agent_stack.flow.cancel_queue import consume as _cancel_consume

# ── session 用量桥（第一性审计修复#4）：预算账本的写入方。此前
# record_usage 零调用方=预算永远算零=资源治理静默失效。cwd 反解
# （topic, unit_id）靠派发时注册的 worktree 路径表；agents 层不 import
# flow——依赖倒置用注入（同 SESSION_QUIESCENT 模式）。
_UNIT_CWD_REGISTRY: dict[str, tuple[str, str]] = {}
_BBS: dict[str, object] = {}


def _TS_DIR(root_name: str) -> Path:
    from agent_stack.store.topic import TopicStore as _TS
    return _TS().dir(root_name)


def _usage_sink(role: str, cwd: str, tin: int, tout: int,
                model: str = "") -> None:
    if int(tin) <= 0 and int(tout) <= 0:
        return  # 双零=无可计费量（测试替身/空会话）：记账会污染预算分类
    try:
        hit = _UNIT_CWD_REGISTRY.get(str(Path(cwd).resolve()))
        if hit is None:
            return
        root_name, uid = hit
        _dir = str(Path(_TS_DIR(root_name)).resolve())
        bb = _BBS.get(_dir)
        if bb is None:
            bb = _BBS[_dir] = Blackboard(Path(_dir))
        bb.record_usage(uid, {"ts": _now_ts(), "role": str(role),
                              "calls": 1, "tokens_in": int(tin),
                              "tokens_out": int(tout), "model": str(model)})
    except Exception:  # noqa: BLE001  # noqa: swallow（账本写失败=少一笔计量，不炸会话主链路）
        pass


from agent_stack.agents import session as _SESS_MOD  # noqa: E402
_SESS_MOD.USAGE_SINK = _usage_sink
from agent_stack.flow import promotion
from agent_stack.flow import slots
from agent_stack.flow.plan_check import norm_rel, write_set_intersect
from agent_stack.flow.workspace import (
    ensure_git,
    make_worktree,
    topic_workspace,
)
from agent_stack.ports import clock as PCLOCK
from agent_stack.store.jsonio import atomic_json, read_json
from agent_stack.store.topic import TopicStore, tag_for

__all__ = [
    "UnitContext", "CONTAINER_HANDLERS", "step", "run_once", "tree_view",
    "default_context", "SESSION_QUIESCENT", "PLAN_FILE", "unit_limits",
]

#: 容器控制面计划（unit_plan.json）——unit_runner 自己的文件，落在 topic
#: 目录下（store 账本与黑板布局都不动）。骨架在黑板（bb.write_skeleton）；
#: "单元名→unit_id / 契约边 / 探索对象"这类**控制面派生账**没有现成落点，
#: 就近落 topic 目录；原子写统一走 store/jsonio（tmp → fsync → replace）。
PLAN_FILE = "unit_plan.json"

#: D8 布局的 branch 段：子单元工作目录挂根 Topic 命名空间
#: ``<worktrees>/<root>/<branch>/<unit>``；branch 段取主线分支名。
D8_BRANCH = "main"

#: 会话 quiescent 判定注入点（execution_dispatching/promotion）。签名
#: ``(unit_topic, ws_id) -> bool``。缺省=内置 liveness 探针
#: （_default_session_quiescent：hermes 会话表按叶子 cwd 查活会话，
#: last_activity 超 session_quiescent_min 分钟的 null-ended 记录按
#: 僵尸残留视为静默可重派）；显式置 None = 闸关（测试口径）。
SESSION_QUIESCENT: Callable[[str, str], bool] | None = None

#: 终态相位集（run_once 停机口径）。
_TERMINAL_PHASES = {TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                    TopicPhase.QUARANTINED.value, TopicPhase.PAUSED.value,
                    TopicPhase.LEGACY.value}


# ── R2-B turnaround 薄适配（禁止降级实现）────────────────────
def _turnaround():
    """import R2-B pinned API；缺失返回 None，调用处 fail-closed 停留留痕。"""
    try:
        from agent_stack.flow import turnaround as TA
        return TA
    except ImportError:
        return None


# ── 预算与限额 ──────────────────────────────────────────────
def _limits_safe() -> dict:
    """limits.load_safe 的防环薄封装：坏配置回 SAFE_FALLBACK，不炸编排循环。"""
    from agent_stack import limits as L
    return L.load_safe()


def unit_limits() -> dict:
    """unit.* 合并视图：SAFE_FALLBACK["unit"] ⇐ 面板 unit.*（None 不覆盖）。"""
    try:
        from agent_stack.limits import SAFE_FALLBACK
        base = dict(SAFE_FALLBACK.get("unit") or {})
    except Exception:  # noqa: BLE001  # noqa: swallow
        base = {}
    base.update({k: v for k, v in (_limits_safe().get("unit") or {}).items()
                 if v is not None})
    return base


def _default_session_quiescent(unit: str, ws_id: str, now=None) -> bool:
    """内置 liveness 探针（SESSION_QUIESCENT 缺省值；round3 接线兑现）。

    hermes 会话表按叶子 cwd 查活会话：ended_at IS NULL 且最近
    session_quiescent_min（默认 15）分钟内有活动 → 在飞（不静默）。
    超阈值 = 挂死/daemon 重启后的孤儿残留（systemd cgroup 清理后
    没收尸）→ 视为静默可重派。cwd 两种形状：executor worktree
    （``<unit>-<ws>``）与 research 目录（``/main/<uid>``）。库缺位
    （测试隔离）→ 一律静默；sqlite 层单库坏跳过（其余库仍可证活），
    其余异常向上抛（调用方 fail-closed）。
    """
    import sqlite3
    from agent_stack.flow.budget import hermes_dbs
    uid = ""
    try:
        from agent_stack.store.topic import TopicStore as _TS
        for w in _TS().load_workstreams(unit):
            if str(w.id or "") == str(ws_id):
                uid = str(w.unit_id or "")
                break
    except Exception:  # noqa: BLE001  # noqa: swallow（行取不到只少一个匹配形状）
        uid = ""
    pats: list[str] = [f"%/worktrees/{unit}-{ws_id}%"]
    if uid:
        pats.append(f"%/topics/{unit}/main/{uid}%")
    dbs = hermes_dbs()
    if not dbs:
        return True
    thr_min = int(unit_limits().get("session_quiescent_min") or 15)
    cut = float(now or PCLOCK.now().timestamp()) - thr_min * 60
    sql = ("SELECT 1 FROM sessions WHERE ended_at IS NULL AND "
           "COALESCE(last_activity_at, started_at) >= ? AND ("
           + " OR ".join(["cwd LIKE ?"] * len(pats)) + ") LIMIT 1")
    for db in dbs:
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                if conn.execute(sql, [cut, *pats]).fetchone():
                    return False  # 活会话在飞 → 不静默
            finally:
                conn.close()
        except sqlite3.Error:  # noqa: swallow（单库锁/坏行：该库证不了活，其余库仍可证；全证不了=静默放行，daemon 单循环下无并发重派风险）
            continue
    return True


#: 缺省接线：内置探针（测试可显式置 None 关闸，或注入 stub）。
SESSION_QUIESCENT = _default_session_quiescent


def _flow_rounds(name: str) -> int:
    """flow.* 轮数预算（面板覆盖 ⇒ SAFE_FALLBACK ⇒ runner.DEFAULTS 同数字）。"""
    v = (_limits_safe().get("flow") or {}).get(name)
    if v is None:
        from agent_stack.flow.runner import DEFAULTS
        v = DEFAULTS.get(name, 3)
    return int(v)


# ── UnitContext（签名=任务书逐字）────────────────────────────
@dataclass
class UnitContext:
    """一个容器单元的推进上下文。llm/clock 全部注入（测试剧本化）。"""

    store: TopicStore
    bb: Blackboard
    root: str            # 根 Topic 名
    unit: str            # 本容器 Topic 名
    depth: int
    llm: Any             # 注入（FakeLLM 可替）；生产为 agent_stack.llm
    clock: Any = None    # FakeClock 注入点


def _root_of(store: TopicStore, unit: str) -> str:
    """沿 parent 链走到根（parent 存 topic 名；最多 8 层防环）。"""
    cur = unit
    for _ in range(8):
        t = store.load(cur)
        parent = str(t.parent or "").strip()
        if not parent or parent == cur or not store.exists(parent):
            return cur
        cur = parent
    return cur


def default_context(unit: str, store: TopicStore | None = None,
                    llm: Any = None, clock: Any = None) -> UnitContext:
    """step/run_once 的缺省上下文工厂。

    llm 缺省 = ``agent_stack.llm`` 兼容壳（整模块替换的 gateways.model——
    测试里替换 ``gateways.model.complete_json`` 即同时接管本模块与会话层）；
    clock 缺省 = ports.clock 当前默认实现（wiring test profile = FakeClock）。
    """
    store = store or TopicStore()
    t = store.load(unit)
    if clock is None:
        clock = getattr(PCLOCK, "_default", None)  # 端口层唯一实例位（只读）
    if llm is None:
        from agent_stack import llm as _llm
        llm = _llm
    return UnitContext(store=store, bb=Blackboard(store.dir(unit)),
                       root=_root_of(store, unit), unit=unit,
                       depth=int(t.depth or 0), llm=llm, clock=clock)


# ── 计划文件读写（原子写统一走 store/jsonio）────────────────
def _read_plan(store: TopicStore, unit: str) -> dict | None:
    d = read_json(store.dir(unit) / PLAN_FILE, None)
    return d if isinstance(d, dict) else None


def _write_plan(store: TopicStore, unit: str, plan: dict) -> None:
    atomic_json(store.dir(unit) / PLAN_FILE, plan)


def _event(store: TopicStore, unit: str, ev: dict) -> None:
    store.append_event(unit, {"event": "unit." + str(ev.get("event", "note")),
                              **{k: v for k, v in ev.items() if k != "event"}})


def _cas(store: TopicStore, unit: str, expected: str, to: str,
         **extra) -> dict:
    """唯一相位推进口：transition_topic CAS + 审计事件。"""
    meta = store.transition_topic(unit, expected, to, **extra)
    store.append_event(unit, {"event": "unit.phase", "from": expected,
                              "to": to, "rev": int(meta.get("rev") or 0)})
    return meta


def _now_ts() -> str:
    return PCLOCK.now().strftime("%Y-%m-%d %H:%M:%S")


# ── 计划形状与结构闸（纯程序，零 LLM）────────────────────────
def _plan_shape(plan: dict) -> tuple[list[dict], list[dict], list[str]]:
    """宽容提取 (units, artifacts, requirement_ids)。坏形状按空算（闸兜底）。"""
    sk = plan.get("skeleton") if isinstance(plan.get("skeleton"), dict) else {}
    arts = sk.get("artifacts") if isinstance(sk, dict) else None
    arts = [a for a in (arts or []) if isinstance(a, dict)]
    units = [u for u in (plan.get("units") or []) if isinstance(u, dict)]
    reqs: list[str] = []
    for r in (plan.get("requirements") or []):
        if isinstance(r, str) and r.strip():
            reqs.append(r.strip())
        elif isinstance(r, dict) and str(r.get("id") or "").strip():
            reqs.append(str(r["id"]).strip())
    return units, arts, reqs


def _unit_wave(units: list[dict], name: str, seen: frozenset = frozenset()) \
        -> int:
    """依赖深度（波次号）：depends_on 链最长层数。环返回 0（DAG 闸另判）。"""
    if name in seen:
        return 0
    seen = seen | {name}
    for u in units:
        if str(u.get("name") or "") != name:
            continue
        deps = [str(d) for d in (u.get("depends_on") or []) if str(d).strip()]
        if not deps:
            return 0
        return 1 + max((_unit_wave(units, d, seen) for d in deps), default=0)
    return 0


def gate_skeleton(plan: dict, max_total_units: int, *,
                  depth: int = 0, depth_cap: int = 0) -> list[str]:
    """结构闸（任务书四件套 + max_total_units + 树深；纯程序、违规码稳定）。

      skeleton.empty / skeleton.no_units
      skeleton.artifact_shape.<code>       骨架条目形状（写者从严，AG 校验）
      skeleton.dag_cycle.<ids>             骨架 artifact DAG 有环
      skeleton.write_set_overlap.<a|b>     兄弟写集相交（plan_check 复用）
      skeleton.requirement_uncovered.<id>  需求未被任何 artifact.satisfies 覆盖
      skeleton.cohesion.<unit>.<code>      U2 cohesion_check 违规
      skeleton.max_total_units.<n>.<cap>   总单元数超预算
      skeleton.depth_exceeded.<child_depth>.<cap>
                                  topic 类单元会具象化为独立子容器，树深
                                  （unit.max_depth，owner 拍板）必须在此拦：
                                  2026-11-21 实弹审计——expanding 具象化路径
                                  此前无闸，弱规划器层层声明 topic 子容器，
                                  25h 内 95 个子容器深 6 层（GitProfile 子树）。
                                  depth=当前容器深，depth_cap=树根拍板上限；
                                  depth_cap<=0 关闭此闸（老调用兼容）。
    """
    bad: list[str] = []
    units, arts, reqs = _plan_shape(plan)
    if not arts:
        bad.append("skeleton.empty")
    if not units:
        bad.append("skeleton.no_units")
    if arts:
        # version 由 write_skeleton 落盘时分配，形状闸按 v1 校验条目
        for v in AG._validate_skeleton({"version": 1, "artifacts": arts}):
            bad.append("skeleton.artifact_shape." + v)
        # DAG 无环（Kahn；只认已知 id 的边，未知 dep 不参与环判定）
        ids = {str(a.get("id") or "") for a in arts}
        indeg = {i: 0 for i in ids}
        adj: dict[str, list[str]] = {i: [] for i in ids}
        for a in arts:
            aid = str(a.get("id") or "")
            for d in (a.get("depends_on") or []):
                d = str(d)
                if d in indeg:
                    indeg[aid] += 1
                    adj[d].append(aid)
        frontier = [i for i, n in indeg.items() if n == 0]
        seen = 0
        while frontier:
            nxt: list[str] = []
            for nd in frontier:
                seen += 1
                for m in adj[nd]:
                    indeg[m] -= 1
                    if indeg[m] == 0:
                        nxt.append(m)
            frontier = nxt
        if seen != len(ids):
            cyc = sorted(i for i, n in indeg.items() if n > 0)
            bad.append("skeleton.dag_cycle." + ".".join(cyc[:6]))
    # 兄弟写集两两不相交（复用 plan_check.write_set_intersect，同一口径）
    for i in range(len(units)):
        for j in range(i + 1, len(units)):
            a, b = units[i], units[j]
            if write_set_intersect(list(a.get("write_set") or []),
                                   list(b.get("write_set") or [])):
                bad.append("skeleton.write_set_overlap."
                           + str(a.get("name") or i) + "|"
                           + str(b.get("name") or j))
    # 需求覆盖
    covered: set[str] = set()
    for a in arts:
        for s in (a.get("satisfies") or []):
            if str(s).strip():
                covered.add(str(s).strip())
    for r in reqs:
        if r not in covered:
            bad.append("skeleton.requirement_uncovered." + r)
    # 逐单元 U2 cohesion_check（siblings = 其余单元）
    for i, u in enumerate(units):
        siblings = [x for j, x in enumerate(units) if j != i]
        for v in cohesion_check(u, siblings):
            bad.append("skeleton.cohesion." + str(u.get("name") or i) + "." + v)
    # 总单元数闸（B0b SAFE_FALLBACK 出厂 40）
    if max_total_units > 0 and len(units) > max_total_units:
        bad.append(f"skeleton.max_total_units.{len(units)}.{max_total_units}")
    # 树深闸（2026-11-21 实弹审计补）：topic 类单元被 _create_children
    # 具象化为独立子容器（depth=ctx.depth+1），与 workstream 叶（留在本
    # 容器内执行）语义不同——超深的 topic 子容器等于给递归开无底洞。
    # 拦在结构闸=规划/replan 两条路都过这道，重规划拿违规码自纠。
    if depth_cap > 0 and int(depth) + 1 > int(depth_cap):
        deep = [str(u.get("name") or i) for i, u in enumerate(units)
                if str(u.get("unit_kind") or "") == "topic"]
        if deep:
            bad.append(f"skeleton.depth_exceeded.{int(depth) + 1}."
                       f"{int(depth_cap)}")
    return bad


def _derive_edges(units: list[dict], arts: list[dict],
                  container_uid: str) -> list[dict]:
    """cross-unit 边 → 契约 key 三元组（确定性派生，落 plan 账）。

    provider = cross-unit artifact 的 producer（须是本容器单元）；
    consumer = depends_on 含 producer 的单元，无则容器自身（汇总消费）。
    interface_name 取 provider 单元的 contract_key（str）；缺省用 artifact id。
    """
    by_name = {str(u.get("name") or ""): u for u in units}
    edges: list[dict] = []
    seen_keys: set[str] = set()
    for a in arts:
        if str(a.get("scope") or "") != "cross-unit":
            continue
        pname = str(a.get("producer") or "")
        p = by_name.get(pname)
        if p is None:
            continue  # producer 是容器自身：无双边契约
        consumers = [u for n, u in by_name.items()
                     if n != pname
                     and pname in [str(d) for d in (u.get("depends_on") or [])]]
        if not consumers:
            consumers = [None]  # 容器自身为 consumer
        for c in consumers:
            iface = p.get("contract_key")
            iface = iface if isinstance(iface, str) and iface.strip() \
                else str(a.get("id") or "")
            c_uid = str((c or {}).get("unit_id") or "") or container_uid
            c_name = str((c or {}).get("name") or "") or "<container>"
            key = AG.contract_key(provider_id=str(p.get("unit_id") or ""),
                                  consumer_id=c_uid, interface_name=iface)
            ksig = json.dumps(key, sort_keys=True, ensure_ascii=False)
            if ksig in seen_keys:
                continue
            seen_keys.add(ksig)
            edges.append({"key": key, "interface_name": iface,
                          "provider": pname,
                          "provider_uid": str(p.get("unit_id") or ""),
                          "consumer": c_name, "consumer_uid": c_uid,
                          "artifact": str(a.get("id") or "")})
    return edges


def _acceptance_cmds(unit: dict) -> list[str]:
    """unit.acceptance → Workstream.verify_commands（str 直用；dict 取 cmd）。"""
    out: list[str] = []
    acc = unit.get("acceptance")
    items = acc if isinstance(acc, (list, tuple)) else \
        ([acc] if isinstance(acc, str) and acc.strip() else [])
    for a in items:
        if isinstance(a, str) and a.strip():
            out.append(a.strip())
        elif isinstance(a, dict) and str(a.get("cmd") or "").strip():
            out.append(str(a["cmd"]).strip())
    return out


def _ws_id(name: str, taken: set[str]) -> str:
    """单元名 → workstream id（派发账文件名要求 [A-Za-z0-9._-]、字母数字开头）。"""
    s = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in str(name))
    s = s.strip("-.") or "unit"
    if not s[0].isalnum():
        s = "u" + s
    base, i = s, 1
    while s in taken:
        i += 1
        s = f"{base}-{i}"
    return s


# ── 相位 handler ────────────────────────────────────────────
def _h_received(ctx: UnitContext) -> tuple[str, str]:
    """received → skeleton_planning（无 LLM）。根容器在此盖 B0b 字段首戳。"""
    store, unit = ctx.store, ctx.unit
    t = store.load(unit)
    ul = unit_limits()
    uid = t.unit_id or uuid.uuid4().hex
    extra: dict = {"unit_id": uid, "unit_kind": "container",
                   "depth": int(t.depth or 0),
                   "root_topic_id": t.root_topic_id or uid}
    if not t.parent and int(t.depth or 0) == 0:
        # 仅根容器落预算账（子容器的预算随创建时字段盖章带入）
        from agent_stack.limits import unit_budget
        extra["budget"] = unit_budget(ul)
    _cas(store, unit, TopicPhase.RECEIVED.value,
         TopicPhase.SKELETON_PLANNING.value, **extra)
    return FlowAction.ADVANCE.value, "容器受理：进入骨架规划"


def _tail_replan(ctx: UnitContext, failed_list: list[dict],
                 human_directive: str = "") -> tuple[bool, str]:
    """L2 replan（升级闭环补全，B4 深升级）：策略错 → 尾 planner 重拆。

    触发：tail 失败清单非空 **或人工要求再调一轮**（质量驱动迭代，
    human_directive 非空——2026-11-21 用户口径"一次不一定能做到最好，
    可能要反复调整"）∧ 升级预算未尽 ∧ promotion 未能消解。三闸：
    ①新颖闸 plan_fingerprint ∉ plan_fp_history（防 A→B→A ping-pong）
    ②结构闸 gate_skeleton（与骨架同门槛，规格 §5.7 收敛闸）
    ③预算闸 total_units（只计新增单元；复用叶沿用旧账）。
    接受 = escalation_round+1 + fp 入史 + 非复用旧叶退役（非终态 CAS
    CANCELLED；名册 retire superseded_by=replan；**成功旧叶不动**——其
    交付仍有效，只是不再被 join 等待）+ 复用叶继承 unit_id（name/goal/
    write_set 与旧 succeeded 叶全等 → _create_children 幂等跳过，避免
    交付包重登记）+ 新叶落册 + 骨架版本 bump + CAS tail_planning→
    expanding。拒绝 → 留痕后落如实记账（partial/failed），不重试烧额度。
    """
    from agent_stack.flow import escalation as ESC
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    t = store.load(unit)
    left_replan, _left_repair = ESC.escalation_budget_left(t)
    if left_replan <= 0:
        return False, "escalation 耗尽"
    cap_units = int(unit_limits().get("max_total_units") or 0)
    old_rows = store.load_workstreams(unit)
    old_summary = "; ".join(f"{w.part or w.id}({w.state})"
                            for w in old_rows[:6])
    fails = "; ".join(str(f.get("note") or f.get("id"))[:120]
                      for f in failed_list[:6])
    _human = str(human_directive or "").strip()
    _human_block = ""
    if _human:
        _human_block = ("\n\n人工要求再调一轮（必须遵照，本轮迭代的改进方向）：\n- "
                        + _human.replace("; ", "\n- ")[:1200]
                        + "\n（本轮由人工迭代指令触发——即使上一轮全部成功，"
                        "也要按上面的方向调整分解与产出。）")
    try:
        plan = ctx.llm.complete_json(
            "你是 tail planner（replan）。容器目标：\n" + str(t.goal or "")[:4000]
            + "\n\n上一轮分解失败在：\n- " + fails.replace("; ", "\n- ")[:1200]
            + _human_block
            + "\n旧子单元：" + old_summary
            + f"\n\n预算：子单元总数 ≤ {cap_units or '未配置（0 拒拆）'}\n"
            + "【输出形状示例（结构参考——照此 JSON 形状输出，内容换成项目实际）】\n"
            + _PLAN_FEWSHOT + "\n"
            "这是**重拆（replan）**：目标不变，分解策略必须变（与历史计划"
            "不同构，否则被新颖闸拒收）。已经成功交付的子单元可以原样保留"
            "（name/goal/write_set 与旧成功叶完全一致即复用）。\n"
            "词表（逐字使用）：artifact.kind ∈ "
            f"{list(AG.ARTIFACT_KINDS)}；artifact.scope ∈ {list(AG.SKELETON_SCOPES)}"
            "；unit.unit_kind ∈ ['workstream','topic']。每个 unit 必填："
            "contract_key、acceptance（可独立验收命令列表）、"
            "irreducible_reason、write_set（兄弟不相交、禁 ../ 与绝对路径）。\n"
            "返回 JSON：{skeleton:{artifacts:[{id,producer,kind,depends_on,"
            "write_set,satisfies,scope}]}，units:[{unit_kind:'workstream'|"
            "'topic',name,goal,contract_key,acceptance,write_set,"
            "irreducible_reason,depends_on}]，requirements:[…]}",
            kind="plan", agent="planner")
    except Exception as exc:  # noqa: BLE001  # noqa: infra——上游没答不烧轮数
        _event(store, unit, {"event": "replan.llm_error",
                             "why": f"{type(exc).__name__}: {exc}"[:160]})
        return False, "replan 模型没答成（infra）"
    if not isinstance(plan, dict) or not (plan.get("units") or []):
        _event(store, unit, {"event": "replan.rejected", "why": "empty_plan"})
        return False, "replan 空计划"
    # ① 新颖闸：与历史计划同构 = 策略没变 = 拒（防 ping-pong）
    fp = ESC.plan_fingerprint(plan.get("units") or [])
    if fp in (t.plan_fp_history or []):
        _event(store, unit, {"event": "replan.rejected",
                             "why": "no_strategy_change", "fp": fp[:16]})
        return False, "no_strategy_change（新颖闸）"
    # ② 结构闸（同骨架门槛；树深闸与规划路径同口径——replan 也不能
    # 在深度到顶后继续声明 topic 子容器开无底洞）
    cap = int(unit_limits().get("max_total_units") or 0)
    bad = gate_skeleton(plan, cap,
                        depth=int(ctx.depth or 0),
                        depth_cap=_tree_depth_cap(store, unit))
    if bad:
        _event(store, unit, {"event": "replan.rejected",
                             "why": "skeleton_gate", "violations": bad[:6]})
        return False, "skeleton_gate:" + "；".join(bad[:2])
    # ③ 复用映射 + 预算闸（只计新增）
    units, arts, reqs = _plan_shape(plan)
    carry: dict[str, dict] = {}
    for u in units:
        match = next((w for w in old_rows
                      if w.state == WorkstreamState.SUCCEEDED.value
                      and not str(w.promoted_to_topic_id or "")
                      and str(w.part or "") == str(u.get("name") or "")
                      and str(w.goal or "") == str(u.get("goal") or "")
                      and sorted(str(x) for x in (w.write_set or []))
                      == sorted(str(x) for x in (u.get("write_set") or []))),
                     None)
        if match is not None:
            u["unit_id"] = str(match.unit_id or "")
            carry[str(u.get("name") or "")] = {"ws_id": str(match.id),
                                               "unit_id": str(match.unit_id or "")}
    # topic 类单元复用：同名同 goal 且已 closed 的现役子容器 → 继承
    # unit_id（_create_children 幂等跳过，已关闭容器不被重置）。
    # 未携带的 topic 撞现存 topic → name_collision 拒（fail-closed：
    # store.create 撞名会重置已关闭容器——S4 实锤隔离连锁）。
    for u in units:
        if str(u.get("unit_kind") or "") != "topic":
            continue
        nm = str(u.get("name") or "")
        if not nm or store.exists(nm):
            continue
        u["unit_id"] = uuid.uuid4().hex
    for u in units:
        if str(u.get("unit_kind") or "") != "topic":
            continue
        nm = str(u.get("name") or "")
        if nm in carry or not store.exists(nm):
            continue
        old_child = store.load(nm)
        if str(old_child.goal or "") == str(u.get("goal") or "")                 and old_child.phase == "closed":
            u["unit_id"] = str(old_child.unit_id or "")
            carry[nm] = {"ws_id": nm, "unit_id": str(old_child.unit_id or "")}
    for u in units:
        if str(u.get("unit_kind") or "") == "topic":
            nm = str(u.get("name") or "")
            if nm not in carry and nm and store.exists(nm):
                _event(store, unit, {"event": "replan.rejected",
                                     "why": "name_collision", "name": nm[:60]})
                return False, "name_collision:" + nm[:40]
    fresh = [u for u in units
             if str(u.get("name") or "") not in carry]
    if cap and len(fresh) + int(t.total_units or 0) > cap:
        _event(store, unit, {"event": "replan.rejected", "why": "unit_cap"})
        return False, "unit_cap（预算闸）"
    # ── 接受：升级账本 + 退役 + 落册 + 回 expanding ──
    fp_history = list(t.plan_fp_history or []) + [fp]
    carried_ws = {c["ws_id"] for c in carry.values()}
    for w in old_rows:
        if str(w.id) in carried_ws:
            continue  # 复用叶：行与名册都保留（join 继续等它，交付仍有效）
        if w.state not in WorkstreamState.terminal():
            try:
                store.transition_workstream(unit, w.id, str(w.state),
                                            WorkstreamState.CANCELLED.value,
                                            evidence="superseded by replan")
            except Exception:  # noqa: BLE001  # noqa: swallow（CAS 冲突跳过该行：名册退役兜底）
                pass
        try:
            store.roster_retire(unit, str(w.unit_id or ""),
                                superseded_by="replan")
        except Exception:  # noqa: BLE001  # noqa: swallow（名册条目缺失：跳过退役不阻塞接受）
            pass
    rec = bb.write_skeleton({"artifacts": [
        {k: a.get(k) for k in ("id", "producer", "kind", "depends_on",
                               "write_set", "satisfies", "scope")}
        for a in (plan.get("skeleton") or {}).get("artifacts") or []]})
    sk_ver = int(rec.get("version") or 1)
    sk_sha = str(rec.get("sha256") or "")
    for u in units:
        if not str(u.get("unit_id") or ""):
            u["unit_id"] = uuid.uuid4().hex
    edges = _derive_edges(units, arts, str(t.unit_id or ""))
    explorers = sorted({e["provider"] for e in edges if e["provider"]}
                       | {e["consumer"] for e in edges
                          if e["consumer"] != "<container>"})
    made = _create_children(ctx, units, explorers)
    _write_plan(store, unit, {
        "version": int((_read_plan(store, unit) or {}).get("version") or 1) + 1,
        "skeleton_version": sk_ver, "skeleton_hash": sk_sha,
        "requirements": reqs,
        "units": [{k: u.get(k) for k in ("unit_kind", "name", "goal",
                                         "contract_key", "acceptance",
                                         "write_set", "irreducible_reason",
                                         "depends_on", "unit_id", "reuse")}
                  for u in units],
        "edges": edges, "explorers": explorers,
        "children": made["children"],
        "dispatch_seq": int((_read_plan(store, unit) or {})
                            .get("dispatch_seq") or 0),
        "replan": {"fp": fp[:16], "carried": len(carry),
                   "failed_note": fails[:160]},
    })
    t1 = store.load(unit)
    _cas(store, unit, TopicPhase.TAIL_PLANNING.value,
         TopicPhase.EXPANDING.value,
         escalation_round=int(t1.escalation_round or 0) + 1,
         plan_fp_history=fp_history,
         children=made["children"], skeleton_version=sk_ver,
         skeleton_hash=sk_sha,
         total_units=len(fresh) + int(t1.total_units or 0))
    _event(store, unit, {"event": "replan.accepted", "fp": fp[:16],
                         "carried": len(carry), "new": len(fresh),
                         "failed_note": fails[:120]})
    return True, f"replan 接受（复用 {len(carry)} 新增 {len(fresh)}）"


# 素材缺失确定性警告（2026-11-21 内容级审计）：执行者没有探索材料时的
# 送达文本——实弹实锤（profile-content articles 叶）：rescue 直派无素材
# → 执行者凭空虚构外链（dev.to/example 实为陌生人主页）。素材
# 有无是程序可判的（digest 文件在不在），警告文本在此钉死，测试面断言。
_MATERIAL_WARNING = (
    "\n\n⚠ 素材缺失警告（material_warning）：本单元没有探索材料"
    "（digest 缺失）。产物中的事实性声明（外链/用户名/数字/统计/"
    "引用/能力宣称）只许写你能当场实测核对的（curl/wc/ls 都算）；"
    "需要外部事实才能做好的部分直接写 `BLOCKED: 缺素材 <缺什么>`"
    "——精美但虚构会被判造假，朴素但真实的才算交付。")

# digest 全文指针（2026-11-21 会话可见性审计）：digest 是截断版——探索者
# 写在自己工作树根的 research.md 是全文。会话切换后会话内容不可见、文件
# 可见，指针让执行者知道两处全量落点：黑板归档（归一入口，一定存在）与
# 探索者工作树（D8 盖戳树，research.md 在其根）。
_DIGEST_FULLTEXT_PTR = ("（以上为截断版。完整探索原文两处落点，直接读："
                        "①黑板归档 {archive}；②探索者工作树根 {tree}/research.md）")


# 计划 prompt 的形状示例（few-shot）：已通过 gate_skeleton 验证（改示例
# 必须重跑该验证）。topic 类单元=子容器（两层递归示范），workstream=叶子。
_PLAN_FEWSHOT = json.dumps({
    "skeleton": {"artifacts": [
        {"id": "a-auth", "producer": "auth-svc", "kind": "doc",
         "depends_on": [], "write_set": ["services/auth/"],
         "satisfies": ["req-auth"], "scope": "cross-unit"},
        {"id": "a-panel", "producer": "panel-ui", "kind": "doc",
         "depends_on": ["a-auth"], "write_set": ["services/panel/"],
         "satisfies": ["req-panel"], "scope": "cross-unit"},
        {"id": "a-doc", "producer": "doc-w", "kind": "doc",
         "depends_on": ["a-auth"], "write_set": ["docs/deploy.md"],
         "satisfies": ["req-doc"], "scope": "internal"}]},
    "units": [
        {"unit_kind": "topic", "name": "auth-svc",
         "goal": "OIDC Provider 服务子系统（authlib 承载协议，胶水层自研）",
         "contract_key": "iface-auth",
         "acceptance": ["curl -fsS http://localhost:8080/.well-known/openid-configuration"],
         "write_set": ["services/auth/"],
         "reuse": {"source": "library", "name": "authlib",
                   "use": "授权码+PKCE/JWKS/JWT 签发用 authlib，存储用 sqlite3；自研仅路由装配与配置胶水"},
         "irreducible_reason": "协议主体有现成库（authlib）；自研部分仅胶水，不可再分",
         "depends_on": []},
        {"unit_kind": "workstream", "name": "panel-ui",
         "goal": "Web 管理面板（消费 auth-svc 的认证）",
         "contract_key": "iface-panel",
         "acceptance": ["python3 -m pytest services/panel/test_panel.py -v"],
         "write_set": ["services/panel/"],
         "irreducible_reason": "纯前端单页",
         "depends_on": ["auth-svc"]},
        {"unit_kind": "workstream", "name": "doc-w",
         "goal": "部署与运维文档", "contract_key": "iface-doc",
         "acceptance": ["test -f docs/deploy.md"],
         "write_set": ["docs/deploy.md"],
         "irreducible_reason": "单文档", "depends_on": ["auth-svc"]}],
    "requirements": ["req-auth", "req-panel", "req-doc"]},
    ensure_ascii=False)


def _h_skeleton_planning(ctx: UnitContext) -> tuple[str, str]:
    """骨架规划：head planner 一次 plan → 结构闸（纯程序）→ 落骨架 + 子单元。

    拒绝计 plan_rounds（meta rounds），耗尽 → quarantined
    （degraded=["skeleton_gate"]）。过 → bb.write_skeleton + 子单元落 store
    （workstream 行 / 子 topic）+ roster_add（unit_id=uuid4().hex）→ expanding。
    """
    store, unit = ctx.store, ctx.unit
    t = store.load(unit)
    cap_units = int(unit_limits().get("max_total_units") or 0)
    plan = _read_plan(store, unit)
    # 拒绝反馈回路（2026-11-18 实弹教训）：上一版被结构闸拒过的条目原样
    # 喂回，否则同 prompt 重试大概率同错连拒三轮→隔离（经典引擎的
    # 「上一版被拒，必须修正」同款纪律）。
    reject_p = store.dir(unit) / "unit_reject.json"
    if plan is None:
        fb = ""
        if reject_p.is_file():
            try:
                rj = json.loads(reject_p.read_text(encoding="utf-8"))
                fb = ("\n\n上一版骨架被结构闸拒绝（必须逐条修正，不要再犯）：\n- "
                      + "\n- ".join(str(x) for x in (rj.get("violations") or [])[:10])
                      + "\n\n词法提醒：requirements 必须是短需求 id（如 req-auth），"
                        "不是规则/指令句子——把提示词规则抄进 requirements、或不输出 "
                        "units 都会被拒；violation 码 requirement_uncovered.<x> 表示 "
                        "需求 id <x> 没有任何 artifact 的 satisfies 覆盖（artifact 的 "
                        "satisfies 要引用同一 id）。")
                if any("depth_exceeded" in str(x)
                       for x in (rj.get("violations") or [])):
                    fb += ("\n\n深度提醒：violation 码 depth_exceeded."
                           "<child_depth>.<cap> 表示本容器深度已到上限，"
                           "不再允许 unit_kind='topic' 的子单元（它们会另开"
                           "子容器继续加深）——把这类单元改成 unit_kind="
                           "'workstream'（本容器内自己执行，需给出自己的 "
                           "write_set 与 acceptance）或直接删除。")
            except Exception:  # noqa: BLE001  # noqa: swallow（反馈文件坏了当没有）
                fb = ""
        try:
            plan = ctx.llm.complete_json(
                "你是 head planner。容器目标：\n" + str(t.goal or "")[:4000]
                + f"\n\n预算：子单元总数 ≤ {cap_units or '未配置（0 拒拆）'}\n"
            + "【输出形状示例（结构参考——照此 JSON 形状输出，内容换成项目实际）】\n"
            + _PLAN_FEWSHOT + "\n"
                "复用优先（铁律，从规划就定死）：拆分前先问『这活有没有现成的』——"
                "成熟库/开源项目/系统工具/已装 skill/本仓库既有模块。每个 unit"
                " 可带可选字段 reuse:{source:'library|project|tool|skill|repo',"
                " name:'具体名称', use:'怎么引入（包名/仓库/命令/调用方式）'}；"
                "写 reuse 的单元 write_set 通常只剩胶水/集成/配置文件；"
                "决定自研时 irreducible_reason 必须说明为什么现成的不可用"
                "（无维护/许可证/性能不可接受/需深度定制——『不知道有现成的』"
                "不是理由）。acceptance 尽量是行为验收（跑测试/起服务/调接口），"
                "纯 `test -f` 只许用于纯文档单元。\n"
                "词表（逐字使用，越词表即拒）：artifact.kind ∈ "
                f"{list(AG.ARTIFACT_KINDS)}；artifact.scope ∈ {list(AG.SKELETON_SCOPES)}"
                "（同容器内工件=internal，跨单元消费=cross-unit）；unit.unit_kind ∈"
                " ['workstream','topic']。每个 unit 必填：contract_key（对外契约名）、"
                "acceptance（本单元可独立验收的命令列表）、irreducible_reason（不可再分"
                "理由一句话）、write_set（本单元要写的相对路径，兄弟之间不得相交、"
                "禁 ../ 与绝对路径）。\n"
                "返回 JSON：{skeleton:{artifacts:[{id,producer,kind,depends_on,"
                "write_set,satisfies,scope}]}，units:[{unit_kind:'workstream'|"
                "'topic',name,goal,contract_key,acceptance,write_set,"
                "irreducible_reason,depends_on,reuse:{source,name,use}}]，"
                "requirements:[…]}"
                + fb,
                kind="plan", agent="planner")
        except Exception as exc:  # noqa: BLE001  # noqa: infra——上游没答不烧轮数
            _event(store, unit, {"event": "skeleton.plan.llm_error",
                                 "why": f"{type(exc).__name__}: {exc}"[:200]})
            return FlowAction.STAY.value, "规划模型没答成（infra，不烧轮数）"
    if not isinstance(plan, dict):
        plan = {}
    bad = gate_skeleton(plan, cap_units,
                        depth=int(ctx.depth or 0),
                        depth_cap=_tree_depth_cap(store, unit))
    if bad:
        n = store.bump_round(unit, "plan_rounds")
        cap = _flow_rounds("plan_rounds")
        _event(store, unit, {"event": "skeleton.gate.rejected",
                             "violations": bad[:10], "round": n})
        if n >= cap:
            _cas(store, unit, TopicPhase.SKELETON_PLANNING.value,
                 TopicPhase.QUARANTINED.value,
                 degraded=["skeleton_gate"],
                 quarantine_reason="结构闸连续拒绝：" + "；".join(bad[:3])[:280])
            return FlowAction.ABORT.value, f"结构闸 {n} 轮未过，隔离"
        atomic_json(reject_p, {"violations": bad[:10], "round": n})
        return FlowAction.STAY.value, \
            "结构闸拒绝（" + "；".join(bad[:3])[:200] + ")"

    units, arts, reqs = _plan_shape(plan)
    reject_p.unlink(missing_ok=True)  # 过闸清反馈（下次 re-plan 不带旧账）
    # 先盖 unit_id（契约边三元组与名册都要用）
    for u in units:
        if not str(u.get("unit_id") or ""):
            u["unit_id"] = uuid.uuid4().hex
    edges = _derive_edges(units, arts, str(t.unit_id or ""))
    explorers = sorted({e["provider"] for e in edges if e["provider"]}
                       | {e["consumer"] for e in edges
                          if e["consumer"] != "<container>"})

    rec = ctx.bb.write_skeleton({"artifacts": [
        {k: a.get(k) for k in ("id", "producer", "kind", "depends_on",
                               "write_set", "satisfies", "scope")}
        for a in arts]})
    sk_ver = int(rec.get("version") or 1)
    sk_sha = str(rec.get("sha256") or "")

    # 验收强度信号（2026-11-21 第一性审计）：existence/none/mixed 的单元
    # = "能用"未被运行级判据覆盖——事件只挑信号：有弱项才发。弱项同时经
    # 检查者材料（workstream.material 弱验收提示）与 manifest.verify
    # （交付包）两路透出；不硬拒——纯文档单元 existence 合法，硬拒会让
    # 弱模型死循环。
    _weak = [{"name": str(u.get("name") or ""),
              "strength": ACCEPTANCE.acceptance_strength(u.get("acceptance"))}
             for u in units]
    _weak = [x for x in _weak if x["strength"] in ("existence", "none", "mixed")]
    if _weak:
        _event(store, unit, {"event": "acceptance.strength", "weak": _weak[:8]})
    made = _create_children(ctx, units, explorers)
    children = made["children"]

    _write_plan(store, unit, {
        "version": 1, "skeleton_version": sk_ver, "skeleton_hash": sk_sha,
        "requirements": reqs,
        "units": [{k: u.get(k) for k in ("unit_kind", "name", "goal",
                                         "contract_key", "acceptance",
                                         "write_set", "irreducible_reason",
                                         "depends_on", "unit_id", "reuse")}
                  for u in units],
        "edges": edges, "explorers": explorers,
        "children": children,
        "dispatch_seq": int((_read_plan(store, unit) or {})
                            .get("dispatch_seq") or 0),
    })
    _cas(store, unit, TopicPhase.SKELETON_PLANNING.value,
         TopicPhase.EXPANDING.value,
         children=children, skeleton_version=sk_ver, skeleton_hash=sk_sha,
         total_units=len(units) + int(t.total_units or 0))
    return FlowAction.ADVANCE.value, (
        f"骨架 v{sk_ver} 落账，{len(units)} 个子单元入册"
        + ("（重入续装）" if made["reused"] else ""))


def _create_children(ctx: UnitContext, units: list[dict],
                     explorers: list[str]) -> dict:
    """子单元落 store。workstream → save_workstreams 行；topic → create+盖章。

    幂等：unit_plan.json 已登记过的 unit（重入续装）不再重复创建/入册。
    返回 {"children": [子 topic 名清单], "reused": bool}。
    """
    store, unit = ctx.store, ctx.unit
    # 树深保险带（2026-11-21 实弹审计补，独立负向）：结构闸已拦超深 topic
    # 子容器，但具象化是 store.create 的**唯一闸门值**——任何绕过结构闸的
    # 路径（未来 replan 变体/手工计划注入）到这里还能开无底洞。超深 topic
    # 单元就地过滤（plan 写回同一份列表对象，账实一致）+ 事件留痕，绝不
    # 静默：审计必须能从事件流数出"拦了几个"。
    _cap0 = _tree_depth_cap(store, unit)
    if _cap0 > 0 and int(ctx.depth or 0) + 1 > _cap0 \
            and any(str(u.get("unit_kind") or "") == "topic" for u in units):
        _event(store, unit, {"event": "expand.depth_capped",
                             "child_depth": int(ctx.depth or 0) + 1,
                             "cap": _cap0,
                             "names": [str(u.get("name") or "")[:40] for u in units
                                       if str(u.get("unit_kind") or "") == "topic"][:8]})
        units[:] = [u for u in units
                    if str(u.get("unit_kind") or "") != "topic"]
    prev = _read_plan(store, unit) or {}
    known_uids = {str(u.get("unit_id") or "") for u in (prev.get("units") or [])
                  if u.get("unit_id")}
    rows = store.load_workstreams(unit)
    taken = {w.id for w in rows}
    used_seq = len(store.roster_join_set(unit))
    children = [c for c in (prev.get("children") or [])
                if isinstance(c, str) and c]
    reused = False
    ws_new: list[Workstream] = []
    name_to_id: dict[str, str] = {}
    for u in units:
        uid = str(u.get("unit_id") or "")
        name = str(u.get("name") or "").strip() or "unit"
        kind = str(u.get("unit_kind") or "workstream")
        if uid in known_uids:
            reused = True
            continue
        wave = _unit_wave(units, name)
        store.roster_add(unit, {"unit_id": uid, "unit_kind": kind,
                                "required_for_join": True,
                                "order_key": f"w{max(wave, 0):02d}",
                                "created_seq": used_seq})
        used_seq += 1
        if kind == "topic":
            child = store.create(name, str(u.get("goal") or ""),
                                 tag_for("autonomous",
                                         submitted_by=f"unit:{unit}"))
            # 字段盖章（**非相位推进**：phase 值不变仍 received；子容器的
            # 相位推进由它自己的 step 经 CAS 完成）。
            root_t = store.load(ctx.root)
            store.set_phase(child.name, TopicPhase.RECEIVED.value,
                            parent=unit, depth=int(ctx.depth) + 1,
                            unit_kind="topic", unit_id=uid,
                            root_topic_id=str(root_t.unit_id or ""))
            children.append(child.name)
            name_to_id[name] = child.name
        else:
            wid = _ws_id(name, taken)
            taken.add(wid)
            name_to_id[name] = wid
            deps = [name_to_id[str(d).strip()]
                    for d in (u.get("depends_on") or [])
                    if str(d).strip() in name_to_id]
            ws_new.append(Workstream(
                id=wid, topic=unit, part=name, agent="executor",
                goal=str(u.get("goal") or ""),
                write_set=[norm_rel(str(x)) for x in (u.get("write_set") or [])
                           if str(x).strip()],
                verify_commands=_acceptance_cmds(u),
                depends_on=deps,
                requirement_ids=[str(s) for s in (u.get("satisfies") or [])
                                 if str(s).strip()],
                unit_id=uid,
                role_phase=("explorer" if name in explorers else "executor"),
            ))
    if ws_new:
        store.save_workstreams(unit, rows + ws_new)
    if children != list(prev.get("children") or []):
        prev.update({"children": children})
        _write_plan(store, unit, prev)
    return {"children": children, "reused": reused}


def _h_expanding(ctx: UnitContext) -> tuple[str, str]:
    """expanding：幂等空转（子单元创建已在骨架相位完成）→ research_dispatching。"""
    _cas(ctx.store, ctx.unit, TopicPhase.EXPANDING.value,
         TopicPhase.RESEARCH_DISPATCHING.value)
    return FlowAction.ADVANCE.value, "子单元已落账，进入探索派发"


def _chain_refs(bb: Blackboard, ancestor_uids: list[str]) -> list[str]:
    """D7 chain_digest_refs：祖先链上**实际存在**的 digest 引用（缺文件跳过）。"""
    out: list[str] = []
    for uid in ancestor_uids:
        if uid and (bb.root / "digest" / f"{uid}.md").is_file():
            out.append(f"digest/{uid}.md")
    return out


def _unit_worktree_base(root_topic: str) -> Path:
    """D8 布局前两段：<worktrees>/<root>/<branch>。branch 段 = 主线分支名。"""
    wt = os.environ.get("AGENT_STACK_WORKTREES")
    if not wt:
        wt = str(Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                 / "builder" / "worktrees")
    return Path(wt) / str(root_topic) / D8_BRANCH


def _find_ws(rows: list, uid: str) -> str:
    for w in rows:
        if str(w.unit_id or "") == str(uid):
            return w.id
    return ""


def _wsrows(store: TopicStore, unit: str) -> dict:
    return {w.id: w for w in store.load_workstreams(unit)}


def _h_research_dispatching(ctx: UnitContext) -> tuple[str, str]:
    """explorer 两阶段派发（D6/D7）。

    边界单元（cross-unit 边的 provider/consumer 端 workstream）各写一份
    explorer 派工信封（root_goal 逐字 + chain refs；D8 目录 dispatch 前建）。
    生产与 TEST 同路径（B2.1 接线，经典引擎同款）：每 tick 内联跑一个
    explorer 会话（agents.session 注入面，session.run 自带槽位/停止闸/
    超时）并提升材料到黑板（research/<uid>/research.md + digest/<uid>.md），
    过 R2-B explorer_check 后 CAS exploring→explorer_check；全部过检 →
    interface_refining。会话失败有界重试（explorer_run 计数，plan_rounds
    耗尽 → 明示取消，镜像 explorer_check 耗尽路径）；已终态叶子（如取消）
    不阻塞相位推进。topic 子容器自己的探索由它自身的相位负责。
    """
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    ta = _turnaround()
    if ta is None:
        _event(store, unit, {"event": "turnaround.unavailable",
                             "why": "flow.turnaround 未落盘（R2-B），fail-closed 停留"})
        return FlowAction.STAY.value, "turnaround 未落盘，fail-closed 停留"
    plan = _read_plan(store, unit) or {}
    names = {str(u.get("name") or ""):
             (str(u.get("unit_id") or ""), str(u.get("unit_kind") or
                                               "workstream"))
             for u in (plan.get("units") or [])}
    root_t = store.load(ctx.root)
    root_goal = str(root_t.goal or "")
    ancestor_uids = [str(root_t.unit_id or "")] if root_t.unit_id else []
    all_done = True
    explore_todo: list[tuple] = []
    for name in plan.get("explorers") or []:
        info = names.get(str(name))
        if not info:
            continue
        uid, kind = info
        if kind != "workstream":
            continue  # topic 子容器的探索由其自身容器相位负责
        rows = _wsrows(store, unit)
        wid = _find_ws(list(rows.values()), uid)
        w = rows.get(wid)
        if w is None:
            all_done = False
            continue
        units_view = bb.units()
        input_refs = (units_view.get(uid) or {}).get("input_refs") or []
        if "explore-1" not in input_refs:
            if w.state == WorkstreamState.PENDING.value:
                store.transition_workstream(
                    unit, wid, WorkstreamState.PENDING.value,
                    WorkstreamState.EXPLORING.value)
            elif w.state != WorkstreamState.EXPLORING.value:
                continue  # 已终态（取消等）：不阻塞相位推进
            seq = int(plan.get("dispatch_seq") or 0) + 1
            ws_repo = topic_workspace(unit)
            ws_repo.mkdir(parents=True, exist_ok=True)
            ensure_git(ws_repo)  # 幂等：explorer worktree 先于 WSR.run 建
            base = _unit_worktree_base(ctx.root)
            wt = make_worktree(ws_repo, ctx.root, uid, base=base)
            _UNIT_CWD_REGISTRY[str(Path(wt).resolve())] = (unit, uid)
            store.update_workstream(unit, wid,
                                    branch=f"pipe/{ctx.root}/{uid}",
                                    worktree=str(wt))
            bb.write_dispatch({
                "dispatch_id": "explore-1", "unit_id": uid,
                "role": "explorer", "root_goal": root_goal,
                "chain_digest_refs": _chain_refs(bb, ancestor_uids),
                "contract_pins": {},
                "skeleton_version": int(plan.get("skeleton_version") or 0),
                "write_set": [],
                "materials": [f"worktrees/{ctx.root}/{D8_BRANCH}/{uid}"],
                "permissions": "explorer", "created_seq": seq,
            })
            plan["dispatch_seq"] = seq
            _write_plan(store, unit, plan)
            _event(store, unit, {"event": "research.dispatch",
                                 "unit": name, "unit_id": uid})
        if not (bb.root / "digest" / f"{uid}.md").is_file():
            if w.state in WorkstreamState.terminal():
                continue  # 已终态（如会话连败明示取消）：不阻塞相位推进
            all_done = False
            explore_todo.append((name, uid, wid, root_goal))
            continue
        w = _wsrows(store, unit).get(wid)
        if w is not None and w.state == WorkstreamState.EXPLORING.value:
            verdict = ta.explorer_check(bb, uid, ctx.llm)
            if str((verdict or {}).get("verdict") or "") != "pass":
                n = store.bump_round(unit, "explorer_check")
                _event(store, unit, {"event": "explorer.rejected",
                                     "unit": name,
                                     "reasons": list((verdict or {})
                                                     .get("reasons") or [])[:6],
                                     "round": n})
                if n >= _flow_rounds("plan_rounds"):
                    store.transition_workstream(
                        unit, wid, WorkstreamState.EXPLORING.value,
                        WorkstreamState.CANCELLED.value,
                        evidence="explorer_check 连续未过，明示取消")
                all_done = False
                continue
            store.transition_workstream(unit, wid,
                                        WorkstreamState.EXPLORING.value,
                                        WorkstreamState.EXPLORER_CHECK.value)
            store.update_workstream(unit, wid, digest_ref=f"digest/{uid}.md")
            _event(store, unit, {"event": "explorer.checked", "unit": name})
        elif w is not None and w.state in WorkstreamState.terminal():
            pass  # 已终态（如检查失败明示取消）：不阻塞
    # ── explorer 波次并行（B5 三级并行；unit.wave_size 双闸同 executor）──
    # 原语义=同 tick 串行跑完全部会话；波化后宽度收口（容量+槽位），
    # 会话失败有界重试/明示取消仍在 _explore_one 内部；检查滞后一拍保留。
    if explore_todo:
        try:
            from agent_stack.runtime import capacity as CAP
            wave_cap, _wave_why = CAP.wave_target(len(explore_todo))
        except Exception:  # noqa: BLE001  # noqa: swallow（容量闸不可用退回串行）
            wave_cap = 1
        free = max(0, slots.cap_of("explorer") - slots.held("explorer"))
        width = max(1, min(int(unit_limits().get("wave_size") or 1),
                           int(wave_cap or 1), free))
        try:
            from concurrent.futures import ThreadPoolExecutor
            batch = explore_todo
            while batch:
                workers = max(1, min(len(batch), width))
                for _ in range(workers):
                    if slots.acquire("explorer"):
                        continue
                    workers -= 1
                    break
                if workers <= 0:
                    break
                b = batch[:workers]
                try:
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        list(pool.map(lambda p: _explore_one(ctx, *p), b))
                finally:
                    for _ in range(workers):
                        slots.release("explorer")
                batch = batch[workers:]
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（波化执行异常退回串行兜底：探索不能因基础设施卡死）
            for name, uid, wid, root_goal in explore_todo:
                _explore_one(ctx, name, uid, wid, root_goal)
            _event(store, unit, {"event": "research.wave.fallback",
                                 "why": f"{type(exc).__name__}: {exc}"[:120]})
    if all_done:
        _cas(store, unit, TopicPhase.RESEARCH_DISPATCHING.value,
             TopicPhase.INTERFACE_REFINING.value)
        return FlowAction.ADVANCE.value, "边界探索全部过检，进入接口精炼"
    return FlowAction.STAY.value, "探索派发推进中"


def _explore_one(ctx: UnitContext, name: str, uid: str, wid: str,
                 root_goal: str) -> None:
    """跑一个 explorer 会话并提升材料到黑板（生产与 TEST 同路径）。

    会话经 agents.session 注入面（测试剧本可替；session.run 自带槽位/
    停止闸），超时取 ``timeout_budget.explore_note_s``（取法同
    agents/explorer.discover 的面板样板）；产物约定为工作区根的
    ``research.md``。控制面把它登记为 research/<uid>/research.md（经控制面
    以该单元身份写，D6/D7 scope）并合成 digest/<uid>.md（必备节 + 引用条目
    带 sha256，格式=R2-B turnaround 的 ``- <path> sha256:<hex>`` 行）。

    健壮性（防无限重试）：rc!=0 或 research.md 缺失 → bump_round
    （explorer_run）+ ``explorer.run_failed`` 事件（带 rc/type）；计数达
    plan_rounds → EXPLORING→CANCELLED 明示取消（镜像 explorer_check 耗尽
    路径）。瞬态故障下一 tick 重试，耗尽诚实取消。停止中（stopped）不
    记账不重试不取消——shutdown 语义同 assembling/final_review。
    """
    from agent_stack.agents import session as SESS
    store, bb = ctx.store, ctx.bb
    w = _wsrows(store, ctx.unit).get(wid)
    if w is None:
        return
    # 同树统一（2026-11-21 会话可见性审计）：只有跨界叶（plan.explorers）
    # 走 explore-1 信封路径、由派发循环盖戳建树——非边界叶此前**从不盖戳**，
    # 探索者回退 topic workspace、执行者回退平铺树，探索原文对执行者物理
    # 不可见（profile-content 双目录分裂实锤）。这里补齐 D8 盖章：没树就
    # 建树+盖章，与边界叶同布局（<worktrees>/<root>/main/<uid>），执行侧
    # resolve_worktree 才能认领同一棵树。建树失败落 infra 痕迹，沿用旧
    # 兜底路径（探索不因基建卡死）。
    # 行里登记的路径可能是死的：tidy 回收/手工清理/崩溃残局（2026-11-22
    # 实锤：rc=127 秒败=Popen cwd 不存在）。空路径**或路径不存在**都重建
    # ——执行侧 WSR.run 本来就每次重建，探索侧这里有 supplement 场景要
    # 保留旧树（读 git 现场），只在丢了的时候补建。
    if not str(w.worktree or "").strip() \
            or not Path(str(w.worktree)).is_dir():
        try:
            ws_repo = topic_workspace(ctx.unit)
            ws_repo.mkdir(parents=True, exist_ok=True)
            ensure_git(ws_repo)
            wt_n = make_worktree(ws_repo, ctx.root, uid,
                                 base=_unit_worktree_base(ctx.root))
            store.update_workstream(ctx.unit, wid,
                                    branch=f"pipe/{ctx.root}/{uid}",
                                    worktree=str(wt_n))
            w = _wsrows(store, ctx.unit).get(wid) or w
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（建树失败=沿用 topic workspace 兜底，探索不卡死）
            _event(store, ctx.unit, {"event": "research.worktree.infra",
                                     "unit": name,
                                     "why": f"{type(exc).__name__}: {exc}"
                                            [:160]})
    root_t = store.load(ctx.root)
    chain = _chain_refs(bb, [str(root_t.unit_id or "")]
                        if root_t.unit_id else [])
    chain_ctx = ""
    ta = _turnaround()
    if ta is not None:
        try:
            chain_ctx = ta.build_chain_context(bb, uid, root_goal, chain=chain)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（缺材料留痕继续）
            chain_ctx = f"（链上下文构建失败：{type(exc).__name__}）"
    _supp = ""
    if int(getattr(w, "supplement_rounds", 0) or 0) > 0 \
            and str(getattr(w, "evidence", "") or "").strip():
        # supplement 回归（§5.3）：上一轮执行受挫——explorer 读 worktree
        # git 状态（失败现场就在里面），补充研究原因与出路，重写 digest。
        _supp = ("\n上一轮执行受挫（补充研究重点）："
                 + str(w.evidence)[:400]
                 + "\n先读 worktree 的 git log/diff 与现场，再重写 research.md。")
    prompt = (
        f"你是 explorer（只读探索，不改代码）。主目标（逐字）：{root_goal}\n"
        f"链上下文：\n{chain_ctx}\n"
        f"本单元目标：{w.goal}\n"
        f"禁区（不可写）：{list(w.write_set)}\n"
        f"{_supp}"
        "产出工作区根 research.md：必备四节「## 结论」「## 备选」「## 被否方案」"
        "「## 现成方案」。「## 现成方案」是硬要求：先查成熟库/开源项目/系统工具/"
        "本仓库既有模块——列出具体候选（名称+出处）与集成方式（包名/命令/调用）；"
        "结论推荐自研时，必须在现成方案节说明为什么候选不可用（无维护/许可证/"
        "性能/需深度定制）。缺这节或只写占位（如『见原文』）会被检查者拒绝。")
    wt = str(w.worktree or topic_workspace(ctx.unit))
    try:
        from agent_stack import limits as L
        timeout_s = int(L.get("timeout_budget.explore_note_s", 900) or 900)
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了用出厂 900，探索照常）
        timeout_s = 900
    if not slots.acquire("explorer"):
        _event(ctx.store, ctx.unit, {"event": "slots.full",
                                     "role": "explorer", "ws": wid})
        return
    try:
        res = SESS.run("explorer", prompt, wt, timeout=timeout_s,
                       log_fn=lambda m: None)
        rc = int(getattr(res, "rc", 1) or 0)
        err = str(getattr(res, "error", "") or "")
        stopped = bool(getattr(res, "stopped", False))
        deferred = bool(getattr(res, "deferred", False))
        etype = "session"
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（会话层炸了按失败记账，防无限重试）
        rc, err, stopped, deferred = 1, f"{type(exc).__name__}: {exc}", False, False
        etype = type(exc).__name__
    finally:
        slots.release("explorer")
    if deferred:
        _event(store, ctx.unit, {"event": "explorer.run_deferred",
                                 "unit": name, "why": err[:200]})
        return
    if stopped:
        # 停止中：既不是产物不合格也不是上游挂了——不记账不重试不取消
        # （runtime/shutdown 语义；镜像 assembling/final_review 的 stopped 口径）
        return
    try:
        text = (Path(wt) / "research.md").read_text(encoding="utf-8")
    except OSError:
        text = ""
    if rc != 0 or not text:
        n = store.bump_round(ctx.unit, "explorer_run")
        _event(store, ctx.unit, {
            "event": "explorer.run_failed", "unit": name, "rc": rc,
            "type": ("no_material" if rc == 0 else etype),
            "round": n,
            "why": ((err or str(getattr(res, "out", "") or "")[-160:])
                    if rc != 0 else "research.md 缺失")[:200]})
        if n >= _flow_rounds("plan_rounds"):
            w_now = _wsrows(store, ctx.unit).get(wid)
            if w_now is not None \
                    and w_now.state == WorkstreamState.EXPLORING.value:
                store.transition_workstream(
                    ctx.unit, wid, WorkstreamState.EXPLORING.value,
                    WorkstreamState.CANCELLED.value,
                    evidence="explorer 会话连续失败")
                _event(store, ctx.unit, {"event": "explorer.cancelled",
                                         "unit": name, "round": n})
        return
    # digest 限额（R2-B 预检：len/3 ≤ unit.digest_max_tokens）：正文先按
    # 预算截断，给引用节与标题留余量——超限让预检拦，不静默放宽。
    max_tokens = int(unit_limits().get("digest_max_tokens") or 1200)
    text = text[:max(200, max_tokens * 3 - 220)]
    scoped = Blackboard(bb.topic_dir, unit_id=uid)
    scoped.write_research("research.md", text)
    bb.write_digest(uid, _compose_digest(
        text, uid, path=scoped.root / "research" / uid / "research.md"))
    bb.record_progress(uid, {"row": "research.promoted",
                             "unit": name, "by": "controller"})
    _event(store, ctx.unit, {"event": "research.promoted", "unit": name})


def _compose_digest(text: str, uid: str, path: "Path | None" = None) -> str:
    """digest 合成：必备四节（结论/备选/被否方案/现成方案）+ 引用节。

    引用条目行格式 = R2-B turnaround 钉死的 ``- <path> sha256:<64hex>``。
    research 原文自带全部必备节时原样采用（追加引用节）；否则全文放「结论」，
    其余各节如实标注「见 research 原文」——不编造内容。现成方案节是
    复用优先（2026-11-21 用户口径）的探索合同：缺节会被检查者按细则拒。

    `path` 给了就**按文件字节**算 sha（与 `turnaround._check_ref` 同一口径）。
    为什么不能只对内存里的 text 求哈希：`read_text` 会把 CRLF 归一成 LF，
    重编码后的哈希与磁盘字节不一致——Windows 上 research.md 是 CRLF，
    digest 的引用哈希永远对不上，`explorer_check` 连拒到耗尽、Unit 被隔离。
    """
    if path is not None:
        sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    else:
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    refs = (f"## 引用\n- research/{uid}/research.md "
            f"sha256:{sha}\n")
    marks = ("## 结论", "## 备选", "## 被否方案", "## 现成方案")
    if all(m in text for m in marks):
        return text.rstrip() + "\n\n" + refs
    return ("## 结论\n" + text.strip()[:1800]
            + "\n\n## 备选\n（见 research 原文）\n\n## 被否方案\n"
              "（见 research 原文）\n\n## 现成方案\n（见 research 原文）\n\n"
            + refs)


def _reuse_directive(plan_units: list, uid: str) -> dict | None:
    """从计划的单元行提取 reuse 指令（规划复用优先 → 执行信封的送达物）。

    plan.units[].reuse = {source, name, use}（planner 提示词的词表）。
    找不到/形状不对返回 None（不编造——reuse 是可选字段）。uid 匹配
    unit_id；旧计划无 unit_id 的单元按 name 不参与（uid 是唯一锚）。
    """
    if not isinstance(plan_units, list):
        return None
    for u in plan_units:
        if not isinstance(u, dict):
            continue
        if str(u.get("unit_id") or "") != str(uid or ""):
            continue
        r = u.get("reuse")
        if not isinstance(r, dict):
            return None
        name = str(r.get("name") or "").strip()
        use = str(r.get("use") or "").strip()
        if not name or not use:
            return None
        return {"kind": "reuse_directive",
                "text": f"复用优先（规划已定）：用现成 {name}"
                        f"（{str(r.get('source') or 'library')}）——{use}。"
                        "不要重复造轮子；write_set 只写胶水/集成/配置。"}
    return None


def _child_of(store: TopicStore, unit: str, uid: str) -> str:
    """按 unit_id 反查子 topic 名（uid 非子容器时返回 ""）。"""
    for c in (store.load(unit).children or []):
        if store.exists(str(c)) and str(store.load(str(c)).unit_id) == uid:
            return str(c)
    return ""


def _ensure_evidence(ctx: UnitContext, uid: str, kind_hint: str) -> bool:
    """契约证据（digest）就位。容器子单元的 digest 缺失时，控制面从其自身
    黑板**复制**进来（D8 父控材料准备；子容器在自己的相位里产出 digest）。
    """
    bb = ctx.bb
    if (bb.root / "digest" / f"{uid}.md").is_file():
        return True
    if kind_hint == "topic":
        child = _child_of(ctx.store, ctx.unit, uid)
        if child:
            child_bb = Blackboard(ctx.store.dir(child))
            src = child_bb.root / "digest" / f"{uid}.md"
            if src.is_file():
                bb.write_digest(uid, src.read_text(encoding="utf-8"))
                return True
    return False


# ── 证据死端阶梯（2026-11-22 深检实锤）───────────────────────────
# explorer 终态失败的成员会带病推进到 interface_refining（研究相位对终态
# 成员「不阻塞推进」是刻意的），其 digest 从此永远等不来；原实现 STAY 无
# 轮数、无 stall 出口（stall 只挂 execution_dispatching），9 个容器挂 2 天、
# 每 tick 刷事件 4.8 万条/天。三个时限是防死循环的止损节拍（对齐 stall/
# supplement 既有语义），不是设备预估类提前限制。
EVIDENCE_NUDGE1_S = 600     # 首次缺失 10 分钟后补探索（给在飞会话留窗口）
EVIDENCE_NUDGE2_S = 1800    # 30 分钟仍缺 → 第二次补探索
EVIDENCE_DEADLINE_S = 3600  # 60 分钟仍缺 → 隔离（诚实终态，owner 可恢复）


def _evidence_nudge(ctx: UnitContext, uname: str, uid: str) -> str:
    """interface 相位的证据补探索（supplement 同款语义）。

    成员 workstream 的 digest 缺失（explorer 连败取消/会话从未产出）时，
    回 EXPLORING 并重派一次 explorer 会话（_explore_one 自带有界重试与
    明示取消）。返回 "dispatched"（已派发）、"busy"（槽位满/CAS 冲突，
    下一 tick 重试）、"unrepairable"（成员不存在或成功/受挫终态——只能走
    死线隔离）。
    """
    store = ctx.store
    rows = _wsrows(store, ctx.unit)
    wid = _find_ws(list(rows.values()), uid)
    w = rows.get(wid)
    if w is None:
        return "unrepairable"
    if w.state in (WorkstreamState.SUCCEEDED.value,
                   WorkstreamState.BLOCKED.value,
                   WorkstreamState.STALLED.value):
        return "unrepairable"  # 成功/受挫终态不是探索问题，重派无意义
    if not slots.acquire("explorer"):
        return "busy"
    try:
        if w.state != WorkstreamState.EXPLORING.value:
            store.transition_workstream(
                ctx.unit, wid, str(w.state),
                WorkstreamState.EXPLORING.value,
                evidence="evidence nudge：契约缺 digest，回补探索")
        root_t = store.load(ctx.root)
        _explore_one(ctx, uname, uid, wid, str(root_t.goal or ""))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（nudge 失败不卡相位：下一 tick 重试或死线隔离，留痕可见）
        _event(store, ctx.unit, {"event": "evidence.nudge_failed",
                                 "unit": uname, "unit_id": uid,
                                 "why": f"{type(exc).__name__}: {exc}"[:160]})
        return "busy"
    finally:
        slots.release("explorer")
    return "dispatched"


def _h_interface_refining(ctx: UnitContext) -> tuple[str, str]:
    """接口精炼：逐 cross-unit 边 提案 → compat 空违规 → commit_contract
    （B1 十步事务真跑）。违规 → 程序拒收留痕（events + contract_rejections
    轮数计），不进 arbiter（arbiter 是 B3）；拒收耗尽 → quarantined
    （degraded=["contract_compat"]）。全部 key committed → execution_dispatching。

    证据死端出口（EVIDENCE_* 阶梯）：缺失首次留痕一次（不再每 tick 重发）
    → 补探索 ×2 → 死线隔离（degraded=["contract_evidence"]）。契约被拒的
    违规明细回注下一轮提案提示（原实现每轮重发同一静态提示，模型吃不到
    自己上一轮错在哪——E2E 实锤 3 轮同错→隔离）。
    """
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    plan = _read_plan(store, unit) or {}
    edges = plan.get("edges") or []
    kinds = {str(u.get("name") or ""): str(u.get("unit_kind") or "workstream")
             for u in (plan.get("units") or [])}
    self_uid = str((store.load(unit).unit_id) or "")
    now_ts = PCLOCK.now().timestamp()
    watch = dict(plan.get("_evidence_watch") or {})
    fb = dict(plan.get("_contract_feedback") or {})
    plan_dirty = False
    # 消费端=本容器（<container> 占位）或任何容器类单元 → 无 explorer，
    # 其「消费验收」由 merged_verify/final_review 闸承担（B4 深升级真修）。
    for e in edges:
        key = e.get("key") or {}
        iface = str(e.get("interface_name") or "")
        # 观测态 sk 必须带**边身份**（2026-11-23 晨实锤）：interface_name 在
        # 多边计划里不唯一（fallback-doc 两条边同名 iface-fb-policy）——已
        # 提交边拍首按 iface pop，会把**另一条未提交边**的观测态一起弹掉，
        # 每拍重建+每拍刷事件，补探索阶梯永远无法起表。键入 provider->consumer。
        esk = (f"{iface}:{str(e.get('provider_uid') or '')}"
               f"->{str(e.get('consumer_uid') or '')}")
        if bb.read_current(key) is not None:
            if fb.pop(iface, None) is not None:
                plan_dirty = True
            for role in ("provider", "consumer"):
                if watch.pop(f"{esk}:{role}", None) is not None:
                    plan_dirty = True
            continue
        # 两端 explorer 证据（digest）必须已在黑板——**容器类消费端豁免**
        # （B4 深升级真修：注释一直承诺豁免但实现没做——独立叶的 key 全是
        # leaf→容器，容器没有 explorer，多独立叶容器在 interface 永久停摆；
        # 容器侧的「消费验收」本来就是 merged_verify/final_review 闸）。
        missing = False
        for role in ("provider", "consumer"):
            uname = str(e.get(role) or "")
            uid = str(e.get(role + "_uid") or "")
            if not uid:
                continue
            if (kinds.get(uname, "") == "topic" or uname == "<container>"
                    or uid == self_uid):
                continue
            if _ensure_evidence(ctx, uid, kinds.get(uname, "")):
                if watch.pop(f"{esk}:{role}", None) is not None:
                    plan_dirty = True
                continue
            missing = True
            sk = f"{esk}:{role}"
            w0 = watch.get(sk) or {}
            if not w0:
                # 首次缺失：留痕一次。同一缺失此后不重复刷事件（原实现每
                # tick 一条：9 容器 × 2s 一拍 = 4.8 万条/天的账本洪峰）。
                watch[sk] = {"since": now_ts, "nudges": 0}
                plan_dirty = True
                _event(store, unit, {"event": "contract.evidence_missing",
                                     "interface": iface,
                                     "side": role, "unit_id": uid})
                continue
            nudges = int(w0.get("nudges") or 0)
            age = now_ts - float(w0.get("since") or 0)
            if (nudges == 0 and age >= EVIDENCE_NUDGE1_S) or \
                    (nudges == 1 and age >= EVIDENCE_NUDGE2_S):
                act = _evidence_nudge(ctx, uname, uid)
                if act == "dispatched":
                    watch[sk] = {"since": w0.get("since"),
                                 "nudges": nudges + 1}
                    plan_dirty = True
                    _event(store, unit, {"event": "evidence.nudge",
                                         "interface": iface, "unit": uname,
                                         "unit_id": uid, "nudge": nudges + 1})
            elif nudges >= 2 and age >= EVIDENCE_DEADLINE_S:
                plan["_evidence_watch"] = watch
                plan["_contract_feedback"] = fb
                _write_plan(store, unit, plan)
                _cas(store, unit, TopicPhase.INTERFACE_REFINING.value,
                     TopicPhase.QUARANTINED.value,
                     degraded=["contract_evidence"],
                     quarantine_reason="契约探索证据持续缺失"
                                       "（两次补探索后 digest 仍未产出）")
                return FlowAction.ABORT.value, "证据死端：补探索两次仍缺，隔离"
        if missing:
            if plan_dirty:
                plan["_evidence_watch"] = watch
                plan["_contract_feedback"] = fb
                _write_plan(store, unit, plan)
            return FlowAction.STAY.value, \
                "契约缺探索证据（补探索阶梯在走，非死等）"
        try:
            last_bad = list(fb.get(iface) or [])
            hint = ""
            if last_bad:
                hint = ("\n上一轮提案被确定性闸拒绝，违规（必须逐条修正）：\n- "
                        + "\n- ".join(str(v)[:200] for v in last_bad))
            prop = ctx.llm.complete_json(
                "双边契约提案。provider=" + str(e.get("provider"))
                + "（goal：" + _goal_of(plan, e.get("provider"))[:600] + "）\n"
                "consumer=" + str(e.get("consumer"))
                + "（goal：" + _goal_of(plan, e.get("consumer"))[:600] + "）\n"
                "返回 {assumes:[…consumer 期望的接口/产物规格 dict…], "
                "guarantees:[…provider 承诺…], checks:[…]}。\n"
                "接口条目形状（合法示例，逐字段照此）："
                '{"name":"iface_x","params":[{"name":"topic",'
                '"type":"string","required":true}],"returns":"object"}——'
                "params 必须是列表且每项恰好 {name,type,required} 三键；"
                "returns 必须是单个类型名字符串（string/integer/number/"
                "boolean/null/object/array<元素类型>/union[…]/enum[…]/"
                "ref:名），不是 JSON schema、不是散文。" + hint,
                kind="proposal", agent="planner")
        except Exception as exc:  # noqa: BLE001  # noqa: infra
            _event(store, unit, {"event": "contract.proposal.llm_error",
                                 "why": type(exc).__name__[:120]})
            return FlowAction.STAY.value, "提案模型没答成（infra，不烧轮数）"
        if not isinstance(prop, dict):
            prop = {}
        payload = {
            "proposal_owner_id": str(e.get("provider_uid") or ""),
            "provider_id": str(e.get("provider_uid") or ""),
            "consumer_id": str(e.get("consumer_uid") or ""),
            "interface_name": str(e.get("interface_name") or ""),
            "version": "1", "layer": "interface",
            "assumes": list(prop.get("assumes") or []),
            "guarantees": list(prop.get("guarantees") or []),
            "checks": [c for c in (prop.get("checks") or [])
                       if isinstance(c, dict)],
            "status": "proposed", "supersedes": "", "changed_fields": [],
            "producer_model": "", "key": key,
        }
        payload["evidence_sha256"] = AG.compute_evidence_sha256(payload)
        shape_bad = AG._validate_ag_contract(payload)
        compat_bad = AG.compat(payload, payload)
        if shape_bad or compat_bad:
            # 拒绝预算**按接口计**（2026-11-23 晨实锤）：原全局计数器下，
            # 4 条边各 1 次拒绝+2 次提交就把 3 次预算打满——repo-bootstrap
            # 的循环明明在收敛（violation 回注后逐接口 committed）却被误杀
            # 隔离。同一接口共享预算（多条边同接口=同一契约的收敛进度），
            # 不同接口互不挤兑。
            n = store.bump_round(unit, f"contract_rejections:{iface}")
            fb[iface] = (shape_bad + compat_bad)[:6]
            plan["_contract_feedback"] = fb
            plan["_evidence_watch"] = watch
            _write_plan(store, unit, plan)
            _event(store, unit, {"event": "contract.rejected",
                                 "interface": iface,
                                 "violations": (shape_bad + compat_bad)[:10],
                                 "round": n})
            if n >= _flow_rounds("plan_rounds"):
                _cas(store, unit, TopicPhase.INTERFACE_REFINING.value,
                     TopicPhase.QUARANTINED.value,
                     degraded=["contract_compat"],
                     quarantine_reason=f"契约兼容闸连续拒绝：{iface} "
                                       f"三轮未过（arbiter 在 B3）")
                return FlowAction.ABORT.value, "契约兼容闸未过，隔离"
            return FlowAction.STAY.value, "契约提案拒收（违规已回注下一轮提示）"
        rec = bb.commit_contract(key, payload)
        if fb.pop(iface, None) is not None:
            plan["_contract_feedback"] = fb
            plan_dirty = True
        _event(store, unit, {"event": "contract.committed",
                             "interface": iface,
                             "version": int(rec.get("version") or 0)})
    if plan_dirty:
        plan["_evidence_watch"] = watch
        plan["_contract_feedback"] = fb
        _write_plan(store, unit, plan)
    _cas(store, unit, TopicPhase.INTERFACE_REFINING.value,
         TopicPhase.EXECUTION_DISPATCHING.value)
    return FlowAction.ADVANCE.value, "契约全部 committed，进入执行派发"


def _goal_of(plan: dict, name: Any) -> str:
    for u in (plan.get("units") or []):
        if str(u.get("name") or "") == str(name or ""):
            return str(u.get("goal") or "")
    return ""


def _h_execution_dispatching(ctx: UnitContext) -> tuple[str, str]:
    """executor 两阶段派发（D6）+ 叶子执行（委托 WSR.run 现役路径）。

    就绪条件：所需 key 全 committed ∧ depends_on 前波 succeeded ∧ 会话
    quiescent（首派发恒真；可经 SESSION_QUIESCENT 注入 runtime/liveness
    判定）。三 pass：扫描分类 → 串行派发准备 → 执行；就绪叶子按
    unit.wave_size 波次并行（默认 1=逐个串行，行为不变；双闸
    capacity.wave_target + role_caps 槽位收口）；叶子 succeeded 后控制
    succeeded 后控制面代登记 DeliveryEnvelope（D4）。全部叶子终态 →
    assembling。生产与 TEST 同路径（B2.1 接线）：直接 WSR.run——infra/
    重试/交付闸自带现役，无 env 闸、无生产分叉。
    """
    from agent_stack.flow import workstream as WSR
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    plan = _read_plan(store, unit) or {}
    rows = store.load_workstreams(unit)
    edges = plan.get("edges") or []
    consumed: dict[str, list[dict]] = {}
    for e in edges:
        consumed.setdefault(str(e.get("consumer_uid") or ""), []).append(e)
    root_t = store.load(ctx.root)
    root_goal = str(root_t.goal or "")
    ancestor_uids = [str(root_t.unit_id or "")] if root_t.unit_id else []
    arts_by_producer: dict[str, list[str]] = {}
    sk = bb.read_skeleton() or {}
    for a in ((sk.get("spec") or {}).get("artifacts") or []):
        arts_by_producer.setdefault(str(a.get("producer") or ""), []) \
            .append(str(a.get("id") or ""))

    def ready(w) -> bool:
        for e in consumed.get(str(w.unit_id or ""), []):
            if bb.read_current(e.get("key") or {}) is None:
                return False
        for d in (w.depends_on or []):
            dep = next((x for x in rows if x.id == str(d)), None)
            if dep is None or dep.state != WorkstreamState.SUCCEEDED.value:
                return False
        return True

    # ── Pass 1 扫描（零执行）：交付再生 / 可派发分类，quiescent fail-closed ──
    regen: list = []
    runnable: list = []
    pending = False
    for w in rows:
        if w.state == WorkstreamState.SUCCEEDED.value:
            has_delivery = (bb.units().get(str(w.unit_id)) or {}).get("output_ref")
            if not has_delivery or ACCEPTANCE.delivery_round(bb.read_delivery(w.unit_id)) \
                    != w.rework_round:
                regen.append(w)
            continue
        # ── supplement（§5.3 执行期补充探索，B5-r3 接线）：BLOCKED/STALLED
        #    且配额未尽 → 回 EXPLORING 补研究（归档旧 digest，新 explorer
        #    会话读 worktree git 状态重写 digest）→ 重过检 → 换角色回执行。
        #    配额耗尽 → 保持终态如实失败。会话失败有界重试在 _explore_one 内。
        if w.state in (WorkstreamState.BLOCKED.value,
                       WorkstreamState.STALLED.value):
            _ta_s = _turnaround()
            _uid_s = str(w.unit_id or "")
            if _ta_s is None or not _ta_s.supplement_allowed(w):
                continue  # 配额耗尽/换角色面不可用：保持终态如实失败
            pending = True
            try:
                store.transition_workstream(
                    unit, w.id, str(w.state),
                    WorkstreamState.EXPLORING.value,
                    evidence="supplement：执行受挫补充研究")
            except Exception:  # noqa: BLE001  # noqa: swallow（CAS 冲突下轮重判）
                continue
            store.update_workstream(
                unit, w.id,
                supplement_rounds=int(w.supplement_rounds or 0) + 1)
            _dg0 = bb.root / "digest" / f"{_uid_s}.md"
            if _dg0.is_file():
                _dg0.rename(bb.root / "digest"
                            / f"{_uid_s}.pre-supplement-{int(w.supplement_rounds or 0) + 1}.md")
            _event(store, unit, {"event": "supplement.dispatch",
                                 "ws": w.id,
                                 "round": int(w.supplement_rounds or 0) + 1})
            _explore_one(ctx, str(w.part or w.id), _uid_s, w.id, root_goal)
            continue
        # ── rescue（探索失败叶子救援，B4 深升级）：CANCELLED 且无交付且
        #    取消原因是 explorer 失败（非用户取消/budget）→ 重置为 PENDING
        #    走直接 executor 派发（goal+acceptance 足够完成简单叶子）。
        #    「探索失败 ≠ 叶子不可交付」——executor 是不同类型的会话。
        if w.state == WorkstreamState.CANCELLED.value \
                and "explorer" in str(getattr(w, "evidence", "") or "") \
                and not (bb.units().get(str(w.unit_id or "")) or {}).get("output_ref"):
            pending = True
            try:
                store.transition_workstream(
                    unit, w.id, WorkstreamState.CANCELLED.value,
                    WorkstreamState.PENDING.value,
                    evidence="rescue：探索失败叶子走直接执行（跳过探索）")
            except Exception:  # noqa: BLE001  # noqa: swallow（CAS 冲突下轮重判）
                continue
            _event(store, unit, {"event": "ws.rescued", "ws": w.id,
                                 "why": "explorer 失败重置为直接执行"})
            continue  # 下一 tick 走正常 exec 派发
        if w.state in WorkstreamState.terminal():
            continue
        pending = True
        if not ready(w):
            continue
        uid = str(w.unit_id or "")
        input_refs = ((bb.units().get(uid) or {}).get("input_refs") or [])
        first = "exec-1" not in input_refs
        if w.state == WorkstreamState.EXPLORING.value:
            # digest 不存在（research 阶段被中断/未完成）→ 补探索
            _dg_p = bb.root / "digest" / f"{uid}.md"
            if not _dg_p.is_file():
                _explore_one(ctx, str(w.part or w.id), uid, w.id, root_goal)
                continue
            # supplement 回归：digest 已重写 → explorer_check → 换角色回执行
            _ta_c = _turnaround()
            if _ta_c is None:
                continue
            _v0 = _ta_c.explorer_check(bb, uid, ctx.llm)
            if str((_v0 or {}).get("verdict") or "") != "pass":
                store.bump_round(unit, "explorer_check")
                _event(store, unit, {"event": "supplement.check.rejected",
                                     "ws": w.id,
                                     "reasons": list((_v0 or {})
                                                     .get("reasons") or [])[:4]})
                # 拒了不能原地干等：同一份 digest 下轮还会被同一支笔拒掉
                # （2026-11-20 nginx 实锤三连拒，空转烧检查调用直到 stall
                # 网兜底）。与 supplement 同一补救路径、同一配额闸：
                # 预算未尽 → 归档旧 digest 带拒因重探索；预算尽 →
                # 如实 BLOCKED 交尾部记账。
                if _ta_c.supplement_allowed(w):
                    _sup_n = int(w.supplement_rounds or 0) + 1
                    store.update_workstream(unit, w.id,
                                            supplement_rounds=_sup_n)
                    _dg0 = bb.root / "digest" / f"{uid}.md"
                    if _dg0.is_file():
                        _dg0.rename(bb.root / "digest"
                                    / f"{uid}.rejected-{_sup_n}.md")
                    _event(store, unit, {"event": "supplement.re-explore",
                                         "ws": w.id, "round": _sup_n})
                    _explore_one(ctx, str(w.part or w.id), uid, w.id,
                                 root_goal)
                else:
                    store.transition_workstream(
                        unit, w.id, WorkstreamState.EXPLORING.value,
                        WorkstreamState.BLOCKED.value,
                        evidence="explorer_check 拒绝且补充研究预算耗尽")
                    _event(store, unit, {"event": "ws.blocked", "ws": w.id,
                                         "why": "explorer_check 拒绝+预算尽"})
                continue
            store.transition_workstream(unit, w.id,
                                        WorkstreamState.EXPLORING.value,
                                        WorkstreamState.EXPLORER_CHECK.value)
            store.update_workstream(unit, w.id,
                                    digest_ref=f"digest/{uid}.md")
            _event(store, unit, {"event": "supplement.checked", "ws": w.id})
            _ta_x = _turnaround()
            if _ta_x is not None:
                _ta_x.switch_role(store, unit, w.id, f"digest/{uid}.md")
            continue
        if not first and w.state == WorkstreamState.RUNNING.value:
            # RUNNING 双义：真在飞（WSR.run 内联中，探针 False）vs supplement
            # 换角色回来/崩溃残留（quiescent）——后者可重派。判定交给下方
            # 独立 quiescent 闸（对所有可派发叶子统一）。
            pass
        # quiescent 闸（所有可派发叶子统一）：False=在飞 → 跳过；
        # 探针异常 fail-closed 停。
        if SESSION_QUIESCENT is not None:
            try:
                if not SESSION_QUIESCENT(unit, w.id):
                    continue
            except Exception:  # noqa: BLE001  # noqa: 探针坏了 fail-closed 停
                return FlowAction.STAY.value, "quiescent 探针异常，fail-closed"
        runnable.append((w, uid, first))
    # ── stall 检测（§5.7 互补：指纹防策略空转，stall 防执行空转）──
    # 进展指纹 = 全叶子状态+rework+supplement 快照。连续 N tick 无变化
    # 且有未终态叶子 → 强制打破（tail 如实记账，不再空转烧预算）。
    _stall_fp = json.dumps(sorted(
        f"{w.id}:{w.state}:{int(w.rework_round or 0)}:{int(w.supplement_rounds or 0)}"
        for w in rows), ensure_ascii=False)
    _plan_meta = _read_plan(store, unit) or {}
    _last_fp = _plan_meta.get("stall_fp") or ""
    _stall_count = int(_plan_meta.get("stall_count") or 0)
    if _stall_fp == _last_fp:
        _stall_count += 1
    else:
        _stall_count = 0
    _plan_meta["stall_fp"] = _stall_fp
    _plan_meta["stall_count"] = _stall_count
    _write_plan(store, unit, _plan_meta)
    _stall_cap = max(5, _flow_rounds("review_rounds") * 2)
    if _stall_count >= _stall_cap and pending:
        _event(store, unit, {"event": "unit.stall.detected",
                             "ticks": _stall_count, "cap": _stall_cap,
                             "note": "连续无进展 tick 超阈值，打破空转"})
        # 强制走 tail 如实记账（不静默放行，也不再空转）
        _cas(store, unit, TopicPhase.EXECUTION_DISPATCHING.value,
             TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, (
            f"stall 检测：{_stall_count} tick 无进展，交 tail 如实记账")
    for w in regen:  # 交付包代登记（无会话零 LLM，串行即可）
        _deliver_leaf(ctx, w, arts_by_producer)

    if not runnable:
        if pending:
            # 还有未终态叶子（未就绪 / quiescent 拦截 / 生产挂起）：绝不推进
            return FlowAction.STAY.value, "叶子未全部终态（未就绪/quiescent/挂起），等待"
        _cas(store, unit, TopicPhase.EXECUTION_DISPATCHING.value,
             TopicPhase.ASSEMBLING.value)
        return FlowAction.ADVANCE.value, "叶子全部终态，进入装配"

    # ── Pass 2 派发准备（串行：store 写入与 seq 计数必须有序）──────────
    # 被 trimmed 的叶子会拿到 exec-1 派工信封但本轮不执行——下一 tick 按
    # 已派发路径（first=False、feedback 空）继续跑，语义一致。
    # 人工介入注入（TODO-B5-r3 兑现）：human: 前缀的台账意见随本波首派信封
    # 下发（materials 携带），信封落盘即消费清账+事件留痕。
    t0 = store.load(unit)
    human_notes = {k: v for k, v in (t0.human_feedback or {}).items()
                   if str(k).startswith("human:")}
    prepared: list[dict] = []
    for w, uid, first in runnable:
        feedback = ""
        if first:
            pins = {}
            for e in consumed.get(uid, []):
                cur = bb.read_current(e.get("key") or {}) or {}
                pins[json.dumps(e.get("key") or {}, sort_keys=True,
                                ensure_ascii=False)] = \
                    int(cur.get("version") or 0)
            seq = int(plan.get("dispatch_seq") or 0) + 1
            # 复用指令送达（2026-11-21 用户口径"不重复造轮子"）：规划单元的
            # reuse 字段 → 执行信封 materials（seed_feedback 与检查者材料
            # 同见）；无 reuse 的单元零噪音。谁读：执行者照办、检查者核对。
            _reuse = _reuse_directive(plan.get("units") or [], uid)
            bb.write_dispatch({
                "dispatch_id": "exec-1", "unit_id": uid, "role": "executor",
                "root_goal": root_goal,
                "chain_digest_refs": _chain_refs(bb, ancestor_uids),
                "contract_pins": pins,
                "skeleton_version": int(plan.get("skeleton_version") or 0),
                "write_set": [str(x) for x in (w.write_set or [])],
                "materials": ([f"digest/{uid}.md"] if uid else [])
                + ([_reuse] if _reuse else [])
                + [{"kind": "human_note", "text": str(v)[:400]}
                   for v in human_notes.values()],
                "permissions": "executor", "created_seq": seq,
            })
            plan["dispatch_seq"] = seq
            _write_plan(store, unit, plan)
            _event(store, unit, {"event": "execution.dispatch", "ws": w.id,
                                 "unit_id": uid, "pins": len(pins)})
            ta = _turnaround()
            if ta is None:
                _event(store, unit, {"event": "turnaround.unavailable",
                                     "why": "switch_role 需 R2-B，fail-closed 停留"})
                return FlowAction.STAY.value, "turnaround 未落盘，fail-closed 停留"
            if w.state == WorkstreamState.EXPLORER_CHECK.value:
                ta.switch_role(store, unit, w.id, f"digest/{uid}.md")
            if human_notes:
                # 信封已落盘=意见已送达：清账+留痕（避免每波重复下发）
                t1 = store.load(unit)
                fb = {k: v for k, v in (t1.human_feedback or {}).items()
                      if not str(k).startswith("human:")}
                store.set_phase(unit, t1.phase, human_feedback=fb)
                _event(store, unit, {"event": "intervention.injected",
                                     "count": len(human_notes)})
                human_notes = {}
        else:
            fresh0 = _wsrows(store, unit).get(w.id) or w
            if fresh0.rework_round:
                dispatch = bb.read_dispatch(uid, f"exec-rework-{fresh0.rework_round}")
                feedback = json.dumps(dispatch.get("materials") or [],
                                      ensure_ascii=False)
            # stale-pin 执法（第一性审计修复#3）：契约修订后，信封冻结 pins
            # 与 effective current 不符 → 覆写信封带新 pins（本轮执行即新
            # 契约）+事件。「契约失效必须拦住陈旧执行」的闭环在此收口。
            try:
                _env0 = bb.read_dispatch(uid, "exec-1")
                _fresh_pins = {}
                _stale = False
                for _kj, _v in (_env0.get("contract_pins") or {}).items():
                    try:
                        _cur0 = bb.read_current(json.loads(_kj)) or {}
                    except ValueError:
                        _cur0 = bb.read_current(_kj) or {}
                    _ver = int(_cur0.get("version") or 0)
                    _fresh_pins[_kj] = _ver
                    if _ver != int(_v):
                        _stale = True
                if _stale:
                    _env0["contract_pins"] = _fresh_pins
                    bb.write_dispatch(_env0)
                    _event(store, unit, {"event": "contract.stale_pin",
                                         "ws": w.id})
            except Exception:  # noqa: BLE001  # noqa: swallow（信封读不到=无 pins 可执法，不阻塞派发）
                pass
        # 用量桥注册：executor 会话 cwd=默认 worktree 命名（WSR.run 内建）
        try:
            from agent_stack.flow.workspace import _worktrees_root as _wtr
            _wt_e = str(Path(_wtr() / f"{unit}-{w.id}").resolve())
            _UNIT_CWD_REGISTRY[_wt_e] = (unit, uid)
        except Exception:  # noqa: BLE001  # noqa: swallow（注册失败=该叶计量缺席，不阻塞派发）
            pass
        # 素材缺失确定性警告（2026-11-21 内容级审计）：rescue 直派/supplement
        # 耗尽路径下执行者手里没有 digest——实弹实锤它会凭空虚构（精美页面
        # +陌生人的外链）。素材有无是程序可判的，就在信封里明说：缺素材时
        # 执行者只能写目标本身能推出的内容，外部事实类条目 BLOCKED。
        if uid and not (bb.root / "digest" / f"{uid}.md").is_file():
            feedback = (feedback or "") + _MATERIAL_WARNING
        # 三角灵魂链路（第一性审计修复#1 扩展）：digest 注入**所有派发**
        # （§5.3：digest 经 digest_ref 持久化，handoff 重注入——supplement
        # 重写后的新 digest 也经此到达执行者；截断 digest_max_tokens×3 字节）。
        try:
            _dg = (bb.root / "digest" / f"{uid}.md").read_text(
                encoding="utf-8")
        except OSError:
            _dg = ""
        if _dg.strip():
            _cap = int(unit_limits().get("digest_max_tokens") or 1200) * 3
            _ptr = _DIGEST_FULLTEXT_PTR.format(
                archive=bb.root / "research" / uid / "research.md",
                tree=str(w.worktree or "（未盖章）"))
            feedback = (feedback or "") + (
                "\n\n探索发现（digest，先读再动手；与本目标冲突处以此为准）：\n"
                + _dg[:_cap] + _ptr)
        if human_notes:
            # 人工意见进 seed_feedback（WSR.run→WorkUnit.feedback→执行者
            # 首轮 prompt——信封 materials 只是审计记录，到不了 prompt）。
            feedback = (feedback or "") + (
                "\n\n人工介入意见（必须遵照）：\n- "
                + "\n- ".join(str(v)[:300] for v in human_notes.values()))
        prepared.append({"w": w, "uid": uid, "feedback": feedback})

    # ── Pass 3 执行：波次并行（B5 三级并行第一级；unit.wave_size 默认 1=串行）──
    # 双闸：CAP.wave_target 按 CPU/内存收口（休眠旋钮首次通电），slots 按
    # role_caps 收口；槽位主线程统一取还（finally 防漏）。线程内只跑会话
    # 链——与 run_once 的项目级并行同款安全面（WSR.run 线程化已实锤）。
    try:
        from agent_stack.runtime import capacity as CAP
        wave_cap, wave_why = CAP.wave_target(len(prepared))
    except Exception:  # noqa: BLE001  # noqa: swallow（容量闸不可用退回串行，不阻塞派发）
        wave_cap, wave_why = 1, "capacity 不可用"
    free_slots = max(0, slots.cap_of("executor") - slots.held("executor"))
    n = max(1, min(len(prepared), int(unit_limits().get("wave_size") or 1),
                   int(wave_cap or 1), free_slots))
    if n < len(prepared):
        _event(store, unit, {"event": "execution.wave.trimmed",
                             "ready": len(prepared), "wave": n,
                             "why": str(wave_why)[:80]})
    batch = prepared[:n]
    acquired = 0
    for _p in batch:
        if not slots.acquire("executor"):
            break
        acquired += 1
    if acquired == 0:
        _event(store, unit, {"event": "slots.full", "role": "executor",
                             "ws": batch[0]["w"].id})
        return FlowAction.STAY.value, "executor 槽满（role_caps），下轮再派"
    batch = batch[:acquired]

    def _run_one(p: dict) -> None:
        fresh = _wsrows(store, unit).get(p["w"].id) or p["w"]
        WSR.run(topic=unit, ws=fresh, store=store,
                ws_root=topic_workspace(unit),
                max_review_rounds=_flow_rounds("review_rounds"),
                seed_feedback=p["feedback"], log=lambda m: None)

    try:
        if len(batch) == 1:
            _run_one(batch[0])
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                list(pool.map(_run_one, batch))
    finally:
        for _ in range(acquired):
            slots.release("executor")
    delivered = 0
    for p in batch:
        after = _wsrows(store, unit).get(p["w"].id)
        if after is not None and after.state == WorkstreamState.SUCCEEDED.value:
            _deliver_leaf(ctx, after, arts_by_producer)
            delivered += 1
    if len(batch) == 1:
        return FlowAction.STAY.value, f"叶子 {batch[0]['w'].id} 已派发执行"
    return FlowAction.STAY.value, f"波次并行 {len(batch)} 片（本轮交付 {delivered}）"


def _role_of(path: str) -> str:
    s = str(path).lower()
    if s.endswith((".py", ".js", ".ts", ".sh", ".go", ".rs", ".c", ".java")):
        return "code"
    if s.endswith((".md", ".txt", ".rst")):
        return "doc"
    if s.endswith((".json", ".yaml", ".yml", ".csv", ".toml")):
        return "data"
    return "config"


def _deliver_leaf(ctx: UnitContext, w, arts_by_producer: dict) -> None:
    """叶子交付包代登记（D4：deliveries 由单元经控制面写）。

    files[].sha256 由程序对叶子 worktree 实算（write_delivery 落盘闸再复算
    一次——两道都不许自报）。无写集文件可登记 → 不写（tail 如实记缺口），
    但**任何"没写交付包"的分支都落 envelope.skipped 事件**（B4-r1 实弹
    教训：静默跳过让"为什么没交付包"无从追查——测试资产容器 2026-11-18
    终局 failed，事件流里零 envelope 痕迹，根因只能靠考古）。读异常也不
    裸抛：旧版 read_bytes 在 try 外，瞬时 OSError 炸掉 tick，SUCCEEDED 已
    落库而交付包永久缺失（旧版无重登记循环，升级缝放大成诚实失败）。
    """
    bb = ctx.bb
    uid = str(w.unit_id or "")

    def _skip(reason: str, detail: str = "") -> None:
        _event(ctx.store, ctx.unit, {"event": "envelope.skipped",
                                     "ws": w.id, "unit_id": uid,
                                     "why": reason,
                                     "detail": str(detail)[:160]})

    wt = Path(w.worktree) if w.worktree else None
    if wt is None or not wt.is_dir():
        _skip("worktree_missing", str(w.worktree or ""))
        return
    if not (w.write_set or []):
        _skip("write_set_empty")
        return
    files: list[dict] = []
    missing: list[str] = []
    try:
        for rel in (w.write_set or []):
            p = wt / str(rel)
            if not p.is_file():
                missing.append(norm_rel(str(rel)))
                continue
            data = p.read_bytes()
            files.append({"path": norm_rel(str(rel)),
                          "sha256": hashlib.sha256(data).hexdigest(),
                          "bytes": len(data), "role": _role_of(str(rel))})
    except OSError as exc:
        # 写集读不动（worktree 被并发清理/磁盘抖动）=本轮登记不了，必须
        # 留痕而非炸 tick；SUCCEEDED 无 output_ref 的重登记循环会再试。
        _skip("read_error", exc)
        return
    if not files:
        _skip("files_missing", ";".join(missing[:6]))
        return
    verify_cmds = [str(c) for c in (w.verify_commands or [])]
    from agent_stack.flow import workspace as WS
    evidence = []
    for cmd in verify_cmds:
        started = time.monotonic()
        ok, detail = WS.verify({"verify_commands": [cmd]}, wt,
                              timeout=WS.topic_verify_timeout(ctx.store, ctx.unit))
        if not ok:
            _event(ctx.store, ctx.unit, {"event": "envelope.rejected", "ws": w.id,
                                         "why": str(detail)[:200]})
            return
        evidence.append({"cmd": cmd, "rc": 0,
                         "duration_s": time.monotonic() - started,
                         "output_sha256": hashlib.sha256(str(detail).encode()).hexdigest()})
    summary = (
        "## 结论\n" + (w.evidence or "验证+审查通过") + "\n\n## 变更\n"
        + "\n".join(f"- {f['path']}" for f in files)
        + "\n\n## 验证\n"
        + ("\n".join(f"- `{c}` 通过" for c in verify_cmds) or "- 无验收命令")
        + "\n\n## 限制\n- 见 notes（空 = 无已知限制）\n")
    env = {
        "unit_id": uid, "unit_kind": "workstream", "summary": summary,
        "files": files,
        "artifacts": [{"artifact_id": a, "path": "", "sha256": "", "kind": ""}
                      for a in arts_by_producer.get(str(w.part or ""), [])],
        "evidence": evidence,
        "digest_ref": (f"digest/{uid}.md"
                       if (bb.root / "digest" / f"{uid}.md").is_file() else ""),
        "tests": verify_cmds, "notes": [{"rework_round": int(w.rework_round or 0)}],
        "produced_at": _now_ts(), "model": str(w.model or ""),
    }
    try:
        bb.write_delivery(env, base_dir=wt)
        _event(ctx.store, ctx.unit, {"event": "envelope.written", "ws": w.id,
                                     "unit_id": uid, "files": len(files),
                                     "missing": missing[:6]})
    except Exception as exc:  # noqa: BLE001  # noqa: 交付闸拒收=如实不登记
        _event(ctx.store, ctx.unit, {"event": "envelope.rejected",
                                     "ws": w.id, "why": str(exc)[:200]})


def _children_terminal(store: TopicStore, unit: str) -> list[str]:
    """未到终态的子容器名清单（closed/failed/quarantined 视为终态）。"""
    out: list[str] = []
    for c in (store.load(unit).children or []):
        c = str(c)
        if not store.exists(c):
            continue
        if store.load(c).phase not in _TERMINAL_PHASES:
            out.append(c)
    return out


def _h_assembling(ctx: UnitContext) -> tuple[str, str]:
    """装配：委托 flow.assembly.run（汇总→审查→提交→合并，现役路径）。
    子容器未到终态先等（join 纪律；子容器由编排者驱动）。通过 → merged_verify。
    """
    from agent_stack.flow import assembly as ASM
    from agent_stack.flow import unit_aggregation as AGG
    store, unit = ctx.store, ctx.unit
    t = store.load(unit)
    if not ACCEPTANCE.problems(ctx, gates=("assembly",))[1]:
        _cas(store, unit, TopicPhase.ASSEMBLING.value, TopicPhase.MERGED_VERIFY.value)
        return FlowAction.ADVANCE.value, "恢复已持久化且证据仍有效的装配裁决"
    waiting = _children_terminal(store, unit)
    if waiting:
        # 每拍刷事件 →「集合变化才记 + 周期心跳」（2026-11-22 实锤：
        # profile-content 卡 22h 刷 4849 条/天）。心跳 300 拍只为证明还活着。
        meta = _read_plan(store, unit) or {}
        fp = json.dumps(sorted(str(x) for x in waiting), ensure_ascii=False)
        ticks = int(meta.get("_wc_ticks") or 0) + 1
        if str(meta.get("_wc_fp") or "") != fp:
            meta["_wc_fp"] = fp
            meta["_wc_ticks"] = 0
            _event(store, unit, {"event": "assembly.wait_children",
                                 "children": waiting[:8]})
        else:
            meta["_wc_ticks"] = ticks
            if ticks % 300 == 0:
                _event(store, unit, {"event": "assembly.wait_children",
                                     "children": waiting[:8],
                                     "heartbeat": True})
        _write_plan(store, unit, meta)
        return FlowAction.STAY.value, \
            f"子容器未到终态（{waiting[0]}），fail-closed 等待"
    rows = store.load_workstreams(unit)
    results = [WorkstreamResult(id=w.id, part=w.part, agent=w.agent,
                                state=w.state, rounds=int(w.rounds or 0),
                                note=w.evidence,
                                files=[str(x) for x in (w.write_set or [])],
                                model=str(w.model or "")) for w in rows]
    children, failures = AGG.import_children(ctx, _read_plan(store, unit) or {})
    if failures:
        ACCEPTANCE.record(ctx, "assembly", False, failures=failures)
        _cas(store, unit, TopicPhase.ASSEMBLING.value, TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "子容器交付导入未通过，保留现场并记录失败"
    results.extend(children)
    n = int(t.rounds.get(TopicPhase.ASSEMBLING.value, 0))
    if n >= _flow_rounds("assembly_rounds") + _flow_rounds("assembly_rework"):
        ACCEPTANCE.record(ctx, "assembly", False)
        _cas(store, unit, TopicPhase.ASSEMBLING.value,
             TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "汇总多轮未过，交收尾规划如实记账"
    try:
        r = ASM.run(topic=unit, goal=str(t.goal or ""), results=results,
                    store=store, ws_root=topic_workspace(unit),
                    max_rounds=_flow_rounds("review_rounds"),
                    log=lambda m: None)
    except Exception as exc:  # noqa: BLE001  # noqa: infra——基建没跑成不烧轮数
        _event(store, unit, {"event": "assembly.infra",
                             "why": f"{type(exc).__name__}: {exc}"[:200]})
        return FlowAction.STAY.value, "汇总没跑成（infra，不烧轮数）"
    if getattr(r, "stopped", False):
        return FlowAction.STAY.value, "停止中（汇总未起会话，不烧轮次）"
    if getattr(r, "deferred", False):
        return FlowAction.STAY.value, "API/资源饱和（汇总暂缓，不烧轮次）"
    store.bump_round(unit, TopicPhase.ASSEMBLING.value)
    if not r.ok:
        ACCEPTANCE.record(ctx, "assembly", False)
        _event(store, unit, {"event": "assembly.rejected",
                             "why": str(r.note)[:200]})
        return FlowAction.STAY.value, f"汇总未通过：{str(r.note)[:120]}"
    try:
        (store.dir(unit) / "report.md").write_text(
            str(r.report or ""), encoding="utf-8")
    except OSError:  # noqa: swallow（报告是给人看的副本，写失败不打断流程）
        pass
    ACCEPTANCE.record(ctx, "assembly", True)
    _cas(store, unit, TopicPhase.ASSEMBLING.value,
         TopicPhase.MERGED_VERIFY.value, assembly_model=str(r.producer_model))
    return FlowAction.ADVANCE.value, "汇总通过，进入合并复验"


def _h_merged_verify(ctx: UnitContext) -> tuple[str, str]:
    """合并复验：委托 flow.merged_verify.run（在合并后的容器工作区重跑验收）
    + D4 交付包复验（对全部 DeliveryEnvelope 的 files[] 在合并工作区重算
    sha256）。两道都过 → final_review（终审）；任一失败有界重试（B3 落
    微修/打回梯子），耗尽或有交付复验不符 → tail_planning 如实记账
    （不静默放行）。任务书 tail 四词里 verifying 的落点即此（枚举无
    verifying 值，映射见报告偏离登记 R2-A-D2）。
    """
    from agent_stack.flow import merged_verify as MV
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    before = ACCEPTANCE.snapshot(ctx)
    if not ACCEPTANCE.problems(ctx, gates=("assembly", "merged_verify"))[1]:
        _cas(store, unit, TopicPhase.MERGED_VERIFY.value, TopicPhase.FINAL_REVIEW.value)
        return FlowAction.ADVANCE.value, "恢复已持久化且证据仍有效的合并复验"
    ACCEPTANCE.record(ctx, "merged_verify", False)
    try:
        ok, failures = MV.run(store, unit, topic_workspace(unit),
                              log=lambda m: None)
    except Exception as exc:  # noqa: BLE001  # noqa: infra
        _event(store, unit, {"event": "merge.verify.infra",
                             "why": f"{type(exc).__name__}: {exc}"[:200]})
        return FlowAction.STAY.value, "合并复验没跑成（infra，不烧轮数）"
    store.append_event(unit, {
        "event": "merge.verify", "ok": bool(ok),
        "failures": [{"id": x.get("id"),
                      "detail": str(x.get("detail", ""))[:200]}
                     for x in failures[:8]]})
    if not ok:
        # ── B3-B 微修闸挂点（D5，纯追加）：复验失败先分类处置——MV 验收
        #    命令失败不可归因到具体文件 diff（无确定性修复者，D5 禁模型
        #    自裁扩权）→ 一律 substantive 打回 owning 叶子（事件/账本在
        #    handle_failures 内留痕）；文件级 micro 分支在下方交付包复验
        #    挂点。打回后仍走下方既有有界重试。 ──
        from agent_stack.flow import microfix as MF  # B3-B 挂点
        if any("||VERIFY_ENV" in str(f.get("detail", "")) for f in failures):
            return FlowAction.STAY.value, "验收环境故障，保留工件等待恢复"
        repair = MF.handle_failures(ctx, topic_workspace(unit),
                                    failures=list(failures), env_failures=[])
        target = (TopicPhase.EXECUTION_DISPATCHING.value if repair["bounced"]
                  else TopicPhase.TAIL_PLANNING.value)
        ACCEPTANCE.record(ctx, "merged_verify", False, failures=failures)
        _cas(store, unit, TopicPhase.MERGED_VERIFY.value, target)
        return FlowAction.ADVANCE.value, "合并复验失败，已按归属返工或记录未解决项"
    # ── D4 交付包复验：envelope files[].sha256 对合并工作区重算 ──
    ws_root = topic_workspace(unit)
    delivered = sorted(u for u, v in bb.units().items()
                       if (v or {}).get("output_ref"))
    env_failures: list[dict] = []
    for uid in delivered:
        env = bb.read_delivery(uid)
        for f in (env.get("files") or []):
            rel = str(f.get("path") or "")
            try:
                data = (ws_root / rel).read_bytes()
            except OSError as exc:
                env_failures.append({"unit_id": uid, "path": rel,
                                     "why": f"合并工作区缺文件：{exc}"[:160]})
                continue
            if hashlib.sha256(data).hexdigest() != str(f.get("sha256") or ""):
                env_failures.append({"unit_id": uid, "path": rel,
                                     "why": "sha256 与交付包不符"})
    store.append_event(unit, {"event": "delivery.verify",
                              "checked": len(delivered),
                              "failures": env_failures[:8]})
    # B4-r1：有成功叶子却零交付包=登记链断（实弹教训 checked:0 通过）。
    # warn 观测不阻断——阻断语义归 final_review 验收 pin（fail-closed
    # 不重复设闸，双闸会让同一条缺陷记两遍账）。
    _gap = [x.id for x in _wsrows(store, unit).values()
            if x.state == WorkstreamState.SUCCEEDED.value
            and not (bb.units().get(str(x.unit_id or "")) or {})
            .get("output_ref")]
    if _gap:
        store.append_event(unit, {"event": "delivery.verify.gap",
                                  "ws": _gap[:8]})
    # ── B3-B 微修闸挂点（D5，纯追加）：交付包 sha 复验不符 → 逐文件分类
    #    处置（micro=按叶子 worktree 原件就地还原+复验重跑一次：sha 复核
    #    + 验收命令重跑；全部过→终审。substantive=打回叶子后落入下方既有
    #    tail 处置，返工梯子 round2 接）──
    # ── 契约 pact（layer-2 灵魂，第一性审计修复#2）：消费者 checks 对
    #    provider 交付真跑——checks 不再是账本仪式。失败进 D5 梯子
    #    （substantive → 打回 provider 叶子，与既有返工通道同轨）。
    pact_failures: list[dict] = []
    try:
        _plan_p = _read_plan(store, unit) or {}
        _rows_p = store.load_workstreams(unit)
        from agent_stack.ports import exec as _PEXEC
        for _e in (_plan_p.get("edges") or []):
            _cur = bb.read_current(_e.get("key") or {}) or {}
            _checks = [c for c in (_cur.get("checks") or [])
                       if isinstance(c, dict)]
            _prov_uid = str(_e.get("provider_uid") or "")
            _prov = next((w for w in _rows_p
                          if str(w.unit_id or "") == _prov_uid), None)
            if not _checks or _prov is None:
                continue
            _wt = Path(str(_prov.worktree or ""))
            if not _wt.is_dir():
                pact_failures.append({
                    "id": str(_prov.id),
                    "detail": f"pact {_e.get('interface_name')}: provider "
                              f"worktree 缺失"})
                continue
            for _c in _checks:
                _argv = [str(a) for a in (_c.get("argv") or [])]
                if not _argv:
                    continue
                _expect = _c.get("expect") or {}
                _cid = str(_c.get("id") or "anonymous")
                try:
                    _r = _PEXEC.run(_argv, cwd=str(_wt), capture_output=True,
                                    text=True,
                                    timeout=int(_c.get("timeout_s") or 60))
                    _ok = _r.returncode == int(_expect.get("exit", 0))
                    _pat = str(_expect.get("stdout_regex") or "")
                    if _ok and _pat:
                        _ok = re.search(_pat,
                                        (_r.stdout or "")[:20000]) is not None
                    _pat_e = str(_expect.get("stderr_regex") or "")
                    if _ok and _pat_e:
                        _ok = _ok and re.search(
                            _pat_e, (_r.stderr or "")[:20000]) is not None
                    if not _ok:
                        pact_failures.append({
                            "id": str(_prov.id),
                            "detail": f"pact {_e.get('interface_name')}｜"
                                      f"判据 {_cid}：rc={_r.returncode}"})
                except Exception as _pe:
                    pact_failures.append({
                        "id": str(_prov.id),
                        "detail": f"pact {_e.get('interface_name')}｜判据 "
                                  f"{_cid}：{type(_pe).__name__}: {_pe}"[:200]})
        if pact_failures:
            store.append_event(unit, {"event": "pact.violation",
                                      "count": len(pact_failures),
                                      "failures": pact_failures[:8]})
    except Exception as _pexc:  # noqa: BLE001  # noqa: swallow（pact 基建异常留痕，不阻断既有微修梯子）
        store.append_event(unit, {"event": "pact.infra",
                                  "why": f"{type(_pexc).__name__}: {_pexc}"
                                         [:160]})
    from agent_stack.flow import microfix as MF  # B3-B 挂点
    _mfe = MF.handle_failures(ctx, ws_root, failures=pact_failures,
                              env_failures=list(env_failures))
    MF.write_fixes(ws_root, _mfe.get("fixes", []))
    if _mfe.get("bounced"):
        _cas(store, unit, TopicPhase.MERGED_VERIFY.value,
             TopicPhase.EXECUTION_DISPATCHING.value)
        return FlowAction.ADVANCE.value, "交付包复验失败，返回执行阶段返工"
    if _mfe.get("fixes") and MF.env_recheck(ctx, ws_root, env_failures):
        before = ACCEPTANCE.snapshot(ctx)
        if MV.run(store, unit, ws_root, log=lambda m: None)[0]:
            env_failures = []
    _, acceptance_failures = ACCEPTANCE.problems(ctx, gates=("assembly",))
    if _mfe.get("fixes") and not env_failures and acceptance_failures:
        _cas(store, unit, TopicPhase.MERGED_VERIFY.value, TopicPhase.ASSEMBLING.value)
        return FlowAction.ADVANCE.value, "微修改变了聚合证据，重新汇总审查而不复用旧裁决"
    env_failures.extend(acceptance_failures)
    verdict = ACCEPTANCE.record(ctx, "merged_verify", not env_failures,
                                before=before, failures=env_failures)
    if not verdict["passed"]:
        _cas(store, unit, TopicPhase.MERGED_VERIFY.value,
             TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "交付证据不完整或已过期，交收尾记账"
    # 申辩胜出登记（Apex §2.2 Rebuttal，纯追加）：复验全过=缺陷撤回——
    # 叶子 worktree 里还留着 REBUTTAL.md 的，补记 outcome=accepted
    # （rework.rebuttal.accepted 事件）。收割只读不写，物理隔离不破；
    # 零申辩时为零开销空扫描。
    try:
        MF.harvest_accepted(ctx)
    except Exception as _haxc:  # noqa: BLE001  # noqa: swallow（申辩登记失败不拦交付主链，账本缺一笔可事后考古）
        store.append_event(unit, {"event": "rebuttal.harvest.infra",
                                  "why": f"{type(_haxc).__name__}: {_haxc}"
                                         [:160]})
    _cas(store, unit, TopicPhase.MERGED_VERIFY.value,
         TopicPhase.FINAL_REVIEW.value)
    return FlowAction.ADVANCE.value, "合并复验与交付包复验全过，进入终审"


def _h_final_review(ctx: UnitContext) -> tuple[str, str]:
    """终审（任务书 tail 四词里 checking 的落点=经典既有 final_review 相位）：
    委托 flow.final_review.run（跨家族裁判、确定性闸门沿用现役）。未过有界
    重试（B3 落聚合返工梯子），耗尽 → tail_planning。
    """
    from agent_stack.flow import delivery_gate as DELIVERY
    from agent_stack.flow import features as FEATURES
    from agent_stack.flow import final_review as FIN
    from agent_stack.flow import unit_aggregation as AGG
    store, unit = ctx.store, ctx.unit
    before, prerequisites = ACCEPTANCE.problems(ctx, gates=("assembly", "merged_verify"))
    if not ACCEPTANCE.problems(ctx)[1]:
        _cas(store, unit, TopicPhase.FINAL_REVIEW.value, TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "恢复已持久化且证据仍有效的终审裁决"
    ACCEPTANCE.record(ctx, "final_review", False)
    if prerequisites:
        _cas(store, unit, TopicPhase.FINAL_REVIEW.value, TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "终审前置验收缺失或过期，拒绝成功结算"
    t = store.load(unit)
    rows = store.load_workstreams(unit)
    results = [WorkstreamResult(id=w.id, part=w.part, agent=w.agent,
                                state=w.state, rounds=int(w.rounds or 0),
                                note=w.evidence,
                                files=[str(x) for x in (w.write_set or [])],
                                model=str(w.model or "")) for w in rows]
    children, failures = AGG.import_children(ctx, _read_plan(store, unit) or {})
    if failures:
        ACCEPTANCE.record(ctx, "final_review", False, failures=failures)
        _cas(store, unit, TopicPhase.FINAL_REVIEW.value, TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "子容器证据已失效，拒绝终审放行"
    results.extend(children)
    producer_models = {str(r.model) for r in results if r.model}
    for child in children:
        for note in ctx.bb.read_delivery(child.id).get("notes") or []:
            if isinstance(note, dict):
                producer_models.update(str(m) for m in note.get("producer_models") or [])
    report = ""
    try:
        report = (store.dir(unit) / "report.md").read_text(encoding="utf-8")
    except OSError:  # noqa: swallow（报告副本缺失=终审材料如实少一节，不假装有）
        pass
    n = int(t.rounds.get(TopicPhase.FINAL_REVIEW.value, 0))
    if n >= _flow_rounds("final_rounds"):
        _cas(store, unit, TopicPhase.FINAL_REVIEW.value,
             TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "终审多轮未过，交收尾规划如实记账"
    ws_root = topic_workspace(unit)
    gate_problems = DELIVERY.check(topic=unit, goal=str(t.goal or ""), report=report,
                                   workspace=ws_root, workstreams=rows,
                                   delivery=t.delivery or {})
    gate_problems.extend({"id": unit, "note": p}
                         for p in FEATURES.final_problems(FEATURES.sync(store, unit)))
    if gate_problems:
        ACCEPTANCE.record(ctx, "final_review", False, failures=gate_problems)
        _cas(store, unit, TopicPhase.FINAL_REVIEW.value, TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "原始交付要求未通过，拒绝成功结算"
    try:
        r = FIN.run(topic=unit, goal=str(t.goal or ""), workspace=ws_root,
                    report=report, results=results,
                    merged=FIN.merged_files(unit, ws_root),
                    producer_models=sorted(producer_models),
                    producer_model=str(t.assembly_model or ""),
                    store=store, log=lambda m: None)
    except Exception as exc:  # noqa: BLE001  # noqa: infra
        _event(store, unit, {"event": "final.infra",
                             "why": f"{type(exc).__name__}: {exc}"[:200]})
        return FlowAction.STAY.value, "终审没跑成（infra，不烧轮数）"
    if getattr(r, "stopped", False):
        return FlowAction.STAY.value, "停止中（终审未起会话，不烧轮次）"
    store.bump_round(unit, TopicPhase.FINAL_REVIEW.value)
    verdict = ACCEPTANCE.record(ctx, "final_review", bool(getattr(r, "passed", False)),
                                before=before)
    if verdict["passed"]:
        _cas(store, unit, TopicPhase.FINAL_REVIEW.value,
             TopicPhase.TAIL_PLANNING.value)
        return FlowAction.ADVANCE.value, "终审通过，进入收尾规划"
    _event(store, unit, {"event": "final.rejected",
                         "why": str(getattr(r, "note", ""))[:200]})
    return FlowAction.STAY.value, "终审未过（B3 落返工梯子，本轮重审）"


def _tree_depth_cap(store: TopicStore, unit: str) -> int:
    """树的 max_depth：根有 depth_override 条目（{"topic": 根名,
    "max_depth": n}）用之，否则 unit.max_depth（§2.6 开关面）。

    **0 与 Quad 同口径 = 不设固定树深**（不是“1 层”）。旧实现用
    `int(... or 1)` 把 0 吃掉，导致动态口径在旧容器链变成深 1，
    与 6.56+ 的发布说明冲突；这里显式保留 0。
    """
    t = store.load(unit)
    root_name = str(getattr(t, "root_topic_id", "") or "") or unit
    ul = unit_limits()
    raw = ul.get("max_depth")
    try:
        base = int(raw) if raw not in (None, "") else 1
    except (TypeError, ValueError):
        base = 1
    base = max(0, base)
    for ov in (ul.get("depth_override") or []):
        if isinstance(ov, dict) and str(ov.get("topic") or "") == root_name:
            try:
                return max(0, int(ov.get("max_depth") if ov.get("max_depth") is not None
                                    else base))
            except (TypeError, ValueError):
                return base
    return base


def _maybe_promote_failed(ctx: UnitContext, failed_list: list[dict]) -> bool:
    """ADaPT 提升触发（B4-r2 接线，规格 §5.1/§5.10/B13；开关
    unit.adapt_promotion 默认关——golden 承诺：默认配置决策轨迹不变）。

    失败叶子 + 叶子修复耗尽（rework_round ≥ max_rework 或 BLOCKED/
    STALLED）+ 深度闸允许 + 会话静默 + 根预算 ok = 「单元过大、原子
    交付失败」的程序可判信号——按规格再拆（提升为子容器），而不是
    把 partial/failed 静默记账走人（ADaPT：有界修复失败才再拆）。
    提升成功 → 父 escalation_round +1（升级预算诚实消耗）；拒绝 →
    promotion.refused 留痕后维持原三态判定。契约叶子走 §5.10 提案
    闸（promotion.promote 的 refines 参数，父 planner 生产提案）。
    """
    if not failed_list:
        return False
    ul = unit_limits()
    if not bool(ul.get("adapt_promotion") or False):
        return False
    store, unit = ctx.store, ctx.unit
    t = store.load(unit)
    # 升级预算闸（第一性审计补漏）：promotion 消耗 escalation_round——
    # 预算未尽才触发。耗尽 → 如实记账（partial/failed），不无界重拆。
    from agent_stack.flow import escalation as ESC
    left_replan, _left_repair = ESC.escalation_budget_left(t)
    if left_replan <= 0:
        return False  # 升级预算耗尽：promotion 不触发
    root_name = str(getattr(t, "root_topic_id", "") or "") or unit
    root = store.load(root_name) if store.exists(root_name) else t
    if str(getattr(root, "budget_state", "") or "ok") != "ok":
        return False  # soft/suspended 都拦建新单元（B3 回压口径）
    cap = _tree_depth_cap(store, unit)
    max_rework = int(ul.get("max_rework") or 8)
    ws_rows = {w.id: w for w in store.load_workstreams(unit)}
    changed = False
    for f in failed_list:
        wid = str(f.get("id") or "")
        w = ws_rows.get(wid)
        if w is None or str(getattr(w, "promoted_to_topic_id", "") or ""):
            continue
        exhausted = w.state in (WorkstreamState.BLOCKED.value,
                                WorkstreamState.STALLED.value) \
            or int(w.rework_round or 0) >= max_rework
        if not exhausted:
            continue
        if SESSION_QUIESCENT is not None:
            try:
                if not SESSION_QUIESCENT(unit, wid):
                    continue
            except Exception:  # noqa: BLE001  # noqa: swallow（探针坏 fail-closed 跳过该候选，本轮不提升）
                continue
        ok, child = promotion.promote(
            store, ctx.bb.root, unit, w, depth_cap=cap,
            quiescent=True, by="tail:adapt")
        if ok:
            changed = True
            tt = store.load(unit)
            store.set_phase(unit, tt.phase,
                            escalation_round=int(tt.escalation_round or 0) + 1)
            store.append_event(unit, {
                "event": "unit.promotion.triggered", "ws": wid,
                "to": child, "why": "adapt_exhausted",
                "failed_note": str(f.get("note") or "")[:120]})
        else:
            store.append_event(unit, {
                "event": "unit.promotion.refused", "ws": wid,
                "why": str(child)[:140],
                "failed_note": str(f.get("note") or "")[:120]})
    return changed


def _h_tail_planning(ctx: UnitContext) -> tuple[str, str]:
    """收尾规划：terminal_outcome 三态（B0b 字段首次消费）→ closed。

      succeeded  全部 required_for_join 单元交付并过闸（叶子 succeeded+交付包；
                 子容器 closed 且 terminal_outcome=succeeded）
      partial    有已交付但不全（**必附失败清单**，notes 事件 tail.outcome）
      failed     无可交付
    """
    store, unit = ctx.store, ctx.unit
    current, failed_list = ACCEPTANCE.problems(ctx)
    # 质量驱动迭代入口（2026-11-21 用户口径"一次不一定能做到最好，可能要
    # 反复调整"）：replan 此前只由失败驱动——全部成功但人要求"再改一轮"
    # 时无路。tail 相位的 pending 人工介入（scope=topic/plan）= 迭代指令：
    # 消费 → 标记 applied + 事件 → 触发 replan（预算内），人工意见进
    # replan 提示词。失败驱动的路径照旧（失败清单本身已是 replan 理由）。
    it_directive = ""
    try:
        from agent_stack.flow import intervention as IV
        _pending = [iv for iv in IV.pending(store, unit)
                    if iv.scope in (IV.InterventionScope.TOPIC.value,
                                    IV.InterventionScope.PLAN.value)]
        if _pending and not failed_list:
            texts = []
            for iv in _pending[:4]:
                IV.mark(store, unit, iv.id,
                        applied_at=PCLOCK.now().strftime("%Y-%m-%d %H:%M:%S"),
                        applied_phase="tail_planning")
                texts.append(str(iv.prompt or "")[:400])
                _event(store, unit, {"event": "iteration.directed",
                                     "by": "human", "id": iv.id,
                                     "scope": str(iv.scope)})
            it_directive = "；".join(t for t in texts if t.strip())
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（介入读取失败不拦关单，照常走失败/成功路径）
        _event(store, unit, {"event": "iteration.read_failed",
                             "why": f"{type(exc).__name__}: {exc}"[:160]})
    if _maybe_promote_failed(ctx, failed_list):
        _cas(store, unit, TopicPhase.TAIL_PLANNING.value,
             TopicPhase.EXECUTION_DISPATCHING.value)
        return FlowAction.ADVANCE.value, "失败叶子已提升为子容器（ADaPT），返回派发"
    if failed_list or it_directive:
        replanned, note = _tail_replan(ctx, failed_list,
                                       human_directive=it_directive)
        if replanned:
            # CAS 已在 _tail_replan 内完成（tail→expanding + 升级账本）
            return FlowAction.ADVANCE.value, f"L2 replan：{note}"
    if not failed_list:
        outcome, reason = "succeeded", "全部子单元与当前聚合证据通过独立验收"
    elif current["accepted"]:
        outcome, reason = "partial", "部分交付：失败清单见 tail.outcome 事件"
    else:
        outcome, reason = "failed", "无有效交付"
    store.append_event(unit, {"event": "tail.outcome", "outcome": outcome,
                              "failed": failed_list,
                              "accepted_units": current["accepted"],
                              "evidence_pin": current["pin"],
                              "delivered": len(current["accepted"])})
    _cas(store, unit, TopicPhase.TAIL_PLANNING.value, TopicPhase.CLOSED.value,
         terminal_outcome=outcome, closed_reason=reason)
    # ── 关单即收口（2026-11-21 第一性审计）：交付收口是关单流程的一部分，
    # 不是维护任务的希望——回填任务饿死时（doctor 实锤 deliverables 超期
    # 19h）用户手里什么都没有。关单这一拍就把成品集中到
    # ~/deliverables/<topic>/（README+report+files+manifest，partial 也收，
    # 叶树产出回收见 deliverables.collect）。fail-open：收口失败只留痕，
    # 回填任务兜底，不影响关单记账。
    try:
        from agent_stack.flow import deliverables as DLV
        _m = DLV.collect(store, unit)
        _event(store, unit, {"event": "deliverable.collected",
                             "outcome": outcome,
                             "files": len((_m or {}).get("files") or []),
                             "dir": str(DLV.delivery_dir(unit))})
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（收口失败不影响关单记账，回填任务兜底）
        _event(store, unit, {"event": "deliverable.collect_failed",
                             "why": f"{type(exc).__name__}: {exc}"[:160]})
    # 外部回执：容器链同样在关单拍入箱（已收口则不再 collect）。
    try:
        from agent_stack.flow import delivery_dispatch as DD
        DD.finalize_topic(store, unit, collect=False)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（回执失败不影响关单记账）
        _event(store, unit, {"event": "delivery.finalize_failed",
                             "why": f"{type(exc).__name__}: {exc}"[:160]})
    # ── chunk_to_lesson（§5.7 学习闭环）：impasse 解决/失败 → 提取教训 ──
    if failed_list:
        try:
            from agent_stack.flow.lessons import Lessons
            _ls = Lessons(store)
            for f in failed_list[:4]:
                _ls.record(store, unit, {
                    "kind": "delivery_failure",
                    "outcome": outcome,
                    "ws": str(f.get("id") or ""),
                    "note": str(f.get("note") or "")[:200]})
        except Exception:  # noqa: BLE001  # noqa: swallow（经验提取失败不影响交付记账）
            pass
    return FlowAction.DONE.value, f"容器关闭：{outcome}"


def _h_closed(ctx: UnitContext) -> tuple[str, str]:
    return FlowAction.DONE.value, "已关闭"


#: phase → handler（handler 幂等；未知相位由 step 兜底不推进留痕）。
CONTAINER_HANDLERS: dict[str, Callable[[UnitContext], tuple[str, str]]] = {
    TopicPhase.RECEIVED.value: _h_received,
    TopicPhase.SKELETON_PLANNING.value: _h_skeleton_planning,
    TopicPhase.EXPANDING.value: _h_expanding,
    TopicPhase.RESEARCH_DISPATCHING.value: _h_research_dispatching,
    TopicPhase.INTERFACE_REFINING.value: _h_interface_refining,
    TopicPhase.EXECUTION_DISPATCHING.value: _h_execution_dispatching,
    TopicPhase.ASSEMBLING.value: _h_assembling,
    TopicPhase.MERGED_VERIFY.value: _h_merged_verify,
    TopicPhase.FINAL_REVIEW.value: _h_final_review,
    TopicPhase.TAIL_PLANNING.value: _h_tail_planning,
    TopicPhase.CLOSED.value: _h_closed,
}


# ── 驱动 ────────────────────────────────────────────────────
def step(unit: str, ctx: UnitContext | None = None) -> tuple[str, str]:
    """单容器单步：返回 (action, why)。未知相位不推进留痕（runner.step 同款
    语义：一个坏 meta 不该让整个循环停摆）。"""
    if ctx is None:
        ctx = default_context(unit)
    t = ctx.store.load(unit)
    if not ctx.store.exists(unit) or t.phase == TopicPhase.LEGACY.value:
        return FlowAction.DONE.value, "v2 遗留 topic，不参与单元流程"
    # B4-r2：取消队列消费（控制面，先于预算与控制态检查——paused 的根
    # 也必须能消费取消）。先落 verdict 再执行，崩溃重放幂等；失败留痕
    # 本轮 STAY，请求留在队列不丢。
    try:
        if _cancel_consume(ctx):
            t = ctx.store.load(unit)  # 消费可能停了自身，重读再判控制态
    except Exception as _ce:  # noqa: BLE001
        ctx.store.append_event(ctx.unit, {
            "event": "cancel.consume_error",
            "error": f"{type(_ce).__name__}: {_ce}"[:200]})
        return FlowAction.STAY.value, "cancel:error（消费失败留痕，下轮重放）"
    _binfo = None
    _bud = None
    try:
        from agent_stack.flow import budget as _bud  # B3-C 挂点
        _binfo = _bud.tick(ctx)
    except Exception as _be:  # noqa: BLE001
        ctx.store.append_event(ctx.unit, {
            "event": "budget.tick_error",
            "error": f"{type(_be).__name__}: {_be}"[:200]})
        return FlowAction.STAY.value, "budget:error（预算不可判定，停止推进）"
    if isinstance(_binfo, dict):
        _bs = str(_binfo.get("state") or "")
        if _bs in ("soft", "suspended", "quarantined") and (
                _bs != "soft" or ctx.store.load(unit).phase
                in _bud.BUDGET_GATE_PHASES):
            return FlowAction.STAY.value, "budget:" + _bs
    t = ctx.store.load(unit)
    if t.control_state != "active":
        return FlowAction.STAY.value, "单元处于受控停止状态"
    h = CONTAINER_HANDLERS.get(t.phase)
    if h is None:
        return FlowAction.DONE.value, f"阶段 {t.phase} 不推进"
    return h(ctx)


def run_once(unit: str, max_steps: int = 40) -> dict:
    """推进到终态/步尽。返回 {steps, phases, outcome}。

    outcome = closed 时的 terminal_outcome（succeeded/partial/failed），
    否则为停住时的相位名（quarantined/…/未决相位）。
    """
    ctx = default_context(unit)
    phases: list[str] = []
    steps = 0
    outcome = ""

    def _snapshot() -> str:
        t = ctx.store.load(unit)
        if t.phase == TopicPhase.CLOSED.value and t.terminal_outcome:
            return str(t.terminal_outcome)
        return t.phase

    while steps < max(0, int(max_steps)):
        t0 = ctx.store.load(unit)
        if not phases or phases[-1] != t0.phase:
            phases.append(t0.phase)
        if t0.phase in _TERMINAL_PHASES:
            break
        act, why = step(unit, ctx)
        steps += 1
        t1 = ctx.store.load(unit)
        if phases[-1] != t1.phase:
            phases.append(t1.phase)
        if act == FlowAction.DONE.value and t1.phase == t0.phase:
            break
    outcome = _snapshot()
    if not phases:
        phases = [outcome]
    return {"steps": steps, "phases": phases, "outcome": outcome}


def tree_view(root: str, store: TopicStore | None = None) -> dict:
    """D6 树视图：{unit, phase, control_state, unit_id, children[],
    workstreams[], input/output/memory refs}（bb.units() ∪ store 状态）。

    只读。store 侧给相位/状态事实，黑板侧给 I/O 账本引用；phase 与
    control_state 以 store 为准（blackboard.units() 的占位值被覆盖）。
    """
    store = store or TopicStore()
    if not store.exists(root):
        raise KeyError(f"topic 不存在：{root}")
    t = store.load(root)
    bb = Blackboard(store.dir(root))
    try:
        bbu = bb.units()
    except Exception:  # noqa: BLE001  # noqa: swallow（黑板空/坏时树视图仍给 store 事实）
        bbu = {}

    def _io(uid: str) -> dict:
        v = bbu.get(str(uid or "")) or {}
        return {"input_refs": list(v.get("input_refs") or []),
                "output_ref": str(v.get("output_ref") or ""),
                "memory_refs": dict(v.get("memory_refs") or {})}

    return {
        "unit": root,
        "phase": t.phase,
        "control_state": t.control_state,
        "unit_id": t.unit_id,
        "unit_kind": t.unit_kind,
        "depth": int(t.depth or 0),
        "terminal_outcome": t.terminal_outcome,
        "children": [tree_view(str(c)) for c in (t.children or [])
                     if store.exists(str(c))],
        "workstreams": [
            {"id": w.id, "part": w.part, "state": w.state,
             "role_phase": w.role_phase, "unit_id": w.unit_id,
             "goal": w.goal, "write_set": list(w.write_set or []),
             "depends_on": list(w.depends_on or []),
             **_io(w.unit_id)}
            for w in store.load_workstreams(root)],
        **_io(t.unit_id),
    }
