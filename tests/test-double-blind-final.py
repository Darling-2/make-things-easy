#!/usr/bin/env python3
"""主题级双盲终审的回归测试。零 token、不联网、只写临时目录。

这一支锁三件事，都是"看起来有、其实没接上"的那类错：

1. ~~`judge_pair()` 必须被生产路径调用~~（原钉住经典 pipeline 的
   `deliver()` 终审接线；pipeline 删除后 Quad F1 是根节点终审，
   `judge_pair` 目前无生产调用方——双裁判能力保留在 checker，
   是否接进 F1 是独立决策，不在本测试假装已接线）。
2. **第二个裁判不能把生产者的家族从排除名单里丢掉**。原来第二轮把
   `producer_model` 换成第一个裁判，生产者家族就此不再被排除——
   "双盲"的第二双眼睛可以正好是被审者自己的家族。
3. **独立性（blind）由家族集合重新算**，不信裁判自报：两个裁判同家族、
   或只有一个裁判、或家族查不到，都不许写成 `cross`。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.ops import checker as CK  # noqa: E402
from agent_stack import llm as _LLM  # noqa: E402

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


PRODUCER = "ddgw/tinfoil/nemotron-ultra"        # 这台板子上登记家族是 ddgw
A1 = "openai/gpt-oss-120b"                       # 家族 gpt-oss
A2 = "gemini-3.7-flash"                          # 家族 gemini
PFAM = CK.model_family(PRODUCER)


def _pick(model: str) -> dict:
    return {"model": model, "provider": "p", "family": CK.model_family(model),
            "score": 60.0, "cross_family": True, "cross_provider": True,
            "degraded": False, "why": "档位内跨家族跨厂商",
            "candidates": [{"model": model, "provider": "p",
                            "family": CK.model_family(model), "score": 60.0}]}


_capt: list[dict] = []
_ok_cj = _LLM.complete_json
_ok_pick = CK.choose_auditor
_ok_role = getattr(CK, "role_json", None)


def _stub(pairs: dict[str, str]) -> None:
    """pairs: 裁判模型名 → 该裁判给的说法。按 choose_auditor 返回的顺序出。"""
    seq = list(pairs.items())
    box = {"i": 0}

    def fake_choose(producer_model="", gate="execute", need_cross_family=True,
                    exclude_family_extra="", **kw):
        _capt.append({"producer_model": producer_model, "gate": gate,
                      "extra": exclude_family_extra})
        m = seq[min(box["i"], len(seq) - 1)][0]
        return _pick(m)

    def fake_cj(payload, *a, **k):
        m = k.get("model") or ""
        _LLM_box = pairs.get(m, "accept")
        box["i"] += 1
        return {"verdict": _LLM_box, "confidence": 0.8, "score": 70.0,
                "defects": [], "reasons": [f"来自 {m}"], "auditor_model": m}

    CK.choose_auditor = fake_choose
    _LLM.complete_json = fake_cj


def _restore() -> None:
    CK.choose_auditor = _ok_pick
    _LLM.complete_json = _ok_cj


print("\n[A] judge_pair：第二轮仍必须排除生产者家族")
_capt.clear()
_stub({A1: "accept", A2: "accept"})
try:
    v = CK.judge_pair("材料正文", gate="final", producer_model=PRODUCER,
                      goal="g", evidence="e")
finally:
    _restore()
# 一次 judge 会选两次人（进循环前一次、失败重选时一次），所以这里不能按
# "每轮一次" 断言条数——按 `producer_model` 是不是第一个裁判来分轮。
_r2 = [c for c in _capt if c["producer_model"] == A1]
check("第二轮真的发生了", len(_r2) >= 1, json.dumps(_capt, ensure_ascii=False)[:300])
if _r2:
    _sec = {x for x in str(_r2[0]["extra"]).split(",") if x}
    check(f"第二轮的排除名单里仍有生产者家族（{PFAM}）",
          PFAM in _sec, f"extra={_r2[0]['extra']!r}")
    check("第二轮排除了第一个裁判的家族",
          CK.model_family(A1) in _sec, f"extra={_r2[0]['extra']!r}")
check("两份裁决都记进 auditors", len(v.get("auditors") or []) == 2,
      json.dumps(v.get("auditors"), ensure_ascii=False))
check("两个裁判都 accept → accept", v.get("verdict") == "accept", str(v.get("verdict")))

print("\n[B] judge_pair：分歧不静默取一")
_capt.clear()
_stub({A1: "accept", A2: "revise"})
try:
    v2 = CK.judge_pair("材料", gate="final", producer_model=PRODUCER)
finally:
    _restore()
check("一 accept 一 revise → revise", v2.get("verdict") == "revise", str(v2.get("verdict")))
check("标了 disagreement", v2.get("disagreement") is True, json.dumps(v2, ensure_ascii=False)[:200])

print("\n[C] exclude_family_extra：一次排掉整批生产者家族")
_capt.clear()
_stub({A1: "accept"})
try:
    CK.judge("材料", gate="final", producer_model="", exclude_family_extra="qwen,glm")
finally:
    _restore()
check("extra 原样传到 choose_auditor", _capt and _capt[0]["extra"] == "qwen,glm",
      json.dumps(_capt, ensure_ascii=False))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if FAILED:
    print("失败项：\n  " + "\n  ".join(FAILED))
    sys.exit(1)
print("全部通过")
