#!/usr/bin/env python3
"""沙箱解释器兼容 —— 模型写的 `python`/`pytest` 验收命令在只有 python3 的机器上也要跑通。

实测 2026-11-12：epic 机器判据 `python -m py_compile scripts/health_demo.py`
在 Pi 上 rc=127 "python: not found"。产品本身是好的（python3 跑通、7 测试全过），
整条验收链却卡在一个解释器名上，epic 永远过不了走查闸。
`sandbox._with_interp_shims` 给这类命令挂 python→python3 / pytest→python3 -m pytest
的临时 shim（建在 /tmp，**追加** PATH，真解释器优先，无宿主副作用）。

这里钉：
  [A] 词边界：python/pytest 命中，python3/mypython/普通词不命中
  [B] 无 python/pytest 的命令原样返回
  [C] 缺 python 补 python→python3；缺 pytest 补 pytest→python3 -m pytest
  [D] 真解释器存在则不覆盖（python 在就不建 python shim）
  [E] 没有 python3 就不挂（帮不上忙别乱改命令）
  [F] shim 不绕过特权词表拦截
  [G] （Linux + 有 python3）真跑：python -c 经 shim 解析到 python3
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.runtime import sandbox as SB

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


print("\n[A] 词边界")
check("python 命中", bool(SB._INTERP_WORD.search("python -m py_compile x.py")))
check("pytest 命中", bool(SB._INTERP_WORD.search("pytest tests/ -q")))
check("python3 不命中", not SB._INTERP_WORD.search("python3 x.py"))
check("mypython 不命中", not SB._INTERP_WORD.search("mypython x.py"))
check("普通词不命中", not SB._INTERP_WORD.search("echo hello world"))

print("\n[B] 无 python/pytest 原样返回")
check("echo 原样", SB._with_interp_shims("echo hello") == "echo hello")
check("python3 原样", SB._with_interp_shims("python3 x.py") == "python3 x.py")

# monkeypatch 解释器可用性，让断言与宿主有没有 python 无关
_orig = SB.shutil.which


def _patch(m: dict) -> None:
    SB.shutil.which = lambda n: m.get(n, _orig(n))


print("\n[C] 缺谁补谁")
if os.name == "nt":
    _patch({"python3": r"C:\\Python\\python3.exe", "python": None, "pytest": None})
    try:
        for cmd in ("python x.py", "pytest tests/"):
            out = SB._with_interp_shims(cmd)
            check("Windows 不注入 POSIX shim（原样返回）", out == cmd, out)
    finally:
        SB.shutil.which = _orig
else:
    _patch({"python3": "/usr/bin/python3", "python": None, "pytest": None})
    try:
        out = SB._with_interp_shims("python x.py")
        check("缺 python → 挂 python→python3",
              "ln -sf" in out and "/usr/bin/python3" in out and out.endswith("python x.py"), out)
        check("PATH 追加（真解释器优先，不覆盖）", 'PATH="$PATH:' in out, out)
        out2 = SB._with_interp_shims("pytest tests/")
        check("缺 pytest → 挂 pytest→python3 -m pytest",
              "-m pytest" in out2 and out2.endswith("pytest tests/"), out2)
    finally:
        SB.shutil.which = _orig

print("\n[D] 真解释器存在不覆盖")
if os.name == "nt":
    _patch({"python3": r"C:\\Python\\python3.exe",
            "python": r"C:\\Python\\python.exe", "pytest": None})
    try:
        out = SB._with_interp_shims("python x.py")
        check("Windows 有 python 时不改命令", out == "python x.py", out)
        out2 = SB._with_interp_shims("pytest tests/")
        check("Windows 不改写 pytest", out2 == "pytest tests/", out2)
    finally:
        SB.shutil.which = _orig
else:
    _patch({"python3": "/usr/bin/python3", "python": "/usr/bin/python", "pytest": None})
    try:
        out = SB._with_interp_shims("python x.py")
        check("python 已在 → 不建 python shim", "ln -sf" not in out, out)
        out2 = SB._with_interp_shims("pytest tests/")
        check("pytest 缺 → 仍补 pytest", "-m pytest" in out2, out2)
    finally:
        SB.shutil.which = _orig

print("\n[E] 没有 python3 不挂")
_patch({"python3": None, "python": None, "pytest": None})
try:
    check("无 python3 → 原样", SB._with_interp_shims("python x.py") == "python x.py")
finally:
    SB.shutil.which = _orig

print("\n[F] 不绕过特权词表")
check("sudo 仍被拒", SB.refuse_reason("sudo rm -rf /") is not None)
check("python + sudo 仍被拒", SB.refuse_reason("python x.py && sudo id") is not None)
_patch({"python3": "/usr/bin/python3", "python": None, "pytest": None})
try:
    check("shim 安装段本身无特权词",
          SB.refuse_reason(SB._with_interp_shims("python x.py")) is None)
finally:
    SB.shutil.which = _orig

print("\n[G] 真跑（Linux + 有 python3）")
if sys.platform.startswith("linux") and shutil.which("python3"):
    cmd = SB._with_interp_shims('python -c "import sys; print(sys.version_info[0])"')
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=30)
    check("python 经 shim 跑通（输出主版本号）",
          r.returncode == 0 and r.stdout.strip().isdigit(),
          f"rc={r.returncode} out={r.stdout!r} err={r.stderr!r}")
else:
    print("  - 非 Linux 或无 python3：跳过真跑")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")