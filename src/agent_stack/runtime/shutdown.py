"""shutdown.py — "这个进程被要求停止"是一件**进程级事实**，不由调用方逐处转告。

为什么要有这一层
----------------
停止探针原来只挂在编排层的边界上（`flow/runner.py` 的波、波内工作流、步骤
三处 `ctx.stop()`）。边界之外还有**环**：验证不过的返工环、审查的返工环、
交接。实测 2026-11-04 08:57:59 的 journal：

    [08:57:59] 收到信号 15，做完当前这一轮就退
    [08:57:59]   ← scribe 会话结束 rc=-15 （372.3s，输出 0 字）
    [08:57:59]   ✗ p4 重验：✗ grep -q '^# 入职核对清单' …… rc=2
    [08:57:59]   · scribe 续会话 20261104_085151_0b41f5
    [08:57:59]   → scribe 会话启动（cwd=…/wp7e-entrypoints-docs-p4）
    agent-flow.service: State 'stop-sigterm' timed out. Killing.
    agent-flow.service: Killing process 4001463 (python3) with signal SIGKILL.
    agent-flow.service: Killing process 4047426 (hermes) with signal SIGKILL.
    agent-flow.service: Failed with result 'timeout'.

`KillMode=control-group` 把子会话一起杀了（rc=-15），流程却把"我们自己叫的停"
读成"产物验证不过"，于是走进返工环**又起了一个新会话**——那个会话同样会被杀，
但它让主进程越过了 `TimeoutStopUSec`，优雅停止必然以 SIGKILL 收场。

所以"要不要起下一个会话"这个问题，全进程只有一个答案，它记在这里；
**起进程的那唯一一条通路**（`runtime/liveness.wait_session`）自己来查。这样新增角色、
新增循环都自动被管住，不依赖"每个人都记得传探针"——而"忘了传"恰恰是
这类闸门最常见的失效方式（参数默认 None = 永不停止，测试全绿，生产照旧）。

为什么闸门在 `wait_session` 而不是在各处 `run()`：v3 确实只从
`agents/session.py:run` 起会话，但 v2（`--legacy` 回退引擎）的
`scripts/pipeline.py:supervise`、`scripts/life.py`、`scripts/manager.py`
都**直接**调 `wait_session`。只在上层设闸，回退引擎就是漏点——
实测 2026-11-04 05:23:48 的 `agent-conductor` 和 08:57:59 的 `agent-flow`
死法完全一样（`State 'stop-sigterm' timed out. Killing.`）。
上层闸门仍然留着，因为它拦的是**更早的副作用**：占模型租约、拼提示词、
记会话账本——这些在"反正不起进程"的前提下全是白烧。

两种停止来源都登记在这里
------------------------
  · `request()`：信号处理器直接宣布（SIGTERM/SIGINT）。
  · `install_check()`：编排层把自己的复合条件挂上来（SIGTERM 旗 **或** 急停文件
    `~/life/HALTED`）。急停的语义也是"别开新活"，它同样要能拦住环里的下一次会话。

本模块只说"该不该停"，**不做任何收尾动作**：收尾仍由 `scripts/flow.py`
的 `finally` 负责（先做完账、再释放租约），否则会变成两个地方各自退出。
"""
from __future__ import annotations

import threading
from typing import Callable

_event = threading.Event()
_reason = ""
_check: Callable[[], bool] | None = None

__all__ = ["request", "requested", "reason", "install_check", "clear",
           "STOPPED_RC"]

#: 被停止闸门拦下时给出的 rc。故意**不等于 0**：任何只看 `rc`/`ok` 的旧代码
#: 也不会把"没起会话"读成成功。负数又和"子进程被信号打死"同一族语义——
#: 对调用方来说两者是同一件事："这一轮没跑完，而且不是产物的错"。
#:
#: 住在这里而不是某个 agent 模块里，是因为**三层都要返回或比较它**：
#: `agents/session.py`（v3 的上层闸门）、`runtime/liveness.wait_session`
#: （起进程的唯一通路）、以及 `flow/workstream.py` 和各脚本的记账。
#: 原来它定义在 `agents/session.py`，于是编排层要判"这一轮到底起没起会话"，
#: 得反向 import 一个具体 agent 模块——那是分层里最没道理的一条边。
STOPPED_RC = -1


def request(reason: str = "") -> None:
    """宣布"本进程正在退出"。信号处理器里调用：**只置标志，不做别的**。"""
    global _reason
    if not _event.is_set():
        _reason = str(reason or "")
    _event.set()


def install_check(fn: Callable[[], bool] | None) -> None:
    """登记一个额外的判定条件。传 `None` 清空（测试与退出路径用）。

    约定：这个函数**不许抛**，也不许做重活——它会在每次起会话之前被调用一次。
    `ops.loopd.halted()` 是 `Path.exists()`，满足这两条。
    """
    global _check
    _check = fn


def requested() -> bool:
    """现在是否应当停止起新会话。**唯一的问法**，别处不许自行猜。"""
    if _event.is_set():
        return True
    fn = _check
    return bool(fn and fn())


def reason() -> str:
    """为什么在停。写进日志与账本的 note，让"这一轮没跑成"能被追溯。"""
    if _event.is_set():
        return _reason or "停止"
    return "急停/停止条件"


def clear() -> None:
    """抹掉停止状态。**只给测试与"同一进程内重新开工"用**，
    生产退出路径不调用它——进程马上就死了。
    """
    global _reason
    _event.clear()
    _reason = ""
    install_check(None)
