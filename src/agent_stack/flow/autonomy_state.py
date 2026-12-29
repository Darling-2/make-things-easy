"""自主线状态、提议队列持久化与交付集成/自动重试策略（从 autonomy.py 抽出）。

`discovery.py` 只需要把探索者顺带发现写入提议库（`note_explorer_proposals`），
不应该为了这一件事反向导入整个 autonomy 驱动器；本模块只依赖
JsonState / evolution / autonomy_roles / review_facts、契约与路径端口，
不依赖 autonomy。

2026-12 瘦身：交付产出账与 landing 知识沉淀（`_distill`/`note_integrated`）、
失败自动复盘重试的 helper 与常量（`_infra_failure`/`_retry_*` 等）也从
autonomy.py 迁入本模块；`retrial_tick` 编排入口仍留在 autonomy.py，
以便测试 patch `autonomy._limits` 后经模块全局解析。
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import TopicPhase, WorkstreamState
from agent_stack.flow.review_facts import _review_defects
from agent_stack.ports.state import JsonState
from agent_stack.runtime.paths import life_dir
from agent_stack.store.topic import TopicStore, now

STATE_NAME = "autonomy.json"
LOG_NAME = "autonomy.jsonl"


def state_path() -> Path:
    return life_dir() / STATE_NAME
def _state() -> JsonState:
    return JsonState(life_dir())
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
def _evolution():
    from agent_stack.flow import evolution as EV
    return EV
def _backfill_legacy_ids(legacy: list[dict]) -> None:
    """旧格式提案没有 id：按问题确定性补 id，并补来源字段。"""
    for p in legacy:
        if not p.get("id") and p.get("problem"):
            # 旧格式提案没有 id：按问题确定性补 id 再迁入账本，
            # 不能因为格式旧就把待用提案静默丢掉。
            import hashlib
            p["id"] = "leg-" + hashlib.sha256(
                str(p["problem"]).encode()).hexdigest()[:10]
            p.setdefault("source", "manager")
            p.setdefault("origin_kind", "internal")


def _sync_used_outcomes(EV, legacy: list[dict]) -> None:
    """已用且有 id 的旧提案：立项同步 selected，其余按 outcome 同步终局。"""
    for p in legacy:
        if not p.get("used_at") or not p.get("id"):
            continue
        outcome = str(p.get("outcome") or "")
        if outcome.startswith("立项"):
            EV.mark_selected(str(p["id"]),
                             outcome.removeprefix("立项").strip())
        else:
            EV.mark_evaluation_failed(str(p["id"]), note=outcome or "已用")


def _project_proposal(EV, p: dict, record) -> dict:
    """把账本里的一条提案投影成 state.proposals 兼容形状。"""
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
    return item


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
    _backfill_legacy_ids(legacy)
    result = EV.record_proposals(
        [p for p in legacy if not p.get("used_at")])
    _sync_used_outcomes(EV, legacy)
    rows = EV.proposals()
    record = EV.track_record(rows)
    projected = [_project_proposal(EV, p, record) for p in rows]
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


# ── 交付集成与知识沉淀（2026-12 从 autonomy.py 抽出）────────
# 交付关闭后的产出账/landing 沉淀；依赖 state 自身的账本与流水函数。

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


def _bump_landed_counters(st: dict, name: str, origin: str,
                          src: str) -> str:
    """更新落地总数/来源/来源归因计数，并把立项来源映射裁剪到最近 50 条。

    返回本次归因用的 origin key（缺省 ``unknown``）。
    """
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
    return key


def _load_integration_quality(store, name: str):
    """从 topic 账本读质量事实（目标/轮数/汇总模型）；读不到时留空。

    ``infra_streak`` 是连续故障计数而非阶段轮数，必须排除；字面量而非
    import，避免 autonomy 为一把计数键牵出对 runner 的依赖。
    """
    goal, rounds, model = "", {}, ""
    try:
        t = store.load(name)
        goal = str(t.goal or "")
        model = str(t.assembly_model or "")
        rounds = {k: int(v) for k, v in (t.rounds or {}).items()
                  if isinstance(v, (int, float)) and k != "infra_streak"}
    except Exception:  # noqa: BLE001  # noqa: swallow（meta 读不到：产出账照记，质量格留空）
        pass
    return goal, rounds, model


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
    key = _bump_landed_counters(st, name, origin, src)

    # 质量事实：目标/轮数/汇总模型/缺陷，全部从账本读，不问模型
    goal, rounds, model = _load_integration_quality(store, name)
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


def _maybe_distill_failed_lesson(store, t, cfg: dict, log) -> None:
    """重试用尽且尚未沉淀失败教训时，同步 distill 一次并记审计行。"""
    if not (cfg.get("lessons") and not t.auto_lesson_at):
        return
    from agent_stack.flow import lessons as LS
    r = LS.distill(store, t.name, kind="failed",
                   life_dir=life_dir(),
                   reason=t.closed_reason or "", log=log)
    if r.get("ok") or r.get("why"):
        store.set_phase(t.name, t.phase, auto_lesson_at=now())
    _log_row({"kind": "auto_lesson", "topic": t.name,
              "ok": bool(r.get("ok")),
              "note": str(r.get("path") or r.get("why") or "")[:160]})


def _close_partial_delivery(store, t, wss) -> tuple[str, dict] | None:
    """有可交付产物且处于执行阶段：取消未完成部分并转组装评审。

    返回原动作协议的 ``("return", payload)``；不满足条件返回 None。
    """
    ok_n = sum(1 for w in wss if w.ok)
    if ok_n <= 0 or t.failed_at_phase != TopicPhase.RUNNING.value:
        return None
    missing = [w.id for w in wss if not w.ok]
    for w in wss:
        if not w.ok:
            store.update_workstream(
                t.name, w.id, state=WorkstreamState.CANCELLED.value,
                evidence="执行重试用尽：未交付，等待整体评审")
    from agent_stack.flow import intervention as IV
    IV.review_set(store, t.name, IV.KEY_ASSEMBLY,
                  f"未交付部分：{missing}。报告必须明确说明，不得改变原目标"
                  "或声称完整交付；原目标未满足时终审必须拒绝。")
    store.set_phase(t.name, TopicPhase.ASSEMBLING.value,
                    closed_reason="", failed_at_phase="")
    store.set_round(t.name, TopicPhase.ASSEMBLING.value, 0)
    _log_row({"kind": "partial_review", "topic": t.name,
              "ok": ok_n, "total": len(wss)})
    return "return", {"kind": "partial_review", "topic": t.name}


def _maybe_context_replan(store, t, wss) -> tuple[str, dict] | None:
    """上下文耗尽且尚未重规划：保留产物、拆小目标后回到规划。"""
    exhausted_context = any("CONTEXT_LIMIT" in w.evidence for w in wss)
    if not (exhausted_context and not t.recovery_replanned):
        return None
    from agent_stack.flow import intervention as IV
    store.set_phase(t.name, TopicPhase.PLANNING.value,
                    recovery_replanned=True, rounds={},
                    closed_reason="", failed_at_phase="")
    IV.review_set(store, t.name, IV.KEY_PLAN,
                  "上一轮因上下文交接到顶而失败。保留已落地产物，把未完成"
                  "目标拆为更小写集与独立验收的部分；不得缩小原始需求。")
    store.append_event(t.name, {"event": "recovery.replanned",
                               "reason": "CONTEXT_LIMIT"})
    return "return", {"kind": "replan", "topic": t.name}


def _retry_exhausted_action(store: TopicStore, t, cfg: dict, cooldown: int,
                            max_retries: int, infra_fail: bool,
                            infra_run: int, log):
    # 重试额度用尽 → 真正转人工之前，把失败吃透一次（教训层）
    _maybe_distill_failed_lesson(store, t, cfg, log)
    # 跳过续做闭环（2026-11-07 用户口径：不需要人的环节不存在）——
    # 重试额度用尽后只有两条路，都不等人：
    #   有可交付 → 取消未完成部分，部分交付关闭（跳过续做）；
    #   无可交付 → 重置计数 + 指数冷却（封顶 24h），继续自愈。
    wss = store.load_workstreams(t.name)
    partial = _close_partial_delivery(store, t, wss)
    if partial is not None:
        return partial
    replan = _maybe_context_replan(store, t, wss)
    if replan is not None:
        return replan
    resets = t.recovery_resets + 1
    if resets >= ESCALATE_AFTER_RESETS:
        _escalate_exhausted(store, t, resets, log=log)
        return "continue", None
    back = min(max(cooldown, t.auto_backoff_s or cooldown) * 2, 86400)
    store.set_phase(t.name, t.phase, auto_retries=0,
                    auto_backoff_s=back, recovery_resets=resets)
    _log_row({"kind": "auto_retry_reset", "topic": t.name,
              "backoff_s": back, "resets": resets})
    return "continue", None


def _retry_cooldown_ready(t, now_ts: float, cooldown: int) -> bool:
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
            return False
    return True


def _retry_gate_recheck(store: TopicStore, t, log):
    from agent_stack.flow import intervention as IV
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
    if not _probs:
        return None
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
    return {"kind": "replan", "topic": t.name, "why": "gate_recheck"}


def _retry_feedback(store: TopicStore, t) -> list:
    from agent_stack.flow import intervention as IV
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
    return defects


def _retry_zero_progress(store: TopicStore, t, fp: str, log):
    from agent_stack.flow import intervention as IV
    # ── 进度账本：零进展就 re-plan，不盲重试（2026-11-14）────
    # 连续两次重试的结束态指纹一致 = 原地打转：同一份缺陷清单喂下去
    # 也是同一份结局。第三次改走 re-plan（保留已落地产物、换拆分/
    # 换方法、不得缩小目标），recovery_replanned 旗防循环。
    if (int(t.auto_retries or 0) >= 2
            and not getattr(t, "recovery_replanned", False)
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
    return None


def _retry_apply(store: TopicStore, t, *, infra_fail: bool, infra_run: int,
                 cooldown: int, defects: list, fp: str, intake, log):
    ok, why = intake.retry(store, t.name, by="auto-retry")
    if not ok:
        # 拒收只跳过这一个候选并留痕，不堵整条自愈队列，也不许静默
        # （实测 2026-11-10：老账 wp7e-ops-kit 缺 failed_at_phase，
        # 每次 tick 都被它挡住，后面的 failed 一个都轮不到，还没有
        # 任何日志——旧版在这里直接 return）。
        _log_row({"kind": "auto_retry_refused", "topic": t.name,
                  "why": str(why)[:120]})
        store.set_phase(t.name, t.phase,
                        auto_backoff_s=max(int(t.auto_backoff_s or 0),
                                           cooldown))
        log(f"  ⨯ 自动重试被拒：{t.name}｜{str(why)[:120]}"
            f"（{cooldown}s 后再看）")
        return "refused", None
    if infra_fail:
        # infra 重试：不计产品额度；退避指数拉长（封顶 24h），让上游
        # 恢复的窗口自动变宽，而不是 30 分钟后原地再撞一次。
        store.append_event(t.name, {"event": "auto_retry_infra"})
        nxt = min(max(cooldown, 1800,
                      int(getattr(t, "auto_backoff_s", 0) or 0) * 2), 86400)
        store.set_phase(t.name, store.load(t.name).phase,
                        auto_backoff_s=nxt)
        _log_row({"kind": "auto_retry_infra", "topic": t.name,
                  "backoff_s": nxt, "run": infra_run + 1,
                  "why": str(t.closed_reason or "")[:100]})
        log(f"  ↻ 供给类失败重试 {t.name}（infra 第 {infra_run + 1} 次，"
            f"退避 {nxt}s，不占产品重试额度）")
        return "return", {"kind": "auto_retry_infra", "topic": t.name,
                          "attempt": infra_run + 1, "backoff_s": nxt}
    store.set_phase(t.name, store.load(t.name).phase,
                    auto_retries=int(t.auto_retries or 0) + 1)
    _log_row({"kind": "auto_retry", "topic": t.name,
              "attempt": int(t.auto_retries or 0) + 1,
              "defects": len(defects), "fp": fp})
    log(f"  ↻ 自动复盘重试 {t.name}（第 {int(t.auto_retries or 0) + 1} 次，"
        f"带 {len(defects)} 条缺陷教训）")
    return "return", {"kind": "auto_retry", "topic": t.name,
                      "attempt": int(t.auto_retries or 0) + 1}
