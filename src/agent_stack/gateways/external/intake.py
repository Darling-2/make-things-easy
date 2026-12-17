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

from dataclasses import dataclass
from uuid import uuid4

from agent_stack.contracts import Origin, Topic, TopicPhase
from agent_stack.limits import intake_admission, unit_budget
from agent_stack.store.topic import (
    TopicStore, resolve_topic_name, slug, tag_for)


@dataclass
class ExternalIntakeResult:
    topic: Topic
    created: bool
    priority: int

    @property
    def ok(self) -> bool:
        return bool(self.topic.name)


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
    with REQ.locked(store) as index:
        prior = REQ.get(index, rid)
        if prior is not None:
            if prior.get("goal_sha256") != REQ.goal_digest(goal):
                raise ValueError(
                    f"request_id {rid!r} 已用于另一个目标，拒绝覆盖原请求")
            tname = str(prior.get("topic") or tname)
            if not store.exists(tname):
                raise RuntimeError(
                    f"request_id {rid!r} 关联的 Topic 不存在：{tname}")
            topic = store.load(tname)
            created = False
        else:
            # 撞名保护放在临界区内：显式 name 撞不同目标 → ValueError；
            # 自动 slug 撞不同目标（24 字截断等）→ 稳定后缀另开新 topic。
            tname = resolve_topic_name(store, goal, name)
            created = not store.exists(tname)
            if created and quota_check is not None:
                quota_error = str(quota_check() or "")
                if quota_error:
                    raise PermissionError(quota_error)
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
            tag = tag_for(Origin.EXTERNAL.value, submitted_by=submitted_by,
                          channel="external-hermes", note=note,
                          request_id=request_id, reply_to=reply_to)
            if created:
                topic = store.create(tname, goal, tag)
                store.ensure_workspace(tname)
                uid = uuid4().hex
                topic = store.set_phase(
                    tname, TopicPhase.RECEIVED.value, engine_version="quad_step_v1",
                    unit_id=uid, root_topic_id=uid, unit_kind="container", depth=0,
                    budget=unit_budget(ul))
                from agent_stack.store.quad import QuadStore
                QuadStore(store, tname).init_root(uid, goal, {"root_goal": goal})
                # external 与人同档 P0：提交即抢占在飞工作流（同一优先队列）。
                # 抢占语义与 flow/intake.submit 完全一致（store 层同一份实现）。
                store.pause_lower(tname, topic.priority)
            else:
                # 已存在的 Topic 不重写 goal/相位/交付账——运行中与终态的是
                # 审计记录，不能被后来同名请求改写。只有还没开跑（received/
                # tagged）的才刷新来源标签（发起人/备注）；已有请求的回执
                # 身份（request_id/reply_to）也不允许被后来的同名请求抹掉，
                # 完整多请求关系以 external_requests 索引为准。
                topic = existing
                store.ensure_workspace(tname)
                if topic.phase in (TopicPhase.RECEIVED.value,
                                   TopicPhase.TAGGED.value):
                    old = topic.tag
                    if str(old.request_id or ""):
                        tag = tag_for(
                            Origin.EXTERNAL.value, submitted_by=submitted_by,
                            channel="external-hermes", note=note,
                            request_id=old.request_id, reply_to=old.reply_to)
                    topic = store.set_tag(tname, tag)
            if rid:
                REQ.add(index, request_id=rid, topic=tname, goal=goal,
                        reply_to=reply_to, submitted_by=submitted_by)
            elif str(reply_to or "").strip():
                # 匿名调用没有 request_id：按 reply_to 稳定归并，连续提交
                # 不会只保留最后一个地址，也不会在 finalize 时丢失当前请求。
                REQ.add_legacy_reply(index, topic=tname, goal=goal,
                                     reply_to=reply_to, submitted_by=submitted_by)

    store.append_event(tname, {"event": "topic.submitted",
                               "origin": Origin.EXTERNAL.value,
                               "by": submitted_by,
                               "request_id": rid[:200],
                               "reply_to": str(reply_to or "")[:400],
                               "replayed": prior is not None})
    return ExternalIntakeResult(topic=topic, created=created,
                                priority=topic.priority)


__all__ = ["ExternalIntakeResult", "submit"]
