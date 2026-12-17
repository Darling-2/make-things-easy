#!/usr/bin/env python3
"""时间预算必须写进提示词 —— 模型不知道截止时间，就会一直查到被杀。

为什么单独钉
------------
2026-11-04 17:30 的一次真实探索：会话有 420 秒硬超时，模型不知道，
一直查网页/仓库，到点被 SIGTERM，输出只有 19 个字——连"我查到了什么"
都没留下。系统花了 7 分钟买到一张白纸。

这个文件钉三件事：
  [A] `AgentTask.time_budget` 非零时，提示词里有明确的秒数
  [B] 为零时不出现这段（不要给模型一个"0 秒"的假截止）
  [C] 探索者（不走 Agent.act 的那条路）同样带预算
全程注入假 session.run，不启动 hermes、不连网关。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import explorer as EX
from agent_stack.agents import session as S
from agent_stack.agents.base import Agent, AgentTask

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


class A(Agent):
    role = "executor"

    def prompt_body(self, task: AgentTask) -> str:
        return "BODY"


seen: dict = {}
real_run = S.run


def fake_run(role, prompt, cwd, **kw):
    seen["prompt"] = prompt
    seen["timeout"] = kw.get("timeout")
    return S.SessionResult(rc=0, out="DONE", model="m", session_id="s")


S.run = fake_run
try:
    print("\n[A] 有预算时写进提示词")
    r = A().act(AgentTask(goal="做", cwd=ROOT, timeout=120, time_budget=90))
    check("会话跑成了", r.rc == 0, str(r.rc))
    check("提示词里有 90 秒", "90 秒" in seen["prompt"], seen["prompt"][-300:])
    check("提示词要求先交部分结果",
          "部分结果" in seen["prompt"], seen["prompt"][-300:])

    print("\n[B] 没预算时不编一个 0 秒")
    A().act(AgentTask(goal="做", cwd=ROOT))
    check("没有时间预算段", "时间预算" not in seen["prompt"], seen["prompt"][-200:])

    print("\n[C] 探索者那条路也带预算")
    payload = json.dumps({
        "source": "repo", "problem": "p", "evidence": ["a:1", "b:2"],
        "proposal": "x", "expected_benefit": "y", "risks": [],
        "alternatives": [], "effort": "small", "touched_paths": []},
        ensure_ascii=False)
    S.run = lambda role, prompt, cwd, **kw: (
        seen.update(prompt=prompt, timeout=kw.get("timeout"))
        or S.SessionResult(rc=0, out=payload, model="m", session_id="s"))
    f = EX.Explorer().discover(seed="看一件事", cwd=ROOT, timeout=240)
    check("探索产出了发现", f is not None, "None")
    check("探索提示词里有 240 秒", "240 秒" in seen["prompt"],
          seen["prompt"][:300])
    check("超时也真的传给了会话", seen["timeout"] == 240, str(seen["timeout"]))
finally:
    S.run = real_run


print("\n[D] 写了预算就必须同时有硬超时（否则预算只是句话）")
# `time_budget` 是**印在提示词里的一句话**；真正会让进程停下来的是
# `AgentTask.timeout`（`session.run` 的 deadline，0 = 不设限）。只给前者
# = 告诉模型"你还有 900 秒"，而卡住的上游可以占着推进器跑到天荒地老。
# 2026-11-06 实测：最近 24h 有 12 条 rc=2 的会话白烧 234 分钟墙钟，
# 其中救援阶梯里那条研究会话单条 1762 秒——它就是只写了预算没写超时的。
import ast  # noqa: E402

_budget_only: list[str] = []
for _p in sorted((ROOT / "src").rglob("*.py")) + sorted(
        (ROOT / "scripts").glob("*.py")):
    if any(x in str(_p) for x in ("src_tmp", ".localtest", "__pycache__")):
        continue
    try:
        _tree = ast.parse(_p.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, UnicodeDecodeError):
        continue
    for _n in ast.walk(_tree):
        if not isinstance(_n, ast.Call):
            continue
        if (_n.func.id if isinstance(_n.func, ast.Name) else
                getattr(_n.func, "attr", "")) != "AgentTask":
            continue
        kw = {k.arg: k.value for k in _n.keywords if k.arg}
        tb = kw.get("time_budget")
        if tb is None:
            continue
        if isinstance(tb, ast.Constant) and not tb.value:
            continue          # 0 = 本来就没承诺预算
        if "timeout" not in kw:
            _budget_only.append(f"{_p.relative_to(ROOT)}:{_n.lineno}")
check("没有『只有 time_budget、没有 timeout』的构造点",
      _budget_only == [], "只承诺不执行：" + "、".join(_budget_only[:6]))


print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
