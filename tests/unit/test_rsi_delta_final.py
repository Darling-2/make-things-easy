#!/usr/bin/env python3
"""Batch 4 差集补齐：两阶段断网 Spike、Lite 路由与提权配额、Harness2 双轨、LeakageCritic、World Pool 重放。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import model_tier as MT  # noqa: E402
from agent_stack.agents import manager as MGR  # noqa: E402
from agent_stack.contracts import brief as BR  # noqa: E402
from agent_stack.flow import autonomy as AU  # noqa: E402
from agent_stack.flow import autonomy_roles as AR  # noqa: E402
from agent_stack.flow import calibration as CAL  # noqa: E402
from agent_stack.flow import evolution as EV  # noqa: E402
from agent_stack.flow import evolution_experiment as EX  # noqa: E402
from agent_stack.flow import lessons as LS  # noqa: E402
from agent_stack.flow import skill_curator as SC  # noqa: E402
from agent_stack.flow import spike_verify as SP  # noqa: E402
from agent_stack.flow import unit_tasks as UT  # noqa: E402
from agent_stack.gateways.model import policy as POL  # noqa: E402
from agent_stack.store import global_index as GI  # noqa: E402


def _executor(tid="t1", verify=None):
    return {"id": tid, "kind": "executor", "goal": "实现模块",
            "deliverable": "mod.py",
            "verify_commands": ["python3 -c \"assert True\""] if verify is None else verify}


def _spike_runner(fail_stage2=False):
    state = {"calls": []}

    def runner(argv, cwd, timeout):
        args = [str(x) for x in argv]
        state["calls"].append(args)
        if "download" in args:
            dest = args[args.index("--dest") + 1]
            wheels = Path(dest)
            wheels.mkdir(parents=True, exist_ok=True)
            (wheels / "demo_pkg-1.2.3-py3-none-any.whl").write_bytes(b"wheel")
            return {"rc": 0, "out": "downloaded", "err": ""}
        if fail_stage2:
            return {"rc": 1, "out": "", "err": "smoke exploded"}
        return {"rc": 0, "out": "ok", "err": ""}

    return runner, state


def _fake_wrap(record):
    def wrap(cmd, wd, writable_wd=True, read_only_paths=(), allow_network=True):
        record.append({"cmd": cmd, "allow_network": allow_network})
        return ["fake-sandbox", "-c", cmd], "Seatbelt 已隔离（测试替身）"
    return wrap


class SpikeVerifyTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="spike-final-")
        self.tmp = Path(self.td.name)
        self.cache = self.tmp / "cache"
        self.work = self.tmp / "work"
        self.out = self.tmp / "topic"
        self.skills = self.tmp / "skills"
        self.cand = {"package": "demo-pkg==1.2.3", "snippet": "import demo_pkg\nassert demo_pkg",
                     "source_url": "https://pypi.org/project/demo-pkg/"}

    def tearDown(self):
        self.td.cleanup()

    def test_two_stage_success_emits_artifacts_and_dom_capsule(self):
        runner, calls = _spike_runner()
        wraps = []
        res = SP.run_spike(self.cand, cache_dir=self.cache, work_dir=self.work,
                           out_dir=self.out, skills_dir=self.skills,
                           checker="checker-2", runner=runner,
                           wrap=_fake_wrap(wraps), now=10.0)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "verified")
        self.assertTrue(any("--only-binary=:all:" in c for c in calls["calls"][0]))
        self.assertFalse(wraps[0]["allow_network"])
        snippets = json.loads((self.out / SP.SNIPPETS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(snippets["package"], "demo-pkg==1.2.3")
        self.assertEqual(snippets["wheels"][0]["file"],
                         "demo_pkg-1.2.3-py3-none-any.whl")
        self.assertEqual(len(snippets["wheels"][0]["sha256"]), 64)
        self.assertTrue((self.out / SP.LOCKFILE_DRAFT).is_file())
        self.assertEqual(res["lockfile_draft"]["packages"][0]["name"], "demo_pkg")
        self.assertTrue(res["curator_draft"]["ok"], res["curator_draft"])
        caps = SC.dom_capsules(skills_dir=self.skills)
        self.assertEqual(len(caps), 1)
        self.assertTrue(caps[0]["name"].startswith("dom-spike-demo-pkg"))
        self.assertIn("track: DOM", caps[0]["content"])

    def test_stage2_failure_blocks_artifacts_and_dom_ingest(self):
        runner, _ = _spike_runner(fail_stage2=True)
        res = SP.run_spike(self.cand, cache_dir=self.cache, work_dir=self.work,
                           out_dir=self.out, skills_dir=self.skills,
                           runner=runner, wrap=_fake_wrap([]), now=10.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "smoke_failed")
        self.assertIsNone(res["lockfile_draft"])
        self.assertFalse((self.out / SP.SNIPPETS_FILE).exists())
        self.assertEqual(SC.dom_capsules(skills_dir=self.skills), [])

    def test_rejected_source_never_downloads(self):
        runner, calls = _spike_runner()
        bad = dict(self.cand, source_url="https://evil.example/pkg")
        res = SP.run_spike(bad, cache_dir=self.cache, work_dir=self.work,
                           out_dir=self.out, runner=runner,
                           wrap=_fake_wrap([]))
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "rejected_source")
        self.assertEqual(calls["calls"], [])

    def test_global_index_includes_verified_snippets_and_field_guide(self):
        runner, _ = _spike_runner()
        SP.run_spike(self.cand, cache_dir=self.cache, work_dir=self.work,
                     out_dir=self.out, runner=runner, wrap=_fake_wrap([]))
        (self.out / "FIELD_GUIDE.md").write_text(
            "现场指南：离线验证引入 demo-pkg 的边界记录", encoding="utf-8")
        topics = self.tmp / "topics"
        topic = topics / "t1"
        topic.mkdir(parents=True)
        (topic / "verified_snippets.json").write_text(
            (self.out / "verified_snippets.json").read_text(encoding="utf-8"),
            encoding="utf-8")
        (topic / "FIELD_GUIDE.md").write_text(
            "现场指南：离线验证引入 demo-pkg 的边界记录", encoding="utf-8")
        db = self.tmp / "index.sqlite3"
        rep = GI.index_topics(topics, db_path=db, now=5.0)
        self.assertEqual(rep["status"], "ok")
        found = GI.search("离线验证 demo-pkg", db_path=db, top_k=5)
        rels = {r["rel"] for r in found["results"]}
        self.assertIn("verified_snippets.json", rels)
        self.assertIn("FIELD_GUIDE.md", rels)

    def test_internal_reuse_block_uses_index_and_reuse_search(self):
        topics = self.tmp / "topics"
        topic = topics / "alpha"
        (topic / "phase3_aggregated").mkdir(parents=True)
        (topic / "phase3_aggregated" / "report.md").write_text(
            "并行写集冲突的现成处理记录", encoding="utf-8")
        db = self.tmp / "index.sqlite3"
        GI.index_topics(topics, db_path=db, now=1.0)
        block = SP.internal_reuse_block(
            "并行写集冲突", source_policy="internal_only", db_path=db,
            reuse_runner=lambda kws: {"sources": [{"label": "本项目", "hits": [
                {"file": "src/flow/workspace.py", "line": "def verify"}]}]})
        self.assertIn("alpha/phase3_aggregated/report.md", block)
        self.assertIn("reuse-search", block)
        self.assertIn("src/flow/workspace.py", block)
        external = SP.internal_reuse_block(
            "并行写集冲突", source_policy="external_allowed", db_path=db,
            reuse_runner=lambda kws: {"sources": [{"label": "x", "hits": []}]})
        self.assertNotIn("reuse-search", external)
        self.assertIn("alpha/", external)


class DepthTierAndEscalationTests(unittest.TestCase):
    def test_brief_depth_tier_deterministic(self):
        lite = BR.build_brief("改一个错别字", now="2027-01-01 00:00:00")
        self.assertEqual(lite["depth_tier"], "lite")
        self.assertEqual(BR.validate_brief(lite), [])
        heavy = BR.build_brief("重构整个平台架构并迁移部署流水线",
                               now="2027-01-01 00:00:00")
        self.assertEqual(heavy["depth_tier"], "heavy")
        medium = BR.build_brief("写一份项目调研报告并总结要点",
                                now="2027-01-01 00:00:00")
        self.assertEqual(medium["depth_tier"], "medium")
        self.assertIn("depth_tier.invalid", BR.validate_brief(
            {**medium, "depth_tier": "huge"}))
        self.assertIn("深度档：lite", BR.brief_prompt_text(lite))
        self.assertEqual(BR.brief_summary(lite)["depth_tier"], "lite")

    def test_lite_and_atomic_impl_route_direct_without_verify_is_blocked(self):
        ok_task = [_executor()]
        self.assertEqual(UT.normalize_execution_mode(
            {"execution_mode": "standard"}, ok_task, depth_tier="lite"), "direct")
        self.assertEqual(UT.normalize_execution_mode(
            {"execution_mode": "standard", "atomic_impl": True}, ok_task,
            depth_tier="medium"), "direct")
        self.assertEqual(UT.normalize_execution_mode(
            {"execution_mode": "standard"}, ok_task, depth_tier="medium"),
            "standard")
        self.assertEqual(UT.normalize_execution_mode(
            {"execution_mode": "standard"}, [_executor(verify=[])],
            depth_tier="lite"), "standard")
        self.assertEqual(UT.normalize_execution_mode(
            {"execution_mode": "full"}, ok_task, depth_tier="lite"), "full")
        self.assertTrue(UT.is_atomic_impl(
            {"atomic_impl": True}, ok_task))
        self.assertTrue(UT.is_atomic_impl({}, ok_task, goal="修复一个错别字"))

    def test_escalation_stage_whitelist_and_quota_cap(self):
        self.assertTrue(POL.escalation_stage_ok("c4_decompose"))
        self.assertTrue(POL.escalation_stage_ok("f1_final"))
        self.assertFalse(POL.escalation_stage_ok("random_stage"))
        self.assertFalse(POL.escalation_stage_ok("same_error_diag", same_error_streak=1))
        self.assertTrue(POL.escalation_stage_ok("same_error_diag", same_error_streak=2))
        self.assertTrue(POL.escalation_allowed(19, 0, stage="f1_final"))
        self.assertFalse(POL.escalation_allowed(18, 0, stage="f1_final"))
        self.assertFalse(POL.escalation_allowed(19, 0, stage="same_error_diag",
                                                same_error_streak=1))
        self.assertTrue(POL.escalation_allowed(19, 0, stage="same_error_diag",
                                               same_error_streak=2))
        self.assertFalse(POL.escalation_allowed(20, 1, stage="f1_final"))
        with tempfile.TemporaryDirectory(prefix="esc-quota-") as td:
            tmp = Path(td)
            with mock.patch.object(POL, "_state_path", lambda: tmp / "state.json"), \
                    mock.patch.object(POL, "_lock_path", lambda: tmp / "state.lock"):
                claims = [POL.claim_escalation("topic-1", "f1_final")
                          for _ in range(60)]
                allowed = [c for c in claims if c["allowed"]]
                self.assertEqual(len(allowed), 3, claims[-1])
                self.assertLessEqual(allowed[-1]["share"], 0.05)
                self.assertTrue(all(c["slot"] == "economy"
                                    for c in claims if not c["allowed"]))
                self.assertTrue(all(c["slot"] == "high" for c in allowed))
                diag = POL.claim_escalation("topic-1", "same_error_diag",
                                            same_error_streak=1)
                self.assertFalse(diag["allowed"])

    def test_model_tier_escalation_slot_and_quota(self):
        cfg = {"escalation": {"models": {"f1_final": "strong-final"},
                              "model": "strong-default"}}
        self.assertEqual(MT.escalation_model("f1_final", cfg=cfg), "strong-final")
        self.assertEqual(MT.escalation_model("c4_decompose", cfg=cfg), "strong-default")
        self.assertEqual(MT.escalation_model("bogus", cfg=cfg), "")
        self.assertEqual(MT.escalation_model(
            "same_error_diag", cfg=cfg, same_error_streak=1), "")
        self.assertEqual(MT.escalation_model(
            "same_error_diag", cfg=cfg, same_error_streak=2), "strong-default")
        self.assertEqual(MT.escalation_model(
            "f1_final", cfg=cfg, topic_total_calls=18, escalated_calls=0), "")
        self.assertEqual(MT.escalation_model(
            "f1_final", cfg=cfg, topic_total_calls=19, escalated_calls=0),
            "strong-final")
        self.assertEqual(MT.ESCALATION_MAX_SHARE, 0.05)

    def test_dynamic_claim_defaults_and_consume_slot_semantics(self):
        with tempfile.TemporaryDirectory(prefix="esc-dyn-") as td:
            tmp = Path(td)
            with mock.patch.object(POL, "_state_path",
                                   lambda: tmp / "state.json"), \
                    mock.patch.object(POL, "_lock_path",
                                      lambda: tmp / "state.lock"):
                default = POL.claim_escalation("topic-d", "f1_final")
                self.assertFalse(default["allowed"])
                self.assertEqual(default["slot"], "economy")
                low = POL.claim_escalation(
                    "topic-d", "f1_final", observed_calls=19, dynamic=True,
                    leverage_score=0.1, uncertainty_score=0.1,
                    foundation_support=1.0)
                self.assertFalse(low["allowed"])
                self.assertFalse(low["consume_slot"])
                self.assertEqual(low["action"], "economy")
                self.assertEqual(low["escalated_calls"], 0)
                high = POL.claim_escalation(
                    "topic-d", "f1_final", observed_calls=19, dynamic=True,
                    leverage_score=0.7, uncertainty_score=0.8)
                self.assertTrue(high["allowed"])
                self.assertTrue(high["consume_slot"])
                self.assertEqual(high["escalated_calls"], 1)
                self.assertLessEqual(high["share"], 0.05)
                second = POL.claim_escalation(
                    "topic-d", "f1_final", observed_calls=19, dynamic=True,
                    leverage_score=0.7, uncertainty_score=0.8)
                self.assertFalse(second["allowed"])
                self.assertFalse(second["consume_slot"])
                self.assertEqual(second["escalated_calls"], 1)
                bogus = POL.claim_escalation(
                    "topic-d", "random_stage", observed_calls=40,
                    dynamic=True, leverage_score=1.0, uncertainty_score=1.0)
                self.assertFalse(bogus["allowed"])
                diag = POL.claim_escalation(
                    "topic-d", "same_error_diag", same_error_streak=1,
                    observed_calls=40, dynamic=True, zero_gain_streak=2)
                self.assertFalse(diag["allowed"])
                halt = POL.claim_escalation(
                    "topic-d", "same_error_diag", same_error_streak=2,
                    observed_calls=40, dynamic=True, zero_gain_streak=2)
                self.assertTrue(halt["allowed"])
                self.assertTrue(halt["consume_slot"])
                self.assertEqual(halt["action"], "escalate")
                self.assertLessEqual(halt["share"], 0.05)

    def test_resolve_escalation_dynamic_keeps_legacy_default(self):
        with tempfile.TemporaryDirectory(prefix="esc-res-") as td:
            tmp = Path(td)
            with mock.patch.object(POL, "_state_path",
                                   lambda: tmp / "state.json"), \
                    mock.patch.object(POL, "_lock_path",
                                      lambda: tmp / "state.lock"), \
                    mock.patch.object(MT, "escalation_model",
                                      lambda *a, **k: "strong-default"):
                legacy = MT.resolve_escalation(
                    "f1_final", topic="t-legacy", observed_calls=19)
                self.assertTrue(legacy["allowed"])
                self.assertTrue(legacy["consume_slot"])
                self.assertEqual(legacy["model"], "strong-default")
                low = MT.resolve_escalation(
                    "f1_final", topic="t-dyn", observed_calls=19,
                    dynamic=True, leverage_score=0.1,
                    uncertainty_score=0.1, foundation_support=1.0)
                self.assertFalse(low["allowed"])
                self.assertFalse(low["consume_slot"])
                self.assertEqual(low["model"], "")
                state = json.loads((tmp / "state.json").read_text())
                self.assertEqual(
                    state["escalation_topics"]["t-dyn"]["escalated"], 0)


class HarnessTracksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness2-")
        self.path = Path(self.tmp.name) / "ledger.jsonl"
        self.t0 = 1_700_000_000.0

    def tearDown(self):
        self.tmp.cleanup()

    def _prop(self, pid, **kw):
        base = {"id": pid, "source": "explorer", "author": "explorer",
                "origin_kind": "external", "problem": "外部同类方案值得借鉴",
                "proposal": "把方案沉淀为领域胶囊", "evidence": ["repo x"],
                "sources": [{"kind": "github", "url": "https://github.com/x/y"}],
                "expected_benefit": "少走弯路", "cost": "small", "risks": [],
                "theme": "tooling", "touched_paths": []}
        base.update(kw)
        return base

    def test_explorer_kernel_paths_rejected_on_dom_track(self):
        bad = self._prop("bad-1", touched_paths=["src/agent_stack/flow/x.py"])
        r = EV.record_proposals([bad], now=self.t0, path=self.path)
        self.assertEqual(r["added"], [])
        self.assertTrue(any("DOM" in s["reason"] and "内核" in s["reason"]
                            for s in r["suppressed"]), r["suppressed"])
        bad_text = self._prop("bad-2", problem="改 src/agent_stack/runtime/sandbox.py 策略")
        r2 = EV.record_proposals([bad_text], now=self.t0, path=self.path)
        self.assertEqual(r2["added"], [])
        self.assertTrue(any("内核" in s["reason"] for s in r2["suppressed"]))
        self.assertIsNone(AR.normalize_proposal(
            self._prop("bad-3", touched_paths=["src/agent_stack/store/quad.py"]),
            origin_kind="external", author="explorer"))
        good = self._prop("good-1", touched_paths=["skills/dom-x/SKILL.md"])
        r3 = EV.record_proposals([good], now=self.t0, path=self.path)
        self.assertEqual(len(r3["added"]), 1)
        self.assertEqual(r3["added"][0]["track"], "DOM")
        internal = dict(good, id="inv-1", origin_kind="internal",
                        source="manager", author="manager", sources=[])
        r4 = EV.record_proposals([internal], now=self.t0 + 1, path=self.path)
        internal["problem"] = "内部治理问题完全不同需要规则修正"
        r4 = EV.record_proposals([internal], now=self.t0 + 1, path=self.path)
        self.assertEqual(r4["added"][0]["track"], "INV")

    def test_hardware_signals_produce_inv_proposal_and_bounty(self):
        signals = {"platform": "linux", "machine": "x86_64", "gpu": "nvidia",
                   "sandbox_ok": False, "sandbox_backend": "bwrap",
                   "sandbox_reason": "bwrap missing"}
        props = AU._hardware_inv_proposals(signals)
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0]["track"], "INV")
        self.assertEqual(props[0]["origin_kind"], "internal")
        self.assertTrue(props[0]["evidence"])
        st = {}
        self.assertTrue(AU._record_sandbox_bounty(st, signals))
        self.assertEqual(st["bounties"][0]["fingerprint"], "sandbox_unavailable")
        self.assertEqual(AU._hardware_inv_proposals({**signals, "sandbox_ok": True}), [])
        self.assertFalse(AU._record_sandbox_bounty(st, {**signals, "sandbox_ok": True}))

    def test_manager_offline_uses_file_only_toolset(self):
        seen = []

        class FakeAgent(MGR.Manager):
            def act(self, task, **kw):
                seen.append(kw.get("toolsets"))
                return SimpleNamespace(out="{}", model="m")

        class BadLLM:
            def complete_json(self, *a, **kw):
                return {}

        with mock.patch("agent_stack.agents.shell.backend_status",
                        return_value={"ok": True}):
            FakeAgent().review_flow(material="m", llm=BadLLM(),
                                    log=lambda m: None, offline=True)
        self.assertTrue(seen and all(t == "file" for t in seen), seen)

    def test_dom_capsules_mount_top_k_only_for_matching_brief(self):
        skills = Path(self.tmp.name) / "skills"

        def publish(name, desc, body):
            content = (f"---\nname: {name}\ndescription: \"{desc}\"\n"
                       f"version: \"0.1.0\"\ntrack: DOM\ndomain: video\n---\n\n"
                       f"# {name}\n\n{body}\n")
            SC.draft(name, content, author="spike", topic="t",
                     provenance={"track": "DOM"}, skills_dir=skills)
            SC.review(name, checker="checker-2", verdict="pass", skills_dir=skills)
            SC.publish(name, version="0.1.0", skills_dir=skills)

        publish("dom-video-a", "视频剪辑 ffmpeg 字幕合成", "使用 ffmpeg 合成字幕与音轨")
        publish("dom-video-b", "视频封面 ffmpeg 抽帧", "使用 ffmpeg 抽取关键帧")
        publish("dom-video-c", "视频转码 ffmpeg 编码", "使用 ffmpeg 转码压制")
        self.assertEqual(len(SC.dom_capsules(skills_dir=skills)), 3)
        brief = {"title": "制作视频宣传片", "objective": "用 ffmpeg 剪辑合成视频字幕",
                 "task_type": "build_tool", "deliverables": []}
        mounted = SC.mount_dom_capsules(brief, k=2, skills_dir=skills)
        self.assertEqual(len(mounted), 2)
        self.assertTrue(all(m["name"].startswith("dom-video-") for m in mounted))
        seed = SC.h0_prompt_seed(brief, k=2, skills_dir=skills)
        self.assertIn("H0 干净种子", seed)
        self.assertIn("Top-2", seed)
        unrelated = SC.mount_dom_capsules(
            {"title": "整理财务报表", "objective": "生成季度财务分析表",
             "task_type": "analysis"}, k=2, skills_dir=skills)
        self.assertEqual(unrelated, [])
        seed2 = SC.h0_prompt_seed({"title": "整理财务报表"}, k=2, skills_dir=skills)
        self.assertIn("无匹配胶囊", seed2)
        self.assertNotIn("dom-video", seed2)

    def test_draft_dom_capsule_from_explorer_proposal(self):
        skills = Path(self.tmp.name) / "skills"
        out = SC.draft_dom_capsule(self._prop("p1"), skills_dir=skills,
                                   author="explorer")
        self.assertTrue(out["name"].startswith("dom-"))
        SC.review(out["name"], checker="checker-2", verdict="pass",
                  skills_dir=skills)
        SC.publish(out["name"], version="0.1.0", skills_dir=skills)
        caps = SC.dom_capsules(skills_dir=skills)
        self.assertEqual(caps[0]["name"], out["name"])
        self.assertIn("track: DOM", caps[0]["content"])


class LeakageCriticTests(unittest.TestCase):
    def test_critic_blocks_eval_paths_and_benchmark_ids(self):
        ok, _ = EV.leakage_critic("普通的工程提案文本", [])
        self.assertTrue(ok)
        ok, why = EV.leakage_critic("看评测", ["eval/equal_budget.json"])
        self.assertFalse(ok)
        self.assertIn("eval/", why)
        ok, why = EV.leakage_critic("改 flow 文件", ["src/flow/eval/x.py"])
        self.assertFalse(ok)
        ids = sorted(EV._benchmark_ids())
        self.assertTrue(ids)
        probe_id = ids[0]
        ok, why = EV.leakage_critic(f"复现 {probe_id} 的实现", [])
        self.assertFalse(ok)
        self.assertIn("基准题 ID", why)
        self.assertIs(LS.leakage_critic, EV.leakage_critic)

    def test_lesson_and_capsule_and_proposal_blocking(self):
        ids = sorted(EV._benchmark_ids())
        obj = {"category": "planning", "action": "rule",
               "principle": f"复现 {ids[0]} 的那个标准答案步骤",
               "why": "因为基准题", "compare": "旧 vs 新",
               "applies": ["类似项目"], "avoid": [], "evidence": ["x"]}
        lesson, why = LS._validate(obj)
        self.assertEqual(lesson, {})
        self.assertIn("leakage_critic", why)
        good = dict(obj, principle="把长目标拆成可独立验收的小交付物再排序",
                    why="减少返工")
        lesson2, why2 = LS._validate(good)
        self.assertTrue(lesson2, why2)
        with tempfile.TemporaryDirectory(prefix="leak-cap-") as td:
            content = ("---\nname: dom-leak\ndescription: \"x\"\n---\n\n"
                       f"复现 {ids[0]} 的答案\n")
            with self.assertRaises(SC.CuratorError) as ctx:
                SC.draft("dom-leak", content, author="a", topic="t",
                         skills_dir=Path(td) / "skills")
            self.assertEqual(ctx.exception.code, "leakage_blocked")
        with tempfile.TemporaryDirectory(prefix="leak-evo-") as td:
            prop = {"id": "leak-1", "source": "manager", "author": "manager",
                    "origin_kind": "internal", "problem": f"复现 {ids[0]} 的题",
                    "proposal": "照抄", "evidence": ["e"], "risks": [],
                    "expected_benefit": "b", "cost": "small", "theme": "x"}
            r = EV.record_proposals([prop], now=1.0,
                                    path=Path(td) / "ledger.jsonl")
            self.assertEqual(r["added"], [])
            self.assertTrue(any("leakage_critic" in s["reason"]
                                for s in r["suppressed"]))

    def test_experiment_delta_and_l2_cop_lock(self):
        metrics = {"attempts": 50, "checker_disagreements": 5,
                   "failure_modes": [("g", 2)], "tokens_per_attempt": 1000,
                   "window_recent": {"attempts": 50, "judged": 50,
                                     "success_rate": 0.8,
                                     "tokens_per_attempt": 1000}}
        exp = {"metric": "success_rate", "direction": "higher",
               "baseline": 0.8, "target": 0.805, "window_days": 7,
               "min_samples": 20, "delta": 0.05,
               "guardrails": {}}
        small = EX.evaluate(exp, {**metrics, "window_recent": {
            "attempts": 50, "judged": 50, "success_rate": 0.81,
            "tokens_per_attempt": 1000}}, elapsed_days=8)
        self.assertEqual(small["verdict"], "inconclusive", small)
        self.assertIn("噪声带", small["detail"])
        big = EX.evaluate(exp, {**metrics, "window_recent": {
            "attempts": 50, "judged": 50, "success_rate": 0.9,
            "tokens_per_attempt": 1000}}, elapsed_days=8)
        self.assertEqual(big["verdict"], "confirmed", big)

        cop_exp = {"metric": "success_rate", "direction": "higher",
                   "baseline": 0.8, "target": 0.84, "window_days": 7,
                   "min_samples": 20, "cop_baseline": 100.0,
                   "guardrails": {}}
        l2 = EX.evaluate(cop_exp, {**metrics, "cop_tokens": 150.0,
                                   "window_recent": {
                                       "attempts": 50, "judged": 50,
                                       "success_rate": 0.95,
                                       "tokens_per_attempt": 1000}},
                         elapsed_days=8)
        self.assertEqual(l2["verdict"], "regressed", l2)
        self.assertTrue(l2["l2_breached"])
        self.assertIn("L2", l2["detail"])
        ok_cop = EX.evaluate(cop_exp, {**metrics, "cop_tokens": 90.0,
                                       "window_recent": {
                                           "attempts": 50, "judged": 50,
                                           "success_rate": 0.95,
                                           "tokens_per_attempt": 1000}},
                             elapsed_days=8)
        self.assertEqual(ok_cop["verdict"], "confirmed", ok_cop)


class WorldPoolReplayTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="world-pool-")
        self.root = Path(self.td.name)
        self.topics = self.root / "topics"
        self._make_topic("t-good-1")
        self._make_topic("t-good-2")
        self._make_topic("t-running", root_phase="EXECUTING")

    def tearDown(self):
        self.td.cleanup()

    def _unit(self, uid, parent, phase, children, tokens, share=None,
              signals=None):
        usage = {"calls": 3, "tokens_in": tokens // 2,
                 "tokens_out": tokens - tokens // 2, "active_s": 2.0}
        return {"unit_id": uid, "topic_id": "x", "parent_id": parent,
                "goal": f"goal {uid}", "phase": phase,
                "schedule_state": "done" if phase in ("COMPLETED", "FAILED")
                else "ready",
                "control_state": "running", "children_ids": children,
                "spec": {"budget_share": share, "signals": signals or {}},
                "usage": usage, "rounds": {}, "checks": {}}

    def _make_topic(self, name, root_phase="COMPLETED"):
        nodes = self.topics / name / "nodes"
        root = nodes / "root"
        c1 = nodes / "c1"
        c2 = nodes / "c2"
        for d in (root, c1, c2):
            d.mkdir(parents=True)
        signals = {"independent_slices": 0.75, "coupling": 0.2,
                   "interface_clarity": 0.9, "shared_state": 0.2,
                   "context_load": 0.3, "uncertainty": 0.3,
                   "verifiability": 0.8, "risk": 0.2}
        root_data = self._unit("root", None, root_phase, ["c1", "c2"],
                               1200, 1.0, signals)
        (root / "unit.json").write_text(json.dumps(root_data), encoding="utf-8")
        (c1 / "unit.json").write_text(json.dumps(
            self._unit("c1", "root", "COMPLETED", [], 500, 0.4)), encoding="utf-8")
        (c2 / "unit.json").write_text(json.dumps(
            self._unit("c2", "root", "COMPLETED", [], 500, 0.4)), encoding="utf-8")
        (root / "phase1_plan.json").write_text(json.dumps(
            {"parallel_enabled": True, "max_parallel": 2}), encoding="utf-8")
        children = [
            {"name": "slice-a", "kind": "build", "goal": "实现切片 A",
             "deliverable": "a.py",
             "write_set": ["a.py"], "verify_commands": ["python3 -c 'assert True'"],
             "interface": "A 接口", "acceptance": "测试通过",
             "budget_share": 0.4, "estimates": {"tokens": 300}},
            {"name": "slice-b", "kind": "build", "goal": "实现切片 B",
             "deliverable": "b.py",
             "write_set": ["b.py"], "verify_commands": ["python3 -c 'assert True'"],
             "interface": "B 接口", "acceptance": "测试通过",
             "budget_share": 0.4, "estimates": {"tokens": 300}},
        ]
        aspects = [
            {"id": "a1", "kind": "situation", "question": "现状是什么",
             "status": "covered_by_child", "owner": "slice-a",
             "evidence": "slice-a 调研现状"},
            {"id": "a2", "kind": "verification", "question": "如何验收",
             "status": "covered_by_parent", "owner": "root",
             "evidence": "父级运行两个切片的 verify_commands 并汇总证据"},
        ]
        decision = {"schema": "decomposition_v2", "subdivide": True,
                    "reason": "两个切片独立可并行交付",
                    "parent_goal": "完成两个独立切片", "children": children,
                    "aspects": aspects,
                    "economics": {"grounded_signals": signals,
                                  "signals": signals}}
        (root / "phase4_subdivision.json").write_text(
            json.dumps(decision), encoding="utf-8")

    def test_replay_accepts_baseline_and_rejects_miscut_and_bad_weights(self):
        base = CAL.replay_world_pool([self.topics], {})
        self.assertTrue(base["ok"], base["rejected"])
        self.assertEqual(base["baseline"]["topics"], 2)
        self.assertEqual(base["baseline"]["successful_parallel_branches"], 2)
        self.assertGreater(base["baseline"]["cop_tokens"], 0)
        self.assertEqual(base["verdict"], "accept")
        bad_threshold = CAL.replay_world_pool(
            [self.topics], {"fanout_min_slices": 0.85})
        self.assertFalse(bad_threshold["ok"])
        self.assertTrue(any("误砍历史成功并行分支" in r
                            for r in bad_threshold["rejected"]),
                        bad_threshold["rejected"])
        self.assertTrue(bad_threshold["miscut_branches"])
        self.assertGreaterEqual(bad_threshold["projected"]["cop_tokens"],
                                bad_threshold["baseline"]["cop_tokens"])
        bad_budget = CAL.replay_world_pool(
            [self.topics], {"max_child_share_total": 0.5})
        self.assertFalse(bad_budget["ok"])
        self.assertTrue(any(b["shape"] == "budget_reject"
                            for b in bad_budget["miscut_branches"]),
                        bad_budget["miscut_branches"])
        bad_weights = CAL.replay_world_pool(
            [self.topics],
            {"weights": {"economics": 0.0, "coverage": 0.0,
                         "write_disjoint": 0.0, "critical_path": 0.0,
                         "estimate_fit": 0.0, "contract_completeness": 0.0,
                         "evidence_coverage": 0.0}})
        self.assertFalse(bad_weights["ok"], bad_weights)
        self.assertTrue(bad_weights["score_drops"], bad_weights)
        self.assertTrue(any("评分权重劣化" in r
                            for r in bad_weights["rejected"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
