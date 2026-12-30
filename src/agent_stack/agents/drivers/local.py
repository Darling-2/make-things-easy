"""local —— 跨平台的本地进程执行：任何 CLI agent 都能当执行引擎。

为什么不复用 `runtime/liveness.wait_session`
-------------------------------------------
`wait_session` 是 Linux 的判活器：pidfd / inotify / `/proc` / state.db 租约。
它解决的是"会话到底结束没有"这个 Hermes 特有问题，在 Windows / macOS
上不可用。跨平台路径只需要一件事：**跑一条命令，按超时/空闲收尸，拿回合并
输出**。这里就是那件事的唯一实现，供 `agents/session.py` 的 CLI 通路在
非 Linux 平台使用。

实时状态（v6.86+）
------------------
`run_process` 边跑边读输出（raw 管道 + 增量解码），把流式字节喂给
`ports.liveness.ActivityMonitor` 做事件级判活：

  · `AGENT_STACK_SESSION_STALL_S > 0` 时启用空闲看门狗：长时间没有任何
    输出（推理信号走推理下限）就杀整棵树回报 rc=124，而不是干等到总超时；
  · 环境里有 `AGENT_STACK_LIVE_LEDGER` 时，周期把 `session.activity`
    （状态/最后活动类型/安静秒数/字节数/pid）追加到主题的
    `session_live.jsonl`，控制台据此展示「思考中 / 输出中 / 无进展」；
  · 写账本失败一律 fail-open，绝不影响命令执行与返回。

诚实的边界
----------
Windows 没有进程组信号；超时时先用 `taskkill /T /F` 杀整棵树，失败再
`Popen.kill()`。POSIX 用 `start_new_session` + `killpg`。两者都会把
"超时"如实报成 rc=124，不伪装成正常退出。
"""
from __future__ import annotations

import codecs
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from agent_stack.ports import liveness as PLIVE
from agent_stack.runtime.platform_resources import process_peak_mb
from agent_stack.store import session_live as SLIVE

TIMEOUT_RC = 124
RSS_SAMPLE_INTERVAL_S = 0.25
_READ_CHUNK_S = 0.2


def _sample_rss(proc: subprocess.Popen, stop: threading.Event,
                peak: list[float]) -> None:
    """运行期间周期采样子进程峰值内存（准入层的数据源）。

    非 Linux 没有 `wait_session` 的采样循环；没有这一步 admission 永远
    拿不到样本 → configured_ceiling() 恒为 1，并发被锁死在 1 路。
    """
    while not stop.is_set():
        value = process_peak_mb(proc.pid)
        if value > peak[0]:
            peak[0] = value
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


def _kill_tree(proc: subprocess.Popen) -> None:
    """超时收尸：整组 SIGTERM → 宽限等待 → 整组 SIGKILL，失败不掩盖超时结论。

    只 `proc.kill()` 主进程会留下忽略 SIGTERM 的孙进程（例如 CLI 拉起的
    子工具）继续占着管道/CPU，所以组号只在开头取一次（组长退出后
    `getpgid` 会抛 ProcessLookupError），补刀也用这个组号。
    """
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10)
            return
        except (OSError, subprocess.SubprocessError):  # noqa: BLE001  # noqa: swallow（taskkill 不可用就退回单进程 kill，超时结论不变）
            pass
        try:
            proc.kill()
        except OSError:  # noqa: BLE001  # noqa: swallow（进程已退出；真正的结论由 poll 给出）
            pass
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:  # noqa: BLE001  # noqa: swallow（组号取不到时按约定 pid 就是新进程组 leader）
        pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):  # noqa: BLE001  # noqa: swallow（进程组已不存在，直接补刀/回收）
        pass
    # 宽限 1s：先 poll 回收组长，再看组里是否还有成员；组已清空就不用等满。
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            proc.poll()
        except OSError:  # noqa: BLE001  # noqa: swallow（poll 失败不阻塞收尸）
            pass
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:  # noqa: swallow（组内进程已全部退出，无需再等宽限期）
            return
        except PermissionError:  # noqa: swallow（无权限探测组内成员：不再等宽限，直接尝试 SIGKILL 与主进程 kill）
            break
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):  # noqa: BLE001  # noqa: swallow（宽限期内组已退干净，无需补刀）
        pass
    try:
        proc.kill()
    except OSError:  # noqa: BLE001  # noqa: swallow（主进程已退出；真正的结论由 poll 给出）
        pass


def _env_float(env: dict, key: str, default: float) -> float:
    raw = str((env or {}).get(key) or "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:  # noqa: swallow（坏配置按默认值：看门狗开关不该砸会话）
        return default


def _pump_stdout(stream, text_parts: list[str], monitor,
                 stop: threading.Event) -> None:
    """后台读线程：raw read 不被缓冲吞住，边读边解码边喂活跃度账本。"""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    try:
        while not stop.is_set():
            try:
                chunk = stream.read(4096)
            except (OSError, ValueError):  # noqa: BLE001  # noqa: swallow（管道已关闭：结束读取）
                break
            if not chunk:
                break
            if isinstance(chunk, bytes):
                text = decoder.decode(chunk)
            else:  # pragma: no cover - 防御性：若未来换成文本流也能工作
                text = str(chunk)
            if text:
                text_parts.append(text)
                try:
                    monitor.feed(text)
                except Exception:  # noqa: BLE001  # noqa: swallow（分类器异常不影响收输出）
                    pass
    finally:
        try:
            tail = decoder.decode(b"", final=True)
            if tail:
                text_parts.append(tail)
        except Exception:  # noqa: BLE001  # noqa: swallow（解码尾部失败就丢弃残片）
            pass
        try:
            stream.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（关闭失败随进程回收）
            pass


def _emit_activity(writer, snap: dict, pid: int, *, stalled: bool = False,
                   heartbeat_s: float = 0.0) -> None:
    if writer is None:
        return
    writer.emit(
        "session.activity",
        activity_state=("stalled" if stalled else str(snap.get("state") or "")),
        last_kind=str(snap.get("last_kind") or ""),
        quiet_s=float(snap.get("quiet_s") or 0.0),
        since_start_s=float(snap.get("since_start_s") or 0.0),
        # 账本尾部截断丢掉 session.start 后，topic_status 仍能用最近心跳
        # 反推出真实开始时间，不把 elapsed_s 重置成本条心跳的时间。
        started_epoch=time.time() - float(snap.get("since_start_s") or 0.0),
        bytes=int(snap.get("bytes") or 0),
        pid=int(pid or 0),
        heartbeat_s=float(heartbeat_s or 0.0),
    )


def run_process(argv: list[str], cwd: Path | str, env: dict | None = None,
                *, timeout: int = 0) -> tuple[int, str]:
    """跑一条命令并合并 stdout/stderr。返回 `(rc, out)`，永不抛。

    rc 语义与 `runtime/liveness` 一致：命令自己退出用它的返回码；
    总超时/空闲停滞用 124；命令不存在用 127；启动失败用 126。
    """
    if not argv:
        return 126, "命令为空"
    full_env = {**os.environ, **(env or {})}
    kwargs: dict = {
        "cwd": str(cwd),
        "env": full_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "bufsize": 0,  # raw 管道：read() 有数据就返回，不被 4KB 缓冲憋住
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

    limit = float(timeout or 0)
    stall_s = _env_float(full_env, "AGENT_STACK_SESSION_STALL_S", 0.0)
    heartbeat_s = max(0.5, _env_float(
        full_env, SLIVE.ENV_HEARTBEAT_S, SLIVE.DEFAULT_HEARTBEAT_S))
    writer = SLIVE.LiveWriter.from_env(full_env)
    monitor = PLIVE.ActivityMonitor()
    text_parts: list[str] = []
    read_stop = threading.Event()
    reader = threading.Thread(
        target=_pump_stdout, args=(proc.stdout, text_parts, monitor, read_stop),
        name="agent-stack-stdout", daemon=True)
    reader.start()

    peak = [0.0]
    stop = threading.Event()
    sampler = threading.Thread(target=_sample_rss, args=(proc, stop, peak),
                               name="agent-stack-rss", daemon=True)
    sampler.start()

    t0 = time.monotonic()
    deadline = t0 + limit if limit > 0 else None
    timed_out = ""  # "total" | "stall"
    stall_grace = 0.0
    last_emit = float("-inf")  # 启动后立刻写一帧，不依赖机器开机时长
    last_sig: tuple[str, str] | None = None
    try:
        while True:
            snap = monitor.state(
                idle_grace_s=(stall_s if stall_s > 0 else PLIVE.DEFAULT_IDLE_GRACE_S),
                reasoning_floor_s=max(PLIVE.DEFAULT_REASONING_FLOOR_S, stall_s),
            )
            now = time.monotonic()
            if writer is not None:
                sig = (str(snap.get("state") or ""),
                       str(snap.get("last_kind") or ""))
                if now - last_emit >= heartbeat_s or (
                        sig != last_sig and now - last_emit >= 0.25):
                    _emit_activity(writer, snap, proc.pid,
                                   heartbeat_s=heartbeat_s)
                    last_emit = now
                    last_sig = sig
            if proc.poll() is not None:
                break
            if deadline is not None and now >= deadline:
                timed_out = "total"
                break
            if stall_s > 0 and float(snap.get("quiet_s") or 0.0) > float(
                    snap.get("grace_s") or stall_s):
                timed_out = "stall"
                stall_grace = float(snap.get("grace_s") or stall_s)
                _emit_activity(writer, snap, proc.pid, stalled=True,
                               heartbeat_s=heartbeat_s)
                break
            time.sleep(_READ_CHUNK_S)

        if timed_out:
            _kill_tree(proc)
        # 进程退出/被杀后读线程应读到 EOF；给孙进程留着的管道 3s 上限。
        reader.join(timeout=3.0 if timed_out else 5.0)
        if reader.is_alive():
            read_stop.set()
            try:
                proc.stdout.close()
            except Exception:  # noqa: BLE001  # noqa: swallow（关闭失败不影响结论）
                pass
            reader.join(timeout=1.0)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # noqa: BLE001  # noqa: swallow（强杀后仍不退出：按超时结论返回）
            pass
        out = "".join(text_parts)
        if timed_out == "total":
            return TIMEOUT_RC, out + f"\n[超时 {int(limit)}s，进程已终止]"
        if timed_out == "stall":
            return TIMEOUT_RC, out + (
                f"\n[停滞 {stall_grace:g}s 无活动，进程已终止]")
        return int(proc.returncode), out
    finally:
        stop.set()
        sampler.join(timeout=1.0)
        _record_peak(peak[0])


__all__ = ["TIMEOUT_RC", "run_process"]
