#!/usr/bin/env python3
"""跨平台内存/CPU 遥测、unknown 保守准入与槽位异常收敛。"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import session as session_mod
from agent_stack.runtime import capacity as CAP
from agent_stack.runtime import platform_resources as PR


def memory(value: int | None, *, source: str = "injected",
           reason: str = "") -> PR.MemoryReading:
    return PR.MemoryReading(value, None, source, reason)


def cpu(value: float | None, *, source: str = "injected",
        reason: str = "") -> PR.CpuReading:
    return PR.CpuReading(value, source, reason)


class PlatformAdapterTests(unittest.TestCase):
    def test_linux_meminfo_uses_memavailable_and_total(self):
        text = ("MemTotal:       16384000 kB\n"
                "MemFree:         1024000 kB\n"
                "MemAvailable:    2097152 kB\n")
        out = PR.linux_memory_from_text(text)
        self.assertTrue(out.known, out.reason)
        self.assertEqual(out.avail_mb, 2048)
        self.assertEqual(out.total_mb, 16000)
        self.assertIn("/proc/meminfo", out.source)

    def test_linux_meminfo_without_available_is_unknown(self):
        out = PR.linux_memory_from_text("MemTotal: 1024 kB\nMemFree: 512 kB\n")
        self.assertFalse(out.known)
        self.assertIsNone(out.avail_mb)
        self.assertIn("MemAvailable", out.reason)

    def test_macos_memory_counts_free_and_inactive_pages(self):
        out = PR.macos_memory_from_counts(
            free=262144, inactive=262144, page_size=4096,
            total_bytes=16 * 1024 ** 3)
        self.assertTrue(out.known, out.reason)
        self.assertEqual(out.avail_mb, 2048)
        self.assertEqual(out.total_mb, 16384)
        self.assertIn("host_statistics64", out.source)
        self.assertIn("hw.pagesize", out.source)

    def test_linux_cpu_counts_include_iowait_as_idle(self):
        out = PR.linux_cpu_times_from_text(
            "cpu 100 0 200 600 100 0 0 0\ncpu0 50 0 100 300 50 0 0 0\n")
        self.assertEqual(out.idle, 700)
        self.assertEqual(out.total, 1000)
        self.assertIn("/proc/stat", out.source)

    def test_macos_cpu_counts_use_mach_user_system_idle_nice_order(self):
        out = PR.macos_cpu_times_from_ticks((100, 200, 600, 100))
        self.assertEqual(out.idle, 600)
        self.assertEqual(out.total, 1000)
        self.assertIn("host_statistics", out.source)

    def test_unknown_platform_cpu_error_is_explicit(self):
        with self.assertRaisesRegex(OSError, "unsupported platform"):
            PR.cpu_times("plan9")

    def test_platform_dispatch_covers_linux_windows_macos_and_unknown(self):
        readings = {
            "linux": PR.MemoryReading(2048, 4096, "linux-test"),
            "win32": PR.MemoryReading(1024, 4096, "windows-test"),
            "darwin": PR.MemoryReading(512, 4096, "macos-test"),
        }
        targets = {"linux": "_linux_memory", "win32": "_windows_memory",
                   "darwin": "_macos_memory"}
        for name, expected in readings.items():
            with patch.object(PR, targets[name], return_value=expected) as reader:
                self.assertIs(PR.memory_status(name), expected)
                reader.assert_called_once_with()
        unknown = PR.memory_status("plan9")
        self.assertFalse(unknown.known)
        self.assertIn("plan9", unknown.reason)
        self.assertIn("unknown", unknown.source)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only real API probe")
    def test_windows_globalmemorystatusex_and_getsystemtimes_real_reading(self):
        mem = PR.memory_status("win32")
        print(f"WINDOWS_MEMORY_PROBE known={mem.known} avail={mem.avail_mb}MB "
              f"total={mem.total_mb}MB source={mem.source} reason={mem.reason}")
        self.assertTrue(mem.known, mem.reason)
        self.assertGreater(mem.avail_mb, 0)
        self.assertIsNotNone(mem.total_mb)
        self.assertLessEqual(mem.avail_mb, mem.total_mb)
        self.assertIn("GlobalMemoryStatusEx", mem.source)

        CAP.reset_telemetry_cache_for_tests()
        with patch.dict(os.environ, {"AGENT_STACK_TEST": "0"}):
            used = CAP.cpu_percent(0.05)
        print(f"WINDOWS_CPU_PROBE known={used.known} value={float(used):.2f}% "
              f"source={used.source} reason={used.reason}")
        self.assertTrue(used.known, used.reason)
        self.assertGreaterEqual(float(used), 0.0)
        self.assertLessEqual(float(used), 100.0)
        self.assertIn("GetSystemTimes", used.source)


class CapacityTelemetryTests(unittest.TestCase):
    def setUp(self):
        CAP.reset_telemetry_cache_for_tests()
        CAP.set_api_pressure_reader(None)
        CAP._ACTIVE_SESSIONS = 0
        CAP._WAITERS.clear()
        CAP._WAIT_SEQ = 0

    def tearDown(self):
        CAP.set_api_pressure_reader(None)
        CAP._ACTIVE_SESSIONS = 0
        CAP._WAITERS.clear()

    def _slots(self, requested=99, *, mem_reading=None, cpu_reading=None,
               active=0):
        if mem_reading is None:
            mem_reading = memory(10240, source="real-mem")
        if cpu_reading is None:
            cpu_reading = cpu(10.0, source="real-cpu")
        with patch.object(CAP, "cpu_percent", return_value=cpu_reading), \
                patch.object(CAP, "design_budget_mb", return_value=4096), \
                patch.object(CAP, "session_cost", return_value=(320, "样本 9")), \
                patch.object(CAP, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            return CAP.system_slots(requested, active=active,
                                    avail_mb=mem_reading)

    def test_normal_known_readings_keep_existing_design_slots(self):
        n, why = self._slots()
        self.assertEqual(n, 12, why)
        self.assertIn("设计上限 4096MB", why)
        self.assertNotIn("unknown", why)

    def test_low_memory_keeps_hardware_allowance(self):
        n, why = self._slots(mem_reading=memory(2048, source="/proc/meminfo"))
        self.assertEqual(n, 4, why)
        n0, why0 = self._slots(mem_reading=memory(250, source="/proc/meminfo"),
                               active=3)
        self.assertEqual(n0, 0, why0)
        self.assertIn("保留线", why0)

    def test_high_cpu_with_active_session_rejects_new_slots(self):
        n, why = self._slots(cpu_reading=cpu(95.0), active=2)
        self.assertEqual(n, 0, why)
        self.assertIn("CPU 95%", why)
        self.assertIn("维持当前 2 路", why)

    def test_unknown_memory_is_explicit_and_capped_at_one(self):
        unknown = memory(None, source="GlobalMemoryStatusEx",
                         reason="ctypes call failed")
        n, why = self._slots(mem_reading=unknown)
        self.assertEqual(n, 1, why)
        self.assertIn("unknown", why)
        self.assertIn("ctypes call failed", why)
        self.assertIn("保守", why)
        with patch.object(CAP, "_mem_avail_mb", return_value=unknown), \
                patch.object(CAP, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            self.assertEqual(CAP.session_budget(), 1)

    def test_unknown_cpu_is_not_reported_as_zero_and_capped_at_one(self):
        unknown = cpu(None, source="GetSystemTimes", reason="kernel32 unavailable")
        n, why = self._slots(cpu_reading=unknown)
        self.assertEqual(n, 1, why)
        self.assertIn("CPU unknown", why)
        self.assertIn("kernel32 unavailable", why)
        self.assertNotIn("CPU 0%", why)
        n_active, why_active = self._slots(cpu_reading=unknown, active=1)
        self.assertEqual(n_active, 0, why_active)

    def test_snapshot_exposes_source_and_unknown_reason(self):
        unknown_mem = memory(None, source="host_statistics64", reason="mach error 5")
        unknown_cpu = cpu(None, source="host_statistics", reason="mach error 5")
        with patch.object(CAP, "_mem_avail_mb", return_value=unknown_mem), \
                patch.object(CAP, "cpu_percent", return_value=unknown_cpu), \
                patch.object(CAP, "design_budget_mb", return_value=4096), \
                patch.object(CAP, "session_cost", return_value=(320, "样本 1")), \
                patch.object(CAP, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            snap = CAP.admission_snapshot()
        self.assertFalse(snap["memory"]["known"])
        self.assertIsNone(snap["memory"]["avail_mb"])
        self.assertEqual(snap["memory"]["source"], "host_statistics64")
        self.assertIn("mach error 5", snap["memory"]["reason"])
        self.assertFalse(snap["cpu"]["known"])
        self.assertIsNone(snap["cpu"]["percent"])
        self.assertIn("mach error 5", snap["cpu"]["reason"])
        # 当前不能改 apps/diagnostics.py；把 unknown 接进它已经展示的字段，
        # 确保原因不只存在于一个无人读取的新字典里。
        self.assertIn("mach error 5", snap["session_why"])

    def test_legacy_parallelism_with_unknown_reading_is_bounded_not_fake_oom(self):
        unknown = memory(None, source="/proc/meminfo", reason="read failed")
        n, why = CAP.plan_parallelism(8, 8, avail_mb=unknown, cores=4)
        self.assertEqual(n, 1, why)
        self.assertIn("unknown", why)
        self.assertNotIn("会 OOM", why)
        n0, why0 = CAP.plan_parallelism(8, 8, avail_mb=0, cores=4)
        self.assertEqual(n0, 0, why0)

    def test_memory_reading_is_cached(self):
        reading = PR.MemoryReading(2048, 4096, "cache-test")
        with patch.object(PR, "memory_status", return_value=reading) as reader:
            first = CAP._mem_avail_mb()
            second = CAP._mem_avail_mb()
        self.assertEqual(int(first), 2048)
        self.assertEqual(int(second), 2048)
        reader.assert_called_once_with()

    def test_cpu_counter_sampling_is_cached_between_wait_loops(self):
        samples = [
            PR.CpuTimes(100, 1000, "cache-cpu"),
            PR.CpuTimes(200, 2000, "cache-cpu"),
        ]
        CAP.reset_telemetry_cache_for_tests()
        with patch.dict(os.environ, {"AGENT_STACK_TEST": "0"}), \
                patch.object(PR, "cpu_times", side_effect=samples) as reader, \
                patch.object(CAP.time, "sleep", return_value=None):
            first = CAP.cpu_percent(0.1)
            second = CAP.cpu_percent(0.1)
        self.assertAlmostEqual(float(first), 90.0)
        self.assertAlmostEqual(float(second), 90.0)
        self.assertEqual(reader.call_count, 2)


class AcquireFailureTests(unittest.TestCase):
    def setUp(self):
        CAP.reset_telemetry_cache_for_tests()
        CAP._ACTIVE_SESSIONS = 0
        CAP._WAITERS.clear()

    def test_register_failure_returns_false_and_logs(self):
        with patch.object(CAP, "_register_waiter",
                          side_effect=RuntimeError("waiter queue broken")):
            with self.assertLogs("agent_stack.runtime.capacity", level="WARNING") as logs:
                held = CAP.acquire_session_slot(timeout=0)
        self.assertFalse(held)
        self.assertIn("waiter queue broken", "\n".join(logs.output))
        self.assertEqual(CAP.active_sessions(), 0)

    def test_loop_failure_unregisters_and_does_not_raise(self):
        with patch.object(CAP, "_stop_requested", return_value=False), \
                patch.object(CAP, "api_pressure",
                             side_effect=RuntimeError("api cache broken")):
            with self.assertLogs("agent_stack.runtime.capacity", level="WARNING"):
                held = CAP.acquire_session_slot(timeout=0)
        self.assertFalse(held)
        self.assertEqual(CAP._WAITERS, [])
        self.assertEqual(CAP.active_sessions(), 0)

    def test_session_run_stops_without_runner_when_acquire_fails_internally(self):
        from agent_stack.runtime import shutdown

        with patch.object(session_mod, "_llm", None), \
                patch.object(session_mod, "_get_llm", return_value=Mock()), \
                patch.object(CAP, "_register_waiter",
                             side_effect=RuntimeError("capacity broken")), \
                patch.object(shutdown, "requested", return_value=False), \
                patch.object(session_mod, "_run_inner") as run_inner, \
                self.assertLogs("agent_stack.runtime.capacity", level="WARNING"):
            result = session_mod.run("executor", "prompt", ROOT)
        self.assertTrue(result.stopped)
        self.assertEqual(result.rc, shutdown.STOPPED_RC)
        run_inner.assert_not_called()
        self.assertEqual(CAP.active_sessions(), 0)


class ProcessPeakTests(unittest.TestCase):
    """跨平台单进程峰值采样：准入层的样本源不再只有 Linux /proc。"""

    def test_invalid_pid_returns_zero(self):
        self.assertEqual(PR.process_peak_mb(0), 0.0)
        self.assertEqual(PR.process_peak_mb(-5), 0.0)
        self.assertEqual(PR.process_peak_mb("not-a-pid"), 0.0)
        self.assertEqual(PR.process_peak_mb(2 ** 30), 0.0)

    def test_real_child_process_peak_is_positive(self):
        import subprocess
        code = ("import time\n"
                "buf = bytearray(96 * 1024 * 1024)\n"
                "for i in range(0, len(buf), 4096):\n"
                "    buf[i] = 1\n"
                "time.sleep(0.8)\n")
        proc = subprocess.Popen([sys.executable, "-c", code])
        try:
            peak = 0.0
            deadline = time.time() + 10.0
            while time.time() < deadline and proc.poll() is None:
                peak = max(peak, PR.process_peak_mb(proc.pid))
                if peak >= 40.0:
                    break
                time.sleep(0.05)
            # 96MB 的 bytearray 逐页触碰后常驻，任何平台的峰值口径都应远超 16MB
            self.assertGreater(peak, 16.0, f"peak={peak}MB")
        finally:
            proc.wait(timeout=15)

    def test_local_driver_records_peak_for_admission(self):
        import tempfile
        from agent_stack.agents.drivers import local as LOCAL
        from agent_stack.runtime import liveness as LIVE
        LIVE.reset_last_rss()
        code = ("import time\n"
                "buf = bytearray(96 * 1024 * 1024)\n"
                "for i in range(0, len(buf), 4096):\n"
                "    buf[i] = 1\n"
                "print('ok', flush=True)\n"
                "time.sleep(0.8)\n")
        with tempfile.TemporaryDirectory() as raw:
            rc, out = LOCAL.run_process([sys.executable, "-c", code], raw)
        self.assertEqual(rc, 0, out[:200])
        # 没有这一步，非 Linux 上 admission 永远没有样本 → ceiling 恒为 1
        self.assertGreater(LIVE.last_rss_mb(), 16.0,
                           f"mb={LIVE.last_rss_mb()}")
        LIVE.reset_last_rss()

    def test_linux_psi_parser_and_priority_pressure_throttle(self):
        psi = PR.linux_psi_from_text(
            "some avg10=72.50 avg60=10.00 avg300=1.00 total=1\n",
            "some avg10=5.00 avg60=1.00 avg300=0.10 total=1\n"
            "full avg10=30.00 avg60=5.00 avg300=0.50 total=1\n")
        self.assertTrue(psi.known)
        self.assertTrue(psi.high)
        self.assertAlmostEqual(psi.cpu_some or 0.0, 72.5)
        self.assertAlmostEqual(psi.memory_full or 0.0, 30.0)
        self.assertFalse(PR.psi_pressure("win32").known)
        with patch.object(CAP, "psi_pressure", return_value=psi), \
                patch.object(CAP, "session_cost", return_value=(320, "x")):
            with CAP.priority_scope(CAP.PRIORITY_TOPIC):
                n, why = CAP.system_slots(4, cpu=10.0, avail_mb=4096,
                                          active=1, cap=4)
            self.assertEqual(n, 0)
            self.assertIn("PSI", why)
            with CAP.priority_scope(CAP.PRIORITY_TASK):
                n2, why2 = CAP.system_slots(4, cpu=10.0, avail_mb=4096,
                                            active=1, cap=4)
            self.assertEqual(n2, 1)
            self.assertIn("PSI", why2)

    def test_wait_session_operator_timeout_without_pidfd(self):
        # 无 fd 可等（非 Linux / 旧内核）时也必须按 operator_timeout 醒来并
        # 杀掉整个进程组，不能被一次无期限 proc.wait() 绕过。
        import tempfile
        from agent_stack.runtime import liveness as LIVE
        t0 = time.time()
        with tempfile.TemporaryDirectory() as raw:
            rc, out = LIVE.wait_session(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                Path(raw), profile="", operator_timeout=1.0)
        elapsed = time.time() - t0
        self.assertEqual(rc, 124, out[:160])
        self.assertIn("超时", out)
        self.assertLess(elapsed, 15.0, f"elapsed={elapsed:.1f}s")


if __name__ == "__main__":
    unittest.main(verbosity=2)
