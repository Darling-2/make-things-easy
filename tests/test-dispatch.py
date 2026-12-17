#!/usr/bin/env python3
"""模型参与调度：纯决策逻辑 + 顾问 IO 的失败边界。

这套测试不联网、不花 token。重点不是"模型排得对不对"（那需要真实模型），
而是**模型说错/挂掉/越界时，调度仍然安全、可复现、不丢任务**。

覆盖：
  1. priority 归一化（0–9，非法回默认，bool/NaN 不能钻空子）；
  2. 默认决策按 priority 降序且稳定；
  3. 顾问输出的顺序/并发被严格收敛（未知 id 丢、缺失 id 补、并发夹在 1..cap）；
  4. 重排不增不减任务；
  5. 顾问不可用 / 返回 error / 抛异常 → fail-open 到规则，并落审计。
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

import dispatch as DS  # noqa: E402  scripts/dispatch.py（IO）
from agent_stack.ops import dispatch as D  # noqa: E402  纯逻辑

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


def _t(tid: str, priority=5, **kw) -> dict:
    return {"id": tid, "role": "executor", "goal": f"任务 {tid}",
            "write_set": [f"{tid}.txt"], "depends_on": [],
            "difficulty": "normal", "priority": priority, **kw}


print("\n[1] priority 归一化")
for raw, want in [(None, 5), (0, 0), (9, 9), (12, 9), (-3, 0),
                  ("8", 8), ("8.6", 9), ("high", 5), (True, 5), (False, 5),
                  (float("nan"), 5), (float("inf"), 5), ("", 5)]:
    got = D.normalize_priority(raw)
    check(f"{raw!r} → {want}", got == want, f"got {got}")

print("\n[2] 默认决策：priority 降序、同分稳定、并发用满 cap")
_tasks = [_t("t1", 5), _t("t2", 9), _t("t3", 5), _t("t4", 1)]
_dec = D.default_decision(_tasks, 3)
check("顺序按 priority 降序，同分保序",
      _dec["order"] == ["t2", "t1", "t3", "t4"], str(_dec["order"]))
check("source=rules", _dec["source"] == "rules")
check("max_parallel = cap", _dec["max_parallel"] == 3)
check("cap 最小为 1", D.default_decision(_tasks, 0)["max_parallel"] == 1)

print("\n[3] 顾问输出被严格收敛")
_ok = D.parse_decision(
    {"order": ["t4", "t2", "t1", "t3"], "max_parallel": 2,
     "reason": "先跑轻任务", "auditor_model": "m"}, _tasks, 4)
check("合法输出被采纳", _ok["order"] == ["t4", "t2", "t1", "t3"], str(_ok["order"]))
check("max_parallel 保留", _ok["max_parallel"] == 2)
check("source=model", _ok["source"] == "model")
check("reason 保留", _ok["reason"] == "先跑轻任务")

_out = D.parse_decision(
    {"order": ["nope", "t3", "t3"], "max_parallel": 99}, _tasks, 4)
check("未知 id 被丢弃、重复 id 去重", _out["order"][0] == "t3", str(_out["order"]))
check("缺失 id 按默认序补回且一个不少",
      sorted(_out["order"]) == ["t1", "t2", "t3", "t4"], str(_out["order"]))
check("并发超 cap 被夹回", _out["max_parallel"] == 4)

_low = D.parse_decision({"max_parallel": 0}, _tasks, 4)
check("并发 0 被夹到 1（不许 0 线程）", _low["max_parallel"] == 1)
check("并发非法字符串 → cap", D.parse_decision(
    {"max_parallel": "all"}, _tasks, 4)["max_parallel"] == 4)
check("bool 并发不算有效字段", D.parse_decision(
    {"max_parallel": True}, _tasks, 4)["source"] == "rules")
check("空 dict → 规则默认", D.parse_decision({}, _tasks, 4)["order"] ==
      D.default_decision(_tasks, 4)["order"])
check("非 dict → 规则默认", D.parse_decision("oops", _tasks, 4)["source"] == "rules")
check("只给顺序 → 并发用 cap", D.parse_decision(
    {"order": ["t2", "t1", "t3", "t4"]}, _tasks, 3)["max_parallel"] == 3)

print("\n[4] 重排不丢任务、不复制任务")
_shuffled = D.apply_order(_tasks, {"order": ["t4", "t2", "t1", "t3"]})
check("顺序生效", [t["id"] for t in _shuffled] == ["t4", "t2", "t1", "t3"],
      str([t["id"] for t in _shuffled]))
check("任务数不变", len(_shuffled) == len(_tasks))
_weird = D.apply_order(_tasks, {"order": ["t3", "unknown"]})
check("未知 id 不会吞掉任务", sorted(t["id"] for t in _weird) ==
      ["t1", "t2", "t3", "t4"], str([t["id"] for t in _weird]))
check("决策里缺 id 时按原序补在末尾", [t["id"] for t in _weird] ==
      ["t3", "t1", "t2", "t4"], str([t["id"] for t in _weird]))

print("\n[5] 提示词包含决策所需的最小信息")
_prompt = D.build_prompt(_tasks, 4, wave=1,
                         recent=[{"id": "t9", "state": "failed", "note": "超时"}])
for token in ("t1", "t2", "t3", "t4", "max_parallel", "resource_cap",
              "t9", "超时", "只输出 JSON"):
    check(f"提示词含 {token}", token in _prompt)

print("\n[6] 顾问 IO：不可用 / error / 异常一律 fail-open 并落审计")
_tmp = Path(tempfile.mkdtemp(prefix="dispatch-"))
_real_pick, _real_cj = DS._pick_models, DS.LLM.complete_json
try:
    DS._pick_models = lambda: []
    _d = DS.advise("t", _tasks, 4, wave=0, record_dir=_tmp)
    check("没有顾问模型 → rules", _d["source"] == "rules", str(_d))
    check("没有顾问模型 → 仍然用满 cap", _d["max_parallel"] == 4)

    DS._pick_models = lambda: ["advisor-x"]
    DS.LLM.complete_json = lambda *a, **kw: {
        "order": ["t2", "t1", "t3", "t4"], "max_parallel": 2,
        "reason": "重任务先上", "auditor_model": "advisor-x"}
    _d = DS.advise("t", _tasks, 4, wave=1, record_dir=_tmp)
    check("合法建议 → model", _d["source"] == "model", str(_d))
    check("合法建议 → 采纳顺序", _d["order"][0] == "t2", str(_d["order"]))
    check("合法建议 → 采纳并发", _d["max_parallel"] == 2)
    check("实际调用的模型被记录", _d["auditor_model"] == "advisor-x")

    DS.LLM.complete_json = lambda *a, **kw: {
        "verdict": "error", "reasons": ["所有候选都在冷却中"]}
    _d = DS.advise("t", _tasks, 4, wave=2, record_dir=_tmp)
    check("error → rules", _d["source"] == "rules", str(_d))
    check("error 原因可见", "冷却" in _d["reason"], _d["reason"])

    def _boom(*a, **kw):
        raise RuntimeError("network down")

    DS.LLM.complete_json = _boom
    _d = DS.advise("t", _tasks, 4, wave=3, record_dir=_tmp)
    check("抛异常 → rules（不冒泡）", _d["source"] == "rules", str(_d))
    check("异常类型写进原因", "RuntimeError" in _d["reason"], _d["reason"])

    _log = _tmp / "scheduler.jsonl"
    check("审计文件已生成", _log.is_file(), str(_log))
    if _log.is_file():
        rows = [json.loads(x) for x in _log.read_text(encoding="utf-8").splitlines() if x]
        check("每次决策都有一行审计", len(rows) == 4, str(len(rows)))
        check("审计区分 source", {r["source"] for r in rows} == {"rules", "model"},
              str({r["source"] for r in rows}))
        check("审计含 wave", [r["wave"] for r in rows] == [0, 1, 2, 3],
              str([r["wave"] for r in rows]))
finally:
    DS._pick_models, DS.LLM.complete_json = _real_pick, _real_cj

print("\n[7] 单任务：caller 会跳过顾问；advise 自身也必须给出合法形状")
DS._pick_models = lambda: []
try:
    _d = DS.advise("t", [_t("solo")], 1, record_dir=_tmp)
finally:
    DS._pick_models = _real_pick
check("单任务也返回合法决策", _d["order"] == ["solo"] and _d["max_parallel"] == 1)

print("\n[8] 顾问候选：免费、在目录里、快的优先")
_real_avail, _real_cat, _real_lat = DS.POL.available, DS.POL.catalog_models, DS.usage.latency
try:
    DS.POL.available = lambda *a, **kw: [
        {"model": "slow", "score": 47, "free": True},
        {"model": "paid", "score": 47, "free": False},
        {"model": "outside", "score": 47, "free": True},
        {"model": "fast", "score": 44, "free": True},
        {"model": "unknown", "score": 46, "free": True},
    ]
    DS.POL.catalog_models = lambda: {"slow", "fast", "unknown", "paid"}
    DS.usage.latency = lambda *a, **kw: {"slow": 20000, "fast": 900}
    _got = DS._pick_models(limit=3)
    check("快的排第一", _got and _got[0] == "fast", str(_got))
    check("付费条目不进顾问候选", "paid" not in _got, str(_got))
    check("目录外的名字不进顾问候选", "outside" not in _got, str(_got))
    check("无延迟样本的排在慢模型前", _got == ["fast", "unknown", "slow"], str(_got))
    check("候选去重", DS._pick_models(limit=10) == ["fast", "unknown", "slow"],
          str(DS._pick_models(limit=10)))
finally:
    DS.POL.available, DS.POL.catalog_models, DS.usage.latency = \
        _real_avail, _real_cat, _real_lat

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
