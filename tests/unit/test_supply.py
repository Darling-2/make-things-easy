#!/usr/bin/env python3
"""模型供给的自优化层 —— 学出来的规则必须真的改变选型，且绝不影响主路径。

这个文件钉四件事：
  [A] learn()：从 calls.jsonl 学出 429 节奏（spacing_s）、按 kind 质量、
      供应商突发——每个数字都能从构造的账本行里手算出来；
  [B] policy._order 的供给压位：同档同分的两个模型，"刚用过/高突发/本
      kind 低质量"的必须被压到后面——这是"不要短时间连续调用相同供应商
      相同模型"与"按请求匹配"的落地；
  [C] 主路径免疫：供给文件缺失/损坏/为空时 _order 结果与原序一致——
      软压位绝不能变成新的单点故障；
  [D] due.py 的 supply_learn 任务形状合法（systemd-run 派发格式）。
全程临时文件，不调模型、不碰真实账本。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = tempfile.mkdtemp(prefix="supply-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_SUPPLY_FILE"] = str(Path(tmp) / "model-supply.json")

from agent_stack.gateways.model import supply  # noqa: E402
from agent_stack.gateways.model import usage  # noqa: E402

try:
    # ── [A] 学习 ────────────────────────────────────────────
    print("\n[A] learn：429 节奏 / 按 kind 质量 / 供应商突发")
    ledger = Path(tmp) / ".hermes" / "state" / "llm" / "calls.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    rows = []
    # 模型 m1（provider pv1）：429 节奏教学在 60s 前完成（1s 间隔连打 → 429
    # → 5s 后成功）；随后 60s 内再连打 6 次（供应商突发压位的靶子），
    # 最后一次在 0.5s 前（新鲜度压位的靶子）。
    t = now - 120
    for i in range(5):
        rows.append({"ts": t + i, "model": "m1", "prov": "pv1", "agent": "a",
                     "kind": "code", "ok": 1, "ms": 900, "err": "", "probe": 0})
    rows.append({"ts": t + 5, "model": "m1", "prov": "pv1", "agent": "a",
                 "kind": "code", "ok": 0, "ms": 0, "err": "HTTP 429", "probe": 0})
    rows.append({"ts": t + 10, "model": "m1", "prov": "pv1", "agent": "a",
                 "kind": "code", "ok": 1, "ms": 900, "err": "", "probe": 0})
    for i in range(6):
        rows.append({"ts": now - 55 + i, "model": "m1", "prov": "pv1",
                     "agent": "a", "kind": "code", "ok": 1, "ms": 900,
                     "err": "", "probe": 0})
    rows.append({"ts": now - 0.5, "model": "m1", "prov": "pv1", "agent": "a",
                 "kind": "code", "ok": 1, "ms": 900, "err": "", "probe": 0})
    # m2（provider pv2）：review 上 4 次全败（kind 质量惩罚的靶子）
    for i in range(4):
        rows.append({"ts": now - 600 + i, "model": "m2", "prov": "pv2",
                     "agent": "a", "kind": "review", "ok": 0, "ms": 900,
                     "err": "EMPTY", "probe": 0})
    # m2 code 上 6 次全成（证明惩罚是按 kind 的，不是给模型判死刑）
    for i in range(6):
        rows.append({"ts": now - 900 + i, "model": "m2", "prov": "pv2",
                     "agent": "a", "kind": "code", "ok": 1, "ms": 800,
                     "err": "", "probe": 0})
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows),
                      encoding="utf-8")

    r = supply.learn()
    check("learn 成功且写了供给文件", r.get("ok")
          and Path(os.environ["AGENT_STACK_SUPPLY_FILE"]).is_file(), str(r))
    st = supply.state()
    m1 = (st.get("models") or {}).get("m1") or {}
    check("429 节奏学出 spacing（≥ 下限 2s，且认识到 5s 干净间隔）",
          m1.get("spacing_s", 0) >= 2.0 and m1.get("gaps_429") == 1,
          str(m1))
    m2 = (st.get("models") or {}).get("m2") or {}
    kq = (m2.get("kinds") or {}).get("review") or {}
    check("按 kind 质量：m2 的 review 记成 0/4",
          kq.get("calls") == 4 and kq.get("ok_rate") == 0, str(kq))
    kqc = (m2.get("kinds") or {}).get("code") or {}
    check("同模型 code 满成功率（惩罚是按 kind 的）",
          kqc.get("ok_rate") == 1.0, str(kqc))
    pv = (st.get("providers") or {}).get("pv1") or {}
    check("供应商突发峰值被记录（pv1 连打 6 次在 60s 内）",
          pv.get("burst60_peak", 0) >= 6, str(pv))

    # ── [B] 排序压位 ────────────────────────────────────────
    print("\n[B] _order 供给压位：刚用过/高突发/本 kind 低质量 的被压后")
    from agent_stack.gateways.model import policy as P

    def row(model, provider, score=44, group="g"):
        return {"model": model, "provider": provider, "score": score,
                "group": group, "key": f"{model}@{provider}"}

    # B1：模型间距——m1 刚用过（账本最后一行就是它），同档同分的 m3 没用过
    rows_b = [row("m1", "pv1"), row("m3", "pv3")]
    ordered = P._order([dict(r) for r in rows_b], 0, None, "code")
    check("刚用过的 m1 被压到没用过的 m3 之后",
          [r["model"] for r in ordered] == ["m3", "m1"],
          str([r["model"] for r in ordered]))

    # B2：kind 质量——m2 在 review 上 0/4，同档同分的 m4 干净
    rows_b2 = [row("m2", "pv2"), row("m4", "pv4")]
    ordered2 = P._order([dict(r) for r in rows_b2], 0, None, "review")
    check("review 上 0/4 的 m2 被压到干净的 m4 之后（按 kind 匹配）",
          [r["model"] for r in ordered2] == ["m4", "m2"],
          str([r["model"] for r in ordered2]))
    ordered2c = P._order([dict(r) for r in rows_b2], 0, None, "code")
    check("同两个模型在 code 上不压位（m2 code 6/6）",
          [r["model"] for r in ordered2c] == ["m2", "m4"],
          str([r["model"] for r in ordered2c]))

    # B3：供应商突发——pv1 刚被打了一串，同分的 m5@pv5 应排到没突发的 m1 前
    rows_b3 = [row("m1", "pv1"), row("m5", "pv5")]
    ordered3 = P._order([dict(r) for r in rows_b3], 0, None, "code")
    check("高突发供应商的模型被压后（供应商分散）",
          [r["model"] for r in ordered3] == ["m5", "m1"],
          str([r["model"] for r in ordered3]))

    # ── [C] 主路径免疫 ──────────────────────────────────────
    print("\n[C] 供给层缺失/损坏时选型主路径不受影响")
    # 用没有账本历史的干净行验证：损坏的供给文件只应让"软压位"消失，
    # 绝不能让选型抛异常或改变无账本模型的相对顺序。
    # （m1/pv1 此刻在账本里有突发历史——burst 压位读账本不读供给文件，
    #   那是设计内的行为，不归 [C] 管。）
    Path(os.environ["AGENT_STACK_SUPPLY_FILE"]).write_text("{broken", encoding="utf-8")
    supply._CACHE.clear()
    rows_c = [row("m7", "p7"), row("m8", "p8")]
    ordered_c = P._order([dict(r) for r in rows_c], 0, None, "code")
    check("供给文件损坏 → 无账本模型保持原序（不抛异常、不乱翻）",
          [r["model"] for r in ordered_c] == ["m7", "m8"],
          str([r["model"] for r in ordered_c]))
    check("spacing 读不到 → 0（不加间距，不猜）",
          supply.spacing_s("m1") == 0.0, str(supply.spacing_s("m1")))
    Path(os.environ["AGENT_STACK_SUPPLY_FILE"]).unlink(missing_ok=True)
    supply._CACHE.clear()

    # ── [D] due 任务形状 ────────────────────────────────────
    print("\n[D] due.py 的 supply_learn 任务形状")
    sys.path.insert(0, str(ROOT / "scripts"))
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("due", ROOT / "scripts" / "due.py")
    due = _iu.module_from_spec(spec)
    spec.loader.exec_module(due)
    t = due.TASKS.get("supply_learn") or {}
    check("supply_learn 已登记且 6h 一轮", t.get("every_h") == 6, str(t))
    check("cmd 指向 model-learn.py 且该文件存在",
          (t.get("cmd") or [None, ""])[1].endswith("model-learn.py")
          and Path(t["cmd"][1]).is_file(), str(t.get("cmd")))
    check("超时设置合理（≤300s）", 0 < t.get("timeout", 0) <= 300, str(t))

    # ── [E] 账本口径与压位阶梯 ──────────────────────────────
    # 2026-11-06 这两件事都被改过，而且都没有测试守着：
    #   · `learn()` 一度删掉了 local 行过滤。`local=1` 是 rateplan 出口闸
    #     在本机拦下的、**没发上游**的请求——它的间隔不反映上游限速节奏。
    #     混进学习集 = 闸拦得越勤、spacing 学得越假，而 policy 排序要消费
    #     这个数。账本其余四处聚合（`usage._agg`/24h 额度/失败计数）都跳它。
    #   · `_penalty` 从"顶格 6"改成"间距顶格 20 + 30s 内基线 3 + 低质量
    #     硬压 15"。压位是排序键，动它就是在动"谁先被调用"。
    print("\n[E] local 行不入学习；压位阶梯真的越得过同档")
    now_e = time.time()
    e_rows = []
    # mL：6 条**全是闸拦下的** local 行，带假 429 节奏（1s 连打）。
    # 它们要是进了学习集，mL 会学出 spacing——policy 就会躲一个根本
    # 没有限流过它的模型。
    for i in range(6):
        e_rows.append({"ts": now_e - 300 + i, "model": "mL", "prov": "pvL",
                       "agent": "a", "kind": "review", "ok": 0, "ms": 0,
                       "err": "HTTP 429", "probe": 0, "local": 1})
    # mP：与 mL **完全相同的 429 形状**，只是真发了上游（local=0）。
    # 反向探针——证明把 mL 排除掉的是"没发上游"这一条，不是"429 一律不学"。
    for i in range(6):
        e_rows.append({"ts": now_e - 300 + i, "model": "mP", "prov": "pvP",
                       "agent": "a", "kind": "review", "ok": 0, "ms": 0,
                       "err": "HTTP 429", "probe": 0})
    # mR：真调用、全成功、最后一次在 0.5s 前（分散基线压位的靶子）
    for i in range(4):
        e_rows.append({"ts": now_e - 40 + i, "model": "mR", "prov": "pvR",
                       "agent": "a", "kind": "review", "ok": 1, "ms": 800,
                       "err": "", "probe": 0})
    e_rows.append({"ts": now_e - 0.5, "model": "mR", "prov": "pvR",
                   "agent": "a", "kind": "review", "ok": 1, "ms": 800,
                   "err": "", "probe": 0})
    # mQ：review 上 4 次全败（硬压 15 的靶子）。彼此隔 100s、且都在 30s
    # 之外，免得新鲜度与突发两股力混进这个断言。
    for i in range(4):
        e_rows.append({"ts": now_e - 3600 - 100 * i, "model": "mQ",
                       "prov": "pvQ", "agent": "a", "kind": "review",
                       "ok": 0, "ms": 900, "err": "EMPTY", "probe": 0})
    ledger.write_text("".join(json.dumps(r) + "\n" for r in e_rows),
                      encoding="utf-8")
    supply._CACHE.clear()
    r = supply.learn()
    st = supply.state()
    check("learn 重学成功", r.get("ok"), str(r))
    check("local 行不入学习：闸拦下的 mL 不出现在模型账里",
          "mL" not in (st.get("models") or {}),
          str(sorted((st.get("models") or {}))))
    check("local 行也不入供应商突发账",
          "pvL" not in (st.get("providers") or {}),
          str(sorted((st.get("providers") or {}))))
    check("反向探针：同样形状的 429 只要真发了上游就学得出 spacing",
          supply.spacing_s("mP") >= 2.0, str(supply.spacing_s("mP")))
    check("真发上游的 mR 照记（5 次）",
          ((st.get("models") or {}).get("mR") or {}).get("calls") == 5,
          str((st.get("models") or {}).get("mR")))
    check("30s 内刚用过 → 至少吃到分散基线 3 位（不看 kind，不靠学习数据）",
          supply._penalty("mR", "pvR", "") >= 3.0,
          str(supply._penalty("mR", "pvR", "")))
    check("本 kind 成功率 <0.4 → 硬压 15 位（0.24 的臂还在吃流量的教训）",
          supply._penalty("mQ", "pvQ", "review") >= 15.0,
          str(supply._penalty("mQ", "pvQ", "review")))

    # ── [F] providers.json 显式 free:false 不被目录脚本洗白 ──
    print("\n[F] provider 免费策略与 rank 快照一致")
    import importlib.util as _iu
    for fname, modname in (("build-model-catalog.py", "bmc_free_check"),
                           ("model-supply-sync.py", "mss_free_check")):
        spec = _iu.spec_from_file_location(modname, ROOT / "scripts" / fname)
        mod = _iu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        check(f"{fname} declared_free(free:false) is False",
              mod.declared_free({"id": "x", "free": False}) is False)
        check(f"{fname} declared_free(未写) 默认 True",
              mod.declared_free({"id": "x"}) is True)
        if fname == "model-supply-sync.py":
            check("strict provider 未知模型按收费处理",
                  mod.declared_free({}, {"free_default": False}) is False)
            check("显式免费模型可覆盖 strict provider 默认",
                  mod.declared_free({"id": "x", "free": True},
                                    {"free_default": False}) is True)
            check("零价旧快照不能覆盖 strict provider 收费默认",
                  mod.free_for_row(
                      {"paid_input_per_m": 0, "paid_output_per_m": 0},
                      {}, {"free_default": False}) is False)
            check("正价格不能被显式 free:true 覆盖",
                  mod.free_for_row(
                      {"paid_input_per_m": 0.01}, {"free": True}, {}) is False)
            check("显式 free:false 不能被零价快照覆盖",
                  mod.free_for_row(
                      {"paid_input_per_m": 0}, {"free": False}, {}) is False)
    providers = json.loads(
        (ROOT / "config" / "providers.json").read_text(encoding="utf-8"))
    llm7 = (providers.get("providers") or {}).get("llm7") or {}
    llm7_models = llm7.get("models") or []
    check("LLM7 需 token 且收费默认不可被免密推断",
          llm7.get("key_env") == "LLM7_TOKEN"
          and llm7.get("keyless") is not True
          and llm7.get("free_default") is False)
    check("LLM7 注册模型均有明确正单价并标记收费",
          bool(llm7_models) and all(
              m.get("free") is False
              and float((m.get("pricing") or {}).get("input") or 0) > 0
              and float((m.get("pricing") or {}).get("output") or 0) > 0
              for m in llm7_models))
    rank = json.loads(
        (ROOT / "config" / "model-rank.json").read_text(encoding="utf-8"))
    rank_free = {(e.get("provider"), e.get("model")): e.get("free") is True
                 for e in (rank.get("entries") or [])}
    conflicts = []
    for pname, spec in (providers.get("providers") or {}).items():
        for m in (spec or {}).get("models") or []:
            if isinstance(m, dict) and m.get("free") is False:
                mid = str(m.get("id") or "")
                if (rank_free.get((pname, mid))
                        and spec.get("free_default") is not False):
                    conflicts.append(f"{pname}/{mid}")
    check("非 strict provider 的 free:false 模型在 rank 表里不得 free:true",
          not conflicts, str(conflicts))

finally:
    for k in ("AGENT_STACK_HOME", "AGENT_STACK_SUPPLY_FILE"):
        os.environ.pop(k, None)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
