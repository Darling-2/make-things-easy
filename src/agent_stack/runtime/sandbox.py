"""sandbox.py — 把"模型写出来的命令"关进文件系统沙箱。

为什么需要
----------
`pipeline.verify()` 原来用 `shell=True` 直接执行规划者模型给的
`verify_commands`。命令内容来自模型，等于：

    模型 → 任意 shell → 想干什么干什么

实测（2026-10-30）：一条 `sudo -n id > /tmp/pwn.txt` 直接把 root 拿到手，
`/tmp/pwn.txt` 里是 `uid=0(root)`。`life.run_checks()` 是同样的写法。

两层防护，各自独立成立：

1. **词表拦截**：出现 sudo/su/pkexec/docker/systemctl 之类，直接判不通过。
   便宜、可读、失败原因明确。但它只是"别写这种命令"，不是边界。

2. **bwrap**：`--ro-bind / /` + 只把工作目录 bind 成可写 + no_new_privs。
   这一层挡的是**提权这个动作本身**——不管密码知不知道、不管将来会不会
   又冒出一条 sudo 授权，沙箱里的进程都用不上。

   实测同一组 flag：`sudo -n id` → rc=1 "no new privileges"；
   工作目录可写；`echo x >> ~/agent-stack/README.md` → 只读文件系统。

没装 bwrap 时降级为"只做词表拦截"，并在返回值里明确标注——不静默降级。
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

BWRAP = shutil.which("bwrap")

# 标记"当前进程已经在沙箱里"。父进程 bwrap 用 --setenv 传下来。
# 为什么需要：bwrap 不能套娃（非特权用户命名空间只能建一层），
# 而"验证命令里再跑一次本项目的验证/测试"是完全合法的用法。
SANDBOXED_ENV = "AGENT_STACK_SANDBOXED"

# 这些词出现在验证命令里就判不通过。
# 覆盖三类：提权（sudo/su/doas/pkexec）、越界（docker/systemctl/mount/
# insmod/modprobe/nsenter/chroot）、以及 bwrap 自己（防止套娃绕过）。
FORBIDDEN = re.compile(
    r"(?:^|[\s;&|()`$/])(sudo|su|doas|pkexec|nsenter|chroot|docker|podman|"
    r"systemctl|service|mount|umount|insmod|modprobe|bwrap|capsh)(?=\s|$|[;&|)`])"
)


def refuse_reason(cmd: str) -> str | None:
    """返回拒绝理由；可以跑就返回 None。"""
    m = FORBIDDEN.search(cmd or "")
    if m:
        return (f"验证命令里出现特权/越界动作 `{m.group(1)}`，"
                f"控制面不执行它（验证只该检查产物，不该改系统）")
    return None


#: 命令里把 `python`/`pytest` 当**独立命令词**（不是 python3 / mypython 的子串）。
_INTERP_WORD = re.compile(r"(?:^|[\s;&|()`$/])(python|pytest)(?=\s|$|[;&|)`])")


def _with_interp_shims(cmd: str) -> str:
    """模型写的验收命令常用裸 `python`/`pytest`，而目标机往往只有 python3
    加 `python3 -m pytest`。给这类命令前挂一段 shim：在 /tmp（沙箱里是
    tmpfs，宿主也可写）建 python→python3、pytest→python3 -m pytest，
    **追加**到 PATH——真实解释器若存在仍优先，绝不覆盖；没有 python3 就不挂。
    只补缺的那一个，两个都在则原样返回。

    实测 2026-11-12：epic 机器判据 `python -m py_compile scripts/health_demo.py`
    在 Pi 上 rc=127 "python: not found"——产品本身是好的（python3 跑通、7 测试
    全过），整条验收链却卡在一个解释器名上，epic 永远过不了走查闸。
    """
    if not _INTERP_WORD.search(cmd or ""):
        return cmd
    # shim 是 POSIX 形状（mkdir/ln/PATH=），Windows 上 `PATH="…"` 不是
    # 合法 cmd 语法，整条命令会以 "The system cannot find the path
    # specified" 失败——甚至比不做 shim 更糟。Windows 本就有 `python`，
    # 不需要补名。
    if os.name == "nt":
        return cmd
    py3 = shutil.which("python3")
    if not py3:
        return cmd
    d = "/tmp/.agent-stack-interp-shims"
    setup = [f"mkdir -p {d} 2>/dev/null"]
    if not shutil.which("python"):
        setup.append(f"ln -sf {shlex.quote(py3)} {d}/python 2>/dev/null")
    if not shutil.which("pytest"):
        setup.append(
            f"printf '#!/bin/sh\\nexec {shlex.quote(py3)} -m pytest \"$@\"\\n' "
            f"> {d}/pytest 2>/dev/null && chmod +x {d}/pytest 2>/dev/null")
    if len(setup) == 1:  # python 与 pytest 都已存在，无需 shim
        return cmd
    setup.append(f'PATH="$PATH:{d}"')
    return "; ".join(setup) + "; " + cmd


def _in_pid_namespace() -> bool:
    """当前进程是否真在 PID 命名空间里（NSpid 多层 = 嵌套）。

    bwrap --unshare-pid 必然产生多层 NSpid；伪造 SANDBOXED_ENV 的人
    拿不到这个内核事实。/proc 读不到（平台差异）→ False（保守：
    不承认沙箱声明，宁可多包一层）。B4-r2c：B0a 实锤 env 可静默
    解除沙箱——声明必须可核验，不能凭进程环境自证。
    """
    try:
        for line in Path("/proc/self/status").read_text(
                encoding="utf-8").splitlines():
            if line.startswith("NSpid:"):
                return len(line.split()) > 2
    except OSError:
        return False
    return False


def _root_is_read_only() -> bool:
    try:
        for line in Path("/proc/self/mountinfo").read_text(
                encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) > 5 and fields[4] == "/":
                return "ro" in fields[5].split(",")
    except OSError:
        return False
    return False


def _quad_boundary_verified() -> bool:
    return (bool(os.environ.get(SANDBOXED_ENV)) and _in_pid_namespace()
            and _root_is_read_only())


_NETNS_OK: bool | None = None


def _netns_ok() -> bool:
    """Probe once: some nested/container kernels reject loopback setup
    for --unshare-net; adding the flag blindly would fail every verify."""
    global _NETNS_OK
    if _NETNS_OK is None:
        if not BWRAP:
            _NETNS_OK = False
        else:
            try:
                probe = subprocess.run(
                    [BWRAP, "--ro-bind", "/", "/", "--unshare-net",
                     "--die-with-parent", "--", "/bin/true"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10)
                _NETNS_OK = probe.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _NETNS_OK = False
    return _NETNS_OK


def secret_mask_args() -> list[str]:
    """bwrap 参数：把敏感文件分区遮出沙箱（目录 → 空 tmpfs，文件 → /dev/null）。

    `--ro-bind / /` 默认让沙箱内能读宿主上的 API 密钥与个人信息；
    bwrap 后挂覆盖先挂，所以这些参数必须排在 `--ro-bind / /` 之后。
    只遮实际存在的路径——挂不存在的挂载点 bwrap 会直接失败。
    """
    from .. import config
    out: list[str] = []
    masked: list[Path] = []
    home = Path.home()
    for d in (config.private_dir(), config.STACK / "secrets", home / ".ssh", home / ".aws", home / ".gnupg", home / ".config" / "gh"):
        try:
            if d.is_dir() and d.resolve() not in [m.resolve() for m in masked]:
                masked.append(d)
        except OSError:  # noqa: swallow（路径解析不了说明它不在，跳过该挂载）
            continue
    for d in masked:
        out += ["--tmpfs", str(d)]
    files = [config.CONFIG / "stack.env", config.STACK / ".env"]
    if not masked:
        files.append(config.private_dir() / "secrets.env")
    for f in files:
        try:
            rp = f.resolve()
            in_masked = any(rp == m.resolve() or m.resolve() in rp.parents for m in masked)
            if not in_masked and f.is_file():
                out += ["--ro-bind", "/dev/null", str(f)]
        except OSError:  # noqa: swallow（同：不存在/解析失败的路径不挂）
            continue
    return out


def wrap(cmd: str, wd: Path, writable_wd: bool = True, *,
         read_only_paths: tuple[Path, ...] = (),
         allow_network: bool = False) -> tuple[list[str], str]:
    """把一条 shell 命令包成 bwrap argv。

    返回 (argv, 说明)。说明用于日志：沙箱生效 / 未装 bwrap 已降级。
    wd 是否可写由 writable_wd 决定：
      - pipeline 的 worktree 要给测试写临时文件 → 可写
      - life 在仓库根跑验证 → 只读（避免模型借验证之名改仓库）

    **`~/life/pydeps` 是一个额外的可写点**（只在 writable_wd=True 时）：
    用户要求"自主 pip 安装"的权限。pip 装包不需要 root，所以它不是权限问题
    而是沙箱问题——`--ro-bind / /` 让 `~` 只读，pip 连 target 都建不出来。
    给它一个专用目录，好处是**完全可逆**（rm -rf 就退回去了），
    也不会污染系统 python。验证命令那条路径（writable_wd=False）只能读不能装，
    避免"用验证之名顺手改环境"。
    """
    cmd = _with_interp_shims(cmd)
    if not BWRAP:
        # 降级路径也必须能在**当前平台**执行：Windows 没有 /bin/sh，
        # 写死它会让所有验证/假设命令以 rc=127 失败，而日志还说"只是未隔离"。
        # cmd.exe 的开关是 `/c`（不是 `-c`）。
        if os.name == "nt":
            return ([os.environ.get("COMSPEC") or "cmd.exe", "/c", cmd],
                    "未安装 bwrap，命令**未隔离**（只做了词表拦截）")
        return (["/bin/sh", "-c", cmd],
                "未安装 bwrap，命令**未隔离**（只做了词表拦截）")

    if os.environ.get(SANDBOXED_ENV):
        if _in_pid_namespace():
            # 已经在沙箱内：再套一层必然失败（kernel 不允许嵌套 userns），
            # 而外层沙箱的边界同样管着这个子进程，所以直接执行是安全的。
            return (["/bin/sh", "-c", cmd],
                    "已在沙箱内（外层已隔离），不重复套娃")
        # env 声明但内核不证实（NSpid 单层）= 伪造声明：不承认，照常
        # 包一层 fail-closed（B4-r2c：沙箱豁免不能凭环境变量自证）。

    pydeps = Path.home() / "life" / "pydeps"
    try:
        pydeps.mkdir(parents=True, exist_ok=True)
    except OSError:  # noqa: swallow（建不出来就不挂，pip 自然装不了，不是致命错）
        pydeps = None

    argv = [
        BWRAP, "--clearenv",
        "--ro-bind", "/", "/",
        "--dev", "/dev", "--proc", "/proc",
        "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve",
        "--tmpfs", "/tmp",
        "--unshare-pid", "--new-session", "--die-with-parent",
        "--setenv", SANDBOXED_ENV, "1",
        "--chdir", str(wd),
    ]
    if not allow_network and _netns_ok():
        # 验证/假设命令默认无网络：验收只该检查产物，不该外联、
        # 下载或把工作区内容发出去。确需网络的调用方显式 opt-in。
        argv.append("--unshare-net")
    for key in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TZ"):
        if os.environ.get(key):
            argv += ["--setenv", key, os.environ[key]]
    if writable_wd:
        argv += ["--bind", str(wd), str(wd)]
        git_dir = Path(wd) / ".git"
        if git_dir.exists():
            # verify 是模型命令；.git 可写等于给宿主 git 埋 hook/config 逃逸。
            argv += ["--ro-bind", str(git_dir), str(git_dir)]
    else:
        argv += ["--ro-bind", str(wd), str(wd)]
    if pydeps is not None:
        # 先只读挂上（让验证命令也能 import 已装的包），
        # 实现者那条路径再覆盖成可写。bwrap 是"后挂的覆盖先挂的"。
        argv += ["--ro-bind-try", str(pydeps), str(pydeps)]
        if writable_wd:
            argv += ["--bind", str(pydeps), str(pydeps)]
        _pp = str(pydeps)
        _old = os.environ.get("PYTHONPATH") or ""
        argv += [
            "--setenv", "PYTHONPATH", (_pp + (":" + _old if _old else "")),
            # PIP_TARGET 让 `pip install x` 直接落到 pydeps，不用记 --target；
            # 关掉缓存和版本检查，否则会去写只读的 ~/.cache 而报错。
            "--setenv", "PIP_TARGET", _pp,
            "--setenv", "PIP_NO_CACHE_DIR", "1",
            "--setenv", "PIP_DISABLE_PIP_VERSION_CHECK", "1",
        ]
    for path in read_only_paths:
        argv += ["--ro-bind", str(path), str(path)]
    argv += secret_mask_args()
    argv += ["/bin/sh", "-c", cmd]
    return argv, "bwrap 已隔离"


class SandboxUnavailable(RuntimeError):
    """Required OS isolation is unavailable; callers must not run unsandboxed."""


_USERNS_OK: bool | None = None


def require_quad_sandbox() -> None:
    """Fail closed unless bwrap can create the namespaces Quad requires."""
    global _USERNS_OK
    if not BWRAP:
        raise SandboxUnavailable("Quad 隔离不可用：未安装 bwrap")
    if _quad_boundary_verified():
        return
    if _USERNS_OK is True:
        return
    try:
        probe = subprocess.run(
            [BWRAP, "--ro-bind", "/", "/", "--unshare-user", "--unshare-pid",
             "--cap-drop", "ALL", "--die-with-parent", "--", "/bin/true"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailable(
            f"Quad 隔离不可用：bwrap 命名空间预检失败（{type(exc).__name__}: {exc}）") from exc
    if probe.returncode != 0:
        raise SandboxUnavailable(
            "Quad 隔离不可用：内核拒绝 bwrap user/PID namespace："
            + (probe.stderr or "").strip()[:240])
    _USERNS_OK = True


def wrap_argv(argv: list[str], wd: Path, *, writable_wd: bool = True,
              read_only_paths: tuple[Path, ...] = (),
              writable_files: tuple[Path, ...] = (),
              tmpfs_paths: tuple[Path, ...] = (),
              strict: bool = False, writable_pydeps: bool = False,
              allow_network: bool = True,
              ) -> tuple[list[str], str]:
    """Wrap a process argv; strict mode adds userns/cap-drop and never degrades."""
    if not argv:
        raise ValueError("argv 不能为空")
    wd = Path(wd).expanduser().resolve()
    if not wd.is_dir():
        raise ValueError(f"沙箱工作目录不存在：{wd}")
    if strict:
        require_quad_sandbox()
    if strict and _quad_boundary_verified():
        return [str(x) for x in argv], "已在 Quad 沙箱内（外层已隔离），不重复套娃"
    if not strict and os.environ.get(SANDBOXED_ENV) and _in_pid_namespace():
        return [str(x) for x in argv], "已在沙箱内（外层已隔离），不重复套娃"
    if not BWRAP:
        return [str(x) for x in argv], "未安装 bwrap，命令未隔离"

    pydeps = Path.home() / "life" / "pydeps"
    if writable_pydeps:
        try:
            pydeps.mkdir(parents=True, exist_ok=True)
        except OSError:
            pydeps = None
    elif not pydeps.exists():
        pydeps = None

    out = [
        BWRAP,
        "--ro-bind", "/", "/",
        "--dev", "/dev", "--proc", "/proc",
        "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve",
        "--tmpfs", "/tmp",
        "--unshare-pid", "--new-session", "--die-with-parent",
        "--setenv", SANDBOXED_ENV, "1",
        "--chdir", str(wd),
    ]
    if strict:
        out += ["--unshare-user", "--unshare-ipc", "--unshare-uts",
                "--cap-drop", "ALL"]
    if not allow_network and _netns_ok():
        out.append("--unshare-net")
    for path in tmpfs_paths:
        raw = Path(path).expanduser()
        if not raw.is_dir():
            raise ValueError(f"沙箱临时目录不存在：{raw}")
        out += ["--tmpfs", str(raw)]
    out += ["--bind" if writable_wd else "--ro-bind", str(wd), str(wd)]
    for path in read_only_paths:
        raw = Path(path).expanduser()
        if not raw.exists():
            raise ValueError(f"沙箱只读路径不存在：{raw}")
        out += ["--ro-bind", str(raw.resolve()), str(raw)]
    if pydeps is not None:
        out += ["--ro-bind-try", str(pydeps), str(pydeps)]
        if writable_pydeps:
            out += ["--bind", str(pydeps), str(pydeps)]
    for path in writable_files:
        raw = Path(path).expanduser()
        if raw.is_symlink() or not raw.is_file():
            raise SandboxUnavailable(f"Quad 可写文件不是普通文件：{raw}")
        out += ["--bind", str(raw.resolve()), str(raw)]
    out += secret_mask_args()
    out += [str(x) for x in argv]
    return out, "bwrap 已隔离"


def wrap_quad(argv: list[str], wd: Path, *, profile: str) -> tuple[list[str], str]:
    """Keep the host read-only while persisting Hermes state and isolating runtime files."""
    profile_path = Path(str(profile))
    if profile_path.is_absolute() or len(profile_path.parts) != 1 or profile in {".", ".."}:
        raise SandboxUnavailable(f"Quad 隔离不可用：非法 profile 名：{profile!r}")
    home = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
    pdir = home / ".hermes" / "profiles" / str(profile)
    if pdir.is_symlink():
        raise SandboxUnavailable(f"Quad 隔离不可用：Hermes profile 目录为符号链接：{pdir}")
    db = pdir / "state.db"
    if not db.is_file() or db.is_symlink():
        raise SandboxUnavailable(f"Quad 隔离不可用：Hermes 状态库不存在或为符号链接：{db}")
    state_files = tuple(p for p in (db, Path(str(db) + "-wal"),
                                    Path(str(db) + "-shm"), Path(str(db) + "-journal"))
                        if p.exists())
    install_locks = tuple((home / ".hermes" / "installs").glob("*/.install.lock"))
    prepare_locks = tuple((home / ".hermes" / "installs").glob(
        "*/pm-runtime/.prepare.lock"))
    lock_names = {
        ".env.lock", ".mcp-discovery.lock", "auth.lock", "processes.json",
        "shell-hooks-allowlist.json.lock", "state.db.auto-maintenance.lock",
        "state.db.fts_rebuild.lock", "state.db.quarantine.lock",
    }
    runtime_names = {
        "logs", "cache", "runtime", "sessions", "terminal-sessions", "audio_cache",
        "image_cache", "cron", "source-checks", "plugin-update-checks", "memories",
        ".hermes_history",
    }
    state_names = {p.name for p in state_files}
    profile_locks = tuple(p for p in pdir.iterdir()
                          if p.name in lock_names and p.is_file())
    profile_ro = tuple(p for p in pdir.iterdir()
                       if p.name not in runtime_names | lock_names | state_names)
    writable = tuple(p for p in (*state_files, *install_locks, *prepare_locks,
                                 *profile_locks) if p.is_file())
    leases = tuple((home / ".hermes" / "installs").glob(
        "*/environments/*/.leases")) + tuple(
        (home / ".hermes" / "installs").glob("*/pm-runtime/generations/*/.leases"))
    ro: tuple[Path, ...] = profile_ro
    git = Path(wd) / ".git"
    if git.exists():
        ro = (git, *ro)
    return wrap_argv(argv, wd, read_only_paths=ro, writable_files=writable,
                     tmpfs_paths=(pdir, *leases), strict=True,
                     writable_pydeps=False)
