#!/usr/bin/env python3
"""金丝雀门控的判定语义：抖动不算退化，真退化必须挡住。

为什么单独测这一条：这道门是"自改能不能落地"的最后一关，而它的失败
**不会让任何别的测试变红**——它只是安静地把一个通过的改动回滚掉。
实测 2026-11-02 04:08：一次 `verdict=pass conf=0.95` 的改动被判
「金丝雀退化：invariants（rc=1）」回滚，而把同一个文件放回去单独跑
15 次全过、`canary check` 也 8/8 过——那次 rc=1 是抖动（那轮 canary
用了 19s，平时 5.5s，明显被别的进程挤着）。

两个方向都要测：
  ① 抖动（第一次失败、重跑通过）→ 必须判通过，否则好改动被白白丢掉；
  ② 真退化（两次都失败）→ 必须挡住，否则这道门等于不存在。
只测 ① 会把门改成"永远放行"，只测 ② 等于没修。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))

import canary as C  # noqa: E402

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


def row(tid: str, ok: bool, rc: int = 0, tail: str = "") -> dict:
    return {"id": tid, "desc": "", "ok": ok, "rc": rc,
            "duration": 0.1, "tail": tail}


tmp = Path(tempfile.mkdtemp(prefix="canary-"))
_real = {"RESULT": C.RESULT, "BASE": C.BASE, "run": C.run}
# **必须把 RESULT 指到临时目录**：`main()` 会把结果写进
# `~/life/canary-last.json`，那是生产看板读的文件。测试拿假数据覆盖它，
# 等于让看板显示一次从没发生过的金丝雀。
C.RESULT = tmp / "last.json"
C.BASE = tmp / "baseline.json"
C.BASE.write_text(json.dumps({"at": "x", "passed": 2, "total": 2,
                              "rows": {"core": {"ok": True},
                                       "invariants": {"ok": True}}}),
                  encoding="utf-8")

_argv = sys.argv[:]
sys.argv = ["canary", "check"]
try:
    print("\n[1] 抖动：第一次失败、重跑通过 → 不判退化")
    _calls: list = []

    def flaky(only=None):
        _calls.append(only)
        if only is None:
            return [row("core", True), row("invariants", False, 1, "抖了")]
        return [row("invariants", True, 0, "重跑过了")]

    C.run = flaky
    rc = C.main()
    check("只重跑失败项（不是整套重跑）", _calls[1] == {"invariants"}, str(_calls))
    check("重跑通过 → rc=0", rc == 0, f"rc={rc}")
    _last = json.loads(C.RESULT.read_text(encoding="utf-8"))
    _inv = next(r for r in _last if r["id"] == "invariants")
    check("落盘结果记了「重跑过」，日志不撒谎",
          _inv.get("retried") is True and _inv["ok"] is True, str(_inv))

    print("\n[2] 真退化：两次都失败 → 必须挡住")
    C.run = lambda only=None: ([row("core", True), row("invariants", False, 1, "真坏")]
                               if only is None
                               else [row("invariants", False, 1, "还是坏")])
    rc2 = C.main()
    check("两次都失败 → rc=2（非零，调用方据此回滚）", rc2 == 2, f"rc={rc2}")

    print("\n[3] 全通过时不重跑")
    _calls3: list = []

    def fine(only=None):
        _calls3.append(only)
        return [row("core", True), row("invariants", True)]

    C.run = fine
    rc3 = C.main()
    check("全过 → rc=0 且没有第二次调用", rc3 == 0 and len(_calls3) == 1, str(_calls3))

    print("\n[4] 新增的失败项（基线里没有）不算退化")
    # 新加一条金丝雀本来就没基线，从无到有不该被当成"从 ok 变 fail"
    C.run = lambda only=None: [row("core", True), row("invariants", True),
                               row("brand-new", False, 1, "新加的")]
    rc4 = C.main()
    check("基线里没有的项失败 → 不判退化", rc4 == 0, f"rc={rc4}")
finally:
    C.RESULT, C.BASE, C.run = _real["RESULT"], _real["BASE"], _real["run"]
    sys.argv = _argv
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n[3] 退化 = 改动前通过、改动后失败（不是和旧基线比）")
# 实测 2026-11-02 06:17：一次 `verdict=pass conf=0.95` 的改动被判
# 「金丝雀退化：invariants（rc=1）」回滚，而同一个文件放回去跑
# `canary check` 是 8/8 全过。`invariants` 依赖运行时状态，并发时会抖。
import life as L  # noqa: E402

_PRE_OK = {"core": True, "invariants": True}
check("前后都过 → 不算退化", L.canary_regression(_PRE_OK, dict(_PRE_OK)) == [])
check("改动前过、改动后失败 → 退化",
      L.canary_regression(_PRE_OK, {"core": True, "invariants": False})
      == ["invariants"])
check("改动前就不稳、改动后仍不稳 → **不算**这次的退化",
      L.canary_regression({"core": True, "invariants": False},
                          {"core": True, "invariants": False}) == [],
      "这是关键：否则一条本来就坏的检查会永久挡住所有落地")
check("改动前不稳、改动后反而过了 → 不算退化（还该算好事）",
      L.canary_regression({"core": True, "invariants": False},
                          {"core": True, "invariants": True}) == [])
check("新增项失败 → 不算退化（基线里没有它）",
      L.canary_regression(_PRE_OK, {"core": True, "invariants": True,
                                    "brand-new": False}) == [])
check("空快照不崩", L.canary_regression({}, {}) == [])

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
