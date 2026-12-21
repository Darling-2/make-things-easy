"""Attempt ledger：策略校准的数据面，不是新闸门。

事件账回答“发生了什么”，attempt ledger 回答“哪种工作方式在什么任务上
以什么成本成功”。记录 append-only、字段有界；写失败不阻断交付，但返回
False 供调用方留痕。checker confidence 在此只记录，不拦截。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

SCHEMA = "attempt_ledger_v1"
_FIELDS = (
    "arm", "unit_id", "parent_id", "task_id", "kind", "phase", "gate",
    "model", "model_family", "difficulty", "fresh_session", "shape",
    "execution_mode", "calls", "tokens_in", "tokens_out", "wall_s",
    "tool_calls", "verify_ok", "verdict", "confidence",
    "evidence_coverage", "defect_fingerprint", "adopted", "rework",
    "budget_share", "degradation", "outcome",
    # 预测 vs 实际对账行（record_kind=reconciliation）：与普通
    # attempt 行同账本、字段有界标量，汇总时排除防双计。
    "record_kind", "epoch", "candidate_hash", "children_count",
    "predicted_net", "predicted_score", "predicted_tokens",
    "predicted_calls", "actual_tokens", "rework_rounds",
    "tokens_per_success", "estimate_ratio",
)


def _bounded(value):
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:500]


def append_attempt(topic_dir: Path | str, row: dict) -> bool:
    try:
        topic = Path(topic_dir)
        topic.mkdir(parents=True, exist_ok=True)
        clean = {k: _bounded(row.get(k)) for k in _FIELDS if k in row}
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


def append_reconciliation(topic_dir: Path | str, row: dict) -> bool:
    """对账行防重复：同 unit_id+epoch 只记一行（终态/F1 重入幂等）。

    检查与追加在同一文件锁内完成，避免并发双记。返回 True=已记
    （含此前已记），False=写失败。
    """
    try:
        topic = Path(topic_dir)
        topic.mkdir(parents=True, exist_ok=True)
        path = topic / "attempts.jsonl"
        from agent_stack.ports import filelock as FILELOCK
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except OSError:  # noqa: swallow（账本不存在=首记）
                    lines = []
                for line in lines:
                    try:
                        old = json.loads(line)
                    except ValueError:  # noqa: swallow（坏行跳过继续查其余对账行，防重复不因坏行失效）
                        continue
                    if (isinstance(old, dict)
                            and old.get("record_kind") == "reconciliation"
                            and str(old.get("unit_id") or "")
                            == str(row.get("unit_id") or "")
                            and int(old.get("epoch") or 0)
                            == int(row.get("epoch") or 0)):
                        return True
                clean = {k: _bounded(row.get(k)) for k in _FIELDS
                         if k in row}
                clean["schema"] = SCHEMA
                clean["record_kind"] = "reconciliation"
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(clean, ensure_ascii=False,
                                        sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                FILELOCK.unlock(lock_fh)
        return True
    except OSError:  # noqa: swallow（账本观测面，写失败返回 False）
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
        if row.get("record_kind") == "reconciliation":
            continue  # 对账行是汇总行，计入会与 attempt 行双计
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
