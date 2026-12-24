#!/usr/bin/env python3
"""swarm 复用第五批：Orca decision gate / escalation 补 needs-human 闭环。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * gate 未裁决 unit 照常推进 → 裁决形同虚设；要求 can_advance 谓词
    在 pending 时明确挡、裁决后自动放行。
  * 超时静默自动放行 → 没人批准的事被批准；要求 hold 默认永不自动
    裁决，唯一自动放行是创建时显式声明的 default_option。
  * 裁决可被悄悄改判 → 审计失效；要求同选项幂等、异选项冲突报错。
  * permission escalation 无选项/单选项 → 不是裁决；要求缺省
    allow/deny、至少两选项、无主 gate 拒绝创建。
  * ask/reply 不留痕或裁决后改写线程 → 要求线程落盘、终态封存。
  * 镜像进 needs-human 后裁决不同步收口 → 清单与 gate 状态打架；
    要求镜像行随裁决 resolved，默认不镜像不改变旧清单行为。
全程临时目录真文件 IO，不碰真 home。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.flow import decision_gate as DG   # noqa: E402
from agent_stack.flow import human_actions as HA   # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


T0 = datetime(2026, 12, 22, 10, 0, 0)

with tempfile.TemporaryDirectory() as td:
    life = Path(td) / "life"
    life.mkdir()

    print("[A] 创建校验（负向）")
    for name, kw in [
        ("空问题拒绝", dict(question=" ", options=["a", "b"], unit_id="u1")),
        ("单选项拒绝", dict(question="q", options=["a"], unit_id="u1")),
        ("无主 gate 拒绝", dict(question="q", options=["a", "b"])),
        ("非法 kind 拒绝", dict(question="q", options=["a", "b"],
                                 unit_id="u1", kind="bogus")),
        ("非法超时策略拒绝", dict(question="q", options=["a", "b"],
                                   unit_id="u1", timeout_policy="yolo")),
        ("default_option 未声明拒绝",
         dict(question="q", options=["a", "b"], unit_id="u1",
              timeout_policy="default_option")),
        ("重复选项拒绝", dict(question="q", options=["a", "a"],
                               unit_id="u1")),
    ]:
        try:
            DG.create_gate(life=life, now=T0, **kw)
            check(name, False)
        except DG.DecisionGateError:
            check(name, True)

    print("[B] permission escalation 缺省 allow/deny + 阻塞谓词")
    out = DG.create_gate("worker 要写冻结区外路径，允许吗？",
                         kind="permission", topic="t1", unit_id="u1",
                         asked_by="worker-1", life=life, now=T0)
    check("创建成功", out["ok"] and out["result"] == "ok", str(out))
    gid = out["gate"]["gate_id"]
    check("permission 缺省 allow/deny",
          out["gate"]["options"][0]["id"] == "allow"
          and out["gate"]["options"][1]["id"] == "deny")
    ok, gates = DG.can_advance(topic="t1", unit_id="u1", life=life)
    check("pending gate 挡住 unit", not ok and len(gates) == 1)
    ok2, _ = DG.can_advance(topic="t1", unit_id="u2", life=life)
    check("不挡无关 unit", ok2)
    check("默认不镜像 needs-human（旧清单行为不变）",
          HA.list_pending(life=life)["count"] == 0)

    print("[C] ask/reply 线程 + 裁决/改判/幂等")
    m = DG.add_message(gid, "路径是 workspace/out.txt，不在冻结区",
                       who="worker-1", kind="reply", life=life, now=T0)
    check("reply 留痕", m["ok"] and len(m["gate"]["thread"]) == 2)
    bad = DG.resolve_gate(gid, "maybe", life=life, now=T0)
    check("非法选项拒绝裁决", not bad["ok"])
    ok3, _ = DG.can_advance(unit_id="u1", life=life)
    check("非法裁决后仍阻塞", not ok3)
    r = DG.resolve_gate(gid, "deny", by="human", note="换路写 workspace 内",
                        life=life, now=T0)
    check("裁决成功", r["ok"] and r["gate"]["status"] == "resolved")
    ok4, _ = DG.can_advance(unit_id="u1", life=life)
    check("裁决后自动放行（恢复无需额外动作）", ok4)
    again = DG.resolve_gate(gid, "deny", life=life, now=T0)
    check("同选项重复裁决幂等 already",
          again["ok"] and again["result"] == "already")
    flip = DG.resolve_gate(gid, "allow", life=life, now=T0)
    check("异选项改判冲突报错", not flip["ok"])
    sealed = DG.add_message(gid, "补一句", who="worker-1",
                            life=life, now=T0)
    check("终态线程封存拒绝追加", not sealed["ok"])
    check("审计账本有 gate 动作",
          (life / "human-actions.jsonl").exists()
          and "gate_resolve" in (life / "human-actions.jsonl")
          .read_text(encoding="utf-8"))

    print("[D] dedupe + 镜像 needs-human 同步收口")
    a = DG.create_gate("选哪个方案？", options=["x", "y"], topic="t2",
                       unit_id="u9", dedupe_key="t2:u9:plan",
                       mirror_needs_human=True, life=life, now=T0)
    b = DG.create_gate("选哪个方案？（重报）", options=["x", "y"],
                       topic="t2", unit_id="u9", dedupe_key="t2:u9:plan",
                       mirror_needs_human=True, life=life, now=T0)
    check("dedupe 返回已有 gate 不重复建",
          b["result"] == "already"
          and b["gate"]["gate_id"] == a["gate"]["gate_id"])
    pend = HA.list_pending(life=life)
    check("镜像行进 needs-human 清单且 kind 映射",
          pend["count"] == 1
          and pend["items"][0]["kind"] == "decision-blocker")
    DG.resolve_gate(a["gate"]["gate_id"], "x", life=life, now=T0)
    check("裁决后镜像行同步收口",
          HA.list_pending(life=life)["count"] == 0)

    print("[E] 超时三策略")
    hold = DG.create_gate("hold 问题", options=["a", "b"], unit_id="uh",
                          timeout=timedelta(hours=1), life=life, now=T0)
    esc = DG.create_gate("escalate 问题", options=["a", "b"], unit_id="ue",
                         timeout_policy="escalate",
                         timeout=timedelta(hours=1), life=life, now=T0)
    dft = DG.create_gate("default 问题", options=["a", "b"], unit_id="ud",
                         timeout_policy="default_option",
                         default_option="b", timeout=timedelta(hours=1),
                         life=life, now=T0)
    later = T0 + timedelta(hours=2)
    check("到期标 overdue", DG.list_gates(life=life, now=later)["items"]
          and all(g["overdue"] for g in
                  DG.list_gates(life=life, now=later)["items"]
                  if g["gate_id"] in (hold["gate"]["gate_id"],
                                      esc["gate"]["gate_id"],
                                      dft["gate"]["gate_id"])))
    sweep = DG.sweep_timeouts(life=life, now=later)
    acts = {x["gate_id"]: x["action"] for x in sweep["actions"]}
    check("hold 超时不自动放行", acts[hold["gate"]["gate_id"]] == "hold"
          and not DG.can_advance(unit_id="uh", life=life)[0])
    check("escalate 标升级仍阻塞",
          acts[esc["gate"]["gate_id"]] == "escalated"
          and not DG.can_advance(unit_id="ue", life=life)[0]
          and DG.get_gate(esc["gate"]["gate_id"], life=life)["escalated_at"])
    check("default_option 到期按声明裁决",
          acts[dft["gate"]["gate_id"]] == "auto_resolved"
          and DG.can_advance(unit_id="ud", life=life)[0]
          and DG.get_gate(dft["gate"]["gate_id"], life=life)
          ["resolution"]["by"] == "timeout-policy")
    sweep2 = DG.sweep_timeouts(life=life, now=later)
    check("escalate 不重复升级",
          all(x["action"] != "escalated" for x in sweep2["actions"]))

    print("[F] 取消")
    c = DG.create_gate("取消问题", options=["a", "b"], unit_id="uc",
                       life=life, now=T0)
    no_reason = DG.cancel_gate(c["gate"]["gate_id"], life=life, now=T0)
    check("取消无理由拒绝", not no_reason["ok"])
    cancelled = DG.cancel_gate(c["gate"]["gate_id"], reason="问题不成立",
                               life=life, now=T0)
    check("取消解除阻塞", cancelled["ok"]
          and DG.can_advance(unit_id="uc", life=life)[0])
    check("已裁决 gate 不能取消",
          not DG.cancel_gate(gid, reason="x", life=life, now=T0)["ok"])
    check("不存在 gate 明确报错",
          not DG.resolve_gate("gate_nope", "a", life=life, now=T0)["ok"])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
