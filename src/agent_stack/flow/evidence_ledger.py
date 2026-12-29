"""Explorer/planner 证据账本：分解决策的证据闭环（纯函数）。

此前 explorer 报告、planner 调查回读、接地耦合图都是 prompt 里
的一次性文本：拆分到底引用了哪条证据、哪条子目标无证据支撑、
证据质量如何，决策账本里查不到，事后对账也无从归因。本模块
把证据结构化为带 id 的条目（来源/引用/置信/哈希），C4 决策
逐 child 引用 evidence_refs：

- 显式引用未知 id = 伪造证据，确定性拒绝；
- 未引用但写集与证据路径重叠 = 程序推断映射（标 inferred，
  不冒充 planner 主动引用）；
- 两者皆无 = unbacked 显式标注进决策账本并压计划评分，
  不硬拦（证据不足时拆分仍可由 checker 语义把关，但不再
  静默当作有据）。

置信度是来源口径的确定性初值（文件摘录/工件清单 > 搜索命中
> 耦合图推断），未校准；只用于相对质量比较与对账分组。
"""
from __future__ import annotations

import hashlib
import json

SCHEMA = "evidence_ledger_v1"
MAX_ENTRIES = 64
# 来源置信初值（未校准）：直接读到的文件/工件最可信，
# 搜索命中次之，图推断最弱，explorer 自述居中。
SOURCE_CONFIDENCE = {
    "investigation_excerpt": 0.95,
    "explorer_artifact": 0.9,
    "aggregation_report": 0.85,
    "investigation_search": 0.8,
    "grounded_hub": 0.7,
    "grounded_graph": 0.65,
}


def _entry_id(source: str, ref: str, digest: str) -> str:
    raw = f"{source}|{ref}|{digest}".encode("utf-8")
    return "ev-" + hashlib.sha256(raw).hexdigest()[:10]


def make_entry(source: str, ref: str, *, detail: str = "",
               digest: str = "", confidence: float | None = None) -> dict:
    ref = str(ref or "").strip()
    digest = str(digest or "")
    if not digest:
        digest = hashlib.sha256(
            f"{source}|{ref}|{detail}".encode("utf-8")).hexdigest()[:16]
    conf = (SOURCE_CONFIDENCE.get(source, 0.5)
            if confidence is None else confidence)
    return {
        "id": _entry_id(source, ref, digest),
        "source": source,
        "ref": ref,
        "detail": str(detail or "")[:240],
        "sha256": digest,
        "confidence": round(max(0.0, min(1.0, float(conf))), 4),
    }


def dedupe(entries: list) -> list[dict]:
    seen: dict[str, dict] = {}
    for entry in entries or []:
        if isinstance(entry, dict) and entry.get("id"):
            seen.setdefault(str(entry["id"]), entry)
    return list(seen.values())[:MAX_ENTRIES]


def entries_from_aggregation(evidence: dict, report_text: str = "") -> list[dict]:
    """phase3 evidence.json manifest + report → explorer 证据条目。"""
    out: list[dict] = []
    manifest = (evidence or {}).get("manifest") or []
    for row in manifest:
        if not isinstance(row, dict):
            continue
        path = str(row.get("path") or "").strip()
        if not path:
            continue
        out.append(make_entry(
            "explorer_artifact", path,
            detail=f"bytes={row.get('bytes', '')}",
            digest=str(row.get("sha256") or "")))
    if str(report_text or "").strip():
        out.append(make_entry(
            "aggregation_report", "phase3_aggregated/report.md",
            detail=f"chars={len(report_text)}",
            digest=hashlib.sha256(
                report_text.encode("utf-8")).hexdigest()[:16]))
    return dedupe(out)


def entries_from_grounded(grounded_evidence: dict) -> list[dict]:
    """接地耦合图 → 证据条目（hub 逐条 + 图总览一条）。"""
    ev = grounded_evidence or {}
    out: list[dict] = []
    for hub in ev.get("hubs") or []:
        if isinstance(hub, dict) and hub.get("path"):
            out.append(make_entry(
                "grounded_hub", str(hub["path"]),
                detail=f"dependents={hub.get('dependents', '')}"))
    if ev.get("import_edges") or ev.get("total_files"):
        out.append(make_entry(
            "grounded_graph", "workspace",
            detail=(f"files={ev.get('total_files', 0)} "
                    f"import_edges={ev.get('import_edges', 0)} "
                    f"basis={ev.get('coupling_basis', '')}")))
    return dedupe(out)


def entries_from_investigation(requests: list, findings: str) -> list[dict]:
    """planner 调查回读 → 条目（摘录/搜索分开计置信）。"""
    digest = hashlib.sha256(
        str(findings or "").encode("utf-8")).hexdigest()[:16]
    out: list[dict] = []
    for req in requests or []:
        if not isinstance(req, dict):
            continue
        if req.get("path"):
            out.append(make_entry(
                "investigation_excerpt", str(req["path"]),
                detail=str(req.get("why") or "")[:160], digest=digest))
        elif req.get("search"):
            out.append(make_entry(
                "investigation_search", f"search:{req['search']}",
                detail=str(req.get("why") or "")[:160], digest=digest))
    return dedupe(out)


def _child_paths(child: dict) -> list[str]:
    paths: list[str] = []
    for key in ("write_set", "read_set"):
        raw = child.get(key)
        if isinstance(raw, list):
            paths += [str(x).replace("\\", "/").strip("/")
                      for x in raw if str(x).strip()]
    return paths


def _overlaps(prefix: str, path: str) -> bool:
    return path == prefix or path.startswith(prefix + "/") \
        or prefix.startswith(path + "/")


def _evidence_matches(by_id: dict[str, dict], child: dict) -> list[str]:
    paths = _child_paths(child)
    return [eid for eid, entry in by_id.items()
            if entry.get("source") in {
                "investigation_excerpt", "explorer_artifact",
                "grounded_hub"}
            and any(_overlaps(p, str(entry.get("ref") or ""))
                    for p in paths)]


def _annotate_child(child: dict, by_id: dict[str, dict],
                    problems: list[str]) -> tuple[list[str], str]:
    name = str(child.get("name") or child.get("goal") or "?")[:40]
    raw_refs = child.get("evidence_refs")
    refs = [str(r).strip() for r in raw_refs
            if str(r).strip()] if isinstance(raw_refs, list) else []
    unknown = [r for r in refs if r not in by_id]
    if unknown:
        problems.append(
            f"子目标 {name} 引用未知证据 id {unknown[:3]}"
            "（伪造/过期证据引用，拒绝）")
    refs = [r for r in refs if r in by_id]
    status = "backed" if refs else ""
    if not refs:
        hits = _evidence_matches(by_id, child)
        if hits:
            refs, status = sorted(hits)[:4], "inferred"
    if not status:
        status = "unbacked"
    child["evidence_refs"] = refs
    child["evidence_status"] = status
    return refs, status


def _annotate_summary(children: list, by_id: dict[str, dict],
                      cited: set[str], confidences: list[float],
                      backed: int, inferred: int,
                      unbacked: int) -> dict:
    total = backed + inferred + unbacked
    return {
        "schema": SCHEMA,
        "entries": [by_id[k] for k in sorted(by_id)],
        "entry_count": len(by_id),
        "cited_count": len(cited),
        "children": total,
        "backed": backed,
        "inferred": inferred,
        "unbacked": unbacked,
        # 覆盖率：显式引用全权重，推断半权重（程序映射弱于主动引用）
        "coverage": round((backed + 0.5 * inferred) / total, 4)
        if total else 0.0,
        "mean_confidence": round(
            sum(confidences) / len(confidences), 4) if confidences else 0.0,
        "sources": sorted({str(e.get("source") or "")
                           for e in by_id.values()}),
        "unbacked_children": [
            str(c.get("name") or c.get("goal") or "")[:40]
            for c in (children or [])
            if isinstance(c, dict)
            and c.get("evidence_status") == "unbacked"],
    }


def annotate_children(children: list, entries: list) -> tuple[list, dict]:
    """逐 child 校验/推断证据引用，返回 (problems, 账本摘要)。

    原地给每个 child 写 evidence_refs（校验后）/evidence_status
    （backed|inferred|unbacked）。未知显式引用进 problems。
    """
    by_id = {str(e["id"]): e for e in dedupe(entries)}
    problems: list[str] = []
    backed = inferred = unbacked = 0
    cited: set[str] = set()
    confidences: list[float] = []
    for child in children or []:
        if not isinstance(child, dict):
            continue
        refs, status = _annotate_child(child, by_id, problems)
        cited.update(refs)
        confidences += [float(by_id[r].get("confidence") or 0)
                        for r in refs]
        if status == "backed":
            backed += 1
        elif status == "inferred":
            inferred += 1
        else:
            unbacked += 1
    summary = _annotate_summary(children, by_id, cited, confidences,
                                backed, inferred, unbacked)
    return problems, summary


def ledger_text(entries: list, *, limit: int = 2400) -> str:
    """给 planner 的证据 id 清单（有界，不塞正文）。"""
    rows = [{"id": e["id"], "source": e.get("source"),
             "ref": e.get("ref"), "confidence": e.get("confidence")}
            for e in dedupe(entries)]
    if not rows:
        return ""
    text = json.dumps(rows, ensure_ascii=False, sort_keys=True)
    while len(text) > limit and len(rows) > 4:
        rows = rows[:len(rows) // 2]
        text = json.dumps(rows, ensure_ascii=False, sort_keys=True)
    return ("【证据账本】拆分时每 child 用 evidence_refs 引用下列 id "
            "（只能引用给出的 id，伪造会被拒绝；无证据支撑的子目标"
            "会被显式标注 unbacked）：" + text + "\n")
