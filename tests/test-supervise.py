#!/usr/bin/env python3
"""子进程等待：**等内核事件**，不按时间猜死活。

这一版把原来的"卡死判定"整套删掉了。删的理由不是它不够准，是它方向错了：

  · 按 CPU 判：agent 会话绝大部分时间在等模型，CPU 恒低 → 判据永不触发。
    实测 2026-11-01 23:13 的 planner 会话，10 分钟只用了 6 秒 CPU。
  · 按"多久没输出"判：那是拿时间猜。一个在等慢模型回包的会话和一个真挂死的
    会话，从外面看完全一样，区别只在**上游会不会回**——这不该由我们猜。
    而且它必然会误杀：一个跑 20 分钟的编译/测试，中间安静几分钟是正常的。

正确的保证放在**源头**：模型请求有 deadline（config/sections/providers.yaml
的 request_timeout_seconds；本地端点默认 1800 秒且 stale 检测被自动关闭，
这正是之前能挂 10 分钟的原因）。请求有截止时间，进程就一定会自己结束。

外面这层只做一件事：等它结束（pidfd，内核事件，无轮询）。
（原 pipeline 的 proc_cpu_seconds/proc_report 诊断已随 pipeline 删除，
不再有现役调用方；会话死活判定在 runtime/liveness。）
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


from agent_stack.runtime import liveness as PL  # noqa: E402  实现源

# /tmp 是 POSIX 约定；Windows 上不存在（且盘根不可作工作目录）。用系统
# 临时目录，三平台都真实存在。
CWD = Path(tempfile.gettempdir())

# 外部 `sleep` 只在 POSIX 有；用解释器内联等待，语义与 `sleep N` 相同，
# 且不依赖 PATH 里的 coreutils（Windows 跑全量 CI 时没有 sleep.exe）。
def _sleep_cmd(seconds: float) -> list[str]:
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


print("\n[B] 正常命令")
rc, out = PL.supervise([sys.executable, "-c", "print('hello')"], CWD, {})
check("退出码 0", rc == 0, f"rc={rc} out={out[:60]}")
check("拿到输出", "hello" in out, out[:60])

print("\n[C] 安静但正常的进程**不许**被杀")
# 这一条就是"不按时间猜"的保证：5 秒里一个字节都不输出，也不许动它。
# 老版本在 stuck_after=2 时会把它杀掉（那条测试自己就写着 stuck_after=2）。
t0 = time.time()
rc, out = PL.supervise(_sleep_cmd(5), CWD, {})
cost = time.time() - t0
check("没有被杀（退出码 0）", rc == 0, f"rc={rc} out={out[:80]}")
check("真的跑完了 5 秒", cost >= 4.5, f"{cost:.1f}s")

print("\n[D] 显式 timeout 仍然可用（运维要强制时）")
t0 = time.time()
rc, out = PL.supervise(_sleep_cmd(30), CWD, {}, timeout=2)
cost = time.time() - t0
check("返回 124", rc == 124, f"rc={rc}")
check("理由写超时", "超时" in out, out[:80])
# Windows 的 taskkill 对控制台进程先温和终止（短执行超时 + 短宽限）再 /F
# （liveness._kill_group 的有界收尾），墙钟上界要覆盖这段平台开销；
# POSIX 收到 SIGTERM 立即退出，保持原来的 6s 上界。下界不变：必须在
# 超时点附近结束，而不是真的等满 30s。
upper = 10 if sys.platform == "win32" else 6
check(f"2~{upper} 秒内结束", 2 <= cost <= upper, f"{cost:.1f}s")

print("\n[E] 判据里不再有任何「按时间猜」的参数")
_sig = inspect.signature(PL.supervise)
check("supervise 没有 stuck_after 参数", "stuck_after" not in _sig.parameters,
      str(list(_sig.parameters)))
check("supervise 没有 silent/quiet/idle 之类的时限参数",
      not any(k in _sig.parameters for k in ("silent", "quiet", "idle", "no_output")),
      str(list(_sig.parameters)))
check("模块里不再有 SILENT_LIMIT_S", not hasattr(PL, "SILENT_LIMIT_S"))
check("模块里不再有 STUCK_MIN_CPU_S", not hasattr(PL, "STUCK_MIN_CPU_S"))
check("模块里不再有 STUCK_AFTER_S", not hasattr(PL, "STUCK_AFTER_S"))

print("\n[G] 接线：会话执行走 wait_session，不是 subprocess.run(timeout=)")
_sess_src = (STACK / "src" / "agent_stack" / "agents" / "session.py").read_text(
    encoding="utf-8")
check("agents/session 调 LIVE.wait_session", "LIVE.wait_session(" in _sess_src)
check("不再有 HARD_CAP_S 那种业务上限", "HARD_CAP_S" not in _sess_src,
      "还留着固定墙钟上限")

print("\n[H] 等子进程用的是 pidfd（内核事件），不是轮询")
# 实现在 `liveness.wait_session`（supervise 只是兼容别名），
# v3 起实现在 `src/agent_stack/runtime/liveness.py`，`scripts/liveness.py`
# 只剩一行整模块替换。**不变量不变**（等待必须用内核事件，不许 sleep 轮询），
# 但检查点必须跟着代码走——继续读壳文件会得到"通过"，而那个"通过"
# 只证明了"壳里没有 pidfd"，什么也没证明。
_live_path = STACK / "src" / "agent_stack" / "runtime" / "liveness.py"
_live_src = (_live_path.read_text(encoding="utf-8") if _live_path.exists()
             else (STACK / "scripts" / "liveness.py").read_text(encoding="utf-8"))
# 源码形状是跨平台不变量：Linux 的 pidfd 事件等待路径在同一文件里，
# Windows/macOS 只是运行时拿不到 os.pidfd_open 而回退，源码仍必须保留它。
check("wait_session 用了 os.pidfd_open", "pidfd_open" in _live_src,
      str(_live_path))
check("wait_session 函数体里没有 time.sleep 轮询",
      "time.sleep" not in _live_src.split("def wait_session", 1)[-1],
      "等待循环里还有 sleep 轮询")
# 真正的事件等待步是 _wait_ready（select/pidfd 或 proc.wait 阻塞），
# time.sleep 只允许出现在杀进程后的宽限轮询里。
try:
    import inspect as _inspect
    _ready_src = _inspect.getsource(PL._wait_ready)
    check("事件等待步 _wait_ready 不做 sleep 轮询",
          "time.sleep" not in _ready_src,
          "_wait_ready 里仍有 time.sleep 轮询")
except (OSError, TypeError):  # noqa: BLE001  # 独立加载路径取不到源码时退化为上面的文本检查
    pass

# 运行时平台行为必须真实：Linux 对存活子进程拿到有效 pidfd；
# Windows/macOS 没有 pidfd，_open_pidfd 必须诚实返回 -1（走 wait 落回），
# 不能在非 Linux 上假装事件可用，也不能让检查被 skip 冒充通过。
if sys.platform == "linux":
    _p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    try:
        _fd = PL._open_pidfd(_p)
        check("Linux: _open_pidfd 对活进程返回真实 fd", _fd >= 0, f"fd={_fd}")
        if _fd >= 0:
            os.close(_fd)
    finally:
        _p.terminate()
        try:
            _p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _p.kill()
else:
    check("非 Linux: 无 pidfd 时 _open_pidfd 诚实回退 -1",
          PL._open_pidfd(None) == -1,
          f"got {PL._open_pidfd(None)!r}")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
