"""Windows 沙箱共享常量与纯函数（叶模块）。

``sandbox_windows.py``（后端）与 ``sandbox_windows_launch.py``（启动器）
共同向上引用本模块；本模块只允许依赖标准库与 ``.sandbox_env``，
**禁止导入任何兄弟沙箱模块**，否则会重新引入模块级导入环
（Archify Code Analysis ``coupling/import-cycle``）。

内容分三层：

* Win32 访问位 / ACL / Job / 进程创建常量；
* 沙箱错误类型与跨后端共享的环境键白名单；
* 纯路径/规格函数（macOS 本地也可测试，不触碰 Win32 API）。
"""

from __future__ import annotations

import base64
import json
import ntpath
import os
import re
import zlib
from typing import Any

from .sandbox_env import _SAFE_ENV_KEYS

# ---------------------------------------------------------------------------
# 常量：Win32 访问位、ACL、Job、进程创建
# ---------------------------------------------------------------------------

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
GENERIC_EXECUTE = 0x20000000
GENERIC_ALL = 0x10000000

# NTFS 对象 ACE 里同时写入具体文件访问位，避免只写 GENERIC_* 时被
# 访问检查按“具体位”比较而漏匹配（例如只给 GENERIC_WRITE 的 deny 挡不住
# FILE_WRITE_DATA）。通用位保留给既有调用方/测试断言，具体位保证内核生效。
FILE_READ_DATA = 0x00000001
FILE_WRITE_DATA = 0x00000002
FILE_APPEND_DATA = 0x00000004
FILE_READ_EA = 0x00000008
FILE_WRITE_EA = 0x00000010
FILE_EXECUTE = 0x00000020
FILE_DELETE_CHILD = 0x00000040
#: 原文件里此常量被定义两次（0x00000080 与 0x0080，值相同）；下沉时归一。
FILE_READ_ATTRIBUTES = 0x00000080
FILE_WRITE_ATTRIBUTES = 0x00000100
DELETE = 0x00010000
READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
SYNCHRONIZE = 0x00100000

FILE_READ_EXECUTE = (
    FILE_READ_DATA | FILE_READ_EA | FILE_EXECUTE | FILE_READ_ATTRIBUTES
    | READ_CONTROL | SYNCHRONIZE
)
FILE_WRITE_SPECIFIC = (
    FILE_WRITE_DATA | FILE_APPEND_DATA | FILE_WRITE_EA | FILE_WRITE_ATTRIBUTES
)
FILE_FULL_ACCESS = 0x001F01FF
FILE_MODIFY_ACCESS = (
    FILE_READ_EXECUTE | FILE_WRITE_SPECIFIC | FILE_DELETE_CHILD
    | DELETE
)
READ_GRANT_MASK = GENERIC_READ | GENERIC_EXECUTE | FILE_READ_EXECUTE
WRITE_GRANT_MASK = (
    GENERIC_READ | GENERIC_WRITE | GENERIC_EXECUTE | FILE_MODIFY_ACCESS
)
FULL_GRANT_MASK = GENERIC_ALL | FILE_FULL_ACCESS

#: 拒绝写/删除/改 ACL/改所有者；读与执行位不在该掩码内。
WRITE_DENY_MASK = (
    GENERIC_WRITE
    | FILE_WRITE_SPECIFIC
    | FILE_DELETE_CHILD
    | DELETE
    | WRITE_DAC
    | WRITE_OWNER
)

#: 祖先目录“仅遍历/读属性”掩码（AppContainer 令牌没有
#: SeChangeNotifyPrivilege，见 ``_add_ancestor_traverse``）。
ANCESTOR_TRAVERSE_MASK = GENERIC_EXECUTE | FILE_READ_ATTRIBUTES | SYNCHRONIZE

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004

GRANT_ACCESS = 1
DENY_ACCESS = 3
REVOKE_ACCESS = 4

NO_INHERITANCE = 0x0
OBJECT_INHERIT_ACE = 0x1
CONTAINER_INHERIT_ACE = 0x2

TRUSTEE_IS_SID = 0
TRUSTEE_IS_UNKNOWN = 0

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000

PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009

#: AppContainer 通用网络能力 SID。
INTERNET_CLIENT_SID = "S-1-15-3-1"
PRIVATE_NETWORK_CLIENT_SERVER_SID = "S-1-15-3-3"

#: Windows 桌面运行时通常需要的系统目录。只给读/执行，不给写。
_SYSTEM_ENV_KEYS = (
    "SystemRoot",
    "windir",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "OS",
)

#: 这些变量指向宿主用户目录；在沙箱内强制改到每会话空 HOME。
_HOME_ENV_KEYS = (
    "USERPROFILE",
    "HOME",
    "TEMP",
    "TMP",
    "LOCALAPPDATA",
    "APPDATA",
)


class WindowsSandboxError(RuntimeError):
    """Windows 沙箱创建/启动失败。

    与运行期解析的 ``SandboxUnavailable`` 区分：前者是运行期 Win32 错误，
    后者是平台/能力不可用。启动器捕获后以非 0 退出。
    """


# ---------------------------------------------------------------------------
# 纯路径/规格函数（macOS 本地也可测试）
# ---------------------------------------------------------------------------

def path_key(path: str) -> str:
    return ntpath.normcase(path)


def clean_windows_path(value: str) -> str:
    """清洗 PATH：只保留绝对路径，去空项/引号/重复项。"""
    seen: list[str] = []
    for raw in str(value or "").split(";"):
        entry = raw.strip().strip('"')
        if not entry or not ntpath.isabs(entry):
            continue
        entry = ntpath.normpath(entry)
        key = path_key(entry)
        if key not in {path_key(x) for x in seen}:
            seen.append(entry)
    return ";".join(seen)


def validate_env(env: dict[str, str] | None) -> dict[str, str]:
    """校验调用方显式声明的 env 键；不读取/复制宿主全部环境。"""
    out: dict[str, str] = {}
    for key, value in (env or {}).items():
        key = str(key)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise WindowsSandboxError(f"非法环境变量名：{key!r}")
        out[key] = str(value)
    return out


def rewrite_path_prefix(text: str, source: str, destination: str) -> str:
    """替换命令行文本中的精确 Windows 路径前缀（带路径边界）。"""
    if not text or not source:
        return text
    source_norm = ntpath.normpath(source)
    pattern = re.escape(source_norm) + r"(?=[\\/]|$)"
    # replacement 用函数，避免目标路径中的反斜杠被当成正则替换转义。
    return re.sub(
        pattern, lambda _match: destination, text, flags=re.IGNORECASE
    )


def rewrite_argv_for_mappings(
    argv: list[str], mappings: dict[str, str]
) -> list[str]:
    """把 argv 中精确匹配的源路径改写为每会话副本/暂存路径。

    对 ``cmd /c "..."`` 这类内嵌命令字符串也做文本替换。动态拼接出的路径
    无法静态改写，是 Windows overlay/tmpfs 语义边界，需在汇报中说明。
    """
    out: list[str] = []
    ordered = sorted(mappings.items(), key=lambda kv: len(kv[0]), reverse=True)
    for token in argv:
        value = str(token)
        for source, destination in ordered:
            value = rewrite_path_prefix(value, source, destination)
        out.append(value)
    return out


def map_cwd(cwd: str, mappings: dict[str, str]) -> str:
    """若 cwd 位于某个 overlay/tmpfs 源树内，映射到对应副本根。"""
    current = ntpath.normpath(cwd)
    for source, destination in sorted(
            mappings.items(), key=lambda kv: len(kv[0]), reverse=True):
        source_norm = ntpath.normpath(source)
        if path_key(current) == path_key(source_norm):
            return destination
        prefix = source_norm.rstrip("\\") + "\\"
        if path_key(current).startswith(path_key(prefix)):
            suffix = current[len(source_norm):].lstrip("\\")
            return ntpath.join(destination, suffix) if suffix else destination
    return cwd


def decode_spec(encoded: str) -> dict[str, Any]:
    if not encoded or not isinstance(encoded, str):
        raise WindowsSandboxError("缺少 Windows 沙箱 spec")
    payload = encoded[3:] if encoded.startswith("z1_") else encoded
    padding = "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding)
        if encoded.startswith("z1_"):
            raw = zlib.decompress(raw)
        spec = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, zlib.error) as exc:
        raise WindowsSandboxError(f"Windows 沙箱 spec 解码失败：{exc}") from exc
    if not isinstance(spec, dict) or "session_id" not in spec:
        raise WindowsSandboxError("Windows 沙箱 spec 缺少 session_id")
    return spec


def _inherited_env_block() -> dict[str, str]:
    """系统/Python 运行必需变量 + 跨平台安全变量（PATH 除外，单独清洗）。"""
    env: dict[str, str] = {}
    for key in _SYSTEM_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    # 与 POSIX 后端共用同一组跨平台安全变量；Windows 专有变量在上面处理。
    for key in _SAFE_ENV_KEYS:
        if key == "PATH":
            continue
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def _home_env_block(resolved_home: str) -> dict[str, str]:
    """宿主用户目录变量重定向到每会话空 HOME。"""
    out: dict[str, str] = {}
    for key in _HOME_ENV_KEYS:
        if key in ("LOCALAPPDATA", "APPDATA"):
            out[key] = ntpath.join(
                resolved_home,
                "AppData",
                "Local" if key == "LOCALAPPDATA" else "Roaming",
            )
        else:
            out[key] = resolved_home
    return out


def _pydeps_env_block(spec: dict[str, Any]) -> dict[str, str]:
    """pydeps 目录与 PIP 开关；未启用 pydeps 返回空块。"""
    pydeps = spec.get("pydeps") or {}
    out: dict[str, str] = {}
    if pydeps.get("dir"):
        out["AGENT_STACK_PYDEPS"] = str(pydeps["dir"])
        out["PIP_NO_CACHE_DIR"] = "1"
        out["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        if pydeps.get("writable"):
            out["PIP_TARGET"] = str(pydeps["dir"])
            out["PIP_BREAK_SYSTEM_PACKAGES"] = "1"
    return out


def build_child_env(spec: dict[str, Any], *, home: str | None = None) -> dict[str, str]:
    """构造白名单环境块；宿主密钥默认不进入。

    调用方显式传入的 ``env`` 是已清洗的控制面声明（例如模型出口 key），
    这里不做关键词猜测式删除；但宿主 ``os.environ`` 不会整体复制。
    """
    resolved_home = home or spec.get("home") or ""
    env = _inherited_env_block()

    # PATH 是唯一默认从宿主继承的可执行搜索路径；仍做绝对路径清洗。
    path_value = spec.get("path") or clean_windows_path(os.environ.get("PATH", ""))
    if path_value:
        env["PATH"] = path_value

    if resolved_home:
        env.update(_home_env_block(resolved_home))

    # 调用方显式 env 最后写入，但强制内部变量不允许被覆盖。
    for key, value in validate_env(spec.get("env")).items():
        if key in _HOME_ENV_KEYS or key == "PATH":
            continue
        env[key] = value

    env["AGENT_STACK_SANDBOXED"] = "1"
    if spec.get("pythonpath"):
        env["PYTHONPATH"] = ";".join(str(x) for x in spec["pythonpath"] if x)

    env.update(_pydeps_env_block(spec))

    # 内部映射仅用于兼容知道该约定的命令/工具；不包含宿主秘密。
    mappings = spec.get("mappings") or {}
    if mappings:
        env["AGENT_STACK_PATH_MAPPINGS"] = json.dumps(
            mappings, ensure_ascii=False, separators=(",", ":")
        )
    if spec.get("overlay_root"):
        env["AGENT_STACK_OVERLAY_ROOT"] = str(spec["overlay_root"])

    return env
