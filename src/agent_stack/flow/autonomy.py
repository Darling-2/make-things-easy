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

import json
import re
import os
import shutil
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import Origin, TopicPhase, WorkstreamState
from agent_stack.contracts.unit import QuadPhase
from agent_stack.ports import clock as CLOCK
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBS
from agent_stack.ports import process as PPROC
from agent_stack.ports.state import JsonState
from agent_stack.runtime.paths import home, life_dir, stack_root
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


#: 默认探索方向。用户的原话是"探索 agent 搜索了网页、GitHub，发现有个项目
#: 应用到设备会更好"。这三条就是那个动作的具体化：**先看现成的**，再看
#: 自己的失败模式，最后看通用技术。顺序有意义——从便宜到贵。
DEFAULT_SEEDS = (
    "在 GitHub 与网页上寻找适合 4GB 树莓派 5 的个人 agent 基础设施项目："
    "能在免费/离线模型下运行、能提升多 agent 协作或可观测性的。"
    "只考虑最近一年有维护、许可证清晰、依赖能在 aarch64 上装起来的。",
    # 分工口径（2026-11-07）：探索者管**向外升级**（外部新可能），向内的
    # 系统体检归管理者（manager_tick）。失败根因不用占轮换位——failed
    # topic 本来就有独立的 failure 种子机制。
    "在网上与 GitHub 上寻找能直接借鉴的 agent skills、工具与工作流实践"
    "（上下文管理、评测、沙箱、记忆、提示词模式），核对许可证与落地成本，"
    "评估引入后能替换或增强本系统的哪一块。",
    "寻找让 agent 会话更省 token、更快收敛的通用技术（上下文压缩、工具裁剪、"
    "结果缓存、批处理），并核对它能否在本机 4GB 内存与免费模型配额下落地。",
)

DEFAULTS = {
    "enabled": True,
    "interval_s": 3600,
    # 双角色各自节奏与配额：探索者高强度上网（默认每小时一轮外部研究），
    # 管理者向内体检更稀疏（6 小时）；每日配额分开，互不挤占。
    "explorer_every_s": 3600,
    "manager_every_s": 21600,
    "explorer_max_per_day": 12,
    "manager_max_per_day": 4,
    "explorer_fetch_budget": 6,
    "max_per_day": 12,
    "idle_grace_s": 600,
    "discovery_rounds": 2,
    # 高自主：failed 自动复盘重试（超限才转人工）+ 教训提炼开关
    "auto_retry": True,
    "auto_retry_max": 1,
    "auto_retry_cooldown_s": 1800,
    "lessons": True,
}


# 仓库根唯一推导在 runtime.paths（旧版这里复制了一份，源码树标记用
# src/ 而 paths 用 config/frozen.json，两份判据迟早分叉）。
_stack = stack_root


def _research_cwd() -> Path:
    # 探索会话可能写调研文件；cwd 必须是运行态目录，不能污染主仓。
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


# ── 状态 ────────────────────────────────────────────────────


def _retire(tried, name: str) -> list:
    """把一条失败记进退休名单（保持顺序、去重、截尾）。"""
    out = [str(x) for x in (tried or []) if str(x)]
    if name not in out:
        out.append(name)
    return out[-20:]






# ── 进化账本接线（提案全生命周期，flow/evolution.py）─────────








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
        # 产出账：立项 → 走完流程 → 真交付的条数（按 origin 与种子来源分列）。
        # 没有它，"自主跑了 79 次落地 17 次"只能靠对流水猜。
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
        # 知识库健康：条目数 + 命中分布（长期零命中的是 lesson/清理候选）
        "knowledge": _knowledge_health(st),
        # 进化账本一页：状态计数/待选评分/来源主题战绩/最近结局
        "evolution": _evolution().summary(),
    }

def _knowledge_health(st: dict) -> dict:
    kdir = life_dir() / "knowledge"
    try:
        files = sorted(kdir.glob("*.md"))
    except OSError:
        files = []
    hits = st.get("knowledge_hits") or {}
    never = [f.stem for f in files if f.stem not in hits]
    top = sorted(hits.items(), key=lambda kv: -int(kv[1].get("n") or 0))[:5]
    return {"files": len(files),
            "hit_top": [{"stem": k, "n": v.get("n")} for k, v in top],
            "never_hit": len(never), "never_examples": never[:6]}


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


# ── 知识库：探索者不该每次都从零开始 ────────────────────────
def _score_knowledge_file(f: Path, words: list[str]):
    """读单个知识文件并算覆盖度；读失败或零命中返回 None（跳过）。

    文件名命中加倍（命名是最强的自我标注），正文命中计 1.0。
    """
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（单个文件读不到就跳过：少一条参考，不是失败）
        return None
    head = text[:600].lower()
    stem_l = f.stem.lower()
    hit = 0.0
    for w in words:
        if w in stem_l:
            hit += 2.0
        elif w in head:
            hit += 1.0
    score = hit / len(words)      # 覆盖度：命中比例，不是命中次数
    if score <= 0:
        return None
    return score, f.stem, text.strip()


def _format_knowledge_pieces(scored: list, limit: int,
                            max_chars: int) -> list[str]:
    """按相关度顺序拼知识片段，总字符超预算即停止。"""
    out: list[str] = []
    used = 0
    for _, stem, text in scored[:limit]:
        if used >= max_chars:
            break
        piece = f"- {stem}：{text[:280]}"
        out.append(piece)
        used += len(piece)
    return out


def _record_knowledge_hits(scored: list, limit: int) -> None:
    """把本次命中写进 state.knowledge_hits（失败不阻断检索）。

    记忆生命周期：长期没人命中的条目在 status 里可见。只保留最近 80 条。
    """
    try:
        st = load_state()
        hits = st.get("knowledge_hits") or {}
        for _, stem, _ in scored[:limit]:
            e = hits.get(stem) or {"n": 0}
            e["n"] = int(e.get("n") or 0) + 1
            e["last"] = now()
            hits[stem] = e
        st["knowledge_hits"] = dict(list(hits.items())[-80:])
        _save(st)
    except (OSError, ValueError, TypeError):  # noqa: swallow（命中计数写失败不能阻断规划检索）
        pass


def knowledge_context(seed: str, *, limit: int = 3,
                      max_chars: int = 900) -> str:
    """从 `~/life/knowledge/*.md` 里挑与种子相关的沉淀，喂给探索者当起点。

    这是"自进化"最便宜的一格：v2 的好奇心线往知识库里写了几十条
    （skill-reuse / domain-* / fail-* / landing / lesson），v4 的探索线
    **曾经从来没读过它们**——同一类问题每次重新查网页，查到的结论第二次
    就被丢掉。

    检索（2026-11-05 升级）：**中英混合分词 + 覆盖度评分**。原来的正则词分词
    对中文几乎失效（整句中文被当成一个"词"，"限速节奏"匹配不上写着"限流"
    的条目）——现在英文按词、中文按 2-gram 滑窗，评分算**查询词的覆盖
    比例**（一条知识命中查询的一半词，比另一条只命中十分之一的更相关），
    文件名命中加倍。仍然无依赖、无索引：几十个文件全扫是毫秒级。命中同时
    记进 state（knowledge_hits）：长期没人命中的条目在 status() 里可见，
    它们要么过时要么没人再遇到，是下一条 lesson 的候选。
    """
    kdir = life_dir() / "knowledge"
    try:
        files = sorted(p for p in kdir.glob("*.md") if p.name != "INDEX.md")
    except OSError:
        return ""
    if not files:
        return ""
    words = _tokenize(seed)
    if not words:
        return ""
    limit_n = max(0, int(limit))
    scored: list[tuple[float, str, str]] = []
    for f in files:
        item = _score_knowledge_file(f, words)
        if item is not None:
            scored.append(item)
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = _format_knowledge_pieces(scored, limit_n, max_chars)
    if out:
        _record_knowledge_hits(scored, limit_n)
    if not out:
        return ""
    header = "知识库里与此相关的既有沉淀（先读它们，别重复查已经查过的结论）："
    return header + "\n" + "\n".join(out)


def _tokenize(text: str) -> list[str]:
    """中英混合分词：英文/数字按词（≥2 字符），中文按 2-gram 滑窗。

    为什么不用正则词一刀切：反斜杠w这个字符类在中文上把整句当成一个"词"，"限速节奏"
    永远匹配不上写着"限流"的条目——中文必须滑窗。2-gram 而不是整词分词
    是刻意的：不引依赖（jieba 太重），滑窗是子串匹配的超集，多出的碎片
    只影响排序不影响正确性。
    """
    text = (text or "").lower()
    out: list[str] = []
    for w in re.split(r"[^\w]+", text, flags=re.UNICODE):
        if not w:
            continue
        if re.search(r"[\u4e00-\u9fff]", w):
            if len(w) == 1:
                out.append(w)
            else:
                out += [w[i:i + 2] for i in range(len(w) - 1)]
        elif len(w) >= 2:
            out.append(w)
    return list(dict.fromkeys(out))   # 去重保序




# ── 空闲判据 ────────────────────────────────────────────────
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
        # 自主自己建的 topic 不算"主线在忙"：否则第一轮探索立项之后，
        # 系统会永远因为"有一个 P3 在跑"而不再探索——自主把自己锁死。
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


# ── 两类轮次 ────────────────────────────────────────────────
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


def _manager_normalize_findings(findings, raw_by_problem: dict, AR) -> list:
    """把 manager findings 与原始报告对齐补齐后归一化为提议。

    模型若给了 alternatives/touched_paths/risks/evidence/
    new_dimensions/effort/where，在这里按 problem 对回补齐，不让影响面
    在入队前被抹掉；补不到的由 completeness 显式标注缺失。
    """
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


def manager_tick(store: TopicStore, *, log=None) -> dict:
    """管理者体检：只读地看流程/设备/架构，产出**提议**（不立项）。"""
    from agent_stack.agents.manager import Manager, to_findings

    log = log or (lambda m: None)
    # 先消费树外治理待审请求（升级/僵局/打回触顶），再跑常规流程体检。
    governed = _manager_poll_governance(store, log)
    log("  · 管理者体检…")
    rep = Manager().review_flow(material=digest(store), cwd=_stack(),
                                store=store, log=log)
    findings = to_findings(rep, author="manager")
    # 向内自省（确定性指标提议）：与模型体检互补——模型看摘要，
    # 指标规则看账本数字；两路提议同标 origin_kind=internal 入同一队列。
    from agent_stack.flow import autonomy_roles as AR
    metrics = AR.collect_internal_metrics(store, stack_root=_stack())
    st = load_state()
    internal = AR.internal_proposals(
        metrics, previous=st.get("metrics_snapshot") or None)
    st["metrics_snapshot"] = {
        k: metrics.get(k) for k in
        ("attempts", "failure_modes", "checker_disagreements",
         "tokens_per_attempt", "code", "window_recent", "window_prior")}
    raw_by_problem = _manager_raw_index(rep)
    raw = _manager_normalize_findings(findings, raw_by_problem, AR)
    added = _enqueue_proposals(st, raw + internal)
    # 校准全局调阈 + 调后评估（变差自动回滚，见 flow/calibration.py）
    calibration = _manager_calibrate(store, log)
    st["last_manager_at"] = now()
    _save(st)
    _log_row({"kind": "manager", "origin_kind": "internal",
              "verdict": rep.get("verdict"),
              "problems": len(rep.get("problems") or []),
              "proposals": len(added),
              "internal_metric_proposals": len(internal),
              "attempts": metrics.get("attempts"),
              "model": rep.get("_model", ""),
              "parse_error": rep.get("parse_error", "")})
    log(f"  · 管理者结论={rep.get('verdict')}，新增提议 {len(added)} 条")
    return {"kind": "manager", "origin_kind": "internal",
            "verdict": rep.get("verdict"),
            "problems": rep.get("problems") or [],
            "proposals": added, "metrics": metrics,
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
        # 默认深度对比走执行壳模型会话（有界：每任务一次、600s 封顶）；
        # 模型不可用自动降级确定性评估并标注。显式 env 可关回纯确定性。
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
    st["research_cursor"] = out["next_cursor"]
    st["last_explorer_at"] = now()
    _save(st)
    _log_row({"kind": "explorer", "origin_kind": "external",
              "tasks": [t["theme"] for t in out["tasks"]],
              "fetches": out["fetches"], "proposals": len(added),
              "degraded": out["degraded"],
              "analyzer_mode": out.get("analyzer_mode", ""),
              "analyzer_calls": out.get("analyzer_calls", 0),
              "analyzer_fallbacks": out.get("analyzer_fallbacks", 0),
              "errors": out["errors"][:4]})
    log(f"  · 探索者外部研究：{len(out['tasks'])} 个主题、"
        f"取数 {out['fetches']} 次、新增提议 {len(added)} 条"
        + ("（降级：外部源不可达）" if out["degraded"] else ""))
    return {"kind": "explorer", "origin_kind": "external",
            "proposals": added, "degraded": out["degraded"],
            "analyzer_mode": out.get("analyzer_mode", ""),
            "errors": out["errors"], "tasks": out["tasks"]}




def _latest_failed_topic(store: TopicStore, st: dict):
    tried = set(st.get("failure_seed") or [])
    failed = [t for t in store.list(phase=TopicPhase.FAILED.value)
              if t.name not in tried]
    if not failed:
        return None
    # 按**最近一次更新**取，不是按名字字典序取最后一条：字典序选中的
    # 永远是"名字排在最后的旧 topic"，新失败反而永远排不上。
    return sorted(failed, key=lambda x: (x.updated_at or "", x.name))[-1]


def _failure_seed(t) -> tuple[str, str, str, str]:
    return (f"topic `{t.name}` 以「{t.closed_reason or '未知原因'}」失败在"
            f" {t.failed_at_phase or '未知阶段'}。查清根因：是模型能力、"
            f"提示词、流程闸门还是环境限制？给出一个可验证的改进。",
            "failure", "", t.name)


def _seed_inline(label: str, value) -> str:
    """同一行追加的可选字段（来源类型后的「｜复用方式」）；空值省略。"""
    return f"｜{label}：{value}" if value else ""


def _seed_line(label: str, value) -> str:
    """独占一行的可选标量字段；空值（含 0/空串/None）省略。"""
    return f"\n{label}：{value}" if value else ""


def _seed_list_line(label: str, value) -> str:
    """独占一行的可选列表字段；非空才输出，元素用「；」连接。"""
    if not value:
        return ""
    return f"\n{label}：{'；'.join(value or [])}"


def _experiment_seed_text(p: dict) -> str:
    exp = p.get("experiment") or {}
    if not exp.get("metric"):
        return ""
    return (f"假设「{exp.get('hypothesis') or '见预期收益'}」；"
            f"主指标 {exp['metric']}（{exp.get('direction')}），"
            f"观察窗 {exp.get('window_days') or 7} 天后系统自动"
            "判定兑现——验收标准必须与该指标对齐，不许用"
            "无关指标冒充收益")


def _risk_seed_text(p: dict) -> str:
    grade = p.get("risk_grade") or ""
    if grade == "guarded":
        return ("guarded（触及 src/scripts/config 或路径不明）："
                "验收必须含负向测试与回滚路径，改坏了要能自恢复")
    return grade


def _proposal_seed(p: dict) -> tuple[str, str, str, str]:
    src = str(p.get("source") or "explorer")
    srcs = "；".join(str(x.get("url") or "") for x in
                     (p.get("sources") or []) if isinstance(x, dict))
    missing = (p.get("completeness") or {}).get("missing")
    completeness = (
        f"\n字段完整性缺失：{'、'.join(missing or [])}"
        "（探索时补齐，不要当作已查过）"
        if missing else "")
    seed = (
        f"{p.get('problem', '')}\n\n"
        f"提议：{p.get('proposal', '')}\n"
        f"来源类型：{p.get('origin_kind') or src}"
        + _seed_inline("复用方式", p.get("reuse_mode"))
        + f"\n选择评分：{p.get('score')}（{p.get('score_why', '')}）"
        + _seed_line("与自身差异", p.get("diff_vs_self"))
        + _seed_line("根因假设", p.get("root_cause"))
        + f"\n证据：{'；'.join(p.get('evidence') or [])}"
        + _seed_line("外部来源", srcs)
        + _seed_line("预期收益", p.get("expected_benefit"))
        + _seed_line("成本", p.get("cost"))
        + _seed_list_line("风险", p.get("risks"))
        + _seed_list_line("备选方案", p.get("alternatives"))
        + _seed_list_line("预计触及路径", p.get("touched_paths"))
        + _seed_list_line("新维度", p.get("new_dimensions"))
        + _seed_line("实验契约", _experiment_seed_text(p))
        + _seed_line("风险分级", _risk_seed_text(p))
        + _seed_line("谱系", (f"父提案 {p.get('parent_id')} 的变体："
                              f"{p.get('variant_note')}"
                              if p.get("parent_id") else ""))
        + completeness
        + "\n请核实这条提议：它是否真的成立、有没有更简单的做法、"
          "会不会弄坏现有系统。落地统一经 Quad intake；"
          "验收标准必须能判定预期收益是否兑现（结局会回写进化账本复盘）。")
    return seed, src, str(p.get("id") or ""), ""


def _increment_seed() -> tuple[str, str, str, str] | None:
    """交付后增量探索：返回种子元组；无候选/读账失败返回 None。"""
    try:
        done_inc = set()
        for line in reversed(Path(life_dir()).joinpath("autonomy.jsonl")
                             .read_text(encoding="utf-8",
                                        errors="replace").splitlines()[-600:]):
            if '"source": "increment"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（丢一条 increment 残行 = done_inc 少记一个已集成 topic：集成清单可能把该 topic 再列一次；集成侧同日同目标复用不重切，幂等无损失）
                continue
            if d.get("topic"):
                done_inc.add(str(d["topic"]))
        integrated = []
        for line in reversed(Path(life_dir()).joinpath("autonomy.jsonl")
                             .read_text(encoding="utf-8",
                                        errors="replace").splitlines()[-800:]):
            if '"kind": "integrated"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（丢一条 integrated 候选坏行：清单少一行候选，只是展示不完整，没有写副作用）
                continue
            if str(d.get("topic") or "") not in done_inc:
                integrated.append(d)
        if integrated:
            d0 = integrated[0]     # 最近一次交付（倒序第一个）
            topic0 = str(d0.get("topic") or "")
            if topic0:
                seed = (
                    f"「{topic0}」刚刚交付（轮数 {d0.get('rounds')}，"
                    f"缺陷 {d0.get('defects')}）。以它为地基做一次"
                    f"**增量探索**：还漏了哪些维度/方面/现成方案/改进空间？"
                    f"新发现若成立，将触发新一轮规划与执行，逼近更优。"
                    f"证据给足，重复已知内容没有价值。")
                return seed, "increment", "", ""
    except Exception:  # noqa: BLE001  # noqa: swallow（增量探索读账失败=退回常规种子）
        pass
    return None


def _pick_seed(store: TopicStore, st: dict) -> tuple[str, str, str, str]:
    """选一个探索方向。返回 `(seed, 来源, proposal_id, 用掉的失败 topic)`。

    优先级：进化账本评分最高的合格提案 > 增量探索 > 失败模式 >
    轮换的默认方向（评分含来源战绩，管理者证据型提案天然占优）。
    提议带着证据，比默认方向具体得多；默认方向是"没有具体线索时看什么"。

    **每条失败只当一次种子**（第 4 个返回值会落进 `st["failure_seed"]`）。
    原来这里每次都取 `failed[-1]`，而 FAILED 是一条不会自己消失的账：
    实测 2026-11-04 的 `~/life/autonomy.jsonl` 六行里有五行是同一条
    「wp7e-ops-kit 规划多轮未通过」——自主线对着一条三周前的旧失败打了
    五夜转，既没搜网页也没看 github，完全偏离了"发现问题"这条线的设计。
    退休它，而不是把它当成永久的作业。
    """
    # 提案选择走进化账本评分（价值/成本/风险/证据/战绩/老化），
    # 不再 FIFO；reject 负知识与冻结触碰提案永不自动选中。
    _sync_proposals(st)
    EV = _evolution()
    try:
        from agent_stack.flow import autonomy_roles as _AR
        weak = set(_AR.collect_internal_metrics(
            store, stack_root=_stack()).get("weak_themes") or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（指标读不到就不加弱主题分，评分其余分项照常）
        weak = set()
    p = EV.select_next(weak_themes=weak)
    if p and str(p.get("analyzer") or "") == "deterministic":
        # 确定性阈值提案（最大文件这类卫生信号）让位于具体的新
        # 失败：失败现场有根因可查，卫生信号下轮还在。模型综合
        # 提案与外部提案不受此限（证据更具体）。
        t = _latest_failed_topic(store, st)
        if t is not None:
            return _failure_seed(t)
    if p:
        return _proposal_seed(p)
    inc = _increment_seed()
    if inc is not None:
        return inc
    t = _latest_failed_topic(store, st)
    if t is not None:
        return _failure_seed(t)
    seeds = list(DEFAULT_SEEDS)
    i = int(st.get("seed_cursor") or 0) % len(seeds)
    return seeds[i], "rotation", "", ""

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
    # 个人上下文探索（2026-11-14 用户口径）：≥20h 一次；种子来自主人的
    # 身份/项目/个人信息；提案与系统自身无关时**不自主立项**，落
    # needs-human 请示。账读 autonomy.jsonl，不新增 state 键。
    if not _personal_due():
        return None
    # 个人探索不限频是用户口径，但不能饿死提案队列：有合格
    # 待选提案时本轮先消费队列，personal 下轮再跑。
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


def _record_proposal_outcome(r, pid: str, ok: bool, topic: str,
                             store=None) -> None:
    if not pid:
        return
    # 进化账本：discovery 审查结论落账（通过→selected，
    # 否决→evaluation_failed 冷却）。此前只有 state.used_at
    # 半程账且会被截尾挤掉，结局更无人回写（见 evolution.py）。
    EV = _evolution()
    if ok and topic:
        # 立项即钉实验契约：基线以此刻内部指标实测为准，
        # 落地后观察窗满由 verify_landed 对照判定兑现。
        experiment = None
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
        EV.mark_selected(pid, topic, experiment=experiment)
        return
    # 否决理由全文回流：r.note 常为空/一句话，检查者结构化
    # 反馈在 loop.verdict 里——只记 note 等于把理由丢掉，
    # 下一轮 seed_feedback 无从喂回。
    EV.mark_evaluation_failed(
        pid, note=(_proposal_feedback(r) or str(r.note or ""))[:1000])


def _mark_lineage_selected(pid: str, topic: str, source: str, log) -> None:
    # 血统账（lineage.jsonl）兼容保留；结局由 tick 对账回写
    # （reconcile_evolution），不再等不存在的关闭路径通知。
    from agent_stack.flow import proposal_lineage as _PL
    try:
        _PL.mark_selected(pid, topic, source, log=log)
    except Exception as _exc:  # noqa: swallow（血统账失败不挡立项：进化账本是权威）
        log(f"  ! 提案血统写账失败：{type(_exc).__name__}: {_exc}")


def discover_tick(store: TopicStore, *, log=None) -> dict:
    """探索者调研 → 检查者评估 → （通过则）立项。"""
    from agent_stack.flow import discovery as DISC

    log = log or (lambda m: None)
    # 先消费已批复的个人提案（主人点「已处理」+note 的行），再谈新探索。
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
    # 立项的 origin 跟着种子来源走：管理者提议（已由它带着证据初审过）
    # 立项为 manager（P2），排在自主自找的（autonomous，P3）前面。
    # 原来一律 autonomous——Origin.MANAGER 在整条链路上没有任何生产者，
    # "管理者提议"和"随手轮换的方向"同优先级，提议的价值体现不出来。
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
        # 立项时把"这条 topic 来自哪个种子来源"记进 state：
        # 交付时 note_integrated 靠它做来源归因（哪条线真的在产出）。
        st = _remember_topic_source(topic, source)
    # INFRA/STOPPED 不是提案被否：上游 429/重启把好提案写成
    # evaluation_failed + 30 天冷却，等于一次故障钉死一个月
    # 还污染战绩。提案保持 proposed，下轮重试；只记流水。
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
        # **无论这次探索成没成都要退休它**：这条失败已经被拿来查过一次根因。
        # 只在成功时记等于"没查明白就可以永远重查"，而那正是打转的成因。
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
    # 候选排序要**确定**：优先级高的失败先收拾（P0 的失败最疼），同档里
    # 最新的先（它的上下文最热、重试成功率最高）。不排序的话 picked 谁
    # 全看账本行的字典序——实测测试里先被捞走的是名字字典序最大的旧账。
    candidates = [t for t in store.list(phase=TopicPhase.FAILED.value)]
    candidates.sort(key=lambda t: (t.updated_at or "", t.name), reverse=True)
    candidates.sort(key=lambda t: t.priority)
    for t in candidates:
        if t.engine_version == "quad_step_v1":
            continue
        if str(t.closed_reason or "").startswith("人工终止"):
            continue
        infra_fail, infra_run = _infra_failure(store, t)
        # 产品重试额度与 infra 重试额度是两本账：infra 失败不烧产品额度，
        # 但 infra 自己也有上限（INFRA_RETRY_MAX）。到了上限必须停，
        # 不能因为 auto_retries 还低就无限重试——上游一直 502 时那正是
        # "永远不收敛"的来源。非 infra 失败仍按产品额度判。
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
    # 兑现验证清扫：landed 观察窗满 → 对照当前指标判
    # confirmed/regressed/inconclusive。regressed 不只记账：
    # 自动生成回滚/修复提案入队（带验证证据），经同一条
    # discovery 检查链立项——自进化搞坏了自己，自己收拾。
    verified = {"judged": [], "regressed": [], "count": 0}
    try:
        if EV.verification_due():
            from agent_stack.flow import autonomy_roles as _AR
            metrics = _AR.collect_internal_metrics(
                store, stack_root=_stack())
            verified = EV.verify_landed(metrics, log=log)
            for bad in verified["regressed"]:
                ver = bad.get("verification") or {}
                rollback = {
                    "id": f"rollback-{bad['id']}",
                    "source": "manager", "author": "manager",
                    "origin_kind": "internal",
                    "problem": (f"已落地提案「{str(bad.get('problem') or '')[:80]}」"
                                f"兑现验证 regressed：{ver.get('detail')}"),
                    "proposal": ("复盘该变更的实际影响，回滚或修复引入的"
                                 "退化，并补负向测试防止同类回归"),
                    "evidence": [f"verification={ver}",
                                 f"topic={bad.get('topic')}"],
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


# ── 主入口 ──────────────────────────────────────────────────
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
        # 自主线自己坏了不该把进程带死：记一行、下一轮再来。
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
    # 结构化 tick 结果（obslog）：提议数/topic 是聚合面，提议原文不进日志。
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
        # 急停检查（V5 审计发现：halt 不停 autonomy，HALTED 对它无效）。
        # 跟 flow.py 的 SHUTDOWN.install_check 同一形状，但这里用轮询而非
        # inotify——autonomy 是 60s 节奏的循环，不是秒级响应的进程。
        from agent_stack.ops import engine as _ENG
        if _ENG.halted().exists():
            return {"skipped": "HALTED（急停中）"}
        st = load_state()
        # 进化对账先于一切节流判断：结局回写是账务不是探索，
        # 关掉探索也不该让已立项提案的结局烂在账上。
        try:
            reconcile_evolution(store, log=log)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（对账失败下一轮再来，不挡自主线）
            log(f"  ! 进化对账失败：{type(exc).__name__}: {exc}")
        if not cfg["enabled"] and not force:
            return {"skipped": "自主探索已关闭（面板 autonomy.enabled）"}

        # 失败自动重试先于探索/体检：这是"收拾自己搞砸的事"，不该排在
        # 新方向后面，也不该被 interval_s 节律绑住（它自己有 per-topic
        # 冷却）。没东西可重试时静默继续走原流程。
        rt = _tick_retrial(store, log)
        if rt is not None:
            return rt
        # 树外治理待审请求轮询：不依赖 2h 巡检节律，每轮自主先消费。
        governed = _tick_governance(store, log)
        if governed is not None:
            return governed
        # 磁盘低水位旗（supervisor 写 ~/life/DISK-LOW）：暂停开新活
        # （战略提案/探索者/管理者/discover 立项），在飞的收拾工作
        # （自动重试、治理轮询，上面已跑）不受影响；旗撤下自动续。
        # 真闸在 intake 磁盘水位，这里是自治侧的显式信号消费——
        # 不读旗的话自治会每轮空转尝试立项再被 intake 拒。
        low = _tick_disk_low(force, log)
        if low is not None:
            return low

        idle, why = _idle(store, cfg)
        if not idle and not force:
            return {"skipped": why}
        ok, why = _daily_ok(st, cfg)
        if not ok and not force:
            return {"skipped": why}

        # 战略提案：空闲时先问"下一步最值得做的大事是什么"。它有自己的
        # 每日节律；不到期就跳过，不占用探索/体检的轮次。提案只进待批准
        # 队列，不自动开工。
        sp = _tick_strategy(store, log)
        if sp is not None:
            return sp
        skip = _tick_interval_skip(st, cfg, force)
        if skip is not None:
            return skip

        # 双角色各自节奏与每日配额 + backlog 感知（见
        # _tick_pick_kind：有合格提案待消费时先立项再生产，
        # 否则默认节律下 discover 结构性饿死）。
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
            # 全局停止旗写失败不能静默：本地 `stop` 只让这个循环收工，
            # 别的进程（会话、桥、网关）没人通知就会继续 fork 下去。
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
