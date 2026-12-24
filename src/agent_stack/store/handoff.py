"""交接包的持久化 —— 只管落盘与读回，不管内容怎么来。

为什么从 `agents/handoff.py` 拆出来
----------------------------------
`agents/handoff.py` 干两件事：**造**交接包（调模型总结、算文件指纹）和
**存**交接包（写 JSON、按 seq 编号、读回）。造包依赖模型与会话，属于
agents 层；存包只是文件 IO + `HandoffPackage` 序列化，属于 store 层。

混在一起的后果是 `gateways/external/api.py` 只想读一个已存的交接包
（外部 Hermes 的 `stack_handoff` 工具），却被迫 `import agents.handoff`——
一条 gateways→agents 的**向上依赖**（agents 在 gateways 之上）。把存包
下沉到 store，读路径就只依赖 store + contracts，分层恢复单向。

造包仍在 agents 层：`agents/handoff.py` 从这里 re-export `save/load/
next_seq/root`，老调用方（base.py 等）不用改。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from agent_stack.contracts import HandoffPackage
from agent_stack.runtime.paths import life_dir as _life_dir
from agent_stack.contracts import serde as SERDE
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.state import fsync_dir

#: 记录类型标记（第九批 serde 逐面迁移）：新写带 ``_record_type``，
#: 旧包无标记兼容读但同样过校验。load 的既有契约不变（读不到/
#: 损坏返回 None 不抛）——校验失败同样返回 None：坏包绝不喂给
#: 下一个 agent（fail-closed），只是不把恢复路径崩掉。
HANDOFF_RECORD = "handoff.v1"

SERDE.register_record(HANDOFF_RECORD, SERDE.field_validator(
    str_fields=("task_id", "role", "topic", "workstream", "created_at",
                "reason", "goal", "next_step"),
    int_fields=("seq", "tokens_used", "window"),
    list_fields=("constraints", "done", "pending", "key_files",
                 "verify_commands", "decisions", "failed_attempts",
                 "external_deps", "forbidden", "evidence")))


def root() -> Path:
    """交接包目录。可用 `AGENT_STACK_HANDOFF_DIR` 覆盖（测试注入用）。"""
    return Path(os.environ.get("AGENT_STACK_HANDOFF_DIR")
                or (_life_dir() / "handoffs"))


def _safe_task(task_id: str) -> str:
    """task_id 进文件名，必须过掉路径分隔符——否则 `../` 能写到别处。"""
    return "".join(c if c.isalnum() or c in "-_." else "_"
                   for c in (task_id or "unknown"))


def _files(d: Path, safe: str) -> list[tuple[int, Path]]:
    """列出**属于这个 task_id** 的交接包，按 seq 升序：`[(seq, path)…]`。

    为什么不能直接 `glob(f"{safe}-*.json")`（原来就是这么写的）：
    id 之间是**前缀关系**就会互相看见。真实命名里这事会发生——
    `flow/workstream.py` 用 `f"{topic}-{ws.id}"`，`flow/assembly.py` 用
    `f"{topic}-assembly"`；于是 `alpha-p1` 的 glob 命中
    `alpha-p1-extra-07.json`。后果是 `next_seq` 多算（新包从 08 起，
    看起来像"这个任务已经交接过 7 次"），更糟的是 `load` 返回**别人的**
    交接包——新 agent 照着另一条工作流的"未完成/下一步"干活，
    而整条链路没有任何一处报错。

    所以按 `<safe>-<纯数字>.json` 精确匹配，并把 seq 当**整数**排序
    （字典序在 99→100 处会翻车）。
    """
    if not d.exists():
        return []
    pat = re.compile(rf"{re.escape(safe)}-(\d+)\.json\Z")
    out = [(int(m.group(1)), p)
           for p in d.iterdir() if (m := pat.match(p.name))]
    out.sort(key=lambda x: x[0])
    return out


@contextmanager
def _task_lock(d: Path, safe: str):
    """task 粒度跨进程锁：seq 分配与落盘必须在同一临界区。

    旧形状是调用方先 `next_seq()` 再 `save()`，两个并发交接拿到同一
    seq 后互相覆盖——"不覆盖历史"只在单线程下成立。锁文件按 task
    分开，不同 task 的交接互不阻塞。
    """
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f".{safe}.lock", "a+", encoding="utf-8") as fh:
        FILELOCK.lock(fh)
        try:
            yield
        finally:
            FILELOCK.unlock(fh)


def _replace(p: Path, text: str) -> None:
    """唯一 tmp → fsync → `os.replace` → 目录刷盘。

    JSON 与 `.md` 各用各的唯一 tmp（旧实现共用 `<stem>.tmp`，并发
    或中途失败会让 .json/.md 错配）；fsync 保证掉电后要么旧版
    要么新版，不留半截文件冒充交接包。
    """
    fd, tmp = tempfile.mkstemp(dir=str(p.parent),
                               prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    fsync_dir(p.parent)


def save(pkg: HandoffPackage, base: Path | None = None) -> Path:
    """落盘。文件名带 seq，**不覆盖历史**——交接链要能往回看。

    seq 在 task 锁内分配：`pkg.seq<=0` 时取下一个空位；调用方预先
    填的 seq 若已被占用（并发交接先落了盘），顺延到下一个空位并
    回写 `pkg.seq`，绝不覆盖已有交接包。调用方若在 save 后还要用
    seq（记 journal 等），以 `pkg.seq` 为准，不要用 save 前的旧值。

    同时写一份 `.md` 可读版：人排查时不用解析 JSON。两份都走
    唯一 tmp + fsync + replace，避免读者看到半个文件。
    """
    d = base or root()
    safe = _safe_task(pkg.task_id)
    with _task_lock(d, safe):
        taken = {n for n, _ in _files(d, safe)}
        seq = int(pkg.seq or 0)
        if seq <= 0 or seq in taken:
            seq = (max(taken) + 1) if taken else 1
            # HandoffPackage 是 frozen dataclass：分配结果回写走
            # object.__setattr__，调用方以 save 后的 pkg.seq 为准。
            object.__setattr__(pkg, "seq", seq)
        stem = f"{safe}-{seq:02d}"
        p = d / f"{stem}.json"
        # seq 分配在锁内、打标记校验在落盘前：校验不过不写半截包，
        # 也不占 seq（文件没落盘，下一份仍可用这个号）。
        stamped = SERDE.stamp_record(HANDOFF_RECORD, pkg.to_dict(),
                                     where=str(p))
        _replace(p, json.dumps(stamped, ensure_ascii=False, indent=1))
        _replace(d / f"{stem}.md", pkg.render())
        return p


def load(task_id: str, seq: int = 0, base: Path | None = None) -> HandoffPackage | None:
    """读回一个交接包。`seq=0` 表示"取最新的一份"。

    读不到（不存在/损坏/不是 dict）返回 None，不抛——调用方（外部 API、
    恢复流程）拿到 None 会给出"没有交接包"的明确回复，比崩溃好。
    `seq=0`（取最新）时最新一份损坏会逐级回退上一份可读的，并在
    返回包的 evidence 里明示回退了哪一 seq。

    **给了明确 seq 却没有那一份时返回 None，绝不兜到"最新的一份"**：
    兜过去的结果是——新 agent 读到**另一个 seq** 的交接包，里面的
    "未完成/下一步/失败尝试"全是旧的，它会照着做，而没有任何一处报错。
    "取最新"只能是 `seq=0` 这一个显式意图。
    """
    d = base or root()
    files = _files(d, _safe_task(task_id))
    if seq:
        # 明确点名 seq：只读那一份，损坏/缺失返回 None，不兜底。
        candidates = [(n, f) for n, f in files if n == int(seq)]
    else:
        # "取最新"：最新一份损坏时逐级回退到上一份可读的，并在
        # evidence 里明示回退——旧实现直接返回 None，等于把整条
        # 交接链因为最后一环坏了就全丢掉，恢复流程无从下手。
        candidates = list(reversed(files))
    newest = files[-1][0] if files else 0
    for n, p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（损坏份跳过回退上一 seq，evidence 明示）
            continue
        if not isinstance(data, dict):
            continue
        try:
            SERDE.check_record(HANDOFF_RECORD, data, where=str(p))
        except SERDE.SerdeError:  # noqa: swallow（类型漂移/标记串文件算损坏份：显式 seq 回 None，取最新则回退上一份，绝不喂坏包）
            continue
        pkg = HandoffPackage.from_dict(data)
        if not seq and n != newest:
            note = (f"handoff 回退：最新 seq={newest} 损坏或不可读，"
                    f"已回退到 seq={n}（内容可能不是最新状态）")
            if isinstance(pkg.evidence, list):
                pkg.evidence.append(note)
            else:
                object.__setattr__(pkg, "evidence", [note])
        return pkg
    return None


def next_seq(task_id: str, base: Path | None = None) -> int:
    """下一个 seq。第一次交接是 1（0 留给"还没有任何交接包"）。

    注意这只是**预览**：并发交接时两个调用方可能拿到同一个值，
    真正的分配在 `save()` 的 task 锁内完成（被占用则顺延并回写
    `pkg.seq`）。需要唯一 seq 的调用方应以 save 后的 `pkg.seq` 为准。
    """
    files = _files(base or root(), _safe_task(task_id))
    return (files[-1][0] + 1) if files else 1


__all__ = ["root", "save", "load", "next_seq"]
