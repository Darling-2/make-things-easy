#!/usr/bin/env python3
"""topic.py — Topic 隔离 / 任务账本 / 事件日志

为什么要有 Topic
----------------
规格 §2.6 要求三级隔离：系统级共享能力 / 项目级独立状态 / 任务级临时上下文。
在这之前系统只有一个仓库、一套 allowed_paths，"项目"等于"这个仓库"——
多项目并存时成果会互相污染。

目录布局（每个 topic 一份完整上下文）
------------------------------------
    ~/topics/<name>/
    ├── meta.json          元数据（创建时间 / 暂停状态）
    ├── ledger.json        任务账本（唯一事实来源）
    ├── events.jsonl       事件日志（只追加，可重放出账本）
    ├── queue/<role>/      该 topic 的投递队列（按角色命名空间）
    └── workspace/         hermes 会话的 cwd，也是唯一可写目录

`_idle` 是特殊 topic：它的 workspace 里放**软链接**指向 ~/life 与 ~/agent-stack，
不搬迁任何东西。这样"空闲优化"跑的还是原来那套目录，但走的是同一条 topic 通道。

为什么用 JSON + flock 而不是 SQLite
----------------------------------
早期设计 §11 已否决（触发条件是"消息量 >500/天 或 真实重复执行事故 或 多机"）。
当前规模是几十条/天。JSON + flock 的原子性足够：所有写操作都在 flock 内完成
"读-改-写"，且用 tmp + replace 落盘。

账本的三条入账校验
------------------
1. **必须有 verify_commands**：没有可执行验证的任务不许入账（否则又会退化成
   "模型觉得完成"）。
2. **拒绝空验证**：`true` / `:` / `echo ok` / `exit 0` 这类永远成功的命令不算验证。
3. **依赖无环**：DFS 检测，环状依赖会让任务永远等不到执行。

用法
----
    topic.py new <name> [--role worker]
    topic.py list
    topic.py status <name>
    topic.py pause|resume <name>
    topic.py enqueue <name> --role worker --goal "目标" \
             --verify "grep -q X f" [--verify "..."] [--depends t-xxx] [--priority P2]
    topic.py rebuild <name> [--compare]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # 宿主 git 硬化入口
from agent_stack.ports import filelock as FILELOCK  # 唯一文件锁实现（跨平台）
from agent_stack.runtime.sandbox import wrap_overlay_session  # noqa: E402  默认拒绝最小可见沙箱

from agent_stack.runtime.paths import home as _paths_home
from agent_stack.flow.engine_router import QUAD_ENGINE  # noqa: E402  单一引擎事实源

HOME = _paths_home()
ROOT = HOME / "topics"
IDLE = "_idle"
LEGACY_QUEUE = HOME / ".hermes" / "autonomous" / "message_queue"

# 永远成功的命令不算验证——它们证明不了任何东西
TRIVIAL = {"", "true", "false", ":", "exit 0", "exit", "echo ok", "echo", "/bin/true"}
VALID_STATES = {"pending", "claimed", "running", "verifying", "succeeded",
                "failed_retryable", "failed_terminal", "paused", "cancelled",
                # stalled：连续多轮零产出。和 failed_retryable 的区别是
                # **重试也不会变好**——同样的目标、同样的模型、同样的预算，
                # 再跑一遍只会得到同样的空结果。它不该进重规划队列，
                # 而该等人来看一眼（或换策略/换模型/缩范围）。
                "stalled"}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def topic_dir(name: str) -> Path:
    return ROOT / str(name)


def _lock_path(d: Path) -> Path:
    return d / ".lock"


class Locked:
    """flock 上下文：所有"读-改-写"必须在锁内完成。"""

    def __init__(self, d: Path):
        self.d = d
        self.fh = None

    def __enter__(self):
        self.d.mkdir(parents=True, exist_ok=True)
        self.fh = open(_lock_path(self.d), "a+")
        FILELOCK.lock(self.fh, exclusive=True)
        return self

    def __exit__(self, *exc):
        try:
            FILELOCK.unlock(self.fh)
        finally:
            self.fh.close()
        return False


def _write_json(p: Path, d: dict) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _read_json(p: Path, default: dict) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


# ── 建 / 列 / 状态 ────────────────────────────────────────────
def _wake(reason: str) -> None:
    """喊一声"有活"。**任何失败都不抛**——建项目不该因为叫不醒推进器而失败。"""
    try:
        import sys as _s
        _s.path.insert(0, str(Path(__file__).resolve().parent))
        import wake as W
        W.wake(reason)
    except Exception as exc:  # noqa: BLE001
        # 项目已经建好，只是没人被叫醒——不喊出来的话它要等到下一个 tick
        # 才会被看到，操作者会以为"建了项目却没动静"。
        print(f"! 叫不醒推进器（topic 已建好，等下一个 tick 才会被看到）："
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def new(name: str, role: str = "worker", goal: str = "") -> tuple[int, str]:
    d = topic_dir(name)
    if (d / "meta.json").exists():
        return 1, f"topic {name} 已存在"
    for sub in ("queue", "workspace"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    (d / "queue" / role).mkdir(parents=True, exist_ok=True)
    _write_json(d / "meta.json", {
        "name": name, "created_at": now(), "paused": False,
        "default_role": role, "version": 1,
        # goal 是「这个项目要干什么」的一句话声明。
        #
        # 必须在建的时候就能写：idle.active_projects() 用 goal 非空
        # （或有 succeeded 任务）来判断「这个项目值不值得复盘」。
        # 原来 new() 不收 goal，而 goal 只有 pipeline.run() 才会写
        # （pipeline.py:1101）——于是**新建的 topic 在跑过一次流水线之前
        # 永远不会被自主复盘**，用户也没法手动声明目标。
        "goal": str(goal or "").strip()[:400],
        # 闲时分支开关：false = 探索者绝不碰这个 topic 的目录
        "idle_optimize": False,
    })
    _write_json(d / "ledger.json", {"version": 1, "topic": name, "tasks": {}})
    (d / "events.jsonl").touch()
    # 叫醒可能正在长睡的推进器：新项目就是"有新活"，它不该等睡满才知道。
    _wake(f"新项目 {name}")

    if name == IDLE:
        # 软链接，不搬迁。这样"空闲优化"仍然操作原来的 ~/life 与 ~/agent-stack。
        ws = d / "workspace"
        for src, alias in ((HOME / "life", "life"),
                           (Path(__file__).resolve().parent.parent, "agent-stack")):
            link = ws / alias
            if not link.exists() and src.exists():
                link.symlink_to(src)
    return 0, f"已创建 topic {name}（{d}）"


def set_goal(name: str, goal: str) -> tuple[int, str]:
    """改 topic 的目标声明。空字符串 = 清空。"""
    d = topic_dir(name)
    mf = d / "meta.json"
    if not mf.exists():
        return 1, f"没有 topic {name}"
    with Locked(d):
        meta = _read_json(mf, {})
        meta["goal"] = str(goal or "").strip()[:400]
        meta["goal_at"] = now()
        _write_json(mf, meta)
        append_event(d, {"event": "topic.goal", "goal": meta["goal"]})
    return 0, (f"{name} 的目标已更新：{meta['goal'][:80]}"
               if meta["goal"] else f"{name} 的目标已清空")


def _is_quad_meta(meta: dict) -> bool:
    return str(meta.get("engine_version") or "") == QUAD_ENGINE


def _count_jsonl(path: Path) -> int:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:  # noqa: swallow（读不到事件文件=0 条，不阻断列表）
        return 0


def _quad_nodes(d: Path) -> list[dict]:
    try:
        paths = sorted((d / "nodes").glob("*/unit.json"))
    except OSError:  # noqa: swallow（无 nodes 目录=没有 Unit）
        paths = []
    nodes: list[dict] = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（单个坏节点文件读不出：该 Unit 不计入汇总，其余节点仍统计）
            continue
        if isinstance(data, dict):
            nodes.append(data)
    return nodes


def _quad_active_nodes(nodes: list[dict]) -> list[dict]:
    return [u for u in nodes
            if str(u.get("control_state") or "") != "retired"
            and not str(u.get("superseded_by") or "")]


def _quad_phase_counts(active: list[dict]) -> tuple[dict[str, int], int, int, int]:
    by_phase: dict[str, int] = {}
    for u in active:
        ph = str(u.get("phase") or "?")
        by_phase[ph] = by_phase.get(ph, 0) + 1
    completed = sum(1 for u in active
                    if str(u.get("phase") or "") == "COMPLETED")
    failed = sum(1 for u in active if str(u.get("phase") or "") == "FAILED")
    pending = max(0, len(active) - completed - failed)
    return by_phase, completed, failed, pending


def _quad_event_count(d: Path) -> int:
    events = _count_jsonl(d / "events.jsonl")
    try:
        node_events = sorted((d / "nodes").glob("*/events.jsonl"))
    except OSError:  # noqa: swallow（无 nodes 目录）
        node_events = []
    for path in node_events:
        events += _count_jsonl(path)
    return events


def _quad_state(meta: dict, phase: str, root_phase: str,
                outcome: str) -> tuple[bool, str, str]:
    paused_by = str(meta.get("paused_by") or "")
    paused = (bool(meta.get("paused")) or phase in ("paused", "pausing")
              or bool(paused_by))
    if paused:
        state = "paused" + (f"/{root_phase}" if root_phase else "")
    elif phase in ("closed", "failed"):
        state = f"{phase}/{outcome or root_phase or '?'}"
    else:
        state = f"{phase}/{root_phase or '?'}"
    return paused, paused_by, state


def _quad_snapshot(d: Path, meta: dict) -> dict:
    """Quad topic 的 state 事实来自 meta.json + nodes/*/unit.json，而不是
    legacy 的 ledger.json（Quad topic 根本没有账本文件，旧读法会误报
    "运行中 / 任务 0"）。"""
    nodes = _quad_nodes(d)
    active = _quad_active_nodes(nodes)
    by_phase, completed, failed, pending = _quad_phase_counts(active)
    root_id = str(meta.get("unit_id") or meta.get("root_topic_id") or "")
    root = next((u for u in nodes
                 if str(u.get("unit_id") or "") == root_id), None)
    events = _quad_event_count(d)
    phase = str(meta.get("phase") or ("running" if nodes else "unknown"))
    outcome = str(meta.get("terminal_outcome") or "")
    root_phase = str((root or {}).get("phase") or "")
    paused, paused_by, state = _quad_state(meta, phase, root_phase, outcome)
    return {
        "phase": phase, "terminal_outcome": outcome,
        "root_id": root_id, "root_phase": root_phase,
        "root_failure_reason": str(
            (root or {}).get("failure_reason")
            or meta.get("failure_reason") or ""),
        "paused": paused, "paused_by": paused_by, "state": state,
        "by_phase": by_phase, "events": events,
        "units_total": len(nodes), "units_active": len(active),
        "completed": completed, "failed": failed, "pending": pending,
    }


def list_topics() -> list[dict]:
    if not ROOT.is_dir():
        return []
    out = []
    for d in sorted(ROOT.iterdir()):
        if not (d / "meta.json").exists():
            continue
        meta = _read_json(d / "meta.json", {})
        if _is_quad_meta(meta):
            q = _quad_snapshot(d, meta)
            out.append({
                "name": d.name, "paused": q["paused"],
                "created_at": meta.get("created_at"),
                "tasks": q["units_active"], "succeeded": q["completed"],
                "pending": q["pending"], "engine": "quad",
                "state": q["state"], "phase": q["phase"],
                "terminal_outcome": q["terminal_outcome"],
                "root_phase": q["root_phase"],
                "units_total": q["units_total"],
            })
            continue
        led = _read_json(d / "ledger.json", {"tasks": {}})
        tasks = led.get("tasks") or {}
        paused = bool(meta.get("paused"))
        out.append({
            "name": d.name, "paused": paused,
            "created_at": meta.get("created_at"),
            "tasks": len(tasks),
            "succeeded": sum(1 for t in tasks.values() if t.get("state") == "succeeded"),
            "pending": sum(1 for t in tasks.values()
                           if t.get("state") in ("pending", "claimed", "running", "verifying")),
            "engine": "legacy",
            "state": "已暂停" if paused else "运行中",
        })
    return out


def status(name: str) -> tuple[int, dict]:
    d = topic_dir(name)
    if not (d / "meta.json").exists():
        return 1, {}
    meta = _read_json(d / "meta.json", {})
    if _is_quad_meta(meta):
        q = _quad_snapshot(d, meta)
        return 0, {
            "name": name, "paused": q["paused"], "dir": str(d),
            "tasks": q["units_active"], "by_state": q["by_phase"],
            "events": q["events"], "engine": "quad", "state": q["state"],
            "phase": q["phase"], "terminal_outcome": q["terminal_outcome"],
            "root_id": q["root_id"], "root_phase": q["root_phase"],
            "root_failure_reason": q["root_failure_reason"],
            "paused_by": q["paused_by"],
            "units_total": q["units_total"],
            "units_active": q["units_active"],
            "completed": q["completed"], "failed": q["failed"],
            "pending": q["pending"],
        }
    led = _read_json(d / "ledger.json", {"tasks": {}})
    tasks = led.get("tasks") or {}
    by_state: dict[str, int] = {}
    for t in tasks.values():
        by_state[t.get("state", "?")] = by_state.get(t.get("state", "?"), 0) + 1
    paused = bool(meta.get("paused"))
    return 0, {
        "name": name, "paused": paused,
        "dir": str(d), "tasks": len(tasks), "by_state": by_state,
        "events": _count_jsonl(d / "events.jsonl"),
        "engine": "legacy", "state": "已暂停" if paused else "运行中",
    }


def idle_optimize(name: str) -> bool:
    """这个 topic 允不允许闲时分支优化。默认 False（**不被触碰**）。"""
    try:
        return bool(json.loads((topic_dir(name) / "meta.json").read_text(
            encoding="utf-8")).get("idle_optimize"))
    except Exception:  # noqa: BLE001  # noqa: swallow（topic meta读不到按不允许闲时优化处理，默认不被触碰）
        return False


def set_idle_optimize(name: str, on: bool) -> tuple[int, str]:
    d = topic_dir(name)
    if not (d / "meta.json").exists():
        return 1, f"没有 topic {name}"
    with Locked(d):
        meta = _read_json(d / "meta.json", {})
        meta["idle_optimize"] = bool(on)
        _write_json(d / "meta.json", meta)
    return 0, f"{name} idle_optimize={'true' if on else 'false'}"


def fork(name: str) -> tuple[int, str]:
    """为闲时优化开一个分支：把 workspace 复制到 forks/<ts>/。

    **原目录只读、绝不自动合并。** 复制而不是原地改，是因为：
    1. 原目录 md5 可以前后比对，证明"完全没被触碰"；
    2. 分支可以随时丢弃，不影响正在跑的任务；
    3. 采用与否由人决定（`topic adopt`），不是 agent 自己决定。
    """
    d = topic_dir(name)
    if not (d / "meta.json").exists():
        return 1, f"没有 topic {name}"
    if not idle_optimize(name):
        return 2, (f"{name} 的 idle_optimize=false，探索者不许碰。"
                   f"先 `topic idle-opt {name} on`")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    src = d / "workspace"
    dst = d / "forks" / ts
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name == ".git":
            continue
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
    (dst / "fork-report.md").write_text(
        f"# Fork 报告 {name} @ {ts}\n\n"
        f"- 来源：{src}\n- 分支：{dst}\n"
        f"- 原目录：**只读**，本分支不自动合并\n\n"
        f"## 差异\n（由 fork 流程填写）\n\n"
        f"## 指标\n（跑金丝雀后填写）\n\n"
        f"## 检查者结论\n（盲审后填写）\n\n"
        f"## 采用方式\n`agent-stack topic adopt {name} {ts}`\n",
        encoding="utf-8")
    return 0, f"分支已建：{dst}"


def adopt(name: str, ts: str) -> tuple[int, str]:
    """人工采用某个分支：把 forks/<ts>/ 的文件拷回 workspace。

    **只有这条路径会把分支合并回主线**，而且必须人显式敲。
    """
    d = topic_dir(name)
    src = d / "forks" / str(ts)
    if not src.is_dir():
        return 1, f"没有分支 {ts}"
    dst = d / "workspace"
    n = 0
    for item in src.iterdir():
        if item.name in (".git", "fork-report.md"):
            continue
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
        n += 1
    append_event(d, {"event": "fork.adopted", "task_id": f"fork-{ts}",
                     "role": "human", "goal": f"采用分支 {ts}（{n} 项）"})
    return 0, f"已采用分支 {ts}（{n} 项）"


def set_paused(name: str, paused: bool) -> tuple[int, str]:
    d = topic_dir(name)
    if not (d / "meta.json").exists():
        return 1, f"没有 topic {name}"
    with Locked(d):
        meta = _read_json(d / "meta.json", {})
    if meta.get("engine_version") == QUAD_ENGINE:
        from agent_stack.flow import quad_intervention as QI
        from agent_stack.store.topic import TopicStore
        if not paused:
            return 1, f"{name} 是 Quad Topic，请用 flow quad-resume 指定 Unit/request_id/epoch"
        try:
            out = QI.request_pause(TopicStore(), name, str(meta.get("unit_id") or ""),
                                   who="cli")
        except Exception as exc:  # noqa: BLE001（CLI 要把拒绝原因原样给人）
            return 1, f"Quad 暂停失败：{exc}"
        return 0, f"{name} 已暂停（{out.get('control_state')}，request_id={out.get('request_id')}）"
    with Locked(d):
        meta = _read_json(d / "meta.json", {})
        meta["paused"] = paused
        _write_json(d / "meta.json", meta)
    return 0, f"{name} 已{'暂停' if paused else '恢复'}"


# ── 账本 / 事件 ──────────────────────────────────────────────
def ledger_load(name: str) -> dict:
    return _read_json(topic_dir(name) / "ledger.json",
                      {"version": 1, "topic": name, "tasks": {}})


def append_event(d: Path, ev: dict) -> None:
    """只追加，不改历史。rebuild 依赖这一点。"""
    ev = {"ts": now(), "t": time.time(), **ev}
    with (d / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def _created_task(ev: dict, name: str) -> dict:
    """task.created 事件 → 账本初始任务结构。"""
    return {
        "task_id": ev.get("task_id"),
        "parent": ev.get("parent") or "",
        "topic": name,
        "role": ev.get("role") or "worker",
        "goal": ev.get("goal") or "",
        "priority": ev.get("priority") or "P3",
        "depends_on": list(ev.get("depends_on") or []),
        "verify_commands": list(ev.get("verify_commands") or []),
        "state": "pending",
        "created_at": ev.get("ts"),
        "updated_at": ev.get("ts"),
        "attempts": 0,
        "artifacts": [],
        "evidence": "",
    }


def _apply_state_event(tasks: dict, tid: str, ev: dict) -> None:
    """task.state：更新状态/时间戳，attempts 存在时覆盖。"""
    tasks[tid]["state"] = ev.get("state") or tasks[tid]["state"]
    tasks[tid]["updated_at"] = ev.get("ts")
    if "attempts" in ev:
        tasks[tid]["attempts"] = int(ev["attempts"])


def _apply_verified_event(tasks: dict, tid: str, ev: dict) -> None:
    """task.verified：落证据并置 succeeded。"""
    tasks[tid]["evidence"] = ev.get("evidence") or ""
    tasks[tid]["state"] = "succeeded"
    tasks[tid]["updated_at"] = ev.get("ts")


def _apply_artifact_event(tasks: dict, tid: str, ev: dict) -> None:
    """task.artifact：把产物路径追加进 artifacts。"""
    tasks[tid].setdefault("artifacts", []).append(ev.get("path") or "")


def _apply_event(tasks: dict, ev: dict, name: str) -> None:
    """按事件类型把单行事件应用到内存账本；无 task_id 的行忽略。"""
    tid = ev.get("task_id")
    if not tid:
        return
    kind = ev.get("event")
    if kind == "task.created":
        tasks[tid] = _created_task(ev, name)
    elif kind == "task.state" and tid in tasks:
        _apply_state_event(tasks, tid, ev)
    elif kind == "task.verified" and tid in tasks:
        _apply_verified_event(tasks, tid, ev)
    elif kind == "task.artifact" and tid in tasks:
        _apply_artifact_event(tasks, tid, ev)


def rebuild(name: str) -> dict:
    """由事件日志重建账本。用于账本损坏/丢失时的恢复，也是不变量的检验手段。"""
    d = topic_dir(name)
    tasks: dict[str, dict] = {}
    f = d / "events.jsonl"
    if not f.exists():
        return {"version": 1, "topic": name, "tasks": tasks}
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（事件流里的坏行跳过，账本重建只看能解析的事件——少一格比整本读不出好）
            continue
        _apply_event(tasks, ev, name)
    return {"version": 1, "topic": name, "tasks": tasks}


# ── 入账校验 ────────────────────────────────────────────────
def verify_ok(cmds: list[str]) -> tuple[bool, str]:
    if not cmds:
        return False, "缺少 verify_commands：没有可执行验证的任务不许入账"
    cleaned = [str(c).strip() for c in cmds]
    if all(c.lower() in TRIVIAL for c in cleaned):
        return False, (f"拒绝空验证：{cleaned} 这类命令永远成功，"
                       f"证明不了任何东西")
    return True, ""


def _has_cycle(tasks: dict, tid: str, deps: list[str]) -> list[str] | None:
    """DFS 检测环。返回环路径（有环）或 None。"""
    graph = {k: list(v.get("depends_on") or []) for k, v in tasks.items()}
    graph[tid] = list(deps)
    path: list[str] = []
    seen: set[str] = set()

    def dfs(node: str) -> list[str] | None:
        if node in path:
            return path[path.index(node):] + [node]
        if node in seen:
            return None
        seen.add(node)
        path.append(node)
        for nxt in graph.get(node, []):
            r = dfs(nxt)
            if r:
                return r
        path.pop()
        return None

    return dfs(tid)


def enqueue(name: str, role: str, goal: str, verify: list[str],
            depends_on: list[str] | None = None, priority: str = "P3",
            parent: str = "") -> tuple[int, str]:
    d = topic_dir(name)
    if not (d / "meta.json").exists():
        return 1, f"没有 topic {name}（先 topic new {name}）"
    ok, why = verify_ok(verify)
    if not ok:
        return 2, why

    tid = "t-" + uuid.uuid4().hex[:12]
    deps = [x for x in (depends_on or []) if x]

    with Locked(d):
        led = ledger_load(name)
        tasks = led.get("tasks") or {}
        missing = [x for x in deps if x not in tasks]
        if missing:
            return 3, f"依赖不存在：{missing}（先建前置任务）"
        cyc = _has_cycle(tasks, tid, deps)
        if cyc:
            return 4, f"依赖成环：{' -> '.join(cyc)}"

        tasks[tid] = {
            "task_id": tid, "parent": parent, "topic": name, "role": role,
            "goal": goal, "priority": priority, "depends_on": deps,
            "verify_commands": [str(c) for c in verify],
            "state": "pending", "created_at": now(), "updated_at": now(),
            "attempts": 0, "artifacts": [], "evidence": "",
        }
        led["tasks"] = tasks
        _write_json(d / "ledger.json", led)
        append_event(d, {"event": "task.created", "task_id": tid, "role": role,
                         "goal": goal, "priority": priority, "parent": parent,
                         "depends_on": deps, "verify_commands": list(verify)})

        # 队列按 topic/role 命名空间
        qd = d / "queue" / role
        qd.mkdir(parents=True, exist_ok=True)
        _write_json(qd / f"{tid}.json", {
            "id": tid, "topic": name, "recipient": role, "sender": "orchestrator",
            "type": "task_assignment", "priority": priority,
            "content": goal, "depends_on": deps,
            "verify_commands": [str(c) for c in verify],
            "ts": now(),
        })
    return 0, f"已入账 {tid}（topic={name} role={role}）"


def add_task(name: str, tid: str, role: str, goal: str, verify: list[str],
             depends_on: list[str] | None = None, priority: str = "P3",
             write_set: list[str] | None = None) -> tuple[int, str]:
    """只登记到账本，**不写队列文件**。

    与 enqueue 的区别：enqueue 是"交给 bridge 去执行"，会落一个 queue/*.json；
    add_task 是"控制面自己执行，但要让账本知道有这个任务"。
    控制面需要账本，因为：书记员要从账本取 verify_commands、
    看板要能看到任务状态、set_state 要求任务存在。
    如果这里也落队列文件，bridge 会把它再执行一遍——重复执行。
    """
    d = topic_dir(name)
    if not (d / "meta.json").exists():
        return 1, f"没有 topic {name}"
    ok, why = verify_ok(verify)
    if not ok:
        return 2, why
    with Locked(d):
        led = ledger_load(name)
        tasks = led.get("tasks") or {}
        if tid in tasks:
            return 0, f"{tid} 已存在"
        tasks[tid] = {
            "task_id": tid, "parent": "", "topic": name, "role": role,
            "goal": goal, "priority": priority,
            "depends_on": [x for x in (depends_on or []) if x],
            "verify_commands": [str(c) for c in verify],
            "write_set": [str(x) for x in (write_set or [])],
            "state": "pending", "created_at": now(), "updated_at": now(),
            "attempts": 0, "artifacts": [], "evidence": "",
        }
        led["tasks"] = tasks
        _write_json(d / "ledger.json", led)
        append_event(d, {"event": "task.created", "task_id": tid, "role": role,
                         "goal": goal, "priority": priority,
                         "depends_on": tasks[tid]["depends_on"],
                         "verify_commands": tasks[tid]["verify_commands"]})
    return 0, f"已登记 {tid}"


def set_state(name: str, tid: str, state: str, evidence: str = "") -> tuple[int, str]:
    """状态迁移。复用消息状态机的取值集合；verifying→succeeded 必须有证据。"""
    if state not in VALID_STATES:
        return 1, f"非法状态 {state}"
    d = topic_dir(name)
    with Locked(d):
        led = ledger_load(name)
        t = (led.get("tasks") or {}).get(tid)
        if not t:
            return 1, f"没有任务 {tid}"
        if state == "succeeded" and not (evidence or t.get("evidence")):
            return 5, "缺 verify_evidence：没有证据不算完成（规格 R6）"
        t["state"] = state
        t["updated_at"] = now()
        if evidence:
            t["evidence"] = evidence
        _write_json(d / "ledger.json", led)
        if state == "succeeded" and evidence:
            append_event(d, {"event": "task.verified", "task_id": tid,
                             "evidence": evidence})
        else:
            append_event(d, {"event": "task.state", "task_id": tid,
                             "state": state, "attempts": t.get("attempts", 0)})
    return 0, f"{tid} → {state}"


def set_attempts(name: str, tid: str, attempts: int) -> tuple[int, str]:
    """把尝试次数写进账本。

    为什么值得单独一个函数：attempts 是「系统应该知道试过几次」的唯一依据。
    原来只有 bridge 的 _pass_topics 会写，pipeline 的执行路径从不写——
    实测跑了 6 轮，账本里 attempts 还是 0。看账的人分不清"从没试过"
    和"试了六次都失败"，这两种情况的处置完全相反。
    """
    d = topic_dir(name)
    with Locked(d):
        led = ledger_load(name)
        t = (led.get("tasks") or {}).get(tid)
        if not t:
            return 1, f"没有任务 {tid}"
        t["attempts"] = int(attempts)
        t["updated_at"] = now()
        _write_json(d / "ledger.json", led)
    return 0, f"{tid} attempts={attempts}"


def compare(name: str) -> tuple[bool, str]:
    """账本 vs 事件重放是否一致。"""
    led = ledger_load(name)
    reb = rebuild(name)
    # 只比状态是不够的：实测过一次——直接改账本里的 depends_on 而不写事件，
    # 状态没变，compare 就报"一致"，等于放过了绕过入账校验的依赖改动。
    # 现在比四个字段：状态 / 依赖 / 验证命令 / 目标。这四项都由 task.created
    # 或 task.state 事件承载，所以任何"改账本不写事件"的行为都会被抓出来。
    FIELDS = ("state", "depends_on", "verify_commands", "goal")

    def snap(d: dict) -> dict:
        out = {}
        for k, v in (d.get("tasks") or {}).items():
            out[k] = tuple(
                tuple(v.get(f)) if isinstance(v.get(f), list) else v.get(f)
                for f in FIELDS
            )
        return out

    a, b = snap(led), snap(reb)
    if a == b:
        return True, f"一致（{len(a)} 个任务，字段 {'/'.join(FIELDS)}）"
    only_led = sorted(set(a) - set(b))
    only_ev = sorted(set(b) - set(a))
    diff = {k: (a[k], b[k]) for k in set(a) & set(b) if a[k] != b[k]}
    bits = []
    if only_led:
        bits.append(f"账本独有（无事件）：{only_led[:3]}")
    if only_ev:
        bits.append(f"事件独有（账本缺失）：{only_ev[:3]}")
    if diff:
        bits.append(f"字段不符：{list(diff)[:3]}")
    return False, "；".join(bits)


# ── CLI ─────────────────────────────────────────────────────
def drift(name: str, against: str = "") -> int:
    """对比 topic 工作区与"活的"仓库，看分叉了多少。

    为什么需要：任务线改的是 `topics/<t>/workspace`（一份副本），
    而真正在跑的是 `~/agent-stack`。两者不会自动同步——实测 2026-11-01：
    arch 项目"验证+盲审通过并合并"的 `scripts/check_drift.py` 只存在于副本里，
    主仓库根本没有；两份代码已分叉 57 个文件。日志写着"合并成功"，
    系统本体却什么都没得到。

    这里只**报告**，不自动回流——把副本覆盖回主仓库是危险操作，
    必须由人看过 diff 再决定。
    """
    ws = topic_dir(name) / "workspace"
    live = (Path(against).expanduser() if against
            else Path(__file__).resolve().parent.parent)
    if not (ws / ".git").exists() and not (ws / ".git").is_file():
        print(f"{name} 没有 workspace 仓库：{ws}")
        return 1
    if not live.is_dir():
        print(f"对照目录不存在：{live}")
        return 1
    r = PEXEC.run(
        ["diff", "-rq", "--exclude=.git", "--exclude=__pycache__",
         "--exclude=node_modules", "--exclude=*.pyc", str(ws), str(live)],
        capture_output=True, text=True)
    lines = [x for x in (r.stdout or "").splitlines() if x.strip()]
    if not lines:
        print(f"{name} 与 {live} 完全一致（0 处差异）")
        return 0
    only_ws = [x for x in lines if x.startswith(f"Only in {ws}")]
    only_live = [x for x in lines if x.startswith(f"Only in {live}")]
    print(f"topic {name} 与 {live} 分叉 {len(lines)} 处：")
    print(f"  只在副本里：{len(only_ws)}   只在主仓库里：{len(only_live)}   "
          f"内容不同：{len(lines) - len(only_ws) - len(only_live)}")
    for x in lines[:20]:
        print("  " + x.replace(str(ws), "<ws>").replace(str(live), "<live>"))
    if len(lines) > 20:
        print(f"  … 另 {len(lines) - 20} 处")
    for label, d in (("副本", ws), ("主仓库", live)):
        try:
            r2 = GITCMD.run(["rev-parse", "--short", "HEAD"], cwd=d)
        except GITCMD.GitConfigDanger as exc:
            print(f"! {exc}", file=sys.stderr)
            r2 = PEXEC.ExecResult(127, "", str(exc))
        print(f"  {label} HEAD：{(r2.stdout or '').strip() or '（读不到）'}")
    print("  提示：副本里的产物不会自动回流；确认无误后由人决定是否搬运。")
    return 0


def _build_parser():
    import argparse
    ap = argparse.ArgumentParser(prog="topic")
    sub = ap.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new"); n.add_argument("name")
    n.add_argument("--role", default="worker")
    n.add_argument("--goal", default="", help="一句话说明这个项目要干什么")
    g = sub.add_parser("goal", help="设置/查看项目目标（空则只显示）")
    g.add_argument("name")
    g.add_argument("text", nargs="?", default=None)
    sub.add_parser("list")
    io1 = sub.add_parser("idle-opt"); io1.add_argument("name")
    io1.add_argument("state", choices=["on", "off"])
    fk = sub.add_parser("fork"); fk.add_argument("name")
    ad = sub.add_parser("adopt"); ad.add_argument("name"); ad.add_argument("ts")
    s = sub.add_parser("status"); s.add_argument("name")
    p = sub.add_parser("pause"); p.add_argument("name")
    r = sub.add_parser("resume"); r.add_argument("name")
    e = sub.add_parser("enqueue")
    e.add_argument("name")
    e.add_argument("--role", default="worker")
    e.add_argument("--goal", required=True)
    e.add_argument("--verify", action="append", default=[])
    e.add_argument("--depends", action="append", default=[])
    e.add_argument("--priority", default="P3")
    b = sub.add_parser("rebuild"); b.add_argument("name"); b.add_argument("--compare", action="store_true")
    dr = sub.add_parser("drift", help="对比工作区与主仓库分叉了多少（只读）")
    dr.add_argument("name")
    dr.add_argument("--against", default="", help="对照目录，默认 ~/agent-stack")
    st = sub.add_parser("set-state")
    st.add_argument("name"); st.add_argument("task"); st.add_argument("state")
    st.add_argument("--evidence", default="")
    return ap


def _cmd_goal(a) -> int:
    if a.text is None:
        meta = _read_json(topic_dir(a.name) / "meta.json", {})
        cur = str(meta.get("goal") or "")
        print(f"{a.name} 的目标：{cur or '（未设置）'}")
        return 0 if cur else 1
    rc, msg = set_goal(a.name, a.text); print(msg); return rc


def _cmd_list(a) -> int:
    rows = list_topics()
    if not rows:
        print("还没有任何 topic（先 topic new _idle）"); return 0
    print(f"  {'名字':<22}{'状态':<24}{'任务':<6}{'完成':<6}{'进行中':<6}创建")
    for r0 in rows:
        print(f"  {r0['name']:<22}{str(r0.get('state') or '?'):<24}"
              f"{r0['tasks']:<6}{r0['succeeded']:<6}{r0['pending']:<6}{r0['created_at']}")
    return 0


def _cmd_status(a) -> int:
    rc, d = status(a.name)
    if rc:
        print(f"没有 topic {a.name}"); return rc
    if d.get("engine") == "quad":
        print(f"topic {d['name']}  {d['state']}（Quad 引擎）")
        print(f"  目录 {d['dir']}")
        print(f"  Unit 活跃 {d['units_active']}/{d['units_total']}"
              f"（完成 {d['completed']} / 进行中 {d['pending']} / 失败 {d['failed']}）"
              f"  事件 {d['events']}")
        root_id = str(d.get("root_id") or "")
        print(f"  根 Unit {root_id[:12] or '—'}  相位 {d.get('root_phase') or '—'}"
              f"  结局 {d.get('terminal_outcome') or '—'}")
        if d.get("paused_by"):
            print(f"  暂停来源 {d['paused_by']}")
        if d.get("root_failure_reason"):
            print(f"  失败原因 {str(d['root_failure_reason'])[:200]}")
        if d["by_state"]:
            print("  相位 " + " · ".join(
                f"{k}={v}" for k, v in sorted(d["by_state"].items())))
        return 0
    print(f"topic {d['name']}  {'已暂停' if d['paused'] else '运行中'}")
    print(f"  目录 {d['dir']}")
    print(f"  任务 {d['tasks']}  事件 {d['events']}")
    if d["by_state"]:
        print("  状态 " + " · ".join(f"{k}={v}" for k, v in sorted(d["by_state"].items())))
    return 0


def _cmd_rebuild(a) -> int:
    reb = rebuild(a.name)
    print(f"由事件重建：{len(reb['tasks'])} 个任务")
    if a.compare:
        ok, why = compare(a.name)
        print(("✓ " if ok else "✗ ") + why)
        return 0 if ok else 1
    return 0


def main() -> int:
    ap = _build_parser()
    a = ap.parse_args()
    if a.cmd == "new":
        rc, msg = new(a.name, a.role, a.goal); print(msg); return rc
    if a.cmd == "goal":
        return _cmd_goal(a)
    if a.cmd == "list":
        return _cmd_list(a)
    if a.cmd == "status":
        return _cmd_status(a)
    if a.cmd == "drift":
        return drift(a.name, a.against)
    if a.cmd == "idle-opt":
        rc, msg = set_idle_optimize(a.name, a.state == "on"); print(msg); return rc
    if a.cmd == "fork":
        rc, msg = fork(a.name); print(msg); return rc
    if a.cmd == "adopt":
        rc, msg = adopt(a.name, a.ts); print(msg); return rc
    if a.cmd == "pause":
        rc, msg = set_paused(a.name, True); print(msg); return rc
    if a.cmd == "resume":
        rc, msg = set_paused(a.name, False); print(msg); return rc
    if a.cmd == "enqueue":
        rc, msg = enqueue(a.name, a.role, a.goal, a.verify, a.depends, a.priority)
        print(msg); return rc
    if a.cmd == "rebuild":
        return _cmd_rebuild(a)
    if a.cmd == "set-state":
        rc, msg = set_state(a.name, a.task, a.state, a.evidence); print(msg); return rc
    return 1



# ── 沙箱：只让当前 topic 可写，其它 topic 不可见 ──────────────


def sandbox_cmd(name: str, argv: list[str], workdir: str | None = None) -> list[str]:
    """把命令关进"只能看到这个 topic"的沙箱。

    默认拒绝最小可见（`sandbox.wrap_overlay_session`）：tmpfs 根 +
    系统必需 + 工具链闭包，只叠显式点名的当前 topic 目录（只读，
    能看 ledger 不能改）与 workspace（唯一可写）。其它 topic、
    `~/.ssh` 等没点名的宿主路径在沙箱里**不存在**——`ls ~/topics`
    只看得到当前 topic 一个名字，连其它 topic 的存在都读不到。

    没装 bwrap 时明确降级为不隔离并告警 + obslog 事件（与
    life.sandboxed_cmd 同一口径），绝不静默回退全盘只读。
    """
    d = topic_dir(name)
    ws = d / "workspace"
    # env 显式空声明：沙箱 --clearenv + 安全白名单，宿主密钥不进。
    cmd, note = wrap_overlay_session(
        argv, wd=Path(workdir) if workdir else ws,
        read_only_paths=(d,),
        writable_paths=(ws,),
        env={},
        # pydeps 与本 topic 的 verify/Quad 会话同一隔离目录
        # （pydeps_key=name 与 topics/<name> 派生同键），其它
        # topic 互不可见；旧共享 ~/life/pydeps 不挂入。
        pydeps=True, pydeps_key=name,
        label=f"topic-{name}")
    if "降级" in note or "未隔离" in note:
        print(f"  ! topic 隔离沙箱{note}", file=sys.stderr)
    return cmd

if __name__ == "__main__":
    sys.exit(main())
