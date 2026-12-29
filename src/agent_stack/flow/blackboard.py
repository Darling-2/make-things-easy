"""flow/blackboard —— 递归三角单元的黑板（B1/T2）。

地位与边界
----------
黑板是容器 Topic 下所有单元共享的**事实面**（规格修订版 §2.4 布局）：
skeleton / 契约索引 / 契约版本 / intent / outbox / proposals / research /
digest / progress / usage / manifest / verdicts。本模块刻意**自包含**：

  · 不 import contracts/ag_contract —— T1 是并行工位；解耦设计是 payload
    一律为 dict + evidence_sha256，契约对象由调用方构造后传入；
  · 不 import ports/state —— T0 正在给它补 fsync；本模块自带原子写
    （tmp + fsync + os.replace + fsync_dir）与 _fsync_dir，谁也不等谁；
  · 不 import store/topic —— 但锁纪律照抄 store/topic.py:121-141 的教训：
    **锁文件与数据文件彻底分开，锁文件本身永不 rename**。os.replace 会换
    inode，后到的进程 flock 住一个孤儿 inode 时会以为自己拿到了锁。

事务模型（规格修订版 §B7 十步；崩溃矩阵见 reconcile）
----------------------------------------------------------------
commit_contract 以 intent 文件为事务记录（WAL 半提交）：

  校验 → 同 sha 幂等 → cap 闸 → intent(prepared) → v<n>.json →
  index 原子替换 → intent→committed（线性化点）→ 解锁 → outbox 持久

intent.status 只有两个值：prepared / committed。index.current 只有在
v 文件落盘之后才会指向新版本；intent→committed 是唯一线性化点。任何
一步之间被 kill -9，磁盘都停留在某个确定形状，reconcile 按崩溃矩阵
逐点收敛（rollforward 或 abort），幂等可重入。

读侧 fail-closed（read_current）：
  index.current 指向的 intent 必须 committed ∧ v 文件 sha256 与 intent
  记录一致 ∧ intent 与 index 位置/计数一致；current 指向 pending →
  回退最近一个 committed；一致版本找不到 → BlackboardStateError。

并发：全部临界区走 blackboard/.lock（flock，进程崩溃由内核释放锁）。
锁内只做毫秒级本地小文件读写——持锁期间**不投递 outbox、不等待、
不发信号**（B7：锁内只做短临界区）。outbox 投递（deliver_outbox）
是独立 API，永远不进 commit 的临界区。

scope（B5/B8，OS 级沙箱之外的第二层）：unit_id=="controller" 全可读写；
普通单元只能写自己的 research/digest/progress/usage，读自己的 research
与公共 contract/index；越权一律 BlackboardScopeError。key 目录名是
sha256(canonical_json(key))[:24]（B5），目录内 key.txt 存 canonical JSON，
任何访问都重算比对，不符即 BlackboardStateError（碰撞守卫）——目录名
不含用户路径分量，路径注入在 API 层就拦（_safe_segment）。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

# B2/U3：交付包/派工信封的 fail-closed 校验（contracts 层纯函数，零 IO；
# contracts 交付.py 是同批新模块，无循环依赖——flow→contracts 合法分层）。
from agent_stack.contracts.delivery import validate_dispatch, validate_envelope
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.state import fsync_dir

__all__ = [
    "Blackboard",
    "BlackboardScopeError",
    "BlackboardStateError",
    "BlackboardConflictError",
    "canonical_json",
    "sha256_hex",
    "key_dir_name",
]


# ── 异常（任务书签名逐字）────────────────────────────────────
class BlackboardScopeError(RuntimeError):
    """越权读写（scope 检查在 API 层；OS 级沙箱是 B5 的另一层）。"""


class BlackboardStateError(RuntimeError):
    """fail-closed：hash 不符 / index 不一致 / key 碰撞 / 找不到有效版本。"""


class BlackboardConflictError(RuntimeError):
    """rev_count 超过 revision_cap 等并发修订冲突。"""


# ── canonical JSON / 哈希 / key 规则（B5，本模块自带实现）────
def _nfc(obj: Any) -> Any:
    """递归 NFC 归一所有字符串（键与值），再交给 json.dumps。"""
    if isinstance(obj, str):
        return unicodedata.normalize("NFC", obj)
    if isinstance(obj, dict):
        return {(_nfc(k) if isinstance(k, str) else k): _nfc(v)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_nfc(x) for x in obj]
    return obj


def canonical_json(obj: Any) -> str:
    """canonical JSON：键排序 + NFC 归一 + 紧凑分隔符 + ensure_ascii=False。

    与 T1 的 ag_contract.canonical_json 语义一致但**各自独立实现**——
    两个并行工位互不 import，语义漂移由 T3 负向测试对拍兜住。
    """
    return json.dumps(_nfc(obj), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def key_dir_name(key: dict) -> str:
    """B5：key 目录名 = sha256(canonical_json(key)) 前 24 个 hex（12 字节）。

    目录名是纯哈希——**不含用户路径分量**，路径注入无从谈起；真实 key
    存目录内 key.txt，读时重算比对（碰撞守卫，见 _verify_key_dir）。
    """
    return sha256_hex(canonical_json(key))[:24]


# ── 常量 ─────────────────────────────────────────────────────
_KEY_FIELDS = ("provider_id", "consumer_id", "interface_name")
#: 单段安全名（unit_id / child_id / research 文件名）：字母数字开头，
#: 只许 [A-Za-z0-9._-]，不许 `/`、不许以 `.` 开头（掐掉 `..` 与隐藏文件）。
_SAFE_SEG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KEYDIR_RE = re.compile(r"^[0-9a-f]{24}$")
_VERSION_RE = re.compile(r"^v(\d+)\.json$")
#: 崩溃注入点（B7 表四点）；生产环境没有 AGENT_STACK_TEST，永不生效。
_FAILPOINTS = ("after_intent", "after_version", "after_index", "before_mark")
_TMP_PREFIX = ".bbtmp-"
#: B2/D6+D8 新布局（黑板根下）：派工信封与交付包目录。写入纪律（D6）：
#: dispatches 由控制面写（任何单元不得改自己的派工信封）；deliveries 由
#: 单元本人（经校验+程序重算 sha）或控制面写。目录**按需创建**，不动
#: _ensure_layout 的 B1 布局。
DISPATCHES_DIR = "dispatches"
DELIVERIES_DIR = "deliveries"


def _validate_key(key: Any) -> dict:
    """key 必须恰为 {provider_id, consumer_id, interface_name} 且全非空串。

    B5 的 key 是三元组的 canonical JSON，多一个字段 hash 就变——
    fail-closed 直接拒，不做宽容归一。
    """
    if not isinstance(key, dict):
        raise BlackboardStateError(
            "key 必须是 {provider_id, consumer_id, interface_name}")
    extra = set(key) - set(_KEY_FIELDS)
    if extra:
        raise BlackboardStateError(f"key 含未知字段 {sorted(extra)}（fail-closed）")
    out = {}
    for f in _KEY_FIELDS:
        v = key.get(f)
        if not isinstance(v, str) or not v.strip():
            raise BlackboardStateError(f"key.{f} 缺失或不是非空字符串（fail-closed）")
        out[f] = v
    return out


class Blackboard:
    """容器 Topic 的黑板。路径自持、锁自持、原子写自持，零外部依赖。"""

    def __init__(self, topic_dir: Path, unit_id: str = "controller",
                 revision_cap: int = 3) -> None:
        if not isinstance(unit_id, str) or not unit_id.strip():
            raise BlackboardStateError("unit_id 必须是非空字符串")
        if not isinstance(revision_cap, int) or revision_cap < 1:
            raise BlackboardStateError("revision_cap 必须 ≥ 1")
        self.topic_dir = Path(topic_dir)
        self.unit_id = unit_id
        self.revision_cap = int(revision_cap)
        self.root = self.topic_dir / "blackboard"
        self.contract_dir = self.root / "contract"
        self.intents_dir = self.contract_dir / "intents"
        self.outbox_dir = self.root / "outbox"
        self.skeleton_path = self.contract_dir / "skeleton.json"
        self.index_path = self.contract_dir / "index.json"
        self.events_path = self.outbox_dir / "events.jsonl"
        self.delivered_path = self.outbox_dir / "delivered.jsonl"
        self.manifest_path = self.root / "manifest.json"
        self.lock_path = self.root / ".lock"
        self._ensure_layout()

    # ── 布局 ─────────────────────────────────────────────
    def _ensure_layout(self) -> None:
        """§2.4 布局一次性建齐（幂等）。.lock 是专用稳定锁文件：
        open("a+") 持有、永不 rename（store/topic.py:121-141 的教训）。"""
        for d in (self.root, self.contract_dir, self.intents_dir,
                  self.outbox_dir, self.root / "proposals",
                  self.root / "research", self.root / "digest",
                  self.root / "progress", self.root / "usage",
                  self.root / "verdicts"):
            d.mkdir(parents=True, exist_ok=True)
        if not self.lock_path.exists():
            with open(self.lock_path, "a+", encoding="utf-8"):
                pass
            self._fsync_dir(self.root)

    # ── scope（B5/B8）────────────────────────────────────
    def _require_controller(self, action: str) -> None:
        if self.unit_id != "controller":
            raise BlackboardScopeError(
                f"{action} 仅 controller 可执行（当前 unit={self.unit_id!r}）")

    def _require_self_or_controller(self, owner: str, action: str) -> None:
        """普通单元只碰自己的数据；controller 全可读写。"""
        if self.unit_id != "controller" and self.unit_id != owner:
            raise BlackboardScopeError(
                f"{action} 越权：unit={self.unit_id!r} 不得访问 {owner!r} 的数据")

    @staticmethod
    def _safe_segment(name: Any, what: str) -> str:
        if not isinstance(name, str) or not _SAFE_SEG.match(name):
            raise BlackboardStateError(
                f"{what} 含非法路径分量：{name!r}（fail-closed）")
        return name

    # ── 锁（唯一锁：blackboard/.lock，永不 rename）───────
    @contextlib.contextmanager
    def _locked(self, exclusive: bool = True):
        """黑板的唯一锁。**锁文件与数据文件分开**：锁目标若被 os.replace
        换掉 inode，后到进程锁住的是孤儿 inode——以为自己拿到锁，其实没有
        （store/topic.py:121-141 注释原文教训，这里原样适用）。
        读用共享锁、写用独占锁；临界区全部是本地小文件读写，毫秒级。
        """
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as fh:
            FILELOCK.lock(fh, exclusive=exclusive)
            try:
                yield
            finally:
                FILELOCK.unlock(fh)

    # ── durability 原语（实现收口在 ports/state，本类不维护第二份）────
    @staticmethod
    def _fsync_dir(path: Path) -> None:
        """父目录 fsync（B0a U2 缺口清单的标准补法）。失败即抛（fail-closed）。"""
        fsync_dir(path)

    def _write_atomic(self, path: Path, text: str) -> None:
        """tmp + fsync(文件) + os.replace + fsync(父目录)。崩溃不留半截文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=_TMP_PREFIX)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        self._fsync_dir(path.parent)

    def _append_line(self, path: Path, obj: dict) -> None:
        """jsonl 追加一行：write → flush → fsync（每行落盘）。
        首次创建的文件补父目录 fsync（新 inode 需要目录项落盘）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists()
        with open(path, "a", encoding="utf-8") as f:
            f.write(canonical_json(obj) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if fresh:
            self._fsync_dir(path.parent)

    @staticmethod
    def _read_lines(path: Path) -> list[dict]:
        """jsonl 容错读：坏行跳过不丢历史（ports/state.py:96-107 同款纪律）。
        日志文件宽容、状态文件（index/intent/v 文件）fail-closed——分工见 _read_json。"""
        try:
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError):
            return []
        rows: list[dict] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:  # noqa: swallow（坏行跳过，不因为一行坏掉丢整份队列；只宽容日志类 jsonl，状态文件走 fail-closed 的 _read_json）
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def _read_json(self, path: Path) -> Any | None:
        """状态文件读：缺失 → None；损坏 → StateError（fail-closed）。
        与 JsonState 的"坏文件当没有"相反——黑板是事务状态，静默回默认
        会把崩溃恢复引向错误分支。"""
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as e:
            raise BlackboardStateError(f"读取 {path.name} 失败：{e}") from e
        try:
            return json.loads(text)
        except ValueError as e:
            raise BlackboardStateError(
                f"{path.name} 不是合法 JSON（fail-closed）：{e}") from e

    # ── key 目录与碰撞守卫（B5）──────────────────────────
    def _key_parts(self, key: Any) -> tuple[dict, str, str, Path]:
        k = _validate_key(key)
        canon = canonical_json(k)
        kd = key_dir_name(k)
        return k, canon, kd, self.contract_dir / kd

    def _verify_key_dir(self, kd_path: Path, canon: str) -> None:
        """碰撞守卫：sha256[:24] 只有 12 字节，理论上可撞；key.txt 存完整
        canonical JSON，每次访问重算比对，不符即 StateError——绝不静默复用。"""
        kt = kd_path / "key.txt"
        try:
            stored = kt.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            raise BlackboardStateError(
                f"key 目录 {kd_path.name} 缺 key.txt（fail-closed）") from None
        except OSError as e:
            raise BlackboardStateError(f"读 key.txt 失败：{e}") from e
        if stored != canon:
            raise BlackboardStateError(
                f"key 碰撞守卫触发：{kd_path.name}/key.txt 与重算 canonical 不一致")

    def _ensure_key_dir(self, kd_path: Path, canon: str) -> None:
        kd_path.mkdir(parents=True, exist_ok=True)
        if not (kd_path / "key.txt").exists():
            self._write_atomic(kd_path / "key.txt", canon + "\n")
        else:
            self._verify_key_dir(kd_path, canon)

    def _intent_path(self, kd: str, version: int) -> Path:
        return self.intents_dir / f"{kd}-v{version}.json"

    def _v_path(self, kd: str, version: int) -> Path:
        return self.contract_dir / kd / f"v{version}.json"

    # ── index / intent 读侧 ──────────────────────────────
    def _read_index(self) -> dict:
        idx = self._read_json(self.index_path)
        if idx is None:
            return {"keys": {}, "epoch": 0}
        if (not isinstance(idx, dict)
                or not isinstance(idx.get("keys"), dict)
                or not isinstance(idx.get("epoch"), int)):
            raise BlackboardStateError("index.json 结构损坏（fail-closed）")
        for canon, entry in idx["keys"].items():
            if (not isinstance(entry, dict)
                    or not isinstance(entry.get("current"), int)):
                raise BlackboardStateError(
                    f"index entry 损坏：{str(canon)[:48]}（fail-closed）")
        return idx

    def _check_intent_shape(self, intent: dict, kd: str, version: int,
                            rev_expected: int | None) -> None:
        if intent.get("key_dir") != kd or intent.get("version") != version:
            raise BlackboardStateError(
                f"intent 与索引位置不一致（kd={kd} v{version}，fail-closed）")
        if rev_expected is not None and intent.get("rev_count") != rev_expected:
            raise BlackboardStateError(
                f"intent.rev_count 与 index 不一致（v{version}，fail-closed）")

    def _effective_version(self, kd: str, entry: dict) -> int | None:
        """B7 有效版本判定：current 的 intent 必须 committed；
        current 指向 pending → 回退最近一个 committed；无已提交 → None；
        index 指向的 intent 缺失 → StateError（fail-closed）。"""
        cur = int(entry["current"])
        intent = self._read_json(self._intent_path(kd, cur))
        if intent is None:
            raise BlackboardStateError(
                f"index.current 指向 v{cur} 但 intent 缺失（fail-closed）")
        if intent.get("status") == "committed":
            self._check_intent_shape(intent, kd, cur, entry.get("rev_count"))
            return cur
        # pending → 回退上一 committed（B7：未决版本对读者不存在）
        for v in range(cur - 1, 0, -1):
            prev = self._read_json(self._intent_path(kd, v))
            if prev is not None and prev.get("status") == "committed":
                self._check_intent_shape(prev, kd, v, None)
                return v
        return None

    def _load_payload(self, kd: str, version: int, intent: dict) -> dict:
        payload = self._read_json(self._v_path(kd, version))
        if not isinstance(payload, dict):
            raise BlackboardStateError(
                f"v{version} 文件缺失或损坏（fail-closed）")
        if sha256_hex(canonical_json(payload)) != intent.get("payload_sha256"):
            raise BlackboardStateError(
                f"v{version} 内容 hash 与 intent 不符（fail-closed）")
        return payload

    def _find_committed_sha(self, kd: str, current: int,
                            payload_sha: str) -> int | None:
        for v in range(current, 0, -1):
            it = self._read_json(self._intent_path(kd, v))
            if (it is not None and it.get("status") == "committed"
                    and it.get("payload_sha256") == payload_sha):
                return v
        return None

    def _pending_intents(self, kd: str) -> list[str]:
        out = []
        for p in sorted(self.intents_dir.glob(f"{kd}-v*.json")):
            it = self._read_json(p)
            if isinstance(it, dict) and it.get("status") == "prepared":
                out.append(p.name)
        return out

    # ── 读 API（公共 contract/index，任何 unit 可读）──────
    def read_current(self, key: dict) -> dict | None:
        """读 key 的有效版本（B7 语义，见类 docstring）。从未上过黑板 → None。"""
        k, canon, kd, kd_path = self._key_parts(key)
        with self._locked(exclusive=False):
            if not kd_path.exists():
                return None  # 该 key 从未提交过
            self._verify_key_dir(kd_path, canon)
            entry = self._read_index()["keys"].get(canon)
            if entry is None:
                return None
            ver = self._effective_version(kd, entry)
            if ver is None:
                return None  # 有 pending 无已提交：有效 current 为空
            return self._load_payload(kd, ver,
                                      self._read_json(self._intent_path(kd, ver)))

    def read_skeleton(self) -> dict | None:
        """读 skeleton（含 version+hash），内容 sha 重算比对（fail-closed）。"""
        with self._locked(exclusive=False):
            rec = self._read_json(self.skeleton_path)
        if rec is None:
            return None
        if (not isinstance(rec, dict) or not isinstance(rec.get("spec"), dict)
                or not isinstance(rec.get("version"), int)
                or not isinstance(rec.get("sha256"), str)):
            raise BlackboardStateError("skeleton.json 结构损坏（fail-closed）")
        if sha256_hex(canonical_json(rec["spec"])) != rec["sha256"]:
            raise BlackboardStateError("skeleton 内容 hash 不符（fail-closed）")
        return rec

    def check_pins(self, pins: dict) -> list[str]:
        """B8：对照 effective current 检查消费方手里的 pin，返回 stale 列表。

        pin 形状：{<key canonical JSON 串 或 key_dir 24hex>: 版本int 或
        {"version": int}}；返回 stale 的 key canonical JSON 串。规则：
        pin 版本 ≠ 有效 current → stale；key 未上过黑板 → 也算 stale
        （消费方引用了一个本黑板不存在的东西，fail-closed 方向）。
        """
        stale: list[str] = []
        with self._locked(exclusive=False):
            idx = self._read_index()
            for raw, val in pins.items():
                version = val.get("version") if isinstance(val, dict) else val
                if not isinstance(version, int) or isinstance(version, bool):
                    raise BlackboardStateError(f"pin 版本必须是 int：{raw!r}")
                if isinstance(raw, str) and _KEYDIR_RE.match(raw):
                    kd_path = self.contract_dir / raw
                    stored = self._read_json(kd_path / "key.txt")
                    if not isinstance(stored, dict):
                        stale.append(raw)  # key 目录都没建过：必然 stale
                        continue
                    key_dict = _validate_key(stored)
                    if key_dir_name(key_dict) != raw:
                        raise BlackboardStateError(
                            f"key_dir {raw} 与 key.txt 重算不符（碰撞守卫）")
                elif isinstance(raw, str):
                    try:
                        key_dict = _validate_key(json.loads(raw))
                    except (ValueError, BlackboardStateError) as e:
                        raise BlackboardStateError(
                            f"pin key 无法解析：{str(raw)[:48]}") from e
                else:
                    raise BlackboardStateError(
                        "pin key 必须是 canonical JSON 串或 key_dir 24hex")
                canon = canonical_json(key_dict)
                entry = idx["keys"].get(canon)
                if entry is None:
                    stale.append(canon)
                    continue
                kd = key_dir_name(key_dict)
                if not (self.contract_dir / kd).exists():
                    stale.append(canon)
                    continue
                self._verify_key_dir(self.contract_dir / kd, canon)
                eff = self._effective_version(kd, entry)
                if eff is None or eff != version:
                    stale.append(canon)
        return stale

    # ── 写 API：skeleton ─────────────────────────────────
    def write_skeleton(self, spec: dict) -> dict:
        """skeleton 乐观写入（仅 controller）。

        spec 可带 "version" 字段充当 expected_version（乐观锁）：与当前
        版本不等 → BlackboardConflictError。同内容（canonical sha 相等）
        重复写幂等不 bump（B5）；否则版本 +1 原子落盘。
        """
        self._require_controller("write_skeleton")
        if not isinstance(spec, dict) or not spec:
            raise BlackboardStateError("spec 必须是非空 dict")
        expected = spec.get("version")
        content = {k: v for k, v in spec.items() if k != "version"}
        content_sha = sha256_hex(canonical_json(content))
        with self._locked(exclusive=True):  # ── 短临界区：读改写一个文件 ──
            cur = self._read_json(self.skeleton_path)
            if cur is not None:
                if (not isinstance(cur, dict)
                        or not isinstance(cur.get("spec"), dict)
                        or not isinstance(cur.get("version"), int)):
                    raise BlackboardStateError(
                        "skeleton.json 结构损坏（fail-closed）")
                if cur.get("sha256") == content_sha:
                    return cur  # 同内容幂等：版本不增
                if expected is not None and expected != cur["version"]:
                    raise BlackboardConflictError(
                        f"skeleton 乐观冲突：expected_version={expected}，"
                        f"当前={cur['version']}")
                new_ver = cur["version"] + 1
            else:
                if expected is not None and expected != 0:
                    raise BlackboardConflictError(
                        f"skeleton 乐观冲突：expected_version={expected}，"
                        f"当前无版本")
                new_ver = 1
            rec = {"version": new_ver, "spec": content, "sha256": content_sha}
            self._write_atomic(self.skeleton_path, canonical_json(rec) + "\n")
        return rec

    # ── 写 API：research / digest / proposal ─────────────
    def write_research(self, name: str, text: str) -> Path:
        """研究笔记写入 research/<自己>/（仅本人 unit）。

        sidecar meta 标记 source=external_untrusted + sha256：研究材料是
        外部不可信输入（B5），消费方读到时按不可信对待、hash 可校验。
        """
        owner = self._safe_segment(self.unit_id, "unit_id")
        fname = self._safe_segment(name, "research 文件名")
        if not isinstance(text, str):
            raise BlackboardStateError("research 内容必须是 str")
        d = self.root / "research" / owner
        path = d / fname
        self._write_atomic(path, text)
        self._write_atomic(d / f"{fname}.meta.json", canonical_json({
            "source": "external_untrusted",
            "sha256": sha256_hex(text),
            "bytes": len(text.encode("utf-8")),
        }) + "\n")
        return path

    def read_research(self, child_id: str, name: str) -> str:
        """读 research/<child_id>/<name>（scope：本人或 controller）。
        文件不存在 → ""（尚未产出是常态）；meta 存在且 hash 不符 → StateError。"""
        self._require_self_or_controller(child_id, "read_research")
        self._safe_segment(child_id, "child_id")
        fname = self._safe_segment(name, "research 文件名")
        path = self.root / "research" / child_id / fname
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError as e:
            raise BlackboardStateError(f"读 research 失败：{e}") from e
        meta = self._read_json(path.parent / f"{fname}.meta.json")
        if meta is not None and meta.get("sha256") != sha256_hex(text):
            raise BlackboardStateError(
                "research 内容与 meta hash 不符（fail-closed）")
        return text

    def write_digest(self, child_id: str, text: str) -> Path:
        """digest/<child_id>.md（仅本人或 controller）。原子写+双 fsync。"""
        self._require_self_or_controller(child_id, "write_digest")
        self._safe_segment(child_id, "child_id")
        if not isinstance(text, str):
            raise BlackboardStateError("digest 内容必须是 str")
        p = self.root / "digest" / f"{child_id}.md"
        self._write_atomic(p, text)
        return p

    def write_proposal(self, key: dict, payload: dict) -> Path:
        """planner 署名材料（仅 controller）：proposals/<key-dir>.json。
        记 key + payload + payload_sha256 + written_by，供 commit_contract 引用。"""
        self._require_controller("write_proposal")
        k, _canon, kd, _kd_path = self._key_parts(key)
        if not isinstance(payload, dict) or not payload:
            raise BlackboardStateError("proposal payload 必须是非空 dict")
        rec = {"key": k, "payload": payload,
               "payload_sha256": sha256_hex(canonical_json(payload)),
               "written_by": self.unit_id}
        p = self.root / "proposals" / f"{kd}.json"
        self._write_atomic(p, canonical_json(rec) + "\n")
        return p

    # ── 写 API：progress / usage / manifest ──────────────
    def record_progress(self, unit_id: str, row: dict) -> None:
        """progress/<unit>.json 追加一行（仅本人或 controller）。
        读-改-写整文件走锁内短临界区 + 原子替换（单文件状态不是 jsonl）。"""
        self._require_self_or_controller(unit_id, "record_progress")
        u = self._safe_segment(unit_id, "unit_id")
        if not isinstance(row, dict) or not row:
            raise BlackboardStateError("progress row 必须是非空 dict")
        with self._locked(exclusive=True):  # ── 短临界区：单文件读改写 ──
            p = self.root / "progress" / f"{u}.json"
            data = self._read_json(p)
            if data is None:
                data = {"unit_id": u, "rows": []}
            if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
                raise BlackboardStateError(
                    f"progress/{u}.json 结构损坏（fail-closed）")
            data["rows"].append(row)
            self._write_atomic(p, canonical_json(data) + "\n")

    def record_usage(self, unit_id: str, row: dict) -> None:
        """usage/<unit>.jsonl 追加一行（仅本人或 controller）。
        每行 write+flush+fsync；计量行丢一条等于那笔用量没发生过。"""
        self._require_self_or_controller(unit_id, "record_usage")
        u = self._safe_segment(unit_id, "unit_id")
        if not isinstance(row, dict) or not row:
            raise BlackboardStateError("usage row 必须是非空 dict")
        with self._locked(exclusive=True):  # ── 短临界区：单行追加 ──
            self._append_line(self.root / "usage" / f"{u}.jsonl", row)

    def manifest_record(self, entry: dict) -> None:
        """manifest.json 追加 {path,sha256,source}（仅 controller，R11 溯源链）。"""
        self._require_controller("manifest_record")
        if not isinstance(entry, dict):
            raise BlackboardStateError("manifest entry 必须是 dict")
        for f in ("path", "sha256", "source"):
            if not isinstance(entry.get(f), str) or not entry[f].strip():
                raise BlackboardStateError(
                    f"manifest entry.{f} 缺失（fail-closed）")
        with self._locked(exclusive=True):  # ── 短临界区：单文件读改写 ──
            data = self._read_json(self.manifest_path)
            if data is None:
                data = {"entries": []}
            if (not isinstance(data, dict)
                    or not isinstance(data.get("entries"), list)):
                raise BlackboardStateError("manifest.json 结构损坏（fail-closed）")
            data["entries"].append(entry)
            self._write_atomic(self.manifest_path, canonical_json(data) + "\n")

    # ── commit_contract：B7 十步本地事务 ─────────────────
    @staticmethod
    def _failpoint(name: str) -> None:
        """崩溃注入：AGENT_STACK_TEST=1 且 AGENT_STACK_BB_FAILPOINT=<name>
        时 os._exit(9)——真 kill-9 语义：不跑任何 finally/清理，flock 由
        内核释放，磁盘停留在崩溃当时的确切形状。生产环境无 AGENT_STACK_TEST，
        本函数永远直接返回。"""
        assert name in _FAILPOINTS  # 注入点白名单；-O 下剥除，不影响生产
        if (os.environ.get("AGENT_STACK_TEST") == "1"
                and os.environ.get("AGENT_STACK_BB_FAILPOINT") == name):
            os._exit(9)

    def commit_contract(self, key: dict, payload: dict) -> dict:
        """B7 十步本地事务（仅 controller；仅 L2 锁）。

        步骤（锁内 4-8，全为毫秒级本地文件操作；锁外 9-10）：
          1 校验 payload 与 key 三元组一致、payload 必须带 evidence_sha256
          2 同 payload（canonical sha 相等）幂等返回现有版本，版本不增
          3 rev_count ≥ revision_cap → BlackboardConflictError
          4 intent prepared（payload hash/new/prev/index entry/epoch/outbox
            事件全量落盘——事件先随 intent 持久，投递可事后补）
          5 写 v<n>.json（fsync+父目录）
          6 index 原子替换（fsync+父目录）
          7 intent→committed（fsync）——唯一线性化点
          8 解锁
          9 outbox 事件追加 events.jsonl（解锁后；崩溃窗口由 reconcile/
            deliver_outbox 从 committed intent 的 outbox_events 补齐）
         10 失败点由 reconcile 兜底（崩溃矩阵见 reconcile）

        存在未决（prepared）intent 时拒绝提交并要求先 reconcile——
        这是崩溃矩阵与正常提交之间的 fail-closed 闸门。
        """
        self._require_controller("commit_contract")
        k, canon, kd, kd_path = self._key_parts(key)
        if not isinstance(payload, dict) or not payload:
            raise BlackboardStateError("payload 必须是非空 dict")
        for f in _KEY_FIELDS:
            if payload.get(f) != k[f]:
                raise BlackboardStateError(
                    f"payload.{f} 与 key 三元组不一致（fail-closed）")
        ev = payload.get("evidence_sha256")
        if not isinstance(ev, str) or not ev.strip():
            raise BlackboardStateError(
                "payload.evidence_sha256 缺失（B7 fail-closed）")
        payload_sha = sha256_hex(canonical_json(payload))

        with self._locked(exclusive=True):
            # ── 短临界区开始（B7 第 4-8 步；持锁禁投递/等待/信号）──
            self._ensure_key_dir(kd_path, canon)
            idx = self._read_index()
            entry = idx["keys"].get(canon)
            current = int(entry["current"]) if entry else 0
            rev_count = int(entry.get("rev_count", 0)) if entry else 0

            pending = self._pending_intents(kd)
            if pending:
                raise BlackboardStateError(
                    f"key {kd} 存在未决 intent {pending}，先 reconcile 再提交")

            # 第 2 步：同 sha 幂等（含"回到旧版本内容"的去重，版本不增）
            if current:
                same = self._find_committed_sha(kd, current, payload_sha)
                if same is not None:
                    return {"key": k, "key_dir": kd, "version": same,
                            "idempotent": True, "rev_count": rev_count,
                            "epoch": int(idx.get("epoch", 0)),
                            "payload_sha256": payload_sha, "events": []}

            # 第 3 步：cap 闸
            if rev_count >= self.revision_cap:
                raise BlackboardConflictError(
                    f"key {kd} rev_count={rev_count} 已达 "
                    f"revision_cap={self.revision_cap}，拒绝修订")

            # 第 4 步：intent prepared（事件全量随 intent 持久）
            new_version = current + 1
            new_rev = rev_count + 1
            epoch = int(idx.get("epoch", 0)) + 1
            event = {
                "event_id": sha256_hex(canonical_json(
                    {"action": "invalidate_stale", "key": k,
                     "version": new_version}))[:24],
                "key": k,
                "version": new_version,
                "action": "invalidate_stale",
                # B1 无 roster：广播；消费方以 check_pins 判定自己是否受影响
                "target_unit": "*",
                "created_seq": epoch,
            }
            intent = {
                "key": k, "key_dir": kd, "version": new_version,
                "payload_sha256": payload_sha, "prev_version": current,
                "rev_count": new_rev, "epoch": epoch,
                "outbox_events": [event], "status": "prepared",
            }
            intent_path = self._intent_path(kd, new_version)
            self._write_atomic(intent_path, canonical_json(intent) + "\n")
            self._failpoint("after_intent")

            # 第 5 步：v<n>.json（fsync+父目录）
            self._write_atomic(self._v_path(kd, new_version),
                               canonical_json(payload) + "\n")
            self._failpoint("after_version")

            # 第 6 步：index 原子替换（epoch 单调 +1，防 ABA）
            new_idx = {"keys": dict(idx["keys"]), "epoch": epoch}
            new_idx["keys"][canon] = {"current": new_version,
                                      "rev_count": new_rev}
            self._write_atomic(self.index_path, canonical_json(new_idx) + "\n")
            self._failpoint("after_index")

            # 第 7 步：intent→committed——唯一线性化点，此后读者与
            # 崩溃恢复一律看到"已提交"。
            committed = dict(intent, status="committed")
            self._failpoint("before_mark")
            self._write_atomic(intent_path, canonical_json(committed) + "\n")
            # ── 短临界区结束（第 8 步解锁由 with 收尾）──

        # 第 9 步：outbox 事件持久（**锁外**：投递永不进临界区）。
        # 事件已随 intent 持久（第 4 步），此处追加失败/崩溃 → reconcile
        # 或 deliver_outbox 从 committed intent 补齐（按 event_id 幂等）。
        self._append_line(self.events_path, event)
        return {"key": k, "key_dir": kd, "version": new_version,
                "idempotent": False, "rev_count": new_rev, "epoch": epoch,
                "payload_sha256": payload_sha, "events": [event["event_id"]]}

    # ── deliver_outbox：event_id 幂等投递 ────────────────
    def _backfill_events(self) -> int:
        """把 committed intent 里尚未入队的事件补进 events.jsonl。
        覆盖两个崩溃窗口：提交后、追加前死掉；以及运维直接绕过 commit。"""
        seen = {r.get("event_id") for r in self._read_lines(self.events_path)}
        n = 0
        for ip in sorted(self.intents_dir.glob("*.json")):
            it = self._read_json(ip)
            if not isinstance(it, dict) or it.get("status") != "committed":
                continue
            for ev in it.get("outbox_events") or []:
                if not isinstance(ev, dict):
                    continue
                eid = ev.get("event_id")
                if eid and eid not in seen:
                    self._append_line(self.events_path, ev)
                    seen.add(eid)
                    n += 1
        return n

    def deliver_outbox(self, limit: int = 64) -> int:
        """outbox 幂等投递（仅 controller；B1 形态：无真实下游，投递=记完成）。

        events.jsonl 是待投递队列；delivered.jsonl 是幂等账（event_id 一次
        一行）。重复调用/崩溃重放都不会让同一事件生效两次。stale 的判定
        本身由消费方 check_pins 完成（pin ≠ effective current）——事件行带
        key+version，消费方重放 delivered.jsonl 即可重建 stale 视图。
        返回本次新投递的事件数。
        """
        self._require_controller("deliver_outbox")
        if not isinstance(limit, int) or limit < 1:
            limit = 1
        delivered = 0
        with self._locked(exclusive=True):  # ── 短临界区：补投+记账 ──
            self._backfill_events()  # 兜底补投（幂等，仅 committed intent）
            rows = self._read_lines(self.events_path)
            done = {r.get("event_id")
                    for r in self._read_lines(self.delivered_path)}
            for row in rows:
                if delivered >= limit:
                    break
                eid = row.get("event_id")
                if not eid or eid in done:
                    continue
                rec = {
                    "event_id": eid,
                    "key": row.get("key"),
                    "version": row.get("version"),
                    "action": row.get("action"),
                    "target_unit": row.get("target_unit"),
                    "delivered_seq": len(done) + delivered + 1,
                }
                self._append_line(self.delivered_path, rec)
                done.add(eid)
                delivered += 1
        return delivered

    def _reconcile_intent(self, ip, it: dict, idx: dict, report: dict) -> dict:
        """单个 intent 的崩溃矩阵处置；返回可能更新过的 index。"""
        if not isinstance(it, dict) or not isinstance(it.get("key_dir"), str) \
                or not isinstance(it.get("version"), int):
            raise BlackboardStateError(
                f"intent {ip.name} 结构损坏（fail-closed）")
        if not isinstance(it.get("key"), dict):
            raise BlackboardStateError(
                f"intent {ip.name} 缺 key（fail-closed）")
        kd = it["key_dir"]
        ver = it["version"]
        canon = canonical_json(it["key"])
        entry = idx["keys"].get(canon)
        cur = int(entry["current"]) if entry else 0
        v_path = self._v_path(kd, ver)

        if it.get("status") == "committed":
            # 已提交：index 必须已指向它或更晚版本（线性化次序：
            # mark 晚于 index 写）。index 落后 = 不可恢复损坏。
            if entry is None or cur < ver:
                raise BlackboardStateError(
                    f"intent {ip.name} 已 committed 但 index.current="
                    f"{cur} 不一致（fail-closed）")
            return idx

        # ── prepared intent：按崩溃矩阵处置 ──
        if cur > ver:
            # 防御分支（正常流程不可达：pending intent 期间新提交
            # 被拒）：事务已被超越 → 全量 abort，不留不可引用版本。
            with contextlib.suppress(OSError):
                ip.unlink()
            with contextlib.suppress(OSError):
                v_path.unlink()
            report["aborted"].append({"key_dir": kd, "version": ver})
            return idx

        payload = self._read_json(v_path)
        sha_ok = (isinstance(payload, dict)
                  and sha256_hex(canonical_json(payload))
                  == it.get("payload_sha256"))
        if sha_ok and cur == ver:
            # after_index / before_mark：index 已指新版本，只补 mark
            self._write_atomic(
                ip, canonical_json(dict(it, status="committed")) + "\n")
            report["rolled_forward"].append(
                {"key_dir": kd, "version": ver, "index_updated": False})
        elif sha_ok:
            # after_version：v 文件完好，rollforward 补 index + 补 mark
            new_epoch = max(int(idx.get("epoch", 0)) + 1,
                            int(it.get("epoch", 0)))
            new_idx = {"keys": dict(idx["keys"]), "epoch": new_epoch}
            new_idx["keys"][canon] = {
                "current": ver,
                "rev_count": int(it.get("rev_count", 0))}
            self._write_atomic(self.index_path,
                               canonical_json(new_idx) + "\n")
            idx = new_idx
            self._write_atomic(
                ip, canonical_json(dict(it, status="committed")) + "\n")
            report["rolled_forward"].append(
                {"key_dir": kd, "version": ver, "index_updated": True})
        else:
            # after_intent：v 文件缺失/损坏。index 未指向它 → abort；
            # index 已指向它 → v 丢了还声称已提交，不可恢复。
            if entry is not None and cur == ver:
                raise BlackboardStateError(
                    f"index.current=v{ver} 但 v 文件损坏且 intent "
                    f"未提交（fail-closed）")
            with contextlib.suppress(OSError):
                ip.unlink()
            report["aborted"].append({"key_dir": kd, "version": ver})
        return idx

    def _sweep_orphan_versions(self, idx: dict, report: dict) -> None:
        """清扫无 intent 引用且高于 current 的 v 文件，并校验 key 目录。"""
        for kd_dir in sorted(self.contract_dir.iterdir()):
            if (not kd_dir.is_dir() or kd_dir.name == "intents"
                    or not _KEYDIR_RE.match(kd_dir.name)):
                continue
            stored = self._read_json(kd_dir / "key.txt")
            if not isinstance(stored, dict):
                raise BlackboardStateError(
                    f"key 目录 {kd_dir.name} 缺 key.txt（fail-closed）")
            k_dir_key = _validate_key(stored)
            canon_dir = canonical_json(k_dir_key)
            self._verify_key_dir(kd_dir, canon_dir)
            entry = idx["keys"].get(canon_dir)
            cur = int(entry["current"]) if entry else 0
            for vf in sorted(kd_dir.glob("v*.json")):
                m = _VERSION_RE.match(vf.name)
                if not m:
                    raise BlackboardStateError(
                        f"key 目录 {kd_dir.name} 出现意外文件 {vf.name}"
                        f"（fail-closed）")
                v = int(m.group(1))
                has_intent = self._intent_path(kd_dir.name, v).exists()
                if v <= cur and not has_intent:
                    raise BlackboardStateError(
                        f"index.current={cur} 覆盖 v{v} 但其 intent 缺失"
                        f"（fail-closed）")
                if v > cur and not has_intent:
                    vf.unlink()
                    report["orphan_versions_removed"].append(
                        f"{kd_dir.name}/v{v}")

    # ── reconcile：崩溃矩阵逐点收敛（幂等可重入）─────────
    def reconcile(self) -> dict:
        """规格修订版 §B7 崩溃矩阵。逐点处置（fp=AGENT_STACK_BB_FAILPOINT）：

        | 崩溃点         | 磁盘形状                              | 处置 |
        |----------------|--------------------------------------|------|
        | after_intent   | prepared intent，无 v 文件，index 旧  | abort：删 intent，index 不动 |
        | after_version  | prepared intent + v 文件，index 旧    | rollforward：补 index + 补 mark |
        | after_index    | prepared intent + v 文件，index 已指新 | rollforward：只补 mark |
        | before_mark    | 同 after_index（线性化点前一瞬）       | rollforward：只补 mark |
        | （已 committed）| ——                                   | 仅补投事件（幂等） |

        另清扫：崩溃残留的 .bbtmp-* 临时文件；无 intent 引用且高于
        current 的 v 文件（不可引用版本，不留尸体）。返回报告 dict，
        第二次调用应全空（幂等）。
        """
        self._require_controller("reconcile")
        report: dict = {"aborted": [], "rolled_forward": [],
                        "events_backfilled": 0, "tmp_cleaned": 0,
                        "orphan_versions_removed": [], "scanned_intents": 0}
        with self._locked(exclusive=True):  # ── 短临界区：逐 intent 处置 ──
            # 崩溃残留临时文件：持锁期间不存在并发写者，凡 .bbtmp-* 皆残骸
            for tmp in sorted(self.root.rglob(f"{_TMP_PREFIX}*")):
                with contextlib.suppress(OSError):
                    tmp.unlink()
                report["tmp_cleaned"] += 1

            idx = self._read_index()
            for ip in sorted(self.intents_dir.glob("*.json")):
                report["scanned_intents"] += 1
                it = self._read_json(ip)
                idx = self._reconcile_intent(ip, it, idx, report)

            # 不可引用版本清扫：无 intent 引用且高于 current 的 v 文件。
            self._sweep_orphan_versions(idx, report)

            # 补投：mark 之后、events.jsonl 追加之前崩溃的窗口
            report["events_backfilled"] = self._backfill_events()
        return report

    # ── B2/U3：派工信封 / 交付包 / 单元检查面（D4/D6/D8）──────────────
    # 只追加不改 B1：新布局 dispatches/ deliveries/ 挂黑板根下、按需创建
    # （不动 _ensure_layout）；异常复用 ScopeError/StateError，不新增。

    @staticmethod
    def _ledger_segment(name: Any, what: str) -> str:
        """新账本布局文件名的路径安全清洗（禁 ../、禁绝对路径、禁非法字符）。

        与 _safe_segment 同一正则（_SAFE_SEG：字母数字开头，只许
        [A-Za-z0-9._-]），但按任务书要求**抛 BlackboardScopeError**——路径
        注入按越权处理：`/` 开头（绝对路径）、含 `/`（../ 与跨目录）、以
        `.` 开头（.. 与隐藏文件）、反斜杠等字符类外字符一律拒。
        """
        if not isinstance(name, str) or not _SAFE_SEG.match(name):
            raise BlackboardScopeError(
                f"{what} 含非法路径分量：{name!r}"
                "（fail-closed：禁 ../、禁绝对路径、禁非法字符）")
        return name

    def write_dispatch(self, rec: dict) -> Path:
        """派工信封落账（D6）：dispatches/<unit_id>-<dispatch_id>.json。

        **仅 controller**（D6 写入纪律：dispatches 由控制面在 planner 派发
        时写；任何单元不得改自己的派工信封——普通 unit 调用一律
        ScopeError）。rec 先过 validate_dispatch fail-closed 校验（违规 →
        StateError，违规码随异常消息带出）；unit_id/dispatch_id 经
        _ledger_segment 清洗（非法分量 → ScopeError）。落盘复用
        _write_atomic（tmp+fsync 文件+os.replace+fsync 父目录）；同
        dispatch_id 重写 = 原子覆盖（dispatch_id 是幂等键）。
        """
        self._require_controller("write_dispatch")
        if not isinstance(rec, dict):
            raise BlackboardStateError("dispatch record 必须是 dict")
        violations = validate_dispatch(rec)
        if violations:
            raise BlackboardStateError(
                f"dispatch 校验失败（fail-closed）：{'；'.join(violations)}")
        u = self._ledger_segment(rec.get("unit_id"), "unit_id")
        d = self._ledger_segment(rec.get("dispatch_id"), "dispatch_id")
        path = self.root / DISPATCHES_DIR / f"{u}-{d}.json"
        self._write_atomic(path, canonical_json(rec) + "\n")
        return path

    def read_dispatch(self, unit_id: str, dispatch_id: str) -> dict:
        """读派工信封（D6）：controller 全读；普通 unit 只读派发给自己的
        信封（单元读自己的输入信封是合理的——D6）。

        读别人的 → ScopeError；unit_id/dispatch_id 非法分量 → ScopeError；
        信封不存在 → StateError（fail-closed：派发先于单元运行，"读到不
        存在"说明调用方在问一件没被派发的事，静默回 {} 会把错误分支伪装
        成正常）；内容与文件名不符 → StateError（_verify_key_dir 同款
        碰撞守卫纪律）。
        """
        self._require_self_or_controller(unit_id, "read_dispatch")
        u = self._ledger_segment(unit_id, "unit_id")
        d = self._ledger_segment(dispatch_id, "dispatch_id")
        row = self._read_json(self.root / DISPATCHES_DIR / f"{u}-{d}.json")
        if row is None:
            raise BlackboardStateError(
                f"dispatch 不存在：{DISPATCHES_DIR}/{u}-{d}.json（fail-closed）")
        if (not isinstance(row, dict) or row.get("unit_id") != u
                or row.get("dispatch_id") != d):
            raise BlackboardStateError(
                f"dispatch 内容与文件名不符（碰撞守卫）：{u}-{d}.json")
        return row

    def write_delivery(self, env: dict, base_dir: Path) -> Path:
        """交付包落盘（D4）：deliveries/<unit_id>.json。controller 或该
        unit 本人（经控制面）。

        fail-closed 三道闸（顺序即防线）：
          1 形状：validate_envelope（违规 → StateError，违规码随消息带出）；
          2 scope：仅 controller 或 unit_id 本人（写别人的交付 → ScopeError）；
          3 **sha 程序重算**（D4"不许自报"）：先做 base_dir 边界校验——
            files[].path 本身是符号链接 → StateError（D8 父控纪律：交付件
            不许是链接）；realpath（resolve 归一 base_dir 与
            base_dir/rel 两端）不在 base_dir 之下 → StateError（symlink
            逃逸 fail-closed，B2 负向 D4 登记）。再对实际文件逐个算
            sha256 与 env.files[].sha256 自报值比对，不符/文件不可读 →
            StateError。base_dir 是单元工作区根（D8 新布局
            `<worktrees>/<root>/<branch>/<unit>` 挂载点，调用方注入，
            相对路径先 resolve 归一；files[].path 已由 validate_envelope
            保证是 base_dir 下的 POSIX 相对路径）。bytes 字段不复验
            （D4 只钉 sha，复验留给 verify 消费方）。
        """
        if not isinstance(env, dict):
            raise BlackboardStateError("delivery envelope 必须是 dict")
        violations = validate_envelope(env)
        if violations:
            raise BlackboardStateError(
                f"delivery 校验失败（fail-closed）：{'；'.join(violations)}")
        u = self._ledger_segment(env["unit_id"], "unit_id")
        self._require_self_or_controller(u, "write_delivery")
        if not isinstance(base_dir, (str, Path)):
            raise BlackboardStateError("base_dir 必须是 Path 或 str")
        base_resolved = Path(base_dir).resolve()
        for f in env["files"]:
            rel = f["path"]
            link = base_resolved / rel
            if link.is_symlink():
                raise BlackboardStateError(
                    f"delivery.files 项是符号链接：{rel}"
                    "（D8 父控纪律：交付件不许是链接，fail-closed）")
            target = link.resolve()
            if not target.is_relative_to(base_resolved):
                raise BlackboardStateError(
                    f"delivery.files[{rel}] realpath 出界：{target} 不在 "
                    f"base_dir={base_resolved} 之下（symlink 逃逸，fail-closed）")
            try:
                data = target.read_bytes()
            except OSError as e:
                raise BlackboardStateError(
                    f"delivery.files 项在 base_dir 下不可读：{rel}"
                    f"（sha 程序重算 fail-closed：{e}）") from e
            actual = hashlib.sha256(data).hexdigest()
            if actual != f["sha256"]:
                raise BlackboardStateError(
                    f"delivery.files[{rel}] sha256 自报与实际不符"
                    f"（自报 {f['sha256'][:12]}…、实际 {actual[:12]}…"
                    "——D4 不许自报）")
        path = self.root / DELIVERIES_DIR / f"{u}.json"
        self._write_atomic(path, canonical_json(env) + "\n")
        return path

    def read_delivery(self, unit_id: str) -> dict:
        """读交付包（D8 父控）：controller 与本人可读；**他人交付在合并前
        不可读**（"子交付→父账本"的登记是控制面的事，写权限收走的同时读
        权限一并收走）。

        不存在/内容与文件名不符（碰撞守卫）→ StateError（fail-closed，
        同 read_dispatch）。
        """
        self._require_self_or_controller(unit_id, "read_delivery")
        u = self._ledger_segment(unit_id, "unit_id")
        row = self._read_json(self.root / DELIVERIES_DIR / f"{u}.json")
        if row is None:
            raise BlackboardStateError(
                f"delivery 不存在：{DELIVERIES_DIR}/{u}.json（fail-closed）")
        if not isinstance(row, dict) or row.get("unit_id") != u:
            raise BlackboardStateError(
                f"delivery 内容与文件名不符或损坏（碰撞守卫）：{u}.json")
        return row

    def _collect_dispatches(self, unit_id: str) -> dict[str, list[dict]]:
        """扫描 dispatch 目录并做内容↔文件名碰撞守卫；按 unit_id 分组。"""
        dispatches: dict[str, list[dict]] = {}
        ddir = self.root / DISPATCHES_DIR
        if ddir.is_dir():
            for p in sorted(ddir.glob("*.json")):
                row = self._read_json(p)
                u = row.get("unit_id") if isinstance(row, dict) else None
                d = row.get("dispatch_id") if isinstance(row, dict) else None
                if (not isinstance(row, dict)
                        or not isinstance(u, str) or not u
                        or not isinstance(d, str) or not d):
                    raise BlackboardStateError(
                        f"dispatches/{p.name} 结构损坏（fail-closed）")
                if p.name != f"{u}-{d}.json":
                    raise BlackboardStateError(
                        f"dispatches/{p.name} 与内容 unit_id/dispatch_id"
                        " 不符（碰撞守卫，fail-closed）")
                if unit_id and u != unit_id:
                    continue
                dispatches.setdefault(u, []).append(row)
        return dispatches

    def _collect_deliveries(self, unit_id: str) -> set[str]:
        """扫描 delivery 目录并做碰撞守卫；返回有交付的 unit 集合。"""
        delivered: set[str] = set()
        ldir = self.root / DELIVERIES_DIR
        if ldir.is_dir():
            for p in sorted(ldir.glob("*.json")):
                row = self._read_json(p)
                if (not isinstance(row, dict)
                        or not isinstance(row.get("unit_id"), str)
                        or not row["unit_id"]):
                    raise BlackboardStateError(
                        f"deliveries/{p.name} 结构损坏（fail-closed）")
                u = row["unit_id"]
                if p.name != f"{u}.json":
                    raise BlackboardStateError(
                        f"deliveries/{p.name} 与内容 unit_id 不符"
                        "（碰撞守卫，fail-closed）")
                if unit_id and u != unit_id:
                    continue
                delivered.add(u)
        return delivered

    def _file_stems(self, sub: str, suffix: str) -> set[str]:
        """某目录下带后缀文件的去后缀 stem 集合（目录不存在→空集）。"""
        dd = self.root / sub
        if not dd.is_dir():
            return set()
        return {p.name[:-len(suffix)] for p in dd.glob(f"*{suffix}")
                if p.name.endswith(suffix)}

    @staticmethod
    def _dispatch_seq_key(r: dict) -> tuple:
        """latest 优先：created_seq 降序（缺省 0），再按 dispatch_id 稳定次序。"""
        v = r.get("created_seq")
        n = (-v if isinstance(v, int)
             and not isinstance(v, bool) else 0)
        return (n, str(r.get("dispatch_id") or ""))

    def _unit_view(self, u: str, rows: list[dict], *, has_delivery: bool,
                   digest_u: set, research_u: set,
                   progress_u: set, usage_u: set) -> dict:
        input_refs = [str(r["dispatch_id"]) for r in rows]
        return {
            "phase": "",
            "control_state": ("delivered" if has_delivery
                             else "dispatched" if rows else ""),
            "input_refs": input_refs,
            "output_ref": (f"{DELIVERIES_DIR}/{u}.json"
                           if has_delivery else ""),
            "memory_refs": {
                "digest": f"digest/{u}.md" if u in digest_u else "",
                "research": f"research/{u}" if u in research_u else "",
                "progress": (f"progress/{u}.json"
                            if u in progress_u else ""),
                "usage": f"usage/{u}.jsonl" if u in usage_u else "",
            },
        }

    def units(self, unit_id: str = "") -> dict:
        """单元检查面（D6）：逐单元聚合 I/O 账本引用（只读、不读内容）。

        返回 ``{unit_id: {phase, control_state, input_refs, output_ref,
        memory_refs}}``，值域固定五键：
          phase         恒为 "" 占位——黑板不知道 store 状态；树视图在
                        round2 由 unit_runner 并入 transition 后的 store
                        状态（本批只做账本引用聚合）。
          control_state 从 dispatches/deliveries 推导的占位：有交付 →
                        "delivered"；仅有派发 → "dispatched"；两者皆无
                        （只留了 progress/usage/memory 痕迹）→ ""。round2
                        同样以 store 状态为准覆盖。
          input_refs    该单元全部派工信封的 dispatch_id，latest 优先
                        （按 created_seq 降序、dispatch_id 稳定次序）。
          output_ref    交付包引用 "deliveries/<unit_id>.json"（无 → ""）。
          memory_refs   {digest, research, progress, usage} 四类黑板文件
                        的引用（存在性，blackboard 相对路径；无 → ""）：
                        digest/<u>.md、research/<u>/、progress/<u>.json、
                        usage/<u>.jsonl。

        单元集合 = dispatches/deliveries/progress/usage/digest/research 六处
        痕迹的并集；空黑板 → {}。scope：缺省（unit_id=""）仅 controller
        全查；传 unit_id → 单键视图（仅本人或 controller，查别人
        ScopeError）。dispatch 内容里的 unit_id 为准——文件名是
        <unit_id>-<dispatch_id>.json 拼接，unit_id 自身可含 '-'，从文件名
        反解有歧义；读出后做内容↔文件名碰撞守卫（fail-closed）。
        """
        if unit_id:
            self._require_self_or_controller(unit_id, "units")
            self._ledger_segment(unit_id, "unit_id")
        else:
            self._require_controller("units")
        out: dict = {}
        with self._locked(exclusive=False):  # ── 只读聚合：共享锁 ──
            dispatches = self._collect_dispatches(unit_id)
            delivered = self._collect_deliveries(unit_id)

            progress_u = self._file_stems("progress", ".json")
            usage_u = self._file_stems("usage", ".jsonl")
            digest_u = self._file_stems("digest", ".md")
            rdir = self.root / "research"
            research_u = ({d.name for d in rdir.iterdir() if d.is_dir()}
                          if rdir.is_dir() else set())

            all_units = (set(dispatches) | delivered | progress_u | usage_u
                         | digest_u | research_u)
            if unit_id:
                all_units &= {unit_id}

            for u in sorted(all_units):
                rows = sorted(dispatches.get(u, []),
                              key=self._dispatch_seq_key)
                out[u] = self._unit_view(
                    u, rows, has_delivery=u in delivered,
                    digest_u=digest_u, research_u=research_u,
                    progress_u=progress_u, usage_u=usage_u)
        return out
