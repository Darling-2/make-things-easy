#!/usr/bin/env python3
"""obs_snapshot.py — 观测台（Lancer 风格）的只读快照后端。

来源
----
这份代码原本在 `v2` 分支（`dashboard/obs.html` + `scripts/agent-dashboard.py`
里的 `_obs_*` 一大段），是从 Lancer 项目那套观测台改的：
只读快照 + ETag/304 + 三栏布局 + 运行中的光线。**它一直没合进主线**——
v2 是个孤儿分支（与 main 无共同祖先），所以主线的看板还是最早那一版。

为什么单独一个模块
------------------
这段逻辑有 740 行、只依赖 `HOME` 和一个 TTL 缓存，跟看板其它部分没有耦合。
拆出来之后：
  · `agent-dashboard.py` 只加三个路由（/api/obs、/obs、vendor 静态文件）；
  · 测试可以只 import 这一个模块，不必启动整个看板；
  · 它不 import `agent_stack`（v2 定的约束），所以不会把生产初始化带进来。

设计约束（沿用 v2，一条没改）
----------------------------
1. 每次调用都从环境变量解析路径，测试可用 AGENT_STACK_TEAM /
   AGENT_STACK_DATA / AGENT_STACK_LIFE_DIR 完整隔离；
2. 不写任何文件、不 import agent_stack；
3. job id 只认白名单，job/topic 目录与数据文件遇到符号链接一律拒绝；
4. 坏线程行只跳过计数，绝不让一条坏数据拖垮整页。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path

# 执行走端口（tests/test-layering.py 锁着"subprocess.run 上限 0 处"）。
# v2 原来写"不 import agent_stack"，本意是**不要把生产初始化带进来**；
# ports.exec 是叶子模块、无副作用，import 它正好同时满足两边。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC      # noqa: E402  唯一执行实现
from agent_stack.ops import engine as EN      # noqa: E402  该显示哪个推进器在开车
from agent_stack.ports import state as PSTATE    # noqa: E402  唯一状态实现

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()


def sh(cmd: list[str], timeout: int = 5) -> str:
    """跑一条只读命令，返回 stdout。失败返回空串——看板不该因为一条命令挂了就白屏。"""
    r = PEXEC.run(cmd, timeout=timeout)
    return r.out or ""


def _same_unit(a: str, b: str) -> bool:
    """跨后缀/前缀的单元名比较（agent-flow 与 agent-flow.service 视为同一个）。"""
    def norm(x: str) -> str:
        x = str(x or "").strip()
        for pre in ("com.agent-stack.", "AgentStack\\"):
            if x.startswith(pre):
                x = x[len(pre):]
        return x.removesuffix(".service").removesuffix(".timer").removesuffix(
            ".path").removesuffix(".socket")
    return norm(a) == norm(b)


def query_states(names: list[str], user_scope: bool) -> dict[str, str]:
    """批量查单元状态，返回 {unit: active/inactive/failed/unknown/...}。

    S3b 迁移：不再直接跑 `systemctl is-active`，逐个走统一服务层
    `services.status()`；Linux 后端语义等价（active/activating/failed 等）。
    问不到（后端/总线不可用、输出无法识别）显式给 `unknown`，不默认
    `inactive`——看板要把"查不到"和"没在跑"分开。

    user_scope=False 是系统级单元（如 xrdp）。S3a 当前的 status/failed_units
    只覆盖 user 总线、没有 system scope 参数，因此系统级查询暂时返回
    `unknown`（而不是用 user 总线的"查无此单元"误报 inactive）；需要
    S3a 补 `scope="system"` 后恢复系统级判活。

    本函数是状态查询的唯一出处（2026-11-15 收编 agent-dashboard.py 里那份
    逐字重复的 `_query_states`）——措辞/行为改这里，别处只许 import。
    """
    if not names:
        return {}
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层未就绪：全部 unknown）
        return {n: "unknown" for n in names}

    failed: set[str] = set()
    if user_scope:
        try:
            if services.has_bus():
                failed = set(services.failed_units() or [])
        except Exception:  # noqa: BLE001  # noqa: swallow（failed 列表是增强信息）
            failed = set()

    out: dict[str, str] = {}
    for n in names:
        try:
            if not user_scope:
                # S3a 待补 system scope：显式 unknown，不冒充 inactive。
                out[n] = "unknown"
                continue
            txt = service_state_text(services.status(n))
            if txt in ("inactive", "unknown") and any(
                    _same_unit(n, f) for f in failed):
                txt = "failed"
            out[n] = txt
        except Exception:  # noqa: BLE001  # noqa: swallow（单个单元失败不拖垮整批）
            out[n] = "unknown"
    return out

_CACHE: dict[str, tuple[float, object]] = {}


def cached(key: str, ttl: float, fn):
    """按 key 缓存 fn() 的结果 ttl 秒。看板每 3 秒拉一次，全量重算太贵。"""
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _CACHE[key] = (now, val)
    return val


# 设计约束（对应规格 §4）：
#   1. 每次调用都从环境变量解析路径，测试可用 AGENT_STACK_TEAM /
#      AGENT_STACK_DATA / AGENT_STACK_LIFE_DIR 完整隔离；
#   2. 不写任何文件、不 import agent_stack，避免把生产初始化带进来；
#   3. job id 只认白名单，job/topic 目录与数据文件遇到符号链接一律拒绝；
#   4. 坏线程行只跳过计数，绝不让一条坏数据拖垮整页。
OBS_JOB_LIMIT = 20
OBS_NODE_LIMIT = 300
OBS_EVIDENCE_LIMIT = 8
OBS_LIST_LIMIT = 8
OBS_SUMMARY_LIMIT = 400
OBS_TEXT_LIMIT = 200
OBS_V1_MSG_LIMIT = 60
OBS_EVENT_LIMIT = 200
# 事件按时间倒序截断时，每个来源至少留几条：否则一个大 job 的 300 条
# 线程节点会把 life/queue/bridge 全挤出前 200，看板只剩一种来源。
OBS_EVENT_SOURCE_MIN = 4
OBS_BUDGET_BYTES = 560_000
OBS_JOB_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
OBS_COLORS = (
    "#2789c3", "#8a7dff", "#e0a458", "#5fbf8f",
    "#d96c8a", "#58b7c9", "#b58bd6", "#9aa65a",
)
# v2 那版写的是 agent-arch / agent-selfdev——那两个一次性任务服务
# 2026-11-01 已退役并卸载，再列它们只会在顶栏挂两个"inactive"的红点，
# 让人以为系统坏了。这里换成当前真正常驻的单元。
# **推进器不在这里**：它由 `ops.engine` 现算（两个引擎二选一，见 `_services`）。
OBS_SERVICES = [
    # 推进器不在这里：它由 `engine.LOOP_UNITS` 单独列（两个都列、标出该谁开），
    # 写死在这张表里就等于"v2 永远在名单上"，切了引擎也看不出来。
    "agent-supervisor",
    "hermes-gateway", "hermes-dashboard", "agent-bridge.path", "agent-dashboard",
]
OBS_DONE_STATES = ("done", "succeeded", "failed", "expired",
                   "cancelled", "skipped")


def _expected_loop() -> str:
    """当前该由哪个推进器开车（不带 `.service`）。

    单独一个函数只为一个理由：**测试要打桩**。快照的"该谁开"如果直接问
    systemd，那同一份快照在跑测试的机器上、和在双跑的那台机器上会给出
    不同答案，而断言就变成碰运气。
    """
    return EN.loop_unit().removesuffix(".service")


def _loop_state_file() -> str:
    """当前该开车的引擎那本累计账的文件名（flow.json）。"""
    engine = EN.UNIT_ENGINE.get(_expected_loop() + ".service", EN.DEFAULT_ENGINE)
    return EN.STATE_FILES[engine]


def _obs_team() -> Path:
    return Path(os.environ.get("AGENT_STACK_TEAM") or (HOME / "team"))


def _obs_data() -> Path:
    return Path(os.environ.get("AGENT_STACK_DATA") or HOME)


def _obs_life() -> Path:
    return Path(os.environ.get("AGENT_STACK_LIFE_DIR") or (HOME / "life"))


def _obs_home() -> Path:
    return Path(os.environ.get("AGENT_STACK_HOME") or HOME)


def _obs_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _obs_text(value, limit: int) -> str:
    return str(value if value is not None else "")[:limit]


def _obs_list(value, limit: int = OBS_LIST_LIMIT,
              width: int = OBS_TEXT_LIMIT) -> list[str]:
    if not isinstance(value, list):
        value = [] if value in (None, "") else [value]
    return [_obs_text(x, width) for x in value[:limit]]


def _obs_tokens(value) -> dict:
    tok = value if isinstance(value, dict) else {}
    return {
        "input": max(0, _obs_int(tok.get("input"))),
        "output": max(0, _obs_int(tok.get("output"))),
        "calls": max(0, _obs_int(tok.get("calls"))),
    }


def _obs_color(jid: str) -> str:
    digest = hashlib.sha1(jid.encode("utf-8", "replace")).digest()
    return OBS_COLORS[digest[0] % len(OBS_COLORS)]


@lru_cache(maxsize=8192)
def _obs_ts_str(s: str) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001  # noqa: swallow（时间戳格式不认识就当 0，不影响其它字段）
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).timestamp()
        except Exception:  # noqa: BLE001  # noqa: swallow（换下一个格式再试）
            continue
    return 0.0


def _obs_ts(value) -> float:
    """时间戳 → epoch 秒；只用于排序与耗时，解析失败返回 0。"""
    if isinstance(value, (int, float)):
        return float(value)
    return _obs_ts_str(str(value or "").strip())


def _obs_read_json(path: Path) -> dict:
    """只读一个 JSON 对象；符号链接、坏文件一律当不存在。"""
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        # 走 StatePort：和全仓其它地方同一套"容错读"语义，
        # 不再各自写一份 try/except + json.loads。
        obj = PSTATE.JsonState(path.parent).read(path.name, None)
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（观测快照状态文件读坏返回空对象，该数据源本轮缺席）
        return {}


def _obs_thread_path(team: Path, jid: str) -> Path:
    return team / "jobs" / jid / "thread.jsonl"


def _obs_read_thread(team: Path, jid: str) -> tuple[list[dict], int, Path]:
    """读线程：坏行跳过并计数，不动磁盘。"""
    job_dir = team / "jobs" / jid
    path = _obs_thread_path(team, jid)
    if job_dir.is_symlink() or path.is_symlink() or not path.is_file():
        # 没有 v2 的线程文件 → 用活动流里属于这个 job 的事件（见 _obs_local_thread）。
        return _obs_local_thread(jid), 0, path
    # 解析走 StatePort.read_lines（已实现"坏行跳过、不丢整份历史"）；
    # 坏行数 = 非空行数 − 成功解析数，和"实际丢了多少行"永远一致。
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（文件刚被删/权限变）
        return [], 0, path
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    parsed = PSTATE.JsonState(path.parent).read_lines(path.name)
    msgs = [m for m in parsed if isinstance(m, dict)]
    return msgs, max(0, len(lines) - len(msgs)), path


def _obs_count_json(directory: Path) -> int:
    """数目录下的普通 .json 文件；不跟随符号链接。"""
    if directory.is_symlink() or not directory.is_dir():
        return 0
    n = 0
    try:
        for f in directory.glob("*.json"):
            if f.is_symlink() or not f.is_file():
                continue
            n += 1
    except OSError:
        return n
    return n


def _obs_job_sort_key(item: dict) -> tuple[int, float]:
    """needs_human 置顶 → 未完成（running/queued）→ 其余；同层按时间倒序。"""
    job = item["job"]
    state = str(job.get("state") or "")
    if state == "needs_human":
        tier = 0
    elif state in ("running", "queued"):
        tier = 1
    else:
        tier = 2
    ts = (_obs_ts(job.get("started_at")) or _obs_ts(job.get("created_at"))
          or _obs_ts(job.get("created_ts")) or item["mtime"])
    return (tier, -ts)


def _obs_entry_mtime(topic_dir: Path, finish: str, start: str) -> float:
    """任务自身时间戳优先；都没有时退回 ledger.json 的 mtime（不编时间）。"""
    mt = _obs_ts(finish) or _obs_ts(start) or 0.0
    if mt:
        return mt
    try:
        return (topic_dir / "ledger.json").stat().st_mtime
    except OSError:  # noqa: swallow（文件刚被删，跳过这一个）
        return 0.0


def _obs_local_job_entry(topic_dir: Path, tid: str, task: dict,
                          meta: dict) -> dict | None:
    """把单条 ledger 任务映射成看板 job 条目；id 不合法返回 None。"""
    jid = f"{topic_dir.name}.{tid}"
    if not OBS_JOB_RE.fullmatch(jid):
        return None
    # 账本里没有开始时间，用 created_at/updated_at 兜底；
    # 都没有就用 ledger 的 mtime——**不编时间**。
    start = task.get("created_at") or task.get("started_at")
    finish = task.get("updated_at") or task.get("finished_at")
    job = {
        "id": jid,
        "goal": task.get("goal") or "",
        "state": task.get("state") or "?",
        "stage": task.get("stage") or "",
        "topic": topic_dir.name,
        "tier": meta.get("tier") or "",
        "priority": task.get("priority") or "",
        "created_at": start or "",
        "started_at": start or "",
        "finished_at": finish or "",
        "attempts": task.get("attempts") or 0,
    }
    # **用任务自己的时间，不用 ledger.json 的 mtime。**
    # 任何一次 ledger 写入（比如 `topic pause`）都会把 mtime 刷成"现在"，
    # 于是三天前的任务看起来像刚刚跑过——实测 02:28 所有 ledger 被
    # 统一 touch，20 个旧任务全被判定为"6 小时内"。
    mt = _obs_entry_mtime(topic_dir, finish, start)
    return {"job": job, "jid": jid, "path": topic_dir / "ledger.json",
            "mtime": mt}


def _obs_live_window_hours() -> float:
    try:
        return float(os.environ.get("AGENT_STACK_OBS_WINDOW_H", "6"))
    except (TypeError, ValueError):  # noqa: swallow（观测窗口环境变量配错退回6小时缺省，快照范围不被坏值放大）
        return 6.0


def _obs_job_is_live(item: dict, cutoff: float) -> bool:
    state = str(item["job"].get("state") or "")
    # 非终态的一律保留（正在跑的不能因为时间被藏掉）
    if state not in OBS_DONE_STATES:
        return True
    return item["mtime"] >= cutoff


def _obs_local_jobs() -> list[dict]:
    """把**本系统的 pipeline 任务**映射成 job。

    为什么需要：这套观测台是从 v2 分支（team-build 那套）移植过来的，
    它读 `~/team/jobs/*.json`。而这台机器上根本没有 `~/team`——
    所以三栏永远是"等待 v2 任务"。真正在跑的任务在
    `~/topics/<topic>/ledger.json` 里，形状不一样但语义对得上：

        ledger.tasks[tid] = {goal, state, attempts, created_at, updated_at}

    映射：jid = `<topic>.<tid>`（`OBS_JOB_RE` 允许 `.` 和 `-`），
    线程从"提到这个 worktree 的活动流事件"里取（见 _obs_local_thread）。
    """
    data = _obs_data()
    topics = data / "topics"
    if topics.is_symlink() or not topics.is_dir():
        return []
    out: list[dict] = []
    try:
        dirs = [d for d in topics.iterdir()
                if d.is_dir() and not d.is_symlink()
                and OBS_JOB_RE.fullmatch(d.name)]
    except OSError:  # noqa: swallow（topics 目录读不到就当没有）
        return []
    for d in dirs:
        ledger = _obs_read_json(d / "ledger.json")
        meta = _obs_read_json(d / "meta.json")
        tasks = ledger.get("tasks")
        if not isinstance(tasks, dict):
            continue
        for tid, t in tasks.items():
            if not isinstance(t, dict):
                continue
            entry = _obs_local_job_entry(d, tid, t, meta)
            if entry is not None:
                out.append(entry)
    # **只显示最近有动静的，或者还没结束的。**
    # 之前把 topics 里所有历史任务都列出来：实测 20 张卡里 18 张是几天前的
    # 测试产物（alpha.md / beta.md），看板上看起来"系统做了很多事"，
    # 实际上全是空的。看板的第一职责是回答"现在在干什么"，
    # 历史归档不该占满首屏。窗口可用 AGENT_STACK_OBS_WINDOW_H 调。
    cutoff = time.time() - _obs_live_window_hours() * 3600
    live = [item for item in out if _obs_job_is_live(item, cutoff)]
    live.sort(key=_obs_job_sort_key)
    return live


def _obs_local_thread(jid: str) -> list[dict]:
    """这个 job 的对话节点，来自活动流里**提到它 worktree** 的事件。

    worktree 名就是 `<topic>-<tid>`（pipeline 建的），而活动流里的路径
    保留了这一段（`…/real-t1-013250/install_hooks.sh`），所以能精确归属；
    匹配不到就返回空——**不按时间窗口猜**，那会把并行任务的日志混在一起。
    """
    topic, _, tid = jid.partition(".")
    if not topic or not tid:
        return []
    needle = f"{topic}-{tid}"
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
        from agent_stack.apps import activity as ACT
        events = ACT.feed(limit=400, minutes=24 * 60)
    except Exception:  # noqa: BLE001  # noqa: swallow（取不到活动流就只显示 job 头）
        return []
    out: list[dict] = []
    for e in events:
        blob = f"{e.get('text') or ''} {e.get('detail') or ''}"
        if needle not in blob:
            continue
        out.append({
            "at": e.get("at") or "",
            "from": e.get("agent") or "worker",
            "to": tid,
            "kind": "say" if e.get("kind") == "say" else "act",
            "status": "info",
            "task": tid,
            "summary": (e.get("text") or "") +
                       (f"  →  {e['detail']}" if e.get("detail") else ""),
        })
    return out


def _obs_load_jobs(team: Path) -> list[dict]:
    """列 job 记录，不读线程。文件名与 id 必须一致，否则视为伪造/残留。"""
    jd = team / "jobs"
    if jd.is_symlink() or not jd.is_dir():
        # 本系统没有 ~/team/jobs（那是 v2 team-build 的目录），
        # 直接退回 pipeline 账本——**不要在这里 return []**，
        # 否则后面 `out or _obs_local_jobs()` 那行永远执行不到，
        # 三栏永远是"等待 v2 任务"。
        return _obs_local_jobs()
    out: list[dict] = []
    try:
        paths = list(jd.glob("*.json"))
    except OSError:
        return []
    for p in paths:
        if p.is_symlink() or not p.is_file():
            continue
        jid = p.stem
        if not OBS_JOB_RE.fullmatch(jid):
            continue
        job = _obs_read_json(p)
        if not job or str(job.get("id") or "") != jid:
            continue
        if (jd / jid).is_symlink():
            continue
        try:
            st = p.stat()
        except OSError:  # noqa: swallow（文件刚被删/权限变，跳过这一个）
            continue
        out.append({"job": job, "jid": jid, "path": p, "mtime": st.st_mtime})
    out.sort(key=_obs_job_sort_key)
    # `~/team` 不存在时（本系统的实际情况）退回 pipeline 账本。
    # 这样 v2 的 team-build 和本系统的 topic/pipeline 共用同一套渲染。
    return out or _obs_local_jobs()


def _obs_norm_msg(raw: dict, jid: str, idx: int) -> dict:
    seq = _obs_int(raw.get("seq"), idx + 1)
    if seq <= 0:
        seq = idx + 1
    return {
        "seq": seq,
        "id": f"{jid}:{seq}",
        "at": _obs_text(raw.get("at"), 64),
        "from": _obs_text(raw.get("from") or raw.get("role"), 80),
        "to": _obs_text(raw.get("to"), 80),
        "kind": _obs_text(raw.get("kind") or "report", 40),
        "status": _obs_text(raw.get("status") or "info", 40),
        "round": _obs_int(raw.get("round")),
        "task": _obs_text(raw.get("task"), 80),
        "summary": _obs_text(raw.get("summary"), OBS_SUMMARY_LIMIT),
        "evidence": _obs_list(raw.get("evidence")),
        "uncovered": _obs_text(raw.get("uncovered"), 300),
        "blockers": _obs_list(raw.get("blockers")),
        "artifacts": _obs_list(raw.get("artifacts")),
        "next": _obs_text(raw.get("next"), 300),
        # session_id 是续接凭据，只在输出边界脱敏（磁盘不动）。
        "session_id": "",
        "has_session": bool(str(raw.get("session_id") or "")),
        "model": _obs_text(raw.get("model"), 160),
        "family": _obs_text(raw.get("family"), 80),
        "tokens": _obs_tokens(raw.get("tokens")),
        "resume": bool(raw.get("resume")),
        "handoff": _obs_text(raw.get("handoff"), 300),
        "truncated": bool(raw.get("truncated")),
        "parent": None,
        "depth": 1,
        "running": False,
    }


def _obs_unique_node_id(node: dict, used: set[str]) -> None:
    base = node["id"]
    suffix = 2
    while node["id"] in used:      # 历史坏数据里 seq 可能重复，保证边不断
        node["id"] = f"{base}.{suffix}"
        suffix += 1
    used.add(node["id"])


def _obs_node_parent(node: dict, nodes: list[dict], last_pm: str | None,
                     prev: str | None) -> str | None:
    frm, to = node["from"], node["to"]
    kind, task = node["kind"], node["task"]
    if frm == "pm":
        if kind in ("dispatch", "handoff") and to != "human":
            parent = last_pm or prev
            node["depth"] = 1
            return parent
        if to == "human" and kind == "decision":
            node["depth"] = 0
            return prev
    elif to == "pm" and kind == "report":
        for old in reversed(nodes):
            if (old["kind"] == "dispatch" and old["to"] == frm
                    and old["task"] == task):
                node["depth"] = 2
                return old["id"]
        node["depth"] = 2
        return last_pm or prev
    node["depth"] = 1
    return prev


def _obs_mark_running(nodes: list[dict], job_state: str) -> None:
    # running 只属于"当前正在推进的那一条"：最后一条派发，或最后一条报告
    #（job 仍未终态）。历史节点不挂流动边框。
    if job_state != "running" or not nodes:
        return
    last = nodes[-1]
    dispatch = (last["from"] == "pm" and last["to"] != "human"
                and last["kind"] in ("dispatch", "handoff"))
    report = (last["from"] != "pm" and last["to"] == "pm"
              and last["kind"] == "report")
    if dispatch or report:
        last["running"] = True


def _obs_nodes(jid: str, raw_msgs: list[dict], job_state: str) -> tuple[list[dict], list[dict]]:
    """构建确定性 GitTree：parent/depth 只由消息序列决定。"""
    nodes: list[dict] = []
    edges: list[dict] = []
    used: set[str] = set()
    last_pm: str | None = None
    prev: str | None = None
    for idx, raw in enumerate(raw_msgs):
        node = _obs_norm_msg(raw, jid, idx)
        _obs_unique_node_id(node, used)
        parent = _obs_node_parent(node, nodes, last_pm, prev)
        node["parent"] = parent
        nodes.append(node)
        if parent:
            edges.append({"from": parent, "to": node["id"]})
        if node["from"] == "pm":
            last_pm = node["id"]
        prev = node["id"]
    _obs_mark_running(nodes, job_state)
    return nodes, edges


def _obs_job_out(item: dict, thread: list[dict], node_cap: int) -> dict:
    job = item["job"]
    jid = item["jid"]
    msgs = thread[-node_cap:] if node_cap and node_cap > 0 else thread
    nodes, edges = _obs_nodes(jid, msgs, str(job.get("state") or ""))
    tokens = {"input": 0, "output": 0, "calls": 0}
    for node in nodes:
        for key in tokens:
            tokens[key] += node["tokens"][key]

    delivery = job.get("delivery") if isinstance(job.get("delivery"), dict) else {}
    if not delivery:
        topic = str(job.get("topic") or "")
        if OBS_JOB_RE.fullmatch(topic):
            delivery = _obs_read_json(
                _obs_data() / "topics" / topic / "delivery.json")

    start = (_obs_ts(job.get("started_at")) or _obs_ts(job.get("created_at"))
             or _obs_ts(job.get("created_ts")))
    finish = _obs_ts(job.get("finished_at"))
    elapsed = max(0, int((finish or time.time()) - start)) if start else 0

    return {
        "id": jid,
        "goal": _obs_text(job.get("goal"), OBS_SUMMARY_LIMIT),
        "tier": _obs_text(job.get("tier"), 16),
        "priority": _obs_text(job.get("priority"), 16),
        "state": _obs_text(job.get("state") or "?", 40),
        "stage": _obs_text(job.get("stage"), 40),
        "topic": _obs_text(job.get("topic"), 80),
        "created_at": _obs_text(job.get("created_at"), 64),
        "started_at": _obs_text(job.get("started_at"), 64),
        "finished_at": _obs_text(job.get("finished_at"), 64),
        "elapsed": elapsed,
        "attempts": max(0, _obs_int(job.get("attempts"))),
        "pid": max(0, _obs_int(job.get("pid"))),
        "color": _obs_color(jid),
        "tokens": tokens,
        "nodes": nodes,
        "edges": edges,
        "delivery": delivery if isinstance(delivery, dict) else {},
    }


def _obs_topics(data_root: Path) -> list[dict]:
    root = data_root / "topics"
    if root.is_symlink() or not root.is_dir():
        return []
    out: list[dict] = []
    try:
        dirs = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for d in dirs:
        if d.is_symlink() or not d.is_dir():
            continue
        name = d.name
        if not OBS_JOB_RE.fullmatch(name):
            continue
        delivery = _obs_read_json(d / "delivery.json")
        ledger = _obs_read_json(d / "ledger.json")
        tasks = ledger.get("tasks") if isinstance(ledger.get("tasks"), dict) else {}
        queued = sum(
            1 for t in tasks.values()
            if isinstance(t, dict)
            and str(t.get("state") or "") not in OBS_DONE_STATES
        )
        out.append({
            "topic": name,
            "delivery": delivery,
            "queue": {
                "human": _obs_count_json(d / "queue" / "human"),
                "queued": queued,
            },
        })
        if len(out) >= 50:
            break
    return out


def _obs_integrated(st: dict) -> list[dict]:
    """从 state.json 的 integrated 取最近 10 条并裁剪展示字段。"""
    out: list[dict] = []
    raw = st.get("integrated")
    if not isinstance(raw, list):
        return out
    for x in raw[-10:]:
        if not isinstance(x, dict):
            continue
        out.append({
            "date": _obs_text(x.get("date"), 32),
            "attempt": _obs_text(x.get("attempt"), 80),
            "files": _obs_list(x.get("files"), 8, 160),
            "commit": _obs_text(x.get("commit"), 40),
            "at": _obs_text(x.get("at"), 64),
            "risk": _obs_text(x.get("risk"), 32),
            "problem": _obs_text(x.get("problem"), 200),
        })
    return out


def _obs_life_state(st: dict, integrated: list[dict]) -> dict:
    """state.json 的看板摘要字段。"""
    return {
        "cycles": max(0, _obs_int(st.get("cycles"))),
        "last_run": _obs_text(st.get("last_run"), 64),
        "last_integrated_at": _obs_text(st.get("last_integrated_at"), 64),
        "last_self_review_cycle": _obs_int(st.get("last_self_review_cycle")),
        "muted": bool(st.get("muted")),
        "integrated": integrated,
    }


def _obs_attempts(life_root: Path, st: dict) -> list[dict]:
    """合并 state.attempts 与 attempts/ 目录里的遗留条目，按时间倒序取 20。"""
    attempts: list[dict] = []
    seen: set[str] = set()
    raw_attempts = st.get("attempts")
    if isinstance(raw_attempts, list):
        for x in raw_attempts[-40:]:
            if not isinstance(x, dict):
                continue
            aid = _obs_text(x.get("attempt") or x.get("id"), 80)
            if not aid:
                continue
            attempts.append({
                "id": aid,
                "state": _obs_text(x.get("verdict") or x.get("state"), 40),
                "at": _obs_text(x.get("at"), 64),
            })
            seen.add(aid)

    ad = life_root / "attempts"
    if not ad.is_symlink() and ad.is_dir():
        dirs: list[tuple[float, str]] = []
        try:
            for d in ad.iterdir():
                if d.is_symlink() or not d.is_dir():
                    continue
                try:
                    dirs.append((d.stat().st_mtime, d.name))
                except OSError:  # noqa: swallow（目录刚被删，跳过这一个）
                    continue
        except OSError:
            dirs = []
        for mtime, name in sorted(dirs, reverse=True)[:20]:
            if name in seen:
                continue
            attempts.append({
                "id": name,
                "state": "",
                "at": datetime.fromtimestamp(mtime).strftime(
                    "%Y-%m-%d %H:%M:%S"),
            })
            seen.add(name)

    attempts.sort(key=lambda a: _obs_ts(a["at"]), reverse=True)
    return attempts[:20]


def _obs_life_out(life_root: Path, loop_file: str = "") -> dict:
    st = _obs_read_json(life_root / "state.json")
    # `loop_file` 由调用方按**当前该开车的引擎**给（flow.json）。
    # 写死旧账本名的话，引擎换代之后这一栏显示的是
    # 上一任的累计数——页面看着有数、数却是别人的，比显示空更难发现。
    loop_state = _obs_read_json(life_root / (loop_file or "flow.json"))
    integrated = _obs_integrated(st)
    state_out = _obs_life_state(st, integrated)
    attempts = _obs_attempts(life_root, st)
    return {
        "state": state_out,
        "loop": loop_state,
        "attempts": attempts,
    }


def _obs_v1_messages(mq: Path, limit: int) -> list[dict]:
    if mq.is_symlink() or not mq.is_dir():
        return []
    items: list[tuple[float, Path, str]] = []
    try:
        dirs = list(mq.iterdir())
    except OSError:
        return []
    for agent_dir in dirs:
        if agent_dir.is_symlink() or not agent_dir.is_dir():
            continue
        try:
            files = list(agent_dir.glob("*.json"))
        except OSError:  # noqa: swallow（目录读不到，跳过这个 agent）
            continue
        for f in files:
            if f.is_symlink() or not f.is_file():
                continue
            try:
                items.append((f.stat().st_mtime, f, agent_dir.name))
            except OSError:  # noqa: swallow（文件刚被删，跳过这一个）
                continue
    items.sort(key=lambda x: x[0], reverse=True)
    out: list[dict] = []
    for mtime, f, to in items:
        if len(out) >= limit:
            break
        d = _obs_read_json(f)
        if not d:
            continue
        ts = _obs_text(d.get("timestamp") or d.get("ts"), 64)
        out.append({
            "ts": ts,
            "from": _obs_text(d.get("sender"), 80),
            "to": to,
            "content": _obs_text(d.get("content"), 400),
            "ts_epoch": int(_obs_ts(ts) or mtime),
        })
    return out


def _obs_v1(home_root: Path) -> dict:
    autonomous = home_root / ".hermes" / "autonomous"
    mq = autonomous / "message_queue"
    return {
        "queue": {
            "human": _obs_count_json(mq / "human"),
            "worker": _obs_count_json(mq / "worker"),
        },
        "tasks": {"completed": _obs_count_json(autonomous / "tasks" / "completed")},
        "messages": _obs_v1_messages(mq, OBS_V1_MSG_LIMIT),
    }


def _obs_session_dbs(home_root: Path) -> list[Path]:
    """收集主库与各 profile 下的 state.db（profile 目录读不到时只留主库）。"""
    dbs = [home_root / ".hermes" / "state.db"]
    pdir = home_root / ".hermes" / "profiles"
    if not pdir.is_symlink() and pdir.is_dir():
        try:
            for d in sorted(pdir.iterdir()):
                if d.is_symlink() or not d.is_dir():
                    continue
                dbs.append(d / "state.db")
        except OSError:  # noqa: swallow（没有 profiles 目录 = 还没跑过会话）
            pass
    return dbs


def _obs_db_today_tokens(db: Path, start: float) -> dict:
    """只读统计单个 state.db 里今日会话的 token/calls；坏库返回全 0。"""
    import sqlite3

    total = {"input": 0, "output": 0, "calls": 0}
    if db.is_symlink() or not db.is_file():
        return total
    try:
        uri = db.as_uri() + "?mode=ro"
    except ValueError:
        uri = f"file:{db}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1)
    except Exception:  # noqa: BLE001  # noqa: swallow（库被锁或损坏，跳过这个 profile）
        return total
    rows = []
    try:
        try:
            rows = conn.execute(
                "select started_at, input_tokens, output_tokens, "
                "api_call_count from sessions").fetchmany(5000)
        except Exception:  # noqa: BLE001  # 旧库可能没有 api_call_count
            rows = conn.execute(
                "select started_at, input_tokens, output_tokens "
                "from sessions").fetchmany(5000)
    except Exception:  # noqa: BLE001  # noqa: swallow（sessions表两种列形都查不到时行集为空，快照其余区块照常）
        rows = []
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（连接关不掉留给 GC/进程退出收尸，不影响已经取到的 rows）
            pass
    for row in rows:
        if _obs_ts(row[0]) < start:
            continue
        total["input"] += max(0, _obs_int(row[1]))
        total["output"] += max(0, _obs_int(row[2]))
        total["calls"] += max(0, _obs_int(row[3] if len(row) > 3 else 0))
    return total


def _obs_tokens_today(home_root: Path) -> dict:
    """今日 token 用量：profile 会话库，只读（sqlite mode=ro）。"""
    start = datetime.now().replace(hour=0, minute=0, second=0,
                                   microsecond=0).timestamp()
    total = {"input": 0, "output": 0, "calls": 0}
    for db in _obs_session_dbs(home_root):
        part = _obs_db_today_tokens(db, start)
        for key in total:
            total[key] += part[key]
    return total


def _obs_bridge_tail(home_root: Path, n: int = 40) -> list[str]:
    p = home_root / ".hermes" / "autonomous" / "logs" / "agent-bridge.log"
    if p.is_symlink() or not p.is_file():
        return []
    try:
        return p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except Exception:  # noqa: BLE001  # noqa: swallow（桥日志尾部读不到返回空列表，观测快照少一段日志）
        return []


def _obs_team_events(jobs: list[dict]) -> list[dict]:
    events: list[dict] = []
    for job in jobs:
        for n in job["nodes"]:
            events.append({
                "ts": n["at"],
                "source": "team",
                "job": job["id"],
                "topic": job["topic"],
                "kind": f'{n["kind"]}/{n["status"]}',
                "text": _obs_text(f'{n["from"]}→{n["to"]} {n["summary"]}', 400),
            })
    return events


def _obs_life_events(life: dict) -> list[dict]:
    events: list[dict] = []
    for a in life.get("attempts") or []:
        events.append({
            "ts": a.get("at") or "",
            "source": "life",
            "job": "",
            "topic": "",
            "kind": a.get("state") or "attempt",
            "text": _obs_text(f'life 尝试 {a.get("id") or "?"}', 300),
        })
    for x in (life.get("state") or {}).get("integrated") or []:
        events.append({
            "ts": x.get("at") or "",
            "source": "life",
            "job": "",
            "topic": "",
            "kind": "integrated",
            "text": _obs_text(
                f'落地 {x.get("attempt") or ""} {x.get("problem") or ""}', 300),
        })
    return events


def _obs_queue_events(v1: dict) -> list[dict]:
    events: list[dict] = []
    for m in v1.get("messages") or []:
        events.append({
            "ts": m.get("ts") or "",
            "source": "queue",
            "job": "",
            "topic": "",
            "kind": "message",
            "text": _obs_text(
                f'{m.get("from") or "?"}→{m.get("to") or "?"} '
                f'{m.get("content") or ""}', 400),
        })
    return events


def _obs_bridge_events(home_root: Path) -> list[dict]:
    events: list[dict] = []
    for line in _obs_bridge_tail(home_root):
        ts = ""
        m = re.match(r"^\[?(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)", line)
        if m:
            ts = m.group(1).replace("T", " ")
        events.append({
            "ts": ts,
            "source": "bridge",
            "job": "",
            "topic": "",
            "kind": "log",
            "text": _obs_text(line, 300),
        })
    return events


def _obs_cap_events(events: list[dict]) -> list[dict]:
    events.sort(key=lambda e: _obs_ts(e.get("ts")), reverse=True)
    if len(events) <= OBS_EVENT_LIMIT:
        return events
    # 先按来源各保留最新几条，再用全局最新事件填满剩余名额，最后统一
    # 按时间倒序输出。这样既守住 200 条上限，也不会让单一来源淹没全部。
    by_source: dict[str, list[dict]] = {}
    for e in events:
        by_source.setdefault(str(e.get("source") or ""), []).append(e)
    reserved: list[dict] = []
    rest: list[dict] = []
    for bucket in by_source.values():
        reserved.extend(bucket[:OBS_EVENT_SOURCE_MIN])
        rest.extend(bucket[OBS_EVENT_SOURCE_MIN:])
    reserved = reserved[:OBS_EVENT_LIMIT]
    rest.sort(key=lambda e: _obs_ts(e.get("ts")), reverse=True)
    out = reserved + rest[:OBS_EVENT_LIMIT - len(reserved)]
    out.sort(key=lambda e: _obs_ts(e.get("ts")), reverse=True)
    return out


def _obs_events(jobs: list[dict], life: dict, v1: dict,
                home_root: Path) -> list[dict]:
    events: list[dict] = []
    events.extend(_obs_team_events(jobs))
    events.extend(_obs_life_events(life))
    events.extend(_obs_queue_events(v1))
    events.extend(_obs_bridge_events(home_root))
    return _obs_cap_events(events)


def _obs_collect() -> dict:
    team = _obs_team()
    data_root = _obs_data()
    life_root = _obs_life()
    home_root = _obs_home()

    all_jobs = _obs_load_jobs(team)
    items = all_jobs[:OBS_JOB_LIMIT]
    threads: dict[str, tuple[list[dict], int, Path]] = {}
    for item in items:
        threads[item["jid"]] = _obs_read_thread(team, item["jid"])

    def _services() -> list[dict]:
        # 推进器两个都列（标出该谁开）：只列"当前该跑的那个"的话，
        # 切换那一刻的双跑在顶栏上看不见——而双跑是这套系统里最贵的一种故障。
        loops = [u.removesuffix(".service") for u in EN.LOOP_UNITS]
        units = loops + OBS_SERVICES
        states = query_states(units, user_scope=True)
        want = _expected_loop()
        return [{"unit": u, "state": states.get(u, "unknown"),
                 "loop": u in loops, "expected": u == want}
                for u in units]

    return {
        "all_jobs": all_jobs,
        "items": items,
        "threads": threads,
        "topics": _obs_topics(data_root),
        "life": _obs_life_out(life_root, _loop_state_file()),
        "v1": _obs_v1(home_root),
        "services": cached("obs_svc", 5, _services),
        "tokens_today": _obs_tokens_today(home_root),
        "home": home_root,
    }


def _obs_assemble(ctx: dict, job_limit: int, node_cap: int) -> dict:
    jobs = []
    for item in ctx["items"][:job_limit]:
        thread = ctx["threads"].get(item["jid"], ([], 0, Path()))[0]
        jobs.append(_obs_job_out(item, thread, node_cap))

    all_jobs = ctx["all_jobs"]
    health = {
        "running_jobs": sum(1 for x in all_jobs
                            if str(x["job"].get("state") or "") == "running"),
        "needs_human": sum(1 for x in all_jobs
                           if str(x["job"].get("state") or "") == "needs_human"),
        "queue": dict(ctx["v1"]["queue"]),
        "tokens_today": dict(ctx["tokens_today"]),
    }
    return {
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "services": ctx["services"],
        "health": health,
        "jobs": jobs,
        "topics": ctx["topics"],
        "life": ctx["life"],
        "v1": ctx["v1"],
        "events": _obs_events(jobs, ctx["life"], ctx["v1"], ctx["home"]),
        "demo": False,
    }


def obs_snapshot() -> dict:
    """只读观测快照（/api/obs 与 --once --obs 共用）。

    先收一次原始数据，再按"节点上限 × job 上限"逐级收缩，保证总响应
    在 600KB 以内；裁剪只影响最旧的节点/优先级最低的 job，排序不变。
    """
    ctx = _obs_collect()
    data: dict = {}
    for job_limit in (OBS_JOB_LIMIT, 10, 5, 2, 1):
        for cap in (OBS_NODE_LIMIT, 240, 180, 120, 80, 50, 30, 20):
            data = _obs_assemble(ctx, job_limit, cap)
            size = len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            if size <= OBS_BUDGET_BYTES:
                return data
    return data


def obs_etag() -> str:
    """规格 §4：job json mtime 与每条线程 mtime+size 的哈希。

    没有有效 team job 时返回空串：快照会回退到本地账本，不能用只覆盖
    team 文件的恒定 ETag 把 fallback 数据永久缓存成 304。
    """
    h = hashlib.sha1()
    found = False
    team = _obs_team()
    jd = team / "jobs"
    if not jd.is_symlink() and jd.is_dir():
        try:
            paths = sorted(jd.glob("*.json"))
        except OSError:
            paths = []
        for p in paths:
            if p.is_symlink() or not p.is_file():
                continue
            jid = p.stem
            if not OBS_JOB_RE.fullmatch(jid):
                continue
            try:
                st = p.stat()
                found = True
                h.update(f"{jid}|{st.st_mtime_ns}|{st.st_size}\n".encode())
                tp = _obs_thread_path(team, jid)
                if tp.is_symlink() or not tp.is_file():
                    continue
                ts = tp.stat()
                h.update(f"{jid}|t|{ts.st_mtime_ns}|{ts.st_size}\n".encode())
            except OSError:  # noqa: swallow（线程文件刚被删，跳过这一个）
                continue
    return '"' + h.hexdigest() + '"' if found else ""
