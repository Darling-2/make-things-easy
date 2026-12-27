#!/usr/bin/env python3
"""Observed API saturation must gate concurrency without guessing unknown quota."""
from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import isolated_agents_config              # noqa: E402

from agent_stack.agents.base import Agent, AgentResult, AgentTask
from agent_stack.agents.session import SessionResult
from agent_stack.gateways.model import rateplan
from agent_stack.runtime import capacity


# 本模块所有用例都在隔离的租约目录里跑：~life/capacity-leases 是**跨进程**
# 账，真在跑的 flow/dashboard（或另一个终端）会占着槽，用例就会随“此刻
# 机器上有没有活进程”红/绿（2026-12-27 本机实测：有 1 个真租约时
# session_budget/active_sessions 多出 1，3 条断言挂掉）。
_LEASE_ENV = "AGENT_STACK_CAPACITY_LEASE_DIR"
_LEASE_SAVED = None
_LEASE_TMP = None


def setUpModule():
    global _LEASE_SAVED, _LEASE_TMP
    _LEASE_SAVED = os.environ.get(_LEASE_ENV)
    _LEASE_TMP = tempfile.mkdtemp(prefix="cap-pressure-leases-")
    os.environ[_LEASE_ENV] = _LEASE_TMP


def tearDownModule():
    if _LEASE_SAVED is None:
        os.environ.pop(_LEASE_ENV, None)
    else:
        os.environ[_LEASE_ENV] = _LEASE_SAVED
    if _LEASE_TMP:
        shutil.rmtree(_LEASE_TMP, ignore_errors=True)


class ApiPressureTests(unittest.TestCase):
    def setUp(self):
        self.plans = {"providers": {"p1": {"rpd": 2}, "p2": {"rpd": 5}}}
        self.rows: list[dict] = []
        self._patches = [
            patch.object(rateplan, "load", return_value=self.plans),
            patch.object(rateplan.usage, "rows", return_value=self.rows),
            patch.object(rateplan.usage.STORE, "read_lines", return_value=[]),
            patch.object(rateplan.time, "time", return_value=1000.0),
        ]
        for item in self._patches:
            item.start()

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()

    def test_all_known_routes_exhausted_is_saturated(self):
        self.rows.extend([{"ts": 1, "prov": "p1", "model": "m", "ok": 1},
                          {"ts": 2, "prov": "p1", "model": "m", "ok": 1}])
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"}])
        self.assertEqual(out["state"], "saturated")
        self.assertIn("p1:rpd", out["reason"])

    def test_one_healthy_route_prevents_global_saturation(self):
        self.rows.extend([{"ts": 1, "prov": "p1", "model": "m", "ok": 1},
                          {"ts": 2, "prov": "p1", "model": "m", "ok": 1}])
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                     {"model": "n", "provider": "p2"}])
        self.assertEqual(out["state"], "clear")

    def test_three_recent_429s_saturate_provider(self):
        self.plans["providers"]["p1"] = {"rpd": 100}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "m",
                          "ok": 0, "err": "HTTP 429"} for i in range(3))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"}])
        self.assertEqual(out["state"], "saturated")
        self.assertIn("strain", out["reason"])

    def test_two_server_errors_only_contribute_partial_strain(self):
        self.plans["providers"]["p1"] = {"rpd": 100}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "m",
                          "ok": 0, "err": "HTTP 503"} for i in range(2))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")
        self.assertAlmostEqual(out["score"], 0.24)

    def test_model_scoped_exhaustion_does_not_block_shared_provider_route(self):
        self.plans["providers"]["p1"] = {"rpd": 100, "models": {"m": {"rpd": 1}}}
        self.rows.append({"ts": 900, "prov": "p1", "model": "m", "ok": 1})
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                     {"model": "n", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")
        self.assertEqual(out["blocked"], 1)
        self.assertEqual(out["total"], 2)

    def test_model_scoped_strain_does_not_saturate_sibling_model(self):
        self.plans["providers"]["p1"] = {
            "rpd": 100, "models": {"m": {"rpd": 100}, "n": {"rpd": 100}}}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "m",
                          "ok": 0, "err": "HTTP 429"} for i in range(3))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                     {"model": "n", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")
        self.assertEqual(out["blocked"], 1)
        self.assertEqual(out["score"], 1.0)

    def test_declared_model_scope_isolates_provider_siblings(self):
        self.plans["providers"]["p1"] = {"rpd": 100, "scope": "model"}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "m",
                          "ok": 0, "err": "HTTP 429"} for i in range(3))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                     {"model": "n", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")
        self.assertEqual(out["blocked"], 1)

    def test_shared_scope_override_still_observes_provider_strain(self):
        self.plans["providers"]["p1"] = {
            "rpd": 100, "scope": "shared", "models": {"m": {"rpd": 100}}}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "n",
                          "ok": 0, "err": "HTTP 429"} for i in range(3))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                     {"model": "n", "provider": "p1"}])
        self.assertEqual(out["state"], "saturated")
        self.assertEqual(out["blocked"], 2)

    def test_provider_shared_scope_wins_over_model_db_limit(self):
        self.plans["providers"]["p1"] = {"rpd": 100, "scope": "shared"}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "n",
                          "ok": 0, "err": "HTTP 429"} for i in range(3))
        limits = {"m": {"rpd": 100, "scope": "model"}}
        with patch.object(rateplan, "model_limit",
                          side_effect=lambda model, label: limits.get(model, {})):
            out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                         {"model": "n", "provider": "p1"}])
        self.assertEqual(out["state"], "saturated")
        self.assertEqual(out["blocked"], 2)

    def test_provider_model_scope_wins_over_shared_model_db_limit(self):
        self.plans["providers"]["p1"] = {"rpd": 100, "scope": "model"}
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "n",
                          "ok": 0, "err": "HTTP 429"} for i in range(3))
        limits = {"m": {"rpd": 100, "scope": "shared"}}
        with patch.object(rateplan, "model_limit",
                          side_effect=lambda model, label: limits.get(model, {})):
            out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                         {"model": "n", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")
        self.assertEqual(out["blocked"], 1)

    def test_unavailable_route_is_blocked_without_quota_guess(self):
        out = rateplan.api_pressure([{"model": "m", "provider": "p1",
                                      "available_now": False}])
        self.assertEqual(out["state"], "saturated")
        self.assertIn("unavailable", out["reason"])

    def test_model_layer_saturates_when_all_candidates_are_unavailable(self):
        import agent_stack.gateways.model as model
        routes = [{"model": "m", "provider": "p1", "available_now": False}]
        with patch.object(model.policy, "available", return_value=routes):
            out = model.api_pressure()
        self.assertEqual(out["state"], "saturated")
        self.assertEqual(out["blocked"], 1)

    def test_unobservable_route_prevents_global_saturation(self):
        self.plans["providers"]["p1"] = {"rpd": 1}
        self.rows.append({"ts": 900, "prov": "p1", "model": "m", "ok": 1})
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"},
                                     {"model": "x", "provider": "p3"}])
        self.assertEqual(out["state"], "clear")
        self.assertEqual(out["blocked"], 1)
        self.assertEqual(out["total"], 2)

    def test_local_rejections_do_not_create_api_pressure(self):
        self.rows.extend({"ts": 900 + i, "prov": "p1", "model": "m",
                          "ok": 0, "err": "HTTP 429", "local": 1} for i in range(3))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")

    def test_stale_failures_outside_strain_window_are_ignored(self):
        self.plans["providers"]["p1"] = {"rpd": 100}
        self.rows.extend({"ts": 0, "prov": "p1", "model": "m",
                          "ok": 0, "err": "HTTP 429"} for _ in range(3))
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")

    def test_unknown_token_coverage_does_not_claim_exhaustion(self):
        self.plans["providers"]["p1"] = {"tpd": 10}
        self.rows.append({"ts": 1, "prov": "p1", "model": "m", "ok": 1,
                          "in_tok": 100, "out_tok": 100, "token_usage_known": False})
        out = rateplan.api_pressure([{"model": "m", "provider": "p1"}])
        self.assertEqual(out["state"], "clear")

    def test_empty_or_unobservable_routes_are_unknown(self):
        self.assertEqual(rateplan.api_pressure([])["state"], "unknown")
        self.assertEqual(rateplan.api_pressure([{"model": "m", "provider": "p3"}])["state"],
                         "unknown")

    def test_ledger_is_scanned_once_for_many_routes(self):
        with patch.object(rateplan.usage, "rows", return_value=self.rows) as rows, \
                patch.object(rateplan, "snapshot",
                             side_effect=AssertionError("must not rescan per route")):
            out = rateplan.api_pressure([{"model": "m1", "provider": "p1"},
                                         {"model": "m2", "provider": "p1"},
                                         {"model": "m3", "provider": "p2"}])
        self.assertEqual(out["state"], "clear")
        rows.assert_called_once_with(None)


class CapacityPressureTests(unittest.TestCase):
    def setUp(self):
        self._ceiling = patch.object(capacity, "configured_ceiling", return_value=16)
        # 这一组钉的是 API 压力，不是硬件额度：把硬件额度放开到设计上限之上，
        # 内存边界由 DesignBudgetTests / tests/test-capacity.py 单独覆盖。
        self._allowance = patch.object(capacity, "hardware_allowance_mb",
                                       return_value=8192)
        self._session = patch.object(capacity, "session_cost",
                                     return_value=(320, "测试夹具"))
        self._ceiling.start()
        self._allowance.start()
        self._session.start()

    def tearDown(self):
        capacity.set_api_pressure_reader(None)
        self._session.stop()
        self._allowance.stop()
        self._ceiling.stop()

    def test_saturated_api_stops_new_topic_permits(self):
        with patch.object(capacity, "api_pressure",
                          return_value=("saturated", 1.0, "all routes exhausted")):
            n, why = capacity.topic_target(8, cpu=10.0, avail_mb=2000)
        self.assertEqual(n, 0)
        self.assertIn("API 饱和", why)

    def test_clear_api_allows_requested_target(self):
        with patch.object(capacity, "api_pressure",
                          return_value=("clear", 0.0, "healthy")):
            n, _ = capacity.topic_target(8, cpu=10.0, avail_mb=2000)
        self.assertEqual(n, 8)

    def test_saturated_api_stops_new_wave_permits(self):
        with patch.object(capacity, "api_pressure",
                          return_value=("saturated", 1.0, "all routes exhausted")):
            n, _ = capacity.wave_target(6, cpu=10.0, avail_mb=2000)
        self.assertEqual(n, 0)

    def test_unwired_reader_is_unknown_and_does_not_block(self):
        capacity.set_api_pressure_reader(None)
        self.assertEqual(capacity.api_pressure()[0], "unknown")
        with patch.object(capacity, "_mem_avail_mb", return_value=2000):
            self.assertEqual(capacity.session_budget(), capacity.configured_ceiling())

    def test_reader_failure_is_unknown_and_fail_open(self):
        capacity.set_api_pressure_reader(Mock(side_effect=OSError("ledger unavailable")))
        state, _, _ = capacity.api_pressure()
        self.assertEqual(state, "unknown")
        with patch.object(capacity, "api_pressure", return_value=("unknown", 0.0, "failed")):
            n, _ = capacity.wave_target(5, cpu=10.0, avail_mb=2000)
        self.assertEqual(n, 5)

    def test_pressure_reader_is_cached(self):
        reader = Mock(return_value={"state": "clear", "score": 0.0, "reason": "ok"})
        capacity.set_api_pressure_reader(reader)
        capacity.api_pressure()
        capacity.api_pressure()
        reader.assert_called_once()

    def test_concurrent_cache_misses_call_reader_once(self):
        def observe():
            time.sleep(0.03)
            return {"state": "clear", "score": 0.0, "reason": "ok"}

        reader = Mock(side_effect=observe)
        capacity.set_api_pressure_reader(reader)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: capacity.api_pressure(), range(2)))
        self.assertEqual([r[0] for r in results], ["clear", "clear"])
        reader.assert_called_once()

    def test_recovery_has_hysteresis(self):
        reader = Mock(side_effect=[
            {"state": "saturated", "score": 1.0, "reason": "full"},
            {"state": "clear", "score": 0.0, "reason": "healthy"},
            {"state": "clear", "score": 0.0, "reason": "healthy"},
        ])
        capacity.set_api_pressure_reader(reader)
        with patch.object(capacity.time, "monotonic", side_effect=[100, 105, 120]):
            self.assertEqual(capacity.api_pressure()[0], "saturated")
            held = capacity.api_pressure()
            self.assertEqual(held[0], "saturated")
            self.assertEqual(held[1], 1.0)
            self.assertEqual(capacity.api_pressure()[0], "clear")

    def test_saturated_api_holds_active_session_count(self):
        with patch.object(capacity, "_mem_avail_mb", return_value=2000), \
                patch.object(capacity, "_ACTIVE_SESSIONS", 2), \
                patch.object(capacity, "api_pressure",
                             return_value=("saturated", 1.0, "full")):
            self.assertEqual(capacity.session_budget(), 2)
        with patch.object(capacity, "_mem_avail_mb", return_value=2000), \
                patch.object(capacity, "_ACTIVE_SESSIONS", 0), \
                patch.object(capacity, "api_pressure",
                             return_value=("saturated", 1.0, "full")):
            self.assertEqual(capacity.session_budget(), 0)

    def test_unknown_memory_does_not_bypass_known_api_saturation(self):
        with patch.object(capacity, "_mem_avail_mb", return_value=0), \
                patch.object(capacity, "_ACTIVE_SESSIONS", 0), \
                patch.object(capacity, "api_pressure",
                             return_value=("saturated", 1.0, "full")):
            self.assertEqual(capacity.session_budget(), 0)

    def test_real_session_slot_gate_rejects_new_work_while_saturated(self):
        with patch.object(capacity, "_stop_requested", return_value=False), \
                patch.object(capacity, "cpu_percent", return_value=10.0), \
                patch.object(capacity, "_mem_avail_mb", return_value=2000), \
                patch.object(capacity, "_ACTIVE_SESSIONS", 0), \
                patch.object(capacity, "api_pressure",
                             return_value=("saturated", 1.0, "full")):
            started = time.monotonic()
            self.assertFalse(capacity.acquire_session_slot())
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(capacity._ACTIVE_SESSIONS, 0)

    def test_pressure_uses_unordered_available_routes(self):
        import agent_stack.gateways.model as model
        with patch.object(model.policy, "available", return_value=[]) as available:
            out = model.api_pressure()
        available.assert_called_once_with(
            apply_order=False, hermes_only=True,
            include_cooling=True, include_held=True)
        self.assertEqual(out["state"], "unknown")

    def test_session_wires_reader_before_slot_and_defers_on_saturation(self):
        from agent_stack.agents import session as session_mod
        from agent_stack.runtime import shutdown

        events = []

        def wire_reader():
            events.append("llm")
            capacity.set_api_pressure_reader(
                lambda: {"state": "saturated", "score": 1.0, "reason": "full"})

        def reject_slot():
            events.append("slot")
            return False

        # 这段测的是“走模型层的会话”：需要出厂默认配置（本机 agents.json
        # 把默认壳换成外部 CLI 时不会过 _get_llm，wire 顺序自然不适用）。
        with isolated_agents_config(), \
                patch.object(session_mod, "_llm", None), \
                patch.object(session_mod, "_get_llm", side_effect=wire_reader), \
                patch.object(capacity, "acquire_session_slot", side_effect=reject_slot), \
                patch.object(capacity, "api_pressure",
                             return_value=("saturated", 1.0, "full")), \
                patch.object(shutdown, "requested", return_value=False), \
                patch.object(session_mod, "_run_inner") as run_inner:
            result = session_mod.run("executor", "prompt", ROOT)
        self.assertEqual(events, ["llm", "slot"])
        self.assertEqual(result.rc, capacity.CAPACITY_DEFERRED_RC)
        self.assertFalse(result.stopped)
        self.assertTrue(result.deferred)
        run_inner.assert_not_called()

    def test_agent_preserves_deferral_without_parsing_failure(self):
        from agent_stack.agents import session as session_mod
        from agent_stack.runtime import shutdown

        class DummyAgent(Agent):
            def prompt_body(self, task):
                return "work"

        agent = DummyAgent()
        agent.role = "executor"
        deferred = SessionResult(rc=capacity.CAPACITY_DEFERRED_RC, deferred=True,
                                 error="API saturated")
        with patch.object(shutdown, "requested", return_value=False), \
                patch.object(session_mod, "run", return_value=deferred), \
                patch.object(agent, "toolsets", return_value="file"), \
                patch.object(agent, "prompt", return_value=""):
            result = agent.act(AgentTask(), store=Mock(), tracker=Mock())
        self.assertEqual(result.rc, capacity.CAPACITY_DEFERRED_RC)
        self.assertTrue(result.deferred)
        self.assertFalse(result.stopped)
        self.assertEqual(result.reason, "API saturated")

    def test_workstream_and_assembly_deferral_do_not_charge_rounds(self):
        from agent_stack.flow.assembly import AssemblyUnit
        from agent_stack.flow.workstream import WorkUnit

        deferred = AgentResult(rc=capacity.CAPACITY_DEFERRED_RC, deferred=True,
                               reason="API saturated")
        agent = Mock()
        agent.act.return_value = deferred
        verdict = Mock()
        verdict.feedback_text.return_value = "fix"
        verdict.actionable = []
        verdict.route_to = ""

        work = WorkUnit(ws=Mock(id="ws", agent="executor", model=""),
                        agent=agent, store=Mock(), worktree=ROOT, rounds=1)
        with patch.object(work, "_task", return_value=AgentTask()):
            self.assertFalse(work.revise(verdict))
        self.assertEqual(work.rounds, 1)
        self.assertTrue(work.infra)
        self.assertFalse(work.stopped)

        assembly = AssemblyUnit(goal="goal", agent=agent, rounds=1)
        with patch.object(assembly, "_task", return_value=AgentTask()):
            self.assertFalse(assembly.revise(verdict))
        self.assertEqual(assembly.rounds, 1)
        self.assertTrue(assembly.infra)
        self.assertTrue(assembly.deferred)
        self.assertFalse(assembly.stopped)

    def test_model_layer_registers_reader(self):
        import agent_stack.gateways.model as model
        importlib.reload(model)
        self.assertIsNotNone(capacity._API_PRESSURE_READER)


class BudgetAndPriorityTests(unittest.TestCase):
    """设计内存上限 / 硬件额度 / 会话优先级三层口径。"""

    def test_two_caps_take_the_smaller_one(self):
        with patch.object(capacity, "design_budget_mb", return_value=4096), \
                patch.object(capacity, "session_cost",
                             return_value=(320, "测试夹具")), \
                patch.object(capacity, "hardware_allowance_mb", return_value=4096), \
                patch.object(capacity, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            n, why = capacity.system_slots(99, cpu=10.0, active=0)
        self.assertEqual(n, 12, why)   # 硬件宽裕：跑满 4GB 设计上限

        with patch.object(capacity, "design_budget_mb", return_value=4096), \
                patch.object(capacity, "session_cost",
                             return_value=(320, "测试夹具")), \
                patch.object(capacity, "hardware_allowance_mb", return_value=1311), \
                patch.object(capacity, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            n, why = capacity.system_slots(99, cpu=10.0, active=0)
        self.assertEqual(n, 4, why)    # 设备只剩 2GB：系统最多约 1.3GB

    def test_measured_session_cost_drives_slots(self):
        with patch.object(capacity, "design_budget_mb", return_value=4096), \
                patch.object(capacity, "session_cost",
                             return_value=(600, "实测 600MB（样本 5）")), \
                patch.object(capacity, "hardware_allowance_mb", return_value=4096), \
                patch.object(capacity, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            n, why = capacity.system_slots(99, cpu=10.0, active=0)
        self.assertEqual(n, 6, why)          # 4096 / 600 = 6
        self.assertIn("实测 600MB", why)

    def test_no_sample_bootstraps_one_session(self):
        with patch.object(capacity, "design_budget_mb", return_value=4096), \
                patch.object(capacity, "session_cost",
                             return_value=(0, "尚无实测样本")), \
                patch.object(capacity, "hardware_allowance_mb", return_value=4096), \
                patch.object(capacity, "api_pressure",
                             return_value=("clear", 0.0, "ok")):
            n, why = capacity.system_slots(99, cpu=10.0, active=0)
        self.assertEqual(n, 1, why)          # 不拿默认 MB 冒充实测
        self.assertIn("先跑 1 路取样", why)

    def test_admission_typical_cost_uses_real_samples_only(self):
        from agent_stack.runtime import admission
        with patch.object(admission, "_read", return_value={
                "executor": {"ema": 610.0, "n": 4},
                "explorer": {"ema": 230.0, "n": 6}}):
            self.assertEqual(admission.typical_mb(), (610.0, 10))
        with patch.object(admission, "_read", return_value={}):
            self.assertEqual(admission.typical_mb(), (0.0, 0))
            self.assertEqual(admission.ema_for("executor"), 0.0)

    def test_hardware_allowance_leaves_room_for_other_programs(self):
        with patch.object(capacity, "design_budget_mb", return_value=4096):
            self.assertEqual(capacity.hardware_allowance_mb(10240), 4096)
            self.assertEqual(capacity.hardware_allowance_mb(2048), 1311)
            self.assertEqual(capacity.hardware_allowance_mb(250), 0)
            # 读不到可用内存（非 Linux）：不虚构硬件上限，按设计上限
            self.assertEqual(capacity.hardware_allowance_mb(0), 4096)

    def _capacity_patches(self, lease_dir):
        return [
            patch.dict(os.environ,
                       {"AGENT_STACK_CAPACITY_LEASE_DIR": str(lease_dir)}),
            patch.object(capacity, "configured_ceiling", return_value=1),
            patch.object(capacity, "hardware_allowance_mb", return_value=8192),
            patch.object(capacity, "session_cost",
                         return_value=(320, "测试夹具")),
            patch.object(capacity, "_mem_avail_mb", return_value=2000),
            patch.object(capacity, "_stop_requested", return_value=False),
            patch.object(capacity, "cpu_percent", return_value=10.0),
            patch.object(capacity, "api_pressure",
                         return_value=("clear", 0.0, "ok")),
            patch.object(capacity, "_ACTIVE_SESSIONS", 0),
        ]

    def test_lease_token_release_and_expiry_reclaim(self):
        with tempfile.TemporaryDirectory() as raw:
            patches = self._capacity_patches(Path(raw) / "leases")
            for item in patches:
                item.start()
            try:
                held = capacity.acquire_session_slot(timeout=0)
                self.assertTrue(held)
                self.assertTrue(held.token)
                self.assertEqual(capacity.active_sessions(), 1)
                # 满槽时第二路只试一次即拒绝，不超卖
                self.assertFalse(capacity.acquire_session_slot(timeout=0))
                # 错 token / 重复释放不扣槽
                self.assertFalse(capacity.release_session_slot("wrong-token"))
                self.assertEqual(capacity.active_sessions(), 1)
                self.assertTrue(capacity.release_session_slot(held))
                self.assertFalse(capacity.release_session_slot(held))
                self.assertEqual(capacity.active_sessions(), 0)
                # 过期且 owner 已死的租约被回收，不永久占槽
                leases = Path(raw) / "leases" / "leases"
                leases.mkdir(parents=True, exist_ok=True)
                dead = "d" * 32
                (leases / f"{dead}.json").write_text(json.dumps({
                    "token": dead, "pid": 99999999, "priority": 2,
                    "created_at": time.time() - 1000,
                    "heartbeat_at": time.time() - 1000,
                    "expires_at": time.time() - 1}), encoding="utf-8")
                self.assertEqual(capacity.active_sessions(), 0)
                held2 = capacity.acquire_session_slot(timeout=0)
                self.assertTrue(held2)
                self.assertTrue(capacity.release_session_slot(held2.token))
            finally:
                for item in reversed(patches):
                    item.stop()

    def test_cross_process_lease_no_oversell(self):
        with tempfile.TemporaryDirectory() as raw:
            lease_dir = Path(raw) / "leases"
            child_code = (
                "import time; "
                "from agent_stack.runtime import capacity as c; "
                "c.configured_ceiling=lambda: 1; "
                "c.hardware_allowance_mb=lambda *a: 8192; "
                "c.session_cost=lambda: (320, 'fixture'); "
                "c._mem_avail_mb=lambda: 2000; "
                "c._stop_requested=lambda: False; "
                "c.cpu_percent=lambda *a: 10.0; "
                "c.api_pressure=lambda: ('clear', 0.0, 'ok'); "
                "t=c.acquire_session_lease(timeout=5); "
                "print(t, flush=True); time.sleep(30)")
            env = {**os.environ,
                   "AGENT_STACK_CAPACITY_LEASE_DIR": str(lease_dir),
                   "PYTHONPATH": str(ROOT / "src")}
            child = subprocess.Popen(
                [sys.executable, "-c", child_code], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                token = child.stdout.readline().strip()
                self.assertTrue(token, child.stderr.read() if child.poll() else "")
                patches = self._capacity_patches(lease_dir)
                for item in patches:
                    item.start()
                try:
                    self.assertEqual(capacity.active_sessions(), 1)
                    self.assertFalse(
                        capacity.acquire_session_slot(timeout=0))
                    # 本进程错 token 不能释放子进程的槽
                    self.assertFalse(capacity.release_session_slot("wrong"))
                    self.assertEqual(capacity.active_sessions(), 1)
                finally:
                    for item in reversed(patches):
                        item.stop()
            finally:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # 部分沙箱/内核环境子进程不响应 SIGTERM（实测空 sleep 也
                    # 杀不掉）；升级 SIGKILL 收尾，不把清理失败记成产品缺陷。
                    child.kill()
                    child.wait(timeout=5)
            # owner 进程被杀后租约可回收（pid 探活或 TTL）
            patches = self._capacity_patches(lease_dir)
            for item in patches:
                item.start()
            try:
                deadline = time.time() + 3
                while capacity.active_sessions() and time.time() < deadline:
                    time.sleep(0.05)
                self.assertEqual(capacity.active_sessions(), 0)
            finally:
                for item in reversed(patches):
                    item.stop()

    def test_waiter_aging_prevents_starvation(self):
        now = 10000.0
        old_low = {"token": "old", "priority": capacity.PRIORITY_TOPIC,
                   "enqueued_at": now - 3 * capacity.AGING_INTERVAL_S}
        new_high = {"token": "new", "priority": capacity.PRIORITY_TASK,
                    "enqueued_at": now}
        self.assertLess(capacity._effective_priority(old_low, now),
                        capacity._effective_priority(new_high, now))

    def test_freed_slot_goes_to_highest_priority_waiter(self):
        from threading import Event, Thread

        got: dict[str, bool] = {}

        def waiter(name: str, prio: int, started: Event) -> None:
            started.set()
            got[name] = capacity.acquire_session_slot(priority=prio)

        low_started, high_started = Event(), Event()
        lease_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(lease_tmp.cleanup)
        with patch.dict(os.environ, {
                "AGENT_STACK_CAPACITY_LEASE_DIR": lease_tmp.name}), \
                patch.object(capacity, "configured_ceiling", return_value=1), \
                patch.object(capacity, "hardware_allowance_mb", return_value=8192), \
                patch.object(capacity, "session_cost",
                             return_value=(320, "测试夹具")), \
                patch.object(capacity, "_mem_avail_mb", return_value=2000), \
                patch.object(capacity, "_stop_requested", return_value=False), \
                patch.object(capacity, "cpu_percent", return_value=10.0), \
                patch.object(capacity, "api_pressure",
                             return_value=("clear", 0.0, "ok")), \
                patch.object(capacity, "_ACTIVE_SESSIONS", 1):
            low = Thread(target=waiter,
                         args=("low", capacity.PRIORITY_TOPIC, low_started),
                         daemon=True)
            low.start()
            self.assertTrue(low_started.wait(2))
            time.sleep(0.05)          # 让低优先级先排队
            high = Thread(target=waiter,
                          args=("high", capacity.PRIORITY_TASK, high_started),
                          daemon=True)
            high.start()
            self.assertTrue(high_started.wait(2))
            time.sleep(0.2)           # 两个等待者都已登记

            capacity.release_session_slot()   # 空出一个槽：应发给高优先级
            deadline = time.time() + 3
            while "high" not in got and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(got.get("high"))
            self.assertNotIn("low", got)

            capacity.release_session_slot()   # 高优先级拿到后，才轮到低优先级
            deadline = time.time() + 3
            while "low" not in got and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(got.get("low"))
            capacity.release_session_slot()   # 清理 low 的租约
        low.join(1)
        high.join(1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
