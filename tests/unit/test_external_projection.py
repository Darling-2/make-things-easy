#!/usr/bin/env python3
"""外部接入：Quad 树投影、回执 API、提交回执关联。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.gateways import external as E  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
            os.environ["AGENT_STACK_DELIVERABLES"] = str(home / "deliverables")
            os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(home / "outbox")
            os.environ["AGENT_STACK_QUEUE"] = str(home / "queue")
            store = TopicStore(home / "topics")

            # 一个 Quad Topic：真实 Unit 树
            store.create("quad-demo", "做一个演示", tag_for(
                "external", submitted_by="tester", request_id="r-quad",
                reply_to="telegram:7"))
            store.set_phase("quad-demo", TopicPhase.RUNNING.value,
                            engine_version="quad_step_v1", unit_id="root1",
                            root_topic_id="root1", total_units=1)
            QuadStore(store, "quad-demo").init_root("root1", "做一个演示",
                                                   {"root_goal": "做一个演示"})

            rows = E.topics(store=store)["topics"]
            row = next(x for x in rows if x["name"] == "quad-demo")
            check("topics 标 engine", row["engine"] == "quad_step_v1", str(row))
            check("topics 带 request_id", row["request_id"] == "r-quad")
            check("topics 带 reply_to", row["reply_to"] == "telegram:7")
            check("topics 带 total_units", row["total_units"] == 1)

            tree = E.tree("quad-demo", store=store)
            check("tree ok", tree.get("ok") is True, str(tree))
            check("tree engine", tree.get("engine") == "quad_step_v1")
            check("tree root", tree.get("root") == "root1")
            check("tree 根节点", tree.get("tree", {}).get("unit_id") == "root1")
            check("tree 节点目标", "演示" in tree.get("tree", {}).get("goal", ""))

            ws = E.workstreams("quad-demo", store=store)
            check("workstreams 带 tree", ws.get("tree", {}).get("unit_id") == "root1")

            legacy = E.tree("legacy-demo", store=store)
            check("不存在 topic 报错", legacy.get("ok") is False)

            # 外部提交：回执关联落到 tag
            r = E.submit("做一个带回执的任务", submitted_by="tester",
                         request_id="r-1", reply_to="wecom:alice", store=store)
            check("提交成功", r.ok is True, str(r.to_dict()))
            t = store.load(r.topic)
            check("提交 origin=external", t.tag.origin == "external")
            check("提交 request_id", t.tag.request_id == "r-1")
            check("提交 reply_to", t.tag.reply_to == "wecom:alice")
            check("提交建了根 Unit", bool(t.root_topic_id))

            deliveries = E.deliveries(reply_to="wecom:alice")
            check("回执 API 可用", deliveries.get("ok") is True)
            check("空回执", deliveries.get("count") == 0)
            check("回执统计", "queued" in deliveries.get("stats", {}))

            bad = E.delivery_ack("not-an-id")
            check("非法回执 id 被拒", bad.get("ok") is False, str(bad))

            status = E.status(store=store)
            check("status 带回执统计", "deliveries" in status)
            check("status 外部额度", "external" in status)
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
