"""Windows AppContainer 启动器。

由父进程以普通 Python 进程启动：

    python <repo>/src/agent_stack/runtime/sandbox_windows_launch.py <encoded-spec> -- <argv>

也支持 ``python -m agent_stack.runtime.sandbox_windows_launch``（模块模式）。

启动器负责：

1. 创建一次性 AppContainer profile；
2. 准备 overlay/tmpfs 副本与每会话 HOME；
3. 按 AppContainer SID 写精确 DACL；
4. 创建 Job Object 并以 ``CREATE_SUSPENDED`` 启动子进程；
5. 转发标准句柄、等待退出、传播退出码；
6. 清理 ACL、profile、临时副本。

任何启动期异常都写 stderr 并返回非 0；不会静默回退到裸执行。
"""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
import hashlib
import json
import os
import re
import ntpath
import shutil
import subprocess
import sys
import traceback
from ctypes import c_char_p, c_int, c_size_t, c_uint32, c_void_p
from pathlib import Path
from typing import Any

# 作为脚本直接执行（python <abs path>/sandbox_windows_launch.py）时，sys.path[0]
# 是 runtime/ 目录，拿不到 src/ 下的 agent_stack 包；补上 src 根再导入。
if __package__ in (None, ""):
    _src_root = str(Path(__file__).resolve().parents[2])
    if _src_root not in sys.path:
        sys.path.insert(0, _src_root)
    __package__ = "agent_stack.runtime"

from .sandbox_windows import (
    CREATE_SUSPENDED,
    CREATE_UNICODE_ENVIRONMENT,
    DENY_ACCESS,
    EXTENDED_STARTUPINFO_PRESENT,
    FILE_READ_DATA,
    FULL_GRANT_MASK,
    GENERIC_ALL,
    READ_GRANT_MASK,
    GENERIC_READ,
    GENERIC_WRITE,
    GRANT_ACCESS,
    INTERNET_CLIENT_SID,
    JOB_OBJECT_LIMIT_ACTIVE_PROCESS,
    JOB_OBJECT_LIMIT_JOB_MEMORY,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    JOB_OBJECT_LIMIT_PROCESS_MEMORY,
    OBJECT_INHERIT_ACE,
    CONTAINER_INHERIT_ACE,
    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
    PRIVATE_NETWORK_CLIENT_SERVER_SID,
    WRITE_DENY_MASK,
    build_child_env,
    decode_spec,
    map_cwd,
    normalize_windows_path,
    path_key,
    rewrite_argv_for_mappings,
)

# ---------------------------------------------------------------------------
# ctypes 类型
# ---------------------------------------------------------------------------

DWORD = c_uint32
BOOL = c_int
HANDLE = c_void_p
LPCWSTR = ctypes.c_wchar_p
LPVOID = c_void_p


class _LARGE_INTEGER(ctypes.Union):
    _fields_ = [
        ("LowPart", DWORD),
        ("HighPart", c_int),
        ("QuadPart", ctypes.c_longlong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", _LARGE_INTEGER),
        ("PerJobUserTimeLimit", _LARGE_INTEGER),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", c_size_t),
        ("MaximumWorkingSetSize", c_size_t),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", c_size_t),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", c_size_t),
        ("JobMemoryLimit", c_size_t),
        ("PeakProcessMemoryUsed", c_size_t),
        ("PeakJobMemoryUsed", c_size_t),
    ]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", c_void_p), ("Attributes", DWORD)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", c_void_p),
        ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
        ("CapabilityCount", DWORD),
        ("Reserved", DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("lpReserved", LPCWSTR),
        ("lpDesktop", LPCWSTR),
        ("lpTitle", LPCWSTR),
        ("dwX", DWORD),
        ("dwY", DWORD),
        ("dwXSize", DWORD),
        ("dwYSize", DWORD),
        ("dwXCountChars", DWORD),
        ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD),
        ("dwFlags", DWORD),
        ("wShowWindow", ctypes.c_ushort),
        ("cbReserved2", ctypes.c_ushort),
        ("lpReserved2", c_void_p),
        ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE),
        ("hStdError", HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", HANDLE),
        ("hThread", HANDLE),
        ("dwProcessId", DWORD),
        ("dwThreadId", DWORD),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", c_void_p),
    ]


class _TRUSTEE(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", c_void_p),
        ("MultipleTrusteeOperation", DWORD),
        ("TrusteeForm", DWORD),
        ("TrusteeType", DWORD),
        ("ptstrName", c_void_p),
    ]


class _EXPLICIT_ACCESS(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", DWORD),
        ("grfAccessMode", DWORD),
        ("grfInheritance", DWORD),
        ("Trustee", _TRUSTEE),
    ]


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AclBytesInUse", DWORD),
        ("AclBytesFree", DWORD),
        ("AceCount", DWORD),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", ctypes.c_ushort),
    ]


class _ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [
        ("Header", _ACE_HEADER),
        ("Mask", DWORD),
        ("SidStart", DWORD),
    ]


# ---------------------------------------------------------------------------
# Win32 API 绑定（仅 Windows 启动器实际运行时加载）
# ---------------------------------------------------------------------------

_API_CACHE: dict[str, ctypes.WinDLL] = {}


def _dll(name: str) -> ctypes.WinDLL:
    if name not in _API_CACHE:
        _API_CACHE[name] = ctypes.WinDLL(name, use_last_error=True)
    return _API_CACHE[name]


def _api():
    userenv = _dll("userenv.dll")
    advapi32 = _dll("advapi32.dll")
    kernel32 = _dll("kernel32.dll")

    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.CreateAppContainerProfile.argtypes = [
        LPCWSTR, LPCWSTR, LPCWSTR, c_void_p, DWORD, ctypes.POINTER(c_void_p)
    ]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_long
    userenv.DeleteAppContainerProfile.argtypes = [LPCWSTR]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        LPCWSTR, ctypes.POINTER(c_void_p)
    ]

    advapi32.GetNamedSecurityInfoW.restype = DWORD
    advapi32.GetNamedSecurityInfoW.argtypes = [
        LPCWSTR, DWORD, DWORD,
        ctypes.POINTER(c_void_p), ctypes.POINTER(c_void_p),
        ctypes.POINTER(c_void_p), ctypes.POINTER(c_void_p),
        ctypes.POINTER(c_void_p),
    ]
    advapi32.SetNamedSecurityInfoW.restype = DWORD
    advapi32.SetNamedSecurityInfoW.argtypes = [
        LPCWSTR, DWORD, DWORD, c_void_p, c_void_p, c_void_p, c_void_p
    ]
    advapi32.InitializeSecurityDescriptor.restype = BOOL
    advapi32.InitializeSecurityDescriptor.argtypes = [c_void_p, DWORD]
    advapi32.SetSecurityDescriptorDacl.restype = BOOL
    advapi32.SetSecurityDescriptorDacl.argtypes = [
        c_void_p, BOOL, c_void_p, BOOL,
    ]
    advapi32.SetFileSecurityW.restype = BOOL
    advapi32.SetFileSecurityW.argtypes = [LPCWSTR, DWORD, c_void_p]
    advapi32.SetEntriesInAclW.restype = DWORD
    advapi32.SetEntriesInAclW.argtypes = [
        DWORD, ctypes.POINTER(_EXPLICIT_ACCESS), c_void_p,
        ctypes.POINTER(c_void_p),
    ]
    advapi32.InitializeAcl.restype = BOOL
    advapi32.InitializeAcl.argtypes = [c_void_p, DWORD, DWORD]
    advapi32.AddAce.restype = BOOL
    advapi32.AddAce.argtypes = [
        c_void_p, DWORD, DWORD, c_void_p, DWORD
    ]
    advapi32.AddAccessAllowedAceEx.restype = BOOL
    advapi32.AddAccessAllowedAceEx.argtypes = [
        c_void_p, DWORD, DWORD, DWORD, c_void_p
    ]
    advapi32.GetSecurityDescriptorLength.restype = DWORD
    advapi32.GetSecurityDescriptorLength.argtypes = [c_void_p]
    advapi32.GetSecurityDescriptorControl.restype = BOOL
    advapi32.GetSecurityDescriptorControl.argtypes = [
        c_void_p, ctypes.POINTER(ctypes.c_ushort),
        ctypes.POINTER(DWORD),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        c_void_p, ctypes.POINTER(BOOL), ctypes.POINTER(c_void_p),
        ctypes.POINTER(BOOL),
    ]
    advapi32.GetAce.restype = BOOL
    advapi32.GetAce.argtypes = [c_void_p, DWORD, ctypes.POINTER(c_void_p)]
    advapi32.GetAclInformation.restype = BOOL
    advapi32.GetAclInformation.argtypes = [
        c_void_p, c_void_p, DWORD, DWORD
    ]
    advapi32.DeleteAce.restype = BOOL
    advapi32.DeleteAce.argtypes = [c_void_p, DWORD]
    advapi32.EqualSid.restype = BOOL
    advapi32.EqualSid.argtypes = [c_void_p, c_void_p]
    advapi32.ConvertStringSidToSidW.restype = BOOL
    advapi32.ConvertStringSidToSidW.argtypes = [LPCWSTR, ctypes.POINTER(c_void_p)]
    advapi32.FreeSid.restype = c_void_p
    advapi32.FreeSid.argtypes = [c_void_p]

    kernel32.GetCurrentProcess.restype = HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.CreateJobObjectW.restype = HANDLE
    kernel32.CreateJobObjectW.argtypes = [c_void_p, LPCWSTR]
    kernel32.SetInformationJobObject.restype = BOOL
    kernel32.SetInformationJobObject.argtypes = [
        HANDLE, DWORD, c_void_p, DWORD
    ]
    kernel32.AssignProcessToJobObject.restype = BOOL
    kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    kernel32.CreateProcessW.restype = BOOL
    kernel32.CreateProcessW.argtypes = [
        LPCWSTR, LPCWSTR, c_void_p, c_void_p, BOOL, DWORD,
        c_void_p, LPCWSTR, c_void_p, c_void_p,
    ]
    kernel32.InitializeProcThreadAttributeList.restype = BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        c_void_p, DWORD, DWORD, ctypes.POINTER(c_size_t)
    ]
    kernel32.UpdateProcThreadAttribute.restype = BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        c_void_p, DWORD, DWORD, c_void_p, c_size_t, c_void_p, c_void_p
    ]
    kernel32.ResumeThread.restype = DWORD
    kernel32.ResumeThread.argtypes = [HANDLE]
    kernel32.WaitForSingleObject.restype = DWORD
    kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    kernel32.GetExitCodeProcess.restype = BOOL
    kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    kernel32.GetStdHandle.restype = HANDLE
    kernel32.GetStdHandle.argtypes = [DWORD]
    kernel32.DuplicateHandle.restype = BOOL
    kernel32.DuplicateHandle.argtypes = [
        HANDLE, HANDLE, HANDLE, ctypes.POINTER(HANDLE),
        DWORD, BOOL, DWORD
    ]
    kernel32.CloseHandle.restype = BOOL
    kernel32.CloseHandle.argtypes = [HANDLE]
    kernel32.LocalFree.restype = HANDLE
    kernel32.LocalFree.argtypes = [HANDLE]

    return userenv, advapi32, kernel32


def _debug(message: str) -> None:
    if os.environ.get("AGENT_STACK_LAUNCH_DEBUG"):
        print(f"[agent-stack-windows:debug] {message}", file=sys.stderr, flush=True)


def _win32_path(path: str) -> str:
    """给超长路径加 \\?\\ 前缀；UNC 使用 \\?\\UNC\\。"""
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _raise_win32(error: int, what: str) -> None:
    message = ctypes.WinError(error)
    raise RuntimeError(f"{what} 失败（Win32 {error}）：{message}")


# ---------------------------------------------------------------------------
# Profile / SID
# ---------------------------------------------------------------------------

def create_profile(profile_name: str) -> c_void_p:
    userenv, _, _ = _api()
    sid = c_void_p()
    hr = userenv.CreateAppContainerProfile(
        profile_name, profile_name, "Agent Stack sandbox",
        None, 0, ctypes.byref(sid),
    )
    if hr == 0:
        return sid
    # ERROR_ALREADY_EXISTS = 0x800700B7。uuid 碰撞概率极低；若发生则派生
    # 已有 SID，清理时删除该一次性 profile。
    if hr == 0x800700B7:
        derived = c_void_p()
        hr2 = userenv.DeriveAppContainerSidFromAppContainerName(
            profile_name, ctypes.byref(derived)
        )
        if hr2 == 0:
            return derived
        _raise_win32(hr2, "DeriveAppContainerSidFromAppContainerName")
    raise RuntimeError(
        f"CreateAppContainerProfile({profile_name}) 失败 HRESULT=0x{hr & 0xFFFFFFFF:08X}"
    )


def delete_profile(profile_name: str, *, strict: bool = False) -> None:
    userenv, _, _ = _api()
    hr = userenv.DeleteAppContainerProfile(profile_name)
    if hr != 0:
        message = (
            f"清理 AppContainer profile {profile_name} 失败 "
            f"HRESULT=0x{hr & 0xFFFFFFFF:08X}"
        )
        if strict:
            raise RuntimeError(message)
        print(f"[agent-stack-windows] 警告：{message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# ACL
# ---------------------------------------------------------------------------

def _get_dacl(path: str):
    _, advapi32, kernel32 = _api()
    old_acl = c_void_p()
    sd = c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        _win32_path(path), 1, 0x00000004,
        None, None, ctypes.byref(old_acl), None, ctypes.byref(sd),
    )
    if rc != 0:
        _raise_win32(rc, f"GetNamedSecurityInfoW({path})")
    return old_acl, sd


def _explicit_access(sid: c_void_p, mask: int, mode: int,
                     inheritance: int) -> _EXPLICIT_ACCESS:
    entry = _EXPLICIT_ACCESS()
    entry.grfAccessPermissions = mask
    entry.grfAccessMode = mode
    entry.grfInheritance = inheritance
    entry.Trustee.pMultipleTrustee = None
    entry.Trustee.MultipleTrusteeOperation = 0
    entry.Trustee.TrusteeForm = 0  # TRUSTEE_IS_SID
    entry.Trustee.TrusteeType = 0  # TRUSTEE_IS_UNKNOWN
    entry.Trustee.ptstrName = sid.value or 0
    return entry


def _tree_within_limit(path: str, limit: int = 3000) -> bool:
    """Bounded entry count to avoid slow NTFS inheritance propagation."""
    if not Path(path).is_dir():
        return True
    count = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for item in it:
                    count += 1
                    if count > limit:
                        return False
                    try:
                        if item.is_dir(follow_symlinks=False):
                            stack.append(item.path)
                    except OSError:  # noqa: swallow（父扫描遇坏链接跳过）
                        continue
        except OSError:  # noqa: swallow（无权限目录按超限保守跳过 ACL）
            return False
    return True


def _dacl_grants_appcontainer_read(path: str) -> bool:
    """True if path's DACL already lets AppContainer packages read+execute.

    C:\\ (and therefore Windows/Program Files/hosted toolchains) ships
    inherited ALL APPLICATION PACKAGES / ALL RESTRICTED APPLICATION PACKAGES
    RX ACEs. Re-setting an inheritable ACE there triggers NTFS propagation
    across tens of thousands of files (tens of seconds per launch), so reuse
    the existing grant instead of mutating the tree.
    """
    _, advapi32, kernel32 = _api()
    old_acl, sd = _get_dacl(path)
    if not old_acl.value:
        if sd.value:
            kernel32.LocalFree(sd)
        return False
    try:
        info = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(
            old_acl, ctypes.byref(info), ctypes.sizeof(info), 2
        ):
            return False
        targets: list[c_void_p] = []
        for text in ("S-1-15-2-1", "S-1-15-2-2"):
            sid = c_void_p()
            if advapi32.ConvertStringSidToSidW(text, ctypes.byref(sid)):
                targets.append(sid)
        try:
            for index in range(int(info.AceCount)):
                ace_ptr = c_void_p()
                if not advapi32.GetAce(old_acl, index, ctypes.byref(ace_ptr)):
                    continue
                if not ace_ptr.value:
                    continue
                header = ctypes.cast(
                    ace_ptr, ctypes.POINTER(_ACE_HEADER)
                ).contents
                if header.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                    continue
                if header.AceFlags & 0x08:  # INHERIT_ONLY_ACE
                    continue
                ace = ctypes.cast(
                    ace_ptr, ctypes.POINTER(_ACCESS_ALLOWED_ACE)
                ).contents
                # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE = 0x001200A9；
                # OS 内置 ACE 也可能保留 GENERIC_READ|GENERIC_EXECUTE（0xA0000000）。
                cmask = int(ace.Mask)
                if ((cmask & 0x001200A9) != 0x001200A9
                        and (cmask & 0xA0000000) != 0xA0000000):
                    continue
                sid_start = ctypes.c_void_p(ctypes.addressof(ace) + 8)
                for target in targets:
                    if advapi32.EqualSid(target, sid_start):
                        return True
        finally:
            for target in targets:
                kernel32.LocalFree(target)
        return False
    finally:
        if sd.value:
            kernel32.LocalFree(sd)


PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000


def _snapshot_dacl(path: str) -> tuple[bytes, bool]:
    """Save raw DACL security descriptor bytes and protection flag."""
    advapi32, kernel32 = _api()[1], _api()[2]
    _, sd = _get_dacl(path)
    if not sd.value:
        raise RuntimeError(f"GetNamedSecurityInfoW({path}) 无安全描述符")
    try:
        size = int(advapi32.GetSecurityDescriptorLength(sd))
        raw = ctypes.string_at(sd, size)
        control = ctypes.c_ushort()
        revision = DWORD()
        if not advapi32.GetSecurityDescriptorControl(
            sd, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise RuntimeError(f"GetSecurityDescriptorControl({path}) 失败")
        return raw, bool(control.value & 0x1000)
    finally:
        kernel32.LocalFree(sd)


def _restore_dacl(path: str, raw: bytes, was_protected: bool) -> None:
    advapi32 = _api()[1]
    buf = ctypes.create_string_buffer(raw, len(raw))
    present = BOOL()
    dacl = c_void_p()
    defaulted = BOOL()
    if not advapi32.GetSecurityDescriptorDacl(
        buf, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
    ):
        raise RuntimeError(f"GetSecurityDescriptorDacl({path}) 失败")
    flags = 0x00000004 | (
        PROTECTED_DACL_SECURITY_INFORMATION if was_protected
        else UNPROTECTED_DACL_SECURITY_INFORMATION
    )
    rc = advapi32.SetNamedSecurityInfoW(
        _win32_path(path), 1, flags, None, None,
        dacl if present.value else None, None,
    )
    if rc != 0:
        _raise_win32(rc, f"SetNamedSecurityInfoW(restore {path})")


def _apply_protected_dacl(
    sid: c_void_p, path: str, *, is_dir: bool, read_only_allow: bool
) -> None:
    """Replace DACL with a protected copy, optionally granting read-only SID.

    AppContainer 的 deny ACE 对 Package SID 不生效（访问检查只对宿主用户/组
    做拒绝判断）；要让只读/隐藏路径生效，只能把对象 DACL 设为受保护并重建：
    保留原显式/继承 ACE（去掉 INHERITED 标志）保证宿主访问，再按需给
    AppContainer SID 只读 ACE（隐藏时不加任何 Package SID allow）。
    """
    advapi32, kernel32 = _api()[1], _api()[2]
    old_acl, sd = _get_dacl(path)
    if not old_acl.value:
        if sd.value:
            kernel32.LocalFree(sd)
        raise RuntimeError(f"GetNamedSecurityInfoW({path}) 无 DACL")
    try:
        info = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(
            old_acl, ctypes.byref(info), ctypes.sizeof(info), 2
        ):
            raise RuntimeError(f"GetAclInformation({path}) 失败")
        buffer_size = ((int(info.AclBytesInUse) + 256 + 3) // 4) * 4
        new_acl = ctypes.create_string_buffer(buffer_size)
        new_acl_ptr = ctypes.cast(new_acl, c_void_p)
        if not advapi32.InitializeAcl(new_acl_ptr, buffer_size, 2):
            raise RuntimeError(f"InitializeAcl({path}) 失败")
        for index in range(int(info.AceCount)):
            ace_ptr = c_void_p()
            if not advapi32.GetAce(old_acl, index, ctypes.byref(ace_ptr)):
                continue
            if not ace_ptr.value:
                continue
            header = ctypes.cast(
                ace_ptr, ctypes.POINTER(_ACE_HEADER)
            ).contents
            ace_size = int(header.AceSize)
            raw_ace = ctypes.string_at(ace_ptr.value, ace_size)
            if header.AceType in (0, 1) and advapi32.EqualSid(
                sid, c_void_p(ace_ptr.value + 8)
            ):
                continue
            mutable = ctypes.create_string_buffer(raw_ace, ace_size)
            mutable[1] = bytes([mutable.raw[1] & ~0x10])
            if not advapi32.AddAce(
                new_acl_ptr, 2, 0xFFFFFFFF,
                ctypes.cast(mutable, c_void_p), ace_size,
            ):
                raise RuntimeError(f"AddAce({path}) 失败")
        if read_only_allow:
            inherit_flags = 0x3 if is_dir else 0  # OI|CI
            if not advapi32.AddAccessAllowedAceEx(
                new_acl_ptr, 2, inherit_flags, READ_GRANT_MASK, sid
            ):
                raise RuntimeError(f"AddAccessAllowedAceEx({path}) 失败")
        rc = advapi32.SetNamedSecurityInfoW(
            _win32_path(path), 1,
            0x00000004 | PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, new_acl_ptr, None,
        )
        if rc != 0:
            _raise_win32(rc, f"SetNamedSecurityInfoW(protected {path})")
    finally:
        if sd.value:
            kernel32.LocalFree(sd)


def _set_dacl_no_propagate(path: str, acl: c_void_p) -> int:
    """用老 API 只改对象自身 DACL，不做自动继承传播；返回 Win32 错误码。"""
    _, advapi32, _kernel32 = _api()
    file_sd = ctypes.create_string_buffer(64)
    file_sd.value = b"\x00" * 64
    if not advapi32.InitializeSecurityDescriptor(ctypes.byref(file_sd), 1):
        return ctypes.get_last_error()
    if not advapi32.SetSecurityDescriptorDacl(
        ctypes.byref(file_sd), True, acl, False
    ):
        return ctypes.get_last_error()
    if advapi32.SetFileSecurityW(
        _win32_path(path), 0x00000004, ctypes.byref(file_sd)
    ):
        return 0
    return ctypes.get_last_error()


_PUBLIC_PACKAGES_SID = c_void_p()


def _public_packages_sid() -> c_void_p:
    """ALL APPLICATION PACKAGES 只读授权用 SID（一次转换，进程内缓存）。"""
    if not _PUBLIC_PACKAGES_SID.value:
        _, advapi32, _kernel32 = _api()
        sid = c_void_p()
        if not advapi32.ConvertStringSidToSidW("S-1-15-2-1", ctypes.byref(sid)):
            _raise_win32(ctypes.get_last_error(), "ConvertStringSidToSidW(public)")
        _PUBLIC_PACKAGES_SID.value = sid.value
    return _PUBLIC_PACKAGES_SID


def apply_acl(
    sid: c_void_p,
    entries: list[dict[str, Any]],
    applied: list[str] | None = None,
    protected_restores: list[tuple[str, bytes, bool]] | None = None,
    no_propagate_paths: list[str] | None = None,
) -> list[str]:
    """按 SID 合并 allow/deny ACE；成功处理的路径实时写入 ``applied``。"""
    _, advapi32, kernel32 = _api()
    if applied is None:
        applied = []
    if protected_restores is None:
        protected_restores = []
    if no_propagate_paths is None:
        no_propagate_paths = []

    # 先处理受保护 DACL 的 deny/只读/hide 路径，再写普通 grant：必须
    # 在父目录可继承写 ACE 传播之前把目标设为 SE_DACL_PROTECTED，否则
    # 父目录的写权限会先继承到子项，而 AppContainer 的 deny ACE 对
    # Package SID 又不生效（只读文件会被写成功）。退出时按快照恢复。
    deny_entries = [e for e in entries if e.get("deny")]
    grant_entries = [e for e in entries if not e.get("deny")]
    for entry in deny_entries:
        path = entry["path"]
        if not Path(path).exists():
            _debug(f"跳过不存在路径的 ACL：{path}")
            continue
        try:
            is_dir = Path(path).is_dir()
        except OSError:  # noqa: swallow（无法判断类型时按计划继承标志处理）
            is_dir = entry.get("expected_kind") == "dir"
        mask = int(entry.get("mask", WRITE_DENY_MASK))
        hide = bool(mask & FILE_READ_DATA)
        with _acl_path_lock(path):
            _debug(f"acl start protected {'hide' if hide else 'readonly'} {path}")
            raw, was_protected = _snapshot_dacl(path)
            _apply_protected_dacl(
                sid, path, is_dir=is_dir, read_only_allow=not hide
            )
            protected_restores.append((path, raw, was_protected))
            _debug(f"acl end protected {path}")
            applied.append(path)

    for entry in sorted(grant_entries, key=lambda e: e["path"].lower()):
        path = entry["path"]
        if not Path(path).exists():
            _debug(f"跳过不存在路径的 ACL：{path}")
            continue
        try:
            is_dir = Path(path).is_dir()
        except OSError:  # noqa: swallow（无法判断类型时按计划继承标志处理）
            is_dir = entry.get("expected_kind") == "dir"
        mask = int(entry.get("mask", GENERIC_ALL))
        readonly_grant = (
            (mask & (GENERIC_WRITE | GENERIC_ALL | WRITE_DENY_MASK)) == 0
        )
        if (readonly_grant and not entry.get("explicit_read")
                and _dacl_grants_appcontainer_read(path)):
            _debug(f"acl skip existing appcontainer read {path}")
            continue
        if (readonly_grant and not entry.get("required")
                and is_dir and entry.get("inherit", True)
                and not _tree_within_limit(path)):
            _debug(
                f"跳过超大只读 PATH 树的 ACL 改写"
                f"（fail-closed，不递归传播）：{path}"
            )
            continue
        inheritance = (
            OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
            if is_dir and entry.get("inherit", True)
            else 0
        )
        public_read = bool(entry.get("public_read"))
        with _acl_path_lock(path):
            if public_read and _dacl_grants_appcontainer_read(path):
                _debug(f"acl skip existing public appcontainer read {path}")
                continue
            grant_sid = _public_packages_sid() if public_read else sid
            access = _explicit_access(
                grant_sid, mask, GRANT_ACCESS, inheritance
            )
            _debug(f"acl start grant {path}")
            old_acl, sd = _get_dacl(path)
            new_acl = c_void_p()
            rc = advapi32.SetEntriesInAclW(
                1, ctypes.byref(access), old_acl, ctypes.byref(new_acl)
            )
            if rc != 0:
                if sd.value:
                    kernel32.LocalFree(sd)
                _raise_win32(rc, f"SetEntriesInAclW({path})")
            no_propagate = bool(entry.get("no_propagate")) and not inheritance
            if no_propagate:
                # SetNamedSecurityInfoW / SetSecurityInfo 会触发自动继承传播：
                # 给 C:\hostedtoolcache 这类祖先目录补一条非继承 ACE 也会
                # 重新施加整棵子树继承模型，Python 工具链几万文件直接挂起。
                # 老 API SetFileSecurityW 只写对象自身 DACL、不传播，正好用于
                # 祖先目录的“仅遍历”ACE。
                rc = _set_dacl_no_propagate(path, new_acl)
            else:
                rc = advapi32.SetNamedSecurityInfoW(
                    _win32_path(path), 1, 0x00000004,
                    None, None, new_acl, None,
                )
            if new_acl.value:
                kernel32.LocalFree(new_acl)
            if sd.value:
                kernel32.LocalFree(sd)
            _debug(
                f"acl end {path} rc={rc} no_propagate={int(no_propagate)} "
                f"mask=0x{int(entry.get('mask', 0)):08x}"
            )
            if rc != 0:
                if rc == 5 and readonly_grant:
                    _debug(f"跳过无权修改 ACL 的只读路径：{path}")
                    continue
                _raise_win32(rc, f"SetNamedSecurityInfoW({path})")
            # public_read ACE 是持久的（ALL APPLICATION PACKAGES），不按会话
            # SID 清理；写入 applied 会让 cleanup 对整棵大目录再传播一次。
            if not public_read:
                applied.append(path)
            if no_propagate and rc == 0:
                no_propagate_paths.append(path)
    return applied


def parse_integrity_level(icacls_output: str) -> str:
    """从 ``icacls`` 输出解析 Mandatory Label 级别；缺省按 Medium 处理。"""
    match = re.search(
        r"Mandatory Label\\([A-Za-z]+) Mandatory Level",
        icacls_output or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return "m"
    level = match.group(1).lower()
    return {
        "low": "l",
        "medium": "m",
        "high": "h",
    }.get(level, "m")


def _icacls(path: str, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["icacls.exe", str(path), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def detect_integrity_level(path: str) -> str:
    try:
        proc = _icacls(path)
        if proc.returncode == 0:
            return parse_integrity_level(proc.stdout)
    except (OSError, subprocess.SubprocessError):  # noqa: swallow（查询失败时按默认 Medium 恢复）
        pass
    return "m"


def set_integrity_level(
    path: str, level: str, *, is_dir: bool, recursive: bool = False
) -> None:
    """用系统 icacls 设置/恢复 Mandatory Label。

    AppContainer 是 Low Integrity；仅给 DACL 写权限不足以写 Medium 标签对象。
    目录使用 CI/OI 继承，递归只用于需要修改既有文件的宿主可写树。
    """
    level = level.lower()
    if level not in {"l", "m", "h"}:
        raise ValueError(f"非法完整性级别：{level}")
    if is_dir:
        args = ["/setintegritylevel", f"(CI)(OI){level.upper()}"]
        if recursive:
            args.extend(["/T", "/C", "/Q"])
    else:
        args = ["/setintegritylevel", level.upper()]
    proc = _icacls(path, *args)
    if proc.returncode != 0:
        # 不把标签失败伪装成成功；但调用方决定是中止还是告警。
        raise RuntimeError(
            f"icacls 设置完整性级别失败 {path}: {proc.stderr.strip()}"
            or f"rc={proc.returncode}"
        )


def revoke_sid_aces(
    path: str, sid: c_void_p, *, no_propagate: bool = False,
) -> None:
    """删除该 AppContainer SID 在一个对象上的全部 ACE；失败只告警。"""
    _, advapi32, kernel32 = _api()
    try:
        old_acl, sd = _get_dacl(path)
        if not old_acl.value:
            if sd.value:
                kernel32.LocalFree(sd)
            return

        info = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(
            old_acl, ctypes.byref(info), ctypes.sizeof(info), 2
        ):
            if sd.value:
                kernel32.LocalFree(sd)
            return

        removed = 0
        for index in range(int(info.AceCount) - 1, -1, -1):
            ace_ptr = c_void_p()
            if not advapi32.GetAce(old_acl, index, ctypes.byref(ace_ptr)):
                continue
            if not ace_ptr.value:
                continue
            header = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType not in (0, 1):  # ACCESS_ALLOWED/DENIED_ACE_TYPE
                continue
            ace = ctypes.cast(
                ace_ptr, ctypes.POINTER(_ACCESS_ALLOWED_ACE)
            ).contents
            sid_start = ctypes.addressof(ace) + 8
            if advapi32.EqualSid(sid, ctypes.c_void_p(sid_start)):
                if advapi32.DeleteAce(old_acl, index):
                    removed += 1

        if removed == 0:
            if sd.value:
                kernel32.LocalFree(sd)
            return
        if no_propagate:
            rc = _set_dacl_no_propagate(path, old_acl)
        else:
            rc = advapi32.SetNamedSecurityInfoW(
                _win32_path(path), 1, 0x00000004,
                None, None, old_acl, None,
            )
        if sd.value:
            kernel32.LocalFree(sd)
        if rc != 0:
            print(
                f"[agent-stack-windows] 警告：清理 ACL 失败 {path} "
                f"Win32 {rc}", file=sys.stderr,
            )
    except Exception as exc:  # noqa: swallow（清理失败不能覆盖子进程退出码）
        print(
            f"[agent-stack-windows] 警告：清理 ACL 异常 {path}: "
            f"{type(exc).__name__}: {exc}", file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# 临时副本 / tmpfs 映射
# ---------------------------------------------------------------------------

def _safe_name(path: str) -> str:
    name = Path(path).name or "root"
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name)[:80] or "root"


def _external_symlink_targets(dest_root: Path, source_root: Path) -> list[str]:
    targets: list[str] = []
    source_norm = os.path.normcase(os.path.abspath(source_root))
    for root, dirs, files in os.walk(dest_root):
        for name in (*dirs, *files):
            link = Path(root) / name
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            if not os.path.isabs(target):
                target = str((link.parent / target).resolve())
            target = os.path.normpath(target)
            target_case = os.path.normcase(target)
            if target_case != source_norm and not target_case.startswith(
                source_norm + os.sep
            ):
                if target not in targets:
                    targets.append(target)
    return targets


def prepare_runtime_paths(spec: dict[str, Any]) -> dict[str, Any]:
    root = Path(spec["session_root"])
    root.mkdir(parents=True, exist_ok=True)
    home = root / "home"
    (home / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    (home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)

    mappings: dict[str, str] = {}
    extra_grants: list[dict[str, Any]] = []
    extra_denies: list[dict[str, Any]] = []

    # 显式声明的可写文件/目录必须在写 DACL 前存在；缺失父目录不递归创建，
    # 避免把调用方误写的多层路径悄悄变成宿主目录。
    for raw in spec.get("writable_files", ()):
        target = Path(raw)
        if target.exists():
            if target.is_dir():
                raise RuntimeError(f"writable_files 指向目录：{target}")
            continue
        if not target.parent.is_dir():
            raise RuntimeError(
                f"writable_files 的父目录不存在，拒绝递归创建：{target.parent}"
            )
        target.touch(exist_ok=True)

    for raw in spec.get("writable_paths", ()):
        target = Path(raw)
        if target.exists():
            if not target.is_dir():
                raise RuntimeError(f"writable_paths 不是目录：{target}")
            continue
        if not target.parent.is_dir():
            raise RuntimeError(
                f"writable_paths 的父目录不存在，拒绝递归创建：{target.parent}"
            )
        target.mkdir(exist_ok=True)

    # tmpfs：Windows 没有挂载点，统一用每会话空暂存目录/文件实现“写后丢弃”。
    # 已存在的宿主路径不删除、不重命名；对原路径加写拒绝 ACE，静态 argv/cwd
    # 改写指向暂存副本。动态拼接且未被改写的路径仍可能落到原目录并被拒。
    for index, raw in enumerate(spec.get("tmpfs_paths", ())):
        original = Path(raw)
        staging = root / "tmpfs" / f"{index:02d}"
        if original.is_file():
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.write_bytes(b"")
            mappings[str(original)] = str(staging)
            extra_grants.append({
                "path": str(staging),
                "mask": FULL_GRANT_MASK,
                "inherit": False,
                "expected_kind": "file",
            })
            extra_denies.append({
                "path": str(original),
                "mask": WRITE_DENY_MASK,
                "inherit": False,
                "expected_kind": "file",
                "deny": True,
            })
            continue

        # 目录或尚不存在的路径都映射到空暂存目录。
        staging.mkdir(parents=True, exist_ok=True)
        mappings[str(original)] = str(staging)
        extra_grants.append({
            "path": str(staging),
            "mask": FULL_GRANT_MASK,
            "inherit": True,
            "expected_kind": "dir",
        })
        if original.exists():
            extra_denies.append({
                "path": str(original),
                "mask": WRITE_DENY_MASK,
                "inherit": True,
                "expected_kind": "dir",
                "deny": True,
            })

    # overlay：完整复制源树，写入只落在副本。
    overlay_root = root / "overlay"
    overlay_sources = spec.get("overlay_paths", ())
    for index, raw in enumerate(overlay_sources):
        source = Path(raw)
        if not source.is_dir():
            raise RuntimeError(f"overlay 源路径不是目录：{source}")
        destination = overlay_root / f"{index:02d}-{_safe_name(str(source))}"
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(source, destination, symlinks=True)
        mappings[str(source)] = str(destination)
        extra_grants.append({
            "path": str(destination),
            "mask": GENERIC_ALL,
            "inherit": True,
            "expected_kind": "dir",
        })
        for target in _external_symlink_targets(destination, source):
            if Path(target).exists():
                extra_grants.append({
                    "path": target,
                    "mask": GENERIC_READ | 0x20000000,
                    "inherit": Path(target).is_dir(),
                    "expected_kind": "dir" if Path(target).is_dir() else "file",
                })

    spec["mappings"] = mappings
    if overlay_sources:
        spec["overlay_root"] = str(overlay_root)

    # 会话根本身需要可遍历/可写（HOME、副本都在其下）。
    extra_grants.append({
        "path": str(root),
        "mask": FULL_GRANT_MASK,
        "inherit": True,
        "expected_kind": "dir",
    })

    return {
        "root": str(root),
        "home": str(home),
        "mappings": mappings,
        "extra_grants": extra_grants,
        "extra_denies": extra_denies,
    }


# ---------------------------------------------------------------------------
# Job / 进程
# ---------------------------------------------------------------------------

def create_job(spec: dict[str, Any]) -> c_void_p:
    kernel32 = _api()[2]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise RuntimeError("CreateJobObjectW 失败")

    limits = spec.get("job") or {}
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

    active = int(limits.get("active_process_limit", 128) or 0)
    if active > 0:
        flags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        info.BasicLimitInformation.ActiveProcessLimit = active

    process_memory = int(limits.get("process_memory_limit", 0) or 0)
    job_memory = int(limits.get("job_memory_limit", 0) or 0)
    if process_memory > 0:
        flags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = process_memory
    if job_memory > 0:
        flags |= JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = job_memory

    info.BasicLimitInformation.LimitFlags = flags
    rc = kernel32.SetInformationJobObject(
        job, 9, ctypes.byref(info), ctypes.sizeof(info)
    )
    if not rc:
        raise RuntimeError("SetInformationJobObjectW 失败")
    return job


def _capability_sids(allow_network: bool):
    advapi32 = _api()[1]
    sids: list[c_void_p] = []
    if not allow_network:
        return None, sids

    strings = [INTERNET_CLIENT_SID]
    # privateNetworkClientServer 允许访问家庭/办公内网；它不包含 loopback
    # 豁免。若未来需要本机回环，必须显式 CheckNetIsolation 并在退出时删除，
    # 不能把 loopback 当成默认网络能力。
    strings.append(PRIVATE_NETWORK_CLIENT_SERVER_SID)
    for value in strings:
        sid = c_void_p()
        if not advapi32.ConvertStringSidToSidW(value, ctypes.byref(sid)):
            raise RuntimeError(f"ConvertStringSidToSidW({value}) 失败")
        sids.append(sid)

    array = (_SID_AND_ATTRIBUTES * len(sids))()
    for index, sid in enumerate(sids):
        array[index].Sid = sid
        array[index].Attributes = 0x00000004  # SE_GROUP_ENABLED
    return array, sids


def _inheritable_std_handle(handle: HANDLE) -> HANDLE:
    kernel32 = _api()[2]
    duplicated = HANDLE()
    current = kernel32.GetCurrentProcess()
    rc = kernel32.DuplicateHandle(
        current, handle, current, ctypes.byref(duplicated),
        0, True, 0x00000002,  # DUPLICATE_SAME_ACCESS
    )
    if not rc:
        raise RuntimeError("DuplicateHandle(stdio) 失败")
    return duplicated


def _acquire_acl_mutex(path: str = "") -> HANDLE | None:
    """按路径串行化同一条 DACL 的读-改-写。

    多个沙箱会话（run-local -j4 / 并行 Unit）会同时修改同一个祖先目录的
    DACL；不加锁时后写者会覆盖先写者刚加的 SID ACE，导致子进程突然
    Access denied（退出码 0xFFFFFFFF）。锁只包住**单条路径**的 ACL 变更段，
    不同路径可并行；若全局共用一个 mutex，一个慢的继承传播（例如大型
    只读仓库）会让所有其它沙箱清理排队超过 45s 超时。拿不到锁时告警后
    继续，不让清理卡死。
    """
    try:
        kernel32 = _api()[2]
        kernel32.CreateMutexW.restype = HANDLE
        kernel32.CreateMutexW.argtypes = [c_void_p, BOOL, LPCWSTR]
        kernel32.WaitForSingleObject.restype = DWORD
        kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
        kernel32.ReleaseMutex.restype = BOOL
        kernel32.ReleaseMutex.argtypes = [HANDLE]
        kernel32.CloseHandle.restype = BOOL
        kernel32.CloseHandle.argtypes = [HANDLE]
        digest = hashlib.sha256(path_key(path).encode("utf-8")).hexdigest()[:32]
        name = f"Local\\agent-stack-acl-{digest}"
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return None
        waited = kernel32.WaitForSingleObject(handle, 180000)
        if waited not in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED
            print(
                "[agent-stack-windows] 警告：等待 ACL 变更锁超时，继续执行",
                file=sys.stderr,
            )
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception:  # noqa: BLE001  # noqa: swallow（锁不可用不应阻断沙箱本身）
        return None


def _release_acl_mutex(handle: HANDLE | None) -> None:
    if not handle:
        return
    try:
        kernel32 = _api()[2]
        kernel32.ReleaseMutex(handle)
        kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001  # noqa: swallow（释放失败不覆盖退出码）
        pass


@contextmanager
def _acl_path_lock(path: str = ""):
    """只锁一条路径的 DACL 读-改-写（毫秒级），不锁整轮 apply/树遍历。"""
    handle = _acquire_acl_mutex(path)
    try:
        yield
    finally:
        _release_acl_mutex(handle)


def _cmd_command_line(inner: list[str]) -> str | None:
    """cmd.exe 的 /s /c 命令串必须按 cmd 自己的引号规则拼接。

    subprocess.list2cmdline 会给内部引号加反斜杠转义（``\"``），cmd.exe
    不认识这种转义，会把整条 python/pytest 命令弄坏。这里只给外层加引号，
    并把 /s 放在 /c 前让 cmd 剥掉最外一层引号、其余原样保留。
    """
    if len(inner) < 3:
        return None
    exe = ntpath.basename(str(inner[0])).lower()
    if exe not in ("cmd", "cmd.exe"):
        return None
    lowered = [str(x).lower() for x in inner]
    if "/c" not in lowered[1:]:
        return None
    idx = lowered.index("/c", 1)
    if idx + 1 >= len(inner):
        return None
    cmd_text = " ".join(str(x) for x in inner[idx + 1:])
    flags = [str(x) for x in inner[1:idx] if str(x).lower() != "/c"]
    flag_text = " ".join(flags + ["/c"]) if flags else "/c"
    if "/s" not in [f.lower() for f in flags]:
        flag_text = "/s " + flag_text
    return f'"{inner[0]}" {flag_text} "{cmd_text}"'


def spawn_child(
    spec: dict[str, Any],
    inner: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    sid: c_void_p,
    job: HANDLE,
) -> int:
    kernel32 = _api()[2]

    command_line = _cmd_command_line(inner)
    if command_line is None:
        command_line = subprocess.list2cmdline([str(x) for x in inner])
    command_buffer = ctypes.create_unicode_buffer(command_line)

    env_text = "".join(f"{key}={value}\0" for key, value in env.items()) + "\0"
    env_buffer = ctypes.create_unicode_buffer(env_text)

    capabilities, capability_sids = _capability_sids(bool(spec.get("allow_network")))
    security = _SECURITY_CAPABILITIES()
    security.AppContainerSid = sid
    security.Capabilities = capabilities
    security.CapabilityCount = len(capability_sids)
    security.Reserved = 0

    attribute_size = c_size_t(0)
    kernel32.InitializeProcThreadAttributeList(
        None, 1, 0, ctypes.byref(attribute_size)
    )
    attribute_buffer = ctypes.create_string_buffer(attribute_size.value)
    if not kernel32.InitializeProcThreadAttributeList(
        attribute_buffer, 1, 0, ctypes.byref(attribute_size)
    ):
        raise RuntimeError("InitializeProcThreadAttributeList 失败")
    if not kernel32.UpdateProcThreadAttribute(
        attribute_buffer, 0,
        PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
        ctypes.byref(security), ctypes.sizeof(security), None, None,
    ):
        raise RuntimeError("UpdateProcThreadAttribute(SECURITY_CAPABILITIES) 失败")

    startup = _STARTUPINFOEXW()
    startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
    startup.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
    std_handles = [
        _inheritable_std_handle(kernel32.GetStdHandle(-10)),
        _inheritable_std_handle(kernel32.GetStdHandle(-11)),
        _inheritable_std_handle(kernel32.GetStdHandle(-12)),
    ]
    startup.StartupInfo.hStdInput = std_handles[0]
    startup.StartupInfo.hStdOutput = std_handles[1]
    startup.StartupInfo.hStdError = std_handles[2]
    startup.lpAttributeList = ctypes.cast(attribute_buffer, c_void_p)

    process_info = _PROCESS_INFORMATION()
    flags = (
        CREATE_UNICODE_ENVIRONMENT
        | EXTENDED_STARTUPINFO_PRESENT
        | CREATE_SUSPENDED
    )
    created = kernel32.CreateProcessW(
        None,
        command_buffer,
        None,
        None,
        True,
        flags,
        env_buffer,
        cwd,
        ctypes.byref(startup),
        ctypes.byref(process_info),
    )
    if not created:
        error = ctypes.get_last_error()
        raise RuntimeError(f"CreateProcessW 失败：{ctypes.WinError(error)}")

    try:
        if not kernel32.AssignProcessToJobObject(job, process_info.hProcess):
            raise RuntimeError("AssignProcessToJobObject 失败")
        _debug(f"process created pid={process_info.dwProcessId}; resuming")
        kernel32.ResumeThread(process_info.hThread)
        _debug("waiting child")
        kernel32.WaitForSingleObject(process_info.hProcess, 0xFFFFFFFF)
        _debug("child exited")
        exit_code = DWORD(0)
        if not kernel32.GetExitCodeProcess(
            process_info.hProcess, ctypes.byref(exit_code)
        ):
            raise RuntimeError("GetExitCodeProcess 失败")
        return int(exit_code.value)
    finally:
        for handle in (
            process_info.hThread,
            process_info.hProcess,
            *std_handles,
        ):
            if handle:
                kernel32.CloseHandle(handle)
        for capability_sid in capability_sids:
            if capability_sid.value:
                _api()[1].FreeSid(capability_sid)


# ---------------------------------------------------------------------------
# 生命周期
# ---------------------------------------------------------------------------

def run(spec: dict[str, Any], inner: list[str]) -> int:
    profile_name = spec["profile_name"]
    sid: c_void_p | None = None
    job: HANDLE | None = None
    applied_paths: list[str] = []
    original_paths: list[str] = []
    integrity_restores: list[tuple[str, str, bool]] = []

    try:
        prepared = prepare_runtime_paths(spec)
        spec["home"] = prepared["home"]

        # cwd/argv 改写在副本准备完成后进行。
        mappings = prepared["mappings"]
        cwd = map_cwd(spec["cwd"], mappings)
        inner = rewrite_argv_for_mappings(inner, mappings)

        _debug(f"prepared session_root={spec['session_root']} cwd={cwd}")
        sid = create_profile(profile_name)
        _debug(f"profile created sid={sid.value}")

        grants = list(spec.get("grants", ())) + prepared["extra_grants"]
        denies = list(spec.get("denies", ())) + prepared["extra_denies"]
        deny_keys = {path_key(str(e.get("path", ""))) for e in denies}
        grants = [
            g for g in grants
            if path_key(str(g.get("path", ""))) not in deny_keys
        ]
        for entry in grants + denies:
            if entry.get("path") not in original_paths:
                original_paths.append(entry["path"])

        protected_restores: list[tuple[str, bytes, bool]] = []
        no_propagate_paths: list[str] = []
        apply_acl(
            sid, grants + denies, applied_paths,
            protected_restores=protected_restores,
            no_propagate_paths=no_propagate_paths,
        )
        _debug(f"acl applied paths={len(applied_paths)} grants={len(grants)} denies={len(denies)}")

        # Low Integrity 标签：只处理宿主侧、确实需要写且没有被显式 deny 的
        # 路径。会话临时根会整体删除，不需要改标签。
        denied_paths = {
            str(e.get("path", "")).lower()
            for e in denies
            if e.get("path")
        }
        session_root = Path(spec["session_root"])
        try:
            session_root_resolved = session_root.resolve()
        except OSError:  # noqa: swallow（路径不存在时用字符串前缀兜底）
            session_root_resolved = session_root

        for entry in grants:
            path = str(entry.get("path", ""))
            if not path or not (int(entry.get("mask", 0)) & GENERIC_WRITE):
                continue
            if path.lower() in denied_paths:
                continue
            target = Path(path)
            if not target.exists():
                continue
            try:
                under_session_root = target.resolve().is_relative_to(
                    session_root_resolved
                )
            except OSError:  # noqa: swallow（无法解析时用字符串前缀兜底）
                under_session_root = path.lower().startswith(
                    str(session_root).lower()
                )

            is_dir = target.is_dir()
            original_level = (
                detect_integrity_level(path)
                if not under_session_root else "m"
            )
            set_integrity_level(
                path, "l", is_dir=is_dir, recursive=is_dir
            )
            if not under_session_root:
                # 会话根会整体删除；宿主可写树退出后恢复原标签。
                integrity_restores.append(
                    (path, original_level, is_dir)
                )

        _debug("integrity tags applied")
        env = build_child_env(spec, home=prepared["home"])
        job = create_job(spec)
        _debug(f"job created; spawning {inner!r}")
        return spawn_child(
            spec, inner, cwd=cwd, env=env, sid=sid, job=job
        )
    finally:
        # 恢复宿主可写路径的原始完整性标签；失败只告警，不覆盖子进程退出码。
        for path, level, is_dir in reversed(integrity_restores):
            try:
                set_integrity_level(
                    path, level, is_dir=is_dir, recursive=is_dir
                )
            except Exception as exc:  # noqa: BLE001（清理失败不能改变退出码）
                print(
                    f"[agent-stack-windows] 警告：恢复完整性标签失败 "
                    f"{path}: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )

        # 先撤销宿主原始路径上的 ACE，再删 profile；临时副本随目录删除。
        if sid is not None:
            restored_paths = set()
            for path, raw, was_protected in protected_restores:
                try:
                    with _acl_path_lock(path):
                        _restore_dacl(path, raw, was_protected)
                    restored_paths.add(path)
                except Exception as exc:  # noqa: BLE001（清理失败只告警）
                    print(
                        f"[agent-stack-windows] 警告：恢复 DACL 失败 {path}: "
                        f"{type(exc).__name__}: {exc}",
                        file=sys.stderr,
                    )
            no_propagate_set = set(no_propagate_paths)
            for path in original_paths:
                if path in applied_paths and path not in restored_paths:
                    with _acl_path_lock(path):
                        revoke_sid_aces(
                            path, sid,
                            no_propagate=path in no_propagate_set,
                        )
            _api()[1].FreeSid(sid)
        if job is not None:
            _api()[2].CloseHandle(job)
        delete_profile(profile_name)
        root = spec.get("session_root")
        if root:
            shutil.rmtree(root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--" not in args:
        print(
            "usage: sandbox_windows_launch <encoded-json-spec> -- <argv...>",
            file=sys.stderr,
        )
        return 2
    separator = args.index("--")
    if separator == 0 or separator + 1 >= len(args):
        print("sandbox_windows_launch: 缺少 spec 或 inner argv", file=sys.stderr)
        return 2

    encoded = args[0]
    inner = args[separator + 1:]
    try:
        spec = decode_spec(encoded)
        return run(spec, inner)
    except Exception:  # noqa: BLE001（启动器必须把任何失败变成非 0，不裸跑）
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
