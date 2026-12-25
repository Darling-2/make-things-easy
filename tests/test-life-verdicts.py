#!/usr/bin/env python3
"""`agent_stack.ops.verdicts` 抽取等价性测试（life.py 巨石拆分第一步）。

锁两件事：
1. **转发同一性**：`life.judge_lost_input` 等名字仍可用，且就是
   ops.verdicts 里的同一对象（不是复制一份、不是包装壳）——
   复制会让两份判据各自漂移，包装壳会改签名/异常面。
2. **行为不变**：三件纯函数在代表性输入（含空输入、边界措辞）上的
   输出与搬迁前口径一致。更细的判据回归在 test-checker / test-gate。
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


from _fixtures import offline_model_config  # noqa: E402
offline_model_config()
import life as L  # noqa: E402
from agent_stack.ops import verdicts as V  # noqa: E402

print("\n[V1] 转发同一性：life.<名字> is ops.verdicts.<名字>")
for _name in ("judge_lost_input", "manual_verdict", "merge_audit_rounds",
              "_INPUT_MISSING_RE", "_EXCUSE_RE", "_SKILL_PUNT_RE",
              "_REAL_HUMAN_RE"):
    check(f"life.{_name} 同一对象",
          getattr(L, _name, None) is getattr(V, _name, None))
_sig = inspect.signature(V.manual_verdict)
check("签名不变（manual_verdict 参数与默认参）",
      list(_sig.parameters) == ["prop", "skills_text"]
      and _sig.parameters["skills_text"].default == "",
      str(_sig))
check("ops.verdicts 只依赖标准库（无 agent_stack 反向依赖）",
      "agent_stack" not in Path(V.__file__).read_text(encoding="utf-8")
      .split('"""', 2)[-1])

print("\n[V2] judge_lost_input 行为")
check("产物在、裁判说输入缺 → True",
      V.judge_lost_input({"verdict": "reject",
                          "reasons": ["本次输入仅含 1、2，缺 3"]},
                         ["产物正文"]) is True)
check("产物真缺 → False",
      V.judge_lost_input({"verdict": "reject",
                          "reasons": ["本次输入仅含 1、2，缺 3"]},
                         ["（缺失）"]) is False)
check("pass 不判丢输入",
      V.judge_lost_input({"verdict": "pass"}, ["产物正文"]) is False)
check("空输入不崩", V.judge_lost_input({}, []) is False)

print("\n[V3] manual_verdict 行为")
check("真需要人 → ok",
      V.manual_verdict({"kind": "manual",
                        "reason": "需要你拍板是否删除"})[0] == "ok")
check("借口 → excuse",
      V.manual_verdict({"kind": "manual",
                        "reason": "无法在当前会话执行命令"})[0] == "excuse")
check("skill 推诿 → skill-punt",
      V.manual_verdict({"kind": "manual",
                        "reason": "已有 skill 能完成，直接使用该 skill"})[0]
      == "skill-punt")
check("无理由 → no-reason",
      V.manual_verdict({"kind": "manual", "reason": ""})[0] == "no-reason")
check("非 manual → ok",
      V.manual_verdict({"kind": "code", "reason": "无法执行命令"})[0] == "ok")
check("空提案不崩", V.manual_verdict({})[0] == "ok")

print("\n[V4] merge_audit_rounds 行为")
_P = {"tag": "a", "model": "m1", "verdict": "pass"}
_Q = {"tag": "b", "model": "m2", "verdict": "pass"}
_last = {"verdict": "pass", "auditor_model": "m2", "reasons": ["好"]}
check("全 pass → 原样返回 last 的副本",
      V.merge_audit_rounds([_P, _Q], _last, "m3") == _last)
_m = V.merge_audit_rounds([_P, {**_Q, "verdict": "reject"}], _last, "m3")
check("一道 reject → reject 且非 infra",
      _m["verdict"] == "reject" and _m["infra"] is False, str(_m))
_m = V.merge_audit_rounds([_P, {**_Q, "verdict": "error"}], _last, "m3")
check("一道 error → error 且 infra（优先于 reject 口径）",
      _m["verdict"] == "error" and _m["infra"] is True, str(_m))
check("空输入不崩", V.merge_audit_rounds([], {}, "x") == {})

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
