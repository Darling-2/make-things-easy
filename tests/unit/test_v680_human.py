#!/usr/bin/env python3
"""v6.80 人工干预闭环（flow/human_actions）的契约。

  [A] 编号稳定：短码只由 sig/内容派生，列表顺序/增删不改变它；
      编号、短码、序号、完整 sig 四种引用都能定位同一行；
  [B] resolve 后不再 pending、行不删（sig 去重语义不破）、重复 resolve
      返回 already；
  [C] snooze：时长解析（90m/24h/3d/纯数字）、挂起后隐藏、非法时长拒绝；
  [D] quarantine recover：恢复到账本记录阶段、写 topic 事件、重复调用
      already 幂等；legacy/无记录阶段 fail-closed 不假装；
  [E] retry：关联隔离 topic 时恢复并收口条目；无 topic/不在隔离区
      明确报错且条目保持未决；
  [F] 非法编号 fail-closed：不改账本；
  [G] 审计落账：每个动作（含失败/already）在 human-actions.jsonl
      留 {who,at,action,target,result}；
  [H] 控制台 _needs_human items 透出 id 与 actions（与 CLI 同源编号）。

数据全部在临时目录，不碰真 home。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test_v680_human：store 级联 import fcntl。真判定在设备上跑。")
    sys.exit(0)

from agent_stack.flow import human_actions as HA  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

NOW = datetime(2026, 12, 20, 12, 0, 0)


class HumanActionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.life = root / "life"
        self.life.mkdir(parents=True)
        self.store = TopicStore(root / "topics")
        self.ledger = self.life / "needs-human.jsonl"
        self.audit = self.life / "human-actions.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ── 夹具 ──────────────────────────────────────────────────────
    def _write(self, rows: list[dict]) -> None:
        self.ledger.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8")

    def _rows(self) -> list[dict]:
        return [json.loads(ln) for ln in
                self.ledger.read_text(encoding="utf-8").splitlines()
                if ln.strip()]

    def _audit_rows(self) -> list[dict]:
        if not self.audit.exists():
            return []
        return [json.loads(ln) for ln in
                self.audit.read_text(encoding="utf-8").splitlines()
                if ln.strip()]

    def _topic(self, name: str, **meta) -> None:
        d = self.store.dir(name)
        d.mkdir(parents=True, exist_ok=True)
        base = {"name": name, "goal": "目标", "phase": "quarantined",
                "engine_version": "quad_step_v1",
                "quarantine_reason": "自愈轮次用尽",
                "failed_at_phase": "running",
                "created_at": "2026-12-01 00:00:00",
                "updated_at": "2026-12-19 00:00:00"}
        base.update(meta)
        (d / "meta.json").write_text(
            json.dumps(base, ensure_ascii=False), encoding="utf-8")

    # [A] 编号稳定 + 多种引用定位
    def test_a_stable_ids_and_refs(self):
        rows = [
            {"sig": "a" * 12, "problem": "供应链 CRITICAL",
             "first_seen": "2026-12-01 00:00:00"},
            {"problem": "无 sig 的旧行", "topic": "",
             "first_seen": "2026-12-02 00:00:00"},
        ]
        self._write(rows)
        first = HA.list_pending(life=self.life, store=self.store, now=NOW)
        self.assertEqual(first["count"], 2)
        ids = [i["id"] for i in first["items"]]
        self.assertRegex(ids[0], r"^H1-[0-9a-f]{6}$")
        self.assertRegex(ids[1], r"^H2-[0-9a-f]{6}$")
        # 顺序翻转 + 插入已处置行：短码不变（序号会变，定位认短码）
        self._write([{"sig": "f" * 12, "problem": "已处置",
                      "resolved": {"by": "web"}}, rows[1], rows[0]])
        second = HA.list_pending(life=self.life, store=self.store, now=NOW)
        codes = {i["problem"]: i["code"] for i in second["items"]}
        self.assertEqual(codes["供应链 CRITICAL"], ids[0].split("-")[1])
        self.assertEqual(codes["无 sig 的旧行"], ids[1].split("-")[1])
        # 旧编号（序号已过期）仍按短码定位到同一行
        r = HA.resolve(ids[0], note="升级完成", life=self.life, now=NOW)
        self.assertTrue(r["ok"], r)
        # 完整 sig 也能定位（已处置 → already，证明找的是同一行）
        r2 = HA.resolve("a" * 12, life=self.life, now=NOW)
        self.assertEqual(r2["result"], "already")

    # [B] resolve 后不再 pending、行不删、幂等
    def test_b_resolve_hides_keeps_row_idempotent(self):
        self._write([{"sig": "b" * 12, "problem": "要人点头"}])
        item = HA.list_pending(life=self.life, now=NOW)["items"][0]
        self.assertEqual(item["actions"], ["resolve", "snooze"])
        r = HA.resolve(item["code"], note="已批准", life=self.life, now=NOW)
        self.assertTrue(r["ok"], r)
        pend = HA.list_pending(life=self.life, now=NOW)
        self.assertEqual(pend["count"], 0)
        self.assertEqual(pend["settled"], 1)
        rows = self._rows()
        self.assertEqual(len(rows), 1)               # 不删行
        self.assertEqual(rows[0]["sig"], "b" * 12)   # 去重键还在
        self.assertEqual(rows[0]["resolved"]["by"], "human")
        self.assertEqual(rows[0]["resolved"]["note"], "已批准")
        again = HA.resolve(item["id"], life=self.life, now=NOW)
        self.assertTrue(again["ok"])
        self.assertEqual(again["result"], "already")

    # [C] snooze
    def test_c_snooze(self):
        self.assertEqual(HA.parse_duration("90m").total_seconds(), 5400)
        self.assertEqual(HA.parse_duration("24h").total_seconds(), 86400)
        self.assertEqual(HA.parse_duration("3d").total_seconds(), 259200)
        self.assertEqual(HA.parse_duration("12").total_seconds(), 43200)
        # 超一周钳到 168h（与控制台口径一致）
        self.assertEqual(HA.parse_duration("30d").total_seconds(), 168 * 3600)
        for bad in ("", "abc", "0h", "-3d", "1w"):
            with self.assertRaises(ValueError):
                HA.parse_duration(bad)
        self._write([{"sig": "c" * 12, "problem": "先放放"}])
        item = HA.list_pending(life=self.life, now=NOW)["items"][0]
        r = HA.snooze(item["id"], "24h", life=self.life, now=NOW)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["snooze_until"], "2026-12-21 12:00")
        self.assertEqual(HA.list_pending(life=self.life, now=NOW)["count"], 0)
        # 到期回屏
        later = datetime(2026, 12, 22, 12, 0, 0)
        self.assertEqual(
            HA.list_pending(life=self.life, now=later)["count"], 1)
        bad = HA.snooze(item["id"], "1w", life=self.life, now=later)
        self.assertFalse(bad["ok"])

    # [D] quarantine recover + 幂等 + fail-closed
    def test_d_quarantine_recover_idempotent(self):
        self._topic("stuck-quad")
        quar = HA.list_quarantined(store=self.store)
        self.assertEqual(quar["count"], 1)
        q = quar["items"][0]
        self.assertRegex(q["id"], r"^Q1-[0-9a-f]{6}$")
        self.assertTrue(q["recoverable"])
        self.assertEqual(q["recover_to"], "running")
        self.assertEqual(q["actions"], ["recover"])
        r = HA.recover(q["id"], life=self.life, store=self.store, now=NOW)
        self.assertTrue(r["ok"], r)
        t = self.store.load("stuck-quad")
        self.assertEqual(t.phase, "running")
        self.assertEqual(t.quarantine_reason, "")
        events = [json.loads(ln) for ln in
                  (self.store.dir("stuck-quad") / "events.jsonl")
                  .read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertIn("topic.human_recovered",
                      [e.get("event") for e in events])
        # 重复调用（编号与 topic 名两种引用）→ already，不重复转移
        for ref in (q["id"], "stuck-quad"):
            again = HA.recover(ref, life=self.life, store=self.store, now=NOW)
            self.assertTrue(again["ok"], again)
            self.assertEqual(again["result"], "already")
        self.assertEqual(self.store.load("stuck-quad").phase, "running")

    def test_d2_recover_fail_closed(self):
        # legacy 引擎：明确拒绝，不假装恢复
        self._topic("stuck-legacy", engine_version="")
        r = HA.recover("stuck-legacy", life=self.life, store=self.store,
                       now=NOW)
        self.assertFalse(r["ok"])
        self.assertIn("legacy", r["why"])
        self.assertEqual(self.store.load("stuck-legacy").phase, "quarantined")
        # 账本没记恢复阶段：拒绝猜；显式 --phase 可恢复
        self._topic("stuck-nophase", failed_at_phase="")
        r2 = HA.recover("stuck-nophase", life=self.life, store=self.store,
                        now=NOW)
        self.assertFalse(r2["ok"])
        self.assertIn("--phase", r2["why"])
        r3 = HA.recover("stuck-nophase", phase="running", life=self.life,
                        store=self.store, now=NOW)
        self.assertTrue(r3["ok"], r3)
        # 非法阶段拒绝
        self._topic("stuck-badphase")
        r4 = HA.recover("stuck-badphase", phase="closed", life=self.life,
                        store=self.store, now=NOW)
        self.assertFalse(r4["ok"])
        # 从未隔离的 topic：不冒充恢复成功
        self._topic("fine", phase="running")
        r5 = HA.recover("fine", life=self.life, store=self.store, now=NOW)
        self.assertFalse(r5["ok"])

    # [E] retry 映射
    def test_e_retry_maps_to_recover(self):
        self._topic("stuck-quad")
        self._write([{"sig": "d" * 12, "problem": "隔离待救",
                      "topic": "stuck-quad"}])
        item = HA.list_pending(life=self.life, store=self.store,
                               now=NOW)["items"][0]
        self.assertIn("retry", item["actions"])
        r = HA.retry(item["id"], life=self.life, store=self.store, now=NOW)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.store.load("stuck-quad").phase, "running")
        self.assertEqual(HA.list_pending(life=self.life, now=NOW)["count"], 0)
        self.assertIn("retry", self._rows()[0]["resolved"]["note"])

    def test_e2_retry_unmappable_errors(self):
        self._write([
            {"sig": "e" * 12, "problem": "纯决策，无 topic"},
            {"sig": "1" * 12, "problem": "topic 在跑", "topic": "fine"},
        ])
        self._topic("fine", phase="running")
        items = HA.list_pending(life=self.life, store=self.store,
                                now=NOW)["items"]
        for it in items:
            self.assertNotIn("retry", it["actions"])
            r = HA.retry(it["id"], life=self.life, store=self.store, now=NOW)
            self.assertFalse(r["ok"], r)
        # 条目保持未决，不假装重试过
        self.assertEqual(HA.list_pending(life=self.life, now=NOW)["count"], 2)

    # [F] 非法编号 fail-closed
    def test_f_illegal_ref_fail_closed(self):
        self._write([{"sig": "a" * 12, "problem": "别动我"}])
        before = self.ledger.read_text(encoding="utf-8")
        for ref in ("H99-zzzzzz", "H1-000000", "99", "", "../etc",
                    "不存在的编号"):
            for fn in (lambda r: HA.resolve(r, life=self.life, now=NOW),
                       lambda r: HA.snooze(r, "24h", life=self.life, now=NOW),
                       lambda r: HA.retry(r, life=self.life,
                                          store=self.store, now=NOW),
                       lambda r: HA.recover(r, life=self.life,
                                            store=self.store, now=NOW)):
                out = fn(ref)
                self.assertFalse(out["ok"], (ref, out))
        self.assertEqual(self.ledger.read_text(encoding="utf-8"), before)

    # [G] 审计落账（成功/失败/already 全留痕）
    def test_g_audit_ledger(self):
        self._topic("stuck-quad")
        self._write([{"sig": "a" * 12, "problem": "x"}])
        item = HA.list_pending(life=self.life, now=NOW)["items"][0]
        HA.resolve(item["id"], life=self.life, now=NOW)
        HA.resolve(item["id"], life=self.life, now=NOW)          # already
        HA.resolve("H9-000000", life=self.life, now=NOW)        # error
        HA.recover("stuck-quad", life=self.life, store=self.store, now=NOW)
        HA.recover("stuck-quad", life=self.life, store=self.store, now=NOW)
        rows = self._audit_rows()
        self.assertEqual(
            [(r["action"], r["result"]) for r in rows],
            [("resolve", "ok"), ("resolve", "already"),
             ("resolve", "error"), ("recover", "ok"),
             ("recover", "already")])
        for r in rows:
            self.assertEqual(r["who"], "human")
            self.assertTrue(r["at"])
            self.assertTrue(r["target"])

    # [H] 控制台透出 id/actions
    def test_h_console_items_have_id_and_actions(self):
        from agent_stack.apps import console as CON
        old = {k: os.environ.get(k)
               for k in ("AGENT_STACK_LIFE_DIR", "AGENT_STACK_TOPICS")}
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.life)
        os.environ["AGENT_STACK_TOPICS"] = str(self.store.root)
        try:
            self._topic("stuck-quad")
            self._write([
                {"sig": "a" * 12, "problem": "普通待办"},
                {"sig": "b" * 12, "problem": "隔离待救",
                 "topic": "stuck-quad"},
            ])
            nh = CON._needs_human()
            self.assertEqual(nh["count"], 2)
            by_problem = {i["problem"]: i for i in nh["items"]}
            plain = by_problem["普通待办"]
            self.assertRegex(plain["id"], r"^H1-[0-9a-f]{6}$")
            self.assertEqual(plain["actions"], ["resolve", "snooze"])
            stuck = by_problem["隔离待救"]
            self.assertRegex(stuck["id"], r"^H2-[0-9a-f]{6}$")
            self.assertIn("retry", stuck["actions"])
            # 与 CLI 同源：同一行同一编号
            cli = HA.list_pending(life=self.life, store=self.store)["items"]
            self.assertEqual([i["id"] for i in cli],
                             [plain["id"], stuck["id"]])
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    # [I] 控制台动作面与 CLI 同源：按稳定编号 nh_do resolve/snooze/retry
    def test_i_console_nh_do_by_id(self):
        from agent_stack.apps import console as CON
        old = {k: os.environ.get(k)
               for k in ("AGENT_STACK_LIFE_DIR", "AGENT_STACK_TOPICS")}
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.life)
        os.environ["AGENT_STACK_TOPICS"] = str(self.store.root)
        try:
            self._write([{"sig": "a" * 12, "problem": "待处理"}])
            iid = CON._needs_human()["items"][0]["id"]
            r = CON.action({"action": "nh_do", "op": "resolve", "id": iid,
                            "note": "web ok"}, who="web")
            self.assertTrue(r["ok"], r)
            self.assertEqual(CON._needs_human()["count"], 0)
            self.assertTrue(any(x.get("action") == "resolve"
                                and x.get("result") == "ok"
                                for x in self._audit_rows()))
            # snooze by id
            self._write([{"sig": "b" * 12, "problem": "挂起"}])
            iid2 = CON._needs_human()["items"][0]["id"]
            r2 = CON.action({"action": "nh_do", "op": "snooze", "id": iid2,
                             "hours": 24}, who="web")
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(CON._needs_human()["count"], 0)
            # retry by id：隔离 topic 恢复并把条目收口
            self._topic("stuck-quad")
            self._write([{"sig": "c" * 12, "problem": "隔离待救",
                          "topic": "stuck-quad"}])
            iid3 = CON._needs_human()["items"][0]["id"]
            r3 = CON.action({"action": "nh_do", "op": "retry", "id": iid3},
                            who="web")
            self.assertTrue(r3["ok"], r3)
            self.assertEqual(self.store.load("stuck-quad").phase, "running")
            # 未知 op fail-closed
            r4 = CON.action({"action": "nh_do", "op": "boom", "id": iid3},
                            who="web")
            self.assertFalse(r4["ok"])
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


    # [J] 控制台 recover 与旧 sig 别名单轨：都走 human_actions+审计
    def test_j_console_recover_alias_and_topic_retry(self):
        from agent_stack.apps import console as CON
        old = {k: os.environ.get(k)
               for k in ("AGENT_STACK_LIFE_DIR", "AGENT_STACK_TOPICS")}
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.life)
        os.environ["AGENT_STACK_TOPICS"] = str(self.store.root)
        try:
            self._topic("stuck-quad")
            r = CON.action({"action": "nh_do", "op": "recover",
                            "id": "stuck-quad"}, who="web")
            self.assertTrue(r["ok"], r)
            self.assertEqual(self.store.load("stuck-quad").phase, "running")
            # sig 作 nh_do id：审计留痕、重复 already；旧 sig 别名
            # 保留兼容且同走 human_actions 审计链（非绕账直改）
            self._write([{"sig": "d" * 12, "problem": "旧客户端"}])
            r2 = CON.action({"action": "nh_do", "op": "resolve",
                             "id": "d" * 12, "note": "ok"}, who="web")
            self.assertTrue(r2["ok"], r2)
            r3 = CON.action({"action": "nh_do", "op": "resolve",
                             "id": "d" * 12}, who="web")
            alias = CON.action(
                {"action": "nh_resolve", "sig": "d" * 12}, who="web")
            self.assertTrue(alias["ok"], alias)
            self.assertEqual(alias.get("result"), "already", alias)
            self.assertEqual(r3.get("result"), "already", r3)
            # nh_snooze 别名同样可用且审计 actor 为服务端身份
            self._write([{"sig": "e" * 12, "problem": "旧客户端挂起"}])
            alias2 = CON.action(
                {"action": "nh_snooze", "sig": "e" * 12, "hours": 24},
                who="web")
            self.assertTrue(alias2["ok"], alias2)
            self.assertEqual(alias2.get("what"), "snoozed", alias2)
            self.assertEqual(CON._needs_human()["count"], 0)
            self.assertTrue(any(x.get("action") == "resolve"
                                and x.get("who") == "dashboard-token"
                                for x in self._audit_rows()))
            self.assertTrue(any(x.get("action") == "snooze"
                                and x.get("who") == "dashboard-token"
                                for x in self._audit_rows()))
            # 隔离放回走 nh_do recover（console retry op 已删：与
            # recover 重复且非隔离恒拒绝，是死 API）
            self._topic("stuck-again")
            self.assertFalse(CON.action(
                {"action": "retry", "topic": "stuck-again"},
                who="web")["ok"])
            r4 = CON.action({"action": "nh_do", "op": "recover",
                             "id": "stuck-again"}, who="web")
            self.assertTrue(r4["ok"], r4)
            self.assertEqual(self.store.load("stuck-again").phase,
                             "running")
            # 非 dict 账本行不拖垮 _needs_human
            with self.ledger.open("a", encoding="utf-8") as fh:
                fh.write('["not", "a", "dict"]\n')
            self.assertEqual(CON._needs_human()["count"], 0)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
