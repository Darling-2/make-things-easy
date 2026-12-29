"""外部提交入口 —— gateways 层，**不依赖 flow / agents**。

为什么要单独一份，而不是调 `flow/intake.submit`
----------------------------------------------
分层是单向的：`contracts → ports → runtime → gateways → agents → flow`。
`gateways/external` 在 flow **之下**，向上 import flow 会形成环，也会被
WP2 的分层 AST 锁判违规。

能这么切的事实依据：抢占的**账本动作**在 store 层
（`TopicStore.pause_lower`，2026-11-05 下沉）——gateways 不许 import flow，
但 store 随便用。2026-11-05 起外部与人**同档 P0**（用户设计：两条正式入口
同一优先队列，可手动调序），所以提交成功后同样触发抢占：把在飞的更低
优先级 topic 标记为暂停（只标记不打断，让位发生在阶段边界）。
打标签 + 建 topic + 建工作区 + 抢占，全部是 store 原语。

与 flow/intake 共用同一套 store 原语 = "走同一套打标签与优先级"，
不是复制一份逻辑。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from agent_stack.contracts import Origin, Topic, TopicPhase
from agent_stack.limits import intake_admission, unit_budget
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBS
from agent_stack.store.jsonio import atomic_json, read_json_object
from agent_stack.store.topic import (
    TopicStore, resolve_topic_name, slug, tag_for)

#: 与 flow/intake 同一份受理 journal（同文件名、同字段口径）：两条入口
#: 谁先崩溃，另一条重提都能续完未尽步骤。gateways 不能 import flow
#: （分层单向），所以锁文件路径/ journal 形状/磁盘闸阈值在这里按同一
#: 口径实现——改 flow 侧口径时必须同步这里，反之亦然。
INTAKE_JOURNAL = "intake-journal.json"
ENV_MIN_FREE_MB = "AGENT_STACK_INTAKE_MIN_FREE_MB"
ENV_MIN_FREE_PCT = "AGENT_STACK_INTAKE_MIN_FREE_PCT"


@contextmanager
def _candidate_lock(store: TopicStore, candidate: str):
    """与 flow/intake 同一把候选名提交锁（同一锁文件）。

    外部与人入口同名并发提交在此串行化：resolve/exists/created/stamp
    全在锁内重做，不双建根 Unit、不互相覆盖。不同候选名互不阻塞。
    """
    safe = store.dir(candidate).name
    path = store.root / ".intake-locks" / f"{safe}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        FILELOCK.lock(fh)
        try:
            yield
        finally:
            FILELOCK.unlock(fh)


def _disk_gate(store: TopicStore, *, candidate: str) -> None:
    """新受理磁盘水位闸（与 flow/intake 同阈值口径，fail-closed）。

    只闸新 topic：同目标续提/已受理推进不走这里。查不到可用空间
    按拒绝处理并说明，不假装够。
    """
    def _env_float(name: str) -> float | None:  # noqa: dup（分层不允许 gateways import flow，磁盘闸口径与 flow/intake 同形；下沉共享模块后删此副本）
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:  # noqa: swallow（配置写错回退缺省，不静默关闸）
            return None

    root = Path(store.root)
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError as exc:
        raise ValueError(
            f"磁盘水位查不到（{probe}：{exc}），拒绝新受理；"
            "先确认数据根可用再提交") from exc
    mb = _env_float(ENV_MIN_FREE_MB)
    pct = _env_float(ENV_MIN_FREE_PCT)
    if mb is not None or pct is not None:
        need = 0
        if mb is not None and mb > 0:
            need = max(need, int(mb * 1024 * 1024))
        if pct is not None and pct > 0:
            need = max(need, int(usage.total * pct / 100.0))
    else:
        need = min(max(256 * 1024 * 1024, int(usage.total * 0.05)),
                   1024 * 1024 * 1024)
    if need <= 0 or usage.free >= need:
        return
    OBS.log_event(OBS.get_logger(__name__), "intake.rejected",
                  level=OBS.WARNING, topic=candidate,
                  origin=Origin.EXTERNAL.value, reason="disk_low",
                  free_mb=usage.free // (1024 * 1024),
                  need_mb=need // (1024 * 1024))
    OBS.counter("intake_rejected", {"reason": "disk_low"})
    raise ValueError(
        f"磁盘低水位：数据根 {probe} 只剩 "
        f"{usage.free // (1024 * 1024)}MB，低于新受理阈值 "
        f"{need // (1024 * 1024)}MB；拒绝新受理（已受理 topic "
        f"推进不受影响）。清理磁盘或调 "
        f"{ENV_MIN_FREE_MB}/{ENV_MIN_FREE_PCT} 后再提交")


@dataclass
class ExternalIntakeResult:
    topic: Topic
    created: bool
    priority: int

    @property
    def ok(self) -> bool:
        return bool(self.topic.name)


def _prior_submission_topic(store: TopicStore, prior: dict, rid: str,
                            goal: str, tname: str, REQ):
    if prior.get("goal_sha256") != REQ.goal_digest(goal):
        raise ValueError(
            f"request_id {rid!r} 已用于另一个目标，拒绝覆盖原请求")
    tname = str(prior.get("topic") or tname)
    if not store.exists(tname):
        raise RuntimeError(
            f"request_id {rid!r} 关联的 Topic 不存在：{tname}")
    return tname, store.load(tname)


def _prepare_new_submission(store: TopicStore, goal: str, name: str,
                            quota_check):
    tname = resolve_topic_name(store, goal, name)
    created = not store.exists(tname)
    # 受理 journal 与 flow 入口同一份：未完成且目标不一致
    # fail-closed 拒绝覆盖；同目标崩溃续提以 journal 的
    # created 事实为准，未尽步骤（init_root/pause_lower）补完。
    goal_sha = hashlib.sha256(goal.encode("utf-8")).hexdigest()
    journal = read_json_object(store.dir(tname) / INTAKE_JOURNAL)
    resuming = bool(journal) and not journal.get("complete") \
        and str(journal.get("goal_sha") or "") == goal_sha
    if journal and not journal.get("complete") and not resuming:
        raise RuntimeError(
            f"topic {tname} 有未完成的受理 journal 且目标不一致；"
            "拒绝覆盖，先人工核对 intake-journal.json")
    if resuming:
        created = bool(journal.get("created"))
    else:
        journal = {"version": 1, "goal_sha": goal_sha,
                   "created": created, "stage": "started",
                   "preempt_done": not created, "preempted": [],
                   "complete": False, "idempotency_key": ""}
        atomic_json(store.dir(tname) / INTAKE_JOURNAL, journal)
    if created and not resuming:
        _disk_gate(store, candidate=tname)
    if created and quota_check is not None:
        quota_error = str(quota_check() or "")
        if quota_error:
            raise PermissionError(quota_error)
    return tname, created, journal, resuming


def _check_existing_external(store: TopicStore, tname: str, created: bool,
                             request_id: str, reply_to: str,
                             submitted_by: str, index: dict, REQ):
    existing = None if created else store.load(tname)
    if existing is not None and not str(existing.unit_id or "").strip() \
            and str(existing.tag.origin or "") != Origin.EXTERNAL.value:
        # 同名撞上非容器的旧账（旧系统遗留，且不是外部来源的历史
        # 请求）：外部入口不能把它的归属改写成 external，也不能给它
        # 挂上回执身份。外部来源的旧账不在此列——下方兼容路径继续
        # 迁移请求索引（多请求 / 旧 reply_to 的回执身份要延续）。
        raise ValueError(
            f"目标名 {tname} 撞上非容器的旧账（旧系统已退役，旧账在"
            " ~/topics-archive/）：换名字或先归档清理。")
    if existing is not None and str(existing.tag.reply_to or "") \
            and not str(existing.tag.request_id or ""):
        REQ.add_legacy_reply(
            index, topic=tname, goal=existing.goal,
            reply_to=existing.tag.reply_to,
            submitted_by=existing.tag.submitted_by)
    if existing is not None and str(existing.tag.request_id or ""):
        # 升级前的 Topic 只有 tag 上的最后一个请求；第一次走新索引时
        # 先把它补回来，不能在接入多请求支持时把旧回执身份丢掉。
        old_rid = str(existing.tag.request_id)
        if REQ.get(index, old_rid) is None:
            REQ.add(index, request_id=old_rid, topic=tname,
                    goal=existing.goal,
                    reply_to=existing.tag.reply_to,
                    submitted_by=existing.tag.submitted_by)
    return existing


def _create_external_topic(store: TopicStore, tname: str, goal: str,
                           tag, ul: dict, journal: dict):
    topic = store.create(tname, goal, tag)
    store.ensure_workspace(tname)
    uid = uuid4().hex
    topic = store.set_phase(
        tname, TopicPhase.RECEIVED.value, engine_version="quad_step_v1",
        unit_id=uid, root_topic_id=uid, unit_kind="container", depth=0,
        budget=unit_budget(ul))
    journal.update(stage="stamped")
    atomic_json(store.dir(tname) / INTAKE_JOURNAL, journal)
    from agent_stack.store.quad import QuadStore
    QuadStore(store, tname).init_root(uid, goal, {"root_goal": goal})
    journal.update(stage="rooted")
    atomic_json(store.dir(tname) / INTAKE_JOURNAL, journal)
    # external 与人同档 P0：提交即抢占在飞工作流（同一优先队列）。
    # 抢占语义与 flow/intake.submit 完全一致（store 层同一份实现）。
    preempted = store.pause_lower(tname, topic.priority)
    journal.update(preempt_done=True, preempted=preempted)
    return topic


def _resume_existing_topic(store: TopicStore, tname: str, topic,
                           created: bool, resuming: bool, journal: dict,
                           goal: str):
    if resuming and created and not journal.get("preempt_done"):
        # 崩溃续提：受理没走完就崩了，补完 init_root 与抢占，
        # 不能因为 meta 已存在就把 pause_lower 永久漏掉。
        uid = str(topic.unit_id or "").strip()
        if uid:
            from agent_stack.store.quad import QuadStore
            QuadStore(store, tname).init_root(
                uid, goal, {"root_goal": goal})
        preempted = store.pause_lower(tname, topic.priority)
        journal.update(stage="rooted", preempt_done=True,
                       preempted=preempted)
        topic = store.load(tname)
    return topic


def _refresh_existing_external(store: TopicStore, tname: str, topic,
                               created: bool, resuming: bool, journal: dict,
                               goal: str, tag, submitted_by: str, note: str):
    # 已存在的 Topic 不重写 goal/相位/交付账——运行中与终态的是
    # 审计记录，不能被后来同名请求改写。只有还没开跑（received/
    # tagged）的才刷新来源标签（发起人/备注）；已有请求的回执
    # 身份（request_id/reply_to）也不允许被后来的同名请求抹掉，
    # 完整多请求关系以 external_requests 索引为准。
    store.ensure_workspace(tname)
    topic = _resume_existing_topic(
        store, tname, topic, created, resuming, journal, goal)
    if topic.phase in (TopicPhase.RECEIVED.value,
                       TopicPhase.TAGGED.value):
        old = topic.tag
        if str(old.request_id or ""):
            tag = tag_for(
                Origin.EXTERNAL.value, submitted_by=submitted_by,
                channel="external-hermes", note=note,
                request_id=old.request_id, reply_to=old.reply_to)
        topic = store.set_tag(tname, tag)
    return topic


def _record_external_request(index: dict, rid: str, reply_to: str,
                             tname: str, goal: str, submitted_by: str,
                             REQ) -> None:
    if rid:
        REQ.add(index, request_id=rid, topic=tname, goal=goal,
                reply_to=reply_to, submitted_by=submitted_by)
    elif str(reply_to or "").strip():
        # 匿名调用没有 request_id：按 reply_to 稳定归并，连续提交
        # 不会只保留最后一个地址，也不会在 finalize 时丢失当前请求。
        REQ.add_legacy_reply(index, topic=tname, goal=goal,
                             reply_to=reply_to, submitted_by=submitted_by)


def submit(goal: str, *, submitted_by: str = "external-hermes",
           note: str = "", name: str = "", request_id: str = "",
           reply_to: str = "", quota_check=None,
           store: TopicStore | None = None) -> ExternalIntakeResult:
    """外部 Hermes 提交一个目标。origin 固定 external，不接受调用方改。

    幂等分两层：同一 `request_id` 重放返回首次关联的 Topic；同一目标
    （或显式同一 `name`）的不同请求复用 Topic，但各自的 reply_to 由
    `store.external_requests` 独立保存，不再被最后一次提交覆盖。

    `request_id` / `reply_to` 是外部入口的回执关联：系统在 Topic 终态时
    把交付摘要与产物清单写进 delivery-outbox，外部按 `reply_to` 取回。
    """
    from agent_stack.store import external_requests as REQ

    store = store or TopicStore()
    goal = str(goal or "").strip()
    if not goal:
        raise ValueError("目标为空")
    rid = REQ.validate(request_id, reply_to, submitted_by)
    if len(rid) > REQ.MAX_REQUEST_ID:
        raise ValueError(
            f"request_id 超过 {REQ.MAX_REQUEST_ID} 字符；请使用稳定短 ID，"
            "完整外部关联可放在 note/reply_to 中，避免 tag 静默截断")
    # 受理准入与 flow.intake.submit 同一份（limits.intake_admission）：
    # cutover 未开 / unit 配置违规 / max_depth 为负 → 拒绝。外部入口是
    # 第二条写入口，漏掉它，人入口的 fail-closed 闸就能从这边绕过去。
    ul = intake_admission()
    tname = name or slug(goal)

    # 查重、配额、Topic 创建与索引登记必须在同一临界区，否则并发重放可能
    # 同时判为 created，或让后到请求覆盖先到请求的回执身份。配额由调用方
    # 传入回调，避免 gateways 层反向依赖外部 API/flow。
    candidate = name or slug(goal)
    with _candidate_lock(store, candidate), REQ.locked(store) as index:
        prior = REQ.get(index, rid)
        if prior is not None:
            tname, topic = _prior_submission_topic(
                store, prior, rid, goal, tname, REQ)
            created = False
        else:
            # 撞名保护放在临界区内：显式 name 撞不同目标 → ValueError；
            # 自动 slug 撞不同目标（24 字截断等）→ 稳定后缀另开新 topic。
            tname, created, journal, resuming = _prepare_new_submission(
                store, goal, name, quota_check)
            existing = _check_existing_external(
                store, tname, created, request_id, reply_to,
                submitted_by, index, REQ)
            tag = tag_for(Origin.EXTERNAL.value, submitted_by=submitted_by,
                          channel="external-hermes", note=note,
                          request_id=request_id, reply_to=reply_to)
            if created:
                topic = _create_external_topic(
                    store, tname, goal, tag, ul, journal)
            else:
                topic = _refresh_existing_external(
                    store, tname, existing, created, resuming, journal,
                    goal, tag, submitted_by, note)
            _record_external_request(
                index, rid, reply_to, tname, goal, submitted_by, REQ)
        if prior is None:
            journal.update(stage="complete", complete=True,
                           preempt_done=True)
            atomic_json(store.dir(tname) / INTAKE_JOURNAL, journal)

    store.append_event(tname, {"event": "topic.submitted",
                               "origin": Origin.EXTERNAL.value,
                               "by": submitted_by,
                               "request_id": rid[:200],
                               "reply_to": str(reply_to or "")[:400],
                               "replayed": prior is not None})
    return ExternalIntakeResult(topic=topic, created=created,
                                priority=topic.priority)

__all__ = ["ExternalIntakeResult", "submit"]
