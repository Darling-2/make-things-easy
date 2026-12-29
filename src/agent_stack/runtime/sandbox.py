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

2. **bwrap（默认拒绝 / 最小可见）**：所有路径（verify 的 `wrap()`、
   `wrap_argv()` 的 strict 与非 strict）都不再 `--ro-bind / /` 全盘
   只读——那等于宿主文件系统全部可读、只靠 secret mask 打补丁。改为
   tmpfs 根 + 只读绑定系统必需路径（/usr、/lib、/lib64、/bin、/sbin
   与 /etc 必需子集）+ 当前 Python 前缀 + 工作目录 + pydeps + 调用方
   显式给的 read_only_paths。没被点名的宿主路径在沙箱里**不存在**，
   不是"存在但遮住"。这一层同时挡提权动作本身（no_new_privs）。

   strict Quad 路径（`wrap_argv(strict=True)` / `wrap_quad()`）在此
   之上加 userns/ipc/uts 隔离与 cap-drop，并自动挂**工具链闭包**：
   agent CLI 二进制所在目录（及符号链接目标、venv 根、shebang
   解释器目录）+ `AGENT_STACK_SANDBOX_RO_PATHS` 显式点名的只读
   路径 + profile 分区（tmpfs/只读/可写文件逐个点名）。闭包解析
   不了或点名路径不存在时**明确降级**：note 明示 + obslog
   `sandbox.strict.degraded` 事件 + 计数，仍保持最小可见，
   **绝不静默回退全盘只读**。strict 保留宿主 HOME 环境变量（profile
   路径靠它解析），但 HOME 下只有被点名的子树存在。

   overlay 会话（`wrap_overlay_session`，life/manager/topic 的 agent
   会话）同一地基：tmpfs 根 + 系统必需 + Python 前缀 + 工具链闭包，
   再叠调用方显式点名的 overlay 树（如 `~/.hermes`、仓库——写入进
   临时层、退出即丢）、只读路径与可写路径；显式树内的密钥分区与
   其它 profile 由 `hide_paths` 在树内遮掉。bwrap 不支持 overlay
   （<0.10）时 overlay 树降级为只读绑定；闭包解析不了、点名路径
   缺失/为根、沙箱被关或没装 bwrap 时一律明确降级（note 明示 +
   obslog `sandbox.overlay.degraded` 事件 + 计数），**绝不静默回退
   `--ro-bind / /` 全盘只读**——全盘 + secret mask 的旧形状已删除。

网络：`allow_network=False` 时优先 `--unshare-net`；netns 不可用时
**不静默开网**——返回 note 明示"警告：网络未隔离"，且
`AGENT_STACK_REQUIRE_NETNS=1` 时直接拒绝（raise SandboxUnavailable）。
`allow_network=True` 时与宿主共用 netns，bwrap 本身做不了 IP 过滤：
回环（dashboard/gateway）与私网默认可达。egress 收口只有 env 层
代理闸：运维设 `AGENT_STACK_EGRESS_PROXY` 后沙箱强制
http(s)_proxy/all_proxy 指向它且 `NO_PROXY` 清空（回环也走代理，
由代理拒私网）；`AGENT_STACK_REQUIRE_EGRESS_GUARD=1` 时没设代理
直接拒绝联网会话。**诚实边界**：env 代理只约束守规矩的工具，
直连 socket 不受约束——真 IP 过滤需要 pasta/slirp 类用户态网络
或宿主防火墙，本机两者皆无，不假装封了。

没装 bwrap 时降级为"只做词表拦截"，并在返回值里明确标注——不静默降级。

env 同样是边界：所有 wrap_* 拼 bwrap argv 时一律 `--clearenv`，
只带安全白名单（PATH 清洗后/LANG/TZ/TERM/SHELL 等）+ 调用方经
`env=` 显式声明的变量（如模型出口密钥）。宿主 env 里的其它密钥
（DASH_TOKEN、云厂商 key……）不进沙箱——文件系统最小可见不能被
env 通道绕过。降级裸跑（enabled=False/无 bwrap）返回 inner argv，
env 由调用方 Popen 决定，note 明示未隔离。
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from agent_stack.runtime import paths as PATHS
from agent_stack.runtime.paths import home as _home

from .sandbox_env import (
    SANDBOXED_ENV,
    _SAFE_ENV_KEYS,
    _ENV_KEY_OK,
    _clean_path,
    _env_args,
    safe_env_dict,
    PYDEPS_ENV,
    _PYDEPS_BOOTSTRAP,
)

BWRAP = shutil.which("bwrap")

#: =1 时 netns 不可用且 allow_network=False 直接拒绝执行（fail-closed），
#: 而不是带警告降级。给"宁可不跑也不能联网"的部署用。
REQUIRE_NETNS_ENV = "AGENT_STACK_REQUIRE_NETNS"

#: egress 代理闸：联网会话强制走的代理（http/https/socks5 URL）。
#: 代理本身负责拒绝回环/私网目标；沙箱只负责把 env 钉死且清空
#: NO_PROXY，不让会话声明绕过。直连 socket 不受 env 约束（见模块头）。
EGRESS_PROXY_ENV = "AGENT_STACK_EGRESS_PROXY"
#: =1 时联网会话没设 EGRESS_PROXY 直接拒绝（fail-closed）。
REQUIRE_EGRESS_GUARD_ENV = "AGENT_STACK_REQUIRE_EGRESS_GUARD"
_EGRESS_PROXY_OK = re.compile(r"^(?:https?|socks5h?)://[^\s/]+(?::\d+)?/?$")

#: 最小可见沙箱里的 HOME：tmpfs /tmp 下的空目录，宿主 HOME 不可见。
SANDBOX_HOME = "/tmp/home"

#: strict 路径额外只读挂载的显式点名清单（os.pathsep 分隔）。
#: agent 工具链若不在二进制目录/Python 前缀/系统路径里（如 nvm 的
#: Node、~/.local/share 里的运行时），部署方在这里点名——点名才可见，
#: 不存在或写了根目录则明确降级（见 wrap_argv），不静默放宽。
TOOLCHAIN_RO_ENV = "AGENT_STACK_SANDBOX_RO_PATHS"

#: 最小可见时只读绑定的系统必需路径（存在才挂，--ro-bind-try）。
#: /usr 承载 python/git/sh 本体与库；/lib*/bin/sbin 是 usrmerge 前的
#: 布局与动态链接器入口；/etc 只给必需子集——ssl/ca-certificates
#: （TLS 校验）、resolv.conf/hosts/nsswitch.conf（名字解析）、
#: passwd/group（uid/gid 名字）、localtime（时区）、alternatives
#: （/usr/bin/awk 等符号链接的目标）。/etc 其余部分（sudoers、ssh
#: 配置等）与 /home、/opt、/root、/var 一律不进沙箱。
_SYSTEM_RO_PATHS = (
    "/usr", "/lib", "/lib64", "/bin", "/sbin",
    "/etc/ssl", "/etc/ca-certificates", "/etc/resolv.conf",
    "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group",
    "/etc/localtime", "/etc/alternatives",
)


class SandboxUnavailable(RuntimeError):
    """Required OS isolation is unavailable; callers must not run unsandboxed."""


def _pydeps_root() -> Path:
    return PATHS.life_dir() / "pydeps"


def _pydeps_identity(wd: Path, pydeps_key: str = "") -> tuple[str, str]:
    """(类别, 隔离键)：显式 topic 优先，其次 wd 里的 topics/<name>。

    键只进哈希/清洗后的目录名，调用方给什么都不能路径穿越到别的
    topic 的目录。没有 topic 身份时按 canonical wd 哈希隔离——
    不同 workspace 互不可见，同一 workspace 的 verify/实现者共享。
    """
    key = str(pydeps_key or "").strip()
    if key:
        return "by-topic", f"topic:{key}"
    resolved = Path(wd).expanduser().resolve()
    parts = resolved.parts
    for i, part in enumerate(parts[:-1]):
        if part == "topics" and parts[i + 1]:
            return "by-topic", f"topic:{parts[i + 1]}"
    return "by-workspace", f"wd:{resolved}"


def pydeps_dir(wd: Path, pydeps_key: str = "") -> Path:
    """本 topic/workspace 专属的 pydeps 目录（不创建）。

    旧共享 ``~/life/pydeps`` 本身不再挂入沙箱：任一 topic 在里面
    放一个 ``json.py``，之后所有 topic 的 verify/agent 都会先
    import 到投毒版。旧包不迁移、不只读兼容挂载——兼容挂载等于
    继续跨 topic 读投毒面；需要时在隔离目录里重装（pip 习惯不变，
    PIP_TARGET 自动指向隔离目录）。
    """
    category, identity = _pydeps_identity(Path(wd), pydeps_key)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", identity.split(":", 1)[-1])
    slug = slug.strip(".-")[:40] or "workspace"
    return _pydeps_root() / category / f"{slug}-{digest}"


def _pydeps_bootstrap_dir() -> Path | None:
    """只读 bootstrap 目录（sitecustomize.py），控制面生成并校验内容。

    内容被改过就重写；建不出来返回 None，调用方不挂 pydeps 也不
    把它塞回 PYTHONPATH 前段（宁可包不可见，不可遮蔽 stdlib）。
    """
    root = _pydeps_root() / ".bootstrap"
    target = root / "sitecustomize.py"
    try:
        root.mkdir(parents=True, exist_ok=True)
        try:
            current = target.read_text(encoding="utf-8")
        except OSError:
            current = ""
        if current != _PYDEPS_BOOTSTRAP:
            tmp = root / f".sitecustomize.{os.getpid()}.tmp"
            tmp.write_text(_PYDEPS_BOOTSTRAP, encoding="utf-8")
            os.replace(tmp, target)
    except OSError:  # noqa: swallow（bootstrap 建不出来就不挂 pydeps）
        return None
    return root


def _prepare_pydeps(wd: Path, pydeps_key: str = "", *,
                    create: bool) -> tuple[Path, Path] | None:
    """(隔离 pydeps, bootstrap)；create=False 且目录不存在时返回 None。"""
    bootstrap = _pydeps_bootstrap_dir()
    if bootstrap is None:
        return None
    pydeps = pydeps_dir(Path(wd), pydeps_key)
    if create:
        try:
            pydeps.mkdir(parents=True, exist_ok=True)
        except OSError:  # noqa: swallow（建不出来就不挂，pip 自然装不了）
            return None
    elif not pydeps.is_dir():
        return None
    return pydeps, bootstrap


def _pydeps_env_args(pydeps: Path, bootstrap: Path, wd: Path,
                     existing_pythonpath: str = "",
                     visible_roots: tuple[Path, ...] = (),
                     writable: bool = False) -> list[str]:
    """pydeps env：bootstrap > wd > 可见 PYTHONPATH；pydeps 本身不进
    PYTHONPATH（bootstrap 把它插到 stdlib 之后）。"""
    roots = [str(wd), str(bootstrap), *_SYSTEM_RO_PATHS,
             *(str(p) for p in visible_roots)]
    keep: list[str] = []
    for entry in (existing_pythonpath or "").split(os.pathsep):
        if not entry or entry in (str(pydeps), str(bootstrap), str(wd)):
            continue
        if entry.startswith("/") and not any(
                entry == r or entry.startswith(r.rstrip("/") + "/")
                for r in roots):
            continue
        if entry not in keep:
            keep.append(entry)
    pythonpath = os.pathsep.join([str(bootstrap), str(wd), *keep])
    out = ["--setenv", "PYTHONPATH", pythonpath,
           "--setenv", PYDEPS_ENV, str(pydeps),
           "--setenv", "PIP_NO_CACHE_DIR", "1",
           "--setenv", "PIP_DISABLE_PIP_VERSION_CHECK", "1"]
    if writable:
        out += ["--setenv", "PIP_TARGET", str(pydeps)]
    return out

def _home_roots() -> tuple[Path, ...]:
    """宿主 HOME 的几种口径（env HOME / Path.home / AGENT_STACK_HOME）。"""
    roots: list[Path] = []
    for raw in (os.environ.get("HOME"), os.environ.get("AGENT_STACK_HOME")):
        if raw:
            p = Path(raw).expanduser()
            try:
                p = p.resolve()
            except OSError:  # noqa: swallow（解析失败按字面比对）
                pass
            if p not in roots:
                roots.append(p)
    try:
        p = Path.home().resolve()
    except (OSError, RuntimeError):  # noqa: swallow（无 HOME 时只用 env 口径）
        p = None
    if p is not None and p not in roots:
        roots.append(p)
    return tuple(roots)


#: 命名挂载永不接受的系统根（精确命中；其子路径如 /etc/ssl 仍可点名）。
_SYSTEM_SENSITIVE_ROOTS = ("/", "/etc", "/root", "/home", "/proc",
                           "/sys", "/dev")
#: 路径任一段命中即敏感分区（.ssh 本身及其内部都拒绝）。
_SENSITIVE_COMPONENTS = {".ssh", ".gnupg", ".aws", ".kube"}


def _path_reject_reason(resolved: Path, *, secret_files: bool = False,
                        ) -> str | None:
    """resolve 后的命名路径是否拆最小可见；None=可挂。

    拒绝：宿主根/系统敏感根、宿主 HOME 本身（HOME 下子树如
    ~/.hermes、profile、仓库仍可点名）、密钥分区本身及其内部
    （config/private、.ssh/.gnupg/.aws/.kube、config.private_dir）。
    `secret_files=True`（overlay 直接点名）额外拒绝 .env 类文件本身；
    wrap_quad 的 profile 只读文件含 .env 是既有设计，不在此拦。
    仓库树内含 config/private 不拒绝——那是 overlay+hide 的职责，
    拒绝祖先会把合法仓库挂载一并打死。
    """
    s = str(resolved)
    if s in _SYSTEM_SENSITIVE_ROOTS:
        return "根目录被拒绝" if s == "/" else f"系统敏感根被拒绝（{s}）"
    if resolved.parent == resolved:
        # Windows 盘符根（C:\\ / D:\\）没有父级，与 POSIX "/" 同罪：
        # 只比对字面 "/" 会让 Windows 上 cwd=根目录绕过拒绝。
        return f"根目录被拒绝（{s}）"
    if resolved in _home_roots():
        return "宿主 HOME 本身被拒绝"
    parts = resolved.parts
    if any(part in _SENSITIVE_COMPONENTS for part in parts):
        return "密钥分区被拒绝"
    if any(parts[i:i + 2] == ("config", "private")
           for i in range(len(parts) - 1)):
        return "密钥分区被拒绝（config/private）"
    try:
        from .. import config as _config
        private = _config.private_dir().expanduser().resolve()
    except Exception:  # noqa: swallow（配置读不到时上面模式仍拦 config/private）
        private = None
    if private is not None and (resolved == private
                                or private in resolved.parents):
        return "密钥分区被拒绝（private_dir）"
    if secret_files and resolved.name in (".env", "stack.env",
                                          "secrets.env"):
        return "密钥文件被拒绝"
    return None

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


#: 硬黑名单（不可绕过）：无论工具审批 `AGENT_STACK_TOOL_APPROVAL` 开/关、
#: 策略配置如何（含 allow 规则）、yolo/无人值守，都拒绝的极端破坏命令。
#: **off 只关审批，不关硬黑名单**。只收纯危险模式，不含业务命令（防误伤）：
#: 不可逆清盘、fork bomb、格式化/写块设备、改分区表、系统关机重启。
HARD_DENY_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"(?is):\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
     "fork bomb"),
    (re.compile(r"(?i)\brm\s+[^\n;&|]*--no-preserve-root"),
     "不可逆递归删除根（--no-preserve-root）"),
    (re.compile(
        r"(?i)\brm\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*\s+"
        r"(?:-[a-zA-Z]+\s+)*(?:/|/\*|~|\$HOME)(?:\s|$|[;&|])"),
     "递归删除根目录/家目录"),
    (re.compile(r"(?i)(?:^|[;&|]\s*)(?:sudo\s+)?mkfs(?:\.[a-z0-9]+)?\b"),
     "格式化文件系统（mkfs）"),
    (re.compile(
        r"(?i)(?:^|[;&|]\s*)(?:sudo\s+)?dd\b[^\n;&|]*"
        r"\bof=/dev/(?:sd|hd|vd|nvme|mmcblk|disk|rdisk)"),
     "dd 写块设备"),
    (re.compile(
        r"(?i)(?:^|[;&|]\s*)>\s*/dev/(?:sd|hd|vd|nvme|mmcblk|disk|rdisk)"),
     "覆写块设备"),
    (re.compile(r"(?i)\b(?:wipefs|shred)\b[^\n;&|]*/dev/"),
     "擦除块设备"),
    (re.compile(r"(?i)\b(?:fdisk|sfdisk|parted)\b[^\n;&|]*/dev/"),
     "改分区表"),
    (re.compile(
        r"(?i)(?:^|[;&|]\s*)(?:sudo\s+)?(?:shutdown|reboot|poweroff|halt)\b"
        r"(?:\s|$)"),
     "系统关机/重启"),
    (re.compile(
        r"(?i)\bchmod\s+(?:-[a-zA-Z]*R[a-zA-Z]*\s+)?0?777\s+/(?:\s|$|[;&|])"),
     "把根目录权限改成 777"),
)
_HARD_DENY_ARG_KEYS = ("command", "cmd", "script", "shell")


def hard_deny_reason(tool: str, arguments=None) -> str:
    """硬命令黑名单：返回拒绝原因（空串 = 放行）。

    只看命令类参数（command/cmd/script/shell），**不依赖审批开关或策略
    配置**——`approval=off` / 配置 allow 规则时命中照样拒绝。
    """
    args = arguments if isinstance(arguments, dict) else {}
    texts = []
    for key in _HARD_DENY_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    for text in texts:
        for pat, why in HARD_DENY_PATTERNS:
            if pat.search(text):
                return why
    return ""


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
                    [BWRAP, *_minimal_system_args(), "--unshare-net",
                     "--die-with-parent", "--", "/bin/true"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10)
                _NETNS_OK = probe.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _NETNS_OK = False
    return _NETNS_OK


def _network_args(allow_network: bool, *, nested: bool = False,
                  ) -> tuple[list[str], str]:
    """(bwrap 网络参数, 降级警告)。allow_network=False 却隔离不了网络时
    绝不静默：警告进返回 note；REQUIRE_NETNS_ENV=1 时直接拒绝。

    nested=True 表示已在外层沙箱内：外层是否 unshare-net 无法从内层
    核验（外层 agent 沙箱默认允许联网），同样按"未核验"明示/拒绝。
    """
    if allow_network:
        return [], ""
    if not nested and _netns_ok():
        return ["--unshare-net"], ""
    warn = ("警告：无法核验外层沙箱的网络隔离，网络可能未隔离"
            "（allow_network=False 未能生效）" if nested else
            "警告：netns 不可用，网络未隔离"
            "（allow_network=False 未能生效）")
    if os.environ.get(REQUIRE_NETNS_ENV) == "1":
        raise SandboxUnavailable(
            f"沙箱网络隔离不可用：{warn}；{REQUIRE_NETNS_ENV}=1 拒绝执行")
    return [], warn


def _egress_env_args(allow_network: bool) -> tuple[list[str], str]:
    """联网会话的 egress 代理闸 env 参数 + 警告。

    设了 EGRESS_PROXY：强制大小写 http_proxy/https_proxy/all_proxy
    指向它（后写 setenv 覆盖 env 声明里的代理变量），NO_PROXY/no_proxy
    清空——回环/私网也走代理，由代理拒绝，不留直连豁免名单。
    没设：REQUIRE_EGRESS_GUARD=1 时拒绝；否则警告进 note 明示
    回环/私网可达，不静默。代理 URL 形状非法直接报错（配置错误
    fail-closed，不拼半条闸）。allow_network=False 时 netns 已断网，
    不需要闸。
    """
    if not allow_network:
        return [], ""
    proxy = (os.environ.get(EGRESS_PROXY_ENV) or "").strip()
    if not proxy:
        if os.environ.get(REQUIRE_EGRESS_GUARD_ENV) == "1":
            raise SandboxUnavailable(
                f"egress 代理闸未配置：联网会话要求 {EGRESS_PROXY_ENV}"
                f"（{REQUIRE_EGRESS_GUARD_ENV}=1 拒绝执行）")
        return [], (f"egress 未设代理闸：回环/私网可达"
                    f"（设 {EGRESS_PROXY_ENV} 收口）")
    if not _EGRESS_PROXY_OK.match(proxy):
        raise SandboxUnavailable(
            f"{EGRESS_PROXY_ENV} 形状非法（须 http/https/socks5 URL）："
            f"{proxy!r}")
    out: list[str] = []
    for key in ("http_proxy", "https_proxy", "all_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        out += ["--setenv", key, proxy]
    out += ["--setenv", "NO_PROXY", "", "--setenv", "no_proxy", ""]
    return out, ""


def _note(base: str, warn: str) -> str:
    """降级警告拼进 note，但保留 base 前缀（调用方按前缀判隔离状态）。"""
    return f"{base}（{warn}）" if warn else base


def _join_warn(*warns: str) -> str:
    return "；".join(w for w in warns if w)


def _minimal_system_args() -> list[str]:
    """最小可见的系统层挂载：tmpfs 根 + 必需系统路径只读 + dev/proc +
    tmpfs /tmp（含 HOME）。工作目录/pydeps/read_only 由调用方随后叠加，
    最后 `--remount-ro /` 收口根目录（必须排在所有挂载之后，否则
    bwrap 建挂载点父目录时会撞只读根）。"""
    out = ["--tmpfs", "/"]
    for path in _SYSTEM_RO_PATHS:
        out += ["--ro-bind-try", path, path]
    # 当前 Python 解释器前缀（CI 在 /opt/hostedtoolcache、venv 在任意处）：
    # verify 命令常以 sys.executable 调用，不挂则 127。只读挂前缀本身，
    # 不放开 /opt 全盘。
    import sys as _sys
    _prefix_path = Path(_sys.prefix).resolve()
    _prefix = str(_prefix_path)
    # 前缀恰为宿主 HOME/根（venv 建在 HOME 本身）时不挂——那等于
    # 把整个 HOME 只读放进最小可见；解释器起不来是显式失败，好过泄漏。
    if _prefix not in _SYSTEM_RO_PATHS and not any(
            _prefix.startswith(sp + "/") for sp in _SYSTEM_RO_PATHS) \
            and _path_reject_reason(_prefix_path) is None:
        out += ["--ro-bind-try", _prefix, _prefix]
    out += [
        "--dev", "/dev", "--proc", "/proc",
        # resolv.conf 在 systemd-resolved 机器上是指向这里的符号链接；
        # 只给解析器状态目录，不给整个 /run。
        "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve",
        "--tmpfs", "/tmp",
        "--dir", SANDBOX_HOME,
    ]
    return out


def _reject_root_path(path: Path, what: str) -> Path:
    """命名路径硬边界：resolve 后拒绝根/HOME 本身/密钥分区。

    symlink 指向 `/`、HOME 或密钥分区与直接点名同罪——字面检查
    挡不住 symlink，判定必须在 canonicalize 之后。返回 resolved，
    调用方挂载 src 用它、dst 保持原路径。
    """
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:  # noqa: swallow（解析失败按字面判断，下面仍能拦住 "/"）
        resolved = Path(path).expanduser()
    reason = _path_reject_reason(resolved)
    if reason is not None:
        raise SandboxUnavailable(
            f"沙箱最小可见拒绝挂入{reason}（{what}={path}）")
    return resolved


def emit_degraded(event: str, reasons: list[str], *, fallback: str) -> None:
    """沙箱降级留痕：结构化事件 + 计数（WARNING 级默认可见）。

    所有降级路径共用：strict 闭包、overlay 会话、ApiAgent shell。
    降级可以发生，但不能静默——事件名稳定，原因进 fields。
    """
    from ..ports import obslog
    obslog.log_event(obslog.get_logger(__name__), event,
                     level=obslog.WARNING, reasons=list(reasons),
                     fallback=fallback)
    obslog.counter(event.replace(".", "_"))


def secret_partition_paths(stack: Path) -> tuple[Path, ...]:
    """显式挂载树（仓库 overlay/只读）内必须遮掉的密钥分区。

    最小可见下没点名的宿主路径根本不存在，不需要全盘 mask；但仓库
    本身被显式挂入时，树内的 `config/private/`、`secrets/`、`.env`、
    `config/stack.env` 会跟着进来——调用方把这里返回的路径传给
    `wrap_overlay_session(hide_paths=...)` 在树内遮掉。不存在的路径
    也照样返回：hide 只对被挂载覆盖且存在的路径生效，其余跳过。
    """
    from .. import config
    stack = Path(stack).expanduser()
    out: list[Path] = []
    # private_dir() 可能被 env 挪到别处；默认位置 stack/config/private
    # 里若还留着旧密钥同样要遮，两处都列。
    for p in (config.private_dir(), stack / "config" / "private",
              stack / "secrets", stack / ".env",
              stack / "config" / "stack.env"):
        if p not in out:
            out.append(p)
    return tuple(out)


_OVERLAY_OK: bool | None = None


def _overlay_ok() -> bool:
    """本机 bwrap 是否支持 `--overlay-src/--tmp-overlay`（0.10+）。

    探一次 `--help` 并缓存。旧 bwrap 上 overlay 参数会让整个会话
    以 "Unknown option" 起不来；`wrap_overlay_session` 据此把
    overlay 树降级为只读绑定并明确留痕，而不是拼一条必死的 argv。
    """
    global _OVERLAY_OK
    if _OVERLAY_OK is None:
        if not BWRAP:
            _OVERLAY_OK = False
        else:
            try:
                probe = subprocess.run(
                    [BWRAP, "--help"], capture_output=True, text=True,
                    timeout=10)
                _OVERLAY_OK = "--overlay-src" in (probe.stdout or "")
            except (OSError, subprocess.SubprocessError):
                _OVERLAY_OK = False
    return _OVERLAY_OK


def wrap_shell_bwrap(cmd: str, wd: Path, writable_wd: bool = True, *,
                     read_only_paths: tuple[Path, ...] = (),
                     allow_network: bool = False,
                     pydeps_key: str = "",
                     env: dict[str, str] | None = None
                     ) -> tuple[list[str], str]:
    """bwrap 后端的 shell 包装（Linux 现役实现）。

    平台分发见公共 :func:`wrap`；本函数与平台解耦，纯 argv 构造测试可在
    任意平台 mock ``BWRAP`` 后直接调用。

    返回 (argv, 说明)。说明用于日志：沙箱生效 / 未装 bwrap 已降级。
    wd 是否可写由 writable_wd 决定：
      - pipeline 的 worktree 要给测试写临时文件 → 可写
      - life 在仓库根跑验证 → 只读（避免模型借验证之名改仓库）

    **隔离 pydeps 是一个额外的可写点**（只在 writable_wd=True 时）：
    用户要求"自主 pip 安装"的权限。目录按 topic（`pydeps_key` 或
    wd 里的 ``topics/<name>``）/workspace 派生，旧共享
    ``~/life/pydeps`` 不再挂入——跨 topic 投毒面直接切断，旧包需
    在隔离目录重装。pydeps 不进 PYTHONPATH 前段：只读 bootstrap
    的 sitecustomize 把它插到 stdlib 之后，投毒 ``json.py`` 遮蔽
    不了 stdlib。验证路径（writable_wd=False）只能读不能装。

    最小可见的代价（显式取舍）：宿主工具链里不在 /usr 等系统路径、
    也不在 wd/pydeps/read_only_paths 里的东西（~/.local/bin、/opt、
    nvm/venv 指向宿主解释器的符号链接等）在沙箱里不存在。调用方需要
    时用 read_only_paths 点名挂入，而不是恢复全盘可见。
    """
    cmd = _with_interp_shims(cmd)
    if not BWRAP:
        # 无 bwrap 时 netns 同样不可用：警告/拒绝走同一条 _network_args，
        # 不因为"连沙箱都没有"就把网络降级藏起来。
        _net_args, net_warn = _network_args(allow_network)
        # 降级路径也必须能在**当前平台**执行：Windows 没有 /bin/sh，
        # 写死它会让所有验证/假设命令以 rc=127 失败，而日志还说"只是未隔离"。
        # cmd.exe 的开关是 `/c`（不是 `-c`）。
        note = _note("未安装 bwrap，命令**未隔离**（只做了词表拦截）", net_warn)
        if os.name == "nt":
            return ([os.environ.get("COMSPEC") or "cmd.exe", "/c", cmd], note)
        return (["/bin/sh", "-c", cmd], note)

    if os.environ.get(SANDBOXED_ENV):
        if _in_pid_namespace():
            # 已经在沙箱内：再套一层必然失败（kernel 不允许嵌套 userns），
            # 而外层沙箱的边界同样管着这个子进程，所以直接执行是安全的。
            # 但外层是否隔离了网络无法核验——allow_network=False 时明示。
            _net_args, net_warn = _network_args(allow_network, nested=True)
            return (["/bin/sh", "-c", cmd],
                    _note("已在沙箱内（外层已隔离），不重复套娃", net_warn))
        # env 声明但内核不证实（NSpid 单层）= 伪造声明：不承认，照常
        # 包一层 fail-closed（B4-r2c：沙箱豁免不能凭环境变量自证）。

    _reject_root_path(Path(wd), "wd")
    read_only_resolved = [
        (Path(path).expanduser(), _reject_root_path(Path(path),
                                                    "read_only_paths"))
        for path in read_only_paths]
    # 验证/假设命令默认无网络：验收只该检查产物，不该外联、
    # 下载或把工作区内容发出去。确需网络的调用方显式 opt-in。
    net_args, net_warn = _network_args(allow_network)
    egress_args, egress_warn = _egress_env_args(allow_network)

    # 隔离 pydeps（按 topic/workspace 分目录，见 _prepare_pydeps）：
    # 旧共享 ~/life/pydeps 不再挂入，跨 topic 投毒面切断。整合线
    # 「共享缓存免重装」的便利让位于安全隔离（fail-closed 优先）。
    prepared = _prepare_pydeps(Path(wd), pydeps_key, create=True)

    # env 契约：--clearenv + 安全白名单（PATH 已清洗）；宿主 HOME
    # 不可见，HOME 指向 tmpfs 里的空目录，工具写 ~/.cache 落 tmpfs。
    argv = [BWRAP, *_env_args(env, home=SANDBOX_HOME), *egress_args,
            *_minimal_system_args(),
            "--unshare-pid", "--new-session", "--die-with-parent",
            "--chdir", str(wd), *net_args]
    if writable_wd:
        argv += ["--bind", str(wd), str(wd)]
        git_dir = Path(wd) / ".git"
        if git_dir.exists():
            # verify 是模型命令；.git 可写等于给宿主 git 埋 hook/config 逃逸。
            argv += ["--ro-bind", str(git_dir), str(git_dir)]
    else:
        argv += ["--ro-bind", str(wd), str(wd)]
    if prepared is not None:
        pydeps, bootstrap = prepared
        # bootstrap 只读；隔离 pydeps 先只读、实现者路径再覆盖可写。
        argv += ["--ro-bind", str(bootstrap), str(bootstrap),
                 "--ro-bind-try", str(pydeps), str(pydeps)]
        if writable_wd:
            argv += ["--bind", str(pydeps), str(pydeps)]
        argv += _pydeps_env_args(
            pydeps, bootstrap, Path(wd),
            os.environ.get("PYTHONPATH") or "",
            visible_roots=tuple(Path(p) for p in read_only_paths),
            writable=writable_wd)
    for dst, src in read_only_resolved:
        argv += ["--ro-bind", str(src), str(dst)]
    # 最小可见下密钥路径根本不存在，无需 mask 打补丁。
    # 根 tmpfs 最后收成只读：进程不能在 / 下新建目录，子挂载
    # （wd、/tmp）不受影响。
    argv += ["--remount-ro", "/", "/bin/sh", "-c", cmd]
    return argv, _note("bwrap 已隔离", _join_warn(net_warn, egress_warn))


_USERNS_OK: bool | None = None


def require_quad_sandbox_bwrap() -> None:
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
            [BWRAP, *_minimal_system_args(), "--unshare-user",
             "--unshare-pid", "--cap-drop", "ALL",
             "--die-with-parent", "--", "/bin/true"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailable(
            f"Quad 隔离不可用：bwrap 命名空间预检失败（{type(exc).__name__}: {exc}）") from exc
    if probe.returncode != 0:
        raise SandboxUnavailable(
            "Quad 隔离不可用：内核拒绝 bwrap user/PID namespace："
            + (probe.stderr or "").strip()[:240])
    _USERNS_OK = True


def _covered_by_system_ro(path: str) -> bool:
    return any(path == sp or path.startswith(sp + "/")
               for sp in _SYSTEM_RO_PATHS)


def _closure_dirs(exe: Path) -> list[tuple[Path, Path]]:
    """一个可执行文件的工具链闭包目录（只读挂载候选，(dst, src) 对）。

    - 二进制所在目录（按调用路径与符号链接目标各一份：`~/.local/bin/
      hermes` → 真身在别处时两边都要在，链接才解析得了）；
    - venv 根：目标在 `<venv>/bin/` 且 `<venv>/pyvenv.cfg` 存在时挂
      整个 venv（只挂 bin 会让解释器找不到 lib）；
    - Node 布局：`<prefix>/bin/node` 旁有 `<prefix>/lib/node_modules`
      时补挂 lib；
    - shebang 解释器目录：脚本首行 `#!/path/to/interp`（`/usr/bin/env`
      形式靠 PATH 里的系统路径，不额外挂）。
    系统必需路径已覆盖的目录不重复挂；根目录、宿主 HOME 本身、
    密钥分区永不挂（agent 直接放在 ~/ 下时只挂其真身所在子目录，
    不把整个 HOME 只读放进来）。src 为 resolve 后路径，dst 保持
    调用路径形状，符号链接在沙箱内仍解析得通。
    """
    out: list[tuple[Path, Path]] = []

    def _add(p: Path) -> None:
        try:
            src = p.expanduser().resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定）
            src = p
        if _covered_by_system_ro(str(src)) \
                or _path_reject_reason(src) is not None:
            return
        pair = (p, src)
        if pair not in out and all(dst != p for dst, _ in out):
            out.append(pair)

    candidates = [exe]
    try:
        resolved = exe.resolve()
    except OSError:  # noqa: swallow（解析失败只用调用路径本身的目录）
        resolved = exe
    if resolved != exe:
        candidates.append(resolved)
    for cand in candidates:
        _add(cand.parent)
        prefix = cand.parent.parent
        if cand.parent.name in ("bin", "sbin"):
            if (prefix / "pyvenv.cfg").is_file():
                _add(prefix)
            if (prefix / "lib" / "node_modules").is_dir():
                _add(prefix / "lib")
    try:
        with open(resolved, "rb") as fh:
            head = fh.readline(256).decode("utf-8", "replace")
    except OSError:  # noqa: swallow（二进制读不了就没有 shebang 可解析）
        head = ""
    if head.startswith("#!"):
        interp = head[2:].strip().split()
        if interp and interp[0].startswith("/") \
                and Path(interp[0]).name != "env":
            _add(Path(interp[0]).parent)
    return out


def _resolve_toolchain_exe(raw0: str, wd: Path):
    """把 argv[0] 解析成可执行 Path；不存在/不在 PATH 时返回警告文案。

    返回 `(exe, warning)`，exe 为 None 且 warning 为 "" 表示未给 argv[0]。
    """
    if "/" in raw0:
        cand = Path(raw0).expanduser()
        if not cand.is_absolute():
            cand = wd / cand
        if cand.exists():
            return cand, ""
        return None, f"agent 可执行文件不存在：{raw0}，未挂其工具链目录"
    if raw0:
        found = shutil.which(raw0)
        if found:
            return Path(found), ""
        return None, f"agent 可执行文件不在 PATH：{raw0}，未挂其工具链目录"
    return None, ""


def _toolchain_env_mounts(warnings: list[str]
                          ) -> list[tuple[Path, Path]]:
    """解析 TOOLCHAIN_RO_ENV 点名的只读路径；非法/不存在项只记警告跳过。"""
    mounts: list[tuple[Path, Path]] = []
    for entry in (os.environ.get(TOOLCHAIN_RO_ENV) or "").split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        p = Path(entry).expanduser()
        if not p.exists():
            warnings.append(f"{TOOLCHAIN_RO_ENV} 点名路径不存在：{entry}")
            continue
        try:
            src = p.resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定）
            src = p
        reason = _path_reject_reason(src)
        if reason is not None:
            warnings.append(f"{TOOLCHAIN_RO_ENV} 点名{reason}：{entry}")
        elif not _covered_by_system_ro(str(src)):
            mounts.append((p, src))
    return mounts


def _dedupe_covered_mounts(paths: list[tuple[Path, Path]]
                           ) -> list[tuple[Path, Path]]:
    """去重并剔除已被先挂目录覆盖的目标（后挂覆盖先挂，同内容无意义）。"""
    deduped: list[tuple[Path, Path]] = []
    for dst, src in paths:
        s = str(dst)
        if any(s == str(q) or s.startswith(str(q) + "/")
               for q, _ in deduped):
            continue
        deduped.append((dst, src))
    return deduped


def _toolchain_closure(argv: list[str], wd: Path,
                       ) -> tuple[list[tuple[Path, Path]], list[str]]:
    """strict 路径的工具链闭包 + 降级警告。

    闭包 = argv[0] 的二进制目录闭包（见 `_closure_dirs`）+
    `TOOLCHAIN_RO_ENV` 显式点名的只读路径。解析不了/不存在/点名
    根目录都不放宽可见性：跳过该项并记一条降级警告，由调用方
    进 note 与 obslog 事件——agent 可能因此起不来，但失败是显式
    的，绝不静默回退全盘只读。
    """
    warnings: list[str] = []
    paths: list[tuple[Path, Path]] = []
    raw0 = str(argv[0]) if argv else ""
    exe, exe_warning = _resolve_toolchain_exe(raw0, wd)
    if exe_warning:
        warnings.append(exe_warning)
    if exe is not None:
        closure = _closure_dirs(exe)
        if not closure and not _covered_by_system_ro(
                str(exe.parent)):
            # 闭包为空且不在系统路径：多半是 agent 直接放在 HOME
            # 本身/敏感根下被硬边界挡下——明示降级，不静默裸奔。
            warnings.append(
                f"agent 工具链目录被沙箱硬边界拒绝，未挂载：{exe.parent}")
        paths += closure
    paths += _toolchain_env_mounts(warnings)
    return _dedupe_covered_mounts(paths), warnings


def _emit_strict_degraded(warnings: list[str]) -> None:
    """strict 降级留痕（见 emit_degraded）。"""
    emit_degraded("sandbox.strict.degraded", warnings,
                  fallback="minimal-visibility")


def _overlay_prelude(inner: list[str], enabled: bool, label: str,
                     allow_network: bool):
    """overlay 会话的前置放行/降级分支；需继续包装返回 None。"""
    if not enabled or not BWRAP:
        why = ("沙箱被显式关闭（enabled=False）" if not enabled
               else "未安装 bwrap")
        reasons = [f"{label} 会话未隔离：{why}"]
        emit_degraded("sandbox.overlay.degraded", reasons,
                      fallback="unsandboxed-explicit")
        return inner, f"未隔离（降级：{why}；{label} 会话裸跑）"
    if os.environ.get(SANDBOXED_ENV) and _in_pid_namespace():
        _net_args, net_warn = _network_args(allow_network, nested=True)
        return inner, _note("已在沙箱内（外层已隔离），不重复套娃", net_warn)
    return None


def _overlay_named_paths(paths: tuple[Path, ...], wd: Path, what: str,
                         warnings: list[str], *, writable: bool = False
                         ) -> list[tuple[Path, Path]]:
    """命名路径 canonicalize + 硬边界判定，返回 (dst, src) 对。"""
    out: list[tuple[Path, Path]] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (wd / p)
        if writable and p.is_symlink():
            # 可写 symlink = 写入落点由链接目标决定，点名者
            # 看到的路径与真实落点不一致——拒绝，不跟随。
            warnings.append(
                f"{what} 可写路径是符号链接被拒绝：{raw}")
            continue
        if not p.exists():
            warnings.append(f"{what} 路径不存在，未挂载：{p}")
            continue
        try:
            src = p.resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定）
            src = p
        reason = _path_reject_reason(src, secret_files=True)
        if reason is not None:
            warnings.append(f"{what} 点名{reason}：{raw}")
            continue
        if all(dst != p for dst, _ in out):
            out.append((p, src))
    return out


def _append_bind_pairs(out: list[str], mounted: list[Path],
                       mounted_src: list[Path],
                       pairs: list[tuple[Path, Path]], flag: str) -> None:
    for dst, src in pairs:
        out += [flag, str(src), str(dst)]
        mounted.append(dst)
        mounted_src.append(src)


def _overlay_pydeps_args(prepared, writable_pydeps: bool, env,
                         wd: Path, read_only) -> list[str]:
    pydeps_dir_path, bootstrap = prepared
    out = ["--ro-bind", str(bootstrap), str(bootstrap),
           "--ro-bind-try", str(pydeps_dir_path),
           str(pydeps_dir_path)]
    if writable_pydeps:
        out += ["--bind", str(pydeps_dir_path),
                str(pydeps_dir_path)]
    # 后写 setenv 覆盖 env 声明的 PYTHONPATH/PIP_TARGET；
    # PIP_BREAK_SYSTEM_PACKAGES：Debian pip 的 PEP 668 检查在
    # PIP_TARGET 已设时仍拒绝安装，而 target 是我们自己的隔离
    # 目录、没碰系统 site-packages（实测 2026-11-02）。
    out += _pydeps_env_args(
        pydeps_dir_path, bootstrap, wd,
        str((env or {}).get("PYTHONPATH") or ""),
        visible_roots=tuple(dst for dst, _ in read_only),
        writable=writable_pydeps)
    if writable_pydeps:
        out += ["--setenv", "PIP_BREAK_SYSTEM_PACKAGES", "1"]
    return out


def _overlay_hide_args(hide_paths: tuple[Path, ...], wd: Path,
                       mounted: list[Path],
                       mounted_src: list[Path]) -> list[str]:
    out: list[str] = []
    for raw in hide_paths:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = wd / p
        if str(p) == "/" or not p.exists():
            continue  # 不存在 = 没什么可遮；根目录永不挂
        try:
            resolved = p.resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定覆盖）
            resolved = p
        covered = any(p == m or m in p.parents for m in mounted) or \
            any(resolved == m or m in resolved.parents
                for m in mounted_src)
        if not covered:
            continue  # 没被点名挂载覆盖：最小可见下本就不存在
        if p.is_symlink() or not p.is_dir():
            # symlink 本身用 /dev/null 盖住入口（tmpfs 挂 symlink
            # 会让 bwrap 整会话起不来）；文件同样盖空。
            out += ["--ro-bind", "/dev/null", str(p)]
        else:
            out += ["--tmpfs", str(p)]
    return out


def _overlay_home_dir_args(home: str) -> list[str]:
    """HOME 是真实非根目录时挂一个空目录节点，供点名子树挂载。"""
    if home and home != "/":
        return ["--dir", home]
    return []


def _append_overlay_mounts(out: list[str], overlays,
                           overlay_supported: bool,
                           mounted: list[Path],
                           mounted_src: list[Path]) -> None:
    """逐路径追加 overlay 挂载；不支持 overlay 时降级为只读绑定。"""
    for dst, src in overlays:
        if overlay_supported:
            out += ["--overlay-src", str(src), "--tmp-overlay", str(dst)]
        else:
            out += ["--ro-bind", str(src), str(dst)]
        mounted.append(dst)
        mounted_src.append(src)


def _prepare_overlay_pydeps(*, pydeps: bool, pydeps_key: str,
                            writable_pydeps: bool, wd: Path,
                            warnings: list[str]):
    """按需准备隔离 pydeps；建不出来时记降级警告且不回退共享目录。"""
    if not pydeps:
        return None
    prepared = _prepare_pydeps(wd, pydeps_key, create=writable_pydeps)
    if prepared is None:
        warnings.append("隔离 pydeps 建不出来，未挂载"
                        "（不回退旧共享 ~/life/pydeps）")
    return prepared


def _overlay_final_note(warnings: list[str], net_warn: str,
                        egress_warn: str) -> str:
    """汇总 overlay 包装的降级事件与最终 note。"""
    note = "bwrap 已隔离（overlay 最小可见）"
    if warnings:
        emit_degraded("sandbox.overlay.degraded", warnings,
                      fallback="minimal-visibility")
        note += ("（降级：" + "；".join(warnings)
                 + "；仍最小可见，未回退全盘）")
    return _note(note, _join_warn(net_warn, egress_warn))


def wrap_overlay_bwrap(
        argv: list[str], *, wd: Path,
        overlay_paths: tuple[Path, ...] = (),
        read_only_paths: tuple[Path, ...] = (),
        writable_paths: tuple[Path, ...] = (),
        hide_paths: tuple[Path, ...] = (),
        env: dict[str, str] | None = None,
        enabled: bool = True,
        allow_network: bool = True,
        pydeps: bool = False,
        pydeps_key: str = "",
        writable_pydeps: bool = True,
        label: str = "overlay") -> tuple[list[str], str]:
    """overlay agent 会话的默认拒绝最小可见包装（life/manager/topic）。

    地基与 `wrap`/`wrap_argv` 同一份：tmpfs 根 + 系统必需路径 +
    当前 Python 前缀 + 工具链闭包（argv[0] 二进制目录/符号链接
    目标/venv 根/shebang + `TOOLCHAIN_RO_ENV` 点名）。在此之上只
    叠调用方显式点名的东西，挂载顺序即覆盖顺序：

      overlay_paths   `--overlay-src X --tmp-overlay X`：看起来可写、
                      写入进临时层退出即丢（`~/.hermes` 配置、仓库）。
                      bwrap 不支持 overlay 时降级为只读绑定（更严，
                      不是更松），并明确降级留痕。
      read_only_paths 只读绑定（topic 目录、探索者要读的归档等）。
      writable_paths  真实可写绑定（profile 会话库、notes、attempt、
                      pydeps、topic workspace）；排在 overlay/只读
                      之后，子路径可写覆盖父树只读。
      hide_paths      显式树内要遮掉的子树（密钥分区、其它 profile、
                      盲审的 attempts）：目录换空 tmpfs、文件换
                      /dev/null。没被任何挂载覆盖的 hide 路径在
                      最小可见下本就不存在，直接跳过不造空节点。

    没被点名的宿主路径（`~/.ssh`、其它项目、`/etc` 其余部分……）
    在沙箱里**不存在**。保留宿主 HOME 环境变量（profile 路径靠它
    解析），但 HOME 下只有被点名的子树存在。

    降级一律明确、绝不静默全盘：`enabled=False`（运维显式关）或
    没装 bwrap 时原样返回 inner argv，note 明示未隔离 + obslog
    `sandbox.overlay.degraded` 事件；闭包解析不了、点名路径缺失/
    为根目录、overlay 不受支持时跳过/收紧该项，note 明示降级 +
    同一事件，仍保持最小可见。返回 `(argv, note)`，调用方把含
    「降级/未隔离」的 note 打给人看。

    env 是显式声明清单（模型出口密钥等），不是全量继承的叠加：
    argv 带 `--clearenv` + 安全白名单 + env 声明项，宿主其它密钥
    不进会话。命名路径先 resolve 再判定：symlink 指向根/HOME
    本身/密钥分区与直接点名同罪拒绝；writable_paths 拒绝 symlink
    本身。挂载 src=resolved、dst=原路径，profile 路径解析不变。

    `pydeps=True` 时挂本 topic/session 专属隔离 pydeps（口径同
    `wrap`/`wrap_argv`：`pydeps_key` 或 wd 里的 topics/<name> 派生，
    旧共享 `~/life/pydeps` 本身永不挂入，bootstrap 把隔离目录插到
    stdlib 之后，PIP_TARGET 指向隔离目录）——overlay 会话不再是
    跨 topic 投毒的最后一面。建不出来明确降级留痕，不回退共享目录。
    联网会话的 egress 代理闸同 `_egress_env_args`（env 层，诚实边界
    见模块头）。
    """
    if not argv:
        raise ValueError("argv 不能为空")
    inner = [str(x) for x in argv]
    wd = Path(wd).expanduser()
    early = _overlay_prelude(inner, enabled, label, allow_network)
    if early is not None:
        return early
    _reject_root_path(wd, "wd")
    net_args, net_warn = _network_args(allow_network)
    egress_args, egress_warn = _egress_env_args(allow_network)

    warnings: list[str] = []
    closure, closure_warnings = _toolchain_closure(inner, wd)
    warnings += closure_warnings

    overlays = _overlay_named_paths(overlay_paths, wd, "overlay_paths", warnings)
    read_only = _overlay_named_paths(read_only_paths, wd, "read_only_paths",
                                     warnings)
    writable = _overlay_named_paths(writable_paths, wd, "writable_paths",
                                    warnings, writable=True)
    overlay_supported = _overlay_ok()
    if overlays and not overlay_supported:
        warnings.append(
            "本机 bwrap 不支持 overlay，overlay 树降级为只读绑定："
            + "、".join(str(dst) for dst, _ in overlays))

    prepared = _prepare_overlay_pydeps(
        pydeps=pydeps, pydeps_key=pydeps_key,
        writable_pydeps=writable_pydeps, wd=wd, warnings=warnings)
    home = os.environ.get("HOME") or ""
    out = [BWRAP,
           *_env_args(env, home=home if home and home != "/"
                      else SANDBOX_HOME),
           *egress_args,
           *_minimal_system_args(),
           "--unshare-pid", "--new-session", "--die-with-parent",
           "--chdir", str(wd)]
    # HOME 目录节点要在沙箱里存在（点名子树挂在它下面）；
    # 节点是空的，宿主 HOME 内容不因此可见。
    out += _overlay_home_dir_args(home)
    out += net_args
    mounted: list[Path] = [Path(p) for p in _SYSTEM_RO_PATHS]
    mounted_src: list[Path] = list(mounted)
    _append_bind_pairs(out, mounted, mounted_src, closure, "--ro-bind")
    _append_overlay_mounts(out, overlays, overlay_supported,
                           mounted, mounted_src)
    _append_bind_pairs(out, mounted, mounted_src, read_only, "--ro-bind")
    _append_bind_pairs(out, mounted, mounted_src, writable, "--bind")
    if prepared is not None:
        out += _overlay_pydeps_args(prepared, writable_pydeps, env, wd,
                                    read_only)
        mounted.append(prepared[0])
        mounted_src.append(prepared[0])
    out += _overlay_hide_args(hide_paths, wd, mounted, mounted_src)
    # 根 tmpfs 最后收成只读：进程不能在 / 下新建目录，子挂载不受影响。
    out += ["--remount-ro", "/"]
    out += inner
    return out, _overlay_final_note(
        warnings, net_warn, egress_warn)


def _sandbox_passthrough(argv: list[str], strict: bool, allow_network: bool):
    """已在外层沙箱内/无 bwrap 的原样放行；需继续包装时返回 None。"""
    if strict and _quad_boundary_verified():
        _net_args, net_warn = _network_args(allow_network, nested=True)
        return ([str(x) for x in argv],
                _note("已在 Quad 沙箱内（外层已隔离），不重复套娃", net_warn))
    if not strict and os.environ.get(SANDBOXED_ENV) and _in_pid_namespace():
        _net_args, net_warn = _network_args(allow_network, nested=True)
        return ([str(x) for x in argv],
                _note("已在沙箱内（外层已隔离），不重复套娃", net_warn))
    if not BWRAP:
        _net_args, net_warn = _network_args(allow_network)
        return [str(x) for x in argv], _note("未安装 bwrap，命令未隔离", net_warn)
    return None


def _strict_toolchain_closure(argv: list[str], wd: Path,
                              toolchain_paths: tuple[Path, ...]
                              ) -> tuple[list[tuple[Path, Path]], list[str]]:
    closure, warnings = _toolchain_closure([str(x) for x in argv], wd)
    for path in toolchain_paths:
        raw = Path(path).expanduser()
        if not raw.exists():
            warnings.append(f"工具链路径不存在：{raw}")
            continue
        try:
            src = raw.resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定）
            src = raw
        reason = _path_reject_reason(src)
        if reason is not None:
            warnings.append(f"工具链路径{reason}：{raw}")
        elif not _covered_by_system_ro(str(src)) \
                and all(dst != raw for dst, _ in closure):
            closure.append((raw, src))
    return closure, warnings


def _argv_mount_args(*, wd: Path, closure: list[tuple[Path, Path]],
                     tmpfs_paths: tuple[Path, ...],
                     read_only_paths: tuple[Path, ...], writable_wd: bool,
                     prepared, writable_pydeps: bool,
                     writable_files: tuple[Path, ...], env) -> list[str]:
    out: list[str] = []
    # 工具链闭包先挂：tmpfs_paths（如 profile）与可写文件后挂覆盖，
    # 否则只读的 installs 会把 leases tmpfs 盖回去。
    for dst, src in closure:
        out += ["--ro-bind", str(src), str(dst)]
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
    if prepared is not None:
        pydeps, bootstrap = prepared
        out += ["--ro-bind", str(bootstrap), str(bootstrap),
                "--ro-bind-try", str(pydeps), str(pydeps)]
        if writable_pydeps:
            out += ["--bind", str(pydeps), str(pydeps)]
        # 后写 setenv 覆盖 env 声明里的 PYTHONPATH/PIP_TARGET：顺序
        # bootstrap > wd > 声明的可见条目，pydeps 由 bootstrap 插到
        # stdlib 之后，不再排 PYTHONPATH 第一遮蔽 stdlib。
        out += _pydeps_env_args(
            pydeps, bootstrap, wd,
            str((env or {}).get("PYTHONPATH") or ""),
            visible_roots=tuple(Path(p) for p in read_only_paths),
            writable=writable_pydeps)
    for path in writable_files:
        raw = Path(path).expanduser()
        if raw.is_symlink() or not raw.is_file():
            raise SandboxUnavailable(f"Quad 可写文件不是普通文件：{raw}")
        out += ["--bind", str(raw.resolve()), str(raw)]
    return out


def wrap_argv_bwrap(argv: list[str], wd: Path, *, writable_wd: bool = True,
              read_only_paths: tuple[Path, ...] = (),
              writable_files: tuple[Path, ...] = (),
              tmpfs_paths: tuple[Path, ...] = (),
              toolchain_paths: tuple[Path, ...] = (),
              strict: bool = False, writable_pydeps: bool = False,
              allow_network: bool = True,
              env: dict[str, str] | None = None,
              pydeps_key: str = "",
              ) -> tuple[list[str], str]:
    """Wrap a process argv in the default-deny minimal-visibility sandbox.

    可见性（strict 与非 strict 同一地基）：tmpfs 根 + 系统必需路径 +
    当前 Python 前缀 + wd/pydeps/read_only_paths/writable_files/
    tmpfs_paths。没被点名的宿主路径不存在，不靠 secret mask 打补丁。

    strict（Quad agent）额外：
      - userns/ipc/uts 隔离 + cap-drop，且 bwrap/userns 不可用时
        fail-closed（`require_quad_sandbox`），从不无隔离降级；
      - 自动挂工具链闭包（argv[0] 二进制目录/符号链接目标/venv 根/
        shebang 解释器 + `TOOLCHAIN_RO_ENV` 点名路径 +
        `toolchain_paths`），挂载排在 tmpfs_paths 之前，profile 的
        tmpfs/可写文件仍能覆盖其上；
      - 闭包解析不了、点名路径不存在/为根目录时明确降级：note 明示
        + obslog `sandbox.strict.degraded` 事件，仍最小可见，
        绝不静默回退 `--ro-bind / /` 全盘只读；
      - 保留宿主 HOME 环境变量（agent profile 路径靠它解析），但
        HOME 下只有被点名的子树存在；HOME 未设置时指向 /tmp/home。
    非 strict 的 HOME 指向 tmpfs 里的 /tmp/home，宿主 HOME 不可见。

    env 是显式声明清单（provider key 等）：argv 带 `--clearenv` +
    安全白名单 + env 声明项，宿主其它密钥不进沙箱。命名路径
    resolve 后拒绝根/HOME 本身/密钥分区（symlink 同罪）。
    """
    if not argv:
        raise ValueError("argv 不能为空")
    wd = Path(wd).expanduser().resolve()
    if not wd.is_dir():
        raise ValueError(f"沙箱工作目录不存在：{wd}")
    if strict:
        require_quad_sandbox_bwrap()
    passthrough = _sandbox_passthrough(argv, strict, allow_network)
    if passthrough is not None:
        return passthrough
    _reject_root_path(wd, "wd")
    for path in (*read_only_paths, *tmpfs_paths, *toolchain_paths):
        _reject_root_path(Path(path), "read_only/tmpfs/toolchain_paths")
    net_args, net_warn = _network_args(allow_network)
    egress_args, egress_warn = _egress_env_args(allow_network)

    # 隔离 pydeps（同上）：create 与 writable_pydeps 同步，
    # 只读路径不建目录、目录不存在就不挂。
    prepared = _prepare_pydeps(wd, pydeps_key, create=writable_pydeps)

    warnings: list[str] = []
    closure: list[tuple[Path, Path]] = []
    if strict:
        closure, warnings = _strict_toolchain_closure(
            argv, wd, toolchain_paths)

    host_home = os.environ.get("HOME") or ""
    home_value = host_home if strict and host_home and host_home != "/" \
        else SANDBOX_HOME
    out = [BWRAP, *_env_args(env, home=home_value), *egress_args,
           *_minimal_system_args(),
           "--unshare-pid", "--new-session", "--die-with-parent",
           "--chdir", str(wd)]
    if strict:
        out += ["--unshare-user", "--unshare-ipc", "--unshare-uts",
                "--cap-drop", "ALL"]
        if host_home and host_home != "/":
            # HOME 目录本身要在沙箱里存在（profile 等子树挂在它下面）；
            # 目录是空的 tmpfs 节点，宿主 HOME 内容不因此可见。
            out += ["--dir", host_home]
    out += net_args
    out += _argv_mount_args(
        wd=wd, closure=closure, tmpfs_paths=tmpfs_paths,
        read_only_paths=read_only_paths, writable_wd=writable_wd,
        prepared=prepared, writable_pydeps=writable_pydeps,
        writable_files=writable_files, env=env)
    # 最小可见下密钥路径根本不存在；根收口只读。
    out += ["--remount-ro", "/"]
    out += [str(x) for x in argv]
    if strict:
        note = "bwrap 已隔离（strict 最小可见）"
        if warnings:
            _emit_strict_degraded(warnings)
            note += ("（降级：" + "；".join(warnings)
                     + "；仍最小可见，未回退全盘）")
        return out, _note(note, _join_warn(net_warn, egress_warn))
    return out, _note("bwrap 已隔离", _join_warn(net_warn, egress_warn))


_QUAD_LOCK_NAMES = {
    ".env.lock", ".mcp-discovery.lock", "auth.lock", "processes.json",
    "shell-hooks-allowlist.json.lock", "state.db.auto-maintenance.lock",
    "state.db.fts_rebuild.lock", "state.db.quarantine.lock",
}
_QUAD_RUNTIME_NAMES = {
    "logs", "cache", "runtime", "sessions", "terminal-sessions", "audio_cache",
    "image_cache", "cron", "source-checks", "plugin-update-checks", "memories",
    ".hermes_history",
}


def _quad_validate_profile(profile: str):
    """校验 Quad profile 名与目录/状态库形状，返回 `(home, pdir, db)`。

    非法名字、符号链接目录、缺失或被链接的 state.db 都 fail-closed 抛
    SandboxUnavailable。
    """
    profile_path = Path(str(profile))
    if (profile_path.is_absolute() or len(profile_path.parts) != 1
            or profile in {".", ".."}):
        raise SandboxUnavailable(
            f"Quad 隔离不可用：非法 profile 名：{profile!r}")
    home = _home()
    pdir = home / ".hermes" / "profiles" / str(profile)
    if pdir.is_symlink():
        raise SandboxUnavailable(
            f"Quad 隔离不可用：Hermes profile 目录为符号链接：{pdir}")
    db = pdir / "state.db"
    if not db.is_file() or db.is_symlink():
        raise SandboxUnavailable(
            f"Quad 隔离不可用：Hermes 状态库不存在或为符号链接：{db}")
    return home, pdir, db


def _quad_profile_mounts(home: Path, pdir: Path, db: Path):
    """计算 profile 分区的只读/可写绑定与 leases tmpfs 路径。

    返回 `(profile_ro, writable, leases)`：锁与运行时目录可写/特殊处理，
    其余 profile 文件只读；state.db 及其 wal/shm/journal 存在才挂。
    """
    state_files = tuple(p for p in (db, Path(str(db) + "-wal"),
                                    Path(str(db) + "-shm"),
                                    Path(str(db) + "-journal"))
                        if p.exists())
    install_locks = tuple(
        (home / ".hermes" / "installs").glob("*/.install.lock"))
    prepare_locks = tuple((home / ".hermes" / "installs").glob(
        "*/pm-runtime/.prepare.lock"))
    state_names = {p.name for p in state_files}
    profile_locks = tuple(p for p in pdir.iterdir()
                          if p.name in _QUAD_LOCK_NAMES and p.is_file())
    profile_ro = tuple(p for p in pdir.iterdir()
                       if p.name not in (_QUAD_RUNTIME_NAMES
                                         | _QUAD_LOCK_NAMES | state_names))
    writable = tuple(p for p in (*state_files, *install_locks,
                                 *prepare_locks, *profile_locks)
                     if p.is_file())
    leases = tuple(
        (home / ".hermes" / "installs").glob("*/environments/*/.leases")) + tuple(
        (home / ".hermes" / "installs").glob(
            "*/pm-runtime/generations/*/.leases"))
    return profile_ro, writable, leases


def _quad_extra_paths(extra_read_only: tuple[Path, ...]) -> tuple[Path, ...]:
    """清洗并硬边界校验显式点名的额外只读任务文件；空项过滤。"""
    extra = tuple(Path(p) for p in (extra_read_only or ()) if str(p).strip())
    for ep in extra:
        _reject_root_path(ep, "extra_read_only")
    return extra


def _quad_path_kwargs(wd: Path, profile: str,
                      extra_read_only: tuple[Path, ...] = ()) -> dict:
    """Quad profile 的只读/可写/tmpfs/工具链路径计算（平台无关）。

    返回可直接展开给各后端 ``wrap_argv`` 的路径关键字。profile 名非法、
    符号链接目录/state.db 等仍由 :func:`_quad_validate_profile` fail-closed。
    """
    home, pdir, db = _quad_validate_profile(profile)
    profile_ro, writable, leases = _quad_profile_mounts(home, pdir, db)
    ro: tuple[Path, ...] = profile_ro
    git = Path(wd) / ".git"
    if git.exists():
        ro = (git, *ro)
    extra = _quad_extra_paths(extra_read_only)
    if extra:
        # 任务文件包必须位于 agent 可见面内，否则文件包模式在 Linux
        # strict 沙箱里只能看到指针、读不到 TASK.md。
        ro = (*extra, *ro)
    # Hermes 运行时本体在 installs 下（pm-runtime/environments），
    # 作为工具链闭包只读挂入；leases tmpfs 与锁的可写绑定后挂覆盖。
    installs = home / ".hermes" / "installs"
    toolchain = (installs,) if installs.is_dir() else ()
    return {
        "read_only_paths": ro,
        "writable_files": writable,
        "tmpfs_paths": (pdir, *leases),
        "toolchain_paths": toolchain,
        "strict": True,
        "writable_pydeps": False,
    }


def wrap_quad_bwrap(argv: list[str], wd: Path, *, profile: str,
                    env: dict[str, str] | None = None,
                    pydeps_key: str = "",
                    extra_read_only: tuple[Path, ...] = ()
                    ) -> tuple[list[str], str]:
    """bwrap 后端的 strict Quad 包装（Linux 现役实现）。

    与平台分发解耦：非 Linux 上的纯 argv 构造测试可 mock ``BWRAP`` 后
    直接调用，断言与历史完全一致。
    """
    kw = _quad_path_kwargs(wd, profile, extra_read_only)
    return wrap_argv_bwrap(argv, wd, env=env, pydeps_key=pydeps_key, **kw)


# ---------------------------------------------------------------------------
# 平台分发（S1：Linux bwrap / macOS Seatbelt / Windows AppContainer）
#
# 公共 API 签名与历史一致；Linux 实现原样保留在 ``*_bwrap`` 函数里，
# 纯 argv 构造测试可在任意平台 mock ``BWRAP`` 后直接调用。macOS 走
# ``sandbox_seatbelt``，Windows 由 S2 的 ``sandbox_windows`` 延迟导入。
# 后端不可用 / profile 建不起来时，strict 与 macOS 调用一律
# ``SandboxUnavailable`` fail-closed，绝不返回未隔离 argv（显式
# ``enabled=False`` 的运维关闭除外，仍走降级留痕）。
# ---------------------------------------------------------------------------

def backend_name(platform: str | None = None) -> str:
    """当前平台的沙箱后端名：bwrap / seatbelt / windows / unknown。"""
    plat = platform or sys.platform
    if plat.startswith("linux"):
        return "bwrap"
    if plat == "darwin":
        return "seatbelt"
    if plat == "win32":
        return "windows"
    return "unknown"


_WINDOWS_MODULE = None
_WINDOWS_IMPORT_ERROR = ""


def _windows_backend():
    """延迟导入 S2 的 Windows AppContainer 后端（仅 win32 实际调用）。

    导入失败（模块尚未落地 / 语法错误）返回 None 并把原因存下，由
    ``probe`` / ``require_quad_sandbox`` 转成可读的 fail-closed 错误。
    """
    global _WINDOWS_MODULE, _WINDOWS_IMPORT_ERROR
    if _WINDOWS_MODULE is not None:
        return _WINDOWS_MODULE
    try:
        mod = importlib.import_module("agent_stack.runtime.sandbox_windows")
    except Exception as exc:  # noqa: BLE001（后端缺失/损坏都要可读原因）
        _WINDOWS_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
        return None
    _WINDOWS_MODULE = mod
    return mod


def _seatbelt_backend():
    from . import sandbox_seatbelt as _SEAT
    return _SEAT


def probe() -> tuple[bool, str]:
    """统一后端可用性探测：返回 ``(可用?, 原因)``。

    不可用时原因必须非空、可读、含平台与缺失项。Linux 只探 bwrap
    二进制；user/PID namespace 的真实验证在 :func:`require_quad_sandbox`
    里（可能需要起一次探针进程）。macOS 做一次真实 Seatbelt 冒烟。
    Windows 委托 S2 后端的 ``probe``（AppContainer/Job Object）。
    """
    name = backend_name()
    if name == "bwrap":
        if BWRAP:
            return True, ""
        return (False, "Linux 沙箱不可用：未安装 bwrap（命令不存在）")
    if name == "seatbelt":
        try:
            return _seatbelt_backend().probe()
        except Exception as exc:  # noqa: BLE001（探测本身异常也算不可用）
            return False, f"macOS Seatbelt 探测失败：{type(exc).__name__}: {exc}"
    if name == "windows":
        mod = _windows_backend()
        if mod is None:
            return False, (
                "Windows 沙箱后端不可用：runtime.sandbox_windows 无法导入"
                f"（{_WINDOWS_IMPORT_ERROR or '模块缺失'}）")
        try:
            return mod.probe()
        except Exception as exc:  # noqa: BLE001
            return False, f"Windows AppContainer 探测失败：{exc}"
    return False, f"未知平台 {sys.platform}：无原生沙箱后端（fail-closed）"


def available() -> bool:
    """当前平台沙箱后端是否可用（不抛异常）。"""
    return probe()[0]


#: 成功进入原生隔离的 note 稳定标记（跨 bwrap / Seatbelt / Windows）。
#: 显式关闭、无后端裸跑、网络无法核验等降级文案用的是「未隔离 / 降级 /
#: 裸跑」，不含这些子串，因此不会被误判为已隔离。
ISOLATED_NOTE_MARKERS = ("已隔离", "已在沙箱内")


def is_isolated_note(note: object) -> bool:
    """判断一次 ``wrap*`` 返回的 note 是否表示命令确实在原生隔离内。

    旧调用方（如 ``flow/workspace.py`` 的 verify 准入）只认
    ``startswith(("bwrap 已隔离", "已在沙箱内"))``，macOS Seatbelt 的
    ``"Seatbelt 已隔离（…）"`` 与 Windows AppContainer 同理，会被误判成
    沙箱不可用。这里放宽为跨后端的**子串**匹配：

    - 命中 ``已隔离`` / ``已在沙箱内``：隔离确实生效（即使附带个别挂载
      降级警告，bwrap/Seatbelt 仍已起作用，与旧 startswith 口径一致）；
    - ``未隔离`` / ``降级`` / ``裸跑`` / ``unsandboxed`` 等不算。
    """
    text = str(note or "")
    return any(marker in text for marker in ISOLATED_NOTE_MARKERS)


def require_quad_sandbox() -> None:
    """三平台统一的 Quad strict 沙箱准入：不可用即 raise。

    - 已在内层可核验沙箱中（Linux PID ns + 只读根）→ 不重复套娃；
    - Linux：保留原 bwrap user/PID namespace 预检；
    - macOS：Seatbelt 真实探测（sandbox-exec 可执行 + 最小 profile 冒烟）；
    - Windows：委托 S2 AppContainer 后端 ``probe``；
    - 未知平台：fail-closed。
    """
    if _quad_boundary_verified():
        return
    name = backend_name()
    if name == "bwrap":
        require_quad_sandbox_bwrap()
        return
    if name == "seatbelt":
        ok, reason = _seatbelt_backend().probe()
        if not ok:
            raise SandboxUnavailable(
                f"Quad 隔离不可用（macOS Seatbelt）：{reason}")
        return
    if name == "windows":
        mod = _windows_backend()
        if mod is None:
            raise SandboxUnavailable(
                "Quad 隔离不可用（Windows AppContainer）："
                f"{_WINDOWS_IMPORT_ERROR or 'sandbox_windows 后端缺失'}")
        ok, reason = mod.probe()
        if not ok:
            raise SandboxUnavailable(
                f"Quad 隔离不可用（Windows AppContainer）：{reason}")
        return
    raise SandboxUnavailable(
        f"Quad 隔离不可用：未知平台 {sys.platform}，无原生沙箱后端")


def wrap(cmd: str, wd: Path, writable_wd: bool = True, *,
         read_only_paths: tuple[Path, ...] = (),
         allow_network: bool = False,
         pydeps_key: str = "",
         env: dict[str, str] | None = None
         ) -> tuple[list[str], str]:
    """把一条 shell 命令包进当前平台的原生沙箱（平台分发）。

    Linux 保留 bwrap 行为（无 bwrap 时的词表降级见
    :func:`wrap_shell_bwrap`）；macOS 走 Seatbelt，后端不可用或 profile
    建立失败直接 ``SandboxUnavailable``，不返回未隔离 argv；Windows 由
    S2 后端处理。
    """
    name = backend_name()
    if name == "seatbelt":
        return _seatbelt_backend().wrap_shell(
            cmd, wd, writable_wd=writable_wd,
            read_only_paths=read_only_paths, allow_network=allow_network,
            env=env, pydeps_key=pydeps_key)
    if name == "windows":
        mod = _windows_backend()
        if mod is None:
            raise SandboxUnavailable(
                f"Windows 沙箱后端不可用：{_WINDOWS_IMPORT_ERROR or '缺失'}")
        return mod.wrap_shell(
            cmd, wd, writable_wd=writable_wd,
            read_only_paths=read_only_paths, allow_network=allow_network,
            env=env, pydeps_key=pydeps_key)
    return wrap_shell_bwrap(
        cmd, wd, writable_wd, read_only_paths=read_only_paths,
        allow_network=allow_network, pydeps_key=pydeps_key, env=env)


def wrap_argv(argv: list[str], wd: Path, *, writable_wd: bool = True,
              read_only_paths: tuple[Path, ...] = (),
              writable_files: tuple[Path, ...] = (),
              tmpfs_paths: tuple[Path, ...] = (),
              toolchain_paths: tuple[Path, ...] = (),
              strict: bool = False, writable_pydeps: bool = False,
              allow_network: bool = True,
              env: dict[str, str] | None = None,
              pydeps_key: str = ""
              ) -> tuple[list[str], str]:
    """把一个进程 argv 包进当前平台的默认拒绝最小可见沙箱。"""
    name = backend_name()
    if name == "seatbelt":
        return _seatbelt_backend().wrap_argv(
            argv, wd, writable_wd=writable_wd,
            read_only_paths=read_only_paths,
            writable_files=writable_files, tmpfs_paths=tmpfs_paths,
            toolchain_paths=toolchain_paths, strict=strict,
            writable_pydeps=writable_pydeps, allow_network=allow_network,
            env=env, pydeps_key=pydeps_key)
    if name == "windows":
        mod = _windows_backend()
        if mod is None:
            raise SandboxUnavailable(
                f"Windows 沙箱后端不可用：{_WINDOWS_IMPORT_ERROR or '缺失'}")
        return mod.wrap_argv(
            argv, wd, writable_wd=writable_wd,
            read_only_paths=read_only_paths,
            writable_files=writable_files, tmpfs_paths=tmpfs_paths,
            toolchain_paths=toolchain_paths, strict=strict,
            writable_pydeps=writable_pydeps, allow_network=allow_network,
            env=env, pydeps_key=pydeps_key)
    return wrap_argv_bwrap(
        argv, wd, writable_wd=writable_wd,
        read_only_paths=read_only_paths, writable_files=writable_files,
        tmpfs_paths=tmpfs_paths, toolchain_paths=toolchain_paths,
        strict=strict, writable_pydeps=writable_pydeps,
        allow_network=allow_network, env=env, pydeps_key=pydeps_key)


def wrap_overlay_session(
        argv: list[str], *, wd: Path,
        overlay_paths: tuple[Path, ...] = (),
        read_only_paths: tuple[Path, ...] = (),
        writable_paths: tuple[Path, ...] = (),
        hide_paths: tuple[Path, ...] = (),
        env: dict[str, str] | None = None,
        enabled: bool = True,
        allow_network: bool = True,
        pydeps: bool = False,
        pydeps_key: str = "",
        writable_pydeps: bool = True,
        label: str = "overlay") -> tuple[list[str], str]:
    """overlay agent 会话包装（平台分发）。

    macOS Seatbelt 无 overlayfs/绑定挂载，写后丢弃语义无法透明实现：
    显式 ``overlay_paths`` 降级为**只读**（写入被拒），并走
    ``sandbox.overlay.degraded`` 留痕；真正需要持久化的子树必须放进
    ``writable_paths``。这与 Linux bwrap 不支持 overlay 时的只读降级同一
    口径，绝不直接放行写原目录却声称"已丢弃"。
    """
    name = backend_name()
    if name == "seatbelt":
        return _seatbelt_backend().wrap_overlay(
            argv, wd=wd, overlay_paths=overlay_paths,
            read_only_paths=read_only_paths, writable_paths=writable_paths,
            hide_paths=hide_paths, env=env, enabled=enabled,
            allow_network=allow_network, pydeps=pydeps,
            pydeps_key=pydeps_key, writable_pydeps=writable_pydeps,
            label=label)
    if name == "windows":
        mod = _windows_backend()
        if mod is None:
            raise SandboxUnavailable(
                f"Windows 沙箱后端不可用：{_WINDOWS_IMPORT_ERROR or '缺失'}")
        return mod.wrap_overlay(
            argv, wd=wd, overlay_paths=overlay_paths,
            read_only_paths=read_only_paths, writable_paths=writable_paths,
            hide_paths=hide_paths, env=env, enabled=enabled,
            allow_network=allow_network, pydeps=pydeps,
            pydeps_key=pydeps_key, writable_pydeps=writable_pydeps,
            label=label)
    return wrap_overlay_bwrap(
        argv, wd=wd, overlay_paths=overlay_paths,
        read_only_paths=read_only_paths, writable_paths=writable_paths,
        hide_paths=hide_paths, env=env, enabled=enabled,
        allow_network=allow_network, pydeps=pydeps,
        pydeps_key=pydeps_key, writable_pydeps=writable_pydeps, label=label)


def wrap_quad(argv: list[str], wd: Path, *, profile: str,
              env: dict[str, str] | None = None,
              pydeps_key: str = "",
              extra_read_only: tuple[Path, ...] = ()
              ) -> tuple[list[str], str]:
    """Strict Quad 会话包装（平台分发）：profile 校验/路径计算平台无关，
    最终 argv 构造按当前平台委托 bwrap / Seatbelt / Windows。"""
    kw = _quad_path_kwargs(wd, profile, extra_read_only)
    return wrap_argv(argv, wd, env=env, pydeps_key=pydeps_key, **kw)
