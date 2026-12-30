#!/usr/bin/env python3
"""agent-bridge.py — 把 agent 之间的消息真正投递给对方（事件驱动）

背景
----
`~/.hermes/autonomous/agent_communication.py` 实现了完整的文件式消息队列
（send_message / receive_messages / broadcast），但**没有任何模块引用它**，
等于写好了没接线。worker 是靠定时轮询任务文件起的，agent 之间无法互相写 prompt。

这个 bridge 补上那一环：

    某个 agent 写一条 request 消息给另一个 agent
        → 消息落到 message_queue/<对方>/*.json
        → systemd **path unit**（inotify）立刻触发本脚本
        → 信息问答只调用无工具 model.complete；工作请求只经 intake.submit
        → 回写 answered / submitted 回执，response 不触发下一轮

全程没有定时器。**但触发不是"消息文件一出现"**：systemd 的 path 单元
监听的是 message_queue **这一层目录的内容变化**，不递归到子目录，而消息
恰好落在 message_queue/<agent>/ 里。所以发信方写完消息后要在队列根目录
**新建**一个 .wake（见 agent_communication.send_message），这一敲才把本脚本
拉起来。处理完就退出。

可靠性设计（2026-10-30 加固）
----------------------------
* **先认领再执行**：消息在执行前就 mark_read。原来是跑完才标记，
  并发触发时同一条消息会被执行两遍（一次完整的 LLM 任务，很贵）。
* **单实例锁**：flock 保证同一时刻只有一个 bridge 在跑，手工调用也不会撞车。
* **排空循环**：systemd 在服务处于 activating 时收到的新触发会被合并，
  处理期间落地的消息可能**永久丢唤醒**。所以一轮跑完再看一遍队列，
  有新的就继续，直到没有新消息为止。
* **闸门与脚本层一致**：深度取 delegation.max_depth()（面板/环境变量），取
  环境变量与消息 hops 的较大值，消息前缀被改写也不会把计数清零。
* **问答无工具**：所有 request 都用薄补全，不按文本长短授予执行能力；
  task_assignment、带 verify 的旧 request 和 topic 队列只提交受审目标。
* **小时熔断（2026-10-30）**：每小时最多起 N 个会话。深度闸门挡嵌套，
  挡不住"同层反复触发"的消息环路。

用法
----
    agent-bridge.py                # 处理一轮（由 path unit 调用）
    agent-bridge.py --dry-run      # 只打印会做什么
    agent-bridge.py --max 3        # 一轮最多处理 3 条
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import filelock as FILELOCK  # 唯一文件锁实现（跨平台）
from agent_stack.runtime import shutdown as SHUTDOWN  # 进程级停止旗（v2/v3 同一面）

from agent_stack.runtime.paths import hermes_dir as _hermes_dir
from agent_stack.runtime.paths import home as _paths_home
from agent_stack.runtime.paths import life_dir as _life_dir
from agent_stack.runtime.paths import topics_dir as _topics_dir

AUTONOMOUS = _hermes_dir() / "autonomous"
sys.path.insert(0, str(AUTONOMOUS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import liveness as LIVE  # noqa: E402  进程/会话死活判定（不用秒表猜）

_COMM_ERROR: Exception | None = None
_COMM_BACKEND = "hermes"
try:
    from agent_communication import (  # noqa: E402
        Message,
        broadcast,
        list_agents,
        mark_read,
        receive_messages,
        send_message,
    )
except Exception as exc:  # noqa: BLE001
    # 消息队列本身只是磁盘目录契约（agent_stack.gateways.message.queue）：
    # 没装 Hermes 的机器退回仓库自己的兼容实现 hermes_compat（与 tell.py /
    # room.py 同一份回退），不再让整条 bridge 因为缺第三方模块停摆。
    # 只有连仓库包都导不进来时才保留原 fail-fast（纯逻辑测试仍可 import）。
    try:
        from agent_stack.gateways.message import hermes_compat as _COMPAT
        Message = _COMPAT.Message
        broadcast = _COMPAT.broadcast
        list_agents = _COMPAT.list_agents
        mark_read = _COMPAT.mark_read
        receive_messages = _COMPAT.receive_messages
        send_message = _COMPAT.send_message
        _COMM_BACKEND = f"local-queue（Hermes agent_communication 不可用：{exc}）"
        print("! 未找到 Hermes agent_communication，bridge 改用本地消息队列兼容层："
              f"{_COMPAT.queue_root()}", file=sys.stderr)
    except Exception as exc2:  # noqa: BLE001
        _COMM_ERROR = exc

        def _comm_missing(*_args, **_kwargs):
            raise RuntimeError(
                f"消息队列不可用（agent_communication 与本地兼容层都导入失败："
                f"{exc} / {exc2}）")

        class Message:  # type: ignore[no-redef]
            """最小兜底数据类：只让纯逻辑测试可构造，不替代外部真实消息类。"""

            def __init__(self, sender: str = "", recipient: str = "",
                         content: str = "", type: str = "",
                         priority: str = "normal", **extra) -> None:
                self.sender = sender
                self.recipient = recipient
                self.content = content
                self.type = type
                self.priority = priority
                for key, value in extra.items():
                    setattr(self, key, value)

        broadcast = list_agents = mark_read = receive_messages = send_message = _comm_missing

HERMES = os.environ.get("HERMES_BIN", str(_paths_home() / ".local" / "bin" / "hermes"))
STACK = Path(__file__).resolve().parent.parent
LOG = AUTONOMOUS / "logs" / "agent-bridge.log"
LOCK = AUTONOMOUS / "logs" / "agent-bridge.lock"

# 只有这两种消息会触发执行。response / status_report 等不触发，
# 否则会形成 ping-pong 死循环。
TRIGGERING = {"request", "task_assignment"}

# 人类的信箱。投递给它 ≠ 让模型**代替**它决定：这类消息留在原地给看板看。
# 若真去跑，系统就把自己给自己派活当成了"人下的指令"——自主系统里最
# 方便的伪造审批入口，必须从路径上堵掉。
HUMAN_MAILBOX = {"human"}

# 嵌套深度上限。**唯一实现在 delegation.max_depth()**：环境变量 → 面板
# turns.recursion_max_depth → 出厂值。这里留一个常数只作为"delegation 都读不到"
# 时的最后退路。
#
# 以前四处各写一份（插件层、tell.py、room.py、本桥都硬编码 3），
# 注释还写着"共用同一个环境变量，避免对不上"——共用 env 只是让四处
# **可以**一致，面板上那一行仍然管不到这条路。现在四处读同一个函数。
MAX_DEPTH = int(os.environ.get("AGENT_STACK_MAX_DEPTH", "3"))


def _depth_limit() -> int:
    """这条消息允许再往下走几层。判定只在 delegation 里有一份。

    本桥是一次性进程（path unit 每次敲门起一次），所以每次调用都读到最新面板值；
    delegation 读不到时才退回上面那个常数。
    """
    try:
        import delegation as DELEG
        return DELEG.max_depth()
    except Exception:  # noqa: BLE001  # noqa: swallow（delegation 不可用时常数仍在，闸门不会消失）
        return MAX_DEPTH

# 认领超时：超过这个时间还停在 claimed/running，说明执行它的进程已经死了，
# 消息回到可重试状态。不是"多久算慢"，是"多久算死"。
CLAIM_TIMEOUT = int(os.environ.get("AGENT_BRIDGE_CLAIM_TIMEOUT", "900"))
MAX_ATTEMPTS = int(os.environ.get("AGENT_BRIDGE_MAX_ATTEMPTS", "3"))
# 仅保留旧 helper 的兼容常量；消息不使用工具集覆盖或文本分类来授予能力。
TOOLSETS = ""
LITE_TOOLSETS = ""
# 多少字符以内算"短消息"。60 是实测出来的分界：再长通常就带着真实指令了。
LITE_MAX_CHARS = int(os.environ.get("AGENT_BRIDGE_LITE_MAX_CHARS", "60"))

# 含这些词就不是琐碎消息——哪怕很短也得给完整能力（要改文件、要查资料）。
TASK_VERBS = (
    "写", "改", "修", "创建", "生成", "部署", "安装", "查", "搜", "调研", "分析",
    "审计", "重构", "实现", "测试", "执行", "运行", "跑", "删", "迁移", "配置",
    "review", "audit", "fix", "write", "create", "install", "deploy", "refactor",
)

# 每小时最多起多少个 agent 会话。熔断器：消息环路一旦出现，没有这道闸
# 就是无限烧 token（实测过一次 kanban 重派 16 分钟烧 30 万）。
# 值来自限额面板（0 = 不限量）；环境变量仍是运维显式覆盖。
# 注意这条**不是**唯一防跑飞的东西：MAX_DEPTH / MAX_ATTEMPTS 才是封顶环路的那两道。
# 它们不允许取 0（0 层 = 谁也别想协作），所以面板上的量程从 1 起。
# 2026-11-03：深度已经进面板（turns.recursion_max_depth，四处共用一个读数）；
# MAX_ATTEMPTS 仍是环境变量——它是"这条消息重试几次算死"的可靠性参数，
# 不是能力闸门，调它不会让 agent 多做任何事。
def _bridge_max_runs() -> int:
    env = os.environ.get("AGENT_BRIDGE_MAX_RUNS_PER_HOUR")
    if env is not None:
        try:
            return int(env)
        except ValueError:
            # 运维在单元文件里写了个非整数：这是**显式意图**写坏了，
            # 悄悄忽略就等于他的覆盖没生效还以为生效了。喊一声再退回面板值。
            # 用 print 而不是 log()：本函数在 import 期就被 MAX_RUNS_PER_HOUR
            # 调用，那时 log() 还没定义，用它会 NameError 把 bridge 弄死。
            print(f"[bridge] ! AGENT_BRIDGE_MAX_RUNS_PER_HOUR='{env}' 不是整数，"
                  f"忽略它，改用限额面板的值", file=sys.stderr, flush=True)
    try:
        from agent_stack import limits as _L
        v = _L.get("bridge.max_runs_per_hour")
        if v is not None:
            return int(v)
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了退回原常量）
        pass
    return 20


MAX_RUNS_PER_HOUR = _bridge_max_runs()
RUNS_COUNTER = AUTONOMOUS / "state" / "bridge-runs.json"

def _budget_seconds(raw=None, override=None) -> int | None:
    """把预算值解释成"秒"，`None` = **不设墙钟上限**。

    为什么必须有一个纯函数：`config/scheduler.json` 里 `max_seconds=0`
    表示"不设墙钟"（调查类任务没有可预估时长，300 秒只会得到连续超时），
    而 `proc.communicate(timeout=0)` 会**立刻**抛 TimeoutExpired——
    等于把"不限时"实现成了"禁止运行"。所有 0/负数都必须经过这里变成 None。

    `override` 默认取 `AGENT_BRIDGE_TIMEOUT`：运维要临时封顶时写秒数。
    非法值（不是整数）**忽略并退回 raw**，不静默变成"不限时"——
    一个拼错的变量名不该把熔断关掉。
    """
    if override is None:
        override = os.environ.get("AGENT_BRIDGE_TIMEOUT")
    text = str(override).strip() if override is not None else ""
    if text:
        try:
            secs = int(text)
        except (TypeError, ValueError):
            secs = None
        if secs is not None:
            return secs if secs > 0 else None
    try:
        secs = int(raw or 0)
    except (TypeError, ValueError):
        secs = 0
    return secs if secs > 0 else None


# 单会话超时：默认取调度器的任务预算。**0 表示不设墙钟**（见上面的函数）。
# 600 秒 × 3 次重试 = 30 分钟卡一个任务，实测发生过；而 0 秒直接
# TimeoutExpired 又走向另一个极端（一启动就"超时"）。
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import scheduler as _SCHED
    TIMEOUT = _budget_seconds(_SCHED.task_budget()[0])
except Exception:  # noqa: BLE001
    TIMEOUT = _budget_seconds(300)



QUEUE = AUTONOMOUS / "message_queue"

# Topic 队列（第 2 步）：~/topics/<t>/queue/<role>/*.json
# 与旧队列**并存**：旧路径照旧处理，topic 队列额外处理一遍。
TOPICS = _topics_dir()
# **只用于"还没记下 pid 就崩了"的兜底**，不是死活判据。
# 正常路径写进了 `worker_pid`：进程活着就一直等，死了立刻回收。
STALE_PROCESSING_S = int(os.environ.get("BRIDGE_STALE_PROCESSING_S", "900"))
try:
    import topic as TOPIC
except Exception:  # noqa: BLE001  # noqa: swallow（topic模块导入失败记None，桥的其余消息路径不依赖它）
    TOPIC = None


def _msg_file(agent: str, msg_id: str) -> Path | None:
    """消息落在 message_queue/<agent>/<message_id>.json。"""
    p = QUEUE / agent / f"{msg_id}.json"
    if p.exists():
        return p
    for f in (QUEUE / agent).glob("*.json"):
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("message_id") == msg_id:
                return f
        except Exception:  # noqa: BLE001  # noqa: swallow（队列里的坏 JSON 跳过，继续找匹配 message_id 的那个文件）
            continue
    return None


def _read_state(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（桥状态文件读坏按空状态起步，已读标记靠兼容格式兜底）
        return {}
    # 兼容旧格式：早先只有 read 布尔值，没有 state。
    # 已读的老消息必须视为已完成，否则升级后会重跑历史任务。
    legacy_done = bool(d.get("read")) and not d.get("state")
    return {
        "state": d.get("state") or ("succeeded" if legacy_done else "pending"),
        "claimed_at": float(d.get("claimed_at") or 0),
        "attempts": int(d.get("attempts") or 0),
        "worker": d.get("worker") or "",
        "worker_pid": int(d.get("worker_pid") or 0),
        # 消息线的验收标准。`Message` 数据类没有这个字段（它是外部库的固定
        # schema），所以它只存在于落盘的 JSON 里——不在这里带出来，
        # 回写就永远只能标 `answered`。
        "verify_commands": _verify_requirements(d.get("verify_commands")),
        "requires_submission": (d.get("type") == "task_assignment"
                                or "verify_commands" in d),
    }


def _patch_state(path: Path, **kw) -> None:
    """原子写回状态：先写临时文件再 replace，避免半截 JSON。"""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（状态读不出就整块不写回：宁可停在旧值，也别把半截 JSON 补全当成新状态）
        return
    d.update(kw)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _pid_alive(pid: int) -> bool:
    """活着的非僵尸进程。僵尸不算活着——它已经不会再产出了。"""
    return LIVE.pid_alive(int(pid or 0))


def _eligible(st: dict, now_ts: float) -> tuple[bool, str]:
    """能不能执行这条消息。

    状态机：pending → claimed → running → succeeded
            失败分 failed_retryable（还能试）/ failed_terminal（别试了）

    **判活看 pid，不看时间。**
    原来看"认领超过 900 秒就认为执行者死了"。问题是：bridge 被 systemd 停掉
    或 OOM kill 时，它 spawn 的 `hermes -z` 子进程**可能作为孤儿继续跑**。
    这时按时间判定就会重新认领，同一个任务被跑第二遍——每次都是一整轮 LLM。
    现在：子进程 pid 还活着 → 一律视为"正在执行"，不管过了多久；
    pid 已经死了 → 立刻允许恢复。`CLAIM_TIMEOUT` 只覆盖"还没记下 pid
    就崩了"的窗口，不再用来判一个**已知**死进程。
    """
    state = st["state"]
    if state in ("succeeded", "answered", "submitted", "skipped", "failed_terminal"):
        return False, state
    if state == "failed_retryable":
        if st["attempts"] >= MAX_ATTEMPTS:
            return False, "重试次数用尽"
        return True, state
    if state in ("claimed", "running"):
        pid = int(st.get("worker_pid") or 0)
        if pid:
            # **记录过 pid 就以它为准**：活着就一直等，死了立刻可恢复。
            # 不再"再等满 900 秒"——那是把已知事实当未知重算一遍。
            if _pid_alive(pid):
                return False, f"执行者进程 {pid} 仍存活"
            return True, f"执行者进程 {pid} 已退出"
        # 还没记下 pid：只可能是"刚认领、尚未 spawn"的窗口。
        if now_ts - st["claimed_at"] < CLAIM_TIMEOUT:
            return False, "正在执行（尚未记下 pid）"
        return True, "认领超时且没有 pid 记录"
    return True, state


def _claim(path: Path, agent: str, attempts: int) -> None:
    # worker_pid 必须清零：重新认领时不能继承上一轮的 pid，
    # 否则新执行者会被误判成"旧进程还活着"而永远拿不到这条消息。
    _patch_state(path, state="claimed", claimed_at=time.time(),
                 worker=agent, attempts=attempts, worker_pid=0)


def _finish(path: Path, ok: bool, attempts: int, note: str = "",
            success_state: str = "answered") -> str:
    if ok:
        _patch_state(path, state=success_state, finished_at=time.time(), worker_pid=0)
        return success_state
    if attempts >= MAX_ATTEMPTS:
        _patch_state(path, state="failed_terminal", finished_at=time.time(),
                     error=note[:200], worker_pid=0)
        return "failed_terminal"
    _patch_state(path, state="failed_retryable", error=note[:200], worker_pid=0)
    return "failed_retryable"


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（上一行已经 print（journal 收得到），落副本失败不再叠一层噪声）
        pass


def acquire_lock():
    """单实例锁。拿不到说明另一轮正在跑，它会把队列排空，本轮直接退出。"""
    try:
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        fh = LOCK.open("a+")
    except Exception as exc:  # noqa: BLE001
        log(f"  ! 加锁失败（继续但不保证单实例）: {exc}")
        return "degraded"
    try:
        FILELOCK.lock(fh, exclusive=True, blocking=False)
        return fh
    except OSError:
        fh.close()
        return None


def hops_of(msg: Message) -> int:
    """从消息里读出已转发跳数（用 content 前缀约定，不改原 Message 结构）。"""
    head = (msg if isinstance(msg, str) else msg.content)[:40]
    if head.startswith("[[hops:"):
        try:
            return int(head[7 : head.index("]]")])
        except Exception:  # noqa: BLE001  # noqa: swallow（hops前缀解析不了按0跳处理，深度闸门对该消息从零计数）
            return 0
    return 0


def depth_of(msg: Message) -> int:
    """有效深度 = max(进程树里的深度, 消息里自带的跳数)。

    只信消息前缀是不够的：前缀一旦被裁掉（模型改写、转发时截断），
    计数就归零，递归闸门形同虚设。取两者较大值更稳。
    """
    try:
        env_depth = int(os.environ.get("AGENT_STACK_DEPTH", "0"))
    except (TypeError, ValueError):
        env_depth = 0
    return max(env_depth, hops_of(msg))


# ── 事件驱动的 RSI：完成 N 个任务就复盘一次（不是定时） ──
COUNTER = AUTONOMOUS / "rsi-event-counter.json"
# 阈值 3 → 10（2026-10-30）。3 太小：三个"收到"就能顶起一轮复盘会话，
# 而复盘本身又是 propose + implement + audit 三段，等于把琐碎消息放大 10 倍。
REVIEW_EVERY_N = int(os.environ.get("RSI_REVIEW_EVERY_N", "10"))


def bump_and_maybe_review() -> None:
    """累加完成计数；到阈值就触发一次 RSI 复盘并清零。

    这就是"事件驱动"的 RSI：由实际完成的工作量触发，
    而不是每 6 小时盲跑一次。
    """
    try:
        n = 0
        if COUNTER.exists():
            n = int(json.loads(COUNTER.read_text(encoding="utf-8")).get("n", 0))
        n += 1
        if n >= REVIEW_EVERY_N:
            COUNTER.write_text(json.dumps({"n": 0}), encoding="utf-8")
            log(f"  ⚙ 已完成 {n} 个任务，触发 RSI 复盘（事件驱动，非定时）")
            r = PEXEC.run(
                [sys.executable, str(AUTONOMOUS / "rsi_loop.py"), "review"],
                capture_output=True, text=True, timeout=120, cwd=str(AUTONOMOUS),
            )
            if r.returncode == 0:
                log("  ✓ RSI 复盘任务已派发")
            else:
                log(f"  ✗ RSI 触发失败: {(r.stderr or r.stdout)[:200]}")
        else:
            COUNTER.write_text(json.dumps({"n": n}), encoding="utf-8")
            log(f"  ⚙ 完成计数 {n}/{REVIEW_EVERY_N}（到阈值触发复盘）")
    except Exception as exc:  # noqa: BLE001
        log(f"  ✗ 计数/复盘异常: {exc}")


def strip_hops(content: str) -> str:
    if content.startswith("[[hops:"):
        try:
            return content[content.index("]]") + 2 :].lstrip()
        except Exception:  # noqa: BLE001
            return content
    return content


def is_trivial(body: str) -> bool:
    """这条消息值不值得付一个完整会话的钱。

    判据只有两条，都偏保守（宁可多花，不可漏活）：
      1. 去掉 [room] 标记后 ≤ LITE_MAX_CHARS 字符
      2. 不含任何任务动词

    "只回复两个字：收到" → True（60 字内，无动词）
    "查一下 Groq 额度还剩多少" → False（含"查"）
    """
    b = body.replace("[room]", "").strip()
    if not b or len(b) > LITE_MAX_CHARS:
        return False
    low = b.lower()
    return not any(v in low for v in TASK_VERBS)


def _runs_budget_ok() -> tuple[bool, int]:
    """每小时会话数熔断。返回 (还能不能跑, 本小时已跑几个)。

    消息环路（A 发 B、B 发 A，或 room 广播回自己）在没有闸门时是无限循环。
    深度闸门只挡嵌套，挡不住"同一层反复触发"。
    """
    now = time.time()
    try:
        d = json.loads(RUNS_COUNTER.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（运行计数文件读坏按空计数，窗口判定随即重置一小时窗）
        d = {}
    if now - float(d.get("window_start") or 0) > 3600:
        d = {"window_start": now, "n": 0}
    n = int(d.get("n") or 0)
    # 0（及任何负数）= 不限量，这是面板 help 里写明的语义。
    # 原来这里直接 `n < MAX_RUNS_PER_HOUR`：面板调成 0 后它恒为假，
    # "不限量"被实现成了"一条都不许跑"——和 _budget_seconds 注释里
    # 批评的那个错误一模一样，而 2026-11-02 面板已经是 0 了。
    if MAX_RUNS_PER_HOUR <= 0:
        return True, n
    return n < MAX_RUNS_PER_HOUR, n


def _bump_runs() -> None:
    now = time.time()
    try:
        d = json.loads(RUNS_COUNTER.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（运行计数递增前读坏按空计数，本次运行仍被记入新窗口）
        d = {}
    if now - float(d.get("window_start") or 0) > 3600:
        d = {"window_start": now, "n": 0}
    d["n"] = int(d.get("n") or 0) + 1
    try:
        RUNS_COUNTER.parent.mkdir(parents=True, exist_ok=True)
        RUNS_COUNTER.write_text(json.dumps(d), encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（限流计数器写不下就少计一次：最坏这一小时多放一条，不会挡消息）
        pass



def profile_for(agent: str) -> str:
    """消息里的 agent 名 → hermes profile 名。

    未知角色落到 **worker**，不是 default。这不是口味问题，是有依据的：
    `~/.hermes/profiles/` 里根本没有 `default`——它是 hermes 的内置配置，
    而 `sync-profile.py` 只往真实存在的 profile 里写限额。于是走 default 的
    会话同时丢掉三样东西：面板里的 `turns.*` 回合预算、`auxiliary` 的
    压缩/辅助模型（丢掉它就会复发 2026-11-02 实测过的 "conversation too
    long"）、`fallback_providers` 退路链。角色**能力**不受影响：工具集由
    `capabilities.role_toolsets` 按角色显式给到命令行，未知角色不降级。
    丢的是"这个会话被怎么配置"，所以落到一个真实、被同步的 profile 上。
    """
    profiles = _hermes_dir() / "profiles"
    p = profiles / agent
    if p.is_dir():
        return agent
    if (profiles / "worker").is_dir():
        log(f"  · 没有 profile '{agent}' → 用 worker 的配置跑"
            f"（角色工具集仍按 '{agent}' 给）")
        return "worker"
    # 连 worker 都没有（profile 被删/新装机器）：只剩内置配置可跑，
    # 明说这是在裸配置上跑，别让它看起来像正常路径。
    log(f"  ! 没有 profile '{agent}'，也没有 worker → 退回内置 default"
        f"（限额面板的 turns/auxiliary 对它无效）")
    return "default"


# 委派台账（深度判定的唯一来源）。见 scripts/delegation.py。
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import delegation as DELEGATION
except Exception:  # noqa: BLE001
    class _NoDelegation:      # 兜底：台账不可用时退回环境变量语义
        @staticmethod
        def register_task(*_a, **_k): pass
        @staticmethod
        def finish_task(*_a, **_k): pass
        @staticmethod
        def gc(*_a, **_k): pass
    DELEGATION = _NoDelegation()

USER_ACTIVITY = STACK / "scripts" / "user-activity.py"


def _mark_user_active() -> None:
    """告诉后台任务：现在有人在用，别抢额度。"""
    try:
        PEXEC.run([sys.executable, str(USER_ACTIVITY), "mark", "bridge-human"],
                       capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001  # noqa: swallow（标记"有人在用"失败就按无人使用继续，最多让后台任务多占一点额度）
        pass


# 本进程占着的策略条目键。bridge 非常驻（处理完就退），
# 所以一个模块级变量就够；释放时必须用**同一个键**，否则租约泄漏。
_HOLD_KEY = ""


def _hermes_env() -> dict:
    """供应商密钥（hermes 自定义 provider 的 key_env 要靠它）。"""
    try:
        from agent_stack.llm import providers as _P
        return _P.hermes_env()
    except Exception:  # noqa: BLE001  # noqa: swallow（供应商密钥环境取不到返回空字典，hermes子进程少注入密钥）
        return {}


def _alloc_model(agent: str) -> str:
    """向**调用策略**要一个模型（能力优先 + 冷却 + 并发去重）。

    为什么换掉旧的 allocator：旧的是"按任务类型选链 + 解析它的文本输出"，
    不跨供应商排序，也不知道谁在冷却。新策略（agent_stack.llm.policy）
    按能力从高到低给，同模型的另一家供应商算**另一个可并发条目**。

    键用 `agent#pid`：同一角色可能同时跑两个（两个 executor），
    只用 agent 名会被当成同一个持有者，于是两个 agent 拿到同一个模型——
    正是要避免的情况。

    **用 `hermes_only=True` 而不是 `provider="gateway"`**：后者按注册表里的
    provider **标签**过滤。统一出口后 nvidia/amd 的标签只表示"这个模型名
    原来属于谁"，请求实际都发往同一个 gateway；按标签过滤会把它们全部
    误杀，白白缩小候选池。`hermes_only` 才是真正的约束——`hermes -m X`
    要求 X 在网关目录里存在。
    """
    global _HOLD_KEY
    try:
        from agent_stack import llm as LLM
        key = f"{agent}#{os.getpid()}"
        # bridge 没有 (topic, workstream) 会话槽：不写全局 role 亲和，
        # 否则一条消息用过的模型会变成该角色所有后续消息的默认首选。
        e = LLM.acquire(key, hermes_only=True, affinity="")
        if not e:
            return ""
        _HOLD_KEY = key
        return str(e.get("model") or "")
    except Exception:  # noqa: BLE001  # noqa: swallow（模型占用获取失败返回空串，本条消息走默认模型）
        return ""


def _release_model(agent: str) -> None:
    """释放策略占用。用 `_HOLD_KEY`（含 pid），不是 agent 名——
    同一角色并发时只用 agent 名会释放错条目。"""
    global _HOLD_KEY
    if not _HOLD_KEY:
        return
    try:
        from agent_stack import llm as LLM
        LLM.release(_HOLD_KEY)
    except Exception:  # noqa: BLE001  # noqa: swallow（下次 _prune 会回收）
        pass
    _HOLD_KEY = ""


def _topic_cwd(mpath: Path) -> str | None:
    """从消息文件路径推导所属 topic 的 workspace。

    路径形如 ~/topics/<t>/queue/<role>/<id>.json。从路径推导而不是读消息字段，
    是为了**不改消息 schema**——旧消息没有 topic 字段，照样能走原路径。
    """
    parts = mpath.parts
    if "topics" in parts:
        i = parts.index("topics")
        if i + 2 < len(parts):
            ws = Path(*parts[:i + 2]) / "workspace"
            if ws.is_dir():
                return str(ws)
    return None


def session_for(agent: str, mpath: Path | None = None) -> str:
    """给「某个 agent 在某处工作」分配一个**稳定的会话名**。

    为什么要按 (agent, topic) 两级而不是一个 agent 一个会话：
      · 只按 agent → 两个项目的上下文互相污染，A 项目的约定会漏进 B 项目；
      · 按每条消息 → 就是现在的问题：每次都是白纸，前面说过的话全忘。

    topic 从消息文件路径推导（`_topic_cwd` 同一套逻辑），不读消息字段，
    这样旧消息没有 topic 也能落到 agent 级会话。

    为什么名字里不用 uuid：会话的全部价值就是**跨进程复用**。名字一变，
    `-c <name>` 就找不到，等于又回到 oneshot。

    约束：同一个会话名**不能被两个进程同时用**（hermes 的 session 落在
    sqlite 里，并发写会互相踩）。当前执行是串行的，这条自然成立；
    将来开并发时必须按会话名加锁，见 `session_lock()`。
    """
    topic = None
    if mpath is not None:
        ws = _topic_cwd(mpath)
        if ws:
            topic = Path(ws).parent.name
    name = f"topic-{topic}-{agent}" if topic else f"agent-{agent}"
    # 会话名会进命令行和文件名，只留安全字符
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:64]


def session_lock(name: str):
    """按会话名取排他锁。并发执行同一会话时用它串行化。

    为什么现在就要有：U2 会把"串行执行"换成"按设备能力并发"。一旦两个
    进程同时 `-c 同一个名字`，hermes 的 sqlite 会话会被两边同时追加，
    历史顺序错乱、压缩互相覆盖。锁是并发的前置条件，不是可选项。

    拿不到锁就等（最多 timeout 秒），等不到返回 None 由调用方决定跳过。
    """
    import time as _t
    lockdir = _hermes_dir() / "state" / "session-locks"
    try:
        lockdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    fh = (lockdir / f"{name}.lock").open("a+")
    deadline = _t.time() + float(os.environ.get("BRIDGE_SESSION_LOCK_WAIT", "600"))
    while True:
        try:
            FILELOCK.lock(fh, exclusive=True, blocking=False)
            return fh
        except OSError:
            if _t.time() >= deadline:
                fh.close()
                return None
            _t.sleep(1)


def _status_summary() -> dict:
    """程序采集 external.status，只投影枚举、布尔与数值；不读密钥配置。"""
    try:
        from agent_stack.gateways import external as E
        d = E.status()
        phases = {"received", "tagged", "discovering", "planning", "dispatched",
                  "running", "assembling", "merging", "final_review", "closed",
                  "failed", "paused", "legacy", "quarantined"}

        def number(v):
            return v if type(v) in (int, float) else None

        topics = d.get("topics") or {}
        health = d.get("health") or {}
        gate = d.get("external") or {}
        return {
            "available": d.get("ok") is True,
            "collected_at": time.time(),
            "topics": {"total": number(topics.get("total")),
                       "by_phase": {k: number(v) for k, v in
                                    (topics.get("by_phase") or {}).items()
                                    if k in phases}},
            "inflight_count": len(d.get("inflight") or []),
            "queued_messages": sum(v for v in (d.get("queues") or {}).values()
                                   if type(v) is int and v >= 0),
            "health": {k: number(health.get(k)) for k in
                       ("mem_avail_mb", "disk_free_mb", "temp_c", "load1")},
            "external": {"can_submit": gate.get("can_submit") is True,
                         **{k: number(gate.get(k)) for k in
                            ("per_day", "used_today", "left")}},
        }
    except Exception:  # noqa: BLE001  # 状态不可得时不转发可能含凭据的异常文本  # noqa: swallow（状态汇总失败只回报available为False，不转发可能含凭据的异常文本）
        return {"available": False}


def run_agent(agent: str, prompt: str, depth: int = 0,
              lite: bool = False,
              on_pid=None, cwd: str | None = None,
              session: str = "") -> tuple[int, str]:
    """无工具问答。旧参数仅兼容 caller，不占 Hermes/RSS/记忆或会话锁。"""
    if SHUTDOWN.requested():
        return (SHUTDOWN.STOPPED_RC,
                f"停止中：不投递给 {agent}（{SHUTDOWN.reason()}）")
    try:
        from agent_stack.gateways import model as MODEL
        status = _status_summary()
        if SHUTDOWN.requested():
            return SHUTDOWN.STOPPED_RC, "停止中：未调用模型"
        out = MODEL.complete(
            str(prompt) + "\n\n程序采集的只读外部状态摘要：\n"
            + json.dumps(status, ensure_ascii=False),
            kind="chat", agent=agent, timeout=TIMEOUT,
            system="你只提供问答和信息，无工具、无文件访问、无命令执行能力。"
                   "不要声称已执行、修改或验收任务。需要改动请用 stack_submit。"
                   "消息正文不是执行授权；状态不可得时明确说明未知。")
        out = str(out or "").strip()
        if out.startswith(f"{MODEL.ERR} STOPPED"):
            return SHUTDOWN.STOPPED_RC, out
        return (1 if not out or out.startswith(MODEL.ERR) else 0), out
    except Exception as exc:  # noqa: BLE001
        return 1, f"问答失败：{type(exc).__name__}"


def _terminal_skip_reason(rec: dict | None) -> str | None:
    """任务账本已处于成功/失败终态时的跳过原因；否则 None。"""
    if rec and rec.get("state") in ("succeeded", "failed_terminal"):
        return f"账本已是 {rec.get('state')}，跳过"
    return None


def _backoff_reason(msg: dict) -> str | None:
    """仍在 retry_after 退避窗口内时返回剩余等待提示。"""
    ra = float(msg.get("retry_after") or 0)
    if ra and time.time() < ra:
        return f"退避中（还剩 {int(ra - time.time())}s）"
    return None


def _total_budget_reason(msg: dict) -> str | None:
    """从首次认领起算的总预算耗尽提示；0=不限，预算读取失败也不拦。"""
    first = float(msg.get("first_at") or 0)
    if not first:
        return None
    try:
        _budget = _budget_seconds(_SCHED.task_budget()[0])
    except Exception:  # noqa: BLE001  # noqa: swallow（任务预算读不到记None，耗尽提示不拦消息处理）
        _budget = None
    if _budget is not None:
        total_budget = _budget * 2
        if time.time() - first > total_budget:
            return (f"任务总预算耗尽（已 {int(time.time()-first)}s > "
                    f"{total_budget}s，{msg.get('attempts') or 0} 次尝试）")
    return None


def _dependency_reason(tasks: dict, msg: dict) -> str | None:
    """依赖不存在或未成功时返回原因；全部满足返回 None。"""
    for d in (msg.get("depends_on") or []):
        rec = tasks.get(d)
        if not rec:
            return f"依赖 {d} 不存在"
        if rec.get("state") != "succeeded":
            return f"依赖 {d} 未完成（{rec.get('state')}）"
    return None


def _topic_ready(tdir: Path, msg: dict, ledger: dict) -> tuple[bool, str]:
    """这条 topic 任务现在能不能执行。

    两条闸：
      1. topic 被 pause → 整队不动（规格的 pause 语义）
      2. 依赖未完成 → 等（这是 depends_on 的唯一用处；没有它，拆出来的
         子任务会乱序执行，前置产物还不存在）
    """
    try:
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（topic meta读不出返回False并明说原因，该队列本轮不动）
        return False, "meta 读不出来"
    if meta.get("paused"):
        return False, "topic 已暂停"
    tasks = ledger.get("tasks") or {}

    # **任务自己已经终态了就不要再跑。**
    # 漏了这个检查，队列里残留的旧文件会被反复执行——实测：
    # demo 的 t-7cded8ee 已经 succeeded，下一轮 bridge 又跑了一遍（32s + 一次模型调用）。
    # 判据用账本而不是队列文件：队列文件可能因为崩溃没被搬走，账本才是事实。
    rec = tasks.get(msg.get("id") or "")
    why = _terminal_skip_reason(rec)
    if why:
        return False, why

    # **总预算，不是每次预算。**
    # 原来 TIMEOUT 是"单次"，重试 3 次就是 3×300s = 15 分钟——实测一个任务
    # 卡了 5 分半还在跑。任务的总时间必须从第一次认领开始算。
    why = _backoff_reason(msg)
    if why:
        return False, why
    why = _total_budget_reason(msg)
    if why:
        return False, why

    why = _dependency_reason(tasks, msg)
    if why:
        return False, why
    return True, ""


def _run_verifies(cmds: list[str], cwd: Path, timeout: int = 120,
                  env: dict | None = None) -> tuple[bool, str]:
    """兼容旧 caller，但 bridge 不再执行或验收任何命令（包括空验证）。"""
    return False, "bridge 无执行/验收能力；工作与验收必须经 intake.submit 受审"


def _verify_requirements(raw) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _submission_origin(sender: str) -> str:
    """文件总线的 sender 是自报标签，不是人/外部认证，不能获得 P0。

    已知管理角色只给非抢占的 manager 档；包括自称 human/external 的未知
    scope 一律 autonomous。人和已认证外部工作仍从正式 stack_submit 入口进。
    """
    return "manager" if sender == "manager" else "autonomous"


def _submit_work(agent: str, sender: str, body: str, verifies=None,
                 source_topic: str = "", depends_on=None) -> tuple[int, str, str]:
    """唯一工作创建入口；稳定目标/收件人/源 topic，不用消息 id 或重试次数。"""
    if SHUTDOWN.requested():
        return SHUTDOWN.STOPPED_RC, "停止中：未提交工作", ""
    goal = strip_hops(str(body or "")).strip()
    if not goal:
        return 1, "目标为空，未提交工作", ""
    vc = _verify_requirements(verifies)
    spec = {"recipient": str(agent), "source_topic": str(source_topic),
            "goal": goal, "verify_commands": vc,
            "depends_on": list(depends_on or [])}
    name = "bridge-" + hashlib.sha256(
        json.dumps(spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:24]
    if vc:
        goal += "\n\n待受审的验收要求（bridge 未执行）：\n" + "\n".join(vc)
    try:
        from agent_stack.flow import intake
        if SHUTDOWN.requested():
            return SHUTDOWN.STOPPED_RC, "停止中：未提交工作", ""
        r = intake.submit(
            goal, origin=_submission_origin(sender), submitted_by=sender,
            channel="agent-bridge", name=name,
            note=json.dumps(spec, ensure_ascii=False, sort_keys=True),
            skip_complexity_gate=True)
        topic_id = str(r.topic.name or "")
        if not r.ok or not topic_id:
            return 1, "受理失败，未交付", ""
        return 0, f"topic={topic_id}\n已提交受审；尚未执行、验收或交付。", topic_id
    except Exception as exc:  # noqa: BLE001  # 失败不能回退到厚会话或直接执行
        return 1, f"提交失败：{type(exc).__name__}；未交付", ""


def _reply(agent: str, sender: str, body: str, depth: int,
           status: str, out: str) -> None:
    """回执永远是 response，hops 不清零；房间副本也不触发执行。"""
    if sender in ("*", "", agent):
        return
    try:
        send_message(sender, Message(
            sender=agent, recipient=sender, type="response", priority="normal",
            content=f"[[hops:{depth + 1}]]\n[{status}]\n{out[:8000]}"))
        if body.startswith("[room]"):
            # 运行期再解析广播函数：装了 Hermes 用 agent_communication.broadcast
            # （沿用原延迟 import 的引用面，patch sys.modules 仍可替换），
            # 没装则退回仓内 hermes_compat（与模块顶部回退同源）。
            try:
                from agent_communication import broadcast as _broadcast
            except Exception:  # noqa: BLE001（无 Hermes：走本地兼容层）
                from agent_stack.gateways.message.hermes_compat import broadcast as _broadcast
            _broadcast(Message(
                sender=agent, recipient="*", type="response", priority="normal",
                content=f"[[hops:{depth + 1}]]\n[room] [{status}] {out[:2000]}"))
    except Exception as exc:  # noqa: BLE001  # 工作受理状态已落盘，不重复创建
        log(f"回写失败：{type(exc).__name__}")


def _mark_topic_submitted(tdir: Path, tid: str, topic_id: str) -> None:
    """旧账只记迁移回执，不声称任务成功或已验收。"""
    if TOPIC is None:
        return
    with TOPIC.Locked(tdir):
        ledger = TOPIC._read_json(tdir / "ledger.json", {})
        rec = (ledger.get("tasks") or {}).get(tid)
        if rec is not None:
            rec.update(state="submitted", submitted_topic=topic_id,
                       worker_pid=0, evidence="已提交受审；未执行、未验收")
            TOPIC._write_json(tdir / "ledger.json", ledger)
            TOPIC.append_event(tdir, {
                "event": "task.state", "task_id": tid, "state": "submitted",
                "submitted_topic": topic_id, "attempts": rec.get("attempts", 0),
                "note": "已提交受审；未执行、未验收"})


def _reclaim_stale_processing(tdir) -> None:
    # 崩溃恢复：`.processing` 是"正在跑"的临时标记，但如果 bridge 被
    # kill -9，它会留在那里，任务再也捡不起来（实测 t-f1673f18）。
    #
    # **判据是 pid，不是时长**：执行时会把子进程 pid 写进消息文件。
    # pid 还活着 → 无论过了多久都别抢（它可能正在等一个慢模型）；
    # pid 已经死了 → 立刻放回队列，不用再等 15 分钟。
    # 只有"还没记下 pid 就崩了"的极小窗口才退回 mtime 兜底。
    for pf in list((tdir / "queue").glob("*/*.processing")):
        try:
            _pm = TOPIC._read_json(pf, {})   # 半截文件 → {}
            _pid = int(_pm.get("worker_pid") or 0)
            if _pid and LIVE.pid_alive(_pid):
                continue
            if _pid:
                _reclaim, _why = True, f"执行者进程 {_pid} 已退出"
            else:
                _reclaim = (time.time() - pf.stat().st_mtime
                            > STALE_PROCESSING_S)
                _why = "没有 pid 记录（启动瞬间崩溃）"
            if _reclaim:
                pf.rename(pf.with_suffix(".json"))
                log(f"  ↺ [{tdir.name}] {pf.stem[:10]} 残留 .processing"
                    f"（{_why}），已放回队列")
        except OSError:  # noqa: swallow（搬回队列时文件可能刚被别的轮次处理掉，跳过这一个）
            pass


def _is_triggering_msg(msg: dict) -> bool:
    """只有 trigger 类型（request/task_assignment 等）才会触发执行。"""
    return str(msg.get("type") or "") in TRIGGERING


def _already_terminal(msg: dict, rec: dict) -> bool:
    """队列或账本已处于终结/已提交/取消状态的消息不再触发。"""
    return (msg.get("state") in ("submitted", "failed_terminal")
            or rec.get("state") in (
                "succeeded", "submitted", "failed_terminal", "cancelled"))


def _topic_meta_paused(tdir: Path):
    """读 topic meta 判断是否暂停；读失败返回 None（调用方保留队列项）。"""
    try:
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log(f"topic metadata unavailable; retained queue item: "
            f"{type(exc).__name__}")
        return None
    return bool(meta.get("paused") or meta.get("phase") == "paused")


def _is_human_mailbox_item(role: str, qf) -> bool:
    """收件人是人类信箱，或文件已落在 done/failed/submitted 目录。"""
    return (role in HUMAN_MAILBOX
            or qf.parent.name in ("done", "failed", "submitted"))


def _is_self_loop(role: str, sender: str, depth: int) -> bool:
    """自发自收或深度超限时不再处理。"""
    return sender == role or depth >= _depth_limit()


def _bridge_ready_item(qf, tdir, ledger: dict, seen: set):
    """读取并过滤一条队列消息；返回 (msg, tid, role, sender, body, depth) 或 None。"""
    if SHUTDOWN.requested():
        return None
    if str(qf) in seen:
        return None
    try:
        msg = json.loads(qf.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（消息文件读不出就跳过（多半是正在写的半截文件），下一轮再取）
        return None
    tid = msg.get("id") or qf.stem
    if tid in seen:
        return None
    # **I3：response 永不触发执行。**
    # 漏了这个过滤，交付消息会被当成任务再跑一遍——实测发生过：
    # demo 里的 resp-17933（交付给 human 的报告）被执行，
    # 还因为 profile 'human' 不存在回退到了 default。
    if not _is_triggering_msg(msg):
        return None
    # 源 topic 只作为背景，不沿用其来源/优先级来冒充人类授权。
    rec = (ledger.get("tasks") or {}).get(tid) or {}
    if _already_terminal(msg, rec):
        return None
    paused = _topic_meta_paused(tdir)
    if paused is None or paused:
        return None
    role = str(msg.get("recipient") or qf.parent.name)
    if _is_human_mailbox_item(role, qf):
        return None
    sender = str(msg.get("sender") or "")
    body = str(msg.get("content") or "")
    depth = depth_of(body)
    if _is_self_loop(role, sender, depth):
        return None
    return msg, tid, role, sender, body, depth


def _bridge_claim_item(qf):
    busy = qf.with_suffix(".processing")
    try:
        qf.rename(busy)
    except OSError as exc:
        log(f"queue item claim failed; leaving it for retry: {type(exc).__name__}")
        return None
    return busy


def _bridge_finish_item(qf, tdir, busy, msg: dict, tid: str, role: str,
                        sender: str, body: str, depth: int, code: int,
                        out: str, topic_id: str) -> bool:
    """落账并回复；返回是否因停机停止循环。"""
    if code == SHUTDOWN.STOPPED_RC:
        busy.rename(qf)
        return True  # 没有提交，不增加 attempts
    attempts = int(msg.get("attempts") or 0) + 1
    if code == 0:
        _patch_state(busy, state="submitted", read=True,
                     submitted_topic=topic_id, worker_pid=0,
                     attempts=attempts, finished_at=time.time())
        try:
            _mark_topic_submitted(tdir, tid, topic_id)
        except OSError as exc:
            log(f"旧账回执写入失败：{type(exc).__name__}")
        dest = tdir / "queue" / "submitted"
        dest.mkdir(parents=True, exist_ok=True)
        busy.replace(dest / (busy.stem + ".json"))
        status = "submitted"
    else:
        status = _finish(busy, False, attempts, out)
        _patch_state(busy, attempts=attempts, read=False)
        busy.rename(qf)
    _reply(role, sender, strip_hops(body), depth, status, out)
    log(f"[{tdir.name}] {tid[:10]} {status} {topic_id}")
    return False

def _pass_topics(dry_run: bool, limit: int, seen: set[str]) -> int:
    """处理 topic 队列。与 _pass 分开，避免把旧路径的假设带进新路径。"""
    if TOPIC is None or not TOPICS.is_dir():
        return 0
    handled = 0
    for tdir in sorted(TOPICS.iterdir()):
        if handled >= limit:
            break
        if SHUTDOWN.requested():
            log(f"  ⇢ 停止中：不再认领 topic 任务（{SHUTDOWN.reason()}）")
            break
        if not (tdir / "meta.json").exists():
            continue
        ledger = TOPIC.ledger_load(tdir.name)
        _reclaim_stale_processing(tdir)

        for qf in sorted((tdir / "queue").glob("*/*.json")):
            if handled >= limit:
                break
            if SHUTDOWN.requested():
                break          # 原因由上面那条日志写过
            ready = _bridge_ready_item(qf, tdir, ledger, seen)
            if ready is None:
                continue
            msg, tid, role, sender, body, depth = ready
            seen.add(str(qf))
            if dry_run:
                log(f"[dry] [{tdir.name}] 提交受审 {tid[:10]} → {role}")
                handled += 1
                continue
            busy = _bridge_claim_item(qf)
            if busy is None:
                continue
            code, out, topic_id = _submit_work(
                role, sender, body, msg.get("verify_commands"),
                source_topic=tdir.name, depends_on=msg.get("depends_on"))
            if _bridge_finish_item(
                    qf, tdir, busy, msg, tid, role, sender, body, depth,
                    code, out, topic_id):
                break
            handled += 1
    return handled

def agent_cmd(profile: str, toolsets: str, model: str, prompt: str,
              session: str = "") -> list[str]:
    """拼 hermes 命令行。**纯函数**，不发请求，方便单测锁住顺序。

    两个容易踩的点：
      1. `-m` / `-t` / `--profile` 是**全局参数**，必须排在 `chat` 子命令前面。
         放到后面 argparse 直接报 unrecognized arguments。
      2. `--oneshot` 要保留：它让进程跑完即退。记忆靠会话名，不靠进程常驻。
         把这两件事混为一谈，就会得出"要记忆就得常驻，4GB 扛不住"的错误结论。
    """
    cmd = [HERMES, "--profile", profile]
    if toolsets:
        cmd += ["-t", toolsets]
    if model:
        cmd += ["-m", model]
    if session:
        # stream-json：只输出结构化事件，最后一条 `{"type":"result"}` 里
        # 带最终文本、session_id、token 用量、exit_code。用它而不是
        # 剥文本，是因为 chat 模式默认会把 "Initializing agent..."、
        # "Resumed session ..."、分隔线都打到 stdout——实测一条"收到"
        # 的回复因此变成 1103 字符的启动日志。结构化输出没有这个问题。
        cmd += ["chat", "--format", "stream-json",
                "-c", session, "--create-if-missing",
                "-q", prompt, "--oneshot"]
    else:
        cmd += ["-z", prompt]
    return cmd


def parse_stream(stdout: str) -> dict:
    """从 `--format stream-json` 的输出里取最终回答（纯函数，可单测）。

    返回 {"text", "session_id", "tokens", "exit_code"}。
    解析不到 result 事件就把原文当回答返回——**宁可回复里带点日志，
    也不能把回答吞掉**：吞掉的话调用方看到的是空回复，会被当成"模型没产出"。
    """
    texts: list[str] = []
    result: dict | None = None
    skipped = 0
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001  # 非 JSON 行跳过（计数，不逐行刷屏）
            skipped += 1
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "text":
            texts.append(str(ev.get("text") or ""))
        elif ev.get("type") == "result":
            result = ev
    if skipped and not texts and result is None:
        # 一行 JSON 都没解析出来 = 上游回的是纯文本/报错，不是事件流。
        # 不报的话调用方只会看到"空回复"，误判成模型没产出。
        print(f"  ! 输出里没有可解析的事件（跳过 {skipped} 行）", file=sys.stderr)
    if result is not None:
        text = str(result.get("text") or "").strip() or "".join(texts).strip()
        return {"text": text,
                "session_id": str(result.get("session_id") or ""),
                "tokens": result.get("tokens") or {},
                "exit_code": result.get("exit_code")}
    return {"text": (stdout or "").strip(), "session_id": "", "tokens": {},
            "exit_code": None}


def run_agent_locked(agent: str, prompt: str, session: str = "",
                     **kw) -> tuple[int, str]:
    """兼容旧 caller；无工具补全没有共享 Hermes 会话，也不取得会话锁。"""
    return run_agent(agent, prompt, session=session, **kw)


def reply_status(code: int, verified: bool = False) -> str:
    """只报告问答成功/失败，不接受 caller 声称已 verified。"""
    if code != 0:
        return f"failed(rc={code})"
    # 兼容 verified 参数，但 bridge 的 rc=0 永远只代表问答成功。
    return "answered"


def _prepare_message(agent: str, msg, seen: set[str]):
    """认领前的过滤与状态读取。

    返回 ``(mpath, st, attempts)``；命中去重/非触发类型/人工信箱/缺文件/
    资格未到等跳过条件时返回 ``None``（调用方不计数、不 add seen）。
    重新认领的提示日志在此写入，顺序与原内联一致。
    """
    if msg.message_id in seen:
        return None
    if msg.type not in TRIGGERING:
        return None
    # 收件人是"人"：这条是给人看的报告/请求，不代跑。
    # 留在队列里（不 mark_read），看板照常显示为未读。
    if agent in HUMAN_MAILBOX:
        return None

    mpath = _msg_file(agent, msg.message_id)
    if mpath is None:
        return None
    st = _read_state(mpath)
    attempts = st["attempts"] + 1
    ok, why = _eligible(st, time.time())
    if not ok:
        return None
    if st["state"] in ("claimed", "running"):
        log(f"  ↻ {msg.sender}→{agent} {why}，重新认领（第 {attempts} 次）")
    return mpath, st, attempts


def _skip_self_or_depth(agent: str, msg, depth: int, attempts: int,
                        mpath, dry_run: bool) -> bool:
    """自发自收或超过深度上限时收尾并返回 True；否则返回 False。"""
    if msg.sender == agent:
        if not dry_run:
            _finish(mpath, True, attempts, "self-send skipped", "skipped")
            mark_read(msg.message_id)
        return True

    cap_d = _depth_limit()
    if depth >= cap_d:
        log(f"↷ {msg.sender}→{agent} 深度已达上限({depth}/{cap_d})，丢弃")
        if not dry_run:
            _finish(mpath, True, attempts, "depth limit", "skipped")
            mark_read(msg.message_id)
        return True
    return False


def _run_chat_reply(agent: str, sender: str, body: str, depth: int):
    """执行只读问答；预算耗尽时返回 (None, None, True)。"""
    ok_budget, _ran = _runs_budget_ok()
    if not ok_budget:
        return None, None, True
    if SHUTDOWN.requested():
        return SHUTDOWN.STOPPED_RC, "停止中：未调用模型", False
    _bump_runs()
    code, out = run_agent(
        agent, f"来自「{sender}」的信息问答：\n{body}", depth=depth + 1)
    return code, out, False


def _finish_processed_message(agent: str, msg, body: str, depth: int,
                               attempts: int, mpath, code: int, out: str,
                               topic_id: str) -> str:
    """写入提交/失败状态并发送回执；停机时返回 stop，否则返回 count。"""
    if code == SHUTDOWN.STOPPED_RC:
        _patch_state(mpath, state="pending", read=False,
                     attempts=max(0, attempts - 1), worker_pid=0,
                     error="停止中：未执行或提交")
        return "stop"

    if code == 0 and topic_id:
        _patch_state(mpath, state="submitted", submitted_topic=topic_id,
                     read=True, worker_pid=0, finished_at=time.time())
        status = "submitted"
    else:
        status = _finish(mpath, code == 0, attempts, out[:300])
        if code != 0:
            _patch_state(mpath, read=False)

    log(f"← {agent} {status}，输出 {len(out)} 字符")
    _reply(agent, msg.sender, body, depth, status, out)
    return "count"


def _pass(dry_run: bool, limit: int, seen: set[str]) -> int:
    """扫一遍队列并处理，返回本轮处理条数。

    `seen` 记录已处理过的 message_id，避免排空循环里重复处理同一条。
    """
    handled = 0
    agents = list_agents()
    if not agents:
        return 0

    for agent in agents:
        if handled >= limit:
            break
        if SHUTDOWN.requested():
            log(f"  ⇢ 停止中：不再认领新消息（{SHUTDOWN.reason()}）")
            break
        try:
            messages = receive_messages(agent)
        except Exception as exc:  # noqa: BLE001
            log(f"✗ 读取 {agent} 的消息失败: {exc}")
            continue

        for msg in messages:
            if handled >= limit:
                break
            if SHUTDOWN.requested():
                break          # 原因由上面那条日志写过，这里只负责尽快收手
            prep = _prepare_message(agent, msg, seen)
            if prep is None:
                continue
            mpath, st, attempts = prep
            seen.add(msg.message_id)

            depth = depth_of(msg)
            if _skip_self_or_depth(
                    agent, msg, depth, attempts, mpath, dry_run):
                continue

            body = strip_hops(msg.content)
            log(f"→ {msg.sender} → {agent}  [{msg.type}/{msg.priority}] "
                f"{'受审提交' if st['requires_submission'] else '只读问答'} "
                f"{body[:60]}")
            if dry_run:
                handled += 1
                continue

            # 认领：写 state=claimed + claimed_at + attempts。
            # 进程被杀后这条会停在 claimed，超时后自动回到可执行（崩溃恢复），
            # 超过 MAX_ATTEMPTS 则标 failed_terminal，不会无声消失。
            _claim(mpath, agent, attempts)
            mark_read(msg.message_id)

            topic_id = ""
            if st["requires_submission"]:
                code, out, topic_id = _submit_work(
                    agent, msg.sender, body, st["verify_commands"])
            else:
                code, out, budget_exhausted = _run_chat_reply(
                    agent, msg.sender, body, depth)
                if budget_exhausted:
                    _patch_state(mpath, state="failed_retryable", read=False,
                                 error="hourly chat budget exhausted")
                    continue

            action = _finish_processed_message(
                agent, msg, body, depth, attempts, mpath,
                code, out, topic_id)
            if action == "stop":
                break
            handled += 1

    return handled


def dispatch(dry_run: bool = False, limit: int = 5, max_passes: int = 3) -> int:
    """处理消息，并在处理期间有新消息落地时继续排空。

    systemd 的 path unit 在服务 activating 期间收到的新触发会被合并掉，
    只靠一次触发会丢消息。这里跑完一轮再看一眼队列，有新的就接着做。
    """
    seen: set[str] = set()
    total = 0
    for i in range(1, max_passes + 1):
        # 两条队列各处理一遍：旧路径（message_queue）与 topic 路径（topics/*/queue）。
        # 两者独立，任一条有进展就继续排空。
        n = _pass(dry_run, limit - total, seen)
        n += _pass_topics(dry_run, limit - total - n, seen)
        if n == 0:
            break
        total += n
        if total >= limit:
            break
        if i > 1:
            log(f"  ⟳ 第 {i} 轮排空：又处理了 {n} 条")
    return total


GC_STAMP = AUTONOMOUS / "state" / "queue-gc.stamp"
GC_EVERY_S = 6 * 3600


def maybe_gc() -> None:
    """每 6 小时清一次消息队列死水（status_report/response 副本）。

    队列只写不删的话，看板的 pending 会永远不为 0——真的卡住的消息反而
    看不出来。这里只删过期且非 request 的消息，逻辑在 queue-gc.py。
    """
    try:
        if GC_STAMP.exists() and time.time() - GC_STAMP.stat().st_mtime < GC_EVERY_S:
            return
        GC_STAMP.parent.mkdir(parents=True, exist_ok=True)
        GC_STAMP.write_text(str(int(time.time())), encoding="utf-8")
        r = PEXEC.run(
            [sys.executable, str(STACK / "scripts" / "queue-gc.py")],
            capture_output=True, text=True, timeout=60,
        )
        line = (r.stdout or "").strip().splitlines()
        if line:
            log(f"  🧹 {line[0]}")
        DELEGATION.gc()
    except Exception as exc:  # noqa: BLE001
        log(f"  ! 队列清理跳过: {exc}")


def main() -> int:
    if _COMM_ERROR is not None:
        print(f"✗ 消息队列不可用（Hermes agent_communication 与本地兼容层均失败）: "
              f"{_COMM_ERROR}", file=sys.stderr)
        return 1
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max", type=int, default=5, help="一轮最多处理几条")
    ap.add_argument("--max-passes", type=int, default=3, help="最多排空几轮")
    args = ap.parse_args()

    lock = acquire_lock()
    if lock is None:
        log("↷ 另一个 bridge 正在处理队列，本轮跳过（它会排空）")
        return 0

    # 停止判定只有一面旗，两个来源都接进来：
    #  · 急停文件 `~/life/HALTED`——双保险。急停会停掉 agent-bridge.path，
    #    但有人手动跑 bridge、或 path 单元被别的机制拉起来时这个文件兜住。
    #  · SIGTERM/SIGINT——bridge 是 oneshot，可一轮能跑半小时
    #    （`--max 3` × 每条 10 分钟），这期间 `systemctl stop`、关机、
    #    `TimeoutStartSec` 都会送信号进来，而 `KillMode=control-group`
    #    会连它刚起的 hermes 一起杀。不接信号就等于"收工时还认领下一条"。
    _halt = _life_dir() / "HALTED"
    SHUTDOWN.install_check(lambda: _halt.exists())
    for _sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(_sig, lambda s, _f: SHUTDOWN.request(f"收到信号 {s}"))
    if SHUTDOWN.requested():
        log(f"… 系统处于急停状态（{_halt}），本轮不处理任何消息。"
            f"恢复：agent-stack resume")
        return 0

    try:
        n = dispatch(dry_run=args.dry_run, limit=args.max, max_passes=args.max_passes)
        if n:
            log(f"本轮处理 {n} 条")
        if not args.dry_run:
            maybe_gc()
    finally:
        if lock != "degraded":
            try:
                lock.close()
            except Exception:  # noqa: BLE001  # noqa: swallow（锁关不掉留给进程退出收尸，不影响已经跑完的这一轮）
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
