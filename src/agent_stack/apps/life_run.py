"""主循环编排：setup、候选收集/过滤、候选分派与尝试收口（自 scripts/life.py 拆出）。"""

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


def run(dry_run: bool = False, seed: str = "", if_idle: bool = True,
        topic: str = "") -> dict:
    """公开入口。**唯一契约收口点**。

    内部实现 `_run` 里有二十多处手写的 `return {"stage": ...}`，其中成功路径
    从来不写 `ok`——conductor 按 `r.get("ok")` 判，于是"合并成功"被记成失败。
    与其逐处改（改漏一处就复发），不如在这里统一补齐：`ok` 由 stage 推导，
    非法 stage 归为 error。conductor 只认 `outcome.is_success()`。
    """
    return _H().OUT.normalize(_H()._run(dry_run=dry_run, seed=seed,
                              if_idle=if_idle, topic=topic))


def _seed_findings(seed: str) -> list[dict]:
    # 人工指定问题：跳过观察，直接进流程。格式：标题|证据|验收标准
    parts = [p.strip() for p in seed.split("|")]
    while len(parts) < 3:
        parts.append("")
    findings = [{"id": "seeded", "severity": "medium",
                 "title": parts[0], "evidence": parts[1], "measurable": parts[2]}]
    print(f"[seed] {parts[0]}")
    return findings


def _observe_system_findings() -> list[dict]:
    facts = _H().observe()
    _H().write_json(_H().FINDINGS / f"{date.today().isoformat()}-{int(time.time())}.json", facts)
    return [f for f in _H().derive_findings(facts, persist=True)
            if f.get("actionable", True)]


def _explore_findings():
    # 探索性任务**排在系统自检前面**（项目改进收益开放，自检边际递减）。
    try:
        import idle as IDLE
        report = IDLE.explore_report()
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 探索性任务生成失败：{type(exc).__name__}: {exc}")
        report = {"candidates": [], "blocked": {}, "streak": 0,
                  "fingerprint": "", "next_eligible": None}
    explore = report.get("candidates") or []
    if not explore:
        print(f"[explore] 候选池见底（连续 {report.get('streak', 0)} 轮，"
              f"指纹 {report.get('fingerprint') or '?'}）：")
        for _k, _v in (report.get("blocked") or {}).items():
            print(f"          · {_k}={_v.get('state')}：{str(_v.get('why'))[:120]}")
        _ne = report.get("next_eligible")
        if _ne is not None:
            print(f"          最近一个冷却到期：{_ne / 60:.0f} 分钟后")
    return explore, report


def _filter_backoff(findings: list[dict], c0: dict):
    # 刚试过的问题直接跳过（不是排后面）——重复跑只是再烧一次额度
    backoff = int(c0.get("retry_after_hours", 12))
    fresh = [f for f in findings
             if not _H().recently_attempted(f["title"], backoff)
             and not _H().finding_recently_tried(f.get("id") or "", backoff)]
    skipped = len(findings) - len(fresh)
    if skipped:
        print(f"[skip] {skipped} 个问题在 {backoff}h 内已试过，跳过")
    if fresh:
        return fresh, None
    print("没有新的、值得动手的问题。")
    # 退避到期是一个可算的转移点：算"还剩多久"，不是窗口有多长。
    lefts = []
    for _f in findings:
        _age = _H().attempt_age(_f.get("title") or "", _f.get("id") or "")
        if _age is not None:
            lefts.append(max(0.0, float(backoff) * 3600 - _age))
    ne = min(lefts) if lefts else float(backoff) * 3600
    try:
        _rep = _H().explore_report()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（写不出来不影响睡）
        _rep = ""
        print(f"            ! 探索报告异常：{type(exc).__name__}")
    return None, {
        "stage": "idle",
        "reason": (f"{skipped} 个候选都在 {backoff}h 退避内"
                   f"（最早 {ne / 60:.0f} 分钟后解封）"
                   + (f"，已写探索报告 {_rep}" if _rep else "")),
        "next_eligible": ne}


def _apply_system_history(system_findings: list[dict]) -> None:
    # 系统自检的发现也吃同一份历史教训；降权量封顶 0.5。
    try:
        import idle as IDLE
        _recs = IDLE._archive_recent()
        for _f in system_findings:
            _pen, _why = IDLE._history_penalty(_f, _recs)
            _f["penalty"] = _pen
            _f["priority"] = round(float(_f.get("priority") or 0) - _pen, 4)
            if _pen:
                _f["penalty_reason"] = _why
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 系统发现的历史降权失败：{type(exc).__name__}")


def _apply_diversity_penalty(findings: list[dict]) -> None:
    # 单一 kind 垄断候选链 = 系统性重复劳动：按最近 40 次占比降权。
    try:
        _recent = [str(a.get("kind") or "") for a in
                   (_H().load_state().get("attempts") or [])[-40:] if a.get("kind")]
        if _recent:
            from collections import Counter as _C
            _cnt, _tot = _C(_recent), float(len(_recent))
            for _f in findings:
                _share = _cnt.get(str(_f.get("kind") or ""), 0.0) / _tot
                if _share >= 0.35:
                    _f["priority"] = round(float(_f.get("priority") or 0)
                                           - 3.0 * _share, 4)
                    _f["diversity"] = f"{_f.get('kind')} 占最近 {_share:.0%}"
                    print(f"[observe] 多样性降权：{_f['title'][:40]} → {_f['diversity']}")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 候选多样性降权失败：{type(exc).__name__}")


def _sort_findings(findings: list[dict], done: list[str]) -> None:
    SEV = {"high": 10.0, "medium": 5.0, "low": 0.0}
    findings.sort(key=lambda f: (1 if any(f["title"][:20] in d for d in done) else 0,
                                 -(SEV.get(f["severity"], 0.0)
                                   + float(f.get("priority") or 0))))


def _collect_findings(dry_run: bool, seed: str, c0: dict):
    if seed:
        return _H()._seed_findings(seed), None
    system_findings = _H()._observe_system_findings()
    explore_findings, report = _H()._explore_findings()
    findings = explore_findings + system_findings
    if not findings:
        print("没有任何可行动的问题（探索候选与系统自检都为空）。")
        # 把「下一次状态转移还要多久」交给 conductor。
        return None, {"stage": "idle", "reason": "候选池见底，系统自检也无发现",
                      "next_eligible": report.get("next_eligible")}
    fresh, early = _H()._filter_backoff(findings, c0)
    if early is not None:
        return None, early
    findings = fresh
    done = _H().seen_problems()
    _H()._apply_system_history(system_findings)
    _H()._apply_diversity_penalty(findings)
    _H()._sort_findings(findings, done)
    return findings, None


def _dispatch_candidate(cand: dict, dry_run: bool):
    kind = cand.get("kind")
    print(f"[observe] 试：{cand['title'][:70]}")
    if cand.get("penalty_reason"):
        print(f"          （降权 {cand.get('penalty')}：{cand['penalty_reason']}）")
    print(f"          证据：{str(cand.get('evidence') or '')[:150]}")
    # ── 项目复盘：走 Quad intake，**不走 life 的自改路径** ──
    if kind == "project" and cand.get("topic"):
        r = _H().run_project(cand["topic"], dry_run)
    elif kind == "curiosity":
        r = _H().run_curiosity(cand.get("seed") or "", dry_run)
    elif kind == "hypothesis":
        r = _H().run_hypothesis(cand.get("hypo") or "", dry_run)
    else:
        r = None
    if r is not None and r.get("stage") != "idle":
        # 记账：这一轮真的动了这一类。
        try:
            import idle as IDLE
            IDLE.record(kind)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 冷却记账失败：{type(exc).__name__}")
    return r


def _propose_checked(f0: dict, aid: str):
    prop = _H().propose(f0)
    if prop.get("kind") in ("error", None):
        print(f"[propose] 失败：{prop.get('reason')}")
        return f0, prop, {"stage": "propose", "error": prop.get("reason")}
    # 目标路径必须是文件路径（提案模型经常写成目录名或只写文件名）。
    fixes = _H().normalize_targets(prop)
    if fixes:
        print(f"[propose] 修正目标路径：{fixes[0]}")
    bad = [str(t.get("dest") or "") for t in (prop.get("targets") or [])
           if not _H().looks_like_file(str(t.get("dest") or ""))]
    if bad and prop.get("kind") in ("code", "system"):
        print(f"[propose] 目标不是文件路径：{bad[:3]}，带意见重提一次")
        f0 = {**f0, "evidence": (str(f0.get("evidence") or "")
                                + f"\n\n（上一版 targets 的 dest 不是文件路径：{bad[:3]}。"
                                  f"dest 必须是仓库内相对文件路径，例如 tests/x.py）")}
        prop = _H().propose(f0)
        if prop.get("kind") in ("error", None):
            print(f"[propose] 重提失败：{prop.get('reason')}")
            return f0, prop, {"stage": "propose", "error": prop.get("reason")}
        _H().normalize_targets(prop)
        bad2 = [str(t.get("dest") or "") for t in (prop.get("targets") or [])
                if not _H().looks_like_file(str(t.get("dest") or ""))]
        if bad2:
            print(f"[manual ] 两次都给不出文件路径：{bad2[:3]}，交给人")
            return f0, prop, {"stage": "manual", "proposal": prop}
    _H().write_json(_H().PROPOSALS / f"{aid}.json", prop)
    print(f"[propose] kind={prop.get('kind')} risk={prop.get('risk')}：{prop.get('problem')}")
    return f0, prop, None


def _gate_manual_proposal(prop: dict, f0: dict, aid: str):
    # 冻结区拦截：在 implement/audit **之前**判 manual。
    fh = _H().frozen_hit(prop.get("targets") or [])
    if fh:
        reason = (f"目标触碰冻结区：{', '.join(fh[:3])}。"
                  f"这些文件是系统自证与自保的支点（冻结清单/动作白名单/恢复路径/"
                  f"不变量测试/回归基线/git 钩子），自主循环不许改，交给人。")
        prop = {"kind": "manual", "problem": prop.get("problem") or "",
                "reason": reason, "frozen_hit": fh}
        _H().write_json(_H().PROPOSALS / f"{aid}.json", prop)
        _H().archive(aid, prop, {"verdict": "manual"}, {"applied": False, "why": reason},
                f0.get("id") or "", f0.get("title") or "")
        _H().record_needs_human(aid, prop, reason)
        print(f"[manual ] {reason}")
        return prop, {"stage": "manual", "proposal": prop, "frozen": fh}
    if prop.get("kind") == "manual":
        # **先问一句：这个 manual 是真的吗？** 带着纠正重提一次。
        _cat, _why = _H().manual_verdict(prop, _H().skills_inventory())
        if _cat != "ok":
            print(f"[propose] 判 manual 但理由是「{_cat}」：{_why[:70]}")
            print(f"           → 带着纠正重提一次（不进人的待办）")
            prop = _H().propose(f0, note=(
                f"\n\n**上一版被判 manual 的理由不合格**：{_why[:120]}\n"
                f"这一类不是「需要人」，是「没干活」——**2026-11-02 起提案会话"
                f"已经有 terminal/file 工具**，读仓库/跑只读命令完全可以自己做。"
                f"证据里的行号/出现次数是机器核过的，直接据此写方案。"
                f"如果确实有 skill 覆盖，请**原样照抄清单里的名字**。"))
            _cat2, _why2 = _H().manual_verdict(prop, _H().skills_inventory())
            if _cat2 != "ok":
                print(f"[error] 两次都把活推给人（{_cat2}）→ 按一次失败处理，不进待办")
                _H().archive(aid, prop, {"verdict": "error", "infra": False},
                        {"applied": False, "why": f"提案两次都推给人：{_cat2}"},
                        f0.get("id") or "", f0.get("title") or "")
                return prop, {"stage": "error", "reason": f"提案两次都推给人：{_cat2}"}
        _H().archive(aid, prop, {"verdict": "manual"}, {"applied": False, "why": "需要人工"},
                f0.get("id") or "", f0.get("title") or "")
        _H().record_needs_human(aid, prop, str(prop.get("reason") or "需要人工"))
        print(f"[manual ] 交给人：{prop.get('reason')}")
        return prop, {"stage": "manual", "proposal": prop}
    return prop, None


def _run_system_attempt(prop: dict, f0: dict, aid: str):
    # 系统级动作：白名单 → 检查点 → 执行 → 验证 → 失败回滚（不烧模型审计）
    print(f"[system ] 白名单校验 → 检查点 → 执行 → 验证…")
    res = _H().execute_system(prop, aid)
    ok = bool(res.get("ok"))
    if not ok and res.get("rejected"):
        # 白名单拒绝 ≠ 失败：和 manual 同义，不计失败。
        reason = str(res.get("reason") or "白名单拒绝")
        prop2 = {"kind": "manual", "problem": prop.get("problem") or "",
                 "reason": reason, "rejected": res.get("rejected")}
        _H().write_json(_H().PROPOSALS / f"{aid}.json", prop2)
        _H().archive(aid, prop2, {"verdict": "manual"},
                {"applied": False, "why": reason}, f0.get("id") or "")
        _H().record_needs_human(aid, prop2, reason)
        print(f"[manual ] {reason}（不在白名单 → 交给人，不计失败）")
        return {"stage": "manual", "attempt": aid, "proposal": prop2,
                "rejected": res.get("rejected")}
    verdict = {
        "verdict": "pass" if ok else "reject",
        "reasons": [res.get("reason") or "验证命令全部通过"],
        "executor": "action-exec",
        "checkpoint": res.get("checkpoint"),
        "audited_at": _H().now(),
    }
    _H().write_json(_H().ATTEMPTS / aid / "verdict.json", verdict)
    print(f"        {'✓ 已执行并通过验证' if ok else '✗ ' + str(res.get('reason'))[:120]}")
    integ = {"applied": ok, "why": res.get("reason"),
             "checkpoint": res.get("checkpoint")}
    _H().archive(aid, prop, verdict, integ, f0.get("id") or "", f0.get("title") or "")
    st = _H().load_state()
    st.setdefault("attempts", []).append({
        "date": date.today().isoformat(), "at": _H().now(), "attempt": aid,
        "problem": (prop.get("problem") or "")[:80],
        "verdict": verdict["verdict"], "integrated": ok,
        "kind": (f0.get("kind") or "system"),
    })
    st["attempts"] = st["attempts"][-200:]
    if ok:
        st.setdefault("integrated", []).append({
            "date": date.today().isoformat(), "attempt": aid,
            "files": [], "commit": "", "at": _H().now(), "risk": "system",
            "checkpoint": res.get("checkpoint"),
            "problem": (prop.get("problem") or "")[:100],
        })
        st["last_integrated_at"] = _H().now()
    _H().save_state(st)
    return _H().OUT.make("done", ok=ok, attempt=aid, verdict=verdict["verdict"],
                    integrated=ok, kind="system", proposal=prop)


def _zero_file_verdict(impl: dict, aid: str) -> dict:
    """零产物时不浪费一次盲审，直接构造 error 裁决。"""
    sv = int(impl.get("salvage") or 0)
    return {"verdict": "error", "stage": "implement",
            "reasons": ["实现者没有产出任何文件"
                       + (f"（已缩题重跑 {sv} 次仍零产物：这道题要拆开，"
                          f"不是再试一次）" if sv else "（单次会话零产物）")],
            "impl_rc": impl.get("rc"),
            "impl_sig": (impl.get("output") or "").strip().splitlines()[:1],
            "auditor_model": "skipped", "audited_at": _H().now()}


def _audit_code_attempt(aid: str, prop: dict, f0: dict):
    """盲审并打印结果；审计基础设施失败时归档并返回 (verdict, early)。

    正常路径 early 为 None；infra 失败时 early 是直接返回的 stage 包。
    """
    print(f"[audit] 盲审（model={_H().cfg()['auditor_model']}）…")
    verdict = _H().audit(aid)
    print(f"        verdict={verdict.get('verdict')} conf={verdict.get('confidence')}")
    for d in (verdict.get("defects") or [])[:3]:
        print(f"        - 缺陷：{d}")
    if verdict.get("infra"):
        # 审计没跑成 → 不进 integrate，也不写 last-failure。
        why = "审计模型两次都没返回可解析 JSON（上游/解析问题，不是驳回）"
        print(f"[infra ] {why}")
        _H().archive(aid, prop, verdict, {"applied": False, "why": why},
                     f0.get("id") or "")
        return verdict, {"stage": "infra", "attempt": aid, "reason": why}
    return verdict, None


def _integrate_code_attempt(aid: str, verdict: dict, prop: dict,
                            dry_run: bool) -> dict:
    """落地或 dry-run；未落地时写 last-failure 并打印检查项。"""
    integ = {"applied": False, "why": "dry-run"}
    if not dry_run:
        integ = _H().integrate(aid, verdict, prop)
        print(f"[integrate] {'已落地 ' + str(integ.get('files')) if integ['applied'] else '未落地：' + str(integ.get('why'))}")
        if not integ["applied"]:
            _H()._write_last_failure(integ)
            for _c in (integ.get("checks") or []):
                print(f"            {_c}")
    else:
        print("[integrate] dry-run，跳过落地")
    return integ


def _record_code_attempt(aid: str, f0: dict, prop: dict,
                         verdict: dict, integ: dict) -> None:
    """记一次尝试（每日预算靠这个数），只保留最近 200 条。"""
    st = _H().load_state()
    st.setdefault("attempts", []).append({
        "date": date.today().isoformat(), "at": _H().now(), "attempt": aid,
        "kind": (f0.get("kind") or ""),
        "finding": f0.get("id") or "",
        "stage": verdict.get("stage") or "audit",
        "problem": (prop.get("problem") or "")[:80],
        "verdict": verdict.get("verdict"), "integrated": bool(integ.get("applied")),
    })
    st["attempts"] = st["attempts"][-200:]
    _H().save_state(st)


def _run_code_attempt(prop: dict, f0: dict, aid: str, dry_run: bool):
    print(f"[implement] 起独立会话（profile={_H().cfg()['implementer_profile']}）…")
    impl = _H().implement(prop, aid)
    print(f"            rc={impl['rc']} 产物={impl['files']} 自测={'有' if impl['has_selftest'] else '无'}")
    if not impl["files"]:
        # 没有产物就不用审了——审一份空气只会浪费一次模型调用。
        verdict = _zero_file_verdict(impl, aid)
        print("[audit] 跳过：没有产物可审")
    else:
        verdict, early = _audit_code_attempt(aid, prop, f0)
        if early is not None:
            return early
    integ = _integrate_code_attempt(aid, verdict, prop, dry_run)
    _H().archive(aid, prop, verdict, integ, f0.get("id") or "", f0.get("title") or "")
    _record_code_attempt(aid, f0, prop, verdict, integ)
    return _H().OUT.make("done", ok=bool(integ.get("applied")) or dry_run,
                    attempt=aid, verdict=verdict.get("verdict"),
                    integrated=integ.get("applied"), proposal=prop)


def _run(dry_run: bool = False, seed: str = "", if_idle: bool = True,
         topic: str = "") -> dict:
    c0, early = _H()._life_setup(dry_run, seed, if_idle)
    if early is not None:
        return early
    # ③ 锁定 topic 模式：跳过候选挑选，直接做这个项目。
    if topic:
        print(f"[project] 锁定 topic：{topic}（做完再换下一个）")
        r = _H().run_project(topic, dry_run)
        r.setdefault("topic", topic)
        return r
    findings, early = _H()._collect_findings(dry_run, seed, c0)
    if early is not None:
        return early
    # ── 逐条试：一件做不了就换下一件 ──
    f0 = findings[0]
    for _cand in findings:
        r = _H()._dispatch_candidate(_cand, dry_run)
        if r is None:
            # 不是 project / curiosity —— 落到下面的自改路径，用这一条
            f0 = _cand
            break
        if r.get("stage") != "idle":
            return r                     # 真的做了一件（成功或失败都算）
        print(f"          ↷ 这件暂时做不了（{r.get('reason') or '无产出'}），换下一件")
    else:
        return {"stage": "idle", "reason": "本轮所有候选都暂时做不了"}
    aid = datetime.now().strftime("%Y%m%d-%H%M%S")
    early = _H()._defer_manual(f0, aid)
    if early is not None:
        return early
    f0, prop, early = _H()._propose_checked(f0, aid)
    if early is not None:
        return early
    prop, early = _H()._gate_manual_proposal(prop, f0, aid)
    if early is not None:
        return early
    if prop.get("kind") == "system":
        return _H()._run_system_attempt(prop, f0, aid)
    return _H()._run_code_attempt(prop, f0, aid, dry_run)
