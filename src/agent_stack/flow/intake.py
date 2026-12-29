"""入口 —— 打标签、定优先级、抢占。

用户的要求：
「系统收到topic等外部信息后，打上标签（人还是自主，人优先度最高，
要暂停一切优先处理，处理完再继续之前的）」

两条设计决定
------------
1. **优先级由来源推导，不接受调用方传入。**
   `TopicTag.priority` 是只读属性。让调用方自己报优先级等于没有优先级——
   每个提交方都会说自己急。

2. **抢占是"标记 + 让位"，不是"打断"。**
   人的任务到达时，正在跑的工作流**不被打断**：打断一个 hermes 会话会
   留下半个产物和一条 orphaned 租约，代价比等一轮大。所以只把它标记为
   `paused_by=<p0>`，在**下一个阶段边界**让位；P0 跑完后按暂停时间逆序恢复。

   "下一个阶段边界"最长等待 = 一轮执行 + 一次审查。这是可接受的延迟，
   而"立刻杀掉会话"会产生需要人工清理的垃圾。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agent_stack.contracts import PausedBy, Topic, TopicPhase
from agent_stack.limits import intake_admission, unit_budget
from agent_stack.ports import clock as CLOCK
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBS
from agent_stack.store.jsonio import atomic_json, read_json_object
from agent_stack.store.topic import (
    TopicStore, parse_ts, resolve_topic_name, slug, tag_for)


@dataclass
class IntakeResult:
    topic: Topic
    created: bool
    priority: int
    preempted: list[str]
    # 入口路径标记：新任务 quad_unit；unit_container 只用于旧账兼容。
    source: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.topic.name)


#: 受理 journal 文件名（topic 目录内）。记录受理阶段与 created 事实：
#: 进程在 init_root 后、pause_lower 前崩溃时，重提靠它续完未尽步骤，
#: 而不是因为 meta 已存在就判 created=False 把抢占永久漏掉。
INTAKE_JOURNAL = "intake-journal.json"
_TERMINAL_PHASES = {TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                    TopicPhase.QUARANTINED.value}


@contextmanager
def _file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        FILELOCK.lock(fh)
        try:
            yield
        finally:
            FILELOCK.unlock(fh)


def _candidate_lock(store: TopicStore, candidate: str):
    """topic 名粒度提交锁。

    锁键是**候选名**（显式 name 或 slug(goal)）：同目标并发提交、
    同名不同目标、slug 撞名的不同目标都落同一把锁串行化，
    resolve/exists/created/stamp 全在锁内重做，消灭 check-then-act
    双根 Unit 与 stamp 打回 running。不同候选名互不阻塞。
    """
    safe = store.dir(candidate).name
    return _file_lock(store.root / ".intake-locks" / f"{safe}.lock")


def _goal_sha(goal: str) -> str:
    return hashlib.sha256(str(goal or "").strip().encode("utf-8")).hexdigest()


def _payload_sha(goal: str, *, origin: str, submitted_by: str,
                 channel: str, note: str, name: str,
                 delivery: dict | None) -> str:
    body = json.dumps(
        {"goal": goal, "origin": origin, "submitted_by": submitted_by,
         "channel": channel, "note": note, "name": name,
         "delivery": delivery or None},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _journal_path(store: TopicStore, tname: str) -> Path:
    return store.dir(tname) / INTAKE_JOURNAL


#: 磁盘水位闸配置：`AGENT_STACK_INTAKE_MIN_FREE_MB` 绝对下限、
#: `AGENT_STACK_INTAKE_MIN_FREE_PCT` 比例下限（任一设 0 关闭该维，
#: 两维都关 = 关闸）。缺省阈值 = clamp(5% 总量, 256MB, 1GB)：
#: 小盘按比例、大盘封顶 1GB、tmpfs 测试根不被绝对值误伤。
ENV_MIN_FREE_MB = "AGENT_STACK_INTAKE_MIN_FREE_MB"
ENV_MIN_FREE_PCT = "AGENT_STACK_INTAKE_MIN_FREE_PCT"


def _disk_threshold(total: int) -> int:
    def _env_float(name: str) -> float | None:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:  # noqa: swallow（配置写错回退缺省，不静默关闸）
            return None

    mb = _env_float(ENV_MIN_FREE_MB)
    pct = _env_float(ENV_MIN_FREE_PCT)
    if mb is not None or pct is not None:
        need = 0
        if mb is not None and mb > 0:
            need = max(need, int(mb * 1024 * 1024))
        if pct is not None and pct > 0:
            need = max(need, int(total * pct / 100.0))
        return need
    return min(max(256 * 1024 * 1024, int(total * 0.05)),
               1024 * 1024 * 1024)


def _disk_gate(store: TopicStore, *, candidate: str, origin: str) -> None:
    """新受理前查数据根可用空间，低水位明确拒绝（fail-closed）。

    只闸**新**受理：已受理 topic 的推进/续提不走这里（调用方判定），
    磁盘满时把在跑的活也停掉只会留更多半成品。查不到可用空间
    （路径不存在等）按拒绝处理并说明——判不了就说判不了，不假装够。
    """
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
    need = _disk_threshold(usage.total)
    if need <= 0 or usage.free >= need:
        return
    OBS.log_event(OBS.get_logger(__name__), "intake.rejected",
                  level=OBS.WARNING, topic=candidate,
                  origin=str(origin), reason="disk_low",
                  free_mb=usage.free // (1024 * 1024),
                  need_mb=need // (1024 * 1024))
    OBS.counter("intake_rejected", {"reason": "disk_low"})
    raise ValueError(
        f"磁盘低水位：数据根 {probe} 只剩 "
        f"{usage.free // (1024 * 1024)}MB，低于新受理阈值 "
        f"{need // (1024 * 1024)}MB；拒绝新受理（已受理 topic "
        "推进不受影响）。清理磁盘或调 "
        f"{ENV_MIN_FREE_MB}/{ENV_MIN_FREE_PCT} 后再提交")


def _write_journal(store: TopicStore, tname: str, journal: dict) -> None:
    atomic_json(_journal_path(store, tname), journal)


def _force_new_topic_name(store: TopicStore, tname: str,
                          idempotency_key: str) -> str:
    suffix = hashlib.sha256(
        idempotency_key.encode("utf-8")).hexdigest()[:8]
    cand = f"{tname}-{suffix}"
    n = 2
    while store.exists(cand):
        journal0 = read_json_object(_journal_path(store, cand))
        if str(journal0.get("idempotency_key") or "") == idempotency_key:
            break
        cand = f"{tname}-{suffix}-{n}"
        n += 1
    return cand


def _intake_apply_delivery(store: TopicStore, tname: str, cur, created: bool,
                           delivery: dict | None, log) -> object:
    from agent_stack.flow.engine_const import QUAD_ENGINE
    if delivery and not dict(cur.delivery or {}):
        # 交付契约是这次目标的"可执行验收账"。消费方按 key 读，多出的
        # cutover 标记不碍事；planning/final_review 从同一份账读。已有契约
        # 不整体替换——幂等续提不能偷换验收标准，只在还没有契约时挂上。
        return store.set_phase(
            tname, cur.phase,
            delivery={**delivery, "intake_cutover": (
                "quad_unit" if (created or not str(cur.unit_id or "").strip()
                                or cur.engine_version == QUAD_ENGINE)
                else "unit_container")})
    if delivery:
        log(f"  ⬡ {tname} 已有交付契约，幂等续提不改写")
    return cur


def _intake_root_stamp(cur, uid: str, ul: dict) -> dict:
    from agent_stack.flow.engine_const import QUAD_ENGINE
    stamp: dict = {"unit_kind": "container", "unit_id": uid,
                   "root_topic_id": str(cur.root_topic_id or "") or uid,
                   "depth": 0}
    if not cur.parent and int(cur.depth or 0) == 0 and not cur.budget:
        # 根预算只在首次受理时定下；幂等续提不重算（不能借重提把已消耗的
        # 预算上限刷新回新值）。
        stamp["budget"] = unit_budget(ul)
    stamp["engine_version"] = QUAD_ENGINE
    return stamp


def _stage_intake_journal(store: TopicStore, tname: str,
                          journal: dict, stage: str, **extra) -> None:
    """更新受理 journal 阶段并落盘（崩溃续提的进度事实）。"""
    journal.update(stage=stage, **extra)
    _write_journal(store, tname, journal)


def _finish_intake_preempt(store: TopicStore, tname: str, log,
                           journal: dict, created: bool,
                           priority: int) -> list[str]:
    """补完低优先级 topic 抢占并把 journal 标 complete；已做过则读旧记录。"""
    preempted = list(journal.get("preempted") or [])
    if created and not journal.get("preempt_done"):
        preempted = store.pause_lower(tname, priority)
        if preempted:
            log(f"  ⬡ {tname} 抢占 {len(preempted)} 个低优先级 topic："
                f"{'、'.join(preempted[:3])}")
    _stage_intake_journal(store, tname, journal, "complete",
                         preempt_done=True, preempted=preempted,
                         complete=True)
    return preempted


def _intake_journal_resume(store: TopicStore, tname: str, goal_sha: str,
                           idempotency_key: str, log):
    """读取/初始化受理 journal，判定崩溃续提与目标一致性。

    返回 ``(journal, resuming, created)``：未完成 journal 且 goal 不一致时
    直接拒绝覆盖；续提时 created 以 journal 记录为准。
    """
    journal = read_json_object(_journal_path(store, tname))
    resuming = bool(journal) and not journal.get("complete") \
        and str(journal.get("goal_sha") or "") == goal_sha
    if journal and not journal.get("complete") and not resuming:
        raise RuntimeError(
            f"topic {tname} 有未完成的受理 journal 且目标不一致；"
            "拒绝覆盖，先人工核对 intake-journal.json")
    if resuming:
        created = bool(journal.get("created"))
        log(f"  ⬡ {tname} 受理 journal 未完成（stage="
            f"{journal.get('stage')}），续完未尽步骤")
    else:
        created = not store.exists(tname)
        journal = {"version": 1, "goal_sha": goal_sha, "created": created,
                   "stage": "started", "preempt_done": not created,
                   "preempted": [], "complete": False,
                   "idempotency_key": idempotency_key}
        # journal 先于 create 落盘：create 后崩溃，created 事实不丢。
        _write_journal(store, tname, journal)
    return journal, resuming, created


def _ensure_intake_workspace(store: TopicStore, tname: str) -> None:
    """提交时即建项目工作区；失败转 RuntimeError（与原内联一致）。"""
    try:
        store.ensure_workspace(tname)
    except OSError as exc:
        raise RuntimeError(f"建工作区失败：{exc}") from exc


def _accept_quad_root(store: TopicStore, tname: str, cur, goal: str,
                      uid: str, ul: dict, log, journal: dict,
                      created: bool) -> "IntakeResult":
    """received 阶段的 Quad 根 Unit 落账：已盖戳则幂等补建，否则盖章建根。

    两条路径都补完抢占并返回统一的 IntakeResult。
    """
    from agent_stack.flow.engine_const import QUAD_ENGINE
    from agent_stack.store.quad import QuadStore
    if cur.engine_version == QUAD_ENGINE \
            and str(cur.unit_id or "").strip():
        # 已盖 Quad 戳的 received topic：init_root 幂等（已存在原样返回），
        # 不重写预算/事件——续提不是重新受理。崩溃续提时 created 以
        # journal 为准，未做的 pause_lower 在这里补完。
        QuadStore(store, tname).init_root(uid, goal, {"root_goal": goal})
        _stage_intake_journal(store, tname, journal, "rooted")
        preempted = _finish_intake_preempt(
            store, tname, log, journal, created, cur.priority)
        return IntakeResult(topic=store.load(tname), created=created,
                            priority=cur.priority, preempted=preempted,
                            source="quad_unit")
    stamp = _intake_root_stamp(cur, uid, ul)
    store.set_phase(tname, TopicPhase.RECEIVED.value, **stamp)
    _stage_intake_journal(store, tname, journal, "stamped")
    QuadStore(store, tname).init_root(uid, goal, {"root_goal": goal})
    _stage_intake_journal(store, tname, journal, "rooted")
    store.append_event(tname, {"event": "intake.cutover", "path": "quad_unit"})
    log(f"  ⬡ Quad-Step：{tname} 已建立根 Unit（INIT）")
    # 人/外部同为 P0：新任务到达即把在跑的更低优先级 topic 标记为暂停
    # （只标记不打断，让位发生在阶段边界；与外部入口同一份 store 实现）。
    # journal 保证崩溃后重提能补完这一步，且不重复抢占。
    preempted = _finish_intake_preempt(
        store, tname, log, journal, created, cur.priority)
    return IntakeResult(topic=store.load(tname), created=created,
                        priority=store.load(tname).priority,
                        preempted=preempted, source="quad_unit")


def _intake_existing_result(store: TopicStore, tname: str, cur, created: bool,
                            resuming: bool, journal: dict, log) -> "IntakeResult":
    from agent_stack.flow.engine_const import QUAD_ENGINE
    source = "quad_unit" if cur.engine_version == QUAD_ENGINE else "unit_container"
    preempted = _finish_intake_preempt(
        store, tname, log, journal, created, cur.priority) if resuming else []
    if not resuming:
        _stage_intake_journal(store, tname, journal, "complete",
                              complete=True)
    return IntakeResult(topic=store.load(tname), created=created,
                        priority=cur.priority, preempted=preempted,
                        source=source)


def _submit_container(store: TopicStore, goal: str, *, origin: str,
                      submitted_by: str, channel: str, note: str,
                      name: str, delivery: dict | None,
                      ul: dict, log, idempotency_key: str = "",
                      force_new: bool = False) -> "IntakeResult":
    """创建 Quad-Step 根 Topic 与 INIT Unit；不在受理进程内调用模型。

    后续推进统一交给 Quad runner。仅已有旧账的 Topic 仍由
    engine_router 按持久化 engine_version 分流到兼容推进器。

    重提已有目标（幂等续提）不重写已受理的账：已开跑/已终态的 Topic 的
    goal、tag、交付契约与相位一概不动——那不是"续提"，是改一份正在验收
    或已经验收过的账。尚未开跑（received）的只补缺：没有交付契约时才挂上
    这次传的；已盖过 Quad 戳的只补建缺失的根 Unit。只有**新建**才触发
    抢占（store.pause_lower，与外部入口同一份实现，两条入口同为 P0）。
    """
    import uuid
    from agent_stack.flow.engine_const import QUAD_ENGINE
    from agent_stack.store.quad import QuadStore
    tag = tag_for(origin, submitted_by=submitted_by, channel=channel, note=note)
    # 撞名保护：显式 name 撞不同目标 → ValueError；自动 slug 撞不同目标
    # （24 字截断等）→ 稳定后缀另开新 topic，绝不覆盖已有 goal。
    # 调用方已持候选名提交锁，这里的 resolve/exists 判定不会被并发改写。
    tname = resolve_topic_name(store, goal, name)
    if force_new and store.exists(tname) \
            and store.load(tname).phase in _TERMINAL_PHASES:
        # 带新 idempotency_key 重提终态同目标 = 新任务：另开带 key
        # 后缀的 topic（同 key 崩溃重试靠 journal 里的 key 找回同一
        # 个，不会每次重试都新开一个）。无 key 重提保持旧口径：
        # 返回终态账本，不改写。
        tname = _force_new_topic_name(store, tname, idempotency_key)
    goal_sha = _goal_sha(goal)
    journal, resuming, created = _intake_journal_resume(
        store, tname, goal_sha, idempotency_key, log)

    existed = store.exists(tname)
    topic = store.create(tname, goal, tag) if created else store.load(tname)
    _stage_intake_journal(store, tname, journal, "created")
    # 工作区必须在**提交时**就建出来（同经典路径的理由）。
    _ensure_intake_workspace(store, tname)
    if created and not existed:
        # 只给真正新建的 topic 盖 received；崩溃续提时 topic 可能已被
        # runner 推进，绝不能 set_phase 打回起点。
        topic = store.set_phase(tname, TopicPhase.RECEIVED.value)
    cur = store.load(tname)
    if cur.phase != TopicPhase.RECEIVED.value:
        # 幂等续提：容器已在链上（重跑不打回起点，同经典路径口径）。运行中/
        # 终态的账不改写：换目标或换验收要求请开新 Topic。
        # 例外是崩溃续提（created 且 journal 未完成）：受理还没走完，
        # 不能因为 runner 已推进就把 pause_lower 漏掉——补完再返回。
        log(f"  ⬡ D2 切换闸开：{tname} 已在容器链上（{cur.phase}），原样返回")
        return _intake_existing_result(
            store, tname, cur, created, resuming, journal, log)
    cur = _intake_apply_delivery(store, tname, cur, created, delivery, log)
    # 任务书：把一句高级目标落成可验收的交付合同（目标/交付物/验收标准/
    # 默认假设/质量 rubric/DoD）。确定性构建、幂等落盘；C1/C4/F1 与交付包
    # 都从同一份合同对齐，避免同一目标在不同阶段被理解成不同的东西。
    from agent_stack.flow import task_brief as TB
    TB.ensure_brief(store, tname, goal=goal,
                    delivery=dict(cur.delivery or {}), log=log)
    _stage_intake_journal(store, tname, journal, "briefed")
    uid = str(cur.unit_id or "") or uuid.uuid4().hex
    return _accept_quad_root(
        store, tname, cur, goal, uid, ul, log, journal, created)

def _submit_with_idempotency_key(*, key: str, goal: str, candidate: str,
                                 payload_sha: str, store: TopicStore,
                                 submit_locked):
    """带幂等 key 的提交：同 payload 续提/完成回执，异 payload 当场拒绝。

    intent 先落盘，崩溃后同 key 重提可续走受理；完成后把结果写 done 记录。
    ``submit_locked(force_new)`` 是候选名锁内的实际受理回调。
    """
    key_sha = hashlib.sha256(key.encode("utf-8")).hexdigest()
    index_path = store.root / ".intake-idempotency" / f"{key_sha}.json"
    with _file_lock(store.root / ".intake-idempotency.lock"):
        record = read_json_object(index_path)
        if record and str(record.get("payload_sha") or "") != payload_sha:
            raise ValueError(
                "idempotency_key 已被另一个 payload 使用；"
                "同 key 只能重提同一任务，换任务请换 key")
        if record and record.get("state") == "done" \
                and store.exists(str(record.get("topic") or "")):
            topic = store.load(str(record["topic"]))
            return IntakeResult(
                topic=topic, created=False, priority=topic.priority,
                preempted=[], source=str(record.get("source") or "quad_unit"))
        if record:
            force_new = bool(record.get("force_new"))
        else:
            cur = store.load(candidate) \
                if store.exists(candidate) else None
            force_new = bool(
                cur is not None
                and cur.phase in _TERMINAL_PHASES
                and str(cur.goal or "").strip() == goal)
            atomic_json(index_path, {
                "payload_sha": payload_sha, "state": "intent",
                "force_new": force_new, "candidate": candidate})
        result = submit_locked(force_new)
        atomic_json(index_path, {
            "payload_sha": payload_sha, "state": "done",
            "force_new": force_new, "candidate": candidate,
            "topic": result.topic.name, "source": result.source})
        return result


def submit(goal: str, *, origin: str, submitted_by: str = "",
           channel: str = "", note: str = "", name: str = "",
           store: TopicStore | None = None,
           skip_complexity_gate: bool = False,
           delivery: dict | None = None,
           idempotency_key: str = "",
           log=None) -> IntakeResult:
    """收到一个目标。返回落库后的 topic 与被暂停的 topic 列表。

    `name` 为空时由 goal 生成一个稳定名字：同一目标重复提交会落到同一个
    topic（幂等），而不是建出十个同名不同后缀的 topic。

    原子受理：候选名提交锁串行化 resolve/exists/created/stamp，
    受理 journal 记录阶段，崩溃后重提续完未尽步骤（含抢占）。

    `idempotency_key` 语义：
    · 同 key + 同 payload 重提 → 返回原 topic（created=False），
      不重复受理、不重复抢占；
    · 同 key + 异 payload → ValueError（key 被复用给另一个任务）；
    · 新 key + 同目标但旧 topic 已终态 → 视为**新任务**，另开
      带 key 后缀的 topic。这是区分"同目标新任务"与"幂等续提"
      的显式信号；不传 key 时保持旧口径（终态重提返回旧账本）。

    复杂度闸门（V5，用户设计："只有复杂大任务才进系统"）：
    简单目标（写个报告、改个配置、问个问题）不建 topic 走全管道——
    那是拿终审+双盲审+跨家族去审一篇周记。简单目标由 Hermes 直接处理。
    闸门是启发式的（无模型调用）：单句短目标 + 单动作动词 = 简单。
    `skip_complexity_gate=True` 跳过（CLI --force、内部自主立项用）。
    """
    store = store or TopicStore()
    log = log or (lambda m: None)
    goal = str(goal or "").strip()
    if not goal:
        raise ValueError("目标为空")

    # ── 复杂度闸门已退役（2026-11-19 深度升级：全量三角）──────────
    # 简单/复杂目标**一律走递归容器**：简单目标=单叶子容器（努力标度
    # 由分解闸处理，一个叶子、少量调用），行为一致、全链审计。
    # skip_complexity_gate 参数保留兼容旧调用方（CLI --force/自主线/桥），
    # 不再影响路由。

    # ── 入口路由（2026-11-19 旧系统退役）：复杂目标只有容器路径 ──────
    # 经典/epic 管道与 golden 回放台已从工作树删除（Git 历史可查）。
    # golden 回放台——它钉的 v6.24 轨迹属于被退役的旧系统，随系统退役；
    # 新系统回归=tests/unit/ 单元套件）。闸关/配置违规/撞旧账 =
    # fail-closed 诚实拒绝，**不再退回旧管道**。force（skip_complexity_
    # gate）只跳过「简单目标」启发式，路由本身无条件——force 的简单
    # 目标也走容器（单叶子完成，合法但浪费，行为一致优先）。
    # 准入闸与外部 gateway 入口共用 limits.intake_admission 这一份（cutover
    # 未开 / unit 配置违规 / max_depth 为负 / 引擎不是 quad → ValueError）。
    ul = intake_admission()
    candidate = name or slug(goal)
    key = str(idempotency_key or "").strip()
    payload_sha = _payload_sha(
        goal, origin=origin, submitted_by=submitted_by, channel=channel,
        note=note, name=name, delivery=delivery)

    def _submit_locked(force_new: bool) -> IntakeResult:
        # 候选名锁内重做全部判定：并发同目标/同名提交在此串行，
        # 第二个进来时看到的是第一个落完的账，不会双建根 Unit。
        with _candidate_lock(store, candidate):
            cur = store.load(candidate) if store.exists(candidate) else None
            # 磁盘水位闸只闸新受理：同目标续提/已受理推进不拦，
            # 新 topic（含 slug 撞名另开、终态后新任务）先过水位。
            if cur is None or force_new \
                    or str(cur.goal or "").strip() != goal:
                _disk_gate(store, candidate=candidate, origin=origin)
            # 判别用 unit_id，**不是 unit_kind**（dataclass 默认值陷阱）。
            if cur is not None and not str(cur.unit_id or "").strip() \
                    and not force_new:
                OBS.log_event(OBS.get_logger(__name__), "intake.rejected",
                              level=OBS.WARNING,
                              topic=candidate, origin=str(origin),
                              reason="legacy_ledger_collision")
                OBS.counter("intake_rejected",
                            {"reason": "legacy_ledger_collision"})
                raise ValueError(
                    f"目标名 {candidate} 撞上非容器的旧账（旧系统已退役，"
                    "旧账在 ~/topics-archive/）：换名字或先归档清理。")
            return _submit_container(
                store, goal, origin=origin, submitted_by=submitted_by,
                channel=channel, note=note, name=name,
                delivery=delivery, ul=ul, log=log,
                idempotency_key=key, force_new=force_new)

    if not key:
        result = _submit_locked(False)
    else:
        result = _submit_with_idempotency_key(
            key=key, goal=goal, candidate=candidate,
            payload_sha=payload_sha, store=store,
            submit_locked=_submit_locked)
    # 结构化受理事件（obslog）：goal 原文不进日志，只记 topic 与路由事实。
    OBS.log_event(OBS.get_logger(__name__), "intake.accepted",
                  topic=result.topic.name, created=result.created,
                  origin=str(origin), priority=result.priority,
                  preempted=len(result.preempted), source=result.source)
    OBS.counter("intake_accepted",
                {"origin": str(origin),
                 "created": str(result.created).lower()})
    return result

    # 经典单-topic 创建路径已随旧系统退役（2026-11-19）：上面的路由
    # 要么返回容器 IntakeResult，要么 fail-closed 抛错，不再有第三条路。
    raise RuntimeError("intake.submit 路由未覆盖的分支（fail-closed）")


def _slug(goal: str, limit: int = 24) -> str:
    """已迁至 `store.topic.slug`（flow 与 external 入口共用）。保留薄封装。"""
    return slug(goal, limit)


# ── 抢占 ────────────────────────────────────────────────────


def pause_lower(store: TopicStore, p0: Topic) -> list[str]:
    """转调 store 层的同一实现（2026-11-05 下沉：外部 Hermes 也是 P0，
    gateways 层不许 import flow，账本动作只好住在账本里）。
    语义不变：只标记不打断，让位在各 topic 的下一个阶段边界发生。
    """
    return store.pause_lower(p0.name, p0.priority)


#: 连续冷却型自暂停周期的计数键：每进入一次暂停 +1（note_pause_cycle：容器
#: 推进 unit:error、Quad 根预算/基建/步骤异常暂停、budget.tick 子预算暂停），
#: 有实际进展清零（clear_pause_cycles）。resume_paused 按它把冷却指数拉长——
#: 确定性卡死的阶段（例：终审会话槽被交接闸封死）不该每 15 分钟醒一次秒败
#: 一次，空转的每一次都要起会话、过网关。
PAUSE_CYCLES = "pause_cycles"
#: 退避倍率封顶（1<<4 = 16×）：resume_cooldown_s=900s 档封顶 4h，
#: 自愈通道保持常开，不设"永不恢复"的终点。
PAUSE_BACKOFF_MAX_SHIFT = 4


def note_pause_cycle(store: TopicStore, name: str) -> int:
    """记一次冷却型自暂停：resume_paused 的冷却按它指数拉长（封顶 16×）。"""
    return store.bump_round(name, PAUSE_CYCLES)


def clear_pause_cycles(store: TopicStore, name: str) -> None:
    """有实际进展（一步 advance）→ 连续暂停周期清零，节拍回到 base。"""
    t = store.load(name)
    if int((t.rounds or {}).get(PAUSE_CYCLES, 0) or 0):
        store.set_round(name, PAUSE_CYCLES, 0)

# resume.deferred 留痕节流（2026-11-22 实锤：冷却/让位中的 topic 每 tick
# 一条，单日 4800+ 条）。同 (topic, by, why) 30 分钟最多一条；恢复成功时
# 清键。sig=实质变化签名（cooldown 用 wait_s 5 分钟分桶）：退避跳档
# （900→7200）是新信息，桶变即重记——test-audit-recovery 钉着这个语义。
# 进程内状态：重启后可能多出一条留痕，无害。
_DEFER_NOTED: dict[str, tuple[float, str]] = {}
_DEFER_NOTE_INTERVAL_S = 1800


def _defer_note(store: TopicStore, name: str, by: str, why: str,
                sig: str = "", **extra) -> None:
    if not why:
        return
    key = f"{name}:{by}:{why}"
    now = CLOCK.now().timestamp()
    ts0, sig0 = _DEFER_NOTED.get(key, (0.0, ""))
    if now - ts0 < _DEFER_NOTE_INTERVAL_S and sig == sig0:
        return
    _DEFER_NOTED[key] = (now, sig)
    store.append_event(name, {"event": "resume.deferred",
                              "by": by, "why": why, **extra})


def _defer_clear(name: str) -> None:
    for k in [k for k in _DEFER_NOTED if k.startswith(f"{name}:")]:
        _DEFER_NOTED.pop(k, None)


def resume_paused(store: TopicStore, *, cooldown_s: int = 0) -> list[str]:
    """把 paused 的 topic 接回它暂停前所在的阶段。

    `run_once` 每个 tick 调一次，所以"什么算能恢复"必须在这里一次定死。
    这里**没有**"调用方点名就无条件放行"的口子：留一个 `p0_name` 参数，
    等于把下面两道闸交给"调用方记得传不传"——而生产代码里没有一处调用点
    传过它，只有测试在用（2026-11-04 查得）。

    两道闸各管一类暂停原因：

    `cooldown_s` 只管**自暂停**（`PausedBy.cooldown()`：upstream / budget /
    infra / fair / unit:error）。这一条不是锦上添花，是把"暂停"从一句日志
    变成一个真状态：没有冷却时它每个 tick 都把 topic 恢复回去，于是"暂停"
    只活 60 秒，对着一个死上游无限起会话。`unit:error`（推进器路由容器
    异常）同属此列：漏登记的话它会掉进下面的抢占分支——"unit:error" 不是
    任何 topic 的名字，于是永远被当成"抢占者不在场"，下一拍立刻放回。

    **抢占留痕**（`by` 是抢占者 topic 的名字，或没记下名字时的 `flow:p0`）
    只看**抢占者是否还在场**，不看冷却——人来了让路、人走了立刻接上，
    那是抢占协议，不是节流对象。以前这类无条件恢复：被让位的 topic 在下一个
    tick 就被恢复——`paused_by` 被清空、P0 还在跑它就重新开跑。实测
    2026-11-04：P0 提交后 60 秒，账本里已经查不出"谁让的位"，而"人优先、
    处理完再继续"退化成"人来了大家挤一下"。
    P0 自己也可能被 upstream 暂停——那仍算在场（`open_topics()` 只排除
    closed/failed/legacy），低优先级继续排队，直到它结束。

    按 `updated_at` **逆序**恢复：最后被暂停的最先恢复，保证
    "暂停顺序的逆序"= 不会出现后来的抢走先来的位置。
    """
    cands = store.list(phase=TopicPhase.PAUSED.value)
    cands.sort(key=lambda t: t.updated_at or "", reverse=True)
    now_dt = CLOCK.now()
    # 只在需要判"抢占者还在不在"时读一次账本。
    open_names = {t.name for t in store.open_topics()} if cands else set()
    out: list[str] = []
    for t in cands:
        by = t.paused_by or ""
        if by == PausedBy.MANUAL.value:
            # 人按下的暂停不会自己醒。见 `PausedBy.MANUAL` 的理由。
            continue
        if by == PausedBy.FAIR.value:
            # 同档时间片让位：只看 peer 还在不在，不套 15 分钟冷却。
            # 否则一个 30 分钟时间片会让每个 topic 多等 15 分钟，
            # 轮转变成"每人跑半小时、睡半小时"。
            if has_waiting_peer(store, t):
                _defer_note(store, t.name, by, "peer-open")
                continue
        elif by in PausedBy.cooldown():
            if cooldown_s > 0:
                at = parse_ts(t.paused_at)
                # 读不出时间戳就当"刚刚才暂停"，不是当"早就冷却够了"：宁可在一个
                # 坏字段上少恢复一次，也不要拿 1970 年的时钟把冷却整个跳过。
                # 连续暂停周期（pause_cycles，1 起）每多一个冷却 ×2：第一次
                # 暂停照常 base，连续卡死翻倍封顶 16×。有实际进展时计数清零
                # （note_pause_cycle / clear_pause_cycles），节拍回到 base。
                cycles = int((t.rounds or {}).get(PAUSE_CYCLES, 0) or 0)
                eff = cooldown_s * (1 << min(max(cycles - 1, 0),
                                             PAUSE_BACKOFF_MAX_SHIFT))
                left = eff if at is None else \
                    eff - (now_dt - at).total_seconds()
                if left > 0:
                    _defer_note(store, t.name, by, "cooldown",
                                sig=str(int(left) // 300), wait_s=int(left))
                    continue
        else:
            # 抢占留痕：`by` 是抢占者 topic 的名字（`pause_lower` 写的），
            # 或一个没记下名字时的 `flow:p0`。
            holder = by if by != PausedBy.P0.value else ""
            waiting = ((holder in open_names) if holder
                       else higher_priority_waiting(store, t.priority) is not None)
            if waiting:
                _defer_note(store, t.name, by, "preemptor-open")
                continue
        back = t.paused_at_phase or TopicPhase.TAGGED.value
        store.set_phase(t.name, back, paused_by="", paused_at_phase="")
        _defer_clear(t.name)
        store.append_event(t.name, {"event": "topic.resumed", "to": back})
        out.append(t.name)
    return out


def has_waiting_peer(store: TopicStore, current: Topic, *,
                     include_fair: bool = False) -> bool:
    """同档（或更高档）还有别的 topic 在等单通道推进器。

    只用于**时间片让位**：P0 抢占由 `higher_priority_waiting` 单独管；
    这里把"同优先级也要轮转"这件事说清楚。paused/closed/failed 不算。

    `include_fair=True` 是给**让位决策**用的：FAIR 暂停的 peer 就是"排队
    等下一班时间片的人"。以前它被跳过，结果让位者要等在跑者**跑完**才
    能恢复，而"每人跑半小时、睡半小时"的轮转从未发生——实测 2026-11-15：
    arch-scan 让位给 otel 后，otel 一个 epic 跑几个小时，它就一直睡。
    恢复判定（resume_paused 的 FAIR 分支）**保持 False**：如果恢复时也把
    FAIR-paused 的 peer 算成"在等"，两个都睡了的 topic 会互相等死。
    """
    for t in store.open_topics():
        if t.name == current.name:
            continue
        if t.phase == TopicPhase.PAUSED.value:
            if not (include_fair
                    and str(t.paused_by or "") == PausedBy.FAIR.value):
                continue
        if t.priority <= current.priority:
            return True
    return False


def higher_priority_waiting(store: TopicStore, my_priority: int) -> Topic | None:
    """有没有**比我更优先**的 topic 在等我让位。返回它，或 None。

    判据只看"在等"（RECEIVED / TAGGED），不看"在跑"——两个 P0 同时跑
    不是抢占问题，是调度问题。
    """
    for t in store.open_topics():
        if t.priority >= my_priority:
            continue
        if t.phase in (TopicPhase.RECEIVED.value, TopicPhase.TAGGED.value):
            return t
    return None


def should_yield(store: TopicStore, topic: Topic) -> Topic | None:
    """这个 topic 现在该不该让位。返回抢占者或 None。

    在**每个阶段边界**调一次。不在阶段中间调：中间让位会留下半个产物。
    """
    if topic.paused_by:
        return None                       # 已经被暂停了，等恢复
    return higher_priority_waiting(store, topic.priority)


# ── 人处理完判死的 topic，把它放回队列 ───────────────────────
#: 受控重开（quad-escalation-resolve / human_actions.recover）可回到的阶段。
#: 终态不在其中：CLOSED 是交付完了，FAILED 是这次要重开的那个状态本身。
RETRY_PHASES = {
    TopicPhase.TAGGED.value, TopicPhase.RECEIVED.value,
    TopicPhase.DISCOVERING.value, TopicPhase.PLANNING.value,
    TopicPhase.DISPATCHED.value, TopicPhase.RUNNING.value,
    TopicPhase.ASSEMBLING.value, TopicPhase.MERGING.value,
    TopicPhase.FINAL_REVIEW.value,
}

def retry(store: TopicStore, name: str, *, phase: str = "",
          by: str = "human", note: str = "") -> tuple[bool, str]:
    """把判死（转人工）的 topic 放回流程——legacy 引擎删除后只剩拒绝闸。

    旧实现允许把 failed/quarantined 的 legacy topic 直接改回运行阶段；
    v6.80 起 legacy 引擎已删除，改回去也没有推进器接它。现在统一 fail-closed：

    · Quad Topic：必须走 `flow.quad_escalation` 的受控重开
      （quad-escalation-resolve），由它串行处理 epoch/证据/检查轮数；
    · 其他（legacy）Topic：只保留账本，明确拒绝，不假装恢复。

    保留这个入口是为了让旧调用方（控制台 retry 按钮、autonomy 自动重试、
    manager-patrol、`flow.py retry`）拿到同一句可读的拒绝原因，而不是
    各自判断引擎后静默跳过。返回值仍是 `(成功, 说明/阶段)`。
    """
    if not store.exists(name):
        return False, f"topic 不存在：{name}"
    t = store.load(name)
    if t.engine_version == "quad_step_v1":
        return False, "Quad Topic 必须通过 quad-escalation-resolve 受控重开"
    return False, ("legacy 引擎已删除：该 Topic 只保留账本，不能重试推进；"
                   "请以 Quad 重新提交")


__all__ = ["IntakeResult", "submit", "pause_lower", "resume_paused",
           "higher_priority_waiting", "should_yield",
           "RETRY_PHASES", "retry"]
