"""audit —— append-only 哈希链审计账原语（ports 层）。

为什么需要
----------
此前各审计账（human-actions / mcp-audit / limits-audit）都是同 uid
可写的普通 jsonl：事后落账、无序号、无防篡改、身份自报。删一行、
改一行，事后无从发现——「谁在何时批准了什么」答不出来，审计就只是
日志。本模块给关键动作（审批、恢复、限额、外部发送）一个统一地基：

  · 每行 {seq, ts_utc, actor, action, target, detail, prev_hash, hash}
  · hash = sha256(prev_hash + 规范化行内容)，改/删/插任何一行，
    其后整条链的 hash 全部对不上，verify() 指出首个断点；
  · seq 在文件锁内单调分配，跨进程不重号、不交错；
  · append 失败**抛错**（与 obslog 的永不抛相反）：审计是闸门不是
    日志，调用方必须 fail-closed——intent 行落不了账，动作不许执行；
  · 链尾损坏（最后一行坏 JSON / 缺 hash，如旧格式账混入）时拒绝
    继续 append，绝不在断链上续写假装完整。

边界（诚实标注）：哈希链防的是「事后悄悄改账」，防不住同 uid 进程
整表重写并重算整条链——那需要外部锚定（定期把链尾 hash 发到系统
外），不在本原语内。actor 的真实性由调用方保证（认证身份），本模块
只保证落账后不可悄悄篡改。

账文件路径由调用方给（跟随 life/store 根），本模块不写死位置。
detail 过 obslog 同一脱敏口径（敏感键整值打码 + 密钥形状打码）。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBS

GENESIS_HASH = "0" * 64
_TAIL_CHUNK = 65536


class AuditError(RuntimeError):
    """审计账不可写 / 链已损坏。调用方必须 fail-closed，不得吞掉继续。"""


def _canonical(row: dict) -> str:
    """hash 输入的规范化形状：除 hash 本身外的全部字段，键序固定。"""
    body = {k: v for k, v in row.items() if k != "hash"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _row_hash(row: dict) -> str:
    return hashlib.sha256(
        (str(row.get("prev_hash") or "") + _canonical(row))
        .encode("utf-8")).hexdigest()


def _last_row(fh) -> dict | None:
    """锁内读链尾一行。空文件 → None；尾行损坏 → AuditError（断链拒续）。"""
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    if size == 0:
        return None
    # 从尾部逐块往前找最后一个换行，避免整文件读入（账只增不减）。
    data = b""
    pos = size
    while pos > 0:
        step = min(_TAIL_CHUNK, pos)
        pos -= step
        fh.seek(pos)
        data = fh.read(step) + data
        stripped = data.rstrip(b"\n")
        idx = stripped.rfind(b"\n")
        if idx >= 0 or pos == 0:
            line = stripped[idx + 1:] if idx >= 0 else stripped
            break
    else:  # pragma: no cover - size>0 时循环必 break
        line = b""
    if not line.strip():
        return None
    try:
        row = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuditError(
            "审计账尾行损坏，拒绝在断链上续写（先 verify 定位、人工处置）"
        ) from exc
    if not isinstance(row, dict) or not row.get("hash") \
            or not isinstance(row.get("seq"), int):
        raise AuditError(
            "审计账尾行不是哈希链行（旧格式混入？），拒绝续写；"
            "新账请用独立文件，旧账保留只读")
    return row


class AuditLog:
    """一个哈希链审计账文件。append 抛错即拒绝，verify 只读校验。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser()

    def append(self, *, actor: str, action: str, target: str,
               detail: dict | str | None = None) -> dict:
        """落一行审计并返回整行。任何失败抛 AuditError（fail-closed）。"""
        if isinstance(detail, dict):
            clean_detail = OBS.clean_fields(detail)
        elif detail is None:
            clean_detail = {}
        else:
            clean_detail = {"detail": OBS.redact(str(detail))[:2000]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = self.path.open("a+b")
        except OSError as exc:
            raise AuditError(f"审计账打不开：{self.path}（{exc}）") from exc
        with fh:
            FILELOCK.lock(fh)
            try:
                last = _last_row(fh)
                row = {
                    "seq": (int(last["seq"]) + 1) if last else 1,
                    "ts_utc": datetime.now(timezone.utc).isoformat(),
                    "actor": str(actor or "unknown")[:128],
                    "action": str(action or "")[:128],
                    "target": str(target or "")[:512],
                    "detail": clean_detail,
                    "prev_hash": str(last["hash"]) if last else GENESIS_HASH,
                }
                row["hash"] = _row_hash(row)
                fh.seek(0, os.SEEK_END)
                fh.write((json.dumps(row, ensure_ascii=False) + "\n")
                         .encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
                return row
            except AuditError:
                raise
            except OSError as exc:
                raise AuditError(
                    f"审计账写不进去：{self.path}（{exc}）") from exc
            finally:
                FILELOCK.unlock(fh)

    def verify(self) -> dict:
        """校验整条链：seq 单调连续、prev_hash 衔接、每行 hash 自洽。

        返回 {ok, rows, break_seq, reason}；break_seq 是首个断点的
        seq（行损坏到读不出 seq 时为期望 seq）。文件不存在 = 空账，
        ok=True rows=0（还没发生过关键动作不是篡改）。
        """
        if not self.path.exists():
            return {"ok": True, "rows": 0, "break_seq": None, "reason": ""}
        prev_hash = GENESIS_HASH
        expect = 1
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            return {"ok": False, "rows": expect - 1, "break_seq": expect,
                    "reason": f"审计账读不了：{exc}"}
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                return {"ok": False, "rows": expect - 1,
                        "break_seq": expect, "reason": "行不是合法 JSON"}
            if not isinstance(row, dict) or row.get("seq") != expect:
                return {"ok": False, "rows": expect - 1,
                        "break_seq": expect,
                        "reason": f"seq 不连续（期望 {expect}，"
                                  f"实际 {row.get('seq') if isinstance(row, dict) else type(row).__name__}）"}
            if row.get("prev_hash") != prev_hash:
                return {"ok": False, "rows": expect - 1,
                        "break_seq": expect,
                        "reason": "prev_hash 与上一行 hash 不衔接（删/插行）"}
            if row.get("hash") != _row_hash(row):
                return {"ok": False, "rows": expect - 1,
                        "break_seq": expect,
                        "reason": "行内容与 hash 不符（内容被改）"}
            prev_hash = str(row["hash"])
            expect += 1
        return {"ok": True, "rows": expect - 1, "break_seq": None,
                "reason": ""}


def append(path: Path | str, *, actor: str, action: str, target: str,
           detail: dict | str | None = None) -> dict:
    return AuditLog(path).append(actor=actor, action=action,
                                 target=target, detail=detail)


def verify(path: Path | str) -> dict:
    return AuditLog(path).verify()


__all__ = ["AuditError", "AuditLog", "GENESIS_HASH", "append", "verify"]
