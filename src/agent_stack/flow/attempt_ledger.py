"""Attempt ledger：策略校准的数据面，不是新闸门。

事件账回答“发生了什么”，attempt ledger 回答“哪种工作方式在什么任务上
以什么成本成功”。记录 append-only、字段有界；写失败不阻断交付，但返回
False 供调用方留痕。checker confidence 在此只记录，不拦截。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path

SCHEMA = "attempt_ledger_v1"
_FIELDS = (
    "arm", "unit_id", "parent_id", "task_id", "kind", "phase", "gate",
    "model", "model_family", "difficulty", "fresh_session", "shape",
    "execution_mode", "calls", "tokens_in", "tokens_out", "wall_s",
    "tool_calls", "verify_ok", "verdict", "confidence",
    "evidence_coverage", "defect_fingerprint", "adopted", "rework",
    "budget_share", "degradation", "outcome",
)


def _bounded(value):
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, float):
        # NaN/Infinity 不是合法 JSON 数：写进去账本就成了只有
        # Python 能读的方言，校准统计也会被 NaN 污染。未知写 None。
        return value if math.isfinite(value) else None
    if isinstance(value, (int, bool)) or value is None:
        return value
    return str(value)[:500]


_EXTRA_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def append_attempt(topic_dir: Path | str, row: dict) -> bool:
    try:
        topic = Path(topic_dir)
        topic.mkdir(parents=True, exist_ok=True)
        clean = {k: _bounded(row.get(k)) for k in _FIELDS if k in row}
        # 未知标量字段有界保留：新校准维度先落账、后接消费者，
        # 不能因为白名单没更新就静默丢数据。spec 只存哈希（见下），
        # schema/spec_sha256 是账本自己的键，不许调用方冒充。
        extra = 0
        for key, value in row.items():
            if extra >= 16:
                break
            if key in _FIELDS or key in ("spec", "schema", "spec_sha256"):
                continue
            if not isinstance(key, str) or not _EXTRA_KEY.match(key):
                continue
            if isinstance(value, (dict, list, tuple, set)):
                continue
            clean[key] = _bounded(value)
            extra += 1
        clean["schema"] = SCHEMA
        spec = row.get("spec")
        if spec is not None:
            material = json.dumps(spec, ensure_ascii=False, sort_keys=True,
                                  default=str)
            clean["spec_sha256"] = hashlib.sha256(material.encode()).hexdigest()
        path = topic / "attempts.jsonl"
        from agent_stack.ports import filelock as FILELOCK
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(clean, ensure_ascii=False,
                                        sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                FILELOCK.unlock(lock_fh)
        return True
    except OSError:  # noqa: swallow（账本是观测面，写失败返回 False 不阻断交付）
        return False


def read_attempts(topic_dir: Path | str) -> list[dict]:
    path = Path(topic_dir) / "attempts.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（账本不存在=尚无 attempt，不伪造记录）
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行跳过，保留其余 attempt 供校准）
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def summarize(rows: list[dict]) -> dict:
    """按 arm/gate 汇总成功率、成本与 checker 置信分桶。"""
    groups: dict[str, dict] = {}
    buckets: dict[str, dict] = {}
    for row in rows or []:
        key = str(row.get("arm") or row.get("gate") or "unknown")
        g = groups.setdefault(key, {"n": 0, "success": 0, "tokens": 0,
                                    "wall_s": 0.0, "rework": 0})
        g["n"] += 1
        success = bool(row.get("verify_ok")) or str(
            row.get("verdict") or "").lower() in {"pass", "accept"}
        g["success"] += int(success)
        g["tokens"] += int(row.get("tokens_in") or 0) + int(
            row.get("tokens_out") or 0)
        g["wall_s"] += float(row.get("wall_s") or 0)
        g["rework"] += int(bool(row.get("rework")))
        conf = row.get("confidence")
        if isinstance(conf, (int, float)):
            bucket = f"{min(9, max(0, int(float(conf) * 10))) / 10:.1f}"
            b = buckets.setdefault(bucket, {"n": 0, "success": 0})
            b["n"] += 1
            b["success"] += int(success)
    for g in groups.values():
        g["success_rate"] = round(g["success"] / g["n"], 4) if g["n"] else 0
    for b in buckets.values():
        b["success_rate"] = round(b["success"] / b["n"], 4) if b["n"] else 0
    return {"groups": groups, "confidence_buckets": buckets}


def recommend(rows: list[dict], *, min_n: int = 5) -> dict:
    """校准消费者：按 arm 比较成功率与单位成功成本，样本不足不下结论。"""
    summary = summarize(rows)
    arms = {}
    for name, g in (summary.get("groups") or {}).items():
        n = int(g.get("n") or 0)
        success = int(g.get("success") or 0)
        arms[name] = {
            "n": n, "success_rate": (success / n) if n else None,
            "tokens_per_success": (int(g.get("tokens") or 0) / success)
            if success else None,
            "enough": n >= min_n}
    eligible = {k: v for k, v in arms.items() if v["enough"]}
    best = None
    if eligible:
        best = max(eligible, key=lambda k: (
            eligible[k]["success_rate"] or 0,
            -(eligible[k]["tokens_per_success"] or 1e18)))
    return {"arms": arms, "best_arm": best,
            "note": "样本不足，只记录不推荐" if best is None else
                    "按成功率优先、单位成功成本次之"}
