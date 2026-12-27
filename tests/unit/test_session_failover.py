#!/usr/bin/env python3
"""会话级模型故障策略 —— 429 先等后重试，硬失败才换一家。

为什么单独钉一个文件
--------------------
2026-11-04 的探索会话：`qwen-3.8-27b` 走 llmhub，三次重试全是
`rate-limited`，403 秒后 rc=2 交白卷——当时的策略是"上游说不行就换人"。
但 2026-12-26 用户口径变了：**临时 429 换供应商/换模型会重放整段上下文，
代价比等一等大**；而真无响应（timeout/deadline）又没被认出来，从不冷却。

本文件钉八件事：
  [A] 429/rate-limited：同一模型等一等重试，不换供应商、不上报失败；
  [A2] 重试用尽才换：最多一次切换，且排除原家族；
  [A3] 普通任务失败（rc≠0、非上游措辞）：不换模型、不记模型失败；
  [B] 非限流的硬上游失败（503/超时）：记一次失败并换家族；
  [C] 换的时候新会话、不 `--resume`；
  [D] 命令行里带 `-m 新模型 --provider 新供应商`；
  [E] 只换一次：第二个人也失败就如实返回，不无限重试；
  [F/G] rc=0 垃圾回答（音频标签/canned 文案）：当坏回答换家族；
  [H] 软亲和：外部供给在线时 `hold=False`（空闲不占锁）。
全程注入假 runner / 假 llm，不启动 hermes、不连网关。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ["AGENT_STACK_MODEL_RATE_WAIT_S"] = "0"
os.environ["AGENT_STACK_MODEL_RATE_RETRIES"] = "2"
os.environ["AGENT_STACK_MODEL_SOFT_AFFINITY"] = "0"

from agent_stack.agents import session as S  # noqa: E402
from agent_stack.agents import drivers as _DRIVERS  # noqa: E402

# 整个脚本假定出厂默认配置（default=cli，会话走模型层 + set_runner 的假 runner）。
# 本机 config/agents.json（不入库）会把默认壳换成外部 CLI，绕过模型层；
# 显式把驱动配置指到不存在的路径，结果不随开发机配置红/绿。
_DRIVERS._config_path = lambda: Path(__file__).resolve().parent / "_no_such_agents.json"
_DRIVERS._CACHE = None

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


class FakeProvs:
    def hermes_provider_of(self, model: str) -> str:
        return {"model-a": "prov-a", "model-b": "prov-b"}.get(model, "")

    def family(self, model: str) -> str:
        return {"model-a": "fam-a", "model-b": "fam-b"}.get(model, "")

    def hermes_env(self) -> dict:
        return {}


class FakeLLM:
    """第一次给 model-a，被排除后给 model-b。"""

    def __init__(self):
        self.acquired: list[dict] = []
        self.failures: list[str] = []
        self.released: list[str] = []

    def acquire(self, key, *, difficulty="", affinity="", hermes_only=False,
                exclude_family="", **kw):   # kw：kind / hold 等
        self.acquired.append({"exclude": exclude_family, "affinity": affinity,
                              "hold": kw.get("hold", True)})
        if exclude_family == "fam-a":
            return {"model": "model-b"}
        return {"model": "model-a"}

    def report_failure(self, model, kind, why):
        self.failures.append(model)

    def release(self, key):
        self.released.append(key)

    def renew(self, key):
        return True

    class policy:
        HOLD_HEARTBEAT = 30


calls: list[list[str]] = []


def make_runner(outputs):
    it = iter(outputs)

    def _run(cmd, cwd, env, timeout=0, since=None, session_id=""):
        calls.append(list(cmd))
        return next(it)

    return _run


def run_case(outputs, *, soft: str = "0"):
    calls.clear()
    llm = FakeLLM()
    os.environ["AGENT_STACK_MODEL_SOFT_AFFINITY"] = soft
    S.set_llm(llm, FakeProvs())
    S.set_runner(make_runner(outputs))
    try:
        # 预算给足：换人只在"剩下的时间还够跑一次"时发生（<60s 就不换）。
        r = S.run("executor", "做一件事", ROOT, timeout=120,
                  difficulty="normal", session=None)
    finally:
        S.set_runner(None)
        S.set_llm(None)
    return r, llm


print("\n[A] 429：同模型等一等重试，不换供应商")
r, llm = run_case([(2, "llmhub rate-limited every one of 3 attempts"),
                   (0, "DONE")])
check("成功完成", r.rc == 0 and r.model == "model-a", f"{r.rc}/{r.model}")
check("只 acquire 了一次（没换模型）", len(llm.acquired) == 1,
      str(llm.acquired))
check("429 不记到模型头上", llm.failures == [], str(llm.failures))
check("同模型重试了一次（共 2 次调用）", len(calls) == 2, str(len(calls)))
check("无会话槽的调用不写全局角色亲和",
      llm.acquired[0]["affinity"] == "", str(llm.acquired[0]))

print("\n[A2] 重试用尽 → 最多换一次，且排除原家族")
r, llm = run_case([(2, "429 rate-limited"), (2, "429 rate-limited"),
                   (2, "429 rate-limited"), (0, "DONE")])
check("限流 2 次重试后换模型成功", r.rc == 0 and r.model == "model-b",
      f"{r.rc}/{r.model}")
check("第二次 acquire 带 exclude_family=fam-a",
      len(llm.acquired) == 2 and llm.acquired[1]["exclude"] == "fam-a",
      str(llm.acquired))
check("换人时才把原模型记一次失败", llm.failures == ["model-a"],
      str(llm.failures))
check("总调用数：初次 1 + 重试 2 + 换人 1 = 4", len(calls) == 4, str(len(calls)))

r, llm = run_case([(2, "syntax error in my own script"), (0, "DONE")])
check("普通失败不换模型", len(llm.acquired) == 1 and r.rc == 2,
      f"{len(llm.acquired)}/{r.rc}")
check("普通失败不记到模型头上（不冷却）", llm.failures == [],
      str(llm.failures))

print("\n[B] 硬失败（503 / 超时）换家族并记失败")
r, llm = run_case([(2, "503 service unavailable"), (0, "DONE")])
check("第二次 acquire 带了 exclude_family=fam-a",
      len(llm.acquired) == 2 and llm.acquired[1]["exclude"] == "fam-a",
      str(llm.acquired))
check("503 记到原模型头上", llm.failures == ["model-a"], str(llm.failures))

r, llm = run_case([(2, "ReadTimeout: request timed out"), (0, "DONE")])
check("真无响应（timeout）也换模型", len(llm.acquired) == 2
      and r.rc == 0 and r.model == "model-b", f"{len(llm.acquired)}/{r.rc}")
check("timeout 记到原模型头上", llm.failures == ["model-a"],
      str(llm.failures))

print("\n[C] 新会话而不是续旧会话")
calls.clear()
llm = FakeLLM()
S.set_llm(llm, FakeProvs())
S.set_runner(make_runner([(2, "503 service unavailable"), (0, "DONE")]))
try:
    S.run("executor", "做一件事", ROOT, timeout=120,
          difficulty="normal", session=None)
finally:
    S.set_runner(None)
    S.set_llm(None)
second = calls[1]
check("第二次没有 --resume", "--resume" not in second, " ".join(second[:8]))
check("第二次带完整提示词（-z 后面是角色提示）",
      "-z" in second and len(second[second.index("-z") + 1]) > 100,
      " ".join(second[:6]))

print("\n[D] 新模型带对了 provider")
check("第二次带 -m model-b", "model-b" in second, " ".join(second[:12]))
check("第二次带 --provider prov-b",
      "--provider" in second and second[second.index("--provider") + 1] == "prov-b",
      " ".join(second[:14]))

print("\n[E] 只换一次")
r, llm = run_case([(2, "503 service unavailable"), (2, "503 service unavailable")])
check("总共只起了两次会话", len(calls) == 2, str(len(calls)))
check("第二次仍失败就如实返回", r.rc == 2, str(r.rc))
check("没有第三次 acquire", len(llm.acquired) == 2, str(len(llm.acquired)))

print("\n[F] 整段音频标签：换家族重试；仍坏就如实失败")
AUDIO = ('<audio controls src="https://www.openai.fm/api/generate?input='
         'x&voice=ash"></audio>')
r, llm = run_case([(0, AUDIO), (0, "DONE")])
check("坏回答也换模型（不是把 rc=0 当成功）", len(llm.acquired) >= 2,
      str(llm.acquired))
check("坏回答记在原模型头上", llm.failures == ["model-a"], str(llm.failures))
check("换人后拿到正常回答", r.rc == 0 and r.model == "model-b",
      f"{r.rc}/{r.model}")

r, llm = run_case([(0, AUDIO), (0, AUDIO)])
check("两次都只回音频 → rc=1（不伪装成功）", r.rc == 1, str(r.rc))
check("仍然只换一次", len(calls) == 2, str(len(calls)))

r, llm = run_case([(0, "报告正文提到 <audio> 标签，但不是整段。</audio>\nDONE"),
                   (0, "DONE")])
check("正文里引用音频标签不算坏回答", len(llm.acquired) == 1 and r.rc == 0,
      f"{len(llm.acquired)}/{r.rc}")

print("\n[G] 上游 canned 消费版垃圾：与音频垃圾同一口径")
CANNED = ("Your request was not processed. Copilot moved to a new app. "
          "Please install the new Copilot app to continue.")
r, llm = run_case([(0, CANNED), (0, "DONE")])
check("canned 垃圾也换模型（rc=0 不当成功）", len(llm.acquired) >= 2,
      str(llm.acquired))
check("canned 垃圾记在原模型头上", llm.failures == ["model-a"],
      str(llm.failures))
check("换人后拿到正常回答", r.rc == 0 and r.model == "model-b",
      f"{r.rc}/{r.model}")

r, llm = run_case([(0, CANNED), (0, CANNED)])
check("两次都回 canned 垃圾 → rc=1（不伪装成功）", r.rc == 1, str(r.rc))
check("仍然只换一次", len(calls) == 2, str(len(calls)))

r, llm = run_case([(0, "DONE：脚本已写好并通过测试"), (0, "DONE")])
check("正常回答不误判为垃圾", len(llm.acquired) == 1 and r.rc == 0,
      f"{len(llm.acquired)}/{r.rc}")

r, llm = run_case([(0, "处理 python 报错：error 字样出现在正文里，但不是消费版推广文案"),
                   (0, "DONE")])
check("普通 python/error 词不误判", len(llm.acquired) == 1 and r.rc == 0,
      f"{len(llm.acquired)}/{r.rc}")

print("\n[H] 软亲和：外部供给在线时不占锁")
r, llm = run_case([(0, "DONE")], soft="1")
check("soft=1 时 hold=False（空闲不占锁）",
      llm.acquired and llm.acquired[0]["hold"] is False, str(llm.acquired))
r, llm = run_case([(0, "DONE")], soft="0")
check("soft=0 时保持旧行为 hold=True",
      llm.acquired and llm.acquired[0]["hold"] is True, str(llm.acquired))

print("\n[I] 续会话失败重跑后又遇 429：新会话同模型重试，不沿用死 resume_id")
class ResumeStore:
    root = Path(".")          # 相对根：不落转录，只走内存

    def __init__(self):
        self.recorded = []

    def get(self, topic, key):
        return "old-session-id"

    def record(self, topic, key, sid, model, note):
        self.recorded.append((topic, key, sid, model, note))

calls.clear()
llm = FakeLLM()
os.environ["AGENT_STACK_MODEL_SOFT_AFFINITY"] = "0"
S.set_llm(llm, FakeProvs())
S.set_runner(make_runner([(2, "no such session: old-session-id"),
                          (2, "429 rate-limited"),
                          (0, "DONE")]))
_store = ResumeStore()
try:
    r = S.run("executor", "做一件事", ROOT, timeout=120, difficulty="normal",
              session=("topic-r", "executor:1"), store=_store)
finally:
    S.set_runner(None)
    S.set_llm(None)
check("续会话重跑后 429 仍同模型重试成功",
      r.rc == 0 and r.model == "model-a", f"{r.rc}/{r.model}")
check("三次调用：首次 resume + 新会话重跑 + 429 重试",
      len(calls) == 3, str(len(calls)))
check("第二次起不再带 --resume（死会话 id 不沿用）",
      all("--resume" not in c for c in calls[1:]), str(calls[1][:8]))
check("429 重试仍带同一模型", "model-a" in calls[2], str(calls[2][:10]))
check("全程只 acquire 一次、不记模型失败",
      len(llm.acquired) == 1 and llm.failures == [],
      f"{len(llm.acquired)}/{llm.failures}")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
