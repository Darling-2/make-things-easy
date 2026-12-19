#!/usr/bin/env python3
"""test-wiring.py — 接线测试：零 token，断言"谁调用了谁"

为什么单独一类
-------------
单元测试断言"函数返回什么"，接线测试断言"这个函数有没有被调用"。
前者全绿而后者断了，系统就是"一堆能跑的函数，但没人把它们连起来"——
这个项目真实发生过两次（调度器、topic 队列）。

经典 pipeline ↔ scheduler / 账本 / 阶段 A 的接线段已随 pipeline 删除；
自治落地的新接线是 life.run_project → intake.submit(origin=autonomous)
→ quad_runner.run_once，topic 状态按 _quad_rc 映射回旧 rc 语义
（0 成功 / 2 部分 / 4 上游不可用 / 1 失败），这里逐条钉住。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))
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
    print("[接线] life 自治落地 → Quad intake")
    life_src = (STACK / "scripts" / "life.py").read_text(encoding="utf-8")
    check("life 不再 import pipeline",
          "import pipeline" not in life_src, "经典 pipeline 已删除")
    check("run_project 经 intake.submit 立项",
          "intake.submit(" in life_src and 'origin="autonomous"' in life_src)
    check("提交后经 quad_runner.run_once 推进",
          "quad_runner.run_once(" in life_src)
    check("分级走 flow/tier.decide_tier",
          "from agent_stack.flow.tier import decide_tier" in life_src)
    check("_toothless 直用 plan_check",
          "from agent_stack.flow import plan_check as PC" in life_src
          and "PC.toothless_verify(cmd)" in life_src)
    check("pipeline.py 文件已删除",
          not (STACK / "scripts" / "pipeline.py").exists())

    print("\n[行为] _quad_rc：Quad 状态 → 旧 rc 语义")
    life = load("life_wiring", STACK / "scripts" / "life.py")
    cases = [
        ({"phase": "closed", "terminal_outcome": "succeeded"}, 0, "closed 完整交付"),
        ({"phase": "closed", "terminal_outcome": ""}, 0, "closed 无 outcome"),
        ({"phase": "closed", "terminal_outcome": "partial"}, 2, "closed 部分交付"),
        ({"phase": "quarantined", "terminal_outcome": "partial"}, 2,
         "预算隔离 partial"),
        ({"phase": "running", "terminal_outcome": ""}, 2, "仍在推进未收口"),
        ({"phase": "received", "terminal_outcome": ""}, 2, "已提交待推进"),
        ({"phase": "paused", "paused_by": "flow:budget"}, 2, "预算暂停"),
        ({"phase": "paused", "paused_by": "flow:fair"}, 2, "让位暂停"),
        ({"phase": "paused", "paused_by": "flow:manual"}, 2, "人工暂停"),
        ({"phase": "paused", "paused_by": "flow:upstream"}, 4, "上游不可用"),
        ({"phase": "paused", "paused_by": "flow:infra"}, 4, "后端基础设施故障"),
        ({"phase": "failed", "terminal_outcome": "failed"}, 1, "failed"),
        ({"phase": "quarantined", "terminal_outcome": ""}, 1, "隔离非 partial"),
        ({"phase": "failed", "terminal_outcome": "cancelled"}, 1, "cancelled"),
    ]
    for topic, want, why in cases:
        got = life._quad_rc(topic)
        check(f"{why} → rc={want}", got == want, f"got {got} {topic}")

    print("\n[行为] _quad_topic_name：复用项目名 / 撞账派生稳定名")

    class _T:
        def __init__(self, goal="", unit_id=""):
            self.goal, self.unit_id = goal, unit_id

    class _Store:
        def __init__(self, topics):
            self.topics = topics

        def exists(self, name):
            return name in self.topics

        def load(self, name):
            return self.topics[name]

    check("项目名未被占用 → 直接用",
          life._quad_topic_name("proj", "改进目标", _Store({})) == "proj")
    check("同名同目标且是 Quad 容器 → 复用（幂等续提）",
          life._quad_topic_name(
              "proj", "改进目标",
              _Store({"proj": _T("改进目标", "u1")})) == "proj")
    derived = life._quad_topic_name(
        "proj", "改进目标", _Store({"proj": _T("项目原目标", "")}))
    check("撞旧账/不同目标 → 派生名", derived.startswith("proj-auto-"), derived)
    check("派生名稳定（同目标重提同名）",
          derived == life._quad_topic_name(
              "proj", "改进目标", _Store({"proj": _T("项目原目标", "")})))
    check("不同目标派生名不同",
          derived != life._quad_topic_name(
              "proj", "另一个改进", _Store({"proj": _T("项目原目标", "")})))

    print("\n[行为] decide_tier 迁移后语义不变")
    from agent_stack.flow.tier import decide_tier
    check("显式优先", decide_tier("改一行", "T2")[0] == "T2")
    check("含重构 → T2", decide_tier("重构调度器")[0] == "T2")
    check("含改一行 → T0", decide_tier("改一行注释")[0] == "T0")
    check("模糊默认 T1", decide_tier("看看项目")[0] == "T1")

    # ── 越界判定 ────────────────────────────────────────────
    # 2026-10-31 实测：执行者按 roles/executor.md 的要求追加了
    # progress.jsonl，被越界检查判成"改了不允许改的文件"，白烧一轮。
    # 角色提示词和控制面不能互相打架。
    print("\n[接线] 越界判定（stray_files）")
    from agent_stack.flow import workspace as WS
    check("写 progress.jsonl 不算越界",
          WS.stray_files(["progress.jsonl"], ["docs/SELF-REVIEW.md"]) == [],
          str(WS.stray_files(["progress.jsonl"], ["docs/SELF-REVIEW.md"])))
    check("write_set 内的文件不算越界",
          WS.stray_files(["docs/SELF-REVIEW.md"], ["docs/SELF-REVIEW.md"]) == [])
    check("改 write_set 之外的文件仍算越界",
          WS.stray_files(["scripts/life.py"], ["docs/SELF-REVIEW.md"])
          == ["scripts/life.py"])
    check(".git 内部变动不算越界",
          WS.stray_files([".git/index"], ["docs/X.md"]) == [])

    print("\n[接线] bridge ↔ topic 队列")
    br_src = (STACK / "scripts" / "agent-bridge.py").read_text(encoding="utf-8")
    try:
        br = load("br", STACK / "scripts" / "agent-bridge.py")
        check("bridge 有 _pass_topics", hasattr(br, "_pass_topics"))
    except (Exception, SystemExit) as exc:  # noqa: BLE001  # 外部 Hermes 消息库缺失时只查源码接线
        print(f"  · bridge 装载跳过（{type(exc).__name__}: {exc}），只查源码")
        check("bridge 有 _pass_topics（源码）", "def _pass_topics" in br_src)
    check("主循环调用了 _pass_topics", "_pass_topics(dry_run" in br_src)
    check("bridge 检查消息类型（I3）", "TRIGGERING" in br_src)
    check("bridge 检查账本终态", "账本已是" in br_src)

    print("\n[行为] 盲审结果三分类（上游故障 ≠ 产物不合格）")
    # 实测（2026-10-30 23:25）：上游 "All models exhausted" 被当成 reject，
    # 执行者被要求返工两轮，而产物本身已经验证通过。这条必须锁住。
    from agent_stack.ops import checker as CK
    check("pass → pass", CK.classify({"verdict": "pass"}) == "pass")
    check("reject → reject", CK.classify({"verdict": "reject"}) == "reject")
    check("error（上游 429）→ infra",
          CK.classify({"verdict": "error",
                       "reasons": ["__ERROR__ HTTP 429"]}) == "infra")
    check("空 verdict → infra（没给出判断，不能据此认定产物有问题）",
          CK.classify({}) == "infra")
    check("执行者 429 → 判为上游故障",
          WS.is_upstream_failure(
              2, "No reply: every provider in the fallback chain kept failing"))
    check("执行者 HTTP 502 → 判为上游故障",
          WS.is_upstream_failure(2, "__ERROR__ HTTP 502: upstream_error"))
    check("执行者正常失败 → 不是上游故障",
          not WS.is_upstream_failure(1, "BLOCKED: 缺少依赖"))
    check("执行成功 → 不是上游故障",
          not WS.is_upstream_failure(0, ""))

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
