"""离线 MAST 标注辅助与 judge 一致性校准。

不调用真实模型：规则只产生“待人工确认的候选模式”，最终 MAST 标签仍由人工
裁定；kappa/混淆矩阵只量化标注者或 judge 与人工金标的一致性。
"""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from agent_stack.flow.eval_paper_metrics import MAST_PATTERNS

#: 关键词仅用于生成候选；顺序按具体程度排列。命中不等于自动定级。
MAST_SUGGESTION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("1.1", ("ambiguous", "unclear", "不清楚", "歧义", "含义不明", "spec 模糊")),
    ("1.2", ("incomplete", "missing requirement", "缺需求", "不完整", "未说明", "缺少")),
    ("1.3", ("wrong specification", "non-compliant", "不符合要求", "错误需求", "违规需求")),
    ("1.4", ("unfeasible", "impossible", "环境不支持", "不可行", "无法执行", "做不到")),
    ("2.1", ("ignored instruction", "忽略指令", "未遵守", "无视要求", "没有按要求")),
    ("2.2", ("information loss", "信息丢失", "丢信息", "传递丢失", "上下文丢失")),
    ("2.3", ("not transmitted", "not passed", "未传递", "没有同步", "未告知")),
    ("2.4", ("not updated", "stale context", "上下文过期", "旧信息", "未更新")),
    ("2.5", ("out of order", "out of context", "顺序错误", "脱离上下文", "提前执行")),
    ("2.6", ("duplicate action", "conflicting action", "重复动作", "冲突动作", "互相覆盖")),
    ("3.1", ("premature termination", "提前终止", "过早结束", "未完成就结束", "提前收尾")),
    ("3.2", ("no verification", "missing verification", "未验证", "没有验收", "缺少测试")),
    ("3.3", ("weak verification", "只检查存在", "弱验证", "验证不充分", "假验证")),
    ("3.4", ("erroneous verification", "misleading verification", "错误验证", "误导性验收", "误判通过")),
)


def _record_text(record: dict) -> str:
    keys = ("what", "why", "message", "reason", "defect", "description",
            "failure_reason", "where")
    return " ".join(str(record.get(key, "")) for key in keys).lower()


def suggest_mast_patterns(record: dict) -> list[dict]:
    """返回带证据的候选 MAST 模式；状态固定 needs_human_review。"""
    text = _record_text(record)
    candidates: list[dict] = []
    for code, keywords in MAST_SUGGESTION_RULES:
        evidence = [kw for kw in keywords if kw in text]
        if not evidence:
            continue
        category, description = MAST_PATTERNS[code]
        candidates.append({
            "pattern": code,
            "category": category,
            "description": description,
            "evidence_keywords": evidence,
            "status": "needs_human_review",
        })
    return candidates


def annotate_records(records: list[dict]) -> list[dict]:
    """给离线记录追加候选字段，不覆盖人工已填的 mast_pattern。"""
    out: list[dict] = []
    for record in records:
        row = dict(record)
        if not row.get("mast_pattern"):
            row["mast_candidates"] = suggest_mast_patterns(row)
            row["mast_suggestion_status"] = (
                "candidate_only" if row["mast_candidates"] else "no_candidate")
        out.append(row)
    return out


def cohen_kappa(labels_a: list[str], labels_b: list[str]) -> dict:
    if len(labels_a) != len(labels_b):
        raise ValueError("两组标签长度必须一致")
    n = len(labels_a)
    if n == 0:
        return {"n": 0, "observed_agreement": None,
                "expected_agreement": None, "kappa": None}
    categories = sorted(set(labels_a) | set(labels_b))
    observed = sum(a == b for a, b in zip(labels_a, labels_b)) / n
    counts_a = Counter(labels_a)
    counts_b = Counter(labels_b)
    expected = sum(
        counts_a[c] * counts_b[c] / (n * n) for c in categories)
    if abs(1 - expected) < 1e-12:
        kappa = 1.0 if observed == 1.0 else 0.0
    else:
        kappa = (observed - expected) / (1 - expected)
    return {
        "n": n,
        "observed_agreement": round(observed, 6),
        "expected_agreement": round(expected, 6),
        "kappa": round(kappa, 6),
        "categories": categories,
    }


def confusion_matrix(reference: list[str], predicted: list[str]) -> dict:
    categories = sorted(set(reference) | set(predicted))
    matrix = {actual: {pred: 0 for pred in categories}
              for actual in categories}
    for actual, pred in zip(reference, predicted):
        matrix[actual][pred] += 1
    per_pattern: dict[str, dict[str, float]] = {}
    for label in categories:
        tp = matrix[label][label]
        fp = sum(matrix[actual][label] for actual in categories
                 if actual != label)
        fn = sum(matrix[label][pred] for pred in categories
                 if pred != label)
        precision = tp / (tp + fp) if tp + fp else None
        recall = tp / (tp + fn) if tp + fn else None
        per_pattern[label] = {
            "tp": tp, "fp": fp, "fn": fn,
            "precision": round(precision, 6) if precision is not None else None,
            "recall": round(recall, 6) if recall is not None else None,
        }
    return {"categories": categories, "matrix": matrix,
            "per_pattern": per_pattern}


def calibrate_judge(records: list[dict], *,
                   human_key: str = "human_pattern",
                   judge_key: str = "judge_pattern") -> dict:
    """judge 标签 vs 人工 MAST 金标；也可用于两个标注者。"""
    pairs = [(str(r.get(human_key) or "").strip(),
              str(r.get(judge_key) or "").strip())
             for r in records
             if str(r.get(human_key) or "").strip()
             and str(r.get(judge_key) or "").strip()]
    if not pairs:
        return {"n": 0, "kappa": None, "confusion": None,
                "warning": "没有同时含人工/ judge 标签的记录"}
    human = [a for a, _b in pairs]
    judge = [b for _a, b in pairs]
    agreement = cohen_kappa(human, judge)
    confusion = confusion_matrix(human, judge)
    return {
        "n": len(pairs),
        "agreement": agreement,
        "kappa": agreement["kappa"],
        "confusion": confusion,
    }


def read_annotation_csv(path: str | Path) -> list[dict]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def write_json(payload: dict, path: str | Path) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
