"""进化账本 —— 自进化闭环的单一事实源（提案全生命周期）。

为什么需要它（2026-12-22 审计的断点，全部有代码证据）：

1. **结局没人回写**。``autonomy.note_integrated`` 与
   ``proposal_lineage.mark_outcome`` 在生产代码里零调用者——提案立项
   之后是交付了还是失败了，系统自己不知道。没有结局就没有复盘，
   没有复盘的"自进化"只是自产自销。
2. **队列会静默截断**。提案住在 ``autonomy.json`` 的 ``proposals``
   数组里，``_save`` 截尾 20 条——待用提案会被新提案挤掉且无痕。
3. **选择是 FIFO**。``_pick_seed`` 按 manager > explorer 的入队顺序
   取第一条，不看价值/成本/风险/证据强度；连 explorer 判定
   ``reuse_mode=reject``（明确不学）的提案也会被选为探索种子。
4. **去重只看队列**。提案一旦被用掉/挤出队列，同一问题下一轮
   重新研究、重新提案——系统对自己试过什么没有长期记忆。

本模块把提案生命周期收成一本**只追加事件账**
（``<life>/evolution/ledger.jsonl``），状态由事件折叠得出：

    proposed ──discovery 通过──▶ selected ──topic closed──▶ landed
        │                            └──topic failed/quarantined──▶ failed
        ├──discovery 否决──▶ evaluation_failed（冷却后可重提）
        ├──reuse_mode=reject──▶ rejected_knowledge（负知识，冷却后可重访）
        └──长期无人选──▶ expired

每条终局事件带**复盘**（预期收益 vs 实际轮数/缺陷/结局），复盘
汇总成来源/主题的**战绩**（landing 率），战绩反过来进入选择
评分——哪条线、哪个主题的提案真的落地过，下一轮就优先选它。
这是闭环里"学习"的那一格：不是模型自述，是账本算出来的。

纪律：
- 事件只追加、带锁、fsync；非法状态转移拒绝落账（返回 False），
  不修补、不猜测。
- 账本是审计与学习面，不是流程依赖：写失败返回 False 并由调用方
  留痕，不挡立项/交付主流程。
- 评分是确定性纯函数，每一分都有分项说明（``score_parts``），
  检查者与人都能核对"为什么先选它"。
- 触及冻结区的提案不自动选择（``needs_human``）：自进化永远不
  自动落地自己的评判标准与恢复路径。
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import time
from pathlib import Path

from agent_stack.flow import policy_ring as PR
from agent_stack.flow.progress_ledger import novelty
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.clock import now_ts as _now_ts
from agent_stack.runtime.paths import life_dir

__all__ = [
    "STATES", "TERMINAL_STATES", "ledger_path", "record_proposals",
    "mark_selected", "mark_evaluation_failed", "mark_outcome",
    "expire_stale", "proposals", "pending", "score_proposal",
    "select_next", "track_record", "summary", "reconcile",
    "research_memory", "record_verification", "verification_due",
    "verify_landed", "TRACK_DOM", "TRACK_INV", "leakage_critic",
    "kernel_path_hits", "track_for", "RING1_GRADE",
    "audit_proposal", "proposal_from_weight_suggestion",
]

STATES = ("proposed", "selected", "landed", "failed",
          "evaluation_failed", "rejected_knowledge", "expired")
TERMINAL_STATES = frozenset(
    {"landed", "failed", "evaluation_failed", "rejected_knowledge",
     "expired"})
_TRANSITIONS = {
    "proposed": {"selected", "evaluation_failed", "expired"},
    "selected": {"landed", "failed"},
}
REVISIT_COOLDOWN_S = 30 * 86400
PENDING_TTL_S = 90 * 86400
TRACK_DOM = "DOM"
TRACK_INV = "INV"
RING1_GRADE = "ring1_guarded"
_EVAL_DIR_RE = re.compile(r"(?:^|[\s\"'`(\[=:,])\.?/?eval/")
_KERNEL_PATH_RE = re.compile(r"src/agent_stack(?:/[A-Za-z0-9_./-]*)?")


def track_for(prop: dict) -> str:
    """Resolve a proposal's Harness^2 track (DOM for external, INV for internal)."""
    raw = str((prop or {}).get("track") or "").strip().upper()
    if raw in (TRACK_DOM, TRACK_INV):
        return raw
    return TRACK_DOM if str((prop or {}).get("origin_kind") or "") == "external" else TRACK_INV


def _clean_path(raw) -> str:
    return PR.clean_path(raw)


def kernel_path_hits(text: str = "", touched_paths=None) -> list[str]:
    """Return kernel paths under src/agent_stack/ named by a proposal or capsule."""
    hits: list[str] = []
    raw_paths = touched_paths if isinstance(touched_paths, (list, tuple, set)) \
        else ([touched_paths] if touched_paths else [])
    for raw in raw_paths:
        p = _clean_path(raw)
        if p == "src/agent_stack" or p.startswith("src/agent_stack/"):
            hits.append(p)
    for m in _KERNEL_PATH_RE.finditer(str(text or "").replace("\\", "/")):
        hits.append(m.group(0))
    return sorted(set(hits))


def _benchmark_ids() -> set[str]:
    """Load benchmark task/case IDs from non-frozen developer eval sets only."""
    from agent_stack.runtime.paths import stack_root
    root = stack_root() / "eval"
    ids: set[str] = set()
    if not root.is_dir():
        return ids
    for path in sorted(root.rglob("*.json")):
        if path.name.replace("-", "_") == "equal_budget_pilot.json":
            continue
        try:
            if path.is_symlink() or path.stat().st_size > 2_000_000:
                continue
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):  # noqa: swallow（坏/不可读评测文件跳过，其余照载）
            continue
        if not isinstance(data, dict):
            continue
        for key in ("tasks", "cases"):
            rows = data.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict):
                    ident = str(row.get("id") or "").strip()
                elif isinstance(row, str):
                    ident = row.strip()
                else:
                    ident = ""
                if len(ident) >= 4 and re.fullmatch(r"[A-Za-z0-9_.-]+", ident):
                    ids.add(ident)
    return ids


def leakage_critic(text: str, touched_paths=None) -> tuple[bool, str]:
    """Runtime benchmark-leakage critic: blocks eval/ paths and benchmark ID fingerprints."""
    reasons: list[str] = []
    raw_paths = touched_paths if isinstance(touched_paths, (list, tuple, set)) \
        else ([touched_paths] if touched_paths else [])
    for raw in raw_paths:
        p = _clean_path(raw)
        low = p.lower()
        if low == "eval" or low.startswith("eval/") or "/eval/" in low:
            reasons.append(f"触碰 eval/ 目录：{p[:120]}")
    body = str(text or "").replace("\\", "/")
    for raw in raw_paths:
        body += "\n" + str(raw or "").replace("\\", "/")
    if _EVAL_DIR_RE.search(body):
        reasons.append("文本提及 eval/ 目录")
    for ident in _benchmark_ids():
        if ident.lower() in body.lower():
            pattern = r"(?<![A-Za-z0-9_-])" + re.escape(ident) + r"(?![A-Za-z0-9_-])"
            if re.search(pattern, body, re.I):
                reasons.append(f"含基准题 ID 指纹：{ident}")
    uniq = list(dict.fromkeys(reasons))
    return (not uniq), "；".join(uniq)


def _proposal_text(prop: dict) -> str:
    keys = ("id", "problem", "proposal", "diff_vs_self", "root_cause",
            "expected_benefit", "theme", "name", "description", "content")
    parts = [str(prop.get(k) or "") for k in keys]
    for key in ("evidence", "risks", "alternatives", "touched_paths",
                "applies", "avoid", "check"):
        val = prop.get(key)
        if isinstance(val, (list, tuple)):
            parts.extend(str(x) for x in val)
        elif val:
            parts.append(str(val))
    return "\n".join(parts)


def _ring1_gate(prop: dict) -> tuple[bool, str, dict | None]:
    """Ring 1 受控策略层闸门：旋钮域/稀疏槽位校验与历史 Unit 树 0-Token 重放。"""
    if not PR.is_ring1_candidate(prop):
        return True, "", None
    if kernel_path_hits(_proposal_text(prop), prop.get("touched_paths")):
        return True, "", None
    ok, why, info = PR.validate_candidate_knobs(prop["candidate_knobs"])
    if not ok:
        return False, why, None
    from agent_stack.flow import calibration
    candidate_knobs = info["flat"]
    replay = calibration.replay_world_pool(None, candidate_knobs)
    if replay.get("ok") is False:
        reasons = "；".join(str(x) for x in (replay.get("rejected") or [])[:3])
        return False, (f"Dream-RSI 世界池重放拒止："
                       f"{reasons or '反事实校验未通过'}"), replay
    return True, "", replay


def ledger_path() -> Path:
    raw = os.environ.get("AGENT_STACK_EVOLUTION_LEDGER", "").strip()
    if raw:
        return Path(raw).expanduser()
    return life_dir() / "evolution" / "ledger.jsonl"


def _fmt(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _read_events(path: Path | None = None) -> list[dict]:
    p = path or ledger_path()
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（账本不存在=尚无进化记录，返回空不是失败）
        return []
    out = []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            e = json.loads(ln)
        except ValueError:  # noqa: swallow（半截行跳过：其余事件照读，一行坏账不废整本）
            continue
        if isinstance(e, dict) and e.get("event") and e.get("id"):
            out.append(e)
    return out


def _append(events: list[dict], path: Path | None = None) -> bool:
    if not events:
        return True
    p = path or ledger_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        lock = p.with_suffix(p.suffix + ".lock")
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                with open(p, "a", encoding="utf-8") as fh:
                    for e in events:
                        fh.write(json.dumps(e, ensure_ascii=False,
                                            sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                FILELOCK.unlock(lock_fh)
        return True
    except OSError:  # noqa: swallow（账本写失败返回 False，调用方留痕不挡主流程）
        return False


def _fold(events: list[dict]) -> dict[str, dict]:
    """事件 → 提案当前状态。非法转移在折叠时忽略（落账时已拒绝，
    这里是第二道防线：手工改账也改不出非法状态）。"""
    out: dict[str, dict] = {}
    for e in events:
        pid = str(e.get("id") or "")
        kind = str(e.get("event") or "")
        if kind == "proposed":
            if pid in out and out[pid]["state"] not in TERMINAL_STATES:
                continue
            prop = dict(e.get("proposal") or {})
            prop.update({
                "id": pid,
                "state": ("rejected_knowledge"
                          if prop.get("reuse_mode") == "reject"
                          else "proposed"),
                "proposed_at": e.get("at", ""),
                "proposed_ts": float(e.get("ts") or 0),
                "topic": "", "outcome": {}, "history": [e],
            })
            out[pid] = prop
            continue
        cur = out.get(pid)
        if cur is None:
            continue
        if kind == "verified":
            if cur["state"] != "landed":
                continue
            prev = (cur.get("verification") or {}).get("verdict")
            if prev in ("confirmed", "regressed"):
                continue
            cur["verification"] = dict(e.get("verification") or {})
            cur["history"].append(e)
            continue
        if kind == "audited":
            audit = e.get("audit")
            if isinstance(audit, dict) and audit:
                exp = cur.get("experiment")
                if not isinstance(exp, dict):
                    exp = {}
                    cur["experiment"] = exp
                exp.update(audit)
                cur["history"].append(e)
            continue
        if kind not in _TRANSITIONS.get(cur["state"], set()):
            continue
        cur["state"] = kind
        cur["history"].append(e)
        if kind == "selected":
            cur["topic"] = str(e.get("topic") or "")
            cur["selected_at"] = e.get("at", "")
            cur["selected_ts"] = float(e.get("ts") or 0)
            if isinstance(e.get("experiment"), dict):
                cur["experiment"] = dict(e["experiment"])
        if kind in ("landed", "failed", "evaluation_failed", "expired"):
            cur["outcome"] = dict(e.get("outcome") or {})
            cur["closed_at"] = e.get("at", "")
            cur["closed_ts"] = float(e.get("ts") or 0)
    return out


def proposals(*, path: Path | None = None) -> list[dict]:
    """全部提案的当前状态（按提出时间升序）。"""
    folded = _fold(_read_events(path))
    return sorted(folded.values(),
                  key=lambda p: (p.get("proposed_ts") or 0, p["id"]))


def pending(*, path: Path | None = None) -> list[dict]:
    return [p for p in proposals(path=path) if p["state"] == "proposed"]


def track_record(rows: list[dict] | None = None, *,
                 path: Path | None = None) -> dict:
    """来源/主题战绩：landed vs (failed+evaluation_failed)。

    这是选择评分的学习信号——只数真实结局，不数自述。样本太少时
    评分侧自动忽略（见 score_proposal 的样本门槛）。
    """
    rows = proposals(path=path) if rows is None else rows
    out: dict[str, dict[str, dict]] = {"source": {}, "theme": {},
                                       "origin_kind": {}}
    for p in rows:
        if p["state"] not in ("landed", "failed", "evaluation_failed"):
            continue
        for dim, key in (("source", p.get("source") or "?"),
                         ("theme", p.get("theme") or "?"),
                         ("origin_kind", p.get("origin_kind") or "?")):
            g = out[dim].setdefault(
                str(key), {"landed": 0, "failed": 0, "rate": None,
                           "confirmed": 0, "regressed": 0,
                           "_fitness": []})
            g["landed" if p["state"] == "landed" else "failed"] += 1
            verdict = (p.get("verification") or {}).get("verdict")
            if verdict in ("confirmed", "regressed"):
                g[verdict] += 1
            fit = fitness(p)
            if fit is not None:
                g["_fitness"].append(fit)
    for dim in out.values():
        for g in dim.values():
            n = g["landed"] + g["failed"]
            g["rate"] = round((g["landed"] + 1) / (n + 2), 3)
            g["n"] = n
            fits = g.pop("_fitness")
            g["avg_fitness"] = (round(sum(fits) / len(fits), 3)
                                if fits else None)
    return out


def _frozen_touch(prop: dict, frozen: list[str] | None) -> list[str]:
    """提案文本是否点名冻结区路径。点名 = 需要人批，不自动选择。

    只做路径形状匹配（文本里出现的、像仓库相对路径的 token 与
    冻结 pattern 做 fnmatch），不做语义猜测——语义判断归 discovery
    检查者，这里是确定性底线。
    """
    if frozen is None:
        try:
            from agent_stack.flow.workspace import frozen_patterns
            frozen = frozen_patterns()
        except Exception:  # noqa: BLE001  # noqa: swallow（冻结清单读不到=fail-closed 全冻结）
            frozen = ["**"]
    if frozen == ["**"]:
        return ["**"]
    text = " ".join(str(prop.get(k) or "") for k in
                    ("problem", "proposal", "diff_vs_self", "root_cause"))
    tokens = set(re.findall(r"[A-Za-z0-9_./*-]+/[A-Za-z0-9_./*-]+", text))
    for p in prop.get("touched_paths") or []:
        tok = str(p or "").strip().strip(".,;:()[]{}'\"`")
        if tok:
            tokens.add(tok)
    hits = []
    for tok in tokens:
        tok = tok.strip(".,;:()[]{}'\"`")
        for pat in frozen:
            if fnmatch.fnmatch(tok, pat) or fnmatch.fnmatch(
                    tok, pat.rstrip("/*") + "/*"):
                hits.append(tok)
                break
    return sorted(set(hits))


def risk_grade(prop: dict, frozen: list[str] | None = None) -> str:
    """落地风险分级（借 life 环 auto/guarded/defer 语义）：

    defer   点名冻结区——需人批，永不自动选择；
    auto    只触及 docs/skills 类低风险面；
    guarded 触及 src/scripts/config 或路径不明——可自动立项，
            但评分扣分且种子要求更强验证（改坏了要能自恢复）。
    """
    if _frozen_touch(prop, frozen) or _frozen_touch(prop, PR.ring0_patterns()):
        return "defer"
    text = " ".join(str(prop.get(k) or "") for k in
                    ("problem", "proposal", "diff_vs_self", "root_cause"))
    tokens = [t.strip(".,;:()[]{}'\"`") for t in
              re.findall(r"[A-Za-z0-9_./*-]+/[A-Za-z0-9_./*-]+", text)]
    tokens += [str(p).strip() for p in (prop.get("touched_paths") or [])
               if str(p or "").strip()]
    if tokens and all(t.startswith(("docs/", "skills/")) for t in tokens):
        return "auto"
    return "guarded"


def fitness(prop: dict) -> float | None:
    """结局可比较分：交付只是入场券，兑现才拿满分。

    此前 landed 直接 ~1.0，系统学的是"容易交付"而非"真的
    变好"（Goodhart）。现在：landed 未验证封顶 0.6；观察窗
    判定 confirmed 按 realized_rel 加分至 1.2；regressed
    转负（交付了有害改动比没交付更糟）；inconclusive 0.3。
    manual/infra 不进排名：needs_human/expired 返回 None。
    """
    state = prop.get("state")
    outcome = prop.get("outcome") or {}
    rounds = int(outcome.get("rounds_total") or 0)
    if state == "landed":
        base = 0.6 - min(rounds, 10) * 0.02
        ver = prop.get("verification") or {}
        verdict = ver.get("verdict")
        if verdict == "confirmed":
            rel = ver.get("realized_rel")
            bonus = 0.4 + (min(float(rel), 0.5)
                           if isinstance(rel, (int, float)) else 0.0)
            return round(min(base + bonus, 1.2), 3)
        if verdict == "regressed":
            rel = ver.get("realized_rel")
            penalty = 0.8 + (min(abs(float(rel)), 0.5)
                             if isinstance(rel, (int, float)) else 0.0)
            return round(base - penalty, 3)
        if verdict == "inconclusive":
            return round(min(base, 0.3), 3)
        return round(base, 3)
    if state == "failed":
        return round(-1.0 - min(rounds, 10) * 0.02, 3)
    if state == "evaluation_failed":
        return -0.5
    return None


def _score_origin(prop: dict) -> float:
    analyzer = str(prop.get("analyzer") or "")
    if prop.get("origin_kind") == "internal" and analyzer == "deterministic":
        return 0.65         # 指标阈值规则：数字真，但判断粗，
    if prop.get("origin_kind") == "internal":
        return 1.0          # 管理者模型体检 + 内部证据
    if analyzer == "model":
        return 0.9          # 模型深度对比 + 来源回填
    if analyzer.startswith("deterministic-fallback"):
        return 0.45         # 降级产出，质量打折但不丢弃
    if analyzer == "deterministic":
        return 0.55
    return 0.7


def _score_static_parts(prop: dict, grade: str,
                        weak_themes: set | None) -> dict[str, float]:
    parts: dict[str, float] = {}
    parts["risk_grade"] = 0.1 if grade == "auto" else -0.1
    parts["origin"] = _score_origin(prop)
    evidence = prop.get("evidence") or []
    verifiable = sum(
        1 for e in evidence
        if re.search(r"\d|https?://|[/=]", str(e or "")))
    parts["evidence"] = round(min(verifiable, 4) * 0.08, 3)
    src_kinds = {str(s.get("kind") or "") for s in (prop.get("sources") or [])
                 if isinstance(s, dict)}
    parts["sources"] = round(
        min(len(src_kinds & {"github", "arxiv", "docs"}), 2) * 0.1, 3)
    cost = str(prop.get("cost") or "").strip().lower()
    parts["cost"] = {"small": 0.25, "medium": 0.0, "large": -0.3}.get(
        cost, -0.05)
    parts["risks"] = round(-0.05 * min(len(prop.get("risks") or []), 4), 3)
    if prop.get("reuse_mode") == "adopt":
        parts["reuse"] = 0.1
    if str(prop.get("expected_benefit") or "").strip():
        parts["benefit"] = 0.15
    if re.search(r"\d", str(prop.get("expected_benefit") or "")):
        parts["quantified_benefit"] = 0.1
    from agent_stack.flow.evolution_experiment import experiment_quality
    eq = experiment_quality(prop)
    if eq:
        parts["experiment"] = round(eq * 0.25, 3)
    if weak_themes and prop.get("theme") in weak_themes:
        parts["weak_theme"] = 0.3
    return parts


def _score_history_parts(prop: dict, record: dict,
                         parts: dict[str, float], now: float | None) -> None:
    theme_rec = (record.get("theme") or {}).get(str(prop.get("theme") or ""))
    theme_n = int((theme_rec or {}).get("n") or 0)
    parts["exploration"] = round(0.3 / (1 + theme_n) ** 0.5, 3)
    for dim, key, weight in (("source", prop.get("source"), 0.4),
                             ("theme", prop.get("theme"), 0.6)):
        g = (record.get(dim) or {}).get(str(key or ""))
        if g and int(g.get("n") or 0) >= 2 and g.get("rate") is not None:
            parts[f"track_{dim}"] = round(
                (float(g["rate"]) - 0.5) * weight, 3)
    proposed_ts = float(prop.get("proposed_ts") or 0)
    if proposed_ts:
        age_days = max(0.0, (_now_ts(now) - proposed_ts) / 86400)
        parts["aging"] = round(min(age_days, 30.0) * 0.01, 3)


def score_proposal(prop: dict, *, record: dict | None = None,
                   weak_themes: set | None = None,
                   frozen: list[str] | None = None,
                   parent_fitness: float | None = None,
                   now: float | None = None) -> dict:
    """确定性价值评分。返回 {score, parts, eligible, needs_human, why}。

    分项全部可核对：证据强度、成本、风险、分析器可信度、来源/主题
    战绩、弱主题加成、等待老化。reject 与冻结触碰直接不合格——
    前者是负知识，后者要人批，都不该被自动选走。
    """
    hits = sorted(set(_frozen_touch(prop, frozen)
                      + _frozen_touch(prop, PR.ring0_patterns())))
    if hits:
        return {"score": -999.0, "parts": {"frozen": -999.0},
                "eligible": False, "needs_human": True,
                "risk_grade": "defer",
                "why": f"点名冻结区 {hits[:3]}：需人批，不自动选择"}
    ok_leak, leak_why = leakage_critic(_proposal_text(prop),
                                       prop.get("touched_paths"))
    if not ok_leak:
        return {"score": -999.0, "parts": {"leakage": -999.0},
                "eligible": False, "needs_human": False,
                "risk_grade": "defer",
                "why": f"leakage_critic 拦截：{leak_why}"}
    if track_for(prop) == TRACK_DOM:
        hits = kernel_path_hits(_proposal_text(prop), prop.get("touched_paths"))
        hits += PR.ring1_path_hits(_proposal_text(prop),
                                   prop.get("touched_paths"))
        if hits:
            return {"score": -999.0, "parts": {"track_lock": -999.0},
                    "eligible": False, "needs_human": False,
                    "risk_grade": "defer",
                    "why": f"DOM 轨禁止触碰内核与 Ring 1 策略旋钮：{hits[:3]}"}
    if prop.get("reuse_mode") == "reject":
        return {"score": -999.0, "parts": {"reject": -999.0},
                "eligible": False, "needs_human": False,
                "risk_grade": "defer",
                "why": "reuse_mode=reject：负知识，不立项"}
    ok_ring1, ring1_why, replay = _ring1_gate(prop)
    if not ok_ring1:
        return {"score": -999.0, "parts": {"ring1_gate": -999.0},
                "eligible": False, "needs_human": False,
                "risk_grade": "defer", "why": ring1_why}
    grade = (RING1_GRADE if replay is not None
             else risk_grade(prop, frozen=frozen))
    parts = _score_static_parts(prop, grade, weak_themes)
    _score_history_parts(prop, record or {}, parts, now)
    if parent_fitness is not None and prop.get("parent_id"):
        parts["lineage"] = round(
            0.15 if parent_fitness > 0.6 else
            0.05 if parent_fitness < 0 else 0.0, 3)
    score = round(sum(parts.values()), 3)
    result = {"score": score, "parts": parts, "eligible": True,
              "needs_human": False, "risk_grade": grade,
              "why": "；".join(f"{k}={v:+.2f}" for k, v in parts.items())}
    if replay is not None:
        result["ring1_replay"] = {"ok": replay.get("ok"),
                                  "rejected": replay.get("rejected") or []}
    return result

def select_next(*, weak_themes: set | None = None,
                frozen: list[str] | None = None,
                now: float | None = None,
                path: Path | None = None) -> dict | None:
    """选下一条最值得立项的提案（评分最高者），附评分说明。

    没有合格提案返回 None——宁可跑轮换种子，也不把 reject/冻结
    提案塞进立项链。
    """
    rows = proposals(path=path)
    record = track_record(rows)
    by_id = {p["id"]: p for p in rows}
    best = None
    for p in rows:
        if p["state"] != "proposed":
            continue
        parent = by_id.get(str(p.get("parent_id") or ""))
        scored = score_proposal(
            p, record=record, weak_themes=weak_themes,
            frozen=frozen, now=now,
            parent_fitness=fitness(parent) if parent else None)
        if not scored["eligible"]:
            continue
        cand = {**p, "score": scored["score"],
                "score_parts": scored["parts"], "score_why": scored["why"],
                "risk_grade": scored["risk_grade"]}
        if best is None or (cand["score"], -cand.get("proposed_ts", 0)) > \
                (best["score"], -best.get("proposed_ts", 0)):
            best = cand
    return best


def _history_problem_index(existing: dict, ts: float) -> list[tuple[str, str, str]]:
    """构建历史问题列表 (id, problem)；终局超过冷却期的同类
    问题不再抑制重提。带 id 是为了变体豁免能只排除父提案。"""
    history_problems: list[tuple[str, str, str]] = []
    for p in existing.values():
        closed_ts = float(p.get("closed_ts") or 0)
        if p["state"] in TERMINAL_STATES and closed_ts and \
                ts - closed_ts > REVISIT_COOLDOWN_S:
            continue  # 冷却期满：不再抑制同类重提
        history_problems.append((str(p.get("id") or ""),
                                 str(p.get("parent_id") or ""),
                                 str(p.get("problem") or "")))
    return history_problems


MAX_VARIANTS_PER_PARENT = 3


def _is_legit_variant(raw: dict, existing: dict) -> bool:
    """合法变体：parent 存在且已终局（或 landed 后 regressed）、
    variant_note 写清改了什么、未超变体上限。"""
    parent_id = str(raw.get("parent_id") or "").strip()
    if not parent_id or not str(raw.get("variant_note") or "").strip():
        return False
    parent = existing.get(parent_id)
    if parent is None:
        return False
    regressed = (parent.get("verification") or {}).get(
        "verdict") == "regressed"
    if parent["state"] not in TERMINAL_STATES and not regressed:
        return False
    siblings = sum(1 for p in existing.values()
                   if str(p.get("parent_id") or "") == parent_id)
    return siblings < MAX_VARIANTS_PER_PARENT


def _evaluate_new_proposal(raw, existing: dict,
                           history_problems: list[tuple[str, str, str]],
                           ts: float):
    """判定单条新提案。

    返回：
      ("skip", None)：非 dict，静默跳过（原循环无 suppressed 记录）；
      ("suppress", reason_row)：需要计入 suppressed；
      ("accept", pid, problem)：可入账。
    """
    if not isinstance(raw, dict):
        return "skip", None
    pid = str(raw.get("id") or "")
    problem = str(raw.get("problem") or "")
    if not pid or not problem:
        return "suppress", {"id": pid, "reason": "缺 id/problem"}
    cur = existing.get(pid)
    if cur and cur["state"] not in TERMINAL_STATES:
        return "suppress", {"id": pid, "reason":
                            f"已在账（state={cur['state']}）"}
    if cur and cur["state"] in TERMINAL_STATES:
        closed_ts = float(cur.get("closed_ts") or
                          cur.get("proposed_ts") or 0)
        if ts - closed_ts <= REVISIT_COOLDOWN_S:
            return "suppress", {"id": pid, "reason":
                                f"终局 {cur['state']} 冷却期内，"
                                "不重复提案"}
    parent_id = str(raw.get("parent_id") or "").strip()
    legit = bool(parent_id) and _is_legit_variant(raw, existing)
    pool = [prob for hid, hparent, prob in history_problems
            if not (legit and (hid == parent_id
                               or hparent == parent_id))]
    nov = novelty(problem, pool)
    if not nov["novel"]:
        return "suppress", {"id": pid, "reason":
                            f"与历史提案相似度 {nov['max_similarity']}"
                            "（新颖度不足）"}
    return "accept", (pid, problem)


def record_proposals(new: list[dict], *, now: float | None = None,
                     path: Path | None = None) -> dict:
    """新提案入账。返回 {added, suppressed:[{id,reason}], persisted}。

    去重对**全历史**做（不是只对队列）：同 id 已在账（非终局或
    冷却期内）或与历史问题新颖度不足 → 抑制并说明。终局超过冷却
    期的同类问题允许重提——世界变了，旧结论不该永久封禁新证据。
    """
    ts = _now_ts(now)
    existing = _fold(_read_events(path))
    history_problems = _history_problem_index(existing, ts)
    added: list[dict] = []
    suppressed: list[dict] = []
    events: list[dict] = []
    for raw in new or []:
        if isinstance(raw, dict):
            ok_leak, leak_why = leakage_critic(_proposal_text(raw),
                                               raw.get("touched_paths"))
            if not ok_leak:
                suppressed.append({"id": str(raw.get("id") or ""),
                                   "reason": f"leakage_critic：{leak_why}"})
                continue
            if track_for(raw) == TRACK_DOM:
                hits = kernel_path_hits(_proposal_text(raw),
                                        raw.get("touched_paths"))
                hits += PR.ring1_path_hits(_proposal_text(raw),
                                           raw.get("touched_paths"))
                if hits:
                    suppressed.append({
                        "id": str(raw.get("id") or ""),
                        "reason": ("DOM 轨物理禁止触碰内核与 Ring 1 策略旋钮："
                                   f"{hits[:3]}")})
                    continue
            if PR.is_ring1_candidate(raw):
                ok_ring1, ring1_why, _ = _ring1_gate(raw)
                if not ok_ring1:
                    suppressed.append({"id": str(raw.get("id") or ""),
                                       "reason": ring1_why})
                    continue
        action, payload = _evaluate_new_proposal(
            raw, existing, history_problems, ts)
        if action == "skip":
            continue
        if action == "suppress":
            suppressed.append(payload)
            continue
        pid, problem = payload
        from agent_stack.flow.autonomy_roles import PROPOSAL_FIELDS
        prop = {k: raw.get(k) for k in PROPOSAL_FIELDS
                if raw.get(k) not in (None, "")}
        prop["track"] = track_for(prop)
        if isinstance(raw.get("candidate_knobs"), dict):
            prop["candidate_knobs"] = dict(raw["candidate_knobs"])
        events.append({"event": "proposed", "id": pid, "ts": ts,
                       "at": _fmt(ts), "proposal": prop})
        added.append({**prop, "state": ("rejected_knowledge"
                                        if prop.get("reuse_mode") == "reject"
                                        else "proposed"),
                      "proposed_ts": ts, "proposed_at": _fmt(ts)})
        history_problems.append((pid, str(raw.get("parent_id") or ""), problem))
        existing[pid] = added[-1]
    persisted = _append(events, path) if events else True
    return {"added": added, "suppressed": suppressed,
            "persisted": persisted}


def _transition(pid: str, kind: str, *, outcome: dict | None = None,
                topic: str = "", experiment: dict | None = None,
                now: float | None = None,
                path: Path | None = None) -> bool:
    pid = str(pid or "").strip()
    if not pid:
        return False
    cur = _fold(_read_events(path)).get(pid)
    if cur is None or kind not in _TRANSITIONS.get(cur["state"], set()):
        return False
    ts = _now_ts(now)
    event = {"event": kind, "id": pid, "ts": ts, "at": _fmt(ts)}
    if topic:
        event["topic"] = topic
    if outcome:
        event["outcome"] = {k: v for k, v in outcome.items()
                            if v not in (None, "")}
    if experiment:
        event["experiment"] = experiment
    return _append([event], path)


def mark_selected(pid: str, topic: str, *,
                  experiment: dict | None = None,
                  now: float | None = None,
                  path: Path | None = None) -> bool:
    """立项落账。experiment 是立项时实测基线的快照——提案在
    队列里躺了多久，基线就有多过期；兑现判定必须对立项时
    的真实世界负责，不是对提案时的。"""
    return _transition(pid, "selected", topic=str(topic or ""),
                       experiment=experiment, now=now, path=path)


def mark_evaluation_failed(pid: str, *, note: str = "",
                           now: float | None = None,
                           path: Path | None = None) -> bool:
    return _transition(pid, "evaluation_failed",
                       outcome={"note": str(note or "")[:1000]},
                       now=now, path=path)


def mark_outcome(pid: str, *, landed: bool, outcome: dict | None = None,
                 now: float | None = None,
                 path: Path | None = None) -> bool:
    """topic 终局 → landed/failed + 复盘。幂等：终局后重复调用
    返回 False（非法转移），不会重复记账。"""
    return _transition(pid, "landed" if landed else "failed",
                       outcome=outcome or {}, now=now, path=path)


def expire_stale(*, now: float | None = None,
                 path: Path | None = None) -> list[str]:
    """过期清扫：待选超过 TTL 的提案标记 expired（留痕不删除）。"""
    ts = _now_ts(now)
    expired = []
    for p in pending(path=path):
        if ts - float(p.get("proposed_ts") or ts) > PENDING_TTL_S:
            if _transition(p["id"], "expired",
                           outcome={"note": "待选超过 90 天未被选中"},
                           now=ts, path=path):
                expired.append(p["id"])
    return expired


def research_memory(*, path: Path | None = None) -> dict:
    """给 explorer 的研究记忆：已研究过的外部来源与被拒主题。

    探索者不该每轮重新查同一批 repo/论文。返回已见来源 URL 集合、
    负知识（reject）主题与终局问题清单，管线据此跳过/降权。
    """
    rows = proposals(path=path)
    urls: set[str] = set()
    rejected_themes: dict[str, int] = {}
    for p in rows:
        for s in p.get("sources") or []:
            if isinstance(s, dict) and s.get("url"):
                urls.add(str(s["url"]))
        if p["state"] == "rejected_knowledge":
            theme = str(p.get("theme") or "?")
            rejected_themes[theme] = rejected_themes.get(theme, 0) + 1
    return {"seen_urls": sorted(urls),
            "rejected_themes": rejected_themes,
            "known_problems": [str(p.get("problem") or "") for p in rows]}


def reconcile(store, *, now: float | None = None,
              path: Path | None = None, log=None) -> dict:
    """对账：selected 提案的 topic 已终局 → 回写 landed/failed+复盘。

    这是此前缺失的那一格：没人调用结局回写，账就永远停在
    "立项了"。对账由 autonomy 每轮 tick 顺带做（幂等，可重跑），
    不依赖 topic 关闭路径记得通知谁——关闭路径有很多条，对账
    只有一处，漏不掉。
    """
    log = log or (lambda m: None)
    ts = _now_ts(now)
    done: list[dict] = []
    for p in proposals(path=path):
        if p["state"] != "selected" or not p.get("topic"):
            continue
        topic = str(p["topic"])
        try:
            t = store.load(topic) if store.exists(topic) else None
        except Exception:  # noqa: BLE001  # noqa: swallow（单个 topic 读不到跳过，下轮再对）
            t = None
        if t is None:
            continue
        phase = str(getattr(t, "phase", "") or "")
        if phase not in ("closed", "failed", "quarantined"):
            continue
        rounds = {k: int(v) for k, v in (getattr(t, "rounds", {}) or {}).items()
                  if isinstance(v, (int, float)) and k != "infra_streak"}
        outcome = {
            "topic": topic, "phase": phase,
            "closed_reason": str(getattr(t, "closed_reason", "") or "")[:200],
            "rounds_total": sum(rounds.values()),
            "expected_benefit": str(p.get("expected_benefit") or "")[:200],
            "review": ("交付完成：对照预期收益复核是否兑现"
                       if phase == "closed" else
                       "未交付：失败原因已入账，同类提案冷却期内抑制"),
        }
        outcome["fitness"] = fitness(
            {"state": "landed" if phase == "closed" else "failed",
             "outcome": outcome})
        if mark_outcome(p["id"], landed=(phase == "closed"),
                        outcome=outcome, now=ts, path=path):
            done.append({"id": p["id"], "topic": topic, "phase": phase})
            log(f"  · 进化对账：{p['id']} → {topic} {phase}")
    return {"reconciled": done, "count": len(done)}


def record_verification(pid: str, verification: dict, *,
                        now: float | None = None,
                        path: Path | None = None) -> bool:
    """兑现判定落账。仅 landed 且未终判者可记（折叠侧同闸）。"""
    pid = str(pid or "").strip()
    if not pid or not isinstance(verification, dict):
        return False
    cur = _fold(_read_events(path)).get(pid)
    if cur is None or cur["state"] != "landed":
        return False
    if (cur.get("verification") or {}).get("verdict") in (
            "confirmed", "regressed"):
        return False
    ts = _now_ts(now)
    clean = {k: v for k, v in verification.items()
             if v not in (None, "")}
    return _append([{"event": "verified", "id": pid, "ts": ts,
                     "at": _fmt(ts), "verification": clean}], path)


def audit_proposal(pid: str, audit: dict, *, now: float | None = None,
                   path: Path | None = None) -> bool:
    """向既有提案追加实验审计字段（audited 事件折叠时合并进 experiment）：复用事件账本不自造存储，供 Ring 1 落地/自动回滚链路留痕，失败返回 False 不挡主流程。"""
    pid = str(pid or "").strip()
    if not pid or not isinstance(audit, dict) or not audit:
        return False
    cur = _fold(_read_events(path)).get(pid)
    if cur is None:
        return False
    ts = _now_ts(now)
    clean = {k: v for k, v in audit.items() if v not in (None, "")}
    if not clean:
        return False
    return _append([{"event": "audited", "id": pid, "ts": ts,
                     "at": _fmt(ts), "audit": clean}], path)


def verification_due(*, now: float | None = None,
                     path: Path | None = None) -> list[dict]:
    """观察窗已满、尚未终判的 landed 提案。"""
    ts = _now_ts(now)
    due = []
    for p in proposals(path=path):
        if p["state"] != "landed":
            continue
        if (p.get("verification") or {}).get("verdict") in (
                "confirmed", "regressed"):
            continue
        exp = p.get("experiment") or {}
        window = float(exp.get("window_days") or 7) * 86400
        closed_ts = float(p.get("closed_ts") or 0)
        if closed_ts and ts - closed_ts >= window:
            due.append(p)
    return due


def verify_landed(metrics: dict, *, now: float | None = None,
                  path: Path | None = None, log=None) -> dict:
    """兑现验证清扫：窗满的 landed 提案对照当前指标判定。

    metrics 由调用方采集（collect_internal_metrics），本函数
    只做判定+落账。regressed 的提案在返回里单独列出，调用方
    据此生成回滚/修复提案——验证不只记账，要触发纠正动作。
    inconclusive 记账但允许后续样本补齐后重判（折叠侧放行）。
    """
    from agent_stack.flow.evolution_experiment import evaluate
    log = log or (lambda m: None)
    ts = _now_ts(now)
    judged, regressed = [], []
    for p in verification_due(now=ts, path=path):
        elapsed = (ts - float(p.get("closed_ts") or ts)) / 86400
        ver = evaluate(p.get("experiment") or {}, metrics,
                       elapsed_days=elapsed)
        if ver["verdict"] == "pending":
            continue
        prev = (p.get("verification") or {}).get("verdict")
        if ver["verdict"] == "inconclusive" and prev == "inconclusive":
            continue
        if record_verification(p["id"], ver, now=ts, path=path):
            judged.append({"id": p["id"], **ver})
            log(f"  · 兑现验证：{p['id']} → {ver['verdict']}"
                f"（{ver['detail']}）")
            if ver["verdict"] == "regressed":
                regressed.append({**p, "verification": ver})
    return {"judged": judged, "regressed": regressed,
            "count": len(judged)}


def proposal_from_weight_suggestion(suggestion: dict, *,
                                    path: Path | None = None) -> dict | None:
    """把 calibration 高置信权重建议归一化为标准 Ring 1 提案（纯函数，只经 policy_ring 读配置现值）：无 weight 字段、键不在 plan_weights、建议越出合法域或 |delta|==0 → None；±δ 确定性由现值最大的非目标键等量补偿（同值按键序稳定 tie-break，donor 越出自身合法域 → None），保证 plan_weights 全键和恒等 1.0，产出 ≤3 键的守恒 candidate_knobs。"""
    s = suggestion if isinstance(suggestion, dict) else {}
    weight = s.get("weight")
    if not isinstance(weight, dict):
        return None
    defaults = PR.flat_defaults(path=path)
    plan_keys = PR.section_keys("plan_weights", path=path)
    key = str(weight.get("key") or "")
    if key not in plan_keys or key not in defaults:
        return None
    suggested = weight.get("suggested")
    if not isinstance(suggested, (int, float)) or isinstance(suggested, bool):
        return None
    suggested = float(suggested)
    domains = PR.knob_domains(path=path)
    if key not in domains or not domains[key][0] <= suggested <= domains[key][1]:
        return None
    delta = suggested - float(defaults[key])
    if abs(delta) < 1e-9:
        return None
    rank = {k: i for i, k in enumerate(defaults)}
    others = [k for k in defaults if k in plan_keys and k != key]
    if not others:
        return None
    donor = min(others, key=lambda k: (-float(defaults[k]), rank.get(k, 0)))
    donor_new = round(float(defaults[donor]) - delta, 10)
    dlo, dhi = domains.get(donor, domains[key])
    if not dlo <= donor_new <= dhi:
        return None
    candidate = {key: suggested, donor: donor_new}
    ok, _why, _info = PR.validate_candidate_knobs(candidate, path=path)
    if not ok:
        return None
    signal = str(s.get("signal") or "plan_score")
    return {
        "track": TRACK_INV,
        "touched_paths": [PR.POLICY_KNOBS_PATH],
        "candidate_knobs": candidate,
        "source": "calibration",
        "author": "calibration",
        "origin_kind": "internal",
        "analyzer": "deterministic",
        "problem": (f"计划权重 {key} 的高低桶证据显示权重口径偏离"
                    f"（signal={signal}），建议归一化调整"),
        "proposal": (f"将 Ring 1 计划权重 {key} 调整为 {suggested}，并从"
                     f" {donor} 补偿 {-delta:+.4f} 保持 plan_weights 守恒"),
        "evidence": [
            f"signal={signal} "
            f"success_diff_high_minus_low={s.get('success_diff_high_minus_low')}",
            f"rework_diff_low_minus_high={s.get('rework_diff_low_minus_high')}"
            f" n_low={s.get('n_low')} n_high={s.get('n_high')}",
            f"weight {key}: {defaults[key]} -> {suggested}；donor {donor}: "
            f"{defaults[donor]} -> {donor_new}（守恒补偿）",
        ],
        "expected_benefit": str(s.get("note") or "权重与证据方向对齐"),
        "cost": "small",
        "risks": ["权重互偿可能拖低被补偿维度贡献，观察窗内复核"],
        "theme": "calibration",
    }


def _count_states(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in rows:
        counts[p["state"]] = counts.get(p["state"], 0) + 1
    return counts


def _pending_top(rows: list[dict], record, now) -> list[dict]:
    """待选提案打分并按分数降序（最多由调用方截断）。"""
    pend = []
    by_id = {p["id"]: p for p in rows}
    for p in rows:
        if p["state"] != "proposed":
            continue
        parent = by_id.get(str(p.get("parent_id") or ""))
        scored = score_proposal(
            p, record=record, now=now,
            parent_fitness=fitness(parent) if parent else None)
        pend.append({"id": p["id"], "source": p.get("source"),
                     "theme": p.get("theme"),
                     "problem": str(p.get("problem") or "")[:120],
                     "score": scored["score"],
                     "eligible": scored["eligible"],
                     "needs_human": scored["needs_human"],
                     "risk_grade": scored["risk_grade"],
                     "why": scored["why"]})
    pend.sort(key=lambda x: -x["score"])
    return pend


def _recent_terminal(rows: list[dict]) -> list[dict]:
    """终局提案按关闭/提议时间倒序。"""
    recent = [p for p in rows if p["state"] in TERMINAL_STATES]
    recent.sort(key=lambda p: -(p.get("closed_ts") or
                                p.get("proposed_ts") or 0))
    return recent


def _revisit_times(recent: list[dict], ts: float) -> list[float]:
    """仍在冷却期内的终局提案的可重提时间戳（> 当前）。"""
    return [float(p.get("closed_ts") or 0) + REVISIT_COOLDOWN_S
            for p in recent
            if float(p.get("closed_ts") or 0) + REVISIT_COOLDOWN_S > ts]


def _starvation_reason(eligible_n: int, human_n: int,
                       pend: list[dict], counts: dict[str, int]) -> str:
    """枯竭自证：没有合格提案时说清为什么。"""
    if eligible_n:
        return ""
    if human_n and human_n == len(pend):
        return "待选提案全部点名冻结区，等人批"
    if pend:
        return "待选提案均不合格（reject/冻结），等新提案"
    if counts.get("selected"):
        return "无待选提案，已立项提案在飞，等对账结局"
    return "无待选提案，等 explorer/manager 下一轮产出"


def _stalled_in_flight(rows: list[dict], ts: float) -> list[dict]:
    """selected 超过 14 天无结局的在飞提案。"""
    return [{"id": p["id"], "topic": p.get("topic", ""),
             "days": round((ts - float(p.get("selected_ts") or
                                       p.get("proposed_ts") or ts))
                           / 86400, 1)}
            for p in rows if p["state"] == "selected"
            and ts - float(p.get("selected_ts") or
                           p.get("proposed_ts") or ts) > 14 * 86400]


def _recent_outcomes(recent: list[dict]) -> list[dict]:
    return [{"id": p["id"], "state": p["state"],
             "topic": p.get("topic", ""),
             "problem": str(p.get("problem") or "")[:120],
             "outcome": p.get("outcome") or {}}
            for p in recent[:10]]


def pareto_front(pend: list[dict], rows: list[dict]) -> list[str]:
    """待选提案的 Pareto 前沿（GEPA 多目标选择的确定性版）。

    单标量 argmax 把成本/风险/价值压成一个数，权重手写且
    从不校准；前沿保留非支配者（score 高、成本低、风险低
    三维无一被全面压过），让"便宜安全但分略低"的提案在
    诊断面可见，而不是被总分埋掉。选择仍走 select_next
    确定性评分，前沿是可观测面 + 后续采样依据。
    """
    by_id = {p["id"]: p for p in rows}
    cost_rank = {"small": 0, "medium": 1, "large": 2}
    vecs = []
    for x in pend:
        if not x["eligible"]:
            continue
        p = by_id.get(x["id"]) or {}
        vecs.append((x["id"], x["score"],
                     -cost_rank.get(str(p.get("cost") or "").lower(), 1),
                     1 if x["risk_grade"] == "auto" else 0))
    front = []
    for vid, *v in vecs:
        dominated = any(
            all(o >= m for o, m in zip(ov, v))
            and any(o > m for o, m in zip(ov, v))
            for oid, *ov in vecs if oid != vid)
        if not dominated:
            front.append(vid)
    return front


def summary(*, now: float | None = None,
            path: Path | None = None) -> dict:
    """一页进化状态：各状态计数、待选 Top、战绩、最近终局。"""
    rows = proposals(path=path)
    counts = _count_states(rows)
    record = track_record(rows)
    pend = _pending_top(rows, record, now)
    recent = _recent_terminal(rows)
    ts = _now_ts(now)
    eligible_n = sum(1 for x in pend if x["eligible"])
    human_n = sum(1 for x in pend if x["needs_human"])
    revisit = _revisit_times(recent, ts)
    starvation = _starvation_reason(
        eligible_n, human_n, pend, counts)
    stalled = _stalled_in_flight(rows, ts)
    ver_counts: dict[str, int] = {}
    for p in rows:
        v = (p.get("verification") or {}).get("verdict")
        if v:
            ver_counts[v] = ver_counts.get(v, 0) + 1
    diagnostics = {
        "eligible_pending": eligible_n,
        "needs_human_pending": human_n,
        "in_flight": counts.get("selected", 0),
        "stalled_in_flight": stalled,
        "starvation": starvation,
        "next_revisit_ts": min(revisit) if revisit else None,
        "verification": ver_counts,
        "verification_due": len(verification_due(now=ts, path=path)),
        "pareto_front": pareto_front(pend, rows),
    }
    return {
        "counts": counts, "total": len(rows),
        "diagnostics": diagnostics,
        "pending_top": pend[:10],
        "track_record": record,
        "recent_outcomes": _recent_outcomes(recent),
        "ledger": str(path or ledger_path()),
    }
