#!/usr/bin/env python3
"""R1 I-2：请求身份、配额原子性与回执并发投递回归。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.flow import delivery_dispatch as DD  # noqa: E402
from agent_stack.gateways.external import api as EXT  # noqa: E402
from agent_stack.gateways.external import intake as EI  # noqa: E402
from agent_stack.store import delivery_outbox as OUT  # noqa: E402
from agent_stack.store import external_requests as REQ  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class RequestDeliveryConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="req-delivery-")
        self.home = Path(self._tmp.name)
        self.old_env = {k: os.environ.get(k) for k in (
            "AGENT_STACK_DELIVERABLES", "AGENT_STACK_DELIVERY_OUTBOX")}
        os.environ["AGENT_STACK_DELIVERABLES"] = str(self.home / "deliverables")
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(self.home / "outbox")
        self.store = TopicStore(self.home / "topics")

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _closed(self, name: str):
        self.store.set_phase(name, TopicPhase.CLOSED.value,
                             terminal_outcome="succeeded")

    def test_concurrent_quota_cannot_oversubscribe(self):
        def used(_store):
            return sum(1 for t in self.store.list()
                       if t.tag.origin == "external")

        with patch.object(EXT, "submit_enabled", return_value=(True, "")), \
                patch.object(EXT.LIM, "overlay_external",
                             return_value={"submit_per_day": 1}), \
                patch.object(EXT, "used_today", side_effect=used):
            results = []
            def submit(i):
                results.append(EXT.submit(
                    f"并发配额目标 {i}", name=f"quota-{i}",
                    request_id=f"q-{i}", reply_to=f"chat:{i}",
                    store=self.store))
            threads = [threading.Thread(target=submit, args=(i,))
                       for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(len(self.store.list()), 1, [r.to_dict() for r in results])
        self.assertEqual(sum(1 for r in results if r.ok and r.created), 1)
        self.assertEqual(sum(1 for r in results if not r.ok), 1)

    def test_long_request_id_rejected_not_truncated(self):
        with self.assertRaisesRegex(ValueError, "200"):
            EI.submit("超长请求身份目标", request_id="x" * 201,
                      reply_to="chat:x", store=self.store)
        self.assertEqual(self.store.list(), [])

    def test_same_prefix_long_ids_do_not_create_shared_identity(self):
        prefix = "p" * 200
        for suffix in ("A", "B"):
            with self.assertRaisesRegex(ValueError, "200"):
                EI.submit("同前缀长身份", name="long-prefix",
                          request_id=prefix + suffix, store=self.store)
        self.assertEqual(REQ.for_topic(self.store, "long-prefix"), [])

    def test_legacy_reply_to_survives_new_request(self):
        name = "legacy-reply"
        self.store.create(name, "旧目标", tag_for(
            "external", request_id="", reply_to="legacy-chat"))
        self.store.ensure_workspace(name)
        EI.submit("旧目标", name=name, request_id="new-B",
                  reply_to="chat:B", store=self.store)
        rows = REQ.for_topic(self.store, name)
        self.assertEqual({r["reply_to"] for r in rows},
                         {"legacy-chat", "chat:B"})
        self._closed(name)
        sent = []
        DD.finalize_topic(self.store, name, collect=False,
                          sink=lambda row: sent.append(row["reply_to"]) or {"ok": True})
        self.assertEqual(set(sent), {"legacy-chat", "chat:B"})

    def test_concurrent_finalize_calls_sink_once(self):
        name = "once"
        EI.submit("只投递一次", name=name, request_id="once-A",
                  reply_to="chat:A", store=self.store)
        self._closed(name)
        calls = []
        lock = threading.Lock()
        def sink(row):
            with lock:
                calls.append(row["id"])
            import time
            time.sleep(0.15)
            return {"ok": True}
        errors = []
        def finalize():
            try:
                DD.finalize_topic(self.store, name, collect=False, sink=sink)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=finalize) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertFalse(errors)
        self.assertEqual(len(calls), 1, calls)
        rows = OUT.list(topic=name)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], OUT.DELIVERED)

    def test_anonymous_reply_to_requests_are_not_lost(self):
        name = "anonymous"
        EI.submit("匿名目标", name=name, request_id="", reply_to="chat:A",
                  store=self.store)
        EI.submit("匿名目标", name=name, request_id="", reply_to="chat:B",
                  store=self.store)
        self._closed(name)
        sent = []
        DD.finalize_topic(self.store, name, collect=False,
                          sink=lambda r: sent.append(r["reply_to"]) or {"ok": True})
        self.assertEqual(set(sent), {"chat:A", "chat:B"})

    def test_legacy_finalize_before_migration_keeps_same_identity(self):
        name = "legacy-order"
        self.store.create(name, "旧目标", tag_for(
            "external", request_id="", reply_to="legacy-chat"))
        self.store.ensure_workspace(name)
        self._closed(name)
        first = DD.finalize_topic(self.store, name, collect=False)
        EI.submit("旧目标", name=name, request_id="new-B",
                  reply_to="chat:B", store=self.store)
        second = DD.finalize_topic(self.store, name, collect=False)
        rows = OUT.list(topic=name, limit=20)
        legacy = [r for r in rows if r["reply_to"] == "legacy-chat"]
        self.assertEqual(len(legacy), 1, rows)
        self.assertEqual(first["id"], legacy[0]["id"])
        self.assertTrue(any(r["request_id"] == "new-B" for r in rows))
        self.assertEqual(second["id"], first["id"])

    def test_terminal_topic_new_request_gets_receipt_via_api(self):
        name = "terminal-new"
        with patch.object(EXT, "submit_enabled", return_value=(True, "")), \
                patch.object(EXT.LIM, "overlay_external",
                             return_value={"submit_per_day": 0}):
            first = EXT.submit("终态目标", name=name, request_id="A",
                               reply_to="chat:A", store=self.store)
            self.assertTrue(first.ok)
            self._closed(name)
            DD.finalize_topic(self.store, name, collect=False)
            second = DD.submit_external(
                "终态目标", name=name, request_id="B",
                reply_to="chat:B", store=self.store)
            self.assertTrue(second.ok, second.to_dict())
        rows = OUT.list(topic=name, limit=20)
        self.assertEqual({r["request_id"] for r in rows}, {"A", "B"})

    def test_lease_token_fences_late_worker_updates(self):
        name = "fenced"
        rid = OUT.delivery_id(name, "A", "failed")
        OUT.enqueue(name, outcome="failed", request_id="A")
        a = OUT.claim(rid, owner="a", ttl_s=5)
        self.assertIsNotNone(a)
        token_a = a["delivery_lease"]["token"]
        with patch("agent_stack.store.delivery_outbox.time.time",
                   return_value=float(a["delivery_lease"]["until_ts"]) + 1):
            b = OUT.claim(rid, owner="b", ttl_s=30)
        self.assertIsNotNone(b)
        token_b = b["delivery_lease"]["token"]
        late = OUT.mark_attempt(rid, "late A failure", lease_token=token_a)
        # claim 即预增 attempts（崩溃重投也消耗配额）：两次 claim = 2；
        # 过期租约的 mark_attempt 被 fencing 挡下，不再额外计数。
        self.assertEqual(late["attempts"], 2)
        self.assertEqual(late["delivery_lease"]["token"], token_b)
        delivered = OUT.mark_delivered(rid, lease_token=token_a)
        self.assertEqual(delivered["state"], OUT.SENDING)
        self.assertEqual(delivered["delivery_lease"]["token"], token_b)

    def test_fenced_dispatch_does_not_emit_sent_or_retry_event(self):
        for mode in ("success", "failure"):
            name = f"fenced-dispatch-{mode}"
            self.store.create(name, "租约失效测试", tag_for("human"))
            rid = OUT.delivery_id(name, mode, "failed")
            OUT.enqueue(name, outcome="failed", request_id=mode)
            takeover = {}

            def sink(row, mode=mode):
                old_until = float(row["delivery_lease"]["until_ts"])
                with patch("agent_stack.store.delivery_outbox.time.time",
                           return_value=old_until + 1):
                    other = OUT.claim(rid, owner="other", ttl_s=30)
                self.assertIsNotNone(other)
                takeover["token"] = other["delivery_lease"]["token"]
                if mode == "failure":
                    raise RuntimeError("late worker failed")
                return {"ok": True}

            result = DD.dispatch_one(OUT.load(rid), self.store, sink=sink)
            self.assertEqual(result["state"], OUT.SENDING)
            self.assertEqual(result["delivery_lease"]["token"],
                             takeover["token"])
            event_path = self.store.dir(name) / "events.jsonl"
            events = [json.loads(line) for line in
                      (event_path.read_text(encoding="utf-8").splitlines()
                       if event_path.exists() else []) if line.strip()]
            self.assertFalse(any(
                e.get("event") in ("delivery.sent", "delivery.retry",
                                   "delivery.dead") for e in events), events)

    def test_late_worker_after_takeover_completion_emits_no_event(self):
        for mode in ("delivered", "retry", "dead"):
            name = f"fenced-complete-{mode}"
            self.store.create(name, "接管完成测试", tag_for("human"))
            rid = OUT.delivery_id(name, mode, "failed")
            OUT.enqueue(name, outcome="failed", request_id=mode,
                        max_attempts=3 if mode == "retry" else 1)
            OUT.claim(rid, owner="a", ttl_s=5)

            def sink(row, mode=mode):
                old_until = float(row["delivery_lease"]["until_ts"])
                with patch("agent_stack.store.delivery_outbox.time.time",
                           return_value=old_until + 1):
                    other = OUT.claim(rid, owner="b", ttl_s=30)
                self.assertIsNotNone(other)
                token_b = other["delivery_lease"]["token"]
                if mode == "delivered":
                    OUT.mark_delivered(rid, lease_token=token_b)
                elif mode == "retry":
                    OUT.mark_attempt(rid, "other retry", backoff_s=60,
                                     lease_token=token_b)
                else:
                    OUT.mark_attempt(rid, "other dead", backoff_s=0,
                                     lease_token=token_b)
                return {"ok": True}

            if mode == "delivered":
                result = DD.dispatch_one(OUT.load(rid), self.store, sink=sink)
            else:
                def failing_sink(row):
                    sink(row)
                    raise RuntimeError("late worker failed")
                result = DD.dispatch_one(OUT.load(rid), self.store,
                                         sink=failing_sink)
            self.assertNotEqual(result.get("last_error"),
                                 "late worker failed")
            event_path = self.store.dir(name) / "events.jsonl"
            events = [json.loads(line) for line in
                      (event_path.read_text(encoding="utf-8").splitlines()
                       if event_path.exists() else []) if line.strip()]
            self.assertFalse(any(
                e.get("event") in ("delivery.sent", "delivery.retry",
                                   "delivery.dead") for e in events), events)

    def test_named_and_anonymous_requests_sharing_reply_get_distinct_rows(self):
        name = "named-anonymous-same-reply"
        goal = "同一目标"
        EI.submit(goal, name=name, request_id="named-A",
                  reply_to="same-chat", store=self.store)
        EI.submit(goal, name=name, request_id="",
                  reply_to="same-chat", store=self.store)
        self._closed(name)
        sent = []
        DD.finalize_topic(
            self.store, name, collect=False,
            sink=lambda row: sent.append(row["request_id"] or "anonymous")
            or {"ok": True})
        rows = OUT.list(topic=name, limit=20)
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual(set(sent), {"named-A", "anonymous"}, sent)

        # 旧 marker 摘要缺 request_key/reply_to 时也不能把两者合并。
        first_marker = (self.store.dir(name) / "delivery-finalized.json")
        marker = json.loads(first_marker.read_text(encoding="utf-8"))
        marker["rows"] = [{"id": row["id"], "request_id": row["request_id"]}
                          for row in rows]
        first_marker.write_text(json.dumps(marker), encoding="utf-8")
        DD.finalize_topic(self.store, name, collect=False,
                          sink=lambda row: {"ok": True})
        self.assertEqual(len(OUT.list(topic=name, limit=20)), 2)

    def test_legacy_marker_top_level_id_prevents_duplicate_sink(self):
        name = "old-marker-top-id"
        self.store.create(name, "旧 marker", tag_for(
            "external", request_id="old-A", reply_to="chat:old"))
        self.store.ensure_workspace(name)
        self._closed(name)
        calls = []
        first = DD.finalize_topic(
            self.store, name, collect=False,
            sink=lambda row: calls.append(row["id"]) or {"ok": True})
        self.assertEqual(len(calls), 1)
        marker = self.store.dir(name) / "delivery-finalized.json"
        marker.write_text(json.dumps({
            "key": DD._marker_key(self.store.load(name)),
            "id": first["id"], "outcome": first["outcome"],
            "rows": [],
        }), encoding="utf-8")
        with REQ.locked(self.store) as index:
            REQ.add(index, request_id="old-A", topic=name, goal="旧 marker",
                    reply_to="chat:old")
        second = DD.finalize_topic(
            self.store, name, collect=False,
            sink=lambda row: calls.append(row["id"]) or {"ok": True})
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(len(OUT.list(topic=name, limit=20)), 1)

    def test_corrupt_row_is_quarantined_and_recreated(self):
        # 状态不可读的坏行 fail-closed：隔离到 rows/quarantine/ 并拒绝
        # 按新行复活（原状态可能是 delivered，复活=重复投递）；人工
        # 确认后处理墓碑。旧语义"隔离后自动重建 queued"已废弃。
        topic = "corrupt"
        rid = OUT.delivery_id(topic, "r1", "failed")
        path = self.home / "outbox" / "rows" / f"{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"id": "half', encoding="utf-8")
        with self.assertRaises(ValueError):
            OUT.enqueue(topic, outcome="failed", request_id="r1")
        self.assertFalse(path.exists())
        self.assertTrue(list(
            (path.parent / "quarantine").glob(f"{rid}.corrupt-*.json")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
