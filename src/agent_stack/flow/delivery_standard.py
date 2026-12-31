"""交付标准：确定性评分卡 + 统一结果卡（RESULT.md）。

为什么需要它
------------
"模型说做完了"不是证据，"报告写得漂亮"也不是。交付要成为可审计的
标准件，需要三件事同时成立：

1. **交付物真实存在且可校验**：evidence.json 的 manifest 每一项都有
   sha256/bytes，且与磁盘上的聚合快照逐字节一致。
2. **报告结构标准化**：汇总报告必须包含 结论 / 交付物 / 验证 / 限制
   四节；限制不能为空——诚实交付是标准的一部分。
3. **可复现的验收信号**：有运行级验收输出（phase2 Verify Output 或
   task_runs 里 verify_ok=true），不以自述代替。

评分卡（delivery_scorecard_v1）在根 F1 前由控制面计算，写进 F1 材料
与证据；用户在 ``agent-stack result <topic>`` 与交付包 ``RESULT.md``
里看到的是同一份结论。判不了 ≠ 正常：没有真实聚合证据时状态是
``not_evaluated``，不冒充 ready。

本模块只读账本/文件（evaluate/result_card），写盘只有 save_scorecard。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from agent_stack.contracts.brief import brief_summary, validate_brief
from agent_stack.flow import task_brief as TB
from agent_stack.store.jsonio import atomic_json, read_json

SCORECARD_JSON = "delivery_scorecard.json"
SCORECARD_SCHEMA = "delivery_scorecard_v1"
RESULT_MD = "RESULT.md"
RESULT_SCHEMA = "delivery_result_v1"

#: 报告标准四节 → 标题别名（大小写不敏感；中文按包含匹配）。
SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "conclusion": ("结论", "总结", "摘要", "summary", "conclusion"),
    "deliverables": ("交付物", "产物", "变更", "deliverables", "files",
                     "changes"),
    "verification": ("验证", "验收", "verification", "evidence"),
    "limitations": ("限制", "已知限制", "风险", "limitations", "known issues"),
}
SECTION_LABELS = {
    "conclusion": "结论",
    "deliverables": "交付物",
    "verification": "验证",
    "limitations": "限制",
}

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_H1_RE = re.compile(r"^#\s+")
_H2_RE = re.compile(r"^##\s+(.*)$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _text(value, limit: int = 0) -> str:
    body = str(value or "").strip()
    if limit > 0 and len(body) > limit:
        return body[: max(0, limit - 16)] + "…（已截断）"
    return body


def _clean_heading(raw: str) -> str:
    return re.sub(r"[`*_#]", "", str(raw or "")).strip()


def parse_sections(text: str) -> dict[str, str]:
    """按二级标题抽取报告的标准四节内容（缺失的节不出现在结果里）。"""
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in str(text or "").splitlines():
        if _H1_RE.match(line) and not _H2_RE.match(line):
            current = None
            continue
        m = _H2_RE.match(line)
        if m:
            heading = _clean_heading(m.group(1)).lower()
            current = None
            for key, aliases in SECTION_ALIASES.items():
                if any(a.lower() in heading for a in aliases):
                    current = key
                    out.setdefault(key, [])
                    break
            continue
        if current is not None:
            out[current].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def _check(cid: str, title: str, ok: bool, detail: str = "", *,
           required: bool = True, applicable: bool = True) -> dict:
    return {
        "id": cid, "title": title, "ok": bool(ok), "detail": _text(detail, 400),
        "required": bool(required), "applicable": bool(applicable),
    }


def _safe_agg_file(agg: Path, rel: str) -> Path | None:
    """manifest 里的相对路径 → agg 内真实文件；越界/符号链接返回 None。"""
    raw = str(rel or "").strip()
    if not raw or raw.startswith(("/", "\\")) or ".." in raw:
        return None
    if re.match(r"^[A-Za-z]:", raw):
        return None
    target = agg / raw
    try:
        if target.is_symlink():
            return None
        resolved = target.resolve()
        root = agg.resolve()
        if not resolved.is_relative_to(root):
            return None
        if not target.is_file():
            return None
        return target
    except OSError:
        return None


def _brief_check(store, topic: str) -> dict:
    brief = TB.load_brief(store, topic)
    brief_problems = validate_brief(brief) if brief else ["brief.missing"]
    return _check(
        "brief", "任务书完整（目标/交付物/验收标准/rubric/DoD）",
        bool(brief) and not brief_problems,
        "；".join(brief_problems[:3]) if brief_problems else
        f"类型={brief.get('task_type')} 交付物={len(brief.get('deliverables') or [])}")


def _report_checks(agg: Path) -> list[dict]:
    report_path = agg / "report.md"
    report = ""
    try:
        report = report_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        report = ""
    checks = [_check("report", "汇总报告存在且非空", bool(report.strip()),
                     f"{len(report)} 字符" if report.strip()
                     else "缺少 report.md")]
    sections = parse_sections(report)
    missing_sections = [SECTION_LABELS[k] for k in SECTION_LABELS
                        if not _text(sections.get(k))]
    checks.append(_check(
        "report_sections", "报告含标准四节（结论/交付物/验证/限制）",
        not missing_sections,
        ("缺少：" + "、".join(missing_sections)) if missing_sections
        else "四节齐全"))
    return checks


def _load_evidence(agg: Path):
    evidence_path = agg / "evidence.json"
    try:
        return json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _evidence_check(evidence) -> dict:
    evidence_ok = (isinstance(evidence, dict)
                   and isinstance(evidence.get("manifest"), list)
                   and isinstance(evidence.get("scope"), dict))
    return _check(
        "evidence", "聚合证据完整（scope + manifest）", evidence_ok,
        "evidence.json 可读" if evidence_ok else "evidence.json 缺失或形状不合法")


def _artifact_row_problem(row, agg: Path, index: int) -> tuple[str | None, bool]:
    """校验单个 manifest 行。

    返回 ``(问题描述或 None, 是否已成功读到字节并完成比对)``；
    第二个标志为 False 表示该行在读取前就被跳过（与旧循环的 continue 对齐，
    不计入 6 条上限的截断检查）。
    """
    if not isinstance(row, dict):
        return f"manifest[{index}] 不是对象", False
    rel = str(row.get("path") or "")
    sha = str(row.get("sha256") or "")
    size = row.get("bytes")
    if not rel:
        return f"manifest[{index}] 缺 path", False
    if not _SHA_RE.match(sha):
        return f"{rel} 缺合法 sha256", False
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return f"{rel} bytes 不合法", False
    # 与 agg 保留名同名的交付物快照在 _snapshot/ 下（manifest.snapshot）。
    target = _safe_agg_file(agg, str(row.get("snapshot") or rel))
    if target is None:
        return f"{rel} 在聚合快照中不存在或路径越界", False
    try:
        data = target.read_bytes()
    except OSError as exc:
        return f"{rel} 读取失败：{type(exc).__name__}", False
    if len(data) != size:
        return f"{rel} 字节数与 manifest 不一致", True
    if hashlib.sha256(data).hexdigest() != sha:
        return f"{rel} sha256 与 manifest 不一致", True
    return None, True


def _artifact_check(agg: Path, evidence) -> dict:
    manifest = evidence.get("manifest") if isinstance(evidence, dict) else None
    manifest = manifest if isinstance(manifest, list) else []
    artifact_problems: list[str] = []
    if not manifest:
        artifact_problems.append("manifest 为空（没有任何可校验产物）")
    for i, row in enumerate(manifest[:200]):
        problem, checked = _artifact_row_problem(row, agg, i)
        if problem:
            artifact_problems.append(problem)
        if checked and len(artifact_problems) >= 6:
            break
    return _check(
        "artifacts", "交付物已落盘且逐字节可校验", not artifact_problems,
        "；".join(artifact_problems[:4]) if artifact_problems
        else f"{len(manifest)} 个产物 sha256 校验通过")


def _phase2_verify_text(phase2) -> str:
    """从 phase2 全文中截取 ## Verify Output 段（到 ## Diff 前）。"""
    if "## Verify Output" not in phase2:
        return ""
    return phase2.split("## Verify Output", 1)[1].split(
        "## Diff", 1)[0].strip()


def _evidence_run_rows(evidence) -> list[dict]:
    """提取 task_runs 中的对象行；非 dict 证据/非 dict runs 归一为空。"""
    if not isinstance(evidence, dict):
        return []
    runs = evidence.get("task_runs")
    if not isinstance(runs, dict):
        return []
    return [r for r in runs.values() if isinstance(r, dict)]


def _failed_completed_rows(run_rows: list[dict]) -> list[dict]:
    """已完成且 verify_ok 显式为 False 的运行行。"""
    return [r for r in run_rows
            if r.get("verify_ok") is False
            and str(r.get("status") or "") == "completed"]


def _has_verify_success(verify_text: str, run_rows: list[dict]) -> bool:
    """phase2 验收输出存在，或任一运行行显式通过。"""
    return bool(verify_text) or any(
        r.get("verify_ok") is True for r in run_rows)


def _tree_acceptance(store, topic: str) -> dict:
    """全树活跃 Unit 的验收强度（只读 phase1_plan.json；不调模型）。"""
    from agent_stack.flow.unit_acceptance import node_plan_acceptance
    nodes = store.dir(topic) / "nodes"
    if not nodes.is_dir():
        return {}
    active: set[str] | None = None
    try:
        from agent_stack.store.quad import QuadStore
        active = {u.unit_id for u in QuadStore(store, topic).list()
                  if u.control_state != "retired"
                  and not str(u.superseded_by or "").strip()}
    except Exception:  # noqa: BLE001  # noqa: swallow（Unit 账读不到：退化为扫描全部节点目录）
        active = None
    out: dict[str, str] = {}
    try:
        entries = sorted(nodes.iterdir())
    except OSError:  # noqa: swallow（nodes 目录不可读：无验收强度可披露）
        return out
    for node in entries:
        if not node.is_dir() or (active is not None
                                 and node.name not in active):
            continue
        strength = node_plan_acceptance(node)
        if strength:
            out[node.name] = strength
    return out


def _verification_check(evidence, acceptance: dict | None = None) -> dict:
    phase2 = str(evidence.get("phase2") or "") if isinstance(evidence, dict) else ""
    verify_text = _phase2_verify_text(phase2)
    run_rows = _evidence_run_rows(evidence)
    has_verify_material = bool(verify_text) or bool(run_rows)
    if not has_verify_material:
        return _check(
            "verification", "存在可复现的验收信号（运行级）", False,
            "未记录 phase2 验收输出或 task_runs（判不了，不当作已通过）",
            required=True, applicable=False)
    failed_rows = _failed_completed_rows(run_rows)
    verify_ok = _has_verify_success(verify_text, run_rows) and not failed_rows
    detail = ("phase2 验收输出存在" if verify_text else "") + (
        ("；" if verify_text and run_rows else "")
        + f"task_runs {len(run_rows)} 条")
    if failed_rows:
        detail += f"；{len(failed_rows)} 个已完成任务验收未通过"
    if isinstance(acceptance, dict) and acceptance:
        weak = sorted(f"{k}={v}" for k, v in acceptance.items()
                      if v in ("existence", "none", "mixed"))
        if weak:
            detail += ("；验收强度弱（存在性/混合/无命令，不证明可用，"
                       "交终审裁定）：" + "、".join(weak[:8]))
        else:
            detail += f"；验收强度：{len(acceptance)} 个 Unit 均 behavioral"
    return _check("verification", "存在可复现的验收信号（运行级）",
                  verify_ok, detail)


def _evaluate_checks(store, topic: str, root_id: str) -> list[dict]:
    tdir = store.dir(topic)
    agg = tdir / "nodes" / root_id / "phase3_aggregated"
    brief = TB.load_brief(store, topic)
    evidence = _load_evidence(agg)
    checks: list[dict] = [_brief_check(store, topic)]
    checks.extend(_report_checks(agg))
    checks.append(_evidence_check(evidence))
    checks.append(_artifact_check(agg, evidence))
    checks.append(_verification_check(evidence, _tree_acceptance(store, topic)))
    checks.append(_final_verify_check(store, topic, root_id, brief))
    tree_ok, tree_detail, tree_degraded = _tree_check(store, topic, root_id)
    tree_row = _check("tree", "Unit 树无失败/未完成成员", tree_ok, tree_detail)
    tree_row["degraded"] = bool(tree_degraded)
    checks.append(tree_row)
    return checks

def _holdout_degraded_detail(result: dict, detail: str) -> str:
    """holdout 降级（未生成判据）必须在评分卡行显式披露。"""
    if not result.get("holdout_degraded"):
        return detail
    why = str(result.get("holdout_reason") or "").strip()
    return detail + ("；holdout 隔离判据未执行（生成降级"
                     + (f"：{why}" if why else "")
                     + "），本次复验仅覆盖 verify_commands")


def _final_verify_blocked(result: dict, title: str, detail: str,
                          rows: list[dict]) -> dict | None:
    """失败归属之外的提前收口：截断/环境失败/零判据；无需提前收口返回 None。"""
    if result.get("censored"):
        return _check("final_verify", title, False,
                      detail or "复验超时被截断（censored，不标 pass）")
    if result.get("env_failure"):
        # 环境不可执行（含复验执行异常落盘的空命令 env_failure 记录）是
        # infra 判不了，不是"构建类零判据"的确定性产物失败。
        return _check("final_verify", title, False,
                      detail or "判据环境不可执行（infra，判不了）",
                      required=True, applicable=False)
    if not rows:
        if result.get("build_like"):
            return _check("final_verify", title, False,
                          detail or "构建类树零 verify/holdout 判据")
        return _check("final_verify", title, False,
                      detail or "无可执行判据（rubric 类）",
                      required=True, applicable=False)
    return None


def _final_verify_check(store, topic: str, root_id: str, brief: dict) -> dict:
    """干净快照复验检查项：只读 final_verify.json，不在此跑命令。

    F1 在评分前由控制面跑 flow.final_verify 并落盘；本函数把结果
    翻译成评分卡行。语义：
    · 无记录 → 判不了（applicable=False），不冒充通过；
    · 产物失败 / censored → 必需项未过；
    · 纯环境失败 → 判不了（infra 由 F1 走 QuadInfra 通道，不烧轮次）；
    · 构建类零判据 → 必需项未过（pass 通道堵死）；
    · 非构建类零判据 → 判不了（rubric 验收）。
    """
    from agent_stack.flow import final_verify as FV
    result = FV.load_final_verify(store, topic)
    title = "干净快照复验（最终形态重跑 verify + holdout）"
    if not result or str(result.get("root_id") or "") not in ("", root_id):
        return _check("final_verify", title, False,
                      "尚无干净快照复验记录（判不了，不当作已通过）",
                      required=True, applicable=False)
    rows = [r for r in (result.get("commands") or []) if isinstance(r, dict)]
    detail = _holdout_degraded_detail(
        result, str(result.get("detail") or ""))
    failed = FV.failures(result)
    if failed:
        units = sorted({str(r.get("unit") or "holdout") for r in failed})
        return _check("final_verify", title, False,
                      f"{detail}；失败归属：{'、'.join(units[:4])}")
    blocked = _final_verify_blocked(result, title, detail, rows)
    if blocked is not None:
        return blocked
    return _check("final_verify", title, bool(result.get("ok")), detail)


PARTIAL_SCHEMA = "partial_delivery_v1"
PARTIAL_DISPOSITIONS = ("degraded", "pruned", "replaced_by")


def _partial_replacement_valid(entry: dict, parent_id: str, uid: str,
                               by_id: dict) -> bool:
    repl_id = str(entry.get("replaced_by") or "")
    repl = by_id.get(repl_id)
    if repl is None or repl.phase != "COMPLETED":
        return False
    if repl.control_state == "retired" or str(repl.superseded_by or ""):
        return False
    if str(repl.parent_id or "") != parent_id:
        return False
    return repl_id != uid


def _partial_entry(entry, parent_id: str, by_id: dict,
                   rec_disp="") -> tuple[str, dict] | None:
    if not isinstance(entry, dict):
        return None
    uid = str(entry.get("unit_id") or "")
    disp = str(entry.get("disposition") or rec_disp or "").strip()
    unmet = [str(x).strip() for x in
             (entry.get("unmet_acceptance") or [])
             if str(x).strip()]
    if not uid or disp not in PARTIAL_DISPOSITIONS:
        return None
    failed = by_id.get(uid)
    if failed is None or str(failed.parent_id or "") != parent_id:
        return None
    if disp in ("degraded", "pruned") and not unmet:
        return None
    if disp == "replaced_by" and not _partial_replacement_valid(
            entry, parent_id, uid, by_id):
        return None
    return uid, {"disposition": disp, "unmet_acceptance": unmet,
                 "replaced_by": str(entry.get("replaced_by") or ""),
                 "parent_id": parent_id}


def partial_dispositions(store, topic: str, units) -> dict:
    """收集各节点 partial_delivery.json 的结构化降级处置。

    返回 {failed_unit_id: entry}，只收合法处置：degraded/pruned
    必须列未满足验收清单；replaced_by 必须指向已完成替代者。
    无记录/处置为空/清单为空 = 未处置，父级不得带病完成。
    """
    by_id = {u.unit_id: u for u in units}
    out: dict[str, dict] = {}
    nodes = store.dir(topic) / "nodes"
    try:
        paths = sorted(nodes.glob("*/partial_delivery.json"))
    except OSError:  # noqa: swallow（无节点目录=无降级记录）
        paths = []
    for path in paths:
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏记录跳过不算合法处置，失败分支仍被硬拦）
            continue
        if not isinstance(rec, dict):
            continue
        parent_id = str(rec.get("parent_id") or path.parent.name)
        for entry in rec.get("failed") or []:
            parsed = _partial_entry(entry, parent_id, by_id,
                                    rec.get("disposition"))
            if parsed is not None:
                uid, row = parsed
                out[uid] = row
    return out


def _tree_ancestors(unit, by_id: dict):
    cur = by_id.get(str(unit.parent_id or ""))
    seen: set[str] = set()
    while cur is not None and cur.unit_id not in seen:
        seen.add(cur.unit_id)
        yield cur
        cur = by_id.get(str(cur.parent_id or ""))


def _tree_retired_branch(unit, by_id: dict, dispositions: dict) -> bool:
    for anc in _tree_ancestors(unit, by_id):
        if (anc.control_state == "retired"
                or str(anc.superseded_by or "")
                or anc.unit_id in dispositions):
            return True
    return False


def _tree_active_units(units, by_id: dict, dispositions: dict) -> list:
    active = []
    for u in units:
        if u.control_state == "retired" or str(u.superseded_by or ""):
            continue
        if _tree_retired_branch(u, by_id, dispositions):
            continue  # 退役分支 / 已处置失败分支的遗留后代不在交付树里
        active.append(u)
    return active


def _tree_unfinished(active, root_id: str, by_id: dict,
                     dispositions: dict, root) -> list[str]:
    unfinished = [f"{cid}(缺失)" for cid in (root.children_ids or [])
                  if cid not in by_id]
    for u in active:
        if u.unit_id == root_id or u.phase == "COMPLETED":
            continue
        if u.phase == "FAILED" and u.unit_id in dispositions:
            continue
        unfinished.append(f"{u.unit_id}({u.phase})")
    return list(dict.fromkeys(unfinished))


def _tree_check(store, topic: str, root_id: str) -> tuple[bool, str, bool]:
    """全树交付完整性检查 → (ok, detail, degraded)。

    不只查根的直接子节点：任何活跃非 COMPLETED 后代（退休/被替代祖先
    之下的分支、已合法处置的失败子树除外）都会拦住交付。degraded 是
    结构化布尔值，调用方不再靠中文文案匹配推断降级交付。
    """
    try:
        from agent_stack.store.quad import QuadStore
        units = QuadStore(store, topic).list()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到账本=判不了，按不通过报给终审）
        return False, f"Unit 账本读不出：{type(exc).__name__}: {exc}", False
    if not units:
        return False, "没有 Unit 账本记录", False
    by_id = {u.unit_id: u for u in units}
    root = by_id.get(root_id)
    if root is None:
        return False, f"根 Unit 不存在：{root_id}", False
    if root.control_state == "retired" or str(root.superseded_by or ""):
        return False, "根 Unit 已退役/被替代，不属于有效交付树", False
    dispositions = partial_dispositions(store, topic, units)
    active = _tree_active_units(units, by_id, dispositions)
    failed = [u.unit_id for u in active if u.phase == "FAILED"]
    uncovered = [x for x in failed if x not in dispositions]
    if uncovered:
        return False, ("存在未处置失败 Unit（须结构化降级记录 "
                       "degraded/pruned/replaced_by + 未满足验收清单）："
                       + "、".join(uncovered[:4])), False
    unfinished = _tree_unfinished(
        active, root_id, by_id, dispositions, root)
    if unfinished:
        return False, ("存在未完成/缺失 Unit 且无结构化处置（全树检查）："
                       + "、".join(unfinished[:6])), False
    if failed:
        kinds = sorted({dispositions[x]["disposition"] for x in failed})
        return True, (f"降级交付：{len(failed)} 个失败 Unit 已结构化处置"
                      f"（{'/'.join(kinds)}），未满足验收见 "
                      "partial_delivery.json"), True
    return True, f"{len(active)} 个活跃 Unit 均无失败终态", False


def evaluate(store, topic: str, *, unit_id: str = "") -> dict:
    """确定性交付评分卡。只读；不调模型。"""
    if not store.exists(topic):
        return {
            "schema": SCORECARD_SCHEMA, "topic": topic, "unit_id": unit_id,
            "applicable": False, "status": "not_evaluated", "score": None,
            "checks": [], "failures": [], "generated_at": _now(),
        }
    t = store.load(topic)
    root_id = str(unit_id or t.root_topic_id or t.unit_id or "").strip()
    agg = store.dir(topic) / "nodes" / root_id / "phase3_aggregated"
    has_evidence = bool(root_id) and (agg / "evidence.json").is_file()
    has_brief = bool(TB.load_brief(store, topic))
    applicable = has_evidence and has_brief
    base = {
        "schema": SCORECARD_SCHEMA, "topic": topic, "unit_id": root_id,
        "applicable": applicable, "generated_at": _now(),
    }
    if not applicable:
        why = ("没有真实聚合证据（evidence.json）" if not has_evidence
               else "缺少任务书（brief.json），无法对照验收标准")
        return {**base, "status": "not_evaluated", "score": None,
                "checks": [], "failures": [],
                "detail": why + "；不冒充 ready"}
    checks = _evaluate_checks(store, topic, root_id)
    counted = [c for c in checks if c.get("required") and c.get("applicable")]
    failures = [c["id"] for c in counted if not c["ok"]]
    passed = len(counted) - len(failures)
    score = int(round(100 * passed / len(counted))) if counted else None
    degraded = any(bool(c.get("degraded")) for c in checks
                   if c.get("id") == "tree")
    status = "needs_work" if failures else (
        "degraded" if degraded else "ready")
    return {**base, "status": status, "score": score, "checks": checks,
            "failures": failures, "degraded": degraded,
            "summary": _scorecard_summary(status, score, failures)}


def _scorecard_summary(status: str, score, failures: list[str]) -> str:
    if status == "not_evaluated":
        return "未评估：没有聚合证据"
    if status == "ready":
        return f"交付标准全部通过（{score} 分）"
    if status == "degraded":
        return f"降级交付（{score} 分）：失败分支已结构化处置，未满足验收已清单化"
    return f"交付标准未达标（{score} 分）：{', '.join(failures[:6])}"


def scorecard_prompt_text(card: dict) -> str:
    """给 F1 终审的评分卡文本（判不了就写明判不了）。"""
    if not isinstance(card, dict) or not card.get("applicable"):
        return "交付标准评分卡：未评估（没有真实聚合证据，不冒充通过）"
    lines = [
        f"交付标准评分卡：{card.get('status')}（{card.get('score')} 分）"
        "——以下为控制面确定性检查结果，终审必须逐项核对；任何必需项未过不得 accept。"
    ]
    for c in card.get("checks") or []:
        if not isinstance(c, dict):
            continue
        if not c.get("applicable", True):
            mark = "— 判不了"
        else:
            mark = "✓" if c.get("ok") else "✗"
        lines.append(f"- [{mark}] {c.get('title')}：{c.get('detail')}")
    return "\n".join(lines)


def save_scorecard(store, topic: str, card: dict) -> Path:
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    path = target / SCORECARD_JSON
    atomic_json(path, card, indent=2, sort_keys=True, trailing_newline=True)
    return path


def load_scorecard(store, topic: str) -> dict:
    path = store.dir(topic) / SCORECARD_JSON
    if not path.is_file():
        return {}
    try:
        data = read_json(path, None, errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（评分卡读不出=没有有效记录，调用方会重算或留空）
        return {}
    if not isinstance(data, dict) or data.get("schema") != SCORECARD_SCHEMA:
        return {}
    return data


def limitations_from_report(report: str) -> list[str]:
    body = parse_sections(report).get("limitations") or ""
    out: list[str] = []
    for line in body.splitlines():
        m = _BULLET_RE.match(line)
        text = _text(m.group(1) if m else line, 240)
        if not text or text in {"（无）", "无", "none", "None"}:
            continue
        if text not in out:
            out.append(text)
    if not out and body.strip():
        out.append(_text(body, 240))
    return out[:8]


def _result_files(manifest: dict) -> list[dict]:
    files = []
    for row in (manifest.get("files") or [])[:200]:
        if not isinstance(row, dict):
            continue
        files.append({
            "path": str(row.get("path") or ""),
            "bytes": row.get("bytes"),
            "sha256": str(row.get("sha256") or ""),
            "source": str(row.get("source") or ""),
        })
    return files


def _result_usage(store, topic: str, root_id: str) -> dict:
    # 用量披露：CLI 模式下 token 多为控制面估算值（上游未回报真实 usage），
    # 结果卡必须明示 estimated，不能让人把估算当真实账单。
    try:
        from agent_stack.store.quad import QuadStore
        root_unit = QuadStore(store, topic).load(root_id)
        raw_usage = dict(root_unit.usage or {})
        if not raw_usage:
            return {}
        est = int(raw_usage.get("estimated_tokens") or 0)
        return {
            "calls": int(raw_usage.get("calls") or 0),
            "tokens_in": int(raw_usage.get("tokens_in") or 0),
            "tokens_out": int(raw_usage.get("tokens_out") or 0),
            "estimated_tokens": est,
            "estimated": bool(est > 0),
            "active_s": round(float(raw_usage.get("active_s") or 0), 1),
            "note": ("token 用量含估算（上游 CLI 未回报真实 usage，"
                     "估算值不代表真实账单）" if est > 0 else ""),
        }
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 usage 就不展示，不编造）
        return {}


def _result_report(store, topic: str, root_id: str) -> str:
    report_path = (store.dir(topic) / "nodes" / root_id
                   / "phase3_aggregated" / "report.md")
    try:
        return report_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        try:
            return (store.dir(topic) / "report.md").read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            return ""


def _result_next_steps(t, delivery_dir: str, topic: str) -> list[str]:
    if t.phase == "closed":
        return [
            f"打开交付包：{delivery_dir}/README.md 与 RESULT.md",
            "按 manifest.json 校验文件 sha256（命令见 README.md）",
        ]
    if t.phase in ("failed", "quarantined"):
        return [
            f"查看失败原因与升级记录：agent-stack topic status {topic}",
            f"查看任务书与评分卡：agent-stack brief {topic}",
        ]
    return [
        f"查看进度：agent-stack topic status {topic}",
        f"完成后查看结果：agent-stack result {topic}",
    ]


def _result_delivery(manifest: dict, delivery_dir: str,
                     files: list[dict]) -> dict:
    return {
        "ready": bool(manifest),
        "dir": delivery_dir,
        "files": len(files),
        "bytes": sum(int(f.get("bytes") or 0) for f in files
                     if isinstance(f.get("bytes"), int)),
        "completeness": manifest.get("completeness") or {},
        "report": str((manifest.get("report") or {}).get("path") or ""),
        "collected_at": str(manifest.get("collected_at") or ""),
    }


def result_card(store, topic: str) -> dict:
    """统一结果卡（CLI / 控制台 / RESULT.md 共用，只读）。"""
    from agent_stack.flow import delivery_manifest as DM

    if not store.exists(topic):
        return {"schema": RESULT_SCHEMA, "ok": False, "topic": topic,
                "why": f"topic 不存在：{topic}"}
    t = store.load(topic)
    brief = TB.load_brief(store, topic)
    scorecard = load_scorecard(store, topic) or evaluate(store, topic)
    manifest = DM.load_manifest(topic) or {}
    files = _result_files(manifest)
    root_id = str(t.root_topic_id or t.unit_id or "")
    usage = _result_usage(store, topic, root_id)
    report = _result_report(store, topic, root_id)
    delivery_dir = str(DM.delivery_dir(topic))
    return {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "topic": topic,
        "goal": t.goal,
        "phase": t.phase,
        "outcome": str(t.terminal_outcome or ""),
        "closed_reason": str(t.closed_reason or ""),
        "brief": brief_summary(brief) if brief else {},
        "scorecard": scorecard,
        "delivery": _result_delivery(manifest, delivery_dir, files),
        "files": files,
        "verification": manifest.get("verify") or {},
        "usage": usage,
        "limitations": limitations_from_report(report),
        "next_steps": _result_next_steps(t, delivery_dir, topic),
        "generated_at": _now(),
    }


def _result_outcome_text(card: dict) -> str:
    outcome_text = str(card.get("closed_reason") or "").strip()
    if not outcome_text:
        if str(card.get("phase") or "") in ("closed", "failed", "quarantined"):
            outcome_text = str(card.get("outcome") or "").strip() or "已结束"
        else:
            outcome_text = "尚未结束"
    return outcome_text


def _result_delivery_lines(delivery: dict) -> list[str]:
    if delivery.get("ready"):
        comp = delivery.get("completeness") or {}
        skipped = int(comp.get("skipped_count") or 0)
        missing = int(comp.get("missing_count") or 0)
        tail = ""
        if comp:
            tail = f" · 完整性 `{comp.get('status')}`"
            if missing:
                tail += f"（缺件 {missing}）"
            if skipped:
                tail += f"（按策略跳过 {skipped}，见 README）"
        return [
            f"- 交付包：`{delivery.get('dir')}` · {delivery.get('files')} 个文件"
            + tail]
    return ["- 交付包：尚未收口（关闭后自动生成）"]


def _result_holdout_lines(comp: dict) -> list[str]:
    ho = comp.get("holdout") if isinstance(comp.get("holdout"), dict) else None
    if not ho:
        return []
    if ho.get("degraded"):
        return ["- holdout 隔离判据：未执行（生成降级"
                + (f"：{ho.get('reason')}" if ho.get("reason") else "")
                + "）"]
    if ho.get("present"):
        return [f"- holdout 隔离判据：{ho.get('count')} 条"
                "（终审干净快照复验）"]
    return []


def _result_usage_lines(card: dict) -> list[str]:
    usage = card.get("usage") or {}
    if not usage.get("calls"):
        return []
    tok = (int(usage.get("tokens_in") or 0)
           + int(usage.get("tokens_out") or 0))
    est_txt = ""
    if usage.get("estimated"):
        est_txt = (f"（含估算 {int(usage.get('estimated_tokens') or 0):,}，"
                   "上游未回报真实 token）")
    return [
        f"- 用量：{usage.get('calls')} 次调用 · {tok:,} tokens{est_txt}"
        f" · 活跃 {round(float(usage.get('active_s') or 0) / 60.0, 1)} 分钟"]


def _result_summary_lines(card: dict, brief: dict, scorecard: dict,
                          delivery: dict) -> list[str]:
    outcome_text = _result_outcome_text(card)
    lines = [
        f"# 交付结果卡 · {card.get('topic') or ''}",
        "",
        f"> {str(card.get('goal') or '').strip()}",
        "",
        "## 结论",
        "",
        f"- 状态：`{card.get('phase') or '?'}`"
        + (f"（{card.get('outcome')}）" if card.get("outcome") else ""),
        "- 结局：" + outcome_text,
    ]
    if brief.get("task_type"):
        lines.append(f"- 任务类型：`{brief.get('task_type')}`"
                     f"（来源：{brief.get('source') or 'deterministic'}）")
    if scorecard.get("applicable"):
        lines.append(f"- 交付标准：**{scorecard.get('status')}**"
                     f"（{scorecard.get('score')} 分）")
    else:
        lines.append("- 交付标准：未评估（尚无聚合证据）")
    lines.extend(_result_delivery_lines(delivery))
    comp = delivery.get("completeness") or {}
    lines.extend(_result_holdout_lines(comp))
    lines.extend(_result_usage_lines(card))
    return lines


def _result_brief_lines(brief: dict) -> list[str]:
    if not brief:
        return []
    lines = ["", "## 系统如何理解你的目标（任务书）", ""]
    for d in brief.get("deliverables") or []:
        if isinstance(d, dict):
            lines.append(f"- `{d.get('id')}` {d.get('name')}")
    if brief.get("assumption_count"):
        lines.append(f"- 默认假设 {brief.get('assumption_count')} 条、"
                     f"待澄清 {brief.get('clarification_count')} 条"
                     "（完整内容见 BRIEF.md）")
    return lines


def _result_scorecard_lines(scorecard: dict) -> list[str]:
    checks = scorecard.get("checks") if isinstance(scorecard, dict) else None
    if not checks:
        return []
    lines = ["", "## 交付标准评分卡", "",
             "| 检查 | 结果 | 说明 |", "|---|---|---|"]
    for row in checks:
        if not isinstance(row, dict):
            continue
        mark = ("—" if not row.get("applicable", True)
                else ("✓" if row.get("ok") else "✗"))
        detail = str(row.get("detail") or "").replace("|", "\\|")
        lines.append(f"| {row.get('title')} | {mark} | {detail[:160]} |")
    return lines


def _result_file_depth(f: dict) -> int:
    """结果卡主产物排序：相对包内路径越浅越靠前。"""
    path = str(f.get("path") or "")
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == "files":
        parts = parts[1:]
    if len(parts) >= 3 and parts[0] == "units":
        parts = parts[3:]
    return len(parts)


def _result_files_lines(files: list) -> list[str]:
    if not files:
        return []
    ordered = sorted(
        [f for f in files if isinstance(f, dict)],
        key=lambda f: (_result_file_depth(f), -int(f.get("bytes") or 0),
                       str(f.get("path") or "")))
    lines = ["", "## 主要交付物（按路径层级取前 60 个；完整见 README/manifest）", "",
             "| 文件 | 大小 | sha256 |", "|---|---|---|"]
    for f in ordered[:60]:
        lines.append(
            f"| `{f.get('path')}` | {f.get('bytes')} B | "
            f"`{str(f.get('sha256') or '')[:16]}…` |")
    if len(ordered) > 60:
        lines.append(f"| …另有 {len(ordered) - 60} 个文件 | | |")
    return lines


def _result_verification_lines(verify: dict) -> list[str]:
    gates = verify.get("gates") if isinstance(verify, dict) else None
    if not gates:
        return []
    lines = ["", "## 验证证据（闸门）", ""]
    for g in gates[:12]:
        if isinstance(g, dict):
            mark = "✓" if g.get("passed") else "✗"
            count = g.get("failures") or g.get("notes") or 0
            label = ("条缺陷" if g.get("failures") else "条判定备注")
            lines.append(f"- [{mark}] {g.get('gate')}"
                         + (f"（{count} {label}）" if count else ""))
    return lines


def render_result_md(card: dict) -> str:
    """人读结果卡（交付包 RESULT.md / CLI result）。"""
    c = card if isinstance(card, dict) else {}
    brief = c.get("brief") or {}
    scorecard = c.get("scorecard") or {}
    delivery = c.get("delivery") or {}
    lines = _result_summary_lines(c, brief, scorecard, delivery)
    lines += _result_brief_lines(brief)
    lines += _result_scorecard_lines(scorecard)
    lines += _result_files_lines(c.get("files") or [])
    lines += _result_verification_lines(c.get("verification") or {})
    limits = c.get("limitations") or []
    lines += ["", "## 已知限制", ""]
    lines += [f"- {x}" for x in limits] or ["- （报告未列出限制；请核对 report.md）"]
    lines += ["", "## 下一步", ""]
    lines += [f"- {x}" for x in (c.get("next_steps") or [])] or ["- （无）"]
    lines += ["", f"_生成于 {c.get('generated_at') or ''}；"
                  "机器可读结果见 manifest.json 与 delivery_scorecard.json。_", ""]
    return "\n".join(lines)


def render_result_from_store(store, topic: str) -> str:
    card = result_card(store, topic)
    if not card.get("ok"):
        return f"✗ {card.get('why') or '无法读取结果'}\n"
    return render_result_md(card)


__all__ = [
    "SCORECARD_JSON", "SCORECARD_SCHEMA", "RESULT_MD", "RESULT_SCHEMA",
    "SECTION_ALIASES", "SECTION_LABELS", "parse_sections", "evaluate",
    "scorecard_prompt_text", "save_scorecard", "load_scorecard",
    "limitations_from_report", "result_card", "render_result_md",
    "render_result_from_store", "partial_dispositions",
    "PARTIAL_SCHEMA", "PARTIAL_DISPOSITIONS",
]
