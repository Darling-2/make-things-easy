#!/usr/bin/env python3
"""test-wiring.py — 接线测试：零 token，断言"谁调用了谁"

为什么单独一类
-------------
单元测试断言"函数返回什么"，接线测试断言"这个函数有没有被调用"。
前者全绿而后者断了，系统就是"一堆能跑的函数，但没人把它们连起来"——
这个项目真实发生过两次（调度器、topic 队列）。

接线测试不需要模型，所以可以进 functest、每次提交都跑。
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
PASS, FAIL = [], []


def check(label: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(label if cond else f"{label} {detail}")
    print(f"  {'✓' if cond else '✗'} {label}" + ("" if cond else f"  {detail}"))


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main() -> int:
    print("=" * 60)
    print("[接线] pipeline ↔ scheduler")
    pl = load("pl", STACK / "scripts" / "pipeline.py")
    sc = load("sc", STACK / "scripts" / "scheduler.py")

    calls: list[str] = []
    orig = {k: getattr(sc, k) for k in ("can_start", "prio_of", "register",
                                        "unregister", "p0_pending", "note_usage",
                                        "task_budget")}
    try:
        # 全部打桩成记录器，**任何真实副作用都不发生**
        def rec(name, ret):
            def f(*a, **k):
                calls.append(name)
                return ret(*a, **k) if callable(ret) else ret
            return f

        sc.can_start = rec("can_start", lambda role="executor": (False, "桩：拒绝"))
        sc.prio_of = rec("prio_of", lambda *a, **k: "P1")
        sc.register = rec("register", lambda *a, **k: (True, "ok"))
        sc.unregister = rec("unregister", lambda *a, **k: (True, "ok"))
        sc.p0_pending = rec("p0_pending", lambda: (False, "无 P0"))
        sc.note_usage = rec("note_usage", lambda *a, **k: None)
        sc.task_budget = rec("task_budget", lambda: (300, 40000))
        pl.SCHED = sc

        # 必须先建 topic：pipeline.run() 开头就检查 meta.json，
        # 不存在会直接 return 1，根本走不到 can_start（第一版就栽在这，
        # 于是"调度器被调用"这条假通过——因为 rc=1 恰好也等于期望值）。
        # **必须改 pl.TP 的 ROOT，不是另外 load 一份的**。
        # 第一版 load("tp") 得到的是另一个模块对象，pipeline 内部
        # `import topic as TP` 引用的是它自己的那份，改 ROOT 改错了对象 →
        # 测试往真实的 ~/topics 里写了一个只有 .lock 的空目录（wiringdemo）。
        tmp = Path(tempfile.mkdtemp())
        old_pl_root = pl.TP.ROOT
        old_pl_topics = pl.TOPICS
        pl.TP.ROOT = tmp / "topics"
        pl.TOPICS = pl.TP.ROOT
        pl.TP.new("wiringdemo")
        try:
            rc = pl.run("wiringdemo", "随便做点什么", "T1")
        finally:
            pl.TP.ROOT = old_pl_root
            pl.TOPICS = old_pl_topics
            shutil.rmtree(tmp, ignore_errors=True)
        check("pipeline 调用了 scheduler.can_start", "can_start" in calls, str(calls))
        check("调度器拒绝时 pipeline 不开工（rc=1）", rc == 1, f"rc={rc}")

        # 顺序断言：先 can_start，再 prio_of（不能先分级后问资源）
        if "can_start" in calls and "prio_of" in calls:
            check("can_start 在 prio_of 之前",
                  calls.index("can_start") < calls.index("prio_of"), str(calls))

        # 执行路径上的接线：注册/回收/查 P0/记用量 都必须在源码里出现
        pipe_src = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
        for fn, why in (("SCHED.register(", "执行前注册实例"),
                        ("SCHED.unregister(", "执行后回收实例"),
                        ("SCHED.p0_pending(", "步骤边界查 P0"),
                        ("SCHED.note_usage(", "任务结束记用量")):
            check(f"pipeline 源码含 {fn}（{why}）", fn in pipe_src, "缺失")
    finally:
        for k, v in orig.items():
            setattr(sc, k, v)
        pl.SCHED = sc

    # ── 越界判定 ────────────────────────────────────────────
    # 2026-10-31 实测：执行者按 roles/executor.md 的要求追加了
    # progress.jsonl，被越界检查判成"改了不允许改的文件"，白烧一轮。
    # 角色提示词和控制面不能互相打架。
    print("[接线] 越界判定（stray_files）")
    check("写 progress.jsonl 不算越界",
          pl.stray_files(["progress.jsonl"], ["docs/SELF-REVIEW.md"]) == [],
          str(pl.stray_files(["progress.jsonl"], ["docs/SELF-REVIEW.md"])))
    check("write_set 内的文件不算越界",
          pl.stray_files(["docs/SELF-REVIEW.md"], ["docs/SELF-REVIEW.md"]) == [])
    check("改 write_set 之外的文件仍算越界",
          pl.stray_files(["scripts/life.py"], ["docs/SELF-REVIEW.md"])
          == ["scripts/life.py"])
    check(".git 内部变动不算越界",
          pl.stray_files([".git/index"], ["docs/X.md"]) == [])

    # ── 计划解析 ────────────────────────────────────────────
    # 抽 _parse_plan 是为了"write_set 全空时重规划一次"，抽取本身不能改行为。
    print("[接线] 计划解析（_parse_plan）")
    _raw = ('{"tasks":[{"id":"t1","goal":"写文档","write_set":["docs/A.md"],'
            '"verify_commands":["test -s docs/A.md"],"difficulty":"LIGHT"},'
            '{"id":"t2","goal":"没有验证命令","write_set":["x"],"verify_commands":[]}]}')
    _t = pl._parse_plan(_raw, 5)
    # 2026-11-02：不再丢弃"没写 verify 的任务"。调研任务本来就不该由 planner
    # 硬编验证命令（它没读文件），丢弃等于把整类 explorer 任务静默删掉。
    # 现在交给 ensure_verify 按角色兜底（报告存在 + 至少一个标题）。
    check("没有 verify 的任务也保留（交给 ensure_verify）", len(_t) == 2, str(len(_t)))
    check("difficulty 归一化成小写", _t[0]["difficulty"] == "light", _t[0]["difficulty"])
    check("write_set 原样保留", _t[0]["write_set"] == ["docs/A.md"], str(_t[0]["write_set"]))
    check("缺 role → executor", all(x["role"] == "executor" for x in _t),
          str([x["role"] for x in _t]))
    _t, _mode = pl._parse_plan(
        '{"mode":"research","tasks":[{"id":"t1","role":"explorer",'
        '"goal":"调研","write_set":["docs/research/x.md"],'
        '"verify_commands":["grep -q x docs/research/x.md"]}]}', 5,
        with_mode=True)
    check("mode=research 被解析出来", _mode == "research", _mode)
    check("role=explorer 被保留", _t[0]["role"] == "explorer", str(_t[0]))

    print("\n[接线] bridge ↔ topic 队列")
    br = load("br", STACK / "scripts" / "agent-bridge.py")
    br_src = (STACK / "scripts" / "agent-bridge.py").read_text(encoding="utf-8")
    check("bridge 有 _pass_topics", hasattr(br, "_pass_topics"))
    check("主循环调用了 _pass_topics", "_pass_topics(dry_run" in br_src)
    check("bridge 检查消息类型（I3）", "TRIGGERING" in br_src)
    check("bridge 检查账本终态", "账本已是" in br_src)

    print("\n[接线] pipeline ↔ 账本 / 交接")
    pipe_src2 = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
    for fn, why in (("TP.add_task(", "规划后登记账本"),
                    ("TP.set_state(", "结束时更新账本"),
                    ("HANDOFF.triggers(", "检查交接触发器"),
                    ("HANDOFF.save_pkg(", "写交接包")):
        check(f"pipeline 源码含 {fn}（{why}）", fn in pipe_src2, "缺失")

    print("\n[接线] 阶段 A / 方案审查 / 结构化记录")
    for fn, why in (("assess(", "阶段 A 目标评估"),
                    ("plan_review(", "第二类检查：方案审查"),
                    ("write_verify_record(", "结构化检查记录")):
        check(f"pipeline 源码含 {fn}（{why}）", fn in pipe_src2, "缺失")
    check("pipeline 源码含 worth_doing 守卫",
          'if not asmt.get("worth_doing", True):' in pipe_src2, "守卫缺失")

    # 行为验证：阶段 A 判 false 时必须**不开工**（return 3），且不调 plan()。
    # 只断言源码里有字符串不够——那只能证明"写了这句话"，不能证明它拦得住。
    print("\n[行为] 盲审结果三分类（上游故障 ≠ 产物不合格）")
    # 实测（2026-10-30 23:25）：上游 "All models exhausted" 被当成 reject，
    # 执行者被要求返工两轮，而产物本身已经验证通过。这条必须锁住。
    pl_cls = load("pl_cls", STACK / "scripts" / "pipeline.py")
    check("pass → pass",
          pl_cls.classify_audit({"verdict": "pass"}) == "pass")
    check("reject → reject",
          pl_cls.classify_audit({"verdict": "reject"}) == "reject")
    check("error（上游 429）→ infra",
          pl_cls.classify_audit({"verdict": "error",
                                 "reasons": ["__ERROR__ HTTP 429"]}) == "infra")
    check("空 verdict → infra（没给出判断，不能据此认定产物有问题）",
          pl_cls.classify_audit({}) == "infra")
    # 上游故障的两种形态都要能识别：执行者 rc!=0 且输出里有 429/5xx，
    # 以及检查者 verdict=error。
    check("执行者 429 → 判为上游故障",
          pl_cls.is_upstream_failure(
              2, "No reply: every provider in the fallback chain kept failing"))
    check("执行者 HTTP 502 → 判为上游故障",
          pl_cls.is_upstream_failure(2, "__ERROR__ HTTP 502: upstream_error"))
    check("执行者正常失败 → 不是上游故障",
          not pl_cls.is_upstream_failure(1, "BLOCKED: 缺少依赖"))
    check("执行成功 → 不是上游故障",
          not pl_cls.is_upstream_failure(0, ""))

    src_infra = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
    check("执行者上游故障不消耗返工轮次（rounds -= 1）",
          "rounds -= 1" in src_infra)
    check("执行者上游故障有重试上限", "exec_infra >= 3" in src_infra)
    check("盲审原地重试（不回到外层循环重跑执行者）",
          "for _try in range(3)" in src_infra)
    check("盲审重试用尽后不消耗轮次", "未消耗返工轮次" in src_infra)

    print("\n[行为] 阶段 A 判不值得做 → 不开工")
    # 不要在这里 import tempfile / importlib：它们在模块级已导入，
    # 在函数内再 import 一次会把整个函数内的名字变成局部变量，
    # 导致前面已有的 tempfile.mkdtemp() 抛 UnboundLocalError。
    # （这类变量遮蔽在这个项目里已经踩过 5 次，写进 ENGINEERING-DISCIPLINE。）
    pl = load("pl_wiretest", STACK / "scripts" / "pipeline.py")
    tmp_topics = Path(tempfile.mkdtemp(prefix="wire-a-"))
    tname = "user-wiretest"
    (tmp_topics / tname / "workspace").mkdir(parents=True)
    (tmp_topics / tname / "meta.json").write_text('{"name": "%s"}' % tname,
                                                 encoding="utf-8")
    real_topics, real_assess, real_plan = pl.TOPICS, pl.assess, pl.plan
    # 也要把调度器桩掉：这条用例验的是"阶段 A 判 false → rc=3"的接线，
    # 不该因为**测试那一刻机器内存紧张**而失败。实测 2026-11-02：
    # 并发跑着 3 个会话时 MemAvailable 降到 1202MB，调度器拒绝开工，
    # rc 变成 1，用例红——而代码一行没错。测试不能依赖运行时资源。
    real_can_start = pl.SCHED.can_start
    pl.SCHED.can_start = lambda *a, **k: (True, "测试桩：放行")
    called = {"plan": 0}

    def fake_plan(*a, **k):
        called["plan"] += 1
        return 0, [], ""

    try:
        pl.TOPICS = tmp_topics
        pl.assess = lambda *a, **k: {"worth_doing": False, "reason": "已被现有能力覆盖"}
        pl.plan = fake_plan
        rc = pl.run(tname, "重复的事", "T1")
    finally:
        pl.TOPICS, pl.assess, pl.plan = real_topics, real_assess, real_plan
        pl.SCHED.can_start = real_can_start

    check("阶段 A 判 false 时返回 3", rc == 3, f"实际 rc={rc}")
    check("阶段 A 判 false 时没有进入规划", called["plan"] == 0,
          f"plan 被调用 {called['plan']} 次")

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        for f in FAIL:
            print(f"  ✗ {f}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
