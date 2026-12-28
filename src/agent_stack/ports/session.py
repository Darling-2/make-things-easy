"""SessionPort —— 会话 id / 租约 / token 计量的 IO 边界。

为什么从 agents 层下沉到这里
----------------------------
改造前 `SessionStore`、`usage()`、`latest_session_id()` 和 `LLMPort` /
`ProvidersPort` 协议都写在 `agents/session.py` 里。会话的**持久化与计量是
IO 边界**（写 `sessions.json`、读 hermes `state.db`），而 agents 层本该只
负责"扮演一个角色起一次会话"的编排。把 IO 写在编排层，会让：

  · flow / gateways 想读会话用量时被迫 import agents（向上依赖）；
  · 单测 agents.session 时无法只替换"会话存储"而不动"起会话"；
  · "会话抽象"没有一个能单独测、单独换的家。

这里收口三件事，全部可注入：
  1. **会话 id 持久化**：`SessionStore`（只追加，不删历史）。
  2. **token 计量**：`usage()` 读所属 profile 的 `state.db`，不靠轮数猜。
  3. **模型租约边界**：`LLMPort` / `ProvidersPort` 协议，`gateways/model`
     满足它，测试里的假实现也满足它。

依赖方向：本模块只依赖标准库，属 `ports` 层，被 `agents` / `flow` /
`gateways` 依赖，自己不 import 任何上层。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Protocol


# ── 模型租约边界（协议）──────────────────────────────────────
class LLMPort(Protocol):
    """模型策略的最小面。`gateways/model` 满足它，测试里的假实现也满足。"""

    def acquire(self, hold_key: str, *, difficulty: str,
                affinity: str, hermes_only: bool) -> dict | None: ...
    def renew(self, hold_key: str) -> bool: ...
    def release(self, hold_key: str) -> None: ...
    def report_failure(self, model: str, provider: str, err: str) -> None: ...


class ProvidersPort(Protocol):
    def hermes_provider_of(self, model: str) -> str: ...
    def hermes_env(self) -> dict: ...


# ── 路径 ────────────────────────────────────────────────────
# 分层约束：ports 在 arch-map 里低于 runtime，不能 import
# runtime.paths（向上依赖会被 arch-map/A12 判红），故本地按同一
# 契约推导；改契约时两处一起改。
def _home() -> Path:
    """个人目录根：与 runtime.paths.home 同一契约，调用时求值。"""
    return Path(os.environ.get("AGENT_STACK_HOME")
                or Path.home()).expanduser()


def topics_root() -> Path:
    """topic 根目录（生产里是 `~/topics`）。测试用 `AGENT_STACK_TOPICS` 重定向。"""
    return Path(os.environ.get("AGENT_STACK_TOPICS") or (_home() / "topics"))


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── 会话 id 持久化 ──────────────────────────────────────────
SESSIONS_FILE = "sessions.json"

_log: Callable[[str], None] = lambda m: None


def set_logger(fn: Callable[[str], None] | None) -> None:
    """会话存储的日志出口。默认吞掉；组合根/测试可注入。"""
    global _log
    _log = fn or (lambda m: None)


class SessionStore:
    """会话 id 的持久化。**只追加，不删历史**——记忆断了要能往回找。

    `root` 是 topic 根目录（生产里是 `~/topics`）。测试传 tmp 目录。
    """

    def __init__(self, root: Path | str):
        self.root = Path(root)

    def _path(self, topic: str) -> Path:
        return self.root / str(topic) / SESSIONS_FILE

    def load(self, topic: str) -> dict:
        import json
        p = self._path(topic)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {"version": 1, "sessions": {}}
        except (OSError, ValueError):
            return {"version": 1, "sessions": {}}

    def get(self, topic: str, key: str) -> str:
        hist = (self.load(topic).get("sessions") or {}).get(key) or []
        return str(hist[-1].get("id") or "") if hist else ""

    def history(self, topic: str, key: str) -> list[dict]:
        return list((self.load(topic).get("sessions") or {}).get(key) or [])

    @staticmethod
    def _write_locked(p: Path, d: dict) -> None:
        """在已持有 `.lock` 的前提下原子替换 sessions.json。"""
        import json
        import tempfile

        from agent_stack.ports.state import fsync_dir

        fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
            fsync_dir(p.parent)
        except Exception:
            Path(tmp).unlink(missing_ok=True)
            raise

    def record(self, topic: str, key: str, sid: str, model: str = "",
               note: str = "") -> None:
        from agent_stack.ports import filelock as FILELOCK

        if not sid:
            return
        p = self._path(topic)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            lock = p.with_suffix(p.suffix + ".lock")
            with open(lock, "a+") as fh:
                FILELOCK.lock(fh)
                try:
                    d = self.load(topic)
                    hist = d.setdefault("sessions", {}).setdefault(key, [])
                    if hist and hist[-1].get("id") == sid:
                        return          # 同一个会话，不重复记
                    hist.append({"id": sid, "model": model, "note": note,
                                 "at": _now()})
                    self._write_locked(p, d)
                finally:
                    FILELOCK.unlock(fh)
        except OSError:
            # 记不下会话 id 不该让任务失败：下一轮重开一个新会话，
            # 代价是一段记忆，不是一条活。
            _log(f"  ! 会话记录写入失败（{p}），本轮不记")

    def incarnation(self, topic: str, key: str, *, fresh: bool = False) -> str:
        """槽位当前“会话化身”的稳定本地句柄（`local-...`）。

        为什么需要它：OpenAI/Anthropic 兼容的无状态 API 驱动不会返回服务端
        session_id，`sessions.json` 里一直记不到 id → 下一轮 `get` 为空 →
        既无法回放上下文续跑，也无法在 handoff 时确认“槽位已切到新会话”。

        约定：
        - `fresh=False`：已有化身句柄就沿用（同一任 agent 继续）；
        - `fresh=True`（handoff 轮换 / 显式 fresh 策略）：铸一个新句柄，
          旧句柄连同它的历史仍留在 `sessions` / 转录 / session_items 里。
        """
        import uuid

        from agent_stack.ports import filelock as FILELOCK

        p = self._path(topic)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            lock = p.with_suffix(p.suffix + ".lock")
            with open(lock, "a+") as fh:
                FILELOCK.lock(fh)
                try:
                    d = self.load(topic)
                    incs = d.get("incarnations")
                    if not isinstance(incs, dict):
                        incs = {}
                    cur = str(incs.get(key) or "")
                    if not fresh and cur:
                        return cur
                    handle = f"local-{uuid.uuid4().hex[:20]}"
                    incs[key] = handle
                    d["incarnations"] = incs
                    self._write_locked(p, d)
                    return handle
                finally:
                    FILELOCK.unlock(fh)
        except OSError as exc:
            # 与 record 同一条纪律：存储故障不砸会话，本轮退化为一次性本地句柄。
            _log(f"  ! 会话化身写入失败（{p}）：{exc}")
            return f"local-{uuid.uuid4().hex[:20]}"


def is_local_handle(sid: str) -> bool:
    """是否为系统自铸的本地化身句柄（不是远端运行时的 session_id）。"""
    return str(sid or "").startswith("local-")


def as_session_store(obj: Any = None) -> SessionStore:
    """把任意"存储"统一成 `SessionStore`。

    为什么需要：流程层持有的是 `TopicStore`（管 topic 与工作流），
    而会话记录需要 `SessionStore`（管 `sessions.json`）。两者落在**同一个
    目录**下，但接口不同。让每个调用点自己判断类型，会散出七八处
    `if hasattr(...)`；收敛到这里之后，"传错存储"不会变成 AttributeError，
    而是自动退化成"用默认根目录"。
    """
    if obj is None:
        return SessionStore(topics_root())
    if hasattr(obj, "get") and hasattr(obj, "record"):
        return obj                      # 已经是 SessionStore（或等价物）
    root = getattr(obj, "root", None)
    return SessionStore(root or topics_root())


# ── token 计量 ──────────────────────────────────────────────
def default_dbs() -> list[Path]:
    """主库 + 全部 profile 库。顺序固定，主库优先。"""
    base = _home() / ".hermes"
    out = [base / "state.db"]
    pdir = base / "profiles"
    try:
        out += sorted(pdir.glob("*/state.db"))
    except OSError:  # noqa: swallow（profile 目录读不出就当没有）
        pass
    return [p for p in out if p.exists()]


def usage(session_id: str, dbs: list[Path] | None = None) -> tuple[int, int]:
    """这条会话累计用了多少 token。返回 `(input, output)`。

    为什么不从 stdout 抓：oneshot 模式不打印用量，唯一可靠来源是
    `sessions` 表的 `input_tokens` / `output_tokens`。

    为什么要遍历所有 profile 库：会话记在**所属 profile** 的库里。
    只读主库时 token 恒为 0，于是"上下文预算"永远不会触发交接
    ——这是一个静默失效，比报错难查得多。
    """
    if not session_id:
        return 0, 0
    if dbs is None:
        dbs = default_dbs()
    q = "select input_tokens, output_tokens from sessions where id = ?"
    for db in dbs:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = con.execute(q, (session_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error:  # noqa: swallow（这个库问不出就试下一个）
            continue
        if row:
            return int(row[0] or 0), int(row[1] or 0)
    return 0, 0


def session_exists(session_id: str, dbs: list[Path] | None = None) -> bool:
    """Return whether Hermes has a durable row for this session id."""
    if not session_id:
        return False
    if dbs is None:
        dbs = default_dbs()
    for db in dbs:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = con.execute("select 1 from sessions where id = ?",
                                  (session_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error:  # noqa: swallow（这个库问不出就试下一个）
            continue
        if row:
            return True
    return False


def latest_session_id(since: float, cwd: str = "",
                      dbs: list[Path] | None = None) -> str:
    """`since` 之后启动、且工作目录是 `cwd` 的会话 id。

    cwd 用 realpath：hermes 记的是它自己解析后的绝对路径，
    符号链接/相对路径会匹配不上，结果就是"永远记不到会话"。
    """
    best, best_ts = "", 0.0
    if cwd:
        cwd = os.path.realpath(cwd)
    q = ("select id, started_at from sessions where started_at >= ?"
         + (" and cwd = ?" if cwd else "")
         + " order by started_at desc limit 1")
    args = (since - 2, cwd) if cwd else (since - 2,)
    if dbs is None:
        # 只查 worker 库优先：run() 固定用 --profile worker。
        # 去主库捞可能捞到别的 profile 的会话 id，`--resume <它>` 必然失败。
        wdb = _home() / ".hermes" / "profiles" / "worker" / "state.db"
        dbs = [wdb] if wdb.exists() else default_dbs()
    for db in dbs:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = con.execute(q, args).fetchone()
            finally:
                con.close()
        except sqlite3.Error:  # noqa: swallow（这个库没有该表或正被锁：换下一个 db 继续找，全找不到就返回空串）
            continue
        if row and float(row[1] or 0) > best_ts:
            best, best_ts = str(row[0]), float(row[1] or 0)
    return best
