"""budget —— B3-C 预算账本（三态 ok→soft→suspended）+ saga 合并补偿。

地位与边界
----------
预算**只在根容器核**（``snapshot`` 沿 children 链整树聚合黑板 usage
账面）；子容器的 ``tick`` 只读根 meta 的 ``budget_state``，不重复记账、
不动手。三态语义（b3-taskbook §3 B3-C + 设计附录 §3.6）：

  ok        正常推进。
  soft      停建新单元/新探索：拦建单元与派发相位（BUDGET_GATE_PHASES），
            聚合/终态相位不受限——在飞收尾。**不自动回 ok**（usage 账面
            单调，classify 天然只升不降；解除=显式动作，如调高预算后
            重算）。
  suspended 停派发 + 全容器 paused（``suspend_ts`` 落 meta，72h 计时
            起点，sticky 首戳——重暂停不拨回零）；沿 children 链递归
            广播子容器 paused + 本容器叶子 workstream control_state=
            paused。超 ``unit.budget_suspend_max_h``（72h）未恢复 →
            quarantined（terminal_outcome=partial，诚实 partial）。
  恢复      intake.resume_paused 通用路径（paused_by=PausedBy.BUDGET
            即 "flow:budget"，冷却档——见 contracts/enums.py PausedBy
            词表：upstream/budget 自暂停受 flow.resume_cooldown_s 管；
            任务书字面的 "unit:budget" 不在词表里，写它会落进
            resume_paused 的"抢占者在场"分支被立刻恢复，72h 计时
            形同虚设，故用枚举正字）。恢复后 tick 重算 classify，
            ok 即清 suspend_ts。

active_h 的诚实简化：usage 行无时长字段（B0a 实锤；blackboard.
record_usage（blackboard.py:620）只追加调用方给的裸 dict，任务书钉的
行形状 {ts,unit,role,model,calls,tokens_in,tokens_out} 里没有时长，
现役也没有任何 producer（2026-11-18 全仓 grep 实锤）），会话级 active
记账 round2/B5 接 session 时长后换真口径——本批 active_h 用根 meta
created_at→now 的 elapsed 近似，返回 dict 以 ``active_h_estimated:
True`` 显式标注（是估计值，不是真口径）。

挂点契约（unit_runner.step 头，B3-C 授权区）：step 调 ``tick(ctx)``，
state∈{soft,suspended} 且当前相位 ∈ BUDGET_GATE_PHASES → 跳过 handler
返回 STAY ``budget:<state>``（聚合/终态相位不受限）；suspended/quarantined
恒 STAY（容器已被 tick 本尊转入 paused/quarantined）。坏账 fail-open：
tick 异常时 step 事件留痕 ``budget.tick_error`` 后照常推进——预算账坏
不该拖垮编排主循环（runner.step 同款韧性口径）。

saga：``compensate_merge`` 按 merge_id 找留痕 commit 做 ``git revert``
（幂等账本 ``<ws_repo>/.git/compensations.json``，原子写；冲突留现场
证据不硬来）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Callable

from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.flow import intake as INTAKE
from agent_stack.ports import clock as PCLOCK
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.store.jsonio import atomic_json, read_json
from agent_stack.store.topic import TopicStore, parse_ts

__all__ = ["snapshot", "classify", "tick", "compensate_merge",
           "BUDGET_GATE_PHASES", "UNIT_LIMITS"]

#: 预算闸拦截的相位（unit_runner.step 头挂点读）。soft 停建新单元
#: （skeleton_planning/expanding）与停新探索/停派发（research/
#: interface/exec 三个派发相）；聚合与终态相位不在其列——在飞收尾。
BUDGET_GATE_PHASES = frozenset({
    TopicPhase.SKELETON_PLANNING.value,
    TopicPhase.EXPANDING.value,
    TopicPhase.RESEARCH_DISPATCHING.value,
    TopicPhase.INTERFACE_REFINING.value,
    TopicPhase.EXECUTION_DISPATCHING.value,
})

#: 子单元广播 paused 时跳过的相位（unit_runner._TERMINAL_PHASES 同集：
#: 已停/已终态的不重复打扰）。
_CHILD_SKIP_PHASES = frozenset({
    TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
    TopicPhase.QUARANTINED.value, TopicPhase.PAUSED.value,
    TopicPhase.LEGACY.value,
})

#: unit.* 预算视图注入点（None = 内置 _unit_limits 口径）。测试用它
#: 钉死预算值（limits.load 读仓内 config/limits.json，测试环境换不动）。
UNIT_LIMITS: Callable[[], dict] | None = None


# ── unit.* 合并视图（unit_runner.unit_limits 同口径，避循环 import）──
def _unit_limits() -> dict:
    """SAFE_FALLBACK["unit"] ⇐ 面板 unit.*（None 不覆盖）。语义与
    unit_runner.unit_limits 钉死一致；本模块不 import unit_runner——
    挂点在 step 头会反向 import 本模块，模块级互引是雷。"""
    try:
        from agent_stack import limits as L
        merged = dict(L.load() or {})
    except Exception:  # noqa: BLE001  # noqa: swallow（坏配置回出厂值）
        from agent_stack.limits import SAFE_FALLBACK
        merged = dict(SAFE_FALLBACK)
    try:
        from agent_stack.limits import SAFE_FALLBACK
        base = dict(SAFE_FALLBACK.get("unit") or {})
    except Exception:  # noqa: BLE001  # noqa: swallow
        base = {}
    base.update({k: v for k, v in (merged.get("unit") or {}).items()
                 if v is not None})
    return base


def _budgets(limits: dict) -> dict:
    """unit 段 → classify 需要的预算三键（0/缺 = 未配，classify 跳过）。"""
    return {k: limits.get(k) for k in
            ("topic_max_calls", "topic_max_tokens",
             "topic_max_active_wall_h")}


def _stamp(dt) -> str:
    """store.parse_ts 的正字（TS_FORMAT 同款）。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _num(v: Any) -> int:
    """usage 行数值容错取整（bool 显式排除；坏值按 0 计，不炸聚合）。

    预算账口径（负向工位 D2/D5 钉死防漂移）：NaN/±inf → 0——int(inf)
    抛 OverflowError、json.loads 原生收 Infinity/NaN 字面量，一条毒行
    不许打死整树聚合（预算闸经挂点 fail-open 失明即全盲）；负数 →
    0——预算账不许负：被攻陷 producer 经 record_usage 自报负行不能
    冲抵/压低账面。
    """
    if isinstance(v, bool):
        return 0
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):  # noqa: D2 面
        return 0
    if math.isnan(f) or math.isinf(f):
        return 0
    if f < 0:  # 预算账不许负（D5）：负行按坏值 0 计
        return 0
    try:
        return int(v)  # 转换保持 int() 原语义（int("12.7") 仍拒 → 0）
    except (TypeError, ValueError, OverflowError):
        return 0


# ── 快照（整树 usage 聚合）───────────────────────────────────
def _walk(store: TopicStore, name: str, seen: set[str] | None = None,
          depth: int = 0) -> list[str]:
    """children 链先序收集树内 topic 名（cycle 安全、深度封顶 8）。"""
    seen = set() if seen is None else seen
    name = str(name or "").strip()
    if not name or name in seen or depth > 8 or not store.exists(name):
        return []
    seen.add(name)
    out = [name]
    try:
        children = store.load(name).children or []
    except Exception:  # noqa: BLE001  # noqa: swallow（坏 meta 按叶子算）
        children = []
    for c in children:
        out.extend(_walk(store, str(c), seen, depth + 1))
    return out


def _sum_usage(usage_dir: Path) -> tuple[int, int, int, int]:
    """一个黑板 usage/ 目录的逐行累加。

    行形状 = 任务书钉的 {ts,unit,role,model,calls,tokens_in,tokens_out}
    （blackboard.record_usage 只追加裸 dict，缺键按 0、多余键忽略）。
    返回 (calls, tokens_in, tokens_out, 坏行数)——坏行不炸聚合，计数
    留证据（snapshot.per_topic.<t>.bad_rows）。
    """
    calls = tin = tout = bad = 0
    if not usage_dir.is_dir():
        return 0, 0, 0, 0
    for p in sorted(usage_dir.glob("*.jsonl")):
        try:
            raw = p.read_text(encoding="utf-8")
        except OSError:
            bad += 1
            continue
        lines = raw.splitlines()
        torn_tail = bool(lines) and not raw.endswith("\n")
        for i, ln in enumerate(lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                row = json.loads(ln)
            except ValueError:
                if i == len(lines) - 1 and torn_tail:
                    continue  # 崩溃撕裂的尾行容忍（B10）；中间损坏仍计 bad
                bad += 1
                continue
            if not isinstance(row, dict):
                bad += 1
                continue
            calls += _num(row.get("calls"))
            tin += _num(row.get("tokens_in"))
            tout += _num(row.get("tokens_out"))
    return calls, tin, tout, bad


def snapshot(store: TopicStore, root_name: str) -> dict:
    """整树预算快照（root+children 递归，预算只在根核的输入面）。

    逐容器 topic 读黑板 ``<topic_dir>/blackboard/usage/*.jsonl``
    （blackboard.py:174 root = topic_dir/"blackboard"；叶子 workstream
    的 usage 落在所属容器黑板，随容器聚合进树总计）。返回：
      root               根 topic 名
      units              树内 topic 数（含根）
      calls/tokens_in/tokens_out/tokens   树总计；tokens=in+out
      active_h           整树会话活跃时长和（真口径，B5b：hermes
                         state.db sessions 按 cwd 归因求和，排除
                         join 等待；suspended 期会话已停天然不计）
      active_h_estimated True=回退 elapsed 近似（DB 缺失/读不动）
      per_topic          逐 topic 明细 {calls,tokens_in,tokens_out,
                         tokens,bad_rows}
    """
    root_name = str(root_name or "").strip()
    if not store.exists(root_name):
        raise KeyError(f"topic 不存在：{root_name}")
    t0 = store.load(root_name)
    topics = _walk(store, root_name)
    calls = tin = tout = 0
    per: dict[str, dict] = {}
    for name in topics:
        c, i, o, bad = _sum_usage(store.dir(name) / "blackboard" / "usage")
        calls += c
        tin += i
        tout += o
        per[name] = {"calls": c, "tokens_in": i, "tokens_out": o,
                     "tokens": i + o, "bad_rows": bad}
    real_h, ok = active_hours_real(store, root_name)
    if ok:
        active_h, estimated = real_h, False
    else:
        created = parse_ts(str(t0.created_at or ""))
        active_h = 0.0
        if created is not None:
            active_h = max(0.0,
                           (PCLOCK.now() - created).total_seconds() / 3600.0)
        estimated = True
    return {"root": root_name, "units": len(topics),
            "calls": calls, "tokens_in": tin, "tokens_out": tout,
            "tokens": tin + tout, "active_h": active_h,
            "active_h_estimated": estimated, "per_topic": per}


HERMES_DB = Path.home() / ".hermes" / "state.db"


def _hermes_dbs(root=None) -> list:
    """hermes 会话库全集（真口径必须扫全）。

    会话按 profile 分库落盘（顶层 state.db + profiles/<名>/state.db）。
    2026-11-20 实锤：SSO 13.25h 活跃全在 worker 库、顶层库 0 条——
    只读顶层 = 真口径恒 0，预算三态被毒化。root 供测试注入。
    """
    home = Path(root) if root else Path.home() / ".hermes"
    out = [home / "state.db"]
    prof = home / "profiles"
    if prof.is_dir():
        out.extend(sorted(prof.glob("*/state.db")))
    return [p for p in out if p.is_file()]


hermes_dbs = _hermes_dbs  # 公开别名（unit_runner liveness 探针复用）


def _tree_names(store, root_name: str) -> list[str]:
    """整树 topic 名（含根）。"""
    out, stack, seen = [], [str(root_name)], set()
    while stack:
        n = str(stack.pop())
        if n in seen or not store.exists(n):
            continue
        seen.add(n)
        out.append(n)
        stack.extend(str(c) for c in (store.load(n).children or []))
    return sorted(out)


def active_hours_real(store, root_name: str,
                      db_path=None, now=None) -> tuple[float, bool]:
    """整树会话活跃时长和（B5b 真口径）。返回 (小时, 可信?)。

    归因（B0a 实锤口径）：sessions.cwd 含 ``/topics/<name>``（容器
    工作区/黑板级会话）或 ``/worktrees/<name>-``（叶子 worktree
    会话）。在飞（ended_at IS NULL）计 now-started_at。只读连接
    （mode=ro）不持 hermes 写锁。库全集扫描（_hermes_dbs：顶层 +
    profiles/*——2026-11-20 实锤会话按 profile 分库，SSO 13.25h 只在
    worker 库，只读顶层=真口径恒 0）；单库坏不影响其余库，全部读
    不出 → (0.0, False)，调用方回退 elapsed 近似并保持 estimated
    标注。suspended 期会话已被安全点停止，时长天然不含挂起窗口。
    """
    pats: list[str] = []
    for m in _tree_names(store, root_name):
        pats.append(f"%/topics/{m}%")
        pats.append(f"%/worktrees/{m}-%")
    if not pats:
        return 0.0, True
    dbs = [Path(db_path)] if db_path else _hermes_dbs()
    if not dbs:
        return 0.0, False
    import sqlite3
    import calendar
    import time as _time
    now_dt = now or PCLOCK.now()
    try:
        now_v = now_dt.timestamp()
    except (OSError, ValueError, OverflowError):
        # Windows CRT 不接受 1970 前的本地时间（Errno 22）。naive datetime
        # 先按 UTC 墙钟求秒，再减本机时区偏移，得到与 timestamp() 同义的
        # epoch 秒；DST 用 altzone。生产路径（now=None）永远走不到这里。
        base = calendar.timegm(now_dt.timetuple())
        offset = (_time.altzone if now_dt.timetuple().tm_isdst > 0
                  else _time.timezone)
        now_v = base + offset
    where = "(" + " OR ".join(["cwd LIKE ?"] * len(pats)) + ")"
    # 在飞僵尸护栏（2026-11-20 实锤）：ended_at IS NULL 的挂死会话
    # （上游长挂/daemon 重启孤儿）计到 now 会虚增数小时。在飞时长封顶
    # 在 last_activity + 120s（活跃流式会话每 chunk 都刷新 last_activity
    # ≈无损；挂死从挂点停止计费）。last_activity 缺列/缺值 → 退回 now。
    sql_new = ("SELECT COALESCE(SUM(CASE WHEN ended_at IS NOT NULL "
               "THEN ended_at - started_at "
               "ELSE MIN(? - started_at, "
               "COALESCE(last_activity_at, ?) + 120 - started_at) "
               "END), 0) FROM sessions WHERE started_at IS NOT NULL "
               f"AND {where}")
    sql_old = ("SELECT COALESCE(SUM(CASE WHEN ended_at IS NOT NULL "
               "THEN ended_at - started_at ELSE ? - started_at "
               "END), 0) FROM sessions WHERE started_at IS NOT NULL "
               f"AND {where}")
    total = 0.0
    ok = False
    for db in dbs:
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                # 每库列探测：老 schema 无 last_activity_at → 旧口径计到 now
                cols = {r[1] for r in conn.execute("pragma table_info(sessions)")}
                if "last_activity_at" in cols:
                    row = conn.execute(sql_new, [now_v, now_v, *pats]).fetchone()
                else:
                    row = conn.execute(sql_old, [now_v, *pats]).fetchone()
                total += max(0.0, float(row[0] or 0.0))
                ok = True
            finally:
                conn.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（单库坏不影响其余库；全坏→False）
            continue
    if not ok:
        return 0.0, False
    return total / 3600.0, True


def _checked_snapshot(store: TopicStore, root: str) -> dict:
    snap = snapshot(store, root)
    if any(row["bad_rows"] for row in snap["per_topic"].values()):
        raise ValueError("budget_usage_unreadable_or_corrupt")
    return snap


# ── 三态判定（纯函数）────────────────────────────────────────
def classify(snap: dict, budgets: dict, ratio: float = 0.8) -> str:
    """ok|soft|suspended 三态判定（纯函数，不做任何 IO）。

    budgets 键（limits unit 段，调用方传）：topic_max_calls /
    topic_max_tokens / topic_max_active_wall_h；值 <=0 = 未配，跳过该
    维度（B0b：0 不是不限量，是"未配"，unit 模式的 fail-closed 闸在
    limits 层管，这里只对已配维度判定）。判定序：任一硬超
    （calls>cap ∨ tokens>cap ∨ active_h>cap）→ "suspended"；否则任一
    比值 >= ratio → "soft"；否则 "ok"。tokens 维度比的是 snap["tokens"]
    （=tokens_in+tokens_out，snapshot 的口径）。比值按除法形式
    （usage/cap >= ratio）而非 cap*ratio 乘积——浮点乘积有误差
    （48*0.8=38.400000000000006≠38.4），除法形式才是"比值 ≥ratio"的正字。
    """
    calls = _num(snap.get("calls"))
    tokens = _num(snap.get("tokens"))
    try:
        active_h = float(snap.get("active_h") or 0.0)
    except (TypeError, ValueError):
        active_h = 0.0
    hard = False
    soft = False
    c_cap = _num(budgets.get("topic_max_calls"))
    if c_cap > 0:
        hard = hard or calls > c_cap
        soft = soft or calls / c_cap >= ratio
    t_cap = _num(budgets.get("topic_max_tokens"))
    if t_cap > 0:
        hard = hard or tokens > t_cap
        soft = soft or tokens / t_cap >= ratio
    try:
        h_cap = float(budgets.get("topic_max_active_wall_h") or 0.0)
    except (TypeError, ValueError):
        h_cap = 0.0
    if h_cap > 0:
        hard = hard or active_h > h_cap
        soft = soft or active_h / h_cap >= ratio
    if hard:
        return "suspended"
    return "soft" if soft else "ok"


# ── tick（step 头挂点入口）───────────────────────────────────
def _pause_children(store: TopicStore, unit: str, now_dt,
                    seen: set[str] | None = None) -> int:
    """沿 children 链递归广播子单元 paused（suspended 的广播半边）。

    子容器 topic：CAS transition → paused（paused_by=flow:budget，
    paused_at_phase 记回去的相位）；CAS 冲突跳过（有并发推进者，下个
    tick 重判）。已终态/已停的子容器**不重复 CAS 但不剪枝**——继续向
    其子树广播（负向 D6：paused 子容器下的活跃孙容器必须可达，"重复
    tick 只补广播"才名副其实）。广播面 = children 链 ∪ parent 指向
    本容器的子 topic（children 账可能缺口，parent 链是树成员契约，
    双向收集才可达全部后代）。叶子 workstream：control_state
    active→paused（update_workstream，非状态机字段，记账语义）。
    seen 集防环（children ∪ parent 双向都可能成环）。
    返回停掉的子单元数。幂等：重复调用零增量。
    """
    if seen is None:
        seen = set()
    if unit in seen:
        return 0
    seen.add(unit)
    n = 0
    t = store.load(unit)
    kids = [str(c).strip() for c in (t.children or []) if str(c).strip()]
    try:
        for cand in store.list():
            pname = str(getattr(cand, "parent", "") or "").strip()
            if pname == unit and cand.name not in kids:
                kids.append(cand.name)
    except Exception:  # noqa: BLE001  # noqa: swallow（parent 扫描是补链，失败退回 children 链）
        pass
    for child in kids:
        if not store.exists(child) or child in seen:
            continue
        ct = store.load(child)
        if ct.phase in _CHILD_SKIP_PHASES:
            # 已停/终态：跳过重复 CAS，**不剪枝**——子树继续广播（D6）
            n += _pause_children(store, child, now_dt, seen)
            continue
        try:
            store.transition_topic(child, ct.phase, TopicPhase.PAUSED.value,
                                   paused_by=PausedBy.BUDGET.value,
                                   paused_at_phase=ct.phase,
                                   paused_at=_stamp(now_dt))
        except Exception:  # noqa: BLE001  # noqa: swallow（CAS 冲突/坏子账：下轮 tick 重判，本轮跳过该子账不丢整树聚合）
            continue
        INTAKE.note_pause_cycle(store, child)
        n += 1
        n += _pause_children(store, child, now_dt, seen)
    try:
        for ws in store.load_workstreams(unit):
            if str(getattr(ws, "control_state", "") or "") == "active":
                store.update_workstream(unit, ws.id, control_state="paused")
                n += 1
    except Exception:  # noqa: BLE001  # noqa: swallow（无 workstreams 账=无叶子）
        pass
    return n


def _quarantine(store: TopicStore, unit: str, t) -> dict:
    """suspended 超 budget_suspend_max_h 未恢复 → quarantined（诚实
    partial：terminal_outcome=partial + degraded 追加 budget）。"""
    try:
        store.transition_topic(
            unit, t.phase, TopicPhase.QUARANTINED.value,
            terminal_outcome="partial",
            degraded=sorted(set(list(t.degraded or []) + ["budget"])),
            quarantine_reason="预算挂起超 budget_suspend_max_h 未恢复")
    except Exception as exc:  # noqa: BLE001  # noqa: CAS 冲突下轮重判
        return {"state": "suspended",
                "conflict": True,
                "error": f"{type(exc).__name__}"[:60]}
    store.append_event(unit, {"event": "budget.quarantined",
                              "suspend_ts": float(t.suspend_ts or 0.0),
                              "outcome": "partial"})
    return {"state": "quarantined", "quarantined": True}


def tick(ctx: Any) -> dict:
    """容器 step 前的预算 tick（unit_runner.step 头挂点专用入口）。

    ctx = unit_runner.UnitContext（duck-typing：store/root/unit/depth）。
    ctx.root != ctx.unit 且根存在 → 子容器 scope：预算只在根核，只读根
    meta 的 budget_state，不动手不落账，返回 {"state": <根态>,
    "observed": True}。

    根容器 scope：snapshot → classify（预算从 unit.* 读，UNIT_LIMITS
    注入点优先）→ 按三态落账：
      ok        budget_state→ok + 清 suspend_ts（若有——恢复路径重算的
                清账口；平时零写零影响）。
      soft      budget_state→soft（一次）+ 事件 budget.soft（一次，meta
                防重复）；不停在飞、不杀聚合相位（闸在挂点按相位拦）。
      suspended budget_state→suspended（一次）+ suspend_ts sticky 首戳
                （重暂停不拨回零——72h 计时起点唯一）+ transition CAS
                → paused（paused_by=flow:budget，已在 paused 跳过）+
                沿 children 链递归广播子单元 paused + 事件
                budget.suspended（一次）。
      72h 计时  suspend_ts>0 且 state≠ok 且 now-suspend_ts>
                budget_suspend_max_h*3600 → quarantined（_quarantine：
                terminal_outcome=partial、degraded+=budget）。
    返回 {"state": <有效态>, ...动作标记}（挂点据此拦相位/放行）。
    """
    store: TopicStore = ctx.store
    unit = str(ctx.unit)
    root = str(getattr(ctx, "root", "") or "") or unit
    if root != unit:
        _checked_snapshot(store, root)
        st = str(store.load(root).budget_state or "").strip()
        if st not in {"ok", "soft", "suspended"}:
            raise ValueError("unknown_root_budget_state")
        return {"state": st, "observed": True}

    t = store.load(unit)
    limits = (UNIT_LIMITS() if UNIT_LIMITS else _unit_limits())
    try:
        ratio = float(limits.get("budget_soft_ratio") or 0.8)
        max_h = float(limits.get("budget_suspend_max_h") or 72.0)
    except (TypeError, ValueError):
        ratio, max_h = 0.8, 72.0
    snap = _checked_snapshot(store, unit)
    state = classify(snap, _budgets(limits), ratio)
    meta_state = str(t.budget_state or "ok").strip() or "ok"
    now_dt = PCLOCK.now()

    # 72h 计时（先于三态落账：已挂起超时的直接隔离，别再写 paused 账）
    st_ts = float(t.suspend_ts or 0.0)
    if state != "ok" and st_ts > 0 \
            and (now_dt.timestamp() - st_ts) > max_h * 3600.0:
        return _quarantine(store, unit, t)

    if state == "ok":
        cleared = bool(st_ts) or meta_state != "ok"
        if cleared:
            store.set_phase(unit, t.phase, budget_state="ok", suspend_ts=0.0)
        return {"state": "ok", "cleared": cleared}

    if state == "soft":
        if meta_state != "soft":
            store.set_phase(unit, t.phase, budget_state="soft")
            store.append_event(unit, {
                "event": "budget.soft", "calls": int(snap["calls"]),
                "tokens": int(snap["tokens"]),
                "ratio": ratio})
            return {"state": "soft", "event": True}
        return {"state": "soft", "event": False}

    # suspended：budget_state 落账（一次）+ paused CAS（一次）+ 广播
    first = meta_state != "suspended"
    if first:
        store.set_phase(unit, t.phase, budget_state="suspended")
    if t.phase == TopicPhase.PAUSED.value:
        # 已停（resume→重判 的重暂停路径或重复 tick）：只补广播，不重戳
        n = _pause_children(store, unit, now_dt)
        return {"state": "suspended", "paused": True, "rehold": n}
    stamp = st_ts if st_ts > 0 else now_dt.timestamp()  # sticky 首戳
    try:
        store.transition_topic(unit, t.phase, TopicPhase.PAUSED.value,
                               paused_by=PausedBy.BUDGET.value,
                               paused_at_phase=t.phase,
                               paused_at=_stamp(now_dt),
                               suspend_ts=stamp)
    except Exception as exc:  # noqa: BLE001  # noqa: CAS 冲突下轮重判
        return {"state": "suspended", "paused": False,
                "conflict": True,
                "error": f"{type(exc).__name__}"[:60]}
    INTAKE.note_pause_cycle(store, unit)
    _pause_children(store, unit, now_dt)
    if first:
        store.append_event(unit, {
            "event": "budget.suspended", "calls": int(snap["calls"]),
            "tokens": int(snap["tokens"]), "suspend_ts": stamp,
            "max_h": max_h})
    return {"state": "suspended", "paused": True, "event": first,
            "suspend_ts": stamp}


# ── saga：合并补偿（git revert + 幂等账本）───────────────────
def _git(repo: Path, args: list[str]) -> tuple[int, str, str]:
    """git 子进程薄壳（cwd=repo，捕获输出；坏环境返回 rc=127 不抛）。"""
    try:
        r = GITCMD.run(list(args), cwd=str(repo),
                       capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout or "", r.stderr or ""
    except (OSError, GITCMD.GitConfigDanger) as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"


def _ledger_read(path: Path) -> dict:
    d = read_json(path, None)
    return d if isinstance(d, dict) else {"compensations": []}


def _ledger_write(path: Path, ledger: dict, row: dict) -> None:
    """补偿账本原子追加（tempfile+os.replace+fsync，统一走 store/jsonio）。"""
    rows = ledger.get("compensations")
    if not isinstance(rows, list):
        rows = []
        ledger["compensations"] = rows
    rows.append(row)
    atomic_json(path, ledger)


def compensate_merge(ws_repo: Path, merge_id: str) -> dict:
    """saga 合并补偿：git revert 掉 merge_id 留痕的那笔合并 commit。

    流程：幂等键 compensation_id = sha256(merge_id)[:16] 查账本
    ``<ws_repo>/.git/compensations.json``（原子写）→ 已补偿 → no-op；
    → ``git log -1 -F --grep=<merge_id> --all`` 找留痕 commit（找不到
    → 不落账，留待重试）→ ``git revert --no-edit <sha>`` → 成功落账
    status=done；冲突 → **留 staging 冲突现场 + 证据落账
    status=conflict**（files=冲突清单），不硬来（不 abort 不强推）；
    其他失败（脏树等）→ status=error 落账留 detail。

    返回（任务书形状 {"compensated": bool, "compensation_id": …} 加
    证据键）：
      成功        {"compensated": True,  "compensation_id", "revert_sha"}
      已补偿      {"compensated": False, "already": True, …}
      未找到留痕  {"compensated": False, "found": False, …}
      冲突        {"compensated": False, "conflict": True, "files", …}
      其他失败    {"compensated": False, "error", …}
      坏 merge_id {"compensated": False, "reason": "bad_merge_id"}
    冲突已在账 → 二次调用 no-op（already+conflict），绝不二次硬来。
    merge_id 空/非 str/含空白 → 显式拒（负向 D7）：空串的
    ``git log -F --grep=`` 匹配全部 commit、-1 取最近——等于回滚
    任意无关提交；坏键不查账不落账不 revert。
    """
    ws_repo = Path(ws_repo)
    if not isinstance(merge_id, str) or not merge_id.strip() \
            or any(c.isspace() for c in merge_id):
        return {"compensated": False, "reason": "bad_merge_id"}
    cid = hashlib.sha256(merge_id.encode("utf-8")).hexdigest()[:16]
    ledger_path = ws_repo / ".git" / "compensations.json"
    ledger = _ledger_read(ledger_path)
    for row in ledger.get("compensations") or []:
        if not isinstance(row, dict) \
                or str(row.get("compensation_id") or "") != cid:
            continue
        if str(row.get("status") or "") == "conflict":
            return {"compensated": False, "conflict": True, "already": True,
                    "compensation_id": cid,
                    "files": list(row.get("files") or [])}
        return {"compensated": False, "already": True,
                "compensation_id": cid}

    rc, out, _err = _git(ws_repo, ["log", "-1", "--format=%H", "-F",
                                   "--grep=" + merge_id, "--all"])
    sha = out.strip().splitlines()[0].strip() if out.strip() else ""
    if rc != 0 or not sha:
        return {"compensated": False, "found": False,
                "compensation_id": cid}

    rc2, _out2, err2 = _git(ws_repo, [
        "-c", "user.name=pipe", "-c", "user.email=pipe@local",
        "revert", "--no-edit", sha])
    if rc2 == 0:
        _rc, head, _e = _git(ws_repo, ["rev-parse", "HEAD"])
        revert_sha = head.strip().splitlines()[0].strip() if head else ""
        _ledger_write(ledger_path, ledger, {
            "compensation_id": cid, "merge_id": merge_id,
            "target_sha": sha, "status": "done",
            "revert_sha": revert_sha, "ts": _stamp(PCLOCK.now())})
        return {"compensated": True, "compensation_id": cid,
                "revert_sha": revert_sha}

    # 失败：冲突 → 留现场；非冲突（脏树/坏 sha 等）→ 记 detail，都不硬来
    _st, porc, _e = _git(ws_repo, ["status", "--porcelain"])
    conflicted = [ln[3:].strip() for ln in (porc or "").splitlines()
                  if ln[:2] in ("UU", "AA", "DD", "AU", "UA",
                                "DU", "UD")]
    status = "conflict" if conflicted else "error"
    row = {"compensation_id": cid, "merge_id": merge_id,
           "target_sha": sha, "status": status,
           "detail": (err2 or "")[:200], "ts": _stamp(PCLOCK.now())}
    if conflicted:
        row["files"] = conflicted[:10]
    _ledger_write(ledger_path, ledger, row)
    result = {"compensated": False, "compensation_id": cid}
    if conflicted:
        result.update({"conflict": True, "files": conflicted[:10]})
    else:
        result["error"] = row["detail"]
    return result
