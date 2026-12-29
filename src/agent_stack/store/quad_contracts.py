"""Quad store 的事件/契约/导出/树视图子域 mixin（由 `store/quad.py` 组合）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK
from agent_stack.store.quad_common import _json_fingerprint
from agent_stack.store.topic import now


class QuadContractsMixin:
    def append_event(self, unit_id: str, event: dict) -> None:
        path = self.root / self._safe_id(unit_id) / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": now(), **event}
        with open(path, "a", encoding="utf-8") as f:
            FILELOCK.lock(f)
            try:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            finally:
                FILELOCK.unlock(f)
        # F3 统一事件信封双写（store/event_envelope.py）：同 topic 级写入点，
        # sidecar 失败只留痕、不影响 legacy 账本（也不改变本方法的异常语义）。
        try:
            from agent_stack.store import event_envelope as _ENV
            _ENV.dual_write(path, row, unit=unit_id)
        except Exception as exc:  # noqa: swallow（F3 sidecar 是派生投影，失败不影响 legacy 账本）
            print(f"! 事件信封写不进 {path}（{type(exc).__name__}: {exc}）",
                  file=sys.stderr, flush=True)

    def _unit_dir(self, unit_id: str) -> Path:
        return self.root / self._safe_id(unit_id)

    def contracts_dir(self, parent_id: str) -> Path:
        return self._unit_dir(parent_id) / "contracts"

    @staticmethod
    def _export_dir(key: str) -> str:
        """exports/<key>/ 目录名：正常 key 直接可读，异常字符加哈希防冲突。"""
        raw = str(key or "")
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-")[:60]
        if safe == raw and safe:
            return safe
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"{safe or 'export'}-{digest}"

    @staticmethod
    def _export_name(key: str) -> str:
        """旧版扁平导出文件名（读取兼容用）。"""
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(key or "")).strip("._-")[:60]
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:12]
        return f"{safe or 'export'}-{digest}.json"

    def write_contract_bundle(self, parent_id: str, contracts: list[dict], *,
                              version: int = 1, exports: list | None = None) -> dict:
        """父级托管 contracts/ 契约区：写当前版本 + 版本归档。"""
        pid = self._safe_id(parent_id)
        rows = [dict(x) for x in (contracts or []) if isinstance(x, dict)]
        for row in rows:
            row.setdefault("version", str(version))
        bundle = {
            "version": int(version), "parent_id": pid,
            "contracts": rows, "exports": list(exports or []),
            "updated_at": now(),
        }
        base = self.contracts_dir(pid)
        with self._locked():
            self._atomic(base / "versions" / f"interface-v{int(version)}.json", bundle)
            self._atomic(base / "current.json", bundle)
        self.append_event(pid, {"event": "unit.contracts.published",
                                "version": int(version),
                                "contracts": len(rows)})
        return bundle

    def read_contract_bundle(self, parent_id: str) -> dict:
        data = self._read(self.contracts_dir(parent_id) / "current.json")
        return data if isinstance(data, dict) else {}

    def save_contract_cr(self, parent_id: str, cr: dict) -> dict:
        pid = self._safe_id(parent_id)
        cr_id = self._safe_id(str(cr.get("cr_id") or cr.get("request_id") or ""))
        out = {**dict(cr), "cr_id": cr_id, "parent_id": pid,
               "updated_at": now()}
        with self._locked():
            self._atomic(self.contracts_dir(pid) / "crs" / f"{cr_id}.json", out)
        return out

    def list_contract_crs(self, parent_id: str) -> list[dict]:
        directory = self.contracts_dir(parent_id) / "crs"
        if not directory.is_dir():
            return []
        rows = []
        for path in sorted(directory.glob("*.json")):
            data = self._read(path)
            if isinstance(data, dict) and data.get("cr_id"):
                rows.append(data)
        return rows

    def record_cr_review(self, parent_id: str, cr_id: str, unit_id: str,
                         decision: str, reason: str = "") -> dict:
        pid = self._safe_id(parent_id)
        cid = self._safe_id(cr_id)
        uid = self._safe_id(unit_id)
        if decision not in {"approve", "reject", "abstain"}:
            raise ValueError(f"CR 审阅结论非法：{decision!r}")
        path = self.contracts_dir(pid) / "crs" / f"{cid}.json"
        with self._locked():
            cr = self._read(path)
            if not cr:
                raise KeyError(f"ContractCR 不存在：{pid}/{cid}")
            reviews = dict(cr.get("reviews") or {})
            reviews[uid] = {"decision": decision, "reason": str(reason or "")[:500],
                            "at": now()}
            cr["reviews"] = reviews
            cr["updated_at"] = now()
            self._atomic(path, cr)
        return cr

    def find_lca(self, unit_ids: list[str]) -> str:
        """返回一组 Unit 的最低公共祖先（LCA）；单元素返回其父（无父则自身）。"""
        ids = [self._safe_id(x) for x in unit_ids if str(x or "").strip()]
        if not ids:
            raise ValueError("find_lca 需要至少一个 unit_id")
        units = {u.unit_id: u for u in self.list()}
        chains: list[list[str]] = []
        for uid in ids:
            if uid not in units:
                raise KeyError(f"Unit 不存在：{uid}")
            chain: list[str] = []
            cur = uid
            seen: set[str] = set()
            while cur and cur not in seen:
                seen.add(cur)
                chain.append(cur)
                parent = units.get(cur).parent_id if cur in units else None
                if not parent:
                    break
                cur = parent
            chains.append(chain)
        common = set(chains[0])
        for chain in chains[1:]:
            common &= set(chain)
        if not common:
            raise ValueError(f"Unit 没有公共祖先：{ids}")
        depth: dict[str, int] = {}
        for chain in chains:
            for idx, uid in enumerate(chain):
                depth[uid] = max(depth.get(uid, 0), len(chain) - 1 - idx)
        return max(common, key=lambda uid: (depth.get(uid, 0),
                                            -len(units[uid].children_ids or [])))

    def _resolve_export_lca(self, provider: str,
                            consumers: list[str]) -> str:
        """有消费者时取多方 LCA；无消费者时退到 provider 父级或自身。"""
        if consumers:
            return self.find_lca([provider, *consumers])
        unit = self.load(provider)
        return unit.parent_id or provider

    def _apply_export_version(self, record: dict, previous: dict | None,
                              prev_port: str, new_port: str) -> None:
        """按上一版 port 指纹决定版本：形状变更递增并留 superseded 标记，
        同形状重发沿用旧版本号。"""
        if previous and prev_port and new_port and prev_port != new_port:
            # 接口形状变了：版本递增并留 superseded 事件，消费者不能
            # 拿着旧形状的 READY 继续假装兼容。
            record["version"] = int(previous.get("version") or 1) + 1
            record["supersedes_port_sha256"] = prev_port
        elif previous:
            record["version"] = int(previous.get("version") or 1)

    def publish_export(self, provider_id: str, key: str, payload: dict | None = None,
                       *, consumer_ids: list[str] | None = None,
                       status: str = "ready", version: int = 1) -> dict:
        """契约级提前发布：在 LCA 的 contracts/exports/<key> 写 READY。"""
        provider = self._safe_id(provider_id)
        key = str(key or "").strip()
        if not key:
            raise ValueError("export key 不能为空")
        consumers = [self._safe_id(x) for x in (consumer_ids or [])]
        lca = self._resolve_export_lca(provider, consumers)
        record = {
            "version": int(version), "key": key, "status": str(status),
            "provider_id": provider, "consumer_ids": consumers,
            "lca_id": lca, "payload": dict(payload or {}),
            "payload_sha256": _json_fingerprint(dict(payload or {})),
            "published_at": now(),
        }
        path = (self.contracts_dir(lca) / "exports" / self._export_dir(key)
                / "export.json")
        previous = self.read_export(lca, key)
        prev_port = str(((previous or {}).get("payload") or {}).get(
            "port_sha256") or "")
        new_port = str(record["payload"].get("port_sha256") or "")
        self._apply_export_version(record, previous, prev_port, new_port)
        with self._locked():
            self._atomic(path, record)
        self.append_event(provider, {"event": "unit.export.published",
                                     "key": key, "lca_id": lca,
                                     "status": record["status"],
                                     "version": record["version"],
                                     "port_sha256": new_port,
                                     "supersedes": prev_port or None})
        return record

    def read_export(self, lca_id: str, key: str) -> dict | None:
        base = self.contracts_dir(lca_id) / "exports"
        for path in (base / self._export_dir(key) / "export.json",
                     base / self._export_name(key)):
            data = self._read(path)
            if isinstance(data, dict) and data.get("key"):
                return data
        return None

    def export_ready(self, provider_id: str, key: str,
                     consumer_id: str = "") -> dict | None:
        """若 provider 对 key 的承诺已验绿发布 READY，返回导出记录。"""
        provider = self._safe_id(provider_id)
        key = str(key or "").strip()
        if not key:
            return None
        lca = ""
        if consumer_id:
            try:
                lca = self.find_lca([provider, self._safe_id(consumer_id)])
            except (ValueError, KeyError):
                return None
        else:
            try:
                unit = self.load(provider)
                lca = unit.parent_id or provider
            except KeyError:
                return None
        record = self.read_export(lca, key)
        if record and record.get("provider_id") == provider \
                and record.get("status") == "ready":
            return record
        return None

    def list_exports(self, lca_id: str) -> list[dict]:
        directory = self.contracts_dir(lca_id) / "exports"
        if not directory.is_dir():
            return []
        rows = []
        paths = list(directory.glob("*/export.json")) + list(directory.glob("*.json"))
        for path in sorted(paths):
            data = self._read(path)
            if isinstance(data, dict) and data.get("key"):
                rows.append(data)
        return rows

    def tree_view(self, root_id: str) -> dict:
        def node(uid: str) -> dict:
            u = self.load(uid)
            return {
                "unit_id": u.unit_id, "goal": u.goal, "phase": u.phase,
                "schedule_state": u.schedule_state, "blocked_by": u.blocked_by,
                "depends_on": u.depends_on, "children": [node(x) for x in u.children_ids],
                "checks": u.checks, "failure_reason": u.failure_reason,
                # 父树给这一支的职责契约（kind/deliverable/acceptance）；
                # 控制台/外部投影不用再自己解析 inherit_context。
                "child_contract": dict((u.inherit_context or {}).get("child_contract")
                                       or {}),
                "control_state": u.control_state, "epoch": u.epoch,
                "pause_id": u.pause_id, "active_attempt_id": u.active_attempt_id,
                "replan_pending": u.replan_pending, "superseded_by": u.superseded_by,
                "infra_streak": u.infra_streak, "last_infra_at": u.last_infra_at,
                "context_handoff": u.context_handoff,
                "spec": dict(u.spec or {}), "handoff": dict(u.handoff or {}),
                "escalations": [{
                    "escalation_id": x.get("escalation_id"),
                    "status": x.get("status"), "cause": x.get("cause"),
                    "gate": x.get("gate"), "round": x.get("round"),
                    "limit": x.get("limit"), "created_at": x.get("created_at"),
                    "failed_from_phase": x.get("failed_from_phase"),
                    "resolution_request_id": x.get("resolution_request_id"),
                } for x in self.list_escalations(uid)],
            }
        return node(root_id)
