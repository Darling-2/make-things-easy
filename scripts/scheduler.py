#!/usr/bin/env python3
"""scheduler.py — 管理者：优先级、9:1 闲时预算、抢占、资源保护、准入、实例注册

设计原则
--------
**调度全部是确定性代码，LLM 不参与。** 只有"实例数建议 / 结构优化建议"
这类没有硬判据的事才交给模型（见 `advise()`，本文件不调用模型，
只输出可交给模型的材料）。

三条优先级
----------
    P0  用户 topic 的任务       —— 抢占一切
    P1  闲时探索与改进          —— 用掉 90% 闲时预算
    P2  管理者维护（GC/巡检）    —— 10% 预算，但有保底，不许被饿死

闲时预算按**滚动 24h 的 token** 计（也支持按时间），配置项 `idle_split`。

为什么要有 P2 保底
------------------
如果只按比例分，P1 任务总是"看起来更有价值"，P2 会永远排不上队，
结果队列和日志无限膨胀、内存热点没人看——这正是"饿死"。
所以 `next_class()` 在 P2 占比低于下限时**强制**先跑 P2。

资源保护
--------
- MemAvailable < `mem_floor_mb`（默认 300 = 单会话实测 240MB + 周转）→ 不开新会话
- 已超并发 → 杀**最低优先级**的会话（先 P2，再 P1，绝不杀 P0）

抢占
----
P0 到达时，闲时会话在**步骤边界**优雅终止：
  1. 先落交接包（`handoff.scribe`）
  2. SIGTERM，等 `grace_s`（默认 20s）
  3. 仍在 → SIGKILL
P0 清空并冷却 `cooldown_s` 后，**先续旧任务**（按交接包）再开新任务。

用法
----
    scheduler.py status
    scheduler.py next                    # 下一个该跑哪一类
    scheduler.py admit --class P1 --key <提案去重键> [--tokens 20000]
    scheduler.py register --role executor --task t1
    scheduler.py unregister --task t1
    scheduler.py victim                  # 资源超限时该杀谁
    scheduler.py sweep                   # 回收被硬杀进程留下的实例记录
    scheduler.py preempt --pid 123 --task t1 --topic demo
    scheduler.py note --class P1 --tokens 18000     # 记一笔用量
    scheduler.py selftest                # 纯函数自检
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
# 用自己所在的仓库（worktree 也是）：测试必须跑被测代码，不能跑线上那份
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_HERE))
import msgtypes as MSGTYPES  # noqa: E402  消息类型口径
from agent_stack.ports import filelock as FILELOCK  # noqa: E402  跨平台文件锁
from agent_stack.ports import process as PPROC  # noqa: E402  跨平台判活/终止/负载
from agent_stack.ports import state as PSTATE  # noqa: E402  唯一状态实现

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STATE = HOME / ".hermes" / "state"
SCHED = STATE / "scheduler.json"
USAGE = STATE / "usage-class.jsonl"
# 配置也读自己仓库里的：worktree 测试改的参数要真的生效
CONF = _REPO / "config" / "scheduler.json"

# 默认配置（真实值以 config/scheduler.json 为准，该文件在冻结区）
DEFAULTS = {
    "idle_split": {"p1": 0.9, "p2": 0.1},
    "p2_floor_ratio": 0.05,        # P2 占比低于 5% 时强制先跑 P2
    "window_hours": 24,
    "max_concurrent": "auto",      # 按设备真实资源算；写数字则固定（见 max_concurrent_now）
    "max_concurrent_ceiling": 8,   # auto 模式的运营上限：设备再好也不无限开
    "per_model_concurrent": 1,     # I8
    # 准入下限：MemAvailable 低于它就不开新会话。
    # 300 是"单会话实测 240MB + 一点周转"的余量；再低就等着 OOM killer
    # 去杀别的东西了。注意它和 capacity.RESERVE_MB 是两件事：
    # RESERVE_MB 是"算能开几个时先扣掉多少"，这个是"单个会话能不能开"。
    "mem_floor_mb": 300,
    "mem_reserve_mb": 300,
    "grace_s": 20,
    "cooldown_s": 60,
    "admit_backoff_h": 12,
    # 实例记录的存活上限（秒）。超过就认为持有者已死，回收槽位。
    # 必须大于最长单任务（实测 6187s ≈ 1.7h），6h 有余量。
    "instance_ttl_s": 21600,
    "role_caps": {"planner": 1, "executor": 3, "explorer": 3,
                  "checker": 2, "scribe": 1, "manager": 1},
    "p2_tasks": ["queue-gc", "log-gc", "mem-hotspot", "dir-check"],
    "privileged_backlog": [
        "调整容器内存限额（需 docker 资源参数）",
        "swap 调优（需 root）",
        "systemd 单元修改（需 recover 覆盖单元文件）",
    ],
}

P0, P1, P2 = "P0", "P1", "P2"


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def cfg() -> dict:
    c = dict(DEFAULTS)
    try:
        c.update(json.loads(CONF.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001  # noqa: swallow（配置文件是半截 JSON 就用出厂默认，人改一次设置会重写它）
        pass
    # 并发与准入节律来自统一的限额面板。**注意**：内存仍是真闸门——
    # max_concurrent=auto 由 runtime/capacity.py 按 MemAvailable 实时算，
    # 这里抬高 ceiling 不会让 4GB 的板子多开，只会更早触发抢占。
    try:
        from agent_stack import limits as _LIMITS
        c.update(_LIMITS.overlay_scheduler())
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时保持旧行为）
        pass
    return c


def _load_state() -> dict:
    try:
        return json.loads(SCHED.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（调度状态读坏返回空instances与admitted，调度从零重建）
        return {"instances": {}, "admitted": {}, "last_p0_at": 0}


def _save_state(d: dict) -> None:
    # 走 StatePort：原子写（tmp + os.replace）由端口保证。
    # 原来手写 tmp 时用的是**固定**文件名 `scheduler.tmp`，多个进程同时写
    # 会互相搬走对方的临时文件，实测并发注册 100 次里出现过
    # FileNotFoundError（不只是丢更新）。
    # 现在所有调用点都在 `_locked()` 里，互斥由 flock 保证。
    # **写到 SCHED 所在目录，不是 STATE**：调用方（测试、或将来别的入口）
    # 可能把 SCHED 重定向到临时目录，那时还往 STATE 写就会"读 A 写 B"——
    # 状态看起来永远是空的，而且会污染线上那份。实测踩过：
    # invariants 只改 sc.SCHED，三个调度不变量因此全红。
    SCHED.parent.mkdir(parents=True, exist_ok=True)
    PSTATE.JsonState(SCHED.parent).write(SCHED.name, d)


@contextlib.contextmanager
def _locked():
    """状态文件的读改写锁。

    **为什么必须有**：`register()` 是"读—改—写"，没有锁时两个并发会话
    各读到同一份 instances，各自加一条，后写的把先写的覆盖掉。
    实测 100 次并发注册里 **90 次丢更新**——并发记账从此不可信，
    而并发记账是并行调度的唯一依据。

    同仓的 `topic.py`、`llm/policy.py` 都用了 flock，只有这里是例外；
    这个文件是并发安全的最后一个洞。
    """
    STATE.mkdir(parents=True, exist_ok=True)
    with open(SCHED.with_suffix(".lock"), "a+") as fh:
        FILELOCK.lock(fh, exclusive=True)
        try:
            yield
        finally:
            FILELOCK.unlock(fh)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True          # 没记 pid 的实例（老格式）不能靠 pid 判活
    return PPROC.alive(pid)


def _prune_stale(st: dict, ttl_s: float | None = None) -> dict:
    """丢掉已经不可能还在跑的实例记录。

    **没有这一步，槽位会永久泄漏**：进程被 SIGKILL、或系统 halt 时，
    `finally` 里的 `unregister()` 不会执行。实测线上 `instances` 里挂着
    一条 40 小时前的 `selfcheck-t1`，于是 `can_start` 永远看到"并发 1/2"，
    实际可用的槽位被白吃掉一个。

    判据两条，任一成立即回收：pid 明确已死；或年龄超过 ttl（默认 6h，
    比任何单任务都长——实测最长单任务 6187s ≈ 1.7h）。
    """
    if ttl_s is None:
        ttl_s = float(cfg().get("instance_ttl_s") or 21600)
    now_ts = time.time()
    inst = st.get("instances") or {}
    def _expired(v: dict) -> bool:
        # started_at 缺失时**不按年龄回收**：未知年龄 ≠ 很久以前。
        # 误删一个还在跑的实例会让并发被高估（可能 OOM），
        # 少回收一个只是白占一个槽位——两害相权，宁可不删。
        ts = float(v.get("started_at") or 0)
        return bool(ts) and (now_ts - ts > ttl_s)

    dead = [k for k, v in inst.items()
            if (not _pid_alive(int(v.get("pid") or 0))) or _expired(v)]
    for k in dead:
        inst.pop(k, None)
    if dead:
        st["instances"] = inst
        st["pruned"] = int(st.get("pruned") or 0) + len(dead)
    return st


def _load_live() -> dict:
    """读状态并**按判据过滤**过期实例（不落盘，只影响本次判断）。"""
    return _prune_stale(_load_state())


def _mutate(fn):
    """在锁内做一次"读—改—写"，返回 fn 的返回值。"""
    with _locked():
        st = _prune_stale(_load_state())
        out = fn(st)
        _save_state(st)
        return out


def task_budget() -> tuple[int, int]:
    """单任务预算 (max_seconds, max_tokens)。

    **max_seconds = 0 表示不设墙钟上限。** 原来缺省 300 秒，而调查/分析类
    任务没有可预估的时长——实测同一个任务连续 6 轮全部撞 300 秒超时、
    零产物，重跑三轮结果必然一样。用一个必然失败的阈值去衡量任务，
    得到的只是"全部超时"，不是任何有用信息。

    真正该管的是「有没有进展」，那由 Quad 的轮次上限与升级判据负责，
    而不是每轮砍一刀。
    """
    c = cfg().get("task_budget") or {}
    raw = c.get("max_seconds")
    secs = 0 if raw is None else int(raw)
    return max(0, secs), int(c.get("max_tokens") or 40000)


def mem_available_mb() -> int:
    """当前可用内存 MB：走跨平台遥测（Linux /proc、Windows GlobalMemoryStatusEx、macOS Mach/vm_stat）。"""
    if os.environ.get("AGENT_STACK_TEST") == "1":
        return 4096
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            return int(reading)
    except Exception:  # noqa: BLE001  # noqa: swallow（遥测失败返回 0：调用方按"内存不够"处理，宁可少开）
        pass
    return 0


# ── 并发上限：按设备算，不写死 ────────────────────────────────
#
# 并发度是**设备属性**，不是设计属性。原来写死 3：在 4GB 树莓派上勉强够，
# 换到 16GB 机器上白白浪费，换到 2GB 机器上又会把内存打爆。更要命的是
# "换设备就得改配置甚至改代码"——那这套系统就没法移植了。
#
# 现在配置里可以写数字（运维显式指定，优先），也可以写 "auto"（默认），
# 由 `agent_stack.runtime.capacity` 按当前内存/核数/负载算。
BASE_CONCURRENT = 3          # role_caps 是按这个基准写的比例


def max_concurrent_now() -> tuple[int, str]:
    """现在允许几个并发会话。返回 (n, 理由)。

    每次准入都重新算，不缓存：内存是活的，上一秒够不代表这一秒够。
    """
    raw = cfg().get("max_concurrent", "auto")
    if isinstance(raw, int) or (isinstance(raw, str) and raw.strip().isdigit()):
        return int(raw), f"配置固定 {raw} 个"
    try:
        from agent_stack.runtime.capacity import plan
    except Exception as exc:  # noqa: BLE001
        return BASE_CONCURRENT, f"capacity 不可用（{type(exc).__name__}），退回 {BASE_CONCURRENT}"
    la = PPROC.loadavg()
    load1 = float(la[0]) if la else 0.0
    c = cfg()
    return plan(
        mem_available_mb(),
        os.cpu_count() or 1,
        load1,
        ceiling=int(c.get("max_concurrent_ceiling") or 8),
        # 这里用的是"算能开几个时先扣多少"，不是准入下限。
        # 两个数各管一件事：下限管"单个会话能不能开"，预留管"还能开几个"。
        reserve_mb=int(c.get("mem_reserve_mb") or 300),
    )


def role_cap_now(role: str, n: int) -> int:
    """某个角色现在最多几个。按 n/BASE_CONCURRENT 等比放大。

    为什么不直接用配置里的绝对数：`role_caps.executor=3` 是按"总并发 3"
    写的比例。总并发涨到 8 而角色上限还卡在 3，等于白涨——大机器上
    还是只能开 3 个执行者。按比例缩放才能让"设备变好"真的变成"开得更多"。
    """
    base = int((cfg().get("role_caps") or {}).get(role, 99))
    if base >= 99:
        return 99
    if base <= 1:
        # 单例角色（planner / scribe / manager）不放大：它们本来就该只有一个，
        # 按比例放大等于允许同时规划两套互相冲突的方案、或两个管理者各判一套。
        return base
    scale = max(1.0, n / float(BASE_CONCURRENT))
    return max(1, int(round(base * scale)))


# ── 优先级 ──────────────────────────────────────────────────
def prio_of(topic: str = "", kind: str = "", sender: str = "") -> str:
    """判定优先级。**只看确定性信号，不看模型说法。**

    P0：用户 topic（topic 名以 user- 开头，或 sender=human 且 kind=task_assignment）
    P2：管理者维护类（p2_tasks 里的任务名）
    P1：其余（闲时探索与改进）
    """
    t = str(topic or "")
    k = str(kind or "")
    s = str(sender or "")
    if t.startswith("user-") or (s == "human" and k in ("task_assignment", "request")):
        return P0
    if k in cfg()["p2_tasks"] or t.endswith("-maintenance"):
        return P2
    return P1


# ── 9:1 预算 ────────────────────────────────────────────────
def usage_window(hours: float = 0) -> dict:
    """滚动窗口内各类的 token 用量。"""
    c = cfg()
    hours = hours or float(c["window_hours"])
    cut = time.time() - hours * 3600
    out = {P0: 0, P1: 0, P2: 0}
    if not USAGE.exists():
        return out
    for line in USAGE.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（用量流水的坏行跳过，其余照样按优先级聚合）
            continue
        if float(r.get("ts") or 0) < cut:
            continue
        cls = r.get("class")
        if cls in out:
            out[cls] += int(r.get("tokens") or 0)
    return out


def ratio_state(hours: float = 0) -> dict:
    """闲时（P1+P2）的占比。P0 不计入闲时预算。"""
    c = cfg()
    u = usage_window(hours)
    idle = u[P1] + u[P2]
    p2_share = (u[P2] / idle) if idle else 0.0
    return {"usage": u, "idle_total": idle,
            "p1_share": (u[P1] / idle) if idle else 0.0,
            "p2_share": p2_share,
            "target_p2": float(c["idle_split"]["p2"]),
            "floor": float(c["p2_floor_ratio"])}


def next_class(hours: float = 0) -> tuple[str, str]:
    """下一个闲时会话该跑 P1 还是 P2。

    规则（确定性）：
      1. P2 占比 < floor（保底）→ 强制 P2，**不许被 P1 饿死**
      2. 否则按 9:1 目标：P2 占比 < 目标 → P2，否则 P1
    """
    c = cfg()
    s = ratio_state(hours)
    if s["idle_total"] == 0:
        return P2, "闲时预算为空，先跑 P2 保底"
    if s["p2_share"] < s["floor"]:
        return P2, f"P2 占比 {s['p2_share']:.1%} < 保底 {s['floor']:.1%}，强制 P2"
    if s["p2_share"] < s["target_p2"]:
        return P2, f"P2 占比 {s['p2_share']:.1%} < 目标 {s['target_p2']:.1%}"
    return P1, f"P2 占比 {s['p2_share']:.1%} 已达标，跑 P1"


def note_usage(cls: str, tokens: int) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with USAGE.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "class": cls,
                            "tokens": int(tokens), "at": now()}) + "\n")


# ── 资源保护与并发 ──────────────────────────────────────────
def can_start(role: str = "executor") -> tuple[bool, str]:
    """能不能开新会话。三条硬闸。"""
    c = cfg()
    mem = mem_available_mb()
    if mem and mem < int(c["mem_floor_mb"]):
        return False, f"MemAvailable {mem}MB < 下限 {c['mem_floor_mb']}MB"
    # 用 _load_live：死掉的实例记录不该继续占槽位（否则"并发 1/2"永远不降）
    st = _load_live()
    inst = st.get("instances") or {}
    n_max, n_why = max_concurrent_now()
    if len(inst) >= n_max:
        return False, f"并发 {len(inst)} 已达上限 {n_max}（{n_why}）"
    cap = role_cap_now(role, n_max)
    n_role = sum(1 for v in inst.values() if v.get("role") == role)
    if n_role >= cap:
        return False, f"角色 {role} 已有 {n_role} 个，达上限 {cap}"
    return True, f"可开（mem={mem}MB 并发={len(inst)}/{n_max}，{n_why}）"


def register(role: str, task: str, model: str = "", pid: int = 0,
             cls: str = P1) -> tuple[bool, str]:
    """注册一个实例。**检查和写入必须在同一把锁里**。

    原来先 `can_start()` 读一次状态，再 `_save_state()` 写一次——
    两次之间别的进程可以插进来注册，于是"检查通过"和"超额"同时成立。
    并发时这不是理论问题：100 次并发注册实测 90 次丢更新。
    """
    c = cfg()
    mem = mem_available_mb()
    if mem and mem < int(c["mem_floor_mb"]):
        return False, f"MemAvailable {mem}MB < 下限 {c['mem_floor_mb']}MB"

    def _do(st: dict) -> tuple[bool, str]:
        inst = st.setdefault("instances", {})
        if task in inst:
            return True, f"{task} 已注册（幂等）"
        n_max, n_why = max_concurrent_now()
        if len(inst) >= n_max:
            return False, f"并发 {len(inst)} 已达上限 {n_max}（{n_why}）"
        cap = role_cap_now(role, n_max)
        n_role = sum(1 for v in inst.values() if v.get("role") == role)
        if n_role >= cap:
            return False, f"角色 {role} 已有 {n_role} 个，达上限 {cap}"
        if model and any(v.get("model") == model for v in inst.values()):
            return False, f"模型 {model} 已有会话在跑（I8）"
        inst[task] = {
            "role": role, "model": model, "pid": pid, "class": cls,
            "started_at": time.time(), "at": now(),
        }
        return True, f"已注册 {task}（{role}/{cls}）"

    return _mutate(_do)


def register_control(role: str, task: str, cls: str = P1,
                     headroom_mb: int = 300,
                     pid: int = 0) -> tuple[bool, str]:
    """控制面角色（目前只有 manager）注册：**不占总并发名额**。

    为什么不能复用 `register()`：manager 是给**正在跑的**任务做全局裁决的。
    如果它和执行者抢同一个并发名额，满并发时它永远起不来，于是所有需要
    全局审核的改动都会被自己的资源策略永久堵死——fail-closed 变成死锁。

    仍然守两条硬闸：内存必须留出 `mem_floor_mb + headroom_mb`（控制面会话
    也要内存），以及角色上限（manager 只能有一个，否则两个管理者各判一套）。
    """
    c = cfg()
    mem = mem_available_mb()
    need = int(c["mem_floor_mb"]) + max(0, int(headroom_mb))
    if mem and mem < need:
        return False, f"MemAvailable {mem}MB < 控制面下限 {need}MB"

    def _do(st: dict) -> tuple[bool, str]:
        inst = st.setdefault("instances", {})
        if task in inst:
            return True, f"{task} 已注册（幂等）"
        n_max, _n_why = max_concurrent_now()
        cap = role_cap_now(role, n_max)
        n_role = sum(1 for v in inst.values() if v.get("role") == role)
        if n_role >= cap:
            return False, f"角色 {role} 已有 {n_role} 个，达上限 {cap}"
        inst[task] = {
            # pid 必须是真的：`_prune_stale` 把 pid=0 视为"已死"，
            # 控制面槽位会在下一次读时被回收，等于没有角色上限。
            "role": role, "model": "", "pid": int(pid or os.getpid()),
            "class": cls, "started_at": time.time(), "at": now(),
            "control": True,
        }
        return True, f"已注册控制面 {task}（{role}/{cls}，不占总并发）"

    return _mutate(_do)


def unregister(task: str) -> tuple[bool, str]:
    def _do(st: dict) -> tuple[bool, str]:
        inst = st.setdefault("instances", {})
        if task not in inst:
            return False, f"没有实例 {task}"
        rec = inst.pop(task)
        return True, f"已回收 {task}（{rec.get('role')}）"

    return _mutate(_do)


def sweep() -> tuple[int, str]:
    """回收过期实例。给运维和"开工前"用：进程被硬杀时 finally 不会跑。"""
    with _locked():
        raw = _load_state()
        before = len(raw.get("instances") or {})
        st = _prune_stale(raw)
        _save_state(st)
        after = len(st.get("instances") or {})
    return before - after, f"回收 {before - after} 条过期实例（剩余 {after} 条）"


def victim() -> tuple[str, str]:
    """资源超限时该杀谁：最低优先级优先，同级按最早启动。

    **绝不杀 P0**——杀 P0 等于把用户任务扔掉。
    """
    st = _load_live()
    inst = st.get("instances") or {}
    if not inst:
        return "", "没有实例"
    order = {P2: 0, P1: 1, P0: 2}
    cand = [(order.get(v.get("class"), 1), float(v.get("started_at") or 0), k)
            for k, v in inst.items() if v.get("class") != P0]
    if not cand:
        return "", "只有 P0 实例，不杀"
    cand.sort()
    return cand[0][2], f"选 {cand[0][2]}（class={P2 if cand[0][0]==0 else P1}）"


# ── 准入 ────────────────────────────────────────────────────
def admit(cls: str, key: str, tokens: int = 20000) -> tuple[bool, str]:
    """探索者 backlog 的提案准入：预算 / 资源 / 去重 / 12h 退避。"""
    c = cfg()
    if not key:
        return False, "缺去重键"
    st = _load_state()
    adm = st.setdefault("admitted", {})
    rec = adm.get(key) or {}
    if rec.get("at"):
        age_h = (time.time() - float(rec["at"])) / 3600
        if age_h < float(c["admit_backoff_h"]):
            return False, f"12h 退避内（{age_h:.1f}h 前试过，结论 {rec.get('result')}）"
    ok, why = can_start("executor")
    if not ok:
        return False, f"资源不足：{why}"
    s = ratio_state()
    if cls == P2 and s["p2_share"] >= s["target_p2"] * 2:
        return False, f"P2 已超额（{s['p2_share']:.1%}），让给 P1"
    with _locked():                 # 写入必须在锁内：读改写之间别人可能已准入
        st = _load_state()
        st.setdefault("admitted", {})[key] = {
            "at": time.time(), "class": cls, "tokens": int(tokens),
            "result": "admitted", "at_h": now()}
        _save_state(st)
    return True, f"准入 {key}（{cls}，预计 {tokens} token）"


def record_result(key: str, result: str) -> None:
    with _locked():
        st = _load_state()
        rec = (st.get("admitted") or {}).get(key)
        if rec:
            rec["result"] = result
            _save_state(st)


# ── 抢占 ────────────────────────────────────────────────────
def preempt(pid: int, task: str, topic: str = "", grace: int = 0) -> dict:
    """优雅抢占：先落交接包 → SIGTERM → 等 grace → SIGKILL。

    返回时间线，供验收贴证据。
    """
    c = cfg()
    grace = grace or int(c["grace_s"])
    t0 = time.time()
    timeline = {"task": task, "pid": pid, "started": now()}

    # 1. 交接包（崩溃也能重建，所以失败不阻断抢占）
    try:
        sys.path.insert(0, str(_REPO / "scripts"))
        import handoff as HF
        ws = HOME / "topics" / (topic or "demo") / "workspace"
        rc, msg = HF.scribe(task, topic or "demo",
                            HOME / "topics" / (topic or "demo") / "progress.jsonl", ws)
        timeline["handoff"] = msg[:120]
    except Exception as exc:  # noqa: BLE001
        timeline["handoff"] = f"失败：{type(exc).__name__}"

    # 2. SIGTERM（步骤边界；Windows 无 SIGTERM，taskkill 非强制对控制台
    # 进程可能返回「只能强制终止」——这表示优雅请求已尝试、进程仍在，
    # 继续走宽限等待与 force 收尾，不把整次抢占抛崩）。
    try:
        delivered = PPROC.terminate(pid, force=False)
    except OSError as exc:
        if os.name != "nt" or "forcefully" not in str(exc).lower():
            raise
        delivered = True
    if delivered:
        timeline["sigterm"] = "已发送"
    else:
        timeline["sigterm"] = "进程已不在"
        timeline["elapsed_s"] = round(time.time() - t0, 1)
        return timeline

    # 3. 等宽限
    deadline = time.time() + grace
    while time.time() < deadline:
        if not PPROC.alive(pid):
            timeline["exited"] = "优雅退出"
            timeline["elapsed_s"] = round(time.time() - t0, 1)
            return timeline
        time.sleep(0.5)

    # 4. 强杀
    if PPROC.terminate(pid, force=True):
        timeline["sigkill"] = "已强杀"
    else:
        timeline["sigkill"] = "已自行退出"
    timeline["elapsed_s"] = round(time.time() - t0, 1)
    return timeline


def p0_pending() -> tuple[bool, str]:
    """有没有等待中的 P0 任务。

    判据是**文件系统**：`~/topics/user-*/queue/<role>/*.json` 里有未处理的
    消息。不看模型说法、不看内存里的状态——这样即使控制面崩了重启，
    也能正确判断"用户在等"。
    """
    base = HOME / "topics"
    if not base.is_dir():
        return False, "没有 topics"
    n = 0
    names = []
    for d in sorted(base.iterdir()):
        if not d.is_dir() or not d.name.startswith("user-"):
            continue
        for f in (d / "queue").glob("*/*.json"):
            # 只算**会触发执行**的消息。response 是投递给人看的回执，
            # 它不会被执行，会一直躺在队列里。
            # 原来这里不看类型：两条 response 就让调度器以为"P0 在排队"，
            # 于是**永久不开工**，而打印的理由是"1 条 P0 排队：resp-179"，
            # 人会以为真有人在等。这类"功能正常但什么都不做"的退化最难发现。
            try:
                m = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001  # noqa: swallow（坏文件跳过，下一轮 GC 清理）
                continue
            if str(m.get("type") or "") not in MSGTYPES.TRIGGERING:
                continue
            n += 1
            if len(names) < 3:
                names.append(f"{d.name}/{f.stem[:8]}")
    if n:
        return True, f"{n} 条 P0 排队：{', '.join(names)}"
    return False, "无 P0 排队"


def mark_p0(at: float | None = None) -> None:
    with _locked():
        st = _load_state()
        st["last_p0_at"] = at or time.time()
        _save_state(st)


def p0_cleared() -> tuple[bool, str]:
    """P0 是否已清空且冷却完毕。决定"续旧任务"还是"开新任务"。"""
    c = cfg()
    st = _load_state()
    last = float(st.get("last_p0_at") or 0)
    if not last:
        return True, "从未有过 P0"
    age = time.time() - last
    if age < float(c["cooldown_s"]):
        return False, f"P0 冷却中（{age:.0f}s / {c['cooldown_s']}s）"
    return True, f"P0 已冷却 {age:.0f}s，可以续旧任务"


# ── P2 维护清单（只列不需要特权的）──────────────────────────
def p2_plan() -> dict:
    c = cfg()
    return {
        "runnable": [
            {"task": "queue-gc", "why": "清理过期消息（非触发类 1h 标已读 / 3d 删）",
             "cmd": "python3 scripts/queue-gc.py"},
            {"task": "log-gc", "why": "日志按大小轮转，防止撑满磁盘",
             "cmd": "journalctl --user --vacuum-size=200M"},
            {"task": "mem-hotspot", "why": "看容器与进程的内存热点（只读）",
             "cmd": "docker stats --no-stream"},
            {"task": "dir-check", "why": "检查 topics/life 目录膨胀（只读）",
             "cmd": "du -sh ~/topics/* ~/life/* 2>/dev/null | sort -h | tail -5"},
        ],
        "privileged_manual": list(c["privileged_backlog"]),
        "note": "需要特权的写进 manual 清单，等第 7 步（恢复能力补齐后）",
    }


def status() -> dict:
    s = ratio_state()
    st = _load_state()
    ok, why = can_start("executor")
    nc, nwhy = next_class()
    return {
        "priority": {"P0": "用户 topic", "P1": "闲时探索", "P2": "管理者维护"},
        "ratio": s,
        "next_class": nc, "next_why": nwhy,
        "can_start": ok, "can_start_why": why,
        "instances": st.get("instances") or {},
        "mem_mb": mem_available_mb(),
        "p0": p0_cleared(),
        "p2_plan": p2_plan(),
    }


# ── 自检（纯函数，不碰网络/模型）────────────────────────────
def selftest() -> int:
    fails = 0

    def ck(label, cond, detail=""):
        nonlocal fails
        if cond:
            print(f"  ✓ {label}")
        else:
            fails += 1
            print(f"  ✗ {label}  {detail}")

    ck("用户 topic 判 P0", prio_of("user-a") == P0)
    ck("human 请求判 P0", prio_of("", "request", "human") == P0)
    ck("维护任务判 P2", prio_of("", "queue-gc") == P2)
    ck("其余判 P1", prio_of("demo", "task_assignment", "pipeline") == P1)

    # 9:1：注入用量验证比例与保底
    global USAGE, SCHED
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    old_u, old_s = USAGE, SCHED
    try:
        USAGE = tmp / "u.jsonl"
        SCHED = tmp / "s.json"
        note_usage(P1, 90000)
        note_usage(P2, 10000)
        s = ratio_state()
        ck("9:1 时 P2 占比 10%", abs(s["p2_share"] - 0.1) < 0.01, f"{s['p2_share']:.3f}")
        ck("达标后跑 P1", next_class()[0] == P1, next_class()[1])

        USAGE.write_text("")
        note_usage(P1, 99000)
        note_usage(P2, 1000)      # 1% < 5% 保底
        s2 = ratio_state()
        ck("P2 被饿死时占比 1%", abs(s2["p2_share"] - 0.01) < 0.005, f"{s2['p2_share']:.3f}")
        ck("保底强制跑 P2", next_class()[0] == P2, next_class()[1])

        USAGE.write_text("")
        ck("空窗口先跑 P2", next_class()[0] == P2)
    finally:
        USAGE, SCHED = old_u, old_s
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n自检：{'全部通过' if not fails else f'{fails} 项失败'}")
    return 0 if not fails else 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="scheduler")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("next")
    sub.add_parser("victim")
    sub.add_parser("sweep")
    sub.add_parser("selftest")
    a1 = sub.add_parser("admit"); a1.add_argument("--class", dest="cls", default=P1)
    a1.add_argument("--key", required=True); a1.add_argument("--tokens", type=int, default=20000)
    r1 = sub.add_parser("register"); r1.add_argument("--role", default="executor")
    r1.add_argument("--task", required=True); r1.add_argument("--model", default="")
    r1.add_argument("--pid", type=int, default=0); r1.add_argument("--class", dest="cls", default=P1)
    u1 = sub.add_parser("unregister"); u1.add_argument("--task", required=True)
    p1 = sub.add_parser("preempt"); p1.add_argument("--pid", type=int, required=True)
    p1.add_argument("--task", required=True); p1.add_argument("--topic", default="")
    p1.add_argument("--grace", type=int, default=0)
    n1 = sub.add_parser("note"); n1.add_argument("--class", dest="cls", required=True)
    n1.add_argument("--tokens", type=int, required=True)

    args = ap.parse_args()
    if args.cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "next":
        c, why = next_class(); print(f"{c} —— {why}"); return 0
    if args.cmd == "victim":
        v, why = victim(); print(f"{v or '（无）'} —— {why}"); return 0
    if args.cmd == "sweep":
        n, why = sweep(); print(why); return 0
    if args.cmd == "selftest":
        return selftest()
    if args.cmd == "admit":
        ok, why = admit(args.cls, args.key, args.tokens); print(why); return 0 if ok else 1
    if args.cmd == "register":
        ok, why = register(args.role, args.task, args.model, args.pid, args.cls)
        print(why); return 0 if ok else 1
    if args.cmd == "unregister":
        ok, why = unregister(args.task); print(why); return 0 if ok else 1
    if args.cmd == "preempt":
        print(json.dumps(preempt(args.pid, args.task, args.topic, args.grace),
                         ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "note":
        note_usage(args.cls, args.tokens); print(f"已记 {args.cls} {args.tokens} token")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
