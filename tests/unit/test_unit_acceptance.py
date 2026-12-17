#!/usr/bin/env python3
"""容器验收独立回归：真实磁盘/TopicStore/handler，只有模型与会话用剧本。

运行：python3 tests/unit/test_unit_acceptance.py
不修改 test_unit_runner；不替换 assembly/merged_verify/final_review 或 handler。
故障注入仅限预算 usage 读取和验收账本原子 rename 的 I/O 边界。
"""
from __future__ import annotations

import copy
import json
import os
import shlex
import subprocess
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from test_unit_runner import (  # noqa: E402
    GOOD_PLAN, PROPOSAL, SESSIONS, ScriptLLM, SessionScript,
    _drive_to_execution_done, ctx_of, home_ctx, injected, new_container,
)
from agent_stack.agents import session as SESS  # noqa: E402
from agent_stack.contracts import FlowAction, WorkstreamState  # noqa: E402
from agent_stack.contracts import ag_contract as AG  # noqa: E402
from agent_stack.flow import budget as BUD  # noqa: E402
from agent_stack.flow import unit_acceptance as UA  # noqa: E402
from agent_stack.flow import unit_runner as UR  # noqa: E402
from agent_stack.flow.workspace import topic_workspace  # noqa: E402
from agent_stack.ports import state as STATE  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402


def _stable_auditor(producer_model, **kw):
    candidate = {"model": "qwen/qwen3.8-27b", "family": "qwen",
                 "provider": "gateway", "score": 47}
    return {"model": candidate["model"], "family": "qwen",
            "provider": "gateway", "score": 47, "degraded": False,
            "cross_family": True, "why": "验收夹具固定跨家族裁判",
            "candidates": [candidate]}


class UnitAcceptanceTests(unittest.TestCase):
    @contextmanager
    def case(self, phase="assembling"):
        with home_ctx() as home:
            store = TopicStore(home / "topics")
            name = new_container(store)
            # 播种 fp（L2 replan 新颖闸）：本套件钉「梯子尽→如实记账」：
            # 显式耗尽 replan 预算。档位读活值（escalation._budget_knobs）——
            # v6.48 把 pipeline.max_replan 提档 2/3→4 后硬编码 3 等于还给梯子
            # 留一发：重规划复位相位（→interface_refining 重走），打穿本套件
            # 的 exhaustion/证据缺失/损坏账本三条断言（2026-11-22 深检实锤）。
            from agent_stack.flow import escalation as ESC
            store.set_phase(name, store.load(name).phase,
                            escalation_round=ESC._budget_knobs()[0])
            calls = []
            llm = ScriptLLM({"plan": GOOD_PLAN, "proposal": PROPOSAL,
                             "review": {"verdict": "pass", "reasons": []}}, calls)
            ctx = ctx_of(name, llm)
            with injected(calls) as gateway, patch(
                    "agent_stack.ops.checker.choose_auditor",
                    side_effect=_stable_auditor), patch(
                    "agent_stack.runtime.capacity.wave_target",
                    lambda n, **kw: (1, "验收夹具固定串行波次")), patch(
                    "agent_stack.runtime.capacity.acquire_session_slot",
                    return_value=True), patch(
                    "agent_stack.runtime.capacity.release_session_slot"):
                if phase != "received":
                    if phase == "skeleton_planning":
                        UR.step(name, ctx)
                    else:
                        _drive_to_execution_done(store, name, llm)
                        self.assertEqual(store.load(name).phase, "assembling")
                        rows = store.load_workstreams(name)
                        self.assertEqual(len(rows), 2)
                        self.assertTrue(
                            all(w.state == "succeeded" for w in rows),
                            [(w.id, w.state, w.evidence) for w in rows])
                        self.assertTrue(all(ctx.bb.read_delivery(w.unit_id)["files"]
                                            for w in rows))
                        self.advance_to(ctx, phase)
                self.assertEqual(store.load(name).phase, phase)
                yield ctx, calls, gateway

    def advance_to(self, ctx, phase, steps=20):
        trace = []
        for _ in range(steps):
            current = ctx.store.load(ctx.unit).phase
            if current == phase:
                return
            trace.append((current, UR.step(ctx.unit, ctx)))
        self.fail(f"未到 {phase}: {trace}")

    def records(self, ctx):
        return json.loads((ctx.store.dir(ctx.unit) / "unit-acceptance.json")
                          .read_text(encoding="utf-8"))

    def events(self, ctx):
        return [json.loads(line) for line in
                (ctx.store.dir(ctx.unit) / "events.jsonl")
                .read_text(encoding="utf-8").splitlines() if line.strip()]

    def assert_not_succeeded(self, ctx, steps=8):
        for _ in range(steps):
            topic = ctx.store.load(ctx.unit)
            self.assertNotEqual(topic.terminal_outcome, "succeeded")
            if topic.phase in ("closed", "quarantined", "failed", "paused"):
                break
            UR.step(ctx.unit, ctx)
        self.assertNotEqual(ctx.store.load(ctx.unit).terminal_outcome, "succeeded")
        for event in self.events(ctx):
            if event.get("event") == "tail.outcome":
                self.assertNotEqual(event.get("outcome"), "succeeded")
                self.assertTrue(event.get("failed"), event)

    def mutate(self, ctx, kind):
        store, name = ctx.store, ctx.unit
        topic = store.load(name)
        rows = store.load_workstreams(name)
        row = next(w for w in rows if w.part == "u1")
        workspace = topic_workspace(name)
        if kind in ("report", "assembly_report", "artifact"):
            path = {"report": store.dir(name) / "report.md",
                    "assembly_report": workspace / "ASSEMBLY-REPORT.md",
                    "artifact": workspace / "report.md"}[kind]
            path.write_text(path.read_text(encoding="utf-8")
                            + "\n验收后新增的实质内容，必须重新审查。\n", encoding="utf-8")
        elif kind == "envelope":
            path = ctx.bb.root / "deliveries" / f"{row.unit_id}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["summary"] += "\n验收后新增限制：未实现导出。\n"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        elif kind == "commands":
            store.update_workstream(name, row.id,
                                    verify_commands=["test 1 -eq 2"])
        elif kind == "delivery":
            delivery = copy.deepcopy(topic.delivery or {})
            delivery["requirements"] = [{"id": "root-proof", "priority": "p0",
                                          "req_class": "machine", "text": "原始需求",
                                          "cmd": "test 1 -eq 2", "expect_rc": 0}]
            store.set_phase(name, topic.phase, delivery=delivery)
        elif kind == "roster":
            roster = copy.deepcopy(topic.roster)
            roster[0]["order_key"] += "-changed"
            store.set_phase(name, topic.phase, roster=roster)
        elif kind == "plan":
            path = store.dir(name) / UR.PLAN_FILE
            plan = json.loads(path.read_text(encoding="utf-8"))
            plan["requirements"].append("new-original-requirement")
            path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        elif kind == "contract":
            plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                              .read_text(encoding="utf-8"))
            key = plan["edges"][0]["key"]
            current = ctx.bb.read_current(key)
            payload = copy.deepcopy(current)
            payload["version"] = "2"
            payload["checks"] = ["新的验收要求"]
            payload["evidence_sha256"] = AG.compute_evidence_sha256(payload)
            ctx.bb.commit_contract(key, payload)
            self.assertNotEqual(ctx.bb.read_current(key), current)
        elif kind == "skeleton":
            skeleton = ctx.bb.read_skeleton()
            spec = copy.deepcopy(skeleton["spec"])
            spec["artifacts"][0]["satisfies"].append("new-root-requirement")
            ctx.bb.write_skeleton(spec)
        elif kind == "missing_envelope":
            (ctx.bb.root / "deliveries" / f"{row.unit_id}.json").unlink()
        elif kind == "missing_member":
            # 保留 required roster 条目，仅移除对应的真实 store 行。
            store.save_workstreams(name, [w for w in rows if w.id != row.id])
        elif kind == "empty_join":
            store.set_phase(name, topic.phase, roster=[])
            self.assertEqual(store.roster_join_set(name), [])
        else:
            self.fail(f"未知变更 {kind}")

    def test_success_requires_three_real_gates_and_current_pin(self):
        with self.case() as (ctx, calls, _):
            self.assertEqual(tuple(UA.GATES),
                             ("assembly", "merged_verify", "final_review"))
            for gate, next_phase in zip(UA.GATES,
                                        ("merged_verify", "final_review", "tail_planning")):
                action, why = UR.step(ctx.unit, ctx)
                self.assertEqual(action, FlowAction.ADVANCE.value, why)
                self.assertEqual(ctx.store.load(ctx.unit).phase, next_phase, why)
                records = self.records(ctx)
                self.assertIs(records[gate]["passed"], True)
                self.assertEqual(records[gate]["pin"], UA.snapshot(ctx)["pin"])
            snap, failures = UA.problems(ctx)
            self.assertEqual(failures, [])
            self.assertEqual(snap["failures"], [])
            self.assertEqual(set(snap["accepted"]),
                             {r["unit_id"] for r in ctx.store.roster_join_set(ctx.unit)})
            self.assertTrue(snap["pin"])
            self.assertEqual(snap, UA.snapshot(ctx))
            self.assertEqual(set(self.records(ctx)), set(UA.GATES))
            self.assertTrue(any(c.get("role") == "assembler" for c in calls))
            self.assertTrue(any(c.get("role") == "checker" for c in calls))
            self.assertTrue(any(e.get("event") == "merge.verify" and e.get("ok")
                                for e in self.events(ctx)))
            UR.step(ctx.unit, ctx)
            topic = ctx.store.load(ctx.unit)
            self.assertEqual((topic.phase, topic.terminal_outcome), ("closed", "succeeded"))
            self.assertEqual(UA.problems(ctx)[1], [])

    def test_skipped_gate_cannot_be_replaced_by_successful_leaf_states(self):
        for phase, missing in (("assembling", "assembly"),
                               ("merged_verify", "merged_verify"),
                               ("final_review", "final_review")):
            with self.subTest(phase=phase), self.case(phase) as (ctx, _, _):
                _, failures = UA.problems(ctx)
                self.assertTrue(any(f.get("id") == missing for f in failures), failures)
                # 恢复/损坏状态模拟：跳过真实 gate，不能凭叶子 succeeded 关闭。
                ctx.store.set_phase(ctx.unit, "tail_planning")
                self.assert_not_succeeded(ctx)

    def test_required_evidence_missing_is_not_vacuous_success(self):
        for kind in ("missing_envelope", "missing_member", "empty_join"):
            with self.subTest(kind=kind), self.case() as (ctx, _, _):
                self.mutate(ctx, kind)
                self.assertTrue(UA.snapshot(ctx)["failures"], kind)
                self.assert_not_succeeded(ctx, steps=12)

    def test_late_changes_invalidate_all_gate_pins_and_prevent_close(self):
        for kind in ("report", "assembly_report", "artifact", "envelope",
                     "commands", "delivery", "roster", "plan", "contract", "skeleton"):
            with self.subTest(kind=kind), self.case("tail_planning") as (ctx, _, _):
                before, failures = UA.problems(ctx)
                self.assertEqual(failures, [], "变更前必须真实通过全部 gate")
                old_records = self.records(ctx)
                self.mutate(ctx, kind)
                after, failures = UA.problems(ctx)
                self.assertNotEqual(before["pin"], after["pin"], kind)
                self.assertTrue(set(UA.GATES) <= {f.get("id") for f in failures}, failures)
                self.assertEqual(self.records(ctx), old_records, "读取不能重新背书旧验收")
                self.assert_not_succeeded(ctx)

    def test_deleting_report_after_final_gate_prevents_success(self):
        with self.case("tail_planning") as (ctx, _, _):
            self.assertEqual(UA.problems(ctx)[1], [])
            (ctx.store.dir(ctx.unit) / "report.md").unlink()
            self.assertTrue(UA.problems(ctx)[1])
            self.assert_not_succeeded(ctx)

    def test_final_review_rejection_exhaustion_is_not_success(self):
        with self.case("final_review") as (ctx, calls, gateway):
            reject = {"verdict": "reject", "confidence": 1.0,
                      "reasons": ["原始需求未满足"],
                      "defects": [{"where": "report.md", "what": "结论错误",
                                   "fix": "重新核对原始需求"}]}
            sessions = copy.deepcopy(SESSIONS)
            sessions["checker"]["out"] = json.dumps(reject, ensure_ascii=False)
            SESS.set_runner(SessionScript(sessions, calls))
            gateway.script["review"] = reject
            prior = len([c for c in calls if c.get("role") == "checker"])
            self.assert_not_succeeded(ctx, steps=UR._flow_rounds("final_rounds") + 4)
            topic = ctx.store.load(ctx.unit)
            self.assertIn(topic.phase, ("closed", "quarantined", "failed"))
            self.assertGreater(len([c for c in calls if c.get("role") == "checker"]), prior)
            self.assertTrue(any(e.get("event") == "unit.final.rejected" for e in self.events(ctx)))
            self.assertFalse(self.records(ctx).get("final_review", {}).get("passed", False))

    def test_original_machine_requirement_cannot_be_overruled_by_llm_pass(self):
        for failure in ("output", "exit_code"):
            with self.subTest(failure=failure), self.case() as (ctx, _, _):
                # 叶子的 test -s 都通过，但原始需求必须在合并工作区执行。
                marker = topic_workspace(ctx.unit) / "root-requirement-ran.txt"
                code = ("from pathlib import Path; "
                        "Path('root-requirement-ran.txt').write_text('ACTUAL'); "
                        "print('ACTUAL')")
                if failure == "exit_code":
                    code += "; raise SystemExit(7)"
                command = (subprocess.list2cmdline([sys.executable, "-c", code])
                           if os.name == "nt" else
                           f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}")
                delivery = {"requirements": [{
                    "id": "root-proof", "text": "原始需求要求指定输出及退出码",
                    "req_class": "machine", "priority": "p0", "cmd": command,
                    "expect_rc": 0,
                    "expect_pattern": "^REQUIRED$" if failure == "output" else "ACTUAL",
                }]}
                ctx.store.set_phase(ctx.unit, "assembling", delivery=delivery)
                self.assertFalse(marker.exists())
                self.assert_not_succeeded(ctx, steps=12)
                self.assertTrue(marker.is_file(), "必须实际执行原始验收，不能只检查计划覆盖")
                self.assertEqual(marker.read_text(encoding="utf-8").strip(), "ACTUAL")

    def test_budget_io_failure_stays_without_executing_real_handler(self):
        for phase in ("received", "skeleton_planning", "assembling", "tail_planning"):
            with self.subTest(phase=phase), self.case(phase) as (ctx, calls, _):
                before = ctx.store.load(ctx.unit)
                call_count = len(calls)
                # _sum_usage 仅读磁盘。budget.tick、step、所有 handler 均为本尊。
                with patch.object(BUD, "_sum_usage", side_effect=OSError("usage read failed")):
                    action, why = UR.step(ctx.unit, ctx)
                after = ctx.store.load(ctx.unit)
                self.assertEqual(action, FlowAction.STAY.value, why)
                self.assertEqual((after.phase, after.rev, after.terminal_outcome),
                                 (before.phase, before.rev, before.terminal_outcome))
                self.assertEqual(len(calls), call_count, "预算未知时不得调用模型/会话")
                self.assertTrue(any(e.get("event") == "budget.tick_error"
                                    for e in self.events(ctx)))

    def test_merged_command_failure_bounces_to_execution_not_second_round_skip(self):
        with self.case("merged_verify") as (ctx, calls, _):
            row = next(w for w in ctx.store.load_workstreams(ctx.unit) if w.part == "u1")
            # 该命令在第一次复验确定失败；第二轮如果过滤掉 revising 就会假绿。
            ctx.store.update_workstream(ctx.unit, row.id, verify_commands=["test 1 -eq 2"])
            self.assert_bounce_and_retry(ctx, calls, row)

    def test_substantive_artifact_failure_bounces_to_execution(self):
        with self.case("merged_verify") as (ctx, calls, _):
            row = next(w for w in ctx.store.load_workstreams(ctx.unit) if w.part == "u1")
            # 保持非空，叶子 test -s 仍绿；大段内容差异不可走 whitespace 微修。
            (topic_workspace(ctx.unit) / "report.md").write_text(
                "# 完全错误的交付\n\n" + "原始结论已经被破坏。\n" * 80, encoding="utf-8")
            self.assert_bounce_and_retry(ctx, calls, row)

    def assert_bounce_and_retry(self, ctx, calls, row):
        UR.step(ctx.unit, ctx)
        topic = ctx.store.load(ctx.unit)
        fresh = next(w for w in ctx.store.load_workstreams(ctx.unit) if w.id == row.id)
        self.assertEqual(fresh.state, WorkstreamState.REVISING.value)
        self.assertEqual(topic.phase, "execution_dispatching")
        self.assertTrue(any(e.get("event") == "rework.bounced" for e in self.events(ctx)))
        self.assertTrue(UA.problems(ctx)[1])
        old_execs = len([c for c in calls if c.get("role") == "executor"])
        UR.step(ctx.unit, ctx)
        self.assertGreater(len([c for c in calls if c.get("role") == "executor"]), old_execs,
                           "下一轮必须实际返工，不得 skip revising 后复验假通过")
        self.assertNotEqual(ctx.store.load(ctx.unit).terminal_outcome, "succeeded")
        self.assertNotIn(ctx.store.load(ctx.unit).phase, ("final_review", "tail_planning", "closed"))

    def test_record_rejects_evidence_changed_during_gate(self):
        with self.case("tail_planning") as (ctx, _, _):
            before = UA.snapshot(ctx)
            self.mutate(ctx, "report")
            UA.record(ctx, "final_review", True, before=before)
            record = self.records(ctx)["final_review"]
            self.assertIs(record["passed"], False)
            self.assertTrue(record["failures"])
            self.assertTrue(UA.problems(ctx)[1])
            self.assert_not_succeeded(ctx)

    def test_failed_record_is_durable_and_preserves_other_gate_records(self):
        with self.case("tail_planning") as (ctx, _, _):
            original = self.records(ctx)
            failures = [{"id": "final_review", "note": "检查者发现真实缺陷"}]
            UA.record(ctx, "final_review", False, failures=failures)
            disk = self.records(ctx)
            self.assertIs(disk["final_review"]["passed"], False)
            self.assertEqual(disk["final_review"]["failures"], failures)
            for gate in ("assembly", "merged_verify"):
                self.assertEqual(disk[gate], original[gate])
            # 新 context 从真实持久层读取，不得依赖进程内缓存。
            self.assertTrue(UA.problems(ctx_of(ctx.unit, ctx.llm))[1])
            self.assert_not_succeeded(ctx)

    def test_record_atomic_replace_failure_preserves_previous_json(self):
        with self.case("tail_planning") as (ctx, _, _):
            target = ctx.store.dir(ctx.unit) / "unit-acceptance.json"
            old_bytes = target.read_bytes()
            old_events = self.events(ctx)
            real_replace = STATE.os.replace
            attempted = []

            def fail_acceptance_replace(src, dst):
                if Path(dst).resolve() == target.resolve():
                    attempted.append(Path(src))
                    self.assertEqual(target.read_bytes(), old_bytes)
                    candidate = json.loads(Path(src).read_text(encoding="utf-8"))
                    self.assertIs(candidate["final_review"]["passed"], False)
                    raise OSError("simulated disk rename failure")
                return real_replace(src, dst)

            # 仅在最终 rename 处制造 I/O 错误，JsonState 与 record 本尊仍执行。
            with patch.object(STATE.os, "replace", side_effect=fail_acceptance_replace):
                with self.assertRaises(OSError):
                    UA.record(ctx, "final_review", False,
                              failures=[{"id": "final_review", "note": "拒收"}])
            self.assertTrue(attempted, "必须走原子 replace，不能直接覆盖账本")
            self.assertEqual(target.read_bytes(), old_bytes)
            self.assertEqual(json.loads(target.read_bytes()), self.records(ctx))
            self.assertEqual(self.events(ctx), old_events,
                             "落盘失败不得发布本次验收已落账事件")

    def test_real_usage_read_failure_blocks_handler(self):
        with self.case("received") as (ctx, calls, _):
            usage = ctx.bb.root / "usage" / "controller.jsonl"
            usage.parent.mkdir(parents=True, exist_ok=True)
            usage.write_text('{"calls":1}\n', encoding="utf-8")
            read_text = Path.read_text

            def unreadable(path, *args, **kwargs):
                if path == usage:
                    raise OSError("usage storage unavailable")
                return read_text(path, *args, **kwargs)

            before = len(calls)
            with patch.object(Path, "read_text", unreadable):
                action, _ = UR.step(ctx.unit, ctx)
            self.assertEqual(action, FlowAction.STAY.value)
            self.assertEqual(ctx.store.load(ctx.unit).phase, "received")
            self.assertEqual(len(calls), before)

    def test_delivery_write_failure_cannot_revive_previous_generation(self):
        with self.case() as (ctx, _, _):
            row = ctx.store.load_workstreams(ctx.unit)[0]
            target = ctx.bb.root / "deliveries" / f"{row.unit_id}.json"
            previous = target.read_bytes()
            ctx.store.update_workstream(ctx.unit, row.id, rework_round=1)
            row = next(w for w in ctx.store.load_workstreams(ctx.unit) if w.id == row.id)
            replace = STATE.os.replace

            def fail_delivery(src, dst):
                if Path(dst) == target:
                    raise OSError("delivery rename failed")
                return replace(src, dst)

            with patch.object(STATE.os, "replace", side_effect=fail_delivery):
                UR._deliver_leaf(ctx, row, {})
            self.assertEqual(target.read_bytes(), previous)
            self.assertTrue(any("generation_stale" in f["note"]
                                for f in UA.snapshot(ctx)["failures"]))
            self.assert_not_succeeded(ctx)

    @unittest.skipIf(os.name == "nt",
                     "Windows 没有执行位：chmod 0o777 不改变 st_mode 权限位，"
                     "「执行位变化使验收失效」这条语义在 POSIX 才有")
    def test_executable_mode_change_invalidates_successful_verdict(self):
        with self.case("tail_planning") as (ctx, _, _):
            file = topic_workspace(ctx.unit) / "report.md"
            before = UA.snapshot(ctx)["pin"]
            file.chmod((file.stat().st_mode & 0o777) ^ 0o111)
            self.assertNotEqual(UA.snapshot(ctx)["pin"], before)
            self.assert_not_succeeded(ctx)

    def test_final_receipt_recovers_failed_phase_write_at_round_limit(self):
        with self.case("final_review") as (ctx, calls, _):
            ctx.store.set_phase(ctx.unit, "final_review",
                                rounds={"final_review": UR._flow_rounds("final_rounds") - 1})
            target = ctx.store.dir(ctx.unit) / "meta.json"
            replace = STATE.os.replace

            def fail_transition(src, dst):
                if Path(dst) == target:
                    data = json.loads(Path(src).read_text(encoding="utf-8"))
                    if data.get("phase") == "tail_planning":
                        raise OSError("phase rename failed after receipt")
                return replace(src, dst)

            with patch.object(STATE.os, "replace", side_effect=fail_transition):
                with self.assertRaises(OSError):
                    UR.step(ctx.unit, ctx)
            self.assertTrue(self.records(ctx)["final_review"]["passed"])
            count = len(calls)
            UR.step(ctx.unit, ctx)
            self.assertEqual(ctx.store.load(ctx.unit).phase, "tail_planning")
            self.assertEqual(len(calls), count)
            UR.step(ctx.unit, ctx)
            self.assertEqual(ctx.store.load(ctx.unit).terminal_outcome, "succeeded")

    def test_many_file_defects_consume_one_rework_round_and_replay_idempotently(self):
        from agent_stack.flow import microfix as MF
        with self.case() as (ctx, _, _):
            row = ctx.store.load_workstreams(ctx.unit)[0]
            defects = [{"unit_id": row.unit_id, "path": f"missing-{n}.md",
                        "why": "corrupt artifact"} for n in range(9)]
            first = MF.handle_failures(ctx, topic_workspace(ctx.unit), env_failures=defects)
            second = MF.handle_failures(ctx, topic_workspace(ctx.unit), env_failures=defects)
            self.assertEqual(len(first["bounced"]), 1)
            self.assertEqual(len(second["bounced"]), 1)
            fresh = next(w for w in ctx.store.load_workstreams(ctx.unit) if w.id == row.id)
            self.assertEqual(fresh.rework_round, 1)
            self.assertEqual(fresh.state, "revising")
            rec = ctx.bb.read_dispatch(row.unit_id, "exec-rework-1")
            self.assertEqual(len(rec["materials"][0]["defects"]), 9)

    def test_corrupt_or_missing_acceptance_ledger_never_closes_successfully(self):
        for content in (None, "{truncated-json"):
            with self.subTest(content=content), self.case("tail_planning") as (ctx, _, _):
                path = ctx.store.dir(ctx.unit) / "unit-acceptance.json"
                if content is None:
                    path.unlink()
                else:
                    path.write_text(content, encoding="utf-8")
                self.assertTrue(UA.problems(ctx)[1])
                self.assert_not_succeeded(ctx)


if __name__ == "__main__":
    unittest.main(verbosity=2)
