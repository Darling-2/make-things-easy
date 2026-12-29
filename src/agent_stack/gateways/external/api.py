"""外部接入网关 —— 让外部 Hermes（和人）看见系统、并能提交任务。

用户的要求：
「外部Hermes也要能了解系统情况，知道怎么使用系统等等。」

两条硬约束
----------
1. **只读优先**。外部会话默认只能看，不能改。提交入口单独开，受两道闸：
   限额面板 `external.submit_enabled` / `external.submit_per_day`，
   外加一枚只能"往关的方向"拉的紧急环境变量（见 `submit_enabled()`）。
   "能了解系统"和"能改系统"是两件事，混在一起就等于把控制面
   暴露给任何一个会话。

2. **返回结构化 JSON，不返回散文**。散文要模型去理解，理解就会有偏差；
   结构化数据可以被断言、被测试、被下游程序直接消费。

工具清单（由插件注册，见 `plugins/agent_stack`）
------------------------------------------------
| 工具 | 读/写 | 作用 |
|---|---|---|
| `stack_status` | 读 | 系统总览：阶段分布、在飞工作流、队列、健康、**自己的提交额度** |
| `stack_topics` | 读 | topic 列表与各自阶段 |
| `stack_workstreams` | 读 | 某 topic 下的工作流与轮数 |
| `stack_handoff` | 读 | 某工作流的交接包 |
| `stack_submit` | 写 | 提交新目标（自动打 origin=external） |
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from agent_stack import limits as LIM
from agent_stack.contracts import Origin, TopicPhase, WorkstreamState
from agent_stack.ports import exec as P_EXEC
from agent_stack.ports import process as PPROC
from agent_stack.store.topic import TopicStore, resolve_topic_name

#: 外部 HTTP API（scripts/agent-gateway.py）响应信封的 schema 版本（B8）。
#: 单一事实源：网关 `_send` 统一在 JSON 响应 dict 上盖 `schema_version`；
#: 任何路由响应字段的增删/改名都必须 bump 这一版，并同步刷新
#: `tests/fixtures/external_api_schema.json` 快照——`tests/unit/test_agent_gateway.py`
#: 的「外部 API schema 快照」断言会对比实际响应形状，漂移即红。
SCHEMA_VERSION = 1


def stamp_schema(obj):
    """给外部 API 响应 dict 盖上 schema_version（已有则原样保留）。

    非 dict 响应（理论上不存在）原样返回，不伪造 envelop。
    """
    if isinstance(obj, dict) and "schema_version" not in obj:
        return {**obj, "schema_version": SCHEMA_VERSION}
    return obj


def _inflight_row(store: TopicStore, t) -> dict | None:
    """一条在飞主题的总览行（外部总览与网页首屏共用这一份）。

    旧工作流 Topic 按 workstreams 计数；Quad 容器没有工作流账，按 Unit
    相位折算成同一组键（total/succeeded/pending/blocked）——网页首屏的
    进度条直接读这组键。全量切 Quad 后如果还按"没有 workstreams 就跳过"，
    在飞列表会永远是空的。两者都没有的裸 topic 仍不进在飞列表。
    """
    base = {"topic": t.name, "phase": t.phase, "origin": t.tag.origin,
            "priority": t.priority}
    wss = store.load_workstreams(t.name)
    if wss:
        return {**base, "workstreams": {
            "total": len(wss),
            "succeeded": sum(1 for w in wss
                             if w.state == WorkstreamState.SUCCEEDED.value),
            "pending": sum(1 for w in wss
                           if w.state == WorkstreamState.PENDING.value),
            "blocked": sum(1 for w in wss
                           if w.state in (WorkstreamState.BLOCKED.value,
                                          WorkstreamState.STALLED.value)),
        }}
    if str(t.engine_version or "") != "quad_step_v1" \
            and not str(t.unit_id or "").strip():
        return None
    total = done = failed = 0
    units_error = ""
    try:
        from agent_stack.contracts.unit import QuadPhase
        from agent_stack.store.quad import QuadStore
        units = QuadStore(store, t.name).list()
        total = len(units)
        done = sum(1 for u in units if u.phase == QuadPhase.COMPLETED.value)
        failed = sum(1 for u in units if u.phase == QuadPhase.FAILED.value)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（Unit 账读不出→计数留 0 并随行带出原因，不拖垮总览）
        units_error = f"{type(exc).__name__}: {exc}"[:200]
    row = {**base, "engine": str(t.engine_version or ""),
           "workstreams": {"total": total, "succeeded": done,
                           "pending": max(0, total - done - failed),
                           "blocked": failed}}
    if units_error:
        row["units_error"] = units_error
    return row


# ── 读 ──────────────────────────────────────────────────────
def status(store: TopicStore | None = None) -> dict:
    """系统总览。**每个字段都能被断言**，不放"看起来还行"这种话。"""
    store = store or TopicStore()
    from agent_stack.store import delivery_outbox as OUTBOX
    topics = store.list()
    by_phase: dict[str, int] = {}
    for t in topics:
        by_phase[t.phase] = by_phase.get(t.phase, 0) + 1

    inflight = []
    for t in topics:
        # v6.5.3：隔离/legacy 不是"在飞"——它们是事后归档与历史导入，
        # 摆在第一屏的 Active themes 里只会让人误会"还有事在跑"
        # （实测：被隔离的伪 epic m1/m2/m3 与 canary 长期挂在第一屏）。
        # 它们仍然完整可见：04 全部主题（隔离徽章）与项目树。
        if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                       TopicPhase.QUARANTINED.value, TopicPhase.LEGACY.value):
            continue
        row = _inflight_row(store, t)
        if row is not None:
            inflight.append(row)

    return {
        "ok": True,
        "at": _now(),
        "topics": {"total": len(topics), "by_phase": by_phase},
        "inflight": inflight,
        "health": health(),
        "queues": queues(),
        "deliveries": OUTBOX.stats(),
        # 外部会话先看这里再决定要不要提交：left=0 时它会被拒，
        # 让它提前看见用量比让它撞一次错误诚实。
        "external": external_gate(store),
        "how_to": _HOWTO,
    }


def health() -> dict:
    """设备与服务健康。取不到就写 `null`，**不写 0**——
    0 会被读成"很好"，而 `null` 才诚实地表示"没读到"。"""
    out: dict = {"mem_avail_mb": None, "disk_free_mb": None,
                 "temp_c": None, "load1": None,
                 "failed_units": failed_units()}
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            out["mem_avail_mb"] = int(reading)
    except Exception:  # noqa: BLE001  # noqa: swallow（探测项读不到就缺这一格，不编数）
        pass
    out["disk_free_mb"] = PPROC.disk_free_mb("/")
    try:
        out["temp_c"] = round(
            int(Path("/sys/class/thermal/thermal_zone0/temp")
                .read_text(encoding="utf-8").strip()) / 1000, 1)
    except (OSError, ValueError):  # noqa: swallow（这台内核没有 thermal 节点：温度格留空，其余资源格照常报）
        pass
    la = PPROC.loadavg()
    if la is not None:
        out["load1"] = round(la[0], 2)
    return out


# 统一服务层探针（依赖倒置）。
#
# 分层锁（scripts/arch-map.py、tests/test-architecture.py）规定
# gateways(rank2) 不得静态 import ops(rank4)，函数内延迟 `from ...ops import
# services` 也会被 AST 抓到。因此这里不直接依赖 ops.services，而是：
#   1. 上层装配（apps/console、入口）可通过 set_failed_units_provider 注入；
#   2. 未注入时用 importlib 做**可选运行时定位**——ops 层不存在/后端不可用
#      时返回 None，绝不直连 systemctl，也不伪造空列表。
# 长期更干净的做法是 S3a 把只读服务探针下沉到 ports（rank0），或为该边补
# 带理由的分层例外（需同时改 arch-map.py 与 test-architecture.py，超出 S3b
# 文件范围）。
_failed_units_provider = None


def set_failed_units_provider(fn) -> None:
    """注入 failed_units 探针；fn(*, limit) -> list[str] | None。"""
    global _failed_units_provider
    _failed_units_provider = fn


def _locate_failed_units(*, limit: int = 12) -> list[str] | None:
    """可选地定位 ops.services（运行时，非静态分层边）。"""
    try:
        import importlib

        svc = importlib.import_module("agent_stack.ops.services")
        if not svc.has_bus():
            return None
        names = [str(n).strip() for n in (svc.failed_units() or [])]
        return [n for n in names if n][:limit]
    except Exception:  # noqa: BLE001  # noqa: swallow（ops 层缺失/后端不可用=未知）
        return None


def failed_units(*, limit: int = 12) -> list[str] | None:
    """服务后端自己报 failed 的单元；**问不到就返回 None**。

    这个键原来叫 `services_down`，而且没有任何一处给它赋值——恒为 null，
    于是 `health()` 里那句"服务健康"其实是半句空话：设备数字能读到，
    服务读不到。另一个问题是名字：`down` 会让人以为它在说"服务在不在跑"，
    而反复崩溃重启的单元状态是 `activating`，**不是** `failed`。
    现在按实测的东西命名，不多承诺。

    问不到（后端/总线不可用、服务层异常）一律返回 None 而不是 []：
    把这种失败读成空列表，就是造一条"没有失败单元"的假数据——
    `scripts/health.py` 旧 `_user_env` 注释记着它被这个坑过
    （67 条采样全记成全挂）。

    S3b：改走统一服务层（注入探针或运行时定位 `services.failed_units()`），
    Linux 后端等价旧命令；macOS/Windows 由对应后端给出失败态（无此概念时
    为 []）。
    """
    try:
        if _failed_units_provider is not None:
            return _failed_units_provider(limit=limit)
        return _locate_failed_units(limit=limit)
    except Exception:  # noqa: BLE001  # noqa: swallow（问不到就是 None，不抛给外部调用方）
        return None


def queues() -> dict:
    """消息队列积压。读不到就空字典，不报错。

    路径来自 `gateways/message/queue.queue_root()`（agent 间通信网关的
    唯一事实源，支持 `AGENT_STACK_QUEUE` 覆盖）。原来这里自己拼
    `~/.hermes/autonomous/message_queue`：env 一设，external 报的积压和
    真正投递的队列就是两个目录的数——"看起来没积压"和"没在投递"从此分不清。
    """
    from ..message.queue import queue_root
    root = queue_root()
    out: dict = {}
    try:
        for p in sorted(root.iterdir()):
            if not p.is_dir():
                continue
            out[p.name] = len([x for x in p.iterdir() if x.suffix == ".json"])
    except OSError:  # noqa: swallow（队列根读不出就当没有堆积）
        pass
    return out


def topics(store: TopicStore | None = None, *, phase: str = "",
           limit: int = 30) -> dict:
    store = store or TopicStore()
    rows = []
    for t in store.list(phase=phase)[:limit]:
        wss = store.load_workstreams(t.name)
        engine = (t.engine_version
                  or ("unit_runner_v1" if str(t.unit_id or "").strip() else "legacy"))
        rows.append({
            "name": t.name,
            "goal": t.goal[:200],
            "phase": t.phase,
            "origin": t.tag.origin,
            "priority": t.priority,
            "updated_at": t.updated_at,
            "engine": engine,
            "unit_id": t.unit_id,
            "total_units": int(t.total_units or 0),
            "terminal_outcome": t.terminal_outcome,
            "control_state": t.control_state,
            "request_id": t.tag.request_id,
            "reply_to": t.tag.reply_to,
            "workstreams": len(wss),
            "succeeded": sum(1 for w in wss
                             if w.state == WorkstreamState.SUCCEEDED.value),
            "paused_by": t.paused_by,
        })
    return {"ok": True, "count": len(rows), "topics": rows}


def tree(name: str, store: TopicStore | None = None) -> dict:
    """一个 Topic 的真实执行拓扑：Quad 返回 Unit 树，旧账返回工作流列表。

    外部会话只读；不返回提示词、会话正文或本机路径之外的东西。
    """
    store = store or TopicStore()
    if not store.exists(name):
        return {"ok": False, "error": f"没有 topic {name}"}
    t = store.load(name)
    engine = (t.engine_version
              or ("unit_runner_v1" if str(t.unit_id or "").strip() else "legacy"))
    base = {"ok": True, "topic": name, "goal": t.goal, "phase": t.phase,
            "engine": engine, "origin": t.tag.origin,
            "terminal_outcome": t.terminal_outcome,
            "total_units": int(t.total_units or 0)}
    if engine == "quad_step_v1" and str(t.root_topic_id or "").strip():
        from agent_stack.store.quad import QuadStore
        try:
            q = QuadStore(store, name)
            view = q.tree_view(t.root_topic_id)
            return {**base, "root": t.root_topic_id, "tree": view,
                    "units": len(q.list())}
        except Exception as exc:  # noqa: BLE001
            return {**base, "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"}
    return {**base, "workstreams": workstreams(name, store=store).get("workstreams", [])}


def deliveries(*, reply_to: str = "", state: str = "", limit: int = 50) -> dict:
    """外部提交的回执。按 reply_to 过滤，拿到后调 delivery_ack 确认。"""
    from agent_stack.store import delivery_outbox as OUTBOX
    rows = OUTBOX.list(state=state, reply_to=reply_to, limit=limit)
    return {"ok": True, "count": len(rows), "deliveries": rows,
            "stats": OUTBOX.stats()}


def delivery_ack(item: str, *, by: str = "external-hermes") -> dict:
    from agent_stack.store import delivery_outbox as OUTBOX
    try:
        row = OUTBOX.ack(item, by=by)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "delivery": row}


def workstreams(name: str, store: TopicStore | None = None) -> dict:
    store = store or TopicStore()
    if not store.exists(name):
        return {"ok": False, "error": f"没有 topic {name}"}
    t = store.load(name)
    ws = store.load_workstreams(name)
    engine = (t.engine_version
              or ("unit_runner_v1" if str(t.unit_id or "").strip() else "legacy"))
    out = {
        "ok": True, "topic": name, "goal": t.goal, "phase": t.phase,
        "engine": engine,
        "workstreams": [{
            "id": w.id, "part": w.part, "agent": w.agent,
            "state": w.state, "rounds": w.rounds,
            "goal": w.goal[:200],
            "write_set": w.write_set[:10],
            "depends_on": (w.depends_on or [])[:8],
            "requirement_ids": (w.requirement_ids or [])[:8],
            "approval": w.approval,
            "evidence": (w.evidence or "")[:160],
            "last_defects": (w.last_defects or [])[:4],
        } for w in ws],
    }
    if engine == "quad_step_v1" and str(t.root_topic_id or "").strip():
        # Quad Topic 没有工作流行：把真实 Unit 树一并给出，外部不必再猜。
        out.update(tree(name, store=store))
    return out


def handoff(task_id: str, *, seq: int = 0) -> dict:
    # 读已存的交接包走 store 层，不 import agents——gateways 在 agents 之下，
    # 向上依赖会让"只想读一个文件"的外部工具把整个 agent 执行栈拖进来。
    from agent_stack.store import handoff as HF
    pkg = HF.load(task_id, seq)
    if pkg is None:
        # 指定了 seq 却没有那一份：说清是"这一号不存在"，不是"这个任务没交接过"。
        # （store 层原来会兜到"最新的一份"，于是外部拿到的是**另一个 seq** 的
        # 未完成/下一步，看起来却像它要的那一份。）
        return {"ok": False,
                "error": (f"{task_id} 没有第 {seq} 号交接包" if seq
                          else f"没有 {task_id} 的交接包")}
    return {"ok": True, "package": pkg.to_dict(),
            "markdown": pkg.render()}


# ── 写（唯一入口，受闸门与配额约束）───────────────────────────
@dataclass
class SubmitResult:
    ok: bool = False
    topic: str = ""
    error: str = ""
    created: bool = False      # False = 这个目标早就在系统里（幂等落回同一个 topic）
    used: int = 0              # 今天外部已经新建过几个 topic（含这一次）
    per_day: int = 0           # 面板值；0 = 不限量
    left: int | None = None    # 还能新建几个；不限量时为 None 而不是一个大数

    def to_dict(self) -> dict:
        return {"ok": self.ok, "topic": self.topic, "error": self.error,
                "created": self.created, "quota": {"per_day": self.per_day,
                                                   "used_today": self.used,
                                                   "left": self.left}}


def submit_enabled() -> tuple[bool, str]:
    """外部提交口的开关。返回 `(能不能提交, 为什么不能)`。

    两道手柄，**任一为关即关闭**，返回理由时说清是哪一道关的：

    1. 限额面板 `external.submit_enabled` —— 正式手柄。网页端或
       `python3 -m agent_stack.limits set external.submit_enabled false`
       都改得动，下一调用立刻生效，不用改代码、不用重启服务。
    2. `AGENT_STACK_EXTERNAL_SUBMIT=0` —— 紧急拉闸。写进 systemd drop-in
       就对整个进程生效，**面板说开也拦得住**；反过来环境变量=1 不能把
       面板关掉的那道闸撬开。

    为什么不默认关：外部 Hermes 是用户设计的两个正式入口之一
    （另一个是自主探索）。默认关掉等于把这条入口废掉。
    为什么必须有两道：出问题时要能立刻切断。原来只有环境变量那一枚，
    而本文件顶部的注释一直在宣称"受 `limits.external.submit_enabled`
    与每日配额约束"——面板上根本没有这两行，配额也不存在。注释说的
    是一套、代码做的是另一套，这是最难查的缺口：读注释的人会放心。
    """
    cfg = LIM.overlay_external()
    if not cfg["submit_enabled"]:
        return False, "外部提交已关闭（限额面板「外部 Hermes 可以提交任务」）"
    v = str(os.environ.get("AGENT_STACK_EXTERNAL_SUBMIT", "1")).strip().lower()
    if v in ("0", "false", "no", "off"):
        return False, "外部提交已关闭（AGENT_STACK_EXTERNAL_SUBMIT=0）"
    return True, ""


def used_today(store: TopicStore | None = None) -> int:
    """今天由外部**新建**出来的 topic 数。

    直接从 topic 账本派生，不另记一份流水：那份流水文件会说谎。重启、
    手工删 topic、换机器都会让它和真实账本分叉，而分叉的方向几乎总是
    "额度看起来还没用完"。topic 目录本身就是不可辩驳的流水——每个外部
    topic 一个 meta.json，`created_at` 和 `tag.origin` 都在里面。
    """
    store = store or TopicStore()
    day = _now()[:10]
    return sum(1 for t in store.list()
               if t.tag.origin == Origin.EXTERNAL.value
               and str(t.created_at or "").startswith(day))


def external_gate(store: TopicStore | None = None) -> dict:
    """提交闸门的当前状态：开关 + 今日用量。

    **`submit()` 与 `status()` 共用这一份判定**，两处不会说出不同的话：
    外部会话先 `stack_status` 看到 `left=0`，就不必再撞一次 `stack_submit`
    才被拒；反过来它在这里看到"闸门已关闭"，也不该去猜是不是额度问题。
    """
    cfg = LIM.overlay_external()
    used = used_today(store)
    per_day = cfg["submit_per_day"]
    ok, why = submit_enabled()
    return {"can_submit": ok, "closed_by": why,
            "per_day": per_day, "used_today": used,
            "left": None if per_day <= 0 else max(0, per_day - used)}


def submit(goal: str, *, submitted_by: str = "external-hermes",
           note: str = "", request_id: str = "", reply_to: str = "",
           name: str = "", store: TopicStore | None = None) -> SubmitResult:
    """外部提交一个目标。走与内部完全相同的打标签与优先级路径。

    `origin=external`：比人低一档，比自主高——它有具体发起者，
    不是系统自己找的活。`request_id`/`reply_to` 用于终态回执：
    系统关闭 Topic 后把摘要与产物清单写进 delivery-outbox。
    """
    ok, why = submit_enabled()
    if not ok:
        return SubmitResult(ok=False, error=why)
    goal = str(goal or "").strip()
    if len(goal) < 4:
        return SubmitResult(ok=False, error="目标太短（至少 4 个字）")
    if len(goal) > 2000:
        return SubmitResult(ok=False, error="目标太长（上限 2000 字）")
    store = store or TopicStore()
    cfg = LIM.overlay_external()
    per_day = cfg["submit_per_day"]
    used = used_today(store)
    # 幂等重提既不占额度，也不该被额度拦住。优先按 request_id 查首次关联；
    # 没有 request_id 的旧调用才退回“同名 Topic 已存在”的兼容判断。
    # 否则每日额度用尽后，已受理请求的网络重试仍会被挡在创建之前。
    from agent_stack.store import external_requests as REQ
    prior = REQ.find(store, request_id)
    if prior:
        fresh = False
    else:
        try:
            fresh = not store.exists(resolve_topic_name(store, goal, name))
        except ValueError as exc:
            return SubmitResult(ok=False, error=str(exc))
    if fresh and per_day > 0 and used >= per_day:
        return SubmitResult(ok=False, used=used, per_day=per_day, left=0,
                            error=(f"今天外部提交额度已用完（{used}/{per_day}）。"
                                   f"明天 0 点恢复；要放开就在限额面板调"
                                   f"「外部每天可新建 topic 数」（0 = 不限量）"))
    def _atomic_quota() -> str:
        # 在 REQ.locked 内执行：所有外部首次创建共享同一把索引锁，因而
        # “重新计数 → 判断 → create”不存在并发 TOCTOU。
        if per_day <= 0:
            return ""
        current = used_today(store)
        if current >= per_day:
            return (f"今天外部提交额度已用完（{current}/{per_day}）。"
                    f"明天 0 点恢复；要放开就在限额面板调"
                    f"「外部每天可新建 topic 数」（0 = 不限量）")
        return ""

    try:
        from agent_stack.gateways.external import intake as EXT_INTAKE
        r = EXT_INTAKE.submit(goal, submitted_by=submitted_by, note=note,
                              name=name, request_id=request_id, reply_to=reply_to,
                              quota_check=_atomic_quota, store=store)
    except PermissionError as exc:
        return SubmitResult(ok=False, used=per_day, per_day=per_day, left=0,
                            error=str(exc))
    except Exception as exc:  # noqa: BLE001
        return SubmitResult(ok=False, error=f"{type(exc).__name__}: {exc}")
    used_now = used + 1 if r.created else used
    left = None if per_day <= 0 else max(0, per_day - used_now)
    # 注意：网关层不反向依赖 flow。终态同名 Topic 的立即收口由应用层
    # `flow.delivery_dispatch.submit_external` 编排，避免破坏分层锁。
    return SubmitResult(ok=True, topic=r.topic.name, created=r.created,
                        used=used_now, per_day=per_day, left=left)


_HOWTO = {
    "第一次接入": "stack_guide() —— 返回完整接入指南（系统是什么/优先级/工具用法/礼仪）",
    "看状态": "stack_status()",
    "看有哪些 topic": "stack_topics()",
    "看某个 topic 的工作流": "stack_workstreams(name)",
    "读交接包": "stack_handoff(task_id)",
    "看真实拓扑": "stack_tree(name) —— Quad Topic 返回 Unit 树，旧账返回工作流",
    "提交任务": "stack_submit(goal, request_id, reply_to) —— 会进入系统排队，"
               "按 external 优先级处理；关闭后按 reply_to 出现在 stack_deliveries",
    "取回执": "stack_deliveries(reply_to) —— 拿 summary/artifacts；"
             "确认后 stack_delivery_ack(id)",
    "提交被拒了看哪里": "stack_status() 里的 external：can_submit=false 是闸门关了，"
                       "left=0 是今天的「外部每天可新建 topic 数」用完了",
    "topic 停在 failed 怎么办": "那是轮数用尽或全部失败之后的**转人工**态，系统不会自动重试。"
                              "外部工具没有放回去的动词——只有人能跑 `flow retry <topic>`"
                              "（不带 --phase 时它会说明账本里缺哪一格）。"
                              "看到 failed 就在讨论里讲清楚，**不要**重 submit 一条同目标的"
                              "来绕过：旧 topic 的账、工作区、分支会留在原地，"
                              "同一段活被两台机器各做一半。",
    "不要做": "不要直接改 ~/topics 或 ~/life 下的文件；那会绕过审查与账本",
    "想系统学": "stack_guide() —— 六个工具、好目标怎么写、边界与礼仪，一份文档讲全",
}


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def as_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


__all__ = ["SCHEMA_VERSION", "stamp_schema", "external_gate", "failed_units", "status", "health", "queues",
           "topics", "workstreams", "handoff", "tree", "deliveries",
           "delivery_ack",
           "submit", "submit_enabled", "used_today", "SubmitResult", "as_json"]
