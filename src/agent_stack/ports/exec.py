"""ExecPort —— "跑一条命令"的唯一实现。

为什么要收口
------------
改造前 `subprocess.run` 在 `scripts/` 里有 **79 处**，每处各自处理：
超时怎么办、编码用不用 text、env 要不要继承、stderr 要不要留、失败要不要抛。
于是同一类 bug 要在 79 个地方分别修——实测踩过的三种：

  · 超时只杀子进程，孙进程（hermes 会话）变孤儿，继续烧额度；
  · 不带 `errors="replace"`，中文输出遇到坏字节直接 UnicodeDecodeError；
  · 有的地方 `except: return ""`，把"命令失败"变成"命令成功但输出为空"。

这里把它们统一成一件事：**返回结构化结果**（命令层面的失败不抛异常；
唯 timeout<=0 是配置错误，明确抛 ValueError——0 曾经被读成"无限等"，
无人值守时一条卡死命令就能把整轮拖到天荒地老），超时杀整个进程组。
输出流式读取、边读边截断：内存占用与上限同阶，不再全量缓冲后才截。
"""
from __future__ import annotations

import math
import os
import shlex
import threading

MAX_OUTPUT_CHARS = 2_000_000
#: 每条流保留的字节上限（与字符上限同阶）。超限部分排空丢弃并标
#: truncated——不杀进程：verify 类命令输出再多，rc 仍须是它自己的
#: 真实结论，杀掉会把"通过但吵"误判成失败；代价是超限后仍要把
#: 输出读完（CPU/时间由 timeout 与 rlimit 封顶）。
MAX_OUTPUT_BYTES = 2_000_000
_TRUNC_MARK = "\n[输出截断：超过上限]"


def _cap(text: str) -> str:
    text = text or ""
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS] + _TRUNC_MARK
    return text


def _nproc_limit() -> int:
    """子进程 NPROC 上限：默认 4096，`AGENT_STACK_EXEC_NPROC` 可覆盖。

    为什么不是 512：POSIX/macOS 的 RLIMIT_NPROC 按**真实 UID 的全部进程+
    线程**计数，现代桌面（浏览器/IDE/Electron）用户态线程常已 >1000；上限
    低于已有用量时子进程一 fork/建线程就 EAGAIN（实测 `git worktree add`
    报 `cannot fork() for branch: Resource temporarily unavailable`，
    连带 fork 密集型回归偶发全红）。4096 仍远低于无限，配合 RLIMIT_AS/
    timeout 保留防 fork bomb 的边界。
    """
    raw = os.environ.get("AGENT_STACK_EXEC_NPROC", "").strip()
    try:
        value = int(raw)
    except ValueError:  # noqa: swallow（env 写坏 = 用默认上限）
        value = 0
    return value if value > 0 else 4096


def _desired_limits():
    import resource
    # 内存 2GB、CPU 600s、文件 512MB、进程数 4096（可按 UID 线程数调整）：
    # 防 fork bomb/吃满；core=0：core dump 可能含密钥，绝不落盘；
    # NOFILE 1024：防 fd 耗尽拖垮同机其它服务（子进程自己开的 fd 不该无上限）。
    return ((resource.RLIMIT_AS, 2 << 30),
            (resource.RLIMIT_CPU, 600),
            (resource.RLIMIT_FSIZE, 512 << 20),
            (resource.RLIMIT_NPROC, _nproc_limit()),
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_NOFILE, 1024))


def _limit_plan() -> tuple[list, tuple[str, ...]]:
    """父进程先算限额计划：(可下发的 [(res, soft)], 警告)。

    preexec 在子进程里执行，失败无从回报父进程——旧实现单项失败
    静默吞，"有限额"可能只是宣称。这里先在父进程对当前 hard 上限
    钳制：期望值超过 hard 时非特权进程抬不上去，钳到 hard 并把
    警告带进 ExecResult.warnings，限额打折必须可见。读不到
    resource/getrlimit 的平台返回空计划 + 警告，不假装有限额。
    """
    try:
        import resource
    except ImportError:
        return [], ("rlimit 不可用：本平台无 resource 模块，命令仅受超时与输出上限约束",)
    plan: list = []
    warnings: list[str] = []
    for res, want in _desired_limits():
        name = {getattr(resource, n): n for n in dir(resource)
                if n.startswith("RLIMIT_")}.get(res, str(res))
        try:
            _soft, hard = resource.getrlimit(res)
        except (OSError, ValueError) as exc:
            warnings.append(f"rlimit {name} 读取失败，未下发：{exc}")
            continue
        soft = want
        if hard != resource.RLIM_INFINITY and want > hard:
            soft = hard
            warnings.append(
                f"rlimit {name} 期望 {want} 超过 hard 上限 {hard}，钳制为 {hard}")
        plan.append((res, soft))
    return plan, tuple(warnings)


def _make_preexec(plan):  # pragma: no cover - 子进程内执行
    def _apply() -> None:
        import resource
        for res, soft in plan:
            try:
                _cur_soft, hard = resource.getrlimit(res)
                resource.setrlimit(res, (soft, hard))
            except Exception:  # noqa: BLE001,S110  # noqa: swallow（父进程已按 hard 钳制并告警；子进程内无回报通道，单项失败不阻断其余限额）
                pass
    return _apply

import signal
import subprocess
import time
from typing import NamedTuple, Protocol


class ExecResult(NamedTuple):
    """执行结果。

    故意保留 `stdout` / `stderr` / `returncode` 三个别名：
    迁移 `subprocess.run(...)` 时调用方只改函数名，**不用改属性访问**。
    这样 70 多处替换是纯文本的、可逐个文件验证，而不是一次性重写逻辑。
    """

    rc: int
    out: str
    err: str
    timed_out: bool = False
    seconds: float = 0.0
    #: stdout/stderr 任一超限被截断（排空丢弃，rc 仍为命令真实结论）
    truncated: bool = False
    #: 限额打折等执行环境警告（rlimit 钳制/不可用），不静默
    warnings: tuple[str, ...] = ()
    #: 字节级活跃度证据（思考/心跳/挂死的区分依据；无采样时为 None/0）
    activity_bytes: int = 0
    activity_chunks: int = 0
    activity_quiet_s: float | None = None
    #: 事件级空闲看门狗提前中止的原因（空串 = 不是早停）
    stall_reason: str = ""

    # ── 兼容 subprocess.CompletedProcess ──
    @property
    def stdout(self) -> str:
        return self.out

    @property
    def stderr(self) -> str:
        return self.err

    @property
    def returncode(self) -> int:
        return self.rc

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def all(self) -> str:
        """stdout + stderr。日志里要的是"全部输出"，不是只有 stdout。"""
        return (self.out + ("\n" if self.out and self.err else "") + self.err).strip()

    def tail(self, n: int = 400) -> str:
        return self.all[-n:]


class ExecPort(Protocol):
    def run(self, cmd, *, cwd=None, timeout=None, env=None,
            stdin: str | None = None) -> ExecResult: ...


def _kill_tree(pid: int) -> None:
    """超时后杀掉**整个进程树**（子进程 + 孙进程）。

    Windows 没有 killpg / getpgid，用 `taskkill /T /F` 杀树——否则超时分支
    会抛 AttributeError，把"超时"变成"Executor 异常"（hypotheses 基准因此
    误判过）。POSIX 用 killpg 先 SIGTERM，1 秒后补 SIGKILL。

    POSIX 细节：组长（pid 本身）退出后 `os.getpgid(pid)` 会抛
    ProcessLookupError，但组里的孙进程可能还活着。所以组号只在开头取一次
    （组长一定还是自己进程组的 leader），补 SIGKILL 用缓存的组号。
    """
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):  # noqa: swallow（taskkill 不可用：没有别的杀树手段，communicate 的退出码兜底）
            pass
        return
    try:
        pgid = os.getpgid(pid)
    except OSError:  # noqa: swallow（取不到组号：按约定 pid 就是新进程组的组号）
        pgid = pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):  # noqa: swallow（整个组已消失：这正是想要的结果）
        pass
    time.sleep(1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):  # noqa: swallow（宽限期后组已自行退干净，无需再补刀）
        pass


def _native_argv(argv):
    """Windows：把 `cmd.exe /c <整条命令>` 还原成一条命令行走 CreateProcess。

    为什么不能交给 `subprocess.list2cmdline`：它把第三个参数当**普通参数**，
    用反斜杠转义内层引号（`\\"`）——而 cmd.exe 不认这种转义。实测
    `python -c "import os,sys;…"` 到解释器手里变成 `"import`，验收恒挂。
    命令本身已经是 `sandbox.wrap` 拼好的一条 shell 串，这里按原样交付
    cmd.exe 才是正确语义。
    """
    if (os.name == "nt" and isinstance(argv, list) and len(argv) == 3
            and str(argv[0]).lower().endswith("cmd.exe")
            and str(argv[1]).lower() == "/c"):
        return f'"{argv[0]}" /c {argv[2]}'
    return argv


class _StreamSink:
    """一条输出流的流式收集器：保留上限内字节，超限排空丢弃。

    排空而非杀进程：管道不读满会让子进程堵在 write 上假死；
    杀进程会篡改 rc。排空丢弃的代价只是把输出读完，时间仍受
    timeout/RLIMIT_CPU 封顶。内存恒定 O(MAX_OUTPUT_BYTES)。
    """

    def __init__(self) -> None:
        from agent_stack.ports import liveness as _LIVE
        self._buf = bytearray()
        self.truncated = False
        self.monitor = _LIVE.ActivityMonitor()

    def feed(self, chunk: bytes) -> None:
        self.monitor.feed(chunk)
        room = MAX_OUTPUT_BYTES - len(self._buf)
        if room <= 0:
            self.truncated = True
            return
        if len(chunk) > room:
            self._buf += chunk[:room]
            self.truncated = True
        else:
            self._buf += chunk

    def text(self) -> str:
        out = bytes(self._buf).decode("utf-8", "replace").strip()
        if self.truncated:
            out = _cap(out) + ("" if out.endswith(_TRUNC_MARK.strip())
                               else _TRUNC_MARK)
        return _cap(out)


def _pump(stream, sink: _StreamSink) -> None:
    try:
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") \
                else stream.read(65536)
            if not chunk:
                break
            sink.feed(chunk)
    except (OSError, ValueError):  # noqa: swallow（管道被强杀关闭：已收集部分照常返回）
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):  # noqa: swallow（关闭已断管道无事可做）
            pass


def _feed_stdin(stream, data: bytes) -> None:
    try:
        stream.write(data)
        stream.flush()
    except (BrokenPipeError, OSError, ValueError):  # noqa: swallow（子进程提前退出不读 stdin：rc 会说明一切）
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):  # noqa: swallow（子进程提前退出后关闭 stdin 管道失败无事可做）
            pass


def _resolve_stall(stall_s, reasoning_floor_s, live) -> tuple[float, float]:
    if stall_s is None:
        try:
            stall_s = float(os.environ.get(
                "AGENT_STACK_SESSION_STALL_S", "0") or 0)
        except ValueError:
            stall_s = 0.0
    stall_s = max(0.0, float(stall_s or 0))
    floor_s = float(reasoning_floor_s if reasoning_floor_s is not None
                    else live.DEFAULT_REASONING_FLOOR_S)
    return stall_s, floor_s


def _limit_context():
    if os.name != "posix":
        return [], ("rlimit 不可用：非 POSIX 平台，命令仅受超时与输出上限约束",)
    return _limit_plan()


def _exec_argv(cmd, shell: bool):
    """返回 (argv_for_error, argv_for_popen)。"""
    if shell:
        argv = str(cmd) if not isinstance(cmd, (list, tuple)) else " ".join(
            str(c) for c in cmd)
        return argv, argv
    argv = ([str(c) for c in cmd] if isinstance(cmd, (list, tuple))
            else shlex.split(str(cmd)))
    return argv, _native_argv(argv)


def _start_pumps(p, out_sink, err_sink, stdin) -> list:
    threads = [
        threading.Thread(target=_pump, args=(p.stdout, out_sink),
                         daemon=True),
        threading.Thread(target=_pump, args=(p.stderr, err_sink),
                         daemon=True),
    ]
    for th in threads:
        th.start()
    if stdin is not None and p.stdin is not None:
        threading.Thread(
            target=_feed_stdin,
            args=(p.stdin, str(stdin).encode("utf-8", "replace")),
            daemon=True).start()
    return threads


def _wait_process(p, tmo: float, stall_s: float, floor_s: float,
                  out_sink, err_sink) -> tuple[bool, str]:
    """等进程退出或超时/空闲看门狗触发；返回 (timed_out, stall_reason)。"""
    if stall_s > 0:
        deadline = time.monotonic() + tmo
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return True, ""
            if p.poll() is not None:
                return False, ""
            time.sleep(min(0.5, left))
            a0, a1 = out_sink.monitor.activity, err_sink.monitor.activity
            last_ev = max(a0.last_event_at or a0.started_at,
                          a1.last_event_at or a1.started_at)
            grace = floor_s if (a0.reasoning_chunks or a1.reasoning_chunks) \
                else stall_s
            quiet = time.monotonic() - last_ev
            if quiet > grace:
                return True, f"no_activity_{grace:g}s（quiet={quiet:.1f}s）"
    try:
        p.wait(timeout=tmo)
    except subprocess.TimeoutExpired:
        return True, ""
    return False, ""


def _build_exec_result(p, out_sink, err_sink, t0: float, tmo: float,
                       timed_out: bool, stall_reason: str,
                       limit_warnings) -> ExecResult:
    out, err = out_sink.text(), err_sink.text()
    truncated = out_sink.truncated or err_sink.truncated
    a0, a1 = out_sink.monitor.activity, err_sink.monitor.activity
    ev = max(a0.last_event_at or a0.started_at,
             a1.last_event_at or a1.started_at)
    activity = {"bytes": a0.bytes_seen + a1.bytes_seen,
                "chunks": a0.chunks + a1.chunks,
                "quiet_s": round(max(0.0, time.monotonic() - ev), 2)}
    if timed_out:
        detail = (f"STALL {stall_reason}" if stall_reason
                  else f"超时（{tmo}s）")
        return ExecResult(124, out, err or detail, True,
                          round(time.time() - t0, 2),
                          truncated=truncated,
                          warnings=limit_warnings,
                          activity_bytes=activity["bytes"],
                          activity_chunks=activity["chunks"],
                          activity_quiet_s=activity["quiet_s"],
                          stall_reason=stall_reason)
    return ExecResult(p.returncode if p.returncode is not None else 124,
                      out, err, False, round(time.time() - t0, 2),
                      truncated=truncated, warnings=limit_warnings,
                      activity_bytes=activity["bytes"],
                      activity_chunks=activity["chunks"],
                      activity_quiet_s=activity["quiet_s"])


class SubprocessExec:
    """默认实现。**唯一**允许调 subprocess 的地方。

    超时处理：`start_new_session=True` 让子进程成为新进程组的组长，
    超时时 `_kill_tree` 整组——否则 hermes 会话（孙进程）会活下来继续跑。

    timeout 语义：`None` = 用 default_timeout；显式值必须为正数，
    0/负数/NaN/inf 抛 ValueError（配置错误要当场暴露，不许读成
    "无限等"）。真要不限时是运维决策，不走这个端口。
    """

    def __init__(self, default_timeout: float = 120.0) -> None:
        if not (math.isfinite(default_timeout) and default_timeout > 0):
            raise ValueError(
                f"default_timeout 必须为正数：{default_timeout!r}")
        self.default_timeout = float(default_timeout)

    def _resolve_timeout(self, timeout) -> float:
        if timeout is None:
            return self.default_timeout
        tmo = float(timeout)
        if not (math.isfinite(tmo) and tmo > 0):
            raise ValueError(
                f"timeout 必须为正数（None=默认 {self.default_timeout}s）："
                f"{timeout!r}")
        return tmo

    def _popen(self, argv, popen_argv, *, shell: bool, cwd, env: dict,
               stdin, plan, t0: float, limit_warnings):
        """起子进程；返回 (Popen, None) 或 (None, 失败结果)。"""
        try:
            p = subprocess.Popen(
                popen_argv,
                shell=shell,
                cwd=str(cwd) if cwd else None,
                env=env,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # 超时才能杀整组
                preexec_fn=_make_preexec(plan) if plan else None,
            )
            return p, None
        except FileNotFoundError:
            return None, ExecResult(127, "", f"命令不存在：{argv[0]}", False,
                                    round(time.time() - t0, 2),
                                    warnings=limit_warnings)
        except OSError as exc:
            return None, ExecResult(126, "", f"{type(exc).__name__}: {exc}", False,
                                    round(time.time() - t0, 2),
                                    warnings=limit_warnings)

    def run(self, cmd, *, cwd=None, timeout=None, env=None,
            stdin: str | None = None, input: str | None = None,
            shell: bool = False, stall_s: float | None = None,
            reasoning_floor_s: float | None = None,
            **_compat) -> ExecResult:
        """跑一条命令。

        `**_compat` 吞掉 `capture_output / text / check / encoding / errors`
        这些 subprocess 专有参数——它们在这里没有意义（我们**总是**捕获输出、
        总是 text、命令失败不抛异常），但接受它们让迁移可以只改函数名。
        唯一例外：timeout<=0 是配置错误，抛 ValueError。

        `stall_s` 是**事件级空闲看门狗**（0/None = 关，保持原行为）：
        stdout/stderr 任一字节到达都重置空闲计时；若已见到推理信号则自动
        放宽到 `reasoning_floor_s`（默认 240s）。挂死时整组早停并如实标
        `stall_reason`，让上层把这一轮迅速交给另一路供应，而不是干等总超时。
        """
        from agent_stack.ports import liveness as _LIVE
        stall_s, floor_s = _resolve_stall(stall_s, reasoning_floor_s, _LIVE)
        if stdin is None and input is not None:
            stdin = input
        tmo = self._resolve_timeout(timeout)
        argv, popen_argv = _exec_argv(cmd, shell)
        t0 = time.time()
        # exact_env=True：env 即完整环境，不合并宿主（模型产出的
        # verify 命令走这条，宿主密钥不进子进程）。默认合并保持
        # 控制面自用调用（git 等）行为不变。
        if _compat.pop("exact_env", False):
            full_env = dict(env or {})
        else:
            full_env = {**os.environ, **(env or {})}
        plan, limit_warnings = _limit_context()
        p, err_result = self._popen(
            argv, popen_argv, shell=shell, cwd=cwd, env=full_env,
            stdin=stdin, plan=plan, t0=t0, limit_warnings=limit_warnings)
        if p is None:
            return err_result
        out_sink, err_sink = _StreamSink(), _StreamSink()
        threads = _start_pumps(p, out_sink, err_sink, stdin)
        timed_out, stall_reason = _wait_process(
            p, tmo, stall_s, floor_s, out_sink, err_sink)
        if timed_out:
            _kill_tree(p.pid)
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:  # noqa: swallow（强杀后仍不退：rc=124 兜底，输出取已收集部分）
                pass
        # 进程已退/被杀后管道 EOF，收集线程随即收尾；给有界等待，
        # 孙进程若继承管道不放手也不许把调用方拖死。
        for th in threads:
            th.join(timeout=2)
        return _build_exec_result(p, out_sink, err_sink, t0, tmo, timed_out,
                                  stall_reason, limit_warnings)



# 模块级默认实例：调用方不想持有依赖时用它（生产/测试都可以替换）
_default: ExecPort = SubprocessExec()


def set_default(port: ExecPort) -> None:
    """测试/组合根用：替换全局默认实现。"""
    global _default
    _default = port


def run(cmd, *, cwd=None, timeout=None, env=None,
        stdin: str | None = None, **compat) -> ExecResult:
    """模块级便利函数。

    `**compat` 必须转发下去：迁移时调用方写的是 `subprocess.run(x,
    capture_output=True, text=True)`，少转发一个参数就是
    `TypeError: unexpected keyword argument`（实测 2026-11-01 一次回归里
    test-core / test-hypotheses / test-gate 全红，就是这个原因）。
    """
    return _default.run(cmd, cwd=cwd, timeout=timeout, env=env,
                        stdin=stdin, **compat)


def out(cmd, *, cwd=None, timeout=None, env=None, **compat) -> str:
    """只要 stdout 的兼容形态（老代码 `sh()` 的语义）。

    注意：命令失败时返回空串——这是**历史语义**，新代码请用 `run()` 拿 rc。
    """
    return run(cmd, cwd=cwd, timeout=timeout, env=env, **compat).out
