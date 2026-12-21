from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from agent_stack.store.topic import TopicStore, now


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
        with self.store._locked(path, {}) as data:
            if not data:
                data.update(row)
        self.store.append_event(topic, {"event": "outbox.prepared", "id": token,
                                       "files": len(manifest), "executed": False})
        return self.store._read(path, {})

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
        with self.store._locked(path, {}) as data:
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
        return self.store._read(path, {})

    def list(self, topic: str = "") -> list[dict]:
        topics = [self.store.load(topic)] if topic else self.store.list()
        return [self.store._read(p, {}) for t in topics
                for p in (self.store.dir(t.name) / "outbox").glob("*.json")]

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
        with self.store._locked(path, {}) as row:
            row.update(executed=True, executed_at=now(),
                       evidence=str(evidence or "")[:1000])
        self._needs_human_remove(topic, item)
        self.store.append_event(topic, {"event": "outbox.executed", "id": item,
                                       "executed": True})
        return self.store._read(path, {})

    def _needs_human_remove(self, topic: str, item: str) -> None:
        try:
            dead = f"{topic}|outbox|{item}"
            _needs_human_state().update_lines(
                "needs-human.jsonl",
                lambda rows: [r for r in rows if r.get("dead_key") != dead])
        except Exception:  # noqa: BLE001  # noqa: swallow（看板提示清不掉不影响审批结果）
            pass

    def decide(self, topic: str, item: str, *, approved: bool,
               who: str = "human") -> dict:
        if len(item) != 16 or any(c not in "0123456789abcdef" for c in item):
            raise ValueError("outbox id 无效")
        path = self.store.dir(topic) / "outbox" / f"{item}.json"
        if not path.exists():
            raise ValueError("outbox 项不存在")
        with self.store._locked(path, {}) as row:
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
                       decided_at=now(), decided_by=str(who or "human"),
                       executed=False)
        self._needs_human_remove(topic, item)
        self.store.append_event(topic, {"event": "outbox.decided", "id": item,
                                       "approved": approved, "executed": False,
                                       "who": str(who or "human")})
        return self.store._read(path, {})
