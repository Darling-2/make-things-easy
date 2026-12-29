"""ast_fallback.py — bwrap 不可用时 Python 片段的 AST 白名单降级层。

====================================================================
**这不是沙箱，不是安全边界，未隔离。** AST 白名单可被绕过
（见 runtime/ast_executor.py 文件头，smolagents 官方明示）。
本层只在以下全部成立时才接管，且接管面比现状**更严**：

  1. bwrap 沙箱已明确降级（调用方拿到 degraded note，本来就要
     裸跑 shell）——本层把其中 `python -c <片段>` 这一类从
     裸 shell 换成白名单求值，拒绝面只增不减；
  2. 部署方双键显式 opt-in：`AGENT_STACK_AST_FALLBACK=1` 且
     `AGENT_STACK_AST_FALLBACK_ACK=not-a-sandbox`。只开开关
     不给 acknowledge 短语 = 不启用（acknowledge 语义保留，
     防"顺手打开"时没意识到它不是隔离）；
  3. 不是 strict/required 路径：Quad strict、sandbox policy
     `required`、session 沙箱早退点永远不许降级到本层——
     那些路径沙箱不可用就该 fail-closed 拒绝执行。

默认关：双键缺任一，`try_run_python` 返回 None，调用方行为
与接线前逐字节一致。启用后每次接管都发
`sandbox.ast_fallback.degraded` 事件 + 计数，note 明说
「AST 白名单降级（非真沙箱，未隔离）」，绝不冒充已隔离。

执行形态：子进程跑白名单求值（代码经 stdin JSON 传入），
不污染宿主进程状态，cwd/超时真实生效；子进程与宿主同 uid，
这正是它不是隔离的原因——白名单挡的是误伤与随手越界，
挡不住蓄意逃逸。
====================================================================
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

#: 显式开关。只认 1/true/on/yes（大小写不敏感），其余一律关——
#: 配置笔误不能把降级层打开。
FALLBACK_ENV = "AGENT_STACK_AST_FALLBACK"

#: acknowledge 短语键：必须精确等于 ACK_PHRASE 才算承认
#: 「这不是沙箱」。与 ast_executor 的 acknowledge_not_a_sandbox
#: 构造闸同义，环境变量形态。
ACK_ENV = "AGENT_STACK_AST_FALLBACK_ACK"
ACK_PHRASE = "not-a-sandbox"

#: 降级 note 前缀。调用方按 degraded 标注，绝不出现「已隔离」字样。
NOTE = "AST 白名单降级（非真沙箱，未隔离：bwrap 不可用，python 片段经白名单求值）"

_PYTHON_WORDS = {"python", "python3", "py", "python.exe", "py.exe"}


@dataclass
class FallbackResult:
    rc: int
    output: str
    note: str = NOTE


def enabled(env: dict | None = None) -> bool:
    """双键都到位才启用。env 可注入（测试），默认读 os.environ。"""
    e = os.environ if env is None else env
    switch = str(e.get(FALLBACK_ENV) or "").strip().lower()
    ack = str(e.get(ACK_ENV) or "").strip()
    return switch in ("1", "true", "on", "yes") and ack == ACK_PHRASE


def extract_python_snippet(command: str) -> str | None:
    """命令恰为 `python [-u] -c <code>` 时返回 code，否则 None。

    只接管形状完全确定的片段：多余参数、管道/重定向等 shell
    语法（shlex 切分后出现额外 token）、`python script.py`、
    `python -m` 一律不接管，交回调用方原路径——宁可不降级，
    不猜命令语义。
    """
    try:
        parts = shlex.split(command or "", posix=os.name != "nt")
    except ValueError:
        return None
    if len(parts) < 3:
        return None
    exe = Path(parts[0]).name.lower()
    if exe not in _PYTHON_WORDS and not exe.startswith("python3."):
        return None
    rest = parts[1:]
    if rest and rest[0] == "-u":
        rest = rest[1:]
    if len(rest) != 2 or rest[0] != "-c":
        return None
    code = rest[1]
    if os.name == "nt" and len(code) >= 2 and code[0] == code[-1] \
            and code[0] in ('"', "'"):
        # Windows 用 shlex(posix=False) 切分：参数外层引号会留在 token 里。
        # 不剥掉的话 AST 求值到的是字符串字面量（不 print），总是“没输出”。
        code = code[1:-1]
    if not code.strip():
        return None
    return code


# 子进程引导：stdin 收 {"code", "timeout"}，stdout 末行输出
# 标记 JSON。求值器构造仍走 acknowledge 闸——双键 opt-in 在
# 父进程判过，子进程再显式承认一次，不留无闸构造点。
_BOOTSTRAP = """
import json, sys
sys.path.insert(0, sys.argv[1])
from agent_stack.runtime.ast_executor import AstExecutor, InterpreterError
payload = json.loads(sys.stdin.read())
ex = AstExecutor([], acknowledge_not_a_sandbox=True,
                 timeout_seconds=payload.get("timeout") or 30)
ex.send_tools({})
try:
    out = ex(payload["code"])
    print(json.dumps({"ok": True, "logs": out.logs or "",
                      "output": repr(out.output)[:4000]}))
except InterpreterError as exc:
    print(json.dumps({"ok": False, "error": str(exc)[:2000]}))
except Exception as exc:
    print(json.dumps({"ok": False,
                      "error": f"{type(exc).__name__}: {exc}"[:2000]}))
"""


def _invoke_ast_subprocess(code: str, cwd: str | Path, timeout: int):
    """启动 AST 求值子进程；超时/起不来时返回对应的失败 FallbackResult。

    成功返回 `(proc, None)`，失败返回 `(None, FallbackResult)`。
    """
    src_root = str(Path(__file__).resolve().parents[2])
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _BOOTSTRAP, src_root],
            input=json.dumps({"code": code, "timeout": timeout}),
            capture_output=True, text=True, cwd=str(cwd),
            timeout=timeout + 10)
    except subprocess.TimeoutExpired:
        return None, FallbackResult(
            rc=124, output="AST 降级执行超时（已终止）")
    except OSError as exc:
        return None, FallbackResult(
            rc=1,
            output=f"AST 降级子进程起不来：{type(exc).__name__}: {exc}")
    return proc, None


def _parse_bootstrap_verdict(proc) -> dict:
    """取子进程 stdout 最后一个非空行解析为 JSON；解析不出返回空 dict。"""
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return {}
    try:
        return json.loads(lines[-1])
    except ValueError:
        return {}


def _format_success_text(logs: str, output: str) -> str:
    """把日志与求值输出拼成与原行为一致的单段文本（None/空输出不重复）。"""
    if output in ("None", ""):
        return logs
    if not logs or logs.endswith("\n"):
        return f"{logs}{output}"
    return f"{logs}\n{output}"


def try_run_python(command: str, cwd: str | Path, *,
                   timeout: int = 60,
                   env: dict | None = None) -> FallbackResult | None:
    """尝试以 AST 白名单降级执行 `python -c` 片段。

    返回 None = 不接管（未启用 / 命令形状不符），调用方走原
    路径，行为不变。返回 FallbackResult = 已接管：rc 0 成功，
    rc 1 白名单拒绝或片段报错，rc 124 超时。接管必留痕：
    `sandbox.ast_fallback.degraded` 事件 + 计数。
    """
    if not enabled(env):
        return None
    code = extract_python_snippet(command)
    if code is None:
        return None
    from . import sandbox as SANDBOX
    SANDBOX.emit_degraded(
        "sandbox.ast_fallback.degraded",
        ["bwrap 不可用，python -c 片段改走 AST 白名单降级层"
         "（非真沙箱，未隔离）"],
        fallback="ast-whitelist-not-a-sandbox")
    proc, failed = _invoke_ast_subprocess(code, cwd, timeout)
    if failed is not None:
        return failed
    verdict = _parse_bootstrap_verdict(proc)
    if not verdict:
        tail = ((proc.stderr or "") + (proc.stdout or ""))[-1000:]
        return FallbackResult(rc=1, output=f"AST 降级无结论输出：{tail}")
    if verdict.get("ok"):
        return FallbackResult(
            rc=0,
            output=_format_success_text(
                str(verdict.get("logs") or ""),
                str(verdict.get("output") or "")))
    return FallbackResult(
        rc=1, output=f"AST 白名单拒绝/报错：{verdict.get('error') or '未知'}")


__all__ = ["ACK_ENV", "ACK_PHRASE", "FALLBACK_ENV", "NOTE",
           "FallbackResult", "enabled", "extract_python_snippet",
           "try_run_python"]
