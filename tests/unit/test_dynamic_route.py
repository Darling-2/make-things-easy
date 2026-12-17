#!/usr/bin/env python3
"""动态路由（检查者 route_to 指派下一棒）的账本留痕与补丁面。

2026-11-12 深检发现的两处接缝问题：
  ① revise() 里函数级重复 `from roles import agent_for`，把模块级名字遮成
     局部变量——测试补丁（monkeypatch 模块属性）拦不住路由路径，路由调用
     与 338 行的派发路径各走各的；
  ② 路由只写 log 行，events.jsonl 里零痕迹——事后翻账本（autopsy/控制台/
     教训提炼）看到的"这一棒是谁跑的"永远停在原 agent，路由等于没发生。
修复后：模块级 agent_for（与派发路径同名同补丁面）+ `execute.routed` 事件。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test_dynamic_route：需要 fcntl.flock（store/topic 在模块级"
          " import 它）。真判定在设备上跑。")
    sys.exit(0)

sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import offline_model_config, tmp_home  # noqa: E402

offline_model_config()

from agent_stack import llm as _LLM  # noqa: E402,F401  （离线闸先于业务导入）
from agent_stack.agents.base import AgentResult  # noqa: E402
from agent_stack.contracts import Verdict, Workstream  # noqa: E402
from agent_stack.flow import workstream as WSR  # noqa: E402
from agent_stack.flow.roles import UnknownRole  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

PASSED = FAILED = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name}  {detail}")


def _evts(st: TopicStore, topic: str) -> list[dict]:
    p = st.dir(topic) / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in
            p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _mk(tmp: Path, name: str,
        agent: str = "executor") -> tuple[TopicStore, Workstream]:
    st = TopicStore(tmp / "topics")
    st.create(name, "产出 r.md", tag_for("human"))
    ws = Workstream(id="p1", part="第一块", agent=agent, goal="写 r.md",
                    write_set=["r.md"], verify_commands=["test -s r.md"])
    st.save_workstreams(name, [ws])
    return st, ws


class _OrigAgent:
    """原生产者桩（路由失败/不路由时 revise 回落到它）。"""

    role = "executor"

    def __init__(self):
        self.calls: list[str] = []

    def act(self, task, *, store=None, log=None, **kw):
        self.calls.append(getattr(task, "task_id", "?"))
        return AgentResult(rc=0, out="按意见改好了", done=True, model="m-0")


class _RoutedAgent:
    """接棒的角色实例桩：只回答"我跑成了"。"""

    role = "explorer"

    def __init__(self):
        self.calls: list[str] = []

    def act(self, task, *, store=None, log=None, **kw):
        self.calls.append(getattr(task, "task_id", "?"))
        return AgentResult(rc=0, out="按调研意见改好了", done=True, model="m-x")


def main() -> int:
    print("\n[1] 检查者指派合法角色：换人 + execute.routed 进账本")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        with tmp_home():
            st, ws = _mk(tmp, "rt1")
            orig = _OrigAgent()
            stub = _RoutedAgent()
            _real_af = WSR.agent_for
            _real_verify = WSR.WS.verify
            WSR.agent_for = lambda role: stub
            WSR.WS.verify = lambda *a, **k: (True, "ok")
            try:
                unit = WSR.WorkUnit(ws=ws, agent=orig, store=st,
                                    worktree=tmp / "wt", topic="rt1")
                v = Verdict(verdict="revise", route_to="explorer")
                can = unit.revise(v)
            finally:
                WSR.agent_for = _real_af
                WSR.WS.verify = _real_verify
            check("路由路径用的是可补丁的模块级 agent_for（补丁真拦到了）",
                  len(stub.calls) == 1, str(stub.calls))
            check("原生产者这一轮没被调用（真的换人了）",
                  not orig.calls, str(orig.calls))
            check("返工返回 True（还能改）", can is True, str(can))
            ev = [e for e in _evts(st, "rt1") if e.get("event") == "execute.routed"]
            check("账本有 execute.routed 事件", len(ev) == 1,
                  json.dumps(_evts(st, "rt1"), ensure_ascii=False)[:200])
            if ev:
                check("事件记录 from/to/round 三件事",
                      ev[0].get("from") == "executor"
                      and ev[0].get("to") == "explorer"
                      and ev[0].get("round") == 1,
                      json.dumps(ev[0], ensure_ascii=False)[:200])
                check("事件带工作流 id（一个 topic 多个部分时分得清谁被换人）",
                      ev[0].get("id") == "p1", str(ev[0].get("id")))

    print("\n[2] route_to 指向自己（executor→executor）：不换人、不留痕")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        with tmp_home():
            st, ws = _mk(tmp, "rt2")
            orig = _OrigAgent()
            stub = _RoutedAgent()
            _real_af = WSR.agent_for
            _real_verify = WSR.WS.verify
            WSR.agent_for = lambda role: stub
            WSR.WS.verify = lambda *a, **k: (True, "ok")
            try:
                unit = WSR.WorkUnit(ws=ws, agent=orig, store=st,
                                    worktree=tmp / "wt", topic="rt2")
                unit.revise(Verdict(verdict="revise", route_to="executor"))
            finally:
                WSR.agent_for = _real_af
                WSR.WS.verify = _real_verify
            routed = [e for e in _evts(st, "rt2")
                      if e.get("event") == "execute.routed"]
            check("同角色不算路由（无事件）", not routed, str(routed))
            check("同角色走原生产者", len(orig.calls) == 1, str(orig.calls))

    print("\n[3] route_to 非法角色：按原生产者返工、不留痕")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        with tmp_home():
            st, ws = _mk(tmp, "rt3")
            orig = _OrigAgent()

            def _boom(role):
                raise UnknownRole(f"角色 {role!r} 没有可执行实现")

            _real_af = WSR.agent_for
            _real_verify = WSR.WS.verify
            WSR.agent_for = _boom
            WSR.WS.verify = lambda *a, **k: (True, "ok")
            try:
                unit = WSR.WorkUnit(ws=ws, agent=orig, store=st,
                                    worktree=tmp / "wt", topic="rt3")
                can = unit.revise(Verdict(verdict="revise", route_to="checker"))
            finally:
                WSR.agent_for = _real_af
                WSR.WS.verify = _real_verify
            check("非法指派不炸（UnknownRole 被接住）", can is True, str(can))
            routed = [e for e in _evts(st, "rt3")
                      if e.get("event") == "execute.routed"]
            check("没换成就不留痕", not routed, str(routed))
            check("非法指派回落原生产者", len(orig.calls) == 1, str(orig.calls))

    print(f"\n动态路由：{PASSED} 通过 / {FAILED} 失败")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
