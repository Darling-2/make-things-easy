#!/usr/bin/env python3
"""外部回执箱：幂等入队、退避、投递、确认、清理。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.store import delivery_outbox as O  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "outbox")
            row = O.enqueue(
                "topic-a", outcome="succeeded", request_id="req-1",
                reply_to="telegram:42", summary="交付完成",
                artifacts=[{"path": "a.txt", "bytes": 3, "sha256": "abc"}])
            check("id 为 16 位", len(row["id"]) == 16, row["id"])
            check("初始状态 queued", row["state"] == O.QUEUED)
            check("初始 attempts=0", row["attempts"] == 0)

            again = O.enqueue(
                "topic-a", outcome="succeeded", request_id="req-1",
                reply_to="telegram:42", summary="重复提交")
            check("重复入队幂等", again["id"] == row["id"])
            check("重复入队不改摘要", again["summary"] == "交付完成")
            check("列表只有一行", len(O.list()) == 1)
            check("due 包含新行", [x["id"] for x in O.due()] == [row["id"]])

            def lease(item: str) -> str:
                claimed = O.claim(item, owner="unit-test", ttl_s=60)
                check("先取得发送租约", claimed is not None)
                return str(claimed["delivery_lease"]["token"])

            attempted = O.mark_attempt(
                row["id"], "boom", backoff_s=60,
                lease_token=lease(row["id"]))
            check("attempts=1", attempted["attempts"] == 1)
            check("仍为 queued", attempted["state"] == O.QUEUED)
            check("退避后不在 due", O.due() == [])
            check("next_attempt 在未来",
                  float(attempted["next_attempt_ts"]) > time.time() + 30)

            delivered = O.mark_delivered(
                row["id"], evidence="sent", lease_token=lease(row["id"]))
            check("delivered 状态", delivered["state"] == O.DELIVERED)
            check("delivered_at 有值", bool(delivered["delivered_at"]))
            check("last_error 清空", delivered["last_error"] == "")

            acked = O.ack(row["id"], by="telegram")
            check("acked 状态", acked["state"] == O.ACKED)
            check("ack 记录确认人", acked["acked_by"] == "telegram")
            try:
                O.ack(row["id"])
                raise AssertionError("重复 ack 应被拒绝")
            except ValueError:
                pass

            sent = O.save_sent(delivered)
            check("sent 副本存在", sent.is_file(), str(sent))

            stats = O.stats()
            check("统计 acked=1", stats["acked"] == 1, str(stats))

            dead = O.enqueue("topic-b", outcome="failed", max_attempts=2)
            O.mark_attempt(dead["id"], "e1", backoff_s=0,
                           lease_token=lease(dead["id"]))
            dead = O.mark_attempt(dead["id"], "e2", backoff_s=0,
                                  lease_token=lease(dead["id"]))
            check("超过上限转 dead", dead["state"] == O.DEAD, str(dead))
            check("dead 保留最后错误", dead["last_error"] == "e2")

            removed = O.prune(days=0)
            check("prune 不清理新行", removed == 0, str(removed))
            for item in (row["id"], dead["id"]):
                aged = O.load(item)
                aged["created_ts"] = time.time() - 86400 * 2
                O._atomic(O.root() / "rows" / f"{item}.json", aged)
            removed = O.prune(days=1)
            check("prune 清理过期 acked/dead", removed == 2, str(removed))
            check("prune 后仅剩 queued", len(O.list()) == 0)
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
