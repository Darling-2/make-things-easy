#!/usr/bin/env python3
"""SDK session 与 session_history 双开程序拦截测试（第二十四批）。

此前只有文档提醒"不要两边同时开"：opts.session（SDK Session
协议，Runner 自己读/追加历史）与 session_history 包装层
（opts.session_items/session_replay，包装层读/追加历史）双开会
重复入账/回放两遍。本批程序拦截：包装层给内层驱动打
SESSION_HISTORY_MARKER 标记，openai_agents driver 在 run 入口
检测到标记 + opts.session 双开明确失败并说明二选一，不执行
本轮、不写任何一边历史；单开任一边行为不变。

假 SDK 模块钉形状（真 SDK 未联调，与 test_swarm_agents_sdk2
同口径）；Runner 记录调用与 session 历史，证明双开时根本没跑。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}".strip())
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def make_fake_sdk():
    """最小假 SDK：Agent + Runner（真走 session 四方法存取）。"""
    sdk = types.ModuleType("agents")
    seen: dict = {"runs": 0, "prompts": [], "session_items": None}

    class Agent:
        def __init__(self, name, instructions="", model=None,
                     handoffs=None, tools=None, input_guardrails=None,
                     output_guardrails=None):
            self.name = name

    class Runner:
        @staticmethod
        def run_sync(agent, prompt, max_turns=10, session=None):
            seen["runs"] += 1
            seen["prompts"].append(prompt)
            if session is not None:
                seen["session_items"] = asyncio.run(session.get_items())
                asyncio.run(session.add_items([
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "完成"},
                ]))
            return types.SimpleNamespace(
                final_output="完成",
                last_agent=types.SimpleNamespace(name=agent.name),
                context_wrapper=types.SimpleNamespace(
                    usage=types.SimpleNamespace(
                        input_tokens=3, output_tokens=2)),
                input_guardrail_results=[],
                output_guardrail_results=[])

    sdk.Agent = Agent
    sdk.Runner = Runner
    return sdk, seen


def req(prompt="做甲"):
    from agent_stack.agents.drivers.base import RunRequest
    return RunRequest(role="executor", prompt=prompt, cwd=ROOT,
                      topic="t1", key="k1")


def build(opts):
    from agent_stack.agents.drivers import build_named
    return build_named("sdk1", {"type": "openai_agents", **opts})


def main() -> int:
    from agent_stack.agents.drivers.base import SESSION_HISTORY_MARKER
    from agent_stack.agents.drivers.openai_agents import OpenAIAgentsDriver
    from agent_stack.agents.drivers.session_history import (
        SessionHistoryDriver, maybe_wrap)
    from agent_stack.store.session_items import SessionItems

    def _items_count(db, sid: str) -> int:
        # Windows 上未关闭的 sqlite 连接会让 TemporaryDirectory 清理 WinError 32。
        with SessionItems(sid, Path(db)) as _s:
            return _s.count()

    # ── 标记面 ────────────────────────────────────────────────
    bare = OpenAIAgentsDriver("sdk1", {})
    check("未包装驱动标记为 False",
          getattr(bare, SESSION_HISTORY_MARKER) is False)
    same = maybe_wrap(bare, {})
    check("双关 maybe_wrap 原样返回且不打标记",
          same is bare
          and getattr(bare, SESSION_HISTORY_MARKER) is False)
    with tempfile.TemporaryDirectory() as tmp:
        wrapped = maybe_wrap(
            OpenAIAgentsDriver("sdk1", {}),
            {"session_items": str(Path(tmp) / "wrap.db")})
        check("maybe_wrap 包装后内层驱动带标记",
              isinstance(wrapped, SessionHistoryDriver)
              and getattr(wrapped.inner, SESSION_HISTORY_MARKER) is True)

    with tempfile.TemporaryDirectory() as tmp:
        wrap_db = str(Path(tmp) / "wrap.db")
        sdk_db = str(Path(tmp) / "sdk.db")
        sdk, seen = make_fake_sdk()
        sys.modules["agents"] = sdk
        try:
            # ── 双开：session + session_items ─────────────────
            drv = build({"session": {"id": "slot-1", "path": sdk_db},
                         "session_items": wrap_db})
            r = drv.run(req())
            check("双开明确失败", r.rc == 1, r.error)
            check("双开 meta 留痕",
                  r.meta.get("session_double_open") is True, str(r.meta))
            check("双开错误说明二选一",
                  "二选一" in r.error and "opts.session" in r.error
                  and "session_items" in r.error, r.error)
            check("双开未调用 Runner", seen["runs"] == 0, str(seen))
            check("双开未往 SDK session 写历史",
                  _items_count(sdk_db, "slot-1") == 0)
            check("双开未往包装层写历史",
                  _items_count(wrap_db, "slot:t1:k1:executor") == 0)

            # ── 双开：session + 仅 session_replay（也会包装）──
            drv = build({"session": {"id": "slot-2", "path": sdk_db},
                         "session_replay": True,
                         "session_items": wrap_db})
            r = drv.run(req())
            check("session+session_replay 双开同样拦截",
                  r.rc == 1
                  and r.meta.get("session_double_open") is True
                  and seen["runs"] == 0, r.error)

            # ── 双开拦截先于密钥检查（配置错误先报）──────────
            drv = build({"session": True, "session_items": wrap_db,
                         "api_key_env": "SWARM_GUARD_MISSING_KEY_XYZ"})
            r = drv.run(req())
            check("双开先于 api_key 缺失报错",
                  r.rc == 1
                  and r.meta.get("session_double_open") is True
                  and not r.meta.get("api_key_missing"), r.error)

            # ── 手工包装（不经 maybe_wrap）同样拦截 ───────────
            inner = OpenAIAgentsDriver(
                "sdk1", {"session": {"id": "slot-3", "path": sdk_db}})
            r = SessionHistoryDriver(inner, wrap_db).run(req())
            check("手工 SessionHistoryDriver 包装同样拦截",
                  r.rc == 1
                  and r.meta.get("session_double_open") is True
                  and seen["runs"] == 0, r.error)

            # ── 单开 SDK session：行为不变 ────────────────────
            drv = build({"session": {"id": "slot-1", "path": sdk_db}})
            r = drv.run(req())
            check("单开 SDK session 跑通",
                  r.rc == 0 and r.session_id == "slot-1"
                  and seen["runs"] == 1, r.error)
            check("单开 SDK session 历史真入账",
                  _items_count(sdk_db, "slot-1") == 2)

            # ── 单开包装层：行为不变 ──────────────────────────
            drv = build({"session_items": wrap_db})
            r = drv.run(req())
            check("单开包装层跑通",
                  r.rc == 0 and seen["runs"] == 2
                  and r.meta.get("session_items_total") == 2, r.error)
            r = drv.run(req("做乙"))
            check("单开包装层次轮回放历史",
                  r.rc == 0
                  and r.meta.get("session_items_replayed") == 2
                  and "做甲" in seen["prompts"][-1], str(r.meta))

            # ── 都不开：行为不变 ──────────────────────────────
            r = build({}).run(req())
            check("都不开跑通且无 session meta",
                  r.rc == 0 and "session_id" not in r.meta, r.error)

            # ── session 为假值 + 包装层：不算双开 ─────────────
            for falsy in (False, None, {}, ""):
                r = build({"session": falsy,
                           "session_items": wrap_db}).run(req())
                check(f"session={falsy!r} 不算双开", r.rc == 0, r.error)
        finally:
            sys.modules.pop("agents", None)

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
