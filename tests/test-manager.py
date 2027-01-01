#!/usr/bin/env python3
"""管理者（manager）的纯逻辑测试：触发条件、裁决解析、记录落盘。

不测 IO/会话：那部分要真起 hermes，放在真实环境验收里跑（见验收命令）。
这里保证的是**结构判据**不被改坏——管理者之所以存在，是因为
"共享路径 / 跨 topic 写冲突 / 系统动作"这些事不是关键词，是结构。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.ops import manager as MGR  # noqa: E402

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


print("\n[1] 路径归一化与共享路径判定")
check("去掉 ./ 前缀", MGR.norm_path("./scripts/manager.py") == "scripts/manager.py")
check("去掉绝对安装路径",
      MGR.norm_path("~/agent-stack/roles/planner.md") == "roles/planner.md")
check("docs/ 不算共享路径", MGR.shared_hits(["docs/X.md"]) == [])
check("tests/ 不算共享路径（不触发全局审查）",
      MGR.shared_hits(["tests/test-x.py"]) == [])
check("scripts/manager.py 是共享路径",
      MGR.shared_hits(["scripts/manager.py"]) == ["scripts/manager.py"])
check("普通新脚本不算共享路径（不靠关键词扩大影响面）",
      MGR.shared_hits(["scripts/new-tool.py"]) == [])
check("src/agent_stack 是共享路径",
      MGR.shared_hits(["src/agent_stack/ops/manager.py"]) != [])
check("config/ 是共享路径", MGR.shared_hits(["config/life.json"]) != [])

print("\n[2] 计划内写集冲突")
_dup = MGR.same_plan_conflicts([
    {"id": "t1", "write_set": ["scripts/a.py", "scripts/b.py"]},
    {"id": "t2", "write_set": ["./scripts/a.py"]},
])
check("两任务写同一文件 → 冲突", len(_dup) == 1 and _dup[0]["file"] == "scripts/a.py",
      str(_dup))
check("同一任务写两次不算冲突", MGR.same_plan_conflicts(
    [{"id": "t1", "write_set": ["docs/a.md", "./docs/a.md"]}]) == [])

print("\n[3] 跨 topic 在飞冲突")
_snap = {"topics": [
    {"name": "other", "in_flight": [
        {"id": "t9", "state": "running", "write_set": ["scripts/manager.py"]}]},
    {"name": "self", "in_flight": [
        {"id": "t1", "state": "running", "write_set": ["scripts/manager.py"]}]},
]}
_c = MGR.cross_topic_conflicts(
    "task", {"write_set": ["scripts/manager.py"]}, _snap, "self")
check("只报别的 topic，不报自己", len(_c) == 1 and _c[0]["topic"] == "other",
      str(_c))
check("不同文件不算冲突", MGR.cross_topic_conflicts(
    "task", {"write_set": ["docs/x.md"]}, _snap, "self") == [])

print("\n[4] 触发条件（空列表 = 本地免审）")
_docs_plan = {"tasks": [
    {"id": "t1", "write_set": ["docs/A.md"]},
    {"id": "t2", "write_set": ["docs/B.md"]},
]}
check("纯文档计划不触发", MGR.triggers("plan", _docs_plan, {}, "t") == [],
      str(MGR.triggers("plan", _docs_plan, {}, "t")))
_shared_plan = {"tasks": [{"id": "t1", "write_set": ["scripts/manager.py"]}]}
check("共享路径触发", any("共享路径" in x for x in
                        MGR.triggers("plan", _shared_plan, {}, "t")))
_dup_plan = {"tasks": [
    {"id": "t1", "write_set": ["scripts/a.py"]},
    {"id": "t2", "write_set": ["scripts/a.py"]},
]}
check("计划内冲突触发", any("写集冲突" in x for x in
                        MGR.triggers("plan", _dup_plan, {}, "t")))
check("proposal(kind=system) 触发", any("系统动作" in x for x in MGR.triggers(
    "proposal", {"kind": "system", "targets": []}, {}, "")))
check("proposal(risk=guarded) 触发", any("guarded" in x for x in MGR.triggers(
    "proposal", {"kind": "code", "risk": "guarded",
                 "targets": [{"dest": "docs/x.md"}]}, {}, "")))
check("proposal 的 targets 直接写字符串也不崩", any(
    "共享路径" in x for x in MGR.triggers(
        "proposal", {"kind": "code", "risk": "low",
                     "targets": ["scripts/manager.py"]}, {}, "")))
check("proposal 的字面量文档路径不触发", MGR.triggers(
    "proposal", {"kind": "code", "risk": "low",
                 "targets": ["docs/x.md"]}, {}, "") == [])
_wide = {"tasks": [
    {"id": "t1", "write_set": ["a/x.py"]},
    {"id": "t2", "write_set": ["b/x.py"]},
    {"id": "t3", "write_set": ["c/x.py"]},
    {"id": "t4", "write_set": ["docs/x.md"]},
]}
check("跨 3 目录 + 4 任务的宽计划触发",
      any("整体一致性" in x for x in MGR.triggers("plan", _wide, {}, "t")))

print("\n[5] 裁决解析：只认三种，取不到就 fail-closed")
check("approve", MGR.parse_verdict('{"verdict":"approve"}')["verdict"] == "approve")
check("rework", MGR.parse_verdict('{"verdict":"rework"}')["verdict"] == "rework")
check("前后有说明也能取到", MGR.parse_verdict(
    '先说明\n{"verdict":"block","reasons":["x"]}\n后说明')["verdict"] == "block")
check("非法值 → block", MGR.parse_verdict('{"verdict":"lgtm"}')["verdict"] == "block")
check("没有 JSON → block",
      MGR.parse_verdict("我觉得可以")["verdict"] == "block")
_v = MGR.parse_verdict('{"verdict":"rework","required_changes":"改 x"}')
check("标量字段被归一成数组", isinstance(_v["required_changes"], list),
      str(_v.get("required_changes")))

print("\n[6] 提示词带全局快照与只读边界")
_p = MGR.build_prompt("plan", {"tasks": []}, {"git": {"head": "abc"}},
                      ["改动落在共享路径：scripts/manager.py"], topic="t")
check("含触发原因", "scripts/manager.py" in _p)
check("含全局快照", '"head": "abc"' in _p)
check("要求只读", "只能读" in _p and "不能改" in _p)
check("裁决 schema 完整", all(k in _p for k in
                          ("verdict", "required_changes", "verification_gap")))

print("\n[7] 记录落盘（人是能复查的）")
with tempfile.TemporaryDirectory() as td:
    p = MGR.write_record(Path(td), "plan", "t-demo",
                         {"verdict": "block", "reasons": ["r"]})
    d = json.loads(Path(p).read_text(encoding="utf-8"))
    check("写在 manager/ 下", Path(p).parent.name == "manager", p)
    check("保留裁决与理由", d["verdict"] == "block" and d["reasons"] == ["r"],
          str(d))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
