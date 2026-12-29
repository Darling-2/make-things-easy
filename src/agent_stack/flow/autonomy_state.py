"""自主线状态与提议队列持久化（从 flow/autonomy.py 抽出的低层）。

`discovery.py` 只需要把探索者顺带发现写入提议库（`note_explorer_proposals`），
不应该为了这一件事反向导入整个 autonomy 驱动器；本模块只依赖 JsonState /
evolution / autonomy_roles 与路径端口，不依赖 autonomy。
"""
from __future__ import annotations

import sys

from agent_stack.ports.state import JsonState
from agent_stack.runtime.paths import life_dir
from agent_stack.store.topic import now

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

