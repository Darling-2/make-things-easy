#!/usr/bin/env python3
"""会话级模型故障转移 —— 上游说"不给"，就换一家再问一次。

为什么单独钉一个文件
--------------------
2026-11-04 17:10 的一次真实探索会话：`qwen-3.8-27b` 走 llmhub，三次重试
全是 `rate-limited`，403 秒后 rc=2 交白卷。而同一时刻 `gemini-3.6-flash`
与 `nemotron` 都是活的——系统有可用模型，却因为"这个角色亲和这个模型"
把整轮判死。这不是额度问题，是**没有换人**。

这个文件钉七件事：
  [A] 429 / rate-limited 才换；普通失败（rc≠0 但输出不是上游措辞）不换
  [B] 换的时候排除**原模型家族**（同家族换名不换病）
  [C] 新会话而不是续旧会话（旧会话绑的是那张欠费卡）
  [D] 命令行里带 `-m 新模型 --provider 新供应商`
  [E] 只换一次：第二个人也失败就如实返回，不无限重试
  [F] rc=0 整段音频标签：当坏回答换家族；仍坏就 rc=1，不伪装成功
  [G] rc=0 上游 canned 消费版垃圾：与 [F] 同一口径；正常回答不误判
全程注入假 runner / 假 llm，不启动 hermes、不连网关。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import session as S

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
                exclude_family="", **kw):   # kw：kind 等（供给层按 kind 压位）
        self.acquired.append({"exclude": exclude_family, "affinity": affinity})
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


def run_case(outputs):
    calls.clear()
    llm = FakeLLM()
    S.set_llm(llm, FakeProvs())
    S.set_runner(make_runner(outputs))
    try:
        # 预算给足：换人只在"剩下的时间还够跑一次"时发生（<60s 就不换，
        # 免得把一个已经快超时的会话再拖一轮）。
        r = S.run("executor", "做一件事", ROOT, timeout=120,
                  difficulty="normal", session=None)
    finally:
        S.set_runner(None)
        S.set_llm(None)
    return r, llm


print("\n[A] 只有上游措辞才换人")
r, llm = run_case([(2, "llmhub rate-limited every one of 3 attempts"),
                   (0, "DONE")])
check("发生了换模型", len(llm.acquired) >= 2, str(llm.acquired))
check("无会话槽的调用不写全局角色亲和",
      llm.acquired[0]["affinity"] == "", str(llm.acquired[0]))
check("第一次报错被记到原模型头上", llm.failures == ["model-a"], str(llm.failures))
check("最终成功", r.rc == 0 and r.model == "model-b", f"{r.rc}/{r.model}")

r, llm = run_case([(2, "syntax error in my own script"), (0, "DONE")])
check("普通失败不换模型（不把产物的错记到上游）",
      len(llm.acquired) == 1 and r.rc == 2, f"{len(llm.acquired)}/{r.rc}")

print("\n[B] 排除的是家族，不是名字")
r, llm = run_case([(2, "429 too many requests"), (0, "DONE")])
check("第二次 acquire 带了 exclude_family=fam-a",
      llm.acquired[1]["exclude"] == "fam-a", str(llm.acquired))

print("\n[C] 新会话而不是续旧会话")
r, llm = run_case([(2, "503 service unavailable"), (0, "DONE")])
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
r, llm = run_case([(2, "429 rate-limited"), (2, "429 rate-limited")])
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

print("\n[G] 上游 canned 消费版垃圾：与音频垃圾同一口径（换家族；仍坏就 rc=1）")
CANNED = ("Your request was not processed. Copilot moved to a new app. "
          "Please install the new Copilot app to continue.")
r, llm = run_case([(0, CANNED), (0, "DONE")])
check("canned 垃圾也换模型（rc=0 不当成功）", len(llm.acquired) >= 2,
      str(llm.acquired))
check("canned 垃圾记在原模型头上", llm.failures == ["model-a"], str(llm.failures))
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

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
