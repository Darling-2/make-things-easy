"""只读的整机内存与 CPU 计数器适配器（仅标准库）。

容量层只在这里处理平台差异。读数失败必须返回 ``known=False`` 或抛给
``capacity`` 转成带原因的 unknown，不能把“没有数据”伪造成 0MB/0%。

Windows 使用 kernel32 的 GlobalMemoryStatusEx/GetSystemTimes；Linux 读
/proc；macOS 优先通过 libc 调 host_statistics64/host_statistics，失败时
退回 ``sysctl``/``vm_stat`` 文本。CPU 这里只返回累计 jiffies/100ns/ticks，
差值与百分比由 capacity 计算，便于注入和跨平台测试。
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

__all__ = ["MemoryReading", "CpuReading", "CpuTimes", "PsiReading",
           "memory_status", "cpu_times", "psi_pressure", "process_peak_mb",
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


def _unknown_memory(source: str, reason: str) -> MemoryReading:
    return MemoryReading(None, None, source, reason)


def _unknown_cpu(source: str, reason: str) -> CpuReading:
    return CpuReading(None, source, reason)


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


def macos_memory_from_counts(free: int, inactive: int, page_size: int,
                             total_bytes: int) -> MemoryReading:
    source = "host_statistics64(HOST_VM_INFO64)+sysctl(hw.pagesize/hw.memsize)"
    if page_size <= 0 or free < 0 or inactive < 0 or total_bytes < 0:
        return _unknown_memory(source, "Mach VM 计数或页大小无效")
    # 与常见 macOS 可用内存口径一致：free + inactive；inactive 可被回收。
    avail_bytes = (int(free) + int(inactive)) * int(page_size)
    return MemoryReading(avail_bytes // (1024 * 1024),
                         int(total_bytes) // (1024 * 1024), source, "")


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
    return macos_memory_from_counts(free, inactive, page_size, total_bytes)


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


def _linux_process_peak_mb(pid: int) -> float:
    for line in Path(f"/proc/{pid}/status").read_text(
            encoding="utf-8").splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) / 1024.0
    return 0.0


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
        return 0.0
    try:
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not get_info(handle, ctypes.byref(counters), counters.cb):
            return 0.0
        return float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0)
    finally:
        close_handle(handle)


def _macos_process_rss_mb(pid: int) -> float:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    function = libproc.proc_pid_rusage
    function.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    function.restype = ctypes.c_int
    info = _RUSAGE_INFO_V2()
    # flavor=RUSAGE_INFO_V2(2)。ri_phys_footprint 是当前 footprint；
    # 峰值由采样方（liveness 循环 / local 执行器的采样线程）取最大。
    if function(int(pid), 2, ctypes.byref(info)) != 0:
        return 0.0
    return float(info.ri_phys_footprint) / (1024.0 * 1024.0)


def process_peak_mb(pid: int) -> float:
    """进程的峰值常驻内存（MB）。0.0 = 没测到（进程已退出/平台不支持）。

    这是准入层"每会话占多少内存"唯一的数据来源：0 是"没有样本"，
    调用方据此先跑 1 路取样，绝不能把它当 0MB。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return 0.0
    if pid <= 0:
        return 0.0
    try:
        if sys.platform.startswith("linux"):
            mb = _linux_process_peak_mb(pid)
        elif sys.platform == "win32":
            mb = _windows_process_peak_mb(pid)
        elif sys.platform == "darwin":
            mb = _macos_process_rss_mb(pid)
        else:
            return 0.0
    except (AttributeError, OSError, ValueError, IndexError):
        return 0.0
    if not (mb > 0):        # NaN / 负数 / 0 都算没测到
        return 0.0
    return float(mb)
