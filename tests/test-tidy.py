#!/usr/bin/env python3
"""tidy 的回归：归属判定 / 终态回收 / 残留归档。

  [A] worktree 目录 → topic 最长前缀归属
  [B] 终态回收：closed 的检出被收，running 的检出一个不碰
  [C] 残留归档：允许清单内的文件进 archive/，不删除、不覆盖历史
全程临时目录 + 真 git，不调模型。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts"))

_tmp = Path(tempfile.mkdtemp(prefix="tidy-"))
os.environ.setdefault("AGENT_STACK_HOME", str(_tmp / "home"))
os.environ.setdefault("AGENT_STACK_TOPICS", str(_tmp / "topics"))

import tidy  # noqa: E402
from agent_stack.contracts import TopicTag  # noqa: E402
from agent_stack.flow import workspace as WS  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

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


print("\n[A] 最长前缀归属")
phases = {"epic-x-20261107-m1": "closed",
          "epic-x-20261107-m1-p1": "legacy",
          "1-P0-Immediate-config-on": "running",
          "demo": "closed"}
fake_wt = _tmp / "wt"
for d in ("epic-x-20261107-m1-p1-p2",   # 归 m1-p1（最长前缀）
          "1-P0-Immediate-config-on-p0",  # 归 1-P0（running，不许碰）
          "unknown-topic-xyz"):          # 认不出归属
    (fake_wt / d).mkdir(parents=True, exist_ok=True)
tidy.WORKTREES = fake_wt
stale = tidy.stale_worktrees(phases)
stale_names = [d.name for d, _ in stale]
check("m1-p1-p2 归到 m1-p1 且可回收", "epic-x-20261107-m1-p1-p2" in stale_names,
      str(stale_names))
check("running 的 1-P0 检出不回收",
      "1-P0-Immediate-config-on-p0" not in stale_names, str(stale_names))
check("认不出归属的不动",
      "unknown-topic-xyz" not in stale_names, str(stale_names))

print("\n[B] 真回收：closed 的检出被收、workspace prune")
store = TopicStore(root=_tmp / "topics")
store.create("tp1", "测试", TopicTag())
store.set_phase("tp1", "closed")
wsrepo = _tmp / "topics" / "tp1" / "workspace"
wsrepo.mkdir(parents=True)
WS.ensure_git(wsrepo)
wt = WS.make_worktree(wsrepo, "tp1", "t1", root=fake_wt)
check("worktree 已建", wt.is_dir())
tidy.WORKTREES = fake_wt
tidy.TOPICS = _tmp / "topics"
n = tidy.gc_worktrees(log=lambda m: None, phases={"tp1": "closed"})
check("closed topic 的检出被回收", n == 1 and not wt.is_dir(), f"n={n}")
import subprocess  # noqa: E402
_lst = subprocess.run(["git", "-C", str(wsrepo), "worktree", "list", "--porcelain"],
                      capture_output=True, text=True)
reg = _lst.stdout
# 精确匹配分支引用与 worktree 路径：裸子串 "t1" 会误中路径里的 topic 名 "tp1"；
# 同时要求 rc==0，防止仓库损坏输出空串时假过。
check("workspace 的 worktree 注册已 prune",
      _lst.returncode == 0 and "branch refs/heads/pipe/tp1/t1" not in reg,
      f"rc={_lst.returncode} {reg}")

print("\n[C] 残留归档")
fake_life = _tmp / "life"
fake_life.mkdir(parents=True, exist_ok=True)
(fake_life / "seed.log").write_text("x", encoding="utf-8")
(fake_life / "needs-human.jsonl.bak").write_text("x", encoding="utf-8")
(fake_life / "autonomy.jsonl.bak-clean-20261105").write_text(
    "x", encoding="utf-8")
(fake_life / "flow.json").write_text("活的不许动", encoding="utf-8")
tidy.LIFE = fake_life
n = tidy.archive_residue(log=lambda m: None)
arch = tidy.LIFE / "archive"
moved = sorted(p.name for p in arch.rglob("*") if p.is_file())
check("三个残留进 archive", n == 3 and moved == [
    "autonomy.jsonl.bak-clean-20261105", "needs-human.jsonl.bak", "seed.log"],
    str(moved))
check("活状态文件原地不动", (fake_life / "flow.json").exists())
n2 = tidy.archive_residue(log=lambda m: None)
check("重复跑幂等（不覆盖历史）", n2 == 0, f"n2={n2}")

print("\n[D] 容器相位保护 + 在飞引用守卫（2026-11-22 实锤钉面）")
# 容器相位 ∈ ACTIVE_PHASES：interface_refining 的检出一个都不许回收
cont_wt = fake_wt / "cont-x"
cont_wt.mkdir(parents=True, exist_ok=True)
stale = tidy.stale_worktrees(phases={"cont-x": "interface_refining"})
check("容器相位（interface_refining）检出被判在飞",
      all(d.name != "cont-x" for d, _ in stale),
      str([d.name for d, _ in stale]))
# 终态根的整棵 D8 树下面挂着在飞子容器的成员检出 → gc 必须跳过
dead_root = fake_wt / "dead-root"
(dead_root / "main" / "uid-x").mkdir(parents=True, exist_ok=True)
alive = _tmp / "topics" / "alive-kid"
alive.mkdir(parents=True, exist_ok=True)
(alive / "workstreams.json").write_text(json.dumps({"workstreams": [
    {"id": "w1", "worktree": str(dead_root / "main" / "uid-x")}]}),
    encoding="utf-8")
tidy.TOPICS = _tmp / "topics"
n = tidy.gc_worktrees(log=lambda m: None,
                      phases={"dead-root": "quarantined",
                              "alive-kid": "interface_refining"})
check("终态根的树有在飞引用 → 跳过回收",
      n == 0 and dead_root.is_dir(), f"n={n}")
# 引用消失后（子容器也终态）→ 正常回收
(alive / "workstreams.json").write_text(json.dumps({"workstreams": []}),
                                        encoding="utf-8")
n = tidy.gc_worktrees(log=lambda m: None,
                      phases={"dead-root": "quarantined",
                              "alive-kid": "closed"})
check("引用清零后正常回收", n == 1 and not dead_root.is_dir(), f"n={n}")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
sys.exit(0)
