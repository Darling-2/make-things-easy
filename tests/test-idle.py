#!/usr/bin/env python3
"""闲置任务选择器的确定性测试（不调模型、不碰真实目录）。

为什么单独一个文件：`idle.py` 决定"闲置时间干什么"，这是行为策略，
不是接线。它错了的表现是"系统看起来很忙，但做的都是自检"——
这种退化不会让任何现有测试变红。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

import idle as I  # noqa: E402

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


# ── 用临时目录替换真实 topics / rotation / 产物路径，绝不污染生产数据 ──
tmp = Path(tempfile.mkdtemp(prefix="idle-test-"))
_REDIRECT = ("TOPICS", "ROTATION", "SKILLS", "KNOWLEDGE", "ARCHIVE", "HERMES",
             "STATS")
real_vals = {k: getattr(I, k) for k in _REDIRECT}
I.TOPICS = tmp / "topics"
I.ROTATION = tmp / "rotation.json"
# 产物证据的三个来源也要重定向：否则 `_evidence_age()` 会去读真实的
# skills/*/SKILL.md，测试结果就取决于"这台机器上最近有没有加过 skill"。
I.SKILLS = tmp / "skills"
I.KNOWLEDGE = tmp / "knowledge"
I.ARCHIVE = tmp / "archive"
# meta_finding() 会连 ~/.hermes/*/state.db，指到空目录 → 稳定返回 None
I.HERMES = tmp / "hermes"
I.STATS = tmp / "profile-stats.json"

# curiosity / hypotheses 是 explore_report() 内部 import 的模块，
# 它们的路径常量同样要指到临时目录，否则种子池来自真实 docs（不可复现）。
import curiosity as CUR  # noqa: E402
import hypotheses as HYP  # noqa: E402
_CUR_REDIRECT = ("STACK", "LIFE", "KNOWLEDGE", "HYPOTHESES", "STATE")
_CUR_REAL = {k: getattr(CUR, k) for k in _CUR_REDIRECT}
CUR.STACK = tmp / "stack"          # 空目录 → 没有 docs/skills/scripts → 0 颗种子
CUR.LIFE = tmp / "life"
CUR.KNOWLEDGE = tmp / "knowledge"
CUR.HYPOTHESES = tmp / "hypotheses.jsonl"
CUR.STATE = tmp / "curiosity_state.json"
_HYP_REAL = {k: getattr(HYP, k) for k in ("LIFE", "HYPOTHESES", "RESULTS")}
HYP.LIFE = tmp / "life"
HYP.HYPOTHESES = tmp / "hypotheses.jsonl"
HYP.RESULTS = tmp / "hypothesis-results.jsonl"

# explorer 也会被 explore_report() 调用（池子空时的代码体检），
# 它的路径默认指向 ~/agent-stack 主工作树，不重定向就会去扫生产仓库。
import explorer as EX  # noqa: E402
_EX_REAL = {k: getattr(EX, k) for k in ("STACK", "SCRIPTS", "TESTS", "BACKLOG")}
EX.STACK = tmp / "ex"
EX.SCRIPTS = tmp / "ex" / "scripts"
EX.TESTS = tmp / "ex" / "tests"
EX.BACKLOG = tmp / "life" / "backlog.jsonl"
for d in (EX.SCRIPTS, EX.TESTS):
    d.mkdir(parents=True, exist_ok=True)


def mk(topic: str, *, goal: str = "", idle_opt: bool = False,
       files: tuple = ("a.txt",), done: int = 0) -> None:
    d = I.TOPICS / topic
    (d / "workspace").mkdir(parents=True, exist_ok=True)
    for f in files:
        (d / "workspace" / f).write_text("x", encoding="utf-8")
    (d / "meta.json").write_text(json.dumps(
        {"name": topic, "paused": False, "goal": goal,
         "idle_optimize": idle_opt}), encoding="utf-8")
    tasks = {f"t{i}": {"state": "succeeded"} for i in range(done)}
    (d / "ledger.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")


try:
    print("\n[1] 权重")
    w = I.weights()
    check("默认权重是 project 最高", w["project"] > w["capability"] >= w["meta"],
          str(w))
    check("project 权重严格大于 system", w["project"] > w["system"], str(w))

    print("\n[2] 项目筛选")
    mk("empty", goal="", done=0)                    # 空项目：应排除
    mk("nogoal", goal="", done=0, files=("a.txt",))  # 无目标无成果：应排除
    mk("hasgoal", goal="写个报告", done=0)            # 有目标：应保留
    mk("hasdone", goal="", done=1)                   # 有成果：应保留
    mk("optin", goal="", done=1, idle_opt=True)      # 用户开关：排最前
    names = [p["topic"] for p in I.active_projects()]
    check("空项目被排除", "empty" not in names, str(names))
    check("无目标无成果被排除", "nogoal" not in names, str(names))
    check("有目标的项目保留", "hasgoal" in names, str(names))
    check("有成果的项目保留", "hasdone" in names, str(names))
    check("idle_optimize 排最前", names and names[0] == "optin", str(names))

    print("\n[3] explore() 的优先级")
    f = I.explore()
    kinds = [x["kind"] for x in f]
    check("explore 至少产出一条", bool(f), str(kinds))
    check("project 排在最前", kinds and kinds[0] == "project", str(kinds))
    check("project 命中用户开启闲置优化的项目",
          f and f[0].get("topic") == "optin", str(f[0] if f else {}))
    check("每条都有可验证的验收标准",
          all(x.get("measurable") for x in f), str([x.get("measurable") for x in f]))

    print("\n[4] 冷却：刚复盘过的不再重复")
    I.record("project", "optin")
    f2 = I.explore()
    proj = [x for x in f2 if x["kind"] == "project"]
    check("冷却期内不再复盘同一个项目",
          not proj or proj[0].get("topic") != "optin",
          str([x.get("topic") for x in proj]))

    print("\n[5] 能力扩展有冷却")
    I.record("capability")
    f3 = [x for x in I.explore() if x["kind"] == "capability"]
    check("刚做过 capability 就不再提", not f3, str(f3))

    print("\n[6] 枯竭自证（空池要能说清原因）")
    # 所有类都产不出时，report 必须给出逐类原因，而不是空列表了事
    I.SKILLS = tmp / "no-skills"
    I.KNOWLEDGE = tmp / "no-know"
    I.ARCHIVE = tmp / "no-archive"
    I.record("project", "optin")
    I.record("project", "hasgoal")
    I.record("project", "hasdone")
    rep = I.explore_report()
    check("候选为空时 blocked 非空", bool(rep["blocked"]), str(rep["blocked"])[:200])
    check("每类 blocked 都带 state 和 why",
          all(v.get("state") and v.get("why") for v in rep["blocked"].values()),
          str(rep["blocked"])[:200])
    check("report 带输入指纹", bool(rep.get("fingerprint")), str(rep)[:120])

    print("\n[7] next_eligible：只报**被挡住**的类别的到期时刻")
    # 这一条守的是"按状态睡"的前提：如果某个类别现在就能做，
    # 就不该产生"等待点"。否则 min(waits) 恒为 0，conductor 把睡眠
    # 钳到 MIN_WAIT=60s，退化成每分钟醒一次问「有活吗」。
    I.SKILLS = tmp / "skills2"
    I.KNOWLEDGE = tmp / "know2"
    I.ARCHIVE = tmp / "arch2"
    (tmp / "skills2").mkdir(exist_ok=True)
    (tmp / "know2").mkdir(exist_ok=True)
    (tmp / "arch2").mkdir(exist_ok=True)
    # 让所有项目都过冷却 → project 类"现在就能做" → 不该有等待点
    I.ROTATION.write_text(json.dumps({}), encoding="utf-8")
    rep2 = I.explore_report()
    has_proj = any(x["kind"] == "project" for x in rep2["candidates"])
    if has_proj:
        check("有可做的 project 时 next_eligible 不是 0",
              (rep2.get("next_eligible") is None) or rep2["next_eligible"] > 60,
              f"next_eligible={rep2.get('next_eligible')}")
    else:
        check("（跳过）本用例没有可做的 project", True)
    # 反过来：全都挡住时必须给出一个**正数**等待，且不是 0
    for _p in ("optin", "hasgoal", "hasdone"):
        I.record("project", _p)
    I.record("capability")
    I.record("curiosity")
    I.record("meta")
    rep3 = I.explore_report()
    ne = rep3.get("next_eligible")
    check("全被挡住时给正的等待秒数", ne is None or ne > 0, f"ne={ne}")

    print("\n[8] 复盘不重复提「刚失败过」的目标")
    # 这一条守的是 2026-11-02 00:20 的死循环：一个写 .git/hooks/pre-commit 的
    # 任务连撞三轮 stalled（worktree 里 .git 是文件不是目录，建不出来），
    # 下一轮复盘又提出同一个目标，每圈 20 分钟。
    check("goal_key 数字归一（同一个问题的不同措辞算同一条）",
          I.goal_key("失败率 43% 的根因") == I.goal_key("失败率 56% 的根因"),
          f"{I.goal_key('失败率 43% 的根因')} vs {I.goal_key('失败率 56% 的根因')}")
    check("goal_key 不同目标不相等",
          I.goal_key("写 README") != I.goal_key("写 CHANGELOG"))

    d = I.TOPICS / "loopdemo"
    (d / "workspace").mkdir(parents=True, exist_ok=True)
    (d / "workspace" / "a.txt").write_text("x", encoding="utf-8")
    (d / "meta.json").write_text(json.dumps(
        {"name": "loopdemo", "paused": False, "goal": "演示", "idle_optimize": False}),
        encoding="utf-8")
    (d / "ledger.json").write_text(json.dumps({"tasks": {
        "t1": {"state": "stalled", "goal": "创建 .git/hooks/pre-commit 钩子",
               "updated_at": "2026-11-02 00:20:27"},
        "t2": {"state": "succeeded", "goal": "写 README",
               "updated_at": "2026-11-02 00:10:00"},
        "t3": {"state": "failed", "goal": "加 CI 配置",
               "updated_at": "2026-11-02 00:21:00"},
    }}), encoding="utf-8")
    bad = I.recent_failed_goals("loopdemo")
    check("只收 stalled/failed 的目标", len(bad) == 2, str(bad))
    check("成功的不算失败", not any("README" in g for g in bad), str(bad))
    check("最近失败的排在前面", bad and "CI" in bad[0], str(bad))
    check("没有账本的项目返回空", I.recent_failed_goals("nope") == [])

finally:
    for k, v in real_vals.items():
        setattr(I, k, v)
    for k, v in _CUR_REAL.items():
        setattr(CUR, k, v)
    for k, v in _HYP_REAL.items():
        setattr(HYP, k, v)
    for k, v in _EX_REAL.items():
        setattr(EX, k, v)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
