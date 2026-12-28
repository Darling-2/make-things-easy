"""Quad-Step Unit 的持久账本：原子文件、CAS、树与事件。"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.contracts.unit import ControlState, QuadPhase, QuadUnit, ScheduleState
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.state import fsync_dir
from agent_stack.store.quad_budget import QuadBudgetMixin
from agent_stack.store.quad_children import QuadChildrenMixin
from agent_stack.store.quad_common import (
    RESERVATION_TTL_S,
    UNIT_RECORD,
    _SETTLED_KEEP,
    _ID,
    _json_fingerprint,
    _pid_alive,
    _prune_settled,
    _reservation_expired,
    _validate_unit,
)
from agent_stack.store.quad_contracts import QuadContractsMixin
from agent_stack.store.quad_escalation import QuadEscalationMixin
from agent_stack.store.topic import TopicStore, now

class QuadStore(QuadChildrenMixin, QuadBudgetMixin, QuadEscalationMixin,
                QuadContractsMixin):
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


    # ── 跨 Topic 全局日账（global-budget）──────────────────────────────
    # 账文件在 topics 根目录（跟随 store 根，测试临时 store 天然隔离）：
    # 每日 calls/tokens 实际 + 在途预留租约。预留先占、结算按实际调整，
    # 与 Topic 预留同一 id；过期租约回收口径与 adjust_usage 一致。


    # ── 兄弟接口契约区 / CR 协商 / 跨深度早发布 ─────────────────────
