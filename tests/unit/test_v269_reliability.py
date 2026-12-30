#!/usr/bin/env python3
"""v6.69: outbox guards, legacy drain, provenance, entrypoints."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def load_script(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OutboxGuardTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = self.td.name
        from agent_stack.store import delivery_outbox as OB
        self.OB = OB

    def tearDown(self):
        os.environ.pop("AGENT_STACK_DELIVERY_OUTBOX", None)
        self.td.cleanup()

    def test_claim_respects_backoff_and_release_needs_token(self):
        row = self.OB.enqueue("t1", outcome="succeeded", request_id="r1")
        claimed = self.OB.claim(row["id"], owner="a")
        self.assertIsNotNone(claimed)
        token = claimed["delivery_lease"]["token"]
        self.OB.release_claim(row["id"], "")  # empty token: no-op
        self.assertIn("delivery_lease", self.OB.load(row["id"]))
        self.OB.release_claim(row["id"], token)
        self.assertNotIn("delivery_lease", self.OB.load(row["id"]))
        # backoff: mark attempt with long backoff, claim must refuse
        claimed = self.OB.claim(row["id"], owner="a")
        self.OB.mark_attempt(row["id"], "boom", backoff_s=3600,
                             lease_token=claimed["delivery_lease"]["token"])
        # due() 与默认 claim 都尊重退避（防热重试打爆 sink）；
        # 人工强制重投必须显式 force=True，不再靠裸 claim 绕过。
        self.assertEqual(self.OB.due(), [])
        self.assertIsNone(self.OB.claim(row["id"], owner="b"))
        self.assertIsNotNone(
            self.OB.claim(row["id"], owner="b", force=True))

    def test_mark_dead_only_queued(self):
        row = self.OB.enqueue("t2", outcome="failed", request_id="r2")
        claimed = self.OB.claim(row["id"], owner="a")
        self.OB.mark_delivered(
            row["id"], lease_token=claimed["delivery_lease"]["token"])
        self.OB.mark_dead(row["id"], "late")
        self.assertEqual(self.OB.load(row["id"])["state"], "delivered")


class CorruptLedgerAndApprovalStateTests(unittest.TestCase):
    """状态账 fail-closed + 审批包单向状态机（可靠性批次）。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("AGENT_STACK_HOME")
        os.environ["AGENT_STACK_HOME"] = str(Path(self.td.name) / "home")
        from agent_stack.store.outbox import Outbox
        from agent_stack.store.topic import (
            CorruptStoreError, TopicStore, tag_for)
        self.CorruptStoreError = CorruptStoreError
        self.store = TopicStore(Path(self.td.name) / "topics")
        self.store.create("t1", "目标", tag_for("human"))
        self.box = Outbox(self.store)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("AGENT_STACK_HOME", None)
        else:
            os.environ["AGENT_STACK_HOME"] = self._old_home
        self.td.cleanup()

    def _events(self):
        p = self.store.dir("t1") / "events.jsonl"
        if not p.is_file():
            return []
        return [json.loads(x) for x in
                p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_corrupt_meta_raises_quarantines_and_never_overwrites(self):
        meta = self.store.dir("t1") / "meta.json"
        meta.write_text("{not json", encoding="utf-8")
        with self.assertRaises(self.CorruptStoreError):
            self.store.load("t1")
        # set_phase 也不许把坏账当空账抹掉
        with self.assertRaises(self.CorruptStoreError):
            self.store.set_phase("t1", "running")
        self.assertEqual(meta.read_text(encoding="utf-8"), "{not json")
        copies = list(meta.parent.glob("meta.json.corrupt-*"))
        self.assertEqual(len(copies), 1)  # 同内容重复读只留一份
        self.assertEqual(copies[0].read_text(encoding="utf-8"), "{not json")

    def test_non_dict_meta_raises(self):
        meta = self.store.dir("t1") / "meta.json"
        meta.write_text('["not", "a", "dict"]', encoding="utf-8")
        with self.assertRaises(self.CorruptStoreError):
            self.store.load("t1")
        self.assertEqual(meta.read_text(encoding="utf-8"),
                         '["not", "a", "dict"]')

    def test_missing_meta_still_defaults(self):
        # 不存在 ≠ 损坏：旧口径保留（legacy 占位，不抛）
        t = self.store.load("never-created")
        self.assertEqual(t.phase, "legacy")

    def test_locked_no_change_does_not_rewrite(self):
        p = self.store.dir("t1") / "meta.json"
        before = p.read_bytes()
        old = time.time() - 3600
        os.utime(p, (old, old))
        with self.store._locked(p, {}) as d:
            _ = d.get("phase")  # 只读语义：无变化
        self.assertEqual(p.read_bytes(), before)
        self.assertAlmostEqual(p.stat().st_mtime, old, delta=2)
        with self.store._locked(p, {}) as d:
            d["phase"] = "running"  # 真变化才写
        self.assertGreater(p.stat().st_mtime, old + 60)

    def test_approval_state_machine_and_who(self):
        action = {"to": "a@example.com", "body": "hello"}
        row = self.box.prepare_action("t1", "联系", action,
                                      workstream="ws1")
        item = row["id"]
        with self.assertRaises(ValueError):  # 未批准不可标记执行
            self.box.mark_executed("t1", item)
        decided = self.box.decide("t1", item, approved=True, who="alice")
        self.assertEqual(decided["state"], "approved")
        self.assertEqual(decided["decided_by"], "alice")
        ev = [e for e in self._events()
              if e.get("event") == "outbox.decided"]
        self.assertEqual(ev[-1]["who"], "alice")
        with self.assertRaises(ValueError):  # 重复 decide 报错，不翻转
            self.box.decide("t1", item, approved=False, who="bob")
        self.assertEqual(
            self.box.approved_for("t1", "ws1", action=action)["id"], item)
        with self.assertRaises(ValueError):  # 未认领不可直接落账
            self.box.mark_executed("t1", item, evidence="sent")
        claimed = self.box.claim_execution("t1", item, owner="exec-a")
        token = claimed["execution_lease"]["token"]
        self.assertEqual(claimed["state"], "executing")
        with self.assertRaises(ValueError):  # 双执行者只有一个认领成功
            self.box.claim_execution("t1", item, owner="exec-b")
        self.assertEqual(  # 执行中不是可放行批准
            self.box.approved_for("t1", "ws1", action=action), {})
        with self.assertRaises(ValueError):  # 错 token 不能落账
            self.box.mark_executed("t1", item, claim_token="wrong")
        done = self.box.mark_executed("t1", item, evidence="sent",
                                      claim_token=token)
        self.assertTrue(done["executed"])
        self.assertEqual(done["evidence"], "sent")
        # 已执行不是有效批准，不可复活、不可重复标记
        self.assertEqual(self.box.approved_for("t1", "ws1", action=action),
                         {})
        with self.assertRaises(ValueError):
            self.box.decide("t1", item, approved=True)
        with self.assertRaises(ValueError):
            self.box.mark_executed("t1", item)

    def test_item_path_traversal_rejected(self):
        for bad in ("../../x", "..%2f..%2fx", "zzzzzzzzzzzzzzzz", ""):
            with self.assertRaises(ValueError):
                self.box.mark_executed("t1", bad)
            with self.assertRaises(ValueError):
                self.box.decide("t1", bad, approved=True)

    def test_expired_approval_not_released_and_marked(self):
        from datetime import datetime, timedelta
        action = {"to": "b@example.com", "body": "later"}
        row = self.box.prepare_action("t1", "联系", action,
                                      workstream="ws2")
        item = row["id"]
        self.box.decide("t1", item, approved=True, who="alice")
        path = self.store.dir("t1") / "outbox" / f"{item}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["decided_at"] = (datetime.now() - timedelta(days=8)).strftime(
            "%Y-%m-%d %H:%M:%S")
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.box.approved_for("t1", "ws2", action=action),
                         {})
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(after["state"], "expired")
        self.assertTrue(after["approval_expired"])
        self.assertTrue(any(e.get("event") == "outbox.approval_expired"
                            for e in self._events()))
        with self.assertRaises(ValueError):
            self.box.mark_executed("t1", item)
        with self.assertRaises(ValueError):
            self.box.decide("t1", item, approved=True)

    def test_rejected_is_terminal(self):
        action = {"to": "c@example.com", "body": "no"}
        row = self.box.prepare_action("t1", "联系", action,
                                      workstream="ws3")
        self.box.decide("t1", row["id"], approved=False, who="alice")
        with self.assertRaises(ValueError):
            self.box.decide("t1", row["id"], approved=True)
        with self.assertRaises(ValueError):
            self.box.mark_executed("t1", row["id"])
        self.assertEqual(
            self.box.rejected_for("t1", "ws3", action=action)["id"],
            row["id"])

    def test_corrupt_outbox_row_fails_closed(self):
        out = self.store.dir("t1") / "outbox"
        out.mkdir(parents=True, exist_ok=True)
        (out / "0123456789abcdef.json").write_text("{broken",
                                                  encoding="utf-8")
        with self.assertRaises(self.CorruptStoreError):
            self.box.approved_for("t1")
        self.assertTrue(list(out.glob("*.corrupt-*")))

    def test_execution_lease_reclaim_invalidates_old_token(self):
        action = {"to": "d@example.com", "body": "lease"}
        row = self.box.prepare_action("t1", "联系", action,
                                      workstream="ws4")
        item = row["id"]
        self.box.decide("t1", item, approved=True, who="alice")
        first = self.box.claim_execution("t1", item, owner="exec-a")
        old_token = first["execution_lease"]["token"]
        # 租约过期后可回收重认领，旧 token 随之失效
        path = self.store.dir("t1") / "outbox" / f"{item}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["execution_lease"]["expires_ts"] = time.time() - 1
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(
            self.box.approved_for("t1", "ws4", action=action)["id"], item)
        second = self.box.claim_execution("t1", item, owner="exec-b")
        new_token = second["execution_lease"]["token"]
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(second["execution_claims"], 2)
        with self.assertRaises(ValueError):  # 旧执行者复活也落不了账
            self.box.mark_executed("t1", item, claim_token=old_token)
        with self.assertRaises(ValueError):
            self.box.release_execution("t1", item, claim_token=old_token)
        done = self.box.mark_executed("t1", item, claim_token=new_token)
        self.assertTrue(done["executed"])
        self.assertTrue(any(
            e.get("event") == "outbox.execution_claimed"
            and e.get("reclaimed") for e in self._events()))

    def test_release_execution_returns_to_approved(self):
        action = {"to": "e@example.com", "body": "release"}
        row = self.box.prepare_action("t1", "联系", action,
                                      workstream="ws5")
        item = row["id"]
        self.box.decide("t1", item, approved=True, who="alice")
        claimed = self.box.claim_execution("t1", item, owner="exec-a")
        token = claimed["execution_lease"]["token"]
        with self.assertRaises(ValueError):  # 错 token 不能释放
            self.box.release_execution("t1", item, claim_token="wrong")
        back = self.box.release_execution("t1", item, claim_token=token)
        self.assertEqual(back["state"], "approved")
        again = self.box.claim_execution("t1", item, owner="exec-b")
        self.assertEqual(again["state"], "executing")


class DrainAndManifestTests(unittest.TestCase):
    def test_legacy_drain_scan(self):
        drain = load_script("legacy_drain", "scripts/legacy-drain.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, row in {
                    "old-active": {"phase": "running"},
                    "old-done": {"phase": "closed"},
                    "new": {"phase": "running", "engine_version": "quad_step_v1"}}.items():
                (root / name).mkdir()
                (root / name / "topic.json").write_text(json.dumps(row))
            out = drain.scan(root)
            self.assertEqual(len(out["legacy_active"]), 1)
            self.assertFalse(out["deletion_ready"])
            self.assertEqual(out["quad_topics"], 1)

    def test_entrypoint_manifest_consistent(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        self.assertEqual(check.check(), [])

    def _entrypoint_fixture(self, root, manifest_rows, units):
        (root / "docs").mkdir(parents=True)
        (root / "scripts").mkdir()
        (root / "scripts" / "ok.py").write_text("", encoding="utf-8")
        (root / "docs" / "ENTRYPOINTS.md").write_text(
            "\n".join(f"| `{r}` | x |" for r in manifest_rows),
            encoding="utf-8")
        if units is not None:
            (root / "systemd").mkdir()
            for name, body in units.items():
                (root / "systemd" / name).write_text(body, encoding="utf-8")

    def test_entrypoint_check_negative_unregistered_unit_script(self):
        # 负向：单元引用未登记脚本必须红（旧版扫 deploy/ 永远绿）。
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(
                root, ["scripts/ok.py"],
                {"a.service": "ExecStart=/usr/bin/python3 "
                              "%h/agent-stack/scripts/ghost.py\n"})
            problems = check.check(root)
            self.assertTrue(any("未登记" in p and "ghost.py" in p
                                for p in problems), problems)

    def test_entrypoint_check_negative_missing_listed_and_no_systemd(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(root, ["scripts/ok.py", "scripts/gone.py"],
                                     None)
            problems = check.check(root)
            self.assertTrue(any("gone.py" in p for p in problems), problems)
            self.assertTrue(any("systemd/" in p for p in problems), problems)

    def test_entrypoint_check_negative_bootstrap_after_import(self):
        # 负向：顶层 import agent_stack 在前、sys.path.insert 在后必须红
        # （recover.py 实测踩过：直接运行 ModuleNotFoundError）。
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "scripts").mkdir()
            (root / "scripts" / "late.py").write_text(
                "from agent_stack.ports import exec as P\n"
                "import sys\n"
                "sys.path.insert(0, 'src')\n", encoding="utf-8")
            problems = check._missing_bootstrap(root)
            self.assertTrue(any("late.py" in p and "引导前" in p
                                for p in problems), problems)
            (root / "scripts" / "late.py").write_text(
                "import sys\n"
                "sys.path.insert(0, 'src')\n"
                "from agent_stack.ports import exec as P\n", encoding="utf-8")
            self.assertEqual(check._missing_bootstrap(root), [])

    def test_entrypoint_check_positive_fixture(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(
                root, ["scripts/ok.py"],
                {"a.service": "ExecStart=/usr/bin/python3 "
                              "%h/agent-stack/scripts/ok.py\n",
                 "a.timer": "[Timer]\nOnCalendar=daily\n"})
            self.assertEqual(check.check(root), [])

    def test_entrypoint_reverse_bin_unregistered_and_missing(self):
        # 负向（2026-12-30 结构收敛）：bin 分发引用未登记/不存在脚本必须红。
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(root, ["scripts/ok.py"], {})
            (root / "bin").mkdir()
            (root / "scripts" / "extra.py").write_text("", encoding="utf-8")
            (root / "bin" / "agent-stack").write_text(
                'python3 "$STACK/scripts/extra.py"\n'
                'python3 "$STACK/scripts/ghost.py"\n', encoding="utf-8")
            problems = check.check(root)
            self.assertTrue(any("extra.py" in p and "未登记" in p
                                for p in problems), problems)
            self.assertTrue(any("ghost.py" in p and "不存在" in p
                                for p in problems), problems)

    def test_entrypoint_reverse_module_refs(self):
        # 负向：bin 以 -m 调用的模块入口未登记/不存在必须红。
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(root, ["scripts/ok.py"], {})
            (root / "bin").mkdir()
            (root / "src" / "agent_stack" / "apps").mkdir(parents=True)
            (root / "src" / "agent_stack" / "apps" / "real.py").write_text(
                "", encoding="utf-8")
            (root / "bin" / "agent-stack").write_text(
                "python3 -m agent_stack.apps.real\n"
                "python3 -m agent_stack.apps.ghost\n", encoding="utf-8")
            problems = check.check(root)
            self.assertTrue(any("apps.real" in p and "未登记" in p
                                for p in problems), problems)
            self.assertTrue(any("apps.ghost" in p and "不存在" in p
                                for p in problems), problems)

    def test_entrypoint_reverse_launchd_and_manifest_dir(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(
                root, ["scripts/ok.py", "scripts/subdir"], {})
            (root / "scripts" / "subdir").mkdir()
            (root / "launchd").mkdir()
            (root / "launchd" / "com.x.plist.template").write_text(
                "<string>/opt/agent-stack/scripts/ok.py</string>\n"
                "<string>/opt/agent-stack/scripts/unreg.py</string>\n",
                encoding="utf-8")
            (root / "scripts" / "unreg.py").write_text("", encoding="utf-8")
            problems = check.check(root)
            self.assertTrue(any("unreg.py" in p and "未登记" in p
                                for p in problems), problems)
            self.assertTrue(any("subdir" in p and "不是文件" in p
                                for p in problems), problems)

    def test_entrypoint_pyproject_scripts(self):
        check = load_script("entrypoint_check", "scripts/entrypoint-check.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._entrypoint_fixture(root, ["scripts/ok.py"], {})
            (root / "src" / "agent_stack" / "apps").mkdir(parents=True)
            (root / "src" / "agent_stack" / "apps" / "bootstrap.py").write_text(
                "def main():\n    return 0\n", encoding="utf-8")
            (root / "pyproject.toml").write_text(
                '[project.scripts]\n'
                'agent-stack-bootstrap = "agent_stack.apps.bootstrap:main"\n'
                'bad-entry = "agent_stack.apps.bootstrap:nope"\n'
                'gone-entry = "agent_stack.apps.ghost:main"\n',
                encoding="utf-8")
            problems = check.check(root)
            self.assertTrue(any("agent-stack-bootstrap" in p
                                and "未登记" in p for p in problems), problems)
            self.assertTrue(any("bad-entry" in p and "函数不存在" in p
                                for p in problems), problems)
            self.assertTrue(any("gone-entry" in p and "模块不存在" in p
                                for p in problems), problems)
            # 登记后三项中只剩真坏的两项
            manifest = root / "docs" / "ENTRYPOINTS.md"
            manifest.write_text(
                manifest.read_text(encoding="utf-8")
                + "\n`agent-stack-bootstrap` `bad-entry` `gone-entry`\n",
                encoding="utf-8")
            problems = check.check(root)
            self.assertFalse(any("未登记" in p for p in problems), problems)

    def test_model_provenance_check(self):
        prov = load_script("model_provenance", "scripts/model-provenance.py")
        self.assertEqual(prov.main(["--check"]), 0)


if __name__ == "__main__":
    unittest.main()
