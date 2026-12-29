#!/usr/bin/env python3
"""外部回执箱：幂等入队、退避、投递、确认、清理。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from email.utils import formatdate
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

            def lease(item: str, *, force: bool = False) -> str:
                claimed = O.claim(item, owner="unit-test", ttl_s=60,
                                  force=force)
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

            check("退避未到 claim 被拒绝（不绕退避）",
                  O.claim(row["id"], owner="unit-test") is None)
            delivered = O.mark_delivered(
                row["id"], evidence="sent",
                lease_token=lease(row["id"], force=True))
            check("delivered 状态", delivered["state"] == O.DELIVERED)
            check("delivered_at 有值", bool(delivered["delivered_at"]))
            check("last_error 清空", delivered["last_error"] == "")

            acked = O.ack(row["id"], by="telegram")
            check("acked 状态", acked["state"] == O.ACKED)
            check("ack 记录确认人", acked["acked_by"] == "telegram")
            try:
                O.ack(row["id"])
                raise AssertionError("重复 ack 应被拒绝")
            except ValueError:  # noqa: swallow（预期拒绝：异常即断言通过）
                pass

            sent = O.save_sent(delivered)
            check("sent 副本存在", sent.is_file(), str(sent))

            stats = O.stats()
            check("统计 acked=1", stats["acked"] == 1, str(stats))

            dead = O.enqueue("topic-b", outcome="failed", max_attempts=2)
            O.mark_attempt(dead["id"], "e1", backoff_s=0,
                           lease_token=lease(dead["id"]))
            dead = O.mark_attempt(dead["id"], "e2", backoff_s=0,
                                  lease_token=lease(dead["id"], force=True))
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

            # ── 租约收紧负向 ──────────────────────────────────
            # claim 即计 attempt：claim 后崩溃（不落账）重投也消耗
            # 配额，毒行 attempts 单调增长终会 dead，不热重试永生。
            poison = O.enqueue("topic-poison", outcome="failed",
                               max_attempts=2)
            c1 = O.claim(poison["id"], owner="w1", ttl_s=5)
            check("claim 预增 attempts", c1["attempts"] == 1, str(c1))
            # 模拟崩溃：租约过期后另一 worker 接管再崩溃
            aged = O.load(poison["id"])
            aged["delivery_lease"]["until_ts"] = time.time() - 1
            O._atomic(O.root() / "rows" / f"{poison['id']}.json", aged)
            c2 = O.claim(poison["id"], owner="w2", ttl_s=5)
            check("崩溃重投 attempts 继续增长", c2["attempts"] == 2, str(c2))
            aged = O.load(poison["id"])
            aged["delivery_lease"]["until_ts"] = time.time() - 1
            O._atomic(O.root() / "rows" / f"{poison['id']}.json", aged)
            check("attempts 达上限后 claim 转 dead 不再多发",
                  O.claim(poison["id"], owner="w3") is None
                  and O.load(poison["id"])["state"] == O.DEAD)

            # release_claim 退回预增（确认未发送不消耗配额）
            rel = O.enqueue("topic-rel", outcome="succeeded")
            token = lease(rel["id"])
            check("claim 后 attempts=1", O.load(rel["id"])["attempts"] == 1)
            O.release_claim(rel["id"], token)
            check("release 退回 attempts 且可再 claim",
                  O.load(rel["id"])["attempts"] == 0
                  and O.claim(rel["id"], owner="w") is not None)

            # mark_dead 必须持租约 token
            md = O.enqueue("topic-md", outcome="failed")
            try:
                O.mark_dead(md["id"], "人工处置")
                raise AssertionError("mark_dead 无 token 应被拒绝")
            except ValueError:  # noqa: swallow（预期拒绝：异常即断言通过）
                pass
            check("mark_dead 无 token 拒绝且状态不变",
                  O.load(md["id"])["state"] == O.QUEUED)
            md_token = lease(md["id"])
            try:
                O.mark_dead(md["id"], "人工处置", lease_token="wrong")
                raise AssertionError("mark_dead 错 token 应被拒绝")
            except ValueError:  # noqa: swallow（预期拒绝：异常即断言通过）
                pass
            check("mark_dead 持有效 token 生效",
                  O.mark_dead(md["id"], "人工处置",
                              lease_token=md_token)["state"] == O.DEAD)

            # 同 id 异 payload 报错，不静默覆盖
            pf = O.enqueue("topic-pf", outcome="succeeded",
                           request_id="r1", reply_to="telegram:1")
            try:
                O.enqueue("topic-pf", outcome="succeeded",
                          request_id="r1", reply_to="telegram:2")
                raise AssertionError("同 id 异 reply_to 应报错")
            except ValueError:  # noqa: swallow（预期拒绝：异常即断言通过）
                pass
            check("同 id 异 payload 报错且原行不变",
                  O.load(pf["id"])["reply_to"] == "telegram:1")

            # 坏行隔离不毒全队：类型损坏行进 quarantine + 墓碑，
            # 其余行照常 list/due/stats。造坏行必须直写文件：
            # _atomic 现走 serde 写时校验，坏字段落盘前就被打回
            # （那是写路径的正确行为，不能用它造磁盘坏行）。
            def write_bad_row(item: str, row: dict) -> None:
                (O.root() / "rows" / f"{item}.json").write_text(
                    json.dumps(row, ensure_ascii=False),
                    encoding="utf-8")

            bad = O.enqueue("topic-bad", outcome="failed")
            bad_row = O.load(bad["id"])
            bad_row["attempts"] = "not-a-number"
            write_bad_row(bad["id"], bad_row)
            good = O.enqueue("topic-good", outcome="succeeded")
            listed = {r["id"] for r in O.list(limit=100)}
            check("坏行不毒全队扫描",
                  good["id"] in listed and bad["id"] not in listed
                  and O.stats()["total"] == len(listed),
                  f"{listed}")
            qdir = O.root() / "rows" / "quarantine"
            check("坏行进 quarantine 并留墓碑",
                  (qdir / f"{bad['id']}.tombstone.json").is_file()
                  and list(qdir.glob(f"{bad['id']}.corrupt-*.json"))
                  and not (O.root() / "rows" / f"{bad['id']}.json").exists())

            # 已 delivered 行损坏后重 enqueue 不复活
            dv = O.enqueue("topic-dv", outcome="succeeded", request_id="r9")
            O.mark_delivered(dv["id"], lease_token=lease(dv["id"]))
            dv_row = O.load(dv["id"])
            dv_row["created_ts"] = "损坏"
            write_bad_row(dv["id"], dv_row)
            again_dv = O.enqueue("topic-dv", outcome="succeeded",
                                 request_id="r9")
            check("delivered 坏行重 enqueue 不复活 queued",
                  again_dv["state"] == O.DELIVERED
                  and again_dv.get("quarantined") is True,
                  str(again_dv))

            # ── sending 中间态 + 崩溃重投重复标记 ──────────────
            crash = O.enqueue("topic-crash", outcome="succeeded")
            c_claim = O.claim(crash["id"], owner="w1", ttl_s=5)
            check("claim 进入 sending 中间态",
                  c_claim["state"] == O.SENDING, str(c_claim))
            check("有效租约的 sending 不在 due、不可被抢",
                  crash["id"] not in [x["id"] for x in O.due()]
                  and O.claim(crash["id"], owner="w2") is None)
            aged_c = O.load(crash["id"])
            aged_c["delivery_lease"]["until_ts"] = time.time() - 1
            O._atomic(O.root() / "rows" / f"{crash['id']}.json", aged_c)
            check("租约过期的 sending 进入 due（崩溃恢复候选）",
                  crash["id"] in [x["id"] for x in O.due()],
                  str([x["id"] for x in O.due()]))
            c_re = O.claim(crash["id"], owner="w2", ttl_s=60)
            check("崩溃重投打 duplicate_risk/recovered_claims/notice",
                  c_re is not None and c_re.get("duplicate_risk") is True
                  and c_re.get("recovered_claims") == 1
                  and bool(c_re.get("duplicate_notice")), str(c_re))
            failed_again = O.mark_attempt(
                crash["id"], "again", backoff_s=0,
                lease_token=c_re["delivery_lease"]["token"])
            check("失败回 queued 但保留 duplicate_risk（结果未知仍可能重复）",
                  failed_again["state"] == O.QUEUED
                  and failed_again.get("duplicate_risk") is True,
                  str(failed_again))
            delivered_c = O.mark_delivered(
                crash["id"], evidence="sent",
                lease_token=lease(crash["id"], force=True))
            check("恢复后成功投递保留 duplicate_risk 供外部去重",
                  delivered_c["state"] == O.DELIVERED
                  and delivered_c.get("duplicate_risk") is True
                  and delivered_c.get("recovered_claims") == 1,
                  str(delivered_c))
            rel2 = O.enqueue("topic-rel2", outcome="succeeded")
            t2 = lease(rel2["id"])
            check("claim 后为 sending",
                  O.load(rel2["id"])["state"] == O.SENDING)
            O.release_claim(rel2["id"], t2)
            check("release 从 sending 退回 queued 且 attempts=0",
                  O.load(rel2["id"])["state"] == O.QUEUED
                  and O.load(rel2["id"])["attempts"] == 0)

            # ── 死信查询与重放 ──────────────────────────────────
            dr = O.enqueue("topic-dr", outcome="failed", max_attempts=1)
            O.mark_attempt(dr["id"], "dr-boom1", backoff_s=0,
                           lease_token=lease(dr["id"]))
            dr = O.load(dr["id"])
            check("max_attempts=1 失败即 dead", dr["state"] == O.DEAD
                  and bool(dr.get("dead_at")), str(dr))
            check("dead_letters 列出死信",
                  dr["id"] in [x["id"] for x in O.dead_letters()])
            red = O.redrive(dr["id"])
            check("redrive：回 queued 且保留 attempts 历史",
                  red["state"] == O.QUEUED and red["attempts"] == 1
                  and red["max_attempts"] == 2 and red["redrive_count"] == 1
                  and float(red["next_attempt_ts"]) == 0.0, str(red))
            check("redrive 后不在死信列表",
                  dr["id"] not in [x["id"] for x in O.dead_letters()])
            c_red = O.claim(dr["id"], owner="w-red", ttl_s=30)
            check("redrive 后可立即 claim 且 attempts 继续递增",
                  c_red is not None and c_red["attempts"] == 2, str(c_red))
            failed_red = O.mark_attempt(
                dr["id"], "dr-boom2", backoff_s=0,
                lease_token=c_red["delivery_lease"]["token"])
            check("重放后再次失败回到 dead", failed_red["state"] == O.DEAD,
                  str(failed_red))
            ok_row = O.enqueue("topic-ok", outcome="succeeded")
            try:
                O.redrive(ok_row["id"])
                raise AssertionError("queued 行 redrive 应被拒绝")
            except ValueError:  # noqa: swallow（预期拒绝：异常即断言通过）
                pass

            # ── 自动退避 jitter ────────────────────────────────
            from unittest import mock as _mock
            jr = O.enqueue("topic-jit", outcome="failed", max_attempts=5)
            tok = lease(jr["id"])
            with _mock.patch.object(O.random, "uniform",
                                    side_effect=lambda a, b: 0.75):
                low = O.mark_attempt(jr["id"], "e", lease_token=tok)
            delay_low = float(low["next_attempt_ts"]) - time.time()
            check("自动退避保留下界 60*0.75≈45s（±25% jitter）",
                  42 <= delay_low <= 48, str(delay_low))
            tok = lease(jr["id"], force=True)
            with _mock.patch.object(O.random, "uniform",
                                    side_effect=lambda a, b: 1.25):
                high = O.mark_attempt(jr["id"], "e", lease_token=tok)
            delay_high = float(high["next_attempt_ts"]) - time.time()
            check("第 2 次自动退避上界 120*1.25≈150s",
                  145 <= delay_high <= 155, str(delay_high))
            tok = lease(jr["id"], force=True)
            fixed = O.mark_attempt(jr["id"], "e", backoff_s=60,
                                   lease_token=tok)
            delay_fixed = float(fixed["next_attempt_ts"]) - time.time()
            check("显式 backoff_s 不叠加 jitter", 58 <= delay_fixed <= 61,
                  str(delay_fixed))

            # ── 工作流 B：错误分类 / Retry-After / 时钟跳变 / 死信指标 ──
            check("Retry-After 数字秒解析",
                  O.parse_retry_after("42") == 42.0
                  and O.parse_retry_after(42.5) == 42.5)
            future_http_date = formatdate(time.time() + 120, usegmt=True)
            parsed_date = O.parse_retry_after(
                future_http_date, now=time.time())
            check("Retry-After HTTP-date 解析为非负秒",
                  parsed_date is not None and 110 <= parsed_date <= 125,
                  str(parsed_date))
            check("非法/过去 Retry-After 归一为 None 或 0",
                  O.parse_retry_after("not-a-date") is None
                  and O.parse_retry_after("-5", now=time.time()) == 0.0)

            rate = O.classify_delivery_error(
                status_code=429, headers={"Retry-After": "30"})
            check("429+Retry-After 分类为 delayed",
                  rate["category"] == O.ERROR_DELAYED
                  and rate["retry_after_s"] == 30.0
                  and rate["status_code"] == 429, str(rate))
            forbidden = O.classify_delivery_error(status_code=403)
            check("403 分类为 non_retryable",
                  forbidden["category"] == O.ERROR_NON_RETRYABLE
                  and forbidden["retry_after_s"] is None)
            upstream = O.classify_delivery_error(status_code=503)
            check("503 分类为 retryable",
                  upstream["category"] == O.ERROR_RETRYABLE)

            class RateLimitError(RuntimeError):
                status_code = 429
                headers = {"Retry-After": "7"}

            from_error = O.classify_delivery_error(RateLimitError("slow"))
            check("异常对象状态码/头可分类",
                  from_error["category"] == O.ERROR_DELAYED
                  and from_error["retry_after_s"] == 7.0, str(from_error))

            O.detect_wall_clock_jump(
                reset=True, now=1000.0, monotonic_now=100.0)
            first_jump = O.detect_wall_clock_jump(
                now=1000.0, monotonic_now=100.0)
            second_jump = O.detect_wall_clock_jump(
                now=1600.0, monotonic_now=101.0)
            check("首次采样不判跳变，第二次墙钟前进 600s/单调 1s 命中",
                  first_jump["detected"] is False
                  and second_jump["detected"] is True
                  and second_jump["drift_s"] == 599.0
                  and second_jump["count"] == 1, str(second_jump))
            clock_row = O.enqueue("topic-clock", outcome="failed")
            claimed_clock = O.claim(clock_row["id"], owner="clock-test")
            check("时钟跳变只留痕到行，不改变 claim 状态机",
                  claimed_clock is not None
                  and claimed_clock["state"] == O.SENDING
                  and claimed_clock.get("clock_jump_count") == 1
                  and bool(claimed_clock.get("last_clock_jump_at")),
                  str(claimed_clock))

            non_retry = O.enqueue("topic-4xx", outcome="failed",
                                  max_attempts=8)
            token_4xx = O.claim(non_retry["id"], owner="err-test")
            non_retry = O.mark_attempt(
                non_retry["id"], "forbidden",
                lease_token=token_4xx["delivery_lease"]["token"],
                status_code=403)
            check("不可重试错误立即 dead 且记录分类/时间戳",
                  non_retry["state"] == O.DEAD
                  and non_retry["last_error_category"]
                  == O.ERROR_NON_RETRYABLE
                  and bool(non_retry.get("dead_ts")), str(non_retry))

            delayed = O.enqueue("topic-429", outcome="failed",
                                max_attempts=8)
            token_429 = O.claim(delayed["id"], owner="err-test")
            before_delay = time.time()
            delayed = O.mark_attempt(
                delayed["id"], "rate limited",
                lease_token=token_429["delivery_lease"]["token"],
                status_code=429, headers={"Retry-After": "45"})
            check("延迟错误保留 queued、分类和 Retry-After 退避下限",
                  delayed["state"] == O.QUEUED
                  and delayed["last_error_category"] == O.ERROR_DELAYED
                  and delayed["last_retry_after_s"] == 45.0
                  and float(delayed["next_attempt_ts"])
                  >= before_delay + 44, str(delayed))

            metrics = O.dead_letter_metrics()
            check("dead-letter 指标含分类/年龄/时钟",
                  metrics["dead_letters"] >= 1
                  and metrics["dead_by_error_category"].get(
                      O.ERROR_NON_RETRYABLE) >= 1
                  and metrics["oldest_dead_age_s"] is not None
                  and metrics["clock_jumps"] >= 1, str(metrics))
            stats = O.stats()
            check("stats 合并 dead-letter 与时钟指标",
                  stats["dead_by_error_category"]
                  == metrics["dead_by_error_category"]
                  and "clock_jumps" in stats, str(stats))

            recovered = O.enqueue("topic-recover", outcome="succeeded")
            token_ok = O.claim(recovered["id"], owner="err-test")
            recovered = O.mark_delivered(
                recovered["id"], evidence="ok",
                lease_token=token_ok["delivery_lease"]["token"])
            check("成功后清空错误分类和 Retry-After",
                  recovered["last_error_category"] == ""
                  and "last_retry_after_s" not in recovered,
                  str(recovered))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
