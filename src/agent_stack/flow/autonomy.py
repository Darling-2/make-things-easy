"""自主探索驱动器 —— 让系统在没有人的时候也能发现值得做的事。

为什么需要它（v3 的真实缺口）
----------------------------
v3 的 `flow/discovery.py` 实现了"探索者 ⇄ 检查者 → 立项"，但**没有任何东西
会去启动它**。`runner._h_received` 只在 topic 的 `origin=autonomous` 时进
DISCOVERING，而全仓库没有一处会创建这种 topic——于是整条自主线只有
`flow submit --origin autonomous` 这一条人工命令能触发，等于没有自主。
管理者 agent（`agents/manager.py`）同样：写好了、能跑，但没有任何调度入口。

双角色分工（2026-12-19 用户定义，管线在 `flow/autonomy_roles.py`）：
- **探索者向外**：高强度上网者。按自身能力缺口生成研究任务，取
  GitHub/论文/文档外部资料与自身对比，产出 adopt/adapt/reject 结构化提议。
- **管理者向内**：监控自身指标（attempt/失败模式/预算/checker 分歧/
  停滞/代码规模），向内思考产出内部改进提议。
两者提议同队列、来源字段区分 external/internal，统一经检查者→Quad intake。

这个模块把两者接上，并且刻意做成**独立进程**（`agent-autonomy.service`），
不塞进 flow 循环：

  · 一次探索要起 2~3 个会话、跑几分钟。塞进 flow 的 tick 会让 P0 在这几分钟
    里排不上队——"人优先"当场失效。
  · 自主是**可关的**。独立单元意味着 `systemctl --user stop agent-autonomy`
    就是真正的关，不需要改配置再重启主线。

三道闸（任何一道不满足就不探索）
--------------------------------
1. **主线空闲**：有 P0~P2 的 topic 在跑、或最近 `idle_grace_s` 内有任何 topic
   更新 → 跳过。自主永远不跟人的任务抢网关。
2. **节流**：`interval_s` 两轮之间、`max_per_day` 每天上限。
3. **检查者**：探索者的发现必须过 `discovery` 的审查才能立项；管理者只能
   **提议**，提议也要走同一条探索→审查的路。没有任何一条"自己说了算"的
   写入路径。

可观测性
--------
状态在 `~/life/autonomy.json`（当前状态 + 待用提议），流水在
`~/life/autonomy.jsonl`（每轮一行）。控制台的总览页读前者、事件页读后者。
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import Origin, TopicPhase
from agent_stack.ports import clock as CLOCK
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBS
from agent_stack.ports.state import JsonState
from agent_stack.runtime.paths import life_dir, stack_root
from agent_stack.store.topic import TopicStore, now
from agent_stack.flow.autonomy_state import (  # noqa: F401  再导出兼容旧引用
    ESCALATE_AFTER_RESETS,
    INFRA_RETRY_MAX,
    LOG_NAME,
    STATE_NAME,
    _INFRA_FAIL_RX,
    _PRODUCT_FAIL_RX,
    _blank,
    _distill,
    _enqueue_proposals,
    _escalate_exhausted,
    _evolution,
    _infra_failure,
    _last_retry_fp,
    _log_row,
    _progress_fingerprint,
    _retry_apply,
    _retry_cooldown_ready,
    _retry_exhausted_action,
    _retry_feedback,
    _retry_gate_recheck,
    _retry_zero_progress,
    _save,
    _state,
    _sync_proposals,
    load_state,
    note_explorer_proposals,
    note_integrated,
    state_path,
)
from agent_stack.flow.autonomy_roles import (  # noqa: F401  再导出兼容旧引用
    _digest_device,
    _digest_engine,
    _digest_events,
    _digest_needs_human,
    _digest_module_sizes,
    _digest_services,
    _digest_topic_row,
    _digest_topic_sections,
)
from agent_stack.flow.review_facts import _review_defects  # noqa: F401  再导出兼容旧引用
from agent_stack.flow.autonomy_knowledge import (  # noqa: F401  再导出兼容旧引用
    _format_knowledge_pieces,
    _knowledge_health,
    _record_knowledge_hits,
    _score_knowledge_file,
    _tokenize,
    knowledge_context,
)
from agent_stack.flow.autonomy_seed import (  # noqa: F401  再导出兼容旧引用
    DEFAULT_SEEDS,
    _experiment_seed_text,
    _failure_seed,
    _increment_seed,
    _latest_failed_topic,
    _pick_seed,
    _proposal_seed,
    _risk_seed_text,
    _seed_inline,
    _seed_line,
    _seed_list_line,
)


DEFAULTS = {
    "enabled": True,
    "interval_s": 3600,
    "explorer_every_s": 3600,
    "manager_every_s": 21600,
    "explorer_max_per_day": 12,
    "manager_max_per_day": 4,
    "explorer_fetch_budget": 6,
    "max_per_day": 12,
    "idle_grace_s": 600,
    "discovery_rounds": 2,
    "auto_retry": True,
    "auto_retry_max": 1,
    "auto_retry_cooldown_s": 1800,
    "lessons": True,
}


_stack = stack_root


def _research_cwd() -> Path:
    work = life_dir() / "research" / "workspace"
    work.mkdir(parents=True, exist_ok=True)
    return work






def _limits() -> dict:
    """面板值。读不到就用出厂值——自主驱动器不该因为面板坏了停摆。"""
    out = dict(DEFAULTS)
    try:
        from agent_stack import limits as L
        out["enabled"] = bool(L.get("autonomy.enabled", DEFAULTS["enabled"]))
        out["auto_retry"] = bool(L.get("autonomy.auto_retry",
                                       DEFAULTS["auto_retry"]))
        out["lessons"] = bool(L.get("autonomy.lessons", DEFAULTS["lessons"]))
        for k in ("interval_s", "explorer_every_s", "manager_every_s",
                  "explorer_max_per_day", "manager_max_per_day",
                  "explorer_fetch_budget", "max_per_day",
                  "idle_grace_s", "discovery_rounds",
                  "auto_retry_max", "auto_retry_cooldown_s"):
            v = L.get(f"autonomy.{k}", DEFAULTS[k])
            out[k] = int(v if v is not None else DEFAULTS[k])
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了照旧用出厂值，驱动器不该停摆）
        pass
    return out


@contextmanager
def _lock():
    """单实例锁。**非阻塞**：拿不到就说明另一个 autonomy 在跑，直接让路。

    不复用 `ops.engine.claim()`：那是**引擎租约**（flow/conductor 二选一），
    自主驱动器不是引擎，抢同一个文件会让"谁在推 topic"的判定当场错乱。
    """
    p = life_dir() / "autonomy.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "a+")
    try:
        try:
            FILELOCK.lock(fh, blocking=False)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            FILELOCK.unlock(fh)
    finally:
        fh.close()




def _retire(tried, name: str) -> list:
    """把一条失败记进退休名单（保持顺序、去重、截尾）。"""
    out = [str(x) for x in (tried or []) if str(x)]
    if name not in out:
        out.append(name)
    return out[-20:]














def status() -> dict:
    """给控制台/CLI 的一页状态。"""
    st = load_state()
    cfg = _limits()
    return {
        "enabled": cfg["enabled"],
        "state": st,
        "limits": cfg,
        "next_earliest": _next_earliest(st, cfg),
        "pending_proposals": [p for p in (st.get("proposals") or [])
                              if not p.get("used_at")],
        "auto_retry": {"enabled": bool(cfg.get("auto_retry")),
                       "max": int(cfg.get("auto_retry_max") or 1),
                       "cooldown_s": int(cfg.get("auto_retry_cooldown_s") or 1800)},
        "landed": {"total": int(st.get("landed_total") or 0),
                   "by_origin": st.get("landed_by_origin") or {},
                   "by_source": st.get("landed_by_source") or {},
                   "avg_rounds": (round(int(st.get("landed_rounds") or 0)
                                        / max(1, int(st.get("landed_total") or 0)), 1)
                                  if int(st.get("landed_total") or 0) else None),
                   "last": st.get("landed_last") or {}},
        "knowledge": _knowledge_health(st),
        "evolution": _evolution().summary(),
    }


def _next_earliest(st: dict, cfg: dict) -> str:
    last = st.get("last_at") or ""
    if not last:
        return "现在（还没跑过）"
    try:
        t = datetime.strptime(last, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return "未知"
    t = t.timestamp() + max(0, int(cfg["interval_s"]))
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def _idle(store: TopicStore, cfg: dict) -> tuple[bool, str]:
    """主线是不是闲到可以自主探索。返回 `(能不能, 为什么不能)`。"""
    from agent_stack.store.topic import parse_ts

    busy_phases = {TopicPhase.RECEIVED.value, TopicPhase.TAGGED.value,
                   TopicPhase.DISCOVERING.value, TopicPhase.PLANNING.value,
                   TopicPhase.DISPATCHED.value, TopicPhase.RUNNING.value,
                   TopicPhase.ASSEMBLING.value, TopicPhase.MERGING.value,
                   TopicPhase.FINAL_REVIEW.value}
    newest = None
    for t in store.list():
        if t.phase in (TopicPhase.LEGACY.value, TopicPhase.CLOSED.value,
                       TopicPhase.FAILED.value):
            continue
        if t.priority > 2:
            continue
        if t.phase in busy_phases:
            return False, f"主线有 P{t.priority} topic 在跑：{t.name}（{t.phase}）"
        at = parse_ts(t.updated_at)
        if at and (newest is None or at > newest):
            newest = at
    grace = max(0, int(cfg["idle_grace_s"]))
    if newest and grace:
        age = (CLOCK.now() - newest).total_seconds()
        if age < grace:
            return False, f"主线刚活动过（{int(age)}s < {grace}s）"
    return True, "空闲"


def _daily_ok(st: dict, cfg: dict) -> tuple[bool, str]:
    day = datetime.now().strftime("%Y-%m-%d")
    if st.get("day") != day:
        st["day"] = day
        st["count_today"] = 0
        st["explorer_count_today"] = 0
        st["manager_count_today"] = 0
        _save(st)  # tick 后续会重载状态，跨日清零必须先落盘
    cap = int(cfg["max_per_day"] or 0)
    if cap and int(st.get("count_today") or 0) >= cap:
        return False, f"今天已自主 {st['count_today']} 次（上限 {cap}）"
    return True, ""


def _digest_proposal_outcomes() -> str:
    """自己提案的结局与被否原因：manager 不看结局就会重复提已被否的
    问题（靠 dedup 静默抑制，质量无法靠裁决改进）。账本是事实源，
    这里只投影最近终局 + 待选完整性，不编造。
    """
    try:
        rows = _evolution().proposals()
        terminal = [p for p in rows if p.get("state") in (
            "landed", "failed", "evaluation_failed", "expired",
            "rejected_knowledge")]
        terminal.sort(key=lambda p: float(p.get("closed_ts") or 0),
                      reverse=True)
        out_lines = []
        for p in terminal[:8]:
            outcome = p.get("outcome") or {}
            note = str(outcome.get("note") or outcome.get("why")
                       or outcome.get("reason") or "")[:200]
            out_lines.append(
                f"- [{p.get('state')}] {str(p.get('problem') or '')[:100]}"
                + (f"｜结局：{note}" if note else "")
                + (f"｜topic={p.get('topic')}" if p.get("topic") else ""))
        pending_rows = [p for p in rows if p.get("state") == "proposed"]
        incomplete = [p for p in pending_rows
                      if (p.get("completeness") or {}).get("missing")]
        return ("# 自己提案的结局（勿重复已被否方向）\n" + (
            "\n".join(out_lines) if out_lines else "- 暂无终局提案")
            + f"\n- 待选 {len(pending_rows)} 条，其中字段不完整 "
              f"{len(incomplete)} 条（缺 evidence/risks/alternatives/"
              "touched_paths/expected_benefit 之一）")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到写明，不猜结局）
        return f"# 自己提案的结局\n- 读不到：{type(exc).__name__}: {exc}"


def _digest_denials() -> str:
    """通信拒绝账本进 manager digest：拒绝不再只展示不驱动。

    矩阵拒绝（谁想给谁发什么被挡）是补边/查滥发的证据；manager
    看到后可提议补通信边或调查滥发，而不是账本恒空/无人消费。
    """
    try:
        from agent_stack.gateways.message.denial_ledger import (
            denial_summary)
        summary = denial_summary()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到写明，不猜）
        return f"# 通信拒绝\n- 读不到：{type(exc).__name__}: {exc}"
    if summary.get("disabled") or summary.get("unconfigured"):
        return "# 通信拒绝\n- 拒绝账本未启用/未配置（计数未知，不写 0）"
    total = summary.get("count")
    if not total:
        return "# 通信拒绝\n- 扫描窗口内无拒绝记录"
    lines = [f"# 通信拒绝（窗口内 {total} 条，考虑补边或查滥发）"]
    for row in (summary.get("pairs") or [])[:6]:
        if isinstance(row, dict):
            lines.append(f"- {row.get('name')} ×{row.get('count')}")
    return "\n".join(lines)


def digest(store: TopicStore, *, max_chars: int = 7000) -> str:
    """控制面采集的系统实况。**不是模型自述**，每条都能被第三方核对。"""
    lines: list[str] = [f"# 时间\n{now()}"]
    lines.append(_digest_engine())
    lines.append(_digest_device())
    lines.append(_digest_services())
    lines.append(_digest_needs_human())
    topics = [t for t in store.list() if t.phase != TopicPhase.LEGACY.value]
    lines.extend(_digest_topic_sections(store, topics))
    lines.append(_digest_events(store, topics))
    lines.append(_digest_proposal_outcomes())
    lines.append(_digest_denials())
    lines.append(_digest_module_sizes())
    return "\n\n".join(lines)[:max_chars]


def _all_attempt_rows(store: TopicStore) -> list[dict]:
    """全 topic attempt 账本（校准的全局证据面）。

    此前校准只在 quad 判定路径喂单 topic 行：MIN_N=20 的对比组
    在单个 topic 里几乎攒不满，自动调阈基本不触发——"有界自调"
    是摆设。manager 体检时喂全局账本，证据才够格。
    """
    from agent_stack.flow.attempt_ledger import read_attempts
    rows: list[dict] = []
    try:
        topics = store.list()
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到=无证据，不伪造）
        return rows
    for t in topics:
        try:
            for r in read_attempts(store.dir(t.name)):
                rows.append({**r, "topic": t.name})
        except Exception:  # noqa: BLE001  # noqa: swallow（单 topic 账坏不拖全表）
            continue
    return rows


def _manager_poll_governance(store: TopicStore, log) -> list:
    """先消费树外治理待审请求；轮询失败只记日志，不阻断常规体检。"""
    governed: list = []
    try:
        from agent_stack.flow import quad_governance as QG
        governed = QG.poll_pending_requests(store, limit=3, who="topic-manager")
        if governed:
            log(f"  · 树外治理待审请求处理 {len(governed)} 条")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（治理轮询失败不阻断体检）
        log(f"  ! 治理轮询失败：{type(exc).__name__}: {exc}")
    return governed


def _manager_raw_index(rep: dict) -> dict:
    """模型原始 proposals/problems 按 problem 与 where:what 建索引。

    to_findings 已直通 alternatives/touched_paths/effort（FLOW_SCHEMA
    要求模型输出）；这里保留原始报告作兼容补齐，防旧报告形状丢字段。
    """
    raw_by_problem: dict = {}
    for _src in list(rep.get("proposals") or []) + list(
            rep.get("problems") or []):
        if not isinstance(_src, dict):
            continue
        _key = str(_src.get("problem") or "").strip()
        if _key:
            raw_by_problem.setdefault(_key, _src)
        _where = str(_src.get("where") or "").strip()
        _what = str(_src.get("what") or "").strip()
        if _where and _what:
            raw_by_problem.setdefault(f"{_where}：{_what}", _src)
    return raw_by_problem


def _manager_normalize_findings(findings, raw_by_problem: dict, AR,
                                log=None) -> list:
    """manager findings 对齐补齐后归一化；系统不变式级提议受 L0<=2 稀疏锁。"""
    _log = log or (lambda m: None)
    raw: list = []
    for f in findings:
        d = f.to_dict()
        _raw = raw_by_problem.get(
            str(d.get("problem") or "").strip()) or {}
        for _k in ("alternatives", "touched_paths", "risks", "evidence",
                   "new_dimensions"):
            if not d.get(_k) and _raw.get(_k):
                d[_k] = _raw[_k]
        if _raw.get("effort"):
            d["effort"] = _raw["effort"]
        if not d.get("touched_paths") and _raw.get("where"):
            d["touched_paths"] = [str(_raw["where"]).split(":")[0]]
        d.setdefault("root_cause", "")
        d.setdefault("analyzer", "model")
        p = AR.normalize_proposal(d, origin_kind="internal", author="manager")
        if p:
            from agent_stack.flow.evolution_experiment import l0_lock_ok
            ok, why = l0_lock_ok(p)
            if not ok:
                _log(f"  ! 系统不变式提案被 L0 锁拒止：{why}")
                continue
            raw.append(p)
    return raw


def _manager_calibrate(store: TopicStore, log) -> dict:
    """全局 attempt 账本调阈；校准失败保持上次阈值，不阻断体检。"""
    calibration: dict = {}
    try:
        from agent_stack.flow import calibration as CAL
        calibration = CAL.tune(_all_attempt_rows(store))
        if calibration.get("changed") or calibration.get("evaluation"):
            log(f"  · 校准：{calibration.get('reason')}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（校准失败不阻断体检，阈值保持上次值）
        log(f"  ! 校准调阈失败：{type(exc).__name__}: {exc}")
    return calibration


def push_bounty(fingerprint: str, *, count: int = 0, topics: int = 0,
                note: str = "", source: str = "manager") -> bool:
    """把高频失败指纹写入自治种子池（Manager 定向悬赏，幂等去重）。"""
    fp = str(fingerprint or "").strip()
    if not fp:
        return False
    try:
        st = load_state()
        pool = [b for b in (st.get("bounties") or [])
                if isinstance(b, dict)
                and str(b.get("fingerprint") or "") != fp]
        pool.append({"fingerprint": fp[:120],
                     "count": max(0, int(count or 0)),
                     "topics": max(0, int(topics or 0)),
                     "note": str(note or "")[:200],
                     "source": str(source or "manager"),
                     "created_at": now()})
        st["bounties"] = pool[-20:]
        _save(st)
        return True
    except Exception:  # noqa: BLE001 # noqa: swallow（种子池写失败只少一条悬赏，不挡体检）
        return False


def _sync_bounties_from_defects(store: TopicStore, log) -> list[str]:
    """体检时把高频重复失败指纹转成 bounty 悬赏种子（最多 3 条）。"""
    try:
        from agent_stack.flow import gate_candidates as GC
        rows = GC.scan_repeated_defects(min_count=2, apply=False)
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（指纹扫描失败本轮不出悬赏）
        log(f"  ! 悬赏指纹扫描失败：{type(exc).__name__}: {exc}")
        return []
    pushed = []
    for row in sorted(rows, key=lambda r: -int(r.get("topic_count") or 0))[:3]:
        fp = str(row.get("fingerprint") or "")
        if push_bounty(fp, topics=int(row.get("topic_count") or 0),
                       source="manager"):
            pushed.append(fp)
    if pushed:
        log(f"  · 悬赏种子：{len(pushed)} 条高频失败指纹入池")
    return pushed


def _knowledge_prune_tick(log) -> list[dict]:
    """知识库零贡献条目可见时，触发技能归档清理提案（只提议，不删除）。"""
    try:
        from agent_stack.flow import skill_curator as SC
        from agent_stack.flow.autonomy_knowledge import _knowledge_health
        st = load_state()
        health = _knowledge_health(st)
        never = list(health.get("never_examples") or [])
        if not never:
            return []
        proposals = SC.curate(proposer="knowledge-prune",
                              zero_hit_names=set(str(x) for x in never))
        _log_row({"kind": "knowledge_prune", "never_hit": len(never),
                  "proposals": len(proposals)})
        if proposals:
            log(f"  · 知识库零贡献 {len(never)} 条：技能归档提案 "
                f"{len(proposals)} 条（待人审）")
        return proposals
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（清理提案失败不影响体检）
        log(f"  ! 技能归档提案失败：{type(exc).__name__}: {exc}")
        return []


def local_hardware_signals() -> dict:
    """Collect local hardware/GPU/sandbox adaptation and degradation signals."""
    from agent_stack.runtime import sandbox as _SB
    ok, reason, backend = False, "", ""
    try:
        ok, reason = _SB.probe()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测异常转降级信号，不中断体检）
        ok, reason = False, f"{type(exc).__name__}: {exc}"
    try:
        backend = str(_SB.backend_name() or "")
    except Exception:  # noqa: BLE001  # noqa: swallow（后端名读不到留空，不猜）
        backend = ""
    gpu = "nvidia" if shutil.which("nvidia-smi") else (
        "apple" if sys.platform == "darwin" else "unknown")
    return {"platform": sys.platform, "machine": platform.machine(),
            "cpu_count": os.cpu_count() or 0, "gpu": gpu,
            "sandbox_ok": bool(ok), "sandbox_backend": backend,
            "sandbox_reason": str(reason or "")[:240]}


def _hardware_inv_proposals(signals: dict) -> list[dict]:
    """Turn sandbox/hardware degradation into INV-track static rule proposals."""
    if not isinstance(signals, dict) or signals.get("sandbox_ok"):
        return []
    from agent_stack.flow import autonomy_roles as AR
    reason = str(signals.get("sandbox_reason") or "unknown")[:160]
    raw = {
        "problem": f"本地原生沙箱不可用（{signals.get('platform')}）：{reason}",
        "proposal": "走 INV 轨补静态规则候选：核对 config/runtime.json 沙箱策略并"
                    "生成不降级验证命令的适配规则",
        "evidence": [f"sandbox.probe ok=False backend={signals.get('sandbox_backend')} "
                     f"reason={reason}", f"platform={signals.get('platform')} "
                     f"machine={signals.get('machine')} gpu={signals.get('gpu')}"],
        "root_cause": "运行环境缺少原生沙箱后端或配置降级",
        "expected_benefit": "恢复原生隔离，避免验证命令无沙箱降级",
        "cost": "small", "risks": ["静态规则改动需复核沙箱策略"],
        "alternatives": ["等待运维修复沙箱后端"],
        "touched_paths": ["config/runtime.json"], "theme": "environment",
        "analyzer": "deterministic",
    }
    prop = AR.normalize_proposal(raw, origin_kind="internal", author="manager")
    return [prop] if prop else []


def _record_sandbox_bounty(st: dict, signals: dict) -> bool:
    """Record sandbox degradation as a manager bounty in the autonomy seed pool."""
    if not isinstance(signals, dict) or signals.get("sandbox_ok"):
        return False
    pool = [b for b in (st.get("bounties") or []) if isinstance(b, dict)
            and str(b.get("fingerprint") or "") != "sandbox_unavailable"]
    pool.append({"fingerprint": "sandbox_unavailable",
                 "count": 1, "topics": 1,
                 "note": str(signals.get("sandbox_reason") or "")[:200],
                 "source": "manager", "created_at": now()})
    st["bounties"] = pool[-20:]
    return True


def _draft_dom_capsules(props: list[dict], log) -> int:
    """Verify executable external candidates via offline spike before publishing DOM capsules."""
    count = 0
    try:
        from agent_stack.flow import skill_curator as SC
        from agent_stack.flow import spike_verify as SP
        base = life_dir() / "research" / "spike"
        for prop in props or []:
            if not isinstance(prop, dict) or prop.get("track") != "DOM":
                continue
            if str(prop.get("origin_kind") or "") != "external":
                continue
            package = str(prop.get("package") or "").strip()
            snippet = str(prop.get("snippet") or "")
            if not package or not snippet.strip():
                continue
            source_url = str(prop.get("source_url") or "").strip()
            if not source_url:
                for src in prop.get("sources") or []:
                    if isinstance(src, dict) and str(src.get("url") or "").strip():
                        source_url = str(src["url"]).strip()
                        break
            slug = hashlib.sha256(
                f"{package}:{snippet}".encode("utf-8")).hexdigest()[:12]
            try:
                result = SP.run_spike(
                    {"package": package, "snippet": snippet,
                     "source_url": source_url},
                    cache_dir=base / "cache", work_dir=base / "work" / slug,
                    out_dir=base / "out" / slug,
                    skills_dir=SC.skills_root(), checker="autonomy-gate")
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（单条外部候选实测异常不挡其余候选入队）
                log(f"  ! DOM 候选离线实测失败：{type(exc).__name__}: {exc}")
                continue
            if result.get("ok"):
                count += 1
            else:
                log(f"  ! DOM 候选未通过离线实测：{result.get('status')}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（skill_curator 不可用=跳过胶囊发布）
        log(f"  ! DOM 胶囊轨不可用：{type(exc).__name__}: {exc}")
    return count


def manager_tick(store: TopicStore, *, log=None) -> dict:
    """管理者体检：只读地看流程/设备/架构，产出**提议**（不立项）。"""
    from agent_stack.agents.manager import Manager, to_findings

    log = log or (lambda m: None)
    governed = _manager_poll_governance(store, log)
    log("  · 管理者体检…")
    hardware = local_hardware_signals()
    rep = Manager().review_flow(material=digest(store), cwd=_stack(),
                                store=store, log=log, offline=True)
    findings = to_findings(rep, author="manager")
    from agent_stack.flow import autonomy_roles as AR
    metrics = AR.collect_internal_metrics(store, stack_root=_stack())
    st = load_state()
    st["hardware_signals"] = hardware
    internal = AR.internal_proposals(
        metrics, previous=st.get("metrics_snapshot") or None)
    internal.extend(_hardware_inv_proposals(hardware))
    st["metrics_snapshot"] = {
        k: metrics.get(k) for k in
        ("attempts", "failure_modes", "checker_disagreements",
         "tokens_per_attempt", "code", "window_recent", "window_prior")}
    raw_by_problem = _manager_raw_index(rep)
    raw = _manager_normalize_findings(findings, raw_by_problem, AR, log=log)
    added = _enqueue_proposals(st, raw + internal)
    calibration = _manager_calibrate(store, log)
    bounties = _sync_bounties_from_defects(store, log)
    if _record_sandbox_bounty(st, hardware):
        bounties = [*bounties, "sandbox_unavailable"]
    knowledge_prune = _knowledge_prune_tick(log)
    st["last_manager_at"] = now()
    _save(st)
    _log_row({"kind": "manager", "origin_kind": "internal",
              "verdict": rep.get("verdict"),
              "problems": len(rep.get("problems") or []),
              "proposals": len(added),
              "internal_metric_proposals": len(internal),
              "bounties": len(bounties),
              "knowledge_prune": len(knowledge_prune),
              "attempts": metrics.get("attempts"),
              "hardware_sandbox_ok": hardware.get("sandbox_ok"),
              "hardware_gpu": hardware.get("gpu"),
              "model": rep.get("_model", ""),
              "parse_error": rep.get("parse_error", "")})
    log(f"  · 管理者结论={rep.get('verdict')}，新增提议 {len(added)} 条")
    return {"kind": "manager", "origin_kind": "internal",
            "verdict": rep.get("verdict"),
            "problems": rep.get("problems") or [],
            "proposals": added, "metrics": metrics,
            "bounties": bounties,
            "knowledge_prune": len(knowledge_prune),
            "hardware": hardware,
            "model": rep.get("_model", ""),
            "calibration": {k: calibration.get(k) for k in
                            ("changed", "reason", "values", "evaluation")},
            "governance": governed}


def explorer_tick(store: TopicStore, *, fetcher=None, analyzer=None,
                  log=None) -> dict:
    """探索者向外一轮：能力缺口 → 外部研究 → 结构化提议入队。

    只产提议不立项：提议经 `_pick_seed` → discovery 检查者 → Quad
    intake 落地。无网明确降级（degraded=True），不伪造外部证据；
    内部指标的 weak_themes 喂给研究任务排序（向内问题、向外找答案）。
    """
    from agent_stack.flow import autonomy_roles as AR
    log = log or (lambda m: None)
    cfg = _limits()
    st = load_state()
    metrics = AR.collect_internal_metrics(store, stack_root=_stack())
    cache = life_dir() / "research" / "cache"
    if analyzer is None and os.environ.get(
            "AGENT_STACK_EXPLORER_ANALYZER", "").strip().lower() \
            != "deterministic":
        analyzer = AR.make_model_analyzer(log=log)
    EV = _evolution()
    memory = EV.research_memory()
    out = AR.explorer_research(
        metrics=metrics, cursor=int(st.get("research_cursor") or 0),
        fetcher=fetcher, analyzer=analyzer,
        fetch_budget=int(cfg.get("explorer_fetch_budget") or 6),
        cache_dir=cache, log=log,
        seen_urls=set(memory["seen_urls"]),
        rejected_themes=memory["rejected_themes"],
        track_record=EV.track_record())
    added = _enqueue_proposals(st, out["proposals"])
    dom_drafts = _draft_dom_capsules(added, log)
    st["research_cursor"] = out["next_cursor"]
    st["last_explorer_at"] = now()
    _save(st)
    _log_row({"kind": "explorer", "origin_kind": "external",
              "tasks": [t["theme"] for t in out["tasks"]],
              "fetches": out["fetches"], "proposals": len(added),
              "dom_drafts": dom_drafts,
              "degraded": out["degraded"],
              "analyzer_mode": out.get("analyzer_mode", ""),
              "analyzer_calls": out.get("analyzer_calls", 0),
              "analyzer_fallbacks": out.get("analyzer_fallbacks", 0),
              "errors": out["errors"][:4]})
    log(f"  · 探索者外部研究：{len(out['tasks'])} 个主题、"
        f"取数 {out['fetches']} 次、新增提议 {len(added)} 条"
        + ("（降级：外部源不可达）" if out["degraded"] else ""))
    return {"kind": "explorer", "origin_kind": "external",
            "proposals": added, "dom_drafts": dom_drafts,
            "degraded": out["degraded"],
            "analyzer_mode": out.get("analyzer_mode", ""),
            "errors": out["errors"], "tasks": out["tasks"]}




def _personal_due() -> bool:
    """个人上下文探索的闸：没有未决的同类请示行即可再跑。

    2026-11-14 用户口径：自主等不应设定时取巧，空闲/有余力就尽可能工作。
    唯一保留的闸是"上一条提案主人还没处置"——不叠加新问题等主人先处理
    上一条。频率账不再限制。
    """
    from agent_stack.ports import state as PSTATE
    try:
        rows = PSTATE.JsonState(life_dir()).read_lines(
            "needs-human.jsonl", limit=200)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到=当没有未决行）
        rows = []
    for r in rows:
        if str(r.get("kind")) == "personal-proposal" and not r.get("resolved"):
            return False
    return True


def _consume_personal_proposals(store: TopicStore, *, log=None) -> int:
    """已批准的个人提案 → 立项（主人点选项或「已处理」+note）。

    判定优先读结构化 ``resolved.choice``（approve→立项、
    reject→归档，驾驶舱点选项即落账）；无 choice 的旧行才走
    note 关键词兜底（含「推进/批准/同意」→立项，含「不/拒绝/否」
    →归档）。立项按行内 `goal` 全文（origin=autonomous，跳
    复杂度闸——提案已过检查者评审）。行打 consumed 标记，
    幂等不重复处理；choice 存在但未知时不消费、不猜。
    """
    from agent_stack.ports import state as PSTATE
    from agent_stack.flow import intake
    log = log or (lambda m: None)
    js = PSTATE.JsonState(life_dir())
    try:
        rows = js.read_lines("needs-human.jsonl", limit=400)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到=没有待消费行）
        return 0
    hits = [r for r in rows
            if str(r.get("kind")) == "personal-proposal"
            and r.get("resolved") and not r.get("consumed")]
    if not hits:
        return 0
    done = 0

    def _mut(rs):
        nonlocal done
        for r in rs:
            if str(r.get("kind")) != "personal-proposal" or r.get("consumed"):
                continue
            res = r.get("resolved") or {}
            note = str(res.get("note") or "")
            if not (res.get("at") or res.get("by")):
                continue
            choice = str(res.get("choice") or "").strip()
            if choice and choice not in ("approve", "reject"):
                continue  # 未知 choice 不猜，留待人复核
            if choice == "reject" or (not choice and any(
                    w in note for w in ("不做", "拒绝", "否", "取消", "算了"))):
                r["consumed"] = {"at": now(), "decision": "rejected"}
                done += 1
                log("  · 主人婉拒个人提案，已归档")
            elif choice == "approve" or (not choice and any(
                    w in note for w in ("推进", "批准", "同意", "做", "ok", "OK"))):
                goal = str(r.get("goal") or "").strip()
                if goal:
                    ir = intake.submit(goal, origin=Origin.AUTONOMOUS.value,
                                       submitted_by="owner-approved",
                                       channel="personal",
                                       skip_complexity_gate=True)
                    r["consumed"] = {"at": now(), "decision": "approved",
                                     "topic": ir.topic.name if ir.topic else ""}
                    done += 1
                    log(f"  ✓ 主人已批准个人提案 → 立项 "
                        f"{ir.topic.name if ir.topic else '(幂等命中)'}")
                else:
                    r["consumed"] = {"at": now(), "decision": "empty-goal"}
                    done += 1
        return rs          # update_lines 契约：返回 None = 本轮不写
    js.update_lines("needs-human.jsonl", _mut)
    return done


def _recent_evaluation_feedback(*, limit: int = 3) -> str:
    """最近被检查者否决的提案与理由 → 下一轮探索的 seed_feedback。

    以前 discover_tick 不传 seed_feedback：探索者每次从同一句种子
    重新想一遍，正是检查者已经判过"不行"的方向；evaluation_failed
    的 note 只入账不喂任何人。这里把账本终局理由回流。
    """
    try:
        rows = [p for p in _evolution().proposals()
                if p.get("state") == "evaluation_failed"
                and str((p.get("outcome") or {}).get("note") or "").strip()]
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到=无反馈，不编造）
        return ""
    rows.sort(key=lambda p: float(p.get("closed_ts") or 0), reverse=True)
    lines = []
    for p in rows[:limit]:
        note = str((p.get("outcome") or {}).get("note") or "")[:500]
        lines.append(f"- 已否决方向：{str(p.get('problem') or '')[:120]}"
                     f"\n  否决理由：{note}")
    if not lines:
        return ""
    return ("上一轮检查者已否决以下方向（不要原样重提；若重提必须"
            "带来新证据并正面回应否决理由）：\n" + "\n".join(lines))


def _discover_personal(store: TopicStore, DISC,
                       log) -> dict | None:
    if not _personal_due():
        return None
    try:
        backlog = int((_evolution().summary().get("diagnostics")
                       or {}).get("eligible_pending") or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到不挡 personal）
        backlog = 0
    if backlog:
        return None
    pseed = DISC.personal_seed(log=log)
    if not pseed:
        return None
    cfg0 = _limits()
    log(f"  · 探索（来源=personal）：{pseed.splitlines()[0][:90]}")
    r0 = DISC.run(seed=pseed, context=knowledge_context(pseed),
                  store=store, cwd=_research_cwd(),
                  max_rounds=int(cfg0["discovery_rounds"]),
                  create_topic=True, origin=Origin.AUTONOMOUS.value,
                  seed_class="personal", log=log)
    topic0 = r0.topic.name if r0.topic else ""
    ok0 = bool(r0.ok and r0.topic)
    _log_row({"kind": "discover", "source": "personal",
              "seed": pseed[:200], "ok": ok0, "topic": topic0,
              "from_failure": "", "note": str(r0.note or "")[:300]})
    return {"kind": "discover", "source": "personal", "ok": ok0,
            "topic": topic0, "note": r0.note or ""}


def _remember_topic_source(topic: str, source: str) -> dict:
    st = load_state()
    ts = st.get("topics_src") or {}
    ts[topic] = source
    st["topics_src"] = dict(list(ts.items())[-50:])
    _save(st)
    return st


def _mark_proposal_used(st: dict, pid: str, topic: str, ok: bool) -> None:
    if not pid:
        return
    for p in st.get("proposals") or []:
        if str(p.get("id")) == pid:
            p["used_at"] = now()
            p["outcome"] = "立项 " + topic if ok else "未通过"


def _proposal_feedback(r) -> str:
    try:
        if r.loop is not None:
            return r.loop.verdict.feedback_text()
    except Exception:  # noqa: BLE001  # noqa: swallow（反馈渲染失败退回 note）
        return ""
    return ""


def _apply_ring1_knobs_on_select(row: dict, pid: str,
                                 experiment: dict) -> dict:
    """立项落账时对 Ring 1 候选提案原子应用旋钮并快照旧值：失败只记 knobs_apply_error 不阻断立项（提案本就在 7 天观察窗内），成功则 previous_knobs/applied_knobs 入账供观察窗退化时 0-Token 自动回滚。"""
    from agent_stack.flow import policy_ring as PR
    if not row or not PR.is_ring1_candidate(row):
        return experiment
    result = PR.apply_candidate_knobs(row.get("candidate_knobs"),
                                      reason=f"ring1_guarded:{pid}")
    experiment["knobs_applied_at"] = now()
    if result.get("ok"):
        experiment["previous_knobs"] = dict(result.get("previous") or {})
        experiment["applied_knobs"] = dict(result.get("applied") or {})
    else:
        experiment["knobs_apply_error"] = str(result.get("why") or "")[:300]
    return experiment


def _auto_rollback_ring1_knobs(bad: dict, log) -> dict | None:
    """观察窗退化时对 ring1_guarded 提案自动回滚旋钮（0-Token 秒级止损）：仅当 experiment.previous_knobs 存在才触发；结果经 evolution 事件账本审计进账，未触发返回 None，触发但失败返回 {"ok": False, "why"} 供人工提案 evidence 留证据。"""
    from agent_stack.flow import policy_ring as PR
    exp = bad.get("experiment")
    exp = exp if isinstance(exp, dict) else {}
    prev = exp.get("previous_knobs")
    guarded = (str(bad.get("risk_grade") or "") == _evolution().RING1_GRADE
               or PR.is_ring1_candidate(bad))
    if not guarded or not isinstance(prev, dict) or not prev:
        return None
    result = PR.rollback_knobs(prev)
    audit = {"knobs_rolled_back": sorted(str(k) for k in prev),
             "rollback_result": result, "knobs_rolled_back_at": now()}
    _evolution().audit_proposal(str(bad.get("id") or ""), audit)
    exp.update(audit)
    if result.get("ok"):
        log(f"  · Ring 1 旋钮自动回滚：{bad.get('id')} 恢复 "
            f"{len(result.get('restored') or {})} 键（0-Token）")
    else:
        log(f"  ! Ring 1 旋钮自动回滚失败：{bad.get('id')} "
            f"{str(result.get('why') or '')[:200]}")
    return result


def _record_proposal_outcome(r, pid: str, ok: bool, topic: str,
                             store=None) -> None:
    if not pid:
        return
    EV = _evolution()
    if ok and topic:
        experiment = None
        row: dict = {}
        try:
            from agent_stack.flow import autonomy_roles as _AR
            from agent_stack.flow.evolution_experiment import (
                derive_experiment)
            row = next((p for p in EV.proposals()
                        if p["id"] == pid), {})
            metrics = _AR.collect_internal_metrics(
                store, stack_root=_stack()) if store else {}
            experiment = derive_experiment(row, metrics)
        except Exception:  # noqa: BLE001  # noqa: swallow（实验派生失败不挡立项，fitness 按未验证封顶）
            experiment = None
        if row:
            experiment = _apply_ring1_knobs_on_select(
                row, pid,
                experiment if isinstance(experiment, dict) else {})
        EV.mark_selected(pid, topic, experiment=experiment or None)
        return
    EV.mark_evaluation_failed(
        pid, note=(_proposal_feedback(r) or str(r.note or ""))[:1000])


def _mark_lineage_selected(pid: str, topic: str, source: str, log) -> None:
    from agent_stack.flow import proposal_lineage as _PL
    try:
        _PL.mark_selected(pid, topic, source, log=log)
    except Exception as _exc:  # noqa: swallow（血统账失败不挡立项：进化账本是权威）
        log(f"  ! 提案血统写账失败：{type(_exc).__name__}: {_exc}")


def discover_tick(store: TopicStore, *, log=None) -> dict:
    """探索者调研 → 检查者评估 → （通过则）立项。"""
    from agent_stack.flow import discovery as DISC

    log = log or (lambda m: None)
    try:
        _consume_personal_proposals(store, log=log)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（消费失败不挡本轮探索）
        log(f"  ! 个人提案消费异常：{type(exc).__name__}: {exc}")
    st = load_state()
    personal = _discover_personal(store, DISC, log)
    if personal is not None:
        return personal
    seed, source, pid, tried_topic = _pick_seed(store, st)
    cfg = _limits()
    log(f"  · 探索（来源={source}）：{seed.splitlines()[0][:90]}")
    origin = (Origin.MANAGER.value if source == "manager"
              else Origin.AUTONOMOUS.value)
    r = DISC.run(seed=seed, context=knowledge_context(seed), store=store,
                 cwd=_research_cwd(),
                 max_rounds=int(cfg["discovery_rounds"]),
                 create_topic=True, origin=origin, log=log,
                 seed_feedback=_recent_evaluation_feedback())
    topic = r.topic.name if r.topic else ""
    ok = bool(r.ok and r.topic)
    if ok and topic:
        st = _remember_topic_source(topic, source)
    outcome = str(getattr(getattr(r, "loop", None), "outcome", "") or "")
    if pid and not ok and outcome in ("infra", "stopped"):
        log(f"  · 探索未判（{outcome}）：提案 {pid} 保持待选，下轮重试")
        _log_row({"kind": "discover_infra", "source": source,
                  "proposal": pid, "outcome": outcome})
    else:
        _mark_proposal_used(st, pid, topic, ok)
        _record_proposal_outcome(r, pid, ok, topic, store=store)
    if pid and ok and topic:
        _mark_lineage_selected(pid, topic, source, log)
    if tried_topic:
        st["failure_seed"] = _retire(st.get("failure_seed"), tried_topic)
    st["seed_cursor"] = int(st.get("seed_cursor") or 0) + 1
    _save(st)
    _log_row({"kind": "discover", "source": source, "seed": seed[:200],
              "ok": ok, "topic": topic, "from_failure": tried_topic,
              "note": str(r.note or "")[:300]})
    log(f"  · 探索结论：{'立项 ' + topic if ok else '未通过'}"
        f"（{r.note or ''}）")
    return {"kind": "discover", "source": source, "ok": ok,
            "topic": topic, "note": r.note or ""}


def retrial_tick(store: TopicStore, *, log=None) -> dict:
    """扫 failed 的 topic，带上一轮的缺陷清单自动重试。

    用户设计："能不要人工的就不要人工"。原来 failed = 转人工终点：
    机器对同一堵墙撞完 `running_rounds` 就地躺下等人，哪怕根因只是
    一次上游 429 或一句没传到的意见。现在：失败 → 冷却 → **带着缺陷
    清单重来一遍**（教训写进 review_feedback 队列，生产者开跑就能看到），
    重试 `autonomy.auto_retry_max` 次仍失败 → 提炼 failed 教训
    （吃透一次，不重复烧模型）→ 这才是真正需要人的时候。

    纪律：一次 tick 最多重试**一个**（防雪崩）；人 `flow retry` 不受此管、
    不清零计数（人放回是人看到的希望，与机器自救分开记）；
    「人工终止」的 topic 永不自动碰——人按下的暂停机器不推翻。
    """
    from agent_stack.flow import intake
    log = log or (lambda m: None)
    cfg = _limits()
    if not cfg.get("auto_retry"):
        return {"kind": "auto_retry", "skipped": "面板已关"}
    max_retries = int(cfg["auto_retry_max"])
    cooldown = int(cfg["auto_retry_cooldown_s"])
    now_ts = time.time()
    candidates = [t for t in store.list(phase=TopicPhase.FAILED.value)]
    candidates.sort(key=lambda t: (t.updated_at or "", t.name), reverse=True)
    candidates.sort(key=lambda t: t.priority)
    for t in candidates:
        if t.engine_version == "quad_step_v1":
            continue
        if str(t.closed_reason or "").startswith("人工终止"):
            continue
        infra_fail, infra_run = _infra_failure(store, t)
        exhausted = (infra_run >= INFRA_RETRY_MAX if infra_fail
                     else int(t.auto_retries or 0) >= max_retries)
        if exhausted:
            action, result = _retry_exhausted_action(
                store, t, cfg, cooldown, max_retries,
                infra_fail, infra_run, log)
            if action == "return":
                return result
            continue
        if not _retry_cooldown_ready(t, now_ts, cooldown):
            continue
        replan = _retry_gate_recheck(store, t, log)
        if replan is not None:
            return replan
        defects = _retry_feedback(store, t)
        fp = _progress_fingerprint(store, t)
        replan = _retry_zero_progress(store, t, fp, log)
        if replan is not None:
            return replan
        action, result = _retry_apply(
            store, t, infra_fail=infra_fail, infra_run=infra_run,
            cooldown=cooldown, defects=defects, fp=fp,
            intake=intake, log=log)
        if action == "return":
            return result
    return {"kind": "auto_retry", "skipped": "没有可重试的失败"}


def reconcile_evolution(store: TopicStore, *, log=None) -> dict:
    """进化对账：selected 提案的 topic 终局 → 结局回写 + 产出账。

    此前 note_integrated / lineage.mark_outcome 零生产调用者，
    提案结局永远停在"立项了"。对账每轮 tick 顺带做、幂等：
    状态转移成功的那一次才记产出账，不会重复计数。
    """
    log = log or (lambda m: None)
    EV = _evolution()
    expired = EV.expire_stale()
    out = EV.reconcile(store, log=log)
    for row in out["reconciled"]:
        try:
            from agent_stack.flow import proposal_lineage as _PL
            _PL.mark_outcome(row["topic"], store=store, log=log)
        except Exception as _exc:  # noqa: BLE001  # noqa: swallow（血统账兼容面失败不挡对账）
            log(f"  ! 血统结局写账失败：{type(_exc).__name__}: {_exc}")
        if row["phase"] == "closed":
            st = load_state()
            src = (st.get("topics_src") or {}).get(row["topic"], "")
            origin = (Origin.MANAGER.value if src == "manager"
                      else Origin.AUTONOMOUS.value)
            note_integrated(store, row["topic"], origin=origin)
    verified = {"judged": [], "regressed": [], "count": 0}
    try:
        if EV.verification_due():
            from agent_stack.flow import autonomy_roles as _AR
            metrics = _AR.collect_internal_metrics(
                store, stack_root=_stack())
            verified = EV.verify_landed(metrics, log=log)
            for bad in verified["regressed"]:
                ver = bad.get("verification") or {}
                rb = _auto_rollback_ring1_knobs(bad, log)
                evidence = [f"verification={ver}",
                            f"topic={bad.get('topic')}"]
                if rb is not None and rb.get("ok"):
                    problem = (f"已落地提案「{str(bad.get('problem') or '')[:80]}」"
                               f"兑现验证 regressed：{ver.get('detail')}"
                               "（Ring 1 旋钮已自动回滚，仅需复盘）")
                    fix_text = ("旋钮已自动回滚到落地前快照，仅需复盘该变更"
                                "的实际影响，并补负向测试防止同类回归")
                else:
                    problem = (f"已落地提案「{str(bad.get('problem') or '')[:80]}」"
                               f"兑现验证 regressed：{ver.get('detail')}")
                    fix_text = ("复盘该变更的实际影响，回滚或修复引入的"
                                "退化，并补负向测试防止同类回归")
                    if rb is not None:
                        evidence.append(
                            f"knobs_auto_rollback_failed={rb.get('why')}")
                rollback = {
                    "id": f"rollback-{bad['id']}",
                    "source": "manager", "author": "manager",
                    "origin_kind": "internal",
                    "problem": problem,
                    "proposal": fix_text,
                    "evidence": evidence,
                    "root_cause": "落地变更未兑现预期收益且指标显著恶化",
                    "expected_benefit": "指标回到落地前基线或更好",
                    "cost": "medium",
                    "risks": ["指标恶化可能含任务结构变化，需分 gate 核对"],
                    "theme": bad.get("theme") or "reliability",
                    "analyzer": "deterministic",
                    "experiment": bad.get("experiment") or {},
                    "parent_id": bad["id"],
                    "variant_note": "兑现验证 regressed 后的回滚/修复变体",
                }
                EV.record_proposals([rollback])
                log(f"  · 回归提案入队：rollback-{bad['id']}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（验证清扫失败下一轮再来，不挡对账）
        log(f"  ! 兑现验证失败：{type(exc).__name__}: {exc}")
    if out["count"] or expired or verified["count"]:
        st = load_state()
        _sync_proposals(st)
        _save(st)
        _log_row({"kind": "evolution_reconcile",
                  "reconciled": out["reconciled"], "expired": expired,
                  "verified": verified["judged"]})
    return {**out, "expired": expired, "verified": verified["judged"]}


def _tick_retrial(store: TopicStore, log) -> dict | None:
    try:
        rt = retrial_tick(store, log=log)
        if rt.get("topic"):
            st = load_state()
            st["last_retry_at"] = now()
            st["last_retry_topic"] = rt["topic"]
            st["last_retry_kind"] = rt.get("kind", "auto_retry")
            _save(st)
            OBS.log_event(OBS.get_logger(__name__), "autonomy.tick",
                          kind="retrial", topic=str(rt.get("topic") or ""))
            OBS.counter("autonomy_ticks", {"kind": "retrial"})
            return rt
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（自动重试坏了不该拖死整条自主线，下一轮再来）
        log(f"  ! 自动重试失败：{type(exc).__name__}: {exc}")
    return None


def _tick_governance(store: TopicStore, log) -> dict | None:
    try:
        from agent_stack.flow import quad_governance as QG
        governed = QG.poll_pending_requests(store, limit=2, who="autonomy")
        if governed:
            st = load_state()
            st["last_at"] = now()
            st["last_kind"] = "governance"
            st["last_result"] = f"治理请求 {len(governed)} 条"
            _save(st)
            return {"kind": "governance", "results": governed}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（治理轮询失败不阻断自主线）
        log(f"  ! 治理轮询失败：{type(exc).__name__}: {exc}")
    return None


def _tick_disk_low(force: bool, log) -> dict | None:
    disk_flag = life_dir() / "DISK-LOW"
    if not disk_flag.exists() or force:
        return None
    detail = ""
    try:
        detail = disk_flag.read_text(encoding="utf-8")[:200]
    except OSError:  # noqa: swallow（旗内容读不到不影响暂停判定）
        pass
    OBS.log_event(OBS.get_logger(__name__), "autonomy.disk_low",
                  level=OBS.WARNING, flag=str(disk_flag),
                  detail=detail)
    OBS.counter("autonomy_ticks", {"kind": "disk_low"})
    log("  · 磁盘低水位（DISK-LOW 旗在），暂停自主新活；"
        "在飞工作与自动重试不受影响")
    return {"skipped": "DISK-LOW（磁盘低水位，暂停自主新活）"}


def _tick_strategy(store: TopicStore, log) -> dict | None:
    try:
        from agent_stack.flow import strategy as STRAT
        sp = STRAT.tick(store, log=log)
        if sp.get("proposed"):
            st = load_state()
            st["last_at"] = now()
            st["last_kind"] = "strategy"
            st["last_result"] = f"{sp['proposed']} 条战略提案"
            st["count_today"] = int(st.get("count_today") or 0) + 1
            _save(st)
            OBS.log_event(OBS.get_logger(__name__), "autonomy.tick",
                          kind="strategy", proposals=int(sp["proposed"]))
            OBS.counter("autonomy_ticks", {"kind": "strategy"})
            OBS.counter("autonomy_proposals", {"kind": "strategy"},
                        value=int(sp["proposed"]))
            return {"kind": "strategy", **sp}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（提案坏了继续探索）
        log(f"  ! 战略提案失败：{type(exc).__name__}: {exc}")
    return None


def _tick_interval_skip(st: dict, cfg: dict, force: bool) -> dict | None:
    last = st.get("last_at") or ""
    if not last or force:
        return None
    try:
        age = time.time() - datetime.strptime(
            last, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        age = 1e9
    if age < int(cfg["interval_s"]):
        return {"skipped": f"距上轮 {int(age)}s < {cfg['interval_s']}s"}
    return None


def _tick_due(cfg: dict, st: dict, last_key: str, every_key: str) -> bool:
    last = st.get(last_key) or ""
    if not last:
        return True
    try:
        return (time.time() - datetime.strptime(
            last, "%Y-%m-%d %H:%M:%S").timestamp()
            >= int(cfg.get(every_key) or 0))
    except ValueError:
        return True


def _tick_quota(cfg: dict, st: dict, count_key: str, cap_key: str) -> bool:
    cap = int(cfg.get(cap_key) or 0)
    return not cap or int(st.get(count_key) or 0) < cap


def _tick_pick_kind(cfg: dict, st: dict, *, backlog: int = 0) -> str:
    """选本轮角色。backlog = 进化账本里合格待选提案数。

    此前顺序 manager > explorer > discover，而默认节律
    interval_s == explorer_every_s == 3600、explorer 配额与
    每日总配额同为 12：每轮 tick explorer 必然到期且配额
    必然够，discover（唯一消费提案立项的轮次）结构性永不
    发生——闭环只产提案、不落地，调度饿死。

    现在 backlog 感知：有合格提案待消费时 discover 优先于
    explorer（先消费再生产，队列不堆积）；backlog 堆积
    （>=3）时 discover 甚至优先于 manager（manager 也产
    提案，堆积时先排水；其 calibration 随下轮 manager 补）。
    无 backlog 时保持 manager > explorer > discover 轮换。
    """
    manager_due = _tick_due(cfg, st, "last_manager_at",
                            "manager_every_s") and \
        _tick_quota(cfg, st, "manager_count_today",
                    "manager_max_per_day")
    explorer_due = "explorer_every_s" in cfg and \
        _tick_due(cfg, st, "last_explorer_at", "explorer_every_s") and \
        _tick_quota(cfg, st, "explorer_count_today",
                    "explorer_max_per_day")
    if backlog >= 3:
        return "discover"
    if manager_due:
        return "manager"
    if backlog >= 1:
        return "discover"
    if explorer_due:
        return "explorer"
    return "discover"


def _tick_run_kind(kind: str, store: TopicStore, log) -> dict:
    runner = {"manager": manager_tick, "explorer": explorer_tick}.get(
        kind, discover_tick)
    try:
        return runner(store, log=log)
    except Exception as exc:  # noqa: BLE001
        out = {"kind": kind, "error": f"{type(exc).__name__}: {exc}"}
        log(f"  ! 自主轮次失败：{out['error']}")
        return out


def _tick_record_result(store: TopicStore, kind: str, out: dict) -> None:
    st = load_state()
    st["last_at"] = now()
    st["last_kind"] = kind
    st["last_result"] = str(out.get("topic") or out.get("verdict")
                            or out.get("error") or "")[:200]
    st["last_topic"] = str(out.get("topic") or "")
    st["count_today"] = int(st.get("count_today") or 0) + 1
    if kind == "manager":
        st["manager_count_today"] = int(st.get("manager_count_today") or 0) + 1
    elif kind == "explorer":
        st["explorer_count_today"] = int(st.get("explorer_count_today") or 0) + 1
    _save(st)


def _tick_emit_events(kind: str, out: dict) -> None:
    _proposals = out.get("proposals")
    OBS.log_event(OBS.get_logger(__name__), "autonomy.tick",
                  level=OBS.WARNING if out.get("error") else OBS.INFO,
                  kind=kind, topic=str(out.get("topic") or ""),
                  proposals=(len(_proposals)
                             if isinstance(_proposals, list)
                             else _proposals),
                  error=bool(out.get("error")))
    OBS.counter("autonomy_ticks", {"kind": kind})
    _n_proposals = (len(_proposals) if isinstance(_proposals, list)
                    else _proposals if isinstance(_proposals, int) else 0)
    if _n_proposals > 0:
        OBS.counter("autonomy_proposals", {"kind": kind},
                    value=_n_proposals)


def tick(*, store: TopicStore | None = None, force: bool = False,
         log=None) -> dict:
    """跑一轮自主（最多一次探索或一次体检）。返回一句话结论。"""
    log = log or (lambda m: None)
    store = store or TopicStore()
    cfg = _limits()

    from agent_stack.runtime import shutdown as SHUTDOWN
    if SHUTDOWN.requested():
        return {"skipped": "停止中"}

    with _lock() as got:
        if not got:
            return {"skipped": "另一个自主进程在跑"}
        from agent_stack.ops import engine as _ENG
        if _ENG.halted().exists():
            return {"skipped": "HALTED（急停中）"}
        st = load_state()
        try:
            reconcile_evolution(store, log=log)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（对账失败下一轮再来，不挡自主线）
            log(f"  ! 进化对账失败：{type(exc).__name__}: {exc}")
        try:
            from agent_stack.flow import improvement as _IMP
            _IMP.tick(store, log=log)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（RSI 补派失败不挡自主线）
            log(f"  ! 持续改进补派失败：{type(exc).__name__}: {exc}")
        if not cfg["enabled"] and not force:
            return {"skipped": "自主探索已关闭（面板 autonomy.enabled）"}

        rt = _tick_retrial(store, log)
        if rt is not None:
            return rt
        governed = _tick_governance(store, log)
        if governed is not None:
            return governed
        low = _tick_disk_low(force, log)
        if low is not None:
            return low

        idle, why = _idle(store, cfg)
        if not idle and not force:
            return {"skipped": why}
        ok, why = _daily_ok(st, cfg)
        if not ok and not force:
            return {"skipped": why}

        sp = _tick_strategy(store, log)
        if sp is not None:
            return sp
        skip = _tick_interval_skip(st, cfg, force)
        if skip is not None:
            return skip

        try:
            backlog = int((_evolution().summary().get("diagnostics")
                           or {}).get("eligible_pending") or 0)
        except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到按无 backlog 调度，不挡自主线）
            backlog = 0
        kind = _tick_pick_kind(cfg, st, backlog=backlog)
        out = _tick_run_kind(kind, store, log)
        _tick_record_result(store, kind, out)
        _tick_emit_events(kind, out)
        return out

def main_loop(*, interval: int = 60, log=None) -> int:
    """常驻循环。每 `interval` 秒问一次 `tick()`；它自己会判节流。"""
    import signal

    log = log or (lambda m: None)
    stop = {"v": False}

    def _term(signum, frame):  # noqa: ARG001
        log(f"收到信号 {signum}，本轮结束后退出")
        stop["v"] = True
        try:
            from agent_stack.runtime import shutdown as SHUTDOWN
            SHUTDOWN.request(f"autonomy 收到信号 {signum}")
        except Exception as exc:  # noqa: BLE001
            log(f"  ! 全局停止旗没写上：{type(exc).__name__}: {exc}")

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    log("自主探索驱动器启动")
    while not stop["v"]:
        try:
            out = tick(log=log)
            if out.get("skipped"):
                log(f"  · 跳过：{out['skipped']}")
        except Exception as exc:  # noqa: BLE001
            log(f"  ! 轮次异常：{type(exc).__name__}: {exc}")
        for _ in range(max(1, int(interval))):
            if stop["v"]:
                break
            time.sleep(1)
    return 0


__all__ = ["tick", "manager_tick", "explorer_tick", "discover_tick",
           "digest", "status",
           "load_state", "main_loop", "DEFAULTS", "DEFAULT_SEEDS",
           "state_path"]
