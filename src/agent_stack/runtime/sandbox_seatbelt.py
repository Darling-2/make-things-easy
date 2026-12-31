"""sandbox_seatbelt.py —— macOS 原生 Seatbelt（sandbox-exec）沙箱后端。

为什么需要它
------------
``runtime/sandbox.py`` 原先只认 Linux 的 bwrap；macOS 上 ``BWRAP=None``，
``wrap_*`` 走"未安装 bwrap"降级裸跑，``core/sandbox_policy`` 把 auto
显式判成 off。这等于在 macOS 上没有任何 OS 隔离。本模块用系统自带的
``/usr/bin/sandbox-exec`` 生成**默认拒绝**的 Seatbelt profile：

- 文件读：只放行系统必需路径、当前 Python 前缀/解释器、工具链闭包、
  wd、显式只读路径与临时目录；其余宿主路径（含 HOME 下的密钥文件）
  在 profile 里没有 allow 规则，被 default-deny 挡住（读失败通常是
  EPERM/ENOENT，二者都是 open() 抛 OSError）。
- 文件写：只放行 wd（按 ``writable_wd``）、按 wd 派生的会话私有临时目录、
  显式可写文件/目录（pydeps、profile 运行时、writable_paths）；不放开拓扑
  外的宿主 /tmp / $TMPDIR（避免邻居临时文件可见）；wd 的 ``.git`` 即使
  wd 可写也显式 deny 写（与 bwrap 把 .git 只读绑定同口径）。
- 网络：``allow_network=False`` 时 ``(deny network*)``，外连与回环
  bind/connect 都被内核拒绝（本机实测 PermissionError）。
- 环境：外层 ``/usr/bin/env -i`` 清空宿主环境，只设安全白名单 +
  调用方显式 env + ``AGENT_STACK_SANDBOXED=1``，宿主密钥不进子进程。

与 bwrap 的能力差异（诚实边界，不假装等价）
------------------------------------------
1. Seatbelt 是路径策略，没有 mount namespace / tmpfs / overlay：
   - ``tmpfs_paths``（bwrap 里的全新空目录）在 macOS 上只能按"可写
     运行时目录"放行，不能保证目录被清空；
   - ``wrap_overlay_session`` 的"写后丢弃"（overlayfs）无法透明实现：
     Seatbelt 不能做 bind/overlay 挂载，也不能把进程看到的绝对路径
     重定向到每会话副本。macOS 上 ``overlay_paths`` 降级为**只读**
     （写被拒）并走 ``sandbox.overlay.degraded`` 留痕；需要持久化的
     子树必须放进 ``writable_paths``。这与 Linux bwrap 不支持 overlay
     时的只读降级是同一安全方向（更严，不是"放行写原目录却声称丢弃"）。
     若部署方要求真正的写后丢弃，设
     ``AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1``，本后端会对该调用
     fail-closed（raise SandboxUnavailable），而不是静默改语义。
2. 为让深层路径可遍历，会对每个放行路径的**祖先目录**加遍历规则：
   位于用户 HOME 子树内的祖先（如 ``~/topics``、``~/topics/A``）只给
   ``file-read-metadata``（stat/路径解析），**不给 read-data**——对目录
   而言 read-data 等价 readdir，否则沙箱能 listdir ``~/topics`` 看到未点名
   的兄弟 topic（M1 泄漏）；系统/临时祖先（``/``、``/private``、``/usr``
   等）保留完整 ``file-read*``，因为 dyld/符号链接解析依赖它们且不属用户
   私有数据。被显式点名的目标子树（wd、只读路径、工具链、临时目录）在
   后续阶段以 ``file-read* (subpath ...)`` 后发射，后匹配生效，因此这些
   目录本身仍可列目录、读文件。残留的已知名字 stat 侧信道是路径型沙箱的
   固有粒度；bwrap 则连祖先目录项都不暴露。
3. 符号链接：Seatbelt 对经符号链接访问的路径，可能按**未解析的原始
   路径**做写检查（实测 ``/tmp/x`` 是 ``/private/tmp/x`` 的符号链接，
   只放行 resolved 路径时 create 仍被拒）。因此每条路径同时放行
   原始拼写与 ``resolve()`` 后的真实拼写及其祖先链。
4. egress 代理闸（``AGENT_STACK_EGRESS_PROXY``）仍是 env 层约束，
   只对守规矩的工具生效；直连 socket 不受 env 约束（与 Linux 同）。

后端不可用（无 sandbox-exec、冒烟失败）或 profile 构造遇到硬错误时，
统一 raise ``SandboxUnavailable``，不返回未隔离 argv。
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


_SANDBOX_MODULE = None


def _bind_sandbox(module) -> None:
    """Bind ``runtime.sandbox`` (called by sandbox.py to avoid import cycles)."""
    global _SANDBOX_MODULE
    _SANDBOX_MODULE = module


def _sandbox_module():
    global _SANDBOX_MODULE
    if _SANDBOX_MODULE is None:
        _SANDBOX_MODULE = sys.modules.get("agent_stack.runtime.sandbox")
    if _SANDBOX_MODULE is None:
        raise RuntimeError(
            "sandbox backend loaded before agent_stack.runtime.sandbox")
    return _SANDBOX_MODULE


#: macOS 自带的 Seatbelt 执行器（任务环境已确认存在）。
SANDBOX_EXEC = "/usr/bin/sandbox-exec"

#:  macOS 最小可见的系统只读根（任务契约指定的必需子集）。
#:  现代 macOS 的 dyld 共享缓存不在 /private/var/db/dyld（该目录可能
#:  不存在），保留规则无害；实际解析由内核完成。
_SYSTEM_READ_ROOTS = (
    "/usr",
    "/System",
    "/Library",
    "/bin",
    "/sbin",
    "/private/etc",
    "/private/var/db/dyld",
    # macOS 的 /bin/sh 经 /var/select/sh 选择到 /bin/bash；只给目录遍历
    # 与符号链接读，目标 /bin/bash 已在 /bin 白名单内。
    "/private/var/select",
)

#: 特殊设备节点（shell/工具常读写 /dev/null、随机源）。
_DEVICE_RW = ("/dev/null", "/dev/zero")
_DEVICE_READ = ("/dev/urandom", "/dev/random")

#: 临时目录根（可写）。/tmp 是 /private/tmp 的符号链接，两个拼写都放。
#: 系统符号链接别名（/var → /private/var、/etc → /private/etc、/tmp →
#: /private/tmp）。只允许读链接本身让内核能解析路径；目标树仍按各自
#: 白名单逐项放行，不扩大可见面。
_SYSTEM_SYMLINK_ROOTS = ("/var", "/etc", "/tmp")

#: 沙箱内统一的 TMPDIR（指向已放行的可写临时根），让 Python tempfile、
#: bash heredoc 等默认写临时目录的工具落到允许的位置。
_DEFAULT_TMPDIR = "/private/tmp"

#: =1 时 overlay 写后丢弃做不到就 fail-closed（而不是只读降级）。
REQUIRE_OVERLAY_DISCARD_ENV = "AGENT_STACK_REQUIRE_OVERLAY_DISCARD"

_PROBE_CACHE: tuple[bool, str] | None = None


# ---------------------------------------------------------------------------
# 后端探测
# ---------------------------------------------------------------------------

def probe(force: bool = False) -> tuple[bool, str]:
    """返回 ``(可用?, 原因)``。原因在不可用时非空、含平台与缺失项。"""
    global _PROBE_CACHE
    if _PROBE_CACHE is not None and not force:
        return _PROBE_CACHE
    exe = shutil.which("sandbox-exec") or (
        SANDBOX_EXEC if os.path.isfile(SANDBOX_EXEC) else None)
    if not exe:
        _PROBE_CACHE = (
            False,
            "macOS Seatbelt 后端不可用：找不到 /usr/bin/sandbox-exec"
            "（或 PATH 中的 sandbox-exec）")
        return _PROBE_CACHE
    # 真实冒烟：最小 profile 跑一个确实存在的系统二进制。注意 macOS 上
    # /bin/true 可能不存在（true 是 shell 内建，实体在 /usr/bin/true），
    # 不能硬编码 /bin/true。
    smoke_exe = next((c for c in ("/usr/bin/true", "/bin/echo",
                                  "/usr/bin/id") if os.path.isfile(c)), None)
    if smoke_exe is None:
        _PROBE_CACHE = (
            False, "macOS Seatbelt 探测失败：找不到可用的冒烟系统二进制")
        return _PROBE_CACHE
    smoke = "(version 1)(allow default)"
    try:
        proc = subprocess.run(
            [exe, "-p", smoke, smoke_exe],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        _PROBE_CACHE = (
            False, f"macOS Seatbelt 探测异常（{type(exc).__name__}: {exc}）")
        return _PROBE_CACHE
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace")[:240]
        _PROBE_CACHE = (
            False, f"macOS Seatbelt 冒烟失败 rc={proc.returncode}: {detail}")
        return _PROBE_CACHE
    _PROBE_CACHE = (True, "")
    return _PROBE_CACHE


def available() -> bool:
    return probe()[0]


# ---------------------------------------------------------------------------
# profile 构造
# ---------------------------------------------------------------------------

def _sb_quote(path: str) -> str:
    """SBPL 字符串转义（反斜杠/双引号）。"""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _expand(path: Path, wd: Path) -> Path:
    """相对路径按 wd 展开（不 resolve），与 sandbox.py 口径一致。"""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = wd / p
    return p


def _spellings(p: Path) -> list[Path]:
    """一条路径的原始拼写 + canonical 拼写（去符号链接）。

    两者都可能需要出现在 profile 里（见模块头关于符号链接的说明）。
    """
    out: list[Path] = []
    try:
        real = p.resolve()
    except OSError:  # noqa: swallow（路径 resolve 失败时退回原始拼写，仅多写一份符号链接拼写，不会放宽访问范围）
        real = p
    for cand in (p, real):
        if cand not in out:
            out.append(cand)
    return out


def _ancestor_literals(p: Path) -> list[Path]:
    """p 的全部祖先目录（不含 p 自身），用于目录遍历。"""
    try:
        parents = list(p.resolve().parents)
    except OSError:  # noqa: swallow（解析失败按字面祖先处理）
        parents = list(p.parents)
    return list(reversed(parents))


def _is_user_home_ancestor(path: str) -> bool:
    """祖先是否位于真实用户 HOME 子树内（需要收敛 listdir 可见性）。

    同时比对原始拼写与 resolve 拼写，覆盖 ``$HOME`` 经符号链接到达的情况。
    HOME 本身（真实 $HOME 目录）也算；根目录 ``/`` 不算（系统遍历需要）。
    """
    home = os.environ.get("HOME") or ""
    if not home or home == "/":
        return False
    candidates = [Path(home)]
    try:
        candidates.append(Path(home).resolve())
    except OSError:  # noqa: swallow（HOME 解析失败就只用字面）
        pass
    target = Path(path)
    spellings = [target]
    try:
        spellings.append(target.resolve())
    except OSError:  # noqa: swallow（目标不存在时按字面前缀判断）
        pass
    for hp in candidates:
        hp_str = str(hp).rstrip(os.sep)
        for tp in spellings:
            ts = str(tp).rstrip(os.sep)
            if ts == hp_str or ts.startswith(hp_str + os.sep):
                return True
    return False


class _ProfileBuilder:
    """按 bwrap 挂载顺序分阶段收集规则并生成 SBPL 文本。

    本机实测（macOS Seatbelt）：同一操作的规则**按文本出现顺序、最后一条
    匹配生效**（并非纯路径具体度优先）；因此必须像 bwrap 的挂载顺序一样
    排列，后挂的可写绑定才能覆盖先挂的只读/父目录写：

        0. 祖先目录遍历 literal + 系统/临时/wd 地基（读+写）
        1. 只读树 / overlay 树：读 allow + 写 deny（覆盖地基写）
        2. 显式可写（writable_files/paths/tmpfs/pydeps）：读+写 allow
           （覆盖第 1 阶段的只读 deny，等价 bwrap 后挂可写绑定）
        3. hide 密钥分区：读+写 deny（最后，最强，等价 hide tmpfs/盖文件）

    每条路径同时给原始拼写与 resolve 拼写，并补全部祖先 literal（符号
    链接路径与目录遍历，见模块头）。
    """

    def __init__(self) -> None:
        self._literals: set[str] = set()
        self._p0_read: list[str] = []
        self._p0_write: list[str] = []
        self._p1_read: list[str] = []
        self._p1_deny_write: list[str] = []
        self._p2_read: list[str] = []
        self._p2_write: list[str] = []
        self._p3_deny_read: list[str] = []
        self._p3_deny_write: list[str] = []
        self._seen: dict[str, set[str]] = {
            "r0": set(), "w0": set(), "r1": set(), "dw1": set(),
            "r2": set(), "w2": set(), "dr3": set(), "dw3": set(),
        }

    # -- 路径展开 ---------------------------------------------------------
    def _spellings(self, p: Path) -> list[str]:
        return [str(x) for x in _spellings(p)]

    def _ancestors(self, p: Path) -> None:
        for spelling in _spellings(p):
            for anc in _ancestor_literals(Path(spelling)):
                self._literals.add(str(anc))

    def _push(self, bucket: list[str], seen_key: str, values: list[str]) -> None:
        seen = self._seen[seen_key]
        for v in values:
            if v not in seen:
                seen.add(v)
                bucket.append(v)

    # -- 阶段 API ---------------------------------------------------------
    def add_base_read(self, p: Path) -> None:
        """阶段 0：地基只读（系统根、工具链闭包、临时目录读）。"""
        self._ancestors(p)
        self._push(self._p0_read, "r0", self._spellings(p))

    def add_symlink_alias(self, p: str) -> None:
        """只放行符号链接本身的读取（祖先遍历），不放开目标子树。"""
        self._literals.add(str(p))

    def add_base_write(self, p: Path) -> None:
        """阶段 0：地基可写（临时目录、默认可写 wd）。"""
        self._ancestors(p)
        vals = self._spellings(p)
        self._push(self._p0_read, "r0", vals)
        self._push(self._p0_write, "w0", vals)

    def add_readonly(self, p: Path) -> None:
        """阶段 1：只读树（read_only/overlay/.git）。

        给读并显式 deny 写；它晚于地基写，因此能盖住 wd/tmp 的递归写。
        阶段 2 的显式可写子树晚于本阶段，仍可覆盖（本机实测）。
        """
        self._ancestors(p)
        vals = self._spellings(p)
        self._push(self._p1_read, "r1", vals)
        self._push(self._p1_deny_write, "dw1", vals)

    def add_writable(self, p: Path) -> None:
        """阶段 2：显式可写（writable_files/paths/tmpfs/pydeps）。"""
        self._ancestors(p)
        vals = self._spellings(p)
        self._push(self._p2_read, "r2", vals)
        self._push(self._p2_write, "w2", vals)

    def add_hide(self, p: Path) -> None:
        """阶段 3：树内隐藏分区（密钥/其它 profile），读+写都 deny。"""
        self._ancestors(p)
        vals = self._spellings(p)
        self._push(self._p3_deny_read, "dr3", vals)
        self._push(self._p3_deny_write, "dw3", vals)

    # 兼容旧调用名（语义映射到对应阶段）。
    def add_read(self, p: Path) -> None:
        self.add_base_read(p)

    def add_write(self, p: Path) -> None:
        self.add_writable(p)

    def add_deny_read(self, p: Path) -> None:
        self.add_hide(p)

    def add_deny_write(self, p: Path) -> None:
        # 单独的写 deny（如 .git）放在阶段 1；hide 才用阶段 3 双 deny。
        self.add_readonly(p)

    # -- 生成 -------------------------------------------------------------
    def build(self, *, allow_network: bool) -> str:
        lines = [
            "(version 1)",
            "(deny default)",
            # 进程/系统调用/mach/IPC：Python 与常规命令启动所需。
            "(allow process*)",
            "(allow sysctl*)",
            "(allow mach*)",
            "(allow ipc*)",
        ]
        # default-deny 已默认禁网；允许联网时必须显式 allow network*，
        # 否则即便不写 deny network，网络仍是关的。
        lines.append("(allow network*)" if allow_network
                     else "(deny network*)")

        # 祖先目录的遍历权限分两类：
        # - 用户 HOME 子树内的祖先（如 ~/topics、~/topics/A）只给
        #   file-read-metadata（stat/路径解析），**不给 read-data**：
        #   对目录而言 read-data 等价 readdir（列目录项），否则沙箱能
        #   listdir ~/topics 看到未点名的兄弟 topic（M1 泄漏）。
        # - 系统/临时祖先（/、/private、/usr、/private/var 等）保留
        #   file-read* literal：dyld/符号链接解析需要其目录读，且它们
        #   不是用户私有数据树。
        # 被显式点名的目标子树（wd、只读路径、工具链、临时目录）在后面的
        # 阶段以 file-read* subpath 发射，后匹配生效，因此这些目录本身
        # 仍可列目录、读文件；即使它位于 HOME 下也不被祖先 metadata 限制。
        # 残留侧信道：对已知名字的 stat（metadata）仍可成功，这是路径型
        # 沙箱为深层遍历付出的固有代价；文件内容与目录枚举均被挡住。
        for d in sorted(self._literals):
            if _is_user_home_ancestor(d):
                lines.append(
                    f"(allow file-read-metadata (literal {_sb_quote(d)}))")
            else:
                lines.append(
                    f"(allow file-read* (literal {_sb_quote(d)}))")

        def read_block(paths: list[str]) -> None:
            for p in paths:
                lines.append(
                    f"(allow file-read* (subpath {_sb_quote(p)}))")

        def write_block(paths: list[str]) -> None:
            for p in paths:
                # 可写根同时给读（写已存在文件通常需要读/元数据）。
                lines.append(
                    f"(allow file-read* (subpath {_sb_quote(p)}))")
                lines.append(
                    f"(allow file-write* (subpath {_sb_quote(p)}))")

        def deny_write_block(paths: list[str]) -> None:
            for p in paths:
                lines.append(
                    f"(deny file-write* (subpath {_sb_quote(p)}))")

        def deny_read_block(paths: list[str]) -> None:
            for p in paths:
                lines.append(
                    f"(deny file-read* (subpath {_sb_quote(p)}))")

        # 阶段 0：地基。
        read_block(self._p0_read)
        write_block(self._p0_write)
        # 阶段 1：只读树（先读后 deny-write；deny 在地基写之后）。
        read_block(self._p1_read)
        deny_write_block(self._p1_deny_write)
        # 阶段 2：显式可写（后挂，覆盖阶段 1）。
        write_block(self._p2_write)
        # 阶段 3：hide 密钥分区（最后，读/写 deny 最强）。
        deny_read_block(self._p3_deny_read)
        deny_write_block(self._p3_deny_write)
        return "\n".join(lines) + "\n"


def _system_and_python_roots() -> list[Path]:
    """系统只读根 + 当前解释器前缀（含 base_prefix / executable 目录）。"""
    roots = [Path(p) for p in _SYSTEM_READ_ROOTS]
    for raw in (sys.prefix, getattr(sys, "base_prefix", sys.prefix),
                sys.executable and str(Path(sys.executable).parent)):
        if raw:
            roots.append(Path(raw))
    return roots


def _temp_roots(extra: tuple[Path, ...] = ()) -> list[Path]:
    """当前会话可写临时根：只给显式传入的会话私有目录。

    不能把宿主 ``/tmp`` / ``$TMPDIR`` 整棵放开：那会让工作区外的兄弟
    临时目录（测试夹具、其它应用的临时密钥）在沙箱里可读可写，与 bwrap
    的私有 ``/tmp`` 语义相反。每次包装创建/复用一个按 wd 隔离的空目录，
    ``TMPDIR`` 指到那里；需要访问宿主临时文件时由调用方显式塞进
    ``read_only_paths`` / ``writable_paths``。
    """
    return [Path(p) for p in extra]


def _session_tmp_root(wd: Path) -> Path:
    """按工作区派生一个会话私有临时目录（0700，仅本会话 profile 放行）。"""
    base = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    digest = hashlib.sha256(str(wd).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    root = base / f"agent-stack-sbx-{digest}"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _pydeps_env_and_paths(
        SB, wd: Path, pydeps_key: str, writable_pydeps: bool,
        env: dict[str, str] | None,
        read_only_paths: tuple[Path, ...]) -> tuple[dict[str, str],
                                                     Path | None,
                                                     Path | None]:
    """准备隔离 pydeps，返回 (env 覆盖, pydeps 目录, bootstrap 目录)。

    env 覆盖由 sandbox._pydeps_env_args 的 ``--setenv`` token 解析而来，
    与 Linux 口径逐值一致（PYTHONPATH/PYDEPS/PIP_*）。
    """
    prepared = SB._prepare_pydeps(
        wd, pydeps_key, create=writable_pydeps)
    if prepared is None:
        return {}, None, None
    pydeps, bootstrap = prepared
    tokens = SB._pydeps_env_args(
        pydeps, bootstrap, wd,
        str((env or {}).get("PYTHONPATH") or ""),
        visible_roots=tuple(Path(p) for p in read_only_paths),
        writable=writable_pydeps)
    values: dict[str, str] = {}
    for i, tok in enumerate(tokens):
        if tok == "--setenv" and i + 2 < len(tokens):
            values[tokens[i + 1]] = tokens[i + 2]
    return values, pydeps, bootstrap


def _egress_env(SB, allow_network: bool) -> dict[str, str]:
    """复用 Linux 的 egress 代理闸（可能 raise SandboxUnavailable）。"""
    tokens, _warn = SB._egress_env_args(allow_network)
    values: dict[str, str] = {}
    for i, tok in enumerate(tokens):
        if tok == "--setenv" and i + 2 < len(tokens):
            values[tokens[i + 1]] = tokens[i + 2]
    return values


def _add_base_paths(b: "_ProfileBuilder",
                    extra_tmp: tuple[Path, ...] = ()) -> None:
    """系统只读根、设备节点、临时可写根（三后端共用的地基）。"""
    for root in _system_and_python_roots():
        b.add_base_read(root)
    for alias in _SYSTEM_SYMLINK_ROOTS:
        if os.path.islink(alias):
            b.add_symlink_alias(alias)
    for dev in _DEVICE_READ:
        b.add_base_read(Path(dev))
    for dev in _DEVICE_RW:
        b.add_base_write(Path(dev))
    for t in _temp_roots(extra_tmp):
        b.add_base_read(t)
        b.add_base_write(t)


def _ensure_tmpdir_and_path(env: dict[str, str],
                            tmp_roots: list[Path]) -> None:
    """补齐 TMPDIR 与当前解释器 bin 目录（就地修改 env）。

    - TMPDIR 未被调用方显式声明时，指向已放行的可写临时根，避免
      Python/bash 回退到未放行路径或把临时文件写到 wd 外。
    - 把 ``sys.executable`` 所在 bin 与 ``sys.prefix/bin`` 前置到 PATH：
      保证裸 ``python3``/``pip`` 解析到已放行的同一解释器（本机非交互
      shell 可能未激活 conda，否则会落到 xcode-select 占位 shim）。
      这两个目录本就在 Python 前缀只读白名单内，不扩大可见面。
    """
    if not env.get("TMPDIR"):
        for cand in tmp_roots:
            if cand.exists():
                env["TMPDIR"] = str(cand)
                break
        else:
            env["TMPDIR"] = _DEFAULT_TMPDIR
    bin_dirs = [
        str(Path(sys.executable).parent),
        str(Path(sys.prefix) / "bin"),
    ]
    current = [e for e in env.get("PATH", "").split(os.pathsep) if e]
    for d in reversed(bin_dirs):
        if d and d not in current:
            current.insert(0, d)
    if current:
        env["PATH"] = os.pathsep.join(current)


def _build_env(SB, env: dict[str, str] | None, home: str,
               pydeps_env: dict[str, str], egress_env: dict[str, str],
               tmp_roots: list[Path] | None = None) -> dict[str, str]:
    cleaned = SB.safe_env_dict(env, home=home)
    # pydeps / egress 的 setenv 后写覆盖（与 bwrap 顺序一致）。
    cleaned.update(pydeps_env)
    cleaned.update(egress_env)
    if tmp_roots is not None:
        _ensure_tmpdir_and_path(cleaned, tmp_roots)
    return cleaned


def _chdir_inner(wd: Path, argv: list[str]) -> list[str]:
    """在沙箱内先 cd 到 wd 再 exec 原 argv（等价 bwrap --chdir）。

    用位置参数传递，避免把 wd/argv 拼进 shell 字符串造成注入。
    """
    return [
        "/bin/sh", "-c",
        'cd "$1" && shift && exec "$@"',
        "sh", str(wd), *[str(a) for a in argv],
    ]


def _outer_argv(profile: str, env: dict[str, str], inner: list[str],
                sandbox_exe: str) -> list[str]:
    """`/usr/bin/env -i KEY=VAL ... sandbox-exec -p <profile> <inner>`。"""
    assignments = [f"{k}={v}" for k, v in sorted(env.items())]
    return ["/usr/bin/env", "-i", *assignments,
            sandbox_exe, "-p", profile, *inner]


def _ensure_sandbox_exe() -> str:
    exe = shutil.which("sandbox-exec") or (
        SANDBOX_EXEC if os.path.isfile(SANDBOX_EXEC) else None)
    if not exe:
        raise _sandbox_module().SandboxUnavailable(
            "macOS Seatbelt 不可用：缺少 sandbox-exec，拒绝返回未隔离 argv")
    return exe


def _ensure_backend() -> str:
    """macOS 包装前的统一准入：二进制存在且冒烟通过，否则 fail-closed。

    成功结果由 :func:`probe` 缓存，避免每条命令都起一次冒烟进程。
    """
    exe = _ensure_sandbox_exe()
    ok, reason = probe()
    if not ok:
        raise _sandbox_module().SandboxUnavailable(
            f"macOS Seatbelt 后端不可用，拒绝返回未隔离 argv：{reason}")
    return exe


def _home_for(SB, strict: bool) -> str:
    host_home = os.environ.get("HOME") or ""
    if strict and host_home and host_home != "/":
        return host_home
    return SB.SANDBOX_HOME


def _add_wd_and_git(b: _ProfileBuilder, wd: Path, writable_wd: bool) -> None:
    if writable_wd:
        # 阶段 0 可写 wd；.git 在阶段 1 只读 deny，晚于 wd 写 allow。
        b.add_base_write(wd)
        git = wd / ".git"
        if git.exists():
            # .git 即使 wd 可写也只读：防 verify/模型命令给宿主 git 埋
            # hook/config 逃逸（与 bwrap ro-bind .git 同口径）。
            b.add_readonly(git)
    else:
        # 只读 wd：阶段 1（读 + deny 写）。
        b.add_readonly(wd)


# ---------------------------------------------------------------------------
# 公共后端函数（签名对齐 contracts.md A 节）
# ---------------------------------------------------------------------------

def _prepare_interp_shims(SB, cmd: str) -> tuple[str, Path | None]:
    """在宿主上准备 python/pytest 解释器名 shim，并返回 (cmd, shim_dir)。

    Linux bwrap 的 ``_with_interp_shims`` 把 mkdir/ln/printf 拼进命令里，
    由沙箱里的 shell 写 ``/tmp/.agent-stack-interp-shims``。Seatbelt 的
    最小可见 profile 不再放开宿主整个 ``/tmp``（否则邻居临时文件可见），
    所以 shim 必须在受控的宿主侧创建，沙箱只以只读方式引用该目录，
    PATH 在 env 里追加，不把写入脚本带进沙箱。
    """
    if not SB._INTERP_WORD.search(cmd or ""):
        return cmd, None
    if os.name == "nt":
        return cmd, None
    py3 = shutil.which("python3")
    if not py3:
        return cmd, None
    need_python = not shutil.which("python")
    need_pytest = not shutil.which("pytest")
    if not need_python and not need_pytest:
        return cmd, None
    d = Path("/tmp/.agent-stack-interp-shims")
    try:
        d.mkdir(parents=True, exist_ok=True)
        if need_python:
            link = d / "python"
            if not link.exists() and not link.is_symlink():
                link.symlink_to(py3)
        if need_pytest:
            shim = d / "pytest"
            body = f"#!/bin/sh\nexec {shlex.quote(py3)} -m pytest \"$@\"\n"
            if not shim.exists() or shim.read_text(encoding="utf-8") != body:
                shim.write_text(body, encoding="utf-8")
                shim.chmod(0o755)
    except OSError:  # noqa: swallow（建不出 shim 就退回原 cmd，解释器名可能找不到但不放开 /tmp）
        return cmd, None
    return cmd, d


def wrap_shell(cmd: str, wd: Path, writable_wd: bool = True, *,
               read_only_paths: tuple[Path, ...] = (),
               allow_network: bool = False,
               env: dict[str, str] | None = None,
               pydeps_key: str = "") -> tuple[list[str], str]:
    """把一条 shell 命令包成 macOS Seatbelt argv。"""
    SB = _sandbox_module()

    exe = _ensure_backend()
    wd = Path(wd).expanduser().resolve()
    if not wd.is_dir():
        raise ValueError(f"沙箱工作目录不存在：{wd}")
    SB._reject_root_path(wd, "wd")

    # 与 bwrap 一致的解释器 shim（python/pytest 补名）：宿主侧准备，
    # 沙箱只读引用，不放开宿主 /tmp 整棵树。
    cmd, shim_dir = _prepare_interp_shims(SB, cmd)

    home = _home_for(SB, strict=False)
    if home == SB.SANDBOX_HOME:
        try:
            Path(home).mkdir(parents=True, exist_ok=True)
        except OSError:  # noqa: swallow（建不出 HOME 就让它读失败，不放宽）
            pass

    b = _ProfileBuilder()
    session_tmp = _session_tmp_root(wd)
    tmp_roots = _temp_roots((session_tmp,))
    _add_base_paths(b, (session_tmp,))
    if shim_dir is not None:
        b.add_readonly(shim_dir)
    _add_wd_and_git(b, wd, writable_wd)
    ro_resolved: list[Path] = []
    for raw in read_only_paths:
        p = _expand(Path(raw), wd)
        resolved = SB._reject_root_path(p, "read_only_paths")
        if not p.exists():
            raise ValueError(f"沙箱只读路径不存在：{p}")
        ro_resolved.append(resolved)
        b.add_readonly(resolved)

    pydeps_env, _pydeps, bootstrap = _pydeps_env_and_paths(
        SB, wd, pydeps_key, writable_pydeps=writable_wd, env=env,
        read_only_paths=tuple(ro_resolved))
    if _pydeps is not None:
        b.add_readonly(bootstrap)
        if writable_wd:
            b.add_writable(_pydeps)
        else:
            b.add_readonly(_pydeps)

    egress_env = _egress_env(SB, allow_network)
    safe_env = _build_env(SB, env, home, pydeps_env, egress_env, tmp_roots)
    if shim_dir is not None:
        path = safe_env.get("PATH", "")
        safe_env["PATH"] = (path + os.pathsep + str(shim_dir)).strip(os.pathsep)

    inner = _chdir_inner(wd, ["/bin/sh", "-c", cmd])
    profile = b.build(allow_network=allow_network)
    argv = _outer_argv(profile, safe_env, inner, exe)

    warns: list[str] = []
    if egress_env:
        # egress 代理闸的提示在 note 里保留（与 Linux 一致）。
        pass
    note = "Seatbelt 已隔离（最小可见）"
    if not allow_network:
        note += "；网络已拒绝（deny network*）"
    return argv, note


def wrap_argv(argv: list[str], wd: Path, *,
              writable_wd: bool = True,
              read_only_paths: tuple[Path, ...] = (),
              writable_files: tuple[Path, ...] = (),
              tmpfs_paths: tuple[Path, ...] = (),
              toolchain_paths: tuple[Path, ...] = (),
              strict: bool = False,
              writable_pydeps: bool = False,
              allow_network: bool = True,
              env: dict[str, str] | None = None,
              pydeps_key: str = "") -> tuple[list[str], str]:
    """把一个进程 argv 包成 macOS Seatbelt argv。

    strict=True（Quad）时先做后端准入；工具链闭包、profile 分区、
    pydeps、网络与 env 口径与 Linux ``wrap_argv_bwrap`` 对齐。
    """
    SB = _sandbox_module()

    if not argv:
        raise ValueError("argv 不能为空")
    exe = _ensure_backend()
    wd = Path(wd).expanduser().resolve()
    if not wd.is_dir():
        raise ValueError(f"沙箱工作目录不存在：{wd}")
    SB._reject_root_path(wd, "wd")

    if strict:
        # 三平台统一准入；Seatbelt 探测失败即 fail-closed。
        ok, reason = probe()
        if not ok:
            raise SB.SandboxUnavailable(
                f"Quad 隔离不可用（macOS Seatbelt）：{reason}")

    home = _home_for(SB, strict)
    if home == SB.SANDBOX_HOME:
        try:
            Path(home).mkdir(parents=True, exist_ok=True)
        except OSError:  # noqa: swallow（统一 HOME 建不出时不放宽 profile；沙箱内访问该路径会按 default-deny 失败，属于 fail-closed）
            pass

    # 硬边界校验（与 Linux 同一套根/HOME/密钥拒绝）。
    for path in (*read_only_paths, *tmpfs_paths, *toolchain_paths):
        SB._reject_root_path(Path(path), "read_only/tmpfs/toolchain_paths")

    b = _ProfileBuilder()
    session_tmp = _session_tmp_root(wd)
    tmp_roots = _temp_roots((session_tmp,))
    _add_base_paths(b, (session_tmp,))
    _add_wd_and_git(b, wd, writable_wd)

    warnings: list[str] = []

    # 工具链闭包（仅 strict，与 Linux 一致）。
    if strict:
        closure, closure_warn = SB._strict_toolchain_closure(
            [str(x) for x in argv], wd, tuple(toolchain_paths))
        warnings += closure_warn
        for _dst, src in closure:
            b.add_base_read(src)

    # 显式只读路径（不存在即硬错误，与 bwrap 一致）。
    ro_resolved: list[Path] = []
    for raw in read_only_paths:
        p = _expand(Path(raw), wd)
        if not p.exists():
            raise ValueError(f"沙箱只读路径不存在：{p}")
        resolved = p.resolve()
        ro_resolved.append(resolved)
        b.add_readonly(resolved)

    # tmpfs_paths：macOS 无 tmpfs，按可写运行时目录放行（不保证清空）。
    for raw in tmpfs_paths:
        p = _expand(Path(raw), wd)
        if not p.is_dir():
            raise ValueError(f"沙箱临时目录不存在：{p}")
        b.add_writable(p)

    # 可写文件：必须是普通文件、非符号链接（与 bwrap 一致）。
    for raw in writable_files:
        p = _expand(Path(raw), wd)
        if p.is_symlink() or not p.is_file():
            raise SB.SandboxUnavailable(f"Quad 可写文件不是普通文件：{p}")
        b.add_writable(p)

    # 隔离 pydeps。
    pydeps_env, _pydeps, bootstrap = _pydeps_env_and_paths(
        SB, wd, pydeps_key, writable_pydeps=writable_pydeps, env=env,
        read_only_paths=tuple(ro_resolved))
    if _pydeps is not None:
        b.add_readonly(bootstrap)
        if writable_pydeps:
            b.add_writable(_pydeps)
        else:
            b.add_readonly(_pydeps)

    egress_env = _egress_env(SB, allow_network)
    safe_env = _build_env(SB, env, home, pydeps_env, egress_env, tmp_roots)

    inner = _chdir_inner(wd, [str(x) for x in argv])
    profile = b.build(allow_network=allow_network)
    out = _outer_argv(profile, safe_env, inner, exe)

    note = "Seatbelt 已隔离"
    if strict:
        note = "Seatbelt 已隔离（strict 最小可见）"
        if warnings:
            SB._emit_strict_degraded(warnings)
            note += ("（降级：" + "；".join(warnings)
                     + "；仍最小可见，未回退全盘）")
    if not allow_network:
        note += "；网络已拒绝（deny network*）"
    return out, note


def wrap_overlay(argv: list[str], *, wd: Path,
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
    """macOS overlay 会话包装。

    overlay 写后丢弃在 Seatbelt 下无法透明实现：默认把 overlay 树降级为
    只读（写被拒）并留 ``sandbox.overlay.degraded``；真正可写的状态子树
    由 ``writable_paths`` 显式放行；``hide_paths`` 在已放行树内显式 deny。
    显式 ``enabled=False`` 与 Linux 一样原样返回 inner 并留痕。
    """
    SB = _sandbox_module()

    if not argv:
        raise ValueError("argv 不能为空")
    inner = [str(x) for x in argv]
    wd = Path(wd).expanduser()

    if not enabled:
        reasons = [f"{label} 会话未隔离：沙箱被显式关闭（enabled=False）"]
        SB.emit_degraded("sandbox.overlay.degraded", reasons,
                         fallback="unsandboxed-explicit")
        return inner, f"未隔离（降级：沙箱被显式关闭；{label} 会话裸跑）"

    exe = _ensure_backend()
    wd = wd.resolve()
    if not wd.is_dir():
        raise ValueError(f"沙箱工作目录不存在：{wd}")

    SB._reject_root_path(wd, "wd")
    warnings: list[str] = []

    # 与 Linux 同一套命名路径 canonicalize/硬边界/符号链接检查。
    overlays = SB._overlay_named_paths(
        overlay_paths, wd, "overlay_paths", warnings)
    read_only = SB._overlay_named_paths(
        read_only_paths, wd, "read_only_paths", warnings)
    writable = SB._overlay_named_paths(
        writable_paths, wd, "writable_paths", warnings, writable=True)

    if overlays:
        if os.environ.get(REQUIRE_OVERLAY_DISCARD_ENV) == "1":
            raise SB.SandboxUnavailable(
                f"{label}：macOS Seatbelt 不支持 overlay 写后丢弃，"
                f"且 {REQUIRE_OVERLAY_DISCARD_ENV}=1 要求真实丢弃，"
                f"拒绝以只读/写原目录方式继续（overlay={overlay_paths}）")
        warnings.append(
            "macOS Seatbelt 不支持 overlay 写后丢弃（无 bind/overlay 挂载）："
            "overlay 树降级为只读，写入被拒；需持久化的状态请放入 "
            "writable_paths。")

    home = os.environ.get("HOME") or SB.SANDBOX_HOME
    if home == SB.SANDBOX_HOME:
        try:
            Path(home).mkdir(parents=True, exist_ok=True)
        except OSError:  # noqa: swallow（统一 HOME 建不出时不放宽 profile；沙箱内访问该路径会按 default-deny 失败，属于 fail-closed）
            pass

    b = _ProfileBuilder()
    session_tmp = _session_tmp_root(wd)
    tmp_roots = _temp_roots((session_tmp,))
    _add_base_paths(b, (session_tmp,))
    # overlay 会话默认把工作树当只读（写后丢弃语义在 macOS 降级为只读）。
    b.add_readonly(wd)

    # 工具链闭包（argv[0] 二进制/符号链接/venv/shebang）。
    closure, closure_warnings = SB._toolchain_closure(inner, wd)
    warnings += closure_warnings
    for _dst, src in closure:
        b.add_base_read(src)

    # overlay 与只读树：阶段 1 只读；writable 树：阶段 2 可写（后挂，
    # 子路径/同路径覆盖父只读）。dst（逻辑拼写）与 src（canonical）都放，
    # 覆盖经符号链接的访问。
    for dst, src in overlays:
        b.add_readonly(dst)
        b.add_readonly(src)
    for dst, src in read_only:
        b.add_readonly(dst)
        b.add_readonly(src)
    for dst, src in writable:
        b.add_writable(dst)
        b.add_writable(src)

    # 树内密钥分区/其它 profile：阶段 3 显式 deny 读写（最后，最强）。
    for raw in hide_paths:
        p = _expand(Path(raw), wd)
        b.add_hide(p)

    # 隔离 pydeps。
    pydeps_env: dict[str, str] = {}
    if pydeps:
        prepared = SB._prepare_overlay_pydeps(
            pydeps=True, pydeps_key=pydeps_key,
            writable_pydeps=writable_pydeps, wd=wd, warnings=warnings)
        if prepared is not None:
            pydeps_dir, bootstrap = prepared
            b.add_readonly(bootstrap)
            if writable_pydeps:
                b.add_writable(pydeps_dir)
            else:
                b.add_readonly(pydeps_dir)
            tokens = SB._overlay_pydeps_args(
                prepared, writable_pydeps, env, wd, read_only)
            for i, tok in enumerate(tokens):
                if tok == "--setenv" and i + 2 < len(tokens):
                    pydeps_env[tokens[i + 1]] = tokens[i + 2]

    egress_env = _egress_env(SB, allow_network)
    safe_env = _build_env(SB, env, home, pydeps_env, egress_env, tmp_roots)

    inner_cmd = _chdir_inner(wd, inner)
    profile = b.build(allow_network=allow_network)
    out = _outer_argv(profile, safe_env, inner_cmd, exe)

    note = "Seatbelt 已隔离（overlay 最小可见）"
    if warnings:
        SB.emit_degraded("sandbox.overlay.degraded", warnings,
                         fallback="readonly-overlay")
        note += ("（降级：" + "；".join(warnings) + "）")
    if not allow_network:
        note += "；网络已拒绝（deny network*）"
    return out, note
