#!/usr/bin/env python3
"""探索者候选池的确定性测试（不调模型、不碰真实目录）。

为什么单独一个文件：`test-idle.py` 测的是"选哪个项目"，这里测的是
**候选池本身健不健康**——而它退化的表现是"看起来在跑，其实每轮都产出同一条
常量"。这种退化不会让任何现有测试变红：

  实测 2026-11-01：24h 里 189 轮 `explore()`，189 轮都产出同一条 `capability`
  占位符（固定 id、固定标题、无本次证据）。`test-idle` 全程绿。

覆盖：
  [1] 候选池为空时 explore() / explore_report() 返回什么
  [2] 冷却期内不重复返回同一候选（含"产物 mtime 驱动"这条路）
  [3] 排序稳定（同样输入永远同样顺序）
  [4] capability 必须有证据：无证据 None，≥2 条同主题才产出且带真实标题
  [5] starvation 只在连续 N 轮见底时出现，且标题稳定（否则 6h 退避永不生效）
  [6] mtime 在未来不误判（clamp）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

import idle as I  # noqa: E402
import curiosity as CUR  # noqa: E402
import hypotheses as HYP  # noqa: E402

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


# ── 全部路径重定向到临时目录，绝不读真实运行态 ──────────────────
tmp = Path(tempfile.mkdtemp(prefix="explorer-test-"))
_IDLE_KEYS = ("STACK", "TOPICS", "ROTATION", "SKILLS", "KNOWLEDGE", "ARCHIVE",
              "HERMES", "STATS")
_I_REAL = {k: getattr(I, k) for k in _IDLE_KEYS}
I.STACK = tmp / "stack"
I.TOPICS = tmp / "topics"
I.ROTATION = tmp / "life" / "rotation.json"
I.SKILLS = tmp / "stack" / "skills"
I.KNOWLEDGE = tmp / "life" / "knowledge"
I.ARCHIVE = tmp / "life" / "archive"
I.HERMES = tmp / "hermes"
I.STATS = tmp / "life" / "profile-stats.json"
for d in (I.TOPICS, I.SKILLS, I.KNOWLEDGE, I.ARCHIVE, I.HERMES,
          I.STACK / "docs"):
    d.mkdir(parents=True, exist_ok=True)

# 冷却与 starvation 门槛现在住在统一限额面板里：idle._cfg() 会用
# overlay_idle() **覆盖** life.json 的 idle 段。所以测试必须控制**面板**，
# 而不是往 life.json 写数字——否则面板把这里盖掉，测的就成了 SAFE_FALLBACK
# 里的默认门槛（这正是"面板成了唯一真值"之后原测试变味的原因）。
# weights 不在 overlay_idle 里，仍走 life.json。
# 全程用临时 LIMITS_FILE，绝不碰真实的 config/limits.json。
import agent_stack.limits as L  # noqa: E402
_REAL_LIMITS_FILE = L.LIMITS_FILE
L.LIMITS_FILE = tmp / "limits.json"

_WEIGHTS = {"project": 6, "curiosity": 4, "capability": 3,
            "meta": 1, "system": 1}
# 换算回面板语义：*_h 用小时；overlay_idle 的 meta_cooldown_days = meta_h/24
# （这里 168h = 7 天）、curiosity_revisit_days = curiosity_revisit_h/24。
_PANEL = {
    "cooldowns": {"project_h": 6, "capability_h": 12, "meta_h": 168,
                  "curiosity_h": 6, "curiosity_revisit_h": 24,
                  "retry_after_h": 2},
    "gating": {"starvation_after_rounds": 2, "starvation_after_hours": 6},
}
(I.STACK / "config").mkdir(parents=True, exist_ok=True)
(I.STACK / "config" / "life.json").write_text(
    json.dumps({"idle": {"weights": _WEIGHTS}}, ensure_ascii=False), encoding="utf-8")
L.LIMITS_FILE.write_text(json.dumps(_PANEL, ensure_ascii=False), encoding="utf-8")

_CUR_KEYS = ("STACK", "LIFE", "KNOWLEDGE", "HYPOTHESES", "STATE")
_CUR_REAL = {k: getattr(CUR, k) for k in _CUR_KEYS}
CUR.STACK = tmp / "stack"            # 空 → 0 颗种子
CUR.LIFE = tmp / "life"
CUR.KNOWLEDGE = tmp / "life" / "knowledge"
CUR.HYPOTHESES = tmp / "life" / "hypotheses.jsonl"
CUR.STATE = tmp / "life" / "curiosity_state.json"
_HYP_REAL = {k: getattr(HYP, k) for k in ("LIFE", "HYPOTHESES", "RESULTS")}
HYP.LIFE = tmp / "life"
HYP.HYPOTHESES = tmp / "life" / "hypotheses.jsonl"
HYP.RESULTS = tmp / "life" / "hypothesis-results.jsonl"

# explorer 也会被 explore_report() 调用（池子空时的代码体检）。它的路径常量
# 默认指向 `~/agent-stack`（主工作树），不重定向就会去扫生产仓库。
import explorer as EX  # noqa: E402
_EX_KEYS = ("STACK", "SCRIPTS", "TESTS", "BACKLOG")
_EX_REAL = {k: getattr(EX, k) for k in _EX_KEYS}
EX.STACK = tmp / "ex"
EX.SCRIPTS = tmp / "ex" / "scripts"
EX.TESTS = tmp / "ex" / "tests"
EX.BACKLOG = tmp / "life" / "backlog.jsonl"
for d in (EX.SCRIPTS, EX.TESTS):
    d.mkdir(parents=True, exist_ok=True)


def mk(topic: str, *, goal: str = "", idle_opt: bool = False,
       done: int = 0) -> None:
    d = I.TOPICS / topic
    (d / "workspace").mkdir(parents=True, exist_ok=True)
    (d / "workspace" / "a.txt").write_text("x", encoding="utf-8")
    (d / "meta.json").write_text(json.dumps(
        {"name": topic, "paused": False, "goal": goal,
         "idle_optimize": idle_opt}), encoding="utf-8")
    tasks = {f"t{i}": {"state": "succeeded"} for i in range(done)}
    (d / "ledger.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")


def wipe() -> None:
    """清空所有可能产出候选的输入，回到"什么都没有"的状态。"""
    import shutil
    for d in (I.TOPICS, I.SKILLS, I.KNOWLEDGE, I.ARCHIVE):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
    (I.ROTATION).parent.mkdir(parents=True, exist_ok=True)
    I.ROTATION.write_text("{}", encoding="utf-8")
    hp = I.ROTATION.parent / "rotation-history.jsonl"
    if hp.exists():
        hp.unlink()


def set_starve(n: int, hours: float = 6.0) -> None:
    """改 starvation 门槛（写在限额面板上，因为 overlay_idle 会覆盖它）。

    前几节要"池子为空就返回空列表"，门槛必须很高；
    [5] 专门测门槛，才压到 2。否则 [1] 第一次调用就会因为
    streak 累加而产出 starvation，测的就不是"空池返回什么"了。
    """
    panel = json.loads(json.dumps(_PANEL))  # 深拷贝
    panel["gating"] = {"starvation_after_rounds": n, "starvation_after_hours": hours}
    L.LIMITS_FILE.write_text(json.dumps(panel, ensure_ascii=False), encoding="utf-8")


try:
    set_starve(99)
    print("\n[1] 候选池为空时返回什么")
    wipe()
    rep = I.explore_report()
    check("explore() 返回空列表", I.explore() == [], str(I.explore())[:120])
    check("explore_report 五类都有 blocked 记录",
          set(rep["blocked"]) >= {"project", "curiosity", "hypothesis",
                                  "capability", "meta"}, str(list(rep["blocked"])))
    check("每条 blocked 都带 state + why",
          all(v.get("state") and v.get("why") for v in rep["blocked"].values()),
          str(rep["blocked"])[:300])
    check("空池的 blocked 不是 produced",
          all(v["state"] != "produced" for v in rep["blocked"].values()),
          str(rep["blocked"])[:300])
    check("report 带输入指纹", bool(rep.get("fingerprint")), str(rep.get("fingerprint")))

    print("\n[2] 冷却期内不重复返回同一候选")
    wipe()
    mk("p1", goal="做点东西")
    f1 = I.explore()
    check("首轮产出 project", any(x["kind"] == "project" for x in f1),
          str([x["kind"] for x in f1]))
    check("首轮 project 是 p1",
          any(x.get("topic") == "p1" for x in f1), str(f1)[:200])
    I.record("project", "p1")
    rep2 = I.explore_report()
    check("记账后不再返回 p1",
          not any(x.get("topic") == "p1" for x in rep2["candidates"]),
          str(rep2["candidates"])[:200])
    check("blocked 说明是冷却而不是没项目",
          rep2["blocked"]["project"]["state"] == "cooldown",
          str(rep2["blocked"].get("project")))

    print("\n[2b] 产物 mtime 也能触发冷却（不依赖 record）")
    wipe()
    mk("p2", goal="另一个项目")
    sk = I.SKILLS / "some-skill"
    sk.mkdir(parents=True, exist_ok=True)
    (sk / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
    check("刚产出 skill → capability 进入冷却",
          I.explore_report()["blocked"]["capability"]["state"] == "cooldown",
          str(I.explore_report()["blocked"].get("capability")))
    # 把 skill 的 mtime 推到 13 小时前（> capability_cooldown_hours=12）
    old = time.time() - 13 * 3600
    os.utime(sk / "SKILL.md", (old, old))
    check("产物超过冷却期 → capability 不再被冷却挡住",
          I.explore_report()["blocked"]["capability"]["state"] != "cooldown",
          str(I.explore_report()["blocked"].get("capability")))

    print("\n[2c] 冷却诊断报的是「最早到期」的那个项目")
    wipe()
    mk("old1", goal="g")
    mk("new1", goal="g")
    # 两个项目都在冷却内：old1 已过 3/4 冷却（早到期），new1 只过了 1/4（晚到期）。
    # 时间戳按**当前配置的冷却时长**算，不写死 5h/1h：冷却值现在住在统一限额
    # 面板里，写死的话把项目冷却调到 30 分钟，这两条检查就同时红——红的还是测试。
    _cool_h = float(I._cfg().get("project_cooldown_hours") or 24)
    _r = json.loads(I.ROTATION.read_text(encoding="utf-8")) if I.ROTATION.exists() else {}
    _now = time.time()
    _r["project:old1"] = _now - 0.75 * _cool_h * 3600
    _r["project:new1"] = _now - 0.25 * _cool_h * 3600
    I.ROTATION.write_text(json.dumps(_r), encoding="utf-8")
    _rep = I.explore_report()
    _why = _rep["blocked"]["project"]["why"]
    check("冷却诊断点名最早到期的项目", "old1" in _why, _why)
    check("没有把最晚到期的那个当成下一次机会", "new1" not in _why, _why)

    print("\n[3] 排序稳定")
    wipe()
    mk("s1", goal="g1")
    mk("s2", goal="g2")
    a = [(x["kind"], x.get("id")) for x in I.explore()]
    b = [(x["kind"], x.get("id")) for x in I.explore()]
    check("同样输入两次顺序一致", a == b, f"{a} vs {b}")
    check("每条候选都带 priority", all("priority" in x for x in I.explore()),
          str(a))

    print("\n[4] capability 必须有证据")
    wipe()
    check("没有 archive 时返回 None", I.capability_finding() is None)
    I.ARCHIVE.mkdir(parents=True, exist_ok=True)
    p = I.ARCHIVE / "20261101.jsonl"
    rows = [
        {"kind": "manual", "problem": "3 个 systemd 单元处于 failed 状态"},
        {"kind": "manual", "problem": "2 个 systemd 单元处于 failed 状态"},
    ]
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                 encoding="utf-8")
    c = I.capability_finding()
    check("≥2 条同主题时产出", c is not None, "None")
    if c:
        check("evidence 带真实标题", "单元处于 failed" in (c.get("evidence") or ""),
              str(c.get("evidence"))[:200])
        check("id 稳定（同一批证据两次一致）",
              (I.capability_finding() or {}).get("id") == c["id"], str(c["id"]))
        check("title 不是旧版那句常量",
              "把最近反复手工做的一件事" not in c["title"], c["title"])
    # 只有 1 条同主题 → 证据不足
    p.write_text(json.dumps({"kind": "manual", "problem": "只有一个孤例问题"},
                            ensure_ascii=False) + "\n", encoding="utf-8")
    check("只有 1 条时不产出（证据不足）", I.capability_finding() is None)

    print("\n[5] starvation 只在连续 N 轮见底时出现")
    set_starve(2)
    wipe()
    mk("z1", goal="g")
    I.record("project", "z1")           # 唯一项目进冷却 → 池子见底
    rep = I.explore_report()            # streak=1，门槛=2
    check("第 1 轮不产出 starvation",
          not any(x["kind"] == "starvation" for x in rep["candidates"]),
          str(rep["candidates"])[:150])
    rep = I.explore_report()            # streak=2 → 触发
    star = [x for x in rep["candidates"] if x["kind"] == "starvation"]
    check("第 2 轮产出 starvation", len(star) == 1,
          str([x["kind"] for x in rep["candidates"]]))
    if star:
        check("starvation 的 evidence 带逐类原因",
              "curiosity" in (star[0].get("evidence") or ""),
              str(star[0].get("evidence"))[:200])
        t1 = star[0]["title"]
        rep3 = I.explore_report()
        star3 = [x for x in rep3["candidates"] if x["kind"] == "starvation"]
        check("标题稳定（不带轮数，否则 6h 退避永远不生效）",
              bool(star3) and star3[0]["title"] == t1, f"{t1} vs {star3}")
    # 时间条件：轮数没到、但距上次有产出超过门槛小时数 → 也要触发。
    # 睡眠改成由状态转移决定之后，这是**主要**路径（两轮可能隔 2 小时）。
    set_starve(99)
    wipe()
    mk("z3", goal="g")
    I.record("project", "z3")
    _d = json.loads(I.ROTATION.read_text(encoding="utf-8"))
    _d["_starvation"] = {"streak": 0, "last_productive": time.time() - 7 * 3600}
    I.ROTATION.write_text(json.dumps(_d), encoding="utf-8")
    rep_t = I.explore_report()
    check("轮数没到但超过 6h 也触发 starvation",
          any(x["kind"] == "starvation" for x in rep_t["candidates"]),
          str([x["kind"] for x in rep_t["candidates"]]))
    check("时间触发时 evidence 带小时数",
          any("距上次有产出" in (x.get("evidence") or "")
              for x in rep_t["candidates"] if x["kind"] == "starvation"),
          str([x.get("evidence", "")[:60] for x in rep_t["candidates"]]))
    set_starve(2)

    # 池子恢复后 streak 归零
    mk("z2", goal="g")
    rep4 = I.explore_report()
    check("池子恢复后不再产出 starvation",
          not any(x["kind"] == "starvation" for x in rep4["candidates"]),
          str([x["kind"] for x in rep4["candidates"]]))
    check("池子恢复后 streak 归零", rep4["streak"] == 0, str(rep4["streak"]))

    print("\n[7] explorer 的 6 条规则接进候选（只在池子空时才跑）")
    set_starve(99)
    wipe()
    (EX.SCRIPTS / "probe_mod.py").write_text(
        "def lonely_fn():\n    return 1\n", encoding="utf-8")
    (EX.TESTS / "test-nothing.py").write_text("# 空\n", encoding="utf-8")
    rep = I.explore_report()
    sys_hits = [x for x in rep["candidates"] if x["kind"] == "system"]
    check("池子空时跑代码体检并产出 system 候选", bool(sys_hits),
          str([x["kind"] for x in rep["candidates"]]))
    if sys_hits:
        check("system 候选带可执行验证命令",
              "grep -q" in (sys_hits[0].get("measurable") or ""),
              str(sys_hits[0].get("measurable"))[:140])
        check("system 候选的证据里带规则名",
              "untested" in (sys_hits[0].get("evidence") or ""),
              str(sys_hits[0].get("evidence"))[:140])
    check("blocked 里记录了 system 的结论", "system" in rep["blocked"],
          str(list(rep["blocked"])))
    check("体检结果不落盘（backlog 保持不存在）",
          not EX.BACKLOG.exists(), str(EX.BACKLOG))
    (EX.SCRIPTS / "probe_mod.py").unlink()

    print("\n[8] 历史失败教训参与排序")
    set_starve(99)
    wipe()
    TITLE = "缺少可复用的 skill 用于沉淀最近手工重复的任务"
    recs = [
        {"problem": TITLE, "integrated": False, "verdict": "reject"},
        {"problem": TITLE + "（第二次）", "integrated": False, "verdict": "reject"},
        {"problem": "完全无关的另一件事：磁盘分区表需要重建", "integrated": False,
         "verdict": "reject"},
    ]
    (I.ARCHIVE / "20261101.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n",
        encoding="utf-8")
    loaded = I._archive_recent()
    check("archive 读到 3 条", len(loaded) == 3, str(len(loaded)))
    pen_hit, why_hit = I._history_penalty({"title": TITLE}, loaded)
    check("同类历史失败会被降权", pen_hit > 0, str(pen_hit))
    check("降权说明带次数", "试过" in why_hit, why_hit)
    pen_miss, _ = I._history_penalty(
        {"title": "复盘项目 arch：还有没有更好的方案"}, loaded)
    check("无关候选不降权", pen_miss == 0.0, str(pen_miss))

    def one(rec: dict) -> None:
        (I.ARCHIVE / "20261101.jsonl").write_text(
            json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")

    one({"problem": TITLE, "integrated": True, "verdict": "pass"})
    check("成功过的同类不降权",
          I._history_penalty({"title": TITLE}, I._archive_recent())[0] == 0.0)
    one({"problem": TITLE, "integrated": False, "verdict": "error"})
    check("verdict=error 不算教训（审计没跑成 ≠ 做法错了）",
          len(I._archive_recent()) == 0, str(len(I._archive_recent())))
    one({"problem": TITLE, "integrated": False, "kind": "manual"})
    check("manual 不算教训（这件事本来就该人做）",
          len(I._archive_recent()) == 0, str(len(I._archive_recent())))

    print("\n[6] mtime 在未来不误判")
    wipe()
    k = I.KNOWLEDGE / "future.md"
    k.write_text("x", encoding="utf-8")
    future = time.time() + 7 * 86400
    os.utime(k, (future, future))
    check("_mtime 把未来时间 clamp 到 now",
          I._mtime(k) <= time.time() + 1, str(I._mtime(k) - time.time()))
    check("不存在的文件返回 0",
          I._mtime(I.KNOWLEDGE / "nope.md") == 0.0)

finally:
    L.LIMITS_FILE = _REAL_LIMITS_FILE  # 先复原面板指针，末尾的 EX 段落用回真实配置
    for k2, v in _I_REAL.items():
        setattr(I, k2, v)
    for k2, v in _CUR_REAL.items():
        setattr(CUR, k2, v)
    for k2, v in _HYP_REAL.items():
        setattr(HYP, k2, v)
    for k2, v in _EX_REAL.items():
        setattr(EX, k2, v)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n[untested：候选必须自带导入写法，判据必须能失败]")
# 为什么这两条要一起测：2026-11-02 02:34 那次驳回是**两个缺陷叠加**——
# ① 问题描述里只有文件名，实现者编了个不存在的模块 `scripts.action_exec`；
# ② 验收标准是 `grep -q '<函数名>' <文件>`，把函数名写进注释就能过。
# 单独修任何一个，下一次还是会以另一种形式失败。
_its = EX.rule_untested(limit=5)
check("能产出候选", bool(_its), str(len(_its)))
if _its:
    _it = _its[0]
    check("evidence 里给了可照抄的导入代码",
          "```python" in _it["evidence"] and "M." in _it["evidence"],
          _it["evidence"][:80])
    check("没有编造 `from scripts.<下划线模块>` 这种写法",
          "from scripts." not in _it["evidence"])
    check("连字符文件名走 importlib（不能 import action-exec）",
          ("importlib.util" in _it["evidence"]) or ("-" not in _it["problem"]),
          _it["evidence"][:80])
    _vc = EX.verify_for(_it)
    check("判据里有真跑测试这一条",
          any(c.startswith("python3 tests/") for c in _vc), str(_vc))
    check("测试文件名按函数唯一（复用已有文件会让判据恒真）",
          "test-gen-" in _it["test_file"], _it["test_file"])
    check("grep 针对的正是那个测试文件",
          any(_it["test_file"] in c for c in _vc), str(_vc))

# 取数窗口：`collect(limit=6)` 曾经把 115 条候选截成 5 条，
# 前 6 条一进退避，日志就报"候选池见底"。
_c6 = EX.collect(limit=6, with_reuse=False)
_c40 = EX.collect(limit=40, with_reuse=False)
check("collect 的 limit 真的能放大候选池（不是只截断）",
      len(_c40) > len(_c6) * 3, f"6→{len(_c6)}, 40→{len(_c40)}")
check("放大的候选全都可落地（没有判据的不进 pipeline）",
      all(x["actionable"] for x in _c40),
      str([x["problem"][:30] for x in _c40 if not x["actionable"]][:3]))

print("\n[配方要在实现沙箱里也跑得通]")
# 实测 2026-11-02 05:11：测试本身是对的，但实现者在
# `~/life/attempts/<id>/artifact/tests/` 下跑自测，那里
# `Path(__file__).parent.parent` 是 `artifact/`，不是仓库 ——
# `import curiosity` 直接 ModuleNotFoundError，审计据此驳回。
# 配方里必须带"找不到仓库就回退到真实仓库"这一句。兜底值现在是**生成时
# 解析出的真实仓库路径**（不是 `Path.home()/"agent-stack"`：仓库不在默认
# 位置时那个猜测会指向不存在的旧副本）。
_test_name, _recipe = EX._import_recipe("curiosity.py", "seed_report")
check("配方里有仓库根兜底",
      "is_dir()" in _recipe and "ROOT = Path(" in _recipe,
      _recipe[:120])

# 真跑一遍：把配方放进 <tmp>/artifact/tests/，模拟实现沙箱的层级
import subprocess  # noqa: E402
import tempfile  # noqa: E402

_tf, _src = EX._import_recipe("explorer.py", "verify_for")
_body = _src + (
    "\n_vc = M.verify_for({'rule': 'untested', 'problem': 'a.py::f 没有测试覆盖',"
    " 'test_file': 'test-gen-f.py'})\n"
    "print('VC=%d' % len(_vc))\n"
    "raise SystemExit(0 if len(_vc) == 2 else 1)\n"
)
with tempfile.TemporaryDirectory() as _td:
    _d = Path(_td) / "artifact" / "tests"
    _d.mkdir(parents=True)
    (_d / "test-gen-verify_for.py").write_text(_body, encoding="utf-8")
    _r = subprocess.run([sys.executable, "test-gen-verify_for.py"],
                        cwd=str(_d), capture_output=True, text=True, timeout=120)
    check("配方在 <tmp>/artifact/tests/ 下能导入并跑通（模拟实现沙箱）",
          _r.returncode == 0,
          f"rc={_r.returncode} {((_r.stdout or '') + (_r.stderr or ''))[-200:]}")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
