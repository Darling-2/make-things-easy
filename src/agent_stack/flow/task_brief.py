"""任务书生命周期：把目标落成可验收的合同，并供规划/执行/终审读取。

职责边界
--------
· 形状与确定性构建在 ``contracts.brief``（零依赖纯函数）。
· 本模块只管"什么时候建、写在哪、怎么读"：
  ``<topics>/<topic>/brief.json``（机器）与 ``BRIEF.md``（人读）。
· 不调用模型、不改变 Topic 相位；``ensure_brief`` 幂等：
  已有且合法的任务书原样返回，不重写（重提不能偷换验收标准）。

为什么不做模型改写
------------------
任务书是后续所有闸门对齐的"合同"。如果它由模型每次重新生成，
同一目标的验收标准会随轮次漂移，F1 就失去了可对照的基准。
确定性构建保证同一目标得到同一份合同；用户补充的要求通过
人工介入（human_feedback）与外部 delivery 契约进入，不靠重写任务书。
"""

from __future__ import annotations

import hashlib
import json

from agent_stack.contracts.brief import (
    brief_prompt_text,
    brief_summary,
    brief_to_markdown,
    build_brief,
    commit_recon_brief,
    validate_brief,
)
from agent_stack.store.jsonio import atomic_json, atomic_text, read_json

BRIEF_JSON = "brief.json"
BRIEF_MD = "BRIEF.md"
HOLDOUT_JSON = "holdout.json"
HOLDOUT_SCHEMA = "holdout_v1"
_MAX_HOLDOUT = 32
_MAX_HOLDOUT_CMD = 2000


def brief_path(store, topic: str):
    return store.dir(topic) / BRIEF_JSON


def load_brief(store, topic: str) -> dict:
    """读任务书；不存在/损坏/形状不合法一律返回空 dict（不猜）。"""
    path = brief_path(store, topic)
    if not path.is_file():
        return {}
    try:
        data = read_json(path, None, errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（任务书读不出=没有有效合同，调用方会重建）
        return {}
    if validate_brief(data):
        return {}
    data = {k: v for k, v in data.items() if k != "holdout_commands"}
    return data


def _clean_holdout_commands(delivery) -> list[str]:
    if not isinstance(delivery, dict):
        return []
    raw = delivery.get("holdout_commands")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        cmd = str(item or "").strip()
        if cmd and len(cmd) <= _MAX_HOLDOUT_CMD and cmd not in out:
            out.append(cmd)
        if len(out) >= _MAX_HOLDOUT:
            break
    return out


def holdout_path(store, topic: str):
    return store.dir(topic) / HOLDOUT_JSON


def load_holdout(store, topic: str) -> dict:
    """读 holdout 判据（仅控制面终审用）；不存在/损坏返回空 dict。"""
    path = holdout_path(store, topic)
    if not path.is_file():
        return {}
    try:
        data = read_json(path, None, errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（holdout 读不出=没有有效判据，终审按零 holdout 处理）
        return {}
    if not isinstance(data, dict) or data.get("schema") != HOLDOUT_SCHEMA:
        return {}
    commands = _clean_holdout_commands(
        {"holdout_commands": data.get("commands")})
    quality = data.get("quality") if isinstance(
        data.get("quality"), dict) else {}
    return {"commands": commands, "sha256": str(data.get("sha256") or ""),
            "source": str(data.get("source") or ""),
            "status": str(data.get("status") or
                          ("committed" if commands else "")),
            "degraded": bool(data.get("degraded")),
            "quality": quality,
            "quality_degraded": bool(quality.get("status") == "weak"),
            "reason": str(data.get("reason") or "")}


def ensure_holdout(store, topic: str, delivery=None, *, log=None) -> dict:
    """把 intake 给定的 holdout_commands 落 topic 私有区并 hash 承诺。

    来源为用户/intake 给定（delivery.holdout_commands）；生成式
    holdout 由控制面经 commit_generated_holdout 提交同一承诺通道。
    已有承诺不改写：重提不能偷换判据（与 ensure_brief 同纪律）。
    事件账本只记 count + sha256，不记命令原文。
    """
    existing = load_holdout(store, topic)
    if existing.get("commands"):
        return existing
    raw = (delivery or {}).get("holdout_commands") if isinstance(delivery, dict) else None
    raw_items = [str(x or "").strip() for x in raw] if isinstance(raw, list) else []
    commands = _clean_holdout_commands(delivery)
    if not commands:
        return existing if existing.get("degraded") else {}
    out = _commit_holdout(store, topic, commands, source="intake", log=log)
    dropped = sum(1 for x in raw_items if x) - len(commands)
    if dropped > 0 and store.exists(topic):
        store.append_event(topic, {
            "event": "topic.holdout.trimmed",
            "count": len(commands),
            "dropped": dropped,
            "reason": "too_long_or_duplicate"})
    return out


def _commit_holdout(store, topic: str, commands: list[str], *,
                    source: str, log=None, quality=None) -> dict:
    """落 holdout 承诺（私有区 + sha256）；已有判据不改写。

    生成式降级标记（无命令）可被用户/intake 判据升级覆盖——用户判据
    更强；但已承诺的命令集（intake 或生成）永不偷换。
    """
    existing = load_holdout(store, topic)
    if existing.get("commands"):
        return existing
    from agent_stack.flow.holdout_digest import holdout_sha256
    record = {
        "schema": HOLDOUT_SCHEMA,
        "commands": commands,
        "sha256": holdout_sha256(commands),
        "source": source,
        "status": "committed",
        "degraded": False,
        "reason": "",
        "quality": quality if isinstance(quality, dict) else {},
    }
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / HOLDOUT_JSON, record, indent=2, sort_keys=True,
                trailing_newline=True)
    if store.exists(topic):
        store.append_event(topic, {
            "event": "topic.holdout.committed",
            "count": len(commands),
            "sha256": record["sha256"],
            "source": source,
            "quality_status": str(
                (record.get("quality") or {}).get("status") or ""),
        })
    if log:
        log(f"  ⬡ holdout 判据：{topic} {len(commands)} 条"
            f" sha256={record['sha256'][:12]}…（原文隔离）")
    return {"commands": commands, "sha256": record["sha256"],
            "source": source, "status": "committed",
            "degraded": False, "reason": "",
            "quality": record["quality"],
            "quality_degraded": bool(
                record["quality"].get("status") == "weak")}


def commit_generated_holdout(store, topic: str, commands, *,
                             log=None, quality=None) -> dict:
    """控制面提交生成式 holdout（独立 verify 角色产出，不经 workspace）。

    清洗不得静默丢命令：存在超长命令时显式降级（command_too_long），
    不出现"生成事件记 N 条、承诺却 0 条"的账本矛盾。
    """
    raw = [str(x or "").strip() for x in (commands or [])]
    raw = [x for x in raw if x]
    if any(len(x) > _MAX_HOLDOUT_CMD for x in raw):
        return mark_holdout_degraded(store, topic, "command_too_long")
    cleaned = _clean_holdout_commands({"holdout_commands": raw})
    if not cleaned:
        return mark_holdout_degraded(store, topic, "empty_commands")
    return _commit_holdout(store, topic, cleaned,
                           source="generated_verify", log=log,
                           quality=quality)


def _clean_holdout_text(commands) -> list[str]:
    raw = [str(x or "").strip() for x in (commands or [])]
    return [x for x in raw if x]


def _require_generated_holdout(existing: dict) -> list:
    """仲裁修正前置校验：来源必须是生成式（或旧版缺省），且有可删命令。"""
    if str(existing.get("source") or "") not in ("generated_verify", ""):
        raise ValueError("只有生成式 holdout 可以仲裁修正")
    old = list(existing.get("commands") or [])
    if not old:
        raise ValueError("没有可仲裁修正的生成式 holdout 命令")
    return old


def _validate_deletion_only(old: list, new: list) -> None:
    """新列表必须是旧命令的去重子集：不能新增、改写或重复。"""
    if any(c not in old for c in new) or len(set(new)) != len(new):
        raise ValueError("仲裁只能删除现有命令，不能新增/改写")


def _build_amended_record(existing: dict, new: list, reason: str,
                          arbitration) -> tuple[dict, dict]:
    from agent_stack.flow.holdout_digest import holdout_sha256
    kept_quality = (existing.get("quality")
                    if isinstance(existing.get("quality"), dict) else {})
    record = {
        "schema": HOLDOUT_SCHEMA,
        "commands": new,
        "sha256": holdout_sha256(new),
        "source": "generated_verify",
        "status": "committed" if new else "degraded",
        "degraded": not new,
        "reason": ("" if new
                   else str(reason or "arbitration_rejected_all")[:120]),
        "quality": kept_quality,
        "arbitration": arbitration if isinstance(arbitration, dict) else {},
    }
    return record, kept_quality


def _append_holdout_amended_event(store, topic: str, old: list, new: list,
                                 record: dict) -> None:
    if not store.exists(topic):
        return
    store.append_event(topic, {
        "event": "topic.holdout.amended",
        "removed": len(old) - len(new),
        "count": len(new),
        "sha256": record["sha256"],
        "source": "generated_verify",
        "reason": record["reason"]})


def amend_generated_holdout(store, topic: str, commands, *,
                            reason: str = "",
                            arbitration: dict | None = None) -> dict:
    """F1 仲裁后修正生成式 holdout：**只允许删除**与任务书矛盾的命令。

    这是唯一允许改写已承诺生成式判据的通道（用户/intake 判据不可改）；
    不允许新增或改写命令文本（防按产物偷换判据）。删空则落显式降级。
    落事件 ``topic.holdout.amended``（只记数量/sha/原因，不记原文）。
    """
    existing = load_holdout(store, topic)
    old = _require_generated_holdout(existing)
    new = _clean_holdout_text(commands)
    _validate_deletion_only(old, new)
    if len(new) == len(old):
        return existing
    record, kept_quality = _build_amended_record(
        existing, new, reason, arbitration)
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / HOLDOUT_JSON, record, indent=2, sort_keys=True,
                trailing_newline=True)
    _append_holdout_amended_event(store, topic, old, new, record)
    return {"commands": new, "sha256": record["sha256"],
            "source": "generated_verify", "status": record["status"],
            "degraded": not new, "reason": record["reason"],
            "quality": kept_quality,
            "quality_degraded": bool(
                kept_quality.get("status") == "weak")}


def mark_holdout_degraded(store, topic: str, reason: str) -> dict:
    """生成失败/判据不合格：显式降级落账，不编造判据、不反复重烧。

    只记原因码不记命令原文；已有承诺判据时不降级覆盖。
    """
    existing = load_holdout(store, topic)
    if existing.get("commands") or existing.get("degraded"):
        return existing
    from agent_stack.flow.holdout_digest import holdout_sha256
    record = {
        "schema": HOLDOUT_SCHEMA,
        "commands": [],
        "sha256": holdout_sha256([]),
        "source": "generated_verify",
        "status": "degraded",
        "degraded": True,
        "reason": str(reason or "generation_failed")[:120],
    }
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / HOLDOUT_JSON, record, indent=2, sort_keys=True,
                trailing_newline=True)
    if store.exists(topic):
        store.append_event(topic, {
            "event": "topic.holdout.degraded",
            "count": 0,
            "sha256": record["sha256"],
            "source": "generated_verify",
            "reason": record["reason"],
        })
    return {"commands": [], "sha256": record["sha256"],
            "source": "generated_verify", "status": "degraded",
            "degraded": True, "reason": record["reason"]}


def ensure_brief(store, topic: str, *, goal: str = "", delivery=None,
                 log=None) -> dict:
    """幂等确保任务书存在并落盘；返回任务书 dict。

    `goal` 为空时取 topic 账本里的 goal；`delivery` 为 None 时取
    topic.delivery。已有合法任务书直接返回，不重写、不追加事件。
    """
    t = store.load(topic) if store.exists(topic) else None
    if delivery is None:
        delivery = dict(t.delivery or {}) if t else {}
    ensure_holdout(store, topic, delivery, log=log)
    delivery = {k: v for k, v in dict(delivery or {}).items()
                if k != "holdout_commands"}
    existing = load_brief(store, topic)
    if existing:
        return existing
    raw = str(goal or (t.goal if t else "") or "").strip()
    if not raw:
        raise ValueError(f"任务书缺少目标：{topic}")
    brief = build_brief(raw, delivery=delivery)
    problems = validate_brief(brief)
    if problems:
        raise RuntimeError(f"任务书构建失败（{topic}）：{'; '.join(problems[:6])}")
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / BRIEF_JSON, brief, indent=2, sort_keys=True,
                trailing_newline=True)
    from agent_stack.contracts.brief import brief_to_markdown
    atomic_text(target / BRIEF_MD, brief_to_markdown(brief))
    if t is not None:
        store.append_event(topic, {
            "event": "topic.brief.created",
            "task_type": brief.get("task_type"),
            "deliverables": len(brief.get("deliverables") or []),
            "source": brief.get("source"),
        })
    if log:
        log(f"  ⬡ 任务书：{topic} 类型={brief.get('task_type')} "
            f"交付物={len(brief.get('deliverables') or [])}")
    return brief


def _brief_sha256(brief: dict) -> str:
    """任务书规范化 JSON 的 sha256（审计承诺指纹，不含命令原文）。"""
    payload = json.dumps(brief, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def freeze_provisional_brief(store, topic: str, recon_findings: dict | None = None,
                             *, log=None) -> dict:
    """把 provisional 任务书单向固化为 committed；已 committed 幂等返回。"""
    brief = load_brief(store, topic)
    if not brief:
        brief = ensure_brief(store, topic, log=log)
    if str(brief.get("contract_state") or "committed") == "committed":
        return brief
    committed = commit_recon_brief(brief, recon_findings or {})
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / BRIEF_JSON, committed, indent=2, sort_keys=True,
                trailing_newline=True)
    atomic_text(target / BRIEF_MD, brief_to_markdown(committed))
    digest = _brief_sha256(committed)
    if store.exists(topic):
        store.append_event(topic, {
            "event": "topic.brief.committed",
            "contract_state": "committed",
            "deliverables": len(committed.get("deliverables") or []),
            "success_metrics": len(committed.get("success_metrics") or []),
            "sha256": digest,
        })
    if log:
        log(f"  ⬡ 任务书固化：{topic} 交付物="
            f"{len(committed.get('deliverables') or [])} "
            f"指标={len(committed.get('success_metrics') or [])} "
            f"sha256={digest[:12]}…")
    return committed


def brief_text(store, topic: str, *, limit: int = 2200) -> str:
    """任务书提示词文本；没有任务书返回空串（读不到不编造）。"""
    brief = load_brief(store, topic)
    if not brief:
        return ""
    brief = {k: v for k, v in brief.items() if k != "holdout_commands"}
    return brief_prompt_text(brief, limit=limit)


def summary(store, topic: str) -> dict:
    """紧凑摘要；没有任务书返回空 dict。"""
    brief = load_brief(store, topic)
    return brief_summary(brief) if brief else {}


__all__ = [
    "BRIEF_JSON", "BRIEF_MD", "HOLDOUT_JSON", "HOLDOUT_SCHEMA",
    "brief_path", "load_brief", "ensure_brief", "freeze_provisional_brief",
    "brief_text", "summary",
    "holdout_path", "load_holdout", "ensure_holdout",
    "commit_generated_holdout", "mark_holdout_degraded",
    "amend_generated_holdout",
]
