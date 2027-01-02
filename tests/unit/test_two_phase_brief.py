#!/usr/bin/env python3
"""两阶段根级勘探锁定契约：临时任务书 → 勘探固化 → 延后承诺闸。"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts.brief import (  # noqa: E402
    CONTRACT_STATES,
    _independent_heavy_words,
    brief_prompt_text,
    brief_summary,
    brief_to_markdown,
    build_brief,
    commit_recon_brief,
    needs_root_recon,
    validate_brief,
)
from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.flow import delivery_standard as DS  # noqa: E402
from agent_stack.flow import features as FE  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402
from agent_stack.flow import task_brief as TB  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

HEAVY_VAGUE = (
    "重构并升级现有平台架构，做端到端系统迁移与集成，"
    "提升整体工程质量与可维护性"
)
EXPLICIT_DELIV_BLOCK = (
    "\n\n【交付物】\n"
    "1. 迁移方案：docs/migration.md\n"
    "2. 回归验证报告：evidence.json\n"
)
METRIC_BLOCK = "\n\n【成功指标】\n- 全量单测通过率 100%，零回归\n"

FINDINGS = {
    "deliverables": [
        {"id": "r1", "name": "架构现状清单",
         "description": "列出全部模块与依赖边界",
         "acceptance": "清单覆盖全部现有模块且可定位"},
        {"id": "r2", "name": "分阶段迁移计划",
         "description": "按阶段给出迁移顺序与回滚路径",
         "acceptance": "每阶段都有可执行的验证命令"},
    ],
    "constraints": ["必须保持现有公开接口不变"],
    "success_metrics": ["全量单测通过率 100%", "关键链路端到端验收通过"],
}


def _env(home: Path) -> dict:
    return {
        "AGENT_STACK_HOME": str(home),
        "AGENT_STACK_TOPICS": str(home / "topics"),
        "AGENT_STACK_LIFE_DIR": str(home / "life"),
        "AGENT_STACK_WORKTREES": str(home / "worktrees"),
        "AGENT_STACK_DELIVERABLES": str(home / "deliverables"),
        "AGENT_STACK_DELIVERY_OUTBOX": str(home / "outbox"),
        "AGENT_STACK_TEST": "1",
    }


def _events(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(
        encoding="utf-8").splitlines() if x.strip()]


def _canonical_sha(brief: dict) -> str:
    payload = json.dumps(brief, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _topic(store: TopicStore, name: str, *, goal: str = HEAVY_VAGUE,
           delivery=None) -> QuadStore:
    store.create(name, goal, tag_for("human"))
    store.ensure_workspace(name)
    store.set_phase(name, "received", engine_version="quad_step_v1",
                    unit_id="root", root_topic_id="root")
    if delivery is not None:
        t = store.load(name)
        store.set_phase(name, t.phase, delivery=delivery)
    qs = QuadStore(store, name)
    qs.init_root("root", goal, {"root_goal": goal})
    qs.transition("root", QuadPhase.MICRO_PLANNING.value)
    return qs


class NeedsRootReconTests(unittest.TestCase):
    def test_heavy_vague_goal_needs_recon(self) -> None:
        brief = build_brief(HEAVY_VAGUE, now="2026-12-31 00:00:00")
        self.assertEqual(brief["depth_tier"], "heavy")
        self.assertEqual(brief["contract_state"], "provisional")
        self.assertTrue(needs_root_recon(HEAVY_VAGUE, depth_tier="heavy"))
        self.assertEqual(validate_brief(brief), [])

    def test_lite_and_medium_never_need_recon(self) -> None:
        for tier in ("lite", "medium", ""):
            self.assertFalse(needs_root_recon(HEAVY_VAGUE, depth_tier=tier))
            brief = build_brief("修复登录接口的 bug，必须保持兼容",
                                now="2026-12-31 00:00:00")
            self.assertEqual(brief["contract_state"], "committed")

    def test_explicit_deliverables_requirements_and_metrics_block_recon(self) -> None:
        self.assertFalse(needs_root_recon(
            HEAVY_VAGUE + EXPLICIT_DELIV_BLOCK, depth_tier="heavy"))
        self.assertFalse(needs_root_recon(
            HEAVY_VAGUE, delivery={"requirements": [{"id": "r1",
                                                      "text": "迁移报告"}]},
            depth_tier="heavy"))
        self.assertFalse(needs_root_recon(
            HEAVY_VAGUE + METRIC_BLOCK, depth_tier="heavy"))
        self.assertFalse(needs_root_recon(
            HEAVY_VAGUE, depth_tier="heavy",
            explicit_deliverables=[{"id": "d1", "name": "方案"}],
            success_metrics=["通过率 100%"]))
        self.assertTrue(needs_root_recon(
            HEAVY_VAGUE, depth_tier="heavy",
            explicit_deliverables=[], success_metrics=[]))

    def test_open_ended_marks_missing_metrics_as_recon(self) -> None:
        self.assertTrue(needs_root_recon(
            HEAVY_VAGUE, delivery={"open_ended": True},
            depth_tier="heavy"))
        self.assertFalse(needs_root_recon(
            HEAVY_VAGUE + EXPLICIT_DELIV_BLOCK,
            delivery={"open_ended": True}, depth_tier="heavy"))

    def test_short_goal_with_nested_heavy_word_is_committed(self) -> None:
        goal = "做一个命令行记账工具，必须跨平台"
        self.assertFalse(needs_root_recon(goal, depth_tier="heavy"))
        brief = build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(brief["depth_tier"], "heavy")
        self.assertEqual(brief["contract_state"], "committed")

    def test_single_nested_heavy_group_does_not_trigger_recon(self) -> None:
        self.assertFalse(needs_root_recon(
            "需要跨平台支持", depth_tier="heavy"))

    def test_two_independent_heavy_words_short_goal_triggers_recon(self) -> None:
        goal = "重构现有系统"
        self.assertTrue(needs_root_recon(goal, depth_tier="heavy"))
        brief = build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(brief["contract_state"], "provisional")

    def test_long_goal_without_heavy_words_still_needs_recon_when_heavy(self) -> None:
        goal = "做一个工具，" + "功能细节需要逐项确认并补齐边界条件。" * 6
        self.assertGreaterEqual(len("".join(goal.split())), 80)
        self.assertTrue(needs_root_recon(goal, depth_tier="heavy"))

    def test_single_heavy_word_short_goals_stay_committed(self) -> None:
        for goal in ("需要迁移历史数据", "update the platform banner"):
            self.assertEqual(len(_independent_heavy_words(goal)), 1)
            self.assertFalse(needs_root_recon(goal, depth_tier="heavy"))
            brief = build_brief(goal, now="2026-12-31 00:00:00")
            self.assertEqual(brief["depth_tier"], "heavy")
            self.assertEqual(brief["contract_state"], "committed")

    def test_substring_overlap_heavy_words_counted_once(self) -> None:
        self.assertEqual(_independent_heavy_words("必须跨平台"), ["跨平台"])
        self.assertEqual(
            set(_independent_heavy_words("platform 与 跨平台")),
            {"platform", "跨平台"})
        self.assertFalse(needs_root_recon("必须跨平台", depth_tier="heavy"))

    def test_multi_heavy_composite_goal_is_provisional(self) -> None:
        goal = "重构平台架构，必须跨平台"
        self.assertGreaterEqual(len(_independent_heavy_words(goal)), 2)
        self.assertTrue(needs_root_recon(goal, depth_tier="heavy"))
        brief = build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(brief["depth_tier"], "heavy")
        self.assertEqual(brief["contract_state"], "provisional")

    def test_long_single_heavy_word_goal_is_provisional(self) -> None:
        goal = "迁移历史数据，" + "逐步核对并确认每条记录的边界条件与异常处理。" * 4
        compact = "".join(goal.split())
        self.assertGreaterEqual(len(compact), 80)
        self.assertLess(len(compact), 200)
        self.assertEqual(len(_independent_heavy_words(goal)), 1)
        self.assertTrue(needs_root_recon(goal, depth_tier="heavy"))
        brief = build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(brief["depth_tier"], "heavy")
        self.assertEqual(brief["contract_state"], "provisional")

    def test_open_ended_short_goal_triggers_recon(self) -> None:
        goal = "做一个命令行记账工具，必须跨平台"
        self.assertTrue(needs_root_recon(
            goal, delivery={"open_ended": True}, depth_tier="heavy"))
        brief = build_brief(goal, delivery={"open_ended": True},
                            now="2026-12-31 00:00:00")
        self.assertEqual(brief["contract_state"], "provisional")
        self.assertTrue(needs_root_recon(
            goal, delivery={"open_ended": True}, depth_tier="heavy",
            explicit_deliverables=[], success_metrics=["验收通过"]))
        self.assertFalse(needs_root_recon(
            goal, depth_tier="heavy",
            explicit_deliverables=[], success_metrics=["验收通过"]))


class BriefContractStateTests(unittest.TestCase):
    def test_default_committed_compatibility(self) -> None:
        cases = [
            ("修一个错别字，单文件小改", None),
            (HEAVY_VAGUE + EXPLICIT_DELIV_BLOCK, None),
            (HEAVY_VAGUE, {"requirements": [{"id": "r1",
                                             "text": "迁移方案"}]}),
            (HEAVY_VAGUE + METRIC_BLOCK, None),
        ]
        for goal, delivery in cases:
            brief = build_brief(goal, delivery=delivery,
                                now="2026-12-31 00:00:00")
            self.assertEqual(validate_brief(brief), [])
            self.assertEqual(brief["contract_state"], "committed")
            self.assertEqual(brief_summary(brief)["contract_state"],
                             "committed")
            self.assertIn("committed", brief_to_markdown(brief))
            self.assertIn("committed", brief_prompt_text(brief))
            self.assertNotIn("临时合同", brief_prompt_text(brief))

    def test_provisional_state_exposed_in_summary_md_and_prompt(self) -> None:
        brief = build_brief(HEAVY_VAGUE, now="2026-12-31 00:00:00")
        self.assertEqual(CONTRACT_STATES, ("provisional", "committed"))
        self.assertEqual(brief_summary(brief)["contract_state"],
                         "provisional")
        md = brief_to_markdown(brief)
        self.assertIn("provisional", md)
        self.assertIn("临时任务书", md)
        prompt = brief_prompt_text(brief)
        self.assertIn("合同状态：provisional", prompt)
        self.assertIn("临时合同", prompt)
        self.assertNotIn("目标：", prompt)
        self.assertLessEqual(len(prompt), 2200)

    def test_invalid_contract_state_fail_closed(self) -> None:
        brief = build_brief("修一个错别字", now="2026-12-31 00:00:00")
        brief["contract_state"] = "draft"
        self.assertIn("contract_state.invalid", validate_brief(brief))


class CommitReconBriefTests(unittest.TestCase):
    def test_preserves_objective_constraints_and_validates(self) -> None:
        goal = "重构平台架构，必须跨平台，不要引入付费服务"
        provisional = build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(provisional["contract_state"], "provisional")
        original_constraints = list(provisional["constraints"])
        committed = commit_recon_brief(provisional, FINDINGS,
                                       now="2026-12-31 01:00:00")
        self.assertEqual(validate_brief(committed), [])
        self.assertEqual(committed["contract_state"], "committed")
        self.assertEqual(committed["objective"], goal)
        for constraint in original_constraints:
            self.assertIn(constraint, committed["constraints"])
        self.assertIn("必须保持现有公开接口不变", committed["constraints"])
        ids = {d["id"] for d in committed["deliverables"]}
        self.assertTrue({"r1", "r2"} <= ids)
        self.assertIn("全量单测通过率 100%", committed["success_metrics"])
        self.assertEqual(committed["created_at"], "2026-12-31 01:00:00")
        self.assertEqual(brief_summary(committed)["contract_state"],
                         "committed")

    def test_aliases_and_strong_validation(self) -> None:
        provisional = build_brief(HEAVY_VAGUE, now="2026-12-31 00:00:00")
        committed = commit_recon_brief(provisional, {
            "requirements": ["交付迁移清单"],
            "acceptance_criteria": ["回归全绿"],
            "constraints": ["零第三方依赖"],
        })
        self.assertEqual(validate_brief(committed), [])
        self.assertIn("交付迁移清单",
                      [d["name"] for d in committed["deliverables"]])
        self.assertIn("回归全绿", committed["success_metrics"])
        self.assertIn("零第三方依赖", committed["constraints"])
        with self.assertRaises(ValueError):
            commit_recon_brief({}, FINDINGS)
        broken = dict(provisional, deliverables=[])
        with self.assertRaises(ValueError):
            commit_recon_brief(broken, {})
        broken_schema = dict(provisional, schema="bad")
        with self.assertRaises(ValueError):
            commit_recon_brief(broken_schema, FINDINGS)


class FreezeProvisionalBriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="two-phase-brief-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()

    def test_freeze_provisional_idempotent_and_audited(self) -> None:
        _topic(self.store, "freeze-1")
        created = TB.ensure_brief(self.store, "freeze-1")
        self.assertEqual(created["contract_state"], "provisional")
        frozen = TB.freeze_provisional_brief(
            self.store, "freeze-1", FINDINGS,
            log=lambda msg: None)
        self.assertEqual(validate_brief(frozen), [])
        self.assertEqual(frozen["contract_state"], "committed")
        self.assertEqual(frozen["objective"], created["objective"])
        for constraint in created["constraints"]:
            self.assertIn(constraint, frozen["constraints"])
        on_disk = TB.load_brief(self.store, "freeze-1")
        self.assertEqual(on_disk, frozen)
        md = (self.store.dir("freeze-1") / TB.BRIEF_MD).read_text(
            encoding="utf-8")
        self.assertIn("committed", md)
        self.assertIn("架构现状清单", md)
        events = _events(self.store.dir("freeze-1") / "events.jsonl")
        committed = [e for e in events
                     if e.get("event") == "topic.brief.committed"]
        self.assertEqual(len(committed), 1)
        self.assertEqual(committed[0]["deliverables"],
                         len(frozen["deliverables"]))
        self.assertEqual(committed[0]["success_metrics"],
                         len(frozen["success_metrics"]))
        self.assertEqual(committed[0]["sha256"], _canonical_sha(frozen))
        again = TB.freeze_provisional_brief(self.store, "freeze-1",
                                            {"deliverables": ["偷换"]})
        self.assertEqual(again, frozen)
        self.assertEqual(len([e for e in _events(
            self.store.dir("freeze-1") / "events.jsonl")
            if e.get("event") == "topic.brief.committed"]), 1)

    def test_freeze_without_findings_commits_in_place(self) -> None:
        _topic(self.store, "freeze-2")
        TB.ensure_brief(self.store, "freeze-2")
        frozen = TB.freeze_provisional_brief(self.store, "freeze-2")
        self.assertEqual(frozen["contract_state"], "committed")
        self.assertEqual(frozen["objective"], HEAVY_VAGUE)
        self.assertTrue(frozen["constraints"])
        self.assertEqual(len([e for e in _events(
            self.store.dir("freeze-2") / "events.jsonl")
            if e.get("event") == "topic.brief.committed"]), 1)

    def test_already_committed_brief_never_rewritten(self) -> None:
        name = "freeze-3"
        _topic(self.store, name, goal=HEAVY_VAGUE + EXPLICIT_DELIV_BLOCK)
        created = TB.ensure_brief(self.store, name)
        self.assertEqual(created["contract_state"], "committed")
        again = TB.freeze_provisional_brief(self.store, name, FINDINGS)
        self.assertEqual(again, created)
        self.assertFalse(any(
            e.get("event") == "topic.brief.committed"
            for e in _events(self.store.dir(name) / "events.jsonl")))


class RootProvisionalGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="two-phase-gate-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()

    def _ctx(self, name, llm=None):
        def _boom(*a, **k):
            raise AssertionError("临时合同期间不应烧生成式 holdout 模型")
        return QR.QuadContext(
            topics=self.store, topic=name, root_id="root",
            llm=llm or _boom,
            session=lambda *a, **k: (0, ""),
            checker=lambda *a, **k: {"verdict": "pass", "reasons": []},
            max_check_rounds=3)

    def _unit_events(self, name: str) -> list[dict]:
        return _events(self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl")

    def test_root_holdout_deferred_while_provisional(self) -> None:
        name = "gate-defer"
        qs = _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        out = QR._maybe_generate_holdout(self._ctx(name), qs.load("root"))
        self.assertEqual(out, {})
        deferred = [e for e in self._unit_events(name)
                    if e.get("event") == "unit.holdout.deferred"]
        self.assertEqual(len(deferred), 1)
        self.assertEqual(deferred[0]["reason"], "provisional_contract")
        self.assertFalse((self.store.dir(name) / TB.HOLDOUT_JSON).is_file())
        QR._maybe_generate_holdout(self._ctx(name), qs.load("root"))
        self.assertEqual(len([e for e in self._unit_events(name)
                              if e.get("event") == "unit.holdout.deferred"]), 1)

    def test_intake_holdout_commands_preserved(self) -> None:
        name = "gate-intake"
        cmd = 'python3 -c "from pathlib import Path; assert Path(\'done.txt\').is_file()"'
        qs = _topic(self.store, name, delivery={"holdout_commands": [cmd]})
        TB.ensure_brief(self.store, name)
        out = QR._maybe_generate_holdout(self._ctx(name), qs.load("root"))
        self.assertEqual(out["commands"], [cmd])
        self.assertEqual(out["source"], "intake")
        self.assertFalse(any(e.get("event") == "unit.holdout.deferred"
                             for e in self._unit_events(name)))

    def test_provisional_root_direct_upgraded_to_standard(self) -> None:
        name = "gate-mode"
        qs = _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        node = self.store.dir(name) / "nodes" / "root"
        plan = {"schema": "micro_plan_v2", "execution_mode": "direct",
                "tasks": [{
                    "id": "t1", "kind": "executor", "purpose": "build",
                    "goal": "完成根级交付", "deliverable": "done.txt",
                    "write_set": ["done.txt"],
                    "verify_commands": [
                        'python3 -c "from pathlib import Path; assert Path(\'done.txt\').is_file()"'],
                    "rubric": []}]}
        (node / "phase1_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ctx = self._ctx(name)
        ctx.hooks._check = lambda *a, **k: ({"verdict": "pass"}, True, False)
        action, why = QR._micro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance")
        self.assertEqual(ctx.store.load("root").execution_mode, "standard")
        events = self._unit_events(name)
        self.assertTrue(any(e.get("event") == "unit.mode.provisional_recon_required"
                            and e.get("from") == "direct"
                            and e.get("to") == "standard" for e in events))
        self.assertTrue(any(e.get("event") == "unit.holdout.deferred"
                            for e in events))

    def test_committed_root_direct_not_upgraded(self) -> None:
        name = "gate-committed"
        qs = _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        TB.freeze_provisional_brief(self.store, name, FINDINGS)
        cmd = 'python3 -c "from pathlib import Path; assert Path(\'done.txt\').is_file()"'
        TB.commit_generated_holdout(self.store, name, [cmd],
                                    quality={"status": "strong"})
        node = self.store.dir(name) / "nodes" / "root"
        plan = {"schema": "micro_plan_v2", "execution_mode": "direct",
                "tasks": [{
                    "id": "t1", "kind": "executor", "purpose": "build",
                    "goal": "完成根级交付", "deliverable": "done.txt",
                    "write_set": ["done.txt"],
                    "verify_commands": [cmd], "rubric": []}]}
        (node / "phase1_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ctx = self._ctx(name)
        ctx.hooks._check = lambda *a, **k: ({"verdict": "pass"}, True, False)
        action, why = QR._micro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance")
        self.assertEqual(ctx.store.load("root").execution_mode, "direct")
        self.assertFalse(any(
            e.get("event") == "unit.mode.provisional_recon_required"
            for e in self._unit_events(name)))


class CommittedDeliverablesSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="committed-deliv-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()

    def _path(self, name: str) -> Path:
        return FE.path_for_committed(self.store, name)

    def test_sync_after_freeze_writes_and_is_idempotent(self) -> None:
        name = "cd-1"
        _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        frozen = TB.freeze_provisional_brief(
            self.store, name, FINDINGS, log=lambda msg: None)
        self.assertEqual(frozen["contract_state"], "committed")
        first = FE.sync_committed_deliverables(self.store, name, frozen)
        self.assertEqual(first, {"ok": True, "updated": True,
                                 "deliverable_count": 2})
        path = self._path(name)
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "committed_deliverables_v1")
        self.assertEqual(data["topic"], name)
        self.assertEqual(data["frozen_at"], frozen["created_at"])
        recon = [d for d in frozen["deliverables"] if d["source"] == "recon"]
        self.assertEqual(len(data["deliverables"]), len(recon))
        for row, src in zip(data["deliverables"], recon):
            self.assertEqual(row["id"], src["id"])
            self.assertEqual(row["name"], src["name"])
            self.assertEqual(row["acceptance"], src["acceptance"])
            self.assertEqual(row["source"], "recon")
        self.assertEqual(data["success_metrics"], frozen["success_metrics"])
        before = path.read_bytes()
        out = FE.sync_committed_deliverables(self.store, name, frozen)
        self.assertEqual(out, {"ok": True, "updated": False})
        self.assertEqual(path.read_bytes(), before)
        mtime = path.stat().st_mtime_ns
        FE.sync_committed_deliverables(self.store, name)
        self.assertEqual(path.stat().st_mtime_ns, mtime)

    def test_provisional_brief_never_writes(self) -> None:
        name = "cd-2"
        _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        out = FE.sync_committed_deliverables(self.store, name)
        self.assertEqual(out["ok"], False)
        self.assertEqual(out["why"], "brief_not_committed")
        self.assertFalse(self._path(name).is_file())
        self.assertFalse(FE.sync_committed_deliverables(
            self.store, name, {})["ok"])
        self.assertFalse(FE.sync_committed_deliverables(
            self.store, name, {"contract_state": "provisional"})["ok"])
        self.assertFalse(self._path(name).is_file())

    def test_changed_findings_resync_updates_file(self) -> None:
        name = "cd-3"
        _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        TB.freeze_provisional_brief(self.store, name, FINDINGS)
        FE.sync_committed_deliverables(self.store, name)
        path = self._path(name)
        before = path.read_bytes()
        brief = TB.load_brief(self.store, name)
        self.assertEqual(brief["contract_state"], "committed")
        brief["deliverables"] = list(brief["deliverables"]) + [{
            "id": "r3", "name": "回滚演练记录",
            "acceptance": "演练步骤可复现且结果留档",
            "source": "recon"}]
        TB.brief_path(self.store, name).write_text(
            json.dumps(brief, ensure_ascii=False, indent=2),
            encoding="utf-8")
        out = FE.sync_committed_deliverables(self.store, name)
        self.assertEqual(out["ok"], True)
        self.assertEqual(out["updated"], True)
        self.assertEqual(out["deliverable_count"], 3)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([d["id"] for d in data["deliverables"]],
                         ["r1", "r2", "r3"])
        self.assertNotEqual(path.read_bytes(), before)
        again = FE.sync_committed_deliverables(self.store, name)
        self.assertEqual(again, {"ok": True, "updated": False})

    def test_sync_write_failure_reports_without_raising(self) -> None:
        name = "cd-4"
        _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        frozen = TB.freeze_provisional_brief(self.store, name, FINDINGS)
        target = FE.path_for_committed(self.store, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.parent.chmod(0o500)
        self.addCleanup(target.parent.chmod, 0o755)
        try:
            out = FE.sync_committed_deliverables(self.store, name, frozen)
        finally:
            pass
        self.assertEqual(out["ok"], False)
        self.assertTrue(str(out.get("why") or ""))


class CommittedDeliverablesHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="cd-hook-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, _env(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()

    def _ctx(self, name):
        def _boom(*a, **k):
            raise AssertionError("本用例不应调用模型")
        return QR.QuadContext(
            topics=self.store, topic=name, root_id="root", llm=_boom,
            session=lambda *a, **k: (0, ""),
            checker=lambda *a, **k: {"verdict": "pass", "reasons": []},
            max_check_rounds=3)

    def _unit_events(self, name: str) -> list[dict]:
        return _events(self.store.dir(name) / "nodes" / "root"
                       / "events.jsonl")

    def _decision(self, name: str) -> None:
        path = (self.store.dir(name) / "nodes" / "root"
                / "phase4_subdivision.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"schema": "decomposition_v2", "subdivide": False,
             "reason": "leaf"}, ensure_ascii=False), encoding="utf-8")

    def _seed_recon_aggregation(self, name: str) -> None:
        agg = self.store.dir(name) / "nodes" / "root" / "phase3_aggregated"
        agg.mkdir(parents=True, exist_ok=True)
        (agg / "report.md").write_text(
            "## 结论\n已确认交付边界\n"
            "## 交付物\n- 架构现状清单\n- 分阶段迁移计划\n"
            "## 验证\n- 全量单测通过率 100%\n"
            "## 约束\n- 必须保持现有公开接口不变\n"
            "## 限制\n无\n", encoding="utf-8")
        _write_json_like(agg / "handoff.json", {
            "decisions": ["确认交付边界：架构现状清单"],
            "deliverables": [{"path": "docs/migration.md"}],
            "complete": True})

    def test_hook_writes_committed_deliverables_in_macro_planning(self) -> None:
        name = "cd-hook-1"
        qs = _topic(self.store, name)
        provisional = TB.ensure_brief(self.store, name)
        self.assertEqual(provisional["contract_state"], "provisional")
        self.assertFalse(FE.path_for_committed(self.store, name).is_file())
        self._seed_recon_aggregation(name)
        self._decision(name)
        ctx = self._ctx(name)
        ctx.hooks._check = lambda *a, **k: ({"verdict": "pass"}, True, False)
        with patch.object(QR, "_maybe_generate_holdout",
                          side_effect=lambda c, u: {}):
            action, _ = QR._macro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance")
        committed = TB.load_brief(self.store, name)
        self.assertEqual(committed["contract_state"], "committed")
        path = FE.path_for_committed(self.store, name)
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "committed_deliverables_v1")
        self.assertTrue(data["deliverables"])
        self.assertFalse(any(
            e.get("event") == "topic.deliverables.sync_error"
            for e in self._unit_events(name)))

    def test_hook_sync_error_does_not_block_freeze(self) -> None:
        name = "cd-hook-2"
        qs = _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        self._seed_recon_aggregation(name)
        self._decision(name)
        ctx = self._ctx(name)
        ctx.hooks._check = lambda *a, **k: ({"verdict": "pass"}, True, False)
        with patch.object(QR, "_maybe_generate_holdout",
                          side_effect=lambda c, u: {}), \
                patch("agent_stack.flow.features.sync_committed_deliverables",
                      side_effect=RuntimeError("boom")):
            action, _ = QR._macro_planning(ctx, qs.load("root"))
        self.assertEqual(action, "advance")
        committed = TB.load_brief(self.store, name)
        self.assertEqual(committed["contract_state"], "committed")
        errors = [e for e in self._unit_events(name)
                  if e.get("event") == "topic.deliverables.sync_error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("RuntimeError", errors[0]["why"])
        self.assertFalse(FE.path_for_committed(self.store, name).is_file())
        out = FE.sync_committed_deliverables(self.store, name)
        self.assertEqual(out["updated"], True)

    def test_final_review_alignment_with_recon_deliverables(self) -> None:
        name = "cd-align"
        _topic(self.store, name)
        TB.ensure_brief(self.store, name)
        frozen = TB.freeze_provisional_brief(
            self.store, name, FINDINGS, log=lambda msg: None)
        reloaded = TB.load_brief(self.store, name)
        self.assertEqual(reloaded, frozen)
        FE.sync_committed_deliverables(self.store, name, reloaded)
        names = [d["name"] for d in reloaded["deliverables"]]
        self.assertIn("架构现状清单", names)
        self.assertIn("分阶段迁移计划", names)
        prompt = brief_prompt_text(reloaded)
        self.assertIn("架构现状清单", prompt)
        self.assertIn("分阶段迁移计划", prompt)
        self.assertIn("清单覆盖全部现有模块且可定位", prompt)
        summary = brief_summary(reloaded)
        self.assertEqual(summary["deliverable_count"],
                         len(reloaded["deliverables"]))
        self.assertEqual([d["name"] for d in summary["deliverables"]], names)
        check = DS._brief_check(self.store, name)
        self.assertTrue(check["ok"])
        self.assertEqual(check["id"], "brief")
        self.assertIn(f"交付物={len(reloaded['deliverables'])}",
                      check["detail"])
        ledger = json.loads(
            FE.path_for_committed(self.store, name).read_text(
                encoding="utf-8"))
        self.assertEqual([d["name"] for d in ledger["deliverables"]], names)
        self.assertEqual(ledger["success_metrics"], frozen["success_metrics"])


def _write_json_like(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
