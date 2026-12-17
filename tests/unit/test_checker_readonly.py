#!/usr/bin/env python3
"""检查者的复核会话必须是只读的——而且换人之后还得是。

这条闸门原来的样子（`agents/checker.py:inspect`）：

    工具集由 `capabilities.role_toolsets("checker")` 给，这里不改

这句话是**错的**：`role_toolsets("checker")` 返回全量工具（含 `terminal`
`code_execution` `delegation`），而它外面包的那个
`CAP.REVIEW_EXEC_TOOLSETS = "terminal,file,web,search,code_execution"` 只改常量、不改读它的路径，
所以既无效又谎报。后果不是"风格问题"：终审拿着 terminal 就可以
**自己把被审的东西改掉再判通过**，"生产者改 / 审查者判"这条分界线
只剩提示词里的一句话。

为什么不干脆把 `checker` 映射进 `REVIEW_ROLES`：见
`core/capabilities.py` 里 `REVIEW_EXEC_TOOLSETS` 上方那段——v2 的
`role=checker` 是**任务角色**，它的产物是评审报告，取证要用 terminal
跑只读命令；按名字降级会静默削弱在跑的循环。降级与否取决于
**这次会话在流程里的位置**，所以只读在调用点显式给。

还有一道容易漏的口子：只读必须跟着**交接**走。终审是最容易超窗口的
会话（一次读几十个文件），如果换人后的新会话回落成角色默认工具集，
边界就恰好在最需要它的地方失效。[C] 钉的是这条。

本文件不起真会话：`session.run` / `handoff.rotate` / `handoff.summarize`
都被替成记账的桩，判的是"传下去的 toolsets 到底是什么"。
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import handoff as HF          # noqa: E402
from agent_stack.agents import session as S           # noqa: E402
from agent_stack.agents.base import AgentTask          # noqa: E402
from agent_stack.agents.checker import Checker         # noqa: E402
from agent_stack.agents.context import Budget          # noqa: E402
from agent_stack.core import capabilities as CAP       # noqa: E402

#: 打桩**之前**抓下来的真 `session.run`。[F] 要用它验证参数校验；
#: 在 `_install()` 之后再取就只能拿到桩——桩会把坏参数照样咽下去。
_REAL_RUN = S.run

_ok = 0
_bad: list[str] = []

# D3 之后评审会话**有手**（terminal/code_execution 在快照副本里跑），
# 仍然禁的只剩 delegation——审查者可以执行，不能派活、不能拉子系统。
REVIEW_ONLY = {"delegation"}
#: 真正的隔离边界是"评审在快照副本里跑"（checker.inspect 的 _snapshot_workspace），
#: 工具集只表达能力，不表达隔离。


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = Path(tempfile.mkdtemp(prefix="chkro-"))
os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ.pop("AGENT_STACK_TOOLSETS", None)


class _Store:
    """鸭子类型的 SessionStore：act() 只要 get/record 两个方法。"""

    def get(self, topic, key):
        return "sid-old"

    def record(self, *a, **kw):
        pass


class _Tracker:
    def __init__(self, over: bool):
        self._over = over

    def budget(self, session_id):
        if not self._over:
            return Budget(session_id=session_id)
        return Budget(session_id=session_id, input_tokens=200_000,
                      window=128_000, reasons=["测试：强制走交接路径"])


class _Pkg:
    reason = "context"
    seq = 1

    def render(self):
        return "（交接包）"


calls: list[dict] = []


def _install(out: str) -> None:
    """把会话层换成记账桩。返回的 rc=0，让调用链走到解析结论那步。"""
    calls.clear()

    def _fake_run(role, prompt, cwd, **kw):
        # 记**原值**：`None`（按角色取默认）与 `""`（hermes 会当成"没给"从而
        # 带上全量工具）必须能被区分开——把它们都 `str()` 成空串，[D] 就
        # 永远看不出这个危险的区别。
        calls.append({"role": role, "toolsets": kw.get("toolsets"),
                      "sandbox": bool(kw.get("sandbox")),
                      "fresh": bool(kw.get("fresh")), "prompt": prompt,
                      "cwd": str(cwd)})
        return S.SessionResult(rc=0, out=out, model="m-test",
                               session_id="sid-new")

    S.run = _fake_run
    HF.summarize = lambda **kw: _Pkg()
    HF.save = lambda pkg: None


# ══════════════════════════════════════════════════════════
print("\n[A] 只读挂在复核会话上，不是挂在角色名上")
check("REVIEW_EXEC_TOOLSETS 里没有可执行 / 可派活的工具",
      not (REVIEW_ONLY & set(CAP.REVIEW_EXEC_TOOLSETS.split(","))),
      CAP.REVIEW_EXEC_TOOLSETS)
check("但保留了读事实的三件套",
      {"file", "web", "search"} <= set(CAP.REVIEW_EXEC_TOOLSETS.split(",")),
      CAP.REVIEW_EXEC_TOOLSETS)
check("role_toolsets(checker) 仍是全量（v2 的评审任务要取证）",
      CAP.role_toolsets("checker") == CAP.FULL_TOOLSETS,
      CAP.role_toolsets("checker"))
check("role_toolsets(manager) 仍是只读三件套（manager 不进可执行评审）",
      CAP.role_toolsets("manager") == CAP.REVIEW_TOOLSETS,
      CAP.role_toolsets("manager"))

_install('{"verdict":"pass","reasons":[]}')
t = AgentTask(goal="终审", cwd=tmp, write_set=["ASSEMBLY-REPORT.md"],
              session=("tp1", "checker:final"), task_id="tp1-final",
              topic="tp1")
v, raw = Checker(gate="final").inspect(t, store=_Store(),
                                       tracker=_Tracker(over=False),
                                       log=lambda m: None)
_ts = calls[0]["toolsets"] if calls else ""
# 恰好一通。这里曾经是 2：桩会话在会话库里查不到投入，`_session_effort`
# 读出全 0 → 判浅 → 又派一通。那条恒真的浅评审把交付线卡死了
# （见 `test_review_effort.py` 的 [A]/[C]），修好之后"量不到"不再算浅。
# 钉成 `== 1`：这里多出来的一通一定是重派，而重派要有真实理由。
check("inspect 只起一通会话（量不到投入 ≠ 浅评审，不许白派第二条）",
      len(calls) == 1, str(len(calls)))
check("桩会话没有真实投入 → shallow 如实为 False（不可核不判浅）",
      v.shallow is False, str(v.shallow))
check("inspect 的会话工具集 = 可执行评审集（快照副本里跑）", _ts == CAP.REVIEW_EXEC_TOOLSETS, _ts)
check("inspect 的 cwd 是快照副本（不指真工作区）",
      bool(calls) and "review-snap" in calls[0]["cwd"], calls[0]["cwd"])
check("可执行终审强制 bwrap 沙箱", calls[0]["sandbox"] is True,
      str(calls[0]))
check("inspect 的会话拿不到 delegation（能执行不能派活）",
      not (REVIEW_ONLY & set(_ts.split(","))), _ts)
check("复核结论解析出来了", v.verdict == "pass", f"{v.verdict}｜{raw[:80]}")
check("inspect 不再改全局常量",
      CAP.REVIEW_EXEC_TOOLSETS == "terminal,file,web,search,code_execution"
      and CAP.role_toolsets("manager") == CAP.REVIEW_TOOLSETS,
      "全局打补丁会在并发会话之间互相踩")

print("\n[B] 生产者路径不受影响（act 没传 toolsets 时用角色默认）")
_install('已完成\nDONE')
res = Checker(gate="execute").act(AgentTask(goal="干活", cwd=tmp,
                                            session=("tp1", "checker:x"),
                                            topic="tp1"),
                                  store=_Store(), tracker=_Tracker(over=False),
                                  log=lambda m: None)
check("直接 act 仍是角色默认（全量）",
      calls[0]["toolsets"] == CAP.FULL_TOOLSETS, calls[0]["toolsets"])
check("生产者直接 act 不默认套 Quad 沙箱", calls[0]["sandbox"] is False,
      str(calls[0]))

print("\n[C] 交接之后仍然是只读（换人不换权限）")
_install('{"verdict":"pass"}')
v2, raw2 = Checker(gate="final").inspect(t, store=_Store(),
                                         tracker=_Tracker(over=True),
                                         log=lambda m: None)
# 交接在 `act` 内部完成：超预算 → 先摘要再 rotate，本轮**只跑**那条新会话，
# 所以是一通而不是两通。以前这里是两通，多的那通来自恒真的浅评审重派——
# 它让这条断言在没测到交接的情况下也一直绿（`calls[-1]` 恰好是重派会话）。
check("触发了交接（最后一通是交接的新会话）",
      bool(calls) and calls[-1]["fresh"] is True,
      json.dumps(calls, ensure_ascii=False)[:200])
check("交接这一通是**预算**引起的，不是浅评审重派",
      len(calls) == 1, str(len(calls)))
check("新会话沿用评审工具集", calls[-1]["toolsets"] == CAP.REVIEW_EXEC_TOOLSETS,
      calls[-1]["toolsets"])
check("新会话没有因为换人越权扩工具集",
      not (REVIEW_ONLY & set(calls[-1]["toolsets"].split(","))),
      calls[-1]["toolsets"])
check("交接后的终审仍强制 bwrap", calls[-1]["sandbox"] is True,
      str(calls[-1]))
check("交接后的复核照样出结论", v2.verdict == "pass", v2.verdict)

print("\n[D] rotate 自己也得把 toolsets 传到 S.run")
_install('DONE')
HF.rotate(role="checker", cwd=tmp, pkg=_Pkg(), store=_Store(),
          log=lambda m: None, session=("tp1", "checker:final"),
          toolsets=CAP.REVIEW_EXEC_TOOLSETS, sandbox=True)
check("rotate 透传 toolsets", calls[0]["toolsets"] == CAP.REVIEW_EXEC_TOOLSETS,
      calls[0]["toolsets"])
check("rotate 显式沙箱参数原样透传", calls[0]["sandbox"] is True,
      str(calls[0]))
_install('DONE')
HF.rotate(role="checker", cwd=tmp, pkg=_Pkg(), store=_Store(),
          log=lambda m: None)
check("rotate 不传时是 None（= 由 S.run 按角色取默认），**不是空串**",
      calls[0]["toolsets"] is None, repr(calls[0]["toolsets"]))

print("\n[E] 运维 env 覆盖不能把只读复核重新放大")
os.environ["AGENT_STACK_TOOLSETS"] = "terminal,file,code_execution"
check("生产者角色服从 env 覆盖",
      CAP.role_toolsets("executor") == "terminal,file,code_execution")
_install('{"verdict":"pass"}')
Checker(gate="final").inspect(t, store=_Store(), tracker=_Tracker(over=False),
                              log=lambda m: None)
check("inspect 不受 env 覆盖影响（可执行评审的边界是快照隔离，不是偏好）",
      calls[0]["toolsets"] == CAP.REVIEW_EXEC_TOOLSETS, calls[0]["toolsets"])
os.environ.pop("AGENT_STACK_TOOLSETS", None)

print("\n[F] 空串 toolsets 必须在**起会话之前**被拦下")
# 2026-11-04 实测：`-t ""` 不是"零工具"，是"没给"——规划会话带着 terminal
# 跑了 195k token 并改了工作区，而写它的人以为自己在要一个无工具调用。
# `hermes -t none` 又被 rc=2 拒。所以"无工具的模型调用"只能走网关。
for _bad_ts in ("", "   "):
    try:
        _REAL_RUN("executor", "提示词", tmp, toolsets=_bad_ts)
        check(f"toolsets={_bad_ts!r} 被拒", False, "居然跑下去了")
    except ValueError as exc:
        check(f"toolsets={_bad_ts!r} 当场抛 ValueError（没碰任何副作用）",
              "complete_json" in str(exc), str(exc)[:120])
_p = inspect.signature(_REAL_RUN).parameters["toolsets"]
check("None 是合法值且是默认值（按角色取默认），不会被这道校验拦住",
      _p.default is None, str(_p))

print("\n[G] 裁判答得再响，答的不是裁决就是「没跑成」")
# 2026-11-04 实测：gemini-3.8-flash 连续两轮（12:31 / 15:05，同一条被续的会话）
# 回了一段 `<audio controls src="https://www.openai.fm/api/generate?input=…">`
# ——把整段提示词百分号编码后塞进一个音频标签，59k 字，里面没有裁决。
# 那时候 `to_verdict` 原样收下 `verdict="error"` 而 `infra` 是 `raw.get("infra")`
# → False，于是"没判成"被当成"判了不合格"：烧掉一轮 `final_rounds`，把汇总者
# 打回去修一个不存在的缺陷。归类规则只许住在一个地方：dict → Verdict 的必经点。
from agent_stack.agents.checker import to_verdict      # noqa: E402
from agent_stack.contracts import VERDICTS, VerdictKind  # noqa: E402
from agent_stack.ops import checker as GATE            # noqa: E402

check("error ⇒ infra（不必调用方记得打这个标记）",
      to_verdict({"verdict": "error"}).infra is True)
check("认不出来的裁决词 = error + infra，不是「判不过」",
      to_verdict({"verdict": "approved"}).verdict == VerdictKind.ERROR.value
      and to_verdict({"verdict": "approved"}).infra is True)
check("空裁决同样归 infra（模型答了但没答判断）",
      to_verdict({"verdict": ""}).infra is True)
check("闸门词汇 accept/revise/abandon 仍照判（没被误伤）",
      to_verdict({"verdict": "accept"}).infra is False
      and to_verdict({"verdict": "revise"}).infra is False
      and to_verdict({"verdict": "revise"}).passed is False)
check("两条入口的归类一致：normalize 与 to_verdict 不许各判各的",
      GATE.normalize({"verdict": "approved"})["infra"] is True
      and to_verdict({"verdict": "approved"}).infra is True
      and "accept" in VERDICTS)

_logs: list[str] = []
_install('<audio controls src="https://www.openai.fm/api/generate?input=%23…">')
v3, raw3 = Checker(gate="final").inspect(t, store=_Store(),
                                         tracker=_Tracker(over=False),
                                         log=_logs.append)
check("会话答了但没答裁决 → verdict=error",
      v3.verdict == VerdictKind.ERROR.value, v3.verdict)
check("→ infra=True（不许下游把它当成产物的错）", v3.infra is True)
check("原文开头进了日志（只写「没判成」下次照样查不出为什么）",
      any("<audio" in m for m in _logs), str(_logs)[:160])
check("reasons 里也带着这段原文（账本里能回放）",
      any("<audio" in x for x in v3.reasons), str(v3.reasons)[:160])

print("\n[H] 终审可以点名不续旧会话（坏记忆不传染）")
_install('{"verdict":"pass"}')
Checker(gate="final").inspect(t, store=_Store(), tracker=_Tracker(over=False),
                              log=lambda m: None)
check("不带 fresh_reason 时照常续会话", calls[0]["fresh"] is False,
      str(calls[0]))
_install('{"verdict":"pass"}')
Checker(gate="final").inspect(t, store=_Store(), tracker=_Tracker(over=False),
                              log=lambda m: None,
                              fresh_reason="上一轮的坏回答还在这条会话里")
check("给了 fresh_reason → 起的是新会话", calls[0]["fresh"] is True,
      str(calls[0]))
check("换人不换权限：新会话仍是评审集（不越权）",
      calls[0]["toolsets"] == CAP.REVIEW_EXEC_TOOLSETS, calls[0]["toolsets"])


print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
