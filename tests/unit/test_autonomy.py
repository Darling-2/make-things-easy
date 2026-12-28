#!/usr/bin/env python3
"""自主探索驱动器 —— 它必须"该跑时真跑、不该跑时真停"。

这个文件钉的是**判据**，不是模型输出：
  [A] 面板关掉 → 一轮都不跑（关就是关，不是"少跑"）
  [B] 主线有 P0~P2 在跑 → 跳过（自主不跟人抢网关）
  [C] 空闲 + 到点 → 真的走探索→检查→立项，并落一条 topic
  [D] 管理者到期 → 先体检；它产出的提议成为下一轮探索的**种子**
  [E] 每日上限到了 → 停
  [F] 系统摘要里每一条都是可核对的事实（不是模型自述）
  [G] 同一个 proposal 只用一次；用过的会记结果
  [H] 每条 FAILED 只当一次种子，且挑**最近更新**的那条
全程临时目录，不调模型。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import Origin, TopicPhase, Workstream
from agent_stack.flow import autonomy as A

# 个人上下文探索（v6.12）在设备上有真实 SOUL.md 时会抢先——本文件测的
# 是管理者/失败/轮换种子的选取逻辑，统一关掉个人分支。
A._personal_due = lambda: False
from agent_stack.store.topic import TopicStore, tag_for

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


tmp = tempfile.mkdtemp(prefix="auto-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(tmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(tmp) / "life")
(Path(tmp) / "life").mkdir(parents=True, exist_ok=True)
(Path(tmp) / "topics").mkdir(parents=True, exist_ok=True)

CFG = {"enabled": True, "interval_s": 0, "manager_every_s": 999999,
       "max_per_day": 12, "idle_grace_s": 0, "discovery_rounds": 2}

try:
    st = TopicStore(Path(tmp) / "topics")

    def _age_meta(store, name, cooldown_s=0):
        """把 topic 的 updated_at 拨老（拨过冷却期用）。"""
        meta = store.dir(name) / "meta.json"
        d = json.loads(meta.read_text(encoding="utf-8"))
        d["updated_at"] = "2026-11-01 00:00:00"
        meta.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    def _failed_manual(store):
        store.create("manu", "人按停的", tag_for("human"))
        store.set_phase("manu", TopicPhase.FAILED.value,
                        failed_at_phase=TopicPhase.RUNNING.value,
                        closed_reason="人工终止")
        return store

    def mk(name, phase, origin="human"):
        st.create(name, f"目标 {name}", tag_for(origin))
        st.set_phase(name, phase)

    # ── [A] 关掉就是关掉 ────────────────────────────────────
    print("\n[A] 面板关掉时一轮都不跑")
    A._limits = lambda: {**CFG, "enabled": False}
    out = A.tick(store=st, log=lambda m: None)
    check("返回 skipped", bool(out.get("skipped")), str(out))
    check("理由指向开关", "关闭" in out["skipped"], out["skipped"])

    # ── [B] 主线在跑就跳过 ──────────────────────────────────
    print("\n[B] 主线有 P0 在跑时跳过")
    A._limits = lambda: dict(CFG)
    mk("human-task", TopicPhase.RUNNING.value, "human")
    out = A.tick(store=st, log=lambda m: None)
    check("跳过", bool(out.get("skipped")), str(out))
    check("理由点名那个 topic", "human-task" in out["skipped"], out["skipped"])

    # ── [C] 空闲时真的立项 ──────────────────────────────────
    print("\n[C] 空闲时走探索→检查→立项")
    st.set_phase("human-task", TopicPhase.CLOSED.value)
    # 第一次体检已经做过了（否则 tick 会先跑管理者）。这里把 last_manager_at
    # 拨到"刚刚"，让这一轮走探索。
    _s0 = A.load_state()
    from agent_stack.store.topic import now as _now
    _s0["last_manager_at"] = _now()
    A._save(_s0)

    calls = {"disc": 0, "manager": 0}

    class FakeTopic:
        name = "auto-found-1"

    def fake_disc(**kw):
        calls["disc"] += 1
        calls["seed"] = kw.get("seed", "")
        calls["cwd"] = str(kw.get("cwd") or "")
        return type("D", (), {"ok": True, "topic": FakeTopic(),
                              "finding": None, "note": ""})()

    import agent_stack.flow.discovery as DISC
    real_disc = DISC.run
    DISC.run = fake_disc
    try:
        out = A.tick(store=st, log=lambda m: None)
    finally:
        DISC.run = real_disc
    check("跑了一轮探索", calls["disc"] == 1, str(calls))
    check("结论里带 topic 名", out.get("topic") == "auto-found-1", str(out))
    check("种子来自轮换或失败模式", bool(calls.get("seed")), str(calls))
    s = A.load_state()
    check("状态记了 last_kind", s.get("last_kind") == "discover", str(s))
    check("计数 +1", s.get("count_today") == 1, str(s.get("count_today")))

    # ── [D] 管理者体检 → 提议 → 成为种子 ────────────────────
    print("\n[D] 管理者提议成为下一轮探索的种子")
    A._limits = lambda: {**CFG, "manager_every_s": 0}
    _real_digest = A.digest
    A.digest = lambda store, **kw: "（测试用系统摘要）"
    from agent_stack.contracts import Finding
    import agent_stack.agents.manager as MGR

    real_review = MGR.Manager.review_flow

    def fake_review(self, **kw):
        calls["manager"] += 1
        return {"verdict": "degraded",
                "observations": ["磁盘可用 40GB"],
                "problems": [{"where": "flow", "what": "阶段停滞", "fix": "加日志"}],
                "proposals": [{"problem": "规划阶段反复超时",
                               "evidence": ["events.jsonl 12:00"],
                               "proposal": "把规划拆成两段",
                               "expected_benefit": "少烧一轮",
                               "risks": ["多一次调用"]}]}

    MGR.Manager.review_flow = fake_review
    try:
        out = A.tick(store=st, log=lambda m: None)
    finally:
        MGR.Manager.review_flow = real_review
    check("跑了体检", calls["manager"] == 1, str(calls))
    check("结论是 degraded", out.get("verdict") == "degraded", str(out))
    s = A.load_state()
    pend = [p for p in s.get("proposals") or [] if not p.get("used_at")]
    check("提议入库（提议 + 可执行问题 + 内部指标提议都入，origin_kind=internal）",
          len(pend) >= 2 and all(p.get("origin_kind") == "internal" for p in pend),
          str(s.get("proposals")))
    check("两类都带证据/出处", all(p.get("evidence") for p in pend), str(pend))

    # 下一轮（不再体检）应该用这条提议当种子
    A._limits = lambda: dict(CFG)
    DISC.run = fake_disc
    try:
        out2 = A.tick(store=st, log=lambda m: None)
    finally:
        DISC.run = real_disc
    check("这一轮走探索", out2.get("kind") == "discover", str(out2))
    check("种子来自管理者提议", out2.get("source") == "manager", str(out2))
    check("种子正文包含问题描述",
          "规划阶段反复超时" in calls.get("seed", ""), calls.get("seed", "")[:120])
    s = A.load_state()
    used = [p for p in s.get("proposals") or [] if p.get("used_at")]
    check("提议被标记已用", len(used) == 1, str(s.get("proposals")))

    # ── [E] 每日上限 ────────────────────────────────────────
    print("\n[E] 每日上限到了就停")
    A._limits = lambda: {**CFG, "max_per_day": 1}
    s = A.load_state()
    s["count_today"] = 1
    s["day"] = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
    A._save(s)
    out = A.tick(store=st, log=lambda m: None)
    check("跳过", bool(out.get("skipped")), str(out))
    check("理由说上限", "上限" in out["skipped"], out["skipped"])

    print("\n[E2] 跨日清零必须落盘，后续 load_state 不能捡回旧计数")
    A._limits = lambda: {**CFG, "interval_s": 999999}
    s = A.load_state()
    s.update({"day": "2000-01-01", "count_today": 91, "last_at": _now()})
    A._save(s)
    out = A.tick(store=st, log=lambda m: None)
    rolled = A.load_state()
    check("跨日但未到点也持久化新日期", rolled.get("day") == _now()[:10], str(rolled))
    check("跨日旧计数已清零", rolled.get("count_today") == 0, str(rolled))

    A._limits = lambda: {**CFG, "interval_s": 0, "max_per_day": 1}
    calls["disc"] = 0
    DISC.run = fake_disc
    try:
        first = A.tick(store=st, log=lambda m: None)
        counted = A.load_state()
        second = A.tick(store=st, log=lambda m: None)
    finally:
        DISC.run = real_disc
    check("新一天首轮放行", first.get("kind") == "discover", str(first))
    check("真实执行后计数为 1", counted.get("count_today") == 1, str(counted))
    check("第二轮被当天上限拦住", bool(second.get("skipped")), str(second))
    check("被拦轮次没有再次探索", calls["disc"] == 1, str(calls))
    research_cwd = Path(calls["cwd"])
    check("探索会话 cwd 位于运行态 research 目录",
          research_cwd.is_relative_to(Path(tmp) / "life" / "research"),
          calls["cwd"])
    check("探索会话不再以仓库根为 cwd",
          research_cwd.resolve() != A._stack().resolve(), calls["cwd"])

    # ── [F] 系统摘要 ────────────────────────────────────────
    print("\n[F] 系统摘要是可核对的事实")
    import agent_stack.ops.engine as EN
    real_resolve, real_holder = EN.resolve, EN.holder
    EN.resolve = lambda: {"engine": "flow", "why": "测试"}
    EN.holder = lambda: {"loop": "flow", "pid": 123, "at": "2026-11-04 10:00:00"}
    A.digest = _real_digest
    try:
        text = A.digest(st)
    finally:
        EN.resolve, EN.holder = real_resolve, real_holder
    for key in ("# 推进器", "# 设备", "# 服务", "# 最近事件", "# 模块规模"):
        check(f"摘要含 {key}", key in text, text[:200])
    check("摘要不把租约文件记录称为活跃持锁",
          "租约文件记录（不证明当前持锁）" in text
          and "租约持有者" not in text, text[:300])
    check("摘要读取租约记录的真实时间字段",
          "自 2026-11-04 10:00:00" in text, text[:300])
    check("摘要含 topic 账本分节",
          any(k in text for k in ("# 异常 topic", "# 在飞 topic",
                                  "# 最近收尾的 topic")), text[:300])
    check("摘要点名了 topic", "human-task" in text, text[:300])
    check("摘要长度受控", len(text) <= 7000, str(len(text)))

    # ── [H] 每条 FAILED 只当一次种子 ────────────────────────
    print("\n[H] 失败模式：一条旧失败只当一次种子，且挑最近更新的那条")
    # 实测形状（2026-11-04 的 `~/life/autonomy.jsonl`）：六行里五行是同一条
    # 「wp7e-ops-kit 规划多轮未通过」。FAILED 是一条不会自己消失的账，而
    # `_pick_seed` 原来每次都取列表最后一条——于是自主线对着一条三周前的
    # 旧失败打了五夜转，一次网页/GitHub 探索都没有发生。
    s = A.load_state()
    s.update({"proposals": [], "failure_seed": [], "count_today": 0})
    A._save(s)
    # 只清 state.proposals 不够：_sync_proposals 会把进化账本里未终局的
    # 提议投影回来。[D] 管理者的内部指标提议（最大模块）是否合格取决于
    # 最大模块在不在冻结区——quad_runner 在（flow/quad_*.py），
    # swarm_doctor 不在；后者合格时会合法抢占失败种子用完后的轮换位，
    # 那是产品优先级（提议 > 轮换）正确，本节测的是失败种子退休，
    # 须把账本残留提议一并终局隔离，不能靠冻结区巧合保持队列为空。
    from agent_stack.flow import evolution as _EV
    for _p in _EV.pending():
        _EV.mark_evaluation_failed(str(_p["id"]), note="[H] 测试隔离")
    A._limits = lambda: dict(CFG)
    for _n in ("zz-old", "newer"):
        st.create(_n, f"目标 {_n}", tag_for("autonomous"))
        st.set_phase(_n, TopicPhase.FAILED.value,
                     closed_reason="规划多轮未通过",
                     failed_at_phase=TopicPhase.PLANNING.value)
    # 字典序 `newer` < `zz-old`：按名字取最后一条会选中**更旧**的那个。
    # 把 zz-old 的 updated_at 拨回三周前，让"最近更新"和"字典序最后"分开；
    # 不分开的话这两条断言会同时绿，换实现时也看不出错。
    _p = st.dir("zz-old") / "meta.json"
    _d = json.loads(_p.read_text(encoding="utf-8"))
    _d["updated_at"] = "2026-10-13 00:00:00"
    _p.write_text(json.dumps(_d, ensure_ascii=False), encoding="utf-8")

    seeds_seen: list[str] = []
    rounds_seen: list[object] = []
    retired: list[list] = []      # 每一班**结束时**的退休名单，不是最后一班的

    def _disc_reject(**kw):
        seeds_seen.append(str(kw.get("seed", "")))
        rounds_seen.append(kw.get("max_rounds"))
        return type("D", (), {"ok": False, "topic": None, "finding": None,
                              "note": "桩：这一版没通过"})()

    import agent_stack.flow.discovery as DISC2
    real_disc2 = DISC2.run
    DISC2.run = _disc_reject
    try:
        h1 = A.discover_tick(store=st, log=lambda m: None)
        retired.append(A.load_state().get("failure_seed"))
        h2 = A.discover_tick(store=st, log=lambda m: None)
        retired.append(A.load_state().get("failure_seed"))
        h3 = A.discover_tick(store=st, log=lambda m: None)
        retired.append(A.load_state().get("failure_seed"))
    finally:
        DISC2.run = real_disc2
    check("第一次挑的是最近更新的那条失败（不是字典序最后的旧账）",
          h1["source"] == "failure" and "newer" in seeds_seen[0],
          f"{h1['source']}｜{seeds_seen[0][:80]}")
    check("种子带着失败现场：原因与卡住的阶段",
          "规划多轮未通过" in seeds_seen[0]
          and TopicPhase.PLANNING.value in seeds_seen[0],
          seeds_seen[0][:160])
    check("探索**没成功**也照样退休它（只在成功时记就是永远可以重查）",
          retired[0] == ["newer"], str(retired[0]))
    check("这条路径的审查轮数来自 autonomy.discovery_rounds（键名易混，接线是真的）",
          rounds_seen[0] == CFG["discovery_rounds"], str(rounds_seen))
    check("第二条失败只用一次：轮到更早的那条",
          h2["source"] == "failure" and "zz-old" in seeds_seen[1],
          f"{h2['source']}｜{seeds_seen[1][:80]}")
    check("两条都用完 → 回到轮换方向（不再对着旧失败打转）",
          h3["source"] == "rotation" and retired[1] == ["newer", "zz-old"],
          f"{h3['source']}｜{retired[1]}")
    check("流水记下了这一轮的种子来源（排查时能看出是不是又在打转）",
          [r.get("from_failure") for r in A._state().read_lines(A.LOG_NAME)][-3:]
          == ["newer", "zz-old", ""],
          str([r.get("from_failure") for r in
               A._state().read_lines(A.LOG_NAME)][-3:]))
    # 对照：拦下来的是**退休名单**，不是巧合。同一份账本，名单里有没有它，
    # 结果就必须不一样——否则这三条断言只是在读运气。
    _tried = {"proposals": [], "failure_seed": []}
    _held = {"proposals": [], "failure_seed": ["newer"]}
    check("对照：名单为空时 `newer` 仍是候选（名单才是那条闸）",
          A._pick_seed(st, dict(_tried))[3] == "newer"
          and A._pick_seed(st, dict(_held))[3] == "zz-old",
          f"{A._pick_seed(st, dict(_tried))[3]}｜{A._pick_seed(st, dict(_held))[3]}")
    check("退休名单有上界（FAILED 会一直涨，不能把它变成第二本账）",
          len(A._retire([f"f{i}" for i in range(30)], "last")) == 20
          and A._retire(["a", "b"], "a") == ["a", "b"],
          str(A._retire([f"f{i}" for i in range(30)], "last")))

    # ── [I] 知识注入与产出账（自进化的两格账）────────────────
    print("\n[I] 知识库注入探索起点 + 交付产出账（来源归因）")
    kdir = Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "knowledge"
    kdir.mkdir(parents=True, exist_ok=True)
    (kdir / "20261101-skill-verify-hook.md").write_text(
        "# skill-reuse: verify hook 的写法\ngit hook 必须同时检查存在性与可执行位，"
        "test -f 加 test -x，缺一不可。\n", encoding="utf-8")
    (kdir / "20261102-fail-llmhub-429.md").write_text(
        "# fail: llmhub 429\n连续 429 时先退避再换家族，别对着死上游重试。\n",
        encoding="utf-8")
    ctx1 = A.knowledge_context("给 myproj 加 git verify hook")
    check("相关沉淀被检索到（词重叠命中）",
          "verify-hook" in ctx1 and "git hook" in ctx1, ctx1[:160])
    check("不相关的沉淀不硬塞", "429" not in ctx1, ctx1[:160])
    # 中文 2-gram：写一条纯中文经验，用不同措辞的中文查询命中它
    (kdir / "20261103-domain-rate-limit.md").write_text(
        "# domain: 上游限速的处理原则\n遇到限流要先退避再换家族，"
        "连续重试只会更糟。\n", encoding="utf-8")
    ctx_cn = A.knowledge_context("免费上游限速该怎么处理")
    check("中文 2-gram 命中（不同措辞的同主题）",
          "rate-limit" in ctx_cn and "限流" in ctx_cn, ctx_cn[:160])
    check("命中计数进了 state（记忆生命周期可见）",
          bool((A.load_state().get("knowledge_hits") or {})), "")
    check("空知识库/无命中返回空串（探索者拿到干净起点）",
          A.knowledge_context("完全无关的一个陌生领域问题量子" ) == ""
          or "429" not in A.knowledge_context("完全无关的一个陌生领域问题量子"),
          A.knowledge_context("完全无关的一个陌生领域问题量子")[:80])

    stA = TopicStore(Path(os.environ["AGENT_STACK_TOPICS"]))
    stA.create("tp-1", "给 git 仓库加 verify hook", tag_for("autonomous"))
    stA.set_phase("tp-1", TopicPhase.CLOSED.value,
                  rounds={"planning": 2, "running": 3, "final_review": 1},
                  assembly_model="test-model")
    stA.append_event("tp-1", {"event": "plan.review",
                              "defects": ["a.txt:1 缺验收命令", "写集越界"]})
    A.note_integrated(stA, "tp-1", origin="manager")
    A.note_integrated(stA, "tp-2", origin="autonomous")   # 无 meta 的容错路径
    stat = A.status()
    check("产出账累计交付数", stat["landed"]["total"] == 2, str(stat["landed"]))
    check("按 origin 分列",
          stat["landed"]["by_origin"] == {"manager": 1, "autonomous": 1},
          str(stat["landed"]["by_origin"]))
    check("质量维度：轮数入账（平均 = 6/2）",
          stat["landed"]["avg_rounds"] == 3.0, str(stat["landed"]))
    # 知识沉淀（写路径）：交付 → knowledge 条目 → 下次探索检索得到
    landings = list((Path(os.environ["AGENT_STACK_LIFE_DIR"])
                     / "knowledge").glob("*-landing-tp-1.md"))
    check("交付后知识条目落盘", len(landings) == 1, str(landings))
    body = landings[0].read_text(encoding="utf-8") if landings else ""
    check("条目带轮数与缺陷（事实来自账本，不是编的）",
          "verify hook" in body and "final_review 1 轮" in body
          and "缺验收命令" in body, body[:200])
    back = A.knowledge_context("给 git 仓库加 verify hook 的回归")
    check("下一次探索能检索到这条沉淀（闭环闭合）",
          "landing-tp-1" in back, back[:160])
    # 上限：landing 条目最多 100，超出删最旧
    kdirA = Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "knowledge"
    olds = sorted(kdirA.glob("*-landing-*.md"))
    for i in range(102):
        (kdirA / f"20260101-000{i % 10}-landing-old{i:03d}.md").write_text(
            "x", encoding="utf-8")
    A.note_integrated(stA, "tp-1", origin="manager")
    left = list(kdirA.glob("*-landing-*.md"))
    check("landing 上限 100（超出删最旧，不变成第二本审计账）",
          len(left) <= 100, str(len(left)))
    # 立项来源归因：discover_tick 记 topics_src → note_integrated 消费
    st9 = A.load_state()
    st9["topics_src"] = {"tp-3": "manager"}
    A._save(st9)
    A.note_integrated(stA, "tp-3", origin="manager")
    st9 = A.load_state()
    check("来源归因落到 by_source（管理者提议这条线真的在产出）",
          st9["landed_by_source"].get("manager") >= 1, str(st9.get("landed_by_source")))
    check("归因表有上界（不变成第二本审计账）",
          len(st9["topics_src"]) <= 50, str(len(st9["topics_src"])))

    # ── [J] 失败自动复盘重试（高自主：能不转人工就不转人工）────
    print("\n[J] failed 自动带缺陷教训重试；超限→吃透一次再转人工")
    real_limits = A._limits
    A._limits = lambda: {**A.DEFAULTS, "lessons": False}   # 教训单独测（防触网）
    try:
        # 独立 topics 根：不与前面小节留下的 failed 旧账（zz-old 等）混在
        # 一起——retrial 的选择是确定性的（优先级+最新），但测试要的是
        # "只有 afail 一个候选"的干净场景。
        jroot = Path(os.environ["AGENT_STACK_TOPICS"] + "-j")
        jroot.mkdir(parents=True, exist_ok=True)
        stJ = TopicStore(jroot)
        stJ.create("afail", "目标 X", tag_for("autonomous"))
        stJ.set_phase("afail", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.PLANNING.value,
                      closed_reason="规划多轮未通过")
        stJ.append_event("afail", {"event": "plan.review",
                                   "defects": ["目标点名的产物没被写集覆盖"]})
        rJ = A.retrial_tick(stJ)
        # legacy 引擎已删除：intake.retry 对 legacy 明确拒绝，自动重试
        # 不得把账本 topic 假装推进回失败阶段（Quad 失败走
        # quad-escalation-resolve 受控重开，不走这条 legacy 路）。
        check("legacy failed 被明确拒绝不推进（引擎已删）",
              rJ.get("topic") != "afail"
              and stJ.load("afail").phase == TopicPhase.FAILED.value,
              str(rJ))
        tJ = stJ.load("afail")
        check("缺陷清单进了 review_feedback（生产者开跑即见）",
              "产物没被写集覆盖" in (tJ.review_feedback or {}).get("plan", ""),
              str(tJ.review_feedback))
        check("legacy 拒绝不烧重试计数且进冷却",
              int(tJ.auto_retries) == 0
              and int(tJ.auto_backoff_s or 0)
              >= int(A._limits()["auto_retry_cooldown_s"]),
              f"{tJ.auto_retries}/{tJ.auto_backoff_s}")
        check("流水有 auto_retry_refused 行（拒绝留痕不静默）",
              "auto_retry_refused" in (Path(os.environ["AGENT_STACK_LIFE_DIR"])
                                       / "autonomy.jsonl").read_text(encoding="utf-8"), "")
        # 上限分支要"failed 且 auto_retries>=max"才走得到——tick1 重试后
        # afail 已回到 planning（不再是候选），所以这里另造一条直达人心的。
        # 2026-11-07 跳过续做口径：无可交付 → 计数重置 + 指数冷却，
        # failed 不再是"等人"的终点，只是慢下来的自愈。
        stJ.create("afail3", "目标 Z", tag_for("autonomous"))
        stJ.set_phase("afail3", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.PLANNING.value,
                      closed_reason="规划多轮未通过", auto_retries=99)
        rJ2 = A.retrial_tick(stJ)
        check("重试额度用尽 → 不再立刻重试（进指数冷却）",
              rJ2.get("topic") != "afail3", str(rJ2))
        tJr = stJ.load("afail3")
        check("无可交付 → 计数重置 + backoff 拉长（failed 不是终点）",
              int(tJr.auto_retries) == 0
              and int(getattr(tJr, "auto_backoff_s", 0) or 0) > 0,
              f"{tJr.auto_retries}/{getattr(tJr, 'auto_backoff_s', None)}")
        # 有可交付 → 跳过续做：取消未完成，部分交付关闭（不交人）
        stJ.create("afail2", "目标 Y", tag_for("autonomous"))
        stJ.set_phase("afail2", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.RUNNING.value,
                      closed_reason="RUNNING 轮数用尽", auto_retries=99)
        stJ.save_workstreams("afail2", [
            Workstream(id="g1", topic="afail2", part="成了", agent="executor",
                       write_set=["a"], state="succeeded"),
            Workstream(id="g2", topic="afail2", part="没完", agent="executor",
                       write_set=["b"], state="blocked", rounds={"r": 3}),
        ])
        A.retrial_tick(stJ)
        tJ3 = stJ.load("afail2")
        check("有可交付 → 进入整体评审，不能直接关闭",
              tJ3.phase == TopicPhase.ASSEMBLING.value
              and "原目标" in tJ3.review_feedback.get("assembly", ""),
              f"{tJ3.phase}|{tJ3.closed_reason}")
        wss3 = stJ.load_workstreams("afail2")
        check("未完成的工作流被取消（不陪葬也不等人）",
              any(w.state == "cancelled" for w in wss3),
              str([(w.id, w.state) for w in wss3]))
        # （Epic 接力断言已随 epic 退役——2026-11-19。跳过续做关闭路径
        # 由下面 partial_review/人工终止断言继续覆盖。）
        stJ.create("afail4", "目标 U", tag_for("autonomous"))
        stJ.set_phase("afail4", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.RUNNING.value,
                      closed_reason="RUNNING 轮数用尽", auto_retries=99)
        stJ.save_workstreams("afail4", [
            Workstream(id="h1", topic="afail4", part="成了", agent="executor",
                       write_set=["a"], state="succeeded"),
            Workstream(id="h2", topic="afail4", part="没完", agent="executor",
                       write_set=["b"], state="blocked", rounds={"r": 1}),
        ])
        A.retrial_tick(stJ)
        check("跳过续做关闭 → assembling（终审未过不闭环）",
              stJ.load("afail4").phase == "assembling",
              stJ.load("afail4").phase)
        check("流水有 partial_review 行",
              "partial_review" in (Path(os.environ["AGENT_STACK_LIFE_DIR"])
                                  / "autonomy.jsonl").read_text(encoding="utf-8"),
              "")
        check("人按『人工终止』的失败永不自动碰",
              not A.retrial_tick(_failed_manual(stJ)).get("topic"), "")
        # 拒收不堵队列（2026-11-10）：intake.retry 拒收只跳过它自己，
        # 后面的候选仍被逐个处理——旧版直接 return，一个老账挡死整条
        # 自愈线。legacy 删除后所有 legacy 候选都会被拒收，核心行为
        # 变成：同 tick 内每个候选都被拒收留痕+进冷却，无一被堵在
        # 队首后面；Quad 盖戳的 failed 则完全不进这条 legacy 路
        # （受控重开归 quad-escalation-resolve），也不堵队列。
        stJ.create("qfail", "目标 Q", tag_for("autonomous"))
        stJ.set_phase("qfail", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.PLANNING.value,
                      closed_reason="规划多轮未通过",
                      engine_version="quad_step_v1",
                      updated_at="2099-01-02 00:00:00")
        stJ.create("anophase", "目标 W", tag_for("autonomous"))
        stJ.set_phase("anophase", TopicPhase.FAILED.value,
                      closed_reason="规划多轮未通过",
                      updated_at="2099-01-01 00:00:00")
        stJ.create("afail9", "目标 V", tag_for("autonomous"))
        stJ.set_phase("afail9", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.PLANNING.value,
                      closed_reason="规划多轮未通过")
        rX = A.retrial_tick(stJ)
        refused_topics = {
            json.loads(ln).get("topic")
            for ln in (Path(os.environ["AGENT_STACK_LIFE_DIR"])
                       / "autonomy.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip() and json.loads(ln).get("kind") == "auto_retry_refused"}
        check("拒收的候选不堵队列：后面的 failed 仍被逐个拒收进冷却",
              {"anophase", "afail9"} <= refused_topics
              and int(stJ.load("afail9").auto_backoff_s or 0)
              >= int(A._limits()["auto_retry_cooldown_s"])
              and stJ.load("afail9").phase == TopicPhase.FAILED.value,
              f"{rX} refused={sorted(refused_topics)}")
        check("Quad 盖戳 failed 不进 legacy 自动重试（不碰也不堵）",
              "qfail" not in refused_topics
              and stJ.load("qfail").phase == TopicPhase.FAILED.value
              and int(stJ.load("qfail").auto_retries or 0) == 0,
              str(stJ.load("qfail").phase))
        check("拒收留了痕（autonomy.jsonl 有 refused 行）",
              "auto_retry_refused" in (Path(os.environ["AGENT_STACK_LIFE_DIR"])
                                       / "autonomy.jsonl").read_text(encoding="utf-8"),
              "")
        check("拒收候选进入冷却，不每分钟重复刷拒绝",
              int(stJ.load("anophase").auto_backoff_s or 0)
              >= int(A._limits()["auto_retry_cooldown_s"]),
              str(stJ.load("anophase").auto_backoff_s))
        # 理性上升（2026-11-10 口径）：冷却重置攒满 3 轮仍无进展 →
        # needs-human 出现 exhausted-escalation 行（带「自动已尽力」史）。
        life_dir = Path(os.environ["AGENT_STACK_LIFE_DIR"])
        rows = []
        for i in range(3):
            rows.append(json.dumps({"kind": "auto_retry_reset",
                                    "topic": "afail10", "backoff_s": 3600},
                                   ensure_ascii=False))
        (life_dir / "autonomy.jsonl").open("a", encoding="utf-8").write(
            "\n".join(rows) + "\n")
        stJ.create("afail10", "目标 T", tag_for("autonomous"))
        stJ.set_phase("afail10", TopicPhase.FAILED.value,
                      failed_at_phase=TopicPhase.PLANNING.value,
                      closed_reason="规划多轮未通过", auto_retries=99,
                      recovery_resets=2)
        rE = A.retrial_tick(stJ)
        nh = (life_dir / "needs-human.jsonl")
        nh_rows = [json.loads(x) for x in
                   nh.read_text(encoding="utf-8").splitlines() if x.strip()] \
            if nh.exists() else []
        esc = [r for r in nh_rows
               if r.get("topic") == "afail10"
               and r.get("kind") == "exhausted-escalation"]
        check("冷却重置 3 轮后隔离归档，不新增待人工或假成功",
              not esc and stJ.load("afail10").phase == "quarantined",
              str(nh_rows[-1] if nh_rows else "无")[:160])
        check("上升后不再立刻重试（额度仍满，等冷却或人）",
              rE.get("topic") != "afail10", str(rE))
        # 面板开关：关掉后不重试（恢复 _limits 前，auto_retry 仍在桩里）
        A._limits = lambda: {**A.DEFAULTS, "lessons": False, "auto_retry": False}
        check("面板关掉自动重试 → skipped 指向开关",
              "面板已关" in str(A.retrial_tick(stJ).get("skipped", "")),
              str(A.retrial_tick(stJ)))
    finally:
        A._limits = real_limits

    # ── [K] 教训提炼挂接在交付上（lessons on + FakeLLM）────────
    print("\n[K] 交付 → 教训落盘（FakeLLM，不触网）")
    real_limits = A._limits
    real_llm = None
    try:
        A._limits = lambda: {**A.DEFAULTS, "lessons": True}
        import agent_stack.flow.lessons as LS

        calls = []

        class FakeLLM:
            def complete_json(self, prompt, **kw):
                calls.append(prompt)
                return ('{"category":"planning","principle":"规划前先逐条核对'
                        '目标点名的产物是否被写集覆盖，缺一个都要在材料里标出",'
                        '"why":"缺少覆盖检查会让返工发生在实现之后，成本最高",'
                        '"compare":"旧做法只核对标题；新做法逐条核对目标产物，'
                        '多花一分钟省一轮返工",'
                        '"applies":["目标点名了具体产物时"],'
                        '"avoid":["纯探索无明确产物时"],"evidence":["轮数账"],'
                        '"same_as":""}')

        stK = TopicStore(Path(os.environ["AGENT_STACK_TOPICS"]))
        stK.create("k-land", "K 目标", tag_for("human"))
        stK.set_phase("k-land", TopicPhase.CLOSED.value, rounds={"planning": 2})
        # 面板 lessons=True（上面打桩），llm 注入 FakeLLM——note_integrated
        # 内部延迟构造 complete_json，无法注入……改直接调 LS.distill 钉提炼，
        # note_integrated 的挂接由「面板开关是否被读」这一格保证。
        rK = LS.distill(stK, "k-land", kind="landed",
                        life_dir=Path(os.environ["AGENT_STACK_LIFE_DIR"]),
                        llm=FakeLLM().complete_json)
        check("教训落盘（category 文件）", rK.get("ok")
              and (Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "knowledge"
                   / "lesson-planning.md").is_file(), str(rK))
        _lesson_txt = ((Path(os.environ["AGENT_STACK_LIFE_DIR"]) / "knowledge"
                        / "lesson-planning.md").read_text(encoding="utf-8"))
        check("教训带为什么/对比（RSI 不只看结果）",
              "为什么" in _lesson_txt and "对比" in _lesson_txt,
              _lesson_txt[:300])
        check("知识检索能命中教训（闭环）",
              "lesson" in A.knowledge_context("规划 目标 产物 覆盖")
              or "lesson" in str(A.knowledge_context("规划 目标 产物 覆盖")),
              A.knowledge_context("规划 目标 产物 覆盖")[:120])
        # 打回路径：principle 含文件名 → 拒两次 → 不落盘
        class BadLLM:
            def complete_json(self, prompt, **kw):
                calls.append(prompt)
                return '{"category":"execution","principle":"要修改 runner.py 的循环","applies":["x"],"evidence":[]}'
        rK2 = LS.distill(stK, "k-land", kind="landed",
                         life_dir=Path(os.environ["AGENT_STACK_LIFE_DIR"]),
                         llm=BadLLM().complete_json)
        check("含具体文件名的原则被拒（防过拟合闸真的拦）",
              not rK2.get("ok") and "路径" in (rK2.get("why") or ""),
              str(rK2))
        check("打回时把拒因喂回给模型",
              "被拒" in calls[-1], calls[-1][-120:])
    finally:
        A._limits = real_limits

    # ── [I] 探索者也能提议 topic（2026-11-07 用户口径）────────
    print("\n[I] 探索者顺带提议入种子库，优先级介于管理者与失败之间")
    from agent_stack.agents.explorer import parse_finding
    st0 = A.load_state()
    st0["proposals"] = []
    A._save(st0)  # 清掉前面段落遗留的提议，优先级断言才可判定
    n = A.note_explorer_proposals([
        {"problem": "GitHub 有个 X 项目可在 4GB 树莓派落地",
         "proposal": "评估并引入 X 的沙箱方案",
         "evidence": ["https://github.com/x/y"],
         "expected_benefit": "沙箱启动快 3 倍",
         "risks": ["内存占用"]},
        {"problem": "", "proposal": "空 problem 要被丢掉"},
        {"problem": "缺 proposal 的也要被丢掉"},
        "不是字典的也要被丢掉",
    ])
    check("合法提议入库（脏条目丢弃）", n == 1, str(n))
    fI = parse_finding(
        '{"problem":"p","evidence":["e1","e2"],"proposal":"x",'
        '"extra_proposals":[{"problem":"q","proposal":"r"},{"problem":""}]}')
    check("Finding 携带 extra_proposals 且过滤空条目",
          fI is not None and len(fI.extra_proposals) == 1,
          str(fI.extra_proposals if fI else None))
    stI = A.load_state()
    ex = [p for p in stI["proposals"] if p.get("source") == "explorer"]
    check("入库带 source=explorer", len(ex) == 1, str(len(ex)))
    seedI, srcI, pidI, _ = A._pick_seed(st, stI)
    check("探索者提议成为种子（无管理者提议时优先于失败/轮换）",
          srcI == "explorer", srcI)
    n2 = A.note_explorer_proposals([
        {"problem": "GitHub 有个 X 项目可在 4GB 树莓派落地",
         "proposal": "评估并引入 X 的沙箱方案"}])
    check("重复 problem 去重", n2 == 0, str(n2))
    stI2 = A.load_state()
    for p in stI2["proposals"]:
        p["used_at"] = "2026-11-07 00:00:00"
    A._save(stI2)
    _, srcI3, _, _ = A._pick_seed(st, A.load_state())
    check("用过的提议不再选中", srcI3 not in ("manager", "explorer"), srcI3)

    print("\n[M] 管理者快速体检：无工具补全先给结论")
    import agent_stack.agents.manager as MGR2

    class FastLLM:
        def complete_json(self, prompt, **kw):
            return {"verdict": "degraded",
                    "observations": ["q1 处于 quarantined，占着账本"],
                    "problems": [{"where": "q1", "what": "卡在 running",
                                  "impact": "占队列", "fix": "retry 或隔离"}],
                    "proposals": [{"problem": "失败不收敛",
                                   "proposal": "补一次巡检",
                                   "evidence": ["q1"]}]}

    repM = MGR2.Manager().review_flow(material="q1 quarantined",
                                      llm=FastLLM(), log=lambda m: None)
    check("快速路径直接给出 verdict", repM.get("verdict") == "degraded",
          str(repM)[:200])
    check("快速路径保留问题与提议",
          len(repM.get("problems") or []) == 1
          and len(repM.get("proposals") or []) == 1, str(repM)[:300])
    check("快速路径记录模型来源", repM.get("_model") == "fast",
          str(repM.get("_model")))
    finds = MGR2.to_findings(repM)
    check("problems 也转成 Finding（不只看 proposals）",
          len(finds) == 2 and any("q1" in f.problem for f in finds),
          str([f.problem[:60] for f in finds]))

    # ── [Z] DISK-LOW 旗暂停自主新活 ─────────────────────────
    print("\n[Z] 磁盘低水位旗暂停新立项/探索")
    A._limits = lambda: dict(CFG)
    _flag = Path(tmp) / "life" / "DISK-LOW"
    _flag.write_text('{"free_mb": 10, "floor_mb": 2048}', encoding="utf-8")
    try:
        out = A.tick(store=st, log=lambda m: None)
        check("DISK-LOW 旗在时 tick 跳过新活",
              "DISK-LOW" in str(out.get("skipped") or ""), str(out))
    finally:
        _flag.unlink(missing_ok=True)
    check("旗撤下后文件不存在（恢复自动续的前提）", not _flag.exists(), "")

finally:
    for k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR"):
        os.environ.pop(k, None)
    shutil.rmtree(tmp, ignore_errors=True)


print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
