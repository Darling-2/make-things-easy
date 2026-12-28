"""F3 统一事件信封（低风险版：双写 + 投影读）。

为什么需要
----------
事件账本 `events.jsonl` 的行形状是"谁写谁定"：topic 级写 `{"ts", "event",
...自由字段}`，unit 级写 `{"ts", "event", "to"/"phase"/"action"…}`——字段名
不统一、没有序号、没有被机器可核对的版本号。消费方（看板、巡检、外部
投影）只能靠猜键名读账。F3 的目标是给事件一个**统一信封**，同时不打断
已有的账本与写入者。

低风险边界（本版只做三件事）
----------------------------
1. **双写**：legacy `events.jsonl` 照旧原样追加；在同一个 append 点，把同一条
   事件以统一信封再追加到同目录 `events.envelope.jsonl`（sidecar）。
   信封写失败**永不**影响 legacy 账本——`store` 侧用 try/except 兜住并
   stderr 留痕（见 `store/topic.py::append_event` / `store/quad.py::append_event`）。
2. **投影读**：`read_events(events_path, ...)` 优先读信封 sidecar；没有 sidecar
   （旧目录 / 旧版本写的 / 双写没跑过）就回退读 legacy 行并 normalize：
   缺的字段填 `None`、`partial: true`、`seq` 按文件行序 1..N 补。
   读侧只读，不改写任何账本。
3. **可核对**：`diagnose(events_path)` 报 legacy 行数 / 信封行数 / 落后条数 /
   seq 连续性，供巡检与看板判断 sidecar 是否跟得上。

信封字段（schema_version=1）
---------------------------
`schema_version`（恒 1）/ `seq`（文件内单调 1..N）/ `ts` / `topic` / `unit` /
`kind`（旧行的 `event` 或 `kind`）/ `actor`（旧行 `actor` 或 `by`）/ `from` / `to` /
`refs` / `outcome` / `reason_code` / `payload`（旧行其余自由字段原样进这里）/
`partial`（仅旧行归一化时可能为 true：缺 kind 或缺 ts）。

不改 `contracts/**` 与 store 的读写 API 形状；本模块住在 `store/`（store 秩 1，
只允许依赖 contracts/ports，所以不能放 ops——store 不能反向 import ops），
唯一内部依赖是 ports.filelock。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK

SCHEMA_VERSION = 1

#: 同目录 sidecar 文件名（与 legacy events.jsonl 并列）。
ENVELOPE_FILENAME = "events.envelope.jsonl"

#: 信封顶层字段（顺序即写出顺序；消费方按这组键读）。
ENVELOPE_FIELDS = (
    "schema_version", "seq", "ts", "topic", "unit", "kind", "actor",
    "from", "to", "refs", "outcome", "reason_code", "payload",
)

#: 直接映射进信封的 legacy 键（其余进 payload）。
_MAPPED_KEYS = frozenset({
    "ts", "event", "kind", "actor", "by", "from", "to", "refs",
    "outcome", "reason_code", "topic", "unit",
})


def envelope_path(events_path) -> Path:
    """legacy `events.jsonl` → 同目录 `events.envelope.jsonl`。"""
    return Path(events_path).with_name(ENVELOPE_FILENAME)


def build_envelope(row: dict, *, seq: int | None = None,
                   topic: str | None = None,
                   unit: str | None = None) -> dict:
    """把一条 legacy 事件行归一化成统一信封。

    - `kind` 取旧行 `kind` 或 `event`；都没有 → `None` 且 `partial: true`。
    - `actor` 取旧行 `actor` 或 `by`。
    - `topic`/`unit` 由调用方给（写入点知道自己在哪个 topic/unit）；不给时
      退回旧行里的同名键（可能没有）。
    - 其余自由字段原样进 `payload`（含 `phase`/`action`/`why`/`to` 之外的
      一切业务字段；`to`/`from` 等已映射的不重复放进 payload）。
    - `refs` 只在旧行给的是 list/dict 时保留，其余置 `None`（避免把散文当引用）。
    """
    row = row if isinstance(row, dict) else {}
    kind = row.get("kind") if row.get("kind") not in (None, "") else row.get("event")
    refs = row.get("refs")
    if not isinstance(refs, (list, dict)):
        refs = None
    payload = {k: v for k, v in row.items() if k not in _MAPPED_KEYS}
    env = {
        "schema_version": SCHEMA_VERSION,
        "seq": int(seq) if isinstance(seq, int) else seq,
        "ts": row.get("ts"),
        "topic": topic if topic is not None else row.get("topic"),
        "unit": unit if unit is not None else row.get("unit"),
        "kind": kind,
        "actor": row.get("actor") or row.get("by"),
        "from": row.get("from"),
        "to": row.get("to"),
        "refs": refs,
        "outcome": row.get("outcome"),
        "reason_code": row.get("reason_code"),
        "payload": payload,
    }
    env["partial"] = not (env["kind"] not in (None, "") and env["ts"])
    return env


def _next_seq_text(data: str) -> int:
    """从 sidecar 现有全文推下一条 seq：读最后一条有效行的 seq + 1；
    读不出则按行数 + 1。

    只追加，所以"最后一条"就是当前最大 seq（除非文件被外部截断/写坏，
    这时退回数行数，保证不倒退也不重复成 0）。
    """
    lines = [ln for ln in data.splitlines() if ln.strip()]
    if not lines:
        return 1
    next_seq = len(lines) + 1
    try:
        n = int(json.loads(lines[-1]).get("seq"))
    except (ValueError, TypeError, AttributeError):
        n = 0
    if n > 0:
        next_seq = n + 1
    return next_seq


def _next_seq(path: Path) -> int:
    try:
        data = path.read_text(encoding="utf-8")
    except OSError:
        return 1
    return _next_seq_text(data)


def dual_write(events_path, legacy_row: dict, *, topic=None,
               unit=None) -> dict:
    """在 legacy 写入成功之后，把同一条事件以统一信封追加到 sidecar。

    返回写出的信封。**这里不吞异常**：IO 错误抛给调用方（store 的
    append_event 用 try/except 兜住并 stderr 留痕），这样双写失败可以在
    调用方统一决定"不影响 legacy 写入"。

    必须用**同一个** `a+` 句柄回读已有内容再算 seq：Windows 的 msvcrt
    字节区间锁是强制的，持锁期间另开句柄读第 0 字节会被 PermissionError
    拒绝（旧写法 `_next_seq(env_path)` 把它当空文件，Windows 上每条 seq
    都变 1）；POSIX flock 是建议锁，掩盖了这个差异。
    """
    env_path = envelope_path(events_path)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    with open(env_path, "a+", encoding="utf-8") as f:
        FILELOCK.lock(f)
        try:
            f.seek(0)
            seq = _next_seq_text(f.read())
            env = build_envelope(legacy_row, seq=seq, topic=topic, unit=unit)
            f.write(json.dumps(env, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        finally:
            FILELOCK.unlock(f)
    return env


def _load_jsonl(path: Path) -> tuple[list[dict], int]:
    """读 jsonl；坏行（非 JSON / 非对象）跳过并计数，不抛。"""
    rows: list[dict] = []
    bad = 0
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return rows, bad
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            bad += 1
    return rows, bad


def read_legacy(events_path, *, topic=None, unit=None) -> list[dict]:
    """按 legacy `events.jsonl` 行序归一化成信封（缺字段 → partial=True）。"""
    rows, _bad = _load_jsonl(Path(events_path))
    return [build_envelope(r, seq=i, topic=topic, unit=unit)
            for i, r in enumerate(rows, 1)]


def read_events(events_path, *, topic=None,
                unit=None) -> dict:
    """投影读：返回一个读结果 dict（只读）。

    ```
    {"schema_version": 1, "source": "envelope"|"legacy"|"missing",
     "events": [信封...], "count": N, "partial": bool, "malformed_lines": n}
    ```

    - 有 sidecar `events.envelope.jsonl` 就读它（source="envelope"）；信封缺 seq
      时按行序补，旧版/残缺行照 `build_envelope` 补齐并标 partial。
    - 没有 sidecar → 回退 legacy 行归一化（source="legacy"，绝大多数旧行会
      `partial: true`，因为旧行里没有 actor/outcome 等字段）。
    - 两者都没有 → source="missing"，events=[]（读不到不是报错，是空投影）。
    """
    events_path = Path(events_path)
    env_path = envelope_path(events_path)
    if env_path.exists():
        rows, bad = _load_jsonl(env_path)
        events: list[dict] = []
        for i, r in enumerate(rows, 1):
            if r.get("schema_version") == SCHEMA_VERSION and \
                    isinstance(r.get("seq"), int):
                # 已是完整信封：仍按当前入参补 topic/unit（不改写原值）
                out = dict(r)
                if topic is not None and out.get("topic") is None:
                    out["topic"] = topic
                if unit is not None and out.get("unit") is None:
                    out["unit"] = unit
                out.setdefault("partial", False)
                events.append(out)
            else:
                events.append(build_envelope(r, seq=i, topic=topic, unit=unit))
        return {
            "schema_version": SCHEMA_VERSION,
            "source": "envelope",
            "events": events,
            "count": len(events),
            "partial": any(bool(e.get("partial")) for e in events),
            "malformed_lines": bad,
        }
    if events_path.exists():
        rows, bad = _load_jsonl(events_path)
        events = [build_envelope(r, seq=i, topic=topic, unit=unit)
                  for i, r in enumerate(rows, 1)]
        return {
            "schema_version": SCHEMA_VERSION,
            "source": "legacy",
            "events": events,
            "count": len(events),
            "partial": True,  # 旧行归一化产物：整份投影视为部分（缺字段语义）
            "malformed_lines": bad,
        }
    return {
        "schema_version": SCHEMA_VERSION, "source": "missing",
        "events": [], "count": 0, "partial": True, "malformed_lines": 0,
    }


def diagnose(events_path) -> dict:
    """核对 sidecar 是否跟得上 legacy（巡检/看板用，只读）。

    ```
    {"legacy_lines": n, "envelope_lines": m, "envelope_exists": bool,
     "lag": n - m, "in_sync": bool, "seq_ok": bool}
    ```
    `seq_ok`：信封 seq 严格等于 1..m 的连续序列（无重复/无破洞）。
    """
    events_path = Path(events_path)
    legacy, _ = _load_jsonl(events_path)
    env_path = envelope_path(events_path)
    exists = env_path.exists()
    env_rows, _ = _load_jsonl(env_path) if exists else ([], 0)
    seqs = [r.get("seq") for r in env_rows]
    seq_ok = bool(env_rows) and seqs == list(range(1, len(env_rows) + 1))
    if not env_rows:
        seq_ok = len(legacy) == 0  # 空账本无信封也算自洽
    n, m = len(legacy), len(env_rows)
    return {
        "legacy_lines": n,
        "envelope_lines": m,
        "envelope_exists": exists,
        "lag": n - m,
        "in_sync": exists and n == m and seq_ok,
        "seq_ok": seq_ok,
    }


__all__ = [
    "SCHEMA_VERSION", "ENVELOPE_FILENAME", "ENVELOPE_FIELDS",
    "envelope_path", "build_envelope", "dual_write", "read_legacy",
    "read_events", "diagnose",
]