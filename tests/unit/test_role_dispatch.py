#!/usr/bin/env python3
"""角色派活的**闭合性**：计划里能出现的角色名，必须等于流程能跑起来的角色。

为什么单独一个文件：这个 bug 的每一半都"看起来有测试覆盖"。
`plan_check` 有角色检查、`planner` 有可派清单、`capabilities` 有提示词表、
`limits` 有并发表、`contracts` 有枚举——五处都写着 scribe，
唯独 `flow.workstream.agent_for` 的映射表里没有它。于是：

  · 规划者派 `scribe` → 合法（枚举里有）；
  · 检查者放行 → 合法（`check_plan` 读 `task["role"]`，而 v3 的
    `Workstream.to_dict()` 发的是 `agent` → 永远取到 None → 落到默认
    "executor" → 这条闸在 v3 里一次都没触发过）；
  · `agent_for("scribe")` 不在表里 → 回落成**裸 `Agent()`**；
  · 三层深之后 `prompt_body()` 抛裸 `NotImplementedError`（无消息）；
  · `scripts/flow.py` 的兜底只印类型名 → journal 里剩一行
    `本轮异常（NotImplementedError: ）`。

实测 2026-11-04 06:30:59，topic `wp7e-entrypoints-docs` 的 p4
（`workstreams.json` 里 `agent="scribe"`）就是这么把一轮打死的。
所以这里同时钉四件事：**清单闭合**、**闸读得到字段**、
**跑不了的角色在派活前就被拦**、**漏网时失败点带着角色名**。
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.agents.base import AgentTask  # noqa: E402
from agent_stack.agents.planner import DISPATCHABLE  # noqa: E402
from agent_stack.contracts import AgentRole, Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import plan_check as PC  # noqa: E402
from agent_stack.flow import roles as REG  # noqa: E402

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


# ── [1] 清单闭合：可派 ⊆ 能跑 ──────────────────────────────
print("\n[1] planner 能派的角色，流程必须都能跑")
runnable = REG.runnable_roles()
check("runnable_roles 非空", bool(runnable), str(runnable))
missing = [r for r in DISPATCHABLE if r not in runnable]
check(f"DISPATCHABLE 里没有一个跑不起来（缺：{missing}）",
      not missing, str(missing))
check("planner 在能跑的清单里（现在允许作为子规划工作流被派活）",
      "planner" in runnable, str(runnable))
check("handoff/scribe 不在可派清单（它们是程序机制/历史角色，不是 agent）",
      not ({"handoff", "scribe"} & set(runnable)), str(runnable))
check("能跑的清单不超过枚举（表里写了个系统不认识的角色就是自嗨）",
      set(runnable) <= {x.value for x in AgentRole},
      str(set(runnable) - {x.value for x in AgentRole}))

# ── [2] 每个可派角色真的能实例化并拼出提示词 ────────────────
print("\n[2] 每个可派角色：实例化 + prompt_body 不抛")
task = AgentTask(goal="把三份报告整理成一份", cwd=ROOT,
                 write_set=["docs/summary.md"],
                 read_set=["docs/reports/a.md"],
                 verify_commands=["test -s docs/summary.md"])
for role in DISPATCHABLE:
    try:
        agent = REG.agent_for(role)
        body = agent.prompt_body(task)
        ok = bool(str(body).strip()) and getattr(agent, "role", "") == role
        check(f"{role}：agent_for 给出实例，prompt_body 有内容且 role 自洽",
              ok, f"实例 {type(agent).__name__}｜角色标 {getattr(agent, 'role', '')!r}")
    except NotImplementedError:
        check(f"{role}：agent_for 给出实例，prompt_body 有内容且 role 自洽",
              False, "裸 Agent 的 NotImplementedError（事故复现）")
    except Exception as exc:  # noqa: BLE001
        check(f"{role}：agent_for 给出实例，prompt_body 有内容且 role 自洽",
              False, f"{type(exc).__name__}: {exc}")

# ── [3] 未知角色：在映射点就抛，且带上角色名与清单 ─────────
print("\n[3] 未知角色在 agent_for 就抛，不再回落成裸 Agent")
try:
    REG.agent_for("ghost")
    check("未知角色抛 UnknownRole", False, "没抛——还在静默回落")
except REG.UnknownRole as exc:
    msg = str(exc)
    check("未知角色抛 UnknownRole，消息里同时有角色名和能派清单",
          "ghost" in msg and "planner" in msg, msg[:160])
except Exception as exc:  # noqa: BLE001
    check("未知角色抛 UnknownRole，消息里同时有角色名和能派清单",
          False, f"抛的是 {type(exc).__name__}: {exc}")

# ── [4] 规划闸读得到 v3 的字段（v2 用 role，v3 用 agent）────
print("\n[4] check_plan / ensure_verify 都认 `agent` 这个键")
check("role_of 优先读 agent，其次 role",
      PC.role_of({"agent": "explorer"}) == "explorer"
      and PC.role_of({"role": "executor"}) == "executor"
      and PC.role_of({}) == "executor", "")

ghost_task = {"id": "p1", "part": "一块", "agent": "not-a-role",
              "goal": "g", "write_set": ["a.py"],
              "verify_commands": ["pytest -q tests/test_a.py"]}
bad = PC.check_plan([ghost_task], require_part=True, frozen=[],
                    runnable=runnable)
check("计划里出现枚举外的角色 → 被拦（修 `agent` 键之前这条从不触发）",
      "p1" in bad and any("未知角色" in x for x in bad["p1"]), str(bad))

half_baked = dict(ghost_task, agent="scribe")
bad2 = PC.check_plan([half_baked], require_part=True, frozen=[],
                     runnable=("executor",))
check("角色在枚举里但流程跑不起来 → 被拦，并说清能派谁",
      "p1" in bad2 and any("跑不起来" in x for x in bad2["p1"]), str(bad2))
ok_role = dict(ghost_task, agent="planner")
bad3 = PC.check_plan([ok_role], require_part=True, frozen=[],
                     runnable=runnable)
check("对照：planner 在可派清单里时放行（不是把所有非 executor 一禁了之）",
      not bad3, str(bad3))
bad4 = PC.check_plan([half_baked], require_part=True, frozen=[])
check("不传 runnable 时仍然不拦（所以调用方必须传——见 test_frozen_gate 的扫描）",
      not bad4, str(bad4))

# ── [5] 报告型角色的验证兜底也要读得到 `agent` ─────────────
print("\n[5] explorer/scribe 的验证兜底给的是内容检查，不是 test -s")
for role in ("explorer", "scribe"):
    cmds = PC.ensure_verify({"agent": role, "write_set": ["docs/r.md"],
                             "verify_commands": ["echo ok"]})
    joined = " && ".join(cmds)
    check(f"{role}：恒真命令被换成「非空 + 有标题」",
          any("grep" in c for c in cmds) and "echo ok" not in cmds, joined[:120])
code = PC.ensure_verify({"agent": "executor", "write_set": ["a.py"],
                         "verify_commands": ["echo ok"]})
check("对照：executor 按产物类型做语法检查（不误塞标题检查）",
      "py_compile" in code[0] and "grep" not in code[0], str(code))

# ── [6] 漏网时失败点带着角色名，而不是空消息异常 ───────────
print("\n[6] 真的派下去时：BLOCKED + 角色名，不留 running 的尸体")
if not sys.platform.startswith("linux"):
    print("  - 跳过：这一段要 import flow.workstream（模块级 fcntl），"
          "真判定在设备上跑；[1]–[5] 是纯逻辑，本地已经跑过了。")
    if _bad:
        print("失败项：" + "、".join(_bad))
        sys.exit(1)
    print(f"通过 {_ok} / 失败 0（[1]–[5]）；[6] 未跑")
    sys.exit(0)
from pathlib import Path  # noqa: E402

from agent_stack.flow import workstream as WSR  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

tmp = tempfile.mkdtemp()
st = TopicStore(os.path.join(tmp, "life"))
st.create("roletest", "整理报告", tag_for("human"))
ws_ghost = Workstream(id="p9", part="一块", agent="ghost", goal="g",
                      write_set=["x.md"], verify_commands=["test -s x.md"])
st.save_workstreams("roletest", [ws_ghost])

# worktree 这一段与"派错角色"无关，但它排在 agent_for 之前：不桩掉它，
# 这个测试测的就是 git 而不是角色映射。桩到"能走到 agent_for"为止。
wt = Path(tmp) / "wt"
wt.mkdir(parents=True, exist_ok=True)
_real_git, _real_wt = WSR.WS.ensure_git, WSR.WS.make_worktree
WSR.WS.ensure_git = lambda *a, **k: None
WSR.WS.make_worktree = lambda *a, **k: wt
try:
    res = WSR.run(topic="roletest", ws=ws_ghost, store=st,
                  ws_root=Path(tmp) / "ws", log=lambda m: None)
finally:
    WSR.WS.ensure_git, WSR.WS.make_worktree = _real_git, _real_wt
check("未知角色 → BLOCKED（不是崩，也不是伪装成上游不可用）",
      res.state == WorkstreamState.BLOCKED.value, f"{res.state}｜{(res.note or '')[:120]}")
check("失败原因里写着角色名和能派清单",
      "ghost" in (res.note or "") and "planner" in (res.note or ""),
      (res.note or "")[:160])
stored = [w for w in st.load_workstreams("roletest") if w.id == "p9"]
check("账本里的这条工作流也停在 blocked（不能只在内存里认输）",
      bool(stored) and stored[0].state == WorkstreamState.BLOCKED.value,
      stored[0].state if stored else "没有这条工作流")
check("这不是 infra：没跑成的账要留给上游故障，派错人是计划缺陷",
      res.infra is False, str(res.infra))

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
