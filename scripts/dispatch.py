#!/usr/bin/env python3
"""调度顾问的**副作用层**：调一次模型，拿顺序/并发建议；失败就按规则。

设计要点
--------
- **只调一个模型、只给一次机会**。调度是热路径：顾问慢 40 秒，整波任务
  就晚 40 秒开工；顾问挂了还要轮转四家，等于用"可选建议"拖住"必须执行"。
  所以这里先按能力/可靠性选一个便宜的候选（score ≤ 上限），给它一个短
  超时；拿不到合法 JSON 就 fail-open。
- **fail-open 不是静默**：每次决策都追加到 `~/topics/<topic>/scheduler.jsonl`，
  记 source=rules/model、原因、cap 与实际并发。事后能回答"模型到底有没有
  参与"和"它为什么这么排"。
- **资源上限是硬边界**：`advise()` 只把 cap 往下传；模型给多大都会被
  `parse_decision` 收进 1..cap。真正的并发还要再经过 `plan_parallelism()`。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack import llm as LLM
from agent_stack.ports import filelock as FILELOCK
from agent_stack import config as _CFG
from agent_stack.llm import policy as POL
from agent_stack.llm import usage
from agent_stack.ops import dispatch as D
from agent_stack.core import token_budget as _TB

# 顾问的"能力上限"。调度判断是短文本分类，不需要榜一模型；
# 压到 normal 档附近既省钱，也让顾问调用更快。
ADVISOR_MAX_SCORE = float(os.environ.get("AGENT_STACK_DISPATCH_MAX_SCORE") or 47.5)
# **短超时 + 少量候选**：顾问是热路径上的可选增强，不能为了它让整波晚开工。
# 8s 足够一个短 JSON；候选 3 个，全挂最多 24s，随后 fail-open 到规则。
ADVISOR_TIMEOUT_S = int(os.environ.get("AGENT_STACK_DISPATCH_TIMEOUT") or 8)
ADVISOR_TRIES = int(os.environ.get("AGENT_STACK_DISPATCH_TRIES") or 3)
# 实测 p95 超过这个值的模型，排到候选最后：短调用等不起 20s 的大模型。
ADVISOR_BRISK_MS = 8000


def _fetch_advisor_data() -> tuple[list | None, object, dict]:
    """拉取候选行、在册目录、延迟账本；首个失败即返回 None 行。

    每个数据源的失败降级语义不同，吞异常注释也各自保留。
    """
    try:
        rows = POL.available("dispatcher", max_score=ADVISOR_MAX_SCORE)
    except Exception:  # noqa: BLE001  # noqa: swallow（策略读不到就当没有）
        return None, None, {}
    try:
        known = POL.catalog_models()
    except Exception:  # noqa: BLE001  # noqa: swallow（目录读不到就不做"模型还在不在册"的过滤，宁多不漏）
        known = None
    try:
        lat = usage.latency(min_calls=2)
    except Exception:  # noqa: BLE001  # noqa: swallow（延迟账本读不到就按无延迟数据排序）
        lat = {}
    return rows, known, lat


def _model_name(r: dict) -> str:
    """取候选行的模型名（缺失归一为空串）。"""
    return str(r.get("model") or "")


def _latency_ms(r: dict, lat: dict) -> int:
    """取候选模型实测延迟；无样本/空值按 0 处理（等价原 `int(x or 0)`）。"""
    return int(lat.get(_model_name(r)) or 0)


def _is_free_known(r: dict, known: object) -> bool:
    """免费且（无在册目录，或模型在目录中）的候选才参与排序。"""
    return r.get("free") is True and (not known or _model_name(r) in known)


def _rank_advisor_rows(rows: list, known: object, lat: dict) -> tuple[list, list, list]:
    """按延迟把免费候选分成 brisk / unknown / slow 三组，brisk 组内部排序。"""
    free = [r for r in rows if _is_free_known(r, known)]
    briskm = [r for r in free if 0 < _latency_ms(r, lat) <= ADVISOR_BRISK_MS]
    briskm.sort(key=lambda r: (_latency_ms(r, lat),
                               -float(r.get("score") or 0)))
    unknown = [r for r in free if _latency_ms(r, lat) == 0]
    slow = [r for r in free if _latency_ms(r, lat) > ADVISOR_BRISK_MS]
    return briskm, unknown, slow


def _dedupe_model_names(ordered: list, limit: int) -> list[str]:
    """按给定顺序取模型名，去重并在达到 limit 时截断。"""
    out: list[str] = []
    for r in ordered:
        m = str(r.get("model") or "")
        if m and m not in out:
            out.append(m)
        if len(out) >= limit:
            break
    return out


def _pick_models(limit: int | None = None) -> list[str]:
    """选几个**免费、在网关目录里、实测不慢**的顾问候选。

    排序不是简单的能力榜：
      1. 有实测延迟且 p95 ≤ 8s 的排最前（短 JSON 要的是"回得来"）；
      2. 没有延迟样本的按能力榜顺序放在中间（给新模型机会）；
      3. 实测很慢的排最后（只在前面都不可用时才试）。
    只取免费条目：调度顾问是系统自身开销，不该悄悄产生付费调用。
    同一模型名只留一次——单一出口下不同供应商标签打的是同一个网关请求。
    """
    limit = ADVISOR_TRIES if limit is None else int(limit)
    rows, known, lat = _fetch_advisor_data()
    if rows is None:
        return []
    briskm, unknown, slow = _rank_advisor_rows(rows, known, lat)
    return _dedupe_model_names(briskm + unknown + slow, limit)


def _record(topic: str, decision: dict, runnable: list[dict],
            recent: list[dict] | None, record_dir: Path | None = None) -> None:
    """追加一行审计。写不进去不影响调度。"""
    try:
        root = Path(record_dir) if record_dir else (_CFG.TOPICS / topic)
        root.mkdir(parents=True, exist_ok=True)
        rec = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "topic": topic,
            "wave": int(decision.get("wave") or 0),
            "cap": int(decision.get("cap") or 1),
            "max_parallel": int(decision.get("max_parallel") or 1),
            "source": str(decision.get("source") or "rules"),
            "reason": str(decision.get("reason") or "")[:200],
            "order": list(decision.get("order") or []),
            "model": str(decision.get("auditor_model") or ""),
            "tasks": [{"id": str(t.get("id") or ""),
                       "role": str(t.get("role") or ""),
                       "priority": D.normalize_priority(t.get("priority")),
                       "difficulty": str(t.get("difficulty") or "")}
                      for t in runnable],
            "recent": [{k: r.get(k) for k in ("id", "state", "note")}
                       for r in (recent or [])][-8:],
        }
        p = root / "scheduler.jsonl"
        with p.open("a", encoding="utf-8") as fh:
            FILELOCK.lock(fh, exclusive=True)
            try:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            finally:
                FILELOCK.unlock(fh)
    except Exception:  # noqa: BLE001  # noqa: swallow（审计失败不能拖垮调度）
        pass


def advise(topic: str, runnable: list[dict], cap: int, *,
           wave: int = 0, recent: list[dict] | None = None,
           log_fn=None, record_dir: Path | None = None,
           timeout: int | None = None) -> dict:
    """返回 {order, max_parallel, cap, source, reason, ...}。

    永不抛异常：顾问是**可选增强**，不能成为新的单点。调用方仍要兜一层
    try（防的是本函数的编码错误，不是模型错误）。
    """
    cap = max(1, int(cap or 1))
    default = D.default_decision(runnable, cap)
    default.update(wave=wave, topic=topic)
    if not runnable:
        return default

    models = _pick_models()
    if not models:
        decision = dict(default, source="rules",
                        reason="没有可用的顾问模型（全部冷却/无密钥），按规则执行")
        _record(topic, decision, runnable, recent, record_dir)
        return decision

    last = ""
    model = ""
    for model in models:
        try:
            raw = LLM.complete_json(
                D.build_prompt(runnable, cap, wave, recent),
                kind="chat", model=model, max_tokens=_TB.ADVISOR_TOKENS,
                timeout=int(timeout or ADVISOR_TIMEOUT_S),
                agent=f"dispatch:{topic}")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（顾问模型调用失败记下异常文本并换下一个候选模型重试）
            last = f"{type(exc).__name__}: {exc}"
            continue

        if raw and str(raw.get("verdict") or "") != "error":
            decision = D.parse_decision(raw, runnable, cap)
            decision.update(wave=wave, topic=topic)
            # parse_decision 自己会填 auditor_model；模型没回显时用实际调用的那个。
            decision["auditor_model"] = decision.get("auditor_model") or model
            try:
                POL.ok(model)              # 顾问成功：清掉它的失败计数
            except Exception:  # noqa: BLE001  # noqa: swallow（记账失败不改变这一轮的决策，计数下一轮照样会清）
                pass
            _record(topic, decision, runnable, recent, record_dir)
            if log_fn:
                log_fn(f"  🧭 调度顾问 {decision['auditor_model']}："
                       f"{decision['source']}，并行 {decision['max_parallel']}/{cap}"
                       f"（{decision['reason']}）")
            return decision

        # 上游错误：记冷却，换下一个。不要把"顾问挂了"伪装成"模型没建议"。
        why = "；".join(str(x) for x in (raw.get("reasons") or [])) \
            if isinstance(raw, dict) else ""
        last = why or "顾问没有返回 JSON"
        try:
            POL.fail(model, "", last)
        except Exception:  # noqa: BLE001  # noqa: swallow（冷却记不上，最坏是下一轮再试一次这个顾问；不阻断换人）
            pass

    decision = dict(default, source="rules",
                    reason=f"顾问不可用（试了 {len(models)} 个）：{last}"[:200])
    decision["auditor_model"] = model
    _record(topic, decision, runnable, recent, record_dir)
    return decision
