#!/usr/bin/env python3
"""delegation.py — 委派深度与并发的**唯一判定来源**

为什么需要这个模块
------------------
原来判"当前在第几层委派"只看两个东西：`AGENT_STACK_DEPTH` 环境变量、
消息前缀 `[[hops:N]]`。两者都在 agent 可控范围内——它只要执行
`AGENT_STACK_DEPTH=0 hermes -z ...`，子进程就"看起来在第 0 层"，
递归闸门形同虚设。

外部审查的原话是：「不能只依靠 Prompt、环境变量或消息前缀作为安全边界」。
这条成立。

现在的判据是**进程树**：从当前进程沿 /proc 的 ppid 链往上走，
如果某一级祖先正是 bridge 拉起的会话（pid 记在任务台账里），
那它就是真正的父任务，深度以台账为准，而不是以环境变量为准。

    hermes(人)  →  pid 100，不在台账 → depth 0
      └─ hermes(agent) pid 200，台账 depth=1
           └─ bash      pid 300
                └─ python3 tell.py  pid 400  → 祖先里有 200 → depth 1

伪造环境变量不再有用：env 只在"找不到台账祖先"时作为兜底提示，
而且取 max(env, ancestor)，只能调高不能调低。

诚实说明残留风险：agent 如果主动 `setsid` 脱离进程树，祖先链就断了，
会退化成"看起来像人"。这需要它知道本机制并刻意规避；配合小时熔断
（20 会话/小时）和自调用闸门，代价可控。要彻底堵住得靠内核级隔离
（cgroup / 独立 PID namespace），不在 4GB 树莓派的合理成本内。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
LEDGER = HOME / ".hermes" / "state" / "tasks"

# 本模块现在要读面板（turns.recursion_max_depth / session_max_children），
# 而调用方各不相同：tell.py 自己加了 src、插件只加了 scripts。
# 在这里补一次，免得"面板读不到"变成闸门静默消失。
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
if _SRC.is_dir():
    sys.path.insert(0, str(_SRC))

# 台账里超过这个时间的记录视为失效（bridge 崩了没来得及收尾）
TASK_TTL = 6 * 3600


def _read_ppid(pid: int) -> int:
    """/proc/<pid>/stat 的第 4 个字段是 ppid。注意 comm 里可能有空格/括号，
    所以要按最后一个 ')' 之后再切。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return 0
    try:
        tail = raw[raw.rindex(")") + 2:]
        return int(tail.split()[1])
    except (ValueError, IndexError):
        return 0


def ancestors(pid: int | None = None, limit: int = 32) -> list[int]:
    """从当前进程往上，返回 [自己, 父, 祖父, ...]。"""
    cur = int(pid or os.getpid())
    out = [cur]
    for _ in range(limit):
        ppid = _read_ppid(cur)
        if ppid <= 1 or ppid == cur:
            break
        out.append(ppid)
        cur = ppid
    return out


def active_tasks() -> dict[int, dict]:
    """当前仍在运行的 bridge 会话：{pid: task_record}。

    只认 state=running 且 pid 还活着、且没超过 TTL 的记录。
    """
    from agent_stack.ports import process as PPROC
    out: dict[int, dict] = {}
    if not LEDGER.is_dir():
        return out
    now = time.time()
    for f in LEDGER.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（委派账本里的坏 JSON 跳过，其余在跑的任务照样列）
            continue
        if d.get("state") != "running":
            continue
        pid = int(d.get("pid") or 0)
        if not pid:
            continue
        if now - float(d.get("started_at") or 0) > TASK_TTL:
            continue
        if not PPROC.alive(pid):
            continue
        out[pid] = d
    return out


def _env_depth() -> int:
    try:
        return int(os.environ.get("AGENT_STACK_DEPTH", "0"))
    except (TypeError, ValueError):
        return 0


def current_depth(pid: int | None = None) -> tuple[int, str]:
    """返回 (深度, 依据)。依据只用于日志/排障，不参与判断。"""
    env_d = _env_depth()
    tasks = active_tasks()
    if not tasks:
        return env_d, f"env={env_d}（台账为空）"

    chain = ancestors(pid)
    best, who = 0, ""
    for p in chain:
        rec = tasks.get(p)
        if rec:
            d = int(rec.get("depth") or 0)
            if d > best:
                best, who = d, f"pid {p} ({rec.get('agent')})"

    if who:
        # 祖先链命中：以台账为准。env 只能把深度**调高**（更保守），
        # 不能调低——否则伪造 env=0 就能绕过。
        d = max(best, env_d)
        return d, f"{who} depth={best}" + (f"，env={env_d}" if env_d > best else "")
    # 没命中祖先：可能是人手动起的会话，也可能是脱离进程树的进程
    return env_d, f"env={env_d}（无台账祖先）"


def is_self_call(target: str, sender: str) -> bool:
    return bool(target) and target == sender and target != "*"


# ── 委派闸门：深度 / 机器级并发 / 内存并发 ────────────────────
#
# 2026-11-03 之前这四个调用点各写各的数：插件层 MAX_CHILDREN=2、tell.py=6、
# 面板上的「子 agent 并发」=8（而它只写进 hermes 的 delegation.*，够不到这条路），
# 深度三处硬编码 3。结果是网页把滑块拖到 8，agent 派第三个同伴仍被插件层拒掉，
# 拒绝理由里那句"防止把 4G 内存打满"没有任何一处是活的读数。
# 现在闸门只有一个实现，数字来自面板，内存来自 capacity。

#: 面板读不到时的出厂值（与 PRESETS.unrestricted 一致）。
FALLBACK_DEPTH = 3
FALLBACK_SESSIONS = 8


def _cap(path: str, env_key: str, fallback: int) -> int:
    """环境变量优先（systemd 单元 / 临时调试），否则读面板，再否则出厂值。

    顺序是故意的：env 是运维显式钉死的意图，面板是日常调参，出厂值是保底。
    """
    raw = os.environ.get(env_key)
    if raw not in (None, ""):
        try:
            n = int(float(raw))
            if n >= 1:
                return n
        except (TypeError, ValueError):  # noqa: swallow（env 写了非整数=没写，继续走面板）
            pass
    try:
        from agent_stack import limits as _L
        v = _L.get(path)
        if v is not None and int(v) >= 1:
            return int(v)
    except Exception:  # noqa: BLE001  # noqa: swallow（面板读不到就走出厂值，闸门不能因此消失）
        pass
    return fallback


def max_depth() -> int:
    return _cap("turns.recursion_max_depth", "AGENT_STACK_MAX_DEPTH", FALLBACK_DEPTH)


def max_sessions() -> int:
    return _cap("turns.session_max_children", "AGENT_STACK_MAX_CHILDREN",
                FALLBACK_SESSIONS)


def session_count() -> int:
    """现在在跑的 hermes 一次性会话数（含发起者自己）。

    口径与插件层/tell.py 原来的一致：`ps -eo args=` 里同时有 hermes 和 " -z "。
    数不出来（ps 缺失/超时）返回 0 —— 闸门退化为不拦，因为"读不到资源"
    不该变成"谁也别想协作"。

    执行走 ExecPort（`PEXEC`）而不是 `subprocess.run`：层规 L1 的口径是
    "所有外部命令只有一条路"，闸门自己也例外的话，那条规则就只是给
    别人准备的。
    """
    try:
        from agent_stack.ports import exec as PEXEC
        r = PEXEC.run(["ps", "-eo", "args="], timeout=5)
        return sum(1 for ln in str(getattr(r, "out", "") or "").splitlines()
                   if "hermes" in ln and " -z " in ln)
    except Exception:  # noqa: BLE001  # noqa: swallow（hermes进程数数不出来返回0，委派并发闸本轮不拦）
        return 0


def memory_sessions() -> int:
    """按当前真实内存算"这台机器还敢同时跑几个会话"。

    读不到可用内存时返回 max_sessions()（不额外收紧）：这是**运营上限**
    与**物理上限**取小值里的物理那一半，算不出来就该让面板那一半说话。
    """
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if not reading.known or int(reading) <= 0:
            return max_sessions()
        from agent_stack.runtime import capacity
        n, _why = capacity.plan(int(reading), os.cpu_count() or 1,
                                ceiling=max_sessions())
        return max(1, n)
    except Exception:  # noqa: BLE001  # noqa: swallow（算不出内存上限时退回面板值）
        return max_sessions()


def concurrency_bound() -> tuple[int, str]:
    """返回 (允许同时跑的会话数, 是哪一条绑住的)。理由必须能显示：
    看不见的上限等于没有上限（capacity.py 的原话）。"""
    panel = max_sessions()
    mem = memory_sessions()
    n = min(panel, mem)
    if mem < panel:
        return n, f"内存只够 {mem} 个（面板允许 {panel}）"
    return n, f"面板上限 {panel}（内存够 {mem}）"


def delegate_guard(target: str, sender: str, depth: int | None = None,
                   count=None) -> str | None:
    """委派/群聊的统一闸门。返回 None=放行，否则返回给 agent 看的拒绝理由。

    `count` 让调用方注入自己的会话计数口径（tell.py 走 PEXEC 这个唯一执行口），
    也方便测试不必真的起进程。
    """
    d = current_depth()[0] if depth is None else depth
    cap_d = max_depth()
    if d >= cap_d:
        return (f"拒绝：嵌套已达上限 {cap_d} 层（当前 {d}）。\n"
                f"这是防止 agent 之间无限互相调用的保护，可在面板「并发与深度 → 委派嵌套深度」调。\n"
                f"请直接把结果返回给你的调用方，由人来决定下一步。")
    if is_self_call(target, sender):
        return (f"拒绝：不能给自己（{sender}）发消息，会形成自循环。\n"
                f"如果需要把任务交给别的 agent，换一个目标。")
    allow, why = concurrency_bound()
    n = (count or session_count)()
    if n >= allow:
        return (f"拒绝：当前已有 {n} 个 agent 会话在跑，上限 {allow}（{why}）。\n"
                f"等一会儿再派，或把要它做的事合并成一条消息；"
                f"面板「并发与深度 → 同时在跑的会话数」能调面板那一侧，内存那一侧调不了。")
    return None


def register_task(task_id: str, pid: int, depth: int, agent: str,
                  parent: str = "", sender: str = "") -> None:
    """bridge 拉起会话时登记。"""
    try:
        LEDGER.mkdir(parents=True, exist_ok=True)
        (LEDGER / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "pid": pid, "depth": depth, "agent": agent,
            "parent_task": parent, "sender": sender,
            "started_at": time.time(), "state": "running",
        }, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        # 必须喊：这条记录是深度闸门的凭据（子进程沿 ppid 链找它）。
        # 静默失败等于闸门退回 agent 自己能伪造的 AGENT_STACK_DEPTH。
        print(f"! 委派登记写不下去（{task_id} pid={pid}）："
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def finish_task(task_id: str, state: str = "done") -> None:
    try:
        f = LEDGER / f"{task_id}.json"
        if not f.exists():
            return
        d = json.loads(f.read_text(encoding="utf-8"))
        d["state"] = state
        d["finished_at"] = time.time()
        f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（状态写不回就让这条停在 running：GC 按 pid 是否还活着回收，不靠这条记录判活跃）
        pass


def gc(keep: int = 200) -> None:
    """台账只留最近 N 条，防无界增长。"""
    if not LEDGER.is_dir():
        return
    files = sorted(LEDGER.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for f in files[:-keep] if len(files) > keep else []:
        try:
            f.unlink()
        except OSError:  # noqa: swallow（清理时某个文件删不掉就跳过，账本多留一条旧记录而已）
            pass


if __name__ == "__main__":
    d, why = current_depth()
    print(f"深度 {d} —— {why}")
    print("祖先链:", ancestors())
    print("活动任务:", {k: v.get("agent") for k, v in active_tasks().items()})
