"""把 Topic 终态交付写进回执箱，并投递到外部入口。

与 `flow.deliverables` 的分工：
· deliverables 负责"把产物集中成一个可校验的包"；
· 本模块负责"把这个包的存在、摘要和校验清单告诉提交者"。

投递是 at-least-once：默认 sink 写 `delivery-outbox/sent/<id>.json`，
可选 hook（`AGENT_STACK_DELIVERY_HOOK`）接收该 JSON 的路径做真正的
渠道发送。hook 失败按指数退避重试，超过上限转 dead，不静默丢。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

from agent_stack.store import delivery_outbox as OUTBOX
from agent_stack.store.jsonio import atomic_json, read_json_object
from agent_stack.store.topic import TopicPhase, TopicStore, now

# ── Topic 关闭 hook（可选观测/导出接线点）────────────────────────────
# flow 层不能反向 import apps（arch-map 分层锁），所以这里只提供注册表：
# 组合根（scripts/flow.py 等入口）在配置了外部后端时把适配器注册进来
# （如 apps.otel_pipeline.register_export_hook）。未注册任何 hook 时
# finalize_topic 行为与接线前逐字节一致；hook 失败只留痕、绝不阻塞交付、
# 不写 pending、不改收口结论。hook 签名 fn(store, topic) -> dict|None，
# 返回 dict 的 status/reason/spans/error 字段进事件账。
_TOPIC_CLOSED_HOOKS: list = []
_HOOKS_LOCK = threading.Lock()


def register_topic_closed_hook(fn) -> bool:
    """注册关闭 hook（按函数身份去重）。返回是否新增。"""
    with _HOOKS_LOCK:
        if any(h is fn for h in _TOPIC_CLOSED_HOOKS):
            return False
        _TOPIC_CLOSED_HOOKS.append(fn)
        return True


def clear_topic_closed_hooks() -> None:
    """清空 hook 注册表（测试隔离用）。"""
    with _HOOKS_LOCK:
        _TOPIC_CLOSED_HOOKS.clear()


def _run_topic_closed_hooks(store: TopicStore, topic: str) -> None:
    """终态收口成功后跑 hook。任何失败只写事件账，不上抛。"""
    with _HOOKS_LOCK:
        hooks = list(_TOPIC_CLOSED_HOOKS)
    if not hooks:
        return
    try:
        phase = store.load(topic).phase
    except Exception:  # noqa: swallow（读不到终态就不跑 hook，不能拖垮已完成的收口）
        return
    if phase not in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
        return
    for fn in hooks:
        name = getattr(fn, "__name__", type(fn).__name__)
        try:
            result = fn(store, topic)
            detail = result if isinstance(result, dict) else {}
            store.append_event(topic, {
                "event": "delivery.topic_closed_hook",
                "hook": name,
                "status": str(detail.get("status") or "ok"),
                "reason": str(detail.get("reason") or "")[:200],
                "spans": detail.get("spans"),
                "error": str(detail.get("error") or "")[:300],
            })
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（hook 失败留痕不阻塞交付）
            try:
                store.append_event(topic, {
                    "event": "delivery.topic_closed_hook_failed",
                    "hook": name,
                    "why": f"{type(exc).__name__}: {exc}"[:300]})
            except Exception:  # noqa: BLE001  # noqa: swallow（审计写失败不覆盖已完成的收口）
                pass


def _summary(dest: Path) -> str:
    for name in ("report.md", "README.md", "ASSEMBLY-REPORT.md"):
        path = dest / name
        try:
            body = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:  # noqa: swallow（报告文件缺失时继续找下一个候选）
            continue
        if body:
            return body[:1200]
    return ""


def _artifacts(manifest: dict | None) -> list[dict]:
    out: list[dict] = []
    for entry in (manifest or {}).get("files") or []:
        if not isinstance(entry, dict):
            continue
        out.append({"path": str(entry.get("path") or ""),
                    "bytes": int(entry.get("bytes") or 0),
                    "sha256": str(entry.get("sha256") or ""),
                    "source": str(entry.get("source") or "")})
        if len(out) >= OUTBOX.ARTIFACT_LIMIT:
            break
    report = (manifest or {}).get("report")
    if isinstance(report, dict) and len(out) < OUTBOX.ARTIFACT_LIMIT:
        out.append({"path": str(report.get("path") or "report.md"),
                    "bytes": int(report.get("bytes") or 0),
                    "sha256": str(report.get("sha256") or ""),
                    "source": "report"})
    return out


def _identity(key: str, request: dict | None, tag_value: str) -> str:
    """回执身份取值：请求索引行显式带了该键（哪怕空串 = 匿名请求）就以它
    为准，不能回落到 Topic tag 上的另一个请求身份（同名匿名与具名请求共用
    一个 reply_to 时，匿名行曾被填成具名请求的 request_id）；只有整条请求
    未知（request=None，如直接调 build_payload）时才从 tag 读。"""
    if isinstance(request, dict) and key in request:
        return str(request.get(key) or "")
    return str(tag_value or "")


def _load_manifest(topic: str, manifest: dict | None):
    if manifest is None:
        try:
            from agent_stack.flow import deliverables as DLV
            manifest = DLV.load_manifest(topic)
        except Exception:  # noqa: BLE001  # noqa: swallow（manifest补读失败记None，投递按无清单的既有路径处置）
            manifest = None
    return manifest


def _resolve_summary(dest: Path, t, error: str) -> str:
    summary = _summary(dest) if dest.is_dir() else ""
    if not summary:
        summary = str(t.closed_reason or error or t.goal or "")[:1200]
    return summary


def _resolve_outcome(outcome: str, t) -> str:
    return str(outcome or t.terminal_outcome or
               ("succeeded" if t.phase == TopicPhase.CLOSED.value
                else "failed")).lower()


def _normalize_completeness(raw) -> dict:
    completeness = dict(raw) if isinstance(raw, dict) else {}
    if not str(completeness.get("status") or ""):
        completeness = {"status": "unknown", "complete": False}
    return completeness


def _apply_completeness(resolved: str, completeness: dict,
                        summary: str) -> tuple[str, str]:
    # 任务终态与交付完整性是两件事：任务可以成功执行，但登记产物缺失时，
    # 对提交者必须如实降为 partial；任务本来 failed/cancelled 则不美化。
    if resolved == "succeeded" and completeness.get("status") != "complete":
        resolved = "partial"
    if completeness.get("status") != "complete":
        examples = completeness.get("examples") or []
        paths = [str(x.get("path") or "") for x in examples[:3]
                 if isinstance(x, dict) and x.get("path")]
        if completeness.get("status") == "unknown":
            warning = "[交付完整性：旧清单未记录完整性状态，不能视为已验证完整]\n"
        else:
            warning = (f"[交付完整性：{completeness.get('status')}，"
                       f"问题 {int(completeness.get('issue_count') or 0)} 项"
                       + (f"；例如 {', '.join(paths)}" if paths else "")
                       + "]\n")
        summary = warning + summary
    return resolved, summary


def build_payload(store: TopicStore, topic: str, *,
                  manifest: dict | None = None,
                  outcome: str = "", error: str = "",
                  request: dict | None = None) -> dict:
    """把终态 Topic 变成一行可投递的回执。只读，不写。

    `request` 来自 external_requests 索引；同一 Topic 的不同请求只替换
    request_id/reply_to，共享同一份目标、摘要、产物和验证结论。
    """
    manifest = _load_manifest(topic, manifest)
    t = store.load(topic)
    dest = Path(str((manifest or {}).get("dir")
                    or (store.dir(topic) / "workspace")))
    summary = _resolve_summary(dest, t, error)
    resolved = _resolve_outcome(outcome, t)
    completeness = _normalize_completeness(
        (manifest or {}).get("completeness"))
    resolved, summary = _apply_completeness(
        resolved, completeness, summary)
    return {
        "topic": t.name,
        "outcome": resolved,
        "completeness": completeness or {"status": "unknown"},
        "request_id": _identity("request_id", request, t.tag.request_id),
        "reply_to": _identity("reply_to", request, t.tag.reply_to),
        "goal": str(t.goal or ""),
        "summary": summary,
        "artifacts": _artifacts(manifest),
        "verify": (manifest or {}).get("verify"),
        "delivery_dir": str((manifest or {}).get("dir") or ""),
    }


def _marker_path(store: TopicStore, topic: str) -> Path:
    return store.dir(topic) / "delivery-finalized.json"


def _pending_path(store: TopicStore, topic: str) -> Path:
    return store.dir(topic) / "delivery-finalize-pending.json"


def _marker_key(t) -> str:
    return f"{t.phase}|{t.terminal_outcome}|{int(t.epoch or 0)}"


def _read_marker(path: Path) -> dict:
    return read_json_object(path)


def _write_marker(path: Path, data: dict) -> None:
    # marker 丢了只会让收口重跑一次（幂等）；半截 JSON 会让下一次读不到 key。
    atomic_json(path, data)


def default_sink(row: dict) -> dict:
    """默认投递：写 sent 副本；有 hook 时把 JSON 路径交给 hook。

    发送中的内部租约/时间戳不进外部副本；`sending` 快照对外记为
    `delivered`（这是交给收件端的回执）。崩溃重投的 `duplicate_risk` /
    `recovered_claims` / `duplicate_notice` 原样保留，供外部幂等去重。
    """
    snapshot = {k: v for k, v in row.items()
                if k not in ("delivery_lease", "sending_at")}
    if snapshot.get("state") == OUTBOX.SENDING:
        snapshot["state"] = OUTBOX.DELIVERED
    path = OUTBOX.save_sent(snapshot)
    hook = str(os.environ.get("AGENT_STACK_DELIVERY_HOOK") or "").strip()
    if hook:
        result = subprocess.run([hook, str(path)], capture_output=True,
                                text=True, timeout=30)
        if result.returncode != 0:
            raise RuntimeError(
                f"delivery hook rc={result.returncode}: "
                f"{(result.stderr or result.stdout or '').strip()[:300]}")
    # 出站 webhook（默认关闭）：失败抛带分类的异常，由 outbox 重试/死信，
    # 不把"本地 sent 副本已写"当成外部投递成功。
    webhook_evidence = _dispatch_webhooks(row)
    return {"path": str(path), "hook": bool(hook),
            "webhooks": webhook_evidence}


def _dispatch_webhooks(row: dict) -> dict:
    """把交付行投递给已启用的出站 webhook 端点。

    通道模块在 gateways 层（flow 允许向下依赖）；导入失败属于部署缺陷，
    按不可重试错误抛出而不是静默跳过——否则启用配置后会"假成功"。
    未启用/无端点时返回 enabled=False，不产生网络请求。
    """
    try:
        from agent_stack.gateways.external import outbound_webhook as WH
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（导入失败转成投递异常，由 outbox 如实记账）
        raise RuntimeError(
            f"出站 webhook 通道不可用：{type(exc).__name__}: {exc}") from exc
    return WH.dispatch_for_row(row)


_FINALIZE_LOCKS: dict[str, threading.RLock] = {}
_FINALIZE_LOCKS_GUARD = threading.Lock()


@contextmanager
def _finalize_lock(store: TopicStore, topic: str):
    """同一 Topic 的收口串行；不同 Topic 不互相等待慢 sink。"""
    from agent_stack.ports import filelock as FILELOCK

    path = store.dir(topic) / ".delivery-finalize.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(store.root / topic)
    with _FINALIZE_LOCKS_GUARD:
        lock = _FINALIZE_LOCKS.setdefault(key, threading.RLock())
    with lock:
        with open(path, "a+", encoding="utf-8") as fh:
            FILELOCK.lock(fh)
            try:
                yield
            finally:
                FILELOCK.unlock(fh)


def _record_recovered_claim(store, row: dict, prev_recovered: int) -> None:
    if int(row.get("recovered_claims") or 0) <= prev_recovered:
        return
    # 接管了租约过期的 sending 行：上一次发送结果未知，可能已送达。
    # 事件留痕 + 行上 duplicate_risk 标记，外部按 id 幂等去重。
    store.append_event(str(row.get("topic") or ""), {
        "event": "delivery.recovered", "id": row["id"],
        "attempts": row["attempts"], "duplicate_risk": True,
        "why": "上一次发送租约过期未落账（可能已发出）；本次投递标记为可能重复"})


def _webhook_audit_summary(evidence) -> list[dict]:
    """从 sink 证据里摘出可进 Topic 事件的脱敏 webhook 摘要（无密钥/签名）。"""
    if not isinstance(evidence, dict):
        return []
    wh = evidence.get("webhooks")
    if not isinstance(wh, dict) or not wh.get("enabled"):
        return []
    summary = []
    for ep in wh.get("endpoints") or []:
        if not isinstance(ep, dict):
            continue
        summary.append({
            "name": str(ep.get("name") or "")[:80],
            "event": str(ep.get("event") or "")[:80],
            "status": ep.get("status"),
            "attempts": ep.get("attempts"),
            "skipped": str(ep.get("skipped") or "")[:80],
            "error_category": str(ep.get("error_category") or "")[:40],
        })
    return summary[:16]


def _dispatch_with_lease(store, item: str, row: dict, token: str,
                         sink) -> dict:
    evidence = (sink or default_sink)(row)
    row, applied = OUTBOX.try_mark_delivered(
        item, evidence=json.dumps(evidence, ensure_ascii=False),
        lease_token=token)
    if not applied:
        # 租约已过期并被其他 worker 接管；只有本人完成 delivered
        # 迁移才能记 sent，不能把接管者的状态当成自己的结果。
        return row
    event = {
        "event": "delivery.sent", "id": row["id"],
        "state": row["state"], "attempts": row["attempts"],
        "duplicate_risk": bool(row.get("duplicate_risk"))}
    wh_summary = _webhook_audit_summary(evidence)
    if wh_summary:
        event["webhooks"] = wh_summary
    store.append_event(str(row.get("topic") or ""), event)
    return row


def _record_dispatch_failure(store, item: str, token: str, exc) -> dict:
    status_code = getattr(exc, "status_code", None) or getattr(
        exc, "code", None)
    headers = getattr(exc, "headers", None)
    retry_after = getattr(exc, "retry_after", None) or getattr(
        exc, "retry_after_s", None)
    # 通道异常自带的显式分类（如 3xx 不跟随、SSRF 拒绝、配置/密钥错误）
    # 优先于按状态码/文案的启发式分类；缺省仍由 outbox 自行判定。
    error_category = getattr(exc, "error_category", None)
    try:
        row, applied = OUTBOX.try_mark_attempt(
            item, f"{type(exc).__name__}: {exc}", lease_token=token,
            error_obj=exc, status_code=status_code, headers=headers,
            retry_after_s=retry_after, error_category=error_category)
    except Exception:  # noqa: BLE001（记账失败也要释放自己的租约）
        OUTBOX.release_claim(item, token)
        raise
    if not applied:
        # 旧 token 的失败记账被拒绝；即使接管者已经完成投递或退避，
        # 也不能把对方的 state/last_error 写成自己的 retry/dead。
        return row
    event = "delivery.dead" if row.get("state") == OUTBOX.DEAD \
        else "delivery.retry"
    store.append_event(str(row.get("topic") or ""), {
        "event": event, "id": row["id"], "attempts": row["attempts"],
        "error_category": str(row.get("last_error_category") or ""),
        "retry_after_s": row.get("last_retry_after_s"),
        "why": str(row.get("last_error") or "")[:240]})
    return row


def dispatch_one(row: dict, store: TopicStore | None = None, *,
                 sink=None, owner: str = "", force: bool = True) -> dict:
    """投递一行；发送前抢占行级租约，避免并发重复调用外部 sink。

    `force=True`（默认，人工/即时重试语义）绕过退避；自动收口路径
    `_enqueue_delivery_rows` 必须传 `force=False`，让仍在退避期的行
    不被自动路径提前重投（遵守退避）。
    """
    store = store or TopicStore()
    item = str(row.get("id") or "")
    # dispatch_one 是显式投递指定行（人工/即时重试），force 绕退避；
    # dispatch_due 已走 due() 过滤，不受影响；自动路径传 force=False。
    prev_recovered = int((row or {}).get("recovered_claims") or 0)
    claimed = OUTBOX.claim(
        item, owner=owner or f"dispatch:{os.getpid()}:{uuid.uuid4().hex[:8]}",
        force=force)
    if claimed is None:
        return OUTBOX.load(item) or row
    row = claimed
    _record_recovered_claim(store, row, prev_recovered)
    token = str((row.get("delivery_lease") or {}).get("token") or "")
    try:
        return _dispatch_with_lease(store, item, row, token, sink)
    except Exception as exc:  # noqa: BLE001
        return _record_dispatch_failure(store, item, token, exc)


def submit_external(goal: str, *, store: TopicStore | None = None,
                    sink=None, **kwargs):
    """外部提交的应用层编排：受理请求；若落入终态 Topic，立即补回执。

    gateways 层不得反向 import flow，因此由 HTTP/插件入口调用本函数。
    收口失败只写审计事件，不把已经受理的提交改成失败；后续对账仍可重试。
    """
    from agent_stack.gateways.external import api as EXT

    store = store or TopicStore()
    result = EXT.submit(goal, store=store, **kwargs)
    topic = str(result.topic or "")
    if result.ok and topic:
        try:
            row = store.load(topic)
            if row.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
                finalize_topic(store, topic, collect=False, sink=sink)
        except Exception as exc:  # noqa: BLE001（回执可由对账/CLI 重试，提交本身已成功）
            try:
                store.append_event(topic, {
                    "event": "delivery.finalize_after_submit_failed",
                    "request_id": str(kwargs.get("request_id") or "")[:200],
                    "why": f"{type(exc).__name__}: {exc}"[:240]})
            except Exception:  # noqa: BLE001  # noqa: swallow（审计写入失败只丢这次补记，不覆盖提交成功和原收口异常；后续对账仍可重试回执）
                pass
    return result


def finalize_topic(store: TopicStore, topic: str, *, force: bool = False,
                   collect: bool = True, sink=None) -> dict:
    """Topic 终态收口：集中交付 → 入回执箱 → 立即尝试投递。

    默认只对外部来源或显式 `reply_to` 的 Topic 入箱；内部 Topic 由
    deliverable 页面/CLI 查看，不需要回执。`force=True` 用于 CLI 补发。
    幂等：同一 phase/outcome/epoch/request_id 只收口一次；重开后再关闭会
    重新入箱。同一 Topic 的多个 request_id 分别生成回执行，返回首个/主行，
    其余行也会入箱并尝试投递。
    失败时写持久 pending 标记并原样抛出，由 runner 对账/下一拍自动重试。
    """
    try:
        with _finalize_lock(store, topic):
            out = _finalize_topic_locked(
                store, topic, force=force, collect=collect, sink=sink)
    except Exception as exc:  # noqa: BLE001
        _mark_pending(store, topic, collect=collect, error=exc)
        raise
    _clear_pending(store, topic)
    # 可选观测导出（OTel 等）：收口已成功才跑，失败不回滚、不写 pending。
    _run_topic_closed_hooks(store, topic)
    return out


def mark_finalize_pending(store: TopicStore, topic: str, *,
                          collect: bool = True,
                          reason: str = "topic_terminal") -> None:
    """Topic 翻入终态之前先落持久收口意图，覆盖「改相位后、收口前」的崩溃窗口。

    异常路径有 `_mark_pending`，但进程被 kill -9 时不经过 except；先写
    marker 让下一拍的 `retry_pending_finalize` 自动把收口补齐。收口成功由
    `finalize_topic` 的 `_clear_pending` 清掉；重复调用幂等。
    """
    path = _pending_path(store, topic)
    previous = _read_marker(path)
    _write_marker(path, {
        "topic": topic,
        "collect": bool(collect),
        "state": "pending",
        "reason": str(reason or "topic_terminal")[:80],
        "attempts": int(previous.get("attempts") or 0),
        "first_pending_at": previous.get("first_pending_at") or now(),
        "updated_at": now(),
    })


def _mark_pending(store: TopicStore, topic: str, *, collect: bool,
                  error: BaseException) -> None:
    path = _pending_path(store, topic)
    previous = _read_marker(path)
    try:
        _write_marker(path, {
            "topic": topic,
            "collect": bool(collect),
            "attempts": int(previous.get("attempts") or 0) + 1,
            "last_error": f"{type(error).__name__}: {error}"[:300],
            "first_failed_at": previous.get("first_failed_at") or now(),
            "updated_at": now(),
        })
    except Exception:  # noqa: BLE001  # noqa: swallow（pending 标记写失败不能掩盖原始收口异常，下一拍仍由收口点或对账重试）
        pass


def _clear_pending(store: TopicStore, topic: str) -> None:
    try:
        _pending_path(store, topic).unlink(missing_ok=True)
    except OSError:  # noqa: swallow（清理失败时 pending 残留只会让下一拍幂等重试一次，不影响已完成的收口）
        pass


def _topic_requests(store: TopicStore, topic: str, t) -> list[dict]:
    from agent_stack.store import external_requests as REQ
    requests = REQ.for_topic(store, topic)
    if not requests and (str(t.tag.request_id or "") or str(t.tag.reply_to or "")):
        old_rid = str(t.tag.request_id or "")
        old_reply = str(t.tag.reply_to or "")
        identity = old_rid or (REQ.legacy_key(topic, old_reply) if old_reply else topic)
        requests = [{"request_id": old_rid, "reply_to": old_reply,
                     "request_key": identity}]
    return requests


def _finalize_plain_topic(store: TopicStore, topic: str, t, requests: list[dict],
                          *, force: bool, collect: bool) -> bool:
    if force or str(t.tag.origin) == "external" or requests:
        return False
    if collect:
        from agent_stack.flow import deliverables as DLV
        try:
            DLV.collect(store, topic)
        except Exception as exc:  # noqa: BLE001
            store.append_event(topic, {
                "event": "delivery.collect_failed",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
            raise
    return True


def _prior_records(previous: dict) -> list[dict]:
    """汇总历史行：规范化 rows、补入顶层 id 作为合成记录。"""
    prior_rows = previous.get("rows") or []
    if not isinstance(prior_rows, list):
        prior_rows = []
    prior_row_ids = {str(x.get("id") or "") for x in prior_rows
                     if isinstance(x, dict) and x.get("id")}
    if previous.get("id"):
        prior_row_ids.add(str(previous["id"]))
    prior_records = [x for x in prior_rows if isinstance(x, dict)]
    prior_records.extend({"id": row_id} for row_id in prior_row_ids)
    return prior_records


def _index_prior_record(x: dict, topic: str,
                        prior_by_rid: dict[str, str], REQ) -> None:
    row_id = str(x.get("id") or "")
    saved = OUTBOX.load(row_id) if row_id else {}
    source = {**x, **saved}
    keys = {str(source.get("request_key") or ""),
            str(source.get("idempotency_key") or ""),
            str(source.get("request_id") or "")}
    reply = str(source.get("reply_to") or x.get("reply_to") or "")
    source_rid = str(source.get("request_id") or "")
    if reply and not source_rid:
        keys.add(REQ.legacy_key(topic, reply))
    if not source_rid and not reply:
        keys.add(topic)
    for identity in keys:
        if identity and row_id:
            prior_by_rid[identity] = row_id


def _prior_delivery_index(previous: dict, topic: str) -> dict[str, str]:
    from agent_stack.store import external_requests as REQ
    prior_records = _prior_records(previous)
    prior_by_rid: dict[str, str] = {}
    for x in prior_records:
        _index_prior_record(x, topic, prior_by_rid, REQ)
    return prior_by_rid


def _collect_final_manifest(store: TopicStore, topic: str, *, collect: bool):
    from agent_stack.flow import deliverables as DLV
    if collect:
        try:
            manifest = DLV.collect(store, topic)
        except Exception as exc:  # noqa: BLE001
            store.append_event(topic, {
                "event": "delivery.collect_failed",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
            raise
    else:
        try:
            manifest = DLV.load_manifest(topic)
        except Exception:  # noqa: BLE001  # noqa: swallow（收集后manifest重读失败记None，最终按空清单返回）
            manifest = None
    return manifest if isinstance(manifest, dict) else {}


def _enqueue_delivery_rows(store: TopicStore, topic: str, requests: list[dict],
                           manifest: dict, *, force: bool, key: str,
                           previous: dict, prior_by_rid: dict[str, str],
                           sink) -> list[dict]:
    rows = []
    for request in requests:
        rid = str(request.get("request_id") or "")
        identity = str(request.get("request_key") or rid)
        if not force and previous.get("key") == key and identity in prior_by_rid:
            existing = OUTBOX.load(prior_by_rid[identity])
            if existing:
                rows.append(existing)
                continue
        payload = build_payload(store, topic, manifest=manifest, request=request)
        delivery_key = identity or payload["request_id"] or topic
        row = OUTBOX.enqueue(
            topic, outcome=payload["outcome"],
            request_id=payload["request_id"], reply_to=payload["reply_to"],
            idempotency_key=delivery_key,
            summary=payload["summary"], artifacts=payload["artifacts"],
            verify=payload["verify"], delivery_dir=payload["delivery_dir"],
            goal=payload["goal"], completeness=payload.get("completeness"))
        store.append_event(topic, {"event": "delivery.queued", "id": row["id"],
                                   "request_id": rid,
                                   "request_key": identity,
                                   "outcome": row.get("outcome"),
                                   "reply_to": row.get("reply_to"),
                                   "artifacts": len(row.get("artifacts") or [])})
        if row.get("state") in (OUTBOX.QUEUED, OUTBOX.SENDING):
            row = dispatch_one(row, store, sink=sink, force=force)
        rows.append(row)
    return rows


def _merge_delivery_marker(marker: Path, key: str, requests: list[dict],
                           rows: list[dict], primary: dict) -> None:
    latest = _read_marker(marker)
    merged: dict[str, dict] = {}
    if latest.get("key") == key:
        for item in latest.get("rows") or []:
            if isinstance(item, dict):
                merged[str(item.get("request_id")
                           or item.get("request_key") or "")] = item
    for request, row in zip(requests, rows):
        identity = str(request.get("request_key") or row.get("request_id") or "")
        merged[identity] = {
            "request_id": str(row.get("request_id") or ""),
            "request_key": identity,
            "id": row.get("id", ""), "outcome": row.get("outcome", "")}
    _write_marker(marker, {
        "key": key, "id": primary.get("id", ""),
        "outcome": primary.get("outcome"), "at": now(),
        "rows": list(merged.values()),
    })


def _finalize_topic_locked(store: TopicStore, topic: str, *, force: bool,
                           collect: bool, sink=None) -> dict:
    t = store.load(topic)
    if t.phase not in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
        return {}
    requests = _topic_requests(store, topic, t)
    if _finalize_plain_topic(store, topic, t, requests,
                             force=force, collect=collect):
        return {}
    marker = _marker_path(store, topic)
    key = _marker_key(t)
    previous = _read_marker(marker)
    prior_by_rid = _prior_delivery_index(previous, topic)
    if not requests and previous.get("key") == key and previous.get("id") and not force:
        row = OUTBOX.load(str(previous["id"]))
        if row:
            return row
    manifest = _collect_final_manifest(store, topic, collect=collect)
    requests = requests or [{"request_id": "", "reply_to": ""}]
    rows = _enqueue_delivery_rows(
        store, topic, requests, manifest, force=force, key=key,
        previous=previous, prior_by_rid=prior_by_rid, sink=sink)
    primary = rows[0] if rows else {}
    _merge_delivery_marker(marker, key, requests, rows, primary)
    return primary


def retry_pending_finalize(store: TopicStore | None = None, *, limit: int = 8,
                           sink=None) -> dict:
    """对账：重试上次收口失败的终态 Topic；单个失败不影响其余。"""
    store = store or TopicStore()
    recovered, failed, skipped = 0, 0, 0
    topics: list[dict] = []
    paths = sorted(Path(store.root).glob("*/delivery-finalize-pending.json"))
    for path in paths[:max(0, int(limit))]:
        topic = path.parent.name
        pending = _read_marker(path)
        try:
            t = store.load(topic)
            if t.phase not in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
                # Topic 已重开/仍在运行：旧 pending 不再适用，等下次关单
                # 收口时重新落盘，不能拿旧的失败标记干扰运行中的任务。
                _clear_pending(store, topic)
                skipped += 1
                topics.append({"topic": topic, "status": "skipped",
                               "why": f"phase={t.phase}"})
                continue
            out = finalize_topic(store, topic,
                                 collect=bool(pending.get("collect", True)),
                                 sink=sink)
            if out:
                recovered += 1
                topics.append({"topic": topic, "status": "recovered",
                               "id": str(out.get("id") or ""),
                               "outcome": str(out.get("outcome") or "")})
            else:
                skipped += 1
                topics.append({"topic": topic, "status": "skipped",
                               "why": "not_applicable"})
        except Exception as exc:  # noqa: BLE001
            failed += 1
            topics.append({"topic": topic, "status": "failed",
                           "why": f"{type(exc).__name__}: {exc}"[:200]})
    return {"ok": True, "recovered": recovered, "failed": failed,
            "skipped": skipped, "topics": topics, "pending": len(paths)}


def dispatch_due(store: TopicStore | None = None, *, limit: int = 16,
                 sink=None) -> dict:
    """投递所有到期的回执。单个失败不影响其余。"""
    store = store or TopicStore()
    sent, failed = 0, 0
    for row in OUTBOX.due(limit=limit):
        out = dispatch_one(row, store, sink=sink)
        if out.get("state") == OUTBOX.DELIVERED:
            sent += 1
        else:
            failed += 1
    return {"ok": True, "sent": sent, "failed": failed,
            "queued": len(OUTBOX.list(state=OUTBOX.QUEUED, limit=10_000)),
            "sending": len(OUTBOX.list(state=OUTBOX.SENDING, limit=10_000))}


__all__ = ["build_payload", "clear_topic_closed_hooks", "default_sink",
           "dispatch_due", "dispatch_one", "finalize_topic",
           "mark_finalize_pending", "register_topic_closed_hook",
           "retry_pending_finalize"]
