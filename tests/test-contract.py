#!/usr/bin/env python3
"""「成功」的唯一定义（契约层）的回归测试。零 token、不联网、不碰生产数据。

为什么这些用例值得写
--------------------
2026-11-01 实测的两个 bug 都是"返回值没有统一口径"造成的：

  · `life.run()` 的成功路径不写 `ok` → conductor 按 `r.get("ok")` 判成 None
    → 合并成功的轮次被记成 `✗ done 未通过`，还计入三振。
  · `pipeline.run()` 用 int rc，life 翻译成 stage/ok，conductor 再翻译一次
    → 重规划后永远返回 2(partial)。

这里把口径钉死：stage 必须合法、ok 必须存在且与 stage 一致、
"没推进但不是系统的错"不能被当成失败（否则一次 502 就能让推进器停摆）。
"""
from __future__ import annotations

import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.core import outcome as OUT  # noqa: E402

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


print("\n[C1] 构造入口：ok 由 stage 推导")
check("done → ok=True", OUT.make("done")["ok"] is True)
check("project → ok=True", OUT.make("project")["ok"] is True)
check("curiosity → ok=True", OUT.make("curiosity")["ok"] is True)
check("hypothesis → ok=True", OUT.make("hypothesis")["ok"] is True)
check("manual → ok=False", OUT.make("manual")["ok"] is False)
check("idle → ok=False", OUT.make("idle")["ok"] is False)
check("partial → ok=False", OUT.make("partial")["ok"] is False)
check("infra → ok=False", OUT.make("infra")["ok"] is False)
check("额外字段原样保留",
      OUT.make("done", attempt="20261101-181102")["attempt"] == "20261101-181102")
check("显式 ok 覆盖推导（dry-run 失败场景）",
      OUT.make("done", ok=False)["ok"] is False)

print("\n[C2] 非法 stage 必须炸，不能静默")
try:
    OUT.make("finished")          # 常见拼错
    check("未知 stage 抛 ValueError", False, "没有抛")
except ValueError:
    check("未知 stage 抛 ValueError", True)
except Exception as exc:  # noqa: BLE001
    check("未知 stage 抛 ValueError", False, f"{type(exc).__name__}: {exc}")

print("\n[C3] is_success：唯一判据（含旧格式兼容）")
check("done 是成功", OUT.is_success({"stage": "done", "ok": True}))
check("done 但 ok=False 不是成功", not OUT.is_success({"stage": "done", "ok": False}))
check("**没有 ok 字段的 done 也算成功**（D1 的修复点）",
      OUT.is_success({"stage": "done"}))
check("manual 不是成功", not OUT.is_success({"stage": "manual", "ok": False}))
check("partial 不是成功", not OUT.is_success({"stage": "partial", "ok": False}))
check("空 dict 不是成功", not OUT.is_success({}))
check("None 不抛异常", OUT.is_success(None) is False)

print("\n[C4] is_failure：没推进 ≠ 失败")
check("done 不是失败", not OUT.is_failure({"stage": "done"}))
check("manual 不是失败", not OUT.is_failure({"stage": "manual"}))
check("infra 不是失败（502 不该进三振）", not OUT.is_failure({"stage": "infra"}))
check("untested 不是失败", not OUT.is_failure({"stage": "untested"}))
check("budget 不是失败", not OUT.is_failure({"stage": "budget"}))
check("deferred 不是失败", not OUT.is_failure({"stage": "deferred"}))
check("propose 是失败", OUT.is_failure({"stage": "propose"}))
check("error 是失败", OUT.is_failure({"stage": "error"}))
check("未知 stage 是失败", OUT.is_failure({"stage": "whatever"}))

print("\n[C5] normalize：把历史手写 dict 收口")
r = OUT.normalize({"stage": "done", "attempt": "x"})
check("补上 ok=True", r["ok"] is True)
check("保留原有字段", r["attempt"] == "x")
r2 = OUT.normalize({"stage": "manual", "reason": "需要 sudo"})
check("manual 的 ok 补成 False", r2["ok"] is False)
r3 = OUT.normalize({"stage": "partial", "ok": True})   # 手写矛盾
check("与 stage 矛盾的 ok 被纠正", r3["ok"] is False)
r4 = OUT.normalize({"stage": "finished"})
check("非法 stage 归为 error", r4["stage"] == "error")
check("非法 stage 记下原值", r4.get("_bad_stage") == "finished")
check("非法 stage 的 ok=False", r4["ok"] is False)
r5 = OUT.normalize("not a dict")
check("非 dict 归为 error", r5["stage"] == "error" and r5["ok"] is False)

print("\n[C6] validate：给 doctor / 测试用的自检")
check("合格结果无问题", OUT.validate(OUT.make("done")) == [])
check("缺 ok 被指出", any("ok" in p for p in OUT.validate({"stage": "done"})))
check("ok 类型错被指出",
      any("布尔" in p for p in OUT.validate({"stage": "done", "ok": 1})))
check("ok=True 配 manual 被指出",
      any("不属于成功类" in p for p in OUT.validate({"stage": "manual", "ok": True})))

print("\n[C7] 全部 stage 都自洽（新增 stage 必须同时改三处）")
for s in sorted(OUT.STAGES):
    problems = OUT.validate(OUT.make(s))
    check(f"{s:<11} 自洽", not problems, str(problems))

print("\n[C8] 与 conductor 的分支口径一致")
# conductor 实际使用的三个判据：成功 / 让路（不计失败） / 失败
for s in ("done", "project", "curiosity", "hypothesis"):
    check(f"{s} 走成功分支", OUT.is_success(OUT.make(s)))
for s in ("manual", "idle", "budget", "deferred", "infra", "untested", "partial"):
    check(f"{s} 走让路分支（不计失败）",
          OUT.is_noop(OUT.make(s)) and not OUT.is_failure(OUT.make(s)))
for s in ("propose", "error"):
    check(f"{s} 走失败分支", OUT.is_failure(OUT.make(s)))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
