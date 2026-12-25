#!/usr/bin/env python3
"""swarm 复用第九批：policy.fail 落账处脱敏全覆盖。

第八批只在 `report_failure` 入口脱敏，直调 `policy.fail` 的路径
（complete_json 三处、checker、dispatch 等）reason 原样进状态文件
`last_fail` 并被 status/doctor 读出。本批把脱敏收口到落账处，
钉住的语义（新闸门必须配负向测试，AGENTS.md §7.4）：
  * 直调 policy.fail：五种密钥形状都不进状态文件，last_fail 留
    [REDACTED] 痕（429 分支与阶梯分支两处写点都覆盖）；
  * 冷却信号按原文解析：cool=N / resets in / 429 行为不变；
  * 干净 reason 逐字节不变、空 reason 不炸；
  * 先脱敏后截 200 字：密钥跨边界不漏半截；
  * model/provider 标识原样做键，兄弟键同覆盖且同样脱敏；
  * report_failure 入口脱敏保留（纵深），端到端仍红。
全程临时 HOME，不碰真实账本。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

tmp = tempfile.mkdtemp(prefix="policy-redact-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_SUPPLY_JITTER"] = "0"
_rank = Path(tmp) / "model-rank.json"
_rank.write_text(json.dumps({"entries": [
    {"model": "m-sib", "provider": "prov-a", "alive": True},
    {"model": "m-sib", "provider": "prov-b", "alive": True},
]}), encoding="utf-8")
os.environ["AGENT_STACK_RANK"] = str(_rank)

# 假密钥动态构造（形状命中 obslog 脱敏模式，非真实凭据；字面量会
# 触发 privacy-scan）。
FAKE_SK = "sk-" + "a1" * 12
FAKE_GH = "ghp_" + "b2" * 12
FAKE_KV = "api_key=" + "c3" * 8
FAKE_BEARER = "Authorization: Bearer " + "d4" * 8
FAKE_PEM = ("-----BEGIN " + "PRIVATE KEY-----\n" + "e5" * 16
            + "\n-----END " + "PRIVATE KEY-----")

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


from agent_stack.gateways.model import policy  # noqa: E402

STATE = Path(tmp) / ".hermes" / "state" / "model-policy.json"


def _entries() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")).get("entries") or {}


def _last_fail(model: str, provider: str = "gateway") -> str:
    rec = _entries().get(policy.key_of(model, provider)) or {}
    return str(rec.get("last_fail") or "")


print("\n[直调 policy.fail：五种密钥形状不进账本]")
for i, (label, secret) in enumerate([
        ("sk-", FAKE_SK), ("ghp_", FAKE_GH), ("api_key=", FAKE_KV),
        ("bearer", FAKE_BEARER), ("私钥块", FAKE_PEM)]):
    model = f"m-direct-{i}"
    policy.fail(model, "gateway", f"upstream 502 body: {secret} tail")
    got = _last_fail(model)
    check(f"直调脱敏 {label} 形状", secret not in got
          and secret.split("=")[-1].split()[-1] not in got, got)
    check(f"直调脱敏 {label} 留 [REDACTED] 痕", "[REDACTED]" in got, got)
check("状态文件全文无任一假密钥",
      all(s not in STATE.read_text(encoding="utf-8")
          for s in (FAKE_SK, FAKE_GH, "c3" * 8, "d4" * 8, "e5" * 16)))

print("\n[冷却信号按原文解析，行为不变]")
wait = policy.fail("m-cool", "gateway", f"429 cool=600 {FAKE_SK}")
check("cool=N 精确冷却不变", wait == 600, str(wait))
got = _last_fail("m-cool")
check("cool 信号留在 last_fail 且密钥已脱敏",
      "cool=600" in got and FAKE_SK not in got, got)

wait = policy.fail("m-reset", "gateway",
                   f"usage limit resets in ~6 min {FAKE_GH}")
check("resets in 解析不变（6min=360s）", wait == 360, str(wait))
check("resets 分支 last_fail 脱敏", FAKE_GH not in _last_fail("m-reset"),
      _last_fail("m-reset"))

wait = policy.fail("m-429", "gateway", f"HTTP 429 too many {FAKE_KV}")
check("429 自适应分支冷却在档内", 0 < wait <= 120, str(wait))
got = _last_fail("m-429")
check("429 分支写点同样脱敏", "c3" * 8 not in got and "[REDACTED]" in got,
      got)

print("\n[干净/空 reason 与截断边界]")
clean = "HTTP 502 bad gateway from upstream"
policy.fail("m-clean", "gateway", clean)
check("干净 reason 逐字节不变", _last_fail("m-clean") == clean,
      _last_fail("m-clean"))
policy.fail("m-empty", "gateway", "")
check("空 reason 落空串不炸", _last_fail("m-empty") == "")

long_reason = "x" * 190 + " " + FAKE_KV + " " + "y" * 100
policy.fail("m-long", "gateway", long_reason)
got = _last_fail("m-long")
check("先脱敏后截断：跨 200 字边界不漏半截",
      "c3" * 8 not in got and len(got) <= 200, got)

print("\n[标识原样做键 + 兄弟键同覆盖同脱敏]")
policy.fail("m-sib", "prov-a", f"boom {FAKE_SK}")
ents = _entries()
check("主条目与兄弟条目都落账",
      policy.key_of("m-sib", "prov-a") in ents
      and policy.key_of("m-sib", "prov-b") in ents, str(sorted(ents)))
check("兄弟条目 last_fail 同样脱敏",
      FAKE_SK not in _last_fail("m-sib", "prov-b")
      and "[REDACTED]" in _last_fail("m-sib", "prov-b"),
      _last_fail("m-sib", "prov-b"))

print("\n[report_failure 入口纵深脱敏端到端]")
import agent_stack.gateways.model as LLM  # noqa: E402

wait = LLM.report_failure("m-report", "gateway", f"cool=300 {FAKE_BEARER}")
check("report_failure 冷却不变", wait == 300, str(wait))
got = _last_fail("m-report")
check("report_failure 落账无密钥且留痕",
      "d4" * 8 not in got and "[REDACTED]" in got, got)

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
