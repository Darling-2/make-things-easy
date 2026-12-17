#!/usr/bin/env python3
"""好奇模块的确定性测试（假模型，不联网、不花 token）。

重点测三个闸门，因为它们是"好奇"变成"空想"的唯一防线：
  1. 新颖性闸门：同一个种子短期内不重复探索
  2. 可行性闸门：本机做不到的假设，worth_trying 必须被强制置 false
  3. 闸门必须在 pick_seed 内部：只判第一个会让被挡住的种子永远排第一，
     其余种子永无机会 —— 好奇于是永久停摆（2026-10-31 01:56 实测）

实测教训：不加可行性闸门，模型会给出"用 locust 压测 1000 并发"这类
在 4GB 单机树莓派上完全做不到、但听起来很专业的方案。
"""
from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

import curiosity as C  # noqa: E402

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


tmp = Path(tempfile.mkdtemp(prefix="cur-test-"))
real = (C.KNOWLEDGE, C.HYPOTHESES, C.STATE)
C.KNOWLEDGE, C.HYPOTHESES, C.STATE = tmp / "k", tmp / "h.jsonl", tmp / "s.json"


def fake_chat(payload: dict):
    def _c(prompt, timeout=180, max_tokens=1100):
        return json.dumps(payload, ensure_ascii=False)
    return _c


try:
    print("\n[1] 种子来源")
    seeds = C.seeds()
    kinds = {s["kind"] for s in seeds}
    check("种子非空", bool(seeds), str(kinds))
    check("至少包含一种自身探索类型",
          bool(kinds & {"skill_gap", "orphan"}), str(kinds))
    # 注意：不要写 `if orph: check(...)`。
    # 那种写法让断言数量依赖数据状态——实测踩过：我在 PROGRESS 里写了
    # "propagate-soul.py"，它就不再是"无人引用的脚本"，orphan 种子消失，
    # 断言数从 18 掉到 17，看起来像回归，其实是测试自己脆。
    # （同一个坑在 test-core 的通过数上踩过一次：文档内容变了，计数就漂。）
    orph = [s for s in seeds if s["kind"] == "orphan"]
    check("orphan 种子（若有）带真实代码而不是只有文件名",
          all(len(s["context"]) > 300 and ("def " in s["context"]
                                           or "import" in s["context"])
              for s in orph),
          f"orphan {len(orph)} 个")
    sk = [s for s in seeds if s["kind"] == "skill_gap"]
    check("skill 种子（若有）带 SKILL.md 内容",
          all(len(s["context"]) > 200 for s in sk), f"skill {len(sk)} 个")

    print("\n[2] 可行性闸门")
    seed = seeds[0]
    r = C.explore(fake_chat({
        "insight": "x", "gap": "y", "hypothesis": "z",
        "test": "用 locust 压测 1000 并发", "expected": "w",
        "local_feasible": False, "why_not": "这台机器没有并发场景",
        "worth_trying": True, "sources": []}), seed, use_web=False)
    check("产出成功", r is not None, str(r))
    check("不可行时 worth_trying 被强制为 false",
          r and r["worth_trying"] is False, str(r and r.get("worth_trying")))
    check("不可行时记下原因", r and r.get("local_feasible") is False)

    print("\n[3] 新颖性闸门")
    again = C.explore(fake_chat({"insight": "x"}), seed, use_web=False)
    check("同一份知识已存在时不再重复探索", again is None, str(again))

    print("\n[4] 假设落盘")
    lines = C.HYPOTHESES.read_text(encoding="utf-8").strip().splitlines()
    check("写入 1 条假设", len(lines) == 1, str(len(lines)))
    d = json.loads(lines[0])
    for k in ("hypothesis", "test", "test_cmd", "expected", "local_feasible",
              "worth_trying", "status"):
        check(f"假设含字段 {k}", k in d, str(list(d)))
    check("test_cmd 落盘为字符串（缺省是空串，不是 null）",
          isinstance(d.get("test_cmd"), str), repr(d.get("test_cmd")))

    print("\n[5] 转化率统计")
    st = C.stats()
    check("总数 1、已测 0", st["hypotheses"] == 1 and st["tested"] == 0, str(st))

    print("\n[6] 轮转：挑最久没碰过的")
    p1 = C.pick_seed()
    check("pick_seed 有返回", p1 is not None)
    C._save_state({"last": {s["id"]: 9e18 for s in seeds}})
    p2 = C.pick_seed()
    check("全部刚碰过时仍能挑出一个（不返回 None）", p2 is not None)

    print("\n[7] 闸门在 pick_seed 内部（防活锁）")
    # 这是好奇停摆的直接原因，必须锁死：闸门只判"第一个"的话，
    # 被挡住的那个因为 last 一直是 0，会永远排第一，其余种子永无机会。
    # 实测 2026-10-31 01:56：3 个种子全查过之后，pick_seed 一直返回
    # domain-f70bc3cf，has_new_seed 恒 False，好奇一次都没再跑过。
    for s in C.seeds():
        (C.KNOWLEDGE / f"x-{C._slug(s['id'])}.md").write_text("x", encoding="utf-8")
    check("全部种子都查过时 pick_seed 返回 None", C.pick_seed() is None,
          str((C.pick_seed() or {}).get("id")))
    check("has_new_seed 同步为 False", C.has_new_seed() is False)
    # 放行一个，就应该立刻有得挑——而不是继续返回 None
    (C.KNOWLEDGE / f"x-{C._slug(seeds[1]['id'])}.md").unlink()
    check("放行一个种子后立刻能挑出来", C.pick_seed() is not None)

    print("\n[8] 失败也要轮转（否则同一个种子永远排第一）")
    # 只在成功时更新 last，失败的种子就永远是 0 → 永远排第一 → 每轮重试它。
    # 实测 2026-10-31 02:02：domain-d0117d07 连续两轮"没有产出"，
    # 每轮都占着好奇的位置烧一次模型调用。
    for _p in C.KNOWLEDGE.glob("*.md"):
        _p.unlink()
    C._save_state({"last": {}})
    s1 = C.pick_seed()
    check("先挑出一个种子", s1 is not None)
    bad = C.explore(lambda *a, **k: "__ERROR__ HTTP 429", s1, use_web=False)  # noqa: ARG005
    check("模型失败时返回 None（不是假成功）", bad is None)
    check("失败原因说清楚是上游没给结果（不是含糊的三种可能）",
          "上游" in C.last_reason() and "429" in C.last_reason(), C.last_reason())
    s2 = C.pick_seed()
    check("失败过的种子不再排第一（轮转到别的）",
          s1["id"] != (s2 or {}).get("id"),
          f"{s1['id']} vs {(s2 or {}).get('id')}")
    print("\n[9] 内容指纹：池子能自我更新")
    # 种子 id 不带指纹的话池子是一次性的，查完就永久作废。
    sk2 = [s for s in seeds if s["kind"] == "skill_gap"]
    orph2 = [s for s in seeds if s["kind"] == "orphan"]
    check("自身探索种子 id 带 6 位内容指纹",
          all(re.search(r"-[0-9a-f]{6}$", s["id"]) for s in sk2 + orph2),
          str([s["id"] for s in sk2 + orph2]))
    _orig_head = C._head_of
    try:
        C._head_of = lambda p, n=1200: "AAA"          # noqa: ARG005
        ids_a = {s["id"] for s in C.seeds()}
        C._head_of = lambda p, n=1200: "BBB"          # noqa: ARG005
        ids_b = {s["id"] for s in C.seeds()}
    finally:
        C._head_of = _orig_head
    check("文件内容一变，种子 id 就变（能重新问一遍）", ids_a != ids_b,
          f"{len(ids_a)} vs {len(ids_b)}")
    check("文件没变时种子 id 稳定（不会重复问）",
          {s["id"] for s in C.seeds()} == {s["id"] for s in C.seeds()})

    print("\n[10] 失败也能长出种子（否则池子查完就永久安静）")
    # 实测 2026-10-31 02:18：4 个种子全被闸门挡住，pick_seed() 返回 None，
    # 好奇心彻底不动了。一个"问完就停"的好奇心算不上好奇心。
    arch = tmp / "life" / "archive"
    arch.mkdir(parents=True, exist_ok=True)
    _real_life = C.LIFE
    try:
        C.LIFE = tmp / "life"
        check("没有失败记录时不出这类种子",
              [s for s in C.seeds() if s["kind"] == "failure"] == [])
        (arch / "2026-10-31.jsonl").write_text(json.dumps({
            "attempt": "20261031-015715", "problem": "给自己加个能力",
            "verdict": "pass", "confidence": 0.97, "integrated": False,
            "why_not": "验证命令未通过（已从检查点回滚）",
            "defects": ["--dry-run 会抛 KeyError"],
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        fs = [s for s in C.seeds() if s["kind"] == "failure"]
        check("失败记录长出一个种子", len(fs) == 1, str(len(fs)))
        # 种子 id 必须由**问题内容**决定，不能用 attempt 时间戳。
        #
        # 原来锁的是 f"fail-{attempt}"，理由是"每次失败天然不同，不会重复问"。
        # 但 pick_seed() 按 `seen.get(id) or 0` 升序排——新 id 永远查不到，
        # 排序值恒为 0，于是**每次都排第一**。结果同一个坑被无限追问，
        # 后面的 domain/skill/orphan 种子永远轮不到。实测 2026-11-01：
        # 每 5 分钟长一颗新种子去反思"需要 docker 权限"，无解，空转一整天。
        # 正确的意图是"同一个问题不要重复问"，不是"每次失败都算新问题"。
        check("种子 id 由问题内容决定，不含 attempt 时间戳",
              fs and fs[0]["id"].startswith("fail-")
              and "20261031-015715" not in fs[0]["id"], str(fs[:1]))
        # 同一问题再失败一次 → id 必须不变，这样 seen 才记得住、才会退到后面
        with (arch / "2026-10-31.jsonl").open("a", encoding="utf-8") as _f:
            _f.write(json.dumps({
                "attempt": "20261031-090000", "problem": "给自己加个能力",
                "verdict": "pass", "integrated": False,
                "why_not": "验证命令未通过（第二次）", "defects": [],
            }, ensure_ascii=False) + "\n")
        fs2 = [s for s in C.seeds() if s["kind"] == "failure"]
        check("同一问题二次失败不新增种子（id 稳定、可被 seen 记住）",
              len(fs2) == 1 and fs2[0]["id"] == fs[0]["id"], str(fs2[:1]))
        check("问的是「方向对不对」而不是「怎么改」",
              fs and "方向" in fs[0]["question"], str(fs[:1]))
        check("上下文带上失败原因与审查缺陷",
              fs and "KeyError" in fs[0]["context"] and "回滚" in fs[0]["context"],
              str(fs[:1]))

        # manual 是「交给人」，不是「没通过」。拿它长种子会让模型去反思一个
        # 本来就无解的问题（需要特权 / 碰冻结区），产出的全是废话。
        with (arch / "2026-10-31.jsonl").open("a", encoding="utf-8") as _f:
            _f.write(json.dumps({
                "attempt": "20261031-100000", "problem": "需要 docker 权限才能降配",
                "kind": "manual", "verdict": "manual", "integrated": False,
                "needs_human": True, "why_not": "需要 docker-resize 级权限",
            }, ensure_ascii=False) + "\n")
        fs3 = [s for s in C.seeds() if s["kind"] == "failure"]
        check("manual 不长失败种子（交给人 ≠ 失败）",
              all("docker" not in s["context"] for s in fs3), str(fs3[:1]))

        # 审计调用失败（verdict=error）也不是产物有问题，同样不该长种子。
        # 老归档里没有 infra 字段，只查 infra 会漏掉它们。
        with (arch / "2026-10-31.jsonl").open("a", encoding="utf-8") as _f:
            _f.write(json.dumps({
                "attempt": "20261031-110000", "problem": "上游 429 导致审计没跑成",
                "kind": "code", "verdict": "error", "integrated": False,
                "why_not": "审计未通过：error",
            }, ensure_ascii=False) + "\n")
        fs4 = [s for s in C.seeds() if s["kind"] == "failure"]
        check("verdict=error 不长失败种子（审计没跑成 ≠ 产物有问题）",
              all("429" not in s["context"] for s in fs4), str(fs4[:1]))
    finally:
        C.LIFE = _real_life

finally:
    C.KNOWLEDGE, C.HYPOTHESES, C.STATE = real
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
