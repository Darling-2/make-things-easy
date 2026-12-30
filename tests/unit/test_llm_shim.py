#!/usr/bin/env python3
"""兼容壳 `agent_stack.llm` → 实现 `agent_stack.gateways.model`。

这个测试存在的理由只有一个：**壳可以骗人**。

搬迁时如果图省事把 `llm/policy.py` 这类实现留在原地（WP1 之后就留过），
`src/agent_stack/llm/` 与 `src/agent_stack/gateways/model/` 就成了
两份同名代码，而只有后一份真的被执行——读代码的人读到死的那份，
`config/frozen.json` 冻的也是死的那份，两边改一次就开始分叉，
而且没有任何测试会红。下面 [D] 那条就是把"目录里不许有第二份实现"钉死。

[D] 之后所有断言都只依赖 `import`，不联网、不调模型。
"""

from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

SRC = Path(ROOT) / "src" / "agent_stack"
SUBS = ("allocator", "catalog", "failure", "gateway", "magpie", "policy",
        "probe", "providers", "rateplan", "router", "supply", "usage")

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


# ══════════════════════════════════════════════════════════
print("\n[D] 目录里不许有第二份实现")
py = sorted(p.name for p in (SRC / "llm").glob("*.py"))
check("llm/ 只剩 __init__.py（壳）", py == ["__init__.py"], str(py))
check("实现只有一份，在 gateways/model/",
      sorted(p.stem for p in (SRC / "gateways" / "model").glob("*.py")
             if p.stem != "__init__")
      == sorted([*SUBS, "attempts", "external_gateway", "prior",
                 "probe_state", "rank_table", "resilience", "service"]),  # service=门面实现（消环拆分）
      str(sorted(p.name for p in (SRC / "gateways" / "model").glob("*.py"))))

# ══════════════════════════════════════════════════════════
print("\n[I] 壳与实现是同一个模块对象")
import agent_stack.gateways.model as M                      # noqa: E402
import agent_stack.llm as LLM                                # noqa: E402
check("import agent_stack.llm 拿到的就是实现", LLM is M)
for n in SUBS:
    a = importlib.import_module(f"agent_stack.llm.{n}")
    b = importlib.import_module(f"agent_stack.gateways.model.{n}")
    check(f"子模块 {n} 两边同一个对象", a is b, f"{a} != {b}")
check("from agent_stack.llm import policy 可用",
      getattr(importlib.import_module("agent_stack.llm"), "policy", None) is not None)

# ══════════════════════════════════════════════════════════
print("\n[M] 壳不是「第二个模块对象」")
# 整模块替换的意义：`tests/test-policy.py` 写 `LLM.chain = lambda …` 时，
# 实现内部的 `chain(...)` 调用必须看见同一个函数。若壳只做 `__getattr__`
# 转发，写只落在壳上 → 那条场景测试会假红，看起来像"跨家族过滤坏了"。
check("agent_stack.llm 的 __file__ 落在 gateways/model/ 里",
      Path(sys.modules["agent_stack.llm"].__file__).parent.name == "model",
      str(sys.modules["agent_stack.llm"].__file__))
check("壳没有自己的 __path__ 指向 llm/ 目录",
      not any("agent_stack" + os.sep + "llm" in str(x)
              for x in (getattr(sys.modules["agent_stack.llm"], "__path__", []) or [])),
      str(getattr(sys.modules["agent_stack.llm"], "__path__", None)))

# ══════════════════════════════════════════════════════════
print("\n[C] 命令行入口：真路径能用，壳路径要吵而不是静默")
env = dict(os.environ, PYTHONPATH=str(SRC.parent))


def run_m(mod: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", mod, "--help"],
                          capture_output=True, text=True, env=env, timeout=90)


r = run_m("agent_stack.gateways.model.catalog")
check("python -m agent_stack.gateways.model.catalog --help 可用",
      r.returncode == 0 and "usage" in (r.stdout + r.stderr).lower(),
      (r.stdout + r.stderr)[:200])
check("catalog 的 prog 写的是真实路径（文档不会把人指到壳上）",
      "agent_stack.gateways.model.catalog" in (r.stdout + r.stderr),
      (r.stdout + r.stderr)[:120])
r2 = run_m("agent_stack.gateways.model.probe")
check("python -m agent_stack.gateways.model.probe --help 可用",
      r2.returncode == 0 and "agent_stack.gateways.model.probe" in (r2.stdout + r2.stderr),
      (r2.stdout + r2.stderr)[:120])
r3 = run_m("agent_stack.llm.catalog")
check("壳路径当命令行用会**明确失败**（不是静默跑错的代码）",
      r3.returncode != 0,
      f"rc={r3.returncode}：若它居然能跑，说明目录里又出现了第二份实现")
check("壳的文档把使用者指向真实路径（不承诺 -m 走壳）",
      "python3 -m agent_stack.gateways.model.catalog"
      in (SRC / "llm" / "__init__.py").read_text(encoding="utf-8"),
      "llm/__init__.py 没写明命令行该用哪条路径")

print("\n[A] 花钱要署名：**每一个**走模型门面的调用都必须带 `agent=`")
# 为什么扫代码而不是看账本：2026-11-06 实测最近 227 条调用里 **220 条**
# `kind=review` 的 `agent` 是空串——「谁花的额度」这条线等于没记，而它正是
# 这个系统的底线之一（客观证据）。原因不是字段改名：`LLM.review()` 门面默认
# 署 `reviewer`，但**绕开门面直接 `complete_json(kind="review")` 的调用点
# 一个都没署**。`agent` 只进记账（`gateway.py` 的注释明说"不影响请求内容"），
# 所以补上它零风险；而没有这道扫描，下次再长出一个绕过门面的调用点，
# 照样静默漏账。
#
# 这条闸门原来**只扫 `kind="review"`**，口径比上面这段意图窄，于是漏掉了
# 剩下所有 kind。实测 2026-11-06 19:06 前后的账本：最近 1818 条里 **831 条
# （46%）`agent` 是空串**，其中 `kind=chat_as` 199 条（`life.chat` 那个兼容壳）、
# `kind=research` 78 条（`pipeline.assess` 阶段 A）。两条都是"闸门全绿但账本
# 缺四成"的形状——比没有闸门更糟，因为它给人一种"归因已经收口了"的错觉。
# 现在按**方法名**扫：凡是能打到模型的门面方法，调用点就必须署名，
# 除非门面自己已经署好（下面 `_self_signed` 那条按真签名算，不许手抄）。
_LLM_CALLS = {"complete_json", "complete", "chat", "chat_as", "review"}


def _self_signed() -> set[str]:
    """门面默认就替调用署了名的方法——调用点不传 `agent=` 不算漏账。

    只从**真签名**算：哪天有人把 `review()` 的默认值改成空串，这里自动不再豁免，
    全部调用点立刻变红。豁免名单手写的话，它护的就不是行为，是过去。
    """
    import inspect
    from agent_stack.gateways import model as MODEL

    out = set()
    for name in _LLM_CALLS:
        fn = getattr(MODEL, name, None)
        if fn is None:
            continue
        p = inspect.signature(fn).parameters.get("agent")
        if p is not None and str(p.default or ""):
            out.add(name)
    return out


def _unattributed(source: str) -> tuple[list[int], int]:
    """返回（没署名的行号，扫到的门面调用点总数）。

    按 AST 走，不数注释：`ops/checker.py` 的文档里就有一句
    "原来这里是 `complete_json(kind=\"review\")`"——用 grep 会把它算成违规，
    而它讲的是**为什么不用**它。
    """
    exempt = _self_signed()
    out, total = [], 0
    for n in ast.walk(ast.parse(source)):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        if n.func.attr not in _LLM_CALLS or n.func.attr in exempt:
            continue
        total += 1
        if "agent" not in {k.arg for k in n.keywords if k.arg}:
            out.append(n.lineno)
    return out, total


# 先自证扫描器会红：一个永不报红的扫描器和没有扫描器等价。
check("扫描器能认出坏调用（自证，防空转）",
      _unattributed('x = LLM.complete_json(p, kind="review")\n')[0] == [1],
      str(_unattributed('x = LLM.complete_json(p, kind="review")\n')))
check("带 agent 的同样调用不算漏账",
      _unattributed('x = LLM.complete_json(p, kind="review", agent="a")\n')
      == ([], 1))
check("注释不误伤，别的 kind 也不再豁免",
      _unattributed('# complete_json(p, kind="review") 是坏的\n'
                    'x = llm.complete_json(p, kind="plan")\n')
      == ([2], 1), "旧口径只认 review，把 kind=plan 整条放过去了")
check("门面已署名的方法不要求调用点重复传（按真签名算，不手抄）",
      "review" in _self_signed()
      and _unattributed('x = LLM.review(p, exclude_family="f")\n') == ([], 0),
      str(sorted(_self_signed())))
check("反向探针：门面的默认署名一旦撤掉，调用点就得自己署",
      _unattributed('x = gw.chat(m, p)\n')[0] == [1],
      "chat 不在豁免里才对——否则新写的调用点继续漏账")

_violations: list[str] = []
_sites = 0
_R = Path(ROOT)          # 这个文件的 ROOT 是字符串（`os.path.dirname`），别当 Path 用
for _p in sorted(list((_R / "src").rglob("*.py"))
                 + list((_R / "scripts").glob("*.py"))):
    if any(x in str(_p) for x in ("src_tmp", ".localtest", "__pycache__")):
        continue
    try:
        _lines, _n = _unattributed(_p.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, UnicodeDecodeError):  # noqa: swallow（语法坏的文件由别的闸门管，这里不冒充）
        continue
    _sites += _n
    _violations += [f"{_p.relative_to(_R)}:{ln}" for ln in _lines]
check("确实扫到了门面调用点（不是扫了个空集合）", _sites >= 12,
      f"只扫到 {_sites} 处（实测 19）：范围或调用名变了，这条闸门正在空转")
# 已知的扫不到：`lessons.py` 把 `complete_json` 存进变量再调（`llm(...)`），
# AST 认不出那个变量是谁——所以那里靠"默认实现已署名"，不靠这道扫描。
check("仓库里每个门面调用都署了名（谁花的额度必须可核）",
      _violations == [], "漏署名：" + "、".join(_violations[:8]))


print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
