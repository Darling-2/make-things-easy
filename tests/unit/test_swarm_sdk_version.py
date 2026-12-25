#!/usr/bin/env python3
"""Agents SDK 版本探测与形状兼容矩阵测试（第四十七批）。

假 SDK 钉形状（真 SDK 未联调）：
  · sdk_version：__version__ 优先、假模块不查发行元数据、
    读不到写未知不编造；
  · sdk_compatibility 五面矩阵（core/handoff/as_tool/
    guardrails/session）与缺面清单；
  · core 缺面 run 前明确失败带版本；可选面缺失错误带版本；
    成功/失败 meta 带 sdk_version/sdk_surfaces；
  · doctor 依赖面报版本（发行元数据，只读不 import）、
    形状面写 None 明说未探测。
"""
from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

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


def make_sdk(*, version="0.28.0", core=True, handoff_fn=True,
             as_tool=True, guardrails=True, session=True):
    sdk = types.ModuleType("agents")
    if version is not None:
        sdk.__version__ = version

    class Agent:
        def __init__(self, name, instructions="", model=None,
                     handoffs=None, tools=None, input_guardrails=None,
                     output_guardrails=None):
            self.name = name
            self.handoffs = handoffs or []

        def as_tool(self, tool_name, tool_description):
            return types.SimpleNamespace(name=tool_name)

    if not as_tool:
        del Agent.as_tool

    class _Guardrail:
        def __init__(self, guardrail_function, name=None):
            self.guardrail_function = guardrail_function
            self.name = name

    class _Output:
        def __init__(self, output_info=None, tripwire_triggered=False):
            self.output_info = output_info
            self.tripwire_triggered = tripwire_triggered

    def _result(agent):
        return types.SimpleNamespace(
            final_output="完成",
            last_agent=types.SimpleNamespace(name=agent.name),
            context_wrapper=types.SimpleNamespace(usage=None),
            input_guardrail_results=[], output_guardrail_results=[])

    class Runner:
        pass

    if session:
        def run_sync(agent, prompt, max_turns=10, session=None):
            return _result(agent)
    else:
        def run_sync(agent, prompt, max_turns=10):
            return _result(agent)
    Runner.run_sync = staticmethod(run_sync)

    if core:
        sdk.Agent, sdk.Runner = Agent, Runner
    if handoff_fn:
        sdk.handoff = lambda agent, **kw: types.SimpleNamespace(
            agent=agent, **kw)
    if guardrails:
        sdk.InputGuardrail = _Guardrail
        sdk.OutputGuardrail = _Guardrail
        sdk.GuardrailFunctionOutput = _Output
    return sdk


def main() -> int:
    from agent_stack.agents.drivers.base import RunRequest
    from agent_stack.agents.drivers.openai_agents import (
        SDK_COMPATIBILITY, OpenAIAgentsDriver, sdk_compatibility,
        sdk_version)
    from agent_stack.apps import swarm_doctor as SD

    req = RunRequest(role="executor", prompt="做甲", cwd=ROOT)
    saved = sys.modules.get("agents", "ABSENT")

    def run_with(sdk, opts):
        sys.modules["agents"] = sdk
        try:
            return OpenAIAgentsDriver("oa", opts).run(req)
        finally:
            if saved == "ABSENT":
                sys.modules.pop("agents", None)
            else:
                sys.modules["agents"] = saved

    # ── 版本探测 ─────────────────────────────────────────────
    check("__version__ 优先", sdk_version(make_sdk()) ==
          ("0.28.0", "__version__"))
    check("无 __version__ 假模块不查发行元数据",
          sdk_version(make_sdk(version=None)) == (None, "unknown"))
    check("非字符串 __version__ 写未知",
          sdk_version(make_sdk(version=123)) == (None, "unknown"))
    long_sdk = make_sdk(version="9" * 200)
    check("版本截断防刷爆", len(sdk_version(long_sdk)[0]) == 64)

    # ── 兼容矩阵 ─────────────────────────────────────────────
    compat = sdk_compatibility(make_sdk())
    check("全表面矩阵", compat["version"] == "0.28.0"
          and all(compat["surfaces"].values())
          and compat["missing"] == [], str(compat))
    compat = sdk_compatibility(make_sdk(
        handoff_fn=False, as_tool=False, guardrails=False,
        session=False))
    check("缺面清单四面", compat["missing"] ==
          ["handoff", "as_tool", "guardrails", "session"]
          and compat["surfaces"]["core"] is True, str(compat))
    check("矩阵表五面齐", [row[0] for row in SDK_COMPATIBILITY] ==
          ["core", "handoff", "as_tool", "guardrails", "session"])

    # ── 成功 meta 带版本/表面 ────────────────────────────────
    r = run_with(make_sdk(), {})
    check("成功 meta 带版本与表面", r.rc == 0
          and r.meta.get("sdk_version") == "0.28.0"
          and r.meta.get("sdk_version_source") == "__version__"
          and r.meta.get("sdk_surfaces", {}).get("core") is True,
          str(r.meta))
    r = run_with(make_sdk(version=None), {})
    check("版本未知 meta 写 None 不编造", r.rc == 0
          and r.meta.get("sdk_version") is None
          and r.meta.get("sdk_version_source") == "unknown")

    # ── core 缺面明确失败带版本 ──────────────────────────────
    r = run_with(make_sdk(core=False), {})
    check("core 缺面 run 前失败带版本", r.rc == 1 and r.out == ""
          and r.meta.get("sdk_incompatible") is True
          and r.meta.get("sdk_version") == "0.28.0"
          and "0.28.0" in r.error and "core" in r.error, r.error)

    # ── 可选面缺失错误带版本 ─────────────────────────────────
    r = run_with(make_sdk(handoff_fn=False, version="0.9.1"),
                 {"handoffs": [{"name": "a", "tool_name": "t_a"}]})
    check("handoff 缺面错误带版本", r.rc == 1
          and r.meta.get("config_error") is True
          and "0.9.1" in r.error
          and r.meta.get("sdk_surfaces", {}).get("handoff") is False,
          r.error)
    r = run_with(make_sdk(as_tool=False), {"tools": [{"name": "a"}]})
    check("as_tool 缺面错误带版本", r.rc == 1
          and "0.28.0" in r.error, r.error)
    r = run_with(make_sdk(guardrails=False), {"guardrails": "both"})
    check("guardrails 缺面错误带版本", r.rc == 1
          and "0.28.0" in r.error, r.error)
    with tempfile.TemporaryDirectory() as tmp:
        r = run_with(make_sdk(session=False),
                     {"session": {"id": "s1",
                                  "path": str(Path(tmp) / "db")}})
    check("session 缺面明确失败带版本不丢历史", r.rc == 1
          and r.meta.get("config_error") is True
          and "0.28.0" in r.error
          and r.meta.get("sdk_surfaces", {}).get("session") is False,
          r.error)
    # 未用到可选面时旧 SDK 裸跑不挡
    r = run_with(make_sdk(handoff_fn=False, as_tool=False,
                          guardrails=False, session=False), {})
    check("可选面全缺裸跑不挡（guardrails 未显式跳过明说）",
          r.rc == 0 and r.meta.get("guardrails") == "unavailable",
          r.error)

    # ── 无 SDK meta 版本未知 ─────────────────────────────────
    sys.modules["agents"] = None
    try:
        r = OpenAIAgentsDriver("oa", {}).run(req)
    finally:
        if saved == "ABSENT":
            sys.modules.pop("agents", None)
        else:
            sys.modules["agents"] = saved
    check("无 SDK meta 版本 None", r.rc == 1
          and r.meta.get("sdk_missing") is True
          and r.meta.get("sdk_version") is None)

    # ── doctor 面 ────────────────────────────────────────────
    deps = {d["name"]: d for d in SD.dependency_states({})}
    row = deps["agents_sdk"]
    check("doctor 行带版本字段形状面 None",
          "version" in row and row["surfaces"] is None
          and row["version_source"] in
          ("distribution", "unknown", "not_installed"), str(row))
    if not row["available"]:
        check("未装版本 None 来源 not_installed",
              row["version"] is None
              and row["version_source"] == "not_installed")
    # 假 spec + 假发行元数据：版本真读、形状不探测
    fake_spec = types.SimpleNamespace(origin="/fake/agents/__init__.py")
    with mock.patch.object(SD, "find_spec",
                           side_effect=lambda m: fake_spec
                           if m == "agents" else None), \
            mock.patch("importlib.metadata.version",
                       return_value="0.28.0"):
        deps = {d["name"]: d for d in SD.dependency_states({})}
    row = deps["agents_sdk"]
    check("doctor 读发行元数据版本不 import 探形状",
          row["available"] is True and row["version"] == "0.28.0"
          and row["version_source"] == "distribution"
          and row["surfaces"] is None, str(row))
    snap = {"level": "ok", "switches": [], "configs": [],
            "dependencies": [row],
            "ledger": {"corrupt_topics": 0, "corrupt_units": 0},
            "warnings": []}
    text = SD.render_text(snap)
    check("render 带版本与未探测明说",
          "agents_sdk: 可用（版本 0.28.0" in text
          and "形状面未 import 不探测" in text, text)

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
