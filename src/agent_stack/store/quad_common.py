"""Quad store 的低层公共件：记录校验、指纹与预留租约判定。

这些函数不依赖 `QuadStore` 实例，供 `store/quad.py` 及其子域 mixin
共享；从 `agent_stack.store.quad` 继续可导入同名符号（兼容旧引用）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys

from agent_stack.contracts import serde as SERDE
from agent_stack.contracts.unit import QuadUnit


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
    """owner pid 是否还活着（真实进程判活，三平台统一走 ports.process）。

    历史 bug：旧实现对 ``os.name != "posix"``（Windows）直接返回 True，
    owner 已死也永远判活，预留只能等满 TTL。现在：

    - 合法正整数 pid：交给 :func:`agent_stack.ports.process.alive`，
      Windows 用 OpenProcess+GetExitCodeProcess、POSIX 用 kill0 并识别僵尸；
    - pid 形状坏/None/<=0：**无法判活（unknown）**，保守按"仍可能在飞"
      处理（返回 True），只靠 TTL 回收——这不是"确定活着"，而是"不提前
      误杀无法确认的预留"，与令牌取不到时的 fail-open 口径一致。
    """
    try:
        pid_i = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    if pid_i <= 0:
        return True
    if pid_i == os.getpid():
        return True
    from agent_stack.ports import process as PPROC
    return PPROC.alive(pid_i)


#: Linux 启动时间令牌里的内核启动时刻（/proc/stat btime）缓存；
#: None 表示尚未读取，"" 表示读过但不可得（避免每次预留扫描重复读）。
_btime_cache: str | None = None


def _linux_btime() -> str:
    global _btime_cache
    if _btime_cache is None:
        try:
            with open("/proc/stat", "rb") as fh:
                for line in fh:
                    if line.startswith(b"btime "):
                        _btime_cache = line.split()[1].decode("ascii", "ignore")
                        break
        except OSError:  # noqa: swallow（/proc/stat 读不到时 btime 留空，启动令牌 fail-open 回退 pid 判断）
            pass
        if _btime_cache is None:
            _btime_cache = ""
    return _btime_cache


def _linux_start_token(pid_i: int) -> str | None:
    """Linux：/proc/<pid>/stat 的 starttime（自内核启动的时钟滴答），
    前缀 btime 以区分重启后同一 pid 的复用。取不到返回 None。"""
    try:
        with open(f"/proc/{pid_i}/stat", "rb") as fh:
            stat = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    # comm 可能含空格/括号：最后一个 ')' 之后才是稳定的字段序列。
    tail = stat[stat.rfind(")") + 2:].split()
    try:
        # ')' 后第一个字段是 state（总字段 3）；starttime 是总字段 22，
        # 故在 tail 中的下标为 22 - 3 = 19。
        start_ticks = tail[19]
    except IndexError:
        return None
    btime = _linux_btime()
    return f"{btime}:{start_ticks}" if btime else f"t:{start_ticks}"


def _ps_start_token(pid_i: int) -> str | None:
    """macOS/其他 POSIX 兜底：``ps -o lstart=`` 取进程启动的绝对时间串。
    进程不存在、无权限、ps 缺失或超时都返回 None（fail-open）。"""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid_i), "-o", "lstart="],
            capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    line = " ".join(proc.stdout.split())
    return f"ps:{line}" if line else None


def _pid_start_token(pid: object) -> str | None:
    """返回指定 pid 的进程启动时间令牌；取不到时返回 ``None``（未知）。

    令牌只在**同一台主机、同一次内核启动**上用于识别 PID 复用：

    - Linux：``/proc/<pid>/stat`` 的 starttime + /proc/stat btime；
    - macOS/其他 POSIX：``ps -o lstart=`` 绝对启动时间；
    - Windows：``GetProcessTimes`` 的创建时间 FILETIME（经
      :func:`agent_stack.ports.process.identity`）。

    以下情况返回 None（未知，不伪造令牌）：pid 形状非法/<=0、进程已退出、
    无权限、ps/WinAPI 不可用或超时。调用方必须把 None 当作"无法确认是否
    复用"，**不能当成令牌相同（同进程）**，也不能据此直接判死。
    """
    try:
        pid_i = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if pid_i <= 0:
        return None
    if sys.platform.startswith("linux"):
        token = _linux_start_token(pid_i)
        if token is not None:
            return token
    if sys.platform == "win32":
        from agent_stack.ports import process as PPROC
        return PPROC.identity(pid_i)
    # macOS/其他 POSIX：保留 ps lstart 通道（既有令牌格式与 2s 超时）。
    return _ps_start_token(pid_i)


def _start_token_reuse_detected(stored_token: object,
                                current_token: str | None) -> bool:
    """当前启动令牌能否**确定地**证明 PID 已被复用。

    保守三态口径（明确区分"相同/不同/未知"）：

    - 记录里没有令牌（旧版本预留）：不做复用判定，返回 False；
    - 当前令牌为 None（读不到）：**未知**。既不能当成与 stored 相同
      （否则会漏掉真复用），也不能据此提前回收在飞预留；返回 False，
      由 TTL 与 pid 存活兜底；
    - 当前令牌可得且与记录不同：确定复用，返回 True；
    - 相同：返回 False。
    """
    stored = str(stored_token or "")
    if not stored:
        return False
    if current_token is None:
        return False
    return current_token != stored


def _reservation_expired(entry: dict, now_ts: float) -> bool:
    """预留租约是否过期（TTL、owner 已死，或 PID 被复用）。

    时钟假设：`created_at` 与 `now_ts` 都是 wall clock（time.time()）。
    NTP 回拨会造成负年龄——这里夹到 0，不因回拨误判提前过期；向前跳跃
    仍可能提前触发 TTL（已知取舍：跨进程无法读单调钟；owner_pid 存活 +
    续期/结算在正常路径下很快释放）。

    PID 复用：记录创建时写入 ``owner_start`` 启动令牌（见
    :func:`_pid_start_token`）。若 owner pid 仍存活但当前启动令牌与记录
    不一致，说明该 pid 已被新进程复用、旧 owner 实际已死，可立即回收，
    不必等满 TTL。取不到当前令牌（``current_token is None``，权限/ps/
    WinAPI 不可用等）是**未知**而非"令牌相同"：不据此提前回收，仍由 TTL
    与 pid 存活判定兜底（见 :func:`_start_token_reuse_detected`）。

    旧版本预留没有 ``owner_start`` 字段：完全保持原行为（只看 TTL 与
    ``_pid_alive``），不做令牌比对。
    """
    try:
        created = float(entry.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0.0
    age = max(0.0, float(now_ts) - created) if created > 0 else 0.0
    if created > 0 and age > RESERVATION_TTL_S:
        return True
    owner_pid = entry.get("owner_pid")
    if not _pid_alive(owner_pid):
        return True
    stored_token = entry.get("owner_start")
    if stored_token:
        current_token = _pid_start_token(owner_pid)
        # None = 令牌未知，不能当"相同"也不能当"不同"：仅在确定不一致时
        # 提前回收（见 _start_token_reuse_detected）。
        if _start_token_reuse_detected(stored_token, current_token):
            return True
    return False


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
