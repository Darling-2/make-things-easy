"""Quad store 的用量/硬预算/全局日账子域 mixin（由 `store/quad.py` 组合）。"""
from __future__ import annotations

import json
import math
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from agent_stack.contracts.unit import QuadUnit
from agent_stack.ports import filelock as FILELOCK
from agent_stack.store.quad_common import (
    _pid_start_token,
    _prune_settled,
    _reservation_expired,
)


def _normalize_usage(raw: dict | None) -> dict:
    """把账面上的用量字段规整成数字（坏值按 0 处理，不抛）。"""
    usage = dict(raw or {})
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
    return usage


def _reclaim_expired(usage: dict, reservations: dict, settled: dict,
                     settle_sid: str | None, now_ts: float
                     ) -> tuple[list[dict], bool]:
    """对账回收过期租约 + legacy 无账余量（就地改 usage/reservations/settled）。"""
    reclaimed: list[dict] = []
    reclaimed_settle = False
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
        if settle_sid is not None and rid == settle_sid:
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
    return reclaimed, reclaimed_settle


def _cap_reserve_tokens(reserve_tokens: int, budgets: dict,
                        usage: dict) -> tuple[int, float]:
    """按 token 硬上限封顶本次生效预留；剩余额度 ≤0 拒绝（fail-closed）。"""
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
    return eff_tokens, cap_tokens


def _cap_reserve_active(reserve_active_s: float, budgets: dict,
                        usage: dict) -> tuple[float, float]:
    """按活跃墙钟硬上限封顶本次生效预留；剩余额度 ≤0 拒绝（fail-closed）。"""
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
    return eff_active, cap_active


def _apply_settlement(new: dict, usage: dict, reservations: dict,
                      settled: dict, settle_sid: str, settle_entry: dict,
                      reclaimed_settle: bool, eff_tokens: int,
                      eff_active: float) -> tuple[int, float]:
    """按租约账结算：释放量以账面为准，重复/伪造的负 reserve_* 不参与。"""
    rel_tokens = max(0, int(settle_entry.get("tokens") or 0))
    rel_active = max(0.0, float(settle_entry.get("active_s") or 0))
    # 若本次带 budgets 触发的对账回收已经把这条租约回收，
    # 预留额度已释放并计入估算，不能再重复释放/二次 del。
    if reclaimed_settle or settle_sid not in reservations:
        new["reserved_tokens"] = max(0, usage["reserved_tokens"])
        new["reserved_active_s"] = max(0.0, usage["reserved_active_s"])
        settled.setdefault(settle_sid, {
            "at": time.time(), "state": "reclaimed"})
        return 0, 0.0
    new["reserved_tokens"] = max(0, usage["reserved_tokens"] - rel_tokens)
    new["reserved_active_s"] = max(
        0.0, usage["reserved_active_s"] - rel_active)
    del reservations[settle_sid]
    settled[settle_sid] = {"at": time.time(), "state": "settled"}
    return -rel_tokens, -rel_active


def _check_hard_caps(new: dict, usage: dict, budgets: dict,
                     cap_tokens: float, cap_active: float, calls: int,
                     eff_tokens: int, eff_active: float) -> None:
    """记完本次用量后的硬上限校验（超限抛错、整笔不落盘）。"""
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


def _add_reservation(reservations: dict, settled: dict, reservation: dict,
                     eff_tokens: int, eff_active: float) -> None:
    """新增一条预留租约账（id 缺失/重复一律 fail-closed）。"""
    rid = str(reservation.get("id") or "")
    if not rid:
        raise ValueError("预留租约缺 id")
    if rid in reservations or rid in settled:
        raise RuntimeError(f"budget:duplicate_reservation:{rid}")
    owner_pid = int(reservation.get("owner_pid") or os.getpid())
    # 启动令牌优先用调用方显式传入（跨进程创建预留的场景）；否则尽力为
    # owner_pid 取当前启动时间。取不到存空串：旧记录/取不到令牌都不做
    # PID 复用比对，只靠 TTL 与 pid 存活回收（fail-open）。
    owner_start = reservation.get("owner_start")
    if not owner_start:
        owner_start = _pid_start_token(owner_pid) or ""
    reservations[rid] = {
        "role": str(reservation.get("role") or ""),
        "unit_id": str(reservation.get("unit_id") or ""),
        "owner_pid": owner_pid,
        "owner_start": str(owner_start),
        "created_at": float(reservation.get("created_at")
                            or time.time()),
        "tokens": max(0, eff_tokens),
        "active_s": max(0.0, eff_active),
    }


class QuadBudgetMixin:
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
        ``usage.reservations[id]`` 落租约账（role/unit/owner_pid/owner_start/
        created_at/生效估算）；``owner_start`` 是创建时的进程启动令牌，
        用于识别 PID 复用（取不到时为空串，旧记录无此字段，均不影响
        原 TTL/pid 回收语义）；带 ``budgets`` 时同一把锁内校验
        ``实际 + 已预留 + 本次预留 ≤ 硬上限``，超限整笔拒绝（不落盘）并抛
        ``budget:<dim>=<total>/<cap>``。估算大于剩余额度时封顶到剩余额度；
        剩余额度 ≤0 拒绝新派发（fail-closed）。

        结算以 ``settle_reservation_id`` 按租约账释放（账面金额为准，调用方
        传的负 reserve_* 不再决定释放量）：同一 id 重复结算幂等返回
        ``duplicate_settle=True`` 且不重复入账、不吃并行者的预留；未知 id
        抛 ``budget:unknown_reservation:<id>`` 且不改账（fail-closed）。
        无 id 的旧式负 reserve_* 仍按钳 0 释放（兼容旧调用方）。

        每次带 ``budgets`` 的预留先对账回收过期租约（owner pid 已死、
        PID 被复用导致启动令牌不一致，或超 ``RESERVATION_TTL_S``）：
        释放预留并按估算 token 入账
        （``estimated_tokens`` 累计），进程被杀不再永久泄漏、也不能靠
        反复崩溃绕过 token 上限。无租约账覆盖的 legacy reserved_* 余量
        （旧版本残留、无法按 id 结算）一并释放。回收清单经返回值的
        ``reclaimed_reservations`` 交调用方落事件。

        返回 dict 额外带瞬时键 ``reserved_tokens_delta`` /
        ``reserved_active_s_delta`` / ``reclaimed_reservations`` /
        ``duplicate_settle``，不落盘。
        """
        with self._locked():
            rec = self.load(root_id)
            usage = _normalize_usage(rec.usage)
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
                reclaimed, reclaimed_settle = _reclaim_expired(
                    usage, reservations, settled,
                    str(settle_reservation_id) if settle_reservation_id else None,
                    time.time())

            # 先算封顶后的生效预留（只在带 budgets 且该维有硬上限时封顶；
            # 无上限时全额预留，结算照常释放，账面仍可审计）。
            eff_tokens, cap_tokens = _cap_reserve_tokens(
                reserve_tokens, budgets, usage)
            eff_active, cap_active = _cap_reserve_active(
                reserve_active_s, budgets, usage)

            new = dict(usage)
            new["calls"] += int(calls)
            new["tokens_in"] += int(tokens_in)
            new["tokens_out"] += int(tokens_out)
            new["estimated_tokens"] += max(0, int(estimated_tokens))
            new["active_s"] += max(0.0, float(active_s))
            if settle_entry is not None:
                eff_tokens, eff_active = _apply_settlement(
                    new, usage, reservations, settled,
                    str(settle_reservation_id), settle_entry,
                    reclaimed_settle, eff_tokens, eff_active)
            else:
                # 释放不得把预留打成负数（旧式结算钳到 0）。
                new["reserved_tokens"] = max(0, usage["reserved_tokens"] + eff_tokens)
                new["reserved_active_s"] = max(
                    0.0, usage["reserved_active_s"] + eff_active)
            _check_hard_caps(new, usage, budgets, cap_tokens, cap_active,
                             calls, eff_tokens, eff_active)
            if reservation:
                _add_reservation(reservations, settled, reservation,
                                 eff_tokens, eff_active)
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
                "owner_start": _pid_start_token(os.getpid()) or "",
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
