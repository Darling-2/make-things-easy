from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import timedelta
from pathlib import Path

from agent_stack.runtime.paths import life_dir as _life_dir
from agent_stack.contracts import serde as SERDE
from agent_stack.store.topic import (
    CorruptStoreError, TopicStore, now, parse_ts)


def _file_sha256(path: Path | str) -> str:
    """文件 sha256（兼容 Python 3.10：3.11+ 才有 hashlib.file_digest）。"""
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

#: 批准有效期默认值（天）。批准是"当时看过这份内容"的授权，不是
#: 永久通行证：过期未执行必须重新审批。可用构造参数
#: ``approval_ttl_days`` 或环境变量覆盖；非正值 fail-closed 拒绝，
#: 不提供"永不过期"档位。
DEFAULT_APPROVAL_TTL_DAYS = 7.0
APPROVAL_TTL_ENV = "AGENT_STACK_OUTBOX_APPROVAL_TTL_DAYS"

#: 审批包状态机（单向）：awaiting_approval → approved → executing → executed
#:                                    ↘ rejected      ↑___________|
#:                                    approved → expired（TTL 到期未执行）
#: executing 只能经 claim_execution 原子认领进入（approved，或租约
#: 过期/owner 已死的 executing 回收重认领）；release_execution 是
#: "确认未发送"的唯一回退口（持 token 才能退回 approved）。
#: 已决/已执行/已过期一律不可再 decide——复活已执行包等于重复对外发送。
AWAITING = "awaiting_approval"
EXECUTING = "executing"

#: 执行租约默认值（秒）。认领后执行者崩溃，租约到期（或 owner pid
#: 已死）后另一执行者可回收重认领，旧 token 同时失效。可用构造
#: 参数 ``execution_ttl_s`` 或环境变量覆盖；非正值 fail-closed 拒绝。
DEFAULT_EXECUTION_TTL_S = 7200.0
EXECUTION_TTL_ENV = "AGENT_STACK_OUTBOX_EXECUTION_TTL_S"

# 记录类型标记（第十批 serde 逐面迁移）：审批包是安全面——旧口径坏
# JSON 静默当空账，decide 能把一份损坏的包批成 approved，mark_executed
# 会覆盖损坏证据。迁移后：新写带 ``_record_type``，旧格式无标记兼容
# 读但同样过校验；坏账明确 SerdeError 且拒绝覆盖写；list 坏项隔离
# 进 ``corrupt_items`` 清单（同 quad list 口径），不静默丢、不砖全表。
# 只校验**信封**字段：``action`` 是任意外部动作 payload，内容不做
# 形状假设，由 ``action_sha256`` 规范哈希绑定（改一字旧批准失效）；
# ``manifest`` 条目钉死 path/sha256 两键（decide 复验靠它们）。
OUTBOX_RECORD = "outbox_item.v1"

_ENVELOPE = SERDE.field_validator(
    str_fields=("id", "topic", "workstream", "reason", "action_sha256",
                "prepared_at", "decided_at", "decided_by", "executed_at",
                "expired_at", "evidence"),
    bool_fields=("executed", "approval_expired"),
    dict_fields=("action",),
    list_fields=("manifest",),
    enum_fields={"state": {"awaiting_approval", "approved", "rejected",
                           "expired", "executing", "executed"},
                 "kind": {"external_contact"}})


def _validate_outbox_item(d: dict) -> None:
    if not d:
        # 空 dict 只是 _locked/_read 的"文件不存在"创建占位，不是
        # 一份审批包：占位放行，落盘的空包由各入口的身份校验
        # （id/topic 与文件名绑定）按坏包拒绝，不会被批成 approved。
        return
    _ENVELOPE(d)
    # 核心字段必填：截断的包不许被 decide 批成 approved。
    for key in ("id", "topic", "state"):
        if not str(d.get(key) or ""):
            raise ValueError(f"字段 {key} 缺失或为空")
    for i, entry in enumerate(d.get("manifest") or []):
        if not isinstance(entry, dict):
            raise ValueError(f"manifest[{i}] 不是 object：{entry!r}")
        for key in ("path", "sha256"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise ValueError(f"manifest[{i}].{key} 缺失或不是 str")


SERDE.register_record(OUTBOX_RECORD, _validate_outbox_item)


def _needs_human_state():
    """needs-human.jsonl 的唯一写入口（带 flock 的读改写）。"""
    from agent_stack.ports import state as PSTATE
    return PSTATE.JsonState(_life_dir())


def action_digest(action: dict) -> str:
    """外部动作的规范哈希。审批必须绑定到**当前这一份内容**。"""
    body = json.dumps(action or {}, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _check_item(item: str) -> str:
    """审批包 id 格式闸（decide/mark_executed 同口径）：16 位小写 hex。

    id 直接拼进文件路径，未校验的 ``../../x`` 能改写任意 .json。
    """
    item = str(item or "")
    if len(item) != 16 or any(c not in "0123456789abcdef" for c in item):
        raise ValueError("outbox id 无效")
    return item


class Outbox:
    def __init__(self, store: TopicStore,
                 approval_ttl_days: float | None = None,
                 execution_ttl_s: float | None = None):
        self.store = store
        #: 最近一次 list() 隔离的坏审批包路径（坏账不静默丢，
        #: 上层可报告；同 QuadStore.corrupt_units 口径）。
        self.corrupt_items: list[str] = []
        if approval_ttl_days is None:
            raw = os.environ.get(APPROVAL_TTL_ENV, "").strip()
            try:
                approval_ttl_days = (float(raw) if raw
                                     else DEFAULT_APPROVAL_TTL_DAYS)
            except ValueError:
                raise ValueError(
                    f"{APPROVAL_TTL_ENV} 不是数字：{raw!r}") from None
        ttl = float(approval_ttl_days)
        if not ttl > 0:  # NaN 一并拒：比较恒 False
            raise ValueError(
                f"approval_ttl_days 必须为正数，得到 {approval_ttl_days!r}")
        self.approval_ttl = timedelta(days=ttl)
        if execution_ttl_s is None:
            raw = os.environ.get(EXECUTION_TTL_ENV, "").strip()
            try:
                execution_ttl_s = (float(raw) if raw
                                   else DEFAULT_EXECUTION_TTL_S)
            except ValueError:
                raise ValueError(
                    f"{EXECUTION_TTL_ENV} 不是数字：{raw!r}") from None
        exec_ttl = float(execution_ttl_s)
        if not exec_ttl > 0:  # NaN 一并拒
            raise ValueError(
                f"execution_ttl_s 必须为正数，得到 {execution_ttl_s!r}")
        self.execution_ttl_s = exec_ttl

    def prepare(self, topic: str, reason: str, files: list[str]) -> dict:
        if not self.store.exists(topic):
            raise ValueError("topic 不存在")
        root = (self.store.dir(topic) / "workspace").resolve()
        manifest = []
        for name in files:
            path = root / name
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or path.is_symlink():
                raise ValueError("outbox 产物越界")
            if any(part.startswith(".") for part in Path(name).parts):
                raise ValueError("outbox 不接受隐藏文件或凭据")
            if resolved.name in ("stack.env", "credentials.json") or resolved.suffix == ".env":
                raise ValueError("outbox 不接受凭据")
            if not resolved.is_file():
                continue
            digest = _file_sha256(resolved)
            manifest.append({"path": name, "sha256": digest})
        token = hashlib.sha256((topic + reason + repr(manifest)).encode()).hexdigest()[:16]
        row = {"id": token, "topic": topic, "reason": reason,
               "state": "awaiting_approval", "manifest": manifest,
               "prepared_at": now(), "executed": False}
        path = self.store.dir(topic) / "outbox" / f"{token}.json"
        with self.store._locked(path, {}, OUTBOX_RECORD) as data:
            if not data:
                if path.exists():
                    raise SERDE.SerdeError(
                        f"审批包文件为空包，拒绝覆盖：{path}")
                data.update(row)
        self.store.append_event(topic, {"event": "outbox.prepared", "id": token,
                                       "files": len(manifest), "executed": False})
        return self.store._read(path, {}, OUTBOX_RECORD)

    def prepare_action(self, topic: str, reason: str, action: dict, *,
                       workstream: str = "") -> dict:
        """外部联系动作的审批包。

        与 `prepare` 的区别：`prepare` 审批的是**产物文件**，这里审批的是
        **要对外发送的动作本身**（收件人、渠道、主题、正文、最少记录数）。
        动作按规范 JSON 计算哈希；正文或收件人改一个字，旧批准就失效。
        """
        if not self.store.exists(topic):
            raise ValueError("topic 不存在")
        if not isinstance(action, dict) or not action:
            raise ValueError("外部动作不能为空")
        body = json.dumps(action, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        digest = action_digest(action)
        token = hashlib.sha256(
            (topic + "|" + workstream + "|" + body).encode("utf-8")
        ).hexdigest()[:16]
        row = {"id": token, "topic": topic, "workstream": workstream,
               "kind": "external_contact", "reason": reason,
               "state": "awaiting_approval", "action": action,
               "action_sha256": digest, "prepared_at": now(),
               "executed": False}
        path = self.store.dir(topic) / "outbox" / f"{token}.json"
        created = False
        with self.store._locked(path, {}, OUTBOX_RECORD) as data:
            if not data:
                if path.exists():
                    raise SERDE.SerdeError(
                        f"审批包文件为空包，拒绝覆盖：{path}")
                data.update(row)
                created = True
        if created:
            # 事件在行落盘之后发：先发事件后落盘失败，审计里会有一条
            # 不存在的审批包。
            self.store.append_event(topic, {
                "event": "outbox.prepared", "id": token,
                "workstream": workstream, "kind": "external_contact",
                "executed": False})
            # 审批不是"看日志才知道"的事：把它写进看板的待人工清单，
            # 批准/拒绝/执行后再移除。批准前不会起任何会话。
            try:
                st = _needs_human_state()
                dead = f"{topic}|outbox|{token}"
                need = {
                    "at": now(), "first_seen": now(), "topic": topic,
                    "dead_key": dead,
                    "problem": f"外部联系待审批：{reason[:160]}",
                    "reason": (f"agent-stack flow outbox --topic {topic} "
                               f"--item {token} --decision approve"),
                    "goal": str((action or {}).get("body") or "")[:200],
                    "needs": "批准或拒绝外部联系；批准前不会发送",
                }
                st.update_lines(
                    "needs-human.jsonl",
                    lambda rows: None if any(
                        r.get("dead_key") == dead for r in rows) else [*rows, need])
            except Exception:  # noqa: BLE001  # noqa: swallow（看板提示写不进不影响审批包本身）
                pass
        return self.store._read(path, {}, OUTBOX_RECORD)

    def list(self, topic: str = "") -> list[dict]:
        topics = [self.store.load(topic)] if topic else self.store.list()
        out: list[dict] = []
        self.corrupt_items = []
        for t in topics:
            for p in sorted((self.store.dir(t.name) / "outbox").glob("*.json")):
                try:
                    row = self.store._read(p, {}, OUTBOX_RECORD)
                    # 身份绑定：包内 id/topic 必须与文件名/所在 topic
                    # 一致，串文件/搬包不许冒充本 topic 的批准。
                    if row.get("id") != p.stem or row.get("topic") != t.name:
                        raise SERDE.SerdeError(
                            f"审批包身份不符：{p} id={row.get('id')!r} "
                            f"topic={row.get('topic')!r}")
                except Exception:  # noqa: BLE001  # noqa: swallow（坏包隔离：一个损坏不砖全表，清单供上层报告；隔离即不放行）
                    self.corrupt_items.append(str(p))
                    continue
                out.append(row)
        # 认领 token 是执行者处置凭证，不进列表面；只有
        # claim_execution 返回值带它。
        for row in out:
            lease = row.get("execution_lease")
            if isinstance(lease, dict) and lease.get("token"):
                row["execution_lease"] = {**lease, "token": ""}
        return out

    def _approval_expired(self, row: dict) -> bool:
        """批准是否已过期。decided_at 缺失/解析不了按过期算——
        证明不了新鲜的批准不能放行（fail-closed），不按"未知=有效"。"""
        decided = parse_ts(str(row.get("decided_at") or ""))
        current = parse_ts(now())
        if decided is None or current is None:
            return True
        return current - decided > self.approval_ttl

    def _expire(self, topic: str, item: str) -> None:
        """把过期批准单向推进到 expired 并留事件（只发生一次）。

        锁内复核：并发下已被执行/已决的包不碰；事件在状态落盘后发，
        重复调用因 state 已变而静默无-op，不刷事件账。
        """
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        transitioned = False
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if (row.get("id") == item and row.get("topic") == topic
                    and str(row.get("state") or "") == "approved"
                    and not row.get("executed")
                    and self._approval_expired(row)):
                row.update(state="expired", expired_at=now(),
                           approval_expired=True)
                transitioned = True
        if transitioned:
            self._needs_human_remove(topic, item)
            self.store.append_event(topic, {
                "event": "outbox.approval_expired", "id": item,
                "executed": False})

    def approved_for(self, topic: str, workstream: str = "",
                     action: dict | None = None) -> dict:
        """这个工作流（或这个 topic 的任一工作流）已获批准的审批包。

        `action` 非空时必须**内容哈希一致**：用户批准的是 A 版正文，
        规划者后来把正文改成 B 版，旧批准不能继续放行。
        已执行的包不是有效批准（执行完再返回等于允许重复发送）；
        过期批准转 expired 留痕后同样不放行。
        """
        want = action_digest(action) if action is not None else ""
        rows = self.list(topic)
        if self.corrupt_items:
            # list 隔离坏包供展示；放行路径不许"跳过坏包继续放行"——
            # 坏包可能是被改过的批准，账面不清时明确报错（fail-closed），
            # 人工处理坏包后再放行。
            raise CorruptStoreError(
                Path(self.corrupt_items[0]),
                f"outbox 存在坏审批包，拒绝放行：{self.corrupt_items}")
        for row in rows:
            state = str(row.get("state") or "")
            if state == EXECUTING:
                # 执行中且租约有效：不是可放行的批准（另一执行者
                # 正在发，再放行就是双发）。租约过期/owner 已死
                # 的 executing 可回收，返回供 claim_execution
                # 原子重认领——但 approved_for 本身不认领，
                # 真正的互斥在 claim 的锁内 CAS。
                if not self._execution_reclaimable(row):
                    continue
            elif state != "approved":
                continue
            if row.get("executed"):
                continue
            if workstream and str(row.get("workstream") or "") != workstream:
                continue
            if want and str(row.get("action_sha256") or "") != want:
                continue
            if state == "approved" and self._approval_expired(row):
                item = str(row.get("id") or "")
                if len(item) == 16:
                    self._expire(topic, item)
                continue
            return row
        return {}

    def rejected_for(self, topic: str, workstream: str = "",
                     action: dict | None = None) -> dict:
        want = action_digest(action) if action is not None else ""
        rows = self.list(topic)
        if self.corrupt_items:
            raise CorruptStoreError(
                Path(self.corrupt_items[0]),
                f"outbox 存在坏审批包，拒绝判定：{self.corrupt_items}")
        for row in rows:
            if str(row.get("state") or "") != "rejected":
                continue
            if workstream and str(row.get("workstream") or "") != workstream:
                continue
            if want and str(row.get("action_sha256") or "") != want:
                continue
            return row
        return {}

    def _execution_reclaimable(self, row: dict) -> bool:
        """executing 租约是否可回收：到期，或 owner pid 已死。

        租约形状坏/缺失按可回收算——证明不了有人在执行的 executing
        不能永久卡死批准；回收仍走 claim 锁内 CAS，不会双认领。
        pid 复用是残余风险（新进程占了旧 pid 会误判在执行），
        租约到期是兜底。
        """
        lease = row.get("execution_lease")
        if not isinstance(lease, dict):
            return True
        # 注意不查 token：list() 面已把 token 抹掉，这里只按
        # 到期/pid 判定；真互斥在 claim 锁内对未抹除的行复核。
        try:
            expires = float(lease.get("expires_ts") or 0)
        except (TypeError, ValueError):
            return True
        if expires <= time.time():
            return True
        pid = lease.get("pid")
        if isinstance(pid, int) and pid > 0 and pid != os.getpid():
            from agent_stack.ports import process as PPROC
            if not PPROC.alive(pid):
                return True
        return False

    def claim_execution(self, topic: str, item: str, *,
                        owner: str = "") -> dict:
        """原子认领执行权：approved → executing（锁内 CAS）。

        并发双执行者只有一个认领成功，另一个抛 ValueError——
        这是关掉"两个执行者同时看到 approved 都对外发送"窗口的
        唯一闸口，approved_for 只是查询、不构成互斥。
        executing 且租约过期/owner 已死可回收重认领，旧 token
        随之失效（旧执行者复活也 mark 不了账）。
        返回行含 ``execution_lease.token``，mark_executed /
        release_execution / renew_execution 必须持它。
        批准 TTL 在认领时复核（过期转 expired 不认领）；回收
        重认领不复核批准 TTL——执行已经开始过，卡在半路的包
        需要能被收尾或明确释放，而不是被 TTL 吞掉。
        """
        item = _check_item(item)
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        token = secrets.token_hex(16)
        claimed = False
        reclaimed = False
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if row.get("id") != item or row.get("topic") != topic:
                raise ValueError("审批包身份不符，拒绝认领执行")
            state = str(row.get("state") or "")
            if row.get("executed"):
                raise ValueError(f"outbox 项已执行，不可认领（id={item}）")
            if state == "approved":
                if self._approval_expired(row):
                    row.update(state="expired", expired_at=now(),
                               approval_expired=True)
                    # 落盘后在锁外补事件；这里先标记待发。
                    claimed = None  # type: ignore[assignment]
                else:
                    claimed = True
            elif state == EXECUTING and self._execution_reclaimable(row):
                claimed = True
                reclaimed = True
            else:
                raise ValueError(
                    f"outbox 项不可认领执行：state={state or '(空)'}"
                    f"（id={item}，可能已有执行者持租约）")
            if claimed:
                row.update(
                    state=EXECUTING,
                    execution_lease={
                        "token": token,
                        "owner": str(owner or "")[:200],
                        "pid": os.getpid(),
                        "claimed_at": now(),
                        "expires_ts": time.time() + self.execution_ttl_s,
                    },
                    execution_claims=int(row.get("execution_claims") or 0) + 1)
        if claimed is None:
            self._needs_human_remove(topic, item)
            self.store.append_event(topic, {
                "event": "outbox.approval_expired", "id": item,
                "executed": False})
            raise ValueError(f"批准已过期，不可认领执行（id={item}）")
        self.store.append_event(topic, {
            "event": "outbox.execution_claimed", "id": item,
            "owner": str(owner or "")[:200], "reclaimed": reclaimed,
            "executed": False})
        return self.store._read(path, {}, OUTBOX_RECORD)

    def _check_lease(self, row: dict, item: str, claim_token: str) -> None:
        lease = row.get("execution_lease")
        held = str(lease.get("token") or "") if isinstance(lease, dict) else ""
        if (str(row.get("state") or "") != EXECUTING or not claim_token
                or not held
                or not hmac.compare_digest(held, str(claim_token))):
            raise ValueError(
                f"outbox 执行租约无效（id={item}）："
                "mark/release/renew 必须持 claim_execution 的 token，"
                "租约被回收后旧 token 失效")

    def renew_execution(self, topic: str, item: str, *,
                        claim_token: str = "") -> dict:
        """执行者续租（长会话防租约中途被回收）。"""
        item = _check_item(item)
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            self._check_lease(row, item, claim_token)
            lease = dict(row["execution_lease"])
            lease["expires_ts"] = time.time() + self.execution_ttl_s
            row["execution_lease"] = lease
        return self.store._read(path, {}, OUTBOX_RECORD)

    def release_execution(self, topic: str, item: str, *,
                          claim_token: str = "") -> dict:
        """确认未发送时释放认领：executing → approved（持 token）。

        只给"确定没对外发"的失败路径用；不确定发没发就不要
        release——让租约过期回收，回收者先核证据再决定。
        """
        item = _check_item(item)
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if row.get("executed"):
                raise ValueError(f"outbox 项已执行，不可释放（id={item}）")
            self._check_lease(row, item, claim_token)
            row.update(state="approved")
            row.pop("execution_lease", None)
        self.store.append_event(topic, {
            "event": "outbox.execution_released", "id": item,
            "executed": False})
        return self.store._read(path, {}, OUTBOX_RECORD)

    def mark_executed(self, topic: str, item: str, *, evidence: str = "",
                      claim_token: str = "") -> dict:
        """批准包执行落账：仅 executing 且持认领 token 可迁移。

        未认领直接 mark、错 token、租约已被回收后旧 token 落账
        一律抛错——执行标记是"对外动作已发生"的账，谁都能写
        这本账，认领互斥就只是装饰。租约到期但未被回收时
        token 仍可落账：动作已经发生，拒绝落账只会让批准留在
        可复用状态，更危险（与批准 TTL 不闸落账同口径）。
        """
        item = _check_item(item)
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if row.get("id") != item or row.get("topic") != topic:
                raise ValueError("审批包身份不符，拒绝标记执行")
            if row.get("executed"):
                raise ValueError(
                    f"outbox 项已执行，不可重复标记（id={item}）")
            self._check_lease(row, item, claim_token)
            row.update(state="executed", executed=True,
                       executed_at=now(),
                       evidence=str(evidence or "")[:1000])
            row.pop("execution_lease", None)
        self._needs_human_remove(topic, item)
        self.store.append_event(topic, {"event": "outbox.executed", "id": item,
                                       "executed": True})
        return self.store._read(path, {}, OUTBOX_RECORD)

    def _needs_human_remove(self, topic: str, item: str) -> None:
        try:
            dead = f"{topic}|outbox|{item}"
            _needs_human_state().update_lines(
                "needs-human.jsonl",
                lambda rows: [r for r in rows if r.get("dead_key") != dead])
        except Exception:  # noqa: BLE001  # noqa: swallow（看板提示清不掉不影响审批结果）
            pass

    def _validate_approved_content(self, topic: str, row: dict,
                                   approved: bool) -> None:
        # 内容校验只闸批准：拒绝是安全方向，产物已变/已丢时人仍
        # 必须能把包关掉，否则坏包永久卡在 awaiting。
        if not approved:
            return
        if row.get("action_sha256"):
            body = json.dumps(row.get("action") or {}, ensure_ascii=False,
                              sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            if digest != row.get("action_sha256"):
                raise ValueError("审批动作已改变，旧审批包不能放行")
            return
        manifest = row.get("manifest")
        if not isinstance(manifest, list) or not manifest:
            raise ValueError(
                "审批包 manifest 为空/形状不对，拒绝放行，"
                "请重新生成审批包")
        root = (self.store.dir(topic) / "workspace").resolve()
        for entry in manifest:
            if (not isinstance(entry, dict)
                    or not entry.get("path")
                    or not entry.get("sha256")):
                raise ValueError(
                    "审批包 manifest 条目形状不对，请重新生成审批包")
            p = (root / str(entry["path"])).resolve()
            if not p.is_relative_to(root) or not p.is_file():
                raise ValueError("产物越界或丢失，请重新生成审批包")
            digest = _file_sha256(p)
            if digest != entry["sha256"]:
                raise ValueError("产物已改变，旧审批包不能放行")

    def decide(self, topic: str, item: str, *, approved: bool,
               who: str = "") -> dict:
        """审批裁决：仅 awaiting_approval 可迁移（锁内复核，并发后写者报错）。

        已批准/已拒绝/已过期/已执行的包再 decide 一律抛错，不复活、
        不翻转。`who` 是审批人（调用方传认证身份；缺省空串表示调用方
        未表明身份——不伪造 "human"），落盘 decided_by 并进事件账。
        """
        item = _check_item(item)
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if row.get("id") != item or row.get("topic") != topic:
                raise ValueError("审批包身份不符，拒绝裁决")
            state = str(row.get("state") or "")
            if state != AWAITING or row.get("executed"):
                raise ValueError(
                    f"outbox 项已裁决/已执行，不可重复 decide："
                    f"state={state or '(空)'} "
                    f"executed={bool(row.get('executed'))}（id={item}）")
            self._validate_approved_content(topic, row, approved)
            row.update(state="approved" if approved else "rejected",
                       decided_at=now(), decided_by=str(who or "")[:200],
                       executed=False)
        self._needs_human_remove(topic, item)
        self.store.append_event(topic, {
            "event": "outbox.decided", "id": item, "approved": approved,
            "executed": False, "who": str(who or "")[:200],
            "decided_by": str(who or "")[:200]})
        return self.store._read(path, {}, OUTBOX_RECORD)
