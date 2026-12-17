#!/usr/bin/env python3
"""主题级双盲终审的回归测试。零 token、不联网、只写临时目录。

这一支锁三件事，都是"看起来有、其实没接上"的那类错：

1. **`judge_pair()` 必须被生产路径调用**。它写好了、导出了、注释写着
   "最终合并前"——但 2026-11-03 之前**没有任何生产代码调它**，只在测试里跑。
   双盲停在函数里，没停在链路上。这里钉住 `deliver()` 一定会走终审。
2. **第二个裁判不能把生产者的家族从排除名单里丢掉**。原来第二轮把
   `producer_model` 换成第一个裁判，生产者家族就此不再被排除——
   "双盲"的第二双眼睛可以正好是被审者自己的家族。
3. **独立性（blind）由家族集合重新算**，不信裁判自报：两个裁判同家族、
   或只有一个裁判、或家族查不到，都不许写成 `cross`。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

if not sys.platform.startswith("linux"):
    print(f"SKIP: 需要 Linux（pipeline 依赖 fcntl），当前 {sys.platform}")
    sys.exit(0)

from agent_stack.ops import checker as CK  # noqa: E402
from agent_stack import llm as _LLM  # noqa: E402
import pipeline as PL  # noqa: E402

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

print("\n[D] 接线证明：deliver() 一定会跑主题级终审")
_tmp = Path(tempfile.mkdtemp(prefix="final-audit-"))
_old_topics = PL.TOPICS
_old_home = PL.HOME
_ok_pair = CK.judge_pair
_ok_send = getattr(PL, "notify", None)
try:
    PL.TOPICS = _tmp
    # 交付会往 ~/life/reports 落一份人读的报告：测试里把它引到临时目录，
    # 不然每次跑回归都往生产数据里丢一个文件。
    PL.HOME = _tmp
    calls: list[dict] = []

    def spy_pair(material, **kw):
        calls.append({"material": material, **kw})
        return {"verdict": "accept", "auditors": [
            {"model": A1, "family": CK.model_family(A1), "verdict": "accept"},
            {"model": A2, "family": CK.model_family(A2), "verdict": "accept"}]}

    CK.judge_pair = spy_pair
    tdir = _tmp / "t-demo"
    (tdir / "tasks").mkdir(parents=True)
    (tdir / "workspace").mkdir()
    (tdir / "tasks" / "t1-000000-verify.json").write_text(json.dumps({
        "producer_model": PRODUCER, "producer_family": CK.model_family(PRODUCER),
        "unresolved": ["未覆盖并发写同一 index 的情况"]}), encoding="utf-8")
    res = [{"id": "t1", "goal": "写一个报告", "state": "succeeded",
            "rounds": 1, "duration": 3.0, "note": "验证+盲审通过"}]
    text = PL.deliver("t-demo", "写报告", res, "light",
                      {"input": 1, "output": 2, "calls": 3})
    check("终审真的被调用（不是只在函数里存在）", len(calls) == 1, str(len(calls)))
    check("交付正文里看得见终审结论", "终审" in text and "独立性=cross" in text,
          text[-300:])
    _rec = json.loads((tdir / "final-audit.json").read_text(encoding="utf-8"))
    check("终审记录落盘且 blind=cross", _rec.get("blind") == "cross",
          json.dumps(_rec, ensure_ascii=False)[:200])
    _fams = {CK.model_family(PRODUCER)}
    _covered = {x for x in str(calls[0].get("exclude_family_extra") or "").split(",") if x}
    if calls[0].get("producer_model"):
        _covered.add(CK.model_family(calls[0]["producer_model"]))
    check("终审把**全部**生产者家族挡在外面（代表模型 + extra 合起来）",
          _fams <= _covered, f"extra={calls[0].get('exclude_family_extra')!r} "
                             f"rep={calls[0].get('producer_model')!r}")
    check("终审用高 rank 档（gate=final）", calls[0].get("gate") == "final",
          str(calls[0].get("gate")))
    check("未解决项进了终审材料", "并发写同一 index" in calls[0]["material"],
          calls[0]["material"][-200:])

    print("\n[E] 独立性不许说谎")
    rec_path = tdir / "final-audit.json"

    def run_pair(auds):
        calls.clear()
        CK.judge_pair = lambda material, **kw: {
            "verdict": "accept", "auditors": auds}
        PL.final_blind_audit("t-demo", "写报告", res)
        return json.loads(rec_path.read_text(encoding="utf-8"))

    r = run_pair([{"model": A1, "family": "gpt-oss", "verdict": "accept"},
                  {"model": "glm-4x", "family": "glm", "verdict": "accept"}])
    check("两个裁判之一是生产者同家族 → self",
          run_pair([{"model": PRODUCER, "family": PFAM, "verdict": "accept"},
                    {"model": A2, "family": "gemini", "verdict": "accept"}])["blind"] == "self")
    check("两个裁判彼此同家族 → self（同一双眼睛看两遍）",
          run_pair([{"model": A1, "family": "gpt-oss", "verdict": "accept"},
                    {"model": "gpt-mini", "family": "gpt-oss", "verdict": "accept"}])["blind"] == "self")
    check("只有一个裁判 → unknown（不能声称双盲）",
          run_pair([{"model": A1, "family": "gpt-oss", "verdict": "accept"}])["blind"] == "unknown")
    check("家族查不到 → unknown",
          run_pair([{"model": "x", "family": "", "verdict": "accept"},
                    {"model": "y", "family": "gemini", "verdict": "accept"}])["blind"] == "unknown")
    check("两族互异且都不在生产者里 → cross", r["blind"] == "cross", json.dumps(r)[:200])

    print("\n[F] 没合并任何任务时不烧裁判")
    calls.clear()
    CK.judge_pair = spy_pair
    _v = PL.final_blind_audit("t-demo", "写报告",
                              [{"id": "t1", "goal": "g", "state": "failed",
                                "rounds": 1, "duration": 1.0, "note": ""}])
    check("全失败 → 跳过终审（verdict=skipped）", _v.get("verdict") == "skipped",
          json.dumps(_v, ensure_ascii=False)[:160])
    check("跳过时一次模型都没调", not calls, str(len(calls)))

    print("\n[G] 终审不放行时必须写在人看到的那一份里")
    CK.judge_pair = lambda material, **kw: {
        "verdict": "revise", "disagreement": True,
        "auditors": [{"model": A1, "family": "gpt-oss", "verdict": "accept"},
                     {"model": A2, "family": "gemini", "verdict": "revise"}],
        "reasons": ["两个家族裁判意见相反"]}
    _t2 = PL.deliver("t-demo", "写报告", res, "light",
                     {"input": 1, "output": 2, "calls": 3})
    check("正文点名'需复核'", "需复核" in _t2, _t2[-300:])
    check("正文带上未放行的理由", "意见相反" in _t2, _t2[-300:])
finally:
    PL.TOPICS = _old_topics
    PL.HOME = _old_home
    CK.judge_pair = _ok_pair

print("\n[H] 静态：生产路径里必须真的引用 judge_pair")
_src = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
check("pipeline.py 调用 CK.judge_pair（而不是只 import 了 checker）",
      "CK.judge_pair(" in _src, "找不到调用")
check("deliver() 里调 final_blind_audit",
      "final_blind_audit(topic, goal, results)" in _src, "找不到调用")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if FAILED:
    print("失败项：\n  " + "\n  ".join(FAILED))
    sys.exit(1)
print("全部通过")
