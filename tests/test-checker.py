#!/usr/bin/env python3
"""检查者（verify + audit）的判定层回归测试。零 token、不联网、不碰生产数据。

锁四件事，每一件都是实测踩过的：

1. **同一份产物、两个不同家族的裁判给出相反结论时**，不许静默取一个——
   分歧本身是最有信息量的结果，必须被记下来并降级成 revise。
2. **`verify_commands` 为空 / 全是恒真命令**时，不许当成"已验证"。
   实测 27 份提案里 11 份（41%）根本没声明命令，而 `run_checks([])` 返回 True。
3. **`infra` 不是"判不过"**：审计模型没返回结果时，不许进三振、不许冷却。
   实测 14 次审计故障全部被记成"审计未通过：error"。
4. **选裁判按家族和档位**，不按模型名字符串——`gpt-oss-120b` 与
   `openai/gpt-oss-120b` 是同一个底座模型，按名字排除等于没排除。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from unittest.mock import patch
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


from _fixtures import offline_model_config
offline_model_config()
from agent_stack.ops import checker as CK  # noqa: E402

print("\n[A] 家族：rank 表优先，别名必须同族")
# 这一条是整套"跨家族盲审"的地基。providers.family() 对未登记的模型
# 退化成"名字切分"，会把同一个模型裂成两个家族（gpt-oss-120b / openai）。
check("gpt-oss-120b 与 openai/gpt-oss-120b 同族",
      CK.model_family("gpt-oss-120b") == CK.model_family("openai/gpt-oss-120b")
      == "gpt-oss",
      f"{CK.model_family('gpt-oss-120b')} vs "
      f"{CK.model_family('openai/gpt-oss-120b')}")
check("Qwen3.5-397B-A17B 与 qwen/qwen3.8-27b 同族（qwen）",
      CK.model_family("Qwen3.5-397B-A17B") == "qwen",
      CK.model_family("Qwen3.5-397B-A17B"))
# `GPT OSS 120B` 是 rank 表里 clod 上游的写法。它和 gpt-oss-120b 是同一个
# 底座；判成两个家族，执行者 gpt-oss、裁判 GPT OSS 就会"跨家族"通过，
# 实际仍是同一个模型自审。
check("GPT OSS 120B 也归一到 gpt-oss",
      CK.model_family("GPT OSS 120B") == "gpt-oss",
      CK.model_family("GPT OSS 120B"))
check("未知模型不抛异常", isinstance(CK.model_family("no-such-model-xyz"), str))
check("空模型名返回空", CK.model_family("") == "")
_unk = CK.choose_auditor("", gate="execute")
check("实现者未知 → degraded，且不声称跨家族",
      _unk["degraded"] is True and _unk["cross_family"] is False,
      str({k: _unk.get(k) for k in ("model", "degraded",
                                    "cross_family", "why")})[:200])

print("\n[B] 选裁判：档位 + 跨家族 + 跨厂商")
check("五道交接闸门 + 自改线都有档位",
      all(g in CK.GATE_POLICY for g in
          ("discovery", "plan", "execute", "assembly", "final", "life")),
      str(sorted(CK.GATE_POLICY)))
# 登记表的键集必须**就是** `contracts.ReviewGate` 的值 + `life`。
# 对不上时不会报错：`GATE_POLICY.get(gate) or GATE_POLICY["execute"]`
# 会静默借用 execute 档，而提示词也一起被借走——审查看起来在跑，
# 问的却是另一个问题。
from agent_stack.contracts import ReviewGate as _RG
check("档位表覆盖 ReviewGate 全部值",
      {g.value for g in _RG} <= set(CK.GATE_POLICY),
      f"缺 {sorted({g.value for g in _RG} - set(CK.GATE_POLICY))}")
check("档位表没有孤儿键",
      set(CK.GATE_POLICY) <= {g.value for g in _RG} | {"life"},
      str(sorted(set(CK.GATE_POLICY) - {g.value for g in _RG} - {"life"})))
check("提示词的问法与档位同一键集",
      set(CK._GATE_ASK) == set(CK.GATE_POLICY),
      f"ask-档={sorted(set(CK._GATE_ASK) - set(CK.GATE_POLICY))} "
      f"档-ask={sorted(set(CK.GATE_POLICY) - set(CK._GATE_ASK))}")
# v2 调用方还在传 `explore`。它必须**显式**别名到 discovery，
# 而不是靠"恰好和 execute 同档"混过去。
check("explore 别名到 discovery", CK.canon_gate("explore") == "discovery",
      CK.canon_gate("explore"))
check("别名后的档位与 discovery 一致",
      CK.choose_auditor("openai/gpt-oss-120b", gate="explore")["model"] ==
      CK.choose_auditor("openai/gpt-oss-120b", gate="discovery")["model"])
check("没登记的名字会被认出来",
      CK.unknown_gate("typo-gate") and not CK.unknown_gate("assembly"))
_p_typo = CK.choose_auditor("openai/gpt-oss-120b", gate="typo-gate")
check("未登记闸门不静默：degraded 且 why 说出名字",
      _p_typo["degraded"] is True and "typo-gate" in _p_typo["why"],
      _p_typo["why"])
pick = CK.choose_auditor("openai/gpt-oss-120b", gate="execute")
check("能选出裁判", bool(pick["model"]), str(pick))
check("不是生产者家族", pick["family"] != "gpt-oss", f"{pick['family']}")
check("中间闸门不占最高分（<= 43）", 0 < pick["score"] <= 43, f"{pick['score']}")
final = CK.choose_auditor("openai/gpt-oss-120b", gate="final")
check("最终闸门用高 rank（>= 44）", final["score"] >= 44, f"{final['score']}")
check("最终闸门仍跨家族", final["family"] != "gpt-oss", final["family"])
check("候补里不带生产者家族",
      all(c["family"] != "gpt-oss" for c in pick["candidates"]),
      str([c["family"] for c in pick["candidates"]]))
check("降级会说明原因（不静默）",
      pick["degraded"] is False and isinstance(pick["why"], str), pick["why"])

print("\n[B2] 候选池：死条目永不选，busy 只在没得选时用")
# 717 条 rank 里 no_key 323 / busy 164 / gone 41。选到 no_key 是确定会失败的
# 一次调用；但整池都 busy 时判"无候选"会让闸门停摆，所以 busy 降级保留。
_ROWS = [
    {"model": "dead/model", "family": "gemini", "provider": "p1",
     "score": 43, "state": "no_key"},
    {"model": "gone/model", "family": "qwen", "provider": "p2",
     "score": 43, "state": "gone"},
    {"model": "busy/model", "family": "gemini", "provider": "p3",
     "score": 43, "state": "busy"},
    {"model": "ok/model", "family": "qwen", "provider": "p4",
     "score": 41, "state": "ok"},
]
_real_avail = CK._policy.available
CK._policy.available = lambda **kw: list(_ROWS)
try:
    p1 = CK.choose_auditor("openai/gpt-oss-120b", gate="execute")
    CK._policy.available = lambda **kw: [_ROWS[2]]      # 只剩 busy
    p2 = CK.choose_auditor("openai/gpt-oss-120b", gate="execute")
    CK._policy.available = lambda **kw: [_ROWS[0], _ROWS[1]]   # 全是死的
    p3 = CK.choose_auditor("openai/gpt-oss-120b", gate="execute")
finally:
    CK._policy.available = _real_avail

check("优先选 ok 的", p1["model"] == "ok/model", p1["model"])
check("绝不低于 no_key/gone",
      p1["model"] not in ("dead/model", "gone/model"))
check("整池只剩 busy 时降级用它（不停摆）", p2["model"] == "busy/model", p2["model"])
check("全是死条目 → 明确返回无候选", p3["model"] == "" and p3["degraded"] is True)

print("\n[C] 证据强度：空 / 恒真 / 真验证")
check("空列表 = none", CK.evidence_strength([]) == "none")
check("None = none", CK.evidence_strength(None) == "none")
check("全是 true = weak", CK.evidence_strength(["true", "exit 0"]) == "weak")
check("纯 echo = weak", CK.evidence_strength(["echo ok"]) == "weak")
check("只 test -f = weak", CK.evidence_strength(["test -f a.md"]) == "weak")
check("bash -c 包着的 test -f 也是 weak（剥壳后判）",
      CK.evidence_strength(["bash -c 'test -f a.md'"]) == "weak",
      CK.evidence_strength(["bash -c 'test -f a.md'"]))
check("bash -c 包着真命令仍是 ok",
      CK.evidence_strength(["bash -c 'python3 tests/test-core.py'"]) == "ok")
check("真跑命令 = ok",
      CK.evidence_strength(["python3 tests/test-core.py"]) == "ok")
check("空声明必须写进给裁判的话里",
      "未声明" in CK.describe_evidence([]), CK.describe_evidence([]))
check("有命令时带上命令原文",
      "test-core" in CK.describe_evidence(["python3 tests/test-core.py"]))

print("\n[D] 裁决归类：error 一律等于 infra")
v_err = CK.normalize({"verdict": "error", "reasons": ["__ERROR__ HTTP 502"]})
check("上游故障 → infra", v_err["infra"] is True)
check("classify(上游故障) = infra", CK.classify(v_err) == "infra")
v_rej = CK.normalize({"verdict": "reject", "reasons": ["x"]})
check("真驳回 infra=False", v_rej["infra"] is False and CK.classify(v_rej) == "reject")
v_man = CK.normalize({"verdict": "manual"})
check("manual 不被兜底成 reject", CK.classify(v_man) == "manual")
check("空 verdict 当 infra", CK.classify({"verdict": ""}) == "infra")
# 两套词汇：盲审 pass/reject，闸门 accept/revise/abandon。只认一套会静默出错。
check("闸门 accept 不被改成 error", CK.normalize({"verdict": "accept"})["verdict"] == "accept")
check("accept 归为 pass", CK.classify({"verdict": "accept"}) == "pass")
check("revise 归为 reject（对放行而言）", CK.classify({"verdict": "revise"}) == "reject")
check("abandon 归为 reject", CK.classify({"verdict": "abandon"}) == "reject")
check("accept infra=False", CK.normalize({"verdict": "accept"})["infra"] is False)
v_full = CK.normalize({"verdict": "pass", "confidence": 0.9},
                      producer_model="openai/gpt-oss-120b",
                      auditor="Qwen3.5-397B-A17B", evidence="ok",
                      gate="life", now="2026-11-01 20:00:00")
check("记录裁判家族", v_full["auditor_family"] == "qwen", v_full["auditor_family"])
check("记录是否跨家族", v_full["cross_family"] is True)
check("记录证据强度", v_full["evidence"] == "ok")
check("记录闸门与时间", v_full["gate"] == "life" and v_full["audited_at"])

print("\n[E] 双裁判：结论相反时不许静默取一")
same = CK.reconcile(CK.normalize({"verdict": "pass", "reasons": ["a"]}),
                    CK.normalize({"verdict": "pass", "reasons": ["b"]}))
check("两个都 pass → accept", same["verdict"] == "pass" and not same["disagreement"])
diff = CK.reconcile(CK.normalize({"verdict": "pass", "reasons": ["看着没问题"]}),
                    CK.normalize({"verdict": "reject", "reasons": ["与基线冲突"]}))
check("一 pass 一 reject → revise", diff["verdict"] == "revise", str(diff.get("verdict")))
check("分歧被标记出来", diff["disagreement"] is True)
check("两边理由都保留", len(diff["reasons"]) == 2, str(diff["reasons"]))
check("两边裁判都记录", len(diff["auditors"]) == 2)
inf = CK.reconcile(CK.normalize({"verdict": "pass"}),
                   CK.normalize({"verdict": "error", "reasons": ["超时"]}))
check("任一方 infra → 整体 infra", CK.classify(inf) == "infra")

print("\n[F] 回合策略：**回合用完不等于放行**")
rev = {"verdict": "revise"}
check("第 0 回合 revise → 回到生产者", CK.decide(rev, 0, "execute") == "revise")
check("预算用完仍不合格 → blocked（不是放行）",
      CK.decide(rev, 1, "execute") == "blocked", CK.decide(rev, 1, "execute"))
check("blocked 仍然算「拦」", CK.blocks(rev) is True)
check("abandon 立即终止", CK.decide({"verdict": "abandon"}, 0, "execute") == "abandon")
check("第一次就够好 → 直接过（不为了优化而优化）",
      CK.decide({"verdict": "accept"}, 0, "execute") == "accept")
check("infra 走 infra", CK.decide({"verdict": "error"}, 0, "execute") == "infra")
check("final 只有 1 回合：一次不过就 blocked",
      CK.decide(rev, 0, "final") == "blocked")

print("\n[F2] 硬闸门：不是明确通过就拦")
check("accept 不拦", CK.blocks({"verdict": "accept"}) is False)
check("revise 拦", CK.blocks({"verdict": "revise"}) is True)
check("reject 拦", CK.blocks({"verdict": "reject"}) is True)
check("abandon 拦", CK.blocks({"verdict": "abandon"}) is True)
check("manual 拦（该人来，不该自动过）", CK.blocks({"verdict": "manual"}) is True)
check("infra 默认也拦（没审过的东西不能当成没问题）",
      CK.blocks({"verdict": "error"}) is True)
check("infra 可以显式放过（事后复核用）",
      CK.blocks({"verdict": "error"}, on_infra="pass") is False)
check("infra 不是失败（outcome 里是让路）", CK.decide({"verdict": "error"}) == "infra")
# 曾经的真 bug：终审 1 回合，decide 直接给"别再返工了"，调用方当放行 →
# 判了 revise 的产物照样合并。现在 blocked 就是"不通过"，两者不会再混。
check("终审 revise：decide=blocked 且 blocks=True（两个口径一致）",
      CK.decide({"verdict": "revise"}, 0, "final") == "blocked"
      and CK.blocks({"verdict": "revise"}) is True)

print("\n[F3] 自相矛盾的 accept 必须降级（带着问题不能放行）")
v_bad1 = CK.normalize({"verdict": "accept",
                       "defects": [{"where": "a.md:3", "what": "写错了"}]})
check("accept 但列了缺陷 → revise", v_bad1["verdict"] == "revise", str(v_bad1)[:100])
check("降级理由写进 reasons", "自相矛盾" in " ".join(v_bad1["reasons"]))
v_bad2 = CK.normalize({"verdict": "accept", "complete": False})
check("accept 但自称不完整 → revise", v_bad2["verdict"] == "revise", str(v_bad2)[:100])
v_ok = CK.normalize({"verdict": "accept", "complete": True, "defects": []})
check("干净的 accept 保持 accept", v_ok["verdict"] == "accept" and not v_ok.get("downgraded"))
check("未分级缺陷不能混成备注放行",
      CK.normalize({"verdict": "pass", "defects": ["小提示"]})["verdict"] == "revise")
check("明确 minor 仅建议，不阻塞",
      CK.normalize({"verdict": "pass", "defects": [{"severity": "minor", "what": "建议"}]})["verdict"] == "pass")

print("\n[G] 重复方向：确定性预筛（不花模型调用）")
hist = ["给 docs/ARCHITECTURE.md 补上子命令说明", "把 test-core 的断言按模块拆分"]
check("同一句话 → 判重",
      CK.looks_duplicate("给 docs/ARCHITECTURE.md 补上子命令说明", hist) != "")
check("不同方向 → 不判重",
      CK.looks_duplicate("给 memory 加一个 30 天蒸馏脚本", hist) == "",
      CK.looks_duplicate("给 memory 加一个 30 天蒸馏脚本", hist))
check("空历史不判重", CK.looks_duplicate("任意", []) == "")

print("\n[H] life.audit()：失败要打 infra 标记并落盘")
import life as L  # noqa: E402
import agent_stack.core.outcome as OUT  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    L.ATTEMPTS = root / "attempts"
    aid = "20261101-999999"
    d = L.ATTEMPTS / aid
    (d / "artifact").mkdir(parents=True)
    (d / "artifact" / "a.md").write_text("# 产物\n内容\n", encoding="utf-8")
    (d / "proposal.json").write_text(json.dumps({
        "problem": "补一份说明", "kind": "code",
        "targets": [{"artifact": "a.md", "dest": "docs/TEST-C.md"}],
        "acceptance": ["文件存在"], "verify_commands": [],
    }, ensure_ascii=False), encoding="utf-8")
    (d / "model.txt").write_text("openai/gpt-oss-120b", encoding="utf-8")

    L.ground_truth = lambda: "（测试用事实基线）"   # 不真的去跑 life.py --help
    # 审计现在优先走带工具的会话（role_json），失败才回落到 complete_json。
    # "上游全挂"必须两条路都挂；只 mock 后者会让测试真的去问一次模型，
    # 结果拿到 pass，测的就不再是故障归类了。
    L.role_json = lambda *a, **k: {}
    _orig_audit_cj = L.LLM.complete_json
    L.LLM.complete_json = lambda *a, **k: {         # 模拟上游全挂
        "verdict": "error", "reasons": ["__ERROR__ HTTP 502"]}

    try:
        v = L.audit(aid)
    finally:
        L.LLM.complete_json = _orig_audit_cj
    check("审计故障 → infra=True", v.get("infra") is True, str(v)[:160])
    check("审计故障 → classify=infra", CK.classify(v) == "infra")
    check("失败也写 verdict.json", (d / "verdict.json").is_file())
    saved = json.loads((d / "verdict.json").read_text(encoding="utf-8"))
    check("落盘的裁决也带 infra", saved.get("infra") is True)
    check("落盘记录了证据强度（空声明 = none）",
          saved.get("evidence_strength") == "none", str(saved.get("evidence_strength")))
    check("落盘的证据描述说明了'未声明'",
          "未声明" in str(saved.get("evidence")), str(saved.get("evidence"))[:80])
    check("落盘记录了闸门", saved.get("gate") == "life")
    check("infra 走 outcome 的让路分支（不计三振）",
          OUT.is_noop(OUT.make("infra")) and not OUT.is_failure(OUT.make("infra")))

print("\n[I] 与 outcome 的口径一致")
check("infra 在 NOT_FAILURE 里（不计三振）", "infra" in OUT.NOT_FAILURE)
check("manual 在 NOT_FAILURE 里（该人来，不是失败）", "manual" in OUT.NOT_FAILURE)
check("error 不在 NOT_FAILURE 里（真失败）", "error" not in OUT.NOT_FAILURE)

print("\n[J] 闸门 judge：候选轮转、归属、失败即 infra")
import agent_stack.llm as _LLM  # noqa: E402

_calls: list[str] = []


def _fake_first_fails(prompt, **kw):
    _calls.append(str(kw.get("model") or ""))
    if len(_calls) == 1:
        return {"verdict": "error", "reasons": ["__ERROR__ HTTP 429"]}
    return {"verdict": "accept", "score": 5, "auditor_model": kw.get("model")}


_orig_cj = _LLM.complete_json
_LLM.complete_json = _fake_first_fails
try:
    g_ok = CK.judge("材料正文", gate="execute", producer_model="openai/gpt-oss-120b")
finally:
    _LLM.complete_json = _orig_cj

check("第一个候选挂了会换第二个", len(_calls) == 2, str(_calls))
check("裁决归到真正答话的那个", g_ok.get("auditor_model") == _calls[1], str(g_ok)[:120])
check("裁判不是生产者家族", CK.model_family(_calls[0]) != "gpt-oss", _calls[0])
check("accept 不拦", CK.blocks(g_ok) is False and CK.classify(g_ok) == "pass")
check("带上闸门与档位信息",
      g_ok.get("gate") == "execute" and float(g_ok.get("auditor_rank") or 0) > 0)

_LLM.complete_json = lambda *a, **k: {"verdict": "error", "reasons": ["__ERROR__ 全挂"]}
_fails: list[tuple[str, str]] = []
_orig_fail = _LLM.report_failure
_LLM.report_failure = lambda m, p="", r="": _fails.append((m, p)) or 0
try:
    g_bad = CK.judge("材料正文", gate="execute", producer_model="openai/gpt-oss-120b")
finally:
    _LLM.complete_json = _orig_cj
    _LLM.report_failure = _orig_fail

check("两个候选都挂 → infra", CK.classify(g_bad) == "infra")
check("infra 默认拦、可显式放过",
      CK.blocks(g_bad) is True and CK.blocks(g_bad, on_infra="pass") is False)
# 失败必须按**真实 provider** 记冷却，否则 available() 查不到，
# 同一个死模型会被反复选中（实测白等 180 秒）。
check("失败按真实 provider 记冷却",
      bool(_fails) and all(p for _m, p in _fails), str(_fails))

print("\n[J2] 共享预算：本地拒绝不计入已试模型，也不写 provider 冷却")
from agent_stack.gateways.model import attempts as BA      # noqa: E402
from agent_stack.gateways.model import gateway as GW       # noqa: E402
from agent_stack.gateways.model import rateplan as RP      # noqa: E402

_orig_choose = CK.choose_auditor
_orig_cj = _LLM.complete_json
_orig_fail = _LLM.report_failure
_budget_fails: list[tuple[str, str]] = []


def _budget_pick(producer_model, **kw):
    return {"model": "auditor-a", "family": "family-a", "provider": "p1",
            "score": 42, "degraded": False, "cross_family": True,
            "why": "预算测试候选",
            "candidates": [{"model": "auditor-a", "family": "family-a",
                            "provider": "p1", "score": 42},
                           {"model": "auditor-b", "family": "family-b",
                            "provider": "p2", "score": 41}]}


_client = GW._Client("http://127.0.0.1:9", "k", "p1")
with patch.object(CK, "choose_auditor", side_effect=_budget_pick), \
        patch.object(GW, "paid_block_reason", return_value=None), \
        patch.object(GW, "client_for", return_value=_client), \
        patch.object(RP, "gate", return_value=None), \
        patch.object(_client, "_post", return_value=(GW.ERR + " HTTP 503", None, None)) as http, \
        patch.object(_LLM, "report_failure",
                     side_effect=lambda m, p="", r="": _budget_fails.append((m, p))):
    budget = BA.Budget(limit=1, deadline=time.monotonic() + 60)
    token = BA.current.set(budget)
    try:
        g_budget = CK.judge("材料正文", gate="execute")
    finally:
        BA.current.reset(token)
        CK.choose_auditor = _orig_choose
        _LLM.complete_json = _orig_cj
        _LLM.report_failure = _orig_fail
_budget_reason = str((g_budget.get("reasons") or [""])[0])
check("一个真实失败 + 一个本地预算拒绝 → infra",
      CK.classify(g_budget) == "infra" and budget.used == 1, str(g_budget)[:200])
check("只计真正获准的候选", "实际尝试 1 个" in _budget_reason,
      _budget_reason)
check("保留次数与限额诊断", "ATTEMPT_BUDGET" in _budget_reason
      and "1/1" in _budget_reason, _budget_reason)
check("本地拒绝候选没有发 HTTP", http.call_count == 1,
      str(http.call_count))
check("只给真实失败候选写冷却", _budget_fails == [("auditor-a", "p1")],
      str(_budget_fails))

print("\n[J3] JSON 首试已获准、重试被预算拒绝：仍计一次真实尝试")
_retry_fails: list[tuple[str, str]] = []
with patch.object(CK, "choose_auditor", side_effect=_budget_pick), \
        patch.object(GW, "paid_block_reason", return_value=None), \
        patch.object(GW, "client_for", return_value=_client), \
        patch.object(RP, "gate", return_value=None), \
        patch.object(_client, "_post", return_value=("not json", 1, 1)) as retry_http, \
        patch.object(_LLM, "report_failure",
                     side_effect=lambda m, p="", r="": _retry_fails.append((m, p))):
    retry_budget = BA.Budget(limit=1, deadline=time.monotonic() + 60)
    token = BA.current.set(retry_budget)
    try:
        g_retry_budget = CK.judge("材料正文", gate="execute")
    finally:
        BA.current.reset(token)
_retry_budget_reason = str((g_retry_budget.get("reasons") or [""])[0])
check("JSON 首试计入真实尝试", "实际尝试 1 个" in _retry_budget_reason,
      _retry_budget_reason)
check("重试拒绝保留预算诊断", "ATTEMPT_BUDGET" in _retry_budget_reason
      and "1/1" in _retry_budget_reason, _retry_budget_reason)
check("JSON 场景只发一个 HTTP", retry_http.call_count == 1,
      str(retry_http.call_count))
check("JSON 首试后的本地拒绝不写冷却", _retry_fails == [],
      str(_retry_fails))

print("\n[K] 记忆：按会话隔离、同一目标连续、盲审读不到别人的")
from agent_stack.ops import reviewlog as RL  # noqa: E402

K1 = RL.key("topic-a", "explorer", "1")
K2 = RL.key("topic-a", "explorer", "2")
KE = RL.key("topic-a", "executor", "t1")
KF = RL.key("topic-a", "final")
K_OTHER = RL.key("topic-b", "explorer", "1")

check("同角色不同实例 = 不同键", K1 != K2, f"{K1} / {K2}")
check("不同目标 = 不同键", K1 != K_OTHER)
check("键里带 topic 和 role",
      K1.startswith("topic-a/explorer") and "1" in K1, K1)
check("键不含路径分隔符（不能写到别处去）",
      "/" not in K1.split("/", 1)[1], K1)

with tempfile.TemporaryDirectory() as td:
    log = RL.ReviewLog(td)
    log.append(K1, {"kind": "round", "round": 0, "verdict": "revise",
                    "feedback": "探索者1 的私房话：方向要收窄", "answer": "收到"})
    log.append(K2, {"kind": "round", "round": 0, "verdict": "accept",
                    "feedback": "探索者2 的另一件事"})

    check("隔离：探索者2 读不到探索者1 的记忆",
          all("探索者1" not in json.dumps(r, ensure_ascii=False)
              for r in log.history(K2)), str(log.history(K2))[:120])
    check("连续：探索者1 自己的记忆还在",
          len(log.history(K1)) == 1 and "探索者1" in json.dumps(
              log.history(K1), ensure_ascii=False))
    check("跨目标不串味", log.history(K_OTHER) == [])
    check("brief 是人话，不是 JSON",
          bool(log.brief(K1)) and "探索者1" in log.brief(K1)[0], str(log.brief(K1)))

    # 盲审视图：最终裁判只读得到自己的会话
    blind = log.blind({KF})
    log.append(KF, {"kind": "verdict", "verdict": "accept", "feedback": "最终结论"})
    check("盲审：最终裁判读不到执行者的记忆", blind.history(KE) == [])
    check("盲审：拦下来有计数（可观测）", blind.denied >= 1, str(blind.denied))
    check("盲审：自己那一条读得到", len(blind.history(KF)) == 1)

    # 会话字段对不上的行必须被丢掉（防文件被复用/改名后串味）
    bad = Path(td) / f"{K2}.jsonl"
    with bad.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"session": K1, "feedback": "冒名顶替"},
                           ensure_ascii=False) + "\n")
    check("冒名行被丢弃",
          all("冒名顶替" not in json.dumps(r, ensure_ascii=False)
              for r in log.history(K2)), str(log.history(K2))[-1:])

print("\n[L] 讨论：判定 → 追问 → 它回答 → 复判（记忆只在同一会话里连续）")
_SEQ = [
    {"verdict": "revise", "score": 2,
     "defects": [{"where": "docs/A.md:3", "what": "没有验证命令", "fix": "补一条"}],
     "suggestions": ["补 python3 tests/test-core.py"], "questions": ["你跑过吗"],
     "next_step": "补一条能跑的验证命令", "feedback": "先补证据",
     "auditor_model": "judge-1"},
    {"verdict": "accept", "score": 5, "auditor_model": "judge-2"},
]
_prompts: list[str] = []


def _fake_seq(prompt, **kw):
    _prompts.append(prompt)
    return _SEQ[min(len(_prompts) - 1, len(_SEQ) - 1)]


_asked: list[str] = []
_LLM.complete_json = _fake_seq
try:
    with tempfile.TemporaryDirectory() as td:
        log2 = RL.ReviewLog(td)
        d1 = CK.discuss("材料正文", gate="execute", producer_model="openai/gpt-oss-120b",
                        session=K1, log=log2, rounds=2,
                        respond=lambda q: _asked.append(q) or "我补了 test-core")
        check("讨论：问了对方一次", len(_asked) == 1, str(_asked))
        check("讨论：问的话是可执行的（带下一步）",
              "下一回合先做" in _asked[0], _asked[0][:80])
        check("讨论：复判后拿到 accept", d1.get("verdict") == "accept", str(d1)[:100])
        check("讨论：记了回合数", d1.get("rounds_used") == 1)
        check("讨论：第二次判定能看到它的回答",
              "我补了 test-core" in _prompts[1], _prompts[1][-300:])
        check("讨论：回合记录落进会话记忆", log2.rounds(K1) == 1, str(log2.rounds(K1)))
        check("讨论：记忆只在这一个会话里",
              log2.history(K2) == [] and log2.history(KE) == [])

        # infra 不写记忆：那不是"对这个人的判断"，写进去会让连续记录变脏
        _LLM.complete_json = lambda *a, **k: {"verdict": "error", "reasons": ["502"]}
        CK.discuss("材料", gate="execute", producer_model="openai/gpt-oss-120b",
                   session=KE, log=log2, rounds=1)
        check("讨论：裁判没跑成时不写记忆", log2.history(KE) == [],
              str(log2.history(KE))[:120])
        _LLM.complete_json = _fake_seq

        # 连续：同一个会话再来一次 → 材料里要带上上次说过什么（连续）
        _prompts.clear()
        _SEQ[0] = {"verdict": "accept", "score": 5, "auditor_model": "judge-3"}
        CK.discuss("材料正文 v2", gate="execute", producer_model="openai/gpt-oss-120b",
                   session=K1, log=log2, rounds=1)
        check("连续：新一轮能看到上次的结论",
              "上次" in _prompts[0] or "先补证据" in _prompts[0], _prompts[0][:400])

        # 改两轮还是不合格 → blocked（**不放行**），不是"回合用完就让它过"
        _prompts.clear()
        _SEQ[0] = {"verdict": "revise", "score": 1, "defects": ["还是不行"],
                   "auditor_model": "judge-4"}
        _SEQ[1] = {"verdict": "revise", "score": 1, "defects": ["还是不行"],
                   "auditor_model": "judge-5"}
        d3 = CK.discuss("材料正文 v3", gate="execute", producer_model="openai/gpt-oss-120b",
                        session=K2, log=log2, rounds=2, respond=lambda q: "改了")
        check("改两轮仍不过 → blocked", d3.get("action") == "blocked", str(d3.get("action")))
        check("blocked 明确标记（调用方不会误当通过）", d3.get("blocked") is True)
        check("blocked 仍然算拦", CK.blocks(d3) is True)
finally:
    _LLM.complete_json = _orig_cj

print("\n[裁判没看到产物 ≠ 产物不行]")
# 实测 2026-11-02 05:34：产物 6398 字节就在 `artifact/test_daily_review.py`，
# 而裁判（Qwen3.5-397B，账本里 27% 成功率）的驳回理由是
# 「本次输入仅含 1、2，缺 3」——它没看到产物正文。
#
# 按 reject 处理会连锁三件事：这个问题进 2 小时退避、conductor 记一次失败、
# 还长出一颗假教训种子。全都建立在一句幻觉上。
_PART_OK = ["### 产物 x.py\n```\nprint(1)\n```"]
_PART_MISSING = ["### 产物 x.py\n（缺失）"]
check("输入缺产物 + 产物其实在 → 判「裁判没干活」",
      L.judge_lost_input({"verdict": "reject",
                          "reasons": ["本次输入仅含 1、2，缺 3"]}, _PART_OK) is True)
check("输入缺产物 + 产物真的缺 → 裁判说得对，不算裁判失职",
      L.judge_lost_input({"verdict": "reject",
                          "reasons": ["本次输入仅含 1、2，缺 3"]},
                         _PART_MISSING) is False)
check("宽泛的「产物未提供…」不算（那是对范围理解错了，另一类问题）",
      L.judge_lost_input({"verdict": "reject",
                          "defects": ["产物未提供被测试的实现代码"]},
                         _PART_OK) is False)
check("pass 不在此列",
      L.judge_lost_input({"verdict": "pass"}, _PART_OK) is False)
check("普通驳回理由不在此列",
      L.judge_lost_input({"verdict": "reject",
                          "reasons": ["验收标准未满足"]}, _PART_OK) is False)
check("空输入不崩", L.judge_lost_input({}, []) is False)

print("\n[改门控本体：双盲 + 高 rank 终审]")
# 用户 2026-11-02：「允许他修改 life.py，但要跟 topic 的最终检查一样，
# 双重盲审，最后用高 rank 模型审查」。
# life.py 是审计器+落地器，改它等于"被审计者改审计标准"（I5 的洞）。
# 原来靠冻结挡住，代价是它也修不了自己的主循环。现在换重闸而不是拆闸。
check("scripts/life.py 是关键目标",
      L.is_critical({"targets": [{"dest": "scripts/life.py"}]}) is True)
check("带仓库名前缀也认（agent-stack/scripts/life.py）",
      L.is_critical({"targets": [{"dest": "agent-stack/scripts/life.py"}]}) is True)
check("src/agent_stack/ops/checker.py 也是（改它就能给自己挑软裁判）",
      L.is_critical({"targets": [{"dest": "src/agent_stack/ops/checker.py"}]}) is True)
check("src/agent_stack/flow/plan_check.py 也是（任务线的闸门）",
      L.is_critical({"targets": [{"dest": "src/agent_stack/flow/plan_check.py"}]}) is True)
check("tests/x.py 不是", L.is_critical({"targets": [{"dest": "tests/x.py"}]}) is False)
check("空 targets 不崩", L.is_critical({}) is False)

# 三个裁判必须来自三个不同家族：否则"双重盲审"就是同一双眼睛看两遍。
_A = CK.choose_auditor("ddgw/tinfoil/gpt-oss-120b", gate="life")
_B = CK.choose_auditor("ddgw/tinfoil/gpt-oss-120b", gate="life",
                      exclude_family_extra=str(_A["family"]))
_F = CK.choose_auditor("ddgw/tinfoil/gpt-oss-120b", gate="final",
                      exclude_family_extra=f"{_A['family']},{_B['family']}")
check("第二裁判与第一裁判不同家族",
      _B["family"] != _A["family"], f"{_A['family']} vs {_B['family']}")
check("终审与前两位都不同家族",
      _F["family"] not in (_A["family"], _B["family"]),
      f"{_F['family']} vs {_A['family']}/{_B['family']}")
check("终审走 final 档（高 rank）", _F["score"] >= 44.0, str(_F["score"]))

# 多家族排除：逗号分隔要真的生效
import agent_stack.llm.policy as _P  # noqa: E402
check("_family_set 解析逗号分隔", _P._family_set("a,b , c") == {"a", "b", "c"})
check("_family_set 空串 → 空集（不排除任何家族）", _P._family_set("") == set())
_rows = _P.available(exclude_family=f"{_A['family']},{_B['family']}")
_left = {r.get("family") for r in _rows} & {_A["family"], _B["family"]}
check("available 同时排除两个家族", not _left, str(_left))

print("\n[三道盲审怎么合并：任何一道不是 pass，就按最坏的那道定]")
_P = {"tag": "第一盲审", "model": "m1", "verdict": "pass"}
_Q = {"tag": "第二盲审", "model": "m2", "verdict": "pass"}
_R = {"tag": "高rank终审", "model": "m3", "verdict": "pass"}
_last = {"verdict": "pass", "auditor_model": "m3", "auditor_family": "glm",
         "reasons": [], "defects": []}
_m = L.merge_audit_rounds([_P, _Q, _R], _last, "m3")
check("三道全 pass → pass", _m["verdict"] == "pass")
check("三道全 pass → 不标 infra", not _m.get("infra"))

_m2 = L.merge_audit_rounds([_P, {**_Q, "verdict": "reject"}, _R],
                           {**_last, "reasons": ["x"]}, "m3")
check("2 pass 1 reject → reject（不搞多数通过）", _m2["verdict"] == "reject")
check("驳回理由里点名是哪一道、哪个模型",
      any("第二盲审" in x and "m2" in x for x in _m2["reasons"]), str(_m2["reasons"]))

_m3 = L.merge_audit_rounds([_P, {**_Q, "verdict": "error"}, _R], _last, "m3")
check("有 error → error 且 infra=True（'没判出来'不等于'通过了'）",
      _m3["verdict"] == "error" and _m3.get("infra") is True)

_m4 = L.merge_audit_rounds([_P, _Q, {**_R, "verdict": "reject"},
                            {**_Q, "verdict": "error"}], _last, "m3")
check("reject 和 error 同时出现 → error 优先", _m4["verdict"] == "error")

_m5 = L.merge_audit_rounds([], _last, "m3")
check("没有轮次 → 用传入的结论（不凭空造一个 reject）", _m5["verdict"] == "pass")
check("空输入不崩", L.merge_audit_rounds([], {}, "x") == {})

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
