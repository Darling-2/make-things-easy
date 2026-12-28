"""Quad-Step Unit 的持久账本：原子文件、CAS、树与事件。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.contracts.unit import ControlState, QuadPhase, QuadUnit, ScheduleState
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.state import fsync_dir
from agent_stack.store.topic import TopicStore, now


_ID = re.compile(r"^[A-Za-z0-9_-]+$")

#: 记录类型标记（第八批 serde 逐面迁移）：unit.json 新写带
#: ``_record_type``，旧格式兼容读但过校验（枚举/容器 from_dict 已查，
#: 这里补 str/int/bool 字段类型——rev="x" 以前能读进来到 CAS 才炸）。
UNIT_RECORD = "quad_unit.v1"


def _validate_unit(d: dict) -> None:
    SERDE.field_validator(
        str_fields=("unit_id", "topic_id", "goal", "session_affinity",
                    "mode", "worktree", "failure_reason", "pause_id",
                    "active_attempt_id", "superseded_by", "last_infra_at",
                    "execution_mode", "phase_mode"),
        int_fields=("rev", "created_seq", "epoch", "infra_streak"),
        bool_fields=("macro_subdivision_used", "replan_pending"),
    )(d)
    if d.get("parent_id") is not None and \
            not isinstance(d.get("parent_id"), str):
        raise ValueError(f"字段 parent_id 不是 str/None：{d['parent_id']!r}")
    QuadUnit.from_dict(d)  # 枚举域 + 容器形状（既有校验，复用不重写）


SERDE.register_record(UNIT_RECORD, _validate_unit)

#: 预算预留租约 TTL：派发（会话/LLM/审查）正常远短于此；超过即视为
#: owner 已死或失联，预留可回收。回收时按估算 token 入账（fail-closed：
#: 反复杀进程不能成为绕过 token 上限的通道），calls 预留时已入账。
RESERVATION_TTL_S = 2 * 3600.0
#: 已结算预留 id 的保留上限（幂等判重用），超出丢最旧。
_SETTLED_KEEP = 512


def _pid_alive(pid: object) -> bool:
    """owner pid 是否还活着。判不了（非 POSIX/形状坏）按活着处理，
    只靠 TTL 回收——宁可晚回收，不误杀在飞派发的预留。"""
    try:
        pid_i = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    if pid_i <= 0 or pid_i == os.getpid() or os.name != "posix":
        return True
    try:
        os.kill(pid_i, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _reservation_expired(entry: dict, now_ts: float) -> bool:
    try:
        created = float(entry.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0.0
    if created > 0 and now_ts - created > RESERVATION_TTL_S:
        return True
    return not _pid_alive(entry.get("owner_pid"))


def _prune_settled(settled: dict) -> dict:
    if len(settled) <= _SETTLED_KEEP:
        return settled
    items = sorted(settled.items(),
                   key=lambda kv: float((kv[1] or {}).get("at") or 0)
                   if isinstance(kv[1], dict) else 0.0)
    return dict(items[-_SETTLED_KEEP:])


def _json_fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class QuadStore:
    def __init__(self, topics: TopicStore, topic: str):
        self.topics = topics
        self.topic = topic
        self.root = topics.dir(topic) / "nodes"
        self.lock_path = self.root / ".lock"

    def _safe_id(self, unit_id: str) -> str:
        uid = str(unit_id or "").strip()
        if not uid or not _ID.fullmatch(uid):
            raise ValueError(f"unit_id 非法：{unit_id!r}")
        return uid

    def _path(self, unit_id: str) -> Path:
        return self.root / self._safe_id(unit_id) / "unit.json"

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as lock:
            FILELOCK.lock(lock)
            try:
                yield
            finally:
                FILELOCK.unlock(lock)

    @contextmanager
    def intervention_control_locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".intervention-control.lock", "a+", encoding="utf-8") as lock:
            FILELOCK.lock(lock)
            try:
                yield
            finally:
                FILELOCK.unlock(lock)

    @contextmanager
    def escalation_control_locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".escalation-control.lock", "a+", encoding="utf-8") as lock:
            FILELOCK.lock(lock)
            try:
                yield
            finally:
                FILELOCK.unlock(lock)

    @staticmethod
    def _read(path: Path, record_tag: str = "") -> dict:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            if record_tag:
                raise SERDE.SerdeError(
                    f"记录文件坏 JSON：{path}：{exc}") from exc
            raise
        if record_tag:
            return SERDE.check_record(record_tag, d, where=str(path))
        return d

    @staticmethod
    def _atomic_raw(path: Path, raw: bytes) -> None:
        """原子写原始字节（批量 CAS 提交与失败回滚共用）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            fsync_dir(path.parent)
        finally:
            Path(tmp).unlink(missing_ok=True)

    @classmethod
    def _atomic(cls, path: Path, d: dict, record_tag: str = "") -> None:
        if record_tag:
            d = SERDE.stamp_record(record_tag, d, where=str(path))
        raw = (json.dumps(d, ensure_ascii=False, sort_keys=True, indent=2)
               + "\n").encode("utf-8")
        cls._atomic_raw(path, raw)

    def init_root(self, unit_id: str, goal: str,
                  inherit_context: dict | None = None) -> QuadUnit:
        uid = self._safe_id(unit_id)
        with self._locked():
            path = self._path(uid)
            if path.exists():
                return QuadUnit.from_dict(self._read(path, UNIT_RECORD))
            context = dict(inherit_context or {})
            from agent_stack.contracts.unit_spec import normalize_spec
            rec = QuadUnit(unit_id=uid, topic_id=self.topic, parent_id=None,
                           goal=str(goal), inherit_context=context,
                           spec=normalize_spec(context, goal=str(goal)))
            self._atomic(path, rec.to_dict(), UNIT_RECORD)
            return rec

    def load(self, unit_id: str) -> QuadUnit:
        d = self._read(self._path(unit_id), UNIT_RECORD)
        if not d:
            raise KeyError(f"Unit 不存在：{self.topic}/{unit_id}")
        return QuadUnit.from_dict(d)

    def list(self) -> list[QuadUnit]:
        marker = self.root / ".children-transaction.json"
        if marker.exists():
            with self._locked():
                self._recover_children_transaction_locked()
        return self._list_unlocked()

    def _list_unlocked(self) -> list[QuadUnit]:
        if not self.root.exists():
            return []
        out = []
        self.corrupt_units: list[str] = []
        for path in sorted(self.root.glob("*/unit.json")):
            try:
                out.append(QuadUnit.from_dict(self._read(path, UNIT_RECORD)))
            except Exception:  # noqa: BLE001  # noqa: swallow（坏文件隔离：一个叶子损坏不砖全树，清单供上层报告）
                self.corrupt_units.append(str(path))
        out.sort(key=lambda u: (u.created_seq, u.unit_id))
        return out

    def _quarantine_child_tx_marker_locked(self, marker: Path,
                                           reason: str) -> None:
        """隔离损坏/不可解释的子节点事务 marker，避免一个坏文件砖死整棵树。"""
        target = self.root / (
            f".children-transaction.corrupt.{int(time.time() * 1000)}"
            f"-{os.getpid()}.json")
        try:
            marker.replace(target)
        except OSError as exc:
            raise RuntimeError(
                f"子 Unit 事务标记损坏且无法隔离：{reason[:120]}：{exc}") from exc
        rows = list(getattr(self, "corrupt_transactions", []) or [])
        rows.append({"path": str(target), "reason": reason[:240]})
        self.corrupt_transactions = rows

    def _recover_children_transaction_locked(self) -> None:
        """Remove only orphan child dirs recorded by an interrupted create transaction."""
        marker = self.root / ".children-transaction.json"
        # list() 的 exists() 检查在锁外：等锁期间另一事务可能已完成并删掉
        # marker。缺文件是正常竞态，不是损坏，不能误隔离/抛错。
        if not marker.exists():
            return
        try:
            journal = self._read(marker)
        except Exception as exc:  # noqa: BLE001（坏 marker 隔离不删数据，不能砖死 list）
            self._quarantine_child_tx_marker_locked(
                marker, f"读不出事务标记：{type(exc).__name__}: {exc}")
            return
        if not isinstance(journal, dict) or not journal:
            self._quarantine_child_tx_marker_locked(
                marker, "事务标记不是非空 JSON 对象")
            return
        try:
            parent_id = self._safe_id(journal.get("parent_id"))
            raw_children = journal.get("child_ids")
            if not isinstance(raw_children, list):
                raise ValueError("child_ids 不是列表")
            child_ids = [self._safe_id(x) for x in raw_children]
        except ValueError as exc:
            self._quarantine_child_tx_marker_locked(
                marker, f"事务标记字段非法：{exc}")
            return
        try:
            parent = self.load(parent_id)
        except Exception as exc:  # noqa: BLE001（父记录缺失/损坏：无法判断归属，隔离 marker 留原始目录）
            self._quarantine_child_tx_marker_locked(
                marker, f"事务父 Unit 不可读：{parent_id}：{type(exc).__name__}: {exc}")
            return
        committed = set(parent.children_ids or [])
        if not set(child_ids).issubset(committed):
            for uid in child_ids:
                if uid in committed:
                    continue
                directory = self.root / uid
                unit_path = directory / "unit.json"
                if unit_path.exists():
                    row = QuadUnit.from_dict(self._read(unit_path, UNIT_RECORD))
                    if row.unit_id != uid or row.parent_id != parent_id:
                        raise RuntimeError(f"子 Unit 事务恢复拒绝删除非本事务目录：{uid}")
                    shutil.rmtree(directory)
        marker.unlink(missing_ok=True)
        fsync_dir(self.root)

    def _write(self, rec: QuadUnit) -> None:
        self._atomic(self._path(rec.unit_id), rec.to_dict(), UNIT_RECORD)

    def update(self, unit_id: str, *, expected_rev: int | None = None,
               **fields) -> QuadUnit:
        uid = self._safe_id(unit_id)
        allowed = set(QuadUnit.__dataclass_fields__) - {"unit_id", "topic_id", "rev", "phase"}
        unknown = sorted(set(fields) - allowed)
        if unknown:
            raise ValueError(f"Unit 更新含未知字段：{unknown}")
        with self._locked():
            rec = self.load(uid)
            if expected_rev is not None and rec.rev != int(expected_rev):
                raise RuntimeError(
                    f"Unit CAS 冲突：{uid} expected rev={expected_rev} actual={rec.rev}")
            if rec.phase in {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
                # 终态不可改活、不可改结构：交付证据与树结构在终态后
                # 不得被悄悄改写。只放行清理/退役类字段；epoch 只能经
                # reopen_many 协议推进，children/spec/goal 等结构字段封锁。
                if str(fields.get("schedule_state") or "") == "ready":
                    raise ValueError(f"终态 Unit 不可改活：{uid}/{rec.phase}")
                structural = {"children_ids", "depends_on",
                              "epoch", "parent_id", "inherit_context",
                              "worktree", "mode", "execution_mode",
                              "phase_mode", "session_affinity", "handoff"}
                bad = sorted(set(fields) & structural)
                if bad:
                    raise ValueError(
                        f"终态 Unit 结构字段不可改：{uid}/{rec.phase} {bad}")
            d = rec.to_dict()
            d.update(fields)
            d["rev"] = rec.rev + 1
            out = QuadUnit.from_dict(d)
            self._write(out)
            return out

    def transition(self, unit_id: str, to_phase: str,
                   *, expected_rev: int | None = None, **fields) -> QuadUnit:
        uid = self._safe_id(unit_id)
        to_phase = str(to_phase)
        allowed = set(QuadUnit.__dataclass_fields__) - {"unit_id", "topic_id", "rev", "phase"}
        unknown = sorted(set(fields) - allowed)
        if unknown:
            raise ValueError(f"Unit 转移含未知字段：{unknown}")
        with self._locked():
            rec = self.load(uid)
            if not rec.can_transition(to_phase):
                raise ValueError(
                    f"非法 Unit 转移：{uid} {rec.phase} → {to_phase}")
            if expected_rev is not None and rec.rev != int(expected_rev):
                raise RuntimeError(
                    f"Unit CAS 冲突：{uid} expected rev={expected_rev} actual={rec.rev}")
            d = rec.to_dict()
            d.update(fields)
            d["phase"] = to_phase
            d["rev"] = rec.rev + 1
            if to_phase in {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
                d["schedule_state"] = ScheduleState.DONE.value
                d["blocked_by"] = []
            out = QuadUnit.from_dict(d)
            self._write(out)
            return out

    def _escalation_path(self, unit_id: str, escalation_id: str) -> Path:
        return self.root / self._safe_id(unit_id) / "escalations" / f"{self._safe_id(escalation_id)}.json"

    def _resolution_path(self, unit_id: str, escalation_id: str,
                         request_id: str) -> Path:
        return (self.root / self._safe_id(unit_id) / "escalations"
                / self._safe_id(escalation_id) / "resolutions"
                / f"{self._safe_id(request_id)}.json")

    def _validate_escalation(self, unit_id: str, row: dict) -> dict:
        if not isinstance(row, dict):
            raise ValueError("升级记录必须是 JSON 对象")
        uid = self._safe_id(unit_id)
        esc_id = self._safe_id(row.get("escalation_id"))
        if row.get("unit_id") != uid or row.get("topic_id") != self.topic:
            raise ValueError(f"升级记录归属不匹配：{uid}/{esc_id}")
        payload = {key: row.get(key) for key in (
            "version", "topic_id", "unit_id", "cause", "gate",
            "failed_from_phase", "round", "limit", "epoch", "reason",
            "reasons", "defects", "verdict", "source_unit_ids",
        )}
        expected_fingerprint = _json_fingerprint(payload)
        if row.get("fingerprint") != expected_fingerprint:
            raise ValueError(f"升级记录指纹不匹配：{uid}/{esc_id}")
        if esc_id != f"esc-{expected_fingerprint[:24]}":
            raise ValueError(f"升级记录 ID 与指纹不匹配：{uid}/{esc_id}")
        if row.get("status") not in {"open", "reopened", "kept_failed"}:
            raise ValueError(f"升级记录状态非法：{uid}/{esc_id}")
        if not isinstance(row.get("applied"), bool):
            raise ValueError(f"升级记录 applied 非法：{uid}/{esc_id}")
        for key in ("unit_rev", "epoch", "revision"):
            value = row.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"升级记录 {key} 非法：{uid}/{esc_id}")
        if row.get("failed_from_phase") not in {
                x.value for x in QuadPhase} - {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
            raise ValueError(f"升级记录恢复阶段非法：{uid}/{esc_id}")
        if not isinstance(row.get("cause"), str) or not isinstance(row.get("reason"), str):
            raise ValueError(f"升级记录原因非法：{uid}/{esc_id}")
        return row

    def _validate_resolution(self, unit_id: str, escalation_id: str, row: dict) -> dict:
        if not isinstance(row, dict):
            raise ValueError("升级决议必须是 JSON 对象")
        uid = self._safe_id(unit_id)
        esc_id = self._safe_id(escalation_id)
        self._safe_id(row.get("request_id"))
        if row.get("unit_id") != uid or row.get("escalation_id") != esc_id:
            raise ValueError(f"升级决议归属不匹配：{uid}/{esc_id}")
        if row.get("topic") != self.topic:
            raise ValueError(f"升级决议 Topic 不匹配：{uid}/{esc_id}")
        if not isinstance(row.get("affected"), list) or not row["affected"]:
            raise ValueError(f"升级决议缺少受影响 Unit：{uid}/{esc_id}")
        if any(not isinstance(item, dict) for item in row["affected"]):
            raise ValueError(f"升级决议 affected 非法：{uid}/{esc_id}")
        targets = [x for x in row["affected"] if x.get("unit_id") == uid
                   and x.get("escalation_id") == esc_id]
        if len(targets) != 1:
            raise ValueError(f"升级决议缺少目标 Unit：{uid}/{esc_id}")
        target = targets[0]
        expected_fingerprint = _json_fingerprint({
            "topic": self.topic, "unit_id": uid, "escalation_id": esc_id,
            "decision": row.get("decision"), "expected_rev": target.get("expected_rev"),
            "expected_epoch": target.get("expected_epoch"),
            "reason": row.get("reason"), "evidence": row.get("evidence"),
        })
        if row.get("fingerprint") != expected_fingerprint:
            raise ValueError(f"升级决议指纹不匹配：{uid}/{esc_id}")
        if row.get("affected_fingerprint") != _json_fingerprint({"affected": row["affected"]}):
            raise ValueError(f"升级决议受影响集合指纹不匹配：{uid}/{esc_id}")
        if row.get("status") not in {"reopening", "keeping_failed", "applied", "kept_failed"}:
            raise ValueError(f"升级决议状态非法：{uid}/{esc_id}")
        if row.get("decision") not in {"reopen", "keep_failed"}:
            raise ValueError(f"升级决议类型非法：{uid}/{esc_id}")
        for item in row["affected"]:
            self._safe_id(item.get("unit_id"))
            self._safe_id(item.get("escalation_id"))
            for key in ("expected_rev", "expected_epoch"):
                value = item.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(f"升级决议 {key} 非法：{uid}/{esc_id}")
            if item.get("resume_phase") not in {
                    x.value for x in QuadPhase} - {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
                raise ValueError(f"升级决议恢复阶段非法：{uid}/{esc_id}")
        return row

    def list_escalations(self, unit_id: str) -> list[dict]:
        directory = self.root / self._safe_id(unit_id) / "escalations"
        return [self._validate_escalation(unit_id, self._read(path))
                for path in sorted(directory.glob("*.json"))]

    def load_escalation(self, unit_id: str, escalation_id: str) -> dict:
        row = self._read(self._escalation_path(unit_id, escalation_id))
        if not row:
            raise KeyError(f"升级记录不存在：{self.topic}/{unit_id}/{escalation_id}")
        return self._validate_escalation(unit_id, row)

    def list_resolutions(self, unit_id: str, escalation_id: str) -> list[dict]:
        directory = (self.root / self._safe_id(unit_id) / "escalations"
                     / self._safe_id(escalation_id) / "resolutions")
        return [self._validate_resolution(unit_id, escalation_id, self._read(path))
                for path in sorted(directory.glob("*.json"))]

    def save_escalation(self, unit_id: str, record: dict, *,
                        expected_revision: int | None = None) -> dict:
        uid = self._safe_id(unit_id)
        record = self._validate_escalation(uid, record)
        esc_id = self._safe_id(record.get("escalation_id"))
        with self._locked():
            path = self._escalation_path(uid, esc_id)
            existing = self._read(path)
            revision = int((existing or {}).get("revision") or 0)
            if existing and existing.get("fingerprint") != record.get("fingerprint"):
                raise RuntimeError(f"升级记录指纹冲突：{uid}/{esc_id}")
            if expected_revision is not None and revision != int(expected_revision):
                raise RuntimeError(
                    f"升级记录 CAS 冲突：{uid}/{esc_id} expected={expected_revision} actual={revision}")
            out = dict(record)
            out["revision"] = revision + 1
            self._atomic(path, out)
            return out

    def save_resolution(self, unit_id: str, escalation_id: str,
                        resolution: dict, *, expected_revision: int | None = None) -> dict:
        uid = self._safe_id(unit_id)
        esc_id = self._safe_id(escalation_id)
        request_id = self._safe_id(resolution.get("request_id"))
        resolution = self._validate_resolution(uid, esc_id, resolution)
        with self._locked():
            path = self._resolution_path(uid, esc_id, request_id)
            existing = self._read(path)
            revision = int((existing or {}).get("revision") or 0)
            if existing and existing.get("fingerprint") != resolution.get("fingerprint"):
                raise RuntimeError(f"升级决议指纹冲突：{uid}/{esc_id}/{request_id}")
            if expected_revision is not None and revision != int(expected_revision):
                raise RuntimeError(
                    f"升级决议 CAS 冲突：{uid}/{esc_id}/{request_id} "
                    f"expected={expected_revision} actual={revision}")
            out = dict(resolution)
            out["revision"] = revision + 1
            self._atomic(path, out)
            return out

    def fail_with_escalation(self, unit_id: str, record: dict, *,
                             expected_rev: int) -> tuple[QuadUnit, dict]:
        uid = self._safe_id(unit_id)
        esc_id = self._safe_id(record.get("escalation_id"))
        record = self._validate_escalation(uid, record)
        unit_rev = int(record.get("unit_rev") or 0)
        if unit_rev != int(expected_rev) + 1:
            raise ValueError("升级记录的 Unit revision 不匹配")
        with self._locked():
            rec = self.load(uid)
            path = self._escalation_path(uid, esc_id)
            existing = self._read(path)
            if existing:
                if existing.get("fingerprint") != record.get("fingerprint"):
                    raise RuntimeError(f"升级记录指纹冲突：{uid}/{esc_id}")
                if (rec.phase == QuadPhase.FAILED.value and rec.rev == unit_rev
                        and int(rec.epoch) == int(record.get("epoch") or 0)):
                    if not existing.get("applied"):
                        existing = dict(existing, applied=True,
                                        revision=int(existing.get("revision") or 0) + 1)
                        self._atomic(path, existing)
                    return rec, existing
                if rec.rev != unit_rev - 1 or not rec.can_transition(QuadPhase.FAILED.value):
                    raise RuntimeError(f"升级记录无法恢复：{uid}/{esc_id} rev={rec.rev}")
            else:
                if rec.rev != int(expected_rev):
                    raise RuntimeError(
                        f"Unit CAS 冲突：{uid} expected rev={expected_rev} actual={rec.rev}")
                if int(record.get("epoch") or 0) != int(rec.epoch):
                    raise RuntimeError(f"升级记录 epoch 冲突：{uid}/{esc_id}")
                if record.get("failed_from_phase") != rec.phase:
                    raise RuntimeError(f"升级记录失败阶段不匹配：{uid}/{esc_id}")
                existing = dict(record, applied=False, revision=0)
                self._atomic(path, existing)
            d = rec.to_dict()
            d.update(phase=QuadPhase.FAILED.value, rev=rec.rev + 1,
                     schedule_state=ScheduleState.DONE.value, blocked_by=[],
                     active_attempt_id="",
                     failure_reason=str(record.get("reason") or "")[:500])
            failed = QuadUnit.from_dict(d)
            self._write(failed)
            existing = dict(existing, applied=True,
                            revision=int(existing.get("revision") or 0) + 1)
            self._atomic(path, existing)
            return failed, existing

    def wait_for_children(self, unit_id: str, *, expected_rev: int) -> QuadUnit:
        uid = self._safe_id(unit_id)
        with self._locked():
            rec = self.load(uid)
            if rec.rev != int(expected_rev):
                raise RuntimeError(
                    f"Unit CAS 冲突：{uid} expected rev={expected_rev} actual={rec.rev}")
            if rec.phase not in {QuadPhase.MACRO_PLANNING.value,
                                 QuadPhase.EXECUTING.value} or not rec.children_ids:
                raise RuntimeError(f"Unit 无已提交子节点可等待：{uid}/{rec.phase}")
            if rec.control_state != ControlState.RUNNING.value:
                raise RuntimeError(f"Unit 已被干预封锁：{uid}")
            d = rec.to_dict()
            d.update(phase=QuadPhase.WAITING_CHILDREN.value, rev=rec.rev + 1,
                     macro_subdivision_used=True,
                     schedule_state=ScheduleState.BLOCKED.value,
                     blocked_by=list(rec.children_ids))
            out = QuadUnit.from_dict(d)
            self._write(out)
            return out

    def complete_unit(self, unit_id: str, *, expected_rev: int) -> QuadUnit:
        uid = self._safe_id(unit_id)
        with self._locked():
            rec = self.load(uid)
            if rec.rev != int(expected_rev):
                raise RuntimeError(
                    f"Unit CAS 冲突：{uid} expected rev={expected_rev} actual={rec.rev}")
            if rec.phase != QuadPhase.MACRO_PLANNING.value:
                raise RuntimeError(f"Unit 不在终审阶段：{uid}/{rec.phase}")
            if rec.control_state != ControlState.RUNNING.value or rec.pause_id:
                raise RuntimeError(f"Unit 已被干预封锁，不能完成：{uid}")
            d = rec.to_dict()
            d.update(phase=QuadPhase.COMPLETED.value, rev=rec.rev + 1,
                     schedule_state=ScheduleState.DONE.value, blocked_by=[],
                     control_state=ControlState.RUNNING.value, pause_id="",
                     active_attempt_id="")
            out = QuadUnit.from_dict(d)
            self._write(out)
            return out

    def reopen_many(self, expected_revs: dict[str, int],
                    updates: dict[str, dict], *, expected_epochs: dict[str, int],
                    resume_phases: dict[str, str]) -> dict[str, QuadUnit]:
        ids = {self._safe_id(x) for x in expected_revs}
        if set(updates) != ids or set(expected_epochs) != ids or set(resume_phases) != ids:
            raise ValueError("受控重开的 expected_revs/updates/epochs/phases 不一致")
        allowed = set(QuadUnit.__dataclass_fields__) - {"unit_id", "topic_id", "rev", "phase"}
        nonterminal = set(QuadPhase) - {QuadPhase.COMPLETED, QuadPhase.FAILED}
        with self._locked():
            recs = {uid: self.load(uid) for uid in ids}
            pending = set()
            for uid, rec in recs.items():
                unknown = sorted(set(updates[uid]) - allowed)
                if unknown:
                    raise ValueError(f"Unit 更新含未知字段：{unknown}")
                if resume_phases[uid] not in {x.value for x in nonterminal}:
                    raise ValueError(f"重开阶段不是可运行阶段：{uid}/{resume_phases[uid]}")
                if rec.rev == int(expected_revs[uid]):
                    if int(rec.epoch) != int(expected_epochs[uid]):
                        raise RuntimeError(f"Unit epoch 冲突：{uid}")
                    if rec.phase != QuadPhase.FAILED.value or rec.active_attempt_id:
                        raise RuntimeError(f"只有空闲 FAILED Unit 可受控重开：{uid}")
                    if rec.control_state != ControlState.RUNNING.value:
                        raise RuntimeError(f"Unit 控制态不允许重开：{uid}/{rec.control_state}")
                    pending.add(uid)
                elif (int(rec.epoch) == int(expected_epochs[uid]) + 1
                      and rec.rev >= int(expected_revs[uid]) + 1):
                    continue
                else:
                    raise RuntimeError(
                        f"Unit CAS 冲突：{uid} expected rev={expected_revs[uid]} actual={rec.rev}")
            out = {}
            for uid, rec in recs.items():
                if uid not in pending:
                    out[uid] = rec
                    continue
                d = rec.to_dict()
                d.update(updates[uid])
                d.update(phase=resume_phases[uid], rev=rec.rev + 1)
                fresh = QuadUnit.from_dict(d)
                self._write(fresh)
                out[uid] = fresh
            return out

    def resume_many(self, expected_revs: dict[str, int],
                    updates: dict[str, dict], *, expected_epochs: dict[str, int],
                    resume_phases: dict[str, str], replan: bool = False) -> dict[str, QuadUnit]:
        ids = {self._safe_id(x) for x in expected_revs}
        if set(updates) != ids or set(expected_epochs) != ids or set(resume_phases) != ids:
            raise ValueError("恢复 Unit 的 expected_revs/updates/epochs/phases 不一致")
        allowed = set(QuadUnit.__dataclass_fields__) - {"unit_id", "topic_id", "rev", "phase"}
        with self._locked():
            recs = {uid: self.load(uid) for uid in ids}
            pending = set()
            for uid, rec in recs.items():
                unknown = sorted(set(updates[uid]) - allowed)
                if unknown:
                    raise ValueError(f"Unit 更新含未知字段：{unknown}")
                if resume_phases[uid] not in {x.value for x in QuadPhase} - {
                        QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
                    raise ValueError(f"恢复阶段不是可运行阶段：{uid}/{resume_phases[uid]}")
                if rec.rev == int(expected_revs[uid]):
                    if rec.control_state != ControlState.PAUSED.value:
                        raise RuntimeError(f"Unit 不是 paused，不能恢复：{uid}")
                    if int(rec.epoch) != int(expected_epochs[uid]):
                        raise RuntimeError(f"Unit epoch 冲突：{uid}")
                    pending.add(uid)
                else:
                    if (rec.rev >= int(expected_revs[uid]) + 1
                            and int(rec.epoch) >= int(expected_epochs[uid]) + (1 if replan else 0)
                            and rec.pause_id == ""
                            and rec.control_state == ControlState.RUNNING.value):
                        continue
                    raise RuntimeError(
                        f"Unit CAS 冲突：{uid} expected rev={expected_revs[uid]} actual={rec.rev}")
            out = {}
            for uid, rec in recs.items():
                if uid not in pending:
                    out[uid] = rec
                    continue
                d = rec.to_dict()
                d.update(updates[uid])
                d.update(phase=resume_phases[uid], rev=rec.rev + 1)
                fresh = QuadUnit.from_dict(d)
                self._write(fresh)
                out[uid] = fresh
            return out

    def _cas_many(self, expected_revs: dict[str, int],
                  updates: dict[str, dict], *, replan: bool = False) -> dict[str, QuadUnit]:
        """Unit 闭包的批量 CAS：先全体校验/构造/序列化，再提交，失败则逆序回滚。

        锁内每个 Unit 仍是各自原子文件，但"全成功或全不变"由预构造 +
        补偿回滚保证：中途写失败不会留下半提交（部分 rev 前进）的闭包。
        """
        ids = {self._safe_id(x) for x in expected_revs}
        if set(updates) != ids:
            raise ValueError("批量 CAS 的 expected_revs 与 updates 不一致")
        allowed = set(QuadUnit.__dataclass_fields__) - {"unit_id", "topic_id", "rev", "phase"}
        with self._locked():
            recs = {uid: self.load(uid) for uid in sorted(ids)}
            for uid, rec in recs.items():
                if rec.rev != int(expected_revs[uid]):
                    raise RuntimeError(
                        f"Unit CAS 冲突：{uid} expected rev={expected_revs[uid]} actual={rec.rev}")
                unknown = sorted(set(updates[uid]) - allowed)
                if unknown:
                    raise ValueError(f"Unit 更新含未知字段：{unknown}")
                if replan and rec.control_state != "paused":
                    raise RuntimeError(f"Unit 未暂停，不能重规划：{uid} control={rec.control_state}")
            # 所有构造/序列化在任何写入之前完成：坏数据零副作用。
            prepared: list[tuple[Path, bytes | None, bytes, QuadUnit]] = []
            for uid, rec in recs.items():
                d = rec.to_dict()
                d.update(updates[uid])
                d["rev"] = rec.rev + 1
                if replan:
                    d["phase"] = QuadPhase.MICRO_PLANNING.value
                fresh = QuadUnit.from_dict(d)
                path = self._path(uid)
                old = path.read_bytes() if path.exists() else None
                stamped = SERDE.stamp_record(UNIT_RECORD, fresh.to_dict(), where=str(path))
                new = (json.dumps(stamped, ensure_ascii=False, sort_keys=True, indent=2)
                       + "\n").encode("utf-8")
                prepared.append((path, old, new, fresh))
            committed: list[tuple[Path, bytes | None]] = []
            try:
                for path, old, new, _fresh in prepared:
                    self._atomic_raw(path, new)
                    committed.append((path, old))
            except Exception:
                for path, old in reversed(committed):
                    try:
                        if old is None:
                            path.unlink(missing_ok=True)
                            fsync_dir(path.parent)
                        else:
                            self._atomic_raw(path, old)
                    except OSError as rollback_exc:
                        raise RuntimeError(
                            f"批量 CAS 回滚失败：{path}（{rollback_exc}）；"
                            "部分 Unit 可能已推进 rev，请检查 store 一致性"
                        ) from rollback_exc
                raise
            return {fresh.unit_id: fresh for _, _, _, fresh in prepared}

    def cas_many(self, expected_revs: dict[str, int],
                 updates: dict[str, dict]) -> dict[str, QuadUnit]:
        """Atomically apply control-field CAS updates across a Unit closure."""
        return self._cas_many(expected_revs, updates)

    def replan_many(self, expected_revs: dict[str, int],
                    updates: dict[str, dict]) -> dict[str, QuadUnit]:
        """Atomically return paused Units to MICRO_PLANNING with fresh revisions."""
        return self._cas_many(expected_revs, updates, replan=True)

    def record_session_usage(self, unit_id: str, sid: str, *,
                             input_tokens: int, output_tokens: int) -> dict:
        uid = self._safe_id(unit_id)
        key = str(sid or "")
        with self._locked():
            rec = self.load(uid)
            records = dict(rec.session_usage or {})
            previous = records.get(key) or {}
            total = {
                "input_tokens": max(int(input_tokens),
                                    int(previous.get("input_tokens") or 0)),
                "output_tokens": max(int(output_tokens),
                                     int(previous.get("output_tokens") or 0)),
            }
            if key:
                unchanged = (
                    int(previous.get("input_tokens") or 0) == total["input_tokens"]
                    and int(previous.get("output_tokens") or 0) == total["output_tokens"])
                if unchanged:
                    # 同一会话的尾部复查会重复上报同一组用量；不写盘的幂等
                    # 返回避免把 rev 推进得比事实快（也是无谓 CAS 冲突的来源）。
                    return total
                records[key] = total
                d = rec.to_dict()
                d.update(session_usage=records, rev=rec.rev + 1)
                self._write(QuadUnit.from_dict(d))
            return total

    def adjust_usage(self, root_id: str, *, calls: int = 0, tokens_in: int = 0,
                     tokens_out: int = 0, active_s: float = 0.0,
                     reserve_tokens: int = 0, reserve_active_s: float = 0.0,
                     budgets: dict | None = None,
                     reservation: dict | None = None,
                     settle_reservation_id: str | None = None,
                     estimated_tokens: int = 0) -> dict:
        """原子记账 + 并行预留租约（硬预算闸的唯一执行点）。

        预留语义：派发前以 ``reserve_tokens`` / ``reserve_active_s`` 按估算
        占用 ``usage.reserved_tokens`` / ``reserved_active_s``，并在
        ``usage.reservations[id]`` 落租约账（role/unit/owner_pid/created_at/
        生效估算）；带 ``budgets`` 时同一把锁内校验
        ``实际 + 已预留 + 本次预留 ≤ 硬上限``，超限整笔拒绝（不落盘）并抛
        ``budget:<dim>=<total>/<cap>``。估算大于剩余额度时封顶到剩余额度；
        剩余额度 ≤0 拒绝新派发（fail-closed）。

        结算以 ``settle_reservation_id`` 按租约账释放（账面金额为准，调用方
        传的负 reserve_* 不再决定释放量）：同一 id 重复结算幂等返回
        ``duplicate_settle=True`` 且不重复入账、不吃并行者的预留；未知 id
        抛 ``budget:unknown_reservation:<id>`` 且不改账（fail-closed）。
        无 id 的旧式负 reserve_* 仍按钳 0 释放（兼容旧调用方）。

        每次带 ``budgets`` 的预留先对账回收过期租约（owner pid 已死或超
        ``RESERVATION_TTL_S``）：释放预留并按估算 token 入账
        （``estimated_tokens`` 累计），进程被杀不再永久泄漏、也不能靠
        反复崩溃绕过 token 上限。无租约账覆盖的 legacy reserved_* 余量
        （旧版本残留、无法按 id 结算）一并释放。回收清单经返回值的
        ``reclaimed_reservations`` 交调用方落事件。

        返回 dict 额外带瞬时键 ``reserved_tokens_delta`` /
        ``reserved_active_s_delta`` / ``reclaimed_reservations`` /
        ``duplicate_settle``，不落盘。
        """
        with self._locked():
            rec = self.load(root_id); usage = dict(rec.usage or {})
            for key in ("calls", "tokens_in", "tokens_out", "reserved_tokens",
                        "estimated_tokens"):
                try:
                    usage[key] = int(usage.get(key) or 0)
                except (TypeError, ValueError):
                    usage[key] = 0
            for key in ("active_s", "reserved_active_s"):
                try:
                    usage[key] = float(usage.get(key) or 0)
                except (TypeError, ValueError):
                    usage[key] = 0.0
            reservations = dict(usage.get("reservations") or {})
            settled = dict(usage.get("settled_reservations") or {})
            budgets = budgets or {}
            reclaimed: list[dict] = []

            # ── 结算判重/未知先行：重复结算整笔幂等返回，未知 id 不改账 ──
            settle_entry: dict | None = None
            if settle_reservation_id:
                sid = str(settle_reservation_id)
                if sid in settled:
                    out = dict(usage)
                    out.update(reserved_tokens_delta=0,
                               reserved_active_s_delta=0.0,
                               reclaimed_reservations=[],
                               duplicate_settle=True)
                    return out
                if sid not in reservations:
                    raise RuntimeError(f"budget:unknown_reservation:{sid}")
                settle_entry = dict(reservations[sid] or {})

            # ── 预留前对账回收过期租约 + legacy 余量 ──
            reclaimed_settle = False
            if budgets:
                now_ts = time.time()
                for rid, entry in list(reservations.items()):
                    entry = dict(entry or {})
                    if not _reservation_expired(entry, now_ts):
                        continue
                    est = max(0, int(entry.get("tokens") or 0))
                    usage["reserved_tokens"] = max(
                        0, usage["reserved_tokens"] - est)
                    usage["reserved_active_s"] = max(
                        0.0, usage["reserved_active_s"]
                        - float(entry.get("active_s") or 0))
                    # 已派发可能真花了钱：按估算入账，不假装没花。
                    usage["tokens_in"] += est
                    usage["estimated_tokens"] += est
                    del reservations[rid]
                    settled[rid] = {"at": now_ts, "state": "reclaimed"}
                    if settle_entry is not None and rid == str(settle_reservation_id):
                        reclaimed_settle = True
                    reclaimed.append({"id": rid, "role": entry.get("role", ""),
                                      "tokens": est, "legacy": False})
                ledger_tokens = sum(
                    max(0, int((e or {}).get("tokens") or 0))
                    for e in reservations.values())
                legacy = usage["reserved_tokens"] - ledger_tokens
                if legacy > 0:
                    # 旧版本无账预留：无法按 id 结算，留着即永久泄漏。
                    usage["reserved_tokens"] -= legacy
                    reclaimed.append({"id": "", "role": "legacy",
                                      "tokens": legacy, "legacy": True})
                ledger_active = sum(
                    max(0.0, float((e or {}).get("active_s") or 0))
                    for e in reservations.values())
                if usage["reserved_active_s"] > ledger_active:
                    usage["reserved_active_s"] = ledger_active

            # 先算封顶后的生效预留（只在带 budgets 且该维有硬上限时封顶；
            # 无上限时全额预留，结算照常释放，账面仍可审计）。
            eff_tokens = int(reserve_tokens)
            cap_tokens = float(budgets.get("topic_max_tokens") or 0)
            if not math.isfinite(cap_tokens):
                cap_tokens = 0.0
            if eff_tokens > 0 and cap_tokens > 0:
                remaining = cap_tokens - (usage["tokens_in"]
                                          + usage["tokens_out"]
                                          + usage["reserved_tokens"])
                if remaining <= 0:
                    raise RuntimeError(
                        f"budget:tokens={usage['tokens_in'] + usage['tokens_out'] + usage['reserved_tokens']:g}"
                        f"/{cap_tokens:g}")
                eff_tokens = min(eff_tokens, int(remaining))
            eff_active = float(reserve_active_s)
            cap_active = float(budgets.get("topic_max_active_wall_h") or 0) * 3600.0
            if not math.isfinite(cap_active):
                cap_active = 0.0
            if eff_active > 0 and cap_active > 0:
                remaining_s = cap_active - (usage["active_s"]
                                            + usage["reserved_active_s"])
                if remaining_s <= 0:
                    raise RuntimeError(
                        f"budget:active_s={usage['active_s'] + usage['reserved_active_s']:g}"
                        f"/{cap_active:g}")
                eff_active = min(eff_active, remaining_s)

            new = dict(usage)
            new["calls"] += int(calls)
            new["tokens_in"] += int(tokens_in)
            new["tokens_out"] += int(tokens_out)
            new["estimated_tokens"] += max(0, int(estimated_tokens))
            new["active_s"] += max(0.0, float(active_s))
            if settle_entry is not None:
                # 释放量以租约账为准；重复/伪造的负 reserve_* 不参与。
                # 若本次带 budgets 触发的对账回收已经把这条租约回收，
                # 预留额度已释放并计入估算，不能再重复释放/二次 del。
                rel_tokens = max(0, int(settle_entry.get("tokens") or 0))
                rel_active = max(0.0, float(settle_entry.get("active_s") or 0))
                if reclaimed_settle or str(settle_reservation_id) not in reservations:
                    new["reserved_tokens"] = max(0, usage["reserved_tokens"])
                    new["reserved_active_s"] = max(
                        0.0, usage["reserved_active_s"])
                    eff_tokens = 0
                    eff_active = 0.0
                    settled.setdefault(str(settle_reservation_id), {
                        "at": time.time(), "state": "reclaimed"})
                else:
                    new["reserved_tokens"] = max(
                        0, usage["reserved_tokens"] - rel_tokens)
                    new["reserved_active_s"] = max(
                        0.0, usage["reserved_active_s"] - rel_active)
                    eff_tokens = -rel_tokens
                    eff_active = -rel_active
                    del reservations[str(settle_reservation_id)]
                    settled[str(settle_reservation_id)] = {
                        "at": time.time(), "state": "settled"}
            else:
                # 释放不得把预留打成负数（旧式结算钳到 0）。
                new["reserved_tokens"] = max(0, usage["reserved_tokens"] + eff_tokens)
                new["reserved_active_s"] = max(
                    0.0, usage["reserved_active_s"] + eff_active)
            cap_calls = float(budgets.get("topic_max_calls") or 0)
            if not math.isfinite(cap_calls):
                cap_calls = 0.0
            if calls and cap_calls > 0 and new["calls"] > cap_calls:
                raise RuntimeError(
                    f"budget:calls={usage['calls']:g}/{cap_calls:g}")
            if eff_tokens > 0 and cap_tokens > 0:
                total = (new["tokens_in"] + new["tokens_out"]
                         + new["reserved_tokens"])
                if total > cap_tokens:
                    raise RuntimeError(f"budget:tokens={total:g}/{cap_tokens:g}")
            if eff_active > 0 and cap_active > 0:
                total_s = new["active_s"] + new["reserved_active_s"]
                if total_s > cap_active:
                    raise RuntimeError(
                        f"budget:active_s={total_s:g}/{cap_active:g}")
            if reservation:
                rid = str(reservation.get("id") or "")
                if not rid:
                    raise ValueError("预留租约缺 id")
                if rid in reservations or rid in settled:
                    raise RuntimeError(f"budget:duplicate_reservation:{rid}")
                reservations[rid] = {
                    "role": str(reservation.get("role") or ""),
                    "unit_id": str(reservation.get("unit_id") or ""),
                    "owner_pid": int(reservation.get("owner_pid")
                                     or os.getpid()),
                    "created_at": float(reservation.get("created_at")
                                        or time.time()),
                    "tokens": max(0, eff_tokens),
                    "active_s": max(0.0, eff_active),
                }
            new["reservations"] = reservations
            new["settled_reservations"] = _prune_settled(settled)
            d = rec.to_dict()
            d.update(usage=new, rev=rec.rev + 1)
            self._write(QuadUnit.from_dict(d))
            out = dict(new)
            out["reserved_tokens_delta"] = eff_tokens
            out["reserved_active_s_delta"] = eff_active
            out["reclaimed_reservations"] = reclaimed
            out["duplicate_settle"] = False
            return out

    # ── 跨 Topic 全局日账（global-budget）──────────────────────────────
    # 账文件在 topics 根目录（跟随 store 根，测试临时 store 天然隔离）：
    # 每日 calls/tokens 实际 + 在途预留租约。预留先占、结算按实际调整，
    # 与 Topic 预留同一 id；过期租约回收口径与 adjust_usage 一致。

    def _global_budget_path(self) -> Path:
        return self.topics.root / ".global-budget.json"

    @contextmanager
    def _global_locked(self):
        path = self._global_budget_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a+", encoding="utf-8") as lock:
            FILELOCK.lock(lock)
            try:
                yield
            finally:
                FILELOCK.unlock(lock)

    def _global_read(self) -> dict:
        path = self._global_budget_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"days": {}}
        except (OSError, ValueError) as exc:
            # 全局熔断账读不了 = 不知道已花多少：fail-closed，不当空账。
            raise RuntimeError(
                f"budget:global_ledger_unreadable:{type(exc).__name__}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
            raise RuntimeError("budget:global_ledger_unreadable:shape")
        return data

    def _global_write(self, data: dict) -> None:
        path = self._global_budget_path()
        # 只留最近 14 天，账文件不无界增长。
        days = data.get("days") or {}
        keep_from = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
        data["days"] = {k: v for k, v in days.items() if k >= keep_from}
        self._atomic(path, data)

    @staticmethod
    def _global_day(data: dict, day: str) -> dict:
        row = (data.get("days") or {}).get(day)
        if not isinstance(row, dict):
            row = {}
        row.setdefault("calls", 0)
        row.setdefault("tokens", 0)
        row.setdefault("estimated_tokens", 0)
        row.setdefault("reserved_tokens", 0)
        if not isinstance(row.get("reservations"), dict):
            row["reservations"] = {}
        if not isinstance(row.get("settled"), dict):
            row["settled"] = {}
        data.setdefault("days", {})[day] = row
        return row

    def global_reserve(self, reservation_id: str, *, est_tokens: int,
                       cap_calls: int, cap_tokens: int,
                       role: str = "", unit_id: str = "") -> dict:
        """全局日账预留：超日上限 fail-closed 抛 ``budget:global_*``。

        token 估算大于当日剩余额度时封顶到剩余（与 Topic 闸同口径，
        小帽不误杀第一路）；剩余 ≤0 或 calls 已满拒绝新派发。
        返回 ``{tokens: 生效预留, reclaimed: [...]}``。
        """
        day = datetime.now().strftime("%Y-%m-%d")
        with self._global_locked():
            data = self._global_read()
            row = self._global_day(data, day)
            reclaimed: list[dict] = []
            now_ts = time.time()
            for rid, entry in list(row["reservations"].items()):
                entry = dict(entry or {})
                if not _reservation_expired(entry, now_ts):
                    continue
                est = max(0, int(entry.get("tokens") or 0))
                row["reserved_tokens"] = max(
                    0, int(row["reserved_tokens"]) - est)
                row["tokens"] = int(row["tokens"]) + est
                row["estimated_tokens"] = int(row["estimated_tokens"]) + est
                del row["reservations"][rid]
                row["settled"][rid] = {"at": now_ts, "state": "reclaimed"}
                reclaimed.append({"id": rid, "tokens": est})
            if str(reservation_id) in row["reservations"] \
                    or str(reservation_id) in row["settled"]:
                raise RuntimeError(
                    f"budget:duplicate_reservation:{reservation_id}")
            if cap_calls > 0 and int(row["calls"]) + 1 > cap_calls:
                self._global_write(data)
                raise RuntimeError(
                    f"budget:global_calls={row['calls']}/{cap_calls}")
            eff = max(0, int(est_tokens))
            if cap_tokens > 0:
                remaining = cap_tokens - (int(row["tokens"])
                                          + int(row["reserved_tokens"]))
                if remaining <= 0:
                    self._global_write(data)
                    raise RuntimeError(
                        f"budget:global_tokens="
                        f"{int(row['tokens']) + int(row['reserved_tokens'])}"
                        f"/{cap_tokens}")
                eff = min(eff, int(remaining))
            row["calls"] = int(row["calls"]) + 1
            row["reserved_tokens"] = int(row["reserved_tokens"]) + eff
            row["reservations"][str(reservation_id)] = {
                "role": str(role or ""), "unit_id": str(unit_id or ""),
                "topic": self.topic, "owner_pid": os.getpid(),
                "created_at": now_ts, "tokens": eff, "day": day,
            }
            row["settled"] = _prune_settled(row["settled"])
            self._global_write(data)
            return {"tokens": eff, "day": day, "reclaimed": reclaimed}

    def global_settle(self, reservation_id: str, *, actual_tokens: int,
                      estimated_tokens: int = 0, extra_calls: int = 0,
                      refund_call: bool = False) -> dict:
        """全局日账结算：释放预留、按实际入账。重复结算幂等；未知 id
        （已被回收/跨日）仍把实际入账到当日，不抛错吞结果。"""
        day = datetime.now().strftime("%Y-%m-%d")
        with self._global_locked():
            data = self._global_read()
            # 预留可能在昨日账上（跨午夜结算）：全账找 id。
            owner_day = None
            for d, row in (data.get("days") or {}).items():
                if isinstance(row, dict) and str(reservation_id) in (
                        row.get("reservations") or {}):
                    owner_day = d
                    break
                if isinstance(row, dict) and str(reservation_id) in (
                        row.get("settled") or {}):
                    owner_day = d
                    break
            row = self._global_day(data, owner_day or day)
            rid = str(reservation_id)
            if rid in row["settled"]:
                return {"duplicate_settle": True, "day": owner_day or day}
            entry = row["reservations"].pop(rid, None)
            if entry is not None:
                row["reserved_tokens"] = max(
                    0, int(row["reserved_tokens"])
                    - max(0, int((entry or {}).get("tokens") or 0)))
            if refund_call and entry is not None:
                # 未知/已回收的 id 并没有对应的当日 calls 可退，不能倒扣
                # 其它派发的 calls。
                row["calls"] = max(0, int(row["calls"]) - 1)
            else:
                row["tokens"] = int(row["tokens"]) + max(0, int(actual_tokens))
                row["estimated_tokens"] = (
                    int(row["estimated_tokens"])
                    + max(0, int(estimated_tokens)))
                row["calls"] = int(row["calls"]) + max(0, int(extra_calls))
            row["settled"][rid] = {"at": time.time(),
                                   "state": "settled" if entry else "unknown"}
            row["settled"] = _prune_settled(row["settled"])
            self._global_write(data)
            return {"duplicate_settle": False, "day": owner_day or day,
                    "unknown": entry is None}

    def create_children(self, parent_id: str, specs: list[dict],
                        *, max_units: int = 0,
                        append: bool = False) -> list[QuadUnit]:
        """创建子 Unit。

        默认保持历史幂等语义：父级已有子节点时返回既有子树，供崩溃恢复。
        ``append=True`` 是执行期动态委派的新波次：保留旧子节点并追加新
        子节点，仍在同一事务/等待环校验内完成。
        """
        parent_id = self._safe_id(parent_id)
        if not isinstance(specs, list) or not specs:
            raise ValueError("子 Unit 列表必须是非空数组")
        prepared = []
        seen = set()
        names = set()
        name_to_id = {}
        for raw in specs:
            if not isinstance(raw, dict) or not str(raw.get("goal") or "").strip():
                raise ValueError(f"子 Unit 规格缺 goal：{raw!r}")
            uid = str(raw.get("unit_id") or "").strip()
            if not uid:
                from uuid import uuid4
                uid = uuid4().hex
            self._safe_id(uid)
            if uid in seen:
                raise ValueError(f"子 Unit id 重复：{uid}")
            seen.add(uid)
            name = str(raw.get("name") or uid).strip()
            if not name or name in names:
                raise ValueError(f"子 Unit 名称为空或重复：{name!r}")
            names.add(name)
            name_to_id[name] = uid
            prepared.append((uid, name, raw))
        with self._locked():
            self._recover_children_transaction_locked()
            parent = self.load(parent_id)
            if parent.control_state != ControlState.RUNNING.value:
                raise RuntimeError(f"父 Unit 已被干预封锁，不能创建子节点：{parent_id}")
            if parent.children_ids and not append:
                return [self.load(x) for x in parent.children_ids]
            existing_units = self._list_unlocked()
            existing = {row.unit_id for row in existing_units}
            name_collisions = sorted(names & existing)
            if name_collisions:
                raise ValueError(f"子 Unit 名称与已有 Unit ID 冲突：{name_collisions[:6]}")
            collisions = sorted(seen & existing)
            if collisions:
                raise ValueError(f"子 Unit id 已存在：{collisions[:6]}")
            if max_units and len(existing_units) + len(prepared) > int(max_units):
                raise ValueError("Quad Unit 总数超过 max_total_units")
            base_seq = len(existing_units)
            made = []
            # 祖先集合：子 Unit 依赖祖先会形成"父等子、子等父"的等待环。
            ancestors: set[str] = set()
            cursor = parent
            while cursor.parent_id:
                ancestors.add(cursor.parent_id)
                cursor = self.load(cursor.parent_id)
            # 全局依赖图：既有 Unit + 本批新子节点。跨父级依赖只允许指向
            # 已存在的 Unit；未知 ID 仍然 fail-closed（不能依赖未来节点）。
            graph = {row.unit_id: list(row.depends_on or [])
                     for row in existing_units}
            missing_existing = {row.unit_id: [d for d in (row.depends_on or [])
                                              if d not in existing]
                                for row in existing_units}
            broken = {k: v for k, v in missing_existing.items() if v}
            if broken:
                raise ValueError(f"既有 Unit 依赖缺失：{broken}")
            missing_children = {
                row.unit_id: [c for c in (row.children_ids or [])
                              if c not in existing]
                for row in existing_units}
            broken_children = {k: v for k, v in missing_children.items() if v}
            if broken_children:
                raise ValueError(f"既有 Unit 子节点缺失：{broken_children}")
            # LCA 依赖上浮：跨分支 depends_on 统一在最近公共祖先 contracts/ 注册契约。
            from agent_stack.contracts import ag_contract as AGC
            existing_by_id = {row.unit_id: row for row in existing_units}
            existing_by_id[parent.unit_id] = parent

            def _lca_existing(left_id: str, right_id: str) -> str:
                def _chain(start: str) -> list[str]:
                    out: list[str] = []
                    seen_chain: set[str] = set()
                    cur = start
                    while cur and cur not in seen_chain:
                        seen_chain.add(cur)
                        out.append(cur)
                        node = existing_by_id.get(cur)
                        cur = node.parent_id if node is not None else None
                    return out

                left_chain, right_chain = _chain(left_id), _chain(right_id)
                common = set(left_chain) & set(right_chain)
                if not common:
                    return parent.unit_id
                return max(common, key=lambda uid: (
                    len(left_chain) - left_chain.index(uid)
                    if uid in left_chain else 0,
                    -len(existing_by_id.get(uid).children_ids or [])
                    if existing_by_id.get(uid) else 0))

            lca_contracts: dict[str, list[dict]] = {}
            # Validate the entire sibling DAG before writing any child row.
            for seq, (uid, name, raw) in enumerate(prepared, 1):
                raw_deps = raw.get("depends_on") or []
                if not isinstance(raw_deps, list):
                    raise ValueError(f"子 Unit 依赖必须是列表：{name}")
                deps = [name_to_id.get(str(d), str(d)) for d in raw_deps]
                unknown = [d for d in deps if d not in seen and d not in existing]
                if unknown:
                    raise ValueError(f"子 Unit 依赖不存在：{unknown}")
                if uid in deps or len(deps) != len(set(deps)):
                    raise ValueError(f"子 Unit 自依赖或重复依赖：{uid}")
                for dep in deps:
                    if dep == parent.unit_id or dep in ancestors:
                        raise ValueError(
                            f"子 Unit 不能依赖祖先（会形成等待环）：{dep}")
                    if dep in existing:
                        row = self.load(dep)
                        if row.control_state == ControlState.RETIRED.value:
                            raise ValueError(f"子 Unit 不能依赖已退役 Unit：{dep}")
                        if row.phase == QuadPhase.FAILED.value:
                            raise ValueError(f"子 Unit 不能依赖失败 Unit：{dep}")
                graph[uid] = deps
                context = {
                    **dict(parent.inherit_context or {}),
                    **dict(raw.get("constraints") or {}),
                    "root_goal": str((parent.inherit_context or {}).get("root_goal")
                                     or parent.goal),
                    "parent_goal": parent.goal,
                }
                cross_contracts = []
                for dep in deps:
                    if dep not in existing:
                        continue
                    lca = _lca_existing(parent.unit_id, dep)
                    if lca == parent.unit_id:
                        continue
                    iface = f"lca:{dep}->{uid}"
                    contract = {
                        "provider_id": dep, "consumer_id": uid,
                        "interface_name": iface, "version": "1",
                        "kind": "lca_dependency",
                        "key": AGC.contract_key(dep, uid, iface),
                    }
                    cross_contracts.append(contract)
                    lca_contracts.setdefault(lca, []).append(contract)
                if cross_contracts:
                    context["lca_contracts"] = cross_contracts
                    context["lca_contracts_ref"] = (
                        f"node:{_lca_existing(parent.unit_id, cross_contracts[0]['provider_id'])}"
                        "/contracts/current.json")
                from agent_stack.contracts.unit_spec import normalize_spec
                # 子 Unit 自己的字段优先于继承 context：反过来会让
                # 父级 inherit_context 里的 child_contract/kind 等
                # 盖掉本子的声明，spec 记成父级的职责。
                spec_source = {**context, **raw}
                rec = QuadUnit(
                    unit_id=uid, topic_id=self.topic, parent_id=parent.unit_id,
                    goal=str(raw["goal"]), phase=QuadPhase.INIT.value,
                    inherit_context=context, depends_on=deps,
                    session_affinity=str(raw.get("session_affinity") or ""),
                    created_seq=base_seq + seq,
                    spec=normalize_spec(spec_source, goal=str(raw["goal"])),
                )
                made.append(rec)
            # 父等子也是等待边：把既有 children_ids 与新父边并入同一张图，
            # 才能抓到「父等子、子等叔、叔等父」这类隐式死锁。
            for row in existing_units:
                for child in row.children_ids:
                    if child in existing:
                        graph.setdefault(row.unit_id, []).append(child)
            graph.setdefault(parent.unit_id, []).extend(u.unit_id for u in made)
            visiting, visited = set(), set()
            def visit(uid: str) -> None:
                if uid in visiting:
                    raise ValueError(f"子 Unit 等待环：{uid}")
                if uid in visited:
                    return
                visiting.add(uid)
                for dep in graph.get(uid, []):
                    visit(dep)
                visiting.remove(uid)
                visited.add(uid)
            for uid in graph:
                visit(uid)

            marker = self.root / ".children-transaction.json"
            self._atomic(marker, {"parent_id": parent_id,
                                  "child_ids": [u.unit_id for u in made]})
            try:
                for rec in made:
                    if self._path(rec.unit_id).exists():
                        raise ValueError(f"子 Unit id 已存在：{rec.unit_id}")
                    self._write(rec)
                latest = self.load(parent_id)
                if latest.children_ids and not append:
                    raise RuntimeError("父 Unit 已被另一事务创建子节点")
                d = latest.to_dict()
                d["children_ids"] = [
                    *(latest.children_ids or []),
                    *[u.unit_id for u in made],
                ]
                d["rev"] = latest.rev + 1
                self._write(QuadUnit.from_dict(d))
            except Exception:
                self._recover_children_transaction_locked()
                raise
            marker.unlink(missing_ok=True)
            # 写入 LCA contracts/（与子节点创建同一事务成功后落地，原子覆盖）。
            for lca_id, contracts in lca_contracts.items():
                base = self.contracts_dir(lca_id)
                bundle = self._read(base / "current.json")
                if not isinstance(bundle, dict) or not isinstance(
                        bundle.get("contracts"), list):
                    bundle = {"version": 1, "parent_id": lca_id,
                              "contracts": [], "exports": [], "updated_at": now()}
                rows = [dict(x) for x in bundle["contracts"]]
                existing_triples = {
                    (str(c.get("provider_id") or ""), str(c.get("consumer_id") or ""),
                     str(c.get("interface_name") or ""))
                    for c in rows if isinstance(c, dict)}
                added = 0
                for contract in contracts:
                    triple = (contract["provider_id"], contract["consumer_id"],
                              contract["interface_name"])
                    if triple not in existing_triples:
                        rows.append(contract)
                        existing_triples.add(triple)
                        added += 1
                if added:
                    version = int(bundle.get("version") or 1)
                    bundle.update({"contracts": rows, "updated_at": now()})
                    self._atomic(base / "versions" / f"interface-v{version}.json",
                                 bundle)
                    self._atomic(base / "current.json", bundle)
            fsync_dir(self.root)
        return made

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

    # ── 兄弟接口契约区 / CR 协商 / 跨深度早发布 ─────────────────────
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

    def publish_export(self, provider_id: str, key: str, payload: dict | None = None,
                       *, consumer_ids: list[str] | None = None,
                       status: str = "ready", version: int = 1) -> dict:
        """契约级提前发布：在 LCA 的 contracts/exports/<key> 写 READY。"""
        provider = self._safe_id(provider_id)
        key = str(key or "").strip()
        if not key:
            raise ValueError("export key 不能为空")
        consumers = [self._safe_id(x) for x in (consumer_ids or [])]
        if consumers:
            lca = self.find_lca([provider, *consumers])
        else:
            unit = self.load(provider)
            lca = unit.parent_id or provider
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
        if previous and prev_port and new_port and prev_port != new_port:
            # 接口形状变了：版本递增并留 superseded 事件，消费者不能
            # 拿着旧形状的 READY 继续假装兼容。
            record["version"] = int(previous.get("version") or 1) + 1
            record["supersedes_port_sha256"] = prev_port
        elif previous:
            record["version"] = int(previous.get("version") or 1)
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
