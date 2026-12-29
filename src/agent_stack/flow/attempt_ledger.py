"""Attempt ledger：策略校准的数据面，不是新闸门。

事件账回答“发生了什么”，attempt ledger 回答“哪种工作方式在什么任务上
以什么成本成功”。记录 append-only、字段有界；写失败不阻断交付，但返回
False 供调用方留痕。checker confidence 在此只记录，不拦截。

每行带身份与时间：`attempt_id`（调用方给或生成 uuid）、
`idempotency_key`（缺省 = attempt_id；同 key 重复 append 不双计，
重试/重放不会把校准样本灌水）、`ts_utc`（ISO 带时区，记账时刻 =
attempt 结束时刻；调用方有真实开始时刻可给 `started_ts_utc`）。
旧行没有这些字段：读取时标注 `_legacy_missing`，不伪造时间/身份，
且同 key 的历史重复行在读取时去重（保留首行）。

Fencing：行带 `epoch`（Unit 的恢复代际，恢复/返工路径递增）。
`attempts-fence.json` 是每 Unit 已见最高 epoch 的注册表，与账本
同一把锁：append 带 epoch 且低于注册表 → 旧 attempt 复活写入，
拒绝落账并返回 (False, {"fenced": True, ...})，调用方据此落
事件。`fence_epoch()` 供编排层在观察到 Unit epoch 前进时主动
推进注册表（新 attempt 还没写账，旧 attempt 也先被 fence）。
无 epoch 的旧调用方不参与 fencing（兼容），但也不推进注册表。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "attempt_ledger_v1"
_FIELDS = (
    "ts",
    "arm", "unit_id", "parent_id", "task_id", "kind", "phase", "gate",
    "model", "model_family", "difficulty", "fresh_session", "shape",
    "execution_mode", "calls", "tokens_in", "tokens_out", "wall_s",
    "tool_calls", "verify_ok", "verdict", "confidence",
    "evidence_coverage", "defect_fingerprint", "adopted", "rework",
    "budget_share", "degradation", "outcome",
    # 预测 vs 实际对账行（record_kind=reconciliation）：与普通
    # attempt 行同账本、字段有界标量，汇总时排除防双计。
    "record_kind", "epoch", "candidate_hash", "children_count",
    "predicted_net", "predicted_score", "predicted_tokens",
    "predicted_calls", "actual_tokens", "rework_rounds",
    "tokens_per_success", "estimate_ratio",
    "predicted_evidence_coverage", "verify_tier",
    "candidate_margin", "runner_up_score", "candidate_regret",
    "regret_close_call", "runner_evidence_coverage",
    "runner_evidence_advantage",
)


def _bounded(value):
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, float):
        # NaN/Infinity 不是合法 JSON 数：写进去账本就成了只有
        # Python 能读的方言，校准统计也会被 NaN 污染。未知写 None。
        return value if math.isfinite(value) else None
    if isinstance(value, (int, bool)) or value is None:
        return value
    return str(value)[:500]


_EXTRA_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ledger_lines(path: Path) -> list[str]:
    """全部代（旧→新）的行。轮转后旧样本仍在 `.1`…`.N`，
    幂等判定与校准读取都必须跨代合并，否则轮转一次就双计/丢样本。
    """
    from agent_stack.ops import ledger_rotate as ROT
    lines: list[str] = []
    for gen in ROT.generations(path):
        try:
            lines.extend(gen.read_text(encoding="utf-8").splitlines())
        except OSError:  # noqa: swallow（某一代读不了跳过该代，其余照常）
            continue
    return lines


# 进程内缓存：append 是高频路径，每次全量重读账本（幂等键）与
# fence 注册表在 Windows 文件系统上累积成超时。缓存按文件 stat
# 签名（路径+mtime_ns+size）失效——外部进程改文件签名必变，下次
# 读自动重载；本进程 append 写完后增量更新缓存，不重读。
_CACHE_LOCK = threading.Lock()
_KEYS_CACHE: dict[str, tuple[tuple, dict[str, dict]]] = {}
_FENCE_CACHE: dict[str, tuple[tuple | None, dict[str, int]]] = {}
# 账内每 Unit 已见最高 epoch（注册表丢失时的兜底判定），与幂等键
# 缓存同签名失效，避免每次 append 线性扫全部历史行。
_EPOCH_CACHE: dict[str, tuple[tuple, dict[str, int]]] = {}


def _stat_sig(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:  # noqa: swallow（文件不存在签名为 None，缓存按空处理）
        return None
    return (st.st_mtime_ns, st.st_size)


def _ledger_sig(path: Path) -> tuple:
    from agent_stack.ops import ledger_rotate as ROT
    return tuple((str(gen), _stat_sig(gen)) for gen in ROT.generations(path))


def _existing_keys(path: Path) -> dict[str, dict]:
    """账里已有的幂等键 → 首行。坏行跳过（与 read_attempts 同口径）。"""
    sig = _ledger_sig(path)
    with _CACHE_LOCK:
        hit = _KEYS_CACHE.get(str(path))
        if hit is not None and hit[0] == sig:
            return hit[1]
    out: dict[str, dict] = {}
    epochs: dict[str, int] = {}
    for line in _ledger_lines(path):
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行解析不了就不占幂等键，其余行照常去重）
            continue
        if not isinstance(row, dict):
            continue
        for key in (row.get("idempotency_key"), row.get("attempt_id")):
            if key and str(key) not in out:
                out[str(key)] = row
        unit = str(row.get("unit_id") or "")
        epoch = _epoch_of(row)
        if unit and epoch is not None:
            epochs[unit] = max(epochs.get(unit, -1), epoch)
    with _CACHE_LOCK:
        _KEYS_CACHE[str(path)] = (sig, out)
        _EPOCH_CACHE[str(path)] = (sig, epochs)
    return out


def _seen_epoch(path: Path, unit_id: str) -> int:
    """账内该 Unit 已见最高 epoch（无记录 -1），走缓存。"""
    _existing_keys(path)  # 确保两份缓存同签名
    with _CACHE_LOCK:
        hit = _EPOCH_CACHE.get(str(path))
        return hit[1].get(unit_id, -1) if hit else -1


def _fence_path(topic: Path) -> Path:
    return topic / "attempts-fence.json"


def _read_fences(topic: Path) -> dict[str, int]:
    path = _fence_path(topic)
    sig = _stat_sig(path)
    with _CACHE_LOCK:
        hit = _FENCE_CACHE.get(str(path))
        if hit is not None and hit[0] == sig:
            return dict(hit[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（注册表读不了按空处理，append 仍有账内最高 epoch 兜底判定）
        data = {}
    out: dict[str, int] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            try:
                out[str(key)] = int(value)
            except (TypeError, ValueError):  # noqa: swallow（坏条目跳过，其余 fence 照常）
                continue
    with _CACHE_LOCK:
        _FENCE_CACHE[str(path)] = (sig, dict(out))
    return out


def _write_fences(topic: Path, fences: dict[str, int]) -> None:
    path = _fence_path(topic)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(fences, ensure_ascii=False, sort_keys=True))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    with _CACHE_LOCK:
        _FENCE_CACHE[str(path)] = (_stat_sig(path), dict(fences))


def _epoch_of(row: dict) -> int | None:
    value = row.get("epoch")
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def fence_epoch(topic_dir: Path | str, unit_id: str, epoch: int) -> int:
    """把 Unit 的 fence 推进到 epoch（只进不退），返回当前 fence。

    编排层在加载到 Unit 新 epoch（恢复/返工已递增）时调用：
    此后旧 epoch 的 attempt 写入一律被拒，哪怕新 attempt 还
    没产生第一行账。写失败返回 -1，调用方留痕（不伪造已 fence）。
    """
    try:
        topic = Path(topic_dir)
        topic.mkdir(parents=True, exist_ok=True)
        lock = topic / "attempts.jsonl.lock"
        from agent_stack.ports import filelock as FILELOCK
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                fences = _read_fences(topic)
                current = fences.get(str(unit_id), -1)
                if int(epoch) > current:
                    fences[str(unit_id)] = int(epoch)
                    _write_fences(topic, fences)
                    return int(epoch)
                return current
            finally:
                FILELOCK.unlock(lock_fh)
    except (OSError, TypeError, ValueError):  # noqa: swallow（fence 写失败返回 -1 明示，不阻断编排）
        return -1


def current_fence(topic_dir: Path | str, unit_id: str) -> int:
    """Unit 当前 fence epoch（无记录 -1）。"""
    return _read_fences(Path(topic_dir)).get(str(unit_id), -1)


def _build_attempt_clean(row: dict) -> dict:
    """按白名单+未知标量有界保留构造落账行，并补时间戳/ID/spec 哈希。"""
    clean = {k: _bounded(row.get(k)) for k in _FIELDS if k in row}
    # 未知标量字段有界保留：新校准维度先落账、后接消费者，
    # 不能因为白名单没更新就静默丢数据。spec 只存哈希（见下），
    # schema/spec_sha256 是账本自己的键，不许调用方冒充。
    extra = 0
    for key, value in row.items():
        if extra >= 16:
            break
        if key in _FIELDS or key in ("spec", "schema", "spec_sha256"):
            continue
        if not isinstance(key, str) or not _EXTRA_KEY.match(key):
            continue
        if isinstance(value, (dict, list, tuple, set)):
            continue
        clean[key] = _bounded(value)
        extra += 1
    # 时间戳是校准做"调阈前/后"窗口对比的前提；旧行没有 ts
    # 按基线处理，不伪造。
    clean.setdefault("ts", int(time.time()))
    clean["schema"] = SCHEMA
    attempt_id = str(row.get("attempt_id") or uuid.uuid4())
    clean["attempt_id"] = attempt_id[:200]
    clean["idempotency_key"] = str(
        row.get("idempotency_key") or attempt_id)[:200]
    clean["ts_utc"] = str(row.get("ts_utc") or _now_utc())[:64]
    if row.get("started_ts_utc"):
        clean["started_ts_utc"] = str(row["started_ts_utc"])[:64]
    spec = row.get("spec")
    if spec is not None:
        material = json.dumps(spec, ensure_ascii=False, sort_keys=True,
                              default=str)
        clean["spec_sha256"] = hashlib.sha256(material.encode()).hexdigest()
    return clean


def _attempt_fence_decision(topic: Path, path: Path, epoch,
                           unit_id: str, clean: dict):
    """epoch fence 检查：旧 epoch 拒绝；更新的 epoch 推进注册表。

    返回拒绝三元组 `(False, payload)`；无需拒绝时返回 None（含已推进
    fence 的副作用）。
    """
    if epoch is None or not unit_id:
        return None
    fences = _read_fences(topic)
    # 注册表之外再看账内已见最高 epoch：注册表丢了
    # （删文件/旧部署）时账本身仍能 fence 旧写入。
    seen = max(fences.get(unit_id, -1),
               _seen_epoch(path, unit_id))
    if epoch < seen:
        return False, {
            "fenced": True, "unit_id": unit_id,
            "epoch": epoch, "current_epoch": seen,
            "attempt_id": clean["attempt_id"]}
    if epoch > fences.get(unit_id, -1):
        fences[unit_id] = epoch
        _write_fences(topic, fences)
    return None


def _write_attempt_line(path: Path, clean: dict) -> None:
    """追加一行 JSON 并 flush+fsync，保证落盘。"""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(clean, ensure_ascii=False,
                            sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _cache_attempt(path: Path, clean: dict, unit_id: str) -> None:
    """写后增量更新进程内 key/epoch 缓存（签名取写后 stat）。"""
    sig = _ledger_sig(path)
    with _CACHE_LOCK:
        keys = _KEYS_CACHE.get(str(path), (sig, {}))[1]
        keys.setdefault(clean["idempotency_key"], clean)
        keys.setdefault(clean["attempt_id"], clean)
        _KEYS_CACHE[str(path)] = (sig, keys)
        epochs = _EPOCH_CACHE.get(str(path), (sig, {}))[1]
        row_epoch = _epoch_of(clean)
        if unit_id and row_epoch is not None:
            epochs[unit_id] = max(
                epochs.get(unit_id, -1), row_epoch)
        _EPOCH_CACHE[str(path)] = (sig, epochs)


def append_attempt_record(topic_dir: Path | str,
                          row: dict) -> tuple[bool, dict]:
    """append 一条 attempt，返回 (是否落账, 账面行)。

    幂等：row 带 `idempotency_key`（或 `attempt_id`）且账里已有同键
    时不重复写，返回 (True, 已有行)——重试调用方拿到的是同一条
    事实，校准样本不双计。写失败返回 (False, {})，不阻断交付。
    """
    try:
        topic = Path(topic_dir)
        topic.mkdir(parents=True, exist_ok=True)
        clean = _build_attempt_clean(row)
        path = topic / "attempts.jsonl"
        from agent_stack.ports import filelock as FILELOCK
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                # 轮转与 append 同临界区：超过上限先 rename 旧代，
                # 新行写进新文件，正在写的行不丢（见 ops.ledger_rotate）。
                from agent_stack.ops import ledger_rotate as ROT
                ROT.rotate_if_big(path, already_locked=True)
                existing = _existing_keys(path)
                hit = (existing.get(clean["idempotency_key"])
                       or existing.get(clean["attempt_id"]))
                if hit is not None:
                    return True, hit
                epoch = _epoch_of(row)
                unit_id = str(row.get("unit_id") or "")
                rejection = _attempt_fence_decision(
                    topic, path, epoch, unit_id, clean)
                if rejection is not None:
                    return rejection
                _write_attempt_line(path, clean)
                # 增量更新进程内缓存：下次 append 不重读全账。
                # 签名取写后 stat，外部进程再改文件签名必变自动失效。
                _cache_attempt(path, clean, unit_id)
            finally:
                FILELOCK.unlock(lock_fh)
        return True, clean
    except OSError:  # noqa: swallow（账本是观测面，写失败返回 False 不阻断交付）
        return False, {}


def append_attempt(topic_dir: Path | str, row: dict) -> bool:
    ok, _record = append_attempt_record(topic_dir, row)
    return ok


def append_reconciliation(topic_dir: Path | str, row: dict) -> bool:
    """对账行防重复：同 unit_id+epoch 只记一行（终态/F1 重入幂等）。

    检查与追加在同一文件锁内完成，避免并发双记。返回 True=已记
    （含此前已记），False=写失败。
    """
    try:
        topic = Path(topic_dir)
        topic.mkdir(parents=True, exist_ok=True)
        path = topic / "attempts.jsonl"
        from agent_stack.ports import filelock as FILELOCK
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                # 跨代查对账行：轮转后旧代里的对账行仍算已记，
                # 否则轮转一次同 unit+epoch 就双记（与 attempt 幂等同口径）。
                lines = _ledger_lines(path)
                for line in lines:
                    try:
                        old = json.loads(line)
                    except ValueError:  # noqa: swallow（坏行跳过继续查其余对账行，防重复不因坏行失效）
                        continue
                    if (isinstance(old, dict)
                            and old.get("record_kind") == "reconciliation"
                            and str(old.get("unit_id") or "")
                            == str(row.get("unit_id") or "")
                            and int(old.get("epoch") or 0)
                            == int(row.get("epoch") or 0)):
                        return True
                clean = {k: _bounded(row.get(k)) for k in _FIELDS
                         if k in row}
                clean.setdefault("ts", int(time.time()))
                clean["schema"] = SCHEMA
                clean["record_kind"] = "reconciliation"
                # 身份/时间与 attempt 行同口径：确定性幂等键 =
                # unit+epoch（对账的天然唯一键），读取去重与
                # _legacy_missing 判定不再把新对账行误标旧行。
                key = (f"reconciliation:{row.get('unit_id') or ''}"
                       f":{int(row.get('epoch') or 0)}")
                clean["attempt_id"] = key[:200]
                clean["idempotency_key"] = key[:200]
                clean["ts_utc"] = str(row.get("ts_utc") or _now_utc())[:64]
                # 轮转与 append 同临界区（与 append_attempt_record 同口径）。
                from agent_stack.ops import ledger_rotate as ROT
                ROT.rotate_if_big(path, already_locked=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(clean, ensure_ascii=False,
                                        sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                FILELOCK.unlock(lock_fh)
        return True
    except OSError:  # noqa: swallow（账本观测面，写失败返回 False）
        return False


def read_attempts(topic_dir: Path | str) -> list[dict]:
    path = Path(topic_dir) / "attempts.jsonl"
    lines = _ledger_lines(path)  # 跨代合并（旧→新），轮转不丢校准样本
    rows = []
    seen: set[str] = set()
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行跳过，保留其余 attempt 供校准）
            continue
        if not isinstance(row, dict):
            continue
        # 历史重复行（幂等键上线前重试双写）读取时去重，保留首行，
        # 校准样本不因旧账重复而灌水。无键旧行无法判定重复，原样保留。
        keys = {str(row[k]) for k in ("idempotency_key", "attempt_id")
                if row.get(k)}
        if keys & seen:
            continue
        seen |= keys
        missing = [k for k in ("ts_utc", "attempt_id") if not row.get(k)]
        if missing:
            # 旧行缺时间/身份：标注缺失，绝不伪造（OTel 导出据此写 null）。
            row = {**row, "_legacy_missing": missing}
        rows.append(row)
    return rows


def summarize(rows: list[dict]) -> dict:
    """按 arm/gate 汇总成功率、成本与 checker 置信分桶。"""
    groups: dict[str, dict] = {}
    buckets: dict[str, dict] = {}
    for row in rows or []:
        if row.get("record_kind") == "reconciliation":
            continue  # 对账行是汇总行，计入会与 attempt 行双计
        key = str(row.get("arm") or row.get("gate") or "unknown")
        g = groups.setdefault(key, {"n": 0, "success": 0, "tokens": 0,
                                    "wall_s": 0.0, "rework": 0})
        g["n"] += 1
        success = bool(row.get("verify_ok")) or str(
            row.get("verdict") or "").lower() in {"pass", "accept"}
        g["success"] += int(success)
        g["tokens"] += int(row.get("tokens_in") or 0) + int(
            row.get("tokens_out") or 0)
        g["wall_s"] += float(row.get("wall_s") or 0)
        g["rework"] += int(bool(row.get("rework")))
        conf = row.get("confidence")
        if isinstance(conf, (int, float)):
            bucket = f"{min(9, max(0, int(float(conf) * 10))) / 10:.1f}"
            b = buckets.setdefault(bucket, {"n": 0, "success": 0})
            b["n"] += 1
            b["success"] += int(success)
    for g in groups.values():
        g["success_rate"] = round(g["success"] / g["n"], 4) if g["n"] else 0
    for b in buckets.values():
        b["success_rate"] = round(b["success"] / b["n"], 4) if b["n"] else 0
    return {"groups": groups, "confidence_buckets": buckets}


def recommend(rows: list[dict], *, min_n: int = 5) -> dict:
    """校准消费者：按 arm 比较成功率与单位成功成本，样本不足不下结论。"""
    summary = summarize(rows)
    arms = {}
    for name, g in (summary.get("groups") or {}).items():
        n = int(g.get("n") or 0)
        success = int(g.get("success") or 0)
        arms[name] = {
            "n": n, "success_rate": (success / n) if n else None,
            "tokens_per_success": (int(g.get("tokens") or 0) / success)
            if success else None,
            "enough": n >= min_n}
    eligible = {k: v for k, v in arms.items() if v["enough"]}
    best = None
    if eligible:
        best = max(eligible, key=lambda k: (
            eligible[k]["success_rate"] or 0,
            -(eligible[k]["tokens_per_success"] or 1e18)))
    return {"arms": arms, "best_arm": best,
            "note": "样本不足，只记录不推荐" if best is None else
                    "按成功率优先、单位成功成本次之"}
