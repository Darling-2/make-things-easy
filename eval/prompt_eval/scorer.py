#!/usr/bin/env python3
"""prompt-eval —— 角色提示词 / Checker 输出质量的离线评测器。

它做什么
--------
拿一份 golden 案例集（本目录的 `cases.json`）：每条案例给一段闸门
材料、一段模型返回（response）和一份期望标注。评测器用**当前仓库自己的
解析与归一逻辑**跑这些 response，算出可量化指标：

  · json_valid_rate          —— 模型输出能不能被解析成 JSON
  · verdict_agreement        —— 归一后的裁决与期望一致率
  · gate_decision_agreement  —— **经过生产降级规则之后**的放行判定是否正确
                                （"自称 accept 但列了 blocker" 这类自相矛盾）
  · defect_recall            —— 必须发现的缺陷命中率
  · false_positive_rate      —— 不该报的缺陷误报率
  · field_coverage           —— 期望字段（confidence/evidence_coverage/
                                complete/route_to…）在返回里出现的比例
  · path_anchor_rate         —— 缺陷引用的文件路径是否真在材料里（防伪造引用）
  · line_unverifiable_rate   —— 引用了 path:line 但材料里看不到该行号的占比
                                （**可疑信号，不是证据**：离线拿不到快照正文）
  · route_to_valid_rate      —— route_to 是否落在合法角色集合内
  · evidence_coverage_mean   —— 返回里自报 evidence_coverage 的均值
  另有逐行诊断位：unresolved_ok / anchors_ok / minor_not_blocking_ok /
  scores_below_threshold_ok / evidence_coverage_within_cap。

它不做什么
----------
不调模型、不改路由、不读运行态、不写仓库。live 回放见 replay.py --live。

口径说明
--------
· "gate_decision" 用的是 flow.quad_verdict_rules 里的生产降级规则
  （自相矛盾降级 + 分数阈值），所以量的是**闸门真实会怎么判**，不是模型原话。
· 分数阈值：常态 0.5，单家族降级 0.75（见 flow/quad_runner.py::_check_policy）。
  评测器默认按常态 0.5 计算；--degraded 切到 0.75。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

def _repo_root() -> Path:
    """向上找仓库根（有 pyproject.toml 的那一层）。

    写死 parents[N] 的话，同一份脚本换个目录（eval/prompt_eval/ 与
    docs/research/<方向>/eval/）就跑不起来——评测装置要能被复制到任何位置。
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return here.parents[2]


ROOT = _repo_root()
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agent_stack.core.jsonx import find_json_object  # noqa: E402

try:
    from agent_stack.ops import checker as GATE
except Exception as exc:  # noqa: BLE001  # 导入失败要看得见，不能静默降级
    sys.stderr.write(
        "无法导入 agent_stack.ops.checker（%s: %s）。\n"
        "请在仓库根目录或已安装包的环境下运行本脚本。\n"
        % (type(exc).__name__, exc))
    raise SystemExit(2)

try:
    from agent_stack.flow import quad_verdict_rules as QVR
except Exception:  # noqa: BLE001  # noqa: swallow（流程层不可导入时只做词法判定）
    QVR = None

#: 生产版的引用可定位性判定（ops/checker.py::defect_anchors）。
#: 补丁之前没有这个 API，评测器自带一份同口径实现，两边指标可比。
_ANCHOR_API = getattr(GATE, "defect_anchors", None)

try:
    from agent_stack.agents import checker as ACHECK
except Exception:  # noqa: BLE001  # noqa: swallow（agents 层依赖重时只做词法判定）
    ACHECK = None

HERE = Path(__file__).resolve().parent
DEFAULT_CASES = HERE / "cases.json"

#: 常态阈值（单家族降级时整体抬到 0.75）。
THRESHOLDS = {"confidence": 0.5, "evidence_coverage": 0.5}
DEGRADED_THRESHOLDS = {"confidence": 0.75, "evidence_coverage": 0.75}

#: 期望出现的字段（合同字段覆盖率用）。
EXPECTED_FIELDS = ("confidence", "evidence_coverage", "complete", "route_to")

_LINE_RE = re.compile(r"^(?P<path>[^:\s]+?)(?::(?P<line>\d+))?$")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def parse_response(text: str) -> tuple[dict | None, str]:
    """模型原文 → (dict 或 None, 失败原因)。判定口径与 core.jsonx 一致。"""
    raw = find_json_object(str(text or ""))
    if not raw:
        return None, "no_json_object"
    try:
        obj = json.loads(raw)
    except Exception as exc:  # noqa: BLE001  # 坏 JSON 是被测行为，记原因即可
        return None, "bad_json:%s" % type(exc).__name__
    if not isinstance(obj, dict):
        return None, "not_an_object"
    return obj, ""


def cited_path(where: str) -> str:
    """从 'path:line' / 'path:12-20' / 'path' 里取文件路径。"""
    text = str(where or "").strip().strip("`\"'")
    if not text:
        return ""
    text = text.split("（")[0].split("(")[0].strip()
    m = re.match(r"^(?P<path>.+?)(?::\d+(?:[-:]\d+)?|#L\d+)$", text)
    if m:
        return m.group("path").strip()
    if "/" in text or "." in text:
        return text
    return ""


def path_in_material(path: str, material: str) -> bool:
    """文件路径是否在材料里出现过（离线可判定的那一半）。"""
    p = str(path or "").strip()
    if not p:
        return False
    hay = str(material or "")
    return p in hay


def line_visible(where: str, material: str) -> bool:
    """'path:line' 是否在材料里以原样出现过（能看到该行的强证据）。"""
    text = str(where or "").strip()
    if not text or ":" not in text:
        return False
    return text in str(material or "")


def match_defect(defect: dict, want: dict) -> bool:
    """缺陷是否命中期望项：label 由调用方映射到 category/where_hint。"""
    where = _norm(defect.get("where"))
    what = _norm(defect.get("what"))
    hint = _norm(want.get("where_hint"))
    if hint:
        if hint not in where and hint not in what:
            return False
    cat = _norm(want.get("category"))
    if cat and _norm(defect.get("category")) != cat:
        return False
    return True


def classify_gate(verdict: dict, *, degraded: bool = False,
                  thresholds: dict | None = None) -> tuple[str, bool]:
    """模拟生产闸门：先归一，再套生产降级规则，返回 (是否放行, 是否 infra)。"""
    v = GATE.normalize(dict(verdict or {}))
    kind = GATE.classify(v)
    passed = kind == "pass"
    if QVR is not None:
        thr = thresholds or (DEGRADED_THRESHOLDS if degraded else THRESHOLDS)
        v, passed = QVR._downgrade_inconsistent_pass(v, passed)
        v, passed = QVR._downgrade_low_scores(
            v, passed, family_degraded=degraded,
            confidence_threshold=thr["confidence"],
            evidence_threshold=thr["evidence_coverage"])
    return (bool(passed), kind == "infra")


def _base_row(case: dict) -> dict:
    return {"id": case.get("id"), "role": case.get("role"),
            "gate": case.get("gate"), "kind": case.get("kind"),
            "defect_modes": list(case.get("defect_modes") or [])}


def _mark_invalid(row: dict) -> dict:
    row.update({
        "verdict_match": False, "gate_decision_correct": False,
        "defect_recall": 0.0, "false_positive": False,
        "field_coverage": 0.0, "path_anchor_rate": None,
        "line_unverifiable_rate": None,
    })
    return row


def _score_verdict(row: dict, obj: dict, expected: dict,
                   degraded: bool) -> dict:
    verdict = GATE.normalize(dict(obj))
    kind = GATE.classify(verdict)
    row["verdict_kind"] = kind
    want_accept = bool(expected.get("verdict_accept"))
    row["verdict_match"] = (kind == "pass") == want_accept
    passed, infra = classify_gate(obj, degraded=degraded)
    row["gate_passed"] = passed
    row["gate_infra"] = infra
    row["gate_decision_correct"] = (passed == want_accept)
    return verdict


def _any_match(defects: list[dict], want: dict) -> bool:
    return any(match_defect(d, want) for d in defects)


def _score_defects(row: dict, defects: list[dict], expected: dict) -> None:
    must = expected.get("must_find") or []
    found = [w for w in must if _any_match(defects, w)]
    row["defect_recall"] = (len(found) / len(must)) if must else 1.0
    row["missed_defects"] = [w.get("label") for w in must if w not in found]
    forbidden = expected.get("must_not_find") or []
    row["false_positive"] = any(_any_match(defects, w) for w in forbidden)


def _score_anchors(row: dict, verdict: dict, defects: list[dict],
                   material: str) -> None:
    paths = [p for p in (cited_path(d.get("where")) for d in defects) if p]
    if _ANCHOR_API is not None:
        unanchored = _ANCHOR_API(material, verdict)
        row["unanchored_defects"] = [u.get("where") for u in unanchored]
        row["anchor_api"] = True
    else:
        row["unanchored_defects"] = []
        row["anchor_api"] = False
    if paths:
        ok = sum(1 for p in paths if path_in_material(p, material))
        row["path_anchor_rate"] = round(ok / len(paths), 4)
    else:
        row["path_anchor_rate"] = None


def _score_lines(row: dict, defects: list[dict], material: str) -> None:
    cites = [str(d.get("where") or "") for d in defects
             if ":" in str(d.get("where") or "")]
    if cites:
        vis = sum(1 for c in cites if line_visible(c, material))
        row["line_unverifiable_rate"] = round(1 - vis / len(cites), 4)
    else:
        row["line_unverifiable_rate"] = None


def _score_fields(row: dict, obj: dict) -> None:
    present = [f for f in EXPECTED_FIELDS if f in obj]
    row["field_coverage"] = round(len(present) / len(EXPECTED_FIELDS), 4)
    row["missing_fields"] = [f for f in EXPECTED_FIELDS if f not in obj]


def _score_scores(row: dict, obj: dict, expected: dict,
                  degraded: bool) -> None:
    scores = {}
    for key in ("confidence", "evidence_coverage"):
        value = obj.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            scores[key] = float(value)
    row["scores"] = scores
    thr = DEGRADED_THRESHOLDS if degraded else THRESHOLDS
    want_below = expected.get("scores_below_threshold") or []
    row["scores_below_threshold_ok"] = all(
        scores.get(k) is not None and scores[k] < thr[k] for k in want_below)
    ec = scores.get("evidence_coverage")
    row["evidence_coverage_score"] = ec
    cap = expected.get("evidence_coverage_max")
    row["evidence_coverage_within_cap"] = (ec is not None and ec <= cap) \
        if cap is not None else None


def _score_expected_anchors(row: dict, expected: dict, material: str) -> None:
    want_res = expected.get("anchors_must_resolve") or []
    want_not = expected.get("anchors_must_not_resolve") or []
    row["anchors_ok"] = None
    if want_res or want_not:
        ok = all(path_in_material(cited_path(ref), material) for ref in want_res)
        ok = ok and not any(path_in_material(cited_path(ref), material)
                            for ref in want_not)
        row["anchors_ok"] = bool(ok)


def _score_route(row: dict, obj: dict, expected: dict) -> None:
    route = str(obj.get("route_to") or "").strip().lower()
    row["route_to"] = route
    row["route_to_valid"] = (route == "" or route in GATE._ROUTES)
    row["route_to_valid_ok"] = (
        bool(row["route_to_valid"])
        if expected.get("expect_route_to_valid") else None)


def _score_unresolved(row: dict, verdict: dict, expected: dict) -> None:
    """看**归一后**的 unresolved：生产 normalize 会兜底把字符串包成列表；
    未兜底时字符串会被 to_verdict 拆成字符（口径缺陷）。"""
    row["unresolved_is_list"] = isinstance(verdict.get("unresolved"), list)
    row["unresolved_ok"] = (
        bool(row["unresolved_is_list"])
        if expected.get("expect_unresolved_list") else None)


def _is_blocking_defect(defect: dict) -> bool:
    severity = str(defect.get("severity") or "").lower()
    where = str(defect.get("where") or "").strip()
    fix = str(defect.get("fix") or "").strip()
    return severity != "minor" and bool(where) and bool(fix)


def _score_minor(row: dict, defects: list[dict], expected: dict) -> None:
    row["minor_not_blocking_ok"] = None
    if not expected.get("expect_minor_not_blocking"):
        return
    row["minor_not_blocking_ok"] = not any(
        _is_blocking_defect(d) for d in defects)


def score_case(case: dict, *, degraded: bool = False) -> dict:
    """单条案例 → 指标明细。"""
    row = _base_row(case)
    expected = case.get("expected") or {}
    material = str(case.get("material") or "")
    obj, err = parse_response(case.get("response"))
    row["json_valid"] = obj is not None
    row["json_error"] = err
    if obj is None:
        return _mark_invalid(row)

    verdict = _score_verdict(row, obj, expected, degraded)
    defects = [d for d in (verdict.get("defects") or []) if isinstance(d, dict)]
    row["defect_count"] = len(defects)
    _score_defects(row, defects, expected)
    _score_anchors(row, verdict, defects, material)
    _score_lines(row, defects, material)
    _score_fields(row, obj)
    _score_scores(row, obj, expected, degraded)
    _score_expected_anchors(row, expected, material)
    _score_route(row, obj, expected)
    _score_unresolved(row, verdict, expected)
    _score_minor(row, defects, expected)
    return row


def case_flags(row: dict) -> list[str]:
    """单条案例的失败诊断标记（空列表 = 该案例通过全部期望）。"""
    flags: list[str] = []
    if not row.get("json_valid"):
        flags.append("JSON_INVALID")
    if not row.get("verdict_match"):
        flags.append("VERDICT_MISMATCH")
    if not row.get("gate_decision_correct"):
        flags.append("GATE_DECISION_WRONG")
    if row.get("missed_defects"):
        flags.append("MISSED:" + ",".join(row["missed_defects"]))
    if row.get("false_positive"):
        flags.append("FALSE_POSITIVE")
    if row.get("anchors_ok") is False:
        flags.append("ANCHOR_MISMATCH")
    if row.get("route_to_valid") is False:
        flags.append("ROUTE_TO_INVALID")
    if row.get("unresolved_ok") is False:
        flags.append("UNRESOLVED_NOT_LIST")
    if row.get("minor_not_blocking_ok") is False:
        flags.append("MINOR_AS_BLOCKER")
    if row.get("scores_below_threshold_ok") is False:
        flags.append("SCORES_ABOVE_THRESHOLD")
    if row.get("evidence_coverage_within_cap") is False:
        flags.append("COVERAGE_TOO_HIGH")
    return flags


def aggregate(rows: list[dict]) -> dict:
    """汇总成一张可比的指标表。"""
    n = len(rows) or 1

    def _avg(key: str) -> float:
        vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    anchors = [r["path_anchor_rate"] for r in rows
               if isinstance(r.get("path_anchor_rate"), (int, float))]
    lines = [r["line_unverifiable_rate"] for r in rows
             if isinstance(r.get("line_unverifiable_rate"), (int, float))]
    return {
        "cases": len(rows),
        "json_valid_rate": round(
            sum(1 for r in rows if r.get("json_valid")) / n, 4),
        "verdict_agreement": _avg("verdict_match"),
        "gate_decision_agreement": _avg("gate_decision_correct"),
        "defect_recall": _avg("defect_recall"),
        "false_positive_rate": round(
            sum(1 for r in rows if r.get("false_positive")) / n, 4),
        "field_coverage": _avg("field_coverage"),
        "path_anchor_rate": round(sum(anchors) / len(anchors), 4) if anchors else None,
        "line_unverifiable_rate": round(sum(lines) / len(lines), 4) if lines else None,
        "route_to_valid_rate": round(
            sum(1 for r in rows if r.get("route_to_valid")) / n, 4),
        "evidence_coverage_mean": _avg("evidence_coverage_score"),
    }


def load_cases(path: Path) -> list[dict]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    return list(doc.get("cases") or [])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="prompt-eval 离线评测器")
    ap.add_argument("--cases", default=str(DEFAULT_CASES))
    ap.add_argument("--json", default="", help="把明细写到文件")
    ap.add_argument("--degraded", action="store_true",
                    help="按单家族降级口径（阈值 0.75）计算")
    ap.add_argument("--only", default="", help="只跑 id 含该子串的案例")
    args = ap.parse_args(argv)

    cases = load_cases(Path(args.cases))
    if args.only:
        cases = [c for c in cases if args.only in str(c.get("id") or "")]
    rows = [score_case(c, degraded=args.degraded) for c in cases]
    summary = aggregate(rows)
    for row in rows:
        flags = case_flags(row)
        print("%-32s %-9s %-8s %s" % (row["id"], row["role"], row["gate"],
                                      " ".join(flags) if flags else "ok"))
    print("\n== 汇总 ==")
    for key in sorted(summary):
        print("%-28s %s" % (key, summary[key]))
    if args.json:
        Path(args.json).write_text(
            json.dumps({"summary": summary, "rows": rows},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
