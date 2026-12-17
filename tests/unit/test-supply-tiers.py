#!/usr/bin/env python3
"""供给档位与失败分类的行为测试（2026-11-15 口径：只有终审强制高 rank）。

  [T1] GATE_POLICY 档位：中段与 life 下限 36、终审保持 44
  [T2] tier 偏好：plan/review 中档优先；终审与空 kind 保持能力序
  [T3] tier 偏好：闸门限带（全中带/全高带）时是稳定重排（顺序不变）
  [T4] fail()：404 首败长冻 ≥4h；502 首败仍走 45s 阶梯（不抖时）

全程离线：tmp home，假模型名不碰真表。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test-supply-tiers：需要 fcntl。真判定在设备上跑。")
    sys.exit(0)

tmp = Path(tempfile.mkdtemp(prefix="supply-tiers-"))
os.environ["HOME"] = str(tmp)
os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
(tmp / "topics").mkdir()
(tmp / "life").mkdir()

from agent_stack.gateways.model import policy as P  # noqa: E402
from agent_stack.ops import checker as CK  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


def _rows(*scores):
    return [{"model": f"m-{s}", "provider": "gateway", "score": float(s),
             "group": f"g-{s}"} for s in scores]


try:
    # ── [T1] GATE_POLICY 档位 ────────────────────────────────────
    print("\n[T1] 闸门档位（只有终审强制高 rank）")
    for g in ("discovery", "plan", "execute", "assembly", "life"):
        check(f"{g} 下限 36", CK.GATE_POLICY[g]["min"] == 36.0,
              str(CK.GATE_POLICY[g]))
        check(f"{g} 上限 43（不吃终审池）", CK.GATE_POLICY[g]["max"] == 43.0,
              str(CK.GATE_POLICY[g]))
    check("终审下限保持 44", CK.GATE_POLICY["final"]["min"] == 44.0,
          str(CK.GATE_POLICY["final"]))

    # ── [T2] tier 偏好按 kind ────────────────────────────────────
    print("\n[T2] tier 偏好：plan/review 中档优先，终审/空 kind 能力序")
    rows = _rows(50, 40, 30)
    mid = [r["model"] for r in P._by_tier_preference(_rows(*[50, 40, 30]),
                                                     "plan", "normal")]
    check("plan 中档优先", mid == ["m-40", "m-50", "m-30"], str(mid))
    mid = [r["model"] for r in P._by_tier_preference(_rows(50, 40, 30),
                                                     "review", "normal")]
    check("review 中档优先", mid == ["m-40", "m-50", "m-30"], str(mid))
    cap = [r["model"] for r in P._by_tier_preference(_rows(50, 40, 30),
                                                     "final", "normal")]
    check("终审保持能力序", cap == ["m-50", "m-40", "m-30"], str(cap))
    cap = [r["model"] for r in P._by_tier_preference(_rows(50, 40, 30),
                                                     "", "normal")]
    check("空 kind 保持能力序（自检/测试口径）",
          cap == ["m-50", "m-40", "m-30"], str(cap))

    # ── [T3] 限带重排是稳定无操作 ────────────────────────────────
    print("\n[T3] 闸门限带 → 稳定重排（裁判顺序不变）")
    band_mid = _rows(36.5, 42.0, 39.0)          # 中段闸 [36,43] 全中带
    kept = [r["model"] for r in P._by_tier_preference(band_mid, "review",
                                                      "normal")]
    check("中带全部 band0 → 原序",
          kept == ["m-36.5", "m-42.0", "m-39.0"], str(kept))
    band_hi = _rows(44.0, 51.0, 47.5)           # 终审闸 [44,100] 全高带
    kept = [r["model"] for r in P._by_tier_preference(band_hi, "review",
                                                      "normal")]
    check("高带全部 band2 → 原序",
          kept == ["m-44.0", "m-51.0", "m-47.5"], str(kept))

    # ── [T4] fail() 分类冷却 ─────────────────────────────────────
    print("\n[T4] fail() 失败分类冷却")
    m404 = "tier-test-404-model"
    w = P.fail(m404, provider="gateway", reason="ERR HTTP 404: not found")
    check("404 首败长冻 ≥4h", w >= 14400, str(w))
    check("cooling_left 看得见冷却", P.cooling_left(m404) >= 14400 - 5,
          str(P.cooling_left(m404)))
    P.ok(m404, provider="gateway")
    check("ok() 后 cooling_left 归零", P.cooling_left(m404) == 0.0,
          str(P.cooling_left(m404)))
    m502 = "tier-test-502-model"
    w = P.fail(m502, provider="gateway", reason="ERR HTTP 502: bad gateway")
    check("502 首败仍走短阶梯（<1h）", 0 < w < 3600, str(w))
    P.ok(m502, provider="gateway")

finally:
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n通过 {_ok}，失败 {len(_bad)}")
if _bad:
    print("失败项：" + "；".join(_bad))
    sys.exit(1)
