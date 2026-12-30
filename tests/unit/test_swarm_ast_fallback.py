#!/usr/bin/env python3
"""AST 白名单降级层（runtime/ast_fallback.py + api_agent 接线）契约测试。

钉住：
  1. 默认关：双键缺任一不启用，try_run_python 返回 None（行为不变）。
  2. 只接管形状确定的 `python -c` 片段，其余命令不猜、不接管。
  3. 启用后白名单放行算术/print，拒绝 open/import os 等越界；
     note 明说非真沙箱未隔离，绝不冒充已隔离。
  4. api_agent 接线：bwrap 缺失默认 fail-closed 拒绝（AST 双键
     不单独构成裸跑授权）；运维 ALLOW_UNSANDBOXED_SHELL opt-in
     后 AST 关时裸跑原路径、AST 双键开时片段走 AST 层；
     policy required 时永不降级、明确拒绝。
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.runtime import ast_fallback as FB  # noqa: E402
from agent_stack.runtime import sandbox as SANDBOX  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name}: {detail}")
    return bool(cond)


ON = {FB.FALLBACK_ENV: "1", FB.ACK_ENV: FB.ACK_PHRASE}

# 命令字符串要过当前平台 shell：Windows cmd 不认单引号，且解释器名是 python。
_PY = "python" if os.name == "nt" else "python3"


def _pycmd(code: str) -> str:
    return f'{_PY} -c "{code}"'


def _refused(out: str) -> bool:
    """无 opt-in 的拒绝：沙箱不可用 fail-closed 或 Windows 安全策略拒绝都算。"""
    return (out.startswith("ERROR") and "42" not in out
            and ("命令未执行" in out or "安全策略拒绝" in out))

# --- 1. 双键闸 ---
check("双键齐才启用", FB.enabled(ON))
check("只有开关不启用", not FB.enabled({FB.FALLBACK_ENV: "1"}))
check("只有 ack 不启用", not FB.enabled({FB.ACK_ENV: FB.ACK_PHRASE}))
check("ack 短语错不启用",
      not FB.enabled({FB.FALLBACK_ENV: "1", FB.ACK_ENV: "yes"}))
check("开关笔误不启用",
      not FB.enabled({FB.FALLBACK_ENV: "enabled", FB.ACK_ENV: FB.ACK_PHRASE}))
check("空 env 不启用", not FB.enabled({}))

# --- 2. 片段形状 ---
check("python -c 接管", FB.extract_python_snippet("python3 -c '1+1'") == "1+1")
check("python -u -c 接管",
      FB.extract_python_snippet('python -u -c "print(1)"') == "print(1)")
check("脚本文件不接管", FB.extract_python_snippet("python3 x.py") is None)
check("-m 不接管", FB.extract_python_snippet("python3 -m pytest") is None)
check("管道不接管",
      FB.extract_python_snippet("python3 -c '1' | cat") is None)
check("额外参数不接管",
      FB.extract_python_snippet("python3 -c '1' arg") is None)
check("非 python 不接管", FB.extract_python_snippet("ls -la") is None)
check("空片段不接管", FB.extract_python_snippet("python3 -c ''") is None)

with tempfile.TemporaryDirectory() as tmp:
    # --- 3. 默认关不接管 / 启用后白名单 ---
    check("默认关返回 None",
          FB.try_run_python("python3 -c 'print(1)'", tmp, env={}) is None)
    r = FB.try_run_python("python3 -c 'print(6*7)'", tmp, env=ON)
    check("启用后算术放行", r is not None and r.rc == 0 and "42" in r.output,
          repr(r))
    check("note 明说非真沙箱未隔离",
          r is not None and "非真沙箱" in r.note and "未隔离" in r.note
          and "已隔离" not in r.note, r.note if r else "")
    r = FB.try_run_python(
        "python3 -c 'import os; print(os.getcwd())'", tmp, env=ON)
    check("未授权 import 拒绝", r is not None and r.rc == 1, repr(r))
    r = FB.try_run_python(
        "python3 -c 'print(open(\"/etc/passwd\").read())'", tmp, env=ON)
    check("open 拒绝", r is not None and r.rc == 1, repr(r))
    check("非片段命令启用也不接管",
          FB.try_run_python("ls", tmp, env=ON) is None)

    # --- 4. api_agent 接线（模拟无 bwrap）---
    from agent_stack.agents.drivers.api_agent import (
        ALLOW_UNSANDBOXED_ENV, ApiAgent)
    from agent_stack.agents.drivers.base import RunRequest
    from agent_stack.core import sandbox_policy as SPOLICY

    agent = ApiAgent("t", {"tools": "full", "endpoint": "http://x"})
    req = RunRequest(role="executor", prompt="p", cwd=tmp)
    saved_bwrap = SANDBOX.BWRAP
    saved_wrap = SANDBOX.wrap
    saved_env = {k: os.environ.get(k) for k in (
        FB.FALLBACK_ENV, FB.ACK_ENV, ALLOW_UNSANDBOXED_ENV)}
    saved_mode = SPOLICY.mode
    try:
        # 平台无关地模拟“原生沙箱后端不可用 → wrap 返回未隔离降级 note”：
        # 路由到 Linux bwrap 的无 bwrap 词表降级实现（使用当前平台 shell）。
        SANDBOX.BWRAP = None
        SANDBOX.wrap = lambda cmd, wd, **kw: SANDBOX.wrap_shell_bwrap(
            cmd, wd, writable_wd=kw.get("writable_wd", True),
            allow_network=kw.get("allow_network", False),
            env=kw.get("env"))
        for k in saved_env:
            os.environ.pop(k, None)
        out = agent._tool(req, "run_command",
                          {"command": _pycmd("print(6*7)")})
        check("无 opt-in：沙箱不可用 fail-closed 拒绝不执行（负向）",
              _refused(out), out)
        os.environ[FB.FALLBACK_ENV] = "1"
        os.environ[FB.ACK_ENV] = FB.ACK_PHRASE
        out = agent._tool(req, "run_command",
                          {"command": _pycmd("print(6*7)")})
        check("只有 AST 双键：不单独构成裸跑授权，仍拒绝（负向）",
              _refused(out), out)
        for k in (FB.FALLBACK_ENV, FB.ACK_ENV):
            os.environ.pop(k, None)
        os.environ[ALLOW_UNSANDBOXED_ENV] = "1"
        out = agent._tool(req, "run_command",
                          {"command": _pycmd("print(6*7)")})
        check("运维 opt-in + AST 关：降级裸跑原路径"
              "（未隔离标注、无 AST 字样）",
              "42" in out and "未隔离" in out and "AST" not in out, out)
        os.environ[FB.FALLBACK_ENV] = "1"
        os.environ[FB.ACK_ENV] = FB.ACK_PHRASE
        out = agent._tool(req, "run_command",
                          {"command": _pycmd("print(6*7)")})
        check("运维 opt-in + AST 双键开：走 AST 降级层且明说非真沙箱",
              "42" in out and "AST 白名单降级" in out and "非真沙箱" in out,
              out)
        out = agent._tool(req, "run_command",
                          {"command": _pycmd("import os")})
        check("运维 opt-in + AST 双键开：越界片段被白名单拒绝",
              "拒绝" in out, out)
        SPOLICY.mode = lambda: "required"
        out = agent._tool(req, "run_command",
                          {"command": _pycmd("print(6*7)")})
        check("required 永不降级、明确拒绝不执行",
              out.startswith("ERROR") and "42" not in out, out)
    finally:
        SANDBOX.BWRAP = saved_bwrap
        SANDBOX.wrap = saved_wrap
        SPOLICY.mode = saved_mode
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

print(f"通过 {_ok} / 失败 {len(_bad)}")
for b in _bad:
    print("FAIL", b)
sys.exit(1 if _bad else 0)
