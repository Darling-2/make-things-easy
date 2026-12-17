#!/usr/bin/env python3
"""WBS 规划 + 探索者维度发现 + 交付后增量探索（2026-11-14 用户维度类比）的单元测试。

  [W1] plan_check._wbs_tree_problems：parent 不存在/自指/成环/父节点无集成验收
       → 各自报错挂在对应 task 上；合法树 → 无问题
  [W2] Finding.new_dimensions：material() 展示「本轮新发现的维度」；空则不展示
  [W3] 增量探索种子：最近 integrated 且未消费 → _pick_seed 返回
       (seed, "increment")；已消费 → 落回常规来源
全程离线：tmp store/life，零模型调用。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test-wbs-dimensions：需要 fcntl.flock。真判定在设备上跑。")
    sys.exit(0)

sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import offline_model_config  # noqa: E402

offline_model_config()

tmp = Path(tempfile.mkdtemp(prefix="wbs-dim-"))
os.environ["HOME"] = str(tmp)
os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
(tmp / "topics").mkdir()
(tmp / "life" / "eval").mkdir(parents=True)

from agent_stack.contracts import Finding                 # noqa: E402
from agent_stack.flow import autonomy as AUT              # noqa: E402
from agent_stack.flow.plan_check import _wbs_tree_problems  # noqa: E402
from agent_stack.agents import explorer as EXP            # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for   # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


print("\n[W1] WBS 树校验（parent 存在/无环/父带集成验收）")
tree = [
    {"id": "root", "part": "集成", "parent": "",
     "verify_commands": ["python3 integration_test.py"]},
    {"id": "a", "part": "模块A", "parent": "root",
     "verify_commands": ["grep -q A a.py"]},
    {"id": "b", "part": "模块B", "parent": "root",
     "verify_commands": ["grep -q B b.py"]},
]
bad = _wbs_tree_problems(tree)
check("合法 WBS 树 → 无问题", bad == {}, str(bad))
bad2 = _wbs_tree_problems([
    {"id": "x", "part": "孤儿", "parent": "ghost",
     "verify_commands": ["true"]},
])
check("parent 不存在 → 报错挂在子节点", "ghost" in str(bad2.get("x")), str(bad2))
bad3 = _wbs_tree_problems([
    {"id": "p", "part": "父", "parent": "c",
     "verify_commands": ["test -s p"]},
    {"id": "c", "part": "子", "parent": "p",
     "verify_commands": ["test -s c"]},
])
check("层级成环 → 报错", any("成环" in x for x in bad3.get("p", []) + bad3.get("c", [])),
      str(bad3))
bad4 = _wbs_tree_problems([
    {"id": "root", "part": "聚合点没有验收", "parent": ""},
    {"id": "leaf", "part": "叶子", "parent": "root",
     "verify_commands": ["grep -q x leaf.py"]},
])
check("父节点无集成验收 → 报错挂在父节点",
      "聚合验收点" in str(bad4.get("root", [])), str(bad4))

print("\n[W2] Finding.new_dimensions：探索者认识世界的产出")
f = Finding(source="web", problem="x", proposal="y",
            new_dimensions=["发现论文《X》给了新的评估维度",
                            "发现现成库 Y 可复用"])
mat = f.material()
check("material 展示新维度段", "本轮新发现的维度" in mat and "评估维度" in mat)
f_empty = Finding(source="web", problem="x", proposal="y")
check("无新维度 → 不展示该段", "本轮新发现的维度" not in f_empty.material())

print("\n[W3] 增量探索种子：交付后找新维度（维度类比闭环）")
life = Path(os.environ["AGENT_STACK_LIFE_DIR"])
life.joinpath("autonomy.jsonl").write_text(
    json.dumps({"kind": "integrated", "topic": "t-done", "origin": "autonomous",
                "rounds": 5, "defects": 1}, ensure_ascii=False) + "\n",
    encoding="utf-8")
st = TopicStore(tmp / "topics")
st.create("t-done", "已交付的任务", tag_for("autonomous"))
st.set_phase("t-done", "closed", closed_reason="终审通过")
seed, src, pid, tried = AUT._pick_seed(st, {})
check("最近交付 → 增量探索种子", src == "increment", f"src={src}")
check("种子点名交付物与找新维度", "t-done" in seed and "增量探索" in seed, seed[:80])
# 再放一行「已消费」标记（discover source=increment topic=t-done）→ 落回
with life.joinpath("autonomy.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"kind": "discover", "source": "increment",
                         "topic": "t-done", "ok": True}, ensure_ascii=False) + "\n")
seed2, src2, _, _ = AUT._pick_seed(st, {})
check("已消费的交付不再增量探索", src2 != "increment", f"src={src2}")

print("\n" + "=" * 52)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("test-wbs-dimensions 通过")
