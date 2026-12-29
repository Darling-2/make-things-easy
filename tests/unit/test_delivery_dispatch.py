#!/usr/bin/env python3
"""交付回执：终态收口、摘要/产物、幂等、失败退避与重投。"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.store import delivery_outbox as O  # noqa: E402
from agent_stack.store import jsonio as J  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402
from agent_stack.flow import delivery_dispatch as DD  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _external_topic(store: TopicStore, name: str, *, outcome: str = "succeeded",
                    phase: str = TopicPhase.CLOSED.value) -> None:
    tag = tag_for("external", submitted_by="tester", request_id=f"req-{name}",
                  reply_to="telegram:42")
    store.create(name, f"目标：{name}", tag)
    store.set_phase(name, phase, terminal_outcome=outcome,
                    closed_reason=f"{name} closed",
                    engine_version="quad_step_v1",
                    unit_id="u1", root_topic_id="u1")


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
            os.environ["AGENT_STACK_DELIVERABLES"] = str(home / "deliverables")
            os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(home / "outbox")
            store = TopicStore(home / "topics")

            # 共享原子读写原语：缺失/坏文件/非对象口径 + 格式保持 + 失败清理。
            probe = home / "io-probe"
            jp = probe / "data.json"
            check("read_json_object 缺失 → {}",
                  J.read_json_object(jp) == {})
            probe.mkdir(parents=True)
            jp.write_text("{broken", encoding="utf-8")
            check("read_json_object 坏 JSON → {}",
                  J.read_json_object(jp) == {})
            jp.write_text("[1, 2]", encoding="utf-8")
            check("read_json_object 非对象 → {}",
                  J.read_json_object(jp) == {})
            check("read_json 可回默认值",
                  J.read_json(jp, {"fallback": 1}) == [1, 2])

            J.atomic_json(jp, {"z": 1, "a": 2}, indent=2, sort_keys=True,
                          trailing_newline=True)
            raw = jp.read_text(encoding="utf-8")
            check("atomic_json 保持格式参数",
                  raw == '{\n  "a": 2,\n  "z": 1\n}\n', repr(raw))
            check("atomic_json 不留临时文件",
                  not list(probe.glob("*.tmp")), str(list(probe.glob("*.tmp"))))
            check("read_json 读回对象",
                  J.read_json(jp) == {"a": 2, "z": 1})

            tp = probe / "note.md"
            J.atomic_text(tp, "你好\nworld")
            check("atomic_text 原样落盘",
                  tp.read_text(encoding="utf-8") == "你好\nworld")
            find = probe / "find.json"
            with patch("agent_stack.store.jsonio.os.replace",
                       side_effect=OSError("disk full")):
                raised = False
                try:
                    J.atomic_json(find, {"a": 1})
                except OSError:
                    raised = True
            check("atomic_json 失败上抛且清理临时文件",
                  raised and not find.exists()
                  and not list(probe.glob("*.tmp")),
                  str(list(probe.glob("*.tmp"))))

            _external_topic(store, "demo")
            dest = home / "deliverables" / "demo"
            dest.mkdir(parents=True)
            (dest / "report.md").write_text("# 交付报告\n已验证 3 个文件。\n",
                                            encoding="utf-8")
            (dest / "manifest.json").write_text(json.dumps({
                "dir": str(dest),
                "files": [{"path": "a.txt", "bytes": 3, "sha256": "aaa"},
                          {"path": "leaf/b.py", "bytes": 5, "sha256": "bbb",
                           "source": "leaf_worktree"}],
                "report": {"path": "report.md", "bytes": 20, "sha256": "ccc"},
                "completeness": {"status": "complete", "complete": True},
                "verify": {"gates": [{"gate": "C4", "passed": True}]},
            }, ensure_ascii=False), encoding="utf-8")

            payload = DD.build_payload(store, "demo")
            check("payload outcome", payload["outcome"] == "succeeded", str(payload))
            check("payload reply_to", payload["reply_to"] == "telegram:42")
            check("payload request_id", payload["request_id"] == "req-demo")
            check("payload 摘要来自 report", "交付报告" in payload["summary"])
            check("payload 产物 3 条", len(payload["artifacts"]) == 3,
                  str(payload["artifacts"]))
            check("payload 带验证结论", payload["verify"]["gates"][0]["gate"] == "C4")

            row = DD.finalize_topic(store, "demo", collect=False)
            check("入箱成功", bool(row.get("id")), str(row))
            check("默认 sink 已投递", row["state"] == O.DELIVERED, str(row))
            check("sent 副本存在", O.sent_path(row["id"]).is_file())
            marker = store.dir("demo") / "delivery-finalized.json"
            check("收口标记存在", marker.is_file())
            events = [json.loads(x) for x in
                      (store.dir("demo") / "events.jsonl").read_text(
                          encoding="utf-8").splitlines() if x.strip()]
            check("有 delivery.queued 事件",
                  any(e.get("event") == "delivery.queued" for e in events))
            check("有 delivery.sent 事件",
                  any(e.get("event") == "delivery.sent" for e in events))

            again = DD.finalize_topic(store, "demo", collect=False)
            check("重复收口同一个 id", again["id"] == row["id"])
            check("重复收口不新增行", len(O.list()) == 1, str(len(O.list())))

            acked = O.ack(row["id"], by="telegram")
            check("外部确认", acked["state"] == O.ACKED)

            # 内部 topic 默认不入箱
            store.create("internal", "内部目标", tag_for("human", submitted_by="me"))
            store.set_phase("internal", TopicPhase.CLOSED.value,
                            terminal_outcome="succeeded")
            check("内部 topic 跳过", DD.finalize_topic(store, "internal") == {})

            # 投递失败：保留 queued、记 attempts、可重投
            _external_topic(store, "demo2", outcome="failed",
                            phase=TopicPhase.FAILED.value)
            def boom(_row):
                raise RuntimeError("hook down")
            failed = DD.finalize_topic(store, "demo2", collect=False, sink=boom)
            check("失败后仍 queued", failed["state"] == O.QUEUED, str(failed))
            check("失败 attempts=1", failed["attempts"] == 1, str(failed))
            check("失败保留错误", "hook down" in failed["last_error"])
            retried = DD.dispatch_one(failed, store, sink=lambda _r: {"ok": True})
            check("重投成功", retried["state"] == O.DELIVERED, str(retried))

            # 自动收口路径尊重退避：queued 在退避期不被自动路径提前重投
            _external_topic(store, "demo2b", outcome="failed",
                            phase=TopicPhase.FAILED.value)
            failed_b = DD.finalize_topic(store, "demo2b", collect=False,
                                         sink=boom)
            check("demo2b 失败后 queued 带退避",
                  failed_b["state"] == O.QUEUED
                  and float(failed_b.get("next_attempt_ts") or 0)
                  > time.time(), str(failed_b))
            auto2 = DD.dispatch_one(failed_b, store,
                                    sink=lambda _r: {"ok": True}, force=False)
            check("自动路径 force=False 不绕过退避",
                  auto2["state"] == O.QUEUED and auto2["attempts"] == 1,
                  str(auto2))
            again_b = DD.finalize_topic(store, "demo2b", collect=False,
                                        sink=lambda _r: {"ok": True})
            check("再次自动收口仍尊重退避（不提前重投）",
                  again_b["state"] == O.QUEUED and again_b["attempts"] == 1,
                  str(again_b))
            forced_b = DD.dispatch_one(again_b, store,
                                       sink=lambda _r: {"ok": True})
            check("显式人工 dispatch_one 可 force 立即重投",
                  forced_b["state"] == O.DELIVERED, str(forced_b))
            # 死信重放后可被 dispatch_one 成功投递
            dead_b = O.enqueue("demo2b", outcome="failed",
                               request_id="req-dead-b", max_attempts=1)
            c_dead = O.claim(dead_b["id"], owner="t", ttl_s=30)
            dead_b = O.mark_attempt(
                dead_b["id"], "x", backoff_s=0,
                lease_token=c_dead["delivery_lease"]["token"])
            check("单次配额失败即 dead", dead_b["state"] == O.DEAD, str(dead_b))
            check("dead 行不被 due 选中",
                  dead_b["id"] not in [x["id"] for x in O.due()])
            rd = O.redrive(dead_b["id"])
            redelivered = DD.dispatch_one(rd, store,
                                          sink=lambda _r: {"ok": True})
            check("redrive 后可被 dispatch_one 成功投递",
                  redelivered["state"] == O.DELIVERED, str(redelivered))

            # 崩溃重投：sending 租约过期 → 重新接管带重复提示 + 事件留痕
            _external_topic(store, "demo3")
            crash = O.enqueue("demo3", outcome="succeeded",
                              request_id="req-demo3", reply_to="telegram:42")
            first = O.claim(crash["id"], owner="crashed", ttl_s=5)
            check("首次 claim 进入 sending", first["state"] == O.SENDING)
            aged = O.load(crash["id"])
            aged["delivery_lease"]["until_ts"] = time.time() - 1
            O._atomic(O.root() / "rows" / f"{crash['id']}.json", aged)
            due_out = DD.dispatch_due(store)
            row3 = O.load(crash["id"])
            check("崩溃重投成功并标记 duplicate_risk",
                  row3["state"] == O.DELIVERED
                  and row3.get("duplicate_risk") is True
                  and row3.get("recovered_claims") == 1, str(row3))
            sent3 = json.loads(O.sent_path(crash["id"]).read_text(
                encoding="utf-8"))
            check("sent 副本：state=delivered、无内部租约、保留重复提示",
                  sent3.get("state") == O.DELIVERED
                  and "delivery_lease" not in sent3
                  and sent3.get("duplicate_risk") is True
                  and bool(sent3.get("duplicate_notice")), str(sent3))
            events3 = [json.loads(x) for x in
                       (store.dir("demo3") / "events.jsonl").read_text(
                           encoding="utf-8").splitlines() if x.strip()]
            check("有 delivery.recovered 事件（可能重复留痕）",
                  any(e.get("event") == "delivery.recovered"
                      and e.get("duplicate_risk") is True
                      for e in events3), str(events3))
            check("dispatch_due 报告 sent 且无残留 sending",
                  due_out.get("sent", 0) >= 1
                  and due_out.get("sending") == 0, str(due_out))

            # Quad Topic：没有 workstream，交付必须从 Unit 聚合区收
            from agent_stack.store.quad import QuadStore
            from agent_stack.flow import deliverables as DLV
            _external_topic(store, "quad-demo")
            store.set_phase("quad-demo", TopicPhase.CLOSED.value,
                            terminal_outcome="succeeded",
                            engine_version="quad_step_v1",
                            unit_id="root1", root_topic_id="root1")
            store.ensure_workspace("quad-demo")
            qstore = QuadStore(store, "quad-demo")
            qstore.init_root("root1", "Quad 交付", {})
            old = qstore.create_children("root1", [
                {"name": "old1", "goal": "旧单元"}])[0]
            qstore.update(old.unit_id, control_state="retired")
            old_agg = store.dir("quad-demo") / "nodes" / old.unit_id / "phase3_aggregated"
            old_agg.mkdir(parents=True)
            old_body = b"old\n"
            (old_agg / "old.txt").write_bytes(old_body)
            (old_agg / "manifest.json").write_text(json.dumps({
                "files": [{"path": "old.txt", "bytes": len(old_body),
                           "sha256": hashlib.sha256(old_body).hexdigest()}],
            }, ensure_ascii=False), encoding="utf-8")
            agg = store.dir("quad-demo") / "nodes" / "root1" / "phase3_aggregated"
            agg.mkdir(parents=True)
            (agg / "src").mkdir()
            body = b"print('ok')\n"
            (agg / "src" / "app.py").write_bytes(body)
            (agg / "report.md").write_text("# Quad 报告\n完成\n", encoding="utf-8")
            (agg / "manifest.json").write_text(json.dumps({
                "files": [{"path": "src/app.py", "bytes": len(body),
                           "sha256": hashlib.sha256(body).hexdigest()}],
            }, ensure_ascii=False), encoding="utf-8")
            m = DLV.collect(store, "quad-demo")
            check("Quad 收集非空", bool(m and m.get("files")), str(m))
            check("Quad 文件按 unit 分区",
                  any(f["path"] == "files/units/root1/src/app.py"
                      for f in (m or {}).get("files") or []),
                  str((m or {}).get("files")))
            check("Quad 清单带 units",
                  bool((m or {}).get("quad_units")) and
                  (m or {})["quad_units"][0]["unit_id"] == "root1")
            check("退役 Unit 不进交付",
                  not any(f"units/{old.unit_id}/" in str(f.get("path"))
                          for f in (m or {}).get("files") or []),
                  str((m or {}).get("files")))
            check("退役 Unit 不进清单",
                  all(u.get("unit_id") != old.unit_id
                      for u in (m or {}).get("quad_units") or []))
            check("Quad 根报告被收集", bool((m or {}).get("report")),
                  str((m or {}).get("report")))
            row = DD.finalize_topic(store, "quad-demo", collect=False)
            check("Quad 回执摘要来自报告", "Quad 报告" in row.get("summary", ""),
                  row.get("summary", "")[:80])
            check("Quad 回执带分区产物",
                  any("units/root1/src/app.py" in str(a.get("path"))
                      for a in row.get("artifacts") or []),
                  str(row.get("artifacts")))
            # 同一 Topic 的多个 request_id：各自回执；后到请求也不能被旧
            # Topic 级 marker 吞掉，重复收口不能再新增行。
            from agent_stack.store import external_requests as REQ
            _external_topic(store, "multi-req")
            with REQ.locked(store) as index:
                REQ.add(index, request_id="mr-A", topic="multi-req",
                        goal="目标：multi-req", reply_to="chat:A")
                REQ.add(index, request_id="mr-B", topic="multi-req",
                        goal="目标：multi-req", reply_to="chat:B")
            first = DD.finalize_topic(store, "multi-req", collect=False)
            rows = O.list(topic="multi-req", limit=20)
            by_rid = {r["request_id"]: r for r in rows}
            check("多请求各自入箱", set(by_rid) == {"mr-A", "mr-B"}, str(rows))
            check("多请求 reply_to 正确",
                  by_rid["mr-A"]["reply_to"] == "chat:A"
                  and by_rid["mr-B"]["reply_to"] == "chat:B")
            check("主行是 A", first["request_id"] == "mr-A", first)
            DD.finalize_topic(store, "multi-req", collect=False)
            check("重复收口不新增回执", len(O.list(topic="multi-req")) == 2)

            with REQ.locked(store) as index:
                REQ.add(index, request_id="mr-C", topic="multi-req",
                        goal="目标：multi-req", reply_to="chat:C")
            DD.finalize_topic(store, "multi-req", collect=False)
            rows = O.list(topic="multi-req", limit=20)
            check("后到 request_id 不被旧 marker 吞掉",
                  {r["request_id"] for r in rows} == {"mr-A", "mr-B", "mr-C"})
            check("旧请求仍只有一条", len([r for r in rows if r["request_id"] == "mr-A"]) == 1)

            # 终态收口失败：pending 标记落盘，runner 对账入口自动补偿。
            _external_topic(store, "recover-demo")
            pending = store.dir("recover-demo") / "delivery-finalize-pending.json"
            marker = store.dir("recover-demo") / "delivery-finalized.json"
            with patch.object(DD, "_finalize_topic_locked",
                              side_effect=OSError("index unreadable")):
                raised = False
                try:
                    DD.finalize_topic(store, "recover-demo", collect=False)
                except OSError:
                    raised = True
            check("收口异常原样上抛", raised)
            check("失败后 pending 存在", pending.is_file())
            check("失败后 finalized 不存在", not marker.is_file())
            pending_data = json.loads(pending.read_text(encoding="utf-8"))
            check("pending attempts=1", pending_data.get("attempts") == 1,
                  str(pending_data))
            check("pending 记录错误", "index unreadable" in
                  str(pending_data.get("last_error") or ""))
            out = DD.retry_pending_finalize(store)
            check("补偿恢复 1 个", out.get("recovered") == 1, str(out))
            check("补偿成功清 pending", not pending.exists())
            check("补偿成功写 finalized", marker.is_file())
            recovered_rows = O.list(topic="recover-demo", limit=10)
            check("补偿后回执已投递",
                  len(recovered_rows) == 1
                  and recovered_rows[0].get("state") == O.DELIVERED,
                  str(recovered_rows))
            again_recover = DD.retry_pending_finalize(store)
            check("无 pending 时补偿为空",
                  again_recover.get("pending") == 0
                  and again_recover.get("recovered") == 0, str(again_recover))
            check("补偿不重复入箱", len(O.list(topic="recover-demo", limit=10)) == 1)

            # 收口 collect 失败必须 fail-closed：不能用上一版陈旧 manifest
            # 生成回执（把旧产物/旧完整性说成这一次的交付）。
            _external_topic(store, "collect-boom")
            store.ensure_workspace("collect-boom")
            stale = home / "deliverables" / "collect-boom"
            stale.mkdir(parents=True)
            (stale / "manifest.json").write_text(json.dumps({
                "dir": str(stale),
                "completeness": {"status": "complete", "complete": True},
                "files": [{"path": "old.txt", "bytes": 4, "sha256": "f" * 64}],
            }), encoding="utf-8")
            with patch.object(DLV, "collect", side_effect=RuntimeError("disk full")):
                raised = False
                try:
                    DD.finalize_topic(store, "collect-boom")
                except RuntimeError:
                    raised = True
            check("collect 失败上抛（fail-closed）", raised)
            check("collect 失败不入箱",
                  not O.list(topic="collect-boom", limit=10),
                  str(O.list(topic="collect-boom", limit=10)))
            check("collect 失败写 pending",
                  (store.dir("collect-boom")
                   / "delivery-finalize-pending.json").is_file())
            check("collect 失败不写 finalized",
                  not (store.dir("collect-boom")
                       / "delivery-finalized.json").exists())
            events = [json.loads(x) for x in
                      (store.dir("collect-boom") / "events.jsonl").read_text(
                          encoding="utf-8").splitlines() if x.strip()]
            check("collect 失败有事件",
                  any(e.get("event") == "delivery.collect_failed" for e in events))
            retried = DD.retry_pending_finalize(store)
            check("collect 失败后对账恢复",
                  retried.get("recovered") == 1
                  and not (store.dir("collect-boom")
                           / "delivery-finalize-pending.json").exists(),
                  str(retried))
            rows = O.list(topic="collect-boom", limit=10)
            check("恢复后入箱 1 条", len(rows) == 1, str(rows))
            check("恢复后回执如实为 partial/unknown",
                  rows[0].get("outcome") == "partial"
                  and (rows[0].get("completeness") or {}).get("status")
                  != "complete",
                  str(rows[0])[:300])
            check("恢复后回执不带陈旧产物",
                  not any("old.txt" in str(a.get("path"))
                          for a in rows[0].get("artifacts") or []),
                  str(rows[0].get("artifacts")))

            # 内部 Topic 不入回执箱，但关单收口（deliverables.collect）照跑：
            # Quad 内部 Topic 不经过 unit_runner 的显式收集，只靠这里收口。
            store.create("internal-collect", "内部收口目标",
                         tag_for("human", submitted_by="me"))
            store.ensure_workspace("internal-collect")
            (store.dir("internal-collect") / "workspace"
             / "ASSEMBLY-REPORT.md").write_text("# 内部报告\n", encoding="utf-8")
            store.set_phase("internal-collect", TopicPhase.CLOSED.value,
                            terminal_outcome="succeeded")
            check("内部 topic 仍不进回执箱",
                  DD.finalize_topic(store, "internal-collect") == {})
            check("内部 topic 已收口交付包",
                  (home / "deliverables" / "internal-collect"
                   / "manifest.json").is_file())
            check("内部 topic 无回执行",
                  not O.list(topic="internal-collect", limit=10))

            # 非终态 Topic 的陈旧 pending 直接清理，不误触发收口。
            store.create("recover-open", "运行中目标", tag_for("external",
                        submitted_by="tester", request_id="req-open",
                        reply_to="telegram:43"))
            open_pending = store.dir("recover-open") / "delivery-finalize-pending.json"
            open_pending.write_text(json.dumps({"collect": True, "attempts": 1}),
                                    encoding="utf-8")
            skipped = DD.retry_pending_finalize(store)
            check("非终态 pending 被跳过",
                  skipped.get("skipped") == 1
                  and skipped.get("recovered") == 0, str(skipped))
            check("非终态 pending 被清除", not open_pending.exists())
            check("非终态 topic 不被入箱", not O.list(topic="recover-open", limit=10))

            # ── 工作流 B：dispatch_one 透传 HTTP 分类与 Retry-After ──
            _external_topic(store, "rate-limit-dispatch")
            rate_row = O.enqueue(
                "rate-limit-dispatch", outcome="succeeded",
                request_id="req-rate-dispatch")

            class RateLimited(RuntimeError):
                status_code = 429
                headers = {"Retry-After": "12"}

            def rate_sink(_row):
                raise RateLimited("too many requests")

            rate_out = DD.dispatch_one(
                rate_row, store, sink=rate_sink, force=True)
            check("dispatch 把 429/Retry-After 写进行",
                  rate_out["state"] == O.QUEUED
                  and rate_out["last_error_category"] == O.ERROR_DELAYED
                  and float(rate_out.get("last_retry_after_s") or 0) == 12.0,
                  str(rate_out))
            rate_events = [json.loads(x) for x in
                           (store.dir("rate-limit-dispatch")
                            / "events.jsonl").read_text(
                                encoding="utf-8").splitlines() if x.strip()]
            check("delivery.retry 事件带分类和 Retry-After",
                  any(e.get("event") == "delivery.retry"
                      and e.get("error_category") == O.ERROR_DELAYED
                      and e.get("retry_after_s") == 12.0
                      for e in rate_events), str(rate_events[-3:]))

            _external_topic(store, "forbidden-dispatch")
            forbidden_row = O.enqueue(
                "forbidden-dispatch", outcome="succeeded",
                request_id="req-forbidden-dispatch")

            class Forbidden(RuntimeError):
                code = 403

            def forbidden_sink(_row):
                raise Forbidden("forbidden")

            forbidden_out = DD.dispatch_one(
                forbidden_row, store, sink=forbidden_sink, force=True)
            check("dispatch 把 403 立即记为不可重试死信",
                  forbidden_out["state"] == O.DEAD
                  and forbidden_out["last_error_category"]
                  == O.ERROR_NON_RETRYABLE, str(forbidden_out))
            forbidden_events = [json.loads(x) for x in
                                (store.dir("forbidden-dispatch")
                                 / "events.jsonl").read_text(
                                     encoding="utf-8").splitlines()
                                if x.strip()]
            check("delivery.dead 事件带不可重试分类",
                  any(e.get("event") == "delivery.dead"
                      and e.get("error_category")
                      == O.ERROR_NON_RETRYABLE
                      for e in forbidden_events),
                  str(forbidden_events[-3:]))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
