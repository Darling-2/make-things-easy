"""Quad store 的升级/决议子域 mixin（由 `store/quad.py` 组合）。"""
from __future__ import annotations

from pathlib import Path

from agent_stack.contracts.unit import ControlState, QuadPhase, QuadUnit, ScheduleState
from agent_stack.store.quad_common import _json_fingerprint


class QuadEscalationMixin:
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
        if "velocity" in row:
            payload["velocity"] = row.get("velocity")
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

    def _require_resolution_target(self, unit_id: str, escalation_id: str,
                                   row: dict) -> tuple[str, str, dict]:
        """决议归属与 affected 形状校验；返回归一化 uid/esc_id 与本单元目标项。"""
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
        return uid, esc_id, targets[0]

    def _check_resolution_fingerprints(self, row: dict, target: dict,
                                       uid: str, esc_id: str) -> None:
        """决议正文指纹与 affected 集合指纹必须与重算值一致。"""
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

    def _validate_resolution_affected(self, affected: list,
                                      uid: str, esc_id: str) -> None:
        """逐条校验 affected：id 合法、期望版本非负整数、恢复阶段非终态。"""
        non_terminal_phases = {
            x.value for x in QuadPhase
        } - {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}
        for item in affected:
            self._safe_id(item.get("unit_id"))
            self._safe_id(item.get("escalation_id"))
            for key in ("expected_rev", "expected_epoch"):
                value = item.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(f"升级决议 {key} 非法：{uid}/{esc_id}")
            if item.get("resume_phase") not in non_terminal_phases:
                raise ValueError(f"升级决议恢复阶段非法：{uid}/{esc_id}")

    def _validate_resolution(self, unit_id: str, escalation_id: str, row: dict) -> dict:
        uid, esc_id, target = self._require_resolution_target(
            unit_id, escalation_id, row)
        self._check_resolution_fingerprints(row, target, uid, esc_id)
        if row.get("status") not in {"reopening", "keeping_failed", "applied", "kept_failed"}:
            raise ValueError(f"升级决议状态非法：{uid}/{esc_id}")
        if row.get("decision") not in {"reopen", "keep_failed"}:
            raise ValueError(f"升级决议类型非法：{uid}/{esc_id}")
        self._validate_resolution_affected(row["affected"], uid, esc_id)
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
