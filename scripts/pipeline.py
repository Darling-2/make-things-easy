#!/usr/bin/env python3
"""pipeline.py — 经典控制面兼容库（命令行入口已退役）

设计约束（规格 §2.2 / §2.3）
--------------------------
1. **角色之间不发消息**。所有状态在账本里，控制面按账本状态派发。
   让 agent 互相发消息会退化成"谁也说不清现在到哪一步"。
2. **验证器在检查者之前**。verify_commands 不过 → 直接返工，不进检查者。
   否则会拿一堆跑不起来的产物去问模型"这样对吗"，纯浪费。
3. **write_set 相交的任务不并发**。它们会改同一个文件，并发必然冲突。
4. **每个执行者在独立 git worktree**。冲突在合并时暴露，而不是在执行中互相踩。
5. **合并冲突视为失败**，走返工。
6. **交付走 response 消息**（type=response 不触发执行，见 I3）。

分级
----
T0 单文件小改：执行 + 验证，**跳过检查者**（省一次审计调用）
T1 默认（模糊时）：执行 + 验证 + 盲审，返工 ≤1
T2 多任务：完整流水线，worktree + 合并，返工 ≤3 → 重规划 ≤1

入口
----
    新任务请使用 `agent-stack submit`，进入 Quad-Step Unit 树。
    本模块仅为仍引用的兼容函数保留，不可独立执行旧流水线。
"""
from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import select
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
# **用自己所在的仓库**，不是写死的 `~/agent-stack`。
#
# 原来 STACK 硬编码成 `~/agent-stack`，于是 worktree 里的 pipeline.py
# import 的是**线上那份** capacity.py——改了等于没测。
# 实测踩过：`tests/invariants-multiagent.py` 用 importlib 加载 worktree 的
# pipeline，却 import 到线上的 capacity，直接 ImportError（worktree 里新增的
# plan_parallelism 线上还没有）。"测的代码就是发的代码"必须靠路径保证。
STACK = _REPO if (_REPO / "src" / "agent_stack").is_dir() else HOME / "agent-stack"
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))


def _use_local_agent_stack() -> None:
    """保证 `agent_stack` 来自本仓库，而不是线上安装的那份。

    `sys.path` 只对**尚未导入**的模块生效。如果进程里已经有人 import 过
    `agent_stack`（测试 harness、别的脚本），这里再插路径也没用——子模块会
    从已加载包的 `__path__` 里找。实测：`tests/invariants-multiagent.py` 用
    importlib 加载 worktree 的 pipeline，却拿到线上的 capacity，
    直接 `ImportError: cannot import name 'plan_parallelism'`。

    线上运行时 STACK 就是安装目录，这里一个模块都不会删（路径匹配）。
    """
    for name in [m for m in list(sys.modules)
                 if m == "agent_stack" or m.startswith("agent_stack.")]:
        mod = sys.modules[name]
        locs = [getattr(mod, "__file__", "") or ""]
        locs += [str(p) for p in (getattr(mod, "__path__", None) or [])]
        if not any(str(STACK) in p for p in locs if p):
            del sys.modules[name]


_use_local_agent_stack()

from agent_stack.core import capabilities as CAP  # noqa: E402  角色能力唯一来源
from agent_stack.ports import exec as PEXEC  # noqa: E402  唯一执行实现
from agent_stack.ports import filelock as FILELOCK  # noqa: E402  跨平台文件锁
from agent_stack.ports import process as PPROC  # noqa: E402  跨平台判活/终止/负载
from agent_stack.ports import state as PSTATE  # noqa: E402  唯一状态实现

TOPICS = HOME / "topics"
WORKTREES = HOME / "builder" / "worktrees"
FROZEN = STACK / "config" / "frozen.json"
HERMES = HOME / ".local" / "bin" / "hermes"

sys.path.insert(0, str(STACK / "scripts"))
import topic as TP          # noqa: E402
from agent_stack import llm as LLM  # noqa: E402  模型中间件（唯一模型入口）
from agent_stack.ops import checker as CK  # noqa: E402  闸门/双裁判复核
# resume 失败措辞判定的唯一出处（原两份逐字重复之一，2026-11-15 收编）。
from agent_stack.agents.session import _looks_like_resume_failure  # noqa: E402
import handoff as HANDOFF   # noqa: E402  交接包 / 触发器 / 书记员
import sandbox as SANDBOX    # noqa: E402  模型命令的执行边界
import scheduler as SCHED   # noqa: E402  优先级 / 预算 / 资源 / 抢占
import liveness as LIVE     # noqa: E402  会话结束/卡死的真实状态判定
from agent_stack.flow import workspace as _WS  # noqa: E402
import manager as MGR_IO    # noqa: E402  系统级管理者（全局影响审查）
import dispatch as DISPATCH_IO  # noqa: E402  调度顾问（模型参与顺序/并发）
from agent_stack.ops import dispatch as DSPATCH  # noqa: E402  调度顾问纯逻辑
from agent_stack.runtime import shutdown as SHUTDOWN  # noqa: E402  进程级停止旗
from agent_stack.runtime.capacity import plan_parallelism  # noqa: E402  并行度决策


def _cap(name: str) -> int:
    """迭代深度 / 持久度旋钮：**调用时**读限额面板，下面的模块常量只是退路。

    这一组原来是清一色硬编码（`MAX_REWORK = 3`、`PLAN_CAPS`……）。问题不是
    数值不对，而是**面板看不见它们**——「系统有多努力」写死在源码里，
    网页端调不动，于是"解除限制"只剩改代码这一条路，那正是取巧。

    为什么不能在 import 时把面板值固化成常量：pipeline 由 conductor 在进程内
    长期调用，import 时取值会让"改完下一轮生效"退化成"改完重启才生效"。
    """
    legacy = {"max_rework": MAX_REWORK, "stall_rounds": STALL_ROUNDS,
              "max_replan": MAX_REPLAN, "max_questions": MAX_QUESTIONS,
              "plan_cap_t0": PLAN_CAPS["T0"], "plan_cap_t1": PLAN_CAPS["T1"],
              "plan_cap_t2": PLAN_CAPS["T2"]}.get(name)
    try:
        from agent_stack import limits as _L
        v = _L.overlay_pipeline().get(name)
        if v is not None:
            return max(0, int(v))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了照旧跑；面板真坏了 /api/limits 返回 ok:false，该看的是那里）
        pass
    return int(legacy or 1)


MAX_REWORK = 3
# 执行者提问的并发闸：多个任务同时提问时，"最多 2 条"要真的成立
_QUESTIONS_LOCK = threading.Lock()
# 连续几轮"零产出"就判 stalled。
#
# 这是取代墙钟超时的判据：300 秒的阈值在调查类任务上必然失败（实测 6 轮
# 全超时、零产物），而"跑了两小时但一直在产出"是好状态，"跑了 5 分钟
# 什么都没写"才是坏状态。判据必须对准**进展**，不是时长。
STALL_ROUNDS = 3

# 子进程怎么等：**内核事件**（pidfd），不轮询、不按时间猜死活。
#
# 这里原来有两层按时间判的"卡死"（窗口 CPU 太少 / N 秒无输出），都删了。
# 理由见 supervise() 的说明：agent 会话的时间几乎全花在等模型上，
# "没动静"既可能是慢、也可能是死，用时间区分不了。真正的保证放在源头
# ——模型请求有 deadline（config/sections/providers.yaml），进程一定会结束。


def proc_cpu_seconds(pid: int) -> float:
    """读 /proc/<pid>/stat 的 utime+stime（秒）。读不到返回 -1。"""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode("utf-8", "replace")
        # comm 字段可能含空格和括号，从**最后一个**')' 之后开始切
        rest = data[data.rindex(")") + 2:].split()
        ticks = int(rest[11]) + int(rest[12])
        return ticks / float(os.sysconf("SC_CLK_TCK"))
    except Exception:  # noqa: BLE001
        return -1.0


# wchan 是可读的内核等待点，比"多久没动静"信息量大得多。
_WCHAN_ZH = {
    "futex_do_wait": "等锁/等线程同步（futex）",
    "futex_wait_queue": "等锁/等线程同步（futex）",
    "ep_poll": "等网络事件（epoll）",
    "do_epoll_wait": "等网络事件（epoll）",
    "sk_wait_data": "等 socket 数据（等上游回包）",
    "do_wait": "等子进程结束",
    "wait_woken": "等唤醒",
    "nanosleep": "定时睡眠中",
    "pipe_read": "等管道数据",
    "unix_stream_read_generic": "等本地 socket 数据",
}


def proc_report(pid: int) -> dict:
    """这个进程**现在在干什么**——只读 /proc，不猜时间。

    为什么需要它：判断"是不是卡住了"不能用"多久没有输出"，那是拿时间猜，
    而时间猜不准——一个正在等模型回包的会话和一个真的挂死的会话，从外面看
    都只是"没动静"。能直接读到的事实是：

      state     R 在跑 / S 睡 / D 不可中断 / Z 僵尸 / T 停
      wchan     卡在哪个内核函数（等锁？等网络？等子进程？）
      threads   几个线程
      children  有没有下级在干活（工具调用会 fork 出 bash/python）
      sockets   几条网络连接

    `alive=False` 是**确定事实**（/proc 里没有这个 pid 或已僵尸），
    不是"看起来没反应"。人和排障脚本都该问这个，而不是问"多久没输出"。
    """
    out: dict = {"pid": pid, "alive": False, "state": "", "state_zh": "",
                 "wchan": "", "doing": "", "threads": 0, "children": [],
                 "sockets": 0}
    base = Path("/proc") / str(pid)
    try:
        st = (base / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out                      # /proc 里没有 → 确定已经没了
    for line in st.splitlines():
        if line.startswith("State:"):
            # "State:\tS (sleeping)"
            code = line.split(":", 1)[1].strip().split()[0]
            out["state"] = code
            out["state_zh"] = {"R": "在跑", "S": "睡（等事件）", "D": "不可中断",
                               "Z": "僵尸", "T": "停住",
                               "I": "空闲内核线程"}.get(code, code)
        elif line.startswith("Threads:"):
            try:
                out["threads"] = int(line.split(":", 1)[1].strip())
            except ValueError:  # noqa: swallow（字段坏了不影响其它）
                pass
    if out["state"] in ("Z", ""):
        return out                      # 僵尸等于已经结束，等父进程收尸
    out["alive"] = True
    try:
        w = (base / "wchan").read_text(encoding="utf-8", errors="replace").strip()
        out["wchan"] = w
        out["doing"] = _WCHAN_ZH.get(w, w or "正在用户态执行")
    except OSError:  # noqa: swallow（内核没开 CONFIG_KALLSYMS 时读不到）
        pass
    # 子进程：优先用 task/*/children（内核直接给，不用扫全表）
    kids: list[int] = []
    try:
        for c in (base / "task").iterdir():
            try:
                kids += [int(x) for x in (c / "children").read_text(
                    encoding="utf-8").split()]
            except (OSError, ValueError):  # noqa: swallow（那个 task 目录在扫过的瞬间退场：少报一个子进程，父进程自身的信息仍完整）
                continue
    except OSError:  # noqa: swallow（读不到就不报子进程）
        pass
    for k in kids[:8]:
        cmd = ""
        try:
            cmd = (Path("/proc") / str(k) / "cmdline").read_bytes().replace(
                b"\0", b" ").decode("utf-8", "replace").strip()[:80]
        except OSError:  # noqa: swallow（子进程在读 /proc 途中退出：cmd 留空，pid 照样报出来）
            pass
        out["children"].append({"pid": k, "cmd": cmd})
    try:
        out["sockets"] = sum(1 for f in (base / "fd").iterdir()
                             if os.readlink(f).startswith("socket:"))
    except OSError:  # noqa: swallow（fd 目录读不到）
        pass
    return out


def supervise(cmd: list[str], cwd: Path, env: dict,
              timeout: int = 0, *,
              since: float | None = None,
              session_id: str = "") -> tuple[int, str]:
    """跑一个 hermes 会话，**等内核事件**，并按会话账本判死活。

    以前这里用"窗口内 CPU 太少 / N 秒没有新输出"猜卡死，两个判据都不成立：
    agent 绝大部分时间在等模型，CPU 恒低；而"等慢模型"和"真挂死"从外面
    完全一样。现在把判活交给**会话自己写的状态**（见 `liveness.py`）：

      · `sessions.ended_at`              → 会话结束；
      · `session_turn_leases.holder`     → 这一轮归谁（pid + pidns）；
      · `expires_at`                     → 会话自己写的协议截止时间。

    只有"holder 进程已死 / lease 已过期"才杀——这不是阈值，是会话账本
    已经判定没有合法所有者。`timeout` 只给运维显式强制用（0 = 不设）。

    `since` = 本次启动时间；`session_id` = 续跑时已知的会话 id。两者只用于
    在 lease 还没建立时定位会话，**不参与死活判定**。

    收工期间一个进程都不起：闸门在 `wait_session` 的第一句（全系统唯一的
    fork 点，v2/v3 都走它）。`run_role` 在更外面一层也查同一面旗，为的是
    连模型租约都不占——理由写在那里。
    """
    t0 = since if since is not None else time.time()
    return LIVE.wait_session(
        cmd, cwd, env,
        profile="worker",
        since=t0,
        session_cwd=str(cwd),
        session_id=session_id,
        operator_timeout=timeout,
        log_fn=log,
    )


# 难度 → 能力上限（分数）。真正的档位在 config/model-rank.json 的 difficulty，
# 这里只用于"取更严的那个"。light 的任务用 40 分档的模型写文件足够了，
# 拿 51 分档去写一个 echo 是纯浪费——持续运行靠的就是这种克制。
DIFFICULTY_ORDER = {"light": 0, "normal": 1, "heavy": 2}


def _review_difficulty(task: dict) -> str:
    """审查者用多强的模型。

    下限是 normal：审查是**判断**工作，不是机械活。用一个 20 分的小模型
    去判产物对不对，等于没有检查。所以 light 任务也至少 normal 档审查。
    """
    d = str((task or {}).get("difficulty") or "normal")
    return d if DIFFICULTY_ORDER.get(d, 1) >= 1 else "normal"
MAX_REPLAN = 1
MAX_QUESTIONS = 2
# 任务数上限。**这是规划粒度的上限，不是并发度上限**——并发度由
# capacity.plan_parallelism() 按真实内存/负载算，两者必须解耦。
#
# 原来这里是 `{"T0":1,"T1":1,"T2":5}`：T1 只给 1 个任务，于是规划者
# 再会拆也只能交 1 个，波宽恒为 1、并行收益恒为 0（实测 20 条运行记录
# 任务 id 全是 t1）。拆不拆是**规划质量**问题，能不能同时跑是**硬件**问题，
# 把前者绑死在后者的假设上，等于永久放弃并行。
MAX_TASKS = 8
# T0 原来是 1。后果不是"省事"，是**目标被悄悄缩小**：
# 实测 2026-11-02 01:28，目标写"创建 alpha.md、beta.md、gamma.md 三个文件"，
# T0 上限 1 → 规划者只交了一个任务、write_set 只有 alpha.md，
# beta/gamma 直接消失，而流水线报"全部完成"。
# 一个任务写 3 个互不相关的文件本来就是该拆的形状，上限卡 1 等于逼它合并或截断。
PLAN_CAPS = {"T0": 3, "T1": 5, "T2": MAX_TASKS}
# 波内并发还要受"仓库临界区"约束：同一 topic 只有一个 workspace，
# 合并/建 worktree 必须串行（实测并发 merge 20/20 撞 index.lock）。
# 这不影响并行度，只影响临界区长度——但拆太多小任务会让临界区占比过高。
PLAN_TOO_MANY_WARN = 6

# 角色 → 模型任务类型（planner 与 executor 必须不同家族，见 HANDOFF I5）
TASK_TYPE = {"planner": "research", "executor": "code", "checker": "review"}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write_json(path: Path, obj) -> bool:
    """原子写一个 JSON 产物：tmp + `os.replace`。

    为什么不各处 `write_text`：流水线崩在写的中途会留下**半截 JSON**，
    下一个读者直接抛异常——`verify.json` 坏一行的实测后果是"这条任务
    看起来从没被检查过"。StatePort 已经定了这条规矩，但它只管 `~/life`
    底下的状态；topic 产物在 `~/topics`，所以这里用同一个纪律的本地实现。
    """
    import tempfile
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            Path(tmp).unlink(missing_ok=True)
            raise
        return True
    except Exception:  # noqa: BLE001  # noqa: swallow（产物写不下不该拖垮交付）
        return False


def read_json(path: Path, default=None):
    """容错读一个 JSON 产物：不存在/坏 JSON 都回默认值，不抛。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 = 没有这条记录）
        return {} if default is None else default


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ── 分级 ────────────────────────────────────────────────────
TIER_HINT = {
    "T0": ("改一行", "加注释", "改个错别字", "格式化", "rename"),
    "T2": ("多个文件", "重构", "流水线", "拆分", "迁移", "新增模块", "端到端"),
}


def decide_tier(goal: str, explicit: str = "") -> tuple[str, str]:
    """T0/T1/T2 判定。**外部可显式指定；模糊默认 T1**（规格要求）。

    判据只用目标文本，不看模型——分级是调度参数，不能让 agent 自己声明
    （否则每个任务都会自称 T0 来省审计）。
    """
    if explicit in ("T0", "T1", "T2"):
        return explicit, "外部显式指定"
    g = goal or ""
    for kws in TIER_HINT["T2"]:
        if kws in g:
            return "T2", f"含「{kws}」→ 多文件/结构性改动"
    for kws in TIER_HINT["T0"]:
        if kws in g:
            return "T0", f"含「{kws}」→ 单点小改"
    return "T1", "无明确线索，默认 T1"


# ── 调度（纯函数，实现在 agent_stack/flow/plan_check.py）────────
# 这组函数原来是本文件的 300 行内联实现。搬到 `flow/plan_check.py` 之后
# 这里只做转发：pipeline 与 v3 的 flow 用**同一份**逻辑。
# 不转发的后果是两份实现各自演化——"验证命令恒真"这类判据改一处漏一处，
# 而漏掉的那一处不会让任何测试变红。
from agent_stack.flow import plan_check as _PC  # noqa: E402

norm_rel = _PC.norm_rel
write_set_intersect = _PC.write_set_intersect
toothless_verify = _PC.toothless_verify
goal_uncovered = _PC.goal_uncovered
check_plan = _PC.check_plan
schedule = _PC.schedule
all_succeeded = _PC.all_succeeded
wave_gate = _PC.wave_gate
# 三个名字都留：`_topo_order` 是 v2 测试与调用方用的名字，
# `topo_order` 是 v3 的公开名，`_top_order` 是搬迁时我写错的那个。
# 少任何一个都会 AttributeError——实测 `_topo_order` 一漏，
# test-orchestration / test-plan-roles 直接红。
topo_order = _PC.topo_order
_top_order = _PC.topo_order
_top_order = _PC.topo_order
_topo_order = _PC.topo_order
GATE_RUN = _PC.GATE_RUN
GATE_SKIP_REG = _PC.GATE_SKIP_REG
GATE_SKIP_DEP = _PC.GATE_SKIP_DEP


def ensure_verify(task: dict) -> list[str]:
    """保证这个任务至少有一条能失败的验证命令（实现在 flow/plan_check.py）。"""
    return _PC.ensure_verify(task, log=log)


def ledger_ok(topic: str) -> set[str]:
    """账本里已经 succeeded 的任务 id。

    `schedule()` 的 docstring 一直说"依赖是否满足由 `_topic_ready` 按账本判定"
    —— 但那个函数**从来没有被写出来**（全仓只有那句注释）。
    于是"依赖上一批的任务"在执行循环里一律被当成"依赖未完成"跳过。
    这里补上：跨批依赖只有真的在账本里 succeeded 才算满足。
    """
    try:
        led = TP.ledger_load(topic)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到账本就当没有，不阻断开工）
        return set()
    return {str(k) for k, v in (led.get("tasks") or {}).items()
            if str(v.get("state") or "") == "succeeded"}



# ── 有界并发执行池 ──────────────────────────────────────────
def _load1() -> float:
    """1 分钟平均负载。取不到就按 0 算（宁可多开，不要因为读不到就不开）。"""
    la = PPROC.loadavg()
    return float(la[0]) if la else 0.0


def repo_lock(ws: Path):
    """同一 topic 仓库的临界区（实现在 flow/workspace.py）。

    **不要在这里加 `@contextmanager`**：`_WS.repo_lock` 本身已经是
    上下文管理器，再包一层会让它期望一个生成器，`with repo_lock(...)`
    在进入时抛 "generator didn't yield"。这是搬迁时最容易漏的一处装饰器。
    """
    return _WS.repo_lock(ws)



def _acquire(role: str, inst: str, cls: str, wait_s: float = 30.0) -> bool:
    """抢占一个角色名额，最多等 `wait_s` 秒。

    检查者是**一次 HTTP 审查调用**，不占内存也占不了几秒，但它同样计入
    并发（`role_caps.checker`）。名额满时等一会儿比"直接放行把账记乱"好，
    比"直接失败把任务打回"也好。
    """
    t0 = time.time()
    while True:
        ok, why = SCHED.register(role, inst, "", os.getpid(), cls)
        if ok:
            return True
        if time.time() - t0 >= wait_s:
            log(f"  ! {role} 名额等待 {wait_s:.0f}s 未果（{why}），先跑再说")
            return False
        time.sleep(1.0)


# 内存不够时等多久。等的是"别的会话退出、page cache 回收"，
# 不是等一个永远不会来的东西：超时就暂缓（blocked + 账本 paused），下次续跑。
MEM_WAIT_S = 180
MEM_POLL_S = 15


def _parallel_now(requested: int, wave_width: int) -> tuple[int, str]:
    """按**当前**资源算这一次能开几个。requested<=0 表示自动。"""
    req = int(requested or 0)
    return plan_parallelism(
        99 if req <= 0 else req, wave_width,
        SCHED.mem_available_mb(), os.cpu_count() or 1, _load1())


def _wait_for_mem(requested: int, wave_width: int,
                  budget_s: float = MEM_WAIT_S) -> tuple[int, str]:
    """内存装不下就等一会儿再算。返回 (n, 理由)，n=0 表示等满了还是装不下。"""
    t0 = time.time()
    n, why = _parallel_now(requested, wave_width)
    while n <= 0 and time.time() - t0 < budget_s:
        log(f"  ⏳ 内存不足（{why}），{MEM_POLL_S}s 后重算"
            f"（已等 {int(time.time() - t0)}s / {int(budget_s)}s）")
        time.sleep(MEM_POLL_S)
        n, why = _parallel_now(requested, wave_width)
    return n, why


# 单次准入最多等多久。等的是"别的会话退出"，不是等一个不会来的东西。
ADMIT_WAIT_S = 60


def _recent_brief(results: dict[str, dict], limit: int = 8) -> list[dict]:
    """给调度顾问的近期结果摘要。只给状态与一句原因，不给完整报告。"""
    rows = list(results.values())[-limit:]
    return [{"id": str(r.get("id") or ""),
             "state": str(r.get("state") or ""),
             "note": str(r.get("note") or "")[:140]} for r in rows]


def run_pool(items: list[dict], worker, max_workers: int = 1,
             log_fn=None, satisfied: set[str] | None = None,
             ) -> dict[str, dict]:
    """把任务放进队列，按 `max_workers` **有界并发**跑完。返回 {id: 结果}。

    为什么不是"分波"：分波是**静态**的——先把所有能同波的一次性扔出去，
    然后等最慢的那个。波内有一个任务跑了 20 分钟，同波其余线程全在空转等它，
    后面波次的任务明明没有依赖也上不来。这里换成**队列 + 补位**：
    完成一个立刻从队列里取下一个能跑的，吞吐由"最慢的一个"决定变成
    "平均一个"决定。

    三条规则：

    1. **依赖满足才派发**（`satisfied` = 本池已成功的 + 账本里已 succeeded 的）。
    2. **依赖确定失败/阻塞 → 本任务直接判 blocked**，不占线程、不留悬空。
    3. **成环或永远等不到的依赖 → 判 blocked 并退出**，不许挂死。

    `worker(item)` 在**工作线程**里跑，必须返回含 `state` 的 dict；
    抛异常会被收敛成 failed（线程里的异常不能污染调度循环）。

    这个函数不碰账本、不写日志文件：所有副作用都在 worker 里，
    所以可以用假 worker 精确测并发上限、补位、依赖阻塞。
    """
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    log_fn = log_fn or log
    ids = {str(t.get("id") or "") for t in items}
    ok: set[str] = set(satisfied or ())
    blocked: set[str] = set()
    results: dict[str, dict] = {}
    pending = list(items)
    running: dict = {}
    max_workers = int(max_workers)
    if max_workers < 1:
        # 不许悄悄变成 1：并行度是算出来的，不是兜出来的。
        # 调用方拿到 0 就该等资源或暂缓，而不是在这里被"帮忙"开一个。
        raise ValueError(f"max_workers={max_workers}，0 个线程不该进来派发")

    def _record(item: dict, res: dict) -> None:
        tid = str(item.get("id") or "")
        res.setdefault("id", tid)
        results[tid] = res
        if res.get("state") == "succeeded":
            ok.add(tid)
        else:
            blocked.add(tid)

    pool = ThreadPoolExecutor(max_workers=max_workers,
                              thread_name_prefix="pool")
    try:
        while pending or running:
            # ── 派发：把能跑的都塞进池子，直到达到并发上限 ──
            # 收工时**一个都不再起**，并且**剩下的一律不记账**：它们在账本里
            # 还是 pending，下一班进程照常重跑。走到底下的 blocked 分支会把
            # 一次计划内的重启写成"依赖成环或永远不满足"——那是给运维看的
            # 假结论，而且本 topic 的续跑判据从此等不到 succeeded。
            stopping = SHUTDOWN.requested()
            moved = True
            while (not stopping and len(running) < max_workers and moved):
                moved = False
                for i, it in enumerate(pending):
                    tid = str(it.get("id") or "")
                    missing = [str(d) for d in (it.get("depends_on") or [])
                               if str(d) not in ok]
                    if not missing:
                        pending.pop(i)
                        running[pool.submit(worker, it)] = it
                        moved = True
                        break
                    # 依赖里只要有一个已经确定失败/阻塞，本任务立刻判 blocked：
                    # 继续等一个永远不会成功的依赖，就是把它挂在队列里占位。
                    if any(d in blocked for d in missing):
                        pending.pop(i)
                        _record(it, {"id": tid, "state": "blocked", "rounds": 0,
                                     "duration": 0.0,
                                     "note": f"依赖未完成：{', '.join(missing[:3])}"})
                        log_fn(f"  · {tid} 跳过：依赖未完成（{', '.join(missing[:3])}）")
                        moved = True
                        break

            if not running:
                if stopping:
                    log_fn(f"  ⇢ 停止中：本池不再派发，剩余 {len(pending)} 个任务"
                           f"原样留在账本里（下一班重跑）")
                    break
                # 没有在跑的，也派发不出去：剩下的依赖要么成环，要么永远不满足。
                # **必须在这里把它们标 blocked 并退出**，否则 while 永远转。
                for it in list(pending):
                    tid = str(it.get("id") or "")
                    _record(it, {"id": tid, "state": "blocked", "rounds": 0,
                                 "duration": 0.0,
                                 "note": "依赖成环或永远不满足，无法派发"})
                    log_fn(f"  · {tid} 跳过：依赖成环或永远不满足")
                pending.clear()
                break

            done, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for fut in done:
                it = running.pop(fut)
                tid = str(it.get("id") or "")
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001  线程异常必须收敛
                    res = {"id": tid, "state": "failed", "rounds": 0,
                           "duration": 0.0,
                           "note": f"执行线程异常：{type(exc).__name__}: {exc}"}
                    log_fn(f"  ✗ {tid} 执行线程异常：{type(exc).__name__}")
                if not isinstance(res, dict):
                    res = {"id": tid, "state": "failed", "rounds": 0,
                           "duration": 0.0, "note": f"worker 返回了 {type(res).__name__}"}
                _record(it, res)
    finally:
        pool.shutdown(wait=True)
    return results


# ── 账本 / 进度 ──────────────────────────────────────────────
def progress(topic: str, rec: dict) -> None:
    p = TOPICS / topic / "progress.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), **rec}, ensure_ascii=False) + "\n")


def _dbs() -> list[Path]:
    """所有可能记会话的 state.db。

    **必须包含 profile 的库**：pipeline 用 `--profile worker` 起会话，
    这些会话记在 `~/.hermes/profiles/worker/state.db`，不在主库里。
    实测踩过：只读主库，token 恒为 0。
    """
    out = [HOME / ".hermes" / "state.db"]
    prof = HOME / ".hermes" / "profiles"
    if prof.is_dir():
        out += sorted(p / "state.db" for p in prof.iterdir() if (p / "state.db").exists())
    return [p for p in out if p.exists()]


def token_mark() -> dict:
    """记每库的 rowid 水位。**必须按库分别记**。

    踩过两次：
      1. 用 `sessions.started_at >= ts` → 恒为 0（时间字段不可靠）
      2. 只读主库 → 恒为 0（pipeline 用 --profile worker，会话在 worker 库里）
      3. 读所有库但 profile 库用 `rowid > 0` → 把全部历史算进来（1.2M input）
    现在按库记水位，只算"本次运行期间新增的行"。
    """
    out: dict[str, int] = {}
    for db in _dbs():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute("select coalesce(max(rowid),0) from sessions").fetchone()
            c.close()
            out[str(db)] = int(r[0])
        except Exception:  # noqa: BLE001
            out[str(db)] = 0
    return out


def tokens_since_mark(mark: dict) -> dict:
    agg = {"input": 0, "output": 0, "calls": 0}
    if not isinstance(mark, dict):
        return agg
    for db in _dbs():
        base = int(mark.get(str(db), 0))
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute(
                "select coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0), "
                "coalesce(sum(api_call_count),0) from sessions where rowid > ?",
                (base,)).fetchone()
            c.close()
            agg["input"] += int(r[0])
            agg["output"] += int(r[1])
            agg["calls"] += int(r[2])
        except Exception:  # noqa: BLE001  # noqa: swallow（某个会话库查不动就跳过它，token 汇总少算这个库）
            continue
    return agg


def tokens_since(ts: float) -> dict:
    """从 state.db 取 ts 之后开始的会话的 token 用量。

    为什么不从 hermes 输出里读：`-z` 不打印用量。state.db 是唯一事实来源。
    """
    db = HOME / ".hermes" / "state.db"
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        r = c.execute("select coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0), "
                      "coalesce(sum(api_call_count),0) from sessions where started_at >= ?",
                      (ts,)).fetchone()
        c.close()
        return {"input": int(r[0]), "output": int(r[1]), "calls": int(r[2])}
    except Exception:  # noqa: BLE001
        return {"input": 0, "output": 0, "calls": 0}


# ── 工具集（agent 的"能力"，与模型无关）────────────────────
#
# 2026-11-02：**能力定义搬到了 `agent_stack.core.capabilities`**。
#
# 原来这里有一张 ROLE_TOOLSETS 表：executor 只有 terminal,file,skills，
# planner 多 web/search，checker/scribe 掉进 DEFAULT，**没有 explorer**。
# 那张表和 life.py 的 ROLE_SESSIONS 各自描述同一件事，结果同一角色在两条
# 线上能力不同，加角色要改三处。现在只有一份注册表：所有角色默认同一套
# 完整工具集，差异只在提示词与 life 的可写目录。
#
# 这里保留 `role_toolsets` 这个名字：测试和 bridge 的注释都按它写，
# 换名只会制造无谓的改动面。实现直接转调注册表。
# （不再保留模块级 `ROLE_TOOLSETS` 快照：那是第二份口径，会和管理者的
#   只读工具集打架——`CAP.role_toolsets("manager")` 才是唯一答案。）


def role_toolsets(role: str) -> str:
    """这个角色能用的工具集。环境变量优先（运维可现场调）。"""
    return CAP.role_toolsets(role)


# T0 要不要跳过检查者。**2026-11-02 起不跳了。**
#
# 原来 T0（"改一个文件的琐事"）直接判 ok，理由是省一次模型调用。
# 但"这次改动小"恰恰是最容易被放过的那种理由——小改动一样能把东西改坏，
# 而且 T0 的验证命令往往只有 `test -s <file>`，一旦产物内容不对，
# **没有任何环节会看它一眼**。多一次盲审（几秒、几百 token）换
# "每一道闸都真的有人查"，这个账划算。想临时恢复旧行为：设 True。
SKIP_CHECK_T0 = False


# ── 会话记忆 ────────────────────────────────────────────────
# 会话 id 记在 `topics/<topic>/sessions.json`，**只追加、永不删除**。
#
# 为什么必须落盘：hermes 的会话本身就是持久的（`~/.hermes/profiles/worker/
# state.db`，实测已累积 367 条），缺的不是存储，而是**"这个 topic 的这个角色
# 上次用的是哪一条"**。没有这张表，重启后只能 `--resume latest`——那是全局
# 最新的会话，不是这个 topic 的，等于把别人的上下文续上。
#
# 粒度是 `role:任务id`，不是"一个 topic 一条"：
# hermes 每个会话有**轮次租约**（`session_turn_leases`，跨进程互斥），
# 两个并发任务共用一条会话会被串行化，并行就没了。所以并行的前提是
# 每条会话只有一个使用者；而"同一个任务的返工"仍然回到同一条会话，
# 这正是"打回后回到该 agent 的进程"要的效果。
SESSIONS_FILE = "sessions.json"


def session_key(role: str, tid: str = "") -> str:
    """会话键。有任务 id 就按任务隔离（并发安全），否则按角色。"""
    return f"{role}:{tid}" if tid else role


def _sessions_port() -> PSTATE.JsonState:
    """会话表的读写端口。每次现建：测试会改 `TOPICS`，不能缓存住根目录。"""
    return PSTATE.JsonState(TOPICS)


@contextlib.contextmanager
def _locked_json(name: str, default: dict):
    """读—改—写一个 JSON（走 StatePort），全程 flock。

    多个执行线程会同时记会话 id，没有锁就会互相覆盖（丢一条 = 下次重开
    一个新会话，记忆断掉）。原子写由 StatePort 保证，这里只负责**互斥**。
    """
    port = _sessions_port()
    p = port.path(name)
    with open(p.with_suffix(p.suffix + ".lock"), "a+") as fh:
        FILELOCK.lock(fh, exclusive=True)
        try:
            d = port.read(name, None) or default
            yield d
            port.write(name, d)
        finally:
            FILELOCK.unlock(fh)


def sessions_load(topic: str) -> dict:
    return _sessions_port().read(f"{topic}/{SESSIONS_FILE}",
                                 {"version": 1, "sessions": {}})


def session_get(topic: str, key: str) -> str:
    """这个键**最近一次**用的会话 id（没有就空串）。"""
    hist = (sessions_load(topic).get("sessions") or {}).get(key) or []
    return str(hist[-1].get("id") or "") if hist else ""


def session_record(topic: str, key: str, sid: str, model: str = "",
                   note: str = "") -> None:
    """记一条会话 id。**只追加，不删除历史**——记忆断了要能往回找。"""
    if not sid:
        return
    with _locked_json(f"{topic}/{SESSIONS_FILE}",
                      {"version": 1, "sessions": {}}) as d:
        hist = d.setdefault("sessions", {}).setdefault(key, [])
        if hist and hist[-1].get("id") == sid:
            return                      # 同一个会话，不重复记
        hist.append({"id": sid, "model": model, "note": note, "at": now()})


def latest_session_id(since: float, cwd: str = "") -> str:
    """`since` 之后启动、且工作目录是 `cwd` 的会话 id。

    会话 id 不从 stdout 抓（oneshot 模式不打印），从 state.db 里取：
    这是"这一轮到底用了哪条会话"的唯一可靠来源，也是断点续跑的依据。
    """
    best, best_ts = "", 0.0
    # cwd 用 realpath：hermes 记的是它自己解析后的绝对路径，
    # 符号链接/相对路径会匹配不上，结果就是"永远记不到会话"。
    if cwd:
        cwd = os.path.realpath(cwd)
    q = ("select id, started_at from sessions where started_at >= ?"
         + (" and cwd = ?" if cwd else "")
         + " order by started_at desc limit 1")
    args = (since - 2, cwd) if cwd else (since - 2,)
    # **只查 worker 库**：run_role 固定用 `--profile worker`，会话记在
    # profiles/worker/state.db。去主库里捞可能捞到别的 profile 的会话 id，
    # `--profile worker --resume <它>` 必然失败，白跑一次回退。
    _wdb = HOME / ".hermes" / "profiles" / "worker" / "state.db"
    for db in ([_wdb] if _wdb.exists() else _dbs()):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = c.execute(q, args).fetchone()
            c.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（某个 profile 的库读不了，换下一个）
            continue
        if row and float(row[1] or 0) > best_ts:
            best, best_ts = str(row[0]), float(row[1] or 0)
    return best


# ── 模型调用 ────────────────────────────────────────────────
# `_looks_like_resume_failure` 已收编到 agents/session.py（唯一出处），
# 见顶部导入。措辞清单改那里，这里不再有第二份。

def run_role(role: str, prompt: str, cwd: Path, timeout: int | None = 0,
             lite: bool = False, difficulty: str = "normal",
             log_fn=None, session: tuple[str, str] | None = None,
             inst: str = "") -> tuple[int, str, str]:
    """起一个 hermes 会话扮演某个角色。**一次性，不常驻。**

    `timeout=None` / 0 = 不设墙钟上限（见 scheduler.task_budget 的说明）。
    不设上限时**不靠砍时间**，而是由 `liveness` 读会话账本：
    ended_at / lease holder 死活 / lease 协议到期，只有后两者才杀。

    返回 `(rc, out, used_model)`。**必须把实际模型带出来**：盲审要排除
    "执行者家族"，而执行模型是 `LLM.acquire()` 在函数内部挑的（可能因
    额度/并发轮转到别的模型），调用方手里那个 `pick_model("code")` 只是
    一次独立挑选，两者完全可能不是同一个——按错的家族排除，等于没排除。
    """
    # **停止中不起会话，而且要在占模型租约之前就知道。** 通路层
    # `liveness.wait_session` 也查同一面旗，但那已经太晚：下面这两件事都会
    # 在收工时白做——
    #   · `LLM.acquire()` 占住一个模型租约，还要靠心跳线程续；
    #   · 结尾的 `report_failure(model, "gateway", out)` 会把"被闸门拦下"
    #     记成"这家网关挂了"。一次计划内的重启就能把两个健康模型打进冷却，
    #     下一班进程开局就没额度——v3 同一教训见 `agents/session.py:run`。
    if SHUTDOWN.requested():
        return (SHUTDOWN.STOPPED_RC,
                f"停止中：不起 {role} 会话（{SHUTDOWN.reason()}）", "")

    sysmsg = CAP.role_prompt(role, STACK)
    full = (f"{sysmsg}\n\n---\n\n{prompt}" if sysmsg else prompt)

    # 会话记忆：`session=(topic, key)` 时，有记录就续上上次那条会话。
    #
    # 续上的会话里**已经有角色提示词**了，所以只发任务本体——再塞一遍
    # 等于每轮都把 838 字节的角色说明重复一次，既挤上下文又和
    # "接着上次的活干"这个语义冲突。
    topic_k, skey = (session if session else ("", ""))
    resume_id = session_get(topic_k, skey) if session else ""
    if resume_id:
        log(f"  · {role} 续会话 {resume_id}")
    t_start = time.time()

    def _build(use_resume: str) -> list[str]:
        # 工具集按**角色**给（能力），不按 lite 给（省钱）。
        # lite 现在只影响别的东西，不再砍能力——见 ROLE_TOOLSETS 的说明。
        c = [str(HERMES), "--profile", "worker", "-t", role_toolsets(role)]
        if use_resume:
            # --no-restore-cwd：会话里记的 cwd 是上一轮的 worktree，
            # 而 worktree 每轮都会被重建。不关掉恢复，hermes 会 cd 到
            # 一个可能已经不存在的目录。
            c += ["--resume", use_resume, "--no-restore-cwd"]
        c += ["-z", (prompt if use_resume else full)]
        if model:
            c += ["-m", model]
            # **必须带 --provider**：不带的话 hermes 会把模型名发给它的默认
            # provider（nous），nous 不认识 llmhub 的模型名 → 先失败再回退，
            # 白等一轮（实测 gpt-oss-120b 不带 provider 12.75s / 带 12.12s）。
            if hp:
                c += ["--provider", hp]
        return c

    # 模型从**调用策略**取，不再让 profile 默认值决定。
    # 不传 -m 的话，planner/executor 全都用 profile 默认模型——策略被绕过，
    # "并发 agent 用不同模型"就成了一句空话。
    #
    # 限定 provider="gateway"：`hermes -m` 只把它自己配置的那个网关当上游，
    # 传 AMD 的模型名会直接失败。AMD 只走直连 HTTP 的 review/complete。
    # 租约键必须**每个执行实例一个**。
    #
    # 原来只按 `role#pid` 记：同一个进程里跑两个执行者线程时，两边的
    # hold_key 完全相同，`acquire(hold=True)` 会把它们当成同一个占用者，
    # 于是两个并发执行者拿到**同一个模型**——直接违反 I8（每模型并发 ≤1）。
    hold_key = f"{role}#{os.getpid()}#{inst or skey or ''}"
    model = ""
    hp = ""
    try:
        # affinity 只在**同一任务/会话槽**内有效：v2 的 `skey` 就是任务槽。
        # 不写 `role:{role}`——那会让一个项目里的选择变成所有项目的默认首选。
        # hermes_only：只从"hermes 认识的供应商"里选（llmhub / nous）。
        # AMD 是直连，`hermes -m` 发不到它。
        _aff = f"v2:{role}:{skey}" if skey else ""
        e = LLM.acquire(hold_key, difficulty=difficulty,
                        affinity=_aff, hermes_only=True)
        model = str((e or {}).get("model") or "")
        hp = LLM.providers.hermes_provider_of(model) if model else ""
        if not model:
            # 并发高 / 额度耗尽时可能一条都拿不到。退回 profile 默认模型
            # 意味着**多个会话可能撞同一个模型**（违反 I8 每模型并发 ≤1）。
            # 不拦，但必须喊出来——静默降级会让"为什么突然变慢/变差"无从查起。
            log("  ! 没拿到可独占的模型，退回 profile 默认（I8 可能被打破）")
    except Exception as exc:  # noqa: BLE001
        # **不能静默**。第一版这里是 `except: pass`，结果 llm.acquire 的签名
        # 少了 provider 参数抛 TypeError，被吞掉 → 悄悄退回 profile 默认模型，
        # 日志里一个字都没有：看起来"策略生效了"，其实完全没走。
        log(f"  ! 取模型失败，退回 profile 默认：{type(exc).__name__}: {exc}")
        model = ""
    if model and log_fn:
        # 把"这轮用了哪个模型"打出来。没有这行日志，事后无法回答
        # "为什么这次这么慢/这么快"——而答案往往就是模型档位不同。
        log_fn(f"  · {role} 用 {model}（难度 {difficulty}）")

    # 注入供应商密钥（hermes 的自定义 provider 用 key_env 声明从哪个
    # 环境变量读密钥）。不带的话 provider 在、密钥空 → hermes 静默回退到
    # 别家，看起来成功其实没走这家。
    # PYTHONUNBUFFERED 仍然给：输出是最后一次性读的，但进程若被 orphaned
    # 杀掉，未 flush 的缓冲会连同证据一起丢——排查时看不到它死前做到哪。
    env = {**os.environ, "PYTHONUNBUFFERED": "1",
           "AGENT_STACK_DEPTH": "1", "AGENT_STACK_SELF": role,
           **LLM.providers.hermes_env()}

    # 心跳：会话在跑就每 30 秒续一次租约。不续的话 2 分钟就被回收，
    # 另一个 agent 会拿到同一个模型——那正是"并发用不同模型"要避免的。
    # 反过来，会话停了这个线程也跟着停，租约自动过期，
    # **优质模型不会被一个不干活的会话长期占着**。
    stop_hb = threading.Event()

    def _heartbeat() -> None:
        while not stop_hb.wait(LLM.policy.HOLD_HEARTBEAT):
            try:
                if not LLM.renew(hold_key):
                    return          # 租约已被回收，不用再续
            except Exception as exc:  # noqa: BLE001
                log(f"  ! 模型租约续租失败，下一轮（{LLM.policy.HOLD_HEARTBEAT}s）"
                    f"再试；连续失败会让租约过期、这个模型被别的会话分走："
                    f"{type(exc).__name__}: {exc}")

    hb = threading.Thread(target=_heartbeat, daemon=True)
    if model:
        hb.start()
    try:
        # 会话账本判死活：ended 才结束，orphaned 才杀，跑得久不杀。
        rc, out = supervise(_build(resume_id), cwd, env, timeout=(timeout or 0),
                            since=t_start, session_id=resume_id)
        # 续不上就**换新会话重跑一次**，而不是让整个任务失败。
        # 会话可能被 prune、profile 换库、或 id 属于另一个 profile；
        # 这些都不是任务的错，记忆断了不该等于活干不成。
        if resume_id and rc != 0 and _looks_like_resume_failure(out):
            log(f"  ! 会话 {resume_id} 续不上（{out.strip()[:80]}），改用新会话重跑")
            t_retry = time.time()
            rc, out = supervise(_build(""), cwd, env, timeout=(timeout or 0),
                                since=t_retry, session_id="")
            resume_id = ""
        if rc != 0 and model:
            LLM.report_failure(model, "gateway", out[:200])
        # 记下这一轮真正用的会话 id：下次（含返工、含重启续跑）从这里续。
        if session:
            sid = latest_session_id(t_start, str(cwd))
            if sid:
                session_record(topic_k, skey, sid, model,
                               "resumed" if resume_id else "new")
        return rc, out, model
    except Exception as exc:  # noqa: BLE001
        # 异常也要把**已经挑到的模型**带出去：这一轮可能确实是它跑的，
        # 盲审仍要避开它的家族。
        return 1, f"{type(exc).__name__}: {exc}", model
    finally:
        stop_hb.set()
        try:
            LLM.release(hold_key)
        except Exception:  # noqa: BLE001  # noqa: swallow（下次 _prune 回收）
            pass


def pick_model(task_type: str, exclude_family: str = "") -> str:
    """按任务类型挑模型；审查者必须与实现者不同家族（HANDOFF I5）。

    原来是 subprocess 调 model-allocator 再用正则解析它的文本输出——
    两个模块之间的契约是一行人类可读的表格。改一下打印格式，选模型就
    静默失效，而且不会让任何测试变红（只会让盲审偶尔同家族，判分虚高）。
    现在走 agent_stack.llm：契约是 models.json 里的数据。
    """
    return LLM.pick(task_type, exclude_family)


# ── 规划 ────────────────────────────────────────────────────
PLAN_SCHEMA = """只输出 JSON：{"mode":"research|build|mixed","tasks":[{"id":"t1",
"role":"planner|executor|explorer|checker|scribe","goal":"...",
"write_set":["要**修改/新建**的相对路径"],"read_set":["要**读但不要改**的相对路径"],
"verify_commands":["命令"],"depends_on":[],"difficulty":"light|normal|heavy",
"priority":5}]}

**mode 与 role 由你决定，不由控制面硬塞：**
- `mode` 是这次 topic 的整体形态：research（调研）/ build（做东西）/ mixed（先调研再动手）。
- `role` 是这个任务由谁做。缺省 executor；查资料、读代码、写调研报告用 explorer；
  整理多来源材料用 scribe；只做审查、产出审查意见用 checker；规划本身用 planner。
- **顺序由你决定**：`depends_on` 就是硬顺序。调研型 topic 就该先由 explorer 深挖，
  不要为了"流水线看起来完整"硬塞一个 executor。

**priority（0–9，缺省 5）是你给的“执行优先级”，不是依赖：**
- 它只在**依赖都已满足、写集互不相交**的任务之间决定谁先拿线程和模型额度。
- 关键路径（它失败/延后会挡住更多后续）、风险最高的验证、必须先看到结果才能继续的
  任务给 7–9；可后置的整理、补充说明给 1–3；普通实现给 5。
- 它**不能替代 `depends_on`**：真正有先后依赖必须写依赖，靠 priority 抢顺序是错的。
- 同分按你输出的任务顺序执行，所以列表顺序也请按重要性排。

**write_set 与 read_set 必须分开，这条很重要：**
- `write_set` 只放**会动**的文件（新建或修改）。执行者只能改这些，改别的会被判越界。
- `read_set` 放**只读**的文件（分析、参考、要照着写的对象）。
- 只做分析、不改代码的任务，`write_set` 只放产出物（比如报告），
  被分析的源码全部放 `read_set`。
- 把只读文件塞进 `write_set` 的后果：一是被冻结区闸门整体拦死
  （系统自保文件不可改），二是执行者被允许去改它本来只该读的文件。

**每个任务必须标 difficulty**——它决定用多强的模型执行，直接影响额度消耗：
- light  ：机械活。写一个新文件、改一处配置值、格式转换、跑一条已知命令。
- normal ：一般实现。要读懂现有代码再改，或要处理几个分支。
- heavy  ：复杂推理。架构设计、多文件联动、算法实现、跨模块重构。

判定口径：**按"这件事最难的那一步"算**，不是按平均。
标大了浪费额度（用 51 分的模型写一个 echo）；标小了会返工（更贵）。
任务拆得越细，越容易落在 light——这正是拆细的意义。"""


# 调研 / 建设 / 混合三种形态的硬规则。
#
# 为什么要把 mode 写进计划而不是留在控制面：用户要的是"整个顺序链条由
# agents 自己按 topic 决定"。控制面只该保留两条不可协商的边界——
# **每个任务必须验证**、**合并前必须跨家族盲审**；"该谁做、先后怎么排"
# 属于任务图本身，必须由 planner 给出。
MODE_RULES = """## 形态规则（先定 mode，再排任务图）

### mode=research（调研 / 分析）
用户要的是**结论**，不是产品代码。这时：
- 主要角色是 **explorer**，2–4 个任务，每个只回答一个子问题
  （例如"现状是什么 / 瓶颈在哪 / 有哪些现成方案"）。
- `write_set` **只放报告**：`docs/research/<topic>-<slug>.md`，一任务一份，
  互不相交；被调研的源码全部进 `read_set`，**不要**改它们。
- `verify_commands` 至少一条是**内容检查**，不能只写 `test -s`：
  例如 `grep -q '^## 结论' docs/research/x.md`
  或 `grep -q '<报告里必须出现的一个具体事实>' docs/research/x.md`。
- 任务可以并行（互不依赖）；需要汇总时再加一个 scribe 任务，
  `depends_on` 指向各 explorer 任务，把多份报告合成一份。

### mode=build（做东西）
- 以 **executor** 为主，沿用下面的拆任务纪律。
- 需要先摸清现状的，可以把"读代码"单独交给 explorer，并让 executor
  `depends_on` 它；但不要为了凑角色而拆。

### mode=mixed（先调研再动手）
- 先 explorer（可并行）产出事实与方案，再 executor 按 `depends_on` 落地。
- 依赖写清楚：executor 必须依赖它真正需要的那份 explorer 报告。
- 不要把"调研"和"实现"塞进同一个任务——那会让一次失败同时毁掉两件事。

**顺序由你决定。** 控制面不会替你插入角色，也不会按固定顺序排；它只检查
每个任务有没有可失败的验证、以及合并前有没有盲审。"""


# 拆任务的纪律。**这是并行度的唯一来源**：波次调度只能把"本来就独立"的
# 任务放进同一波，它不能替规划者创造独立性。所以规则必须写进提示词，
# 而不是等 schedule() 去猜。
DECOMPOSE_RULES = """## 拆任务纪律（先读，再输出 JSON）

1. **一个任务 = 一个可独立验证的产物**。产物是文件或命令结果，不是"阶段"
   （"设计"不是任务，"写出 docs/DESIGN.md 含三节"才是）。
2. **独立性优先**：两个任务如果 ① 改的文件不重叠 ② 谁也不需要先看到对方的产物，
   就**必须拆成两个并列任务**（`depends_on` 留空）。这是唯一能并行的形状。
3. **只有"后一步必须读前一步的产物"才写 `depends_on`**。不要因为"逻辑上先后"
   就加依赖——多加一条依赖就少一份并行。
4. `write_set` 尽量互不相交。**交集只允许出现在有 `depends_on` 的任务之间**。
5. `verify_commands` **只验证本任务的产物**，绝对不要写全量回归
   （如 `python3 tests/test-core.py`、`pytest`）。并行时每个任务都跑全量，
   机器会被自己的验证压垮，而且会把别人的中间状态当成自己的失败。
6. `id` 按依赖顺序编号 `t1..tN`（依赖在前）。
7. **不要为了凑数把同一件事切成几段**。拆出来的每个任务都必须是
   "另一个执行者拿着任务书就能独立完成"的；切不动的就保持一个。
8. **宁少勿假**：拿不准是否独立时，标 `depends_on`（串行只是慢，错并行会冲突）。
9. **拆得开才拆，拆不开就交 1 个。** 目标本身是原子的就只交一个任务：
   问「1+1 等于几」、改一个常量、读一个文件回答一个问题、跑一条已知命令——
   这些拆成两半只会多一次合并和两次会话开销，不会更快。
   并行度会随任务数自然变成 1，**不需要为凑数制造任务**。
9b. **但"新建 3 个互不相关的文件"不是原子目标。** 这是最常被合并错的一种：
   一个任务 write_set 里塞 3 个文件，等于让一个执行者串行写 3 次，
   而机器本来能同时开 3 个会话。判据同第 2 条——**改的文件不重叠且互不依赖
   就必须拆**。每个任务只验证自己那个文件，不要写跨文件的验证命令。
10. 判断口径只有一句：**"这两件事能不能由两个执行者同时做完、谁也不等谁？"**
    能 → 拆成并列；不能 → 合并或标 `depends_on`。
    任务数上限只是防呆，不是指标；**拆几个与机器性能无关**。"""


# ── 阶段 A：目标发现与评估（规格 §二.1）─────────────────────────
ASSESS_SCHEMA = """只输出 JSON：{"worth_doing":true,"reason":"一句话理由",
"reuse":["可复用的现有能力（skill 名或脚本名）"],"overlaps":["重叠的已有 topic"],
"risks":["风险"],"recommended_tier":"T0|T1|T2"}"""


def explorer_insights(limit: int = 5) -> list[str]:
    """探索者最近的新认识（好奇写进 life/knowledge 的标题）。

    为什么要接进规划：好奇的价值不是"存了一堆 md"，而是**改变下一次做法**。
    不接的话，探索和执行是两个互不相干的循环——一个在写笔记，一个在干活，
    而"系统在自我进化"就成了一句空话。
    """
    out: list[str] = []
    kdir = HOME / "life" / "knowledge"
    try:
        files = sorted(kdir.glob("*.md"), key=lambda x: x.stat().st_mtime)[-limit:]
    except Exception:  # noqa: BLE001  # noqa: swallow（没有知识目录就少给点上下文）
        return out
    for p in files:
        try:
            title = ""
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("#"):
                    title = line.lstrip("# ").strip()
                    break
            out.append((title or p.stem)[:90])
        except Exception:  # noqa: BLE001  # noqa: swallow（这个 topic 的标题读不出就不进候选清单，少一个例子不影响判断）
            continue
    return out


def assess_prompt(goal: str, tier: str, topics: list[str], skills: list[str],
                  scripts: list[str], insights: list[str] | None = None) -> str:
    """阶段 A 的提示词（纯函数，可单测）。"""
    prompt = (
        "你是规划者的**第一阶段**：只判断值不值得做、有没有现成的东西可用，"
        "**不要**在这一步拆任务。\n\n"
        f"目标：{goal}\n分级：{tier}\n\n"
        f"现有 topic：{', '.join(topics) or '（无）'}\n"
        f"已有 skills：{', '.join(skills) or '（无）'}\n"
        f"仓库脚本：{', '.join(scripts) or '（无）'}\n")
    if insights:
        prompt += ("\n探索者最近的新认识（可能改变做法，别当背景板）：\n"
                   + "\n".join(f"- {x}" for x in insights) + "\n"
                   "如果目标与其中某条相关，在 reason 里说明它怎么影响了做法；"
                   "如果这些认识说明原目标方向就不对，worth_doing 可以判 false。\n")
    prompt += (
        "\n判定口径：\n"
        "- worth_doing=false 仅当：目标已被现有能力覆盖 / 与已有 topic 重复 / "
        "信息不足无法开工 / 明显超出 4GB 设备能力。**不要因为任务大就判 false**。\n"
        "- reuse 写具体名字（skill 名或脚本文件名），没有就空数组。\n"
        "- overlaps 写重叠的 topic 名，没有就空数组。\n\n" + ASSESS_SCHEMA)
    return prompt


def assess(topic: str, goal: str, tier: str) -> dict | None:
    """阶段 A：这个任务值得做吗？有没有现成的东西能复用？

    规格 §二.1 要求 Agent 1 分两阶段（目标发现与评估 / 任务规划与分配），
    并警告"若所有任务最终都由 Agent 1 亲自搜索、写代码、检查、汇总，
    系统会退化成'带很多子工具的单 Agent'"。

    原来 pipeline 的规划提示词直接就是"给我任务列表"——**阶段 A 整个缺失**，
    等于把"值不值得做"这个判断交给了用户。这里补上。

    产出写 topics/<t>/assessment.json，可审计、可回看。
    T0 跳过（改一个文件级别的琐事，不值得多一次模型调用）。
    模型不可用时返回 None，**不阻断**主流程：评估是增益，不是门槛。
    """
    try:
        topics = [p.name for p in sorted(TOPICS.iterdir()) if p.is_dir()][:20]
    except Exception:  # noqa: BLE001  # noqa: swallow（拿不到就少给点上下文）
        topics = []
    try:
        skills = [p.name for p in sorted((STACK / "skills").iterdir())
                  if p.is_dir()][:20]
    except Exception:  # noqa: BLE001  # noqa: swallow（同上）
        skills = []
    scripts = [p.name for p in sorted((STACK / "scripts").glob("*.py"))][:25]

    prompt = assess_prompt(goal, tier, topics, skills, scripts,
                           explorer_insights())

    # 阶段 A 的本质是"读材料 → 出一个 JSON"，**不需要工具，也不需要会话**。
    #
    # 原来这里起一整个 hermes 会话（run_role("planner", timeout=0)）。
    # 实测 2026-11-01 23:13 那一轮：光这一步花了 **10 分 35 秒**
    # （23:13:18 → 23:23:53），而这期间没有任何工具调用的必要——材料
    # 已经在提示词里了。会话的开销全在系统提示 + 工具定义 + 多轮往返上。
    # 同样的判断走 complete_json 只要 1~2 秒，且失败会按能力顺序换候选。
    #
    # 这一改把"阶段 A"从整条流水线最慢的一步变成最快的一步。
    d = LLM.complete_json(prompt, kind="research", max_tokens=900,
                          timeout=180, agent="assessor") or {}
    if not d:
        return None
    d["_at"] = now()
    write_json(TOPICS / topic / "assessment.json", d)
    return d


# ── 第二类检查：方案审查（规格 §二.3）───────────────────────────
REVIEW_SCHEMA = """只输出 JSON：{"architecture":"ok|improve",
"simpler":"是否有更简单的实现（没有就写空字符串）",
"duplication":["重复造轮子的地方"],"missing_edge_cases":["遗漏的边界情况"],
"reuse_suggestion":"应复用但没复用的现有能力","advice":"一句话建议"}"""


def plan_review(task: dict, wd: Path, exec_model: str) -> dict | None:
    """方案审查：**永不阻断交付**，只出建议。

    规格 §二.3 把检查拆成两类，并强调"两者不能混为一谈：模型可以认为
    方案合理而代码跑不起来；测试通过也不代表架构优秀"。

    原来只有第一类（产物对不对），第二类整个缺失——所以"测试全绿但
    重复造轮子 / 漏了边界情况"这类问题从来没有被任何人看见。

    与 audit 的分工：
      audit       判 pass/reject，**决定是否合并**
      plan_review 判 ok/improve，**只写建议**，进账本与交付摘要
    """
    # 只给"排除哪个家族"，让中间件沿候选链轮转。
    # 原来是"先 pick 一个，再指定它"——撞 429 时只会重试同一个模型，
    # 而 AMD 的限速恰恰是**按模型的并发上限**，换模型才有效。
    _fam = LLM.family(exec_model)
    prompt = (
        "## 你的角色\n"
        "你不是在判断'做没做对'——那是另一位审查者的事，已经通过了。\n"
        "你要判断的是**方案本身好不好**：有没有更简单的做法、有没有重复造轮子、"
        "有没有漏掉边界情况、有没有该复用而没复用的现有能力。\n"
        "**这次你只拿到下面的材料**（控制面直接组装的审查输入），"
        "不要假设自己能去看执行过程或仓库里的其他文件。\n\n"
        f"## 任务目标\n{task['goal']}\n\n"
        f"## 产物内容\n{collect_changes(wd, task['write_set'])}\n\n"
        "判定口径：\n"
        "- architecture=improve 表示'能跑，但有明显更好的写法'；\n"
        "- 只提**具体**建议，不要写'可以更健壮'这类空话；\n"
        "- 没有可提的就返回 architecture=ok 且各数组为空。\n\n" + REVIEW_SCHEMA)

    v = LLM.review(prompt, exclude_family=_fam, timeout=150, max_tokens=900,
                   difficulty="normal")
    if v.get("verdict") == "error":
        return None
    v["_checker_model"] = v.get("auditor_model") or ""
    return v


def write_verify_record(topic: str, tid: str, ev: str, v: dict,
                        pr: dict | None, rounds: int) -> dict:
    """把"检查者检查了什么"落成结构化记录（规格 §二.3 要求 8 个字段）。

    规格原话："检查者不应只返回一段文字，而应返回结构化结果：检查了什么、
    用了什么证据、发现哪些问题、哪些已修复、哪些未解决、是否满足原始验收
    条件、是否建议集成、不集成时下一步做什么。"

    其中"哪些已修复"检查者不可能知道（它只看最终产物），由控制面按返工
    轮数填——这正是"不要让模型猜它无法知道的事"。
    """
    fixed: list[str] = []
    if rounds > 1:
        fixed.append(f"返工 {rounds - 1} 轮后通过")
    rec = {
        "checked": v.get("checked") or ["验证命令退出码", "产物内容"],
        "evidence": ([ev] if ev else []) + [str(x) for x in (v.get("evidence") or [])],
        "defects": [str(x) for x in (v.get("defects") or [])],
        "fixed": fixed,
        "unresolved": [str(x) for x in (v.get("unresolved") or [])],
        "meets_acceptance": bool(v.get("meets_acceptance",
                                       classify_audit(v) == "pass")),
        "recommend_integrate": bool(v.get("recommend_integrate", True)),
        "next_if_not": str(v.get("next_if_not") or ""),
        "reviewer": v.get("_checker_model") or "",
        # 盲审是否真的跨家族——下面几个字段一起看，不允许靠猜。
        # 生产者**模型名**也要落盘。只有家族时，"同一个模型给自己打分"查不出来；
        # 主题级终审要按家族排掉整批生产者，靠的就是这些记录。
        "producer_model": v.get("_producer_model") or "",
        "producer_family": v.get("_producer_family") or "",
        "auditor_family": v.get("_auditor_family") or "",
        "cross_family": v.get("_cross_family"),
        # **独立性用一个不会说谎的词**。原来日志与注释都写"跨家族盲审也 pass 了"，
        # 而 `cross_family` 完全可能是 False（上游当下只有那一个家族 = 自审）或
        # None（执行模型家族未知）。事后审计翻 verify.json 时看不出自审——
        # 记录里的一句假话比没有这句话更糟。
        #   cross = 裁判家族 ≠ 生产者家族；self = 同家族自审；unknown = 无从判断。
        "blind": ("cross" if v.get("_cross_family") is True else
                  ("self" if v.get("_cross_family") is False else "unknown")),
        "confidence": v.get("confidence"),
        "architecture": (pr or {}).get("architecture") or "未审查",
        "advice": (pr or {}).get("advice") or "",
        "at": now(),
    }
    d = TOPICS / topic / "tasks"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001  # noqa: swallow（建不了目录就留不下记录）
        pass
    write_json(d / f"{tid}-verify.json", rec)
    return rec


def plan(topic: str, goal: str, tier: str, questions: list[str] | None = None,
         prior_fail: str = "", parallel_hint: int = 0
         ) -> tuple[int, list[dict], str]:
    """让 planner 产出任务图。返回 (rc, tasks, 原始输出)。"""
    ws = TOPICS / topic / "workspace"
    files = sorted(str(p.relative_to(ws)) for p in ws.rglob("*")
                   if p.is_file() and ".git" not in p.parts)[:40]
    n = {"T0": _cap("plan_cap_t0"), "T1": _cap("plan_cap_t1"),
         "T2": _cap("plan_cap_t2")}.get(tier) or _cap("plan_cap_t1")
    prompt = (f"目标：{goal}\n\n"
              f"分级：{tier}（最多 {n} 个任务；拆几个只看目标本身"
              f"能不能并行——**不看机器快慢，但要看当前有几个空闲执行者**，"
              f"见下方「当前可用并行度」）\n\n"
              f"工作区已有文件（相对路径）：\n" +
              ("\n".join(f"- {f}" for f in files) if files else "（空）") +
              f"\n\n{PLAN_SCHEMA}\n\n{MODE_RULES}\n\n{DECOMPOSE_RULES}\n")
    if parallel_hint > 1:
        # 把**真实可用的并行度**告诉规划者。原来提示词明写"不要考虑并发上限"，
        # 于是 3 个互不相关的文件被塞进 1 个任务，并行度恒为 1——
        # 机器能开 4 个会话，却只用了 1 个。拆几个本来该由"目标能不能并行"
        # 决定，而"能并行几个"需要知道资源有多少。
        prompt += (f"\n## 当前可用并行度：{parallel_hint} 个执行者\n"
                   f"内存允许同时跑 {parallel_hint} 个会话。如果目标能拆成"
                   f"{parallel_hint} 个以内、互不依赖的任务，就拆开——"
                   f"这是真实可用的资源，不是让你凑数。\n")
    if questions:
        _mq = _cap("max_questions")
        prompt += "\n执行者提出的问题（请在本轮规划里消解）：\n" + \
                  "\n".join(f"- {q}" for q in questions[:_mq]) + "\n"
    if prior_fail:
        prompt += f"\n上一轮失败原因（不要重复同样的方案）：\n{prior_fail[:600]}\n"

    # 不设墙钟：180 秒在免费上游慢的时候必然超时（实测 05:31 rc=124）。
    # 单轮模型调用本身有 HTTP 超时；会话死活由 liveness 读 state.db 判定。
    _ws_before = workspace_fingerprint(ws)
    rc, out, _used = run_role("planner", prompt, ws, timeout=0, lite=True,
                              session=(topic, session_key("planner")), inst="planner")
    _ws_after = workspace_fingerprint(ws)
    if (_ws_before is not None and _ws_after is not None
            and _ws_before != _ws_after):
        # planner 带全量工具，但它的职责只有"读事实、出 JSON"。
        # 没有这道检查，规划阶段就能直接改主线 workspace 并绕开
        # worktree / write_set / verify / 盲审四道闸。
        log("  ✗ planner 修改了工作区（规划阶段必须只读），本版计划作废")
        return 1, [], "planner 修改了工作区：规划阶段必须只读，请检查 workspace"
    clean, mode = _parse_plan(out, n, with_mode=True)
    _write_plan_json(topic, goal, tier, mode, clean)
    for _p in plan_quality(clean):
        # 只告警不重规划：假拆分只是"没变快"，不是"会出错"。
        # 为它多跑一轮规划不值得（一轮规划 1~2 分钟 + 一次模型额度）。
        log(f"  ! 计划自检：{_p}")
    if clean and all(not t["write_set"] for t in clean):
        # **空 write_set 的任务不该存在**：执行者没有任何文件可写，
        # verify 只能检查"这些文件本来就在"，于是它既不产出也不报错。
        # 2026-10-31 实测：目标写的是"产出 docs/ARCH-DESIGN.md"，规划者却给出
        # {"goal":"...完成只读分析","write_set":[]} —— 一次纠正比重跑一整轮便宜。
        log("  ! 计划里没有任何产出物（write_set 全空），要求重规划")
        prompt += ("\n\n**上一版计划不合格**：所有任务的 write_set 都是空的。\n"
                   "每个任务必须产出至少一个文件；目标要求写文档，就把那个文档"
                   "放进 write_set。只读不写的任务不要列出来。\n")
        rc2, out2, _used2 = run_role("planner", prompt, ws, timeout=0, lite=True,
                                     session=(topic, session_key("planner")),
                                     inst="planner")
        clean2, mode2 = _parse_plan(out2, n, with_mode=True)
        if clean2 and any(t["write_set"] for t in clean2):
            _write_plan_json(topic, goal, tier, mode2, clean2)
            return rc2, clean2, out2
        log("  ✗ 重规划后仍然没有产出物，放弃本轮")
        return rc, [], out
    return rc, clean, out


PLAN_MODES = {"research", "build", "mixed"}


def _norm_role(raw: object) -> str:
    """计划里的 role 归一化。非法/缺失 → executor（保持旧行为，不猜）。"""
    r = str(raw or "").strip().lower()
    return r if r in CAP.PIPELINE_ROLES else "executor"


def _write_plan_json(topic: str, goal: str, tier: str, mode: str,
                     tasks: list[dict]) -> None:
    """把这一版的 mode/任务图落盘，便于事后审计"为什么这么排"。

    只写 best-effort：写不下不影响执行——账本才是执行的事实来源，
    plan.json 是给人看的解释。
    """
    try:
        _sessions_port().write(f"{topic}/plan.json", {
            "goal": goal, "tier": tier, "mode": mode,
            "tasks": tasks, "at": now(),
        })
    except Exception:  # noqa: BLE001  # noqa: swallow（审计文件写不下不影响开工）
        pass


def _parse_plan(out: str, n: int, with_mode: bool = False):
    """把规划者的输出解析成任务列表。抽成函数是为了"空产出物"能重规划一次。

    `with_mode=True` 时返回 `(tasks, mode)`，默认只返回 tasks——现有调用方
    和测试都按单个列表用，改签名会制造无谓的改动面。

    **不再丢弃"没有 verify_commands"的任务。** 原来是 `continue`，看起来
    是"过滤垃圾"，实际后果是：调研型计划里 explorer 的任务本来就不该由
    planner 硬编验证命令（它没读文件），于是一整类任务被静默删掉，账本里
    只剩 executor——正是用户说的"硬塞执行者"。现在保留，交给
    `ensure_verify()` 按角色生成兜底检查（报告存在 + 至少一个标题）。
    """
    d = LLM.parse_json(out) or {}
    mode = str(d.get("mode") or "").strip().lower()
    if mode not in PLAN_MODES:
        # 缺省按 build：这是旧计划（没有 mode 字段）的实际形态。
        mode = "build"
    tasks = d.get("tasks") or []
    clean = []
    for t in tasks[:n]:
        _d = str(t.get("difficulty") or "normal").strip().lower()
        if _d not in DIFFICULTY_ORDER:
            _d = "normal"          # 模型乱写就按 normal，别让它把难度标成 light 省钱
        clean.append({
            "id": str(t.get("id") or f"t{len(clean)+1}"),
            "role": _norm_role(t.get("role")),
            "goal": str(t.get("goal") or ""),
            "write_set": [str(x) for x in (t.get("write_set") or [])],
            # 只读清单：给执行者当"从哪看起"的提示，**不参与越界判定**，
            # 也不参与冻结区判定（读冻结文件是允许的，改才不行）。
            "read_set": [str(x) for x in (t.get("read_set") or [])],
            "verify_commands": [str(x) for x in (t.get("verify_commands") or [])],
            "depends_on": [str(x) for x in (t.get("depends_on") or [])],
            "difficulty": _d,
            # 模型给的执行优先级：非法/缺失 → 5（见 dispatch.normalize_priority）。
            # 它不是依赖，只影响"都已就绪"时谁先出队；不要在这里替模型猜。
            "priority": DSPATCH.normalize_priority(t.get("priority")),
        })
    return (clean, mode) if with_mode else clean


def plan_quality(tasks: list[dict]) -> list[str]:
    """计划的可并行性自检。返回问题清单（空 = 没问题）。

    为什么需要：拆得多不等于能并行。如果规划者把两个**互不依赖**的任务
    写成改同一个文件，`schedule()` 只能把它们排进两波——看起来拆了，
    实际一点没快。这类"假拆分"必须在**开工前**就说出来，否则只能从
    "为什么还是串行"的日志里倒推。

    纯函数，不调模型、不读盘。
    """
    bad: list[str] = []
    ids = {str(t.get("id") or "") for t in tasks}
    for t in tasks:
        if not (t.get("write_set") or []):
            bad.append(f"{t.get('id')} 没有产出物（write_set 为空）")
        for d in (t.get("depends_on") or []):
            if str(d) not in ids:
                # 跨批依赖是允许的，但要能在账本里找到；这里只提示不拦
                bad.append(f"{t.get('id')} 依赖 {d} 不在本批（按账本判定）")
    free = [t for t in tasks if not (t.get("depends_on") or [])]
    for i, a in enumerate(free):
        for b in free[i + 1:]:
            if write_set_intersect(a.get("write_set") or [], b.get("write_set") or []):
                bad.append(f"{a.get('id')} 与 {b.get('id')} 无依赖但改同一批文件"
                           f"（会被串行化，拆了也白拆）")
    if len(tasks) > PLAN_TOO_MANY_WARN:
        bad.append(f"任务数 {len(tasks)} > {PLAN_TOO_MANY_WARN}："
                   f"合并/建 worktree 是串行临界区，切太碎会让它成为瓶颈")
    return bad


# ── 执行 / 验证 / 盲审 / 合并 ────────────────────────────────
def ensure_git(ws: Path) -> None:
    """确保工作区是一个 git 仓库（实现在 flow/workspace.py）。"""
    return _WS.ensure_git(ws)



def make_worktree(ws: Path, topic: str, tid: str) -> Path:
    """建独立 worktree（实现在 flow/workspace.py）。"""
    return _WS.make_worktree(ws, topic, tid, root=WORKTREES)



def exec_prompt(task: dict, wd: Path,
                feedback: list[str] | None = None) -> str:
    """拼执行者的提示词。**纯函数**，方便单测锁住"返工意见真的传下去了"。

    检查者的价值不在"驳回"两个字，在**指出问题在哪**。这里把上一轮的
    具体缺陷逐条编号塞进提示词——执行者拿到的是"第 3 节的命令不存在"，
    而不是"再来一次"。
    """
    prompt = (f"任务：{task['goal']}\n\n"
              f"允许修改的文件（只能改这些）：\n" +
              "\n".join(f"- {x}" for x in task["write_set"]) + "\n\n"
              + (("需要先读的文件（只读，不要改）：\n"
                  + "\n".join(f"- {x}" for x in task.get("read_set") or []) + "\n\n")
                 if task.get("read_set") else "")
              + f"完成后这些命令必须全部通过（由控制面执行，不是你自测）：\n" +
              "\n".join(f"- {c}" for c in task["verify_commands"]) + "\n\n"
              + f"工作目录：{wd}\n最后一行写 DONE 或 BLOCKED: <原因>。")
    # **必须给清单**。不给的话执行者靠 `ls`/`find`/`grep` 自己摸路，
    # 实测一轮 36 次工具调用、456k token、8 分钟，产物一个字都没写。
    # 只列相对路径、最多 40 条：够它定位，又不会把上下文塞满。
    try:
        listing = sorted(str(f.relative_to(wd)) for f in wd.rglob("*")
                         if f.is_file() and ".git" not in f.parts)[:40]
    except OSError:
        listing = []
    if listing:
        prompt += ("\n\n工作区已有文件（相对路径，最多 40 条）：\n"
                   + "\n".join(f"- {x}" for x in listing))
    prompt += ("\n\n## 做事顺序（重要）\n"
               "- **先写出能过 verify 的一版产物**，再回头补细节。\n"
               "  空转翻文件是最贵的失败模式（实测一轮 36 次工具调用、456k token、"
               "产物一个字没写）。\n"
               "- write_set 里如果是**新建文件**，不要去找它——直接创建。\n"
               "- 该读的读：定位到具体文件就打开看，但不要通读整个仓库。\n"
               "- 没有把握的地方按任务书骨架写；写不出来就 `BLOCKED: <原因>`，别靠猜。\n")
    if feedback:
        prompt += (
            "\n\n## 上一轮没通过，必须逐条修掉下面这些\n"
            "（这些是检查者/验证器给出的具体问题，不是泛泛评价。"
            "修完在最后一行列出你为每一条做了什么。）\n"
            + "\n".join(f"{i}. {str(d)[:400]}" for i, d in enumerate(feedback, 1)))
    return prompt


def role_task_prompt(role: str, task: dict, wd: Path,
                     feedback: list[str] | None = None) -> str:
    """非执行者角色的通用任务书（explorer / scribe / checker / planner）。

    为什么不复用 `exec_prompt`：那份提示词写的是"按 write_set 写文件 + 跑
    verify"，对调研任务是**错的引导**——探索者会以为目标是改源码。
    这里把"只读清单"和"可写报告"分开写，并明确要求证据。
    """
    label = {"explorer": "探索者", "scribe": "书记员",
             "checker": "检查者", "planner": "规划者"}.get(role, role)
    read_set = task.get("read_set") or []
    write_set = task.get("write_set") or []
    prompt = (f"你是本次任务的{label}。任务：{task['goal']}\n\n")
    if read_set:
        prompt += ("## 只读材料（从这里查起；可以按需再打开别的文件，"
                   "但这些**不要修改**）\n"
                   + "\n".join(f"- {x}" for x in read_set) + "\n\n")
    if write_set:
        prompt += ("## 你可以写的文件（只写这些）\n"
                   + "\n".join(f"- {x}" for x in write_set) + "\n\n")
    prompt += ("## 验证命令（由控制面执行，不是你自测）\n"
               + "\n".join(f"- {c}" for c in task["verify_commands"]) + "\n\n")
    prompt += ("## 证据要求\n"
               "- 用工具**真的去看**：读文件、跑只读命令，不要凭印象写。\n"
               "- 每条结论后面带证据：`文件:行号` 或一条命令的输出摘录。\n"
               "- 区分「已证实」（有 file:line/命令输出）、「推测」（说明依据）、"
               "「未验证」（写清楚缺什么）。\n"
               "- **不要编造**文件名、函数名、行号、数字；查不到就写查不到。\n")
    if role in ("explorer", "scribe", "checker"):
        prompt += ("- 除非 write_set 明确列了源码文件，否则**不要修改源码**；"
                   "你的产物是报告/结论。\n")
    try:
        listing = sorted(str(f.relative_to(wd)) for f in wd.rglob("*")
                         if f.is_file() and ".git" not in f.parts)[:40]
    except OSError:
        listing = []
    if listing:
        prompt += ("\n工作区已有文件（相对路径，最多 40 条）：\n"
                   + "\n".join(f"- {x}" for x in listing))
    prompt += f"\n\n工作目录：{wd}\n最后一行写 DONE 或 BLOCKED: <原因>。"
    if feedback:
        prompt += ("\n\n## 上一轮没通过，逐条处理\n"
                   + "\n".join(f"{i}. {str(d)[:400]}"
                               for i, d in enumerate(feedback, 1)))
    return prompt


def execute(topic: str, task: dict, ws: Path,
            feedback: list[str] | None = None) -> dict:
    """执行一轮。`feedback` 是上一轮检查者/验证给出的**具体缺陷**。

    为什么必须传：原来返工是把同一个 prompt 再喂一遍，执行者根本不知道
    哪里错了——于是它要么原样重做（结果必然一样），要么换个方向乱改。
    """
    t0 = time.time()
    try:
        wd = make_worktree(ws, topic, task["id"])
    except Exception as exc:  # noqa: BLE001
        # 建不出工作区是环境问题，不是模型问题。返回可读的失败，
        # 让调用方按"这一轮没推进"处理，而不是把整条 pipeline 打崩。
        return {"rc": 1, "out": f"建 worktree 失败：{exc}",
                "worktree": "", "duration": round(time.time() - t0, 1),
                "_model": ""}
    # 角色由计划决定（planner 有 planner 的活法，explorer 有 explorer 的活法）。
    # 控制面不替它选：硬编码 executor 正是"调研 topic 被硬塞执行者"的根因。
    role = _norm_role(task.get("role"))
    if role == "executor":
        prompt = exec_prompt(task, wd, feedback)
    else:
        prompt = role_task_prompt(role, task, wd, feedback)
    # 墙钟上限默认 0（scheduler.task_budget）；挂死由 liveness 的租约状态判定。
    _secs, _ = SCHED.task_budget()
    rc, out, used_model = run_role(role, prompt, wd, timeout=_secs,
                                   difficulty=str(task.get("difficulty") or "normal"),
                                   log_fn=log,
                                   # 会话按 (topic, 角色, 任务) 记：返工回到同一条
                                   # 会话，不同角色/任务不共用（hermes 的轮次租约
                                   # 会把共用会话的并发串行化）。
                                   session=(topic, session_key(role, str(task["id"]))),
                                   inst=f"{topic}-{task['id']}")
    return {"rc": rc, "out": out, "worktree": str(wd),
            "duration": round(time.time() - t0, 1),
            # 实际执行模型：run_one 用它做盲审的家族排除。
            "_model": used_model}


def verify(task: dict, wd: Path) -> tuple[bool, str]:
    """控制面直接跑验证命令（实现在 flow/workspace.py）。"""
    return _WS.verify(task, wd)



def collect_changes(wd: Path, write_set: list[str]) -> str:
    """取产物内容交给检查者（实现在 flow/workspace.py）。"""
    return _WS.collect_changes(wd, write_set)



# 上游全挂时 hermes/网关的输出特征。用它们区分"执行者做错了"和"没额度"。
INFRA_PAT = _WS.INFRA_PAT



def is_upstream_failure(rc: int, out: str) -> bool:
    """上游不可用 vs 执行者做错了（实现在 flow/workspace.py）。"""
    return _WS.is_upstream_failure(rc, out)



def classify_audit(v: dict) -> str:
    """盲审结果分三类：pass / reject / infra。

    为什么必须分开：`error` 表示**检查者没给出判断**（上游 429、超时、
    格式两次都不对），`reject` 表示**检查者判了不合格**。这两件事的处置
    完全相反——前者该等，后者该改。

    实测（2026-10-30 23:25）：上游 `All models exhausted: 4 routes checked`，
    结果被当成 reject，执行者被要求返工两轮，而产物其实是对的
    （`python3 test_fib.py` 已经 rc=0 通过）。白烧 token 还是次要的，
    更糟的是账本会把它记成"产物不合格"，误导后续判断。

    空 verdict 也归为 infra：模型没按格式回答，同样不能据此认定产物有问题。

    2026-11-01：归一化交给 `agent_stack.ops.checker.classify()`，本函数不再
    自己写一份三分法。原因：系统里同时存在两套裁决词汇——盲审用
    `pass/reject/manual`，交接闸门用 `accept/revise/abandon`。这里原来只认
    `pass`，闸门返回 `accept` 时会被判成 `reject`，**"通过"变成"不合格"**，
    而且不会有任何测试变红。`checker.classify()` 已经同时认两套，并有测试覆盖。
    """
    try:
        from agent_stack.ops.checker import classify as _classify
        return _classify(v)
    except Exception:  # noqa: BLE001  # 解析不到 checker 时退回最小口径
        verdict = str((v or {}).get("verdict") or "").strip().lower()
        if verdict in ("pass", "accept"):
            return "pass"
        if verdict in ("", "error"):
            return "infra"
        return "reject"


def audit(task: dict, wd: Path, evidence: str, exec_model: str) -> dict:
    """复用 life.review_text，不复制审计逻辑。"""
    # 同上：给家族，不给具体模型，让中间件轮转候选链。
    _fam = LLM.family(exec_model)
    if not _fam:
        # 没有实现者家族 = 无法排除 = 不能声称跨家族。留痕，别静默。
        log(f"  ! {task.get('id', '?')} 执行模型未知，"
            f"盲审无法保证跨家族（cross_family 记为 null）")
    # 校准：检查者反复用"我是一个没有工具的助手，无法创建文件"来驳回，
    # 而验证命令明明已经在真实工作目录里通过了。实测 user-demo 的 t1
    # 连续两轮被这样驳回（conf 0.99），产物其实是对的。
    # 根因是它把"我没有工具"误解成"执行者没做到"。
    payload = (
        f"## 重要前提（先读这段）\n"
        f"你不是执行者，你是审查者。**这次你只拿到下面这些材料**——"
        f"控制面没有把执行对话给你，这是盲审的输入边界，不代表产物不存在。\n"
        f"下面的验证命令由控制面在**真实工作目录**里执行，"
        f"它的输出就是客观事实：命令通过 = 文件确实存在且内容符合。\n"
        f"**不要**以\"我无法访问文件系统\"\"我无法创建文件\"为由驳回。\n\n"
        f"## 任务目标\n{task['goal']}\n\n"
               f"## 验收标准（命令）\n" + "\n".join(f"- {c}" for c in task["verify_commands"]) +
               f"\n\n## 验证命令的真实输出\n{evidence}\n\n"
               f"## 产物内容\n{collect_changes(wd, task['write_set'])}\n\n"
               f"判定口径：\n"
               f"- 验证命令通过 **不等于** 自动通过：产物逻辑错仍要 reject；\n"
               f"- 但**不要**因为风格、措辞、缺少额外文件、没有注释等非目标要求而 reject；\n"
               f"- 只有当产物**确实不满足任务目标**，或与验证输出矛盾时才 reject；\n"
               f"- reject 时 defects 必须指向产物的具体位置与具体问题，不许写「不够好」。\n"
               f"只输出 JSON：{{\"verdict\":\"pass|reject\",\"confidence\":0.0,"
               f"\"defects\":[],\"reasons\":[],"
               f"\"checked\":[\"你实际核对了哪几点\"],"
               f"\"evidence\":[\"你依据的具体证据\"],"
               f"\"unresolved\":[\"发现了但没解决的问题\"],"
               f"\"meets_acceptance\":true,"
               f"\"recommend_integrate\":true,"
               f"\"next_if_not\":\"不建议集成时下一步做什么\"}}")
    v = LLM.review(payload, exclude_family=_fam, timeout=180, max_tokens=1500,
                   difficulty=_review_difficulty(task))
    # 实际用的是哪个模型由中间件决定（可能轮转过），从返回值取。
    v["_checker_model"] = v.get("auditor_model") or ""
    # **把"这次到底跨没跨家族"记下来**。以前只记裁判模型名，人得自己
    # 反查 family 才知道；而盲审的全部价值就在这一条。写进 verify.json
    # 后，事后审计只看文件就能发现"同家族自审"。
    _auf = LLM.family(v["_checker_model"])
    v["_producer_model"] = exec_model or ""
    v["_producer_family"] = _fam
    v["_auditor_family"] = _auf
    v["_cross_family"] = (None if not (_fam and _auf) else _fam != _auf)
    if _fam and _auf and _fam == _auf:
        log(f"  ! {task.get('id', '?')} 盲审与被审同家族（{_fam}），"
            f"结果可信度下降（上游可能没有别的家族可用）")
    return v


def commit_worktree(wd: Path, task: dict) -> tuple[bool, str]:
    """提交 worktree 的改动（实现在 flow/workspace.py）。"""
    return _WS.commit_worktree(wd, task)



# 执行者按角色约定要追加的流水文件。它**不是交付物**，但也不是越界：
# roles/executor.md 明确写了"每步结束追加到 progress.jsonl"，而越界检查
# 只认 write_set——两条规则打架，结果就是每一轮都因为"越界修改"返工。
# 2026-10-31 实测：第 2 轮改了 docs/SELF-REVIEW.md（合规）又追加了
# progress.jsonl（按提示词），被判越界，白烧一轮。
EXECUTOR_JOURNAL = _WS.EXECUTOR_JOURNAL



def stray_files(changed: list[str], write_set: list[str]) -> list[str]:
    """改动里哪些越界了（实现在 flow/workspace.py）。"""
    return _WS.stray_files(changed, write_set)



_status_path = _WS._status_path
_parse_porcelain = _WS._parse_porcelain



def changed_files(wd: Path) -> list[str]:
    """工作区全部改动（实现在 flow/workspace.py）。"""
    return _WS.changed_files(wd)



def workspace_fingerprint(ws: Path) -> tuple[str, str] | None:
    """工作区指纹（实现在 flow/workspace.py）。"""
    return _WS.workspace_fingerprint(ws)



def frozen_hit(paths: list[str]) -> list[str]:
    """命中的冻结区条目（实现在 flow/workspace.py）。"""
    return _WS.frozen_hit(paths, FROZEN)



def merge(topic: str, task: dict, ws: Path) -> tuple[bool, str]:
    """合并 worktree 分支回主线（实现在 flow/workspace.py）。"""
    return _WS.merge(topic, task, ws)



# ── 主流程 ──────────────────────────────────────────────────
def producer_ledger(topic: str) -> tuple[list[str], list[str]]:
    """从各任务的检查记录里收集这一主题的**生产者模型/家族**（去重、保序）。"""
    models: list[str] = []
    fams: list[str] = []
    try:
        paths = sorted((TOPICS / topic / "tasks").glob("*-verify.json"))
    except Exception:  # noqa: BLE001  # noqa: swallow（目录不存在 = 没记录）
        return [], []
    for p in paths:
        rec = read_json(p)
        if not isinstance(rec, dict):
            continue
        m = str(rec.get("producer_model") or "")
        f = str(rec.get("producer_family") or "")
        if m and m not in models:
            models.append(m)
        if f and f not in fams:
            fams.append(f)
    return models, fams


def merged_files(topic: str, limit: int = 8) -> list[str]:
    """这一主题合进主线后动过的文件（git 口径，不是模型自述）。"""
    ws = TOPICS / topic / "workspace"
    try:
        r = PEXEC.run(["git", "-C", str(ws), "log", "--name-only", "--format=",
                       f"-{limit}"], capture_output=True, text=True, timeout=25)
        return sorted({ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()})
    except Exception:  # noqa: BLE001  # noqa: swallow（拿不到文件清单不该拦住终审）
        return []


def final_blind_audit(topic: str, goal: str, results: list[dict]) -> dict:
    """主题级终审：**两个互不相同家族**的高 rank 裁判各判一次整份交付。

    为什么必须有这一道：每任务的盲审只看"这一个任务的产物对不对"，而且只有
    一个裁判；`checker.judge_pair()`（双裁判 + reconcile）是为"进主线前最后
    一道"写的，却从来没被任何生产路径调用过——只在测试里跑。也就是说
    "跨家族双盲"停在函数里，没停在链路上。这一格把它接上：合并之后、
    交付之前，审的是**整体**（任务之间是否自相矛盾、是否越界）。

    独立性在这里**重新算**，不信裁判自报：两个裁判的家族都必须不在
    生产者家族集合里，且彼此不同，才算 `cross`。
    """
    succ = [r for r in results if r.get("state") == "succeeded"]
    if not succ:
        return {"verdict": "skipped", "blind": "none",
                "reason": "没有已合并的任务，没有要审的东西", "auditors": []}
    models, fams = producer_ledger(topic)
    files = merged_files(topic)
    lines = [f"目标：{goal}", "", "已合并的任务："]
    for r in succ:
        lines.append(f"- {r['id']} {str(r['goal'])[:200]}"
                     + (f"｜{str(r.get('note') or '')[:160]}" if r.get("note") else ""))
    if files:
        lines.append(f"\n合进主线的文件（{len(files)} 个）：" + ", ".join(files[:80]))
    # 各任务检查记录里**未解决**的问题：终审最该盯的恰恰是这些遗留。
    loose = []
    for p in sorted((TOPICS / topic / "tasks").glob("*-verify.json"))[-12:]:
        rec = read_json(p)
        if not isinstance(rec, dict):
            continue
        for u in (rec.get("unresolved") or [])[:3]:
            loose.append(f"- [{p.name.split('-verify')[0]}] {str(u)[:160]}")
    if loose:
        lines.append("\n各任务检查者留下的未解决项：\n" + "\n".join(loose[:20]))
    material = "\n".join(lines)
    # 排掉**所有**生产者家族：只排一个代表，等于其余家族仍可能给自己打分。
    rep = models[0] if models else ""
    extra = ",".join(f for f in fams if f != (CK.model_family(rep) if rep else ""))
    v = CK.judge_pair(material, gate="final", producer_model=rep,
                      exclude_family_extra=extra, goal=goal,
                      evidence=f"{len(succ)} 个任务已合并，各自的验证命令均通过")
    v = CK.normalize(v, gate="final")
    auds = v.get("auditors") or [{"model": v.get("auditor_model") or "",
                                  "family": v.get("auditor_family") or "",
                                  "verdict": v.get("verdict")}]
    fam_aud = [str(a.get("family") or "") for a in auds]
    if any(not f for f in fam_aud) or len(auds) < 2:
        blind = "unknown"          # 只有一个裁判或家族查不到 = 不能声称双盲
    elif any(f in fams for f in fam_aud):
        blind = "self"             # 有裁判和生产者同家族
    elif len(set(fam_aud)) < len(fam_aud):
        blind = "self"             # 两个裁判同家族 = 同一双眼睛看两遍
    else:
        blind = "cross"
    v["blind"] = blind
    v["producer_models"] = models
    v["producer_families"] = fams
    v["auditor_families"] = fam_aud
    v["merged_files"] = len(files)
    v["at"] = now()
    try:
        d = TOPICS / topic
        d.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001  # noqa: swallow（建不了目录就留不下记录）
        pass
    write_json(d / "final-audit.json", v)
    return v


def deliver(topic: str, goal: str, results: list[dict], tier: str,
            tokens: dict, partial: bool = False, reason: str = "") -> str:
    """交付走 response 消息——**type=response 不触发执行**（I3）。"""
    body = [f"## 交付（{tier}）", f"目标：{goal}", ""]
    for r in results:
        mark = {"succeeded": "✓", "failed": "✗", "partial": "~"}.get(r["state"], "·")
        body.append(f"{mark} {r['id']} {r['goal'][:60]}  轮数={r['rounds']} "
                    f"耗时={r['duration']}s")
        if r.get("note"):
            body.append(f"    {r['note'][:160]}")
    # 主题级终审：进主线前最后一道，审的是整体而不是单个任务。
    # 它**不阻断交付**（产物已经在主题主线里，回滚是另一道机制），
    # 但必须出现在人看到的那一份里——不写就等于没人知道这道闸门跑没跑。
    try:
        fa = final_blind_audit(topic, goal, results)
    except Exception as exc:  # noqa: BLE001  # 终审本身挂了不能拖垮交付
        fa = {"verdict": "error", "blind": "unknown", "auditors": [],
              "reason": f"终审异常：{type(exc).__name__}: {exc}"}
    _names = "、".join(str(a.get("model") or "?") for a in (fa.get("auditors") or []))
    body.append(f"\n终审（双盲·高 rank）：{fa.get('verdict')}"
                f"｜独立性={fa.get('blind')}"
                + (f"｜裁判={_names}" if _names else ""))
    if fa.get("verdict") not in ("accept", "pass", "skipped"):
        body.append(f"  ! 未放行：{str((fa.get('reasons') or fa.get('defects') or ['?'])[0])[:200]}")
        body.append("  → 已合并但**需复核**，不要当成已通过终审。")
    if partial:
        body.append(f"\n**部分完成**：{reason}")
    body.append(f"\n用量：input={tokens['input']} output={tokens['output']} "
                f"calls={tokens['calls']}")
    text = "\n".join(body)
    # ① 打到 stdout。**这是用户真正会看到的那一份**——
    #    `agent-stack task` 直接跑本进程，交付结果就在终端里。
    print("\n" + "=" * 60)
    print(text)
    print("=" * 60)
    # ② 落一份人能读的报告。
    #    原来只写 topic 队列（③），而队列里的 `response` **不触发执行**，
    #    桥也不会把它送到人手上——于是"交付"写进了一个没人读的抽屉。
    try:
        rp = HOME / "life" / "reports"
        rp.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (rp / f"{topic}-{stamp}.md").write_text(
            f"# 交付：{topic}\n\n" + text + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响交付本身）
        pass
    q = TOPICS / topic / "queue" / "human"
    q.mkdir(parents=True, exist_ok=True)
    # 加 pid：两个流水线在同一秒交付会覆盖同一个文件名（整条回复丢掉）
    mid = f"resp-{int(time.time())}-{os.getpid()}"
    write_json(q / f"{mid}.json", {
        "id": mid, "topic": topic, "recipient": "human", "sender": "pipeline",
        "type": "response", "priority": "normal", "content": text, "ts": now(),
    })
    # 推到手机。**必须包住**：推送是增益，任何失败都不该影响交付本身。
    # 粒度就是"一次交付"——不是每条任务，也不是每个事件。
    try:
        import hashlib
        import notify as NOTIFY
        head = [ln for ln in text.splitlines() if ln.strip()][:5]
        # 事件去重（2026-11-07）：网络抖动时发送确认会丢，同一份交付报告
        # 被重试链反复推到手机。event=topic+正文摘要、24h 窗口——同一份
        # 交付只推一次；真重跑（正文变了）照样推。
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
        NOTIFY.send("✅ 交付：" + topic + "\n" + "\n".join(head),
                    event=f"deliver:{topic}:{digest}", dedupe_h=24)
    except Exception:  # noqa: BLE001  # noqa: swallow（没配平台/网络不通都只是不推）
        pass
    return text


def resume_pending(topic: str) -> list[dict]:
    """把账本里"上次没跑完"的任务捡回来。

    为什么需要：pipeline 用 `TP.add_task()` 登记任务（**不写队列文件**，
    因为它自己执行），所以进程一中断，账本就留下 pending 任务，
    而 bridge 只读队列文件 → 没人会去执行它，`topic status` 永远显示"未完成"。

    实测：user-demo 的 t1 卡在 pending 二十多分钟，队列里一个文件都没有。

    续跑所需的一切都在账本里：goal / write_set / verify_commands / depends_on。
    """
    try:
        led = TP.ledger_load(topic)
    except Exception:  # noqa: BLE001
        return []
    qdir = TP.topic_dir(topic) / "queue"
    queued = {p.stem for p in qdir.glob("*/*.json")} if qdir.is_dir() else set()
    out = []
    for tid, v in (led.get("tasks") or {}).items():
        if v.get("state") not in ("pending", "failed_retryable"):
            continue
        if tid in queued:
            continue          # 有队列文件 → 交给 bridge，不抢
        if not v.get("verify_commands"):
            continue
        out.append({
            "id": tid, "goal": v.get("goal") or "",
            # **角色也要捡回来**。漏了它，续跑会把 explorer/scribe 的任务
            # 当成 executor 重跑——账本里明明写着角色，行为却按默认值走。
            "role": v.get("role") or "executor",
            "write_set": v.get("write_set") or [],
            "verify_commands": v.get("verify_commands") or [],
            "depends_on": v.get("depends_on") or [],
        })
    return out


def run_one(topic: str, task: dict, ws: Path, tier: str, cls: str,
            questions: list[str] | None = None) -> dict:
    """跑一个任务直到成功或放弃，返回结果记录（含 `state`）。

    **从 `run()` 里抽出来的。** 这段逻辑原来内联在
    `for wave: for task:` 双层循环里，所以一个任务在跑的时候，整条流水线
    都在等它——包括那些**跟它毫无关系**的任务。抽成函数之后才能放进
    `run_pool()` 做有界并发：每个任务一个线程，彼此只共享账本（flock）
    和模型租约（每实例一把）。

    返工仍然**串行**：`while rounds < MAX_REWORK` 在这个函数内部，所以
    "打回"回到的是同一个线程、同一条会话（`session_key(role, tid)`），
    不会另起一个 agent——记忆不丢，上下文不重来。

    副作用都在这里：写账本状态、写 progress.jsonl、记 token 用量。
    返回值同时被 `run()` 收进 `results`、被 `all_succeeded()` 用来判全绿。
    """
    tid = str(task["id"])
    # 角色来自计划；缺失/非法按 executor（与 _parse_plan 同一口径）。
    # 资源闸、实例登记、账本都必须用**同一个角色**：只把执行改掉、闸门还按
    # executor 记账，并发上限就会算在错的角色头上（explorer 实际在跑，
    # 槽位却记在 executor 名下）。
    role = _norm_role(task.get("role"))
    questions = questions if questions is not None else []
    rounds = 0
    # 上游故障与"产物不合格"必须分开计数。
    # 实测（2026-10-30 23:25）：盲审拿到
    # "All models exhausted: 4 routes checked"，却被当成 reject，
    # 于是执行者被要求返工——白烧两轮 token，而产物其实是对的
    # （验证命令已经 rc=0 通过）。
    exec_infra = 0
    #: 收工拦下的一轮：没起会话，既不判产物好坏，也不改账本状态。
    stopped_hit = False
    ok = False
    note = ""
    # 上一轮检查者/验证给出的**具体缺陷**，原样带回给执行者。
    # 空列表 = 第一轮，没有历史可参考。
    feedback: list[str] = []
    # 连续"零产出"轮数。这是取代 300 秒硬超时的判据：
    # 不看跑了多久，只看**有没有推进**。
    stalled = 0
    t_task = time.time()
    mark_task = token_mark()
    _rework, _stall = _cap("max_rework"), _cap("stall_rounds")
    while rounds < _rework:
        rounds += 1
        log(f"  → {tid} 执行（第 {rounds} 轮，角色 {role})"
            + (f"（带 {len(feedback)} 条返工意见）" if feedback else ""))
        # 模型预检：在占槽位前先探一次目标模型是否可用。
        # 依据 task.role / task.difficulty 与 LLM.acquire 亲和键推断模型，
        # 不可用则计入 exec_infra、回退 rounds、退避后 continue，不占槽位、不记 attempts。
        inst = f"{topic}-{tid}"
        _diff = str(task.get("difficulty") or "normal")
        _affinity = f"role:{role}"
        _model = ""
        try:
            _probe = LLM.acquire(f"probe-{inst}", difficulty=_diff,
                                 affinity=_affinity, hermes_only=True)
            _model = str((_probe or {}).get("model") or "")
        except Exception:  # noqa: swallow（探不到模型名就按空处理，不预检直接走原流程）
            pass
        _healthy = False
        if _model:
            try:
                _healthy = LLM.health(_model)
            except Exception:  # noqa: swallow（探活失败按不可用处理，走退避重试）
                pass
        if _model and not _healthy:
            exec_infra += 1
            rounds -= 1
            if exec_infra >= 3:
                note = f"执行模型预检不可用（{exec_infra}/3）：{_model}"
                log(f"  ✗ {tid} {note}，放弃本轮")
                break
            wait = 30 * exec_infra
            log(f"  ↻ {tid} 执行模型 {_model} 预检不可用，{wait}s 后重试"
                f"（不消耗返工轮次，不占槽位）")
            # 停止旗优先于退避等待（[10e] 的教训）：systemd 只给 120 秒，
            # 收到信号还陪着睡 30-90s 就是 SIGKILL——立即收工，不睡。
            if SHUTDOWN.requested():
                break
            time.sleep(wait)
            continue
        # 资源闸：每个执行会话都要过调度器。
        # 用 `_acquire` 而不是 "can_start 一次 + register 一次"：
        # 两段之间别的线程可能抢先注册，且角色名额满时直接失败会让
        # 第 4 个 explorer 在白等一轮后被打成 failed。这里等一会儿，
        # 等同波次里先跑完的角色释放名额。
        ok_r = _acquire(role, inst, cls, wait_s=ADMIT_WAIT_S * 2)
        if not ok_r:
            log(f"  ⏸ {tid} 资源等待超时，让路：{role} 名额未释放")
            ok, note = False, f"资源不足：{role} 名额等待超时"
            break
        try:
            ex = execute(topic, task, ws, feedback)
        finally:
            SCHED.unregister(inst)
        # **停止中拦下的这一轮：不记账、不判产物好坏，立刻收手。**
        # 必须排在下面"上游不可用"判据**之前**：`is_upstream_failure` 认 rc<0，
        # 于是这一格会走 `rounds -= 1` + `time.sleep(30/60)` 的原地重试——
        # 三次就是 90 秒纯睡觉，正好把 `TimeoutStopSec=120` 睡光，优雅停止
        # 又变成 SIGKILL。v3 里同一顺序教训见 `flow/workstream.py` 的
        # `STOPPED 优先于 INFRA`，实测日志见 `runtime/shutdown.py` 开头。
        if ex.get("rc") == SHUTDOWN.STOPPED_RC and SHUTDOWN.requested():
            rounds -= 1          # 会话一次都没起，这一轮没花钱
            stopped_hit = True
            note = f"停止中：{SHUTDOWN.reason()}"
            log(f"  ⇢ {tid} 停止中：这一轮未起会话，不算产物好坏")
            break
        # 记账：每轮都写 attempts。跑了几次是排查的第一信息，
        # 不能只在内存里数。
        try:
            TP.set_attempts(topic, tid, rounds)
        except Exception:  # noqa: BLE001  # noqa: swallow（记账失败不影响执行）
            pass

        # 步骤边界：P0 到了就让路（这是"步骤边界优雅终止"的落点）
        pend, pwhy = SCHED.p0_pending()
        if pend:
            log(f"  ⇠ P0 到达（{pwhy}），本任务在步骤边界让路")
            ok, note = False, f"P0 抢占：{pwhy}"
            break
        wd = Path(ex["worktree"]) if ex.get("worktree") else None
        if wd is None or not wd.is_dir():
            # 工作区没建起来：算"没推进"，但不该把整条流程打崩
            stalled += 1
            note = f"工作区不可用：{str(ex.get('out'))[:120]}"
            log(f"  ✗ {tid} {note}")
            if stalled >= _stall:
                note = f"连续 {stalled} 轮零产出（stalled）：工作区建不起来"
                log(f"  ⛔ {tid} {note}")
                break
            feedback = [f"上一轮没能建立工作区，先修环境："
                        f"{str(ex.get('out'))[:300]}"]
            continue
        # 越界检查：改了 write_set 之外的文件 → 直接失败。
        # **必须用 status --porcelain -uall**，不能只看 `git diff HEAD`：
        # 后者不含未跟踪文件，而执行者最常干的恰恰是"新建一个文件"。
        # 于是新建的越界文件在越界检查里隐身，随后 commit_worktree 的
        # `git add -A` 把它一起提交、合并——冻结区/越界两道闸同时被绕过。
        changed = changed_files(wd)
        stray = stray_files(changed, task["write_set"])

        # 上游故障**必须排在无进展判据前面**。
        # 顺序反了就会把"暂时没额度"记成"这条路走不通"——
        # 一次 429 让任务被判 stalled，处置就变成"换策略或交给人"，
        # 而正确处置是"等一会儿再来"。这和我们一直在修的
        # infra/reject 混淆是同一个病。
        if ex["rc"] != 0 and is_upstream_failure(ex["rc"], ex["out"]):
            exec_infra += 1
            rounds -= 1          # 不消耗返工轮次
            if exec_infra >= 3:
                note = f"执行上游不可用（{exec_infra}/3）"
                log(f"  ✗ {tid} {note}，放弃本轮")
                break
            wait = 30 * exec_infra
            log(f"  ↻ {tid} 执行上游不可用，{wait}s 后重试"
                f"（不消耗返工轮次）")
            time.sleep(wait)
            continue

        # 无进展判据：不看跑了多久，只看**有没有产出改动**。
        # 连续 STALL_ROUNDS 轮什么都没写出来，说明这条路走不通，
        # 再重试只会得到同样的空结果（实测：同一目标 6 轮全空）。
        if changed:
            stalled = 0
        else:
            stalled += 1
        if stalled >= _stall:
            note = (f"连续 {stalled} 轮零产出（stalled）："
                    f"不再重试同一目标")
            log(f"  ⛔ {tid} {note}")
            break

        if stray:
            note = f"越界修改：{stray[:3]}"
            feedback = [f"你改了不允许改的文件：{', '.join(stray[:5])}。"
                        f"只能改 {', '.join(task['write_set'])}。"]
            log(f"  ✗ {tid} {note}")
            continue
        if ex["rc"] != 0:
            note = f"执行失败 rc={ex['rc']}"
            # 把执行者自己的报错带回去，否则它不知道上次为什么没跑成
            _tail = (ex.get("out") or "").strip()[-600:]
            feedback = [f"上一轮会话退出码 {ex['rc']}。输出末尾：\n{_tail}"]
            # **同时写进 journal**：只回给模型的话，人查日志时只看到
            # "rc=2"，完全不知道原因（2026-10-31 排查空转时踩过）。
            log(f"  ✗ {tid} {note}｜输出尾部：{_tail[-400:].replace(chr(10), ' ')}")
            continue
        # 提问（≤2）
        for line in ex["out"].splitlines():
            if not line.strip().startswith("QUESTION:"):
                continue
            # 并发下多个执行者同时提问：判断与追加要在同一把锁里，
            # 否则"最多 2 条"的上限会被越过（判断用的是旧长度）。
            with _QUESTIONS_LOCK:
                if len(questions) >= _cap("max_questions"):
                    break
                questions.append(line.split("QUESTION:", 1)[1].strip())

        # ── 交接触发器（从会话库检测，不看模型自述）──
        # 每轮执行后检查：input 占比超阈值 / 同会话压缩次数超限。
        # 触发后写交接包并校验；不合格打回一次，再不行走书记员。
        need, why = HANDOFF.triggers()
        if need:
            log(f"  ⇄ 触发交接：{'; '.join(why)}")
            hf = {
                "original_goal": task["goal"],
                "current_state": "running",
                "completed_work": [f"第 {rounds} 轮执行 rc={ex['rc']}"],
                "failed_attempts": [note] if note else [],
                "remaining_work": ["按 verify_commands 补齐"],
                "next_action": "先跑 verify_commands 定位失败项",
                "constraints": ["只改 write_set 内文件"],
                "artifacts": [str(wd)],
                "handoff_reason": "; ".join(why)[:200],
                "files": task["write_set"],
                "verify_commands": task["verify_commands"],
                "workspace": str(wd),
            }
            # 交接计数必须带 topic 前缀：不同 topic 的 t1 是不同任务，
            # 共用同一个计数器会让新 topic 一上来就撞 5 次上限。
            hid = f"{topic}-{tid}"
            rc_h, msg_h = HANDOFF.save_pkg(hid, hf)
            seq = len(list(HANDOFF.PKG_DIR.glob(f"{hid}-*.md")))
            pkg = HANDOFF.PKG_DIR / f"{hid}-{max(1, seq)}.md"
            okp, probs = HANDOFF.validate_pkg(pkg, ws)
            if okp:
                log(f"  ⇄ 交接包合格：{pkg.name}（继任者只读它，不读旧对话）")
            else:
                log(f"  ⇄ 交接包不合格（{probs[:2]}），打回 → 书记员重建")
                rc_s, msg_s = HANDOFF.scribe(hid, topic,
                                             TOPICS / topic / "progress.jsonl",
                                             ws, task)
                log(f"  ⇄ 书记员：{msg_s[:80]}")

        v: dict = {}
        pr: dict | None = None
        vok, ev = verify(task, wd)
        log(f"  {'✓' if vok else '✗'} {tid} 验证：{ev[:100]}")
        if not vok:
            note = f"验证未过：{ev[:120]}"
            # 验证输出是**最硬的返工依据**：哪条命令、什么错、
            # 哪一行。原样交给执行者，它不用猜。
            feedback = [f"验证命令没有通过（控制面真实执行的结果）：\n{ev[:1200]}"]
            log(f"  ↻ {tid} 带验证失败详情返工")
            continue          # 不进检查者

        if tier == "T0" and SKIP_CHECK_T0:
            ok, note = True, "T0 跳过检查者"
            log(f"  ✓ {tid} T0 跳过检查者")
        else:
            # **用实际执行模型做盲审的家族排除。**
            # 原来这里是 `pick_model("code")` 现挑一个——那只是"如果现在
            # 再挑会挑到谁"，和 run_role 内部 `LLM.acquire()` 真正用上的
            # 模型是两次独立决策（会因额度/并发轮转）。按错的家族排除，
            # 等于盲审可能正好同家族，判分虚高且不会让任何测试变红。
            em = str(ex.get("_model") or "")
            if not em:
                em = pick_model("code")
                log(f"  ! 执行模型未知，盲审按现挑的 {em or '?'} 家族排除"
                    f"（可能与实际执行模型不同，不阻断）")
            # 盲审**原地重试**，不回到外层循环。
            # 第一版写的是 `rounds -= 1; continue`，虽然没消耗
            # 返工轮次，但 continue 会把**执行者**也重跑一遍——
            # 本意只是"再问一次检查者"，不是"再干一遍活"。
            v = {}
            # 检查者也占并发名额（role_caps.checker）。
            # 它不是常驻进程、也不是内存大户，但"并发多少"必须把每一类
            # 同时在跑的 agent 都算进去——只数执行者等于假装检查是免费的。
            _cinst = f"{topic}-{tid}-check"
            _cok = _acquire("checker", _cinst, cls)
            try:
                for _try in range(3):
                    v = audit(task, wd, ev, em)
                    if classify_audit(v) != "infra":
                        break
                    if _try < 2:
                        wait = 20 * (_try + 1)
                    log(f"  ↻ {tid} 盲审上游不可用"
                        f"（{_try + 1}/3），{wait}s 后原地重试")
                    time.sleep(wait)
            finally:
                if _cok:
                    SCHED.unregister(_cinst)
            log(f"  {'✓' if classify_audit(v) == 'pass' else '✗'} "
                f"{tid} 盲审={v.get('verdict')} "
                f"({v.get('_checker_model')}) conf={v.get('confidence')}")
            if classify_audit(v) != "pass":
                # 必须把缺陷打出来。只记 "reject" 时无法判断是
                # "产物真错" 还是 "检查者误判"，两者处置完全不同。
                for dd in (v.get("defects") or v.get("reasons") or [])[:2]:
                    log(f"      缺陷：{str(dd)[:140]}")
            if classify_audit(v) == "infra":
                # 三轮原地重试都失败：产物本身已经过验证，这里只是没拿到判断。
                # **不消耗返工轮次**，也不重跑执行者——本意只是"再问一次检查者"。
                note = (f"盲审上游不可用（3/3）："
                        f"{str((v.get('reasons') or ['?'])[0])[:80]}")
                log(f"  ✗ {tid} 盲审连续 3 次上游失败，放弃本轮"
                    f"（产物本身已通过验证，未消耗返工轮次）")
                break
            if classify_audit(v) == "pass":
                # **全局影响审查**（管理者）。任务自己过了验证与盲审，
                # 不代表它没碰到别人的接口。只有结构触发（共享路径/跨 topic
                # 写冲突/宽计划）才会真起审查会话；没触发就是本地免审。
                _mv = MGR_IO.review_task(
                    topic, task, changed, cls=cls,
                    diff=MGR_IO.diff_text(wd, changed), evidence=ev,
                    producer_model=em, log_fn=log)
                if str(_mv.get("verdict") or "") != "approve":
                    _mrs = [str(x) for x in (_mv.get("reasons") or []) if x]
                    _mch = [str(x) for x in (_mv.get("required_changes") or []) if x]
                    _imp = [str(x) for x in (_mv.get("impact") or []) if x]
                    if _mv.get("verdict") == "rework":
                        # 返工必须带**具体修改项**，不能只说"再改改"。
                        feedback = (_mch or _imp or
                                    ["管理者要求返工，但没给出修改项；"
                                     "先读 manager 记录再决定"])[:6]
                        note = f"管理者要求返工：{(_mrs or _mch or ['?'])[0]}"
                        log(f"  ↻ {tid} {note}")
                        continue
                    ok, note = False, (
                        f"管理者阻断：{(_mrs or _imp or ['?'])[0]}")
                    log(f"  ⛔ {tid} {note}")
                    break
                # note 会进任务账本：盲审的独立性没被证明时，不能只写"通过"。
                ok, note = True, ("验证+盲审+全局审查通过"
                                  if v.get("_cross_family") is True else
                                  "验证+盲审+全局审查通过（盲审未跨家族："
                                  "按自审看待，见 verify.json 的 blind 字段）")
                # 第二类检查（方案审查）：只出建议，**永不阻断**。
                # 规格 §二.3：测试通过不代表架构优秀，两类必须分开。
                pr = plan_review(task, wd, em)
                if pr:
                    _adv = str(pr.get("advice") or "")[:70]
                    log(f"  · {tid} 方案审查={pr.get('architecture')}"
                        + (f"｜{_adv}" if _adv else ""))
                else:
                    log(f"  · {tid} 方案审查未完成（上游错误），跳过")
            else:
                note = f"盲审驳回：{(v.get('defects') or v.get('reasons') or ['?'])[0]}"
                # 检查者的价值不在"驳回"两个字，在**指出问题在哪**。
                # 缺陷 + 理由 + 它没解决的问题，全部交回给执行者，
                # 这样返工才是"按单子改"，不是"再猜一遍"。
                feedback = [str(x) for x in
                            (v.get("defects") or [])
                            + (v.get("reasons") or [])
                            + (v.get("unresolved") or [])][:6]
                log(f"  ↻ {tid} 带 {len(feedback)} 条检查意见返工")
                continue
        if ok:
            # 结构化检查记录（规格 §二.3 要求的 8 个字段）
            rec = write_verify_record(topic, tid, ev, v, pr, rounds)
            log(f"  · {tid} 检查记录：证据 {len(rec['evidence'])} 条，"
                f"未解决 {len(rec['unresolved'])} 项，"
                f"建议集成={rec['recommend_integrate']}，独立性={rec.get('blind')}")
            cok, cmsg = commit_worktree(wd, task)
            if not cok and cmsg == "执行者没有产生任何改动" and not task.get("write_set"):
                # 空 write_set 的"零改动"不是幂等完成，是计划本身没产出物。
                ok, note = False, "计划没有产出物（write_set 为空）"
                log(f"  ✗ {tid} {note}")
                continue
            if not cok:
                # **零改动算不算完成，不在这判**。以前这里比对
                # `commit_worktree` 返回的中文文案，把"产物已在基线"当成
                # 成功、"计划没产出物"当成失败——而 workspace 那边一改文案
                # （2026-11-04 就是为这个卡的 topic），这里就悄悄全退化。
                # 现在这个决定只有一处：`flow.workspace._already_landed`，
                # 它看 git 的结构信息（工作区干净 + 写集都在 HEAD），返回
                # `True` 就直接往下合并。
                ok, note = False, cmsg
                log(f"  ✗ {tid} {cmsg}")
                continue
            mok, mmsg = merge(topic, task, ws)
            log(f"  {'✓' if mok else '✗'} {tid} {mmsg}")
            if not mok:
                ok, note = False, mmsg
            break
    try:
        used = tokens_since_mark(mark_task)
        SCHED.note_usage(cls, used["input"] + used["output"])
    except Exception:  # noqa: BLE001  # noqa: swallow（记不上 token 用量不影响这轮成败，只是额度账本少一条）
        pass
    # **收工时不作结论**，两种都要转成 stopped：
    #   · `stopped_hit`：会话被闸门拦下，这一轮确实什么都没跑；
    #   · 跑完了但没收工前已经拿到失败结论（盲审没审成、管理者没复核成）：
    #     这些结论的前提是"有东西可判"，而信号一到，缺的只是**我们自己的时间**。
    # 把它们写成 failed_retryable / stalled，下一班进程读到的是假故障，
    # 运维读到的是"这个任务不行"。v3 同一取舍见 `flow/review_loop.py`：
    # 「停止中：本产物好坏不作结论」。
    if not stopped_hit and not ok and SHUTDOWN.requested():
        stopped_hit = True
        note = f"停止中：{note or SHUTDOWN.reason()}"
    _state = ("stopped" if stopped_hit else
              "succeeded" if ok else
              # 「管理者阻断」= 需要人决策/会破坏自保路径。重试不会变好，
              # 所以和「连续零产出」一样归 stalled，不进自动返工队列。
              ("stalled" if note.startswith(("连续", "管理者阻断")) else
               ("failed_infra" if note.startswith("盲审上游")
                else "failed")))
    try:
        # 失败也要写 note。原来只在成功时写，于是账本只说
        # "失败了"，看的人分不清是产物不合格还是上游没额度。
        # stalled 单独一个状态：它和 failed_retryable 的处置不同，
        # 重试不会变好，必须换策略或交给人。
        #
        # **停止中不写账本**：任务留在原状态（通常是 pending），下一班进程
        # 起来照常重跑。写成 failed_retryable 就是给一次计划内的重启
        # 留下一条假失败，而 `resume_pending` 只认 pending/failed_retryable，
        # 于是这条记录既骗人又不会被续跑。
        if not stopped_hit:
            TP.set_state(topic, tid,
                         "succeeded" if ok else
                         ("stalled" if _state == "stalled"
                          else "failed_retryable"),
                         note)
    except Exception:  # noqa: BLE001  # noqa: swallow（这里只是提前落一次状态：真正的落账由 run_pool 的 _record 负责）
        pass
    # 收口：把这一轮的结果**返回**给调用方（run_pool 的 _record 负责写账本）。
    #
    # 这里原来写的是 `results[tid] = {...}` + `return res` —— 那是从旧版
    # 单体 run() 里搬出来时没改干净的残留：`results` 和 `res` 都是旧函数的
    # 局部变量，在 run_one 里**不存在**。后果不是"少写一条账本"，而是
    # 每个任务跑到最后一行都抛 NameError，被 run_pool 兜成
    # 「执行线程异常：NameError」，于是**合并成功也被记成失败**——
    # 闭环在最后一步断掉，而且日志里只看到"线程异常"。
    rec = {"id": tid, "goal": task["goal"], "rounds": rounds,
           "duration": round(time.time() - t_task, 1),
           "state": _state, "note": note}
    progress(topic, {"task": tid, "rounds": rounds, "ok": ok,
                     "duration": round(time.time() - t_task, 1),
                     "note": note, "tier": tier,
                     **tokens_since_mark(mark_task)})
    return rec


def _reap_orphan_sessions() -> int:
    """回收"父进程已经被硬杀"的 hermes 会话，返回杀了几个。

    实测 2026-11-01 23:13：`pkill -f pipeline.py` 之后，它拉起的执行者会话
    变成孤儿（ppid=1）继续跑。下一个任务再起一个，两个会话抢同一台 4GB
    机器——日志里没有任何异常，只表现为"变慢"和"模型额度莫名少了一截"。
    `supervise()` 里的 `proc.kill()` 只在**父进程还活着**时才跑得到，
    父进程被 SIGKILL 时没有 finally、没有 atexit，什么都没跑。

    只杀同时满足三条的：
      · 命令行里有 `--profile worker`（是我们拉起的，不是用户自己的 hermes）
      · ppid == 1（父进程已经没了）
      · 工作目录在 ~/builder/worktrees/ 下（是流水线的工作区）
    """
    killed = 0
    root = HOME / "builder" / "worktrees"
    try:
        pids = [p.name for p in Path("/proc").iterdir() if p.name.isdigit()]
    except OSError:  # noqa: swallow（没有 /proc 就不是 Linux，直接跳过）
        return 0
    for pid in pids:
        try:
            stat = (Path("/proc") / pid / "stat").read_text(encoding="utf-8")
            # comm 里可能有空格和括号，从最后一个 ')' 之后开始切
            fields = stat[stat.rindex(")") + 2:].split()
            ppid = int(fields[1])
            if ppid != 1:
                continue
            cmd = (Path("/proc") / pid / "cmdline").read_bytes().decode(
                "utf-8", "replace")
            if "--profile" not in cmd or "worker" not in cmd:
                continue
            cwd = Path(f"/proc/{pid}/cwd").resolve()
            if not str(cwd).startswith(str(root)):
                continue
            PPROC.terminate(int(pid), force=True)
            killed += 1
            log(f"  · 回收孤儿会话 pid={pid}（cwd={cwd.name}）")
        except (OSError, ValueError, IndexError):  # noqa: swallow（这个 pid 已消失或它的 /proc 行读不出：本轮跳过它，真活着的孤儿下一个 topic 开工时还会被扫到）
            continue
    return killed


def run(topic: str, goal: str, tier_arg: str = "", parallel: int = 0,
        dry_run: bool = False) -> int:
    """跑一个 topic 的一轮流水线。返回 0/1/2/3（见文档的返回码表）。

    `parallel` 默认 **0 = 自动**（和 CLI 一致）：实际并行度由
    `plan_parallelism()` 按内存/负载/本波任务数算。`life.py` 这类
    程序内调用不传这个参数，以前会拿到写死的 1（永远串行），
    现在拿到的是"能开几个开几个"。
    """
    ws = TOPICS / topic / "workspace"
    if not (TOPICS / topic / "meta.json").exists():
        log(f"没有 topic {topic}")
        return 1
    ensure_git(ws)
    # 上一轮被硬杀留下的会话会一直占着内存和模型额度，先收掉。
    _reap_orphan_sessions()

    # 开工前先回收被硬杀进程留下的实例记录。
    # 不做这一步的话，槽位会永久少一个（进程被 SIGKILL / 系统 halt 时
    # finally 里的 unregister 不会跑），而 can_start 只会说"资源不足"，
    # 看不出是僵尸占着。实测线上挂过一条 40 小时前的记录。
    try:
        _sw, _sw_why = SCHED.sweep()
        if _sw:
            log(f"  ♻ {_sw_why}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（回收失败不该拦住开工）
        log(f"  ! 实例回收失败（{type(exc).__name__}），继续")

    # 开工前问调度器：内存够不够、并发满没满、角色上限。**不自己判断。**
    ok_s, why_s = SCHED.can_start("planner")
    if not ok_s:
        log(f"✗ 调度器拒绝开工：{why_s}")
        return 1

    tier, why = decide_tier(goal, tier_arg)
    cls = SCHED.prio_of(topic, "task_assignment", "pipeline")
    log(f"优先级 {cls}（topic={topic}）")
    log(f"分级 {tier}（{why}）")

    # 把目标记进 meta.json。
    # 原来 `topic new` 只写 name/paused/role，**目标从来没被存过**——
    # 于是闲置复盘时每个项目都是"目标（未声明）"，只能靠猜。
    try:
        mp = TOPICS / topic / "meta.json"
        meta = read_json(mp)
        if not isinstance(meta, dict):
            meta = {}
        meta["goal"] = goal[:400]
        meta["last_goal_at"] = now()
        write_json(mp, meta)
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响开工）
        pass

    # ── 阶段 A：目标发现与评估（规格 §二.1）──
    # 原来这里直接进入拆任务，等于把"值不值得做 / 有没有可复用的东西"
    # 整个阶段删掉了。规格明确警告这样会退化成"带很多子工具的单 Agent"。
    #
    # **但续跑不能再评估一次**：账本里已有 pending 任务时，这次是接着
    # 上一轮干，不是新项目；评估把当前 topic 自己算成"重叠"，会直接判
    # "不值得做"，未完成任务永远续不上（实测 2026-11-02 16:44）。
    _resume_hint = resume_pending(topic)
    if _resume_hint:
        log(f"↺ 检测到 {len(_resume_hint)} 个未完成任务，跳过阶段 A 直接续跑")
    elif tier != "T0":
        asmt = assess(topic, goal, tier)
        if asmt is None:
            log("  · 阶段 A 未完成（模型不可用），按原计划继续")
        else:
            reuse = asmt.get("reuse") or []
            over = asmt.get("overlaps") or []
            log(f"  · 阶段 A：值得做={asmt.get('worth_doing')} "
                f"可复用={len(reuse)} 重叠={len(over)}")
            if reuse:
                log(f"    复用：{', '.join(str(x)[:30] for x in reuse[:3])}")
            if over:
                log(f"    重叠：{', '.join(str(x)[:24] for x in over[:3])}")
            if not asmt.get("worth_doing", True):
                log(f"  ✗ 阶段 A 判定不值得执行：{str(asmt.get('reason'))[:140]}")
                log(f"    评估已写入 topics/{topic}/assessment.json，未开工")
                return 3
    else:
        log("  · 阶段 A 跳过（T0 琐事，不值得多一次模型调用）")
    t_start = time.time()
    t_mark = token_mark()

    questions: list[str] = []
    prior_fail = ""
    replan = 0
    # 按 tid 记，不是按"第几次尝试"记。
    #
    # 原来这里是 list，重规划时**不清空**，于是同一个 t1 会有两条结果
    # （第 1 条 failed、第 2 条 succeeded），`all_ok` 永远 False → 返回 2(partial)。
    # 实测 2026-11-01 17:33：check_drift.py 明明验证+盲审通过并合并了，
    # 却被判成"部分完成"，不涨 done。
    # 用 dict 让"最后一次尝试"覆盖前一次，语义正确且不需要额外清空逻辑。
    results: dict[str, dict] = {}

    while True:
        # 规划前先看 P0：一次规划要 1-2 分钟（实测 20:46:46 → 20:48:49），
        # 只在执行后查 P0 的话，这段时间用户的紧急任务完全被忽略。
        pend0, pwhy0 = SCHED.p0_pending()
        if pend0:
            log(f"⇠ 规划前发现 P0（{pwhy0}），本轮不开工")
            deliver(topic, goal, list(results.values()), tier, tokens_since_mark(t_mark),
                    partial=True, reason=f"P0 抢占（规划前）：{pwhy0}")
            return 2
        # 账本里有上次没跑完的任务 → 续跑，不重新规划。
        # 这是"任务中断后能续做"的落点：pipeline 的任务不写队列文件，
        # bridge 捡不到，只能由 pipeline 自己续。
        pending = resume_pending(topic) if not results else []
        if pending:
            log(f"↺ 续跑 {len(pending)} 个未完成任务：" +
                "、".join(x["id"] for x in pending[:3]))
            tasks = pending
        else:
            log("规划中…")
            # 先算"这台机器现在能同时开几个"，再告诉规划者。
            # 它决定了"值得拆成几个任务"——拆多了排队没意义，拆少了浪费资源。
            _hint, _hint_why = _parallel_now(99, 99)
            if _hint > 1:
                log(f"  · 可用并行度 {_hint}（{_hint_why.split('｜')[-1][:40]}）")
            rc, tasks, raw = plan(topic, goal, tier, questions, prior_fail,
                                  parallel_hint=_hint)
            # 覆盖率检查：目标里点名的产物，计划必须全部覆盖。
            # 规划者会悄悄缩小目标（实测：要 3 个文件只交了 1 个，还报"完成"）。
            # 漏了就**带着缺失清单重规划一次**——比跑完再发现便宜得多。
            if tasks:
                _miss = goal_uncovered(goal, tasks)
                if _miss:
                    log(f"  ! 目标点名了 {len(_miss)} 个产物，计划未覆盖："
                        f"{'、'.join(_miss[:4])}")
                    log("  ↻ 带着缺失清单重新规划（第 1 次）")
                    _rc2, _t2, _raw2 = plan(
                        topic, goal, tier, questions,
                        prior_fail=("上一版计划漏掉了目标里点名的产物，必须全部覆盖："
                                    + "、".join(_miss)),
                        parallel_hint=_hint)
                    if _t2:
                        tasks, raw = _t2, _raw2
                        _miss2 = goal_uncovered(goal, tasks)
                        if _miss2:
                            log(f"  ! 重规划后仍未覆盖：{'、'.join(_miss2[:4])}"
                                f"（继续执行，交付报告里会标出来）")
                        else:
                            log("  ✓ 重规划后已覆盖全部点名产物")
            if not tasks:
                log(f"✗ 规划失败（rc={rc}）：{raw[:200]}")
                # **上游不可用不是失败。**
                # 实测 2026-11-02 01:33：所有 provider 连续失败，规划者回
                # "No reply: every provider in the fallback chain kept failing"，
                # 这一条被记成"project 未通过（连续 1/3）"——把一次 502
                # 算成"审查没过"，三次就进 30 分钟长冷却。
                # 返回 4 让上层判 infra：不计三振、退避后重试。
                _up = ("no reply", "provider", "fallback", "rate limit",
                       "timed out", "connection", "502", "503", "429")
                _low = raw.lower()
                if any(k in _low for k in _up):
                    deliver(topic, goal, list(results.values()), tier,
                            tokens_since_mark(t_mark), partial=True,
                            reason="规划阶段上游不可用（不计失败）")
                    return 4
                deliver(topic, goal, list(results.values()), tier, tokens_since_mark(t_mark),
                        partial=True, reason="规划未产出可执行任务")
                return 1
        _mode = ""
        if not pending:
            try:
                _mode = str((_sessions_port().read(f"{topic}/plan.json", {}) or {}
                             ).get("mode") or "")
            except Exception:  # noqa: BLE001  # noqa: swallow（plan.json 还没写过 mode：这行形态日志不打印，任务照常按规划者的输出派发）
                pass
        if _mode:
            log(f"形态 mode={_mode}（由规划者决定，控制面不覆盖）")
        log(f"共 {len(tasks)} 个任务：" +
            "、".join(f"{t['id']}[{t.get('role') or 'executor'}]"
                      f"({len(t['write_set'])}文件/"
                      f"{t.get('difficulty') or 'normal'})" for t in tasks))

        # 规划检查者：在派活前把不合规的计划挡掉。
        # 这一步以前**不存在**——执行有越界检查、产物有验证、结果有盲审，
        # 唯独"计划本身"没人看。计划错了，后面每一道闸都在为一个错误的
        # 目标做正确的事，而那是最贵的浪费。
        _plan_bad = check_plan(tasks)
        if _plan_bad:
            for _tid, _probs in _plan_bad.items():
                log(f"  ⊘ {_tid} 计划不合规：{'；'.join(_probs[:2])}")
            # **先给规划者一次改的机会**：把闸门的具体意见原样喂回去重规划。
            # 不重规划就直接判失败，等于让闸门替规划者背锅——
            # 实测 2026-11-02 01:36 与 01:47 各撞一次"验证命令全部恒真"，
            # 两次都被记成"project 未通过"，三次就进了 30 分钟长冷却，
            # 而系统一次错都没犯（闸门恰恰在正常工作）。
            if not pending:
                _why = "；".join(f"{k}: {'/'.join(v[:2])}"
                                 for k, v in list(_plan_bad.items())[:3])
                log("  ↻ 带着闸门意见重新规划（第 1 次）")
                _rc3, _t3, _raw3 = plan(
                    topic, goal, tier, questions,
                    prior_fail="上一版计划被闸门拦下，必须修正：" + _why,
                    parallel_hint=_hint)
                if _t3:
                    tasks, raw = _t3, _raw3
                    _plan_bad = check_plan(tasks)
            for _tid, _probs in _plan_bad.items():
                results[_tid] = {"id": _tid, "goal": next(
                    (t.get("goal") or "" for t in tasks if t.get("id") == _tid), ""),
                    "rounds": 0, "duration": 0.0, "state": "blocked",
                    "note": "计划不合规：" + "；".join(_probs[:2])}
            tasks = [t for t in tasks if str(t.get("id") or "") not in _plan_bad]
            if not tasks:
                log("  ⊘ 重规划后计划仍不合规——按「没做成」上报，**不计失败**")
                deliver(topic, goal, list(results.values()), tier,
                        tokens_since_mark(t_mark), partial=True,
                        reason="计划被闸门拦下（验证命令恒真/路径非法等），未执行")
                return 2
        # 系统管理者：**计划层面**的全局影响审查。
        #
        # 规划闸门（check_plan）判"这份计划自己合不合法"；
        # 管理者判"这份计划放进整个系统会不会碰到别人"——共享接口、
        # 其他 topic 正在写的同一文件、服务启动路径、跨目录的大改。
        # 只有结构触发才起会话；没触发就是本地免审（不烧模型调用）。
        if tasks and not pending:
            _mgr_plan = MGR_IO.review_plan(topic, goal, tasks, cls=cls,
                                           log_fn=log)
            if _mgr_plan.get("verdict") == "rework":
                _mch = [str(x) for x in (_mgr_plan.get("required_changes") or [])][:8]
                _mwhy = "；".join(_mch) or "；".join(
                    str(x) for x in (_mgr_plan.get("reasons") or [])[:3])
                log("  ↻ 管理者要求修改计划（第 1 次）")
                _rc4, _t4, _raw4 = plan(
                    topic, goal, tier, questions,
                    prior_fail="系统管理者审阅了上一版计划，要求修改：" + _mwhy,
                    parallel_hint=_hint)
                if _t4:
                    tasks, raw = _t4, _raw4
                    # 重规划必须重新过规划闸门：修了管理者的意见、
                    # 却又塞进恒真验证命令的计划不能放行。
                    _pb2 = check_plan(tasks)
                    for _tid, _probs in _pb2.items():
                        log(f"  ⊘ {_tid} 重规划后不合规：{'；'.join(_probs[:2])}")
                        results[_tid] = {"id": _tid, "goal": next(
                            (t.get("goal") or "" for t in tasks
                             if t.get("id") == _tid), ""),
                            "rounds": 0, "duration": 0.0, "state": "blocked",
                            "note": "管理者重规划后计划仍不合规："
                                    + "；".join(_probs[:2])}
                    tasks = [t for t in tasks
                             if str(t.get("id") or "") not in _pb2]
                    if not tasks:
                        deliver(topic, goal, list(results.values()), tier,
                                tokens_since_mark(t_mark), partial=True,
                                reason="管理者要求重规划后，计划仍不合规，未执行")
                        return 2
                    _mgr_plan = MGR_IO.review_plan(topic, goal, tasks, cls=cls,
                                                   log_fn=log)
                else:
                    log("  ✗ 管理者要求重规划，但规划失败（按未放行处理）")
            if str(_mgr_plan.get("verdict") or "") != "approve":
                _mwhy = "；".join(str(x) for x in (
                    _mgr_plan.get("reasons") or _mgr_plan.get("impact")
                    or _mgr_plan.get("required_changes") or ["?"])[:2])
                for _t in tasks:
                    results[str(_t.get("id"))] = {
                        "id": _t.get("id"), "goal": _t.get("goal") or "",
                        "rounds": 0, "duration": 0.0, "state": "blocked",
                        "note": f"管理者未放行计划：{_mwhy}"}
                log(f"  ⛔ 管理者未放行计划：{_mwhy}")
                deliver(topic, goal, list(results.values()), tier,
                        tokens_since_mark(t_mark), partial=True,
                        reason=f"系统管理者未放行计划：{_mwhy}")
                return 2

        if dry_run:
            print(json.dumps(tasks, ensure_ascii=False, indent=2))
            return 0

        # 登记到 topic 账本（不落队列文件，避免 bridge 重复执行）。
        # 没有这一步，书记员取不到 verify_commands、看板也看不到任务。
        #
        # 先把本次运行的 id 改成唯一值，再登记。
        #
        # 为什么必须：planner 每次都给 t1/t2 这种固定 id，而 TP.add_task()
        # 遇到重名**直接返回「已存在」并静默丢弃**。原来这里没检查返回值，
        # 于是执行照常进行，最后 set_state() 更新的是**上一个任务**。
        # 实测 2026-11-01：arch 的新任务（写 check_drift.py）跑完后，账本里
        # t1 的 goal 还是上一轮的「写 ARCH-DESIGN.md」，状态却变成了
        # succeeded——历史丢了，看板显示的也是错的。
        #
        # 后缀用 HHMMSS：同一天里两次完整流水线不可能落在同一秒，且可读。
        if not pending:
            _suf = datetime.now().strftime("%H%M%S")
            _remap = {t["id"]: f"{t['id']}-{_suf}" for t in tasks}
            for _t in tasks:
                _t["id"] = _remap[_t["id"]]
                _t["depends_on"] = [_remap.get(d, d)
                                    for d in (_t.get("depends_on") or [])]
            log(f"任务 id 加后缀 -{_suf}（避免覆盖账本历史）")

        _reg_failed: set[str] = set()
        for tk in tasks if not pending else []:
            tk["verify_commands"] = ensure_verify(tk)
            rc, why = TP.add_task(topic, tk["id"],
                                  tk.get("role") or "executor", tk["goal"],
                                  tk["verify_commands"], tk["depends_on"],
                                  write_set=tk["write_set"])
            if rc != 0:
                # **登记失败就不执行**。
                # 原来这里是"仍会执行，看板看不到"——实测的后果不是"看不到"，
                # 而是 set_state 更新到上一个任务、账本历史被覆盖、项目释放判定
                # 基于错数据。账本不可信时继续推进，等于把整条观测链弄脏。
                _reg_failed.add(tk["id"])
                log(f"  ✗ {tk['id']} 登记账本失败：{why} → 跳过不执行")

        pend1, pwhy1 = SCHED.p0_pending()
        if pend1:
            log(f"⇠ 规划完成后发现 P0（{pwhy1}），不进入执行")
            deliver(topic, goal, list(results.values()), tier, tokens_since_mark(t_mark),
                    partial=True, reason=f"P0 抢占（执行前）：{pwhy1}")
            return 2

        waves = schedule(tasks)
        log(f"调度：{len(waves)} 个波次" +
            "；".join(f"第{i+1}波={[t['id'] for t in w]}" for i, w in enumerate(waves)))

        done: dict[str, bool] = {}
        for wi, wave in enumerate(waves):
            runnable: list[dict] = []
            for task in wave:
                tid = task["id"]
                gate, gwhy = wave_gate(
                    task, done, _reg_failed,
                    satisfied={k for k, v in done.items() if v} | ledger_ok(topic))
                if gate == GATE_SKIP_REG:
                    log(f"  · {tid} 跳过：{gwhy}")
                    results[tid] = {"id": tid, "goal": task["goal"], "rounds": 0,
                                    "duration": 0.0, "state": "failed",
                                    "note": gwhy}
                    continue
                if gate == GATE_SKIP_DEP:
                    # **必须落账**。原来这里只 continue，于是这条任务在
                    # `results` 里不存在，收尾 `all(results.values())` 看不见它，
                    # 整轮被报成"全部成功"、返回 0 —— 任务没跑、账本永远 pending。
                    # 标 paused 而不是 failed：它不是做错了，是没轮到。
                    log(f"  · {tid} 跳过：{gwhy}")
                    try:
                        TP.set_state(topic, tid, "paused", gwhy)
                    except Exception as exc:  # noqa: BLE001
                        # 落账失败必须喊出来：账本停在 pending，下一轮 resume
                        # 会把它当"没跑过"重新捡起来，而这轮的汇总里它已经是 blocked。
                        log(f"  ! {tid} 账本没落上：{type(exc).__name__}: {exc}")
                    results[tid] = {"id": tid, "goal": task["goal"], "rounds": 0,
                                    "duration": 0.0, "state": "blocked",
                                    "note": gwhy}
                    continue
                # 冻结区拦截：在**调模型之前**判，省掉一整轮执行+审计。
                # 这类任务不是"做错了"，是"不该由它做"——标 paused 交给人，
                # 不计入失败、不进重规划。
                fh = frozen_hit(task.get("write_set") or [])
                if fh:
                    note = f"触碰冻结区（{', '.join(fh[:3])}），交给人"
                    log(f"  ⊘ {tid} {note}")
                    try:
                        TP.set_state(topic, tid, "paused", note)
                    except Exception as exc:  # noqa: BLE001
                        log(f"  ! {tid} 冻结区拦截没落进账本：{type(exc).__name__}: {exc}")
                    results[tid] = {"id": tid, "goal": task["goal"], "rounds": 0,
                                    "duration": 0.0, "state": "blocked",
                                    "note": note}
                    continue
                runnable.append(task)

            # ── 有界并发：队列 + 补位，不是"分波空等" ──
            #
            # 波只是**依赖与写集的静态划分**，不是执行单位。真正执行时把
            # 整波交给 run_pool：完成一个立刻补下一个，同时在跑的数量由
            # plan_parallelism() 按真实内存/负载决定。
            if not runnable:
                continue
            # --parallel 0 = 自动：把上限交给设备和波宽，不预设一个数。
            _n, _why = _parallel_now(parallel, len(runnable))
            if _n <= 0:
                # 装不下就**等内存**，不假装"还能开一个"。
                # 等不到就暂缓这一波（blocked + 账本 paused），下次续跑。
                _n, _why = _wait_for_mem(parallel, len(runnable))
            if _n <= 0:
                log(f"  ⏸ 暂缓本波：{_why}")
                for _t in runnable:
                    _tid = _t["id"]
                    try:
                        TP.set_state(topic, _tid, "paused", f"资源暂缓：{_why}")
                    except Exception as exc:  # noqa: BLE001
                        log(f"  ! {_tid} 暂缓没落进账本：{type(exc).__name__}: {exc}")
                    results[_tid] = {"id": _tid, "goal": _t["goal"], "rounds": 0,
                                     "duration": 0.0, "state": "blocked",
                                     "note": f"资源暂缓：{_why}"}
                continue
            # ── 模型参与调度：只在确定性安全边界**之内** ──
            #
            # `schedule()` 已经保证同波任务依赖满足、写集不相交；顾问只能
            # 决定"谁先出队"和"并发往下收多少"。不能加/删/挪任务，也不能
            # 突破 `_n`（资源公式算出的硬上限）。顾问挂了就按 planner 的
            # priority + 输入顺序执行——它是增强，不是新的单点。
            _adv = None
            if len(runnable) > 1:
                try:
                    _adv = DISPATCH_IO.advise(
                        topic, runnable, _n, wave=wi,
                        recent=_recent_brief(results), log_fn=log)
                    runnable = DSPATCH.apply_order(runnable, _adv)
                    _n = max(1, min(_n, int(_adv.get("max_parallel") or _n)))
                except Exception as exc:  # noqa: BLE001
                    log(f"  ! 调度顾问异常（{type(exc).__name__}: {exc}），"
                        f"按确定性规则执行")
                    _adv = None
            if _adv and _adv.get("source") == "model" and len(runnable) > 1:
                log("  ⇉ 顾问顺序：" +
                    " → ".join(str(t.get("id") or "") for t in runnable))
            log(f"  ⇉ 并行度 {_n}：{_why}")
            _wres = run_pool(
                runnable,
                lambda t: run_one(topic, t, ws, tier, cls, questions),
                max_workers=_n,
                satisfied={k for k, v in done.items() if v} | ledger_ok(topic))
            for _tid, _r in _wres.items():
                results[_tid] = _r
                if _r.get("state") == "succeeded":
                    done[_tid] = True
                elif _r.get("state") == "blocked":
                    # 池子里因为"上游失败/成环"被判 blocked 的任务也要落账。
                    # 不写的话账本永远停在 pending：人看不出它是被阻塞的，
                    # 下次 resume_pending 还会把它捡回来当"没跑过"。
                    try:
                        TP.set_state(topic, _tid, "paused",
                                     str(_r.get("note") or "被阻塞"))
                    except Exception as exc:  # noqa: BLE001
                        log(f"  ! {_tid} 阻塞状态没落进账本：{type(exc).__name__}: {exc}")

        # 必须对着**任务清单**判，不能对着 results 判：
        # 被跳过的任务不在 results 里，`all(空集合)` 是 True。
        all_ok = all_succeeded(results, tasks)
        if all_ok:
            break
        # 有任务被判 stalled → **不再重规划同一个目标**。
        # 重规划只会生成同一个任务（同样的 goal / 文件 / 难度），
        # 然后同样零产出，形成活锁。实测：3 轮失败 → 重规划 → 又 3 轮，无限循环。
        if any(r["state"] == "stalled" for r in results.values()):
            log("⛔ 有任务连续零产出（stalled），停止重规划——"
                "同样的目标再跑一遍不会变好，需要换策略或交给人")
            break
        if replan < _cap("max_replan"):
            replan += 1
            prior_fail = "；".join(r["note"] for r in results.values()
                                  if r["state"] != "succeeded")
            log(f"↻ 有任务未过，规划者重规划（第 {replan} 次）")
            continue
        break

    tokens = tokens_since_mark(t_mark)
    partial = not all(r["state"] == "succeeded" for r in results.values())
    # deliver() 自己会把报告打到 stdout（那是用户真正看到的那一份），
    # 这里不再重复打印——原来两处都打，交付报告在终端里出现两遍。
    text = deliver(topic, goal, list(results.values()), tier, tokens, partial=partial,
                   reason="；".join(r["note"] for r in results.values()
                                   if r["state"] != "succeeded")[:300] if partial else "")
    return 0 if not partial else 2


def main() -> int:
    print(
        "经典 Pipeline CLI 已退役；请使用 `agent-stack submit` 提交 Quad-Step Unit 目标。\n"
        "此模块仅保留供现存兼容库调用。",
        file=sys.stderr,
    )
    return 2

if __name__ == "__main__":
    sys.exit(main())
