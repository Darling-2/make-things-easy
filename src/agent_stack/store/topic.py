"""topic 存储 —— v3 的阶段、标签、工作流。

与 v2 的关系
------------
v2 的 `scripts/topic.py`（761 行）拥有 `ledger.json` 与 `queue/`，被 CLI、
看板、bridge 同时使用。**不动它。** v3 只往 `meta.json` 里加字段
（`phase` / `tag` / `rounds`），旧代码读到多余字段会忽略，新代码读到缺失
字段会用默认值——两个方向都安全。

工作流单独一个文件 `workstreams.json`：它和账本的更新频率差一个数量级
（账本按任务终态更新，工作流每轮都更新），放一起会让锁竞争变成瓶颈。

为什么不用 `ports/state` 的 `JsonState`
--------------------------------------
`JsonState` 是"一个进程写自己的状态"的形状（原子写、无锁）。topic 是
**多个进程写同一个文件**（conductor、bridge、CLI、看板），需要 flock。
这里用同一个纪律的本地实现，理由与 `pipeline.write_json` 相同。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import fields as dc_fields
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import (
    Origin,
    Topic,
    TopicPhase,
    TopicTag,
    Workstream,
    WorkstreamState,
)
from agent_stack.ports import clock as CLOCK
from agent_stack.ports import filelock as FILELOCK
from agent_stack.contracts import serde as SERDE
from agent_stack.ports.state import fsync_dir
from agent_stack.runtime.paths import topics_dir as _topics_dir

WORKSTREAMS_FILE = "workstreams.json"
#: 长任务功能账本（v6.24，Anthropic harness 口径）：每个 part 的
#: passing/failing 状态与证据。程序写、会话读——不是模型自述的进度。
FEATURES_FILE = "feature-list.json"
META_FILE = "meta.json"
#: 账本里唯一的时间格式。写和读都只走 `now()` / `parse_ts()`——两处各写一份
#: 格式串，下一次就是"时间戳解析不出来但没人报错"的那种漂移。
TS_FORMAT = "%Y-%m-%d %H:%M:%S"

#: Topic / Workstream 契约的字段名全集（B2 transition 的写者从严：
#: `**extra` 只允许合并进契约已有字段，未知键拒——与 contracts/base.py
#: 的"只取认识字段"读侧纪律对偶，写侧也必须从严）。
_TOPIC_FIELDS = {f.name for f in dc_fields(Topic)}
_WS_FIELDS = {f.name for f in dc_fields(Workstream)}

#: transition 的**保留键**（独立负向工位 D1-D3）：状态与 CAS 版本只能由
#: transition 自身写入，`**extra` 携带即拒。否则 extra 合并发生在 rev 递增
#: 与 phase/state 写入之后，调用方可塞 rev=42 伪造乐观锁版本、塞
#: phase="totally-bogus" 旁路 R5 值集闸——统一修法：extra 合并**之前**
#: 校验，reject 而非静默忽略（fail-closed，信息含被拒键名）。
_TOPIC_RESERVED = ("phase", "rev")
_WS_RESERVED = ("state", "rev")

#: roster 条目词表（修订版 B2）。形状钉死，未知键拒；retire 追加的
#: `retired` / `superseded_by` 是唯一在写路径上出现的额外键。
_ROSTER_REQUIRED = ("unit_id", "unit_kind", "required_for_join",
                    "order_key", "created_seq")
_ROSTER_KINDS = {"topic", "workstream"}

#: 记录类型标记（第八批 serde 逐面迁移）：新写带 ``_record_type``，
#: 旧格式无标记兼容读但同样过校验；坏 JSON/坏字段明确 SerdeError，
#: 不再静默当空账（旧行为会把损坏 meta 当 legacy topic 并可能覆盖写）。
FEATURE_RECORD = "feature.v1"
FEATURES_RECORD = "feature_list.v1"
TOPIC_RECORD = "topic.v1"
WORKSTREAM_RECORD = "workstream.v1"
WORKSTREAMS_RECORD = "workstreams.v1"


def _dataclass_validator(cls, *, enum_fields=None, dict_fields=(),
                         int_or_dict_fields=()):
    """按契约字段注解生成校验器：str/int/float/bool/dict/list 字段
    出现时类型必须对；注解为契约类（如 Topic.tag）按 dict 查。"""
    buckets = {"str": [], "int": [], "float": [], "bool": [],
               "dict": list(dict_fields), "list": []}
    for f in dc_fields(cls):
        if f.name in int_or_dict_fields:
            continue
        ann = str(f.type)
        for kind in buckets:
            if ann == kind or ann.startswith(kind + "["):
                buckets[kind].append(f.name)
                break
        else:
            buckets["dict"].append(f.name)
    return SERDE.field_validator(
        str_fields=buckets["str"], int_fields=buckets["int"],
        float_fields=buckets["float"], bool_fields=buckets["bool"],
        dict_fields=buckets["dict"], list_fields=buckets["list"],
        int_or_dict_fields=int_or_dict_fields, enum_fields=enum_fields)


# phase/state 值集含历史遗留值（executing/done 是旧账本真实形状，
# set_phase 历史上接受自由字符串）：校验防形状漂移，不砖旧账。
SERDE.register_record(TOPIC_RECORD, _dataclass_validator(
    Topic, enum_fields={"phase": {x.value for x in TopicPhase}
                        | {"", "executing"}}))
SERDE.register_record(WORKSTREAM_RECORD, _dataclass_validator(
    Workstream, int_or_dict_fields=("rounds",),
    enum_fields={"state": {x.value for x in WorkstreamState}
                 | {"done", "failed"}}))


def _validate_workstreams_file(d: dict) -> None:
    rows = d.get("workstreams", [])
    if not isinstance(rows, list):
        raise ValueError(f"字段 workstreams 不是 list：{rows!r}")
    for i, row in enumerate(rows):
        SERDE.check_record(WORKSTREAM_RECORD, row,
                           where=f"workstreams[{i}]")


SERDE.register_record(WORKSTREAMS_RECORD, _validate_workstreams_file)

# 功能账本（第九批）：行 status 值集钉死；坏账明确报错，不再静默
# 当空账本重建（旧行为会把已 passing 的事实整表抹掉重跑）。
SERDE.register_record(FEATURE_RECORD, SERDE.field_validator(
    str_fields=("id", "part", "goal", "evidence", "model", "updated_at"),
    int_fields=("rounds",),
    list_fields=("verify_commands", "requirement_ids"),
    enum_fields={"status": {"passing", "failing", "blocked",
                            "cancelled"}}))


def _validate_features_file(d: dict) -> None:
    SERDE.field_validator(int_fields=("version",),
                          str_fields=("updated_at",))(d)
    rows = d.get("features", [])
    if not isinstance(rows, list):
        raise ValueError(f"字段 features 不是 list：{rows!r}")
    for i, row in enumerate(rows):
        SERDE.check_record(FEATURE_RECORD, row, where=f"features[{i}]")


SERDE.register_record(FEATURES_RECORD, _validate_features_file)


class CorruptStoreError(SERDE.SerdeError, RuntimeError):
    """账本文件存在但读不了/形状不对（fail-closed）。

    与"文件不存在"严格区分：不存在可以按 default 新建；存在但坏了
    说明账本曾经有内容，拿 default 继续等于把整份账静默抹掉。抛出时
    原件保留不动，坏字节另存一份 ``.corrupt-<ts>-<hash>`` 隔离副本
    （``quarantine_path``，写不进时为 None 并在消息里说明）。

    双继承 ``SerdeError`` + ``RuntimeError``：整合线坏账口径是
    SerdeError、可靠性线是 CorruptStoreError/RuntimeError，同一坏账
    两种 ``except`` 都必须命中（批量面 list() 按 SerdeError 隔离、
    直读面按 CorruptStoreError fail-closed），不二选一丢一面。
    """

    def __init__(self, path: Path, reason: str,
                 quarantine_path: Path | None = None):
        self.path = Path(path)
        self.quarantine_path = quarantine_path
        msg = f"账本文件损坏，拒绝按空账继续：{self.path}（{reason}）"
        if quarantine_path is not None:
            msg += f"；原件保留，隔离副本：{quarantine_path}"
        super().__init__(msg)


class StoreConflictError(RuntimeError):
    """CAS 冲突（修订版 R5）：expected 与账本实际状态不符。

    状态转移是乐观并发的：调用方带着自己看到的旧值来，锁内比对，
    不符就拒——**绝不静默覆盖**。调用方（round2 的 unit_runner）收到
    它应该重读账本再决定，而不是重试硬塞。
    """


def _check_roster_entry(entry: dict) -> dict:
    """roster 条目形状校验（修订版 B2），返回规范化副本。

    五键必填且类型钉死：unit_id 非空字符串、unit_kind ∈ {topic,
    workstream}、required_for_join 严格 bool、order_key 字符串、
    created_seq 严格 int（bool 是 int 的子类，显式排除）。未知键拒。
    """
    if not isinstance(entry, dict):
        raise ValueError(f"roster entry 必须是 dict，得到 {type(entry).__name__}")
    unknown = sorted(set(entry) - set(_ROSTER_REQUIRED))
    if unknown:
        raise ValueError(f"roster entry 含未知键 {unknown}，只允许 {list(_ROSTER_REQUIRED)}")
    missing = [k for k in _ROSTER_REQUIRED if k not in entry]
    if missing:
        raise ValueError(f"roster entry 缺键 {missing}，形状 = {list(_ROSTER_REQUIRED)}")
    unit_id = str(entry["unit_id"] or "").strip()
    if not unit_id:
        raise ValueError("roster entry.unit_id 必须非空")
    if entry["unit_kind"] not in _ROSTER_KINDS:
        raise ValueError(
            f"roster entry.unit_kind={entry['unit_kind']!r} 不在 {_ROSTER_KINDS} 内")
    if not isinstance(entry["required_for_join"], bool):
        raise ValueError("roster entry.required_for_join 必须是 bool")
    if not isinstance(entry["order_key"], str):
        raise ValueError("roster entry.order_key 必须是 str")
    if isinstance(entry["created_seq"], bool) or not isinstance(entry["created_seq"], int):
        raise ValueError("roster entry.created_seq 必须是 int")
    return {"unit_id": unit_id, "unit_kind": str(entry["unit_kind"]),
            "required_for_join": entry["required_for_join"],
            "order_key": str(entry["order_key"]),
            "created_seq": int(entry["created_seq"])}


def _clamp_stamp(d: dict, value: str | None = None) -> str:
    """时间戳不许早于 created_at。

    2026-11-11 实测：树莓派启动时 RTC 是 2026-07-28，chronyd 70 秒后
    把时钟拨回 106 天。在这 70 秒里写下的 `updated_at` 全部落在过去，
    导致三个 topic 永久排在 FIFO 最前面。这里只做一件最小的事：任何
    更新戳都不早于创建时间；真正的时钟门在 `scripts/flow.py` 启动时。
    """
    stamp = str(value or now())
    created = str(d.get("created_at") or "")
    if created and stamp < created:
        return created
    return stamp


def now() -> str:
    """时间戳字符串。走 `ports.clock` 而不是 `datetime.now()`：
    冷却（`flow.resume_cooldown_s`）要判"这个 topic 停了多久"，而这类逻辑
    唯一可测的写法是把时间注入进来。抽 ClockPort 的整个理由就在这儿。
    """
    return CLOCK.now().strftime(TS_FORMAT)


def parse_ts(value: str) -> datetime | None:
    """`now()` 的逆运算。读不出就返回 None，不抛——账本里一个坏时间戳
    不该让恢复逻辑整批停摆，调用方按"未知＝不拦截"处理。
    """
    try:
        return datetime.strptime(str(value or "").strip(), TS_FORMAT)
    except ValueError:
        return None


def _safe(name: str) -> str:
    """topic 名只能由安全字符组成。`../` 之类会让目录跑到别处去。"""
    s = "".join(c for c in str(name or "") if c.isalnum() or c in "-_.")
    return s.strip(".") or "unnamed"


class TopicStore:
    def __init__(self, root: Path | str | None = None):
        self._root = Path(root) if root else None
        #: 最近一次 list() 隔离的坏 topic（name + 原因），与 quad
        #: corrupt_units / delivery corrupt_rows 同口径：隔离但留
        #: 清单，不静默吞、不砖全表（第十二批历史账本模拟抓到：
        #: 一份坏 meta 此前让 list()/open_topics()/控制台全砖）。
        self.corrupt_topics: list[dict] = []

    @property
    def root(self) -> Path:
        if self._root is not None:
            return self._root
        return Path(os.environ.get("AGENT_STACK_TOPICS") or _topics_dir())

    def dir(self, name: str) -> Path:
        return self.root / _safe(name)

    def exists(self, name: str) -> bool:
        return (self.dir(name) / META_FILE).exists()

    def ensure_workspace(self, name: str) -> Path:
        """建出 topic 的工作区目录（一个独立 git 仓库的落点）。

        必须在**提交时**就建，不能等执行时现建：`make_worktree` 要求
        workspace 已经是 git 仓库，而"建仓库"放在执行路径里会让第一个
        工作流多承担一次失败可能（磁盘满/权限/并发 init 撞车）。
        flow 与 external 两个入口共用它，避免各写一份。
        """
        ws = self.dir(name) / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    # ── 原子读写 ──────────────────────────────────────────
    @staticmethod
    def _quarantine_copy(path: Path, raw: bytes) -> Path | None:
        """坏账隔离副本：同内容只留一份（hash 入名，重复读不刷屏）。

        原件永不动——恢复/取证靠原件，副本只是防止有人手工"修"掉
        原件后证据消失。写不进返回 None，调用方仍 fail-closed。
        """
        digest = hashlib.sha256(raw).hexdigest()[:12]
        stamp = CLOCK.now().strftime("%Y%m%d%H%M%S")
        dest = path.with_name(f"{path.name}.corrupt-{stamp}-{digest}")
        try:
            if dest.exists():
                return dest
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
                    f.flush()
                    os.fsync(f.fileno())
            except BaseException:
                dest.unlink(missing_ok=True)
                raise
            fsync_dir(path.parent)
            return dest
        except OSError:
            # 并发隔离同一坏账：对方已写好同名副本即算成功。
            return dest if dest.exists() else None

    def _read_strict(self, path: Path, default: dict) -> dict:
        """不存在 → default 深拷贝；存在但坏 → CorruptStoreError。

        坏的口径：读不了（权限/IO/是目录）、非 UTF-8、坏 JSON、
        JSON 顶层非 dict。绝不把坏账伪装成空账——那正是 meta 一字节
        损坏就被下一次 set_phase 整份抹掉的事故形状。
        """
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return copy.deepcopy(default)
        except OSError as exc:
            raise CorruptStoreError(
                path, f"存在但读不了：{type(exc).__name__}: {exc}") from exc
        try:
            d = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CorruptStoreError(
                path, f"JSON 解析失败：{exc}",
                self._quarantine_copy(path, raw)) from exc
        if not isinstance(d, dict):
            raise CorruptStoreError(
                path, f"顶层必须是 dict，得到 {type(d).__name__}",
                self._quarantine_copy(path, raw))
        return d

    @contextmanager
    def _locked(self, path: Path, default: dict,
                record_tag: str = ""):
        """读—改—写，全程 flock。**锁文件与目标文件分开**：
        锁目标文件本身会让 `os.replace` 换掉 inode，后到的进程锁住的是
        一个已经不存在的 inode——它以为自己拿到了锁，其实没有。

        坏账 fail-closed（见 `_read_strict`），不进临界区改写；
        内容没真变化就不写回——幂等早返回/只读语义操作不该 churn
        mtime，更不该在磁盘满时把"什么都没改"变成写失败。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as fh:
            FILELOCK.lock(fh)
            try:
                # 两线叠加：先 theirs 严格读（坏 JSON/非 dict/读不了
                # 一律 CorruptStoreError + 隔离副本，不进临界区改写），
                # 再 ours record 字段校验（坏字段/标记不符 SerdeError）；
                # 文件不存在时 default 同样过校验（坏 default 是编程
                # 错误，fail-closed），校验器只查出现字段不砖旧账。
                d = self._read_strict(path, default)
                if record_tag:
                    SERDE.check_record(record_tag, d, where=str(path))
                before = copy.deepcopy(d)
                yield d
                # theirs：内容没真变化就不写回（幂等早返回/只读语义
                # 不 churn mtime、不在磁盘满时把"没改"变成写失败，
                # 缺失文件也不因无操作被创建）。ours：真变化写回前
                # stamp 校验 + 补 _record_type（旧账触写补标记）；
                # 无变化不补标记——标记是写路径迁移，不是读副作用。
                if d != before:
                    out = (SERDE.stamp_record(record_tag, d,
                                              where=str(path))
                           if record_tag else d)
                    self._atomic(path, out)
            finally:
                FILELOCK.unlock(fh)

    @staticmethod
    def _atomic(path: Path, d: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            fsync_dir(path.parent)
        except Exception:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _read(self, path: Path, default: dict,
              record_tag: str = "") -> dict:
        """不存在 → default；存在但坏 → CorruptStoreError（不伪装空账，
        坏字节留隔离副本）；带 record_tag 再过字段/标记校验
        （SerdeError）。未迁移面也走严格读——可靠性线的 fail-closed
        覆盖全账本，不因没打标记就静默当空账。"""
        d = self._read_strict(path, default)
        if record_tag:
            return SERDE.check_record(record_tag, d, where=str(path))
        return d

    # ── topic ─────────────────────────────────────────────
    def load(self, name: str) -> Topic:
        d = self._read(self.dir(name) / META_FILE, {}, TOPIC_RECORD)
        d.setdefault("name", name)
        # **没有 phase 字段 = v2 遗留**。默认成 received 会让 v3 一上线
        # 就把 12 个历史 topic 当成新任务重跑（它们的账本/工作区是 v2 形状，
        # 重跑必然出错）。归到 legacy 之后它们在列表里仍然可见，但不推进。
        if not str(d.get("phase") or "").strip():
            d["phase"] = TopicPhase.LEGACY.value
        return Topic.from_dict(d)

    def create(self, name: str, goal: str, tag: TopicTag) -> Topic:
        """新建 topic。**已存在时只更新 goal 与 tag，不改 phase**——
        重跑同一 topic 不该把它打回 received。"""
        n = _safe(name)
        with self._locked(self.dir(n) / META_FILE, {}, TOPIC_RECORD) as d:
            if d.get("created_at"):
                d["goal"] = goal[:12000]
                d["tag"] = tag.to_dict()
                d["updated_at"] = _clamp_stamp(d)
            else:
                d.clear()
                stamp = now()
                d.update({
                    "name": n, "goal": goal[:12000],
                    "phase": TopicPhase.RECEIVED.value,
                    "tag": tag.to_dict(),
                    "created_at": stamp, "updated_at": stamp,
                    "rounds": {}, "paused_by": "", "paused_at_phase": "",
                    "paused_at": "",
                })
        return self.load(n)

    def set_phase(self, name: str, phase: str, **extra) -> Topic:
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            leaving = str(d.get("phase")) != str(phase)
            d["phase"] = str(phase)
            d["updated_at"] = _clamp_stamp(d)
            if str(phase) == TopicPhase.PAUSED.value:
                # 停下来的那一刻打戳，且**只在真正进入 PAUSED 时**打：
                # 已经停着的 topic 被再次"暂停"不该把冷却时钟拨回零。
                if leaving or not d.get("paused_at"):
                    d["paused_at"] = _clamp_stamp(d)
            elif leaving:
                # 离开暂停就清空。留着旧时间戳等于让下一次恢复"看起来"
                # 已经冷却够了——冷却形同虚设的最省事的实现方式。
                d["paused_at"] = ""
            d.update({k: v for k, v in extra.items() if v is not None})
        return self.load(name)

    def put_human_feedback(self, name: str, key: str, value: str) -> None:
        """原子写一条人工意见槽。读—改—写在 `_locked` 里完成：并行 Unit
        的 step 同时清槽/写槽时，先 load 再 set_phase 会把别人的删除写回来。"""
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            fb = d.get("human_feedback")
            fb = dict(fb) if isinstance(fb, dict) else {}
            fb[str(key)] = str(value)
            d["human_feedback"] = fb
            d["updated_at"] = _clamp_stamp(d)

    def drop_human_feedback(self, name: str, match) -> list[str]:
        """原子删除 human_feedback 中满足 `match(key, value)` 的槽，返回被删 key。"""
        removed: list[str] = []
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            fb = d.get("human_feedback")
            if not isinstance(fb, dict):
                return []
            for k in list(fb.keys()):
                if match(str(k), fb.get(k)):
                    fb.pop(k, None)
                    removed.append(str(k))
            if removed:
                d["human_feedback"] = fb
                d["updated_at"] = _clamp_stamp(d)
        return removed

    def set_round(self, name: str, phase: str, value: int) -> int:
        """把某个计数器**设**成 value（`bump_round` 只能加）。

        连续失败计数需要"跑成功就清零"这条边：只有 bump 的账本写不出清零，
        于是"连续"两个字在实现上只能变成"累计"——那正是我们要避免的误判
        （上游好了一次，累计数还挂着 3，下一次抖动就直接暂停）。
        它同样用在 `rounds` 的停滞判定上，所以放在这里而不是 flow 层。
        """
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            rounds = d.setdefault("rounds", {})
            rounds[str(phase)] = max(0, int(value))
            d["updated_at"] = _clamp_stamp(d)
            n = rounds[str(phase)]
        return n

    def bump_round(self, name: str, phase: str) -> int:
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            rounds = d.setdefault("rounds", {})
            rounds[str(phase)] = int(rounds.get(str(phase), 0)) + 1
            d["updated_at"] = _clamp_stamp(d)
            n = rounds[str(phase)]
        return n

    def set_tag(self, name: str, tag: TopicTag) -> Topic:
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            d["tag"] = tag.to_dict()
            d["updated_at"] = _clamp_stamp(d)
        return self.load(name)

    def mark_started(self, name: str) -> Topic:
        """登记"这一轮真的轮到它了"。同优先级轮转按这个时间排序。"""
        with self._locked(self.dir(name) / META_FILE, {}, TOPIC_RECORD) as d:
            d["last_started_at"] = _clamp_stamp(d)
        return self.load(name)

    def list(self, *, phase: str = "") -> list[Topic]:
        out: list[Topic] = []
        try:
            dirs = sorted(p for p in self.root.iterdir() if p.is_dir())
        except OSError:
            return out
        self.corrupt_topics = []
        for p in dirs:
            if not (p / META_FILE).exists():
                continue
            try:
                t = self.load(p.name)
            except (SERDE.SerdeError, OSError) as exc:
                # 单个坏账隔离进清单，其余 topic 照常列出；load(name)
                # 直读仍 fail-closed 报错，隔离只在批量扫描面。
                self.corrupt_topics.append(
                    {"name": p.name, "why": str(exc)})
                continue
            if phase and t.phase != phase:
                continue
            out.append(t)
        return out

    def pause_lower(self, p0_name: str, p0_priority: int) -> list[str]:
        """把所有**优先级更低且在跑**的 topic 标记为暂停。

        只标记，不打断——真正的让位发生在各 topic 的下一个阶段边界
        （runner 每步查 `intake.should_yield`）。放在 store 层是因为
        **两个入口都要用**：flow.intake.submit（人）与
        gateways/external/intake（外部 Hermes，2026-11-05 起同为 P0）——
        而 gateways 不许 import flow（分层 AST 锁），账本动作只有下沉到
        账本层这一条不破约定的路。
        """
        paused: list[str] = []
        running = {"discovering", "planning", "dispatched", "running",
                   "assembling", "merging", "final_review"}
        for t in self.open_topics():
            if t.name == p0_name:
                continue
            if t.priority <= p0_priority:
                continue
            if t.phase not in running:
                continue
            if t.paused_by:
                continue          # 已经被别人暂停，不要覆盖原因
            self.set_phase(t.name, TopicPhase.PAUSED.value,
                           paused_by=p0_name, paused_at_phase=t.phase)
            self.append_event(t.name, {"event": "topic.paused",
                                       "by": p0_name, "from": t.phase})
            paused.append(t.name)
        return paused

    def boost(self, name: str, on: bool = True) -> Topic:
        """把一个 topic 在**同优先级**队列里提前（on=False 恢复默认 FIFO）。"""
        return self.set_phase(name, self.load(name).phase,
                              queue_boost=(now() if on else ""))

    def open_topics(self) -> list[Topic]:
        """还没结束的 topic，按优先级排；同档内默认先进先出（创建时间），
        被 `queue_boost` 提前过的排最前（按提前动作的时间倒序——后提前的
        排更前，这就是"自由调换顺序"的手柄）。"""
        ts = [t for t in self.list()
              if t.phase not in (TopicPhase.CLOSED.value,
                                 TopicPhase.FAILED.value,
                                 TopicPhase.QUARANTINED.value,
                                 TopicPhase.LEGACY.value)]
        ts.sort(key=lambda t: (
            t.priority,
            0 if t.queue_boost else 1,   # boost 过的在同档最前
            -(int(parse_ts(t.queue_boost).timestamp())
              if t.queue_boost and parse_ts(t.queue_boost) else 0),
            # 同优先级轮转：**最近没跑过的先跑**。只用 created_at 的 FIFO
            # 会让一个卡住的老 topic 永久占住单通道调度器（m3 实测饿 20h）。
            t.last_started_at or t.created_at or "",
        ))
        return ts

    # ── 工作流 ────────────────────────────────────────────
    def load_workstreams(self, name: str) -> list[Workstream]:
        # 坏行明确报错（check_record 在 _read 内逐行校验），
        # 不再 isinstance 过滤静默丢行。
        d = self._read(self.dir(name) / WORKSTREAMS_FILE, {},
                       WORKSTREAMS_RECORD)
        return [Workstream.from_dict(x)
                for x in d.get("workstreams") or []]

    def save_workstreams(self, name: str, ws: list[Workstream]) -> None:
        with self._locked(self.dir(name) / WORKSTREAMS_FILE,
                          {"version": 1, "workstreams": []},
                          WORKSTREAMS_RECORD) as d:
            d["version"] = 1
            d["workstreams"] = [SERDE.stamp_record(WORKSTREAM_RECORD,
                                                   x.to_dict())
                                for x in ws]
            d["updated_at"] = now()

    # ── 功能账本（v6.24）────────────────────────────────────
    def load_feature_list(self, name: str) -> dict:
        """读 feature-list.json；不存在返回空账本，坏文件 fail-closed
        报错（坏 JSON/非 dict CorruptStoreError + 隔离副本，坏字段/
        features 非 list/行 status 非法 SerdeError）——不再静默当空账，
        那会让下一次整表替换抹掉已 passing 的事实。缺 version/features
        键的旧账补默认兼容读。"""
        d = self._read(self.dir(name) / FEATURES_FILE,
                       {"version": 1, "features": []}, FEATURES_RECORD)
        d.setdefault("version", 1)
        d.setdefault("features", [])
        return d

    def save_feature_list(self, name: str, data: dict) -> None:
        """整表替换功能账本（调用方已把状态同步成事实）。"""
        with self._locked(self.dir(name) / FEATURES_FILE,
                          {"version": 1, "features": []},
                          FEATURES_RECORD) as d:
            d.clear()
            d.update(data if isinstance(data, dict) else {})
            d["version"] = 1
            d["features"] = [SERDE.stamp_record(FEATURE_RECORD, row)
                             for row in d.get("features") or []]
            d["updated_at"] = now()

    def update_workstream(self, name: str, ws_id: str, **fields) -> Workstream | None:
        """按 id 更新一个工作流。不存在返回 None（不静默创建）。"""
        out: Workstream | None = None
        with self._locked(self.dir(name) / WORKSTREAMS_FILE,
                          {"version": 1, "workstreams": []},
                          WORKSTREAMS_RECORD) as d:
            rows = d.setdefault("workstreams", [])
            for i, row in enumerate(rows):
                if str(row.get("id") or "") != str(ws_id):
                    continue
                row.update({k: v for k, v in fields.items() if v is not None})
                row["updated_at"] = now()
                rows[i] = row
                out = Workstream.from_dict(row)
                break
            d["updated_at"] = now()
        return out

    # ── 状态转移 CAS（B2，修订版 R5）─────────────────────────
    @staticmethod
    def _extra_for(fields_all: set[str], extra: dict, where: str,
                   reserved: tuple = ()) -> dict:
        """`**extra` 写者从严：保留键拒、未知键拒（均 ValueError），None 值
        跳过（与 `set_phase` 的既有纪律一致——None 表示"这次不带"）。

        保留键检查（D1-D3）：phase/state/rev 只能由 transition 自身写入，
        extra 携带即拒——合并发生在它们写入之后，携带等于伪造 CAS 版本或
        旁路值集闸。reject 而非静默忽略，信息含被拒键名。
        """
        carried = sorted(k for k in reserved if k in extra)
        if carried:
            raise ValueError(
                f"{where} 的 extra 携带保留键 {carried}——状态与 CAS 版本"
                f"只能由 transition 自身写入，拒（fail-closed）")
        unknown = sorted(set(extra) - set(fields_all))
        if unknown:
            raise ValueError(
                f"{where} 的 extra 含未知字段 {unknown}，"
                f"只允许契约字段 {sorted(fields_all)}")
        return {k: v for k, v in extra.items() if v is not None}

    def transition_topic(self, name: str, expected_phase: str, to_phase: str,
                         **extra) -> dict:
        """CAS 状态转移（B2）：锁内比对 expected，不符拒、成功 rev+=1。

        修订版 R5 的程序化落地：`to_phase` 必须 ∈ `TopicPhase` 值集，
        **拒任意字符串**——历史留给 `set_phase`（它服务于经典主线的
        推进路径），新调用方一律走这里。成功时 phase 写入、`rev` 首次
        真实递增（B0b 字段）、`updated_at` 刷新、extra 合并（仅契约
        字段），返回转移后的完整 meta dict。
        """
        to_p = str(to_phase)
        if to_p not in {x.value for x in TopicPhase}:
            raise ValueError(
                f"to_phase={to_phase!r} 不在 TopicPhase 值集内，拒任意字符串")
        extra_kv = self._extra_for(_TOPIC_FIELDS, extra, "transition_topic",
                                   _TOPIC_RESERVED)
        meta_path = self.dir(name) / META_FILE
        if not meta_path.exists():
            raise KeyError(f"topic 不存在：{name}（meta.json 缺失，拒绝凭空转移）")
        with self._locked(meta_path, {}, TOPIC_RECORD) as d:
            # 缺 phase 字段 = v2 遗留（与 load():171-173 同一条纪律）。
            cur = str(d.get("phase") or "").strip() or TopicPhase.LEGACY.value
            if cur != str(expected_phase):
                raise StoreConflictError(
                    f"topic {name} 状态转移冲突：expected={expected_phase!r} "
                    f"actual={cur!r}（锁内比对不符，拒绝覆盖）")
            d["phase"] = to_p
            d["rev"] = int(d.get("rev") or 0) + 1
            d["updated_at"] = _clamp_stamp(d)
            d.update(extra_kv)
        return dict(d)

    def transition_workstream(self, topic: str, ws_id: str,
                              expected_state: str, to_state: str,
                              **extra) -> Workstream:
        """工作流同款 CAS：state ∈ `WorkstreamState` 值集、rev+=1。

        返回经 `from_dict` 构造的更新后 Workstream。id 不存在 →
        KeyError（不静默创建，与 `update_workstream` 的"不存在返回
        None"分工：转移是控制面的强语义动作，静默等于丢事件）。
        """
        to_s = str(to_state)
        if to_s not in {x.value for x in WorkstreamState}:
            raise ValueError(
                f"to_state={to_state!r} 不在 WorkstreamState 值集内，拒任意字符串")
        extra_kv = self._extra_for(_WS_FIELDS, extra, "transition_workstream",
                                   _WS_RESERVED)
        out: Workstream | None = None
        with self._locked(self.dir(topic) / WORKSTREAMS_FILE,
                          {"version": 1, "workstreams": []},
                          WORKSTREAMS_RECORD) as d:
            rows = d.setdefault("workstreams", [])
            for i, row in enumerate(rows):
                if str(row.get("id") or "") != str(ws_id):
                    continue
                cur = str(row.get("state") or "").strip() \
                    or WorkstreamState.PENDING.value
                if cur != str(expected_state):
                    raise StoreConflictError(
                        f"workstream {ws_id}（topic={topic}）状态转移冲突："
                        f"expected={expected_state!r} actual={cur!r}")
                row["state"] = to_s
                row["rev"] = int(row.get("rev") or 0) + 1
                row["updated_at"] = now()
                row.update(extra_kv)
                rows[i] = row
                out = Workstream.from_dict(row)
                break
            if out is None:
                raise KeyError(f"workstream {ws_id} 不存在（topic={topic}）")
            d["updated_at"] = now()
        return out

    # ── 单元名册（B2，修订版 B2：加入集/退役留痕）────────────────
    def roster_add(self, name: str, entry: dict) -> None:
        """登记一个子单元入册（meta.json 的 `roster`，走 _locked+_atomic）。

        形状钉死：{unit_id, unit_kind∈{topic,workstream}, required_for_join,
        order_key, created_seq}，未知键/缺键/类型不符 → ValueError。
        `unit_id` 已存在 → **幂等返回**（重复派发不产生重复条目）。
        不 bump rev：名册不是状态机，CAS 只属于 transition_*。
        """
        norm = _check_roster_entry(entry)
        meta_path = self.dir(name) / META_FILE
        if not meta_path.exists():
            raise KeyError(f"topic 不存在：{name}（meta.json 缺失，拒绝凭空入册）")
        with self._locked(meta_path, {}, TOPIC_RECORD) as d:
            roster = d.setdefault("roster", [])
            for row in roster:
                if isinstance(row, dict) and str(row.get("unit_id") or "") \
                        == norm["unit_id"]:
                    return
            roster.append(dict(norm))
            d["updated_at"] = _clamp_stamp(d)

    def roster_join_set(self, name: str) -> list[dict]:
        """本轮必须到齐的加入集：required_for_join=True ∧ 未退役。

        按 (order_key, created_seq, unit_id) 稳定排序——order_key 相同
        时按入册序，再按 id 兜底，乱序入册也产出确定的派发次序。
        退役条目**不出现在结果里但仍在名册里**（修订版 B2：不删除）。
        """
        meta_path = self.dir(name) / META_FILE
        if not meta_path.exists():
            raise KeyError(f"topic 不存在：{name}")
        t = self.load(name)
        live = [dict(x) for x in (t.roster or []) if isinstance(x, dict)
                and x.get("required_for_join") is True and not x.get("retired")]
        live.sort(key=lambda x: (str(x.get("order_key") or ""),
                                 int(x.get("created_seq") or 0),
                                 str(x.get("unit_id") or "")))
        return live

    def roster_retire(self, name: str, unit_id: str,
                      superseded_by: str = "") -> None:
        """退役一个单元：置 retired=True + superseded_by 留痕。

        **不删除**（修订版 B2）：名册是审计账，删行等于抹掉"这个位置
        曾经有个单元、后来被谁接替"的历史。不存在 → KeyError。
        """
        meta_path = self.dir(name) / META_FILE
        if not meta_path.exists():
            raise KeyError(f"topic 不存在：{name}")
        with self._locked(meta_path, {}, TOPIC_RECORD) as d:
            roster = d.get("roster")
            if not isinstance(roster, list):
                raise KeyError(
                    f"roster 条目不存在：unit_id={unit_id}（topic={name} 无名册）")
            for row in roster:
                if isinstance(row, dict) and str(row.get("unit_id") or "") \
                        == str(unit_id):
                    row["retired"] = True
                    row["superseded_by"] = str(superseded_by or "")
                    d["updated_at"] = _clamp_stamp(d)
                    return
            raise KeyError(
                f"roster 条目不存在：unit_id={unit_id}（topic={name}）")

    # ── 事件 ──────────────────────────────────────────────
    def append_event(self, name: str, ev: dict) -> None:
        """`events.jsonl` 追加。**只追加，不改写**——事件是历史，不是状态。

        写不进去时**不抛**（推进器不该因为一块盘红了就停在半路），但要在
        stderr 留一行：账本写不进去 = 这一步在审计里不存在，而"当时看不见"
        正是事后无法复盘的原因。
        """
        p = self.dir(name) / "events.jsonl"
        row = {"ts": now(), **ev}
        payload = json.dumps(row, ensure_ascii=False) + "\n"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            # 与 quad_contracts.append_event 同口径：文件锁 + flush + fsync，
            # 掉电最多丢未落盘的末尾行，不出现并发追加交错/半行持久化。
            with open(p, "a", encoding="utf-8") as f:
                FILELOCK.lock(f)
                try:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                finally:
                    FILELOCK.unlock(f)
        except OSError as exc:
            print(f"! 事件写不进 {p}（{type(exc).__name__}: {exc}）",
                  file=sys.stderr, flush=True)
            return
        # F3 统一事件信封双写（store/event_envelope.py）：legacy 账本已是权威源，
        # sidecar 只是派生投影——写不进去只留痕，绝不弄断/回滚 legacy 写入。
        try:
            from agent_stack.store import event_envelope as _ENV
            _ENV.dual_write(p, row, topic=name)
        except Exception as exc:  # noqa: swallow（F3 sidecar 是派生投影，失败不影响 legacy 账本）
            print(f"! 事件信封写不进 {p}（{type(exc).__name__}: {exc}）",
                  file=sys.stderr, flush=True)


def tag_for(origin: str, *, submitted_by: str = "", channel: str = "",
            note: str = "", request_id: str = "",
            reply_to: str = "") -> TopicTag:
    """构造标签。`origin` 非法时按 autonomous 处理（最低优先级）。

    默认最低而不是最高，是刻意的：来源不明的东西不该抢占人的任务。
    """
    o = str(origin or "").strip().lower()
    if o not in {x.value for x in Origin}:
        o = Origin.AUTONOMOUS.value
    return TopicTag(origin=o, submitted_by=submitted_by, channel=channel,
                    note=note, request_id=str(request_id or "")[:200],
                    reply_to=str(reply_to or "")[:400])


def slug(goal: str, limit: int = 24) -> str:
    """从目标生成 topic 名。保留中文（topic 名允许非 ASCII）。

    截断到 24 字：名字会出现在目录名、日志、看板与 `--topic` 参数里，
    太长会让每处都得截断显示，而"截断显示"会让两个不同的 topic
    看起来一样。flow 与 external 两个入口共用它，保证同一目标生成同一名字
    （幂等落库），不会因入口不同而分裂成两个 topic。
    """
    keep = []
    for ch in goal:
        if ch.isalnum() or ch in "-_":
            keep.append(ch)
        elif ch in " \t/\\:：，,。.":
            keep.append("-")
    s = "".join(keep)
    while "--" in s:
        s = s.replace("--", "-")
    s = s.strip("-")
    if len(s) > limit:
        s = s[:limit].rstrip("-")
    return s or "topic"


def goal_key(goal: str) -> str:
    """目标实质归一：只保留字母数字并小写，用于撞名时判断是否同一目标。

    `slug` 会吞掉标点/空格并截断 24 字，所以两个不同长目标可能撞同名。
    这里比较完整目标（按 store.create 的 12000 字上限）的实质字符：标点
    差异视为同一目标（幂等续提），截断后仍不同的两个目标判为撞名。
    """
    s = str(goal or "").strip()[:12000]
    return "".join(ch.lower() for ch in s if ch.isalnum())


def _same_goal(a: str, b: str) -> bool:
    ka, kb = goal_key(a), goal_key(b)
    if ka and kb:
        return ka == kb
    return str(a or "").strip() == str(b or "").strip()


def resolve_topic_name(store: "TopicStore", goal: str, name: str = "") -> str:
    """提交时解析 topic 名：撞名且目标不同时不静默覆盖已有 Topic。

    - 显式 `name` 被另一个目标占用 → ValueError（指定名不能被劫持）。
    - 自动 `slug(goal)` 被另一个目标占用 → 追加目标的稳定短哈希后缀，
      同一目标重提仍得到同一名字（幂等），不同目标各得独立 topic。
    - 同名且目标实质相同（含标点差异）→ 原名复用。
    """
    explicit = str(name or "").strip()
    base = explicit or slug(goal)
    if not store.exists(base):
        return base
    cur = store.load(base)
    if _same_goal(cur.goal, goal):
        return base
    if explicit:
        raise ValueError(
            f"topic 名 {base!r} 已被另一个目标占用"
            f"（{str(cur.goal or '')[:40]!r}）；换名字或先归档旧 topic")
    digest = hashlib.sha256(str(goal or "").strip().encode("utf-8")).hexdigest()
    for n in (6, 8, 12, 16):
        cand = f"{base}-{digest[:n]}"
        if not store.exists(cand):
            return cand
        if _same_goal(store.load(cand).goal, goal):
            return cand
    raise ValueError(f"目标名 {base!r} 撞名且无法分配唯一后缀，请显式指定 name")


__all__ = ["TopicStore", "StoreConflictError", "CorruptStoreError",
           "tag_for", "slug",
           "goal_key", "resolve_topic_name", "now",
           "WORKSTREAMS_FILE", "META_FILE"]
