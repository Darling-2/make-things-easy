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
from pathlib import Path

from agent_stack.contracts import HandoffPackage
from agent_stack.contracts import serde as SERDE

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
                or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                    / "life" / "handoffs"))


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


def _replace(p: Path, text: str) -> None:
    """先写 `.tmp` 再 `os.replace`。JSON 与 `.md` 用同一纪律——
    否则人在排障时读到半个 `.md`，比读到半个 JSON 更误导。"""
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def save(pkg: HandoffPackage, base: Path | None = None) -> Path:
    """落盘。文件名带 seq，**不覆盖历史**——交接链要能往回看。

    同时写一份 `.md` 可读版：人排查时不用解析 JSON。先写 `.tmp` 再
    `os.replace`，避免读者看到半个文件。
    """
    d = base or root()
    d.mkdir(parents=True, exist_ok=True)
    stem = f"{_safe_task(pkg.task_id)}-{pkg.seq:02d}"
    p = d / f"{stem}.json"
    stamped = SERDE.stamp_record(HANDOFF_RECORD, pkg.to_dict(),
                                 where=str(p))
    _replace(p, json.dumps(stamped, ensure_ascii=False, indent=1))
    _replace(d / f"{stem}.md", pkg.render())
    return p


def load(task_id: str, seq: int = 0, base: Path | None = None) -> HandoffPackage | None:
    """读回一个交接包。`seq=0` 表示"取最新的一份"。

    读不到（不存在/损坏/不是 dict）返回 None，不抛——调用方（外部 API、
    恢复流程）拿到 None 会给出"没有交接包"的明确回复，比崩溃好。

    **给了明确 seq 却没有那一份时返回 None，绝不兜到"最新的一份"**：
    兜过去的结果是——新 agent 读到**另一个 seq** 的交接包，里面的
    "未完成/下一步/失败尝试"全是旧的，它会照着做，而没有任何一处报错。
    "取最新"只能是 `seq=0` 这一个显式意图。
    """
    d = base or root()
    files = _files(d, _safe_task(task_id))
    if seq:
        p = next((f for n, f in files if n == int(seq)), None)
    else:
        p = files[-1][1] if files else None
    if p is None:
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        SERDE.check_record(HANDOFF_RECORD, data, where=str(p))
    except SERDE.SerdeError:
        return None  # 类型漂移/标记串文件：当没有包，不喂坏包
    return HandoffPackage.from_dict(data)


def next_seq(task_id: str, base: Path | None = None) -> int:
    """下一个 seq。第一次交接是 1（0 留给"还没有任何交接包"）。"""
    files = _files(base or root(), _safe_task(task_id))
    return (files[-1][0] + 1) if files else 1


__all__ = ["root", "save", "load", "next_seq"]
