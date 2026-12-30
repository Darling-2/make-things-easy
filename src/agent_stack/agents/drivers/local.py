"""local —— 跨平台的本地进程执行：任何 CLI agent 都能当执行引擎。

为什么不复用 `runtime/liveness.wait_session`
-------------------------------------------
`wait_session` 是 Linux 的判活器：pidfd / inotify / `/proc` / state.db 租约。
它解决的是"会话到底结束没有"这个 Hermes 特有问题，在 Windows / macOS
上不可用。跨平台路径只需要一件事：**跑一条命令，按超时收尸，拿回合并
输出**。这里就是那件事的唯一实现，供 `agents/session.py` 的 CLI 通路在
非 Linux 平台使用。

诚实的边界
----------
Windows 没有进程组信号；超时时先用 `taskkill /T /F` 杀整棵树，失败再
`Popen.kill()`。POSIX 用 `start_new_session` + `killpg`。两者都会把
"超时"如实报成 rc=124，不伪装成正常退出。
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
from pathlib import Path

from agent_stack.ports import process as PPROC
from agent_stack.runtime.platform_resources import process_peak_mb

TIMEOUT_RC = 124
RSS_SAMPLE_INTERVAL_S = 0.25
#: 优雅终止后等待进程组退出的宽限，再 SIGKILL / taskkill /F。
KILL_GRACE_S = 0.5


def _sample_rss(proc: subprocess.Popen, stop: threading.Event,
                peak: list[float]) -> None:
    """运行期间周期采样子进程峰值内存（准入层的数据源）。

    非 Linux 没有 `wait_session` 的采样循环；没有这一步 admission 永远
    拿不到样本 → configured_ceiling() 恒为 1，并发被锁死在 1 路。

    采样失败（platform_resources 返回 None/0 或抛异常）是"没测到"，
    绝不能把 None 当数值比较而让采样线程死掉，也不能写入伪 0 峰值。
    """
    while not stop.is_set():
        try:
            value = process_peak_mb(proc.pid)
        except Exception:  # noqa: BLE001  # noqa: swallow（单次采样失败：跳过本轮，下轮再试）
            value = None
        if isinstance(value, (int, float)) and value > peak[0]:
            peak[0] = float(value)
        if proc.poll() is not None:
            break
        stop.wait(RSS_SAMPLE_INTERVAL_S)


def _record_peak(peak: float) -> None:
    if peak <= 0:
        return
    try:
        from agent_stack.runtime import liveness as LIVE
        LIVE.record_last_rss(peak)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（样本回填失败只少一条准入样本，命令结果不受影响）
        _ = exc


def _kill_tree(proc: subprocess.Popen, *,
               expect_identity: str | None = None,
               pgid: int | None = None) -> None:
    """超时收尸：尽量连孙进程一起杀，失败也不掩盖超时结论。

    Windows 走 ``taskkill /T /F``（经 ports.process，带启动令牌身份校验：
    若 PID 已被复用且令牌不符，拒绝 taskkill 整棵树，只对 Popen 句柄做
    精确的单进程终止）。POSIX 用 start_new_session 建立的进程组 killpg，
    先 SIGTERM 宽限再 SIGKILL；pgid 在起进程时缓存，避免组长先退出后
    getpgid 失败而漏掉组内孙进程。
    """
    if os.name == "nt":
        try:
            PPROC.terminate(proc.pid, force=True,
                            expect_identity=expect_identity)
            return
        except OSError:  # noqa: BLE001  # noqa: swallow（身份不符/taskkill 失败：退回句柄级精确终止，不扩大误伤）
            pass
    else:
        target_pgid = pgid
        if target_pgid is None:
            try:
                target_pgid = os.getpgid(proc.pid)
            except OSError:  # noqa: swallow（组长已退出：用 pid 兜底）
                target_pgid = proc.pid
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):  # noqa: BLE001  # noqa: swallow（发 SIGTERM 时组已不存在：目标已自然退出，无需再发信号；超时结论仍由 proc.wait 与 rc=124 保证）
            pass
        try:
            proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(target_pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):  # noqa: BLE001  # noqa: swallow（强杀时组已空：SIGTERM 已使其退出，无需补杀；下方句柄级 proc.kill 仍会兜底直接子进程）
                pass
    # 句柄级兜底：taskkill/killpg 都没让直接子进程退出时，按确切句柄终止。
    try:
        proc.kill()
    except OSError:  # noqa: BLE001  # noqa: swallow（进程已退出；真正的结论由 communicate 给出）
        pass


def run_process(argv: list[str], cwd: Path | str, env: dict | None = None,
                *, timeout: int = 0) -> tuple[int, str]:
    """跑一条命令并合并 stdout/stderr。返回 `(rc, out)`，永不抛。

    rc 语义与 `runtime/liveness` 一致：命令自己退出用它的返回码；
    超时用 124；命令不存在用 127；启动失败用 126。

    env 语义：None = 继承宿主（控制面自用探针）；给了 dict = 精确
    使用该环境，不再合并宿主 env——旧版合并使上层白名单形同虚设，
    非沙箱 agent 拿到全量宿主密钥。
    """
    if not argv:
        return 126, "命令为空"
    kwargs: dict = {
        "cwd": str(cwd),
        "env": dict(env) if env is not None else None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        # 新进程组让 taskkill /T 能定位整棵树。
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([str(x) for x in argv], **kwargs)
    except FileNotFoundError:
        return 127, f"命令不存在：{argv[0]}"
    except OSError as exc:  # noqa: BLE001
        return 126, f"{type(exc).__name__}: {exc}"

    # 记录启动令牌与进程组：超时收尸时做 PID 身份校验（防 PID 复用误杀），
    # 并在组长先退出后仍能 killpg 到组内孙进程。取不到为 None（未知），
    # 终止路径降级为句柄级精确终止，不伪造身份。
    try:
        identity = PPROC.identity(proc.pid)
    except Exception:  # noqa: BLE001  # noqa: swallow（身份不可得：降级为 pid 级校验）
        identity = None
    pgid: int | None = None
    if os.name != "nt":
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:  # noqa: swallow（启动瞬间退出：留 None，kill 时再取）
            pgid = None

    limit = float(timeout or 0)
    peak = [0.0]
    stop = threading.Event()
    sampler = threading.Thread(target=_sample_rss, args=(proc, stop, peak),
                               name="agent-stack-rss", daemon=True)
    sampler.start()
    try:
        out, _ = proc.communicate(timeout=limit or None)
        return int(proc.returncode), (out or "")
    except subprocess.TimeoutExpired:
        _kill_tree(proc, expect_identity=identity, pgid=pgid)
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # noqa: BLE001  # noqa: swallow（强杀后仍拿不到输出：只保留已经读到的部分）
            out = ""
        return TIMEOUT_RC, ((out or "") + f"\n[超时 {int(limit)}s，进程已终止]")
    finally:
        stop.set()
        sampler.join(timeout=1.0)
        _record_peak(peak[0])


__all__ = ["TIMEOUT_RC", "run_process"]
