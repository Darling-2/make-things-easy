from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.store.topic import TopicStore, now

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
                "prepared_at", "decided_at", "executed_at", "evidence"),
    bool_fields=("executed",),
    dict_fields=("action",),
    list_fields=("manifest",),
    enum_fields={"state": {"awaiting_approval", "approved", "rejected"},
                 "kind": {"external_contact"}})


def _validate_outbox_item(d: dict) -> None:
    _ENVELOPE(d)
    # 核心字段必填：截断成 {} 的包不许被 decide 批成 approved。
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
    root = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()) / "life"
    return PSTATE.JsonState(root)


def action_digest(action: dict) -> str:
    """外部动作的规范哈希。审批必须绑定到**当前这一份内容**。"""
    body = json.dumps(action or {}, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class Outbox:
    def __init__(self, store: TopicStore):
        self.store = store
        #: 最近一次 list() 隔离的坏审批包路径（坏账不静默丢，
        #: 上层可报告；同 QuadStore.corrupt_units 口径）。
        self.corrupt_items: list[str] = []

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
            with resolved.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            manifest.append({"path": name, "sha256": digest})
        token = hashlib.sha256((topic + reason + repr(manifest)).encode()).hexdigest()[:16]
        row = {"id": token, "topic": topic, "reason": reason,
               "state": "awaiting_approval", "manifest": manifest,
               "prepared_at": now(), "executed": False}
        path = self.store.dir(topic) / "outbox" / f"{token}.json"
        with self.store._locked(path, {}, OUTBOX_RECORD) as data:
            if not data:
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
                data.update(row)
                created = True
                self.store.append_event(topic, {
                    "event": "outbox.prepared", "id": token,
                    "workstream": workstream, "kind": "external_contact",
                    "executed": False})
        if created:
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
        return out

    def approved_for(self, topic: str, workstream: str = "",
                     action: dict | None = None) -> dict:
        """这个工作流（或这个 topic 的任一工作流）已获批准的审批包。

        `action` 非空时必须**内容哈希一致**：用户批准的是 A 版正文，
        规划者后来把正文改成 B 版，旧批准不能继续放行。
        """
        want = action_digest(action) if action is not None else ""
        for row in self.list(topic):
            if str(row.get("state") or "") != "approved":
                continue
            if workstream and str(row.get("workstream") or "") != workstream:
                continue
            if want and str(row.get("action_sha256") or "") != want:
                continue
            return row
        return {}

    def rejected_for(self, topic: str, workstream: str = "",
                     action: dict | None = None) -> dict:
        want = action_digest(action) if action is not None else ""
        for row in self.list(topic):
            if str(row.get("state") or "") != "rejected":
                continue
            if workstream and str(row.get("workstream") or "") != workstream:
                continue
            if want and str(row.get("action_sha256") or "") != want:
                continue
            return row
        return {}

    def mark_executed(self, topic: str, item: str, *, evidence: str = "") -> dict:
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if row.get("id") != item or row.get("topic") != topic:
                raise ValueError("审批包身份不符，拒绝标记执行")
            row.update(executed=True, executed_at=now(),
                       evidence=str(evidence or "")[:1000])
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

    def decide(self, topic: str, item: str, *, approved: bool) -> dict:
        if len(item) != 16 or any(c not in "0123456789abcdef" for c in item):
            raise ValueError("outbox id 无效")
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}, OUTBOX_RECORD) as row:
            if row.get("id") != item or row.get("topic") != topic:
                raise ValueError("审批包身份不符，拒绝裁决")
            if row.get("action_sha256"):
                body = json.dumps(row.get("action") or {}, ensure_ascii=False,
                                  sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                if digest != row.get("action_sha256"):
                    raise ValueError("审批动作已改变，旧审批包不能放行")
            else:
                root = (self.store.dir(topic) / "workspace").resolve()
                for entry in row.get("manifest", []):
                    p = (root / entry["path"]).resolve()
                    if not p.is_relative_to(root) or not p.is_file():
                        raise ValueError("产物越界或丢失，请重新生成审批包")
                    with p.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    if digest != entry["sha256"]:
                        raise ValueError("产物已改变，旧审批包不能放行")
            row.update(state="approved" if approved else "rejected",
                       decided_at=now(), executed=False)
        self._needs_human_remove(topic, item)
        self.store.append_event(topic, {"event": "outbox.decided", "id": item,
                                       "approved": approved, "executed": False})
        return self.store._read(path, {}, OUTBOX_RECORD)
