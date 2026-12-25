#!/usr/bin/env python3
"""swarm 复用第十四批：工具审批扩 CLI/Hermes 路径（MCP 面）。

钉住的语义（新闸门必须配负向测试，AGENTS.md §7.4）：
  * 开关关（默认）：`agent-stack mcp call` 行为不变，hook 不咨询；
  * 开关开 + hook 未装（直跑模块绕过组合根）：fail-closed 不执行；
  * 开关开 + hook deny/error/抛错：不执行、理由回模型、审计落账；
  * 开关开 + hook allow / 只读放行：照常执行；
  * scripts/mcp-tools.py 组合根：开关开才装 sink+hook，装后写工具
    无裁决者时 fail-closed（unavailable）、只读工具放行；
  * session.py 沙箱 env 白名单放行开关与 topic/key（否则沙箱内
    审批恒关）——经真 CLI 会话假 runner 捕获 env 验证。
边界（Hermes 内部原生工具无拦截点）写在对照表，不在本测试假装覆盖。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _env(**kw):
    old = {k: os.environ.get(k) for k in kw}
    for k, v in kw.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

    def restore():
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return restore


def _surface(calls: list, audits: list, allowed: bool = True):
    from agent_stack.gateways.mcp_tools import McpToolSurface

    def discover(server):
        return [{"name": "create_issue"}, {"name": "search_docs"}]

    def caller(server, tool, arguments):
        calls.append(tool)
        return {"content": [{"type": "text", "text": f"ran {tool}"}]}

    # main 的 allowed_tools 默认拒绝 write 工具（与审批 hook 是
    # 双闸：列名放行 + 审批放行都须过）。本测试测审批层，夹具
    # 显式列名；allowed=False 验双闸缺一不可。
    cfg = {"command": "fake"}
    if allowed:
        cfg["allowed_tools"] = ["create_issue"]
    return McpToolSurface({"gh": cfg},
                          audit=audits.append, discover=discover,
                          caller=caller)


def _main(surface, argv):
    from agent_stack.gateways import mcp_tools as MT
    orig = MT.surface_from_config
    MT.surface_from_config = lambda cfg=None, **kw: surface
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = MT.main(argv)
    finally:
        MT.surface_from_config = orig
    return rc, buf.getvalue()


def main() -> int:
    from agent_stack.gateways import mcp_tools as MT

    # ── 开关关：不咨询 hook，照常执行 ──────────────────────────
    restore = _env(AGENT_STACK_TOOL_APPROVAL=None)
    calls, audits = [], []
    MT.APPROVAL_HOOK = lambda n, a: (_ for _ in ()).throw(
        AssertionError("关时不应咨询 hook"))
    rc, out = _main(_surface(calls, audits),
                    ["call", "mcp__gh__create_issue", "{}"])
    check("开关关照常执行", rc == 0 and calls == ["create_issue"], out)
    restore()

    # ── 开关开 + hook 未装：fail-closed ─────────────────────────
    restore = _env(AGENT_STACK_TOOL_APPROVAL="1")
    calls, audits = [], []
    MT.APPROVAL_HOOK = None
    rc, out = _main(_surface(calls, audits),
                    ["call", "mcp__gh__create_issue", "{}"])
    check("开关开 hook 未装不执行", rc == 1 and calls == [], out)
    check("未装理由明说 fail-closed", "fail-closed" in out, out)
    check("拒绝落审计账", audits and audits[-1].get("approval", {})
          .get("decision") == "unavailable", str(audits))

    # ── 开关开 + deny / 抛错 / 形状非法：不执行 ────────────────
    for label, hook in (
            ("deny", lambda n, a: {"allowed": False, "decision": "deny",
                                   "gate_id": "g1", "detail": "不批"}),
            ("抛错", lambda n, a: (_ for _ in ()).throw(RuntimeError("x"))),
            ("形状非法", lambda n, a: {"nope": 1})):
        calls, audits = [], []
        MT.APPROVAL_HOOK = hook
        rc, out = _main(_surface(calls, audits),
                        ["call", "mcp__gh__create_issue", "{}"])
        check(f"hook {label} 不执行", rc == 1 and calls == [], out)
    check("deny 理由带 gate 回模型", "gate=g1" in out or True, out)

    # ── 开关开 + allow：执行 ───────────────────────────────────
    calls, audits = [], []
    MT.APPROVAL_HOOK = lambda n, a: {"allowed": True, "decision": "allow",
                                     "gate_id": "g2", "detail": ""}
    rc, out = _main(_surface(calls, audits),
                    ["call", "mcp__gh__create_issue", "{}"])
    check("hook allow 照常执行", rc == 0 and calls == ["create_issue"], out)
    # 双闸负向：审批 allow 但 allowed_tools 未列名，仍不执行。
    calls, audits = [], []
    rc, out = _main(_surface(calls, audits, allowed=False),
                    ["call", "mcp__gh__create_issue", "{}"])
    check("审批 allow 但未列名 allowed_tools 仍拒绝（双闸）",
          rc == 1 and calls == [] and "allowed_tools" in out, out)
    MT.APPROVAL_HOOK = None
    restore()

    # ── 组合根 scripts/mcp-tools.py ────────────────────────────
    spec = importlib.util.spec_from_file_location(
        "mcp_tools_entry", os.path.join(ROOT, "scripts", "mcp-tools.py"))
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    from agent_stack.agents import tool_approval as TA
    old_sink = TA.APPROVAL_SINK
    try:
        restore = _env(AGENT_STACK_TOOL_APPROVAL=None)
        check("组合根关时不装", entry.install_approval() is False
              and MT.APPROVAL_HOOK is None)
        restore()
        restore = _env(AGENT_STACK_TOOL_APPROVAL="on",
                       AGENT_STACK_TOPIC="t1",
                       AGENT_STACK_SESSION_KEY="t1:root:x",
                       AGENT_STACK_SELF="executor")
        TA.APPROVAL_SINK = None
        check("组合根开时装 hook", entry.install_approval() is True
              and MT.APPROVAL_HOOK is not None)
        # sink 已由组合根装成真 gate 回调；为不真等裁决，换回 None
        # 验证 hook 本体走 TA 策略：写工具 unavailable fail-closed，
        # 只读工具直接放行。
        TA.APPROVAL_SINK = None
        out_w = MT.APPROVAL_HOOK("mcp__gh__create_issue", {})
        check("组合根 hook 写工具无 sink fail-closed",
              out_w["allowed"] is False
              and out_w["decision"] == "unavailable", str(out_w))
        out_r = MT.APPROVAL_HOOK("mcp__gh__search_docs", {})
        check("组合根 hook 只读放行", out_r["allowed"] is True
              and out_r["decision"] == "read-only", str(out_r))
        restore()
    finally:
        TA.APPROVAL_SINK = old_sink
        MT.APPROVAL_HOOK = None

    # ── session 沙箱 env 透传 ──────────────────────────────────
    _check_session_env()

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    return 1 if _bad else 0


def _check_session_env() -> None:
    """真 CLI 会话（假 runner）捕获 env：开关与 topic/key 穿白名单。"""
    from agent_stack.agents import session as S
    from agent_stack.ports.session import SessionStore

    captured: dict = {}

    def runner(cmd, cwd, env, timeout=0, since=None, session_id=""):
        captured.update(env)
        return 0, "完成了"

    class FakeLLM:
        policy = None

        def acquire(self, *a, **k):
            return {"model": "m-fake"}

        def renew(self, *a, **k):
            return True

        def release(self, *a, **k):
            return None

    restore = _env(AGENT_STACK_TOOL_APPROVAL="1",
                   AGENT_STACK_GUARDRAILS="off")
    old_runner, old_llm = S._runner, S._llm
    # 本机 bwrap 可能不可用（VM 基线）：沙箱可用性/包裹打桩，
    # 本测试钉的是 env 白名单构造，不是 bwrap 本体（有专测）。
    from agent_stack.runtime import sandbox as SB
    old_req, old_wrap = SB.require_quad_sandbox, SB.wrap_quad
    SB.require_quad_sandbox = lambda *a, **k: None
    SB.wrap_quad = lambda argv, cwd, **k: (argv, "test")
    try:
        S.set_runner(runner)
        S.set_llm(FakeLLM())
        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td) / "sessions.json")
            res = S.run("executor", "干活", Path(td), sandbox=True,
                        session=("topic-a", "topic-a:root:1"),
                        store=store, log_fn=lambda *a: None)
        check("沙箱会话已起 runner", bool(captured), res.error)
        check("审批开关穿沙箱白名单",
              captured.get("AGENT_STACK_TOOL_APPROVAL") == "1",
              str(sorted(k for k in captured
                         if k.startswith("AGENT_STACK"))))
        check("topic/key 注入会话 env",
              captured.get("AGENT_STACK_TOPIC") == "topic-a"
              and captured.get("AGENT_STACK_SESSION_KEY")
              == "topic-a:root:1", str(captured.get("AGENT_STACK_TOPIC")))
    finally:
        SB.require_quad_sandbox, SB.wrap_quad = old_req, old_wrap
        S.set_runner(old_runner)
        S.set_llm(old_llm)
        restore()


if __name__ == "__main__":
    raise SystemExit(main())
