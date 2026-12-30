"""只读的整机内存与 CPU 计数器适配器（仅标准库）。

容量层只在这里处理平台差异。读数失败必须返回 ``known=False`` 或抛给
``capacity`` 转成带原因的 unknown，不能把“没有数据”伪造成 0MB/0%。

Windows 使用 kernel32 的 GlobalMemoryStatusEx/GetSystemTimes；Linux 读
/proc；macOS 优先通过 libc 调 host_statistics64/host_statistics，失败时
退回 ``sysctl``/``vm_stat`` 文本。CPU 这里只返回累计 jiffies/100ns/ticks，
差值与百分比由 capacity 计算，便于注入和跨平台测试。

负载（:func:`load_average`）在 Windows 上没有原生口径，诚实返回 ``None``；
磁盘（:func:`disk_usage`）三平台都走标准库 ``shutil.disk_usage``。进程峰值
见 :func:`process_peak_reading`：取不到时 ``peak_mb=None`` 且带原因，旧的
float 接口 :func:`process_peak_mb` 仍以 ``0.0`` 作为“无样本”哨兵。
"""
from __future__ import annotations

import ctypes
import math
import os
import shutil
import sys
from pathlib import Path

__all__ = ["MemoryReading", "CpuReading", "CpuTimes", "PsiReading",
           "DiskReading", "PeakReading",
           "memory_status", "cpu_times", "psi_pressure", "disk_usage",
           "load_average", "process_peak_mb", "process_peak_reading",
           "linux_memory_from_text", "linux_cpu_times_from_text",
           "linux_psi_from_text", "macos_memory_from_counts",
           "macos_cpu_times_from_ticks"]


class MemoryReading(int):
    """兼容旧 ``int`` 接口；unknown 的整数值为 0，但 ``known=False``。"""

    def __new__(cls, avail_mb: int | None, total_mb: int | None = None,
                source: str = "unknown", reason: str = ""):
        known = avail_mb is not None
        value = max(0, int(avail_mb)) if known else 0
        obj = int.__new__(cls, value)
        obj.total_mb = max(0, int(total_mb)) if total_mb is not None else None
        obj.source = str(source or "unknown")
        obj.reason = str(reason or "")
        obj._known = known
        return obj

    @property
    def known(self) -> bool:
        return self._known

    @property
    def avail_mb(self) -> int | None:
        return int(self) if self.known else None

    def as_dict(self) -> dict:
        return {"known": self.known, "avail_mb": self.avail_mb,
                "total_mb": self.total_mb, "source": self.source,
                "reason": self.reason}


class CpuReading(float):
    """兼容旧 ``float`` 接口；unknown 的浮点值为 0，但 ``known=False``。"""

    def __new__(cls, percent: float | None, source: str = "unknown",
                reason: str = ""):
        known = percent is not None
        value = max(0.0, min(100.0, float(percent))) if known else 0.0
        obj = float.__new__(cls, value)
        obj.source = str(source or "unknown")
        obj.reason = str(reason or "")
        obj._known = known
        return obj

    @property
    def known(self) -> bool:
        return self._known

    @property
    def percent(self) -> float | None:
        return float(self) if self.known else None

    def as_dict(self) -> dict:
        return {"known": self.known, "percent": self.percent,
                "source": self.source, "reason": self.reason}


class CpuTimes:
    def __init__(self, idle: int, total: int, source: str) -> None:
        self.idle = max(0, int(idle))
        self.total = max(0, int(total))
        self.source = str(source)


class PsiReading:
    """Linux PSI 可选只读采集；无 PSI 内核/非 Linux 时 known=False 静默降级。"""

    def __init__(self, *, cpu_some: float | None = None,
                 memory_some: float | None = None,
                 memory_full: float | None = None,
                 source: str = "unknown", reason: str = "") -> None:
        self.cpu_some = cpu_some
        self.memory_some = memory_some
        self.memory_full = memory_full
        self.source = str(source or "unknown")
        self.reason = str(reason or "")
        self.known = cpu_some is not None or memory_some is not None

    @property
    def high(self) -> bool:
        """高压判据：memory full some-avg10 ≥ 25 或 cpu some-avg10 ≥ 70。"""
        if not self.known:
            return False
        mem = max(self.memory_full or 0.0, self.memory_some or 0.0)
        cpu = self.cpu_some or 0.0
        return mem >= 25.0 or cpu >= 70.0

    def as_dict(self) -> dict:
        return {"known": self.known, "cpu_some_avg10": self.cpu_some,
                "memory_some_avg10": self.memory_some,
                "memory_full_avg10": self.memory_full,
                "high": self.high, "source": self.source,
                "reason": self.reason}


def linux_psi_from_text(cpu_text: str = "", memory_text: str = "") -> PsiReading:
    """解析 /proc/pressure/{cpu,memory} 文本（some/full avg10）。"""
    def _avg10(text: str, kind: str) -> float | None:
        for line in str(text or "").splitlines():
            parts = line.split()
            if not parts or parts[0] != kind:
                continue
            for token in parts[1:]:
                if token.startswith("avg10="):
                    try:
                        return max(0.0, float(token.split("=", 1)[1]))
                    except ValueError:  # noqa: swallow（单字段坏值按未知处理，其余字段照读）
                        return None
        return None

    cpu_some = _avg10(cpu_text, "some")
    mem_some = _avg10(memory_text, "some")
    mem_full = _avg10(memory_text, "full")
    if cpu_some is None and mem_some is None and mem_full is None:
        return PsiReading(source="/proc/pressure", reason="PSI 文件缺失或字段无效")
    return PsiReading(cpu_some=cpu_some, memory_some=mem_some,
                      memory_full=mem_full, source="/proc/pressure", reason="")


def psi_pressure(platform_name: str | None = None) -> PsiReading:
    """Linux PSI 可选只读采集；其他平台/无 PSI 内核静默降级 known=False。"""
    name = platform_name or sys.platform
    if not str(name).startswith("linux"):
        return PsiReading(source=f"{name}:psi_unavailable",
                          reason=f"平台 {name} 无 PSI，降级为内存/CPU 指标")
    cpu_path = Path("/proc/pressure/cpu")
    mem_path = Path("/proc/pressure/memory")
    if not cpu_path.exists() and not mem_path.exists():
        return PsiReading(source="/proc/pressure",
                          reason="内核未启用 PSI（/proc/pressure 不存在）")
    try:
        cpu_text = cpu_path.read_text(encoding="utf-8") if cpu_path.exists() else ""
        mem_text = mem_path.read_text(encoding="utf-8") if mem_path.exists() else ""
    except OSError as exc:
        return PsiReading(source="/proc/pressure", reason=f"读取失败：{exc}")
    return linux_psi_from_text(cpu_text, mem_text)


class DiskReading:
    """磁盘容量读数；读不到时 ``known=False``，容量字段为 ``None``。

    与 :class:`MemoryReading` 同一诚实口径：**不把“没有数据”伪造成 0MB**。
    ``total_mb/used_mb/free_mb`` 均为 MiB（按 1024^2 换算）。
    """

    def __init__(self, total_mb: int | None = None, used_mb: int | None = None,
                 free_mb: int | None = None, *, source: str = "shutil.disk_usage",
                 reason: str = "") -> None:
        self.known = total_mb is not None and free_mb is not None
        self.total_mb = total_mb
        self.used_mb = used_mb
        self.free_mb = free_mb
        self.source = str(source or "unknown")
        self.reason = str(reason or "")

    def as_dict(self) -> dict:
        return {"known": self.known, "total_mb": self.total_mb,
                "used_mb": self.used_mb, "free_mb": self.free_mb,
                "source": self.source, "reason": self.reason}


def disk_usage(path: str | os.PathLike = ".",
               platform_name: str | None = None) -> DiskReading:
    """``path`` 所在卷的总/已用/可用空间（MiB）。

    三平台都由标准库 :func:`shutil.disk_usage` 提供真实值（Windows 同样
    支持，路径含空格/中文由 ``pathlib`` 处理）。路径不存在、无权限或卷不可用
    时返回 ``known=False`` 且原因非空，而不是 0。
    """
    name = platform_name or sys.platform
    try:
        usage = shutil.disk_usage(os.fspath(path))
    except (OSError, ValueError) as exc:
        return DiskReading(source=f"{name}:shutil.disk_usage",
                           reason=f"{type(exc).__name__}: {exc}")
    mb = 1024 * 1024
    return DiskReading(int(usage.total // mb), int(usage.used // mb),
                      int(usage.free // mb),
                      source="shutil.disk_usage", reason="")


def load_average(platform_name: str | None = None) -> tuple[float, float, float] | None:
    """1/5/15 分钟系统平均负载；取不到返回 ``None``（不是 0.0）。

    Linux/macOS 走 :func:`os.getloadavg`（真实值）。Windows 没有原生
    loadavg 概念，``os.getloadavg`` 不存在或抛 OSError —— 诚实返回
    ``None``；调用方应显示“不可用”，不得显示 0。
    """
    name = platform_name or sys.platform
    # Windows 没有原生 loadavg（os.getloadavg 不存在）；其它未接入平台同样
    # 诚实返回 None，而不是回退成宿主 OS 的读数或伪造 0。
    if name == "win32" or not (name.startswith("linux") or name == "darwin"):
        return None
    getter = getattr(os, "getloadavg", None)
    if getter is None:
        return None
    try:
        values = getter()
    except (OSError, AttributeError, ValueError):  # noqa: swallow（系统不提供 loadavg 时返回 None，调用方显示不可用而不是伪造 0）
        return None
    try:
        return tuple(float(v) for v in values[:3])  # type: ignore[return-value]
    except (TypeError, ValueError):  # noqa: swallow（loadavg 值不可转成数字时返回 None，按读数不可用显示）
        return None


def _unknown_memory(source: str, reason: str) -> MemoryReading:
    return MemoryReading(None, None, source, reason)


def linux_memory_from_text(text: str) -> MemoryReading:
    info: dict[str, int] = {}
    try:
        for line in text.splitlines():
            key, _, rest = line.partition(":")
            fields = rest.split()
            if fields and fields[0].isdigit():
                info[key] = int(fields[0])
    except (ValueError, IndexError) as exc:
        return _unknown_memory("/proc/meminfo", f"解析失败：{exc}")
    avail_kb = info.get("MemAvailable")
    if avail_kb is None:
        return _unknown_memory("/proc/meminfo", "缺少 MemAvailable 字段")
    # /proc 的 kB 是 KiB；沿用容量层旧口径，整除 1024 得 MiB。
    avail_mb = max(0, avail_kb // 1024)
    total_kb = info.get("MemTotal")
    total_mb = (total_kb // 1024) if total_kb is not None else None
    return MemoryReading(avail_mb, total_mb, "/proc/meminfo", "")


def _linux_memory() -> MemoryReading:
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError as exc:
        return _unknown_memory("/proc/meminfo", f"读取失败：{exc}")
    return linux_memory_from_text(text)


def linux_cpu_times_from_text(text: str) -> CpuTimes:
    first = ""
    for line in text.splitlines():
        if line.startswith("cpu "):
            first = line
            break
    if not first:
        raise OSError("/proc/stat 缺少汇总 cpu 行")
    values = [int(x) for x in first.split()[1:]]
    if len(values) < 4 or any(x < 0 for x in values):
        raise OSError("/proc/stat cpu 字段无效")
    # user nice system idle iowait irq softirq steal guest guest_nice。
    # 与 capacity 旧口径一致：idle+iowait，total 为全部字段之和。
    return CpuTimes(values[3] + (values[4] if len(values) > 4 else 0),
                    sum(values), "/proc/stat")


def _linux_cpu_times() -> CpuTimes:
    return linux_cpu_times_from_text(
        Path("/proc/stat").read_text(encoding="utf-8"))


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32),
                ("dwHighDateTime", ctypes.c_uint32)]


def _windows_memory() -> MemoryReading:
    source = "GlobalMemoryStatusEx(kernel32)"
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        function = kernel32.GlobalMemoryStatusEx
        function.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
        function.restype = ctypes.c_int32
        if not function(ctypes.byref(status)):
            error = ctypes.get_last_error()
            return _unknown_memory(source, f"调用失败 WinError {error}")
        return MemoryReading(status.ullAvailPhys // (1024 * 1024),
                            status.ullTotalPhys // (1024 * 1024), source, "")
    except (AttributeError, OSError, ValueError) as exc:
        return _unknown_memory(source, f"{type(exc).__name__}: {exc}")


def _filetime_value(value: _FILETIME) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _windows_cpu_times() -> CpuTimes:
    source = "GetSystemTimes(kernel32)"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel32.GetSystemTimes
    function.argtypes = [ctypes.POINTER(_FILETIME),
                         ctypes.POINTER(_FILETIME),
                         ctypes.POINTER(_FILETIME)]
    function.restype = ctypes.c_int32
    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not function(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError(f"GetSystemTimes 失败 WinError {ctypes.get_last_error()}")
    idle_ticks = _filetime_value(idle)
    # kernel 时间已包含 idle；total = kernel + user，不能再加 idle。
    total = _filetime_value(kernel) + _filetime_value(user)
    return CpuTimes(idle_ticks, total, source)


# mach/machine.h: CPU_STATE_USER/SYSTEM/IDLE/NICE = 0/1/2/3。
_MACHO_CPU_IDLE = 2
_HOST_CPU_LOAD_INFO = 3
_HOST_VM_INFO64 = 4
_HOST_VM_INFO64_COUNT = 40
_HOST_VM_INFO_COUNT = 22


MACOS_MEM_MACH_SOURCE = ("host_statistics64(HOST_VM_INFO64)+"
                         "sysctl(hw.pagesize/hw.memsize)")
MACOS_MEM_VMSTAT_SOURCE = ("vm_stat+sysctl(hw.pagesize/hw.memsize)")


def macos_memory_from_counts(free: int, inactive: int, page_size: int,
                             total_bytes: int, *,
                             source: str = MACOS_MEM_MACH_SOURCE) -> MemoryReading:
    src = str(source or MACOS_MEM_MACH_SOURCE)
    if page_size <= 0 or free < 0 or inactive < 0 or total_bytes < 0:
        return _unknown_memory(src, "Mach VM 计数或页大小无效")
    # 与常见 macOS 可用内存口径一致：free + inactive；inactive 可被回收。
    avail_bytes = (int(free) + int(inactive)) * int(page_size)
    return MemoryReading(avail_bytes // (1024 * 1024),
                         int(total_bytes) // (1024 * 1024), src, "")


def macos_cpu_times_from_ticks(ticks) -> CpuTimes:
    values = tuple(int(x) for x in ticks)
    if len(values) < 4 or any(x < 0 for x in values):
        raise OSError("host_statistics CPU 计数无效")
    return CpuTimes(values[_MACHO_CPU_IDLE], sum(values[:4]),
                    "host_statistics(HOST_CPU_LOAD_INFO)")


def _libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


def _sysctl_uint64(name: str) -> int:
    libc = _libc()
    function = libc.sysctlbyname
    function.argtypes = [ctypes.c_char_p, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p,
                         ctypes.c_size_t]
    function.restype = ctypes.c_int
    value = ctypes.c_uint64(0)
    size = ctypes.c_size_t(ctypes.sizeof(value))
    if function(os.fsencode(name), ctypes.byref(value), ctypes.byref(size),
                None, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f"sysctlbyname({name}) 失败")
    # hw.pagesize 是 4 字节 int，hw.memsize 是 8 字节 uint64；两者都写入
    # 预留的 8 字节缓冲。macOS 支持的 x86_64/arm64 均为小端。
    if size.value not in (4, 8):
        raise OSError(f"sysctlbyname({name}) 返回长度 {size.value} 无效")
    return int(value.value)


def _macos_mach_memory() -> MemoryReading:
    source = "host_statistics64(HOST_VM_INFO64)"
    libc = _libc()
    mach_host_self = libc.mach_host_self
    mach_host_self.restype = ctypes.c_uint32
    host = mach_host_self()
    function = libc.host_statistics64
    function.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_uint32)]
    function.restype = ctypes.c_int
    # 40 个 integer_t 覆盖当前 vm_statistics64；38/17/14 是旧 rev2/rev1/rev0
    # 长度。这里只读取前三个 natural_t，短结构也能取得 free/inactive。
    last_error = "unknown"
    for count in (_HOST_VM_INFO64_COUNT, 38, 17, 14):
        buffer_type = ctypes.c_uint32 * count
        buffer = buffer_type()
        actual = ctypes.c_uint32(count)
        result = function(host, _HOST_VM_INFO64, buffer, ctypes.byref(actual))
        if result == 0 and actual.value >= 3:
            page_size = _sysctl_uint64("hw.pagesize")
            total_bytes = _sysctl_uint64("hw.memsize")
            return macos_memory_from_counts(
                buffer[0], buffer[2], page_size, total_bytes)
        last_error = f"kern_return={result}, count={actual.value}"
    raise OSError(f"host_statistics64 失败：{last_error}")


def _run_text(command: list[str]) -> str:
    # runtime 属于底层，直接依赖 ports 不违反分层；同时避免新增第二套
    # subprocess 执行收口（scripts/test-layering.py 会统计直接调用）。
    from agent_stack.ports import exec as PEXEC
    completed = PEXEC.run(command, timeout=3)
    if not completed.ok:
        raise OSError(f"{command[0]} 退出码 {completed.rc}: "
                      f"{completed.err.strip()[:160]}")
    return completed.out


def _macos_command_memory() -> MemoryReading:
    page_size = int(_run_text(["sysctl", "-n", "hw.pagesize"]).strip())
    total_bytes = int(_run_text(["sysctl", "-n", "hw.memsize"]).strip())
    text = _run_text(["vm_stat"])
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        number = rest.strip().rstrip(".").replace(",", "")
        if number.isdigit():
            values[key.strip()] = int(number)
    free = values.get("Pages free")
    inactive = values.get("Pages inactive")
    if free is None or inactive is None:
        raise OSError("vm_stat 缺少 Pages free/Pages inactive")
    return macos_memory_from_counts(free, inactive, page_size, total_bytes,
                                    source=MACOS_MEM_VMSTAT_SOURCE)


def _macos_memory() -> MemoryReading:
    try:
        return _macos_mach_memory()
    except (AttributeError, OSError, ValueError) as exc:
        mach_reason = f"{type(exc).__name__}: {exc}"
    try:
        reading = _macos_command_memory()
        if reading.known:
            reading.reason = f"Mach 路径不可用（{mach_reason}），已退回 vm_stat"
        return reading
    except (OSError, ValueError) as exc:
        return _unknown_memory(
            "host_statistics64+vm_stat",
            f"Mach：{mach_reason}；vm_stat：{type(exc).__name__}: {exc}")


def _macos_cpu_times() -> CpuTimes:
    libc = _libc()
    mach_host_self = libc.mach_host_self
    mach_host_self.restype = ctypes.c_uint32
    function = libc.host_statistics
    function.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_uint32)]
    function.restype = ctypes.c_int
    buffer = (ctypes.c_uint32 * 4)()
    count = ctypes.c_uint32(4)
    result = function(mach_host_self(), _HOST_CPU_LOAD_INFO,
                      buffer, ctypes.byref(count))
    if result == 0 and count.value >= 4:
        return macos_cpu_times_from_ticks(buffer)
    raise OSError(f"host_statistics CPU kern_return={result}")


def memory_status(platform_name: str | None = None) -> MemoryReading:
    name = platform_name or sys.platform
    readers = {"linux": _linux_memory, "win32": _windows_memory,
               "darwin": _macos_memory}
    reader = readers.get(name)
    if reader is None:
        return _unknown_memory(f"{name}:unknown:unsupported",
                               f"不支持的平台 {name}，无可用内存遥测")
    try:
        return reader()
    except Exception as exc:  # noqa: BLE001（遥测边界：任何失败都变 unknown）
        return _unknown_memory(name, f"{type(exc).__name__}: {exc}")


def cpu_times(platform_name: str | None = None) -> CpuTimes:
    name = platform_name or sys.platform
    readers = {"linux": _linux_cpu_times, "win32": _windows_cpu_times,
               "darwin": _macos_cpu_times}
    reader = readers.get(name)
    if reader is None:
        raise OSError(f"unsupported platform: {name}")
    return reader()


# ── 单进程峰值内存（会话准入的数据源，跨平台）───────────────────
# 之前只有 Linux 能从 /proc/<pid>/status 读 VmHWM；Windows/macOS 上的
# 执行器读不到样本 → admission 永远没有实测值 → configured_ceiling() 恒为
# 1，并发被锁死在 1 路。这里把"读一个进程的峰值常驻内存"收口成跨平台
# 原语：Linux 读 VmHWM（真峰值），Windows 读 PeakWorkingSetSize（内核
# 记账的真峰值），macOS 读 proc_pid_rusage 的 ri_phys_footprint（当前
# 占用，由调用方采样取最大近似峰值；该路径未在 macOS 真机验证）。


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _RUSAGE_INFO_V2(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
        ("ri_child_user_time", ctypes.c_uint64),
        ("ri_child_system_time", ctypes.c_uint64),
        ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_child_interrupt_wkups", ctypes.c_uint64),
        ("ri_child_pageins", ctypes.c_uint64),
        ("ri_child_elapsed_abstime", ctypes.c_uint64),
        ("ri_diskio_bytesread", ctypes.c_uint64),
        ("ri_diskio_byteswritten", ctypes.c_uint64),
    ]


class _PeakUnavailable(RuntimeError):
    """读不到某进程峰值内存；``reason`` 是诚实的失败原因，不是测量值 0。"""

    def __init__(self, reason: str, source: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.source = source


_PEAK_SOURCES = {
    "linux": "/proc/<pid>/status VmHWM",
    "win32": "K32GetProcessMemoryInfo PeakWorkingSetSize",
    "darwin": "proc_pid_rusage(RUSAGE_INFO_V2) ri_phys_footprint",
}


def _linux_process_peak_mb(pid: int) -> float:
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError as exc:
        # 进程已退出 / 无权限 / procfs 不可用：当前没有样本。
        raise _PeakUnavailable(
            f"读取 /proc/{pid}/status 失败：{exc}",
            _PEAK_SOURCES["linux"]) from exc
    for line in text.splitlines():
        if line.startswith("VmHWM:"):
            try:
                kb = int(line.split()[1])
            except (IndexError, ValueError) as exc:
                raise _PeakUnavailable(
                    f"VmHWM 字段无法解析：{line!r}",
                    _PEAK_SOURCES["linux"]) from exc
            return kb / 1024.0
    raise _PeakUnavailable("VmHWM 字段缺失（进程可能已退出）",
                           _PEAK_SOURCES["linux"])


def _windows_process_peak_mb(pid: int) -> float:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    open_process.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int
    get_info = kernel32.K32GetProcessMemoryInfo
    get_info.argtypes = [ctypes.c_void_p,
                         ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                         ctypes.c_uint32]
    get_info.restype = ctypes.c_int
    handle = None
    # PROCESS_QUERY_INFORMATION|PROCESS_VM_READ 是文档口径；
    # QUERY_LIMITED_INFORMATION 作为新系统上的退路。
    for access in (0x0400 | 0x0010, 0x1000):
        handle = open_process(access, 0, int(pid))
        if handle:
            break
    if not handle:
        raise _PeakUnavailable(
            f"OpenProcess 失败 WinError {ctypes.get_last_error()}（进程可能已退出"
            "或权限不足）", _PEAK_SOURCES["win32"])
    try:
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not get_info(handle, ctypes.byref(counters), counters.cb):
            raise _PeakUnavailable(
                f"K32GetProcessMemoryInfo 失败 WinError "
                f"{ctypes.get_last_error()}", _PEAK_SOURCES["win32"])
        return float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0)
    finally:
        close_handle(handle)


def _macos_process_rss_mb(pid: int) -> float:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    function = libproc.proc_pid_rusage
    function.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    function.restype = ctypes.c_int
    info = _RUSAGE_INFO_V2()
    # flavor=RUSAGE_INFO_V2(2)。ri_phys_footprint 是**当前**物理占用（字节）；
    # macOS 不提供内核级常驻峰值，真实峰值由采样方（local 驱动采样线程 /
    # liveness）对多次采样取 max 得到。
    rc = function(int(pid), 2, ctypes.byref(info))
    if rc != 0:
        raise _PeakUnavailable(
            f"proc_pid_rusage(pid={pid}, RUSAGE_INFO_V2) 失败 rc={rc} "
            f"errno={ctypes.get_errno()}（进程可能已退出）",
            _PEAK_SOURCES["darwin"])
    footprint = int(info.ri_phys_footprint)
    if footprint <= 0:
        raise _PeakUnavailable(
            f"ri_phys_footprint 无效：{footprint}", _PEAK_SOURCES["darwin"])
    return footprint / (1024.0 * 1024.0)


def _peak_mb_for(platform_name: str, pid: int) -> float:
    if platform_name.startswith("linux"):
        return _linux_process_peak_mb(pid)
    if platform_name == "win32":
        return _windows_process_peak_mb(pid)
    if platform_name == "darwin":
        return _macos_process_rss_mb(pid)
    raise _PeakUnavailable(f"不支持的平台 {platform_name}",
                           f"{platform_name}:unsupported")


class PeakReading:
    """单进程内存采样的结构化结果。

    ``known=False`` 时 ``peak_mb=None`` 且 ``reason`` 非空——表示“没测到”，
    而不是把 0 当成真实峰值。macOS 字段是当前 footprint，峰值需调用方
    多次采样取最大（见 :func:`process_peak_reading` 与 local/liveness）。
    """

    __slots__ = ("known", "peak_mb", "source", "reason")

    def __init__(self, peak_mb: float | None, *, source: str = "",
                 reason: str = "") -> None:
        self.known = peak_mb is not None
        self.peak_mb = float(peak_mb) if self.known else None
        self.source = str(source or "")
        self.reason = str(reason or "")

    def as_dict(self) -> dict:
        return {"known": self.known, "peak_mb": self.peak_mb,
                "source": self.source, "reason": self.reason}


def process_peak_reading(pid: int,
                         platform_name: str | None = None) -> PeakReading:
    """读取一个进程的峰值/当前常驻内存；取不到时 ``peak_mb=None``。

    与 :func:`process_peak_mb` 的区别：这里能区分“进程已退出/无权限/平台
    不支持”等未知情况并给出原因，绝不伪造 0。
    """
    name = platform_name or sys.platform
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return PeakReading(None, source=f"{name}:invalid-pid",
                           reason=f"pid 非整数：{pid!r}")
    if pid_int <= 0:
        return PeakReading(None, source=f"{name}:invalid-pid",
                           reason=f"pid 非法：{pid_int}")
    try:
        mb = _peak_mb_for(name, pid_int)
    except _PeakUnavailable as exc:
        return PeakReading(None, source=exc.source or _PEAK_SOURCES.get(name, name),
                          reason=exc.reason)
    except Exception as exc:  # noqa: BLE001（遥测边界：任何异常都转 unknown）
        return PeakReading(None, source=_PEAK_SOURCES.get(name, name),
                          reason=f"{type(exc).__name__}: {exc}")
    if mb is None or not math.isfinite(mb) or mb <= 0:
        return PeakReading(None, source=_PEAK_SOURCES.get(name, name),
                          reason=f"采样值非正或非有限：{mb!r}")
    return PeakReading(mb, source=_PEAK_SOURCES.get(name, name), reason="")


def process_peak_mb(pid: int) -> float:
    """进程的峰值/当前常驻内存（MB）。

    兼容旧 float 接口：**测不到时返回 0.0**。这个 0.0 是历史沿用的
    “无样本”哨兵（见 :func:`process_peak_reading` 的 ``known``），调用方
    （admission/liveness/local）据此先跑 1 路取样，绝不能当成真实 0MB。
    新代码需要区分未知时请用 :func:`process_peak_reading`。
    """
    reading = process_peak_reading(pid)
    return reading.peak_mb if reading.known else 0.0
