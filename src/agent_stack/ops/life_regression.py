"""life.py 回归门控助手（自 scripts/life.py 拆出）。

跑 test-core、特权不变量与金丝雀，全部经 PEXEC 执行；由 life.py 传入
项目根 stack，便于测试注入临时仓库。
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from agent_stack.ports import exec as PEXEC


def canary_regression(pre: dict, post: dict) -> list[str]:
    """改动前通过、改动后失败的项。**这才是"退化"的定义。**

    不是"改动后和存好的基线不一样"——后者会把期间任何一次抖动都算到
    这次改动头上。实测 2026-11-02 06:17：一次 `verdict=pass conf=0.95`
    的改动被一条本来就时好时坏的 `invariants` 挡住回滚，而同一个文件
    放回去跑 `canary check` 是 8/8 全过。

    抽成纯函数是为了能在测试里直接喂两套快照——真跑金丝雀要 11 秒，
    而且结果受运行时状态影响，测不出确定的东西。
    """
    return sorted(k for k, v in (post or {}).items()
                  if not v and (pre or {}).get(k) is True)


def run_test_core(stack: Path, t: Path) -> tuple[bool, str, int]:
    try:
        r = PEXEC.run([sys.executable, str(t)], capture_output=True,
                           text=True, timeout=300, cwd=str(stack),
                           env={**os.environ, "LIFE_IN_REGRESSION": "1"})
        out = (r.stdout or "") + (r.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return False, f"回归测试跑不起来：{type(exc).__name__}", 0
    m = re.search(r"通过 (\d+) / 失败 (\d+)", out)
    if not m:
        return False, "回归测试输出无法解析（可能崩了）", 0
    passed, failed = int(m.group(1)), int(m.group(2))
    if failed:
        bad = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("✗")][:3]
        return False, f"回归失败 {failed} 项：{'; '.join(bad)}", passed
    return True, "", passed


def check_privilege_invariants(stack: Path, inv: Path) -> tuple[bool, str]:
    if not inv.exists():
        return True, ""
    try:
        r2 = PEXEC.run([sys.executable, str(inv)], capture_output=True,
                       text=True, timeout=180, cwd=str(stack),
                       env={**os.environ, "LIFE_IN_REGRESSION": "1"})
        out2 = (r2.stdout or "") + (r2.stderr or "")
        if r2.returncode != 0:
            bad = [ln.strip() for ln in out2.splitlines()
                   if ln.strip().startswith("✗")][:3]
            return False, (f"特权不变量失败：{'; '.join(bad) or out2[-200:]}")
    except Exception as exc:  # noqa: BLE001
        return False, f"特权不变量跑不起来：{type(exc).__name__}"
    return True, ""


def canary_check(stack: Path) -> tuple[bool, str]:
    try:
        c = PEXEC.run([sys.executable, str(stack / "scripts" / "canary.py"), "check"],
                           capture_output=True, text=True, timeout=300, cwd=str(stack))
        cwhy = ((c.stdout or "") + (c.stderr or "")).strip().splitlines()
        ctail = cwhy[-1] if cwhy else "（无输出）"
        if c.returncode == 2:
            return False, f"金丝雀退化：{ctail[:160]}"
        if c.returncode != 0:
            # canary.py 的 check 只会返回 0 或 2；返回别的值是它自己崩了。
            # 崩了不等于通过——这条闸门守着"能不能改代码"，报"通过"就是假绿。
            return False, (f"金丝雀检查自身失败（rc={c.returncode}）："
                           f"{ctail[:160] or '（无输出）'}")
    except Exception as exc:  # noqa: BLE001
        print(f"! 金丝雀跑不起来：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False, f"金丝雀跑不起来：{type(exc).__name__}: {exc}"
    return True, ""


def canary_gate(pre: dict | None, post: dict | None, passed: int,
                base: int, *, stack: Path) -> tuple[bool, str]:
    if pre and post:
        bad = canary_regression(pre, post)
        if bad:
            return False, f"金丝雀退化（改动前通过、改动后失败）：{'、'.join(bad[:3])}"
        fixed = [k for k, v in pre.items() if not v and post.get(k) is True]
        tail = f"，另有 {len(fixed)} 条改动前就不稳、这次反而过了" if fixed else ""
        return True, (f"回归通过 {passed} 项（基线 {base or passed}）"
                      f"+ 金丝雀无退化（前后各 {len(post)} 条{tail}）")
    # 拿不到 pre（快照命令失败）：退回和存好的基线比，宁可严一点
    ok, why = canary_check(stack)
    if not ok:
        return False, why
    return True, f"回归通过 {passed} 项（基线 {base or passed}）+ 金丝雀通过"
