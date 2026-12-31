"""Windows AppContainer + Job Object sandbox backend.

本模块只在 ``sys.platform == "win32"`` 时加载 Win32 API。macOS/Linux 上
``probe()`` 必须返回不可用原因，``wrap_*`` 必须延迟导入
``SandboxUnavailable`` 并 fail-closed，不能退回裸执行。

设计边界（2026-12-30）：

* AppContainer 每次使用唯一 profile，SID 只通过精确 DACL ACE 授权；
  不使用 Everyone / Users / Authenticated Users 等宽 SID。
* 默认不添加任何 network capability；``allow_network=True`` 才添加
  ``internetClient``，并可选添加 ``privateNetworkClientServer``。
* Windows 没有 Linux bind mount / tmpfs / overlayfs。对于已存在的非空
  tmpfs/overlay 源树，本实现不删除、不重命名宿主目录；overlay 采用
  每会话完整复制 + argv/cwd 路径改写，写入只落在副本。无法透明改写的
  动态路径仍受原目录 ACL 约束（默认不可写），这是明确的语义边界。
* 启动器由父进程以普通进程启动；Job Object 的
  ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` 保证 launcher 被 kill 时子进程树
  一并终止。
"""

from __future__ import annotations

import base64
import zlib
import json
import ntpath
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any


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

#: Win32 常量、共享异常与纯函数已下沉到叶模块 ``sandbox_winapi``（后端与
#: launcher 共同向上引用它，消除二者间的模块级导入环）。此处按原名再导出保面；
#: 引用面在本模块、测试与历史调用方，剪名要先迁调用方。
from .sandbox_winapi import (  # noqa: F401 再导出保面（同模块/测试按原名引用）
    ANCESTOR_TRAVERSE_MASK,
    CONTAINER_INHERIT_ACE,
    CREATE_SUSPENDED,
    CREATE_UNICODE_ENVIRONMENT,
    DACL_SECURITY_INFORMATION,
    DELETE,
    DENY_ACCESS,
    EXTENDED_STARTUPINFO_PRESENT,
    FILE_APPEND_DATA,
    FILE_DELETE_CHILD,
    FILE_EXECUTE,
    FILE_FULL_ACCESS,
    FILE_MODIFY_ACCESS,
    FILE_READ_ATTRIBUTES,
    FILE_READ_DATA,
    FILE_READ_EA,
    FILE_READ_EXECUTE,
    FILE_WRITE_ATTRIBUTES,
    FILE_WRITE_DATA,
    FILE_WRITE_EA,
    FILE_WRITE_SPECIFIC,
    FULL_GRANT_MASK,
    GENERIC_ALL,
    GENERIC_EXECUTE,
    GENERIC_READ,
    GENERIC_WRITE,
    GRANT_ACCESS,
    INTERNET_CLIENT_SID,
    JOB_OBJECT_LIMIT_ACTIVE_PROCESS,
    JOB_OBJECT_LIMIT_JOB_MEMORY,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    JOB_OBJECT_LIMIT_PROCESS_MEMORY,
    NO_INHERITANCE,
    OBJECT_INHERIT_ACE,
    PRIVATE_NETWORK_CLIENT_SERVER_SID,
    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
    READ_CONTROL,
    READ_GRANT_MASK,
    REVOKE_ACCESS,
    SE_FILE_OBJECT,
    SYNCHRONIZE,
    TRUSTEE_IS_SID,
    TRUSTEE_IS_UNKNOWN,
    WRITE_DAC,
    WRITE_DENY_MASK,
    WRITE_GRANT_MASK,
    WRITE_OWNER,
    _HOME_ENV_KEYS,
    _SYSTEM_ENV_KEYS,
    WindowsSandboxError,
    build_child_env,
    clean_windows_path,
    decode_spec,
    map_cwd,
    path_key,
    rewrite_argv_for_mappings,
    rewrite_path_prefix,
    validate_env,
)
from .sandbox_env import _SAFE_ENV_KEYS  # noqa: F401 再导出保面（同模块/测试按原名引用）

#: 仅本模块使用的 profile/敏感路径判定常量（launcher 不引用，不入叶模块）。
_SENSITIVE_COMPONENTS = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
}

_PROFILE_NAME_RE = re.compile(r"^[-_. A-Za-z0-9]{3,64}$")
_PROFILE_PREFIX = "AgentStackSandbox-"


# ---------------------------------------------------------------------------
# 纯路径/规格函数（macOS 本地也可测试）
# ---------------------------------------------------------------------------

def profile_name(session_id: str | None = None) -> str:
    """生成满足 CreateAppContainerProfile 限制的唯一 profile 名。"""
    sid = (session_id or uuid.uuid4().hex).replace("-", "")
    name = f"{_PROFILE_PREFIX}{sid}"
    if len(name) > 64 or not _PROFILE_NAME_RE.fullmatch(name):
        raise ValueError(f"非法 AppContainer profile 名：{name!r}")
    return name


def new_session_id() -> str:
    return uuid.uuid4().hex


def normalize_windows_path(raw: str | os.PathLike[str], wd: str | None = None) -> str:
    """按 Windows 语义绝对化、规范化路径；不要求路径存在。"""
    text = os.fspath(raw)
    if not text:
        raise ValueError("空路径")
    text = text.replace("/", "\\")
    # Python 3.13+ 的 ntpath.isabs 不再把单反斜杠开头（root-relative，如
    # `\Users\x`，或 POSIX 路径转换结果 `\var\folders`）视为绝对路径；
    # 旧语义（3.10–3.12）不要求这类路径带 wd，这里保持同一口径。
    if ntpath.isabs(text) or text.startswith("\\"):
        normalized = ntpath.normpath(text)
    else:
        if not wd:
            raise ValueError(f"相对路径缺少 wd：{raw}")
        base = str(wd).replace("/", "\\")
        normalized = ntpath.normpath(ntpath.join(base, text))
    # ntpath.normpath 会去掉尾部反斜杠，但保留盘符根。
    return normalized


def is_within_path(child: str, parent: str) -> bool:
    """Windows 路径前缀包含判断（大小写/分隔符不敏感，要求边界完整）。"""
    child_key = path_key(ntpath.normpath(child))
    parent_key = path_key(ntpath.normpath(parent)).rstrip("\\")
    if not parent_key:
        return False
    if child_key == parent_key:
        return True
    return child_key.startswith(parent_key + "\\")


def is_drive_root(path: str) -> bool:
    """判断 ``C:\\`` / UNC share root / 裸根 ``\\``（Windows 的 Path('/')）。"""
    p = ntpath.normpath(path)
    if p in ("\\", "/", "\\/"):
        return True
    if ntpath.dirname(p) == p:
        return True
    drive, tail = ntpath.splitdrive(p)
    return bool(drive) and tail in ("", "\\")


def path_components(path: str) -> tuple[str, ...]:
    parts: list[str] = []
    drive, tail = ntpath.splitdrive(path)
    if drive:
        parts.append(drive.rstrip("\\"))
    parts.extend(part for part in re.split(r"[\\/]+", tail) if part and part != ".")
    return tuple(parts)


def is_sensitive_path(path: str) -> bool:
    parts = path_components(path)
    if any(part in _SENSITIVE_COMPONENTS for part in parts):
        return True
    lowered = [p.lower() for p in parts]
    if any(lowered[i:i + 2] == ("config", "private")
           for i in range(len(lowered) - 1)):
        return True
    return False


def validate_named_path(raw: str, wd: str | None, what: str) -> str:
    """规范化并拒绝盘符根、宿主 HOME 本身、密钥分区等过宽授权。"""
    path = normalize_windows_path(raw, wd)
    if is_drive_root(path):
        raise WindowsSandboxError(f"{what} 不能是 Windows 盘根：{path}")
    home = os.environ.get("USERPROFILE") or os.environ.get("HOME")
    if home:
        home_norm = normalize_windows_path(home)
        if path_key(path) == path_key(home_norm):
            raise WindowsSandboxError(f"{what} 不能是宿主用户 HOME 本身：{path}")
    if is_sensitive_path(path):
        raise WindowsSandboxError(f"{what} 命中密钥/敏感分区，拒绝整树授权：{path}")
    return path


def default_system_read_paths() -> list[str]:
    """Windows 运行时/解释器必需的只读目录候选（不存在的由启动器跳过）。"""
    roots: list[str] = []

    def add_env(name: str) -> None:
        value = os.environ.get(name)
        if value:
            roots.append(value)

    add_env("SystemRoot")
    add_env("windir")
    add_env("ProgramFiles")
    add_env("ProgramFiles(x86)")
    add_env("ProgramW6432")
    # 不授权整个 LOCALAPPDATA：那会暴露其它用户应用数据。只给 App
    # Execution Aliases 目录；Python 本体由 sys.prefix 精确覆盖。
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(ntpath.join(local, "Microsoft", "WindowsApps"))
    # Python 前缀可能是 per-user 安装；sys.prefix/base_prefix 是精确目录。
    roots.extend((sys.prefix, sys.base_prefix))

    out: list[str] = []
    seen: set[str] = set()
    for root in roots:
        try:
            normalized = normalize_windows_path(root)
        except ValueError:  # noqa: swallow（系统环境变量中的空/非法路径可跳过）
            continue
        key = path_key(normalized)
        if key not in seen and not is_drive_root(normalized):
            seen.add(key)
            out.append(normalized)
    return out


def _add_grant(grants: dict[str, dict[str, Any]], path: str, mask: int,
               *, inherit: bool, expected_kind: str = "auto",
               required: bool = False, no_propagate: bool = False,
               explicit_read: bool = False, public_read: bool = False) -> None:
    key = path_key(path)
    entry = grants.get(key)
    if entry is None:
        entry = {
            "path": path,
            "mask": 0,
            "inherit": False,
            "expected_kind": expected_kind,
            "required": False,
        }
        grants[key] = entry
    entry["mask"] |= mask
    entry["required"] = entry.get("required", False) or required
    if no_propagate:
        entry["no_propagate"] = True
    if explicit_read:
        entry["explicit_read"] = True
    if public_read:
        entry["public_read"] = True
    # 目录继承标记一旦需要就不能被文件条目覆盖成 False。
    entry["inherit"] = entry["inherit"] or inherit
    if expected_kind == "dir" or entry.get("expected_kind") == "dir":
        entry["expected_kind"] = "dir"
    elif expected_kind == "file":
        entry["expected_kind"] = "file"


def _add_ancestor_traverse(
    grants: dict[str, dict[str, Any]], path: str,
) -> None:
    """给路径所有祖先目录补非继承的“仅遍历/读属性”ACE。

    AppContainer 令牌没有 SeChangeNotifyPrivilege；用绝对路径 CreateProcess
    时内核会对每个祖先目录做 traverse 检查，缺少 ACE 会直接
    ERROR_ACCESS_DENIED（cmd.exe 报 "Access is denied."，即使目标文件本身
    可读可执行）。ACE 不继承，不暴露兄弟目录内容。
    """
    current = ntpath.dirname(path)
    while current:
        _add_grant(
            grants, current, ANCESTOR_TRAVERSE_MASK,
            inherit=False, expected_kind="dir", no_propagate=True,
        )
        parent = ntpath.dirname(current)
        if parent == current:
            break
        current = parent


def _protected_system_roots() -> tuple[str, ...]:
    """OS-owned dirs whose default DACL already grants AppContainer read.

    Writing an inheritable ACE on ``C:\\Windows`` or ``C:\\Program Files``
    triggers NTFS auto-inheritance propagation over hundreds of thousands of
    files (minutes of hang) and unnecessarily mutates OS ACLs. Windows ships
    ALL APPLICATION PACKAGES read access on those trees; skip explicit ACL
    edits there and only grant precise paths we actually own (toolchain,
    workspace, temp, pydeps).
    """
    roots: list[str] = []
    for name in (
        "SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
        "ProgramW6432",
    ):
        value = os.environ.get(name)
        if not value:
            continue
        try:
            normalized = normalize_windows_path(value)
        except ValueError:  # noqa: swallow（非法环境变量路径忽略）
            continue
        if not is_drive_root(normalized) and normalized not in roots:
            roots.append(normalized)
    return tuple(roots)


def _add_read_grant(grants: dict, wd: str, protected_roots: tuple,
                    raw: str, what: str, *, is_file: bool = False,
                    required: bool = False, explicit_read: bool = False,
                    public_read: bool = False) -> None:
    path = validate_named_path(raw, wd, what)
    # 显式 read_only_paths 即使位于受保护系统根下（例如 CI 的
    # C:\Windows\Temp 临时脚本目录）也必须落精确 ACE；只有默认
    # 系统/工具链目录才跳过，避免 C:\Windows / Program Files 整树传播。
    if (not explicit_read
            and any(is_within_path(path, root) for root in protected_roots)):
        return
    _add_ancestor_traverse(grants, path)
    _add_grant(
        grants, path,
        READ_GRANT_MASK,
        inherit=not is_file,
        expected_kind="file" if is_file else "dir",
        required=required, explicit_read=explicit_read,
        public_read=public_read,
    )


def _add_write_grant(grants: dict, wd: str, raw: str, what: str, *,
                     is_file: bool = False) -> None:
    path = validate_named_path(raw, wd, what)
    _add_ancestor_traverse(grants, path)
    _add_grant(
        grants, path,
        WRITE_GRANT_MASK,
        inherit=not is_file,
        expected_kind="file" if is_file else "dir",
    )


def _plan_grant_section(grants: dict, *, wd: str, protected_roots: tuple,
                        path_dirs: tuple, toolchain_paths: tuple,
                        read_only_paths: tuple, writable_wd: bool,
                        writable_paths: tuple, writable_files: tuple,
                        tmpfs_paths: tuple, overlay_paths: tuple,
                        pydeps: dict | None) -> None:
    """授权段：系统/PATH/工具链/显式只读/wd/可写集/pydeps/overlay。"""
    # 系统/Python/PATH/工具链只读。
    for root in default_system_read_paths():
        # 系统根/解释器前缀对所有 AppContainer 公开只读：ACE 只落一次
        # （ALL APPLICATION PACKAGES RX），后续启动复用现有 ACE，避免每次
        # 会话对 Python 等数万文件做 NTFS 继承传播（一次 10-30s，CI 直接超时）。
        # 经 _add_read_grant 走 protected_roots 跳过：C:\Windows / Program
        # Files 由 OS 默认 ACL 提供，不向整棵系统树传播（一次可挂数分钟）。
        _add_read_grant(grants, wd, protected_roots,
                        root, "system_read", required=True, public_read=True)
    # PATH dirs are best-effort: huge trees (npm/prefix/node_modules, etc.)
    # would trigger very slow NTFS inheritance propagation; launcher skips
    # them fail-closed unless explicitly required.
    for raw in path_dirs:
        _add_read_grant(grants, wd, protected_roots,
                        raw, "PATH 目录", required=False)
    for raw in toolchain_paths:
        _add_read_grant(grants, wd, protected_roots,
                        raw, "toolchain_paths", required=True)
    for raw in read_only_paths:
        # 显式 read_only_paths 必须落 ACE：即使祖先目录已有
        # ALL APPLICATION PACKAGES 读 ACE，子文件也可能未继承到（例如
        # tempfile 目录被 MCP 脚本放进去）。系统根/工具链目录不设
        # explicit_read，继续复用已有 ACE，避免 NTFS 整树继承传播卡死。
        _add_read_grant(grants, wd, protected_roots,
                        raw, "read_only_paths", required=True,
                        explicit_read=True)

    # wd：写或只读。.git 由 S1 上层决定是否放进 read_only_paths；这里不
    # 自行猜仓库内部敏感目录。
    if writable_wd:
        _add_write_grant(grants, wd, wd, "wd")
    else:
        _add_read_grant(grants, wd, protected_roots, wd, "wd")

    for raw in writable_paths:
        _add_write_grant(grants, wd, raw, "writable_paths")
    for raw in writable_files:
        _add_write_grant(grants, wd, raw, "writable_files", is_file=True)
    for raw in tmpfs_paths:
        # 预期为目录；启动器对已存在的非空目录做映射/拒绝写的兜底。
        _add_write_grant(grants, wd, raw, "tmpfs_paths")

    if pydeps:
        if pydeps.get("bootstrap"):
            _add_read_grant(grants, wd, protected_roots,
                            pydeps["bootstrap"], "pydeps bootstrap")
        if pydeps.get("dir"):
            if pydeps.get("writable"):
                _add_write_grant(grants, wd, pydeps["dir"], "pydeps")
            else:
                _add_read_grant(grants, wd, protected_roots,
                                pydeps["dir"], "pydeps")

    # overlay 源树在子进程中默认只读；完整副本由启动器另授写权限。
    for raw in overlay_paths:
        _add_read_grant(grants, wd, protected_roots,
                        raw, "overlay_paths", required=True)


def _plan_hide_denies(grants: dict, denies: dict, *, wd: str,
                      hide_paths: tuple) -> None:
    """hide 路径：显式 DENY。父目录仍需可遍历，否则 deny ACE 无法被访问到。"""
    for raw in hide_paths:
        path = validate_named_path(raw, wd, "hide_paths")
        parent = ntpath.dirname(path)
        if parent and not is_drive_root(parent):
            _add_ancestor_traverse(grants, path)
        key = path_key(path)
        denies[key] = {
            "path": path,
            "mask": FULL_GRANT_MASK,
            "inherit": True,
            "expected_kind": "auto",
            "deny": True,
        }


def _plan_write_denies(denies: dict, *, wd: str, read_only_paths: tuple,
                       toolchain_paths: tuple, path_dirs: tuple,
                       overlay_paths: tuple, writable_wd: bool,
                       writable_paths: tuple, tmpfs_paths: tuple,
                       writable_files: tuple, pydeps: dict | None) -> None:
    """只读路径若位于可写父树内，父目录继承的写 ACE 会覆盖“只读”意图。
    对这些对象补写拒绝 ACE；显式可写文件不参与该推断。"""
    writable_roots: list[str] = []
    if writable_wd:
        writable_roots.append(wd)
    writable_roots.extend(writable_paths)
    writable_roots.extend(tmpfs_paths)
    if pydeps and pydeps.get("writable") and pydeps.get("dir"):
        writable_roots.append(str(pydeps["dir"]))

    writable_file_keys = {path_key(p) for p in writable_files}
    read_candidates = (
        *read_only_paths,
        *toolchain_paths,
        *path_dirs,
        *overlay_paths,
    )
    for raw in read_candidates:
        path = validate_named_path(raw, wd, "read-only path")
        key = path_key(path)
        if key in writable_file_keys or key in denies:
            continue
        if any(is_within_path(path, root) for root in writable_roots):
            denies[key] = {
                "path": path,
                "mask": WRITE_DENY_MASK,
                "inherit": True,
                "expected_kind": "auto",
                "deny": True,
            }


def build_path_plan(
    *,
    wd: str,
    writable_wd: bool,
    read_only_paths: tuple[str, ...] = (),
    writable_files: tuple[str, ...] = (),
    writable_paths: tuple[str, ...] = (),
    tmpfs_paths: tuple[str, ...] = (),
    toolchain_paths: tuple[str, ...] = (),
    overlay_paths: tuple[str, ...] = (),
    hide_paths: tuple[str, ...] = (),
    path_dirs: tuple[str, ...] = (),
    pydeps: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """生成精确 DACL 授权/拒绝计划。

    返回 ``{"grants": [...], "denies": [...]}``。这里只做字符串策略，
    不访问文件系统，因此可在 macOS 单测。
    """
    grants: dict[str, dict[str, Any]] = {}
    denies: dict[str, dict[str, Any]] = {}
    protected_roots = _protected_system_roots()

    _plan_grant_section(
        grants, wd=wd, protected_roots=protected_roots,
        path_dirs=path_dirs, toolchain_paths=toolchain_paths,
        read_only_paths=read_only_paths, writable_wd=writable_wd,
        writable_paths=writable_paths, writable_files=writable_files,
        tmpfs_paths=tmpfs_paths, overlay_paths=overlay_paths,
        pydeps=pydeps)
    _plan_hide_denies(grants, denies, wd=wd, hide_paths=hide_paths)
    _plan_write_denies(
        denies, wd=wd, read_only_paths=read_only_paths,
        toolchain_paths=toolchain_paths, path_dirs=path_dirs,
        overlay_paths=overlay_paths, writable_wd=writable_wd,
        writable_paths=writable_paths, tmpfs_paths=tmpfs_paths,
        writable_files=writable_files, pydeps=pydeps)

    # 同一路径既有 deny 又因 inherit/read 列表生成 grant 时，SetEntriesInAclW
    # 会把两条同 SID ACE 合并，可能削弱拒绝语义；只保留 deny，读取依赖父树
    # 继承的 ACE，写/隐藏仍由拒绝 ACE 兜底。
    kept_grants = [
        g for key, g in grants.items() if key not in denies
    ]
    return {
        "grants": sorted(kept_grants, key=lambda x: x["path"].lower()),
        "denies": sorted(denies.values(), key=lambda x: x["path"].lower()),
    }


def encode_spec(spec: dict[str, Any]) -> str:
    """压缩 + base64 编码 spec。

    spec 里的 PATH/grant 列表很长，Windows CreateProcess 命令行上限约
    32767 字符；明文 base64 在 CI 机器 PATH 很多时会超限（WinError 206）。
    zlib 压缩后同内容通常小 4-6 倍。
    """
    raw = json.dumps(spec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packed = zlib.compress(raw, 9)
    return "z1_" + base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")


def launcher_argv(spec: dict[str, Any]) -> list[str]:
    # 用绝对脚本路径而不是 ``-m``：``-m`` 依赖宿主 cwd/PYTHONPATH 可导入
    # agent_stack，而沙箱命令的 cwd 是调用方工作区（常见于临时目录），
    # 相对 PYTHONPATH 会让启动器自己 ModuleNotFoundError。
    launcher = Path(__file__).resolve().with_name("sandbox_windows_launch.py")
    return [
        sys.executable,
        str(launcher),
        encode_spec(spec),
        "--",
    ]


def _session_root(session_id: str) -> str:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return ntpath.join(base, "Temp", f"agent-stack-appcontainer-{session_id}")


def _pydeps_identity(wd: str, pydeps_key: str = "") -> tuple[str, str]:
    key = str(pydeps_key or "").strip()
    if key:
        return "by-topic", f"topic:{key}"
    parts = path_components(wd)
    for i, part in enumerate(parts[:-1]):
        if part.lower() == "topics" and i + 1 < len(parts):
            return "by-topic", f"topic:{parts[i + 1]}"
    return "by-workspace", f"wd:{wd}"


def pydeps_dir(wd: str, pydeps_key: str = "") -> str:
    """与 Linux 后端一致的 topic/workspace 隔离 pydeps 路径（仅路径计算）。"""
    from agent_stack.runtime import paths as runtime_paths

    root = Path(runtime_paths.life_dir()) / "pydeps"
    category, identity = _pydeps_identity(wd, pydeps_key)
    digest = __import__("hashlib").sha256(identity.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", identity.split(":", 1)[-1])
    slug = slug.strip(".-")[:40] or "workspace"
    return str(root / category / f"{slug}-{digest}")


def _ensure_pydeps_bootstrap() -> str | None:
    try:
        from .sandbox_env import _PYDEPS_BOOTSTRAP
        from agent_stack.runtime import paths as runtime_paths

        # bootstrap 是全局共享的只读入口，不按 topic 分目录。
        bootstrap_root = Path(runtime_paths.life_dir()) / "pydeps" / ".bootstrap"
        bootstrap_root.mkdir(parents=True, exist_ok=True)
        target = bootstrap_root / "sitecustomize.py"
        if not target.exists() or target.read_text(encoding="utf-8") != _PYDEPS_BOOTSTRAP:
            tmp = bootstrap_root / f".sitecustomize.{os.getpid()}.tmp"
            tmp.write_text(_PYDEPS_BOOTSTRAP, encoding="utf-8")
            os.replace(tmp, target)
        return str(target)
    except Exception:  # noqa: swallow（bootstrap 建不出来时不阻断沙箱启动）
        return None


def build_spec(
    *,
    kind: str,
    wd: str | Path,
    writable_wd: bool = True,
    read_only_paths: tuple[str | Path, ...] = (),
    writable_files: tuple[str | Path, ...] = (),
    writable_paths: tuple[str | Path, ...] = (),
    tmpfs_paths: tuple[str | Path, ...] = (),
    toolchain_paths: tuple[str | Path, ...] = (),
    overlay_paths: tuple[str | Path, ...] = (),
    hide_paths: tuple[str | Path, ...] = (),
    allow_network: bool = False,
    env: dict[str, str] | None = None,
    pydeps_key: str = "",
    pydeps: dict[str, Any] | None = None,
    pythonpath: tuple[str, ...] = (),
    strict: bool = False,
    label: str = "sandbox",
    session_id: str | None = None,
) -> dict[str, Any]:
    """构造可序列化 spec，并计算静态 ACL 计划。"""
    sid = session_id or new_session_id()
    wd_norm = normalize_windows_path(wd)
    if is_drive_root(wd_norm):
        raise WindowsSandboxError("沙箱工作目录不能是 Windows 盘根")

    def norm_many(values: tuple[str | Path, ...]) -> tuple[str, ...]:
        return tuple(normalize_windows_path(str(p), wd_norm) for p in values if str(p).strip())

    ro = norm_many(read_only_paths)
    wf = norm_many(writable_files)
    wp = norm_many(writable_paths)
    tf = norm_many(tmpfs_paths)
    tp = norm_many(toolchain_paths)
    op = norm_many(overlay_paths)
    hp = norm_many(hide_paths)

    declared_path = (env or {}).get("PATH") or os.environ.get("PATH", "")
    cleaned_path = clean_windows_path(declared_path)
    path_dirs = tuple(cleaned_path.split(";")) if cleaned_path else ()
    plan = build_path_plan(
        wd=wd_norm,
        writable_wd=writable_wd,
        read_only_paths=ro,
        writable_files=wf,
        writable_paths=wp,
        tmpfs_paths=tf,
        toolchain_paths=tp,
        overlay_paths=op,
        hide_paths=hp,
        path_dirs=path_dirs,
        pydeps=pydeps,
    )

    return {
        "version": 1,
        "kind": kind,
        "label": label,
        "session_id": sid,
        "profile_name": profile_name(sid),
        "session_root": _session_root(sid),
        "home": ntpath.join(_session_root(sid), "home"),
        "cwd": wd_norm,
        "writable_wd": writable_wd,
        "read_only_paths": list(ro),
        "writable_files": list(wf),
        "writable_paths": list(wp),
        "tmpfs_paths": list(tf),
        "toolchain_paths": list(tp),
        "overlay_paths": list(op),
        "hide_paths": list(hp),
        "allow_network": bool(allow_network),
        "strict": bool(strict),
        "env": validate_env(env),
        "pythonpath": [str(x) for x in pythonpath if str(x)],
        "path": cleaned_path,
        "pydeps": pydeps or {},
        "grants": plan["grants"],
        "denies": plan["denies"],
        "job": {
            "kill_on_close": True,
            "active_process_limit": 128,
            "process_memory_limit": 0,
            "job_memory_limit": 0,
        },
        "mappings": {},
    }


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------

def _unavailable(reason: str) -> None:
    raise _sandbox_module().SandboxUnavailable(reason)


_PROBE_CACHE: tuple[bool, str] | None = None


def probe() -> tuple[bool, str]:
    """返回 ``(available, reason)``；非 Windows 永远不可用。

    Windows 上除导出函数检查外，还会真实创建并删除一个一次性 profile，
    以提前暴露 ``ERROR_ACCESS_DENIED`` 等策略限制。成功结果缓存；失败不缓存，
    避免临时策略故障被长期钉死。
    """
    global _PROBE_CACHE
    if sys.platform != "win32":
        return False, (
            "Windows AppContainer 沙箱仅支持 win32；"
            f"当前平台为 {sys.platform}，未创建 profile/ACL/Job"
        )
    if _PROBE_CACHE is not None:
        return _PROBE_CACHE

    try:
        import ctypes

        userenv = ctypes.WinDLL("userenv.dll", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32.dll", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        required = (
            (userenv, "CreateAppContainerProfile"),
            (userenv, "DeleteAppContainerProfile"),
            (advapi32, "SetEntriesInAclW"),
            (advapi32, "SetNamedSecurityInfoW"),
            (kernel32, "CreateProcessW"),
            (kernel32, "CreateJobObjectW"),
        )
        missing = [name for dll, name in required if not hasattr(dll, name)]
        if missing:
            return False, "Windows AppContainer 缺少 API：" + ", ".join(missing)

        # 延迟导入：启动器只在 Windows 上实际加载，且其导入会执行 ctypes
        # 结构定义；macOS 永远不会走到这里。
        from . import sandbox_windows_launch as launcher

        probe_name = profile_name(new_session_id())
        sid = launcher.create_profile(probe_name)
        launcher.delete_profile(probe_name, strict=True)
        if sid.value:
            advapi32.FreeSid(sid)
    except Exception as exc:  # noqa: BLE001（probe 必须返回原因，不能抛崩调用方）
        return False, f"Windows AppContainer 探测失败：{type(exc).__name__}: {exc}"

    _PROBE_CACHE = (
        True,
        "Windows AppContainer/ACL/Job Object ctypes API 与一次性 profile 创建可用",
    )
    return _PROBE_CACHE


def available() -> bool:
    return probe()[0]


def _require_windows() -> None:
    ok, reason = probe()
    if not ok:
        _unavailable(reason)


def _pydeps_for_wrap(
    wd: Path, pydeps_key: str, *, writable: bool
) -> dict[str, Any] | None:
    """准备隔离 pydeps；失败时返回 None（不阻止命令，但不授予不存在目录）。"""
    try:
        pdir = pydeps_dir(str(wd), pydeps_key)
        bootstrap = _ensure_pydeps_bootstrap()
        if writable:
            Path(pdir).mkdir(parents=True, exist_ok=True)
        elif not Path(pdir).is_dir():
            return None
        return {
            "dir": pdir,
            "bootstrap": bootstrap,
            "writable": bool(writable),
        }
    except Exception:  # noqa: swallow（pydeps 准备失败不冒充沙箱成功）
        return None


def wrap_shell(
    cmd: str,
    wd: Path,
    writable_wd: bool = True,
    *,
    read_only_paths: tuple[Path, ...] = (),
    allow_network: bool = False,
    env: dict[str, str] | None = None,
    pydeps_key: str = "",
) -> tuple[list[str], str]:
    _require_windows()
    wd_path = Path(wd).expanduser()
    if not wd_path.is_dir():
        raise WindowsSandboxError(f"沙箱工作目录不存在：{wd_path}")

    pydeps = _pydeps_for_wrap(wd_path, pydeps_key, writable=writable_wd)
    existing_pythonpath = ""
    if env and env.get("PYTHONPATH"):
        existing_pythonpath = env["PYTHONPATH"]
    elif os.environ.get("PYTHONPATH"):
        existing_pythonpath = os.environ["PYTHONPATH"]
    pythonpath = tuple(
        [str(wd_path)]
        + ([pydeps["bootstrap"]] if pydeps and pydeps.get("bootstrap") else [])
        + [x for x in existing_pythonpath.split(os.pathsep) if x]
    )
    spec = build_spec(
        kind="shell",
        wd=wd_path,
        writable_wd=writable_wd,
        read_only_paths=read_only_paths,
        allow_network=allow_network,
        env=env,
        pydeps_key=pydeps_key,
        pydeps=pydeps,
        pythonpath=pythonpath,
    )
    comspec = os.environ.get("COMSPEC") or "cmd.exe"
    argv = launcher_argv(spec) + [comspec, "/s", "/c", str(cmd)]
    return argv, "Windows AppContainer 沙箱已隔离（一次性 profile/精确 ACL/Job 收口）"


def wrap_argv(
    argv: list[str],
    wd: Path,
    *,
    writable_wd: bool = True,
    read_only_paths: tuple[Path, ...] = (),
    writable_files: tuple[Path, ...] = (),
    tmpfs_paths: tuple[Path, ...] = (),
    toolchain_paths: tuple[Path, ...] = (),
    strict: bool = False,
    writable_pydeps: bool = False,
    allow_network: bool = True,
    env: dict[str, str] | None = None,
    pydeps_key: str = "",
) -> tuple[list[str], str]:
    if not argv:
        raise ValueError("argv 不能为空")
    _require_windows()
    wd_path = Path(wd).expanduser()
    if not wd_path.is_dir():
        raise WindowsSandboxError(f"沙箱工作目录不存在：{wd_path}")

    if strict:
        # Windows 无 Linux userns；AppContainer + Job 是原生边界。若 profile
        # 实际创建失败，启动器会非 0 退出，不做裸执行降级。
        ok, reason = probe()
        if not ok:
            _unavailable(reason)

    pydeps = _pydeps_for_wrap(
        wd_path, pydeps_key, writable=writable_pydeps
    )
    existing_pythonpath = ""
    if env and env.get("PYTHONPATH"):
        existing_pythonpath = env["PYTHONPATH"]
    elif os.environ.get("PYTHONPATH"):
        existing_pythonpath = os.environ["PYTHONPATH"]
    pythonpath = tuple(
        [str(wd_path)]
        + ([pydeps["bootstrap"]] if pydeps and pydeps.get("bootstrap") else [])
        + [x for x in existing_pythonpath.split(os.pathsep) if x]
    )

    spec = build_spec(
        kind="argv",
        wd=wd_path,
        writable_wd=writable_wd,
        read_only_paths=read_only_paths,
        writable_files=writable_files,
        tmpfs_paths=tmpfs_paths,
        toolchain_paths=toolchain_paths,
        allow_network=allow_network,
        env=env,
        pydeps_key=pydeps_key,
        pydeps=pydeps,
        pythonpath=pythonpath,
        strict=strict,
    )
    return (
        launcher_argv(spec) + [str(x) for x in argv],
        "Windows AppContainer 沙箱已隔离（一次性 profile/精确 ACL/Job 收口）",
    )


def wrap_overlay(
    argv: list[str],
    *,
    wd: Path,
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
    label: str = "overlay",
) -> tuple[list[str], str]:
    if not argv:
        raise ValueError("argv 不能为空")

    if not enabled:
        # 显式关闭是调用方的运维决定，不是后端静默降级；note 必须写明。
        return (
            [str(x) for x in argv],
            "Windows AppContainer 沙箱未启用（enabled=False，显式关闭；命令未隔离）",
        )

    _require_windows()
    wd_path = Path(wd).expanduser()
    if not wd_path.is_dir():
        raise WindowsSandboxError(f"沙箱工作目录不存在：{wd_path}")

    pydeps_info = None
    if pydeps:
        pydeps_info = _pydeps_for_wrap(
            wd_path, pydeps_key, writable=writable_pydeps
        )

    existing_pythonpath = ""
    if env and env.get("PYTHONPATH"):
        existing_pythonpath = env["PYTHONPATH"]
    elif os.environ.get("PYTHONPATH"):
        existing_pythonpath = os.environ["PYTHONPATH"]
    pythonpath = tuple(
        [str(wd_path)]
        + ([pydeps_info["bootstrap"]] if pydeps_info and pydeps_info.get("bootstrap") else [])
        + [x for x in existing_pythonpath.split(os.pathsep) if x]
    )

    spec = build_spec(
        kind="overlay",
        label=label,
        wd=wd_path,
        writable_wd=True,
        read_only_paths=read_only_paths,
        writable_paths=writable_paths,
        overlay_paths=overlay_paths,
        hide_paths=hide_paths,
        allow_network=allow_network,
        env=env,
        pydeps_key=pydeps_key,
        pydeps=pydeps_info,
        pythonpath=pythonpath,
    )
    return (
        launcher_argv(spec) + [str(x) for x in argv],
        "Windows AppContainer overlay 已隔离：源树只读，写入复制到每会话临时副本",
    )
