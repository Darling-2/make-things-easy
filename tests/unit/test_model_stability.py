#!/usr/bin/env python3
"""模型供给稳定性（`policy.fail` / `policy.ok` / `probe.state_of`）的行为测试。

2026-12-26 的第一批稳定性修复此前只有手工验证，没有回归钉住。本文件钉住：

  [A] 429 不累加 `fails`（连续失败只留给真故障），单独累加 `rate_fails`；
      亲和排除条件（fails≥3）不会因为几次限流就被触发；
  [B] 上游给的等待时间精确生效（`cool=N` / Retry-After / resets in），
      不被自适应间距或抖动覆盖；
  [C] 连续 3 次真无响应（超时/无首 token）才升级长冷却，单次不误杀；
  [D] `ok()` 成功一次清掉 fails / rate_fails / cooldown；
  [E] 非 429 失败把 `rate_fails` 归零；
  [F] 共享池（scope=shared）的 429 连坐同 provider 活模型；按模型计费的
      平台（默认 scope=model）不连坐；
  [G] `probe.state_of`：BUSY 默认 TTL=300，显式 ttl 不被覆盖，
      OK/GONE 仍按 DEFAULT_TTL=1800。

不联网、不花 token；状态文件全部落在临时目录。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ["AGENT_STACK_SUPPLY_JITTER"] = "0"

from _fixtures import offline_model_config  # noqa: E402

offline_model_config()

from agent_stack.gateways.model import policy as P  # noqa: E402
from agent_stack.gateways.model import probe  # noqa: E402
from agent_stack.gateways.model import rateplan as RP  # noqa: E402
from agent_stack.ports import JsonState  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:  # noqa: dup（单测脚本独立运行的断言计数器，刻意同形）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = Path(tempfile.mkdtemp(prefix="model-stability-"))
P._state_path = lambda: tmp / "model-policy.json"
P._lock_path = lambda: tmp / "model-policy.lock"
_probe_store = JsonState(tmp / "probe")
probe._store = lambda: _probe_store
probe._CACHE = None


def rec_of(model: str, provider: str) -> dict:
    return ((P._read().get("entries") or {})
            .get(P.key_of(model, provider)) or {})


print("\n[A] 429：不累加 fails，只累加 rate_fails")
w1 = P.fail("m429", "nvidia", "HTTP 429 cool=17: too many requests")
r = rec_of("m429", "nvidia")
check("cool=17 精确生效", w1 == 17, str(w1))
check("fails 保持 0（限流不是连续故障）", int(r.get("fails") or 0) == 0,
      str(r.get("fails")))
check("rate_fails 累加到 1", int(r.get("rate_fails") or 0) == 1,
      str(r.get("rate_fails")))
P.fail("m429", "nvidia", "HTTP 429 cool=17: too many requests")
P.fail("m429", "nvidia", "HTTP 429 cool=17: too many requests")
r = rec_of("m429", "nvidia")
check("三次 429 后 fails 仍为 0（亲和不会被限流排除）",
      int(r.get("fails") or 0) == 0, str(r.get("fails")))
check("三次 429 后 rate_fails == 3", int(r.get("rate_fails") or 0) == 3,
      str(r.get("rate_fails")))

print("\n[B] 上游给的等待时间精确优先")
w = P.fail("mra", "nvidia", "HTTP 429 retry-after: 7: slow down")
check("Retry-After: 7 → 7s", w == 7, str(w))
w = P.fail("mreset", "nvidia", "its usage limit resets in ~6 min")
check("resets in 6 min → 360s", w == 360, str(w))
w = P.fail("mrate", "nvidia", "HTTP 429: too many requests")
check("429 无精确值 → 自适应间距（15~120s，退 45s）", 15 <= w <= 120,
      str(w))

print("\n[C] 真无响应：一次不误杀，连续 3 次升级")
w1 = P.fail("mto", "nvidia", "ReadTimeout: request timed out")
r1 = rec_of("mto", "nvidia")
check("第一次超时只走普通短冷却（<300s）", 0 < w1 < 300, str(w1))
check("第一次超时 fails=1", int(r1.get("fails") or 0) == 1,
      str(r1.get("fails")))
w2 = P.fail("mto", "nvidia", "ReadTimeout: request timed out")
w3 = P.fail("mto", "nvidia", "upstream returned no first token")
check("第三次超时冷却 ≥300s（300*(n-2) 起）", w3 >= 300, str(w3))
check("冷却随连败递增（w3 > w2 > w1）", w3 > w2 > w1,
      f"{w1}/{w2}/{w3}")

print("\n[D] ok() 清零")
P.ok("m429", "nvidia")
r = rec_of("m429", "nvidia")
check("ok 清 fails", int(r.get("fails") or 0) == 0, str(r.get("fails")))
check("ok 清 rate_fails", int(r.get("rate_fails") or 0) == 0,
      str(r.get("rate_fails")))
check("ok 清 cooldown_until", float(r.get("cooldown_until") or 0) == 0.0,
      str(r.get("cooldown_until")))

print("\n[E] 非 429 失败把 rate_fails 归零")
P.fail("mmix", "nvidia", "HTTP 429 cool=20: x")
check("先记一次限流", int(rec_of("mmix", "nvidia").get("rate_fails") or 0) == 1)
P.fail("mmix", "nvidia", "HTTP 503 service unavailable")
r = rec_of("mmix", "nvidia")
check("随后真故障：fails=1 且 rate_fails 归零",
      int(r.get("fails") or 0) == 1 and int(r.get("rate_fails") or 0) == 0,
      f"fails={r.get('fails')} rate_fails={r.get('rate_fails')}")

print("\n[E2] 上下文超长：不冷却模型（该压缩输入）")
w = P.fail("mctx", "nvidia",
           "context_length_exceeded: maximum context length is 128000")
check("CONTEXT_OVERFLOW 不写冷却（返回 0）",
      w == 0 and P.cooling_left("mctx", "nvidia") == 0,
      f"w={w} left={P.cooling_left('mctx', 'nvidia')}")
check("也没有累加 fails", int(rec_of("mctx", "nvidia").get("fails") or 0) == 0,
      str(rec_of("mctx", "nvidia")))

print("\n[F] 429 连坐范围：shared 才连坐，model 不连坐")
_real_scope = RP.scope_of
# 连坐只对排序表里同 provider 的活条目生效：从真实排序表里取两个。
_same_prov: dict[str, list[str]] = {}
for _e in P.entries():
    if _e.get("alive", True):
        _same_prov.setdefault(str(_e.get("provider") or "gateway"), []).append(
            str(_e.get("model") or ""))
_pool_prov, _pool_models = next(
    (k, [m for m in dict.fromkeys(v) if m])
    for k, v in _same_prov.items() if len(set(v)) >= 2)
_a, _b = _pool_models[0], _pool_models[1]
try:
    RP.scope_of = lambda provider: "shared"
    P.fail(_a, _pool_prov, "HTTP 429 cool=30: pool full")
    check("shared 池：同 provider 的另一个模型也被冷却",
          P.cooling_left(_b, _pool_prov) > 0,
          f"{_pool_prov}/{_b} → {P.cooling_left(_b, _pool_prov)}")
    RP.scope_of = lambda provider: "model"
    P._write({"entries": {}, "holds": {}, "affinity": {}})
    P.fail(_a, _pool_prov, "HTTP 429 cool=30: model limit")
    check("model 口径：只冷自己，不连坐同 provider 其他模型",
          P.cooling_left(_a, _pool_prov) > 0
          and P.cooling_left(_b, _pool_prov) == 0,
          f"{P.cooling_left(_a, _pool_prov)}/"
          f"{P.cooling_left(_b, _pool_prov)}")
finally:
    RP.scope_of = _real_scope

print("\n[G] probe.state_of：BUSY 短 TTL，其余仍 1800s")
now = time.time()
_probe_store.write(probe.SNAPSHOT, {
    "results": {
        "nvidia::mbusy-old": {"state": "busy", "at": now - 600},
        "nvidia::mbusy-new": {"state": "busy", "at": now - 100},
        "nvidia::mok-old": {"state": "ok", "at": now - 600},
        "nvidia::mgone-old": {"state": "gone", "at": now - 600},
    },
    "updated": int(now),
})
probe._CACHE = None
check("BUSY 600s 前 → 已过期（TTL=300）",
      probe.state_of("mbusy-old", "nvidia") == "",
      probe.state_of("mbusy-old", "nvidia"))
check("BUSY 100s 前 → 仍有效",
      probe.state_of("mbusy-new", "nvidia") == "busy",
      probe.state_of("mbusy-new", "nvidia"))
check("OK 600s 前 → 仍有效（TTL=1800）",
      probe.state_of("mok-old", "nvidia") == "ok",
      probe.state_of("mok-old", "nvidia"))
check("GONE 600s 前 → 仍有效（TTL=1800）",
      probe.state_of("mgone-old", "nvidia") == "gone",
      probe.state_of("mgone-old", "nvidia"))
check("显式 ttl 覆盖 BUSY 默认值（ttl=1800 时旧快照仍有效）",
      probe.state_of("mbusy-old", "nvidia", ttl=1800) == "busy",
      probe.state_of("mbusy-old", "nvidia", ttl=1800))
check("显式 ttl 覆盖 OK 默认值（ttl=60 时 600s 前过期）",
      probe.state_of("mok-old", "nvidia", ttl=60) == "",
      probe.state_of("mok-old", "nvidia", ttl=60))

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
