#!/usr/bin/env python3
"""所有角色都能用工具——**能力在，边界也在**。

用户 2026-11-02：「让所有 agent 都能调用工具和修改文件，不限制他的能力。
比如探索者等也可以写探索报告，等等，这是例子，需要泛化理解。」

原来的分层是"实现者有工具，其余角色只有一次模型调用"。理由有三条：
省钱、省时间、以及"盲审的物理基础是审查者不能自己去翻文件"。前两条是真的，
**第三条站不住**——盲审要挡的是"看见提案者/实现者的推理过程"，不是"看见仓库"。
反过来，让裁判能读文件，它才能核对"这个函数到底存不存在"，而不是靠猜
（实测 06:29 那次驳回理由就是"事实基线中不存在的 scripts/arch-scan.py"，
而那个文件就在仓库里）。

这个测试只断言**结构**，不真起会话（一次会话要几分钟）：
argv 里该有的挂载在不在、cwd 对不对、失败时退不退。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

if not sys.platform.startswith("linux"):
    print(f"SKIP: 需要 Linux（life 依赖 fcntl/agent_stack.ports），当前 {sys.platform}")
    sys.exit(0)

import life as L  # noqa: E402
from agent_stack.core import capabilities as CAP  # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def _argv_of(role: str, **kw) -> list[str]:
    """把 agent_session 交给 liveness 的 argv 抓出来（不真跑）。

    直接调 `agent_session` 会起一个会话，所以这里复刻它的拼装逻辑没有意义
    ——那测的是副本不是本体。改成把 `LIVE.wait_session` 换成记录器，
    让它"跑"一次。会话死活由 liveness 判，本测试只断言结构。
    """
    seen: list[list[str]] = []
    real = L.LIVE.wait_session

    def _fake(argv, cwd, **kwargs):
        seen.append(list(argv))
        return 0, "{}"

    L.LIVE.wait_session = _fake
    try:
        L.agent_session("x", role=role, model="m", timeout=5, **kw)
    finally:
        L.LIVE.wait_session = real
    return seen[0] if seen else []


print("\n[1] 每个角色都能起带工具的会话")
# 任务线角色也走同一条路：explorer/scribe/checker 不是"只出文本的通路"，
# 它们要有和 executor 一样的工具集（能力不因角色而降级）。
for _role in sorted(CAP.PIPELINE_ROLES | CAP.LIFE_ROLES):
    _a = _argv_of(_role)
    check(f"{_role}：有 hermes 且开了 toolset",
          any(str(x).endswith("hermes") for x in _a) and "-t" in _a, str(_a[:6]))
    _ts = _a[_a.index("-t") + 1] if "-t" in _a else ""
    check(f"{_role}：toolset 是全量（{CAP.FULL_TOOLSETS.split(',')[0]}…）",
          _ts == CAP.role_toolsets(_role), _ts)
    _full = [(_a[i + 1], _a[i + 2]) for i, x in enumerate(_a)
             if x in ("--ro-bind", "--bind", "--ro-bind-try")
             and i + 2 < len(_a)]
    check(f"{_role}：沙箱最小可见（tmpfs 根、无全盘只读）",
          ("--tmpfs" in _a and "/" in _a and ("/", "/") not in _full),
          f"全盘挂载={_full}")

print("\n[1b] hermes 会话库要持久（profile 目录 bind 回真实盘）")
_prof = str(L.cfg().get("implementer_profile") or "life")
_pdir = str(L.HERMES / "profiles" / _prof)
_a = _argv_of("explore")
check("profile 目录被 --bind（会话记忆不随 overlay 丢失）", _pdir in _a,
      f"没有 {_pdir}")
if str(L.HERMES) in _a and _pdir in _a:
    check("bind 在 ~/.hermes overlay 之后（否则会被盖掉）",
          _a.index(_pdir) > _a.index(str(L.HERMES)))
check("propose 默认可写 notes/propose",
      Path(L.ROLE_SESSIONS["propose"]["writable"]) == L.LIFE / "notes" / "propose",
      str(L.ROLE_SESSIONS["propose"].get("writable")))
check("audit 默认可写 notes/audit",
      Path(L.ROLE_SESSIONS["audit"]["writable"]) == L.LIFE / "notes" / "audit",
      str(L.ROLE_SESSIONS["audit"].get("writable")))
check("explore 默认可写 notes",
      Path(L.ROLE_SESSIONS["explore"]["writable"]) == L.LIFE / "notes",
      str(L.ROLE_SESSIONS["explore"].get("writable")))
check("角色表里不再写 toolsets（唯一来源是 capabilities）",
      all("toolsets" not in (v or {}) for v in L.ROLE_SESSIONS.values()),
      str(L.ROLE_SESSIONS))

print("\n[2] cwd 必须是仓库根，不是可写目录")
# 实测 2026-11-02 15:28：探索者第一版报告开头写「ls scripts/ 报 No such file，
# tests/ 也不存在，flow-check.py 在全盘找不到」——它说的是真话，因为 cwd 被
# 设成了 ~/life/notes。仓库是 --ro-bind 挂着的，绝对路径能读，相对路径全废。
# **给了工具却给错工作目录，等于工具没用。**
for _role in ("propose", "audit", "explore"):
    _a = _argv_of(_role)
    _i = _a.index("--chdir") if "--chdir" in _a else -1
    check(f"{_role}：--chdir 是仓库根", _i >= 0 and _a[_i + 1] == str(STACK),
          _a[_i + 1] if _i >= 0 else "没有 --chdir")

print("\n[3] 盲审的边界：attempts 不挂载，仓库没被遮")
_a = _argv_of("audit")
_masked = [ _a[i + 1] for i, x in enumerate(_a) if x == "--tmpfs" ]
check("audit：attempts 不挂进沙箱（最小可见下不存在）",
      str(L.ATTEMPTS) not in _a, str(_masked))
check("audit：没有把仓库遮掉", str(STACK) not in _masked, str(_masked))
_a = _argv_of("audit")
_i = _a.index("--profile") if "--profile" in _a else -1
_prof_audit = _a[_i + 1] if _i >= 0 else ""
check("audit 用独立 profile（看不到实现者的 state.db）",
      _prof_audit == "worker", _prof_audit)
_p = _argv_of("propose")
_pm = [_p[i + 1] for i, x in enumerate(_p) if x == "--tmpfs"]
_propose_ro = [(_p[i + 1], _p[i + 2]) for i, x in enumerate(_p)
               if x == "--ro-bind" and i + 2 < len(_p)]
check("propose：attempts 显式只读挂入（它不参与盲审，要看历史）",
      (str(L.ATTEMPTS), str(L.ATTEMPTS)) in _propose_ro
      if L.ATTEMPTS.exists() else str(L.ATTEMPTS) not in _pm,
      str(_propose_ro))

print("\n[4] 可写目录靠 --bind 单独挂，不靠 cwd")
_tmp = Path(tempfile.mkdtemp(prefix="notes-"))
try:
    _a = _argv_of("explore", writable=_tmp)
    check("explore：notes 目录被 --bind（可写）",
          "--bind" in _a and str(_tmp) in _a, str(_a[-8:]))
finally:
    import shutil
    shutil.rmtree(_tmp, ignore_errors=True)

print("\n[5] 失败要退，不能让「给了能力」变成「多一个故障点」")
_real = L.agent_session
try:
    L.agent_session = lambda *a, **k: ("", 124)          # 会话超时
    _out = L.role_json("propose", "x", timeout=1)
    check("role_json 会话失败 → 返回空 dict（调用方退回单次调用）", _out == {},
          str(_out))
    L.agent_session = lambda *a, **k: ('前面一堆过程\n{"kind": "code"}', 0)
    _out = L.role_json("propose", "x", timeout=1)
    check("role_json 能从会话输出里抠出 JSON", _out.get("kind") == "code", str(_out))
    L.agent_session = lambda *a, **k: ("没有任何 JSON", 0)
    check("role_json 输出里没 JSON → 空 dict", L.role_json("propose", "x") == {})
finally:
    L.agent_session = _real

print("\n[6] 探索报告：有频率上限，不会每个空转轮次都写")
_c = L.cfg()
check("配置里有 explore_note_hours", "explore_note_hours" in _c, str(list(_c)[:5]))
_old = dict(_c)
try:
    L.cfg = lambda: {**_old, "explore_note_hours": 0}
    check("explore_note_hours=0 → 直接关掉，不起会话", L.explore_report() == "")
finally:
    L.cfg = lambda: _old

import inspect  # noqa: E402
_src = inspect.getsource(L.explore_report)
for _k in ("看到什么", "哪里在漏", "下一步该动哪一块", "什么不该动"):
    check(f"报告要求写「{_k}」", _k in _src, "提示词里没有这一段")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
