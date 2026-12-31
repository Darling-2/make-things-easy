"""session_live —— 运行中会话的实时状态账本（append-only JSONL）。

为什么单独一个模块
------------------
控制台原先的「正在进行」只能从预算预占/已派发任务事件**猜**：
  · 不知道 agent 在思考、在跑工具、还是在等确认；
  · CLI 只在进程退出时给结果，跑着的时候没有任何状态；
  · 进程被 kill -9 留下的未结算预占能挂 6 小时（`LIVE_MAX_AGE_S`）。

这个模块收口「运行中状态」的唯一账本：本地执行器（`agents/drivers/local.py`）
周期写活跃度快照，CLI 标准 hook（`hooks/agent-session-hook.py`）写语义事件，
会话层（`agents/session.py`）写开始/结束。读侧只读派生：

  · 写：`append_record` / `record_event` / `LiveWriter`（append-only，O_APPEND +
    filelock；失败一律 fail-open，不影响会话主链路）；
  · 读：`read_records` → `fold_records` → `topic_status`（按 key 折叠成当前
    状态：label/tone/detail/是否终态/是否新鲜）。

落盘位置与转录同目录（`<topics>/<topic>/session_live.jsonl`），
topic 为空时按 `_adhoc` 处理（与 `transcripts.transcript_dir` 同一口径）。
只依赖标准库与 ports.filelock / store.transcripts；不反向依赖 agents。
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from agent_stack.ports import filelock as FLOCK
from agent_stack.store import transcripts as TR

LEDGER_NAME = "session_live.jsonl"

#: 会话环境变量契约（session.py 注入，local 执行器与 hook 脚本消费）。
ENV_LEDGER = "AGENT_STACK_LIVE_LEDGER"
ENV_TOKEN = "AGENT_STACK_LIVE_TOKEN"
ENV_KEY = "AGENT_STACK_LIVE_KEY"
ENV_HEARTBEAT_S = "AGENT_STACK_LIVE_HEARTBEAT_S"
DEFAULT_HEARTBEAT_S = 5.0

#: 超过这个时长没有任何新事件，就不再把它当成「正在运行」
#: （本地执行器每 5s 写一次心跳，正常运行的会话不会触到这条线；
#:  真的被 kill -9 留下的残影最多挂这么久，而不是原来的 6 小时）。
LIVE_ACTIVE_MAX_AGE_S = 30 * 60

#: 状态 → (中文 label, 前端 tone)。tone 取值与 desktop 的 .as-status 样式一致。
STATUS_TEXT: dict[str, tuple[str, str]] = {
    "starting": ("已开始", "accent"),
    "running": ("处理中", "accent"),
    "thinking": ("思考中", "accent"),
    "streaming": ("输出中", "accent"),
    "waiting_output": ("等待响应", "accent"),
    "tool": ("调用工具", "accent"),
    "tool_failed": ("工具失败", "warn"),
    "waiting_permission": ("等待确认", "warn"),
    "waiting_input": ("等待输入", "warn"),
    "stalled": ("无进展", "warn"),
    "error": ("出错", "warn"),
    "idle": ("本轮结束", "muted"),
    "ended": ("已结束", "muted"),
    "done": ("已完成", "ok"),
    "failed": ("失败", "bad"),
    "timeout": ("超时终止", "bad"),
    "stopped": ("已停止", "muted"),
}

#: 终态：不再算「正在进行」，也不会被 live_agents 当作活跃卡展示。
TERMINAL_STATES = frozenset({"done", "failed", "timeout", "stopped", "ended"})

#: 标准 hook 事件名（Claude Code / Copilot / CodeBuddy / Codex 的并集，大小写不敏感）。
_HOOK_EVENT_MAP = {
    "sessionstart": "SessionStart",
    "sessionend": "SessionEnd",
    "userpromptsubmit": "UserPromptSubmit",
    "userpromptsubmitted": "UserPromptSubmit",
    "pretooluse": "PreToolUse",
    "posttooluse": "PostToolUse",
    "posttoolusefailure": "PostToolUseFailure",
    "permissionrequest": "PermissionRequest",
    "notification": "Notification",
    "stop": "Stop",
    "agentstop": "Stop",
    "stopfailure": "ErrorOccurred",
    "subagentstart": "SubagentStart",
    "subagentstop": "SubagentStop",
    "precompact": "PreCompact",
    "erroroccurred": "ErrorOccurred",
}


def now_iso(ts: float | None = None) -> str:
    t = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def normalize_event_name(name: object) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    return _HOOK_EVENT_MAP.get(raw.replace("_", "").replace("-", "").lower(), raw)


def live_path(root: Path | str, topic: str) -> Path:
    """主题的实时状态账本路径（与转录目录同口径）。"""
    return TR.transcript_dir(root, topic).parent / LEDGER_NAME


def append_record(ledger_path: Path | str, record: dict) -> bool:
    """追加一行 JSON；任何失败返回 False，不抛出（fail-open）。"""
    try:
        path = Path(ledger_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            locked = False
            try:
                FLOCK.lock(fh, exclusive=True)
                locked = True
            except Exception:  # noqa: BLE001  # noqa: swallow（锁失败也得记：单写者追加通常仍安全）
                locked = False
            try:
                fh.write(line)
                fh.flush()
            finally:
                if locked:
                    try:
                        FLOCK.unlock(fh)
                    except Exception:  # noqa: BLE001  # noqa: swallow（解锁失败随文件关闭释放）
                        pass
        return True
    except Exception:  # noqa: BLE001  # noqa: swallow（状态账本挂了不能影响会话执行）
        return False


def record_event(root: Path | str, topic: str, *, key: str, event: str,
                 token: str = "", **fields) -> bool:
    """会话层/测试直写：补 ts/at 后追加到主题账本。"""
    rec = {"event": str(event), "key": str(key or ""),
           "token": str(token or ""), "ts": time.time(),
           "at": now_iso(), **fields}
    return append_record(live_path(root, topic), rec)


class LiveWriter:
    """从会话环境变量构造的写端；没有 ledger 路径时 `from_env` 返回 None。"""

    def __init__(self, ledger_path: Path | str, *, key: str = "",
                 token: str = "", role: str = "", topic: str = "") -> None:
        self.ledger_path = Path(ledger_path)
        self.key = str(key or "")
        self.token = str(token or "")
        self.role = str(role or "")
        self.topic = str(topic or "")

    @classmethod
    def from_env(cls, env: dict | None = None) -> "LiveWriter | None":
        env = os.environ if env is None else env
        path = str(env.get(ENV_LEDGER) or "").strip()
        if not path:
            return None
        return cls(
            path,
            key=str(env.get(ENV_KEY) or env.get("AGENT_STACK_SESSION_KEY") or ""),
            token=str(env.get(ENV_TOKEN) or ""),
            role=str(env.get("AGENT_STACK_SELF") or ""),
            topic=str(env.get("AGENT_STACK_TOPIC") or ""),
        )

    def emit(self, event: str, **fields) -> bool:
        ts = float(fields.pop("ts", time.time()))
        rec = {"event": str(event), "key": self.key, "token": self.token,
               "role": self.role, "topic": self.topic, "ts": ts,
               "at": now_iso(ts), **fields}
        ok = append_record(self.ledger_path, rec)
        if ok:
            note_emit(self.ledger_path, self.key)
        return ok


# ── 进程内写端活跃度登记（会话级看门狗用）────────────────────────
# 本地执行器在自己进程里写心跳；会话层看门狗在「没有子进程」的窗口
# （重试退避、外部驱动同步调用、Linux wait_session）补心跳。若子进程
# 执行器已经在写心跳，看门狗只看登记时间就跳过，避免同一路写两份。
_EMIT_LOCK = threading.Lock()
_EMIT_LAST: dict[tuple[str, str], float] = {}


def _emit_key(ledger_path: Path | str, key: str) -> tuple[str, str]:
    return (os.path.abspath(str(ledger_path)), str(key or ""))


def note_emit(ledger_path: Path | str, key: str) -> None:
    """登记某个写端刚刚向账本追加过记录（时间用单调时钟）。"""
    with _EMIT_LOCK:
        _EMIT_LAST[_emit_key(ledger_path, key)] = time.monotonic()
        if len(_EMIT_LAST) > 1024:
            # 防御异常多的 key：只清理最旧一半，正常路径不会触发。
            oldest = sorted(_EMIT_LAST.items(), key=lambda kv: kv[1])
            for k, _ in oldest[: len(oldest) // 2]:
                _EMIT_LAST.pop(k, None)


def emit_age(ledger_path: Path | str, key: str) -> float | None:
    """距本进程上次写该槽的秒数；从未写过返回 None。"""
    with _EMIT_LOCK:
        t = _EMIT_LAST.get(_emit_key(ledger_path, key))
    return None if t is None else max(0.0, time.monotonic() - t)


def forget_emit(ledger_path: Path | str, key: str) -> None:
    """会话收尾时清掉登记，长期运行不积累 key。"""
    with _EMIT_LOCK:
        _EMIT_LAST.pop(_emit_key(ledger_path, key), None)


def heartbeat_interval_s(heartbeat_s: float = 0.0) -> float:
    raw = heartbeat_s
    if not raw:
        try:
            raw = float(os.environ.get(ENV_HEARTBEAT_S) or DEFAULT_HEARTBEAT_S)
        except (TypeError, ValueError):
            raw = DEFAULT_HEARTBEAT_S
    return max(0.2, float(raw or DEFAULT_HEARTBEAT_S))


def start_watchdog(writer: "LiveWriter | None", stop_event: threading.Event,
                   started_epoch: float, heartbeat_s: float = 0.0
                   ) -> threading.Thread | None:
    """会话级心跳看门狗：子进程没在写心跳时补 `session.activity(waiting_output)`。

    不覆盖 hook 的语义状态（fold 对 waiting_output 保留 running/tool 等
    既有更丰富状态），只负责让 heartbeat_fresh 在重试退避/外部驱动调用等
    「没有本地子进程」的窗口里保持新鲜，避免控制台误报心跳超时。
    """
    if writer is None:
        return None
    hb = heartbeat_interval_s(heartbeat_s)
    # 本地执行器每 hb 写一次；gap 取 1.6×hb，保证正常重叠时看门狗不重复写。
    gap = max(hb * 1.6, 0.8)
    step = max(0.05, min(1.0, hb / 2.0))
    started = float(started_epoch or time.time())

    def _loop() -> None:
        while not stop_event.wait(step):
            age = emit_age(writer.ledger_path, writer.key)
            if age is not None and age < gap:
                continue
            now = time.time()
            writer.emit(
                "session.activity",
                activity_state="waiting_output",
                last_kind="",
                quiet_s=round(age, 1) if age is not None else 0.0,
                since_start_s=round(max(0.0, now - started), 1),
                started_epoch=started,
                bytes=0,
                pid=0,
                heartbeat_s=hb,
                source="session_watchdog",
            )

    th = threading.Thread(target=_loop, name="agent-stack-live-watchdog",
                          daemon=True)
    th.start()
    return th


#: 读取账本时最多回读的尾部字节数：长期运行的主题不会让每次状态
#: 轮询都从头扫完整文件（尾部 4MB 足以覆盖 >4000 条心跳记录）。
MAX_READ_BYTES = 4_000_000


def read_records(ledger_path: Path | str, limit: int = 4000,
                 max_bytes: int = MAX_READ_BYTES) -> list[dict]:
    """读最近 limit 条合法记录（坏行跳过，不抛；只回读文件尾部）。"""
    try:
        with open(ledger_path, "rb") as fh:
            if max_bytes and max_bytes > 0:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size > max_bytes:
                    fh.seek(size - max_bytes)
                    fh.readline()  # 丢掉从行中间截断的半行
                else:
                    fh.seek(0)
            rows = deque(maxlen=max(1, int(limit)))
            for raw in fh:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:  # noqa: swallow（尾行可能写了一半：跳过它，其余仍可读）
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
            return list(rows)
    except OSError:  # noqa: swallow（账本不存在/读不了：当作没有状态）
        return []


def _float(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):  # noqa: swallow（坏数值字段返回 None：账本容错）
        return None


def _hook_state(event: str) -> str:
    if event == "SessionStart":
        return "starting"
    if event == "UserPromptSubmit":
        return "running"
    if event == "PreToolUse":
        return "tool"
    if event == "PostToolUse":
        return "running"
    if event == "PostToolUseFailure":
        return "tool_failed"
    if event == "PermissionRequest":
        return "waiting_permission"
    if event == "Notification":
        return "waiting_input"
    if event == "Stop":
        return "idle"
    if event == "SessionEnd":
        return "ended"
    if event in ("SubagentStart", "SubagentStop", "PreCompact"):
        return "running"
    if event == "ErrorOccurred":
        return "error"
    return "running"


def _detail_for(event: str, rec: dict, state: str) -> str:
    tool = str(rec.get("tool") or "").strip()
    if event == "PreToolUse":
        return f"调用工具：{tool}" if tool else "调用工具"
    if event == "PostToolUse":
        return f"工具完成：{tool}" if tool else "工具完成"
    if event == "PostToolUseFailure":
        return f"工具失败：{tool}" if tool else "工具失败"
    if event == "session.activity":
        kind = str(rec.get("last_kind") or "")
        if state == "stalled":
            return "长时间没有活动"
        if kind == "tool":
            return "工具活动"
        if kind == "reasoning":
            return "推理中"
        if kind == "text":
            return "输出中"
    return ""


def _state_of_event(event: str, rec: dict) -> tuple[str, str]:
    """单条事件 → (state, detail)。"""
    if event == "session.start":
        return "starting", ""
    if event == "session.activity":
        astate = str(rec.get("activity_state") or "waiting")
        if astate == "waiting":
            state = "starting"
        elif astate == "waiting_output":
            state = "waiting_output"
        elif astate == "thinking":
            state = "thinking"
        elif astate == "streaming":
            state = "streaming"
        elif astate in ("stalled", "ttft_timeout", "lifetime_exceeded"):
            state = "stalled"
        else:
            state = "running"
        return state, _detail_for(event, rec, state)
    if event == "session.end":
        rc = int(rec.get("rc") or 0)
        if rec.get("stopped") or rc in (137, 143, -9, -15):
            return "stopped", ""
        if rc == 0:
            return "done", ""
        if rc == 124:
            return "timeout", str(rec.get("error") or "").strip()[:160]
        return "failed", str(rec.get("error") or "").strip()[:160]
    ev = normalize_event_name(event)
    state = _hook_state(ev)
    return state, _detail_for(ev, rec, state)


def _round_gate(cur: dict | None, event: str, token: str,
                ts: float | None) -> tuple[bool, bool]:
    """判断一条记录是否忽略，以及它是否继承上一轮状态（同轮才继承）。"""
    if cur is None:
        return False, False
    cur_token = str(cur.get("token") or "")
    if token and cur_token and token != cur_token:
        # 不同轮次：只有时间不早于当前状态的 session.start 能接管，
        # 其余（含旧轮迟到的 hook/心跳）一律忽略。
        if event != "session.start":
            return True, False
        cur_ts = _float(cur.get("ts"))
        if ts is not None and cur_ts is not None and ts < cur_ts:
            return True, False
        return False, False
    if cur.get("state") in TERMINAL_STATES and event != "session.start":
        # 终态防复活：authoritative 的 session.end 一旦收口，同轮
        # 任何迟到 hook/activity 都不能把它翻回运行中；反过来，
        # hook 的 SessionEnd(ended) 可被进程真实的 session.end 覆盖。
        if cur.get("event") == "session.end" or event != "session.end":
            return True, False
    return False, event != "session.start"


def _live_semantic_state(event: str, rec: dict, state: str, detail: str,
                         prev: dict | None) -> tuple[str, str, str, str]:
    """心跳无输出帧不覆盖语义状态：保留更丰富的 prev 语义，只刷时间；
    真实输出（streaming/thinking）仍以字节为准。

    返回 (state, detail, event_out, tool_out)。
    """
    # 本地执行器心跳是没有输出的存活帧：CodeBuddy 的 --output-format json
    # 中途不打印 stdout，若让 waiting 心跳覆盖 hook 刚写下的
    # running/tool/waiting_permission 等语义状态，面板会每隔几秒从
    # 「调用工具」退回「已开始」。这里保留更丰富的语义状态，只刷新
    # 心跳时间；真实输出（streaming/thinking）仍以字节为准。
    astate = (str(rec.get("activity_state") or "")
              if event == "session.activity" else "")
    keep_semantic = (
        event == "session.activity"
        and astate in ("waiting", "waiting_output")
        and prev is not None
        and prev.get("state") not in TERMINAL_STATES
        and prev.get("state") not in ("starting", "waiting_output"))
    if keep_semantic:
        return (str(prev.get("state") or state),
                str(prev.get("detail") or ""),
                str(prev.get("event") or event),
                str(prev.get("tool") or ""))
    return state, detail, event, str(rec.get("tool") or "")


def _live_started_epoch(event: str, rec: dict, prev: dict | None,
                        ts: float | None):
    """session.start 起新纪元；续帧沿用 prev/记录里的 started_epoch。"""
    if event == "session.start":
        return ts
    started = (prev or {}).get("started_epoch")
    if started is None:
        started = _float(rec.get("started_epoch"))
    if started is None:
        started = ts
    return started


def _live_identity(rec: dict, prev: dict | None, cur: dict | None,
                   ts: float | None) -> dict:
    """从事件行与上一帧解析身份/归属字段。"""
    p = prev or {}
    src = prev or cur or {}
    return {
        "role": str(rec.get("role") or src.get("role") or ""),
        "session_id": str(rec.get("session_id") or p.get("session_id") or ""),
        "model": str(rec.get("model") or p.get("model") or ""),
        "driver": str(rec.get("driver") or p.get("driver") or ""),
        "pid": rec.get("pid") if isinstance(rec.get("pid"), int)
               else p.get("pid"),
        "error": str(rec.get("error") or "")[:200],
        "at": str(rec.get("at") or now_iso(ts)),
    }


def _live_info(key: str, rec: dict, event: str, token: str, ts: float | None,
               state: str, detail: str, prev: dict | None,
               cur: dict | None) -> dict:
    state, detail, event_out, tool_out = _live_semantic_state(
        event, rec, state, detail, prev)
    started = _live_started_epoch(event, rec, prev, ts)
    label, tone = STATUS_TEXT.get(state, (state or "处理中", "muted"))
    p = prev or {}
    info = {
        "key": key,
        "token": token,
        "state": state,
        "label": label,
        "tone": tone,
        "detail": detail,
        "event": event_out,
        "tool": tool_out,
        "started_epoch": started,
        "heartbeat_epoch": p.get("heartbeat_epoch"),
        "heartbeat_s": p.get("heartbeat_s"),
        "ts": ts,
        "epoch": ts,
    }
    info.update(_live_identity(rec, prev, cur, ts))
    if event == "session.activity":
        hb = _float(rec.get("heartbeat_s"))
        info["heartbeat_epoch"] = ts
        info["heartbeat_s"] = hb if hb and hb > 0 else DEFAULT_HEARTBEAT_S
    return info


def fold_records(records: list[dict]) -> dict[str, dict]:
    """把事件流折叠成每个会话槽的当前状态（按追加顺序，后到覆盖先到）。

    同槽多轮用 `token` 隔离：换了新 token 后，旧 token 的迟到事件被忽略
    （`session.start` 事件本身总是接管，代表新一次尝试开始）。
    """
    latest: dict[str, dict] = {}
    for rec in records:
        key = str(rec.get("key") or "")
        if not key:
            continue
        event = str(rec.get("event") or "")
        token = str(rec.get("token") or "")
        ts = _float(rec.get("ts"))
        cur = latest.get(key)
        skip, carry = _round_gate(cur, event, token, ts)
        if skip:
            continue
        state, detail = _state_of_event(event, rec)
        # 新一轮 start / 换 token 不继承上一轮的会话与心跳字段。
        prev = cur if carry else None
        latest[key] = _live_info(key, rec, event, token, ts, state, detail,
                                 prev, cur)
    return latest


def topic_status(root: Path | str, topic: str, *, now: float | None = None,
                 max_age_s: float = LIVE_ACTIVE_MAX_AGE_S) -> dict[str, dict]:
    """主题当前实时状态：key → 状态字典（含 fresh / alive / elapsed_s）。"""
    now_t = time.time() if now is None else float(now)
    folded = fold_records(read_records(live_path(root, topic)))
    for info in folded.values():
        epoch = info.get("epoch")
        age = None if epoch is None else max(0.0, round(now_t - float(epoch), 1))
        info["age_s"] = age
        info["fresh"] = age is not None and age <= max_age_s
        info["terminal"] = info["state"] in TERMINAL_STATES
        # 有本地执行器心跳的会话按心跳判活：进程被 kill -9 时 session.end
        # 不会落盘，但心跳会在约 3 个周期内停，最多 15s 就标成非活跃，
        # 不再把残影挂到 30 分钟。纯 hook 会话没有心跳，仍按新鲜度判断。
        hb_epoch = info.get("heartbeat_epoch")
        if hb_epoch is None:
            info["heartbeat_age_s"] = None
            info["heartbeat_fresh"] = None
        else:
            hb_age = max(0.0, round(now_t - float(hb_epoch), 1))
            hb_s = _float(info.get("heartbeat_s")) or DEFAULT_HEARTBEAT_S
            info["heartbeat_age_s"] = hb_age
            info["heartbeat_fresh"] = hb_age <= max(15.0, 3.0 * hb_s)
        info["alive"] = bool(
            info["fresh"] and not info["terminal"]
            and info.get("heartbeat_fresh") is not False)
        started = info.get("started_epoch")
        info["elapsed_s"] = (None if started is None
                             else round(max(0.0, now_t - float(started)), 1))
    return folded


def last_session_id(root: Path | str, topic: str, key: str,
                    token: str = "") -> str:
    """最近一条带 session_id 的记录（可按 token 过滤）；没有返回空串。"""
    for rec in reversed(read_records(live_path(root, topic))):
        if str(rec.get("key") or "") != str(key or ""):
            continue
        if token and str(rec.get("token") or "") != str(token):
            continue
        sid = str(rec.get("session_id") or "").strip()
        if sid:
            return sid[:200]
    return ""


__all__ = [
    "LEDGER_NAME", "ENV_LEDGER", "ENV_TOKEN", "ENV_KEY", "ENV_HEARTBEAT_S",
    "DEFAULT_HEARTBEAT_S", "LIVE_ACTIVE_MAX_AGE_S", "MAX_READ_BYTES",
    "STATUS_TEXT",
    "TERMINAL_STATES", "now_iso", "normalize_event_name", "live_path",
    "append_record", "record_event", "LiveWriter", "read_records",
    "fold_records", "topic_status", "last_session_id",
    "note_emit", "emit_age", "forget_emit", "heartbeat_interval_s",
    "start_watchdog",
]
