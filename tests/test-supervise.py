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
另外提供 proc_report()，用来回答"它现在到底在干什么"——读 /proc 里的事实，
不是"多久没动静"。
"""
from __future__ import annotations

import inspect
import sys
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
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


import pipeline as PL  # noqa: E402

CWD = Path("/tmp")

print("\n[A] CPU 时间读取（诊断用，不再用来判死活）")
check("不存在的 pid 返回 -1", PL.proc_cpu_seconds(999999) < 0,
      str(PL.proc_cpu_seconds(999999)))

import subprocess  # noqa: E402

p = subprocess.Popen(["sleep", "5"])
time.sleep(0.3)
idle_cpu = PL.proc_cpu_seconds(p.pid)
check("睡眠进程 CPU 基本为 0", 0 <= idle_cpu < 0.5, str(idle_cpu))

busy = subprocess.Popen([sys.executable, "-c",
                         "import time\nt=time.time()\nwhile time.time()-t<2: pass"])
time.sleep(1.2)
busy_cpu = PL.proc_cpu_seconds(busy.pid)
check("忙碌进程 CPU 明显增长", busy_cpu > 0.5, str(busy_cpu))
busy.wait()
p.kill()
p.wait()

print("\n[B] 正常命令")
rc, out = PL.supervise([sys.executable, "-c", "print('hello')"], CWD, {})
check("退出码 0", rc == 0, f"rc={rc} out={out[:60]}")
check("拿到输出", "hello" in out, out[:60])

print("\n[C] 安静但正常的进程**不许**被杀")
# 这一条就是"不按时间猜"的保证：5 秒里一个字节都不输出，也不许动它。
# 老版本在 stuck_after=2 时会把它杀掉（那条测试自己就写着 stuck_after=2）。
t0 = time.time()
rc, out = PL.supervise(["sleep", "5"], CWD, {})
cost = time.time() - t0
check("没有被杀（退出码 0）", rc == 0, f"rc={rc} out={out[:80]}")
check("真的跑完了 5 秒", cost >= 4.5, f"{cost:.1f}s")

print("\n[D] 显式 timeout 仍然可用（运维要强制时）")
t0 = time.time()
rc, out = PL.supervise(["sleep", "30"], CWD, {}, timeout=2)
cost = time.time() - t0
check("返回 124", rc == 124, f"rc={rc}")
check("理由写超时", "超时" in out, out[:80])
check("2~6 秒内结束", 2 <= cost <= 6, f"{cost:.1f}s")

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

print("\n[F] proc_report：回答「它在干什么」，答案必须是事实")
r = PL.proc_report(999999)
check("不存在的 pid → alive=False（确定事实，不是猜）", r["alive"] is False, str(r))

q = subprocess.Popen(["sleep", "20"])
time.sleep(0.4)
r2 = PL.proc_report(q.pid)
check("活着的进程 → alive=True", r2["alive"] is True, str(r2))
check("能说出进程状态（R/S/D/Z）", r2["state"] in ("R", "S", "D", "T"), str(r2))
check("能说出卡在哪个内核函数", bool(r2["wchan"]), str(r2))
check("把内核等待点翻译成人话", bool(r2["doing"]), str(r2))
check("能数出线程数", r2["threads"] >= 1, str(r2))
q.kill()
q.wait()
r3 = PL.proc_report(q.pid)
check("进程退出后 alive=False", r3["alive"] is False, str(r3))

print("\n[G] 接线：run_role 用的是 supervise，不是 subprocess.run(timeout=)")
import ast as _ast  # noqa: E402

src = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
_rr = next((n for n in _ast.parse(src).body
            if isinstance(n, _ast.FunctionDef) and n.name == "run_role"), None)
_calls = []
if _rr is not None:
    for node in _ast.walk(_rr):
        if isinstance(node, _ast.Call):
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name:
                _calls.append((name, {kw.arg for kw in node.keywords}))
check("run_role 调 supervise", any(n == "supervise" for n, _ in _calls),
      "找到的调用：" + ", ".join(sorted({n for n, _ in _calls}))[:80])
check("supervise 收到 timeout 关键字",
      any(n == "supervise" and "timeout" in kws for n, kws in _calls))
check("不再有 HARD_CAP_S 那种业务上限", "HARD_CAP_S" not in src,
      "还留着固定墙钟上限")
check("执行者传的是预算值（0=不设）", "timeout=_secs" in src)

print("\n[H] 等子进程用的是 pidfd（内核事件），不是轮询")
# 实现已经收口到 `liveness.wait_session`（pipeline.supervise 只是兼容别名），
# v3 起实现在 `src/agent_stack/runtime/liveness.py`，`scripts/liveness.py`
# 只剩一行整模块替换。**不变量不变**（等待必须用内核事件，不许 sleep 轮询），
# 但检查点必须跟着代码走——继续读壳文件会得到"通过"，而那个"通过"
# 只证明了"壳里没有 pidfd"，什么也没证明。
_live_path = STACK / "src" / "agent_stack" / "runtime" / "liveness.py"
_live_src = (_live_path.read_text(encoding="utf-8") if _live_path.exists()
             else (STACK / "scripts" / "liveness.py").read_text(encoding="utf-8"))
check("wait_session 用了 os.pidfd_open", "pidfd_open" in _live_src,
      str(_live_path))
check("等待循环里没有 time.sleep 轮询",
      "time.sleep" not in _live_src.split("def wait_session", 1)[-1],
      "等待循环里还有 sleep 轮询")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
