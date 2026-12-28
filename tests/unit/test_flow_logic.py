#!/usr/bin/env python3
"""流程层纯逻辑测试：计划校验、调度、优先级、topic 存储。

这四块都不依赖模型、不依赖 git，是 v3 里最该被钉死的部分——
它们判错了，后面每一道闸都在为一个错误的目标做正确的事。
"""

from __future__ import annotations

import os
import sys
import shutil
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import (
    Origin,
    TopicPhase,
    TopicTag,
    Workstream,
    WorkstreamState,
)
from agent_stack.flow import plan_check as PC
from agent_stack.store.topic import TopicStore, tag_for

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


# ══════════════════════════════════════════════════════════
print("\n[P] 恒真验证检测")
CASES = [
    ("true", True), (":", True), ("exit 0", True), ("echo ok", True),
    ("printf x", True),
    ("test -f a.md || echo MISSING", True),
    ("test -f a.md || true", True),
    ("bash -c 'exit 0'", True),
    ("sh -c 'test -f x && true'", True),
    ("python3 -c \"print('ok')\"", True),
    # 能失败的必须放行
    ("test -s a.md", False),
    ("pytest tests/", False),
    ("bash -c 'pytest tests/'", False),
    ("grep -q x a.md", False),
    ("python3 -c \"import sys; sys.exit(1)\"", False),
    ("python3 -c \"assert 1\"", False),
    ("make verify", False),
    # 2026-12-27 e2e-smoke2 真机误杀：管道退出码由最后一段决定
    ("printf 'hello\\n' | cmp -s - hello.txt", False),
    ("echo hi && test -f x", False),
    ("echo 'a; b' | grep -q a", False),
    # 最后一段仍是 echo/printf → 仍然恒真
    ("echo ok; echo ok", True),
    ("echo \"a; b\"", True),
    ("test -f x && echo ok", False),
]
for cmd, should_reject in CASES:
    why = PC.toothless_verify(cmd)
    check(f"{'拒' if should_reject else '放'}：{cmd[:44]}",
          bool(why) == should_reject, f"why={why!r}")

check("python -c 的 unittest 断言方法能失败（不误杀）",
      PC.toothless_verify(
          "python3 -c 'import unittest; t=unittest.TestCase(); "
          "t.assertEqual(1, 1); t.assertRaises(ValueError, int, \"x\")'") == "")
check("python -c 只有 print 仍判恒真",
      "print" in PC.toothless_verify("python3 -c 'print(1)'"))


print("\n[P2] 占位符检测（Python 代码里的 {} 是语法，不是占位符）")
check("URL 占位变量仍拦",
      "占位" in PC.placeholder_verify("curl -fsSL https://x.dev/{owner}/{repo}"))
check("python -c 的 f-string 不误杀",
      PC.placeholder_verify("python3 -c 'name=\"a\"; assert f\"{name}\" == \"a\"'") == "")
check("python -c 的 dict 字面量不误杀",
      PC.placeholder_verify("python3 -c 'd={\"k\": 1}; assert d'") == "")
check("非 python 的 {name} 仍拦",
      "占位" in PC.placeholder_verify("grep -q '{name}' out.txt"))
check("python -c 里的 example.com 仍拦",
      "example" in PC.placeholder_verify("python3 -c 'import urllib.request as u; u.urlopen(\"https://example.com\")'"))
check("python -c 里测试 TODO 解析不误杀",
      PC.placeholder_verify("python3 -c 'from n import summarize; assert summarize(\"TODO: x\")[\"todos\"]'") == "")
check("非 python 的 TODO 占位命令仍拦",
      "TODO" in PC.placeholder_verify("grep TODO out.txt"))


print("\n[N] 路径归一（不能吃掉开头的点）")
check("./a/b 归一", PC.norm_rel("./a/b") == "a/b")
check(".git/hooks/x 保留点", PC.norm_rel(".git/hooks/x") == ".git/hooks/x",
      PC.norm_rel(".git/hooks/x"))
check("./.git/x 只剥 ./", PC.norm_rel("./.git/x") == ".git/x",
      PC.norm_rel("./.git/x"))
check("反斜杠转正斜杠", PC.norm_rel("a\\b") == "a/b")


print("\n[C] 计划校验")
good = {"id": "p1", "role": "executor", "part": "写 A",
        "write_set": ["a.md"], "verify_commands": ["test -s a.md"]}
check("合规计划无问题", PC.check_plan([good], require_part=True) == {})

bad_abs = {**good, "write_set": ["/etc/passwd"]}
check("绝对路径被拦", "p1" in PC.check_plan([bad_abs], require_part=True))

bad_up = {**good, "write_set": ["../x.md"]}
check(".. 被拦", "p1" in PC.check_plan([bad_up], require_part=True))

bad_git = {**good, "write_set": [".git/hooks/pre-commit"]}
check(".git 内部被拦", "p1" in PC.check_plan([bad_git], require_part=True))

bad_dep = {**good, "depends_on": ["nope"]}
check("依赖不存在被拦", "p1" in PC.check_plan([bad_dep], require_part=True))

bad_ver = {**good, "verify_commands": ["true", "echo ok"]}
check("验证全恒真被拦", "p1" in PC.check_plan([bad_ver], require_part=True))

bad_part = {**good, "part": ""}
check("part 为空被拦（require_part）",
      "p1" in PC.check_plan([bad_part], require_part=True))
check("part 为空不拦（不要求）",
      PC.check_plan([bad_part], require_part=False) == {})

bad_role = {**good, "role": "wizard"}
check("未知角色被拦", "p1" in PC.check_plan([bad_role], require_part=True))

bad_empty = {**good, "write_set": []}
check("空写集被拦", "p1" in PC.check_plan([bad_empty], require_part=True))


print("\n[G] 目标覆盖")
check("三个文件全覆盖",
      PC.goal_uncovered("创建 a.md、b.md、c.md",
                        [{"write_set": ["a.md"]}, {"write_set": ["b.md"]},
                         {"write_set": ["c.md"]}]) == [])
check("漏一个被抓",
      PC.goal_uncovered("创建 a.md、b.md、c.md",
                        [{"write_set": ["a.md"]}]) == ["b.md", "c.md"])
check("目标没点名文件名则不判",
      PC.goal_uncovered("优化性能", [{"write_set": ["x.md"]}]) == [])


print("\n[S] 调度")
tasks = [
    {"id": "b", "write_set": ["y"], "depends_on": ["a"]},
    {"id": "a", "write_set": ["x"]},
]
waves = PC.schedule(tasks)
check("依赖方被排到后一波",
      [t["id"] for t in waves[0]] == ["a"] and [t["id"] for t in waves[1]] == ["b"],
      str([[t["id"] for t in w] for w in waves]))

same = [{"id": "a", "write_set": ["same"]}, {"id": "b", "write_set": ["same"]}]
check("写集相交不同波", len(PC.schedule(same)) == 2)

disjoint = [{"id": "a", "write_set": ["x"]}, {"id": "b", "write_set": ["y"]}]
check("写集不交可同波", len(PC.schedule(disjoint)) == 1)

cyc = [{"id": "a", "write_set": ["x"], "depends_on": ["b"]},
       {"id": "b", "write_set": ["y"], "depends_on": ["a"]}]
w = PC.schedule(cyc)
check("环不抛异常且任务不丢",
      sorted(t["id"] for wave in w for t in wave) == ["a", "b"])

check("wave_gate 依赖未满足",
      PC.wave_gate({"id": "b", "depends_on": ["a"]}, {})[0] == PC.GATE_SKIP_DEP)
check("wave_gate 依赖满足",
      PC.wave_gate({"id": "b", "depends_on": ["a"]}, {"a": True})[0] == PC.GATE_RUN)
check("wave_gate 登记失败优先",
      PC.wave_gate({"id": "b"}, {}, {"b"})[0] == PC.GATE_SKIP_REG)


print("\n[T] 优先级由来源推导")
check("human = P0", tag_for("human").priority == 0)
check("external = P0（2026-11-05 起与人同档，同一优先队列）",
      tag_for("external").priority == 0 and tag_for("human").priority == 0)

# ── 队列调序：同优先级内 FIFO，boost 过的提前（后 boost 的更靠前）────
tmpq = tempfile.mkdtemp()
stq = TopicStore(Path(tmpq))
_a = stq.create("qa", "a", tag_for("human")); stq.set_phase("qa", TopicPhase.PLANNING.value)
_b = stq.create("qb", "b", tag_for("human")); stq.set_phase("qb", TopicPhase.PLANNING.value)
_c = stq.create("qc", "c", tag_for("external")); stq.set_phase("qc", TopicPhase.PLANNING.value)
seq0 = [t.name for t in stq.open_topics()]
check("默认队列形式（同档按创建先后）", seq0[:3] == ["qa", "qb", "qc"], str(seq0))
stq.boost("qb")
seq1 = [t.name for t in stq.open_topics()]
check("boost 后同档最前", seq1[0] == "qb", str(seq1))
stq.boost("qa")
seq2 = [t.name for t in stq.open_topics()]
check("后 boost 的更靠前（自由调换顺序）", seq2[:2] == ["qa", "qb"], str(seq2))
stq.boost("qb", on=False)
seq3 = [t.name for t in stq.open_topics()]
check("恢复 FIFO", seq3[0] == "qa", str(seq3))
shutil.rmtree(tmpq, ignore_errors=True)
check("manager = P2", tag_for("manager").priority == 2)
check("autonomous = P3", tag_for("autonomous").priority == 3)
check("未知来源按最低", tag_for("who-knows").priority == 3)
check("空来源按最低", tag_for("").priority == 3)


print("\n[O] topic 存储")
tmp = Path(tempfile.mkdtemp())
st = TopicStore(tmp)

t = st.create("demo", "做一个演示", tag_for("human"))
check("创建后阶段是 received", t.phase == TopicPhase.RECEIVED.value, t.phase)
check("created_at 已写", bool(t.created_at))
check("is_human", t.is_human)

t2 = st.create("demo", "改个目标", tag_for("autonomous"))
check("重复创建不新建", t2.created_at == t.created_at)
check("重复创建更新 tag", t2.tag.origin == Origin.AUTONOMOUS.value, t2.tag.origin)
check("重复创建不改阶段", t2.phase == TopicPhase.RECEIVED.value, t2.phase)

st.set_phase("demo", TopicPhase.PLANNING.value)
check("阶段可写", st.load("demo").phase == TopicPhase.PLANNING.value)

n1 = st.bump_round("demo", "planning")
n2 = st.bump_round("demo", "planning")
check("轮数递增", (n1, n2) == (1, 2), f"{n1},{n2}")

ws = [Workstream(id="p1", topic="demo", part="写 A", agent="executor",
                 goal="写 a.md", write_set=["a.md"],
                 verify_commands=["test -s a.md"]),
      Workstream(id="p2", topic="demo", part="写 B", agent="explorer",
                 goal="查 B", write_set=["b.md"],
                 verify_commands=["test -s b.md"])]
st.save_workstreams("demo", ws)
got = st.load_workstreams("demo")
check("工作流可读回", len(got) == 2 and got[0].id == "p1")

st.update_workstream("demo", "p1", state=WorkstreamState.SUCCEEDED.value,
                     rounds=2)
got = {w.id: w for w in st.load_workstreams("demo")}
check("工作流状态可更新", got["p1"].state == WorkstreamState.SUCCEEDED.value)
check("更新不影响其他", got["p2"].state == WorkstreamState.PENDING.value)
check("更新不存在的返回 None",
      st.update_workstream("demo", "nope", state="x") is None)

st.append_event("demo", {"event": "test"})
ev = (tmp / "demo" / "events.jsonl").read_text(encoding="utf-8")
check("事件追加", '"event": "test"' in ev)

check("open_topics 按优先级排序",
      [t.name for t in st.open_topics()] == ["demo"])


print("\n[Z] 目录穿越防护")
check("../ 被清理", "/" not in st.dir("../etc").name or
      st.dir("../etc").parent == tmp, str(st.dir("../etc")))
check("空名不崩", st.dir("").name == "unnamed")


print("\n[F] 探索发现落盘（规划的事实底座）")
from agent_stack.contracts import Finding  # noqa: E402
from agent_stack.flow import discovery as DISC  # noqa: E402

st.create("find-t", "一个有发现的 topic", tag_for("human"))
_f = Finding(id="f-probe", source="repo", problem="会话成本高",
             evidence=["docs/x.md:12"], proposal="启用内建压缩",
             risks=["缓存失效"], alternatives=["自研压缩"], author="explorer",
             producer_model="m-x")
DISC.save_finding(st, "find-t", _f)
_loaded = DISC.load_finding(st, "find-t")
check("发现可落盘并读回",
      _loaded is not None and _loaded.id == "f-probe"
      and _loaded.evidence == ["docs/x.md:12"]
      and _loaded.producer_model == "m-x",
      str(_loaded.to_dict() if _loaded else None)[:200])
check("没有发现时返回 None", DISC.load_finding(st, "demo") is None)


print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
