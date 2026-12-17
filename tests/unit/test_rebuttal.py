#!/usr/bin/env python3
"""Rebuttal 申辩通道单测 —— 收割档案化 + 信封随包 + 强制裁决轮，零模型调用。

钉住的行为（Apex 规格书 §2.2 Modify_Request/Rebuttal/僵局裁决 在容器链
microfix 梯子上的落地；2026-11-21）：
  [A] rebuttal_protocol 文本：pending 含申辩通道指引且不含"强制裁决"；
      forced 含"僵局强制裁决轮"且不再指引写 REBUTTAL.md。
  [B] harvest_rebuttal：无文件 found=False；有文件 → 账本 1 行
      (unit/round/text_sha/outcome=pending) + rework.rebuttal 事件；同
      sha 重收割 fresh=False 不重复落账（陈旧内容不再送达）；改写 →
      fresh=True 再落一行；outcome=accepted 对 pending 同 sha 补记
      accepted 行 + rework.rebuttal.accepted 事件。
  [C] harvest_accepted：只扫 succeeded 叶子；pending → accepted 计数。
  [D] bounce 增强：suggestion → checker_suggestion 材料；rebuttal →
      rebuttal 材料（带上一轮 round）；任何信封末位 rebuttal_protocol；
      rework_round=max_rework-1 时 bounce → forced=True + rework.forced
      事件 + protocol forced=True；超限 → rework_exhausted。
  [E] handle_failures 集成：env 缺陷 substantive 打回 + worktree 带
      REBUTTAL.md → 申辩随缺陷包进信封 materials + 账本 pending 一行；
      B 不写 C 的 worktree（收割后原文件原样保留——物理隔离钉死）。

fresh tempfile + 显式 store root；全程零真模型调用（UnitContext.llm=None）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="rb-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import microfix as MF  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow.unit_runner import UnitContext  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
    print("全部通过")
    return 0


# ── fixtures ────────────────────────────────────────────────
def mk_ctx(name: str):
    """fresh topic + controller 黑板 + UnitContext（llm=None，零模型调用）。"""
    store = TopicStore()
    store.create(name, "Rebuttal 申辩通道测试目标",
                 tag_for("human", submitted_by="rebuttal-test"))
    ctx = UnitContext(store=store, bb=Blackboard(store.dir(name)),
                      root=name, unit=name, depth=0, llm=None, clock=None)
    return store, ctx


def add_ws(store, unit: str, **kw) -> None:
    base = dict(id="", part="", unit_id="", state="succeeded",
                write_set=[], worktree="", rework_round=0)
    base.update(kw)
    rows = store.load_workstreams(unit)
    rows.append(Workstream(**base))
    store.save_workstreams(unit, rows)


def events(store, unit: str) -> list[dict]:
    p = store.dir(unit) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def rb_rows(bb) -> list[dict]:
    p = bb.root / "rebuttals.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def dispatch_mats(bb, uid: str, n: int) -> list[dict]:
    p = bb.root / "dispatches" / f"{uid}-exec-rework-{n}.json"
    if not p.is_file():
        return []
    return json.loads(p.read_text(encoding="utf-8")).get("materials") or []


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


RB_TEXT = "检查者误读：verify 失败是上游 npm registry 502，非产物缺陷。"


# ── [A] 协议文本 ────────────────────────────────────────────
def sect_a() -> None:
    print("\n[A] rebuttal_protocol 协议文本")
    p = MF.rebuttal_protocol(2, False)
    check("pending 含申辩通道指引", "REBUTTAL.md" in p and "申辩" in p, p[:120])
    check("pending 不含强制裁决措辞", "僵局强制裁决" not in p, p[:120])
    check("pending 含轮次号", "第 2 轮" in p, p[:80])
    f = MF.rebuttal_protocol(5, True)
    check("forced 含僵局强制裁决", "僵局强制裁决" in f, f[:120])
    check("forced 不再指引写 REBUTTAL.md（不受理申辩）",
          "写 REBUTTAL.md" not in f, f[:120])
    check("forced 含无条件执行", "无条件" in f, f[:120])


# ── [B] harvest_rebuttal ────────────────────────────────────
def sect_b() -> None:
    print("\n[B] harvest_rebuttal：收割/去重/accepted 补记")
    store, ctx = mk_ctx("rb-b")
    wt = Path(tempfile.mkdtemp(prefix="rb-b-wt-"))
    add_ws(store, "rb-b", id="ws1", part="服务", unit_id="u1",
           state=WorkstreamState.REVISING.value,
           write_set=["src/a.py"], worktree=str(wt), rework_round=1)

    r0 = MF.harvest_rebuttal(ctx, "u1", 1)
    check("无申辩书 → found False", r0.get("found") is False, str(r0))

    (wt / MF.REBUTTAL_FILE).write_text(RB_TEXT, encoding="utf-8")
    r1 = MF.harvest_rebuttal(ctx, "u1", 1)
    check("有书 → found+fresh", r1.get("found") is True
          and r1.get("fresh") is True, str(r1))
    check("文本随返回（截断上限内全文）",
          r1.get("text") == RB_TEXT, str(r1.get("text"))[:120])
    rows = rb_rows(ctx.bb)
    check("账本 1 行 pending", len(rows) == 1 and rows[0].get("outcome") ==
          "pending" and rows[0].get("unit_id") == "u1"
          and int(rows[0].get("round") or -1) == 1
          and rows[0].get("text_sha") == sha(RB_TEXT), str(rows))
    ev1 = [e for e in events(store, "rb-b")
           if e.get("event") == "rework.rebuttal"]
    check("rework.rebuttal 事件 1 条", len(ev1) == 1
          and ev1[0].get("outcome") == "pending", str(ev1))

    r2 = MF.harvest_rebuttal(ctx, "u1", 1)
    check("同 sha 重收割 → fresh False", r2.get("fresh") is False, str(r2))
    check("账本仍 1 行", len(rb_rows(ctx.bb)) == 1, str(len(rb_rows(ctx.bb))))
    ev_all = [e for e in events(store, "rb-b")
              if e.get("event") == "rework.rebuttal"]
    check("不重复事件", len(ev_all) == 1, str(len(ev_all)))

    # accepted 补记（文件仍是该内容时）：pending 同 sha → accepted 行 + 事件
    r4 = MF.harvest_rebuttal(ctx, "u1", 1, outcome="accepted")
    check("pending 同 sha 补记 accepted", r4.get("accepted_recorded") is True,
          str(r4))
    rows_b = rb_rows(ctx.bb)
    check("accepted 行落账", any(r.get("outcome") == "accepted"
                                 and r.get("text_sha") == sha(RB_TEXT)
                                 for r in rows_b), str(rows_b))
    ev_a = [e for e in events(store, "rb-b")
            if e.get("event") == "rework.rebuttal.accepted"]
    check("rework.rebuttal.accepted 事件", len(ev_a) == 1, str(ev_a))
    r5 = MF.harvest_rebuttal(ctx, "u1", 1, outcome="accepted")
    check("已 accepted 再收割 → 纯 no-op",
          r5.get("accepted_recorded") is False, str(r5))

    # 改写（新论据）：fresh True；accepted 记账以**当前文件内容**为准
    # （worktree 文件是活状态——旧文本已被覆盖，此前 pending 行不再补 accepted）
    (wt / MF.REBUTTAL_FILE).write_text(RB_TEXT + "\n补充证据：重试后 rc=0。",
                                       encoding="utf-8")
    r3 = MF.harvest_rebuttal(ctx, "u1", 2)
    check("改写 → fresh True（新论据送达）", r3.get("fresh") is True, str(r3))
    check("账本 3 行", len(rb_rows(ctx.bb)) == 3, str(len(rb_rows(ctx.bb))))

    # ws id 兜底（merged_verify 失败项给 ws id）
    add_ws(store, "rb-b", id="ws2", part="汇总", unit_id="",
           state=WorkstreamState.REVISING.value,
           write_set=["b.md"], worktree=str(wt), rework_round=0)
    (wt / MF.REBUTTAL_FILE).write_text("按 ws id 兜底收割。\n", encoding="utf-8")
    r6 = MF.harvest_rebuttal(ctx, "ws2", 0)
    check("ws id 兜底 found", r6.get("found") is True, str(r6))


# ── [C] harvest_accepted ────────────────────────────────────
def sect_c() -> None:
    print("\n[C] harvest_accepted：只扫 succeeded 叶子")
    store, ctx = mk_ctx("rb-c")
    wt1 = Path(tempfile.mkdtemp(prefix="rb-c-wt1-"))
    wt2 = Path(tempfile.mkdtemp(prefix="rb-c-wt2-"))
    add_ws(store, "rb-c", id="ws1", part="A", unit_id="u1",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["a.md"], worktree=str(wt1), rework_round=1)
    add_ws(store, "rb-c", id="ws2", part="B", unit_id="u2",
           state=WorkstreamState.REVISING.value,
           write_set=["b.md"], worktree=str(wt2), rework_round=0)
    (wt1 / MF.REBUTTAL_FILE).write_text(RB_TEXT, encoding="utf-8")
    # 先按 pending 档案化（handle_failures 路径），复验全过后补 accepted
    MF.harvest_rebuttal(ctx, "u1", 1)
    n = MF.harvest_accepted(ctx)
    check("accepted 计数 1", n == 1, str(n))
    rows = rb_rows(ctx.bb)
    check("accepted 行存在", any(r.get("outcome") == "accepted"
                                 for r in rows), str(rows))
    # u2 是 REVISING（非 succeeded）→ 即使有书也不收割
    (wt2 / MF.REBUTTAL_FILE).write_text("非终态不该被收割。\n", encoding="utf-8")
    n2 = MF.harvest_accepted(ctx)
    check("REVISING 叶子不收割", n2 == 0, str(n2))
    check("u2 零账行", not any(r.get("unit_id") == "u2"
                               for r in rb_rows(ctx.bb)),
          str(rb_rows(ctx.bb)))


# ── [D] bounce 增强 ─────────────────────────────────────────
def sect_d() -> None:
    print("\n[D] bounce：suggestion/申辩随包/强制裁决轮")
    store, ctx = mk_ctx("rb-d")
    add_ws(store, "rb-d", id="ws1", part="报告", unit_id="u1",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["src/a.py"], worktree="/tmp/nowhere", rework_round=0)
    d = {"where": "src/a.py", "category": "envelope_sha_mismatch",
         "issue": "接口参数类型不匹配",
         "suggestion": "改为 str 类型", "rebuttal": RB_TEXT}
    r = MF.bounce(ctx, "u1", d)
    check("bounced round=1", r.get("bounced") is True and r.get("round") == 1,
          str(r))
    check("round=1 非 forced", r.get("forced") is False, str(r))
    mats = dispatch_mats(ctx.bb, "u1", 1)
    kinds = [str(m.get("kind") or "") for m in mats]
    check("checker_suggestion 随包", "checker_suggestion" in kinds
          and any(m.get("text") == "改为 str 类型" for m in mats
                  if m.get("kind") == "checker_suggestion"),
          json.dumps(mats, ensure_ascii=False)[:200])
    rb = [m for m in mats if m.get("kind") == "rebuttal"]
    check("申辩随包带上轮 round", len(rb) == 1 and rb[0].get("round") == 0
          and rb[0].get("text") == RB_TEXT,
          json.dumps(rb, ensure_ascii=False)[:200])
    proto = [m for m in mats if m.get("kind") == "rebuttal_protocol"]
    check("信封末位 protocol（pending 口径）", bool(proto)
          and proto[-1].get("forced") is False
          and mats[-1].get("kind") == "rebuttal_protocol",
          json.dumps(proto, ensure_ascii=False)[:200])
    ev_f = [e for e in events(store, "rb-d") if e.get("event") == "rework.forced"]
    check("非 forced 轮无 rework.forced 事件", len(ev_f) == 0, str(ev_f))

    # 强制裁决轮：rework_round 顶到 max_rework-1
    from agent_stack import limits
    mx = int(limits.load()["pipeline"]["max_rework"])
    add_ws(store, "rb-d", id="ws2", part="尾件", unit_id="u2",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["b.md"], worktree="/tmp/nowhere2", rework_round=mx - 1)
    r2 = MF.bounce(ctx, "u2", {"category": "merged_verify_command",
                               "issue": "rc=2"})
    check(f"round={mx} forced=True", r2.get("bounced") is True
          and r2.get("round") == mx and r2.get("forced") is True, str(r2))
    mats2 = dispatch_mats(ctx.bb, "u2", mx)
    proto2 = [m for m in mats2 if m.get("kind") == "rebuttal_protocol"]
    check("forced protocol 进信封", bool(proto2)
          and proto2[0].get("forced") is True
          and "僵局强制裁决" in str(proto2[0].get("text") or ""),
          json.dumps(proto2, ensure_ascii=False)[:200])
    ev_f2 = [e for e in events(store, "rb-d") if e.get("event") == "rework.forced"]
    check("rework.forced 事件（round/issue）", len(ev_f2) == 1
          and ev_f2[0].get("round") == mx and ev_f2[0].get("issue") == "rc=2",
          str(ev_f2))
    r3 = MF.bounce(ctx, "u2", {"category": "merged_verify_command",
                               "issue": "rc=2"})
    check("超限 → rework_exhausted（不伪造强制成功）",
          r3.get("bounced") is False
          and r3.get("reason") == "rework_exhausted", str(r3))


# ── [E] handle_failures 集成 ────────────────────────────────
def sect_e() -> None:
    print("\n[E] handle_failures：substantive 打回时申辩随包+物理隔离")
    store, ctx = mk_ctx("rb-e")
    wt = Path(tempfile.mkdtemp(prefix="rb-e-wt-"))
    mw = Path(tempfile.mkdtemp(prefix="rb-e-mw-"))
    add_ws(store, "rb-e", id="ws1", part="服务", unit_id="u1",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["src/a.py"], worktree=str(wt), rework_round=1)
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (wt / MF.REBUTTAL_FILE).write_text(RB_TEXT, encoding="utf-8")
    # 合并工作区无该文件 → old_text="" → new_file → substantive 打回
    rep = MF.handle_failures(ctx, mw, failures=[],
                             env_failures=[{"unit_id": "u1", "path": "src/a.py",
                                            "why": "合并工作区缺文件"}])
    check("substantive 打回 1 片", len(rep.get("bounced") or []) == 1,
          str(rep))
    # rework_round=1 的行打回 → n=2 → 信封 exec-rework-2
    mats = dispatch_mats(ctx.bb, "u1", 2)
    rb = [m for m in mats if m.get("kind") == "rebuttal"]
    check("申辩随缺陷包进信封", len(rb) == 1 and rb[0].get("text") == RB_TEXT
          and rb[0].get("round") == 1,
          json.dumps(rb, ensure_ascii=False)[:200])
    rows = rb_rows(ctx.bb)
    check("申辩账本 pending 1 行", len(rows) == 1
          and rows[0].get("outcome") == "pending", str(rows))
    check("B 不写 C 的 worktree（申辩书原样保留）",
          (wt / MF.REBUTTAL_FILE).read_text(encoding="utf-8") == RB_TEXT,
          "REBUTTAL.md 被改动")
    check("microfix.gate 事件留痕",
          any(e.get("event") == "microfix.gate" for e in events(store, "rb-e")),
          "")


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    sect_e()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
