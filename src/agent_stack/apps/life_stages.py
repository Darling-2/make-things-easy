"""好奇/假设实验、Quad 项目复盘与落地阶段（自 scripts/life.py 拆出）。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

from agent_stack.apps.life_runtime import host as _H


def run_curiosity(seed_id: str = "", dry_run: bool = False) -> dict:
    """跑一次好奇：1 次搜索（可选）+ 1 次模型调用。

    产出两份东西，都不改代码：
      ~/life/knowledge/<date>-<slug>.md   调研（带来源）
      ~/life/hypotheses.jsonl             一条可验证假设

    为什么不直接落地改动：好奇的命中率天然低于修 bug。强制"每次好奇都要
    有改动"，它就会为了交差而编造改动——那比不探索更糟。先记录认识，
    由后续 capability / meta 决定要不要真做。
    """
    import curiosity as CUR

    c = _H().cfg()
    seed = None
    if seed_id:
        seed = next((s for s in CUR.seeds() if s["id"] == seed_id), None)
    print(f"[curiosity] 种子：{(seed or {}).get('id') or '（自动挑最久没碰的）'}")

    def _chat(prompt: str, timeout: int = 180, max_tokens: int = _H()._TB.JSON_TOKENS) -> str:
        return _H().chat(c["proposer_model"], prompt, timeout,
                    "只输出 JSON 对象，不要任何其他内容。", max_tokens=max_tokens,
                    agent=f"life:{c['proposer_model']}")

    if dry_run:
        print("[curiosity] dry-run：不实际调用")
        return {"stage": "curiosity", "ok": True, "dry_run": True}

    r = CUR.explore(_chat, seed)
    if not r:
        # **这不是失败**。三种情况：没有种子、模型暂时不可用、最近 7 天
        # 已经查过同类（新颖性闸门）。把它当失败会让串行推进器误判成
        # "审查没过"从而停下来——实测（01:41）就这么误判过一次。
        #
        # 具体是哪一种由 curiosity 自己说清楚。合成一句"无种子 / 模型不可用 /
        # 最近查过同类"等于什么都没说，排查时只能猜。
        why = CUR.last_reason() or "未知"
        print(f"[curiosity] 本次没有产出：{why}")
        return {"stage": "idle", "reason": f"好奇没有产出（{why}）"}

    print(f"[curiosity] 联网={'是' if r['web'] else '否'}"
          + (f"｜来源 {len(r['sources'])} 条" if r["sources"] else ""))
    print(f"[curiosity] 新认识：{r['insight'][:150]}")
    print(f"[curiosity] 差在哪：{r['gap'][:120]}")
    print(f"[curiosity] 假设：{r['hypothesis'][:150]}")
    print(f"[curiosity] 怎么测：{r['test'][:120]}")
    print(f"[curiosity] 值得试={r['worth_trying']} → {r['knowledge']}")
    return {"stage": "curiosity", "ok": True, "web": r["web"],
            "insight": r["insight"], "hypothesis": r["hypothesis"],
            "worth_trying": r["worth_trying"], "knowledge": r["knowledge"]}


def _select_hypothesis(hid: str, HYP):
    """按 id 取指定假设；否则取待验证队列第一条，没有则 None。"""
    if hid:
        return next((x for x in HYP.load() if x.get("id") == hid), None)
    cands = HYP.pending()
    return cands[0] if cands else None


def _print_hypothesis_run(r: dict, tag: str) -> None:
    """打印一次真实验证的结果行（rc/输出/说明）。"""
    print(f"[hypothesis] 结果：{tag}"
          + (f"（rc={r.get('rc')}，{r.get('secs')}s）"
             if r.get("rc") is not None else ""))
    if r.get("out"):
        print(f"[hypothesis] 输出：{str(r['out'])[:160].replace(chr(10), ' / ')}")
    if r.get("why"):
        print(f"[hypothesis] 说明：{r['why']}")


def _untested_outcome(h: dict, r: dict) -> dict:
    """no-cmd：没验成，单独 stage，不涨 done 也不计三振。"""
    return {"stage": "untested", "ok": False, "verdict": "no-cmd",
            "hypothesis": h.get("hypothesis") or "",
            "reason": f"没验成（no-cmd）：{r.get('why') or '模型没压出命令'}"}


def _verified_outcome(h: dict, r: dict, tag: str, ok: bool) -> dict:
    """组装有真实执行的验证结果；失败时把原因带回。"""
    out = {"stage": "hypothesis", "ok": ok, "verdict": tag,
           "hypothesis": h.get("hypothesis") or ""}
    if not ok:
        # 失败原因必须跟着返回。推进器只打印 error/note/reason，
        # 都不给的话日志里就只剩「未通过」两个字——实测 02:18 就是这样，
        # 还得回头翻 hypothesis-results.jsonl 才知道是 rc=127 命令不存在。
        out["reason"] = f"验证没跑成（{tag}）：{r.get('why') or r.get('out') or '无输出'}"
    return out


def run_hypothesis(hid: str = "", dry_run: bool = False) -> dict:
    """验一条好奇提出的假设：跑它的 test_cmd，记录 confirm/refute。

    为什么单列一步而不并进 curiosity：好奇是"想"，验证是"测"。
    混在一起的话，一次调用既要想又要跑命令，失败时分不清是模型不行
    还是命令不行；而且验证失败会把已经拿到的新认识一起丢掉。
    分开之后，"想清楚了但暂时测不了"也是有价值的产出。

    为什么 refute 不算失败：假设被推翻是**实验结果**，不是故障。
    把它当失败会让串行推进器三振停机——而推翻恰恰是最有信息量的结果。
    """
    import hypotheses as HYP

    h = _select_hypothesis(hid, HYP)
    if not h:
        print("[hypothesis] 没有待验证的假设")
        return {"stage": "idle", "reason": "没有待验证的假设"}

    print(f"[hypothesis] 验：{(h.get('hypothesis') or '')[:110]}")
    print(f"[hypothesis] 命令：{(h.get('test_cmd') or '（无）')[:110]}")
    if dry_run:
        print("[hypothesis] dry-run：不实际执行")
        return {"stage": "hypothesis", "ok": True, "dry_run": True}

    def _judge(prompt: str, timeout: int = 90, max_tokens: int = _H()._TB.JSON_TOKENS) -> str:
        judge_model = _H().cfg()["proposer_model"]
        return _H().chat(judge_model, prompt, timeout,
                    "只输出 JSON 对象，不要任何其他内容。", max_tokens=max_tokens,
                    agent=f"life:{judge_model}")

    r = HYP.run_one(h, _judge)
    tag = r["verdict"]
    # `no-cmd` 是"没能验"，不是"验完了"。原来它落在 ok=True 里，
    # 于是推进器的「累计完成 N 件」会把它算成一件成果——实测 2026-10-31
    # 02:20-02:25 之间 done 从 14 涨到 16，两件全是 no-cmd，一条假设都没测。
    # 这和 10-30 修的「空回复被当成成功」是同一个模式，换了个地方复发。
    #
    # 单独给一个 stage：既不算完成（不涨 done），也不算失败（不计三振），
    # 只是换下一件。理由见 conductor 里 `untested` 分支的注释。
    if tag == "no-cmd":
        print(f"[hypothesis] 结果：{tag}（没有可跑的命令，什么都没验证）")
        if r.get("why"):
            print(f"[hypothesis] 说明：{r['why']}")
        return _untested_outcome(h, r)
    # inconclusive 仍算完成：命令真跑了，只是输出与假设无关。
    # 那是一次**有结果**的验证（结果就是"这条假设目前判不了"），
    # 和"根本没跑"必须区分开。
    ok = tag not in ("failed", "timeout", "refused")
    _print_hypothesis_run(r, tag)
    return _verified_outcome(h, r, tag, ok)


def _quad_rc(topic) -> int:
    """Quad topic 状态 → 旧 pipeline rc 语义（life 推进器的既有契约）。

      0  closed 且完整交付（terminal_outcome 非 partial）
      2  部分交付 / 仍在推进未收口 / 预算·让位·人工暂停——不计失败、
         不涨 done（指标不虚高），下一轮复盘同目标幂等续提继续推进
      4  上游/后端不可用（paused_by=flow:upstream / flow:infra）——
         不是失败，一次 502 不该记进三振
      1  failed / quarantined（非 partial）/ cancelled——真失败

    `topic` 可为 Topic 对象或 dict（账本形状），只读 phase /
    terminal_outcome / paused_by 三格。
    """
    def _g(key: str) -> str:
        v = topic.get(key) if isinstance(topic, dict) else getattr(topic, key, "")
        return str(v or "")
    phase, outcome, paused_by = _g("phase"), _g("terminal_outcome"), _g("paused_by")
    if outcome == "partial":
        return 2
    if phase == "closed" or outcome == "succeeded":
        return 0
    if phase == "paused" and paused_by in ("flow:upstream", "flow:infra"):
        return 4
    if phase in ("failed", "quarantined") or outcome in ("failed", "cancelled"):
        return 1
    return 2


def _quad_topic_name(topic: str, goal: str, store) -> str:
    """自治落地的 Quad topic 名：优先复用项目名，撞账则派生稳定名。

    项目 topic 本身多半是旧账（无 unit_id）或目标与本次改进不同——
    `intake.submit(name=topic)` 会 fail-closed 拒绝撞名/旧账。派生名带
    goal 短哈希：同一改进重提落同一 topic（幂等续跑），不同改进各开
    一条，不覆盖项目账本。
    """
    from agent_stack.store.topic import goal_key
    if not store.exists(topic):
        return topic
    cur = store.load(topic)
    if str(cur.unit_id or "").strip() and goal_key(cur.goal) == goal_key(goal):
        return topic
    digest = hashlib.sha256(str(goal or "").strip().encode("utf-8")).hexdigest()
    return f"{topic}-auto-{digest[:8]}"


def _project_is_active(topic: str, idle) -> bool:
    return topic in {p["topic"] for p in idle.active_projects(limit=50)}


def _project_filter_failed(ideas: list[dict], r: dict, idle) -> list[dict]:
    _failed = {idle.goal_key(g) for g in (r.get("failed") or [])}
    if not _failed:
        return ideas
    _fresh = [i for i in ideas
              if idle.goal_key(i.get("goal") or i.get("title") or "") not in _failed]
    if len(_fresh) != len(ideas):
        print(f"[project] 滤掉 {len(ideas) - len(_fresh)} 条「刚失败过」的候选")
    if not _fresh:
        print("[project] 候选全是刚失败过的目标，本轮不动手（换角度前先别重复烧）")
    return _fresh


def run_project(topic: str, dry_run: bool = False) -> dict:
    """复盘一个项目，并把最有价值的一条改进交给 Quad 落地。

    两步分开是刻意的：
      1. 复盘（一次轻量模型调用）→ 产出 review-*.md + ideas.jsonl
      2. 落地（走 Quad intake）→ origin=autonomous 立项 + run_once 推进；
         经典 pipeline 已删除，Quad 是唯一交付引擎

    如果复盘认为"已经做到位"，就**不动手**——不为了消耗预算而制造工作。
    """
    import idle as IDLE

    c = _H().cfg()
    # **topic 被暂停/删掉了，就别再复盘它。**
    # 实测 2026-11-02 02:17：把 4 个验证用 topic 标成 paused 之后，conductor
    # 仍然锁着 `real` 每 60 秒复盘一次，而 project_review 对不在活跃列表的
    # topic 返回 None，于是日志写"复盘未产出（模型不可用或无结果）"——
    # **真实原因是"这个 topic 已暂停"，不是模型挂了**。
    # 日志说谎比不写更糟：它会让人去查上游，而问题在本地一行配置。
    if not _H()._project_is_active(topic, IDLE):
        print(f"[project] {topic} 已暂停或不在活跃列表，跳过（不调模型）")
        return {"stage": "idle", "topic": topic,
                "reason": f"{topic} 已暂停/不在活跃列表"}
    print(f"[project] 复盘 {topic} …")

    # 复盘的模型预算同样来自面板。原来这里和 idle.project_review 各写一个 180，
    # 于是 `timeout_budget.explore_note_s` 改了没有任何地方读它。
    _nt = int(c.get("explore_note_timeout") or 900)

    def _chat(prompt: str, timeout: int = 0, max_tokens: int = _H()._TB.JSON_TOKENS) -> str:
        return _H().chat(c["proposer_model"], prompt, timeout or _nt,
                    "只输出 JSON 对象，不要任何其他内容。", max_tokens=max_tokens,
                    agent=f"life:{c['proposer_model']}")

    r = IDLE.project_review(topic, _chat)
    if not r:
        # 这是「模型没给出可用结果」，不是「项目没问题」。归 infra：
        # conductor 对 infra 不计失败、退避后重试。原来返回 stage=project +
        # ok=False，会被计进三振——实测 2026-11-01 17:34 上游抖动时连撞两次，
        # 推进器差点进 30 分钟长冷却，而这期间它一件错事都没做。
        print("[project] 复盘未产出（模型不可用或无结果）")
        return {"stage": "infra", "topic": topic, "ok": False,
                "reason": "复盘未产出：模型不可用或无结果"}

    print(f"[project] 现状：{str(r.get('summary'))[:140]}")
    ideas = r.get("ideas") or []
    print(f"[project] 候选改进 {len(ideas)} 条 → {r.get('review')}")
    for i, idea in enumerate(ideas[:3], 1):
        print(f"          {i}. [{idea.get('value')}] {str(idea.get('title'))[:58]}")
    if not ideas:
        print("[project] 模型判断已做到位，本轮不动手（不为了花预算而造工作）")
        return {"stage": "project", "topic": topic, "ok": True, "acted": False}

    # **刚失败过的目标不要再跑一遍。**
    # 实测 2026-11-02 00:20：一个"写 .git/hooks/pre-commit"的任务连撞三轮
    # stalled（worktree 里 .git 是文件不是目录，建不出来），下一轮复盘又提出
    # 同一个目标——因为复盘只看现有产物，不看刚失败过什么。于是它在一件
    # 做不到的事情上无限循环，每圈 20 分钟。
    # 复盘阶段已经把"试过没成的"写进提示词了；这里是第二道闸：万一模型
    # 还是提了同一个，也不许再开一轮。
    ideas = _H()._project_filter_failed(ideas, r, IDLE)
    if not ideas:
        return {"stage": "idle", "topic": topic,
                "reason": "复盘提出的改进都是最近失败过的目标"}

    top = ideas[0]
    goal = str(top.get("goal") or top.get("title") or "")
    print(f"[project] 交给 Quad：{goal[:100]}")
    if dry_run:
        print("[project] dry-run：不实际落地")
        return {"stage": "project", "topic": topic, "ok": True,
                "acted": False, "would_run": goal}
    # **tier 不该由这里硬编码。**
    #
    # 原来写死 "T1"：于是带「重构」「多个文件」的目标也按 T1 跑。
    # 优先用 topic meta 里显式登记的 tier（人可以指定），没有就用
    # `flow/tier.decide_tier` 的同一套规则判（原 pipeline 判据，已迁移）。
    # tier 记进 intake note 供回溯；Quad 的拆分深度由分解闸按目标本身
    # 决定，不消费这个调度标签。
    _tier, _tier_why = _H()._project_tier(topic, goal)
    print(f"[project] 分级 {_tier}（{_tier_why}）")

    # **必须兜住**：落地路径任何异常都不该让整个生命循环退出。
    # 实测（2026-10-31 00:38）：经典 pipeline 抛 TypeError，life 进程
    # 直接 exit 1，systemd 把服务标成 failed，之后 39 分钟什么都没干。
    # 一个任务失败是**数据**，不是服务故障。Quad 路径同理兜住。
    res = _H()._project_submit(topic, goal, _tier)
    if isinstance(res, dict):
        return res
    quad_name, after, rc = res
    return _H()._project_result(topic, quad_name, rc, after)
