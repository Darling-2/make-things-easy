#!/usr/bin/env python3
"""backup.py — 状态备份。由 `due.py` 按"距上次 > 24h"触发，**不是定时器**。

为什么需要
----------
这套系统的价值全在 `~/life` 和 `~/topics` 里：账本、归档、知识、检查点、
每个项目的 git 历史。`git bundle` 只保 agent-stack 本体，保不住运行态；
SD 卡坏一次、或者一次误回滚，这些就没了。

产出
----
    ~/backups/auto/<YYYYmmdd-HHMMSS>/
      agent-stack.bundle   git 全量（所有分支和 tag）
      state.tar.gz         life + topics
      state.db             ~/.hermes/state.db 在线快照（全部会话拓扑与对话记忆）
      MANIFEST.txt         大小 / 条数 / git HEAD / 校验结果

保留最近 `--keep` 份（默认 7），更早的删掉——备份不能变成磁盘杀手。

用法
----
    backup.py                 # 做一份，按策略清理
    backup.py --dry-run       # 只算会做什么
    backup.py --keep 3        # 只留 3 份
    backup.py --list          # 列出现有备份
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

# 走端口，不走裸 subprocess / 裸 json 读写。
# tests/test-layering.py 锁着这两条：`subprocess.run` 上限 0 处，
# 直接 JSON 读写只许降不许升。新代码必须用 PEXEC / PSTATE。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC      # noqa: E402  唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # noqa: E402  宿主 git 硬化入口
from agent_stack.ports import state as PSTATE    # noqa: E402  唯一状态实现
from agent_stack.runtime.paths import home as _paths_home, life_dir  # noqa: E402

# 个人目录根必须走 AGENT_STACK_HOME（测试/多 home 隔离）。
# 仓库根优先 env，否则按本文件定位——写死 `~/agent-stack` 会在
# "仓库不在默认位置"的部署里备份/调用另一份旧副本。
HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parents[1])
LIFE = life_dir()
TOPICS = HOME / "topics"
ROOT = HOME / "backups" / "auto"
#: 会话库：全部对话拓扑/消息/父子会话关系都在这里，hermes-gateway 持有。
#: 不快照它，git bundle + life/topics 保不住"系统记得什么"。
STATE_DB = HOME / ".hermes" / "state.db"

# 打进 state.tar.gz 的目录。checkpoints 只留最近几个：
# 它是"改动前快照"，历史价值低于体积成本。
INCLUDE = ("life", "topics")
SKIP_PARTS = {".git/objects", "__pycache__"}


def _sh(cmd: list[str], cwd: Path | None = None, timeout: int = 300) -> tuple[int, str]:
    r = PEXEC.run(cmd, cwd=str(cwd) if cwd else None, timeout=timeout)
    return r.rc, (r.out + r.err).strip()


def _gitrun(args: list[str], cwd=None, timeout=None, **kw):  # noqa: dup（各脚本独立入口共用同一容错口径；共享落点应是 gitcmd 的容错变体，src 不在本批文件面，下沉后删此副本）
    """宿主 git 唯一入口（ports/gitcmd 硬化）。STACK 是 agent 可写仓库，
    预置 hooksPath/fsmonitor/filter 不能借控制面之手执行。危险配置
    拒绝转成 rc=127 的普通失败，调用方原有 rc 判定/回滚口径不变，
    拒绝理由打到 stderr 留痕，不静默。"""
    try:
        return GITCMD.run(args, cwd=cwd, timeout=timeout, **kw)
    except GITCMD.GitConfigDanger as exc:
        print(f"! {exc}", file=sys.stderr)
        return PEXEC.ExecResult(127, "", str(exc))


def _git_sh(args: list[str], cwd: Path | None = None,
            timeout: int = 300) -> tuple[int, str]:
    """git 的 _sh 形态，走 gitcmd 硬化；被拒 rc=127，备份按失败处理。"""
    r = _gitrun(args, cwd=cwd, timeout=timeout)
    return r.rc, (r.out + r.err).strip()


def _prune_checkpoints(keep: int = 5) -> int:
    """checkpoints 只留最近 keep 个（备份里没必要带全部历史快照）。"""
    d = LIFE / "checkpoints"
    if not d.is_dir():
        return 0
    subs = sorted((p for p in d.iterdir() if p.is_dir()),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return max(0, len(subs) - keep)


def _snap_db(src: Path, dst: Path) -> tuple[bool, str]:
    """在线快照一个 sqlite 库到 dst（sqlite3 backup API）。

    为什么不用 cp：state.db 是 hermes-gateway 正在写的活库，cp 会拷到
    "写一半的页"——文件大小正常、内容损坏，而且坏得悄无声息。backup
    API 在引擎层拿到一致页集，不需要停服务。快照完当场 integrity_check：
    备份里的库必须是"验证过能打开的"，不是"碰巧没报错的"。
    """
    import sqlite3
    s = d = None
    try:
        s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5)
        d = sqlite3.connect(dst)
        s.backup(d)
        row = d.execute("PRAGMA integrity_check").fetchone()
        ok = bool(row) and str(row[0]) == "ok"
        return ok, (str(row[0]) if row else "no-result")
    except (sqlite3.Error, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        for c in (s, d):
            try:
                if c is not None:
                    c.close()
            except sqlite3.Error:  # noqa: swallow（关闭失败不影响已完成的快照）
                pass


def _git_bundle(dest: Path) -> str | None:
    """创建全量 git bundle 并当场 verify；失败返回打印用错误文案。"""
    bundle = dest / "agent-stack.bundle"
    rc, out = _git_sh(["bundle", "create", str(bundle), "--all"], cwd=STACK)
    if rc != 0:
        return f"✗ git bundle 失败：{out[:300]}"
    vrc, vout = _git_sh(["bundle", "verify", str(bundle)], cwd=STACK)
    if vrc != 0:
        return f"✗ bundle 校验失败：{vout[:300]}"
    return None


def _pack_state(tarball: Path) -> tuple[int, str | None]:
    """把 life/topics 等运行态打进 tar.gz；返回 (清理的 checkpoint 数, 错误文案)。"""
    dropped = _prune_checkpoints()
    try:
        with tarfile.open(tarball, "w:gz") as tf:
            for name in INCLUDE:
                base = HOME / name
                if not base.is_dir():
                    continue
                for p in base.rglob("*"):
                    rel = str(p.relative_to(HOME))
                    if any(s in rel for s in SKIP_PARTS):
                        continue
                    if p.is_file():
                        tf.add(p, arcname=rel, recursive=False)
    except (OSError, tarfile.TarError) as exc:
        return dropped, f"✗ 打包失败：{type(exc).__name__}: {exc}"
    return dropped, None


def _snapshot_state_db(dest: Path) -> tuple[int, bool, str, str | None]:
    """在线快照 state.db；返回 (字节数, 是否成功, 原因, 致命错误文案)。

    库不存在时返回 missing；快照失败时删掉半成品文件并给出致命错误。
    """
    if not STATE_DB.is_file():
        return 0, False, "missing", None
    snap = dest / "state.db"
    db_ok, db_why = _snap_db(STATE_DB, snap)
    if not db_ok:
        snap.unlink(missing_ok=True)
        return 0, False, db_why, f"✗ state.db 快照失败：{db_why}"
    return snap.stat().st_size, True, db_why, None


def _count_tar_members(tarball: Path) -> int:
    """统计已打包文件数；tar 不存在时为 0。"""
    if not tarball.exists():
        return 0
    with tarfile.open(tarball, "r:gz") as tf:
        return sum(1 for _ in tf.getmembers())


def _write_manifest(dest: Path, tarball: Path, bundle: Path,
                    dropped: int, db_bytes: int, db_ok: bool,
                    db_why: str) -> tuple[dict, int]:
    """收集 git HEAD/分支、体积与快照结果，原子写 MANIFEST.txt。"""
    rc2, head = _git_sh(["rev-parse", "--short", "HEAD"], cwd=STACK)
    rc3, branches = _git_sh(["branch", "--format=%(refname:short)"], cwd=STACK)
    files = _count_tar_members(tarball)
    man = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "git_head": head if rc2 == 0 else "?",
        "branches": branches.splitlines() if rc3 == 0 else [],
        "bundle_bytes": bundle.stat().st_size,
        "state_bytes": tarball.stat().st_size,
        "state_files": files,
        "checkpoints_pruned": dropped,
        "bundle_verified": True,
        "state_db_bytes": db_bytes,
        "state_db_verified": db_ok,
        "state_db_why": db_why,
    }
    # 走 StatePort：原子写（tmp + os.replace），断电不会留半截清单。
    PSTATE.JsonState(dest).write("MANIFEST.txt", man)
    return man, files


def _rotate_old(dest: Path, keep: int) -> None:
    """只保留最近 keep 份，其余删除并逐份打印。"""
    subs = sorted((p for p in ROOT.iterdir() if p.is_dir()), reverse=True)
    for old in subs[keep:]:
        shutil.rmtree(old, ignore_errors=True)
        print(f"  · 删除旧备份 {old.name}")


def make(keep: int = 7, dry: bool = False) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = ROOT / stamp
    if dry:
        print(f"[dry-run] 会写到 {dest}")
        print(f"[dry-run] 会打包 {', '.join(INCLUDE)}；保留最近 {keep} 份")
        return 0
    dest.mkdir(parents=True, exist_ok=True)

    # ① git 全量：所有分支和 tag，一个文件就能还原整个仓库
    bundle = dest / "agent-stack.bundle"
    bundle_err = _git_bundle(dest)
    if bundle_err:
        print(bundle_err)
        return 1

    # ② 运行态：life + topics
    tarball = dest / "state.tar.gz"
    dropped, pack_err = _pack_state(tarball)
    if pack_err:
        print(pack_err)
        return 1

    # ②½ 会话库快照：库存在但快不出来 = 备份残缺，宁可报错重试，
    # 不能让"缺了整本回忆的备份"顶着绿色清单混进保留轮换。
    db_bytes, db_ok, db_why, db_fatal = _snapshot_state_db(dest)
    if db_fatal:
        print(db_fatal)
        return 1

    # ③ 清单：以后要判断"这份备份完不完整"靠它
    man, files = _write_manifest(
        dest, tarball, bundle, dropped, db_bytes, db_ok, db_why)

    print(f"✓ 备份完成 {dest}")
    print(f"  bundle {man['bundle_bytes'] / 1e6:.1f} MB（已校验）"
          f"｜state {man['state_bytes'] / 1e6:.1f} MB / {files} 个文件")
    if db_ok:
        print(f"  state.db {db_bytes / 1e6:.1f} MB（integrity ok）")
    else:
        print("  · state.db 不存在（本机没装 hermes），跳过快照")
    if dropped:
        print(f"  checkpoints 只带了最近 5 个（跳过 {dropped} 个旧快照）")

    # ④ 清理：只留最近 keep 份
    _rotate_old(dest, keep)
    return 0


def list_backups() -> int:
    if not ROOT.is_dir():
        print("还没有自动备份")
        return 0
    rows = sorted((p for p in ROOT.iterdir() if p.is_dir()), reverse=True)
    total = 0
    for p in rows:
        sz = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        total += sz
        man = PSTATE.JsonState(p).read("MANIFEST.txt", {}) or {}
        head = str(man.get("git_head") or "?")
        print(f"  {p.name}  {sz / 1e6:6.1f} MB  HEAD={head}")
    print(f"  共 {len(rows)} 份，{total / 1e6:.1f} MB")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        return list_backups()
    t0 = time.time()
    rc = make(keep=max(1, a.keep), dry=a.dry_run)
    print(f"  用时 {time.time() - t0:.1f}s")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
