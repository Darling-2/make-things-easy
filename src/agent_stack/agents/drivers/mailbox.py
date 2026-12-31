"""mailbox —— 把重 agent 放在系统外：文件信箱式任务派发与结果回收。

为什么是文件信箱
----------------
用户要的是"系统像接口 / 容器，重的 agent 放在系统外"：agent 可能跑在
另一台机器、另一个容器、或由一个完全不懂本系统的运行时托管。最通用的
接口取**目录 + JSON** 形式（不绑定任何 SDK）：

    <root>/<channel>/inbox/<task_id>.json    ← 系统派发的任务信封
    <root>/<channel>/inbox/<task_id>.prompt.txt
    <root>/<channel>/outbox/<task_id>.json   ← 外部 agent 写回的结果

外部 agent 只需要"读一个 JSON、干活、按约定写一个 JSON"，语言/框架/
进程模型都不限；系统负责等待、超时、把结果与产物收进转录账本。

约定细节见 `docs/AGENT-ADAPTER.md`。这里的失败一律如实返回：
超时 rc=124、结果坏 rc=1、停止 rc=-1，失败就报失败。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from agent_stack.agents.drivers.base import RunRequest, RunResult, usage_tokens
from agent_stack.runtime import shutdown as SHUTDOWN
from agent_stack.runtime.paths import home as _home
from agent_stack.store.jsonio import atomic_json

PROTOCOL = "agent-stack/mailbox@1"
TIMEOUT_RC = 124
_TASK_ID_CHARS = set("0123456789abcdefghijklmnopqrstuvwxyz"
                     "ABCDEFGHIJKLMNOPQRSTUVWXYZ._-")


def _expand(path: str | Path) -> Path:
    return Path(os.path.expanduser(str(path)))


def default_root() -> Path:
    """信箱根：env > 驱动配置 > `~/agent-stack-mailbox`。"""
    env = str(os.environ.get("AGENT_STACK_MAILBOX") or "").strip()
    if env:
        return _expand(env)
    return _expand(_home() / "agent-stack-mailbox")


def resolve_root(root: str | Path | None = None) -> Path:
    """把显式根 / 默认根统一成绝对路径（命令行助手与驱动共用）。"""
    return _expand(root or default_root())


def channel_dir(root: Path | str, channel: str) -> Path:
    safe = "".join(c for c in str(channel or "worker")
                   if c.isalnum() or c in "-_.") or "worker"
    # "." / ".." 清洗后仍是穿越段（旧版 channel=".." 直达 root/..）。
    if safe in (".", "..") or safe.startswith("."):
        raise ValueError(f"channel 非法：{channel!r}")
    return _expand(root) / safe


_MAX_RESULT_BYTES = 4 * 1024 * 1024


def _read_json_bounded(path: Path) -> dict | None:
    """有界 nofollow 读 JSON 对象：符号链接/FIFO/超大一律拒绝。

    共享信箱目录里植入的链接可把读引到任意文件，FIFO 会让轮询
    永久阻塞，/dev/zero 链接内存 DoS——都不是合法结果形状。
    """
    import stat as _stat
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not _stat.S_ISREG(st.st_mode):
        raise ValueError(f"不是普通文件，拒绝读取：{path}")
    if st.st_size > _MAX_RESULT_BYTES:
        raise ValueError(f"文件超过 {_MAX_RESULT_BYTES} 字节上限：{path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(_MAX_RESULT_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_RESULT_BYTES:
        raise ValueError(f"文件超过 {_MAX_RESULT_BYTES} 字节上限：{path}")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"结果不是 JSON 对象：{path}")
    return data


def _inbox(channel_root: Path) -> Path:
    return channel_root / "inbox"


def _outbox(channel_root: Path) -> Path:
    return channel_root / "outbox"


def _task_id(req: RunRequest) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    role = "".join(c for c in req.role if c.isalnum() or c in "-_") or "agent"
    return f"{stamp}-{role}-{uuid.uuid4().hex[:8]}"


def safe_task_id(task_id: str) -> str:
    """任务 id 必须是单层文件名：不许 `..`、斜杠或空串（防目录穿越）。"""
    value = str(task_id or "").strip()
    if (not value or len(value) > 128 or ".." in value
            or value.startswith(".") or any(c not in _TASK_ID_CHARS for c in value)):
        raise ValueError(f"任务 id 非法：{task_id!r}")
    return value


def write_task(channel_root: Path, task: dict, prompt: str) -> Path:
    """写出任务信封与提示词全文。返回任务 JSON 路径。"""
    task_id = safe_task_id(str(task["task_id"]))
    prompt_file = _inbox(channel_root) / f"{task_id}.prompt.txt"
    prompt_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # O_EXCL|O_NOFOLLOW：预植符号链接不能把 prompt 写到信箱外。
    # 写字节，不写文本：Windows 文本模式会改写换行。
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(prompt_file, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(str(prompt).encode("utf-8"))
    finally:
        if fd >= 0:
            os.close(fd)
    task = {**task, "prompt_file": str(prompt_file)}
    path = _inbox(channel_root) / f"{task_id}.json"
    atomic_json(path, task)
    return path


def read_result(channel_root: Path, task_id: str) -> dict | None:
    path = _outbox(channel_root) / f"{safe_task_id(task_id)}.json"
    return _read_json_bounded(path)


def parse_result(data: dict, *, task_id: str) -> RunResult:
    """把外部 agent 写回的结果信封变成 `RunResult`。字段坏就如实失败。"""
    output = data.get("output", data.get("stdout", data.get("text", "")))
    if not isinstance(output, str):
        return RunResult(rc=1, error="结果里的 output 必须是字符串",
                         meta={"protocol": PROTOCOL, "task_id": task_id})
    try:
        rc = int(data.get("rc", 0))
    except (TypeError, ValueError):
        return RunResult(rc=1, error="结果里的 rc 不是整数",
                         meta={"protocol": PROTOCOL, "task_id": task_id})
    files = data.get("files") or []
    if not isinstance(files, list):
        files = []
    conversation = data.get("conversation") or []
    if not isinstance(conversation, list):
        conversation = []
    tin, tout = usage_tokens(data)
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return RunResult(
        rc=rc, out=output, model=str(data.get("model") or ""),
        # 对方没给会话 id 就留空：下一轮是新任务，不拿 task_id 冒充"同一个会话"。
        session_id=str(data.get("session_id") or ""),
        input_tokens=tin, output_tokens=tout,
        files=[str(x) for x in files if str(x).strip()],
        conversation=[x for x in conversation if isinstance(x, dict)],
        meta={**meta, "protocol": PROTOCOL,
              "task_id": str(data.get("task_id") or task_id)})


class MailboxDriver:
    """文件信箱驱动。`run()` 同步等待外部 agent 写回结果（带超时）。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.channel = str(opts.get("channel") or name or "worker")
        self.root = _expand(opts.get("root") or default_root())
        self.poll_s = max(0.05, float(opts.get("poll_s") or 1.0))
        self.timeout_s = max(1, int(opts.get("timeout_s") or 3600))
        self.default_model = str(opts.get("model") or "")

    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        channel_root = channel_dir(self.root, self.channel)
        task_id = _task_id(req)
        timeout = int(req.timeout or self.timeout_s)
        task = {
            "protocol": PROTOCOL,
            "task_id": task_id,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "role": req.role,
            "model": req.model or self.default_model,
            "cwd": str(req.cwd),
            "timeout_s": timeout,
            "resume_session_id": req.resume,
            # 信封里放前 4000 字方便人看；全文在 prompt_file，agent 应读全文。
            "prompt": req.prompt[:4000],
            "prompt_truncated": len(req.prompt) > 4000,
            "reply": {"outbox": str(_outbox(channel_root) / f"{task_id}.json")},
            "accept": ("把结果 JSON 写到 reply.outbox："
                       "{rc, output, session_id, model, usage, files, meta}"),
        }
        try:
            write_task(channel_root, task, req.prompt)
        except OSError as exc:
            return RunResult(rc=1, error=f"任务信封写入失败：{type(exc).__name__}: {exc}",
                             meta={"channel": self.channel, "task_id": task_id})

        deadline = started + timeout
        last_parse = ""
        while True:
            if SHUTDOWN.requested():
                return RunResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
                                 error=f"停止中：任务 {task_id} 已投递，等待方退出",
                                 session_id="", meta={"channel": self.channel,
                                                      "task_id": task_id,
                                                      "inbox": str(_inbox(channel_root))})
            try:
                data = read_result(channel_root, task_id)
            except (OSError, ValueError) as exc:
                # 文件存在但坏了：外部 agent 可能正在写。重试到超时，
                # 但把最后一次真实错误带回给调用方。
                data = None
                last_parse = f"{type(exc).__name__}: {exc}"
            if data is not None:
                result = parse_result(data, task_id=task_id)
                result.elapsed = round(time.time() - started, 1)
                result.meta.setdefault("channel", self.channel)
                result.meta.setdefault("task_id", task_id)
                return result
            if time.time() >= deadline:
                detail = f"；最后一次读取错误：{last_parse}" if last_parse else ""
                return RunResult(
                    rc=TIMEOUT_RC, elapsed=round(time.time() - started, 1),
                    error=(f"等待外部 agent 超时（{timeout}s）：{task_id}"
                           f"；任务在 {_inbox(channel_root)}{detail}"),
                    meta={"channel": self.channel, "task_id": task_id,
                          "inbox": str(_inbox(channel_root))})
            time.sleep(self.poll_s)


# ── 给外部 agent 的命令行助手用的函数（scripts/agent-inbox.py）────
def pending_tasks(root: Path | str, channel: str) -> list[dict]:
    """列出还没有结果的待办任务，按创建时间排序。"""
    channel_root = channel_dir(root, channel)
    rows: list[dict] = []
    try:
        items = sorted(_inbox(channel_root).glob("*.json"))
    except OSError:  # noqa: swallow（信箱还没建：没有待办，不是错误）
        return rows
    for path in items:
        if (_outbox(channel_root) / path.name).exists():
            continue
        try:
            data = _read_json_bounded(path)
        except (OSError, ValueError):  # noqa: swallow（写了一半/不安全形状的任务跳过）
            continue
        if isinstance(data, dict):
            rows.append(data)
    return rows


def load_task(root: Path | str, channel: str, task_id: str) -> dict | None:
    try:
        tid = safe_task_id(task_id)
    except ValueError:
        return None
    path = _inbox(channel_dir(root, channel)) / f"{tid}.json"
    try:
        return _read_json_bounded(path)
    except (OSError, ValueError):
        return None


def save_result(root: Path | str, channel: str, task_id: str,
                result: dict) -> Path:
    """写回结果。任务必须存在；结果必须是 JSON 对象。"""
    tid = safe_task_id(task_id)
    channel_root = channel_dir(root, channel)
    if not (_inbox(channel_root) / f"{tid}.json").exists():
        raise ValueError(f"没有这个任务：{tid}")
    if not isinstance(result, dict):
        raise ValueError("结果必须是 JSON 对象")
    payload = {**result, "protocol": PROTOCOL, "task_id": tid,
               "completed_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    path = _outbox(channel_root) / f"{tid}.json"
    atomic_json(path, payload)
    return path


__all__ = ["MailboxDriver", "PROTOCOL", "channel_dir", "load_task",
           "parse_result", "pending_tasks", "read_result", "resolve_root",
           "safe_task_id", "save_result", "write_task"]
