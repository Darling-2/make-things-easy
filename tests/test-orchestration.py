#!/usr/bin/env python3
"""编排单元的功能测试（U8）：任务分级 / 分波 / 依赖 / 账本。

这一层回答的是「一个目标怎么变成多个执行 agent 的任务、哪些能并行」。
它错的时候不会报错，只会**慢**或者**悄悄丢任务**——所以必须用纯函数测试
把边界钉死。

重点是 schedule()：它同时受两条约束——
  1. 同波 write_set 不能相交（否则并行改同一文件，合并必冲突）
  2. 依赖必须落在更早的波次（否则依赖同波，执行循环会静默跳过它）
第 2 条以前漏了，测试里专门盯着。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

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


import pipeline as PL  # noqa: E402
import topic as TP  # noqa: E402

print("\n[A] 任务分级（调度参数，不能让 agent 自己声明）")
check("显式 T0 优先", PL.decide_tier("随便什么", "T0")[0] == "T0")
check("显式 T2 优先", PL.decide_tier("改一行", "T2")[0] == "T2")
check("含「重构」→ T2", PL.decide_tier("重构整个调度器")[0] == "T2")
check("含「多个文件」→ T2", PL.decide_tier("改多个文件")[0] == "T2")
check("含「改一行」→ T0", PL.decide_tier("改一行注释")[0] == "T0")
check("模糊默认 T1", PL.decide_tier("看看这个项目")[0] == "T1")
check("空目标也是 T1", PL.decide_tier("")[0] == "T1")
check("T2 判定压过 T0 关键词（结构性改动优先当大活）",
      PL.decide_tier("改一行 + 重构")[0] == "T2")

print("\n[B] write_set 相交判定")
check("有交集 → True", PL.write_set_intersect(["a.py"], ["a.py", "b.py"]) is True)
check("无交集 → False", PL.write_set_intersect(["a.py"], ["b.py"]) is False)
check("./ 前缀被归一化", PL.write_set_intersect(["./a.py"], ["a.py"]) is True)
check("空集合不相交", PL.write_set_intersect([], ["a.py"]) is False)
check("两边都空 → False", PL.write_set_intersect([], []) is False)

print("\n[C] 分波：写集不相交才能并行")
t1 = {"id": "t1", "write_set": ["a.py"]}
t2 = {"id": "t2", "write_set": ["b.py"]}
t3 = {"id": "t3", "write_set": ["a.py"]}
w = PL.schedule([t1, t2])
check("两个不相交任务 → 1 波", len(w) == 1 and len(w[0]) == 2, str(w))
w = PL.schedule([t1, t3])
check("改同一个文件 → 2 波（必须串行）", len(w) == 2, str(w))
check("第一波只放一个", len(w[0]) == 1 and len(w[1]) == 1, str(w))
check("空任务列表 → 空波次", PL.schedule([]) == [])

print("\n[D] 分波：依赖必须落在更早的波次（以前的漏洞）")
a = {"id": "A", "write_set": ["a.py"]}
b = {"id": "B", "write_set": ["b.py"], "depends_on": ["A"]}
c = {"id": "C", "write_set": ["c.py"], "depends_on": ["B"]}
w = PL.schedule([a, b, c])
check("链式依赖 → 3 波", len(w) == 3, str([[t["id"] for t in x] for x in w]))
check("顺序是 A→B→C",
      [x[0]["id"] for x in w] == ["A", "B", "C"],
      str([[t["id"] for t in x] for x in w]))

# 关键回归：write_set 不相交但依赖同批，也必须分波
# （旧实现会把它俩放进同一波，执行循环再因"依赖未完成"静默跳过 B）
w2 = PL.schedule([{"id": "A", "write_set": ["x.py"]},
                  {"id": "B", "write_set": ["y.py"], "depends_on": ["A"]}])
check("依赖 + 写集不相交 → 仍然分 2 波（不许同波）",
      len(w2) == 2, str([[t["id"] for t in x] for x in w2]))
check("依赖方在第二波", w2[1][0]["id"] == "B", str(w2))

w3 = PL.schedule([{"id": "A", "write_set": ["a.py"]},
                  {"id": "B", "write_set": ["b.py"], "depends_on": ["A"]},
                  {"id": "C", "write_set": ["c.py"]}])
check("无关任务可以和 A 同波", len(w3) == 2 and len(w3[0]) == 2,
      str([[t["id"] for t in x] for x in w3]))
check("B 被依赖挤到第二波", [t["id"] for t in w3[1]] == ["B"], str(w3[1]))

w4 = PL.schedule([{"id": "A", "write_set": ["a.py"],
                   "depends_on": ["外部任务"]}])
check("依赖不在本批 → 不阻塞（交给账本判定）", len(w4) == 1, str(w4))

print("\n[E] topic 账本：创建 / 入队 / 依赖校验 / 状态迁移")
with tempfile.TemporaryDirectory() as td:
    TP.ROOT = Path(td) / "topics"
    TP.ROOT.mkdir(parents=True)

    rc, msg = TP.new("t-demo")
    check("创建 topic 成功", rc == 0, msg)
    check("meta.json 落盘", (TP.ROOT / "t-demo" / "meta.json").exists())
    check("ledger.json 落盘", (TP.ROOT / "t-demo" / "ledger.json").exists())
    check("重复创建被拒", TP.new("t-demo")[0] == 1)

    led = TP.ledger_load("t-demo")
    check("空账本结构正确", led.get("tasks") == {}, str(led))

    # 永远成功的命令不能当验证（否则等于让验证自己发合格证）
    rc, msg = TP.enqueue("t-demo", "worker", "空验证", ["true"])
    check("拒绝恒真命令当验证（返回 2）", rc == 2, f"{rc} {msg}")

    GOOD = ["test -f out.txt"]
    rc, msg = TP.enqueue("t-demo", "worker", "写个文件", GOOD)
    check("入队成功", rc == 0, msg)
    led = TP.ledger_load("t-demo")
    check("账本里多了一条", len(led["tasks"]) == 1, str(len(led["tasks"])))
    tid = list(led["tasks"])[0]
    check("初始状态 pending", led["tasks"][tid]["state"] == "pending")

    rc, msg = TP.enqueue("t-demo", "worker", "依赖不存在", GOOD,
                         depends_on=["nope"])
    check("依赖不存在被拒（返回 3）", rc == 3, f"{rc} {msg}")

    rc, msg = TP.enqueue("t-demo", "worker", "第二个", GOOD,
                         depends_on=[tid])
    check("合法依赖可以入队", rc == 0, msg)

    rc, msg = TP.set_state("t-demo", tid, "succeeded")
    check("没证据不许 succeeded（返回 5）", rc == 5, f"{rc} {msg}")

    rc, msg = TP.set_state("t-demo", tid, "succeeded", "rc=0 全绿")
    check("带证据可以 succeeded", rc == 0, msg)
    led = TP.ledger_load("t-demo")
    check("账本状态已更新", led["tasks"][tid]["state"] == "succeeded")
    check("证据已记录", "全绿" in led["tasks"][tid]["evidence"])

    rc, _ = TP.set_state("t-demo", tid, "nonsense")
    check("非法状态被拒", rc == 1)
    rc, _ = TP.set_state("t-demo", "no-such-task", "pending")
    check("不存在的任务被拒", rc == 1)

print("\n[F] 探索者的新认识要进到规划里")
p_no = PL.assess_prompt("做点什么", "T1", ["demo"], ["reuse-first"], ["x.py"], [])
check("没有认识时不硬塞段落", "探索者最近的新认识" not in p_no, p_no[:120])
check("常规上下文仍在", "demo" in p_no and "reuse-first" in p_no)

p_yes = PL.assess_prompt("做点什么", "T1", ["demo"], ["reuse-first"], ["x.py"],
                         ["缓存不是越热越好：命中率高的模型反而更容易被限速"])
check("有认识时插入段落", "探索者最近的新认识" in p_yes)
check("认识原文带进去了", "命中率高的模型反而更容易被限速" in p_yes)
check("要求说明它如何影响做法", "怎么影响了做法" in p_yes)
check("允许据此否决方向", "worth_doing 可以判 false" in p_yes)

print("\n[G] 冻结区：自主修改不许碰自保文件")
check("碰恢复路径 → 拦", PL.frozen_hit(["scripts/recover.py"]) != [],
      str(PL.frozen_hit(["scripts/recover.py"])))
check("碰不变量测试 → 拦", PL.frozen_hit(["tests/invariants-multiagent.py"]) != [],
      str(PL.frozen_hit(["tests/invariants-multiagent.py"])))
check("碰模型门（glob） → 拦",
      PL.frozen_hit(["src/agent_stack/llm/gateway.py"]) != [],
      str(PL.frozen_hit(["src/agent_stack/llm/gateway.py"])))
check("碰回归基线 → 拦", PL.frozen_hit(["tests/test-core.py"]) != [])
check("普通文档 → 放行", PL.frozen_hit(["docs/SELF-REVIEW.md"]) == [],
      str(PL.frozen_hit(["docs/SELF-REVIEW.md"])))
check("普通脚本 → 放行", PL.frozen_hit(["scripts/pipeline.py"]) == [],
      str(PL.frozen_hit(["scripts/pipeline.py"])))
check("空写集 → 放行", PL.frozen_hit([]) == [])
check("大小写/前缀不影响判断", PL.frozen_hit(["./scripts/recover.py"]) != [])

print("\n[H] 拓扑序：波次不能依赖输入顺序（规划者给的顺序不可信）")
import itertools  # noqa: E402

A = {"id": "A", "write_set": ["a.py"]}
B = {"id": "B", "write_set": ["b.py"], "depends_on": ["A"]}
C = {"id": "C", "write_set": ["c.py"], "depends_on": ["B"]}
_ok_all = True
_detail = []
for perm in itertools.permutations([A, B, C]):
    w = PL.schedule(list(perm))
    pos = {t["id"]: i for i, x in enumerate(w) for t in x}
    viol = [f"{t['id']}<-{d}" for t in (A, B, C) for d in (t.get("depends_on") or [])
            if pos[d] >= pos[t["id"]]]
    if viol or len(w) != 3:
        _ok_all = False
        _detail.append(f"{''.join(t['id'] for t in perm)}→{[[t['id'] for t in x] for x in w]}")
check("6 种输入排列都排成 3 波且依赖在前", _ok_all, "; ".join(_detail[:3]))

w_rev = PL.schedule([C, B, A])
check("倒序输入 [C,B,A] → 3 波（旧实现是 1 波）", len(w_rev) == 3,
      str([[t["id"] for t in x] for x in w_rev]))
check("倒序输入下顺序仍是 A→B→C",
      [x[0]["id"] for x in w_rev] == ["A", "B", "C"], str(w_rev))

w_par = PL.schedule([{"id": "x", "write_set": ["x.py"]},
                     {"id": "y", "write_set": ["y.py"]}])
check("无依赖且写集不相交 → 仍然 1 波（拓扑序不破坏并行）",
      len(w_par) == 1 and len(w_par[0]) == 2, str(w_par))

w_cyc = PL._topo_order([{"id": "p", "depends_on": ["q"]},
                        {"id": "q", "depends_on": ["p"]}])
check("有环时不抛异常且不丢任务", sorted(t["id"] for t in w_cyc) == ["p", "q"],
      str([t["id"] for t in w_cyc]))

print("\n[I] 波次闸门：跳过必须落账，不许静默丢任务")
g, why = PL.wave_gate(B, {})
check("依赖未满足 → skip_dep", g == PL.GATE_SKIP_DEP, f"{g}｜{why}")
check("说明里点名缺哪个依赖", "A" in why, why)
g, _ = PL.wave_gate(B, {"A": True})
check("依赖满足 → run", g == PL.GATE_RUN, g)
g, why = PL.wave_gate(A, {}, {"A"})
check("账本登记失败 → skip_reg", g == PL.GATE_SKIP_REG, f"{g}｜{why}")
g, _ = PL.wave_gate({"id": "solo", "depends_on": ["外部任务"]}, {})
check("跨批依赖、账本没记录 → blocked（不许当没依赖）",
      g == PL.GATE_SKIP_DEP, g)
g, _ = PL.wave_gate({"id": "solo", "depends_on": ["外部任务"]}, {},
                    satisfied={"外部任务"})
check("跨批依赖、账本已 succeeded → run", g == PL.GATE_RUN, g)

check("全绿 → True",
      PL.all_succeeded({"A": {"state": "succeeded"}}, [A]) is True)
check("有一个 blocked → False",
      PL.all_succeeded({"A": {"state": "succeeded"},
                        "B": {"state": "blocked"}}, [A, B]) is False)
check("任务清单里有、results 里没有 → False（旧实现这里返回 True）",
      PL.all_succeeded({"A": {"state": "succeeded"}}, [A, B]) is False)
check("results 比清单多不算失败",
      PL.all_succeeded({"A": {"state": "succeeded"},
                        "Z": {"state": "failed"}}, [A]) is True)

print("\n[J] 规划粒度：拆几个是规划质量，不是硬件限制")
check("T1 不再被限死成 1 个任务（旧值 1，并行收益恒为 0）",
      PL.PLAN_CAPS["T1"] >= 2, str(PL.PLAN_CAPS))
# 2026-11-02 反转：T0 从 1 提到 3。
# 上限 1 的后果不是"省事"，是**目标被悄悄缩小**——实测目标写
# "创建 alpha.md、beta.md、gamma.md 三个文件"，T0 只给 1 个任务，
# 规划者只交 alpha.md，beta/gamma 直接消失，而流水线报"全部完成"。
check("T0 也能拆（上限 ≥2，否则多产物目标会被截断）",
      PL.PLAN_CAPS["T0"] >= 2, str(PL.PLAN_CAPS))
check("T0 < T1 <= T2", PL.PLAN_CAPS["T0"] < PL.PLAN_CAPS["T1"] <= PL.PLAN_CAPS["T2"],
      str(PL.PLAN_CAPS))
check("拆任务纪律里写了「只验证本任务产物」",
      "只验证本任务的产物" in PL.DECOMPOSE_RULES)
check("拆任务纪律里禁了全量回归",
      "test-core.py" in PL.DECOMPOSE_RULES)
check("拆任务纪律里声明与机器性能无关",
      "与机器性能无关" in PL.DECOMPOSE_RULES)

q = PL.plan_quality([{"id": "a", "write_set": ["x.py"]},
                     {"id": "b", "write_set": ["y.py"]}])
check("两个真独立的任务 → 自检无问题", q == [], str(q))
q = PL.plan_quality([{"id": "a", "write_set": ["x.py"]},
                     {"id": "b", "write_set": ["x.py"]}])
check("无依赖却改同一文件 → 判为假拆分",
      any("白拆" in x for x in q), str(q))
q = PL.plan_quality([{"id": "a", "write_set": ["x.py"]},
                     {"id": "b", "write_set": ["x.py"], "depends_on": ["a"]}])
check("有依赖时同文件不算假拆分（本来就该串行）", q == [], str(q))
q = PL.plan_quality([{"id": "a", "write_set": []}])
check("空产出物被点出来", any("没有产出物" in x for x in q), str(q))
q = PL.plan_quality([{"id": f"t{i}", "write_set": [f"f{i}.py"]} for i in range(7)])
check("任务数过多会提示临界区瓶颈",
      any("临界区" in x for x in q), str(q))

print("\n[K] 有界并发池：队列补位，不是分波空等")
import threading as _th  # noqa: E402
import time as _tm  # noqa: E402


class _Meter:
    """记录并发峰值与派发顺序。"""

    def __init__(self):
        self.lock = _th.Lock()
        self.cur = 0
        self.peak = 0
        self.order: list[str] = []

    def enter(self, tid):
        with self.lock:
            self.cur += 1
            self.peak = max(self.peak, self.cur)
            self.order.append(tid)

    def leave(self):
        with self.lock:
            self.cur -= 1


def _mk_worker(meter, delays, states=None):
    states = states or {}

    def w(item):
        tid = item["id"]
        meter.enter(tid)
        try:
            _tm.sleep(delays.get(tid, 0.01))
        finally:
            meter.leave()
        st = states.get(tid, "succeeded")
        return {"id": tid, "state": st, "rounds": 1, "duration": 0.0, "note": ""}

    return w


_m = _Meter()
_its = [{"id": f"t{i}", "depends_on": []} for i in range(3)]
_t0 = _tm.time()
_r = PL.run_pool(_its, _mk_worker(_m, {}), max_workers=1)
_el = _tm.time() - _t0
check("串行池：3 个任务全跑完", len(_r) == 3 and all(
    v["state"] == "succeeded" for v in _r.values()), str(_r))
check("串行池并发峰值 = 1", _m.peak == 1, str(_m.peak))

_m = _Meter()
_its = [{"id": f"t{i}", "depends_on": []} for i in range(3)]
PL.run_pool(_its, _mk_worker(_m, {f"t{i}": 0.12 for i in range(3)}),
            max_workers=3)
check("3 个独立任务 + 3 个线程 → 并发峰值 3", _m.peak == 3, str(_m.peak))

# 补位：长任务在跑时，短任务不该等它
_m = _Meter()
_its = [{"id": "long", "depends_on": []}] + [
    {"id": f"s{i}", "depends_on": []} for i in range(4)]
_delays = {"long": 0.6, **{f"s{i}": 0.05 for i in range(4)}}
_t0 = _tm.time()
PL.run_pool(_its, _mk_worker(_m, _delays), max_workers=2)
_el = _tm.time() - _t0
check("完成一个立刻补位（分波实现会等长任务，耗时≈0.70s）",
      _el < 0.66, f"{_el:.2f}s")
check("补位时并发峰值不超过上限 2", _m.peak <= 2, str(_m.peak))
check("5 个任务全部完成", _m.order.count("long") == 1 and len(_m.order) == 5,
      str(_m.order))

# 依赖：b 必须在 a 之后
_m = _Meter()
_its = [{"id": "b", "depends_on": ["a"]}, {"id": "a", "depends_on": []}]
_r = PL.run_pool(_its, _mk_worker(_m, {}), max_workers=2)
check("依赖方先入队也等被依赖方", _m.order == ["a", "b"], str(_m.order))
check("两个都成功", all(v["state"] == "succeeded" for v in _r.values()), str(_r))

# 依赖失败 → 下游 blocked，且**不执行**
_m = _Meter()
_its = [{"id": "a", "depends_on": []}, {"id": "b", "depends_on": ["a"]}]
_r = PL.run_pool(_its, _mk_worker(_m, {}, {"a": "failed"}), max_workers=2)
check("上游失败 → 下游 blocked", _r["b"]["state"] == "blocked", str(_r["b"]))
check("下游**没有被执行**（没占线程、没烧 token）",
      _m.order == ["a"], str(_m.order))
check("blocked 的说明点名缺哪个依赖", "a" in _r["b"]["note"], _r["b"]["note"])

# 成环：不许挂死
_m = _Meter()
_its = [{"id": "p", "depends_on": ["q"]}, {"id": "q", "depends_on": ["p"]}]
_t0 = _tm.time()
_r = PL.run_pool(_its, _mk_worker(_m, {}), max_workers=2)
_el = _tm.time() - _t0
check("成环不挂死（1 秒内返回）", _el < 1.0, f"{_el:.2f}s")
check("成环的两个都判 blocked", {v["state"] for v in _r.values()} == {"blocked"},
      str(_r))
check("成环的一个都没执行", _m.order == [], str(_m.order))

# worker 抛异常：收敛成 failed，不影响其它任务
def _boom(item):
    if item["id"] == "bad":
        raise RuntimeError("模拟线程内异常")
    return {"id": item["id"], "state": "succeeded", "rounds": 1,
            "duration": 0.0, "note": ""}


_r = PL.run_pool([{"id": "bad", "depends_on": []},
                  {"id": "good", "depends_on": []}], _boom, max_workers=2)
check("线程异常收敛成 failed 而不是抛出",
      _r["bad"]["state"] == "failed", str(_r.get("bad")))
check("同池其它任务照常完成", _r["good"]["state"] == "succeeded", str(_r.get("good")))

print("\n[L] 会话记忆：只追加不删除，重启能续上")
with tempfile.TemporaryDirectory() as td:
    PL.TOPICS = Path(td) / "topics"
    PL.TOPICS.mkdir(parents=True)
    check("会话键按任务隔离（并发安全）",
          PL.session_key("executor", "t1") == "executor:t1")
    check("无任务 id 时按角色", PL.session_key("planner") == "planner")
    check("没有记录时返回空串", PL.session_get("demo", "executor:t1") == "")

    PL.session_record("demo", "executor:t1", "sid-A", "m1", "new")
    check("记一条能读回来", PL.session_get("demo", "executor:t1") == "sid-A")

    PL.session_record("demo", "executor:t1", "sid-A", "m1", "new")
    hist = PL.sessions_load("demo")["sessions"]["executor:t1"]
    check("同一个 id 不重复记（否则历史会膨胀）", len(hist) == 1, str(hist))

    PL.session_record("demo", "executor:t1", "sid-B", "m2", "resumed")
    check("新会话成为最新", PL.session_get("demo", "executor:t1") == "sid-B")
    hist = PL.sessions_load("demo")["sessions"]["executor:t1"]
    check("**旧会话没被删**（记忆断了要能往回找）",
          [h["id"] for h in hist] == ["sid-A", "sid-B"], str(hist))

    def _rec(i):
        PL.session_record("demo", f"executor:t{i}", f"sid-{i}", "", "new")

    _ts = [_th.Thread(target=_rec, args=(i,)) for i in range(6)]
    for _t in _ts:
        _t.start()
    for _t in _ts:
        _t.join()
    _all = PL.sessions_load("demo")["sessions"]
    check("6 个线程并发记会话不丢（无锁会互相覆盖）",
          all(f"executor:t{i}" in _all for i in range(6)), str(sorted(_all)))

check("续不上会话的措辞能识别",
      PL._looks_like_resume_failure("Error: no such session abc") is True)
check("任务正文里出现 resume 不算续失败",
      PL._looks_like_resume_failure("please resume the work from step 3") is False)
check("正常输出不算续失败",
      PL._looks_like_resume_failure("DONE\n改了 3 个文件") is False)

print("\n[M] 仓库临界区：建 worktree / merge 必须串行")
with tempfile.TemporaryDirectory() as td:
    _ws = Path(td) / "ws"
    _ws.mkdir()
    (_ws / ".git").mkdir()          # 真实仓库一定有 .git；锁文件放它里面
    _inside = {"cur": 0, "peak": 0}
    _lk = _th.Lock()

    def _crit():
        with PL.repo_lock(_ws):
            with _lk:
                _inside["cur"] += 1
                _inside["peak"] = max(_inside["peak"], _inside["cur"])
            _tm.sleep(0.05)
            with _lk:
                _inside["cur"] -= 1

    _ts = [_th.Thread(target=_crit) for _ in range(4)]
    _t0 = _tm.time()
    for _t in _ts:
        _t.start()
    for _t in _ts:
        _t.join()
    _el = _tm.time() - _t0
    check("4 个线程进临界区 → 峰值只有 1（真的串行）",
          _inside["peak"] == 1, str(_inside["peak"]))
    check("锁不会卡死（4×0.05s ≈ 0.2s 内完成）", _el < 1.0, f"{_el:.2f}s")
    check("锁文件落在 .git 里（跟着仓库走，不污染工作区）",
          (_ws / ".git" / "pipeline.lock").exists())

    # 关键回归：.git 不存在时**不许 mkdir 它**。
    # 造一个空 .git 会让 ensure_git() 以为仓库已存在、跳过 git init，
    # 之后所有 git 命令都报 "not a git repository" —— 仓库被写坏。
    _bare = Path(td) / "bare"
    _bare.mkdir()
    try:
        with PL.repo_lock(_bare):
            pass
        check(".git 不存在时明确报错（不伪造仓库）", False, "没有抛异常")
    except RuntimeError:
        check(".git 不存在时明确报错（不伪造仓库）", True)
    check("报错后没有留下假的 .git 目录", not (_bare / ".git").exists())

print("\n[O] 不许兜底：0 线程不许悄悄变 1；执行者能力不低于 bridge")
try:
    PL.run_pool([{"id": "a"}], lambda t: {"state": "succeeded"}, max_workers=0)
    check("max_workers=0 必须报错（不许悄悄开 1 个）", False, "没有抛异常")
except ValueError:
    check("max_workers=0 必须报错（不许悄悄开 1 个）", True)

_ex = set(PL.role_toolsets("executor").split(","))
check("执行者至少包含 bridge 的能力（terminal/file/skills）",
      {"terminal", "file", "skills"} <= _ex, str(sorted(_ex)))
# 2026-11-02 再次反转（用户明确要求）：**所有角色同一套完整工具集**。
# 上一版按"10 个 toolset 预填慢"给执行者砍到 4 个，但那是把**并发/时长**
# 问题当成**能力**问题治：真正的后果是探索者/检查者不能读文件、不能写报告，
# 而用户要的是"不限制能力"。慢要靠并发与预算管，不靠阉割工具。
# 这里断言的是**同一套**，不是"个数 ≤N"——个数会随工具集演进变化。
_pl = set(PL.role_toolsets("planner").split(","))
check("executor 与 planner 的 toolset 完全相同", _ex == _pl,
      f"{sorted(_ex)} vs {sorted(_pl)}")
for _tool in ("web", "search", "skills", "delegation", "vision",
              "code_execution", "memory", "todo", "session_search"):
    check(f"executor 有 {_tool}", _tool in _ex, str(sorted(_ex)))
check("未知角色不降级（同一套完整工具）",
      set(PL.role_toolsets("no-such-role").split(",")) == _ex,
      PL.role_toolsets("no-such-role"))
# 2026-11-02：执行者**可以**派子 agent。
# 原来的理由是"并发记账会失真"——但记账失真可以靠 scheduler 的实例登记
# 解决，而"不许派子 agent"的代价是它只能串行干完所有事。
# 防炸靠两道真闸：深度 ≤3（进程树判定，绕不过）、并发 ≤6（插件层与脚本层
# 都判，见 scripts/tell.py 的 _running_children）。
check("执行者能派子 agent", "delegation" in _ex, str(sorted(_ex)))
check("规划者也能派子 agent", "delegation" in PL.role_toolsets("planner").split(","))
check("规划者也有 skills（读文档/查技能）",
      "skills" in PL.role_toolsets("planner").split(","))
check("拆任务纪律写明原子目标只交 1 个",
      "1+1" in PL.DECOMPOSE_RULES and "拆不开" in PL.DECOMPOSE_RULES)

print("\n[O] 验证命令必须能失败（否则验证等于没做）")
# 实测 2026-11-02 00:24：规划者给的是
#   test -f .git/hooks/pre-commit && test -x .git/hooks/pre-commit || echo HOOK_INVALID
# 文件不存在，但 || echo 把退出码兜成 0 —— "验证通过"，产物没做成。
for _cmd, _bad in (
        ("true", True),
        (":", True),
        ("echo done", True),
        ("test -f a.txt || echo MISSING", True),
        ("test -f a.txt || true", True),
        ("python3 tests/x.py", False),
        ("test -f a.txt && grep -q x a.txt", False),
        ("bash check_readme.sh", False),
        # 2026-11-02：包装命令也要拦。`bash -c 'exit 0'` 和裸 `exit 0`
        # 在"能不能失败"这件事上没有任何区别，原来却一路通过。
        ("bash -c 'exit 0'", True),
        ("/bin/bash -c 'exit 0'", True),
        ("sh -c 'test -f a && true'", True),
        ("sh -c 'test -f a || true'", True),
        ("bash -lc 'echo ok'", True),
        ("bash -c 'true; true'", True),
        ("test -f a && true", True),
        ("test -f a; true", True),
        ("test -f a || :", True),
        ("true;", True),
        # **不能误杀**：包装体里有真动作，退出码由它决定。
        ("bash -c 'pytest -q tests/'", False),
        ("sh -c 'test -f a.md'", False),
        ("bash -c 'pytest -q' ; true", True),
        ("test -s docs/a.md", False),
        ("grep -q '^## 结论' docs/research/x.md", False),
        # `python -c "…print(…)"`：进程退出码只看有没有抛异常，print 永远 0。
        # 实测 2026-11-02 04:45 自主循环给自己写的验收标准就是这个形状：
        #   python3 -c "…; print(c.get('implementation_timeout','NOT_SET'))"
        # 那个键没写进去也打印 NOT_SET 然后返回 0。
        ('python3 -c "import yaml; print(1)"', True),
        ("python3 -c 'print(open(\"a\").read())'", True),
        # 有 sys.exit / raise / assert 才能失败，必须留着
        ('python3 -c "import sys; sys.exit(1)"', False),
        ('python3 -c "assert 1 == 1"', False),
        ('python3 -c "raise SystemExit(2)"', False),
):
    _why = PL.toothless_verify(_cmd)
    check(f"{'剔掉' if _bad else '保留'}：{_cmd[:38]}", bool(_why) == _bad, _why)

_g = PL.ensure_verify({"write_set": ["docs/a.md"],
                       "verify_commands": ["true", "echo ok"]})
check("全是恒真命令 → 改用产物存在性兜底",
      bool(_g) and "test -s" in _g[0], str(_g))
_g2 = PL.ensure_verify({"write_set": ["docs/a.md"],
                        "verify_commands": ["true", "test -f docs/a.md"]})
check("混着给 → 剔恒真 + 增强弱判据",
      len(_g2) == 1 and "true" not in _g2[0] and "grep -Eq" in _g2[0],
      str(_g2))
_g3 = PL.ensure_verify({"write_set": ["docs/a.md"], "verify_commands": []})
check("没给 → 用 write_set 兜底", bool(_g3) and "test -s" in _g3[0], str(_g3))

print("\n[O2] 规划检查者：计划本身也要有人查")
# 2026-11-02 新增。在此之前"计划"是唯一没人查的环节：执行有越界检查、
# 产物有验证命令、结果有跨家族盲审，但"改哪些文件、依赖对不对、验证命令
# 能不能失败"全靠规划者自觉。计划错了，后面每道闸都在为一个错误的目标
# 做正确的事。
_p = PL.check_plan([
    {"id": "ok", "write_set": ["docs/a.md"], "verify_commands": ["test -f docs/a.md"]},
])
check("正常计划 → 无问题", _p == {}, str(_p))

_p = PL.check_plan([{"id": "nows", "write_set": [], "verify_commands": []}])
check("write_set 为空 → 拦住", "nows" in _p and "write_set" in _p["nows"][0], str(_p))

_p = PL.check_plan([{"id": "esc", "write_set": ["../etc/passwd"],
                     "verify_commands": ["test -f x"]}])
check("路径穿越 → 拦住", "esc" in _p and "越界" in _p["esc"][0], str(_p))

_p = PL.check_plan([{"id": "abs", "write_set": ["/etc/passwd"],
                     "verify_commands": ["test -f x"]}])
check("绝对路径 → 拦住", "abs" in _p, str(_p))

_p = PL.check_plan([{"id": "dep", "write_set": ["a.md"],
                     "depends_on": ["nope"],
                     "verify_commands": ["test -f a.md"]}])
check("依赖指向不存在的任务 → 拦住",
      "dep" in _p and "不存在" in _p["dep"][0], str(_p))

_p = PL.check_plan([{"id": "weak", "write_set": ["a.md"],
                     "verify_commands": ["true", "echo ok"]}])
check("验证命令全部恒真 → 拦住",
      "weak" in _p and "恒真" in _p["weak"][0], str(_p))

_p = PL.check_plan([{"id": "git", "write_set": [".git/hooks/pre-commit"],
                     "verify_commands": ["test -f .git/hooks/pre-commit"]}])
check(".git 内部路径 → 拦住", "git" in _p, str(_p))

print("\n[P] 边界输入：脏数据不许把调度搞崩")
check("空任务集 → 空波次", PL.schedule([]) == [])
check("自依赖不丢任务（按环处理）",
      sorted(t["id"] for t in PL._topo_order(
          [{"id": "a", "depends_on": ["a"]}])) == ["a"])
check("自依赖的任务被判 blocked（不许自己等自己）",
      PL.wave_gate({"id": "a", "depends_on": ["a"]}, {})[0] == PL.GATE_SKIP_DEP)
check("重复 id 不丢任务（两个对象都出来）",
      len(PL._topo_order([{"id": "x", "write_set": ["1.py"]},
                          {"id": "x", "write_set": ["2.py"]}])) == 2)
check("没有 id 字段也不崩",
      len(PL._topo_order([{"write_set": ["a.py"]}])) == 1)
check("依赖指向自己之外的未知 id → 不算环",
      len(PL.schedule([{"id": "a", "depends_on": ["zzz"],
                        "write_set": ["a.py"]}])) == 1)

check("run_pool 空队列 → 空结果", PL.run_pool([], lambda t: {}, 2) == {})
_r = PL.run_pool([{"id": "a"}], lambda t: {"state": "succeeded"}, 8)
check("线程数大于任务数 → 正常跑完", _r["a"]["state"] == "succeeded", str(_r))
_r = PL.run_pool([{"id": "a"}], lambda t: "not-a-dict", 2)
check("worker 返回非 dict → 收敛成 failed",
      _r["a"]["state"] == "failed", str(_r.get("a")))
check("空任务集全绿（vacuous，调用方不该依赖它）",
      PL.all_succeeded({}, []) is True)

with tempfile.TemporaryDirectory() as td:
    PL.TOPICS = Path(td) / "topics"
    (PL.TOPICS / "bad").mkdir(parents=True)
    (PL.TOPICS / "bad" / PL.SESSIONS_FILE).write_text("{半截", encoding="utf-8")
    check("会话表坏了 → 退回默认值，不抛异常",
          PL.sessions_load("bad") == {"version": 1, "sessions": {}},
          str(PL.sessions_load("bad")))
    check("坏文件下读会话 → 空串", PL.session_get("bad", "executor:t1") == "")
    PL.session_record("bad", "executor:t1", "sid-X", "", "new")
    check("坏文件能自愈（写进去后读得到）",
          PL.session_get("bad", "executor:t1") == "sid-X")

check("查不到会话 → 空串（不是抛异常）",
      PL.latest_session_id(0, "/definitely/not/a/real/cwd") == "")

import inspect as _insp  # noqa: E402
_src_run = _insp.getsource(PL.run)
check("run() 真的走并发池（不是又被改回串行 for 循环）",
      "run_pool(" in _src_run, _src_run[:120])
check("run() 真的算并行度", "_parallel_now(" in _src_run)
check("并行度计算真的落到 capacity.plan_parallelism",
      "plan_parallelism(" in _insp.getsource(PL._parallel_now))
check("run_one 已抽成独立函数（否则没法并发）",
      callable(getattr(PL, "run_one", None)))

print("\n[N] run() 端到端：假规划 + 假执行，验证并发与落账")
import topic as _TP  # noqa: E402

_old = (PL.TOPICS, PL.WORKTREES, _TP.ROOT, PL._parallel_now)
try:
    with tempfile.TemporaryDirectory() as td:
        _root = Path(td)
        PL.TOPICS = _root / "topics"
        PL.WORKTREES = _root / "wt"
        _TP.ROOT = PL.TOPICS
        _TP.new("demo")
        (PL.TOPICS / "demo" / "workspace").mkdir(parents=True, exist_ok=True)

        # 只替换"会调模型/会动真仓库"的入口，调度、闸门、池、记账全用真代码
        PL.assess = lambda *a, **k: None
        PL.ensure_git = lambda *a, **k: None
        PL.deliver = lambda *a, **k: "交付"
        PL.SCHED.can_start = lambda *a, **k: (True, "测试放行")
        PL.SCHED.prio_of = lambda *a, **k: "P1"
        PL.SCHED.p0_pending = lambda *a, **k: (False, "")
        PL.SCHED.register = lambda *a, **k: (True, "测试注册")
        PL.SCHED.unregister = lambda *a, **k: (True, "测试回收")
        PL.SCHED.note_usage = lambda *a, **k: None
        # run() 开工前会自动回收实例；不 stub 就会写线上 scheduler.json
        PL.SCHED.sweep = lambda *a, **k: (0, "测试不回收")
        # 并行度钉死为 2：不让测试依赖跑测那台机器当时的空闲内存
        # （内存不够时会走 _wait_for_mem，测试会挂 3 分钟）。
        PL._parallel_now = lambda req, width: (min(2, width), "测试固定 2")

        _tpl = {"goal": "写点东西", "verify_commands": ["test -s a.py"],
                "depends_on": [], "difficulty": "light"}
        PL.plan = lambda *a, **k: (0, [
            dict(_tpl, id="t1", write_set=["a.py"]),
            dict(_tpl, id="t2", write_set=["b.py"],
                 verify_commands=["test -s b.py"]),
        ], "{}")

        _seen = {"cur": 0, "peak": 0, "ids": []}
        _sl = _th.Lock()

        def _fake_run_one(topic, task, ws, tier, cls, questions=None):
            with _sl:
                _seen["cur"] += 1
                _seen["peak"] = max(_seen["peak"], _seen["cur"])
                _seen["ids"].append(task["id"])
            _tm.sleep(0.08)
            with _sl:
                _seen["cur"] -= 1
            return {"id": task["id"], "goal": task["goal"], "rounds": 1,
                    "duration": 0.08, "state": "succeeded", "note": ""}

        PL.run_one = _fake_run_one
        _rc = PL.run("demo", "写两个文件", "T1", 2)
        check("两个独立任务 → 返回 0（全绿）", _rc == 0, str(_rc))
        check("run() 真的并发跑了两个（峰值 2）", _seen["peak"] == 2,
              str(_seen["peak"]))
        check("两个任务都执行了", len(_seen["ids"]) == 2, str(_seen["ids"]))

        # 依赖失败：下游必须 blocked 且不执行。
        # **换一个全新 topic**：同一个 topic 的第二轮会走 resume_pending，
        # 捡回账本里的旧任务，把"这一轮谁被执行了"搅乱。
        _TP.new("demo2")
        (PL.TOPICS / "demo2" / "workspace").mkdir(parents=True, exist_ok=True)
        PL.plan = lambda *a, **k: (0, [
            dict(_tpl, id="t1", write_set=["a.py"]),
            dict(_tpl, id="t2", write_set=["b.py"], depends_on=["t1"]),
        ], "{}")
        _seen2 = {"ids": []}

        def _fail_t1(topic, task, ws, tier, cls, questions=None):
            _seen2["ids"].append(task["id"])
            return {"id": task["id"], "goal": task["goal"], "rounds": 1,
                    "duration": 0.01,
                    # 用 stalled 而不是 failed：failed 会触发重规划，
                    # 第二轮会重跑同一个任务，把"下游没执行"的断言搅乱。
                    # stalled 明确表示"不再重试同一目标"。
                    "state": "stalled" if task["id"].startswith("t1") else "succeeded",
                    "note": "模拟零产出"}

        PL.run_one = _fail_t1
        _rc2 = PL.run("demo2", "写两个文件", "T1", 2)
        check("有任务没成功 → 返回 2（部分完成）", _rc2 == 2, str(_rc2))
        check("依赖失败的下游**没有被执行**",
              len(_seen2["ids"]) == 1, str(_seen2["ids"]))
finally:
    PL.TOPICS, PL.WORKTREES, _TP.ROOT, PL._parallel_now = _old

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
