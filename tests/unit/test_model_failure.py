#!/usr/bin/env python3
"""模型失败证据分类（`gateways/model/failure.py`）的行为测试。

钉住四件事：
  [A] 同一个 429 的三种写法都归 RATE_LIMITED，并解析上游给的等待秒数；
  [B] 真无响应（timeout/deadline）归 UNRESPONSIVE，不能落成 UNKNOWN；
  [C] 鉴权/下线/额度各自归位，且 UNKNOWN 不得算到模型头上；
  [D] 带价的 402 与分钟级限流不能互相误判。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.model import failure as F  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):  # noqa: dup（单测脚本独立运行的断言计数器，刻意同形）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


print("\n[A] 429 / 限流")
e = F.classify("HTTP 429 Too Many Requests")
check("429 → RATE_LIMITED", e.kind == F.RATE_LIMITED, e)
check("429 不是 hard（不该直接判死）", e.transient and not e.hard, e)
check("429 是供给失败", e.supply_failure, e)

e = F.classify("llmhub rate-limited every one of 3 attempts")
check("rate-limited 措辞 → RATE_LIMITED", e.kind == F.RATE_LIMITED, e)

e = F.classify("HTTP 429: retry-after: 7")
check("Retry-After 秒数被解析", e.retry_after_s == 7, e.retry_after_s)

e = F.classify("its usage limit resets in ~6 min")
check("resets in 6 min → 360 秒", e.retry_after_s == 360, e.retry_after_s)

e = F.classify("RATE_LIMITED cool=12 ...")
check("cool=N 保留精确秒数", e.retry_after_s == 12, e.retry_after_s)

e = F.classify("please try again in 30 seconds")
check("try again in 30 seconds → 30 秒", e.retry_after_s == 30, e.retry_after_s)

print("\n[B] 真无响应")
for text in ("ReadTimeout: request timed out",
             "context deadline exceeded",
             "upstream returned no first token",
             "HTTP 504 gateway timeout"):
    e = F.classify(text)
    check(f"无响应措辞 → UNRESPONSIVE：{text[:28]}", e.kind == F.UNRESPONSIVE, e)
check("408 也归 UNRESPONSIVE", F.classify("HTTP 408").kind == F.UNRESPONSIVE)
check("无响应的 transient=True", F.classify("timed out").transient)

print("\n[C] 硬失败 / 不误伤")
check("401 → AUTH", F.classify("HTTP 401 unauthorized").kind == F.AUTH)
check("invalid api key → AUTH", F.classify("invalid api key").kind == F.AUTH)
check("404 → GONE", F.classify("HTTP 404 model not found").kind == F.GONE)
check("402 → QUOTA", F.classify("HTTP 402 payment required").kind == F.QUOTA)
e = F.classify("insufficient_quota: you exceeded your quota")
check("insufficient_quota → QUOTA", e.kind == F.QUOTA and e.hard, e)
check("503 → OVERLOADED",
      F.classify("HTTP 503 service unavailable").kind == F.OVERLOADED)
check("connection refused → TRANSPORT",
      F.classify("dial tcp: connection refused").kind == F.TRANSPORT)

e = F.classify("syntax error in my own script")
check("普通任务报错 → UNKNOWN", e.kind == F.UNKNOWN, e)
check("UNKNOWN 不算供给失败", not e.supply_failure, e)
check("空串 → UNKNOWN", F.classify("").kind == F.UNKNOWN)

e = F.classify("rc=0 但整段音频标签", garbage=True)
check("garbage=True → GARBAGE", e.kind == F.GARBAGE and e.hard, e)

print("\n[D] 易混场景")
e = F.classify("429: too many requests, but your account has no credit")
check("带钱的 429：先按限流（短等），不误判成永久欠费",
      e.kind == F.RATE_LIMITED, e)
e = F.classify("HTTP 403: usage limit reached")
check("403 + usage limit → QUOTA（不是凭据坏）", e.kind == F.QUOTA, e)
e = F.classify("HTTP 403 forbidden")
check("纯 403 → AUTH", e.kind == F.AUTH, e)

print("\n[E] 四动作恢复提示（Hermes ClassifiedError 语义，只用于本地直连保底）")
e = F.classify("HTTP 429 Too Many Requests")
check("429：可重试，不立刻换模型/不转凭证",
      e.retryable and not e.should_fallback
      and not e.should_rotate_credential and not e.should_compress,
      str(e.recovery))
e = F.classify("HTTP 503 service unavailable")
check("503：可重试", e.retryable and not e.should_fallback, str(e.recovery))
e = F.classify("ReadTimeout: request timed out")
check("超时：可重试", e.retryable, str(e.recovery))
e = F.classify("insufficient_quota: you exceeded your quota")
check("额度尽：不重试、建议转凭证+换模型",
      not e.retryable and e.should_rotate_credential and e.should_fallback,
      str(e.recovery))
e = F.classify("HTTP 401 invalid api key")
check("鉴权坏：不重试、建议转凭证+换模型",
      not e.retryable and e.should_rotate_credential and e.should_fallback,
      str(e.recovery))
e = F.classify("HTTP 404 model not found")
check("模型下线：不重试、换模型（不转凭证）",
      not e.retryable and e.should_fallback
      and not e.should_rotate_credential, str(e.recovery))
e = F.classify("rc=0 但整段音频标签", garbage=True)
check("垃圾回答：换模型", e.should_fallback and not e.retryable, str(e.recovery))
e = F.classify("syntax error in my own script")
check("UNKNOWN：四个动作全 False（不误触发重试/换模型/压缩）",
      e.recovery == {"retryable": False, "should_compress": False,
                     "should_rotate_credential": False,
                     "should_fallback": False}, str(e.recovery))

print("\n[F] 上下文超长：该压缩，不算模型故障")
for text in ("context_length_exceeded: maximum context length is 128000",
             "HTTP 413 payload too large",
             "the prompt is too long for this model",
             "请求超出上下文窗口"):
    e = F.classify(text)
    check(f"上下文超长 → CONTEXT_OVERFLOW：{text[:26]}",
          e.kind == F.CONTEXT_OVERFLOW and e.should_compress
          and not e.retryable and not e.should_fallback, str(e))
    check(f"上下文超长不算供给失败：{text[:26]}", not e.supply_failure, e)
e = F.classify("context deadline exceeded")
check("context deadline 仍是 UNRESPONSIVE（不被上下文超长误判）",
      e.kind == F.UNRESPONSIVE, e)
check("as_meta 带四动作标志",
      F.classify("HTTP 429").as_meta().get("retryable") is True
      and "should_fallback" in F.classify("HTTP 429").as_meta(),
      str(F.classify("HTTP 429").as_meta()))

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
