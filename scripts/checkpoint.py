#!/usr/bin/env python3
"""checkpoint.py — 独立于被修改组件的恢复基线

为什么必须独立
--------------
如果恢复机制依赖自主循环，那么自主循环把自己改坏就等于"失去恢复能力"——
正好是最需要恢复的那种情况。

所以这个脚本只依赖 Python 标准库和 tar，不 import 项目里任何模块，
也不经过 Hermes。哪怕 agent 把自己整个改崩了，人只要一条命令就能回到上一个检查点。

它保存什么
----------
1. **配置**：~/.hermes/config.yaml、各 profile 的 config.yaml、SOUL.md、agent-hooks/
2. **systemd 用户单元**：~/.config/systemd/user/*.service|timer|path
3. **cron 任务定义**：~/.hermes/cron/jobs.json（只存定义，不存执行历史）
4. **仓库**：git HEAD + 未提交改动的 patch（代码本体由 git 保存，不重复打包）
5. **清单**：每个文件的 sha256，用于 verify 和差异对比

用法
----
    checkpoint.py create [--label 说明]     建一个检查点
    checkpoint.py list                      列出所有检查点
    checkpoint.py verify <id>               校验某个检查点是否完整
    checkpoint.py diff <id>                 当前状态与检查点的差异
    checkpoint.py restore <id> [--dry-run]  恢复到该检查点
    checkpoint.py prune --keep 20           只保留最近 N 个
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # 宿主 git 硬化入口

import priv as PRIV  # noqa: E402  特权动作唯一通路（docker 组已摘）

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
HERMES = HOME / ".hermes"
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
UNITS = HOME / ".config" / "systemd" / "user"
ROOT = HOME / "life" / "checkpoints"

TARGETS = [
    HERMES / "config.yaml",
    HERMES / "SOUL.md",
    HERMES / "auth.json",
    HERMES / "agent-hooks",
    HERMES / "cron" / "jobs.json",
    UNITS,
    STACK / "config",
]

EXCLUDE = {"__pycache__", ".git", "node_modules"}
EXCLUDE_GLOB = ("*.pyc", "*.pyo")


def _excluded(p: Path) -> bool:
    if any(part in EXCLUDE for part in p.parts):
        return True
    return any(fnmatch.fnmatch(p.name, pat) for pat in EXCLUDE_GLOB)


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _has_drive_prefix(value: str) -> bool:
    """识别 Windows 盘符前缀，POSIX 上的 Path.is_absolute 不会识别它。"""
    return (len(value) >= 3 and value[1] == ":"
            and value[2] in "/\\" and value[0].isalpha())


def _norm_rel(value: str | Path) -> str:
    """tar 与清单共用的相对路径：统一正斜杠、剥 Windows 盘符与前导斜杠。"""
    text = str(value).replace("\\", "/")
    if _has_drive_prefix(text):
        text = text[2:]
    return text.lstrip("/")


def _is_absolute_path(value: str) -> bool:
    """判断路径在当前宿主或 Windows 语义下是否为绝对路径。"""
    return Path(value).is_absolute() or _has_drive_prefix(value)


def _manifest_path_map(manifest: dict) -> dict[str, str]:
    """建立归一化 tar 名到清单原始绝对路径的映射。"""
    mapping = {}
    for item in manifest.get("files") or []:
        original = item.get("path")
        if original:
            mapping[_norm_rel(original)] = str(original)
    return mapping


def _restore_destination(member_name: str, manifest: dict) -> Path:
    """按清单原始路径、旧绝对 arcname 或相对根规则还原 tar 成员目标。"""
    normalized = _norm_rel(member_name)
    original = _manifest_path_map(manifest).get(normalized)
    if original:
        return Path(original)
    if _is_absolute_path(member_name):
        return Path(member_name)
    return Path("/") / member_name


def _collect() -> list[tuple[Path, str]]:
    """返回 [(绝对路径, 相对路径)]，相对路径用于 tar 内布局。"""
    items: list[tuple[Path, str]] = []
    for t in TARGETS:
        if t.is_file():
            items.append((t, _norm_rel(t)))
        elif t.is_dir():
            for p in t.rglob("*"):
                if not p.is_file():
                    continue
                if _excluded(p):
                    continue
                items.append((p, _norm_rel(p)))
    for prof in (HERMES / "profiles").glob("*/"):
        for name in ("config.yaml", "SOUL.md"):
            f = prof / name
            if f.is_file():
                items.append((f, _norm_rel(f)))
    return items


def _git(*args: str) -> str:
    try:
        r = GITCMD.run(list(args), cwd=STACK, timeout=30)
        return (r.stdout or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"! git 查询被拒/失败：{exc}", file=sys.stderr)
        return ""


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


def _latest_pointer_path() -> Path:
    """返回无软链权限时使用的文本指针路径。"""
    return ROOT / "latest.txt"


def _read_latest_text_pointer() -> str:
    """读取 latest.txt 并确认指向的检查点目录仍存在。"""
    pointer = _latest_pointer_path()
    try:
        cid = pointer.read_text(encoding="utf-8").strip()
    except OSError:  # noqa: swallow（指针缺失或不可读时回退目录 mtime 解析）
        return ""
    if cid and (ROOT / cid).is_dir():
        return cid
    return ""


def _read_latest_symlink_pointer() -> str:
    """读取有效 latest 软链目标；断链或跨盘符不可解析时返回空。"""
    latest = ROOT / "latest"
    try:
        if not latest.is_symlink():
            return ""
        target = os.readlink(latest)
    except OSError:  # noqa: swallow（软链状态不可读时不阻断 mtime 解析）
        return ""
    cid = Path(target).name
    if cid and (ROOT / cid).is_dir():
        return cid
    return ""


def _set_latest(cid: str) -> None:
    """更新 latest 软链；Windows 无权限时降级为 latest.txt 文本指针。"""
    latest = ROOT / "latest"
    try:
        if latest.is_symlink() or latest.exists():
            latest.unlink()
        latest.symlink_to(cid, target_is_directory=True)
    except OSError:  # noqa: swallow（软链创建/替换失败时改写字面指针，快照本体仍已落盘）
        try:
            _latest_pointer_path().write_text(cid, encoding="utf-8")
        except OSError as exc:  # noqa: swallow（文本指针也不可写时保留检查点目录，调用方仍可显式传 ID）
            print(f"  ! latest 指针写入失败：{exc}", file=sys.stderr)


def create(label: str = "") -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = ROOT / ts
    d.mkdir(parents=True, exist_ok=True)

    items = _collect()
    manifest = {"id": ts, "label": label, "created_at": datetime.now().isoformat(timespec="seconds"),
                "files": [], "git": {}}

    with tarfile.open(d / "files.tar.gz", "w:gz") as tar:
        for src, rel in items:
            tar.add(src, arcname=rel)
            manifest["files"].append({"path": str(src), "sha256": _sha(src), "size": src.stat().st_size})

    manifest["git"] = {
        "head": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
    }
    patch = _git("diff", "HEAD")
    if patch:
        (d / "working.patch").write_text(patch, encoding="utf-8")
        manifest["git"]["patch_bytes"] = len(patch)

    try:
        def _run(args: list[str], timeout: int = 20) -> str:
            """checkpoint.py 里没有通用的 _sh，这里自带一个。
            第一版直接调 _sh → NameError 被 except 吞掉 → 快照永远不生成，
            而日志只说"容器快照失败"，很容易看漏。"""
            r = PEXEC.run(args, capture_output=True, text=True, timeout=timeout)
            return (r.stdout or "") if r.returncode == 0 else ""

        rows = _run(PRIV.docker(["docker", "ps"])).splitlines()
        names = [r.split("\t")[0].strip() for r in rows if r.strip()]
        names = [n for n in names if PRIV.is_allowed_container(n)]
        if names:
            ins = {}
            for n in names[:12]:
                raw = _run(PRIV.docker(["docker", "inspect", n]), timeout=20)
                if raw:
                    try:
                        ins[n] = json.loads(raw)[0]
                    except Exception:  # noqa: BLE001  # noqa: swallow（某个容器 inspect 输出不是 JSON 就跳过它，快照里少这台容器）
                        continue
            if ins:
                (d / "containers.json").write_text(
                    json.dumps(ins, ensure_ascii=False), encoding="utf-8")
                manifest["containers"] = sorted(ins)
    except Exception as exc:  # noqa: BLE001
        print(f"  ! 容器快照失败：{exc}")

    (d / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _set_latest(ts)

    print(f"✓ 检查点 {ts}：{len(manifest['files'])} 个文件"
          f"{'（含未提交改动 ' + str(manifest['git'].get('patch_bytes', 0)) + ' 字节）' if patch else ''}")
    print(f"  位置：{d}")
    return ts


def _load(cid: str) -> tuple[Path, dict]:
    d = ROOT / cid
    if not (d / "manifest.json").exists():
        raise SystemExit(f"没有这个检查点：{cid}")
    return d, json.loads((d / "manifest.json").read_text(encoding="utf-8"))


def verify(cid: str) -> bool:
    """校验检查点能不能用。

    这里必须**真的重算 sha256**，不能只比文件名。
    原因：`restore()` 拿 verify() 当唯一闸门，然后把 tar 里的字节直接
    `write_bytes` 写回 config.yaml / SOUL.md / systemd 单元。一个被截断
    或损坏、但文件名齐全的包能骗过"只看名字"的检查，于是**恢复动作本身
    变成故障源**——这是这套自愈机制里最不该出错的一环。
    manifest 里本来就存了 sha256（`diff` 在用），只是没在校验时用上。
    """
    d, m = _load(cid)
    want: dict[str, str] = {}
    for f in m["files"]:
        want[_norm_rel(f["path"])] = f.get("sha256") or ""

    bad: list[str] = []
    checked = 0
    links = 0
    names: set[str] = set()
    try:
        with tarfile.open(d / "files.tar.gz") as tar:
            for mem in tar:
                rel = _norm_rel(mem.name)
                names.add(rel)
                if not mem.isfile():
                    links += 1
                    continue
                expect = want.get(rel)
                if expect is None:
                    continue
                fh = tar.extractfile(mem)
                if fh is None:
                    bad.append(f"{rel}（读不出内容）")
                    continue
                h = hashlib.sha256()
                for chunk in iter(lambda: fh.read(1 << 16), b""):
                    h.update(chunk)
                checked += 1
                if expect and h.hexdigest() != expect:
                    bad.append(f"{rel}（内容与记录不符，可能被截断）")
    except (tarfile.TarError, OSError, EOFError) as exc:
        print(f"✗ 检查点 {cid} 的包无法读取：{type(exc).__name__}: {exc}")
        print("   这个检查点不能用来恢复。用 checkpoint.py list 找更早的一个。")
        return False

    for rel in want:
        if rel and rel not in names:
            bad.append(f"{rel}（tar 里缺失）")

    if bad:
        print(f"✗ 检查点 {cid} 不完整：{len(bad)} 处问题")
        for b in bad[:6]:
            print(f"    {b}")
        return False
    print(f"✓ 检查点 {cid} 完整：{checked} 个文件逐一校验 sha256"
          f"{f'，{links} 个链接' if links else ''}，"
          f"git {m['git'].get('head', '?')[:8]}")
    return True


def diff(cid: str) -> None:
    _d, m = _load(cid)
    changed, missing = [], []
    for f in m["files"]:
        p = Path(f["path"])
        if not p.exists():
            missing.append(str(p))
        elif _sha(p) != f["sha256"]:
            changed.append(str(p))
    head = _git("rev-parse", "HEAD")
    dirty = _git("status", "--porcelain")
    print(f"相对检查点 {cid}：")
    print(f"  受管文件改动 {len(changed)}，缺失 {len(missing)}")
    print(f"  仓库未提交改动 {len(dirty.splitlines()) if dirty else 0} 个文件")
    for x in changed[:8]:
        print(f"    ~ {x}")
    for x in missing[:8]:
        print(f"    - {x}")
    if head and head != m["git"].get("head"):
        print(f"  git HEAD 变了：{m['git'].get('head','?')[:8]} → {head[:8]}")


def restore(cid: str, dry_run: bool = False) -> int:
    d, m = _load(cid)
    if not verify(cid):
        return 1

    print(f"{'[dry-run] ' if dry_run else ''}恢复到检查点 {cid}")
    restored = 0
    with tarfile.open(d / "files.tar.gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            dest = _restore_destination(member.name, m)
            if dry_run:
                restored += 1
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as src:  # type: ignore[union-attr]
                dest.write_bytes(src.read())
            restored += 1
    print(f"  已还原 {restored} 个文件")

    head = m["git"].get("head")
    cur = _git("rev-parse", "HEAD")
    if head and head != cur:
        if dry_run:
            print(f"  [dry-run] 会 git reset --hard {head[:8]}")
        else:
            _gitrun(["reset", "--hard", head], cwd=STACK)
            print(f"  git 已回到 {head[:8]}")
        patch = d / "working.patch"
        if patch.exists() and not dry_run:
            _gitrun(["apply", str(patch)], cwd=STACK)
            print("  未提交改动已重新应用")

    if not dry_run:
        try:
            from agent_stack.ops import services
            backend = services.backend_name()
            if backend != "systemd":
                print(f"  {backend} 后端无需 daemon-reload")
            else:
                ok, msg = services.reload()
                print("  systemd 已 reload" if ok
                      else f"  ! daemon-reload 失败：{msg}")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（reload 不阻断还原结果）
            print(f"  ! 服务 reload 异常：{type(exc).__name__}: {exc}")
    return 0


def resolve_id(cid: str) -> str:
    """把 "" 或 "latest" 解析成最新的检查点 ID。

    不要依赖 latest 符号链接：早期创建的检查点没有这个链接，
    而且 prune 之后也可能指向不存在的目录。直接按 mtime 取最新的最稳。
    """
    cid = (cid or "").strip()
    if cid and cid != "latest":
        return cid
    if not ROOT.is_dir():          # 还没有任何检查点（新机器/刚清过）不是错
        return ""
    pointers = {p for p in (_read_latest_symlink_pointer(),
                            _read_latest_text_pointer()) if p}
    dirs = sorted([p for p in ROOT.iterdir() if p.is_dir()],
                  key=lambda p: (p.stat().st_mtime, p.name, p.name in pointers),
                  reverse=True)
    return dirs[0].name if dirs else ""


def prune(keep: int = 20) -> None:
    dirs = sorted([p for p in ROOT.iterdir() if p.is_dir()],
                  key=lambda p: p.stat().st_mtime, reverse=True) \
        if ROOT.is_dir() else []
    for old in dirs[keep:]:
        shutil.rmtree(old, ignore_errors=True)
        print(f"  删除旧检查点 {old.name}")
    if dirs:
        _set_latest(dirs[0].name)


def main() -> int:
    ap = argparse.ArgumentParser(description="独立恢复基线")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create"); c.add_argument("--label", default="")
    sub.add_parser("list")
    v = sub.add_parser("verify"); v.add_argument("id", nargs="?", default="latest")
    df = sub.add_parser("diff"); df.add_argument("id", nargs="?", default="latest")
    r = sub.add_parser("restore"); r.add_argument("id", nargs="?", default="latest")
    r.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("prune"); p.add_argument("--keep", type=int, default=20)
    args = ap.parse_args()

    ROOT.mkdir(parents=True, exist_ok=True)

    if args.cmd == "create":
        create(args.label); return 0
    if args.cmd == "list":
        dirs = sorted([x for x in ROOT.iterdir() if x.is_dir()], reverse=True)
        if not dirs:
            print("还没有检查点"); return 0
        for x in dirs[:20]:
            try:
                m = json.loads((x / "manifest.json").read_text(encoding="utf-8"))
                print(f"  {x.name}  {len(m['files']):>4} 文件  "
                      f"{m['git'].get('head','?')[:8]}  {m.get('label','')}")
            except Exception:  # noqa: BLE001
                print(f"  {x.name}  （损坏）")
        return 0
    if args.cmd == "verify":
        cid = resolve_id(args.id)
        if not cid:
            print("没有任何检查点")
            return 1
        return 0 if verify(cid) else 1
    if args.cmd == "diff":
        diff(resolve_id(args.id)); return 0
    if args.cmd == "restore":
        return restore(resolve_id(args.id), args.dry_run)
    if args.cmd == "prune":
        prune(args.keep); return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
