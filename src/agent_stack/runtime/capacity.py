"""这台设备现在能同时跑几个 agent 会话。

**两层上限，取小值**（2026-12-11 用户口径）：

1. **系统设计上限**（`concurrency.system_budget_mb`，默认 4GB）：这套系统
   自己愿意占多少内存，和机器多大无关。设备再大也不越过它。
2. **设备硬件边界**（MemAvailable）：机器上还跑着别的程序。硬件比设计上限
   更紧时，系统最多拿“可用内存 - 300MB 保留线”的 75%，给 OS/其他程序留
   余量——例如可用 2GB 时系统最多约 1.3GB，而不是硬塞 4GB 把设备占满。

**最小占用单位是 agent 会话**：设计上限 ÷ **实测会话峰值**（`admission`
从真实子进程 VmHWM 学到的 EMA，取最重角色）= 会话槽总数。没有任何实测
样本时只放 1 路去取样，不预设“每会话多少 MB”。Topic/Unit/task 只是
“谁先拿到槽”的调度层级，不各自占用一份预算。

**槽位优先级**（数值越小越优先，随 `priority_scope` 在线程内传递）：
  0 同 Unit 内并行 task → 1 同 Topic 内并行 Unit → 2 其他 Topic。
`acquire_session_slot` 在槽位释放时按优先级发槽：高优先级等待者先拿，
低优先级继续等。低优先级任务仍可在余额里尽量跑满，只是抢槽时让位。

CPU/API/内存是运行期闸门：CPU ≥90%（且已有活跃会话）、API 饱和、
MemAvailable ≤300MB 时不再新增，已有会话继续；会话结束释放槽位，
活跃数随之下降，硬件回落后才回填。

返回值里带理由字符串，是因为“为什么只开了 2 个”必须能在日志里看见。
看不见的上限，等于没有上限。
"""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Callable

from agent_stack.runtime import platform_resources as PR

__all__ = ["plan", "describe", "plan_parallelism", "cpu_percent",
           "configured_ceiling", "system_slots",
           "design_budget_mb", "session_mb", "session_cost",
           "hardware_allowance_mb", "mem_available_mb",
           "topic_target", "wave_target", "session_budget",
           "acquire_session_slot", "release_session_slot",
           "active_sessions", "admission_snapshot", "api_pressure",
           "psi_pressure", "set_api_pressure_reader",
           "api_pressure_fixture",
           "priority_scope", "current_priority",
           "PRIORITY_TASK", "PRIORITY_UNIT", "PRIORITY_TOPIC",
           "CAPACITY_DEFERRED_RC"]

# 兼容旧调度器的会话保险丝（scheduler 经 limits.overlay_scheduler 读取它）。
# Quad 引擎的总量上限由设计内存预算折算，见 configured_ceiling()。
CEILING = 16
# 利用率闸的统一内存保留线（MemAvailable ≤ 300MB → 不新开）。
MEM_RESERVE_MB = 300
# 系统设计内存上限（MB）：这台系统最多愿意占多少内存，与设备大小无关。
DESIGN_BUDGET_MB = 4096
# 离线回归的确定性夹具：AGENT_STACK_TEST=1 且没有实测样本时用它，
# 只影响测试，不进入生产准入。生产只用 admission 的真实峰值。
TEST_FIXTURE_SESSION_MB = 320
# 硬件比设计上限更紧时，系统最多拿“可用内存 - 保留线”的这一比例。
HW_HEADROOM_RATIO = 0.75
# 平台遥测不可知时，不把设备当成内存充足/CPU 空闲：最多只新增 1 路。
UNKNOWN_MAX_NEW = 1
RESOURCE_TTL_S = 2.0
CPU_SAMPLE_TTL_S = 2.0
_LOG = logging.getLogger("agent_stack.runtime.capacity")

# 槽位优先级：数值越小越优先。
PRIORITY_TASK = 0    # 同 Unit 内并行 task
PRIORITY_UNIT = 1    # 同 Topic 内并行 Unit
PRIORITY_TOPIC = 2   # 不同 Topic 之间
_PRIORITY: contextvars.ContextVar[int] = contextvars.ContextVar(
    "capacity_priority", default=PRIORITY_TOPIC)


def plan(avail_mb: int, cores: int, load1: float = 0.0,
         ceiling: int = CEILING,
         reserve_mb: int = MEM_RESERVE_MB) -> tuple[int, str]:
    """返回 (可并发会话数, 理由)。返回 0 表示现在一个都不该开。

    **利用率闸口径（2026-11-22 用户口径："所有限制都应该是等达到高占用
    再设限制，不要有任何提前设置限制"）**：唯一真闸 = MemAvailable ≤
    保留线（300MB，真会 OOM）→ 0；其余**不按每会话预估 MB 折算**——
    "每个会话 400MB"是对设备性能的预估性硬限制（实测单会话 220~240MB，
    且 95% 时间在等网络回包），预估错误时会凭空砍掉设备明明装得下的
    并行度。并发数由调用方意愿与 CEILING 保险丝（防模型额度被自己人
    抢光，不是性能闸）决定；真撞内存时下一次闸读数会自己收。

    纯函数：不读 /proc、不碰配置。调用方负责把真实数字喂进来，
    这样测试可以精确构造边界，而不用真的把内存吃满。
    """
    avail_mb = int(avail_mb)
    ceiling = max(1, int(ceiling))

    if avail_mb - int(reserve_mb) <= 0:
        return 0, (f"可用内存 {avail_mb}MB ≤ 保留线 {reserve_mb}MB，"
                   f"不新开会话（会 OOM）")

    # **只看内存。** CPU 与负载不参与判定（理由见模块 docstring）。
    # 它们仍然写进理由串——"当时机器多忙"是排障时想看的信息，
    # 只是不该拿它来限流一个 95% 时间在等网络回包的进程。
    reason = (f"内存 {avail_mb}MB 高于保留线 {reserve_mb}MB——不按每会话"
              f"预估折算（利用率闸口径），上限=保险丝 {ceiling}"
              f"（CPU {max(1, int(cores))} 核负载 {load1:.2f}，仅记录不限流）")
    return max(1, ceiling), reason


def describe(n: int, reason: str) -> str:
    """给日志用的一行。"""
    return f"并发上限 {n}：{reason}"


# ── 运行期动态并发（2026-11-13 用户口径）────────────────────
# "不要预估系统性能来判断任何限制，性能比你预期高的多，因为是调 API 的
# agent。内存保留 300M，CPU 占用率低于 90% 就没有任何限制；达到限制时，
# 保持上一时刻数量（维持在高占用，靠近限制的边缘）。"
#
# 旧 `plan_parallelism` 用 `320MB/会话` 预估内存，把 1.9GB 设备算成 5 路；
# 实际会话只要 210~240MB，CPU 大部分时间在等网络。现在只留两条**真实**
# 边界：
#   · MemAvailable <= 300MB → 不再起新会话（已有会话继续跑）；
#   · CPU >= 90% → 保持上一次放行的数量，不增不减（不在临界点来回抖）。
# 其余情况按调用方请求放行；硬上限只防"无限线程"这种失控，不再是性能模型。
CPU_LIMIT_PCT = 90.0
HARD_CEILING = 64


def design_budget_mb() -> int:
    """系统设计上限（MB）：这套系统自己最多占多少内存。

    配置来源 `concurrency.system_budget_mb`；读不到用模块常量 4GB。
    它与设备大小无关——设备再大也不越过；设备更紧时由
    `hardware_allowance_mb` 往下压。
    """
    try:
        from agent_stack.limits import get
        n = int(get("concurrency.system_budget_mb", 0) or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到=用常量兜底）
        n = 0
    return max(256, n or DESIGN_BUDGET_MB)


SESSION_COST_TTL_S = 2.0
_SESSION_COST_AT = 0.0
_SESSION_COST_CACHE: tuple[int, str] = (0, "尚无实测样本")


def session_cost() -> tuple[int, str]:
    """单个 agent 会话的资源核算值（MB）与理由。0 = 还没有真实样本。

    会话占用是动态的，**不预设默认 MB**：

    1. `concurrency.session_mb > 0` 是人工显式覆盖（调试/特殊设备用）；
    2. 否则读 `admission.typical_mb()`——真实会话峰值 RSS 的 EMA，取最重角色；
    3. 没有样本时返回 0，调用方先跑 1 路取样，绝不拿常量冒充实测。

    `AGENT_STACK_TEST=1` 时用固定夹具，避免测试机没有真实子进程导致
    “永远 1 路”拖慢回归；生产路径不受影响。
    """
    try:
        from agent_stack.limits import get
        override = int(get("concurrency.session_mb", 0) or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到=按实测）
        override = 0
    if override > 0:
        return override, f"人工覆盖 {override}MB"
    if os.environ.get("AGENT_STACK_TEST") == "1":
        return TEST_FIXTURE_SESSION_MB, "测试夹具"
    global _SESSION_COST_AT, _SESSION_COST_CACHE
    now = time.monotonic()
    # 只缓存“已有实测”的结果：还没有样本时每次都读一遍，第一路会话一结束
    # 就能立刻扩槽，不被 TTL 拖住。
    if (_SESSION_COST_CACHE[0] > 0
            and now - _SESSION_COST_AT < SESSION_COST_TTL_S):
        return _SESSION_COST_CACHE
    try:
        from agent_stack.runtime import admission as ADM
        mb, n = ADM.typical_mb()
    except Exception:  # noqa: BLE001  # noqa: swallow（样本读不到=还没有实测）
        mb, n = 0.0, 0
    cost = ((int(round(mb)), f"实测 {mb:.0f}MB（样本 {n}）") if mb > 0
            else (0, "尚无实测样本"))
    _SESSION_COST_AT, _SESSION_COST_CACHE = now, cost
    return cost


def session_mb() -> int:
    """单个 agent 会话的资源核算值（MB）；0 = 还没有真实样本。"""
    return session_cost()[0]


def configured_ceiling() -> int:
    """设计上限折算成会话槽总数：所有 Topic/Unit/task 共用这一个数。

    注意：这里**不**看当前硬件，只回答“设计上最多几个会话槽”。硬件实时
    收紧在 `hardware_allowance_mb` / `session_budget` / `system_slots`。
    还没有实测会话占用时只给 1 个槽：先跑一路拿到真实峰值再扩。
    """
    per = session_mb()
    if per <= 0:
        return 1
    return min(HARD_CEILING, max(1, design_budget_mb() // per))


@contextmanager
def priority_scope(priority: int):
    """在线程内声明当前工作在槽位竞争中的优先级（数值越小越优先）。"""
    token = _PRIORITY.set(int(priority))
    try:
        yield
    finally:
        _PRIORITY.reset(token)


def current_priority() -> int:
    """当前线程声明的槽位优先级；未声明按“其他 Topic”（最低）算。"""
    try:
        return int(_PRIORITY.get())
    except Exception:  # noqa: BLE001  # noqa: swallow（上下文坏了按最低优先级）
        return PRIORITY_TOPIC


ApiPressureReader = Callable[[], object]
_API_PRESSURE_READER: ApiPressureReader | None = None
_API_PRESSURE_CACHE_AT = 0.0
_API_PRESSURE_CACHE: tuple[str, float, str] = ("unknown", 0.0, "API 压力读取器未接入")
_API_RECOVER_AT = 0.0
API_PRESSURE_TTL_S = 5.0
API_PRESSURE_RECOVER_S = 15.0
CAPACITY_DEFERRED_RC = 75  # sysexits.h: EX_TEMPFAIL
_API_PRESSURE_LOCK = threading.Lock()
_RESOURCE_LOCK = threading.Lock()
_MEM_CACHE_AT = 0.0
_MEM_CACHE: PR.MemoryReading | None = None
_CPU_CACHE_AT = 0.0
_CPU_CACHE: PR.CpuReading | None = None
_CPU_LAST: PR.CpuTimes | None = None
_CPU_LAST_AT = 0.0


def set_api_pressure_reader(reader: ApiPressureReader | None) -> None:
    """Inject the model-layer observer without making runtime depend on gateways."""
    global _API_PRESSURE_READER, _API_PRESSURE_CACHE_AT, _API_RECOVER_AT
    with _API_PRESSURE_LOCK:
        _API_PRESSURE_READER = reader
        _API_PRESSURE_CACHE_AT = float("-inf")
        _API_RECOVER_AT = 0.0


@contextmanager
def api_pressure_fixture(state: str = "clear"):
    """离线确定性夹具：临时把 API 压力钉死为 state，退出还原原 reader。

    fake harness（eval_paper Q1）用：真实供给冷却/饱和是宿主状态，不该
    让确定性 fake 停在 INIT/EXECUTING；session_budget 与槽位闸直读
    api_pressure()，ambient 夹具（system_slots）覆盖不到它们。还原走
    set_api_pressure_reader，清缓存与恢复滞回，不给宿主进程留状态。
    """
    with _API_PRESSURE_LOCK:
        saved = _API_PRESSURE_READER
    set_api_pressure_reader(
        lambda: (state, 0.0, "api_pressure_fixture 确定性夹具"))
    try:
        yield
    finally:
        set_api_pressure_reader(saved)


def api_pressure() -> tuple[str, float, str]:
    """Return cached observed API pressure; unknown/read failure never blocks."""
    global _API_PRESSURE_CACHE_AT, _API_PRESSURE_CACHE, _API_RECOVER_AT
    with _API_PRESSURE_LOCK:
        if _API_PRESSURE_READER is None:
            return "unknown", 0.0, "API 压力读取器未接入"
        now = time.monotonic()
        if now - _API_PRESSURE_CACHE_AT < API_PRESSURE_TTL_S:
            return _API_PRESSURE_CACHE
        try:
            raw = _API_PRESSURE_READER()
            if isinstance(raw, dict):
                state = str(raw.get("state") or "unknown")
                score = float(raw.get("score") or 0.0)
                reason = str(raw.get("reason") or "")
            else:
                state, score, reason = raw
                state, score, reason = str(state), float(score), str(reason)
            if state not in {"clear", "saturated", "unknown"}:
                state = "unknown"
            score = max(0.0, min(1.0, score))
        except Exception as exc:  # noqa: BLE001（API 观测失败=未知，不能误拦生产）
            state, score, reason = "unknown", 0.0, f"API 压力读取失败：{type(exc).__name__}: {exc}"
        if state == "saturated":
            _API_RECOVER_AT = now + API_PRESSURE_RECOVER_S
        elif state == "clear" and _API_RECOVER_AT and now < _API_RECOVER_AT:
            state = "saturated"
            score = max(score, _API_PRESSURE_CACHE[1])
            reason = f"API 恢复滞回（{reason}）"
        else:
            _API_RECOVER_AT = 0.0
        _API_PRESSURE_CACHE = (state, score, reason)
        _API_PRESSURE_CACHE_AT = now
        return _API_PRESSURE_CACHE


# 原始实现身份：TEST 夹具靠它区分「宿主真实读数」与「测试显式 patch
# 注入」——前者钉死、后者走真实判定（见 system_slots）。
_API_PRESSURE_IMPL = api_pressure


def reset_telemetry_cache_for_tests() -> None:
    """清空平台读数缓存，仅供隔离的单元测试使用。"""
    global _MEM_CACHE_AT, _MEM_CACHE, _CPU_CACHE_AT, _CPU_CACHE
    global _CPU_LAST, _CPU_LAST_AT
    with _RESOURCE_LOCK:
        _MEM_CACHE_AT = 0.0
        _MEM_CACHE = None
        _CPU_CACHE_AT = 0.0
        _CPU_CACHE = None
        _CPU_LAST = None
        _CPU_LAST_AT = 0.0


def _unknown_memory(reason: str, source: str = "capacity") -> PR.MemoryReading:
    return PR.MemoryReading(None, None, source, reason)


def _mem_avail_mb() -> PR.MemoryReading:
    """当前可用内存；返回值同时携带 known/source/reason，并兼容 int。"""
    global _MEM_CACHE_AT, _MEM_CACHE
    now = time.monotonic()
    with _RESOURCE_LOCK:
        if _MEM_CACHE is not None and now - _MEM_CACHE_AT < RESOURCE_TTL_S:
            return _MEM_CACHE
        try:
            reading = PR.memory_status()
            if not isinstance(reading, PR.MemoryReading):
                reading = PR.MemoryReading(reading, None, "injected", "")
        except Exception as exc:  # noqa: BLE001（遥测边界：失败必须显式 unknown）
            reading = _unknown_memory(f"{type(exc).__name__}: {exc}")
        _MEM_CACHE_AT, _MEM_CACHE = now, reading
        return reading


def mem_available_mb() -> PR.MemoryReading:
    """可用内存（MB）；unknown 的 int 值为 0，必须用 ``known`` 区分真实 0。"""
    return _mem_avail_mb()


def hardware_allowance_mb(avail_mb: int | None = None) -> int:
    """当前硬件允许本系统占用的内存（MB）。0 = 现在一点都不能多占。

    - 硬件比设计上限宽裕（可用 ≥ 设计上限 + 保留线）：按设计上限；
    - 硬件更紧：只拿“可用 - 保留线”的 75%，给 OS/其他程序留 25%；
    - 真实遥测 unknown：返回 0 作为“无内存额度”的内部信号，由
      ``system_slots``/``session_budget`` 按 known=False 转成有界 1 路，
      绝不把 unknown 当成设计上限。显式传入的普通 int 0 是旧调用的
      “无数据”兼容值；MemoryReading(0, known=True) 才是真实低内存。
    """
    design = design_budget_mb()
    explicit = avail_mb is not None
    # 显式旧 int 保持历史调用约定：0 = 未提供读数；负数/真实低内存仍由
    # system_slots 的边界判断处理。生产平台读数一律是 MemoryReading，
    # 其中 known=True/0 表示真实的 0MB，不能与“缺数据”混淆。
    reading = avail_mb if explicit else _mem_avail_mb()
    if not explicit and os.environ.get("AGENT_STACK_TEST") == "1" \
            and getattr(reading, "known", True):
        # 离线回归要确定性：测试机可能同时跑别的用例，内存读数会让
        # “能开几路”的断言随机红；显式传入/注入 unknown 不受影响。
        return design
    if not getattr(reading, "known", True):
        return 0
    avail = int(reading)
    legacy_zero = (not isinstance(reading, PR.MemoryReading) and avail == 0)
    if legacy_zero:
        # 旧调用/测试替身约定：普通 int 0 = 未提供数值，按设计上限；
        # 平台 PR.MemoryReading 的 unknown 或 known=True/0 分别处理。
        return design
    if avail <= MEM_RESERVE_MB:
        return 0
    if avail >= design + MEM_RESERVE_MB:
        return design
    return max(0, int((avail - MEM_RESERVE_MB) * HW_HEADROOM_RATIO))


def _cpu_times() -> tuple[int, int]:
    """旧测试兼容口：(idle, total)；失败为 (0,0)，详情走 cpu_percent。"""
    try:
        current = PR.cpu_times()
        return current.idle, current.total
    except Exception:  # noqa: BLE001（旧接口无 reason；cpu_percent 会重新采样并记录）
        return 0, 0


def _cpu_unknown(reason: str, source: str = "capacity") -> PR.CpuReading:
    return PR.CpuReading(None, source, reason)


def cpu_percent(interval: float = 0.15) -> PR.CpuReading:
    """整机 CPU 使用率；unknown 不再伪装成 0%。

    两次计数器取差值。成功结果缓存 ``CPU_SAMPLE_TTL_S``，避免每个等待者
    每秒都做系统调用。``AGENT_STACK_TEST=1`` 且未显式注入时仍返回固定
    0%，保持既有确定性回归；生产与显式读数不经过该夹具。
    """
    global _CPU_CACHE_AT, _CPU_CACHE, _CPU_LAST, _CPU_LAST_AT
    if os.environ.get("AGENT_STACK_TEST") == "1":
        return PR.CpuReading(0.0, "AGENT_STACK_TEST", "确定性测试夹具")
    now = time.monotonic()
    with _RESOURCE_LOCK:
        if _CPU_CACHE is not None and now - _CPU_CACHE_AT < CPU_SAMPLE_TTL_S:
            return _CPU_CACHE
        try:
            current = PR.cpu_times()
            previous = _CPU_LAST
            if previous is None or current.total <= previous.total:
                _CPU_LAST, _CPU_LAST_AT = current, now
                if previous is None:
                    # 第一次调用也等待一个短窗口并取差值，不能把累计值当使用率。
                    pass
                else:
                    raise OSError("CPU 计数器未前进，无法计算窗口使用率")
            if previous is not None and current.total > previous.total:
                dt = current.total - previous.total
                di = min(max(0, current.idle - previous.idle), dt)
                percent = max(0.0, min(100.0, 100.0 * (1.0 - di / dt)))
                reading = PR.CpuReading(percent, current.source, "")
                _CPU_LAST, _CPU_LAST_AT = current, now
                _CPU_CACHE_AT, _CPU_CACHE = now, reading
                return reading
        except Exception as exc:  # noqa: BLE001（保留原因，不能变成 CPU 0）
            reading = _cpu_unknown(f"{type(exc).__name__}: {exc}")
            _CPU_CACHE_AT, _CPU_CACHE = now, reading
            return reading

    # 首次采样：在锁外等待，避免阻塞其他读数和槽位释放。Windows 的短
    # 窗口偶尔没有计数器增量，最多重试两次；仍无增量才如实报 unknown。
    wait_s = max(0.0, min(float(interval), 0.5))
    last_error = "CPU 采样窗口无效或计数器未前进"
    reading = _cpu_unknown(last_error)
    for _attempt in range(3):
        if wait_s > 0:
            time.sleep(wait_s)
        with _RESOURCE_LOCK:
            try:
                previous = _CPU_LAST
                current = PR.cpu_times()
                if previous is None or current.total <= previous.total:
                    _CPU_LAST = current
                    last_error = "CPU 采样窗口无效或计数器未前进"
                    continue
                dt = current.total - previous.total
                di = min(max(0, current.idle - previous.idle), dt)
                reading = PR.CpuReading(
                    max(0.0, min(100.0, 100.0 * (1.0 - di / dt))),
                    current.source, "")
                _CPU_LAST = current
                _CPU_LAST_AT = time.monotonic()
                break
            except Exception as exc:  # noqa: BLE001（保留原因，不能变成 CPU 0）
                reading = _cpu_unknown(f"{type(exc).__name__}: {exc}")
                break
    else:
        reading = _cpu_unknown(last_error)
    _CPU_CACHE_AT, _CPU_CACHE = time.monotonic(), reading
    return reading


def psi_pressure():
    """Linux PSI 可选只读压力；非 Linux/无 PSI 内核返回 known=False 并降级。"""
    try:
        return PR.psi_pressure()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（PSI 采集失败降级为现有内存/CPU 指标）
        return PR.PsiReading(source="psi_error",
                             reason=f"{type(exc).__name__}: {exc}")


_PSI_PRESSURE_IMPL = psi_pressure


def system_slots(requested: int, *, cpu: float | None = None,
                 avail_mb: int | None = None, active: int | None = None,
                 cap: int | None = None) -> tuple[int, str]:
    """统一准入：现在还能新增几个 agent 会话。

    三层（多 Topic / 同 Topic 多 Unit / 同 Unit 多 task）都只问这一个函数，
    不再各自维护“上一时刻目标”。规则：

    1. 会话槽总量 = min(设计上限折算, 硬件额度折算)。设计上限 =
       `concurrency.system_budget_mb / concurrency.session_mb`；硬件额度 =
       `hardware_allowance_mb()`（设备更紧时只拿可用内存的一部分）。
    2. 当前活跃会话已经占满 → 0，不新增。
    3. MemAvailable ≤ 300MB → 0（已有会话继续）。
    4. API 观测饱和 → 0（已有会话继续，不放新槽）。
    5. CPU ≥ 90% 且已有活跃会话 → 0（维持当前数量，不新增）。
       只有当前一个活跃会话都没有时，才允许起 1 个探活，避免永久停摆。
    6. 其余情况：返回 `min(请求数, 槽总量 - 当前活跃)`，尽量占满。

    `cap` 只给测试/调用方显式指定槽总量用；生产不传，走两层上限。
    """
    requested = max(0, int(requested or 0))
    # 离线回归确定性夹具：AGENT_STACK_TEST=1 时宿主压力不进判定——
    # MemAvailable/CPU/session_cost 已有夹具，PSI、API 饱和、进程内
    # 活跃会话数此前漏在夹具外：宿主高压（并行批次打满 CPU、供给
    # 冷却）时 wave=0，eval_paper Q1 fake 根停 INIT 烧满步数、既有
    # capacity 单测也随宿主 PSI 随机红（cpu some=77 实测）。
    # PSI/API 按函数身份区分：未被 patch = 宿主真实读数 → 钉死；
    # 测试显式 patch 注入 → 走真实判定，边界测试不受夹具影响。
    # active 只在 ambient 调用（cpu/avail_mb/cap 全缺省）时钉 0。
    test_fixture = os.environ.get("AGENT_STACK_TEST") == "1"
    ambient_fixture = (test_fixture and cpu is None
                       and avail_mb is None and cap is None)
    active = max(0, int(active if active is not None
                       else 0 if ambient_fixture
                       else active_sessions()))
    if cpu is None:
        cpu_obs = cpu_percent(0.10)
    elif isinstance(cpu, PR.CpuReading):
        cpu_obs = cpu
    else:
        cpu_obs = PR.CpuReading(float(cpu), "explicit", "")
    if avail_mb is None and os.environ.get("AGENT_STACK_TEST") == "1":
        # 离线回归确定性夹具：测试机真实 MemAvailable 不应让集成测试
        # 随宿主压力随机停摆；显式 avail_mb 的边界测试仍走真实判定。
        mem_obs = PR.MemoryReading(design_budget_mb(), None, "test-fixture", "")
    elif avail_mb is None:
        mem_obs = _mem_avail_mb()
    elif isinstance(avail_mb, PR.MemoryReading):
        mem_obs = avail_mb
    else:
        mem_obs = PR.MemoryReading(int(avail_mb), None, "explicit", "")
    mem_known = getattr(mem_obs, "known", True)
    legacy_missing_zero = (mem_known and isinstance(avail_mb, int)
                           and not isinstance(avail_mb, PR.MemoryReading)
                           and avail_mb == 0)
    cpu_known = getattr(cpu_obs, "known", True)
    cpu_value = float(cpu_obs)
    avail_value = int(mem_obs)
    if test_fixture and api_pressure is _API_PRESSURE_IMPL:
        api_state, api_score, api_reason = (
            "clear", 0.0, "AGENT_STACK_TEST 确定性夹具")
    else:
        api_state, api_score, api_reason = api_pressure()
    unknown_notes = []
    if not mem_known:
        unknown_notes.append(_unknown_reason(mem_obs, "可用内存"))
    if not cpu_known:
        unknown_notes.append(_unknown_reason(cpu_obs, "CPU"))
    unknown_suffix = ("｜" + "；".join(unknown_notes)) if unknown_notes else ""

    if cap is None:
        design_mb = design_budget_mb()
        per, per_why = session_cost()
        # 不传 avail_mb 时把“读真实内存”交给 hardware_allowance_mb，
        # 让离线回归的确定性开关（AGENT_STACK_TEST）在同一处生效。
        allowance = hardware_allowance_mb(
            0 if legacy_missing_zero else (None if avail_mb is None else mem_obs))
        if per <= 0:
            # 还没有实测：先跑 1 路取样，不拿默认 MB 冒充实测。
            design = 1
            total = 1 if allowance > 0 or not mem_known else 0
            budget = (f"会话占用{per_why} → 先跑 1 路取样"
                      f"｜硬件额度 {allowance}MB")
        else:
            design = min(HARD_CEILING, max(1, design_mb // per))
            total = min(design, allowance // per) if allowance > 0 else 0
            budget = (f"设计上限 {design_mb}MB｜会话 {per}MB（{per_why}）"
                      f"｜硬件额度 {allowance}MB={total} 会话")
        if not mem_known:
            # 无样本时本来就是 1 路；有样本也不能因 unknown 放开设计上限。
            total = min(max(1, design), UNKNOWN_MAX_NEW)
            budget += "｜内存 unknown → 有界保守总量 1 路"
    else:
        total = max(0, int(cap))
        budget = f"系统并行上限 {total}"
        if not mem_known:
            total = min(total, UNKNOWN_MAX_NEW)
            budget += "｜内存 unknown → 有界保守总量 1 路"

    if mem_known and not legacy_missing_zero and avail_value <= MEM_RESERVE_MB:
        return 0, (f"MemAvailable {avail_value}MB ≤ 保留线 {MEM_RESERVE_MB}MB，"
                   f"维持当前 {active} 路，不新增")
    if total <= 0:
        return 0, (f"硬件可用内存不足（设计上限 {design_budget_mb()}MB，"
                   f"{budget}），维持当前 {active} 路，不新增"
                   f"{unknown_suffix}")
    remaining = max(0, total - active)
    if remaining <= 0:
        return 0, f"{budget} 已占满（活跃 {active}），不新增{unknown_suffix}"
    if api_state == "saturated":
        return 0, (f"API 饱和（score={api_score:.2f}，"
                   f"{api_reason or '无可用路由'}），维持当前 {active} 路，不新增")
    if not cpu_known:
        if active <= 0:
            n = min(1, requested, remaining)
            return n, (f"{budget}｜活跃 0｜{_unknown_reason(cpu_obs, 'CPU')}"
                       f" → 无活跃会话，保守允许 {n} 路探活{unknown_suffix}")
        return 0, (f"{budget}｜活跃 {active}｜{_unknown_reason(cpu_obs, 'CPU')}"
                   f" → 已有会话时不新增{unknown_suffix}")
    if cpu_value >= CPU_LIMIT_PCT:
        if active <= 0:
            return min(1, requested, remaining), (
                f"CPU {cpu_value:.0f}% ≥ {CPU_LIMIT_PCT:.0f}% 且无活跃会话，"
                "允许起 1 路探活")
        return 0, (f"CPU {cpu_value:.0f}% ≥ {CPU_LIMIT_PCT:.0f}%，"
                   f"维持当前 {active} 路，不新增")
    n = min(requested, remaining)
    if not mem_known:
        n = min(n, UNKNOWN_MAX_NEW)
    psi_note = ""
    try:
        # TEST 夹具下 PSI 宿主压力不进判定（patch 注入除外，见头注释）。
        psi = (None if test_fixture
               and psi_pressure is _PSI_PRESSURE_IMPL
               else psi_pressure())
        if psi is not None and psi.known and psi.high:
            # 高压力（memory full/ some 或 cpu some 高）时优先压低低优先级
            # （其他 Topic / 后台 RSI）会话槽；高优先级 task/unit 仍可受限放行。
            if current_priority() >= PRIORITY_TOPIC:
                return 0, (f"PSI 高压（mem={max(psi.memory_full or 0.0, psi.memory_some or 0.0):.0f}, "
                           f"cpu={psi.cpu_some or 0.0:.0f}）→ 压低低优先级"
                           f"（其他 Topic/后台）会话槽，维持当前 {active} 路")
            n = min(n, 1) if active > 0 else n
            psi_note = (f"｜PSI 高压（mem={max(psi.memory_full or 0.0, psi.memory_some or 0.0):.0f}, "
                        f"cpu={psi.cpu_some or 0.0:.0f}）→ 高优先级受限放行 {n} 路")
    except Exception:  # noqa: BLE001  # noqa: swallow（PSI 不可用时静默降级为现有内存/CPU 指标）
        psi_note = ""
    return n, (f"{budget}｜活跃 {active}｜剩余 {remaining}｜"
               f"CPU {cpu_value:.0f}%＜{CPU_LIMIT_PCT:.0f}% → 放行 {n} 路"
               f"{psi_note}{unknown_suffix}")


def topic_target(requested: int, *, cpu: float | None = None,
                 avail_mb: int | None = None) -> tuple[int, str]:
    """本轮还能新增几个 Topic 推进（与其他两层共用同一系统余额）。

    这里只做“能不能开”的预算判断；真正抢槽时由 `acquire_session_slot`
    按优先级发槽（同 Unit task > 同 Topic Unit > 其他 Topic）。
    """
    return system_slots(requested, cpu=cpu, avail_mb=avail_mb)


def wave_target(requested: int, *, cpu: float | None = None,
                avail_mb: int | None = None) -> tuple[int, str]:
    """本轮还能新增几个 Unit/task 会话（与其他两层共用同一系统余额）。

    优先级的真正落点在会话槽：`priority_scope` 声明层级，
    `acquire_session_slot` 在槽位释放时优先发给高优先级等待者。
    """
    return system_slots(requested, cpu=cpu, avail_mb=avail_mb)


# ── 全局会话槽（跨项目）─────────────────────────────────────
# 多项目并行时，真正要保护的不是"项目数"，而是**同时活着的会话数**。
# 每个 `session.run` 在起 hermes 前拿一个槽；槽位总量 = 设计上限与硬件
# 额度的会话折算（见 session_budget）。抢槽顺序按优先级：
#   0 同 Unit 内并行 task → 1 同 Topic 内并行 Unit → 2 其他 Topic。
# 槽位释放时 notify_all；等待者按 (优先级, 排队序号) 取最小者发槽。
# CPU ≥90% 时不再放新槽（已有会话继续），等回落后再回填。
_SLOT_COND = threading.Condition()
_ACTIVE_SESSIONS = 0
_WAITERS: list[tuple[int, int]] = []
_WAIT_SEQ = 0


def session_budget() -> int:
    """当前最多允许几个会话同时活着。0 = 现在一个都不该开。

    会话槽总量 = min(设计上限折算, 硬件额度折算)。设计上限 =
    `concurrency.system_budget_mb` ÷ 实测会话峰值（`admission` 的 EMA，
    没有实测时只给 1 路取样）；硬件额度在设备比设计上限更紧时按
    “可用内存 - 保留线”的 75% 收紧。
    API 饱和时不再新增（只允许当前活跃数）；CPU ≥90% 的“不新增”由
    acquire_session_slot 运行时判。
    """
    cap = configured_ceiling()
    api_state, _, _ = api_pressure()
    if api_state == "saturated":
        return min(cap, _ACTIVE_SESSIONS)
    mem = _mem_avail_mb()
    if not getattr(mem, "known", True):
        # 与 system_slots 一致：无样本仍是 1；有样本也最多 1 个总槽。
        return min(max(0, cap), UNKNOWN_MAX_NEW)
    # 与 system_slots 同一入口：不显式传读数，避免绕过测试确定性夹具，
    # 也避免两处准入对同一时刻硬件给出不同答案。
    allowance = hardware_allowance_mb()
    if allowance <= 0:
        return 0
    per = session_mb()
    if per <= 0:
        return min(cap, 1)
    return max(0, min(cap, allowance // per))


def _register_waiter(priority: int) -> tuple[int, int]:
    global _WAIT_SEQ
    with _SLOT_COND:
        _WAIT_SEQ += 1
        token = (int(priority), _WAIT_SEQ)
        _WAITERS.append(token)
        return token


def _unregister_waiter(token: tuple[int, int]) -> None:
    with _SLOT_COND:
        try:
            _WAITERS.remove(token)
        except ValueError:  # noqa: swallow（已被移走=已经退出）
            pass
        _SLOT_COND.notify_all()


def _best_waiter() -> tuple[int, int] | None:
    return min(_WAITERS) if _WAITERS else None


def _stop_requested() -> bool:
    try:
        from agent_stack.runtime import shutdown as SHUTDOWN
        return SHUTDOWN.requested() is True
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到停止旗=不拦）
        return False


def active_sessions() -> int:
    with _SLOT_COND:
        return int(_ACTIVE_SESSIONS)


def admission_snapshot() -> dict:
    """此刻的准入状态（只读）：活跃会话、排队者、槽总量与每一项理由。

    控制台"诊断"页要回答的不是"上限是多少"，而是**"现在为什么只开了 N 路"**。
    所以这里把 `system_slots` 内部用到的每个输入都摊开：设计上限、实测会话
    占用、硬件额度、API 压力、等待队列。任何一个读不到都保留原样（0 表示
    "没有样本"有专门字段说明），不在这里编一个好看的数。
    """
    with _SLOT_COND:
        active = int(_ACTIVE_SESSIONS)
        waiters = [(int(p), int(seq)) for p, seq in _WAITERS]
    per, per_why = session_cost()
    api_state, api_score, api_reason = api_pressure()
    mem = _mem_avail_mb()
    cpu = cpu_percent(0.0)
    allowance = hardware_allowance_mb(mem)
    notes = []
    if not getattr(mem, "known", True):
        notes.append(_unknown_reason(mem, "可用内存"))
    if not getattr(cpu, "known", True):
        notes.append(_unknown_reason(cpu, "CPU"))
    if notes:
        per_why = f"{per_why}｜" + "；".join(notes)
    return {
        "active": active,
        "budget": session_budget(),
        "waiters": len(waiters),
        "waiting_priorities": sorted({p for p, _ in waiters}),
        "configured_ceiling": configured_ceiling(),
        "design_budget_mb": design_budget_mb(),
        "session_mb": per,
        "session_why": per_why,
        "hardware_allowance_mb": allowance,
        "memory": mem.as_dict(),
        "cpu": cpu.as_dict(),
        "api": {"state": api_state, "score": round(float(api_score), 3),
                "reason": api_reason},
    }


def acquire_session_slot(timeout: float = 0,
                         priority: int | None = None) -> bool:
    """拿一个会话槽；槽满/内存不足/CPU 触顶时排队，API 饱和时立即拒绝。

    `priority` 不传时用当前线程 `priority_scope` 声明的值（默认 2=其他 Topic）。
    槽位竞争按 (priority, 排队序号) 从小到大发槽：高优先级等待者先拿，
    低优先级继续等；低优先级仍可在余额里跑满，只是抢槽时让位。
    返回 False = API 饱和、收到停止信号、等待超时或槽位管理器故障。
    本函数**不向调用方抛异常**：session.py 的旧异常分支会降级成无限制
    继续，因此内部故障必须在这里变成拒绝并留痕，而不是逃到那个分支。
    """
    global _ACTIVE_SESSIONS
    token = None
    try:
        deadline = (time.time() + float(timeout)) if timeout and timeout > 0 else 0.0
        token = _register_waiter(
            current_priority() if priority is None else int(priority))
        while True:
            if _stop_requested():
                return False
            if api_pressure()[0] == "saturated":
                return False
            # 遥测在锁外读：cpu_percent / session_budget 会读系统计数器，
            # macOS 上还可能退回起子进程（最长 3s 超时）。持着 _SLOT_COND
            # 做这些会把其他线程的登记/释放/发槽一起卡住。
            cpu = cpu_percent(0.10)
            budget = session_budget()
            with _SLOT_COND:
                # unknown 不伪装成 0%：无活跃时允许 1 路探活；已有活跃时
                # 不新增。已知高 CPU 保持原来的滞回口径。
                cpu_ok = ((not getattr(cpu, "known", True)
                          and _ACTIVE_SESSIONS == 0)
                          or (getattr(cpu, "known", True)
                              and (cpu < CPU_LIMIT_PCT or _ACTIVE_SESSIONS == 0)))
                if (budget > 0 and _ACTIVE_SESSIONS < budget and cpu_ok
                        and _best_waiter() == token):
                    _ACTIVE_SESSIONS += 1
                    return True
                if deadline and time.time() >= deadline:
                    return False
                _SLOT_COND.wait(timeout=1.0)
    except Exception as exc:  # noqa: BLE001（槽位故障=拒绝，绝不向外抛后被无限放行）
        _LOG.warning("会话槽管理器不可用，拒绝新会话：%s: %s",
                     type(exc).__name__, exc)
        return False
    finally:
        if token is not None:
            try:
                _unregister_waiter(token)
            except Exception as exc:  # noqa: BLE001（注销失败只留痕，不能覆盖返回值）
                _LOG.warning("会话槽等待者注销失败：%s: %s",
                             type(exc).__name__, exc)


def release_session_slot() -> None:
    global _ACTIVE_SESSIONS
    with _SLOT_COND:
        _ACTIVE_SESSIONS = max(0, _ACTIVE_SESSIONS - 1)
        _SLOT_COND.notify_all()


def _unknown_reason(reading: object, label: str) -> str:
    source = str(getattr(reading, "source", "unknown") or "unknown")
    reason = str(getattr(reading, "reason", "") or "读数不可知")
    return f"{label} unknown（来源 {source}：{reason}）"


def plan_parallelism(requested: int, wave_width: int, avail_mb: int, cores: int,
                     load1: float = 0.0, reserve_mb: int = MEM_RESERVE_MB,
                     ceiling: int = CEILING) -> tuple[int, str]:
    """**同时**跑几个执行会话。返回 (n, 理由)，n 可以为 0。

    三条上界取最小，**没有任何"低于某个值就固定为 1"的分支**：

    1. **请求值**（`requested`）：调用方要几个。只降不升。
    2. **本波任务数**（`wave_width`）：没有第二个任务就没有并行可言。
       规划者把目标拆成 1 个任务（"算 1+1"这种拆不开的），这里自然是 1。
    3. **利用率闸**（plan）：MemAvailable ≤ 保留线（300MB）→ 0（真闸，
       会 OOM）；其余**不按每会话预估 MB 折算**（2026-11-22 用户口径：
       "每个会话 400MB"是预估性硬限制，已废除——设备没到高占用就没有
       限制），并发数受 CEILING 保险丝压。**核数与负载不参与判定**——
       会话几乎全程在等网络回包（`cores` 仍写进理由串，只在排障时看）。

    **为什么装不下要返回 0 而不是 1**：把它写成 1 是"取巧"——看起来
    "还能跑一个"，实际上 `can_start()` 下一层就会把它拒掉，日志里只留下
    "资源不足"，看不出真原因是内存根本不够。0 是一个可行动的信号：
    调用方据此**等内存**或**暂缓**，而不是假装开工。

    纯函数：不读 /proc、不碰配置，测试可以精确构造边界。
    """
    requested = max(0, int(requested or 0))
    wave_width = max(0, int(wave_width or 0))
    if not getattr(avail_mb, "known", True):
        n = min(requested, wave_width, UNKNOWN_MAX_NEW)
        why = _unknown_reason(avail_mb, "可用内存")
        return max(0, n), f"{why}；采用有界保守 {max(0, n)} 路，不按内存充足处理"

    dev, dev_why = plan(int(avail_mb), int(cores), float(load1),
                        ceiling=int(ceiling), reserve_mb=int(reserve_mb))
    n = min(requested, wave_width, dev, max(1, int(ceiling)))
    n = max(0, n)
    reason = (f"请求 {requested}｜本波任务 {wave_width}｜设备上限 {dev}"
              f"（{dev_why}）｜取 {n}")
    if n == 0:
        if requested <= 0:
            reason += "；调用方没有请求并行度"
        elif wave_width <= 0:
            reason += "；本波没有可派发的任务"
        else:
            reason += "；内存/CPU 现在一个都装不下"
    elif n < requested:
        # 谁把 n 卡住的就说谁，不要笼统写"被压住"
        limits = {"请求值": requested, "本波任务数": wave_width,
                  "设备上限": dev, "运营上限": max(1, int(ceiling))}
        binding = min(limits, key=lambda k: limits[k])
        reason += f"；瓶颈是「{binding}」"
    return n, reason
