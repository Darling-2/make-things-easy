#!/usr/bin/env python3
"""swarm 复用第十批：store/outbox.py 审批包 typed 迁移。

评估结论：每项一文件、信封字段固定，适合带内标记迁移；``action``
是任意外部动作 payload，只校验 dict 形状，内容由 action_sha256
规范哈希绑定。钉住的语义（新闸门配负向测试，AGENTS.md §7.4）：
  * 新写带 ``_record_type=outbox_item.v1``；旧格式无标记兼容读，
    触写补标记且未知字段保留。
  * 坏 JSON / 坏信封 / 标记不符 / 身份不符：list 隔离进
    corrupt_items 不静默丢（展示面）；放行面 approved_for 抛
    CorruptStoreError 拒绝放行（不跳过坏包继续批）；decide/
    mark_executed 明确报错且不覆盖损坏证据（旧口径 decide
    能把坏包批成 approved）。
  * delivery_gate 裸读面同口径：坏信封的 approved 包不放行。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import serde                     # noqa: E402
from agent_stack.contracts.topic import TopicTag            # noqa: E402
from agent_stack.flow.delivery_gate import _approved_outbox  # noqa: E402
from agent_stack.store.outbox import Outbox, action_digest  # noqa: E402
from agent_stack.store.topic import CorruptStoreError, TopicStore  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}")
        print(f"✗ {name} {detail}")
    return bool(cond)


def raises(fn, kinds=(serde.SerdeError,)) -> bool:
    try:
        fn()
    except kinds:
        return True
    return False


def write_raw(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_json(path: Path, data) -> None:
    write_raw(path, json.dumps(data, ensure_ascii=False))


with tempfile.TemporaryDirectory() as td:
    os.environ["AGENT_STACK_HOME"] = str(Path(td) / "home")
    store = TopicStore(root=Path(td) / "topics")
    store.create("alpha", "目标", TopicTag())
    box = Outbox(store)
    outdir = store.dir("alpha") / "outbox"

    print("[A] 新写标记 / 往返 / 裁决执行")
    ws = store.dir("alpha") / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "report.md").write_text("正文", encoding="utf-8")
    row = box.prepare("alpha", "发报告", ["report.md"])
    on_disk = json.loads((outdir / f"{row['id']}.json").read_text("utf-8"))
    check("prepare 新写带 outbox_item.v1 标记",
          on_disk.get("_record_type") == "outbox_item.v1", str(on_disk))
    check("list 往返且无隔离", [r["id"] for r in box.list("alpha")] == [row["id"]]
          and box.corrupt_items == [])
    decided = box.decide("alpha", row["id"], approved=True)
    check("decide 批准且标记保留", decided["state"] == "approved"
          and decided.get("_record_type") == "outbox_item.v1")
    claimed = box.claim_execution("alpha", row["id"], owner="test")
    done = box.mark_executed(
        "alpha", row["id"], evidence="已发",
        claim_token=claimed["execution_lease"]["token"])
    check("mark_executed 往返", done["executed"] is True
          and done.get("_record_type") == "outbox_item.v1")

    action = {"channel": "mail", "to": ["a@example.com"],
              "body": "你好", "meta": {"n": 3, "flags": [True, None]}}
    arow = box.prepare_action("alpha", "外联", action, workstream="ws1")
    check("prepare_action 任意 payload 新写标记",
          arow.get("_record_type") == "outbox_item.v1"
          and arow["action"] == action)
    box.decide("alpha", arow["id"], approved=True)
    check("approved_for 哈希一致放行",
          box.approved_for("alpha", "ws1", action).get("id") == arow["id"])
    check("approved_for 内容改一字不放行",
          box.approved_for("alpha", "ws1", {**action, "body": "改"}) == {})

    print("[B] 旧格式无标记兼容读 / 触写补标记")
    legacy_action = {"channel": "mail", "body": "旧包"}
    legacy = {"id": "0123456789abcdef", "topic": "alpha",
              "workstream": "ws2", "kind": "external_contact",
              "reason": "旧", "state": "awaiting_approval",
              "action": legacy_action,
              "action_sha256": action_digest(legacy_action),
              "prepared_at": "2026-01-01T00:00:00", "executed": False,
              "v2_extra": {"keep": True}}
    write_json(outdir / "0123456789abcdef.json", legacy)
    check("旧格式兼容读进 list",
          any(r["id"] == legacy["id"] for r in box.list("alpha")))
    box.decide("alpha", legacy["id"], approved=False)
    on_disk = json.loads((outdir / f"{legacy['id']}.json").read_text("utf-8"))
    check("旧包触写补标记且未知字段保留",
          on_disk.get("_record_type") == "outbox_item.v1"
          and on_disk.get("v2_extra") == {"keep": True}
          and on_disk["state"] == "rejected", str(on_disk))

    print("[C] 坏包隔离不静默 / 裁决不批坏包 / 不覆盖证据")
    bad_cases = {
        "aaaaaaaaaaaaaaaa": "{坏 json",
        "bbbbbbbbbbbbbbbb": "{}",
        "cccccccccccccccc": json.dumps(
            {"id": "cccccccccccccccc", "topic": "alpha",
             "state": "totally-approved", "executed": False}),
        "dddddddddddddddd": json.dumps(
            {"id": "dddddddddddddddd", "topic": "alpha",
             "state": "approved", "executed": "yes"}),
        "eeeeeeeeeeeeeeee": json.dumps(
            {"id": "eeeeeeeeeeeeeeee", "topic": "alpha",
             "state": "approved", "executed": False,
             "manifest": [{"path": "report.md"}]}),
        "ffffffffffffffff": json.dumps(
            {"id": "ffffffffffffffff", "topic": "alpha",
             "state": "approved", "executed": False,
             "_record_type": "topic.v1"}),
        "1111111111111111": json.dumps(
            {"id": "2222222222222222", "topic": "alpha",
             "state": "approved", "executed": False}),
        "3333333333333333": json.dumps(
            {"id": "3333333333333333", "topic": "other",
             "state": "approved", "executed": False}),
        "4444444444444444": json.dumps(
            {"id": "4444444444444444", "topic": "alpha",
             "state": "approved", "executed": False,
             "action": "不是 object"}),
    }
    for item, text in bad_cases.items():
        write_raw(outdir / f"{item}.json", text)
    rows = box.list("alpha")
    check("坏包全隔离进 corrupt_items",
          len(box.corrupt_items) == len(bad_cases), str(box.corrupt_items))
    check("坏包不进 list 结果",
          not ({r["id"] for r in rows} & set(bad_cases)))
    # 放行面 fail-closed：有坏包时 approved_for 抛
    # CorruptStoreError 拒绝放行（哪怕另有真批准包在账上），
    # 而非跳过坏包返回 {} / 别的批准。list 上面仍隔离展示。
    check("坏包在账 approved_for 抛 CorruptStoreError 拒绝放行",
          raises(lambda: box.approved_for("alpha", "ws9"),
                 (CorruptStoreError,))
          and raises(lambda: box.approved_for("alpha", "ws1", action),
                     (CorruptStoreError,)))
    for item, text in bad_cases.items():
        check(f"decide 坏包 {item[:4]} 明确报错",
              raises(lambda i=item: box.decide("alpha", i, approved=True),
                     (serde.SerdeError, ValueError)))
        check(f"坏包 {item[:4]} 证据未被覆盖",
              (outdir / f"{item}.json").read_text("utf-8") == text)
    check("mark_executed 坏包明确报错",
          raises(lambda: box.mark_executed("alpha", "aaaaaaaaaaaaaaaa"),
                 (serde.SerdeError, ValueError)))

    print("[D] prepare 撞坏包不覆盖")
    prow = box.prepare("alpha", "再发", ["report.md"])
    ppath = outdir / f"{prow['id']}.json"
    write_raw(ppath, "{损坏")
    check("prepare 同内容撞坏包报错",
          raises(lambda: box.prepare("alpha", "再发", ["report.md"])))
    check("坏包未被 prepare 覆盖", ppath.read_text("utf-8") == "{损坏")

    print("[E] delivery_gate 裸读同口径")
    gate_action = {"channel": "mail", "body": "闸门"}
    good = {"id": "5555555555555555", "topic": "alpha", "workstream": "ws3",
            "kind": "external_contact", "reason": "x", "state": "approved",
            "action": gate_action,
            "action_sha256": action_digest(gate_action),
            "prepared_at": "2026-01-01T00:00:00", "executed": False}
    write_json(outdir / "5555555555555555.json", good)
    check("旧格式 approved 包闸门放行",
          _approved_outbox(store.dir("alpha"), "ws3", gate_action)
          .get("id") == good["id"])
    write_json(outdir / "5555555555555555.json",
               {**good, "executed": "yes"})
    check("坏信封 approved 包闸门不放行",
          _approved_outbox(store.dir("alpha"), "ws3", gate_action) == {})
    write_raw(outdir / "5555555555555555.json", '["不是 object"]')
    check("非 object 包闸门不崩不放行",
          _approved_outbox(store.dir("alpha"), "ws3", gate_action) == {})

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "; ".join(_bad))
    sys.exit(1)
print("全部通过")
