"""ExecPort —— "跑一条命令"的唯一实现。

为什么要收口
------------
改造前 `subprocess.run` 在 `scripts/` 里有 **79 处**，每处各自处理：
超时怎么办、编码用不用 text、env 要不要继承、stderr 要不要留、失败要不要抛。
于是同一类 bug 要在 79 个地方分别修——实测踩过的三种：

  · 超时只杀子进程，孙进程（hermes 会话）变孤儿，继续烧额度；
  · 不带 `errors="replace"`，中文输出遇到坏字节直接 UnicodeDecodeError；
  · 有的地方 `except: return ""`，把"命令失败"变成"命令成功但输出为空"。

这里把它们统一成一件事：**返回结构化结果，永不抛异常**，超时杀整个进程组。
"""
from __future__ import annotations

import os
import shlex

MAX_OUTPUT_CHARS = 2_000_000


def _cap(text: str) -> str:
    text = text or ""
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS] + "\n[输出截断：超过上限]"
    return text


def _preexec_limits():  # pragma: no cover - 子进程内执行
    try:
        import resource
        # 内存 2GB、CPU 600s、文件 512MB、进程数 512：防 fork bomb/吃满。
        for res, lim in ((resource.RLIMIT_AS, 2 << 30),
                         (resource.RLIMIT_CPU, 600),
                         (resource.RLIMIT_FSIZE, 512 << 20),
                         (resource.RLIMIT_NPROC, 512)):
            try:
                resource.setrlimit(res, (lim, lim))
            except Exception:  # noqa: BLE001,S110  # noqa: swallow（单项限额设置失败不阻断命令执行，其余限额仍生效）
                pass
    except Exception:  # noqa: BLE001,S110  # noqa: swallow（无 resource 模块的平台跳过限额，命令仍受超时与输出上限约束）
        pass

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


class SubprocessExec:
    """默认实现。**唯一**允许调 subprocess 的地方。

    超时处理：`start_new_session=True` 让子进程成为新进程组的组长，
    超时时 `_kill_tree` 整组——否则 hermes 会话（孙进程）会活下来继续跑。
    """

    def __init__(self, default_timeout: float = 120.0) -> None:
        self.default_timeout = default_timeout

    def run(self, cmd, *, cwd=None, timeout=None, env=None,
            stdin: str | None = None, input: str | None = None,
            shell: bool = False, **_compat) -> ExecResult:
        """跑一条命令。

        `**_compat` 吞掉 `capture_output / text / check / encoding / errors`
        这些 subprocess 专有参数——它们在这里没有意义（我们**总是**捕获输出、
        总是 text、从不抛异常），但接受它们让迁移可以只改函数名。
        """
        if stdin is None and input is not None:
            stdin = input
        if shell:
            argv = str(cmd) if not isinstance(cmd, (list, tuple)) else " ".join(
                str(c) for c in cmd)
        else:
            argv = ([str(c) for c in cmd] if isinstance(cmd, (list, tuple))
                    else shlex.split(str(cmd)))
        t0 = time.time()
        tmo = self.default_timeout if timeout is None else float(timeout or 0)
        full_env = {**os.environ, **(env or {})}
        try:
            p = subprocess.Popen(
                _native_argv(argv) if not shell else argv,
                shell=shell,
                cwd=str(cwd) if cwd else None,
                env=full_env,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",       # 中文输出遇坏字节不能让整轮失败
                start_new_session=True,  # 超时才能杀整组
                preexec_fn=_preexec_limits if os.name == "posix" else None,
            )
        except FileNotFoundError:
            return ExecResult(127, "", f"命令不存在：{argv[0]}", False,
                              round(time.time() - t0, 2))
        except OSError as exc:
            return ExecResult(126, "", f"{type(exc).__name__}: {exc}", False,
                              round(time.time() - t0, 2))

        try:
            out, err = p.communicate(input=stdin, timeout=tmo or None)
            return ExecResult(p.returncode, _cap((out or "").strip()),
                              _cap((err or "").strip()), False,
                              round(time.time() - t0, 2))
        except subprocess.TimeoutExpired:
            _kill_tree(p.pid)
            try:
                out, err = p.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # noqa: BLE001  # noqa: swallow（强杀后仍拿不到输出）
                out, err = "", ""
            return ExecResult(124, (out or "").strip(),
                              (err or "").strip() or f"超时（{tmo}s）", True,
                              round(time.time() - t0, 2))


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
