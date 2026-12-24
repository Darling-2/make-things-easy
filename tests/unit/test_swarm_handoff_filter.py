#!/usr/bin/env python3
"""swarm 复用第三批：handoff 协议层（类型化载荷 + input_filter 裁剪）。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * worker_done 缺双 ID 被当普通消息放行 → 完成信号不可去重/不可审计；
    要求严格校验抛错、幂等键拒绝半截键。
  * 裁剪静默丢 decisions/files → 接收方误判完成状态；要求必留字段
    永不裁、超预算显式标 over_budget。
  * 裁了什么不留痕 → 接收方以为自己看见了全部；要求 dropped/
    truncated 逐条列明。
  * 历史全量内嵌 → 父级上下文膨胀；要求只留最近 N 条、工具结果可剥离。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.agents import handoff_filter as H          # noqa: E402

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


def payload(**kw) -> H.HandoffPayload:
    base = dict(from_unit="unit-a", to_unit="unit-b", task_id="task_1",
                dispatch_id="disp_1", outcome="succeeded",
                summary="完成审计，无后续。",
                files_modified=("src/a.py", "src/b.py"),
                decisions=("用方案 X，因为 Y",),
                risks=("风险 R",), open_questions=("问题 Q",))
    base.update(kw)
    return H.HandoffPayload(**base)


print("[A] 校验与幂等键")
check("合法 worker_done 通过", H.validate_worker_done(payload()) is None)
check("合法载荷无错误", H.validate_payload(payload()) == [])
check("幂等键形状", H.idempotency_key(payload())
      == "worker_done:task_1:disp_1")
for name, kw in (("缺 task_id", dict(task_id="")),
                 ("缺 dispatch_id", dict(dispatch_id="")),
                 ("双 ID 全缺", dict(task_id="", dispatch_id="")),
                 ("outcome 非二值", dict(outcome="blocked")),
                 ("outcome 空", dict(outcome=""))):
    try:
        H.validate_worker_done(payload(**kw))
        check(f"worker_done {name} 抛错", False)
    except H.HandoffValidationError:
        check(f"worker_done {name} 抛错", True)
try:
    H.idempotency_key(payload(dispatch_id=""))
    check("半截幂等键拒绝", False)
except H.HandoffValidationError:
    check("半截幂等键拒绝", True)
check("只给一个 ID 一般校验报错",
      H.validate_payload(payload(dispatch_id="")) != [])
check("双 ID 都不给是普通交接合法",
      H.validate_payload(payload(task_id="", dispatch_id="",
                                 outcome="in_progress")) == [])
check("非法 outcome 一般校验报错",
      H.validate_payload(payload(outcome="done-ish")) != [])
check("缺 from_unit 报错", H.validate_payload(payload(from_unit="")) != [])
check("ID 含冒号报错",
      H.validate_payload(payload(task_id="a:b")) != [])

ledger = H.WorkerDoneLedger()
check("首次 claim 成功", ledger.claim(payload()) is True)
check("重复投递 claim 拒绝（恰好一次）", ledger.claim(payload()) is False)
check("不同 dispatch 可再 claim",
      ledger.claim(payload(dispatch_id="disp_2")) is True)
check("账本键可审计", len(ledger.seen_keys()) == 2)

print("[B] from_dict 别名与往返")
orca = H.HandoffPayload.from_dict({
    "taskId": "task_9", "dispatchId": "disp_9", "outcome": "failed",
    "body": "无仓库权限", "filesModified": ["x.py"],
    "openQuestions": ["谁开权限"]})
check("Orca camelCase 映射", orca.task_id == "task_9"
      and orca.files_modified == ("x.py",) and orca.summary == "无仓库权限")
check("to_dict/from_dict 往返",
      H.HandoffPayload.from_dict(payload().to_dict()) == payload())
try:
    H.HandoffPayload.from_dict("not-a-dict")
    check("非 dict 载荷抛错", False)
except H.HandoffValidationError:
    check("非 dict 载荷抛错", True)

print("[C] 裁剪：必留、留痕、预算")
small = H.filter_handoff(payload(), H.FilterPolicy(budget_chars=6000))
check("预算内不裁剪", small.dropped == () and small.truncated == ()
      and not small.over_budget)
check("渲染含 outcome/files/decisions",
      "succeeded" in small.context and "src/a.py" in small.context
      and "方案 X" in small.context)

big = payload(summary="长" * 3000,
              risks=tuple(f"风险{i}" + "x" * 100 for i in range(10)),
              open_questions=tuple(f"问题{i}" + "y" * 100 for i in range(10)),
              history=tuple({"role": "user", "content": f"消息{i}" + "z" * 100}
                            for i in range(20)))
cut = H.filter_handoff(big, H.FilterPolicy(budget_chars=1200,
                                           history_keep=5))
check("裁后在预算内", cut.rendered_chars <= 1200 and not cut.over_budget,
      f"rendered={cut.rendered_chars}")
check("必留字段未被裁", cut.payload.outcome == "succeeded"
      and cut.payload.files_modified == big.files_modified
      and cut.payload.decisions == big.decisions)
check("裁剪逐条留痕", len(cut.dropped) >= 3 and len(cut.truncated) >= 1)
check("summary 截断标记在正文", "summary 截断" in cut.context)
check("历史只留最近 N 条以内", len(cut.payload.history) <= 5)
check("original_chars 如实", cut.original_chars > cut.rendered_chars)

# 必留字段单独超预算：保留 + 显式 over_budget，绝不静默丢决策。
mandatory = payload(decisions=tuple("决策" + "d" * 200 for _ in range(10)))
over = H.filter_handoff(mandatory, H.FilterPolicy(budget_chars=300))
check("必留超预算保留决策", over.payload.decisions == mandatory.decisions)
check("必留超预算显式标记", over.over_budget is True)

print("[D] 历史策略：工具结果剥离")
hist = payload(history=(
    {"role": "user", "content": "跑测试"},
    {"role": "tool", "content": "T" * 500},
    {"role": "assistant", "content": "全绿"},
))
stripped = H.filter_handoff(hist, H.FilterPolicy(budget_chars=6000))
check("工具结果被剥离", "T" * 500 not in stripped.context
      and "工具结果已剥离" in stripped.context)
check("剥离留痕", any("工具结果剥离" in d for d in stripped.dropped))
kept = H.filter_handoff(hist, H.FilterPolicy(budget_chars=6000,
                                             strip_tool_results=False))
check("关剥离则保留工具结果", "T" * 500 in kept.context)
zero = H.filter_handoff(hist, H.FilterPolicy(budget_chars=6000,
                                             history_keep=0))
check("history_keep=0 全裁且留痕", zero.payload.history == ()
      and any("history" in d for d in zero.dropped))

print("[E] 策略负向")
for name, pol in (("预算为零", H.FilterPolicy(budget_chars=0)),
                  ("history_keep 为负", H.FilterPolicy(history_keep=-1))):
    try:
        H.filter_handoff(payload(), pol)
        check(f"{name} 抛错", False)
    except ValueError:
        check(f"{name} 抛错", True)
capped = H.filter_handoff(payload(summary="s" * 500),
                          H.FilterPolicy(budget_chars=6000,
                                         summary_max_chars=100))
check("summary 单独上限生效", len(capped.payload.summary) < 500
      and capped.truncated != ())

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：", _bad)
    sys.exit(1)
print("全部通过")
