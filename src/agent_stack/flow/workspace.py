"""工作区操作 —— worktree、越界判定、提交、合并、验证。

这组逻辑原来是 `scripts/pipeline.py` 里的 600 行。搬到这里的理由和
`plan_check` 一样：**要能单独测**。越界判定、porcelain 解析、空提交检测
全是纯逻辑，但原实现夹在"起会话、跑模型"中间，想测就得先 import 整个
pipeline（它会拉模型中间件、读家目录、注册信号处理）。

搬的时候逻辑一行没改，只把 `log()`、`WORKTREES` 改成可注入。

三条安全约束（都有实测代价，不要"简化"掉）
------------------------------------------
1. **`changed_files` 读不出就抛**，不能返回空列表。
   把"读不出状态"当成"没有改动"等于放行一切。
2. **`repo_lock` 在 `.git` 缺失时抛，不 mkdir**。
   造一个空 `.git` 会让 `ensure_git` 以为仓库已存在而跳过 `git init`。
3. **`stray_files` 只豁免 `.git` 与 `.git/`**，不豁免 `.git*`。
   原来的 `startswith(".git")` 会把 `.github/workflows/ci.yml`、
   `.gitignore` 一起放行，它们随后被提交并合并。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import re
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path

from agent_stack.core import workspace_paths as WP
from agent_stack.ports import exec as PEXEC
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.runtime import sandbox as SANDBOX
# 根路径推导的唯一出处（原三份逐字重复的 _stack_root 之一，收编）。
from agent_stack.runtime.paths import home as _home
from agent_stack.runtime.paths import stack_root as _stack_root
from agent_stack.runtime.paths import topics_dir as _topics_dir
from agent_stack.flow import plan_check as PC
from agent_stack.flow import benchmark_contracts as BC
from agent_stack.flow.verify_command import (
    _normalize_verify_command,
    _verify_heredoc_open,
    _verify_heredoc_step,
    _verify_neutralize,
    _verify_quote_step,
    _verify_word_step,
    topic_verify_timeout,
)



# 执行期工作日志 progress.jsonl：**不是交付物**，但也不算越界。
# 越界检查只认 write_set，避免每轮因日志文件被误判"越界修改"而返工。
EXECUTOR_JOURNAL = {"progress.jsonl"}

# 上游全挂时 hermes/网关的输出特征。用它们区分"执行者做错了"和"没额度"。
INFRA_PAT = re.compile(
    r"No reply: every provider|All models exhausted|rate-limited|"
    r"upstream_error|upstream provider|HTTP 42[9]|HTTP 5\d\d|"
    r"fallback chain kept failing|on cooldown", re.I)


def _worktrees_root() -> Path:
    return Path(os.environ.get("AGENT_STACK_WORKTREES")
                or (_home() / "builder" / "worktrees"))


def topic_workspace(topic: str) -> Path:
    """topic 工作区目录的唯一推导处。

    原来这个推导在 assembly/runner/workstream 三处逐字重复（2026-11-15
    审计出的最后一组 ≥40 节点重复），合并到这里之后 lint 的重复天花板
    得以降到 0——全仓不再允许任何逐字重复函数。

    AGENT_STACK_TOPICS 显式指定 topics 根（测试隔离用），否则 <home>/topics。
    """
    root = Path(os.environ.get("AGENT_STACK_TOPICS") or _topics_dir())
    return root / topic / "workspace"


def ensure_project_workspace(topic: str) -> Path:
    """整个项目唯一的隔离工作区。

    Quad 引擎不再给每个 Unit / 每个 task 开 worktree：一个 Topic 只有一个
    工作区。写会话按 `write_set` 加路径锁：不相交的 task/Unit 可以并行，
    相交的排队；快照读取（聚合/证据）独占工作区。不同 Topic 有独立工作区
    和锁目录，互不影响。
    """
    ws = topic_workspace(topic)
    ws.mkdir(parents=True, exist_ok=True)
    ensure_git(ws)
    return ws


class _RWLock:
    """同进程读写锁：多个写会话可以并行（read），快照取数独占（write）。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def read(self):
        with self._cond:
            # 写者优先：已经有写者在等时，新读者排队，避免快照被无限插队。
            while self._writer or self._waiting_writers:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def write(self):
        with self._cond:
            self._waiting_writers += 1
            while self._writer or self._readers:
                self._cond.wait()
            self._waiting_writers -= 1
            self._writer = True
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


class _WriteSetRegistry:
    """同进程在持写集；任意包含冲突都让后来者整体等待。

    不按目录树拆成多把锁：一个 task 可能同时声明多个路径，逐把获取会让
    ``["a", "b"]`` 与 ``["b", "a"]`` 形成等待环。这里在单一条件变量下一次性
    判定并登记整组路径，释放时唤醒全部等待者。
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._held: list[list[str]] = []

    @contextmanager
    def hold(self, paths: list[str]):
        token = list(paths)
        with self._cond:
            while any(WP.write_sets_overlap(paths, other) for other in self._held):
                self._cond.wait()
            self._held.append(token)
        try:
            yield
        finally:
            with self._cond:
                # 两个 task 可能声明完全相同的列表，不能按值 remove。
                for index, held in enumerate(self._held):
                    if held is token:
                        self._held.pop(index)
                        break
                self._cond.notify_all()


_LOCKS_GUARD = threading.Lock()
_RW_LOCKS: dict[str, _RWLock] = {}
_PATH_LOCKS: dict[str, threading.Lock] = {}
_WRITE_SET_LOCKS: dict[str, _WriteSetRegistry] = {}


def _rw_lock(ws: Path) -> _RWLock:
    key = str(Path(ws))
    with _LOCKS_GUARD:
        return _RW_LOCKS.setdefault(key, _RWLock())


def _path_lock(ws: Path, rel: str) -> threading.Lock:
    key = f"{Path(ws)}::{rel}"
    with _LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, threading.Lock())


def _write_set_registry(ws: Path) -> _WriteSetRegistry:
    key = str(Path(ws))
    with _LOCKS_GUARD:
        return _WRITE_SET_LOCKS.setdefault(key, _WriteSetRegistry())


@contextmanager
def _file_gate(path: Path, *, exclusive: bool):
    """跨进程闸：POSIX 用共享/独占 flock；Windows 只有独占锁，单 driver
    场景由进程内 _RWLock 承担并行度，不去假装共享锁。"""
    if os.name == "nt":
        yield
        return
    fh = open(path, "a+")
    try:
        FILELOCK.lock(fh, exclusive=exclusive)
        yield
    finally:
        FILELOCK.unlock(fh)
        fh.close()


@contextmanager
def project_write_lock(ws: Path, paths: list[str] | None = None):
    """项目级写锁。

    - `paths` 非空：只锁这些相对路径。写集不相交的 task/Unit 可以并行；
      相交的按路径锁排队。调用方负责传入本 task 的 write_set。
    - `paths=None`：整棵工作区独占（快照读取用），会等待所有写会话结束。

    锁文件放在 workspace 的父目录（topic 目录），不放进 git 仓库。不同
    Topic 有各自的工作区和锁目录，互不影响。

    边界（P2-2）：本锁是**单机、可信协作进程**之间的内核 flock（叠加
    进程内读写锁/路径锁），不是带 fencing token 或租约到期接管的分布式
    锁。锁文件约定放在稳定目录（gate 为 ``<topic>/.quad-gate.lock``，
    路径锁为 ``<topic>/.quad-locks/<sha256(rel)>.lock``），正常流程只以
    ``"a+"`` 打开复用，**不删除、不替换、不重命名**；若锁文件被外部删除
    或替换（inode 变化），旧持有者仍锁旧 inode，新进程可能在新 inode 上
    同时拿到锁（见 ``test_lock_file_replace_does_not_fence``）。跨机或
    网络文件系统（NFS/SMB 等）上 flock 语义不保证一致，不支持多机互斥；
    第三方进程直接改写工作区文件也不受本锁约束。需要这些保证时必须另
    引入带单调 fencing token 的租约/共识锁，不能依赖删除重建锁文件。
    """
    ws = Path(ws)
    ws.mkdir(parents=True, exist_ok=True)
    rw = _rw_lock(ws)
    gate = ws.parent / ".quad-gate.lock"
    if paths is None:
        with rw.write(), _file_gate(gate, exclusive=True):
            yield
        return

    rels = WP.normalize_write_set(paths)
    rels.sort()
    registry = _write_set_registry(ws)
    lock_dir = ws.parent / ".quad-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    handles = []
    try:
        with rw.read(), _file_gate(gate, exclusive=False), registry.hold(rels):
            for rel in rels:
                tlock = _path_lock(ws, rel)
                tlock.acquire()
                # 拿到进程内锁之后、登记到 handles 之前失败（磁盘满/权限/
                # 锁文件被删）必须当场释放：否则这把路径锁永远留在本进程里，
                # 之后所有同一路径的写都会无声阻塞，且没有任何异常可见。
                try:
                    fh = open(lock_dir / (hashlib.sha256(rel.encode()).hexdigest() + ".lock"), "a+")
                    try:
                        FILELOCK.lock(fh)
                    except BaseException:
                        fh.close()
                        raise
                except BaseException:
                    tlock.release()
                    raise
                handles.append((tlock, fh))
            yield
    finally:
        for tlock, fh in reversed(handles):
            try:
                FILELOCK.unlock(fh)
            finally:
                fh.close()
                tlock.release()


@contextmanager
def project_snapshot_lock(ws: Path):
    """快照读：独占工作区，等待所有写会话结束。"""
    with project_write_lock(ws, None):
        yield


@contextmanager
def commit_lock(ws: Path):
    """git index/commit 串行锁；只包住提交本身，不包模型会话。

    边界同 :func:`project_write_lock`：单机可信进程的 flock，锁文件
    ``<topic>/.quad-commit.lock`` 保持稳定、不删不换；删除/替换导致
    inode 变化时互斥可能失效，跨机/网络 FS 与第三方直写不支持。
    """
    ws = Path(ws)
    lock_path = ws.parent / ".quad-commit.lock"
    tlock = _path_lock(ws, "__commit__")
    with tlock:
        fh = open(lock_path, "a+")
        try:
            FILELOCK.lock(fh)
            yield
        finally:
            FILELOCK.unlock(fh)
            fh.close()


# 实现下沉 ports/gitcmd（全仓共用）；本文件只保留 _git 薄封装，
# 调用点不变。硬化口径见 ports/gitcmd.py docstring。
def _git(args: list[str], *, cwd: Path | str, **kwargs):
    # workspace 的所有 git 调用都以「仓库/worktree 根」为 cwd：不许 git 因
    # cwd 下 .git 缺失/损坏而向上借用外层父仓库（否则 merge/reset/add 会写进
    # 用户的父仓库）。no_ascend 经 GIT_CEILING_DIRECTORIES 硬隔离。
    kwargs.setdefault("no_ascend", True)
    return GITCMD.run(args, cwd=cwd, **kwargs)


@contextmanager
def repo_lock(ws: Path):
    """同一 topic 仓库的临界区：建 worktree 与 merge 必须串行。

    **实测**：两个任务同时 `git merge` 到同一个 workspace，20/20 次撞
    `.git/index.lock`，其中 13/20 次有分支**根本没合进去**——产物丢了，
    任务还判成功。

    **`.git` 不存在时直接报错，不 mkdir 它**：造一个空的 `.git` 目录会让
    `ensure_git()` 以为仓库已存在而跳过 `git init`，之后所有 git 命令都失败。

    边界同 :func:`project_write_lock`：锁文件为 ``<ws>/.git/pipeline.lock``，
    单机可信进程的 flock，保持稳定、不删不换；外部删除/替换（新 inode）
    后旧持有者与新持有者可能并行进入临界区，跨机/网络 FS 不保证互斥。
    """
    d = Path(ws) / ".git"
    if not d.is_dir():
        raise RuntimeError(f"{ws} 不是 git 仓库（.git 不存在），无法进入临界区")
    fh = open(d / "pipeline.lock", "a+")
    try:
        FILELOCK.lock(fh)
        yield
    finally:
        FILELOCK.unlock(fh)
        fh.close()


def _head_born(ws: Path) -> bool:
    """HEAD 能否解析出一个提交（unborn HEAD / 无效仓库都算没出生）。"""
    r = _git(["rev-parse", "--verify", "--quiet", "HEAD"],
                  cwd=str(ws), capture_output=True, text=True)
    return r.returncode == 0


# ── git spawn 削减（Windows CI 实证：test_quad_unit 单文件 1459 次
# git 子进程，Windows 每次 spawn 远贵于 Linux，累积成 300s 超时）──
# 原则：能用文件系统事实判定的不 spawn；判定不了的照旧问 git。
# 不削减任何安全检查本身——merge-base 出生检查、config 危险族扫描
# （gitcmd 内）都保留，只是免掉重复的幂等探活。
_ENSURED_ROOT: dict[str, tuple] = {}
_ENSURED_LOCK = threading.Lock()


def _stat_sig(p: Path) -> tuple | None:
    try:
        st = p.stat()
    except OSError:  # noqa: swallow（不存在即签名为空，调用方按未确保处理）
        return None
    return (st.st_mtime_ns, st.st_size)


def _repo_sig(ws: Path) -> tuple | None:
    """决定「根提交已确保」结论的文件签名：config + HEAD + 其 ref。

    任一变化（外部改 autocrlf、HEAD 换分支、ref 前进、仓库被删/重建）
    签名必变，下次 ensure 重新走 git 全检；签名不变则上次结论仍成立。
    """
    gitdir = Path(ws) / ".git"
    if not gitdir.is_dir():
        return None
    try:
        head = (gitdir / "HEAD").read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError:  # noqa: swallow（HEAD 读不了签名作废，走 git 全检报错）
        return None
    # ref 只记存在性不记 mtime：主线正常前进（merge/commit）不该
    # 让 memo 失效重跑探活；ref 被删/HEAD 换目标才改变结论。
    ref_exists = None
    if head.startswith("ref:"):
        ref = head[4:].strip()
        ref_exists = (gitdir / ref).is_file()
        if not ref_exists:
            try:
                packed = (gitdir / "packed-refs").read_text(
                    encoding="utf-8", errors="replace")
                ref_exists = any(
                    line.rstrip().endswith(f" {ref}")
                    for line in packed.splitlines())
            except OSError:  # noqa: swallow（无 packed-refs 即 ref 不存在）
                ref_exists = False
    return (_stat_sig(gitdir / "config"), head, ref_exists)


def _autocrlf_pinned(ws: Path) -> bool:
    """`.git/config` 里 core.autocrlf 是否已钉 false（末值胜，同 git）。

    只认字面 false；读不了/形状怪一律 False，调用方走 `git config`
    写一遍（git 自己校验），不靠解析猜。
    """
    try:
        text = (Path(ws) / ".git" / "config").read_text(
            encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（读不了就当没钉，git config 写时自会报错）
        return False
    section = ""
    value = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line[1:].split("]")[0].strip().lower()
            continue
        if section == "core" and "=" in line:
            key, _, val = line.partition("=")
            if key.strip().lower() == "autocrlf":
                value = val.strip().lower()
    return value == "false"


def _branch_exists(ws: Path, branch: str) -> bool:
    """分支 ref 是否存在（松散 ref 文件或 packed-refs），免 rev-parse。"""
    gitdir = Path(ws) / ".git"
    if (gitdir / "refs" / "heads" / branch).is_file():
        return True
    try:
        packed = (gitdir / "packed-refs").read_text(
            encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（没有 packed-refs 就只有松散 ref 一处）
        return False
    return any(line.rstrip().endswith(f" refs/heads/{branch}")
               for line in packed.splitlines())


def _worktree_registered(ws: Path, d: Path) -> bool:
    """git 是否还记着 d 这棵 worktree（.git/worktrees/*/gitdir 指针）。

    没注册时 `worktree remove/prune` 是纯空转 spawn；注册表在文件
    系统上可直接判定。路径比较走 realpath+normcase（Windows 大小写
    与分隔符不敏感、符号链接父目录都归一）。
    """
    registry = Path(ws) / ".git" / "worktrees"
    if not registry.is_dir():
        return False
    target = os.path.normcase(os.path.realpath(str(d)))
    try:
        entries = list(registry.glob("*/gitdir"))
    except OSError:  # noqa: swallow（注册表读不了按已注册处理，照旧 spawn 清理）
        return True
    for gitdir_file in entries:
        try:
            raw = gitdir_file.read_text(
                encoding="utf-8", errors="replace").strip()
        except OSError:  # noqa: swallow（单条读不了跳过，其余照常比对）
            continue
        p = Path(raw)
        if p.name == ".git":
            p = p.parent
        if os.path.normcase(os.path.realpath(str(p))) == target:
            return True
    return False


def _root_commit_memo_hit(ws: Path, sig) -> bool:
    """签名不变且上次已确认有根提交时命中 memo（持锁读 dict）。"""
    if sig is None:
        return False
    with _ENSURED_LOCK:
        return _ENSURED_ROOT.get(str(ws)) == sig


def _remember_root_sig(ws: Path) -> None:
    """重新计算仓库签名并写入根提交 memo（签名不可算时跳过）。"""
    sig = _repo_sig(ws)
    if sig is not None:
        with _ENSURED_LOCK:
            _ENSURED_ROOT[str(ws)] = sig


def _pin_autocrlf(ws: Path, valid: bool) -> None:
    """有效仓库未钉死 core.autocrlf=false 时用 --replace-all 收敛为单值。

    Worktree exports are pinned by the exact file bytes in their manifest.
    A global core.autocrlf=true rewrites LF files on checkout and invalidates
    those hashes after a commit, so workspace repositories own this setting.
    --replace-all：外部追加可让 core.autocrlf 在 config 里出现多值
    （先 false 后 true），普通 `git config key value` 对多值直接报错
    "cannot overwrite multiple values"，钉不回去；replace-all 收敛为单值。
    """
    if not valid or _autocrlf_pinned(ws):
        return
    configured = _git([
        "config", "--replace-all", "core.autocrlf", "false"],
        cwd=str(ws), capture_output=True, text=True)
    if configured.returncode != 0:
        detail = ((configured.stderr or "") + (configured.stdout or "")).strip()[:160]
        raise RuntimeError(f"workspace 无法固定 Git 换行策略：{detail}")


def _create_initial_commit(ws: Path, msg: str) -> None:
    """unborn 且仓库有效时：写 .gitkeep → add → commit，失败即抛。"""
    (ws / ".gitkeep").write_text("", encoding="utf-8")
    r_add = _git(["add", "-A"], cwd=str(ws), capture_output=True, text=True)
    if r_add.returncode != 0:
        raise RuntimeError("workspace 根提交前置 git add 失败："
                           + ((r_add.stderr or "") + (r_add.stdout or "")).strip()[:160])
    r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
               "commit", "-qm", msg], cwd=str(ws), capture_output=True, text=True)
    if not _head_born(ws):
        detail = ((r.stderr or "") + (r.stdout or "")).strip()[:160]
        raise RuntimeError(
            f"workspace 建不出根提交（HEAD 仍 unborn）："
            f"{detail or 'commit 未产生提交'}")


def _ensure_root_commit(ws: Path, msg: str = "init", *, strict: bool = True) -> None:
    """保证 workspace 至少有一个根提交（HEAD 可解析）。

    `git worktree add -B` 在 unborn HEAD 上**不报错**，只会造出 unborn
    分支：执行者随后的第一笔提交就成了新的根提交，与 main 永远没有合并
    基线——merge fail-closed，工作流永远 blocked（实测 2026-11-11：epic
    m2 的 p1，同仓两个根 d0b358c/9a18b20）。

    所以建 worktree 前 HEAD 必须已出生：
    - 仓库无效（.git 半初始化/损坏）：`strict=False` 时**静默让路**——
      make_worktree 的 "not a git repository" 自愈路会重新 init，那里再用
      strict=True 兜底；`strict=True` 直接抛。
    - 仓库有效但 HEAD unborn：写 .gitkeep → add → commit，每步检查返回码，
      建不出根提交就抛，调用方（workstream.run / assembly 的 try）转 infra
      自愈，不烧产物轮数。
    """
    ws = Path(ws)
    # 签名 memo：同一仓库每建一棵 worktree 都调这里，健康仓库的
    # 三次探活 spawn（valid/config/head）纯空转。签名不变=上次
    # 「有效+已出生+autocrlf 已钉」结论仍成立，直接返回；任一
    # 相关文件变化签名必变，重新全检（见 _repo_sig）。
    sig = _repo_sig(ws)
    if _root_commit_memo_hit(ws, sig):
        return
    if not (ws / ".git").exists():
        _git(["init", "-q"], cwd=str(ws), capture_output=True)
    # 一次 rev-parse 同时判有效与出生：有效+unborn 时 stdout 有
    # gitdir 行但 rc!=0；无效仓库 stdout 为空。原三 spawn 合一。
    probe = _git(["rev-parse", "--git-dir", "--verify", "-q", "HEAD"],
                 cwd=str(ws), capture_output=True, text=True)
    valid = bool((probe.stdout or "").strip())
    born = probe.returncode == 0
    _pin_autocrlf(ws, valid)
    if born:
        _remember_root_sig(ws)
        return
    if not valid:
        # .git 在但无效（半初始化/损坏）：strict=False 让路给 make_worktree
        # 的自愈路（那里会重新 init），strict=True 直接抛。
        if strict:
            raise RuntimeError("workspace 不是有效 git 仓库，且此处需要根提交")
        return
    _create_initial_commit(ws, msg)
    _remember_root_sig(ws)


def _repo_valid(ws: Path) -> bool:
    """cwd 自身是否是有效 git 仓库（受 _git 的 no_ascend 约束，不借父仓库）。"""
    r = _git(["rev-parse", "--git-dir"], cwd=str(ws), capture_output=True)
    return r.returncode == 0


def ensure_git(ws: Path) -> None:
    ws = Path(ws)
    dot = ws / ".git"
    # `.git` 是目录但缺 HEAD（空目录/半初始化）时也幂等 `git init` 补齐，
    # 不让它假装成已建好的仓库继续跑后续 worktree/merge。
    if not dot.exists() or (dot.is_dir() and not (dot / "HEAD").is_file()):
        _git(["init", "-q"], cwd=str(ws), capture_output=True)
    _ensure_root_commit(ws)


def make_worktree(ws: Path, topic: str, tid: str,
                  root: Path | None = None,
                  base: Path | None = None) -> Path:
    """给任务建一个独立 worktree（分支 pipe/<topic>/<tid>）。

    `base`（B2/D8，additive）：给出时 worktree 目录 = ``base/<tid>``——
    递归三角单元的父控布局 ``<worktrees>/<root_topic>/<branch>/<unit>``
    由调用方（unit_runner）把前两段拼进 base、tid=unit 传入。缺省
    （None）行为逐字节不变：``(root or _worktrees_root())/{topic}-{tid}``。

    **必须检查 git 的返回值。** 原来这里忽略 returncode 直接返回路径，
    而目录不一定真的建出来了：目录被手工删掉、但 git 的 worktree 注册还
    留着时，`git worktree add` 会失败——于是返回一个不存在的路径，
    下游 subprocess 拿它当 cwd 直接抛 FileNotFoundError，整条流水线崩掉。
    """
    if base is not None:
        d = Path(base) / str(tid)
    else:
        d = (root or _worktrees_root()) / f"{topic}-{tid}"
    # repo_lock 要求 .git 已存在；缺仓库时先补（否则下一行就 RuntimeError，
    # 而这里明明有能力自愈）。unborn HEAD 的兜底在锁内再做——无效仓库要
    # 让路给下面的自愈分支（见 _ensure_root_commit 的注释）。
    if not (Path(ws) / ".git").is_dir():
        _ensure_root_commit(ws)
    # 建 worktree 会动仓库共享的 .git/worktrees 元数据，必须和 merge 串行
    with repo_lock(ws):
        _ensure_root_commit(ws, strict=False)
        # 注册表里没有这棵树时 remove/prune 是空转 spawn（首建常态）；
        # 有注册才摘除，摘完仍残留（目录已删的死注册）才 prune。
        if _worktree_registered(ws, d):
            _git(["worktree", "remove", "--force", str(d)],
                      cwd=str(ws), capture_output=True)
            shutil.rmtree(d, ignore_errors=True)
            # 清掉"目录已删、git 还记着"的残留注册，否则 add 必然失败
            if _worktree_registered(ws, d):
                _git(["worktree", "prune"], cwd=str(ws), capture_output=True)
        else:
            shutil.rmtree(d, ignore_errors=True)

        def _add() -> object:
            # 分支尖端保留：`-B` 不带起点会把分支重置到 workspace HEAD——执行者按增量提交纪律 commit 的进度在每轮重建时全灭（panel
            # 13 文件被两次重启抹掉）。起点=分支自身（存在时）：重建后 worktree 停在上一轮已提交状态，fresh 会话从磁盘看到真实进度接着干。
            # 11-04 教训的正解是"磁盘与记忆一致"，而不是双双清零；分支不存在（首轮）才用默认起点。分支尖端存在性是文件系统事实（松散 ref /
            # packed-refs），不必 rev-parse spawn；add 本身仍由 git 校验起点。
            start = ([f"pipe/{topic}/{tid}"]
                     if _branch_exists(ws, f"pipe/{topic}/{tid}")
                     else [])
            return _git([
                "worktree", "add", "-q", "-B", f"pipe/{topic}/{tid}",
                 str(d), *start],
                cwd=str(ws), capture_output=True, text=True)

        r = _add()
        # 语言无关判据：stderr 本地化文案可能随系统语言变化（中文/英文），
        # 失败分支再用一次 no_ascend 的 rev-parse 判本目录是否有效仓库。
        if r.returncode != 0 and (
                not _repo_valid(ws)
                or "not a git repository" in (r.stderr or "")
                or "不是" in (r.stderr or "")):
            # .git 目录存在但已损坏/半初始化（实测：epic 切片 topic 的
            # workspace 曾出现"目录在、仓库无效"）——git init 幂等，强制
            # 重建后重试一次，把瞬时竞态变成自愈而不是整条工作流 blocked。
            _git(["init", "-q"], cwd=str(ws), capture_output=True)
            _ensure_root_commit(ws, "heal")
            r = _add()
    if r.returncode != 0 or not d.is_dir():
        detail = ((r.stderr or "") + (r.stdout or "")).strip()[:200]
        raise RuntimeError(f"建 worktree 失败（rc={r.returncode}）：{detail}")
    # 出生检查的最后一道：分支必须与主线共享历史，否则执行者提交后 merge
    # 永远 "无合并基线"（实测 m2-p1 空转 3 轮才 stalled）。fail closed，
    # 转 infra 自愈，别让执行者在一棵注定合不回去的分支上烧轮数。
    mb = _git(["merge-base", "HEAD", f"pipe/{topic}/{tid}"],
                   cwd=str(ws), capture_output=True, text=True)
    if mb.returncode != 0:
        raise RuntimeError(
            f"worktree 分支 pipe/{topic}/{tid} 与主线无合并基线："
            + ((mb.stderr or "") + (mb.stdout or "")).strip()[:160])
    return d


def resolve_worktree(ws_row, workspace: Path, topic: str) -> Path:
    """执行 worktree 决策：**行里盖戳的树优先**（探索/执行同树）。

    容器链叶子的 worktree 在探索派发时创建并盖章（ws.worktree =
    `<worktrees>/<root>/main/<uid>`）——执行者认领同一棵树，探索者留在
    工作区根的未跟踪产物（research.md 等）才对执行者可见：会话切换后
    会话内容不可见、文件可见（2026-11-21 实弹：两套目录两套分支，探索
    原文对执行者物理不可见）。盖戳树损坏（.git 缺失）→ 回落新建（原
    行为）；经典链行里无戳 → 原行为逐字节不变。
    """
    stamped = str(getattr(ws_row, "worktree", "") or "").strip()
    if os.environ.get("BENCH_DEBUG"):
        print(f"RESOLVE row={getattr(ws_row,'id','')} stamped={stamped!r}",
              file=sys.stderr)
    if stamped and (Path(stamped) / ".git").exists():
        return Path(stamped)
    workspace.mkdir(parents=True, exist_ok=True)
    ensure_git(workspace)
    if stamped and Path(stamped).is_dir():
        # 盖戳树损坏（.git 缺失）：分支注册仍被死树占着——不摘除，重建会
        # rc=128 永远 infra 循环。摘除=销毁一棵已读不出 git 状态的空壳
        # （ committed 内容在分支对象里，v6.41.4 尖端保留语义不受损）。
        _git(["worktree", "remove", "--force", stamped],
                  cwd=str(workspace), capture_output=True, text=True)
    return make_worktree(workspace, topic, str(getattr(ws_row, "id", "") or ""))


def _status_path(raw: str) -> str:
    """还原 porcelain 里被引号包住的路径（含空格/非 ASCII 时 git 会加引号）。"""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return str(json.loads(s))
        except (ValueError, TypeError):
            return s[1:-1]
    return s


def _parse_porcelain(text: str) -> list[str]:
    """解析 `git status --porcelain` 的输出。纯函数，可单测。

    格式：`XY<space>PATH`，重命名是 `XY<space>OLD -> NEW`。
    重命名的**两端都要算改动**：只记新路径的话，"把 write_set 里的文件
    移到外面"会被当成"删了一个允许改的文件"，越界检查看不见。

    `PEXEC.run` 会 strip() 整段输出，于是未暂存的修改 `" M tracked.py"`
    到这里会变成 `"M tracked.py"`。原来固定 `line[3:]` 会把文件名第一个
    字母吃掉（tracked.py → racked.py），越界检查因此把合法修改判成越界。
    """
    out: list[str] = []
    for line in str(text or "").splitlines():
        if len(line) < 2:
            continue
        if len(line) >= 3 and line[2] == " ":
            rest = line[3:]
        elif len(line) >= 2 and line[1] == " ":
            rest = line[2:]
        else:
            continue
        if " -> " in rest:
            old, new = rest.split(" -> ", 1)
            for p in (old, new):
                p = _status_path(p)
                if p:
                    out.append(p)
        else:
            p = _status_path(rest)
            if p:
                out.append(p)
    return out


def changed_files(wd: Path) -> list[str]:
    """工作区里**所有**改动，含未跟踪文件。

    为什么不用 `git diff --name-only HEAD`：它只报已跟踪文件的差异，
    **新建文件完全不在里面**。执行者最常干的恰恰是"新建一个文件"，
    于是越界检查看不见它，`git add -A` 又把它提交、合并——
    write_set 与冻结区两道闸同时被绕过。实测这条路真的能过。
    """
    r = _git(["status", "--porcelain", "-uall"],
                  cwd=str(wd), capture_output=True, text=True)
    if r.returncode != 0:
        # **不能把"读不出状态"当成"没有改动"**：那等于放行一切。
        raise RuntimeError(
            f"git status 失败（rc={r.returncode}）："
            f"{((r.stderr or '') + (r.stdout or '')).strip()[:160]}")
    return _parse_porcelain(r.stdout)


def _within_write_set(rel: str, allowed: list[str]) -> bool:
    return any(WP.path_contains(root, rel) for root in allowed)


def stray_files(changed: list[str], write_set: list[str]) -> list[str]:
    """改动里哪些越界了。纯函数，方便测试锁住"流水文件不算越界"。

    写集条目可以是文件或目录；目录覆盖其全部真实子路径。两侧都走严格
    归一化，绝对路径、盘符和 ``..`` 不允许被悄悄剥成仓库内路径。
    """
    allowed = WP.normalize_write_set(write_set)
    out: list[str] = []
    for c in changed:
        cc = WP.normalize_write_path(c)
        if _within_write_set(cc, allowed) or cc in EXECUTOR_JOURNAL:
            continue
        # **只豁免 git 元数据本身**，不豁免 `.git*`。
        if cc == ".git" or cc.startswith(".git/"):
            continue
        if "__pycache__/" in cc or cc.endswith(".pyc"):
            continue
        out.append(c)
    return out


def write_scope_violations(changed: list[str], write_set: list[str], *,
                           sibling_write_sets: list[list[str]] | None = None,
                           locked_contract_paths: list[str] | None = None,
                           strict: bool = False) -> list[str]:
    try:
        own = WP.normalize_write_set(write_set)
        siblings = [WP.normalize_write_set(paths)
                    for paths in (sibling_write_sets or [])]
        locked = WP.normalize_write_set(locked_contract_paths or [])
        files = [WP.normalize_write_path(path) for path in changed]
    except ValueError as exc:
        return [f"写集硬门禁拒绝非法路径：{exc}"]
    out = []
    guidance = (
        " | 修复指引: 接口契约只读，请写 contract_cr.json 走契约变更流程")
    for path in files:
        if path == "contracts" or path.startswith("contracts/"):
            out.append(f"修改 contracts/ 只读区：{path}{guidance}")
            continue
        if any(_within_write_set(path, [root]) for root in locked):
            out.append(f"修改上游已锁定契约路径：{path}{guidance}")
            continue
        if any(_within_write_set(path, paths) and not _within_write_set(path, own)
               for paths in siblings):
            out.append(f"修改兄弟独占 write_set：{path}")
            continue
        if (strict and not _within_write_set(path, own)
                and not _within_write_set(path, ["tests"])
                and path not in EXECUTOR_JOURNAL):
            out.append(f"修改本节点 write_set/tests/ 外路径：{path}")
    return out


def workspace_fingerprint(ws: Path) -> tuple[str, str] | None:
    """工作区的 (HEAD, status) 指纹。读不出来返回 None。

    规划者带全量工具在主线 workspace 里跑。它只该读、不该写；
    但它是模型，能改文件、甚至 `git commit`。规划前后各取一次指纹，
    变了就作废这一版计划——否则"规划"本身就能绕过 worktree/write_set/盲审。
    """
    head = _git(["rev-parse", "HEAD"], cwd=str(ws),
                     capture_output=True, text=True)
    st = _git(["status", "--porcelain", "-uall"], cwd=str(ws),
                   capture_output=True, text=True)
    if st.returncode != 0:
        return None
    return ((head.stdout or "").strip() if head.returncode == 0 else "",
            st.stdout or "")


def _nothing_staged(wd: Path) -> bool:
    """`git add -A` 之后暂存区是不是**结构上**空的。

    不按 `git commit` 的提示文案判。那句话是本地化的：中文 locale 输出
    "无文件要提交，工作区干净"，`"nothing to commit" in tail` 永远匹配不上。
    2026-11-04 实测因此烧钱：topic `wp7e-entrypoints-docs` 的汇总产物在
    12:31 已提交并合进主线，13:51 那一轮重写的内容逐字节相同 → 无新提交 →
    被判"提交失败" → 汇总不通过 → 推进器再开一个付费会话，无限循环。
    """
    return _git(["diff", "--cached", "--quiet"],
                     cwd=str(wd), capture_output=True,
                     text=True).returncode == 0


def _already_landed(wd: Path, task: dict) -> tuple[bool, str]:
    """暂存区为空时，这一格到底是"没干活"还是"上一轮已经落地"。

    判据只有两条，都是 git 的结构信息，没有一种靠文案：

    1. `before` 为空 —— `git status --porcelain -uall` 报的就是"跟踪文件与
       HEAD 逐字节相同 + 没有未跟踪文件"，所以工作区里的写集产物**就是**
       HEAD 里的那份内容，不是"看起来一样"。
    2. 写集非空，且每个文件都在 `HEAD` 的树里（用 `cat-file -e HEAD:<path>`
       问 HEAD，不用 `ls-files`——后者问的是刚被 `add` 写过的 index，
       恰好把"上一轮是否已落地"这个问题问丢了）。

    写集为空**不给豁免**：那正是"执行者什么都没做"，豁免它等于让空跑白拿
    一次成功，还会顺着 `merge` 的 "Already up to date" 把产物缺失洗成通过。
    """
    try:
        write_set = WP.normalize_write_set(task.get("write_set") or [])
    except ValueError as exc:
        return False, str(exc)
    if not write_set:
        return False, "执行者没有产生任何改动"
    missing = []
    for rel in write_set:
        # ls-tree -r 对文件返回该文件，对目录返回其全部真实后代；不能用
        # cat-file HEAD:docs 判断目录，也不能只看目录路径字符串。
        result = _git([
            "--literal-pathspecs", "ls-tree", "-r", "--name-only",
             "HEAD", "--", rel],
            cwd=str(wd), capture_output=True, text=True)
        if result.returncode != 0:
            return False, (f"无法核对写集是否已在 HEAD：{rel}；"
                           + ((result.stderr or "").strip()[:120]))
        if not (result.stdout or "").strip():
            missing.append(rel)
    if missing:
        return False, f"执行者没有产生任何改动，写集文件也不在 HEAD：{missing[:3]}"
    return True, "内容与 HEAD 逐字节一致，本轮无需新提交"


def commit_worktree(wd: Path, task: dict) -> tuple[bool, str]:
    """把 worktree 里的改动提交成一个 commit。

    **这一步不能省**：执行者按角色约定不 commit（避免它自己乱建分支），
    所以改动只停在 worktree 的工作区里。不提交就直接 merge，git 会报
    "Already up to date" —— 合并"成功"但一个字节都没落地。

    返回 `True` 有两种：真的建了一个 commit，和 `_already_landed` 那种
    "内容与 HEAD 逐字节一致、无事可提"。后者的产物同样已经在 git 历史里，
    往下走 merge 与终审是对的；分不清这两种就把返工环写成了按 git 文案猜，
    于是幂等的重跑会被无限重开付费会话。
    """
    # **add 前后各取一次清单**：执行者已经退出，但文件可能在这之后被
    # 钩子/并发写进来；而 `git add -A` 会把它们全部卷进这个 commit。
    before = changed_files(wd)
    scope = task.get("_write_scope") or {}
    violations = write_scope_violations(
        before, task.get("write_set") or [],
        sibling_write_sets=scope.get("sibling_write_sets"),
        locked_contract_paths=scope.get("locked_contract_paths"),
        strict=bool(scope.get("strict")))
    if violations:
        return False, "写集硬门禁：" + "；".join(violations[:3])
    stray = stray_files(before, task.get("write_set") or [])
    if stray:
        return False, f"越界修改：{stray[:3]}"
    # **冻结区这道闸优先于 write_set。** 越界检查只问"在不在写集里"，
    # 所以规划者把 `config/frozen.json` 写进某个任务的写集，它就直接放行。
    # 派活前 `check_plan` 第 6 条会拦，但计划出自模型、闸门是后加的，
    # 而这是唯一不可逆的一步之前——落地前必须自己再判一次。
    hit = frozen_hit(before)
    if hit:
        return False, f"冻结区文件不许自主落地：{hit[:3]}"
    add = _git(["add", "-A"], cwd=str(wd),
                    capture_output=True, text=True)
    if add.returncode != 0:
        # 暂存失败**不能往下走**：往下就是 `git commit`，它提交的是 index 里
        # 剩下的东西——可能是上一轮残留的一半。宁可停下报错。
        return False, ("暂存失败："
                       + ((add.stdout or "") + (add.stderr or "")).strip()[:120])
    after = changed_files(wd)
    new = [p for p in after if p not in before]
    stray2 = stray_files(new, task.get("write_set") or [])
    if stray2:
        return False, f"提交前出现越界文件：{stray2[:3]}"
    hit2 = frozen_hit(new)
    if hit2:
        return False, f"提交前出现冻结区文件：{hit2[:3]}"
    if _nothing_staged(wd):
        if before:
            # 有改动却进不了暂存区（被 .gitignore 吃掉、index 只读…）。
            # 这不是"没干活"，更不能当成"已落地"。
            return False, f"改动没能进暂存区：{before[:3]}"
        return _already_landed(wd, task)
    r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
                   "commit", "-qm", f"pipe: {str(task.get('goal') or '')[:60]}"],
                  cwd=str(wd), capture_output=True, text=True)
    if r.returncode != 0:
        return False, ("提交失败："
                       + ((r.stdout or "") + (r.stderr or "")).strip()[:120])
    return True, "已提交"


def restore_paths(wd: Path, paths: list[str], ref: str = "HEAD") -> tuple[bool, str]:
    """只回滚指定路径：已跟踪的 checkout 回 ref，未跟踪的删除。

    并行写场景下**不能** `git reset --hard`：那会连别的 task 的未提交改动
    一起抹掉。这里只碰本 task 的写集。
    """
    wd = Path(wd)
    rels = WP.normalize_write_set(paths)
    if not rels:
        return True, "no paths"
    for rel in rels:
        tracked = _git(["cat-file", "-e", f"{ref}:{rel}"],
                            cwd=str(wd), capture_output=True, text=True)
        target = wd / rel
        if tracked.returncode == 0:
            r = _git(["checkout", ref, "--", rel],
                          cwd=str(wd), capture_output=True, text=True)
            if r.returncode != 0:
                return False, ((r.stderr or r.stdout or "").strip()[:160])
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)
    _git(["clean", "-fd", "--", *rels],
              cwd=str(wd), capture_output=True, text=True)
    return True, "restored"


def _collect_commit_targets(wd: Path, allowed: list[str],
                             changed: set, normalized_changed: dict) -> list[str]:
    targets = []
    for rel in allowed:
        if rel in targets:
            continue
        if rel in changed or (wd / rel).exists():
            targets.append(rel)
    # changed 含已删除文件；磁盘上不存在时仍要把路径传给 git add。
    for rel, raw in normalized_changed.items():
        if _within_write_set(rel, allowed) and raw not in targets \
                and rel not in targets:
            targets.append(raw)
    for p in EXECUTOR_JOURNAL:
        if p in changed and p not in targets:
            targets.append(p)
    return targets


def _reset_targets(wd: Path, targets: list[str]) -> None:
    _git(["--literal-pathspecs", "reset", "-q", "--", *targets],
         cwd=str(wd), capture_output=True)


def _stage_and_validate(wd: Path, targets: list[str], allowed: list[str]):
    """git add 并校验暂存区无写集外/冻结文件。

    返回 (staged_targets, early)：early 非 None 时是可直接 return 的
    （ok, msg）结果（含已落地判定）；否则 staged_targets 为可提交清单。
    """
    add = _git(["--literal-pathspecs", "add", "--", *targets],
               cwd=str(wd), capture_output=True, text=True)
    if add.returncode != 0:
        return None, (False, ("暂存失败："
                              + ((add.stdout or "") + (add.stderr or "")).strip()[:120]))
    staged_run = _git(["diff", "--cached", "--name-only"],
                      cwd=str(wd), capture_output=True, text=True)
    if staged_run.returncode != 0:
        return None, (False, "读不出暂存区清单，拒绝提交")
    staged = [x for x in (staged_run.stdout or "").splitlines() if x.strip()]
    stray = stray_files(staged, allowed)
    if stray:
        _reset_targets(wd, targets)
        return None, (False, f"暂存区含写集外文件：{stray[:3]}")
    frozen = frozen_hit(staged)
    if frozen:
        _reset_targets(wd, targets)
        return None, (False, f"暂存区含冻结区文件：{frozen[:3]}")
    staged_targets = [p for p in staged
                      if _within_write_set(WP.normalize_write_path(p), allowed)
                      or p in EXECUTOR_JOURNAL]
    if not staged_targets:
        return None, _already_landed(wd, {"write_set": allowed})
    return staged_targets, None


def _commit_staged(wd: Path, staged_targets: list[str], task: dict):
    r = _git(["--literal-pathspecs",
              "-c", "user.name=pipe", "-c", "user.email=pipe@local",
              "commit", "-qm",
              f"pipe: {str(task.get('goal') or '')[:60]}",
              "--", *staged_targets],
             cwd=str(wd), capture_output=True, text=True)
    if r.returncode != 0:
        return False, ("提交失败："
                       + ((r.stdout or "") + (r.stderr or "")).strip()[:120])
    return True, "已提交"


def commit_paths(wd: Path, paths: list[str], task: dict) -> tuple[bool, str]:
    """只提交本 task 的写集路径；其他 task 的未提交改动保持原样。"""
    wd = Path(wd)
    allowed = WP.normalize_write_set(paths)
    if not allowed:
        return False, "执行者没有声明写集，拒绝空提交"
    changed = set(changed_files(wd))
    normalized_changed = {WP.normalize_write_path(p): p for p in changed}
    scope = task.get("_write_scope") or {}
    violations = write_scope_violations(
        list(changed), paths,
        sibling_write_sets=scope.get("sibling_write_sets"),
        locked_contract_paths=scope.get("locked_contract_paths"),
        strict=bool(scope.get("strict")))
    if violations:
        return False, "写集硬门禁：" + "；".join(violations[:3])
    targets = _collect_commit_targets(wd, allowed, changed,
                                       normalized_changed)
    if not targets:
        return _already_landed(wd, {"write_set": allowed})
    hit = frozen_hit(targets)
    if hit:
        return False, f"冻结区文件不许自主落地：{hit[:3]}"
    hooks = BC.integrity_violations(targets)
    if hooks:
        return False, f"启动钩子文件不许落盘（可在解释器启动绕过验收）：{hooks[:3]}"
    with commit_lock(wd):
        staged_targets, early = _stage_and_validate(wd, targets, allowed)
        if early is not None:
            return early
        return _commit_staged(wd, staged_targets, task)


def merge(topic: str, task: dict, ws: Path) -> tuple[bool, str]:
    """把 worktree 分支合回主线。**冲突视为失败**。

    整个合并必须持 `repo_lock(ws)`：同波任务的 write_set 不相交，所以
    文件级不会冲突，但 git 写的是**同一个 index**。

    合并前再判一次冻结区，而且判的是**分支引入的全部文件**，不是
    `changed_files`：执行者按角色约定不该自己 commit，可那只是提示词里的
    约定，它手上有 terminal。它自己 commit 过一次之后，worktree 就"干净"了，
    `commit_worktree` 看不见那部分内容——**只在这里查才拦得住**
    （`git status` 永远不报已提交的文件）。
    """
    br = f"pipe/{topic}/{task.get('id')}"
    with repo_lock(ws):
        # `HEAD...br`（三点）= 从 merge base 到分支的全部引入文件。
        # 写成 `HEAD..br` 或 `HEAD br` 都会漏掉分支自己那部分历史。
        d = _git(["diff", "--name-only", f"HEAD...{br}"],
                      cwd=str(ws), capture_output=True, text=True)
        if d.returncode != 0:
            # 读不出改动清单**不等于没有改动**。这里 fail closed：
            # 合并是全系统唯一不可逆的一步，赌它干净赌不起。
            return False, ("合并前读不出分支改动："
                           f"{((d.stderr or '') + (d.stdout or '')).strip()[:160]}")
        hit = frozen_hit([x for x in (d.stdout or "").splitlines() if x.strip()])
        if hit:
            return False, f"分支含冻结区改动，拒绝合并：{hit[:3]}"
        r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
                       "merge", "--no-ff", "-m",
                       f"pipe: {str(task.get('goal') or '')[:50]}", br],
                      cwd=str(ws), capture_output=True, text=True)
        if r.returncode == 0:
            return True, "合并成功"
        _git(["merge", "--abort"], cwd=str(ws), capture_output=True)
    return False, f"合并冲突：{((r.stdout or '') + (r.stderr or ''))[:200]}"


def _verify_excerpt(text: str, *, limit: int = 2000) -> str:
    """verify 输出摘录：保头+保尾、保留换行，traceback 的 file:line 不丢。

    此前只留压平换行后的前 100 字，executor 拿不到完整报错位置，
    一轮修不对就多烧一轮。超限时头 1/4 + 尾 3/4（报错结论在尾部），
    中间显式标注省略字数，不假装完整。
    """
    body = str(text or "").strip()
    if len(body) <= limit:
        return body
    head = limit // 4
    tail = limit - head
    omitted = len(body) - head - tail
    return (body[:head] + f"\n…（中间省略 {omitted} 字）…\n"
            + body[-tail:])


def _verify_join(details: list[str], commands: list[str], idx: int) -> str:
    """拼 verify 结果；首条失败即停时显式列出未运行的后续命令。"""
    rest = commands[idx + 1:]
    if rest:
        details = [*details, "未运行（前条失败即停）：" + " ; ".join(
            str(c)[:200] for c in rest[:6])]
    return "; ".join(details)


def verify(task: dict, wd: Path, *, timeout: int = 120) -> tuple[bool, str]:
    """控制面**直接**跑验证命令。不过 → 不进检查者。

    命令内容是**规划者模型**产出的，所以必须关进沙箱。
    以前这里是 `subprocess.run(c, shell=True)`，实测一条
    `sudo -n id > /tmp/pwn.txt` 就把 root 拿到手（uid=0）。

    返回的 `||VERIFY_ENV` 后缀是控制面的分类标记（rc=127 命令不可执行 /
    沙箱策略要求隔离却不可用）：只由这里补发，命令与输出里的同名字符串
    会被拆开，不能靠打印这个标记把产物失败伪装成环境故障。
    """
    from agent_stack.core import sandbox_policy as SPOLICY
    _enabled, required, policy_why = SPOLICY.decision()
    details: list[str] = []
    commands = [str(c) for c in (task.get("verify_commands") or [])]
    for idx, raw_c in enumerate(commands):
        c = raw_c
        # 解释器归一：模型产出的判据爱写 `python -m …`，本机只有 python3。
        #
        # **只在 POSIX 上归一**：Windows 的 `python` 是真实命令、`python3`
        # 反而常常不存在；照搬会把一条能跑的命令改写成 127，验收被当成
        # "环境问题"退回待办，叶子永远到不了 succeeded。
        c = _normalize_verify_command(str(c))
        why = SANDBOX.refuse_reason(c)
        if why:
            details.append(_verify_neutralize(f"✗ {str(c)[:300]} {why}"))
            return False, _verify_join(details, commands, idx)
        argv, note = SANDBOX.wrap(c, wd)
        # 策略要求 OS 隔离（三平台 auto/required 都 fail-closed）却没有真正
        # 隔离：拒绝无隔离执行模型产出的命令。按环境问题上交（不烧产物轮数），
        # 等运维修好对应后端再跑。隔离判定跨 bwrap/Seatbelt/AppContainer，
        # 统一走 SANDBOX.is_isolated_note（旧实现只认 bwrap 前缀，会把
        # macOS Seatbelt 误判为不可用）。
        isolated = SANDBOX.is_isolated_note(note)
        # netns 不可用（常见容器环境）时 note 带「网络未隔离」警告：
        # 文件系统隔离仍在、env 已白名单，默认放行但留痕；运维设
        # AGENT_STACK_VERIFY_REQUIRE_NETNS=1 时警告即拒绝（严格口径）。
        import os as _os
        _netns_strict = _os.environ.get(
            "AGENT_STACK_VERIFY_REQUIRE_NETNS", "").strip().lower() \
            in ("1", "on", "true", "yes")
        if required and (not isolated
                         or (_netns_strict and "网络未隔离" in str(note))):
            details.append(_verify_neutralize(
                f"✗ {str(c)[:300]} 沙箱不可用（{policy_why}）：{note}"))
            return False, _verify_join(details, commands, idx) + "||VERIFY_ENV"
        try:
            r = PEXEC.run(argv, capture_output=True, text=True,
                          timeout=timeout, cwd=str(wd),
                          env=SANDBOX.verify_env(), exact_env=True)
            if r.returncode == 127:
                # 命令本身不存在——这是**验证命令的问题**（环境/拼写），
                # 不是产物的错。照 infra 处理：不判产物不过，把它当
                # "命令不可执行"上交，让控制面/重试去修命令而不是烧轮数。
                tail = _verify_neutralize(_verify_excerpt(
                    (r.stdout or "") + (r.stderr or ""), limit=600))
                details.append(_verify_neutralize(
                    f"✗ {str(c)[:300]} rc=127 命令不可执行（环境问题，不记产物） {tail}"))
                return False, _verify_join(details, commands, idx) + "||VERIFY_ENV"
            ok = r.returncode == 0
            tail = _verify_neutralize(_verify_excerpt(
                (r.stdout or "") + (r.stderr or "")))
            details.append(_verify_neutralize(
                f"{'✓' if ok else '✗'} {str(c)[:300]} "
                f"rc={r.returncode} {tail}"))
            if not ok:
                return False, _verify_join(details, commands, idx)
        except Exception as exc:  # noqa: BLE001
            details.append(_verify_neutralize(
                f"✗ {str(c)[:300]} {type(exc).__name__}: {exc}"[:600]))
            return False, _verify_join(details, commands, idx)
    return True, "; ".join(details)


def is_upstream_failure(rc: int, out: str) -> bool:
    """rc != 0 到底是"执行者做错了"还是"上游没额度"？

    区分很重要：前者要改，后者要等。混在一起会把 3 轮返工全烧在 429 上，
    然后触发重规划——而重规划同样会失败。
    """
    return rc != 0 and bool(INFRA_PAT.search(out or ""))


CHANGE_LIMIT = 12000


def collect_changes(wd: Path, write_set: list[str],
                    limit: int = CHANGE_LIMIT) -> str:
    """取产物内容交给检查者（只看结果，不看过程）。

    **必须让检查者知道"被截断"**。原来硬切 4000 字，2026-10-31 实测：
    一份 86 行（约 4600 字）的架构文档，检查者只看到前 4000 字，于是驳回
    说"只有三个 ## 标题，缺第四第五节"——而那两节就在被切掉的部分。
    """
    parts: list[str] = []
    for rel in (write_set or [])[:6]:
        p = Path(wd) / rel
        if p.is_file():
            try:
                body = p.read_text(encoding="utf-8", errors="replace")
                if len(body) > limit:
                    parts.append(
                        f"### {rel}\n```\n{body[:limit]}\n```\n"
                        f"（注意：该文件共 {len(body)} 字，上面只给了前 {limit} 字。"
                        f"**不要因为看不到某一节就判定它不存在**。）")
                else:
                    parts.append(f"### {rel}\n```\n{body}\n```")
            except OSError:
                parts.append(f"### {rel}\n（读不出来）")
        else:
            parts.append(f"### {rel}\n（文件不存在）")
    return "\n\n".join(parts)


def frozen_patterns(frozen: Path | None = None) -> list[str]:
    """冻结区清单（`config/frozen.json` 的 `frozen` 数组）。

    单独一个函数是为了让**派活前的闸**也能拿到同一份清单：`plan_check`
    是纯函数模块，不该自己去读文件，所以由调用方把清单注入。读法只此一处，
    免得两处解析出的清单形状不一致（少读一个 key 就是一条静默的漏拦）。
    """
    # 单一事实源：ROOT 指向的树没有 frozen.json 时走下方 fail-closed，
    # 不再悄悄回退源码树那份（两份清单谁生效取决于文件是否存在，
    # 正是路径分叉的静默形态）。
    candidates = [Path(frozen)] if frozen else [
        _stack_root() / "config" / "frozen.json",
    ]
    for p in candidates:
        try:
            patterns = [str(x) for x in
                        (json.loads(p.read_text(encoding="utf-8")) or {})
                        .get("frozen") or []]
        except (OSError, ValueError):  # noqa: swallow（冻结清单读不到则下方 fail-closed）
            continue
        if patterns:
            return patterns
    # fail-closed：冻结清单损坏/缺失时宁可暂停自主落地，也不能静默拆闸。
    return ["**"]


def frozen_hit(paths: list[str], frozen: Path | None = None) -> list[str]:
    """命中的冻结区条目（空 = 可以动）。

    冻结区是**系统自证与自保的支点**：冻结清单本身、动作白名单、
    独立恢复路径、不变量测试、回归基线、git 钩子。允许自主循环改这些，
    等于让被审计者修改审计标准——审计、回滚、冻结三件事会同时失效。

    匹配规则在 `plan_check.frozen_match`（唯一一份），这里只负责读清单。
    """
    return PC.frozen_match(paths, frozen_patterns(frozen))


def changed_since(wd: Path, base_ref: str = "") -> list[str]:
    """返回相对 base_ref 的真实改动（已提交 + 工作区未提交），含越界文件。"""
    wd = Path(wd)
    out: list[str] = []
    if base_ref:
        r = _git(["diff", "--name-only", f"{base_ref}..HEAD"],
                      cwd=str(wd), capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"读不出 base_ref..HEAD 改动：{(r.stderr or '')[:160]}")
        for line in (r.stdout or "").splitlines():
            if line.strip() and line.strip() not in out:
                out.append(line.strip())
    for rel in changed_files(wd):
        if rel not in out:
            out.append(rel)
    return out


def _changed_since_base(wd: Path, base_ref: str) -> tuple[list[str], str]:
    """读 base_ref..HEAD 已提交改动；失败返回 (空表, 错误明细)。"""
    if not base_ref:
        return [], ""
    r = _git(["diff", "--name-only", f"{base_ref}..HEAD"],
             cwd=str(wd), capture_output=True, text=True)
    if r.returncode != 0:
        return [], ("读不出 base_ref..HEAD 提交改动："
                    + ((r.stderr or "")[:160]))
    return [x.strip() for x in (r.stdout or "").splitlines() if x.strip()], ""


def _normalize_changed_paths(all_changed: list[str]
                             ) -> tuple[list[str], str]:
    """逐条规范化改动路径；遇非法路径返回 (空表, 非法原始路径)。"""
    normalized: list[str] = []
    for rel in all_changed:
        try:
            normalized.append(WP.normalize_write_path(rel))
        except ValueError:
            return [], rel
    return normalized, ""


def _stage_and_commit(wd: Path, *, before: list[str],
                      committed_since: list[str], normalized: list[str],
                      task: dict) -> tuple[bool, str, list[str]]:
    """暂存工作区改动并提交；无内容可提交时区分自提交/未进暂存/已落地。"""
    if before:
        add = _git(["add", "-A"], cwd=str(wd),
                   capture_output=True, text=True)
        if add.returncode != 0:
            return False, ("暂存失败："
                           + ((add.stdout or "") + (add.stderr or "")).strip()[:120]), normalized
    if _nothing_staged(wd):
        if committed_since:
            return True, "执行者已自行提交（改动已记录）", normalized
        if before:
            return False, f"改动没能进暂存区：{before[:3]}", normalized
        ok, detail = _already_landed(
            wd, {"write_set": task.get("write_set") or []})
        return ok, detail, normalized
    r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
              "commit", "-qm",
              f"pipe: {str(task.get('goal') or '')[:60]}"],
             cwd=str(wd), capture_output=True, text=True)
    if r.returncode != 0:
        return False, ("提交失败："
                       + ((r.stdout or "") + (r.stderr or "")).strip()[:120]), normalized
    return True, "已提交", normalized


def commit_optimistic(wd: Path, task: dict, *, base_ref: str = ""
                      ) -> tuple[bool, str, list[str]]:
    """提交一个 task 的真实改动并执行冻结区与三区写集校验。

    冻结区仍是硬闸：命中冻结区文件直接拒绝，不让自主循环改评判标准。
    返回 (ok, detail, changed_files)；允许执行者自行 commit，其改动同样
    记入真实变更清单。
    """
    wd = Path(wd)
    try:
        before = changed_files(wd)
    except RuntimeError as exc:
        return False, str(exc), []
    committed_since, base_err = _changed_since_base(wd, base_ref)
    if base_err:
        return False, base_err, []
    all_changed = list(dict.fromkeys([*committed_since, *before]))
    normalized, bad_rel = _normalize_changed_paths(all_changed)
    if bad_rel:
        return False, f"改动路径非法：{bad_rel!r}", []
    scope = task.get("_write_scope") or {}
    violations = write_scope_violations(
        normalized, task.get("write_set") or [],
        sibling_write_sets=scope.get("sibling_write_sets"),
        locked_contract_paths=scope.get("locked_contract_paths"),
        strict=bool(scope.get("strict")))
    if violations:
        return False, "写集硬门禁：" + "；".join(violations[:3]), normalized
    hit = frozen_hit(normalized)
    if hit:
        return False, f"冻结区文件不许自主落地：{hit[:3]}", normalized
    hooks = BC.integrity_violations(normalized)
    if hooks:
        return False, f"启动钩子文件不许落盘（可在解释器启动绕过验收）：{hooks[:3]}", normalized
    return _stage_and_commit(
        wd, before=before, committed_since=committed_since,
        normalized=normalized, task=task)


def make_isolated_tree(ws: Path, topic: str, unit_id: str, task_id: str
                       ) -> tuple[Path, str]:
    """为单元内并行 task 建轻量临时 worktree/分支（隔离并发写）。"""
    ws = Path(ws)
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in str(task_id))
    tid = f"{unit_id}-{safe}"
    base = ws.parent / ".quad-tasks" / str(unit_id)
    path = make_worktree(ws, topic, tid, base=base)
    return path, f"pipe/{topic}/{tid}"


def remove_isolated_tree(ws: Path, path: Path | str, branch: str) -> None:
    """清理临时 worktree 与分支（合并完成后调用，失败忽略）。"""
    ws = Path(ws)
    try:
        with repo_lock(ws):
            registered = _worktree_registered(ws, Path(path))
            if registered:
                _git(["worktree", "remove", "--force", str(path)],
                          cwd=str(ws), capture_output=True)
            shutil.rmtree(Path(path), ignore_errors=True)
            if branch and _branch_exists(ws, branch):
                _git(["branch", "-D", branch],
                          cwd=str(ws), capture_output=True)
            # remove 成功即注销；只有残留死注册才需要 prune spawn。
            if registered and _worktree_registered(ws, Path(path)):
                _git(["worktree", "prune"], cwd=str(ws), capture_output=True)
    except Exception:  # noqa: BLE001  # noqa: swallow（清理失败只留临时目录，不影响已合并结果）
        pass


def merge_isolated_branch(ws: Path, branch: str, message: str, *,
                          leave_conflicts: bool = False) -> dict:
    """把一个 task 分支合回项目主线：无冲突直接过，冲突交汇总 Agent。

    返回 {"status": "merged"|"conflict"|"error", "detail", "changed", "conflicts"}。
    `leave_conflicts=True` 时保留冲突标记供解决会话处理；默认 abort 保持主线干净。
    """
    ws = Path(ws)
    with repo_lock(ws):
        head = _git(["rev-parse", "HEAD"], cwd=str(ws),
                         capture_output=True, text=True)
        base_head = (head.stdout or "").strip() if head.returncode == 0 else ""
        d = _git(["diff", "--name-only", f"HEAD...{branch}"],
                      cwd=str(ws), capture_output=True, text=True)
        if d.returncode != 0:
            return {"status": "error", "detail": "读不出分支改动："
                    + ((d.stderr or "") + (d.stdout or "")).strip()[:160],
                    "changed": [], "conflicts": []}
        changed = [x.strip() for x in (d.stdout or "").splitlines() if x.strip()]
        hit = frozen_hit(changed)
        if hit:
            return {"status": "error", "detail": f"分支含冻结区改动，拒绝合并：{hit[:3]}",
                    "changed": changed, "conflicts": []}
        r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
                       "merge", "--no-ff", "-m", message, branch],
                      cwd=str(ws), capture_output=True, text=True)
        if r.returncode == 0:
            return {"status": "merged", "detail": "合并成功", "changed": changed,
                    "conflicts": []}
        conflicts_run = _git([
            "diff", "--name-only", "--diff-filter=U"],
            cwd=str(ws), capture_output=True, text=True)
        conflicts = [x.strip() for x in (conflicts_run.stdout or "").splitlines()
                     if x.strip()]
        detail = ((r.stdout or "") + (r.stderr or "")).strip()[:240]
        if leave_conflicts:
            return {"status": "conflict", "detail": detail, "changed": changed,
                    "conflicts": conflicts, "base_head": base_head}
        _git(["merge", "--abort"], cwd=str(ws), capture_output=True)
        return {"status": "conflict", "detail": detail, "changed": changed,
                "conflicts": conflicts}


def _executor_already_merged(ws: Path, base_head: str) -> list[str] | None:
    """commit 失败时判断执行者是否已自行完成合并提交。

    命中（HEAD 已离开 base 且 MERGE_HEAD 不存在）返回 base..HEAD 变更文件；
    否则返回 None，由调用方按提交失败处理。
    """
    if not base_head:
        return None
    head = _git(["rev-parse", "HEAD"], cwd=str(ws),
                capture_output=True, text=True)
    now_head = (head.stdout or "").strip()
    merge_head = _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"],
                      cwd=str(ws), capture_output=True, text=True)
    if not (head.returncode == 0 and now_head
            and now_head != base_head and merge_head.returncode != 0):
        return None
    changed = _git(["diff", "--name-only", f"{base_head}..HEAD"],
                    cwd=str(ws), capture_output=True, text=True)
    return [x.strip() for x in (changed.stdout or "").splitlines() if x.strip()]


def finish_conflict_resolution(ws: Path, *, message: str = "pipe: resolve conflicts",
                               base_head: str = ""
                               ) -> tuple[bool, str, list[str]]:
    """汇总 Agent 解决冲突后收口：确认无未合并路径并提交 merge commit。

    决议会话若已自行 `git commit` 完成合并，这里不能再因“无内容可提交”
    把已落主线的解决误报为失败（否则调用方会 abort/删分支并跳过复验）。
    """
    ws = Path(ws)
    with repo_lock(ws):
        left = _git(["diff", "--name-only", "--diff-filter=U"],
                     cwd=str(ws), capture_output=True, text=True)
        remaining = [x.strip() for x in (left.stdout or "").splitlines() if x.strip()]
        if remaining:
            return False, f"仍有未解决冲突：{remaining[:4]}", []
        add = _git(["add", "-A"], cwd=str(ws),
                   capture_output=True, text=True)
        if add.returncode != 0:
            return False, "暂存冲突解决结果失败", []
        r = _git(["-c", "user.name=pipe", "-c", "user.email=pipe@local",
                  "commit", "-qm", message], cwd=str(ws),
                 capture_output=True, text=True)
        if r.returncode != 0:
            changed = _executor_already_merged(ws, base_head)
            if changed is not None:
                return True, "冲突已由执行者提交解决", changed
            return False, ("提交冲突解决失败："
                           + ((r.stdout or "") + (r.stderr or "")).strip()[:160]), []
        changed = _git(["diff", "--name-only", "HEAD~1..HEAD"],
                       cwd=str(ws), capture_output=True, text=True)
        return True, "冲突已解决并合并", [
            x.strip() for x in (changed.stdout or "").splitlines() if x.strip()]


def abort_conflict_merge(ws: Path) -> None:
    try:
        _git(["merge", "--abort"], cwd=str(ws), capture_output=True)
    except Exception:  # noqa: BLE001  # noqa: swallow（git merge --abort 失败时保留未完成的 merge 状态，由调用方报冲突并人工处理）
        pass


__all__ = [
    "EXECUTOR_JOURNAL", "INFRA_PAT", "CHANGE_LIMIT",
    "repo_lock", "ensure_git", "make_worktree",
    "topic_workspace", "ensure_project_workspace", "project_write_lock",
    "project_snapshot_lock", "commit_lock", "commit_paths",
    "changed_files", "stray_files", "workspace_fingerprint",
    "commit_worktree", "merge", "verify", "is_upstream_failure",
    "collect_changes", "frozen_hit", "frozen_patterns",
    "changed_since", "commit_optimistic", "make_isolated_tree",
    "remove_isolated_tree", "merge_isolated_branch",
    "finish_conflict_resolution", "abort_conflict_merge",
]
