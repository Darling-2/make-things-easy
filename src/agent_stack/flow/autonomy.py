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

STATE_NAME = "autonomy.json"
LOG_NAME = "autonomy.jsonl"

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


def state_path() -> Path:
    return life_dir() / STATE_NAME


def _state() -> JsonState:
    return JsonState(life_dir())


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
def _blank() -> dict:
    # ⚠ `load_state()` 只保留这张清单里的键（白名单防脏写），**新增 state 键
    # 必须同时加在这里**，否则写入成功、读回即丢——产出账第一次实测就是这么
    # 静默归零的（2026-11-05，写进去了、load 回来没了，像没发生过）。
    return {"last_at": "", "last_kind": "", "last_result": "", "last_topic": "",
            "last_manager_at": "", "last_explorer_at": "",
            "explorer_count_today": 0, "manager_count_today": 0,
            "research_cursor": 0,
            "day": "", "count_today": 0,
            "proposals": [], "seed_cursor": 0, "history": [],
            #: 已经拿来当过探索种子的失败 topic。退休名单只增不减（截尾 20 条），
            #: 人手动重试某条 topic 时会把它从 FAILED 挪走，名单留着不影响。
            "failure_seed": [],
            #: 立项时的 topic→种子来源映射（只留 50 条），交付时做来源归因。
            "topics_src": {},
            #: 产出账：自主线立项并真正交付的条数（按 origin / 种子来源分列）。
            "landed_total": 0, "landed_by_origin": {}, "landed_by_source": {},
            #: 质量维度：历次交付的轮数总和（除以 landed_total = 平均轮数，
            #: 同类目标花的轮数变少才是"变聪明"的可判定信号）与最近一次交付。
            "landed_rounds": 0, "landed_last": {},
            #: 知识条目的检索命中计数（记忆生命周期：长期零命中的条目要么
            #: 过时要么没人再遇到——status 里可见，是下一条 lesson/清理候选）。
            "knowledge_hits": {},
            #: 上轮内部指标快照（管理者趋势对比：变坏才提案，
            #: 恒真信号无变化不重复提）。
            "metrics_snapshot": {}}


def _retire(tried, name: str) -> list:
    """把一条失败记进退休名单（保持顺序、去重、截尾）。"""
    out = [str(x) for x in (tried or []) if str(x)]
    if name not in out:
        out.append(name)
    return out[-20:]


def load_state() -> dict:
    d = _state().read(STATE_NAME, None)
    if not isinstance(d, dict):
        return _blank()
    out = _blank()
    out.update({k: v for k, v in d.items() if k in out})
    return out


def _save(st: dict) -> None:
    st["history"] = (st.get("history") or [])[-30:]
    # proposals 只是进化账本的投影（控制台兼容面），权威在
    # flow/evolution.py 的只追加账本——这里截尾不再丢提案。
    st["proposals"] = (st.get("proposals") or [])[:20]
    _state().write(STATE_NAME, st)


# ── 进化账本接线（提案全生命周期，flow/evolution.py）─────────
def _evolution():
    from agent_stack.flow import evolution as EV
    return EV


def _sync_proposals(st: dict) -> dict:
    """state.proposals ↔ 进化账本双向同步，返回账本入账结果。

    入账：state 里有、账本里没有的提案（旧版本遗留/手工写入）
    迁入账本；state 里标了 used_at 而账本仍 proposed 的，按
    outcome 同步终局（立项→selected，未通过→evaluation_failed）。
    投影：账本状态写回 state.proposals（待选按评分在前，终局
    在后），控制台与旧读方不用改。
    """
    EV = _evolution()
    legacy = [p for p in (st.get("proposals") or []) if isinstance(p, dict)]
    for p in legacy:
        if not p.get("id") and p.get("problem"):
            # 旧格式提案没有 id：按问题确定性补 id 再迁入账本，
            # 不能因为格式旧就把待用提案静默丢掉。
            import hashlib
            p["id"] = "leg-" + hashlib.sha256(
                str(p["problem"]).encode()).hexdigest()[:10]
            p.setdefault("source", "manager")
            p.setdefault("origin_kind", "internal")
    result = EV.record_proposals(
        [p for p in legacy if not p.get("used_at")])
    for p in legacy:
        if not p.get("used_at") or not p.get("id"):
            continue
        outcome = str(p.get("outcome") or "")
        if outcome.startswith("立项"):
            EV.mark_selected(str(p["id"]),
                             outcome.removeprefix("立项").strip())
        else:
            EV.mark_evaluation_failed(str(p["id"]), note=outcome or "已用")
    rows = EV.proposals()
    record = EV.track_record(rows)
    projected = []
    for p in rows:
        scored = EV.score_proposal(p, record=record)
        # 投影字段与 normalize/账本共用单一事实源，不再各写白名单
        # （旧白名单漏 alternatives/touched_paths 等，投影回 state
        # 后种子装配就再也看不到影响面与备选）。
        from agent_stack.flow.autonomy_roles import PROPOSAL_FIELDS
        item = {k: p.get(k) for k in PROPOSAL_FIELDS
                if p.get(k) not in (None, "")}
        # 结局随投影回流：manager digest 与 seed 反馈靠它知道
        # 自己提案被否/落地的真实原因，而不是只看 state 一个词。
        if p.get("outcome"):
            item["outcome"] = p["outcome"]
        item["state"] = p["state"]
        item["score"] = scored["score"]
        item["score_why"] = scored["why"]
        item["needs_human"] = scored["needs_human"]
        item["used_at"] = ("" if p["state"] == "proposed"
                           else p.get("selected_at") or
                           p.get("closed_at") or p.get("proposed_at") or "")
        if p.get("topic"):
            item["topic"] = p["topic"]
        projected.append(item)
    projected.sort(key=lambda x: (x["state"] != "proposed",
                                  -float(x.get("score") or 0)))
    st["proposals"] = projected[:20]
    return result


def _enqueue_proposals(st: dict, new: list[dict]) -> list[dict]:
    """新提案先进进化账本（全历史去重），再同步投影回 state。

    返回本批真正新增且可立项的提案（reject 负知识入账但不算
    待选产出——它防的是下轮重复研究，不是立项候选）。
    """
    EV = _evolution()
    result = EV.record_proposals(new)
    _sync_proposals(st)
    return [p for p in result["added"] if p["state"] == "proposed"]


def _log_row(row: dict) -> None:
    """自主流水（`~/life/autonomy.jsonl`）。

    写不进去不阻断本轮，但必须喊出来：这条流水是面板上"自主到底跑过没有"
    的唯一证据，静默失败会被读成"没跑"。
    """
    try:
        _state().append(LOG_NAME, {"ts": now(), **row})
    except Exception as exc:  # noqa: BLE001
        print(f"! 自主流水写不进：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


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
    scored: list[tuple[float, str, str]] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单个文件读不到就跳过：少一条参考，不是失败）
            continue
        head = text[:600].lower()
        stem_l = f.stem.lower()
        hit = 0.0
        for w in words:
            if w in stem_l:
                hit += 2.0            # 文件名命中加倍（命名是最强的自我标注）
            elif w in head:
                hit += 1.0
        score = hit / len(words)      # 覆盖度：命中比例，不是命中次数
        if score <= 0:
            continue
        scored.append((score, f.stem, text.strip()))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    used = 0
    for _, stem, text in scored[:max(0, int(limit))]:
        if used >= max_chars:
            break
        piece = f"- {stem}：{text[:280]}"
        out.append(piece)
        used += len(piece)
    if out:
        # 命中计数（记忆生命周期：长期没人命中的条目在 status 里可见）
        try:
            st = load_state()
            hits = st.get("knowledge_hits") or {}
            for _, stem, _ in scored[:max(0, int(limit))]:
                e = hits.get(stem) or {"n": 0}
                e["n"] = int(e.get("n") or 0) + 1
                e["last"] = now()
                hits[stem] = e
            st["knowledge_hits"] = dict(list(hits.items())[-80:])
            _save(st)
        except (OSError, ValueError, TypeError):  # noqa: swallow（命中计数写失败不能阻断规划检索）
            pass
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


def _review_defects(store, name: str) -> list[str]:
    """这个 topic 一路上被检查者挑过的缺陷（去重，来自 {gate}.review 事件）。"""
    out: list[str] = []
    seen: set[str] = set()
    p = store.dir(name) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:  # noqa: swallow（半截 JSON 行跳过：同文件其余审查事件照读，缺陷清单少一条不致错）
            continue
        if not str(e.get("event") or "").endswith(".review"):
            continue
        for d in (e.get("defects") or [])[:3]:
            d = str(d)[:160].strip()
            if d and d not in seen:
                seen.add(d)
                out.append(d)
    return out


def _distill(store, name: str, *, origin: str, goal: str,
             rounds: dict, model: str, defects: list[str]) -> str:
    """交付 → 知识沉淀（自进化的**写路径**）。

    这条闭环在 v4 缺了一半：探索线读 `~/life/knowledge`（knowledge_context），
    但交付之后没有任何东西写回去——经验只活在交付报告里，下次探索还得
    重新查。这里**机械地**把"目标/轮数/主要缺陷/结论"落成一条知识条目：
    不调模型、不编教训，每个字段都能对回账本。下次探索相似目标时，
    knowledge_context 会把它带进起点。
    """
    kdir = life_dir() / "knowledge"
    try:
        kdir.mkdir(parents=True, exist_ok=True)
        # 上限：landing 条目最多 100 条，超出删最旧的（知识库不是审计账，
        # 审计在 topics/<t>/events.jsonl 与 ~/life/archive，永不删）。
        landings = sorted(kdir.glob("*-landing-*.md"))
        for old in landings[:-99]:
            old.unlink(missing_ok=True)
        ts = time.strftime("%Y%m%d-%H%M")
        rsum = "、".join(f"{k} {v} 轮" for k, v in sorted(rounds.items()) if v)
        lines = [
            f"# landing: {name}",
            f"- 来源：{origin or 'unknown'}｜汇总模型：{model or '?'}｜"
            f"交付时间：{now()}",
            f"- 目标：{goal[:300] or '（未记录）'}",
            f"- 轮数账：{rsum or '（无记录）'}",
        ]
        if defects:
            lines.append("- 一路上被检查者挑过的缺陷（去重前 5，说明这类目标的坑）：")
            lines += [f"  - {d}" for d in defects[:5]]
        lines.append("- 结论：终审通过，已合并交付。复用起点：先看上面的轮数与"
                     "缺陷，别把试过的路再走一遍。")
        path = kdir / f"{ts}-landing-{name}.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path.name)
    except OSError as exc:  # noqa: swallow（知识库写不进：少一条沉淀，交付照常）
        print(f"! 知识沉淀写不进：{type(exc).__name__}: {exc}", file=sys.stderr)
        return ""


def note_integrated(store, name: str, origin: str = "") -> None:
    """一条 topic 交付关闭了 → 记产出账 + 沉淀知识（自进化的一步）。

    这是一笔"进化有没有发生"的账：探索线立项 → 走完流程 → 真的交付，
    才算这条自主线产生了价值。只有流水（kind=discover/manager）没有
    产出账，"自主跑了 79 次、落地 17 次"这种数字就只能靠对账本猜。
    `origin` 决定记在哪一栏；来源归因用 state 里立项时记的 topics_src。

    质量维度：**轮数**。同样一件事花的轮数变少，才是"系统变聪明了"的
    可判定信号（SICA 用 benchmark 分，我们用"同类目标的轮数趋势"——
    没有基准测试的领域里最诚实的一个）。缺陷清单同时沉淀进知识库。
    """
    st = load_state()
    src = (st.get("topics_src") or {}).get(name, "")
    st["landed_total"] = int(st.get("landed_total") or 0) + 1
    by_origin = st.setdefault("landed_by_origin", {})
    key = origin or "unknown"
    by_origin[key] = int(by_origin.get(key) or 0) + 1
    if src:
        by_src = st.setdefault("landed_by_source", {})
        by_src[src] = int(by_src.get(src) or 0) + 1
    # 立项来源映射只留最近 50 条：它只服务于归因，不是审计账（审计在 events）
    ts = st.get("topics_src") or {}
    ts.pop(name, None)
    st["topics_src"] = dict(list(ts.items())[-50:])

    # 质量事实：目标/轮数/汇总模型/缺陷，全部从账本读，不问模型
    goal, rounds, model = "", {}, ""
    try:
        t = store.load(name)
        goal = str(t.goal or "")
        model = str(t.assembly_model or "")
        # "infra_streak" 是连续故障计数（runner.INFRA_STREAK），不是阶段轮数；
        # 字面量而不是 import：autonomy 不该为一把计数键牵出对 runner 的依赖。
        rounds = {k: int(v) for k, v in (t.rounds or {}).items()
                  if isinstance(v, (int, float)) and k != "infra_streak"}
    except Exception:  # noqa: BLE001  # noqa: swallow（meta 读不到：产出账照记，质量格留空）
        pass
    defects = _review_defects(store, name)
    n_rounds = sum(v for k, v in rounds.items() if k != "legacy")
    st["landed_rounds"] = int(st.get("landed_rounds") or 0) + n_rounds
    st["landed_last"] = {"topic": name, "rounds": n_rounds,
                         "defects": len(defects), "at": now()}
    _save(st)
    path = _distill(store, name, origin=key, goal=goal, rounds=rounds,
                    model=model, defects=defects)
    _log_row({"kind": "integrated", "topic": name, "origin": key,
              "from_source": src or "", "rounds": n_rounds,
              "defects": len(defects), "knowledge": path})
    # 教训层（可泛化）：landing 是事实，lesson 是抽象。失败不拖交付。
    # 单次尝试（attempts=1）：这是**同步**挂在交付路径上的学习动作，
    # 两次尝试最多挡状态机 3 分钟——为一条 nice-to-have 的教训不值。
    from agent_stack.flow import lessons as LS
    if LS.lessons_enabled():
        LS.distill(store, name, kind="landed", life_dir=life_dir(), attempts=1)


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


# ── 系统摘要（管理者看的材料）────────────────────────────────
def digest(store: TopicStore, *, max_chars: int = 7000) -> str:
    """控制面采集的系统实况。**不是模型自述**，每条都能被第三方核对。"""
    from agent_stack.ops import engine as EN

    lines: list[str] = [f"# 时间\n{now()}"]

    # 引擎与租约
    try:
        res = EN.resolve()
        hold = EN.holder()
        lines.append(
            "# 推进器\n"
            f"- 该开：{res.get('engine')}（{res.get('why', '')}）\n"
            f"- 租约文件记录（不证明当前持锁）：{hold.get('loop') or '（无可读记录）'}"
            f" pid={hold.get('pid') or '?'} 自 {hold.get('at') or '?'}\n"
            f"- 急停：{'是' if EN.halted().exists() else '否'}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"# 推进器\n- 读不到：{type(exc).__name__}: {exc}")

    # 资源（跨平台：内存/磁盘/负载都走平台适配，Windows 上没有 /proc 也能读）
    try:
        from agent_stack.runtime import platform_resources as PR
        mem = PR.memory_status()
        load = PPROC.loadavg()
        du = shutil.disk_usage(str(home()))
        free_gb = du.free / 1e9
        total_gb = du.total / 1e9
        temp = ""
        for p in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
            try:
                temp = f"{int(p.read_text().strip()) / 1000:.1f}°C"
                break
            except (OSError, ValueError):  # noqa: swallow（温度区有的读得到有的读不到（虚拟化/权限），跳过去拿下一个）
                continue
        mem_text = (f"{mem.avail_mb}MB / {mem.total_mb}MB"
                    if mem.known and mem.total_mb is not None else "未知")
        load_text = ("%.2f %.2f %.2f" % load) if load else "未知"
        lines.append(
            "# 设备\n"
            f"- 内存可用 {mem_text}\n"
            f"- 负载 {load_text}\n"
            f"- 磁盘 {free_gb:.1f}GB 可用 / {total_gb:.1f}GB\n"
            f"- 温度 {temp or '未知'}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"# 设备\n- 读不到：{type(exc).__name__}: {exc}")

    # 服务状态：管理者的职责第一条就是"确认查过服务"，但它只有只读工具，
    # 跑不了 systemctl。控制面把结果采集进来，它才能核对"某个服务是不是
    # 真的挂了"，而不是凭感觉报正常/异常。
    try:
        from agent_stack.ports import exec as _PEXEC
        units = ["agent-autonomy.service", "agent-dashboard.service",
                 "agent-supervisor.service", "agent-bridge.service"]
        try:
            from agent_stack.ops import engine as _EN
            # 推进器单元名**不写死**：`ops/engine` 是唯一事实源。
            # 写死一份的后果和控制在别处写死一样——换引擎后这里还在看
            # 一个不存在的单元，服务表永远显示 inactive。
            units = list(dict.fromkeys([_EN.ENGINE_UNITS["flow"],
                                        *units, *_EN.LOOP_UNITS]))
        except Exception:  # noqa: BLE001  # noqa: swallow（引擎模块读不到：用固定清单，少几个别名）
            pass
        r = _PEXEC.run(["systemctl", "--user", "is-active", *units],
                       timeout=8)
        states = (r.out or "").split()
        # 事件触发型单元 inactive 是**正常**：bridge 由消息队列的 path 单元
        # 拉起，一轮处理完就退出。不标注的话，每次体检都会把它报成
        # "服务挂了"，真正的异常反而被这条噪音淹没。
        expect_inactive = {
            "agent-bridge.service": "事件触发，inactive 正常",
        }
        if r.rc == 0 and len(states) == len(units):
            lines.append("# 服务（systemctl --user）\n" + "\n".join(
                f"- {u}：{s}"
                + (f"（{expect_inactive[u]}）"
                   if u in expect_inactive and s != "active" else "")
                for u, s in zip(units, states)))
        else:
            lines.append(f"# 服务（systemctl --user）\n- 读不到：rc={r.rc}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到服务状态：明确写读不到，不写"正常"）
        lines.append(f"# 服务（systemctl --user）\n- 读不到："
                     f"{type(exc).__name__}: {exc}")

    # 待人工（授权/外部动作）：管理者需要知道"有没有事在等人"，
    # 否则它会把"人的授权没到"误判成"系统卡住"，或者反过来漏报。
    try:
        nh = life_dir() / "needs-human.jsonl"
        rows: list[dict] = []
        for line in nh.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（单行坏 JSON 跳过：其余待办照常上报）
                continue
            if isinstance(d, dict):
                rows.append(d)
        rows = rows[-5:]
        lines.append("# 待人工（授权/外部动作）\n" + (
            "\n".join(f"- {x.get('topic') or '?'}｜{x.get('kind') or '?'}｜"
                      f"{str(x.get('needs') or x.get('why') or '')[:120]}"
                      for x in rows) if rows else "- 0 条"))
    except FileNotFoundError:  # noqa: swallow（没有清单 = 确实没有待人工）
        lines.append("# 待人工（授权/外部动作）\n- 0 条")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（清单坏了：写读不到，不猜 0 条）
        lines.append(f"# 待人工（授权/外部动作）\n- 读不到："
                     f"{type(exc).__name__}: {exc}")

    # topic 账本：异常优先，其次在飞，最后最近收尾的几条。
    # 以前这里 `store.list()` 排序后取 `rows[-20:]`，取到的是**目录名字典序
    # 最后 20 个**，不是最近 20 个——管理者看到的可能是一批早已结束的旧 topic，
    # 真正的失败/隔离反而被挤掉。
    topics = [t for t in store.list() if t.phase != TopicPhase.LEGACY.value]
    odd = [t for t in topics
           if t.phase in (TopicPhase.FAILED.value,
                          TopicPhase.QUARANTINED.value,
                          TopicPhase.PAUSED.value)]
    live = [t for t in topics
            if t.phase not in (TopicPhase.CLOSED.value,
                               TopicPhase.FAILED.value,
                               TopicPhase.QUARANTINED.value,
                               TopicPhase.PAUSED.value)]
    done = sorted([t for t in topics if t.phase == TopicPhase.CLOSED.value],
                  key=lambda t: (t.updated_at or "", t.name), reverse=True)[:8]

    def _row(t) -> str:
        ws = store.load_workstreams(t.name)
        quad_note = ""
        if getattr(t, "engine_version", "") == "quad_step_v1":
            # Quad 的进度在 nodes/{unit}/unit.json，不在 workstream.json；
            # 只读旧账本会让管理者看到的所有 Quad topic 都像空壳。
            try:
                from agent_stack.store.quad import QuadStore
                units = [u for u in QuadStore(store, t.name).list()
                         if u.control_state != "retired" and not u.superseded_by]
                done_n = sum(1 for u in units
                             if u.phase == QuadPhase.COMPLETED.value)
                quad_note = f"｜units={len(units)}（完成 {done_n}）"
            except Exception as exc:  # noqa: BLE001（单 topic 账本坏了不拖垮管理者摘要）
                quad_note = f"｜units 读不到：{type(exc).__name__}"
        return (f"- {t.name}｜{t.phase}｜P{t.priority}｜{t.tag.origin}｜"
                f"rounds={json.dumps(t.rounds, ensure_ascii=False)}"
                + quad_note
                + (f"｜{t.closed_reason[:60]}" if t.closed_reason else "")
                + (f"｜failed_at={t.failed_at_phase}" if t.failed_at_phase else "")
                + (f"｜ws={len(ws)}（成功 {sum(1 for w in ws if w.ok)}）" if ws else ""))

    if odd:
        lines.append("# 异常 topic（优先核对：失败/隔离/暂停）\n"
                     + "\n".join(_row(t) for t in odd[:10]))
    if live:
        lines.append("# 在飞 topic\n" + "\n".join(_row(t) for t in live[:12]))
    if done:
        lines.append("# 最近收尾的 topic\n" + "\n".join(_row(t) for t in done))

    # 最近事件：按更新时间取最近 6 个 topic，而不是目录名字典序的最后 6 个。
    evs: list[str] = []
    recent_topics = sorted(topics, key=lambda t: (t.updated_at or "", t.name),
                           reverse=True)[:6]
    for t in recent_topics:
        p = store.dir(t.name) / "events.jsonl"
        try:
            tail = p.read_text(encoding="utf-8").splitlines()[-4:]
        except OSError:  # noqa: swallow（这个 topic 还没产生事件文件，没有就是没有）
            continue
        for ln in tail:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过——同一文件里其他事件照样进摘要）
                continue
            evs.append(f"- {e.get('ts')} {t.name} {e.get('event')}"
                       f" {str({k: v for k, v in e.items() if k not in ('ts', 'event')})[:100]}")
    lines.append("# 最近事件\n" + ("\n".join(evs[-16:]) or "（无）"))

    # 自己提案的结局与被否原因：manager 不看结局就会重复提已被否的
    # 问题（靠 dedup 静默抑制，质量无法靠裁决改进）。账本是事实源，
    # 这里只投影最近终局 + 待选完整性，不编造。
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
        lines.append("# 自己提案的结局（勿重复已被否方向）\n" + (
            "\n".join(out_lines) if out_lines else "- 暂无终局提案")
            + f"\n- 待选 {len(pending_rows)} 条，其中字段不完整 "
              f"{len(incomplete)} 条（缺 evidence/risks/alternatives/"
              "touched_paths/expected_benefit 之一）")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不到写明，不猜结局）
        lines.append(f"# 自己提案的结局\n- 读不到：{type(exc).__name__}: {exc}")

    # 代码规模（架构漂移的粗信号）
    try:
        src = _stack() / "src" / "agent_stack"
        counts = {}
        for d in sorted(p for p in src.iterdir()
                        if p.is_dir() and not p.name.startswith("_")):
            n = sum(1 for _ in d.rglob("*.py"))
            counts[d.name] = n
        lines.append("# 模块规模（.py 文件数）\n" +
                     "、".join(f"{k}={v}" for k, v in counts.items()))
    except OSError as exc:
        # 这一节是给管理者看架构漂移用的粗信号：读不到必须写成"读不到"。
        # 整节消失会被读成"模块没变化"，那是相反的结论。
        lines.append(f"# 模块规模（.py 文件数）\n- 读不到：{type(exc).__name__}: {exc}")

    text = "\n\n".join(lines)
    return text[:max_chars]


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
def manager_tick(store: TopicStore, *, log=None) -> dict:
    """管理者体检：只读地看流程/设备/架构，产出**提议**（不立项）。"""
    from agent_stack.agents.manager import Manager, to_findings

    log = log or (lambda m: None)
    # 先消费树外治理待审请求（升级/僵局/打回触顶），再跑常规流程体检。
    governed = []
    try:
        from agent_stack.flow import quad_governance as QG
        governed = QG.poll_pending_requests(store, limit=3, who="topic-manager")
        if governed:
            log(f"  · 树外治理待审请求处理 {len(governed)} 条")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（治理轮询失败不阻断体检）
        log(f"  ! 治理轮询失败：{type(exc).__name__}: {exc}")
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
    raw = []
    # to_findings 把 alternatives/touched_paths 写死为空、effort 写死
    # medium（agents/manager.py）；原始报告 proposals/problems 里
    # 模型若给了这些字段，在这里按 problem 对回补齐，不让影响面在
    # 入队前被抹掉。补不到的由 completeness 显式标注缺失。
    _raw_by_problem = {}
    for _src in list(rep.get("proposals") or []) + list(
            rep.get("problems") or []):
        if isinstance(_src, dict):
            _key = str(_src.get("problem") or "").strip()
            if _key:
                _raw_by_problem.setdefault(_key, _src)
            _where = str(_src.get("where") or "").strip()
            _what = str(_src.get("what") or "").strip()
            if _where and _what:
                _raw_by_problem.setdefault(f"{_where}：{_what}", _src)
    for f in findings:
        d = f.to_dict()
        _raw = _raw_by_problem.get(str(d.get("problem") or "").strip()) or {}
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
    added = _enqueue_proposals(st, raw + internal)
    # 校准全局调阈 + 调后评估（变差自动回滚，见 flow/calibration.py）
    calibration = {}
    try:
        from agent_stack.flow import calibration as CAL
        calibration = CAL.tune(_all_attempt_rows(store))
        if calibration.get("changed") or calibration.get("evaluation"):
            log(f"  · 校准：{calibration.get('reason')}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（校准失败不阻断体检，阈值保持上次值）
        log(f"  ! 校准调阈失败：{type(exc).__name__}: {exc}")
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


def note_explorer_proposals(props: list[dict], *, log=None) -> int:
    """把探索者顺带发现的可能性收进提议库（source=explorer）。

    用户口径（2026-11-07）：不光管理者能提议，探索者也要能提议 topic。
    与 `manager_tick` 共用同一张 `proposals` 表、同一条消费路（`_pick_seed`：
    管理者 > 探索者 > 失败 > 轮换），但**没有体检节流**——它跟着探索自然
    产生，量由"每条发现最多 2 条"（schema 端兜底）天然封顶。去重按 problem；
    空字段/非字典直接丢。
    """
    log = log or (lambda m: None)
    from agent_stack.flow import autonomy_roles as AR
    clean: list[dict] = []
    for p in props or []:
        if not isinstance(p, dict):
            continue
        raw = dict(p)
        if not raw.get("sources"):
            raw["sources"] = [str(x) for x in (raw.get("evidence") or [])
                              if str(x).strip().startswith("http")]
        # 顺带提议若无外部来源，仍按 external 入队但标注来源缺失：
        # 它来自探索会话本身，检查者会核证据；与 explorer_tick 的
        # 硬来源要求区分（那里是管线产出，这里是会话顺带发现）。
        if not raw["sources"]:
            raw["sources"] = [{"kind": "session", "url": "about:explorer-session",
                               "title": "探索会话顺带发现（待检查者核证据）",
                               "fetched_at": ""}]
        np = AR.normalize_proposal(raw, origin_kind="external",
                                   author="explorer")
        if np:
            clean.append(np)
    if not clean:
        return 0
    st = load_state()
    added = _enqueue_proposals(st, clean)
    if not added:
        _save(st)
        return 0
    _save(st)
    _log_row({"kind": "explorer_proposals", "added": len(added),
              "problems": [p["problem"][:80] for p in added]})
    log(f"  · 探索者顺带提议入库 {len(added)} 条")
    return len(added)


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
        tried0 = set(st.get("failure_seed") or [])
        failed0 = [t for t in store.list(phase=TopicPhase.FAILED.value)
                   if t.name not in tried0]
        if failed0:
            t = sorted(failed0,
                       key=lambda x: (x.updated_at or "", x.name))[-1]
            return (f"topic `{t.name}` 以「{t.closed_reason or '未知原因'}」"
                    f"失败在 {t.failed_at_phase or '未知阶段'}。查清根因："
                    "是模型能力、提示词、流程闸门还是环境限制？"
                    "给出一个可验证的改进。",
                    "failure", "", t.name)
    if p:
        src = str(p.get("source") or "explorer")
        srcs = "；".join(str(x.get("url") or "") for x in
                         (p.get("sources") or []) if isinstance(x, dict))
        seed = (f"{p.get('problem', '')}\n\n"
                f"提议：{p.get('proposal', '')}\n"
                f"来源类型：{p.get('origin_kind') or src}"
                + (f"｜复用方式：{p.get('reuse_mode')}" if p.get("reuse_mode") else "")
                + f"\n选择评分：{p.get('score')}（{p.get('score_why', '')}）"
                + (f"\n与自身差异：{p.get('diff_vs_self')}" if p.get("diff_vs_self") else "")
                + (f"\n根因假设：{p.get('root_cause')}" if p.get("root_cause") else "")
                + f"\n证据：{'；'.join(p.get('evidence') or [])}"
                + (f"\n外部来源：{srcs}" if srcs else "")
                + (f"\n预期收益：{p.get('expected_benefit')}" if p.get("expected_benefit") else "")
                + (f"\n成本：{p.get('cost')}" if p.get("cost") else "")
                + (f"\n风险：{'；'.join(p.get('risks') or [])}" if p.get("risks") else "")
                + (f"\n备选方案：{'；'.join(p.get('alternatives') or [])}"
                   if p.get("alternatives") else "")
                + (f"\n预计触及路径：{'；'.join(p.get('touched_paths') or [])}"
                   if p.get("touched_paths") else "")
                + (f"\n新维度：{'；'.join(p.get('new_dimensions') or [])}"
                   if p.get("new_dimensions") else "")
                + (f"\n字段完整性缺失：{'、'.join((p.get('completeness') or {}).get('missing') or [])}"
                   "（探索时补齐，不要当作已查过）"
                   if (p.get("completeness") or {}).get("missing") else "")
                + "\n请核实这条提议：它是否真的成立、有没有更简单的做法、"
                  "会不会弄坏现有系统。落地统一经 Quad intake；"
                  "验收标准必须能判定预期收益是否兑现（结局会回写进化账本复盘）。")
        return seed, src, str(p.get("id") or ""), ""

    # ── 交付后增量探索（2026-11-14 用户维度类比）────────────────
    # 刚交付的 topic 是已知地基；自主线再探索它——找新维度/改进空间/
    # 下一最优。新发现会让目标本身进化，全流程再跑可能达到新的全局最优。
    # 防打转：一个交付物只增量探索一次（发现行 source=increment 的
    # topic 字段做排除集，账本自证不新增 state 键）。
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

    tried = set(st.get("failure_seed") or [])
    failed = [t for t in store.list(phase=TopicPhase.FAILED.value)
              if t.name not in tried]
    if failed:
        # 按**最近一次更新**取，不是按名字字典序取最后一条：字典序选中的
        # 永远是"名字排在最后的旧 topic"，新失败反而永远排不上。
        t = sorted(failed, key=lambda x: (x.updated_at or "", x.name))[-1]
        return (f"topic `{t.name}` 以「{t.closed_reason or '未知原因'}」失败在"
                f" {t.failed_at_phase or '未知阶段'}。查清根因：是模型能力、"
                f"提示词、流程闸门还是环境限制？给出一个可验证的改进。",
                "failure", "", t.name)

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
    """已批准的个人提案 → 立项（主人点「已处理」+note）。

    note 含「推进/批准/同意」→ 按行内 `goal` 全文自主立项（origin=
    autonomous，跳复杂度闸——提案已过检查者评审）；note 含「不/拒绝/否」
    → 只归档。行打 consumed 标记，幂等不重复处理。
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
            if any(w in note for w in ("不做", "拒绝", "否", "取消", "算了")):
                r["consumed"] = {"at": now(), "decision": "rejected"}
                done += 1
                log("  · 主人婉拒个人提案，已归档")
            elif any(w in note for w in ("推进", "批准", "同意", "做", "ok", "OK")):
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
    # 个人上下文探索（2026-11-14 用户口径）：≥20h 一次；种子来自主人的
    # 身份/项目/个人信息；提案与系统自身无关时**不自主立项**，落
    # needs-human 请示。账读 autonomy.jsonl，不新增 state 键。
    if _personal_due():
        pseed = DISC.personal_seed(log=log)
        if pseed:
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
        st = load_state()
        ts = st.get("topics_src") or {}
        ts[topic] = source
        st["topics_src"] = dict(list(ts.items())[-50:])
        _save(st)
    if pid:
        for p in st.get("proposals") or []:
            if str(p.get("id")) == pid:
                p["used_at"] = now()
                p["outcome"] = "立项 " + topic if ok else "未通过"
    if pid:
        # 进化账本：discovery 审查结论落账（通过→selected，
        # 否决→evaluation_failed 冷却）。此前只有 state.used_at
        # 半程账且会被截尾挤掉，结局更无人回写（见 evolution.py）。
        EV = _evolution()
        if ok and topic:
            EV.mark_selected(pid, topic)
        else:
            # 否决理由全文回流：r.note 常为空/一句话，检查者结构化
            # 反馈在 loop.verdict 里——只记 note 等于把理由丢掉，
            # 下一轮 seed_feedback 无从喂回。
            feedback = ""
            try:
                if r.loop is not None:
                    feedback = r.loop.verdict.feedback_text()
            except Exception:  # noqa: BLE001  # noqa: swallow（反馈渲染失败退回 note）
                feedback = ""
            EV.mark_evaluation_failed(
                pid, note=(feedback or str(r.note or ""))[:1000])
    if pid and ok and topic:
        # 血统账（lineage.jsonl）兼容保留；结局由 tick 对账回写
        # （reconcile_evolution），不再等不存在的关闭路径通知。
        from agent_stack.flow import proposal_lineage as _PL
        try:
            _PL.mark_selected(pid, topic, source, log=log)
        except Exception as _exc:  # noqa: swallow（血统账失败不挡立项：进化账本是权威）
            log(f"  ! 提案血统写账失败：{type(_exc).__name__}: {_exc}")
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


# ── 失败自动复盘重试（高自主：能不转人工就不转人工）─────────
#: 冷却重置攒满几轮就上升（「找不到目标会上升」，2026-11-10 用户口径）。
#: 3 轮 × 封顶 24h = 至少 3 天的自愈期；没修好说明不是运气问题。
ESCALATE_AFTER_RESETS = 3

# ── 供给/基建类失败的判据（2026-11-12 深度升级）──────────────
#: 这类失败重试**不烧产品重试额度**：上游 502/429 不是产物的错，把它
#: 计入 auto_retry_max 会让"干得最多的 topic 最早被跳过"（尸检 11-11：
#: 5 个跳过 topic 的取消证据逐字一致=「自动重试 1 次仍未收敛」）。
_INFRA_FAIL_RX = re.compile(
    r"VERIFY_ENV|rc=127|上游不可用|HTTP 50[23]|\b50[23]\b|\b429\b|"
    r"ConnectError|超时|timeout|建 worktree|worktree 失败|无合并基线|"
    r"index\.lock|基建|内存不足|OOM|No space left|磁盘", re.I)
#: 产品类失败（有它在场就不算纯供给问题）：检查者/验证真的否了产物。
_PRODUCT_FAIL_RX = re.compile(
    r"验证连续|不过：|缺陷|过度声称|未通过|拒绝|全部恒真|不达深度", re.I)
#: 连续 infra 重试上限：超过就落回「额度用尽」的既有路——上游长期故障
#: （数小时级）时不无限烧模型，partial_review/escalate 照旧兜底。
INFRA_RETRY_MAX = 4


def _infra_failure(store, t) -> tuple[bool, int]:
    """上一次失败是不是供给/基建类；顺带数事件里**连续** infra 重试次数。

    判据用 closed_reason + 全部未过工作流的 evidence：closed_reason 是
    推进器的机械结语（"RUNNING N 轮仍未结束…"），供给信号住在工作流
    证据里。只有**全部**信号都指向供给/基建、且没有一条产品类否决在场
    才算 infra——宁可把供给问题当产品问题烧额度，也不能把产品问题当
    供给问题无限重试。
    """
    blob = str(t.closed_reason or "")
    try:
        wss = store.load_workstreams(t.name)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不出工作流就按结语判）
        wss = []
    blob += " " + " ".join(str(w.evidence or "") for w in wss if not w.ok)
    if _PRODUCT_FAIL_RX.search(blob) or not _INFRA_FAIL_RX.search(blob):
        return False, 0
    run = 0
    p = store.dir(t.name) / "events.jsonl"
    try:
        rows = [ln for ln in
                p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:  # noqa: swallow（没有事件文件 = 还没 infra 重试过）
        return True, 0
    # 数的是"这一段连续 infra 重试"，不是"最后几条事件恰好都是 infra"。
    # 两次重试之间必然夹着 running.infra / topic.failed（一次运行结束的
    # 正常流水），旧实现遇到它们就 break，于是每次 tick 都从 0 数起，
    # `INFRA_RETRY_MAX` 永远到不了——上游一直 502 时系统会无限重试。
    # 规则：
    #   · auto_retry_infra → +1，继续往前数；
    #   · auto_retry（产品重试）→ 断开，产品重试之后是新一轮；
    #   · topic.retried（by != auto-retry，例如人/CLI 放回）→ 断开；
    #   · 其余事件（running.infra / topic.failed / 审查流水）→ 只是过程，跳过。
    for ln in reversed(rows):
        try:
            ev = json.loads(ln)
        except ValueError:  # noqa: swallow（最后一行 JSON 截断 = 流水正在写/坏了；按"没重试过"处理，不影响下一行历史）
            continue
        name = str(ev.get("event") or "")
        if name == "auto_retry_infra":
            run += 1
            continue
        if name == "auto_retry":
            break
        if name == "topic.retried" and str(ev.get("by") or "") != "auto-retry":
            break
    return True, run


def _escalate_exhausted(store: TopicStore, t, resets: int, *,
                        log=None) -> None:
    log = log or (lambda m: None)
    reason = f"自愈 {resets} 轮后仍失败于 {t.failed_at_phase or '未知阶段'}：{t.closed_reason}"
    store.set_phase(t.name, TopicPhase.QUARANTINED.value,
                    quarantine_reason=reason, recovery_resets=resets)
    store.append_event(t.name, {"event": "topic.quarantined",
                                "resets": resets, "reason": reason,
                                "delivered": False})
    _state().append("quarantine.jsonl", {"at": now(), "topic": t.name,
                                        "reason": reason, "delivered": False})
    log(f"  隔离归档：{t.name}（保留产物与失败史，不等待人、不声称交付）")


def _progress_fingerprint(store: TopicStore, t) -> str:
    """重试前该 topic 的「结束态指纹」：工作流状态/轮数/证据摘要 + 相位轮数。

    重试会重置工作流，所以比较的是**每次尝试的终态**：两次尝试的终态完全
    一致 = 第二次重试在原地打转，没有任何新进展（Magentic-One 双账本的
    最小落地：进度账本驱动 re-plan，而不是无限 retry）。指纹存 auto_retry
    账行的 fp 字段，不新增 state 键。
    """
    import hashlib

    try:
        wss = store.load_workstreams(t.name)
    except Exception:  # noqa: BLE001  # noqa: swallow（工作流账读不到=指纹空，不拦重试）
        return ""
    body = json.dumps(
        [[w.id, str(w.state),
          (w.rounds if isinstance(w.rounds, int)
           else sum((w.rounds or {}).values()) if isinstance(w.rounds, dict)
           else 0),
          str(w.evidence or "")[:60]] for w in wss],
        ensure_ascii=False, sort_keys=True)
    body += json.dumps(dict(t.rounds or {}), ensure_ascii=False,
                       sort_keys=True)
    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]


def _last_retry_fp(topic: str) -> str:
    """这个 topic 上一次产品重试账行里的指纹（账本倒序找最近一条）。"""
    try:
        for line in reversed(Path(life_dir()).joinpath("autonomy.jsonl")
                             .read_text(encoding="utf-8",
                                        errors="replace").splitlines()[-400:]):
            if '"kind": "auto_retry"' not in line or topic not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（丢一条 auto_retry 坏行：返回空 fp 等于"没有历史指纹"，重试链按首轮处理——保守方向安全）
                continue
            if str(d.get("topic") or "") == topic:
                return str(d.get("fp") or "")
        return ""
    except OSError:  # noqa: swallow（没有账本=没有历史指纹）
        return ""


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
    from agent_stack.flow import intake, intervention as IV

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
            # 重试额度用尽 → 真正转人工之前，把失败吃透一次（教训层）
            if cfg.get("lessons") and not t.auto_lesson_at:
                from agent_stack.flow import lessons as LS
                r = LS.distill(store, t.name, kind="failed",
                               life_dir=life_dir(),
                               reason=t.closed_reason or "", log=log)
                if r.get("ok") or r.get("why"):
                    store.set_phase(t.name, t.phase,
                                    auto_lesson_at=now())
                _log_row({"kind": "auto_lesson", "topic": t.name,
                          "ok": bool(r.get("ok")),
                          "note": str(r.get("path") or r.get("why") or "")[:160]})
            # 跳过续做闭环（2026-11-07 用户口径：不需要人的环节不存在）——
            # 重试额度用尽后只有两条路，都不等人：
            #   有可交付 → 取消未完成部分，部分交付关闭（跳过续做）；
            #   无可交付 → 重置计数 + 指数冷却（封顶 24h），继续自愈。
            wss = store.load_workstreams(t.name)
            ok_n = sum(1 for w in wss if w.ok)
            if ok_n > 0 and t.failed_at_phase == TopicPhase.RUNNING.value:
                missing = [w.id for w in wss if not w.ok]
                for w in wss:
                    if not w.ok:
                        store.update_workstream(
                            t.name, w.id, state=WorkstreamState.CANCELLED.value,
                            evidence="执行重试用尽：未交付，等待整体评审")
                IV.review_set(store, t.name, IV.KEY_ASSEMBLY,
                              f"未交付部分：{missing}。报告必须明确说明，不得改变原目标"
                              "或声称完整交付；原目标未满足时终审必须拒绝。")
                store.set_phase(t.name, TopicPhase.ASSEMBLING.value,
                                closed_reason="", failed_at_phase="")
                store.set_round(t.name, TopicPhase.ASSEMBLING.value, 0)
                _log_row({"kind": "partial_review", "topic": t.name,
                          "ok": ok_n, "total": len(wss)})
                return {"kind": "partial_review", "topic": t.name}
            exhausted_context = any("CONTEXT_LIMIT" in w.evidence for w in wss)
            if exhausted_context and not t.recovery_replanned:
                store.set_phase(t.name, TopicPhase.PLANNING.value,
                                recovery_replanned=True, rounds={},
                                closed_reason="", failed_at_phase="")
                IV.review_set(store, t.name, IV.KEY_PLAN,
                              "上一轮因上下文交接到顶而失败。保留已落地产物，把未完成"
                              "目标拆为更小写集与独立验收的部分；不得缩小原始需求。")
                store.append_event(t.name, {"event": "recovery.replanned",
                                           "reason": "CONTEXT_LIMIT"})
                return {"kind": "replan", "topic": t.name}
            resets = t.recovery_resets + 1
            if resets >= ESCALATE_AFTER_RESETS:
                _escalate_exhausted(store, t, resets, log=log)
                continue
            back = min(max(cooldown, t.auto_backoff_s or cooldown) * 2, 86400)
            store.set_phase(t.name, t.phase, auto_retries=0,
                            auto_backoff_s=back, recovery_resets=resets)
            _log_row({"kind": "auto_retry_reset", "topic": t.name,
                      "backoff_s": back, "resets": resets})
            continue
        # 冷却只管「两次自动重试之间」：首次失败在下一个 tick 就重试
        # （高自主——失败常来自一句没传到的意见，带缺陷清单立刻重来是
        # 最便宜的自愈；真正的连续撞墙由第二次起受冷却约束）。
        back = int(getattr(t, "auto_backoff_s", 0) or 0)
        if int(t.auto_retries or 0) >= 1 or back > 0:
            try:
                age = now_ts - datetime.strptime(
                    t.updated_at, "%Y-%m-%d %H:%M:%S").timestamp()
            except (ValueError, TypeError):
                age = cooldown + 1
            # 首次失败立刻重试；重试过或被指数冷却拉长过的，按更长的等
            if age < max(cooldown, back):
                continue
        # ── 存量计划的闸门复检（2026-11-12）：新闸上线后，accepted 于
        # 旧版本的计划不会被追溯——盲重派只会再烧一轮同样的失败（实测
        # m2-p1/p3 带着坏 verify 反复 stalled）。复检不过 → 直接回
        # PLANNING 带意见重规划（走 review_feedback 队列，规划者开跑即见）。
        from agent_stack.flow import plan_check as _PC
        from agent_stack.flow.roles import runnable_roles
        try:
            from agent_stack.flow import workspace as _WSP
            _wss = store.load_workstreams(t.name)
            _probs = _PC.check_plan([w.to_dict() for w in _wss],
                                    runnable=runnable_roles(),
                                    frozen=_WSP.frozen_patterns())
        except Exception:  # noqa: BLE001  # noqa: swallow（复检跑不出=按原路重派）
            _probs = {}
        if _probs:
            _fb = ("自动重试前的计划复检不过（闸门升级后的追溯），重新规划：\n"
                   + "\n".join(f"- {tid}: {'；'.join(ps[:2])}"
                               for tid, ps in list(_probs.items())[:4]))
            IV.review_set(store, t.name, IV.KEY_PLAN, _fb[:IV.MAX_PROMPT])
            store.set_phase(t.name, TopicPhase.PLANNING.value,
                            rounds={}, closed_reason="", failed_at_phase="")
            store.append_event(t.name, {"event": "replan.gate_recheck",
                                        "tasks": len(_probs)})
            _log_row({"kind": "replan_gate_recheck", "topic": t.name,
                      "tasks": len(_probs)})
            log(f"  ↻ {t.name} 计划复检不过（{len(_probs)} 个部分），"
                "带意见重规划")
            return {"kind": "replan", "topic": t.name,
                    "why": "gate_recheck"}

        # 组教训：closed_reason + 最后几次审查的缺陷（defects 来自账本）
        defects = _review_defects(store, t.name)
        fb = (f"上一次以「{t.closed_reason or '未知原因'}」失败在 "
              f"{t.failed_at_phase or '未知阶段'}。这是自动复盘重试："
              "下面是上一轮检查者挑过的缺陷，先逐条看，"
              "不要重走已经证明不行的路。")
        if defects:
            fb += "\n" + "\n".join(f"- {d}" for d in defects[:6])
        else:
            fb += ("\n- （上一轮没有留下结构化缺陷，"
                   "从失败阶段重新核实基本假设）")
        # 教训写进对应阶段的 review_feedback 队列（生产者开跑即见）
        key = {TopicPhase.PLANNING.value: IV.KEY_PLAN,
               TopicPhase.DISCOVERING.value: "discovering",
               TopicPhase.ASSEMBLING.value: IV.KEY_ASSEMBLY,
               TopicPhase.FINAL_REVIEW.value: IV.KEY_ASSEMBLY,
               }.get(t.failed_at_phase or "", "")
        if key:
            IV.review_set(store, t.name, key, fb[:IV.MAX_PROMPT])
        # ── 进度账本：零进展就 re-plan，不盲重试（2026-11-14）────
        # 连续两次重试的结束态指纹一致 = 原地打转：同一份缺陷清单喂下去
        # 也是同一份结局。第三次改走 re-plan（保留已落地产物、换拆分/
        # 换方法、不得缩小目标），recovery_replanned 旗防循环。
        fp = _progress_fingerprint(store, t)
        if (int(t.auto_retries or 0) >= 2 and not getattr(t, "recovery_replanned", False)
                and fp and fp == _last_retry_fp(t.name)):
            store.set_phase(t.name, TopicPhase.PLANNING.value,
                            recovery_replanned=True, rounds={},
                            closed_reason="", failed_at_phase="")
            IV.review_set(store, t.name, IV.KEY_PLAN,
                          "连续两次重试的结束态完全一致（零进展）：同一份"
                          "拆分喂同一批角色不会有新结局。保留已落地产物，"
                          "**换拆分或换方法**重新规划（更小的可验证部分、"
                          "不同的实现路径、先做最不确定的一步）；不得缩小"
                          "原始需求。")
            store.append_event(t.name, {"event": "recovery.replanned",
                                        "reason": "zero_progress",
                                        "fp": fp})
            _log_row({"kind": "replan", "topic": t.name,
                      "reason": "zero_progress", "fp": fp})
            log(f"  ↻ {t.name} 零进展（指纹 {fp}）→ re-plan 而不是第 "
                f"{int(t.auto_retries or 0) + 1} 次重试")
            return {"kind": "replan", "topic": t.name}
        ok, why = intake.retry(store, t.name, by="auto-retry")
        if not ok:
            # 拒收只跳过这一个候选并留痕，不堵整条自愈队列，也不许静默
            # （实测 2026-11-10：老账 wp7e-ops-kit 缺 failed_at_phase，
            # 每次 tick 都被它挡住，后面的 failed 一个都轮不到，还没有
            # 任何日志——旧版在这里直接 return）。
            _log_row({"kind": "auto_retry_refused", "topic": t.name,
                      "why": str(why)[:120]})
            store.set_phase(t.name, t.phase,
                            auto_backoff_s=max(int(t.auto_backoff_s or 0), cooldown))
            log(f"  ⨯ 自动重试被拒：{t.name}｜{str(why)[:120]}"
                f"（{cooldown}s 后再看）")
            continue
        if infra_fail:
            # infra 重试：不计产品额度；退避指数拉长（封顶 24h），让上游
            # 恢复的窗口自动变宽，而不是 30 分钟后原地再撞一次。
            store.append_event(t.name, {"event": "auto_retry_infra"})
            nxt = min(max(cooldown, 1800,
                          int(getattr(t, "auto_backoff_s", 0) or 0) * 2),
                      86400)
            store.set_phase(t.name, store.load(t.name).phase,
                            auto_backoff_s=nxt)
            _log_row({"kind": "auto_retry_infra", "topic": t.name,
                      "backoff_s": nxt, "run": infra_run + 1,
                      "why": str(t.closed_reason or "")[:100]})
            log(f"  ↻ 供给类失败重试 {t.name}（infra 第 {infra_run + 1} 次，"
                f"退避 {nxt}s，不占产品重试额度）")
            return {"kind": "auto_retry_infra", "topic": t.name,
                    "attempt": infra_run + 1, "backoff_s": nxt}
        store.set_phase(t.name, store.load(t.name).phase,
                        auto_retries=int(t.auto_retries or 0) + 1)
        _log_row({"kind": "auto_retry", "topic": t.name,
                  "attempt": int(t.auto_retries or 0) + 1,
                  "defects": len(defects), "fp": fp})
        log(f"  ↻ 自动复盘重试 {t.name}（第 {int(t.auto_retries or 0) + 1} 次，"
            f"带 {len(defects)} 条缺陷教训）")
        return {"kind": "auto_retry", "topic": t.name,
                "attempt": int(t.auto_retries or 0) + 1}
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
    if out["count"] or expired:
        st = load_state()
        _sync_proposals(st)
        _save(st)
        _log_row({"kind": "evolution_reconcile",
                  "reconciled": out["reconciled"], "expired": expired})
    return {**out, "expired": expired}


# ── 主入口 ──────────────────────────────────────────────────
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

        # 树外治理待审请求轮询：不依赖 2h 巡检节律，每轮自主先消费。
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

        # 磁盘低水位旗（supervisor 写 ~/life/DISK-LOW）：暂停开新活
        # （战略提案/探索者/管理者/discover 立项），在飞的收拾工作
        # （自动重试、治理轮询，上面已跑）不受影响；旗撤下自动续。
        # 真闸在 intake 磁盘水位，这里是自治侧的显式信号消费——
        # 不读旗的话自治会每轮空转尝试立项再被 intake 拒。
        disk_flag = life_dir() / "DISK-LOW"
        if disk_flag.exists() and not force:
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

        idle, why = _idle(store, cfg)
        if not idle and not force:
            return {"skipped": why}
        ok, why = _daily_ok(st, cfg)
        if not ok and not force:
            return {"skipped": why}

        # 战略提案：空闲时先问"下一步最值得做的大事是什么"。它有自己的
        # 每日节律；不到期就跳过，不占用探索/体检的轮次。提案只进待批准
        # 队列，不自动开工。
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

        last = st.get("last_at") or ""
        if last and not force:
            try:
                age = time.time() - datetime.strptime(
                    last, "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                age = 1e9
            if age < int(cfg["interval_s"]):
                return {"skipped": f"距上轮 {int(age)}s < {cfg['interval_s']}s"}

        # 双角色各自节奏与每日配额：管理者向内（稀疏）、探索者向外
        # （高强度）、discover 立项消费提议队列。到期且未超配额者先跑；
        # 都不到期时跑 discover 消费已有提议。
        def _due(last_key, every_key):
            last = st.get(last_key) or ""
            if not last:
                return True
            try:
                return (time.time() - datetime.strptime(
                    last, "%Y-%m-%d %H:%M:%S").timestamp()
                    >= int(cfg.get(every_key) or 0))
            except ValueError:
                return True

        def _quota(count_key, cap_key):
            cap = int(cfg.get(cap_key) or 0)
            return not cap or int(st.get(count_key) or 0) < cap

        if _due("last_manager_at", "manager_every_s") and \
                _quota("manager_count_today", "manager_max_per_day"):
            kind = "manager"
        elif "explorer_every_s" in cfg and \
                _due("last_explorer_at", "explorer_every_s") and \
                _quota("explorer_count_today", "explorer_max_per_day"):
            kind = "explorer"
        else:
            kind = "discover"

        try:
            out = (manager_tick(store, log=log) if kind == "manager"
                   else explorer_tick(store, log=log) if kind == "explorer"
                   else discover_tick(store, log=log))
        except Exception as exc:  # noqa: BLE001
            # 自主线自己坏了不该把进程带死：记一行、下一轮再来。
            out = {"kind": kind, "error": f"{type(exc).__name__}: {exc}"}
            log(f"  ! 自主轮次失败：{out['error']}")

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
