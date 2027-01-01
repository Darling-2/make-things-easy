"""失败子 Unit 的结构化处置通道（partial_delivery.json）。

为什么需要这个模块
------------------
`_waiting_children` 把失败子 Unit 的缺口写进父节点 private 区的
`partial_delivery.json`，并要求父级显式落 disposition（degraded / pruned /
replaced_by）才能通过评分卡 `tree` 检查。但此前没有任何写入口：父级
executor 在 workspace 里工作，无法改 topic private 文件；结果只能靠人工
手改 JSON，正常流程里"显式降级"走不通。

两条写入路径共用本模块的校验与落盘：
  · 父级 executor 在最终回复末尾附 ``PARTIAL_DISPOSITION_JSON:`` 声明；
  · 控制面/测试直接调 :func:`apply_entries`。

校验口径与 ``delivery_standard.partial_dispositions`` 一致：只能处置本父级
partial_delivery.json 里已列出的失败子 Unit；degraded/pruned 必须有非空
未满足验收清单；replaced_by 必须指向 COMPLETED 的 Unit。非法声明整批拒绝
（不部分应用），并落事件留痕。
"""
from __future__ import annotations

import json
import re
import time

from agent_stack.flow.delivery_standard import PARTIAL_DISPOSITIONS
from agent_stack.store.jsonio import atomic_json, read_json

MARKER = "PARTIAL_DISPOSITION_JSON"
REQUEST_NAME = "partial_disposition.json"


def parse_disposition_data(data) -> tuple[list[dict] | None, list[str]]:
    """校验已解码的处置对象（内联文本与受控文件通道共用）。"""
    if not isinstance(data, dict):
        return None, ["PARTIAL_DISPOSITION_JSON 必须是对象"]
    items = data.get("failed")
    if not isinstance(items, list) or not items:
        return None, ["PARTIAL_DISPOSITION_JSON.failed 必须是非空数组"]
    out: list[dict] = []
    problems: list[str] = []
    for i, item in enumerate(items):
        row, item_problems = _parse_failed_item(i, item)
        problems.extend(item_problems)
        if row is not None:
            out.append(row)
    if problems:
        return None, problems
    return out, []


def _extract_disposition_json(text) -> tuple[object, str | None, bool]:
    """定位最后一个 marker 并 raw_decode；返回 (data, error, found)。

    未出现 marker 时 found=False；出现但 JSON 非法时 error 为中文问题。
    容忍 JSON 后面的 Markdown 围栏或后续标记文本。
    """
    raw = str(text or "")
    pos = raw.rfind(MARKER)
    if pos < 0:
        return None, None, False
    payload = raw[pos + len(MARKER):].lstrip()
    payload = re.sub(r"^[:：]\s*", "", payload)
    payload = re.sub(r"^```(?:json)?\s*", "", payload)
    try:
        data, _end = json.JSONDecoder().raw_decode(payload)
    except (TypeError, ValueError) as exc:
        return None, f"PARTIAL_DISPOSITION_JSON 不是合法 JSON：{exc}", True
    return data, None, True


def _parse_failed_item(i: int, item) -> tuple[dict | None, list[str]]:
    """校验单个 failed 条目。

    非对象返回 (None, [问题])；对象即使缺字段/处置非法也仍构造行
    （问题由调用方汇总后整体拒绝），unmet_acceptance 类型错时清空。
    """
    if not isinstance(item, dict):
        return None, [f"failed[{i}] 必须是对象"]
    problems: list[str] = []
    uid = str(item.get("unit_id") or "").strip()
    disp = str(item.get("disposition") or "").strip()
    if not uid:
        problems.append(f"failed[{i}] 缺 unit_id")
    if disp not in PARTIAL_DISPOSITIONS:
        problems.append(f"failed[{i}] disposition 不合法：{disp!r}")
    unmet = item.get("unmet_acceptance")
    if unmet is not None and not isinstance(unmet, list):
        problems.append(f"failed[{i}] unmet_acceptance 必须是数组")
        unmet = []
    row = {
        "unit_id": uid, "disposition": disp,
        "unmet_acceptance": [str(x).strip() for x in (unmet or [])
                             if str(x).strip()],
        "replaced_by": str(item.get("replaced_by") or "").strip(),
    }
    return row, problems


def parse_disposition_request(text) -> tuple[list[dict] | None, list[str]]:
    """解析输出中的 PARTIAL_DISPOSITION_JSON 标记。

    返回 (entries, problems)。未出现标记 → (None, [])；出现但结构非法 →
    (None, problems)。容忍 JSON 后面的 Markdown 围栏或后续标记文本。
    """
    data, error, found = _extract_disposition_json(text)
    if not found:
        return None, []
    if error is not None:
        return None, [error]
    return parse_disposition_data(data)


def _load_partial_file(path):
    if not path.is_file():
        return None, None, None, {
            "applied": [],
            "problems": ["没有 partial_delivery.json（无失败子 Unit 待处置）"]}
    rec = read_json(path, None, errors="replace")
    if not isinstance(rec, dict):
        return None, None, None, {
            "applied": [], "problems": ["partial_delivery.json 不是对象"]}
    failed_rows = rec.get("failed")
    if not isinstance(failed_rows, list) or not failed_rows:
        return None, None, None, {
            "applied": [], "problems": ["partial_delivery.json 没有 failed 记录"]}
    rows = [dict(r) for r in failed_rows if isinstance(r, dict)]
    idx_by_id = {str(r.get("unit_id") or ""): i
                 for i, r in enumerate(rows)
                 if str(r.get("unit_id") or "")}
    return rec, rows, idx_by_id, None


def _replacement_problem(uid: str, repl: str, by_unit: dict,
                         parent_id: str) -> str:
    if not repl:
        return f"{uid}: replaced_by 缺替代 Unit ID"
    ru = by_unit.get(repl)
    if (ru is None or str(ru.phase or "") != "COMPLETED"
            or ru.control_state == "retired"
            or str(ru.superseded_by or "")
            or str(ru.parent_id or "") != str(parent_id)
            or repl == uid):
        return f"{uid}: replaced_by={repl} 不是本父级活跃的已完成替代 Unit"
    return ""


def _resolve_partial_unit(entry: dict, *, rows: list, idx_by_id: dict,
                          by_unit: dict, parent_id: str, seen: set,
                          problems: list[str]):
    uid = str(entry.get("unit_id") or "").strip()
    if not uid:
        problems.append("处置条目缺 unit_id")
        return None, None
    if uid in seen:
        problems.append(f"重复处置同一失败子 Unit：{uid}")
        return None, None
    seen.add(uid)
    if uid not in idx_by_id:
        problems.append(f"不是本父级的失败子 Unit：{uid}")
        return None, None
    fu = by_unit.get(uid)
    if fu is None:
        problems.append(f"{uid}: Unit 账本中不存在")
        return None, None
    if str(fu.parent_id or "") != str(parent_id):
        problems.append(f"{uid}: 归属父 Unit 不是 {parent_id}")
        return None, None
    return uid, rows[idx_by_id[uid]]


def _partial_disposition(uid: str, entry: dict, row: dict, *, by_unit: dict,
                         parent_id: str, problems: list[str]):
    disp = str(entry.get("disposition") or "").strip()
    if disp not in PARTIAL_DISPOSITIONS:
        problems.append(f"{uid}: disposition 不合法：{disp!r}")
        return None
    unmet = [str(x).strip() for x in (entry.get("unmet_acceptance") or [])
             if str(x).strip()]
    if not unmet:
        unmet = [str(x).strip() for x in
                 (row.get("unmet_acceptance") or []) if str(x).strip()]
    if disp in ("degraded", "pruned") and not unmet:
        problems.append(f"{uid}: {disp} 必须列出未满足验收清单")
        return None
    repl = str(entry.get("replaced_by") or "").strip()
    if disp == "replaced_by":
        why = _replacement_problem(uid, repl, by_unit, parent_id)
        if why:
            problems.append(why)
            return None
    return disp, unmet, repl


def _validate_partial_entry(entry: dict, *, rows: list, idx_by_id: dict,
                            by_unit: dict, parent_id: str, seen: set,
                            problems: list[str], source: str):
    uid, row = _resolve_partial_unit(
        entry, rows=rows, idx_by_id=idx_by_id, by_unit=by_unit,
        parent_id=parent_id, seen=seen, problems=problems)
    if uid is None:
        return None
    checked = _partial_disposition(
        uid, entry, row, by_unit=by_unit, parent_id=parent_id,
        problems=problems)
    if checked is None:
        return None
    disp, unmet, repl = checked
    row.update({
        "disposition": disp,
        "unmet_acceptance": unmet[:20],
        "replaced_by": repl if disp == "replaced_by" else "",
        "disposed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "disposed_source": str(source or "parent")[:40],
    })
    return {"unit_id": uid, "disposition": disp,
            "replaced_by": row["replaced_by"]}


def apply_entries(store, topic: str, parent_id: str, entries: list[dict], *,
                  source: str = "parent") -> dict:
    """把处置声明写入父节点 partial_delivery.json（整批校验后一次落盘）。"""
    from agent_stack.store.quad import QuadStore
    qs = QuadStore(store, topic)
    node = store.dir(topic) / "nodes" / parent_id
    path = node / "partial_delivery.json"
    rec, rows, idx_by_id, early = _load_partial_file(path)
    if early is not None:
        return early
    try:
        by_unit = {u.unit_id: u for u in qs.list()}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到账本=校验不了替代者，按拒绝上报）
        return {"applied": [],
                "problems": [f"Unit 账本读不出：{type(exc).__name__}: {exc}"]}
    applied: list[dict] = []
    problems: list[str] = []
    seen: set[str] = set()
    for entry in entries or []:
        item = _validate_partial_entry(
            entry, rows=rows, idx_by_id=idx_by_id, by_unit=by_unit,
            parent_id=parent_id, seen=seen, problems=problems, source=source)
        if item is not None:
            applied.append(item)
    if problems:
        return {"applied": [], "problems": problems}
    if not applied:
        return {"applied": [], "problems": ["没有可应用的处置条目"]}
    rec = {**rec, "failed": rows}
    atomic_json(path, rec, indent=2, sort_keys=True, trailing_newline=True)
    try:
        qs.append_event(parent_id, {
            "event": "unit.partial.disposition_applied",
            "source": str(source or "parent")[:40],
            "applied": applied})
    except Exception:  # noqa: BLE001  # noqa: swallow（事件写入失败不回滚已落盘处置）
        pass
    return {"applied": applied, "problems": []}

def _load_failed_rows(store, topic: str, parent_id: str):
    """读父节点 partial_delivery.json 的 failed 行；无文件/形状非法/空时返回 None。"""
    path = store.dir(topic) / "nodes" / parent_id / "partial_delivery.json"
    if not path.is_file():
        return None
    rec = read_json(path, None, errors="replace")
    if not isinstance(rec, dict) or not isinstance(rec.get("failed"), list):
        return None
    failed_rows = [r for r in rec.get("failed") or [] if isinstance(r, dict)]
    if not failed_rows:
        return None
    return failed_rows


def _legal_dispositions(store, topic: str) -> dict:
    """读合法处置集合；账本不可读时按空集处理（继续解析输出）。"""
    try:
        from agent_stack.flow.delivery_standard import partial_dispositions
        from agent_stack.store.quad import QuadStore
        return partial_dispositions(
            store, topic, QuadStore(store, topic).list())
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到账本按仍需处置继续解析输出）
        return {}


def _collect_file_declarations(topic: str):
    """从受控请求文件读部分交付处置；无 topic 或文件不存在返回 None。"""
    if not str(topic or "").strip():
        return None
    from agent_stack.flow import quad_delegation as QDL
    from agent_stack.flow import workspace as WS
    path = QDL.request_path(WS.topic_workspace(str(topic)), REQUEST_NAME)
    raw, read_err = QDL.consume_request_file(
        path, tag="partial-disposition")
    if read_err:
        return [], [read_err]
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return [], [f"处置请求文件不是合法 JSON：{exc}"]
    entries, problems = parse_disposition_data(data)
    if problems:
        return [], [f"处置请求文件无效：{p}" for p in problems]
    return entries or [], []


def _collect_declarations(tasks: list, runs: dict, topic: str = ""):
    """从受控文件优先、内联输出兜底收集处置条目与解析问题。"""
    from_file = _collect_file_declarations(topic)
    if from_file is not None:
        return from_file
    entries: list[dict] = []
    problems: list[str] = []
    for task in tasks or []:
        if not isinstance(task, dict) or task.get("kind") != "executor":
            continue
        row = (runs or {}).get(task.get("id")) or {}
        if not isinstance(row, dict) or row.get("status") != "completed":
            continue
        req, found = parse_disposition_request(row.get("output"))
        if found:
            problems.extend(f"{task.get('id')}: {x}" for x in found)
        elif req:
            entries.extend(req)
    return entries, problems


def _append_rejection_event(store, topic: str, parent_id: str,
                            problems: list) -> None:
    try:
        from agent_stack.store.quad import QuadStore
        QuadStore(store, topic).append_event(parent_id, {
            "event": "unit.partial.disposition_rejected",
            "problems": list(problems)[:6]})
    except Exception:  # noqa: BLE001  # noqa: swallow（留痕失败不阻断执行）
        pass


def apply_from_outputs(store, topic: str, parent_id: str, role: str,
                       tasks: list, runs: dict, *,
                       source: str = "parent") -> int:
    """执行期解析父级 executor 输出里的处置声明并落盘，返回应用条数。

    只在父节点已有 partial_delivery.json 且尚有失败子 Unit 未处置时工作；
    声明非法时整批拒绝并落事件，不阻断执行（评分卡 tree 检查仍会硬拦）。
    """
    if role != "executor":
        return 0
    failed_rows = _load_failed_rows(store, topic, parent_id)
    if failed_rows is None:
        return 0
    legal = _legal_dispositions(store, topic)
    failed_ids = [str(r.get("unit_id") or "").strip()
                  for r in failed_rows
                  if str(r.get("unit_id") or "").strip()]
    if failed_ids and all(uid in legal for uid in failed_ids):
        return 0
    entries, problems = _collect_declarations(tasks, runs, topic)
    if problems:
        _append_rejection_event(store, topic, parent_id, problems)
        return 0
    if not entries:
        return 0
    out = apply_entries(store, topic, parent_id, entries, source=source)
    if out.get("problems"):
        _append_rejection_event(
            store, topic, parent_id, list(out["problems"]))
        return 0
    return len(out.get("applied") or [])


def apply_from_outputs_safe(store, topic: str, parent_id: str, role: str,
                            tasks: list, runs: dict) -> int:
    """runner 调用入口：任何解析/落盘异常只留痕，不阻断执行。"""
    try:
        return apply_from_outputs(store, topic, parent_id, role, tasks, runs)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（处置解析失败不阻断执行）
        try:
            from agent_stack.store.quad import QuadStore
            QuadStore(store, topic).append_event(parent_id, {
                "event": "unit.partial.disposition_error",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        except Exception:  # noqa: BLE001  # noqa: swallow（留痕失败不阻断执行）
            pass
        return 0


def _main(argv=None) -> int:
    """人工/脚本入口：python -m agent_stack.flow.partial_delivery ..."""
    import argparse

    from agent_stack.store.topic import TopicStore
    ap = argparse.ArgumentParser(
        prog="partial_delivery",
        description="写入失败子 Unit 的结构化处置（partial_delivery.json）")
    ap.add_argument("--topic", required=True)
    ap.add_argument("--parent", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--disposition", required=True, choices=list(PARTIAL_DISPOSITIONS))
    ap.add_argument("--unmet", action="append", default=[])
    ap.add_argument("--replaced-by", default="")
    a = ap.parse_args(argv)
    out = apply_entries(
        TopicStore(), a.topic, a.parent,
        [{"unit_id": a.unit, "disposition": a.disposition,
          "unmet_acceptance": a.unmet, "replaced_by": a.replaced_by}],
        source="cli")
    if out.get("problems"):
        for p in out["problems"]:
            print(f"✗ {p}")
        return 1
    print(f"✓ 已处置 {a.unit}: {a.disposition}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())


__all__ = ["MARKER", "REQUEST_NAME", "parse_disposition_data",
           "parse_disposition_request", "apply_entries",
           "apply_from_outputs", "apply_from_outputs_safe"]