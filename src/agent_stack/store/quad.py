"""Quad-Step Unit 的持久账本：原子文件、CAS、树与事件。"""

from __future__ import annotations

import base64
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
from agent_stack.store.jsonio import atomic_text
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

_BATCH_TX = ".batch-transaction.json"


def _lca_payload_valid(pending: object) -> bool:
    """children 事务 marker 里的 lca_contracts 形状校验（dict[list[contract]]）。"""
    if not isinstance(pending, dict):
        return False
    for rows in pending.values():
        if not isinstance(rows, list):
            return False
        for contract in rows:
            if not isinstance(contract, dict) or not (
                    contract.get("provider_id") and contract.get("consumer_id")
                    and contract.get("interface_name")):
                return False
    return True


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
                self._recover_batch_transaction_locked()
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
        if (self.root / _BATCH_TX).exists():
            with self._locked():
                pass
        d = self._read(self._path(unit_id), UNIT_RECORD)
        if not d:
            raise KeyError(f"Unit 不存在：{self.topic}/{unit_id}")
        return QuadUnit.from_dict(d)

    def list(self) -> list[QuadUnit]:
        markers = (self.root / ".children-transaction.json",
                   self.root / _BATCH_TX)
        if any(m.exists() for m in markers):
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
        else:
            # 子节点已提交：若事务还带着未落地的 LCA 契约，按 marker 幂等重放，
            # 覆盖「children 已写入、契约合并前崩溃」的窗口。
            if not self._replay_children_tx_lca_locked(marker, journal):
                return
        marker.unlink(missing_ok=True)
        fsync_dir(self.root)

    def _replay_children_tx_lca_locked(self, marker: Path,
                                       journal: dict) -> bool:
        """子节点已提交后按 marker 幂等重放 LCA 契约；False=marker 已隔离。"""
        pending_lca = journal.get("lca_contracts")
        if pending_lca is None:
            return True
        if not _lca_payload_valid(pending_lca):
            self._quarantine_child_tx_marker_locked(
                marker, "事务标记 lca_contracts 形状非法")
            return False
        if pending_lca:
            try:
                self._merge_lca_contracts(pending_lca)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(
                    f"子 Unit 事务契约重放失败：{type(exc).__name__}: "
                    f"{exc}；事务标记保留，下次恢复重试") from exc
        return True

    def _quarantine_batch_tx_marker_locked(self, marker: Path,
                                           reason: str) -> None:
        """隔离损坏/不可解释的批量事务 marker，避免一个坏文件砖死整棵树。"""
        target = self.root / (
            f".batch-transaction.corrupt.{int(time.time() * 1000)}"
            f"-{os.getpid()}.json")
        try:
            marker.replace(target)
        except OSError as exc:
            raise RuntimeError(
                f"批量 Unit 事务标记损坏且无法隔离：{reason[:120]}：{exc}") from exc
        rows = list(getattr(self, "corrupt_transactions", []) or [])
        rows.append({"path": str(target), "reason": reason[:240]})
        self.corrupt_transactions = rows

    def _recover_batch_transaction_locked(self) -> None:
        """按 marker 幂等回滚中断的批量 Unit 提交（需持有 _locked）。"""
        marker = self.root / _BATCH_TX
        if not marker.exists():
            return
        try:
            journal = self._read(marker)
        except Exception as exc:  # noqa: BLE001（坏 marker 隔离不删数据，不能砖死读取）
            self._quarantine_batch_tx_marker_locked(
                marker, f"读不出批量事务标记：{type(exc).__name__}: {exc}")
            return
        if (not isinstance(journal, dict) or journal.get("version") != 1
                or not isinstance(journal.get("entries"), list)
                or not journal["entries"]):
            self._quarantine_batch_tx_marker_locked(
                marker, "批量事务标记形状非法")
            return
        decoded: list[tuple[str, bytes | None]] = []
        try:
            for entry in journal["entries"]:
                if not isinstance(entry, dict):
                    raise ValueError("entry 不是对象")
                uid = self._safe_id(entry.get("unit_id"))
                old = entry.get("old")
                if old is None:
                    raw = None
                elif isinstance(old, str):
                    raw = base64.b64decode(old.encode("ascii"), validate=True)
                else:
                    raise ValueError("old 不是 base64 字符串")
                decoded.append((uid, raw))
        except Exception as exc:  # noqa: BLE001（字段非法：隔离 marker 留待排查）
            self._quarantine_batch_tx_marker_locked(
                marker, f"批量事务标记字段非法：{exc}")
            return
        try:
            for uid, raw in reversed(decoded):
                path = self._path(uid)
                current = path.read_bytes() if path.exists() else None
                if current == raw:
                    continue
                if raw is None:
                    path.unlink(missing_ok=True)
                    fsync_dir(path.parent)
                else:
                    self._atomic_raw(path, raw)
        except Exception as exc:
            raise RuntimeError(
                f"批量 Unit 事务恢复失败：{uid}：{type(exc).__name__}: {exc}"
            ) from exc
        marker.unlink(missing_ok=True)
        fsync_dir(self.root)

    def _write(self, rec: QuadUnit) -> None:
        self._atomic(self._path(rec.unit_id), rec.to_dict(), UNIT_RECORD)

    def _prepare_batch_entry(self, fresh: QuadUnit):
        path = self._path(fresh.unit_id)
        old = path.read_bytes() if path.exists() else None
        stamped = SERDE.stamp_record(UNIT_RECORD, fresh.to_dict(),
                                     where=str(path))
        new = (json.dumps(stamped, ensure_ascii=False, sort_keys=True, indent=2)
               + "\n").encode("utf-8")
        return (path, old, new, fresh)

    def _commit_batch_locked(self, prepared) -> None:
        """跨多个 Unit 文件的全有或全无提交（需持有 _locked）。

        写前先落事务 marker（含各文件旧内容）；进程在逐文件写中途死亡时，
        下一次 _locked()/load()/list() 会按 marker 幂等回滚到旧状态。
        """
        marker = self.root / _BATCH_TX
        if marker.exists():
            self._recover_batch_transaction_locked()
        if not prepared:
            return
        entries = [
            {"unit_id": fresh.unit_id,
             "old": None if old is None
             else base64.b64encode(old).decode("ascii")}
            for _path, old, _new, fresh in prepared
        ]
        body = (json.dumps({"version": 1, "entries": entries},
                           ensure_ascii=False, sort_keys=True, indent=2)
                + "\n")
        atomic_text(marker, body)
        try:
            for path, _old, new, _fresh in prepared:
                self._atomic_raw(path, new)
        except Exception:
            try:
                self._recover_batch_transaction_locked()
            except Exception as rollback_exc:
                raise RuntimeError(
                    f"批量 Unit 事务回滚失败（{type(rollback_exc).__name__}: "
                    f"{rollback_exc}）；事务标记保留在 {marker}，"
                    "请检查 store 一致性") from rollback_exc
            raise
        marker.unlink(missing_ok=True)
        fsync_dir(self.root)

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
            prepared = []
            for uid, rec in recs.items():
                if uid not in pending:
                    out[uid] = rec
                    continue
                d = rec.to_dict()
                d.update(updates[uid])
                d.update(phase=resume_phases[uid], rev=rec.rev + 1)
                fresh = QuadUnit.from_dict(d)
                prepared.append(self._prepare_batch_entry(fresh))
                out[uid] = fresh
            self._commit_batch_locked(prepared)
            return out

    def _validate_resume_fields(self, uid: str, update: dict,
                                 resume_phase: str) -> None:
        """恢复前的字段白名单与可运行阶段校验。"""
        allowed = set(QuadUnit.__dataclass_fields__) - {
            "unit_id", "topic_id", "rev", "phase"}
        unknown = sorted(set(update) - allowed)
        if unknown:
            raise ValueError(f"Unit 更新含未知字段：{unknown}")
        if resume_phase not in {x.value for x in QuadPhase} - {
                QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
            raise ValueError(f"恢复阶段不是可运行阶段：{uid}/{resume_phase}")

    def _resume_cas_classify(self, uid: str, rec: QuadUnit,
                              expected_rev: int, expected_epoch: int,
                              replan: bool) -> bool:
        """判定单条恢复的 CAS 结果。

        返回 True 表示本轮应提交（rev 匹配且 paused/epoch 合法）；
        False 表示已被其他调用方恢复（幂等跳过）；其余情况抛冲突。
        """
        if rec.rev == int(expected_rev):
            if rec.control_state != ControlState.PAUSED.value:
                raise RuntimeError(f"Unit 不是 paused，不能恢复：{uid}")
            if int(rec.epoch) != int(expected_epoch):
                raise RuntimeError(f"Unit epoch 冲突：{uid}")
            return True
        epoch_floor = int(expected_epoch) + (1 if replan else 0)
        already_applied = (
            rec.rev >= int(expected_rev) + 1
            and int(rec.epoch) >= epoch_floor
            and rec.pause_id == ""
            and rec.control_state == ControlState.RUNNING.value)
        if already_applied:
            return False
        raise RuntimeError(
            f"Unit CAS 冲突：{uid} expected rev={expected_rev} actual={rec.rev}")

    def _build_resume_batch(self, recs: dict, pending: set,
                            updates: dict, resume_phases: dict) -> tuple[dict, list]:
        """把待提交 Unit 应用更新并构造批量写入条目；未命中 pending 的原样返回。"""
        out = {}
        prepared = []
        for uid, rec in recs.items():
            if uid not in pending:
                out[uid] = rec
                continue
            d = rec.to_dict()
            d.update(updates[uid])
            d.update(phase=resume_phases[uid], rev=rec.rev + 1)
            fresh = QuadUnit.from_dict(d)
            prepared.append(self._prepare_batch_entry(fresh))
            out[uid] = fresh
        return out, prepared

    def resume_many(self, expected_revs: dict[str, int],
                    updates: dict[str, dict], *, expected_epochs: dict[str, int],
                    resume_phases: dict[str, str], replan: bool = False) -> dict[str, QuadUnit]:
        ids = {self._safe_id(x) for x in expected_revs}
        if set(updates) != ids or set(expected_epochs) != ids or set(resume_phases) != ids:
            raise ValueError("恢复 Unit 的 expected_revs/updates/epochs/phases 不一致")
        with self._locked():
            recs = {uid: self.load(uid) for uid in ids}
            pending = set()
            for uid, rec in recs.items():
                self._validate_resume_fields(
                    uid, updates[uid], resume_phases[uid])
                if self._resume_cas_classify(
                        uid, rec, expected_revs[uid],
                        expected_epochs[uid], replan):
                    pending.add(uid)
            out, prepared = self._build_resume_batch(
                recs, pending, updates, resume_phases)
            self._commit_batch_locked(prepared)
            return out

    def _cas_many(self, expected_revs: dict[str, int],
                  updates: dict[str, dict], *, replan: bool = False) -> dict[str, QuadUnit]:
        """Unit 闭包的批量 CAS：先全体校验/构造/序列化，再经事务 marker 提交。

        写前落 marker（含旧内容）；中途异常或进程死亡后都能幂等回滚，
        不留下部分 rev 前进的半提交闭包。单文件仍走 tmp+fsync+replace。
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
            prepared = []
            for uid, rec in recs.items():
                d = rec.to_dict()
                d.update(updates[uid])
                d["rev"] = rec.rev + 1
                if replan:
                    d["phase"] = QuadPhase.MICRO_PLANNING.value
                fresh = QuadUnit.from_dict(d)
                prepared.append(self._prepare_batch_entry(fresh))
            self._commit_batch_locked(prepared)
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
