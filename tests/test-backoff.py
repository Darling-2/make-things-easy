#!/usr/bin/env python3
"""退避与静音：**拿发现的标题去比对档案，而档案里必须存着那个标题**。

为什么单独测这一条：这是"同一件事不要反复试"的唯一实现，而它失效时的
表现**非常安静**——系统照常跑，只是每 9 分钟重试一遍同一个永远做不了的
问题，每次都判 manual。日志看起来一切正常，只有翻档案才发现同一条
发现被试了 9 次。

实测（2026-11-02）：`archive()` 只记了提案改写后的 `problem`，而
`recently_attempted()` / `manual_titles` 是拿**发现的标题**去比对的。
「实现阶段反复失败（不是提议模型的问题）」被提案改写成
「实现阶段反复失败，超时 900s，缺少产物」——第 9 个字符就不一样了
（`（` vs `，`），于是永远匹配不上：

  · 2 小时退避失效 → 每轮都重试
  · `mute_after_manual: 2` 失效 → 判多少次 manual 都不会静音

两个机制同时哑掉，而它们本来就是同一份数据的两种用法。
"""
from __future__ import annotations

import json
import sys
import tempfile
import types
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

import life as L  # noqa: E402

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


TITLE = "实现阶段反复失败（不是提议模型的问题）"
REWRITTEN = "实现阶段反复失败，超时 900s，缺少产物"

tmp = Path(tempfile.mkdtemp(prefix="backoff-"))
_real_archive = L.ARCHIVE
L.ARCHIVE = tmp
try:
    today = time.strftime("%Y-%m-%d")
    rec = {"attempt": "20261102-000000", "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "finding": "", "finding_title": TITLE, "problem": REWRITTEN,
           "kind": "manual", "verdict": "manual", "infra": False,
           "integrated": False, "needs_human": True}
    (tmp / f"{today}.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n",
                                        encoding="utf-8")

    print("\n[1] 退避：标题与改写后的 problem 用词不同，也要认得出是同一件事")
    check("按发现的原标题查 → 在退避窗口内",
          L.recently_attempted(TITLE, 2) is True)
    check("按改写后的 problem 查 → 也在窗口内（兼容老档案）",
          L.recently_attempted(REWRITTEN, 2) is True)
    check("窗口 0 小时 → 不退避", L.recently_attempted(TITLE, 0) is False)
    check("完全无关的标题 → 不退避",
          L.recently_attempted("swap 已用 1228MB", 2) is False)

    print("\n[2] attempt_age：能算出「还剩多久解封」")
    age = L.attempt_age(TITLE, "")
    check("刚试过 → 年龄很小（<120s）", age is not None and age < 120, str(age))
    check("没试过的标题 → None", L.attempt_age("从未出现过的问题", "") is None)

    print("\n[3] 上游故障（infra）不算「试过了」")
    (tmp / f"{today}.jsonl").write_text(
        json.dumps({**rec, "infra": True}, ensure_ascii=False) + "\n", encoding="utf-8")
    check("infra=True 的记录不产生退避",
          L.recently_attempted(TITLE, 2) is False)

    print("\n[4] archive() 必须把发现的原标题写进去")
    # **`archive()` 不止写档案**：它末尾还会调 `FITNESS.record(..., path=LIFE/"fitness.jsonl")`，
    # 那是生产的拟合分台账。第一版没桩掉它，测试往里写了一条
    # `attempt=20261102-999999` 的假记录——跑测试把生产数据改了，
    # 而且没人会注意到。凡是"顺手写一份别的文件"的函数，测试都得连那份一起桩掉。
    _real = (L.ARCHIVE, L.PROPOSALS, L.ATTEMPTS, L.FITNESS)
    try:
        # 两个口都要桩：`archive()` 先 `score_of()` 算分，再 `record()` 落盘。
        # 只桩 `record` 会 AttributeError（第一版就这么写的）。
        L.ARCHIVE = tmp
        L.FITNESS = types.SimpleNamespace(score_of=lambda *a, **k: 0.0,
                                          record=lambda *a, **k: None)
        L.archive("20261102-999999", {"kind": "manual", "problem": REWRITTEN},
                  {"verdict": "manual"}, {"applied": False, "why": "x"},
                  "impl-fail", TITLE)
        rows = [json.loads(x) for x in
                (tmp / f"{today}.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        last = rows[-1]
        check("finding_title 落盘", last.get("finding_title") == TITLE,
              repr(last.get("finding_title")))
        check("finding id 落盘", last.get("finding") == "impl-fail",
              repr(last.get("finding")))
        check("落盘之后退避立刻生效（闭环）",
              L.recently_attempted(TITLE, 2) is True)
    finally:
        L.ARCHIVE, L.PROPOSALS, L.ATTEMPTS, L.FITNESS = _real
finally:
    L.ARCHIVE = _real_archive
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
