"""上下文预算与双向精确可见性装配。

默认只把干净的策展摘要（forward_out/summary.md、reverse_out/manifest.md）
喂给模型以保 Attention；深层明细留在只读路径，需要时由审计逃生舱
（quad_artifacts.inspect_artifact / retrieve）按需查阅并记入审计。

预算不再硬编码 2400 字符：按当前分配模型窗口的动态比例
``min(model_window_chars * 0.15, soft_cap)`` 计算，模型窗口越大可用预算越大。

计量口径走 ``core/token_count``（与 session 回放、handoff 裁剪一致）：
预算数字始终是字符当量，默认按 len() 量文本；显式
``AGENT_STACK_TOKENIZER=tiktoken`` 且装了 tiktoken 时按真 token 数
×4 折算量，缺包降级字符口径并在结果里留 ``counting_mode`` 标记。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack.core import token_count as TC

#: 默认预算由当前模型窗口动态推导（min(window*0.15, soft_cap)），
#: 不再保留固定 2400 字符截断常量。
GOAL_MAX = 120
ENV_MAX_CHARS = "AGENT_STACK_CHILD_CONTEXT_MAX_CHARS"
ENV_WINDOW_CHARS = "AGENT_STACK_MODEL_WINDOW_CHARS"
ENV_SOFT_CAP = "AGENT_STACK_CHILD_CONTEXT_SOFT_CAP"
ENV_MODEL = "AGENT_STACK_CHILD_CONTEXT_MODEL"

#: 动态预算比例与软上限（字符）。软上限仍可由环境变量覆盖。
WINDOW_RATIO = 0.15
DEFAULT_SOFT_CAP = 12000
#: Tier 1（必看/常驻）硬预算：核心摘要注入控制在 ~2KB，保护 Attention。
TIER1_MAX_CHARS = 2048
#: 粗略换算：1 token ≈ 4 字符（只用于预算推导，不参与计费）。
#: 与 session 回放 / handoff 裁剪共用 core/token_count 这一份。
CHARS_PER_TOKEN = TC.CHARS_PER_TOKEN


def _quad_archive() -> Path:
    """scripts/quad-archive.py：仓库根走 runtime.paths 唯一推导
    （手写 parents[3] 不认 AGENT_STACK_ROOT，提示里给的命令会指错树）。"""
    from agent_stack.runtime.paths import stack_root
    return stack_root() / "scripts" / "quad-archive.py"


def _clip(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if limit <= 0:
        return ""
    return TC.clip_units(text, limit)


def model_window_tokens() -> int:
    """当前分配模型的上下文窗口（token）。读面板/环境，失败回退 131072。"""
    try:
        from agent_stack.agents import context as CTX
        return max(1024, int(CTX.tracker().window or CTX.DEFAULT_WINDOW))
    except Exception:  # noqa: BLE001  # noqa: swallow（预算推导失败回退默认窗口）
        return 131072


def model_window_chars(model: str = "") -> int:
    """当前分配模型窗口折算成字符数；环境变量可显式注入（测试/特殊模型）。"""
    raw = os.environ.get(ENV_WINDOW_CHARS)
    if raw:
        try:
            return max(1024, int(raw))
        except (TypeError, ValueError):  # noqa: swallow（环境变量写坏时回退面板窗口）
            pass
    # 若配置了具体模型的窗口表，可在此扩展；当前使用统一面板窗口。
    _ = model
    return max(1024, model_window_tokens() * CHARS_PER_TOKEN)


def dynamic_max_chars(model: str = "", *, soft_cap: int | None = None,
                      ratio: float = WINDOW_RATIO) -> int:
    """按模型窗口动态计算子交付摘要总预算：min(window*ratio, soft_cap)。"""
    if soft_cap is None:
        raw = os.environ.get(ENV_SOFT_CAP)
        try:
            soft_cap = int(raw) if raw else DEFAULT_SOFT_CAP
        except (TypeError, ValueError):
            soft_cap = DEFAULT_SOFT_CAP
    soft_cap = max(256, int(soft_cap))
    window = model_window_chars(model)
    return max(256, min(int(window * max(0.01, float(ratio))), soft_cap))


#: typed handoff 进父级 prompt 的字段（顺序即保真优先级）。
HANDOFF_FIELDS = ("decisions", "risks", "open_questions",
                  "assumptions", "evidence_refs", "verification")


def _handoff_source(row: dict) -> dict:
    """handoff 来源：优先 row["handoff"]，兼容顶层同名字段的直调方。"""
    src = row.get("handoff")
    if isinstance(src, dict) and any(src.get(k) for k in HANDOFF_FIELDS):
        return src
    if any(row.get(k) for k in HANDOFF_FIELDS):
        return row
    return src if isinstance(src, dict) else {}


def _verification_entry(item: dict, item_chars: int) -> tuple[dict, int]:
    entry = {}
    truncated_chars = 0
    for key, cap in (("task_id", 60), ("status", 40),
                     ("verify", item_chars), ("commit", 64),
                     ("model", 80), ("error", item_chars)):
        value = str(item.get(key) or "")
        if value:
            if len(value) > cap:
                truncated_chars += len(value) - cap
            entry[key] = _clip(value, cap)
    return entry, truncated_chars


def _plain_handoff_item(item, item_chars: int) -> tuple[str, int]:
    text = item if isinstance(item, str) else json.dumps(
        item, ensure_ascii=False, sort_keys=True, default=str)
    truncated_chars = len(text) - item_chars if len(text) > item_chars else 0
    return _clip(text, item_chars), truncated_chars


def _bound_handoff_field(field_name: str, raw, item_limit: int,
                         item_chars: int, verification_limit: int
                         ) -> tuple[list, list, int]:
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        raw = [raw]
    limit = verification_limit if field_name == "verification" else item_limit
    kept: list = []
    truncated_chars = 0
    for item in raw[:max(0, limit)]:
        if field_name == "verification" and isinstance(item, dict):
            entry, cut = _verification_entry(item, item_chars)
            kept.append(entry)
            truncated_chars += cut
        else:
            clipped, cut = _plain_handoff_item(item, item_chars)
            kept.append(clipped)
            truncated_chars += cut
    return raw, kept, truncated_chars


def _handoff_trace_detail(dropped: int, truncated_chars: int) -> dict | None:
    if not (dropped or truncated_chars):
        return None
    detail: dict = {}
    if dropped:
        detail["dropped"] = dropped
    if truncated_chars:
        detail["truncated_chars"] = truncated_chars
    return detail


def _bounded_handoff(row: dict, item_limit: int, item_chars: int,
                     verification_limit: int) -> tuple[dict, dict]:
    """有界 typed handoff + 截断留痕（dropped/truncated 不静默）。

    每字段独立预算：条数上限 + 单条字符上限；verification 保留
    task_id/status/verify/commit/model/error 的有界投影。被裁条数与
    被截字符数按字段记入 trace，父级据此知道去 child_deliverables.json
    取全量，而不是误以为子级没有风险/未决。
    """
    src = _handoff_source(row)
    if not src:
        return {}, {}
    out: dict = {}
    trace: dict = {}
    for field_name in HANDOFF_FIELDS:
        raw, kept, truncated_chars = _bound_handoff_field(
            field_name, src.get(field_name) or [], item_limit, item_chars,
            verification_limit)
        if kept:
            out[field_name] = kept
        dropped = max(0, len(raw) - len(kept))
        detail = _handoff_trace_detail(dropped, truncated_chars)
        if detail is not None:
            trace[field_name] = detail
    # complete/incomplete 口径随行：父级不能把未 complete 的交接
    # 当成已完成整合（缺 risks/open_questions 等由 incomplete_reasons 说明）。
    if "complete" in src and (out or src.get("incomplete_reasons")
                              or src.get("incomplete_reason")):
        # 只有 complete 一个布尔、语义字段全被裁时不单独占预算；
        # incomplete 原因在场时必须保留（父级要知道不能当完成）。
        out["complete"] = bool(src.get("complete"))
    reasons = src.get("incomplete_reasons") or (
        [src["incomplete_reason"]] if src.get("incomplete_reason") else [])
    if reasons:
        out["incomplete_reasons"] = [_clip(str(r), 120) for r in reasons[:6]]
    return out, trace

def _spec_view(row: dict) -> dict:
    spec = row.get("spec") if isinstance(row.get("spec"), dict) else {}
    return {
        k: (_clip(str(spec[k]), 300) if isinstance(spec.get(k), str)
            else list(spec.get(k) or [])[:16])
        for k in ("acceptance", "interface", "deliverable",
                  "write_set", "kind")
        if spec.get(k)
    }


def _deliverables_view(row: dict) -> list[dict]:
    handoff_src = row.get("handoff") if isinstance(
        row.get("handoff"), dict) else {}
    return [
        {"path": str(d.get("path") or ""),
         "sha256": str(d.get("sha256") or "")[:16],
         "snapshot": bool(d.get("snapshot"))}
        for d in (handoff_src.get("deliverables") or [])[:8]
        if isinstance(d, dict) and d.get("path")]


def _handoff_truncation_view(handoff_trace: dict) -> dict:
    # 紧凑留痕（与 truncated 的 s/a/f 同口径）：字段首字母=
    # dropped 条数，<首字母>c=truncated_chars。详细留痕在
    # child_deliverables.json 的 handoff.truncation 里；这里
    # 用长键名会让留痕本身把小预算撑破、把语义字段全挤掉。
    keys = {"decisions": "d", "risks": "r", "open_questions": "q",
            "assumptions": "a", "evidence_refs": "e", "verification": "v"}
    compact = {}
    for field_name, detail in handoff_trace.items():
        key = keys.get(field_name, field_name[:1])
        if detail.get("dropped"):
            compact[key] = detail["dropped"]
        if detail.get("truncated_chars"):
            compact[key + "c"] = detail["truncated_chars"]
    return compact


def _base_shape(row: dict, goal_max: int, artifacts_max: int | None,
                files_max: int | None, models_max: int | None) -> dict:
    artifacts = list(row.get("artifacts") or [])
    files = list(row.get("deliverable_files") or [])
    models = list(row.get("producer_models") or [])
    if artifacts_max is not None:
        # 压缩态只留可回查的 URI 与类别；完整 sha256 在
        # child_deliverables.json 里，父级要校验时按 ref 取。
        artifacts = [{"uri": str(x.get("uri") or "")}
                     for x in artifacts[:artifacts_max]]
    return {
        "unit_id": str(row.get("unit_id") or ""),
        "goal": _clip(str(row.get("goal") or ""), goal_max),
        "summary": "",
        "artifacts": artifacts,
        "producer_models": models if models_max is None else models[:models_max],
        "deliverable_files": files if files_max is None else files[:files_max],
    }


def _shape(row: dict, goal_max: int, artifacts_max: int | None,
           files_max: int | None, models_max: int | None,
           handoff_items: int = 8, handoff_chars: int = 300,
           verification_max: int = 8) -> dict:
    out = _base_shape(
        row, goal_max, artifacts_max, files_max, models_max)
    # 失败状态是父级决策的第一信息，此前被 shape 整个丢掉：
    # phase/failure_reason 必须进有界摘要（截断但不消失）。
    # spec 关键字段随行：父级整合要核对子 acceptance/interface/
    # write_set，此前有界视图整体丢 spec，只能翻全量文件。
    spec_view = _spec_view(row)
    if spec_view:
        out["spec"] = spec_view
    # handoff.deliverables 指纹随行（path+sha 前缀+snapshot），
    # snapshot 语义不再在有界视图消失。
    deliverables = _deliverables_view(row)
    if deliverables:
        out["deliverables"] = deliverables
    if row.get("phase"):
        out["phase"] = str(row["phase"])
    if str(row.get("failure_reason") or "").strip():
        out["failure_reason"] = _clip(str(row["failure_reason"]), 160)
    handoff, handoff_trace = _bounded_handoff(
        row, handoff_items, handoff_chars, verification_max)
    if handoff:
        out["handoff"] = handoff
    if handoff_trace:
        out["handoff_truncated"] = _handoff_truncation_view(handoff_trace)
    return out


def _resolve_child_max_chars(max_chars: int | None, model: str) -> int:
    if max_chars is None:
        raw = os.environ.get(ENV_MAX_CHARS)
        if raw:
            try:
                max_chars = int(raw)
            except (TypeError, ValueError):
                max_chars = None
        if max_chars is None:
            max_chars = dynamic_max_chars(
                model or os.environ.get(ENV_MODEL, ""))
    return int(max_chars)


def _default_per_child(max_chars: int, n_rows: int) -> int:
    return max(200, min(4000, max_chars // max(1, min(n_rows, 8))))


def _shape_with_budget(rows: list[dict], max_chars: int
                       ) -> tuple[list[dict], int]:
    # 从完整元数据开始；超预算就逐级压：目标→工件/文件/模型数量→只留身份。
    # 每级同时压 handoff 条数/单条长：decisions/risks 等语义字段
    # 与 summary 同为父级决策输入，不能只压 summary 保元数据、或
    # 反过来让 handoff 把硬预算撑破。最后一级只留截断留痕。
    stages = (
        (GOAL_MAX, None, None, None, 8, 300, 8),
        (60, 1, 1, 1, 4, 160, 4),
        (0, 1, 0, 1, 2, 100, 2),
        (0, 1, 0, 0, 1, 80, 1),
        (0, 0, 0, 0, 1, 40, 1),
        (0, 0, 0, 0, 0, 24, 0),
        (0, 0, 0, 0, 0, 0, 0),
    )
    base: list[dict] = []
    base_len = 0
    for stage in stages:
        base = [_shape(row, *stage) for row in rows]
        # 计量口径走 TC.measure 单一源（整合仓）；预留截断标注与
        # 最低摘要空间（能力线），元数据不能把摘要挤没。
        base_len = TC.measure(
            json.dumps(base, ensure_ascii=False, sort_keys=True))
        if base_len + 20 * len(rows) <= max_chars:
            break
    return base, base_len


def _apply_summary_allocations(rows: list[dict], base: list[dict],
                               plan: list[dict]) -> None:
    for row, out, alloc in zip(rows, base, plan):
        summary = str(row.get("summary") or "")
        out["summary"] = _clip(summary, alloc["chars"])
        dropped = {}
        if len(summary) > alloc["chars"]:
            dropped["s"] = len(summary) - alloc["chars"]
        n_art = len(row.get("artifacts") or []) - len(out["artifacts"])
        if n_art > 0:
            dropped["a"] = n_art
        n_files = (len(row.get("deliverable_files") or [])
                   - len(out["deliverable_files"]))
        if n_files > 0:
            dropped["f"] = n_files
        if dropped:
            # 紧凑标注 s=summary/a=artifacts/f=files 丢弃量
            # （全量 ref 在 context.child_deliverables_ref）：
            # 标注本身不能把硬预算撑破。
            out["truncated"] = dropped


def _measure_base(base: list[dict]) -> int:
    return TC.measure(json.dumps(base, ensure_ascii=False, sort_keys=True))


def _shrink_base_summaries(base: list[dict], plan: list[dict],
                          max_chars: int) -> None:
    # 标注本身占预算：超限时从低 tier 摘要回收，直到总长达标
    # （失败/关键路径最后动），不让标注把硬预算撑破。
    while _measure_base(base) > max_chars:
        cands = [(plan[i]["floor"], i) for i in range(len(base))
                 if base[i]["summary"]]
        if not cands:
            break
        _, idx = min(cands)
        over = _measure_base(base) - max_chars
        keep = max(0, len(base[idx]["summary"]) - over - 1)
        base[idx]["summary"] = _clip(base[idx]["summary"], keep)


def bounded_child_results(results: list[dict], *,
                          max_chars: int | None = None,
                          per_child_max: int | None = None,
                          model: str = "") -> list[dict]:
    """返回可安全放进父级 prompt 的子交付摘要。

    保留每个子节点的身份与（预算内的）工件引用；只压缩 summary 和元数据。
    全量内容由调用方写到 `child_deliverables.json`，并在上下文中给出 ref。
    `max_chars` 缺省读 `AGENT_STACK_CHILD_CONTEXT_MAX_CHARS`，再缺省按当前
    模型窗口动态推导（min(window*0.15, soft_cap)）。
    """
    max_chars = _resolve_child_max_chars(max_chars, model)
    rows = [dict(x or {}) for x in (results or [])]
    if not rows:
        return []
    if per_child_max is None:
        # 动态份额：总预算在若干子节点间均分，避免固定 500 把关键结论截废。
        per_child_max = _default_per_child(max_chars, len(rows))
    per_child_max = int(per_child_max)
    base, base_len = _shape_with_budget(rows, max_chars)
    # 预留截断标注空间（约 90 字符/行），否则标注撑破硬预算。
    remaining = max(0, max_chars - base_len - 25 * len(rows))
    # 份额按权重分配（失败/关键路径保底、健康叶子压缩），不再均分；
    # 截断显式标注丢了什么，父级知道去 child_deliverables.json 取全量。
    from agent_stack.flow import context_allocation as CA
    plan = CA.allocate(rows, remaining, per_row_max=per_child_max)
    _apply_summary_allocations(rows, base, plan)
    _shrink_base_summaries(base, plan, max_chars)
    return base


# ── 三分区目录与双向可见性装配 ─────────────────────────────────────
#: Unit 目录三分区（nodes/<unit_id>/ 下）：
#:   private/     单元内多 Worker 原始草稿，永不对外；
#:   forward_out/ 正向汇总产物：summary.md + details/；
#:   reverse_out/ 反向构建与逐层汇总产物：manifest.md + artifacts/；
#:   contracts/   仅父节点持有，存放直接子节点的兄弟接口约定。
ZONES = ("private", "forward_out", "reverse_out", "contracts")


def node_dir(topic_dir: Path | str, unit_id: str) -> Path:
    return Path(topic_dir) / "nodes" / str(unit_id)


def ensure_unit_zones(topic_dir: Path | str, unit_id: str) -> dict[str, Path]:
    """创建 Unit 三分区（+ contracts）目录，返回路径表。"""
    base = node_dir(topic_dir, unit_id)
    out = {}
    for zone in ZONES:
        path = base / zone
        path.mkdir(parents=True, exist_ok=True)
        out[zone] = path
    return out


def _read_text(path: Path, limit: int) -> str:
    try:
        if not path.is_file():
            return ""
        return _clip(path.read_text(encoding="utf-8", errors="replace"), limit)
    except OSError:
        return ""


def _unit_summary(topic_dir: Path, unit_id: str, zone: str,
                  limit: int) -> dict | None:
    base = node_dir(topic_dir, unit_id) / zone
    name = "summary.md" if zone == "forward_out" else "manifest.md"
    path = base / name
    text = _read_text(path, limit)
    if not text:
        return None
    details = sorted(
        str(p.relative_to(base)).replace("\\", "/")
        for p in base.rglob("*") if p.is_file())[:24]
    return {"unit_id": str(unit_id), "zone": zone,
            "ref": f"node:{unit_id}/{zone}/{name}", "text": text,
            "details": details}


def _contracts_for(topic_dir: Path, parent_id: str,
                   unit_id: str = "", limit: int = 2400) -> list[dict]:
    """父节点 contracts/ 下与指定子节点相关的接口契约（仅接口可见）。"""
    if not parent_id:
        return []
    base = node_dir(topic_dir, parent_id) / "contracts"
    if not base.is_dir():
        return []
    out: list[dict] = []
    for path in sorted(base.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏契约文件跳过，其余契约仍装配）
            continue
        rows = data.get("contracts") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            rows = [data] if isinstance(data, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            parties = {str(row.get("provider_id") or ""),
                       str(row.get("consumer_id") or "")}
            if unit_id and parties and unit_id not in parties:
                continue
            out.append({
                "ref": f"node:{parent_id}/contracts/{path.name}",
                "version": row.get("version", data.get("version") if isinstance(data, dict) else 1),
                "contract": row,
            })
            if len(out) >= 12:
                return out
    _ = limit
    return out


def _zone_files(topic: Path, unit_id: str, subdir: str,
                limit: int = 12) -> list[str]:
    """列出某 Unit 分区子目录下的只读文件引用（Tier 2 推荐清单）。"""
    base = node_dir(topic, unit_id) / subdir
    if not base.is_dir():
        return []
    out: list[str] = []
    for path in sorted(p for p in base.rglob("*") if p.is_file()):
        rel = str(path.relative_to(node_dir(topic, unit_id))).replace("\\", "/")
        out.append(f"node:{unit_id}/{rel}")
        if len(out) >= limit:
            break
    return out


def _reverse_visibility(topic: Path, unit_id: str,
                        children: list[str], per_item: int):
    """反向阶段 Tier1：本级摘要 + 直接子节点摘要，及对应 Tier2 文件清单。"""
    items: list[dict] = []
    details: list[str] = []
    recommended: list[str] = []
    if unit_id:
        own = _unit_summary(topic, unit_id, "forward_out", per_item)
        if own:
            items.append(own)
            details.extend(f"node:{unit_id}/forward_out/details/{x}"
                           for x in own["details"])
        recommended.extend(
            _zone_files(topic, unit_id, "forward_out/details", 8))
    for cid in children[:24]:
        for zone in ("forward_out", "reverse_out"):
            row = _unit_summary(
                topic, cid, zone, max(180, per_item // 2))
            if row:
                items.append(row)
                details.extend(f"node:{cid}/{zone}/{x}"
                               for x in row["details"])
        recommended.extend(
            _zone_files(topic, cid, "reverse_out/artifacts", 10))
        recommended.extend(
            _zone_files(topic, cid, "forward_out/details", 6))
    return items, details, recommended


def _ancestor_visibility(topic: Path, ancestors: list[str], per_item: int):
    """祖先链 forward_out 摘要与 Tier2 明细清单。"""
    items: list[dict] = []
    details: list[str] = []
    recommended: list[str] = []
    for aid in ancestors[:24]:
        row = _unit_summary(
            topic, aid, "forward_out", max(200, per_item // 2))
        if row:
            items.append(row)
            details.extend(f"node:{aid}/forward_out/details/{x}"
                           for x in row["details"])
        recommended.extend(
            _zone_files(topic, aid, "forward_out/details", 10))
    return items, details, recommended


def _clip_tier1_items(items: list[dict], tier1_budget: int) -> int:
    """逐项裁剪到 Tier1 剩余预算内，返回实际计量字符数。"""
    used = 0
    for item in items:
        left = max(0, tier1_budget - used)
        item["text"] = _clip(item["text"], left)
        used += TC.measure(item["text"])
    return used


def assemble_visibility(topic_dir: Path | str, *, unit_id: str,
                        ancestors: list[str] | None = None,
                        children: list[str] | None = None,
                        parent_id: str = "", phase: str = "forward",
                        max_chars: int | None = None,
                        model: str = "") -> dict:
    """三层递进式信息摄入（Tier 1/2/3）装配器。

    Tier 1（必看/常驻）：正向=祖先链 forward_out/summary.md + 父级 contracts/；
    反向=本级任务书摘要 + 祖先摘要 + 直接子节点（仅 1 层）summary.md 与
    reverse_out/manifest.md。
    Tier 2（优先推荐查阅）：链条强相关文件清单（祖先 forward_out/details、
    直接子节点 reverse_out/artifacts 与 forward_out/details 自测日志）。
    Tier 3（备查深挖）：全树物理只读可寻址 + 全局 FTS5 search_archive /
    带审计的 inspect_artifact，不设物理屏蔽。
    """
    topic = Path(topic_dir)
    budget = int(max_chars) if max_chars is not None else dynamic_max_chars(model)
    tier1_budget = min(budget, TIER1_MAX_CHARS)
    per_item = max(200, tier1_budget // max(1, len(ancestors or []) + len(children or []) + 2))
    ancestors = list(ancestors or [])
    children = list(children or [])
    items: list[dict] = []
    details: list[str] = []
    recommended: list[str] = []
    if phase == "reverse":
        rev_items, rev_details, rev_files = _reverse_visibility(
            topic, unit_id, children, per_item)
        items += rev_items
        details += rev_details
        recommended += rev_files
    anc_items, anc_details, anc_files = _ancestor_visibility(
        topic, ancestors, per_item)
    items += anc_items
    details += anc_details
    recommended += anc_files
    contracts = _contracts_for(topic, parent_id or (ancestors[-1] if ancestors else ""),
                               unit_id=unit_id)
    # Tier 1 硬预算：核心摘要总长 ≤ ~2KB；明细走 Tier 2 清单与 Tier 3 逃生舱。
    used = _clip_tier1_items(items, tier1_budget)
    recommended = list(dict.fromkeys(recommended))[:40]
    return {
        "phase": phase, "unit_id": unit_id, "budget_chars": budget,
        "counting_mode": TC.counting_mode(),
        "tier1_budget_chars": tier1_budget,
        "tier1_chars": used,
        "topic_dir": str(topic),
        "items": items, "contracts": contracts,
        "details": details[:48],
        "recommended_files": recommended,
        "tier2_hint": (
            "遇到接口背景或实现疑问，优先通过 read_file 查阅此清单"
            "（路径形如 node:<unit_id>/<相对路径>）。"),
        "tier3_hint": (
            "宿主/宽松沙箱下全树所有历史与文件物理只读可寻址；strict 沙箱"
            "默认只挂载工作区与任务包，下列宿主路径可能不可达，不可达时直接"
            "使用本包/工作区已有材料，不要反复重试或尝试绕过沙箱。"
            "疑难杂症/多模块深层冲突时可用全局 FTS5 搜索或带审计 inspect "
            "自主深挖（必须填写 reason）：\n"
            f"- python3 {_quad_archive()} search --topic {topic} --query \"关键词\"\n"
            f"- python3 {_quad_archive()} inspect --topic {topic} "
            "--unit <unit_id> --path forward_out/details/report.md "
            "--reason \"为什么需要查看\"\n"
            "（函数入口：search_archive(topic_dir, query)；"
            "inspect_artifact(topic_dir, unit_id, path, reason)）。"),
        "read_only_hint": (
            "详情为只读路径；需要时用 inspect_artifact 或 search_archive "
            "按需查阅并留审计（Tier 3 全树可读，受当前沙箱挂载边界约束）。"),
    }


def build_tiered_context(topic_dir: Path | str, **kwargs) -> dict:
    """Tier 1/2/3 递进式信息摄入装配器（assemble_visibility 的语义别名）。"""
    return assemble_visibility(topic_dir, **kwargs)


def _append_tier1_items(lines: list[str], items) -> None:
    for item in items or []:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"\n### {item.get('ref')}\n{text}")


def _append_contracts(lines: list[str], contracts) -> None:
    if not contracts:
        return
    # 给 agent 读的可见性材料：契约渲染成一行一条的人话；完整 JSON 仍
    # 在 contracts/current.json，超预算时写明还有几条未展开。
    from agent_stack.flow import agent_brief as AB
    brief = AB.sibling_contracts_brief(contracts, limit=1600)
    if not brief:
        brief = json.dumps(contracts, ensure_ascii=False, sort_keys=True)[:2400]
    lines.append("\n### 兄弟接口契约（仅接口可见）\n" + brief)


def _append_recommended(lines: list[str], view: dict, recommended) -> None:
    if not recommended:
        return
    lines.append("\n【Tier 2 · 优先推荐查阅层】\n"
                 + str(view.get("tier2_hint") or "优先通过 read_file 查阅：")
                 + "\n" + "\n".join(f"- {x}" for x in recommended[:24]))


def _append_detail_paths(lines: list[str], details, recommended) -> None:
    if details and not recommended:
        lines.append("\n### 只读详情路径（按需查阅）\n"
                     + "\n".join(f"- {x}" for x in details[:16]))


def render_visibility(view: dict, *, limit: int = 0) -> str:
    """把三层可见性视图渲染成可注入 prompt 的文本块。"""
    if not view:
        return ""
    mode = str(view.get("counting_mode") or "chars")
    mode_note = "" if mode == "chars" else f" · 计量口径 {mode}（字符当量）"
    lines = [f"【Tier 1 · 必看常驻 · {('反向' if view.get('phase') == 'reverse' else '正向')}"
             f"可见性视图 · Tier1 预算 {view.get('tier1_budget_chars', view.get('budget_chars'))} 字符"
             f" / 动态窗口预算 {view.get('budget_chars')} 字符{mode_note}】"]
    _append_tier1_items(lines, view.get("items"))
    _append_contracts(lines, view.get("contracts"))
    recommended = view.get("recommended_files") or []
    _append_recommended(lines, view, recommended)
    _append_detail_paths(lines, view.get("details"), recommended)
    lines.append("\n【Tier 3 · 备查深挖逃生舱】\n"
                 + str(view.get("tier3_hint") or view.get("read_only_hint") or ""))
    text = "\n".join(lines)
    return _clip(text, limit) if limit else text


__all__ = [
    "ENV_MAX_CHARS", "ZONES",
    "bounded_child_results", "dynamic_max_chars", "model_window_chars",
    "model_window_tokens", "ensure_unit_zones", "node_dir",
    "assemble_visibility", "build_tiered_context", "render_visibility",
    "WINDOW_RATIO", "DEFAULT_SOFT_CAP", "TIER1_MAX_CHARS",
]
