"""交付物集中地 —— 每个交付完的 topic：最终产物 + 报告 + 账目，一个文件夹。

~/deliverables/<topic>/
  README.md       人读的交付说明（目标/结局/终审/清单）
  report.md       汇总报告副本（`topics/<topic>/report.md`）
  files/          最终产物副本（write_set ∪ ASSEMBLY-REPORT.md，保留相对路径）
  manifest.json   机器清单（元数据/终审/工作流/每个文件的字节数与 sha256）
~/deliverables/INDEX.md     人读索引（按关闭时间倒序）
~/deliverables/index.json   机器索引（console / 脚本消费）

设计原则
--------
· **一个项目一个文件夹**：人和系统都只需记住一个根目录，再按 topic 名进去；
  不用钻进 topics/<name>/workspace 翻 git，也不用量日志猜"最后交了什么"。
· **副本，不是移动**——workspace 的 git 历史仍是真身，这里是取阅点。
· **副本可校验**：每个文件带 sha256，manifest 是唯一机器事实源。
· **收集失败绝不影响交付关闭**（fail-open）：调用方 try/except + 留痕，
  回填任务（due deliverables）按清单兜底。
· **幂等**：重复 collect 重写同一文件夹；旧产物里不再属于本次交付的副本
  会被清掉（只动 manifest 里登记过的 files/ 路径，不碰人手工放进去的文件）。
· epic 视角：manifest 带 source_epic（epic 切片条目），按它过滤即得
  "一个 epic 交了什么"。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

from agent_stack.core.hash import sha256_file
from agent_stack.runtime.paths import home as _home
from agent_stack.store.jsonio import atomic_text, read_json, read_json_object
from agent_stack.store.topic import TopicStore
from agent_stack.flow.unit_acceptance import acceptance_strength

#: 除 write_set 外必收的报告类文件
REPORT_FILES = ("ASSEMBLY-REPORT.md",)
#: 报告副本在交付包里的文件名
REPORT_COPY = "report.md"
BRIEF_COPY = "BRIEF.md"
SCORECARD_COPY = "scorecard.json"
RESULT_COPY = "RESULT.md"
README = "README.md"
MANIFEST = "manifest.json"
FILES_DIR = "files"
#: 单文件副本上限（防呆：账本/日志误入 write_set 时别把 1GB 拷进来）
MAX_FILE_BYTES = 10 * 1024 * 1024
#: 这些名字不是交付物：执行者的流水、git 元数据、python 字节码
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
SKIP_FILES = {".gitkeep", "progress.jsonl"}

_TEXT_SUFFIX = {
    ".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".py", ".sh", ".toml",
    ".csv", ".html", ".htm", ".css", ".js", ".ts", ".ini", ".cfg", ".xml",
}


# ── 路径 ────────────────────────────────────────────────────
def root() -> Path:
    """交付物根。AGENT_STACK_DELIVERABLES 供测试/多 home 隔离。"""
    return Path(os.environ.get("AGENT_STACK_DELIVERABLES")
                or (_home() / "deliverables"))


def delivery_dir(topic: str) -> Path:
    return root() / str(topic or "").strip()


def load_manifest(topic: str) -> dict | None:
    d = read_json(delivery_dir(topic) / MANIFEST, None)
    return d if isinstance(d, dict) else None


def load_all() -> list[dict]:
    """全部交付包的 manifest（按关闭时间倒序）。读不到单个就跳过该目录。"""
    out: list[dict] = []
    for mf in sorted(root().glob("*/manifest.json")):
        d = read_json_object(mf)
        if str(d.get("topic") or ""):
            out.append(d)
    out.sort(key=lambda m: str(m.get("closed_at") or ""), reverse=True)
    return out


def resolve_file(topic: str, rel: str) -> Path | None:
    """交付包里的一个文件。**越界一律 None**：面板是局域网可访问的，
    不能让 `../../.ssh/id_ed25519` 这种路径读出去。"""
    base = delivery_dir(topic).resolve()
    try:
        p = (base / str(rel or "").strip().lstrip("/")).resolve()
    except (OSError, ValueError):
        return None
    if p != base and base not in p.parents:
        return None
    if not p.is_file():
        return None
    return p


# ── 文本/原子写 ─────────────────────────────────────────────
def _read_text(path: Path, limit: int = 0) -> str:
    try:
        body = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return body[:limit] if limit else body


def _git_head(ws_dir: Path) -> str:
    """产物真身的 commit。读不到写空串——不猜一个哈希。"""
    try:
        from agent_stack.ports import gitcmd as GITCMD
        r = GITCMD.run(["rev-parse", "HEAD"], cwd=str(ws_dir),
                      capture_output=True, text=True, timeout=10)
        return (r.out or "").strip() if r.rc == 0 else ""
    except Exception:  # noqa: BLE001  # noqa: swallow（git 不在/仓库坏：留空）
        return ""


def _norm_rel(rel: str) -> str:
    """write_set 相对路径归一；非法路径返回空串（收集器记 missing，不中断）。"""
    from agent_stack.core.workspace_paths import normalize_write_path
    try:
        return normalize_write_path(rel)
    except ValueError:
        return ""


def _skipped(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    return name in SKIP_FILES or name.endswith(".pyc")


def _iter_files(ws_dir: Path, rel: str):
    """安全展开 write_set；链接/越界/非普通文件直接拒绝，不静默跟随。

    生成器用 ``(rel, path, error)`` 三元组向上报告；error 非空时调用方
    必须记 missing，不能把“拒绝读取”当成“没有声明”。
    """
    from agent_stack.flow import unit_aggregation as UA

    rel = _norm_rel(rel)
    if not rel:
        yield rel, None, "非法或越界写集路径"
        return
    try:
        src = UA._path(ws_dir, rel)
        if src.is_dir() and not src.is_symlink():
            for base, dirnames, filenames in os.walk(src, followlinks=False):
                dirnames.sort()
                filenames.sort()
                for name in dirnames + filenames:
                    p = Path(base) / name
                    sub = p.relative_to(ws_dir).as_posix()
                    try:
                        UA._path(ws_dir, sub)
                        if p.is_dir() and not p.is_symlink() \
                                and not getattr(p, "is_junction", lambda: False)():
                            continue
                        if not p.is_file():
                            continue
                        if not _skipped(sub):
                            yield sub, p, ""
                    except (OSError, ValueError) as exc:
                        yield sub, None, f"{type(exc).__name__}: {exc}"
        elif src.is_file() and not _skipped(rel):
            yield rel, src, ""
    except (OSError, ValueError) as exc:
        yield rel, None, f"{type(exc).__name__}: {exc}"


# ── 收集 ────────────────────────────────────────────────────
def _audit_from_events(tdir: Path) -> dict | None:
    """回填时没有内存里的终审结论：只认账本里真的写过的事件，不猜。"""
    last = None
    try:
        for ln in (tdir / "events.jsonl").read_text(
                encoding="utf-8", errors="replace").splitlines()[-400:]:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（单行 JSON 损坏 = 跳过该行；这一行丢了只影响终审信息是否补全，其余事件与交付收集照常）
                continue
            if str(e.get("event") or "") == "final.review":
                last = {"verdict": e.get("verdict") or "",
                        "outcome": e.get("outcome") or "",
                        "rounds": e.get("rounds") or 0,
                        "auditor_model": e.get("auditor_model") or ""}
    except OSError:  # noqa: swallow（老 topic 可能没有事件文件）
        return None
    return last


def _file_entry(dest: Path, rel: str, src: Path, workstream: str,
                data: bytes | None = None) -> dict:
    if data is None:
        # 兼容旧调用：没有预读快照时也必须经过同一安全读取，不得 copy2
        # 跟随源路径上的 symlink。
        from agent_stack.flow import unit_aggregation as UA
        data = UA._read(src.parent, src.name)
    # 所有入口只写已经校验的字节快照，不能再按 src 路径复制一次，否则
    # 检查后被替换成链接仍会读取外部内容。
    from agent_stack.flow import unit_aggregation as UA
    root = dest / FILES_DIR
    target = UA._path(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target = UA._path(root, rel)
    if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
        raise ValueError(f"交付目标是链接，拒绝写入：{rel}")
    target.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL \
        | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        Path(target).unlink(missing_ok=True)
        raise
    digest = hashlib.sha256(data).hexdigest()
    return {"path": f"{FILES_DIR}/{rel}", "source": rel,
            "bytes": len(data), "sha256": digest,
            "workstream": workstream}


def _old_paths(manifest: dict | None) -> set[str]:
    out: set[str] = set()
    for x in ((manifest or {}).get("files") or []):
        if isinstance(x, dict):
            p = str(x.get("path") or "")
        else:
            p = f"{FILES_DIR}/{x}"
        if p:
            out.add(p)
    return out


def _prune(dest: Path, keep: set[str], old: set[str]) -> int:
    """删掉上一版登记过、这一版不再交付的副本。只动 files/ 下登记过的路径。"""
    removed = 0
    fdir = dest / FILES_DIR
    for rel in sorted(old - keep):
        if not rel.startswith(FILES_DIR + "/"):
            continue
        p = (dest / rel)
        try:
            base = fdir.resolve()
            rp = p.resolve()
            if base not in rp.parents:
                continue
            if rp.is_file():
                rp.unlink()
                removed += 1
        except OSError:  # noqa: swallow（删不掉就留着：多一个旧副本不算错）
            continue
    # 清空目录（自底向上），不删 files/ 本身
    if fdir.is_dir():
        for d in sorted(fdir.rglob("*"), key=lambda x: len(x.parts),
                        reverse=True):
            if d.is_dir():
                try:
                    d.rmdir()
                except OSError:  # noqa: swallow（非空/无权限：留着）
                    pass
    return removed


def collect(store: TopicStore, topic: str, *, audit: dict | None = None,
            log=None) -> dict | None:
    """收集一个 topic 的最终产物。返回 manifest；没有 workspace 时 None。

    `audit`：关闭时 runner 手里的终审结论（verdict / auditor / cross_family /
    panel）。回填时为空，此时只读账本里真实存在的事件，不编造。
    """
    log = log or (lambda m: None)
    if not store.exists(topic):
        return None
    t = store.load(topic)
    tdir = store.dir(topic)
    ws_dir = tdir / "workspace"
    if not ws_dir.is_dir():
        return None

    meta: dict = {}
    try:
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（meta 缺：字段留空照收）
        pass

    wss = []
    try:
        wss = store.load_workstreams(topic)
    except Exception:  # noqa: BLE001  # noqa: swallow（账读不到：文件清单靠报告兜底）
        pass

    dest = delivery_dir(topic)
    old = load_manifest(topic)
    files: list[dict] = []
    missing: list[dict] = []
    seen: dict[str, str] = {}
    quad_units: list[dict] = []

    def note_missing(row: dict, kind: str = "") -> None:
        """记录交付缺口；kind 供回执/控制台汇总，不靠前端解析中文原因。"""
        why = str(row.get("why") or "")
        if not kind:
            if "哈希" in why:
                kind = "hash_mismatch"
            elif "超过" in why or "上限" in why:
                kind = "too_large"
            elif "拷贝失败" in why:
                kind = "copy_failed"
            elif "清单损坏" in why or "收集失败" in why:
                kind = "manifest_error"
            else:
                kind = "missing"
        row["kind"] = kind
        missing.append(row)

    def add(src_rel: str, workstream: str, root: Path | None = None) -> None:
        hit = False
        base = root or ws_dir
        for rel, src, error in _iter_files(base, src_rel):
            hit = True
            if error:
                note_missing({"path": rel, "why": error}, "copy_failed")
                continue
            if rel in seen:
                continue
            try:
                from agent_stack.flow import unit_aggregation as UA
                data = UA._read(base, rel)
                if len(data) > MAX_FILE_BYTES:
                    note_missing({"path": rel,
                                  "why": f"超过 {MAX_FILE_BYTES // 1048576}MB 上限，未复制"},
                                 "too_large")
                    continue
                files.append(_file_entry(dest, rel, src, workstream, data=data))
                seen[rel] = workstream
            except (OSError, ValueError) as exc:  # 链接/硬链接/读取变化/拷贝失败均不复制
                log(f"  ! {rel} 安全读取或拷贝失败：{exc}")
                note_missing({"path": rel, "why": f"{type(exc).__name__}: {exc}"},
                             "copy_failed")
        if not hit:
            note_missing({"path": src_rel,
                          "why": "源文件不存在、为空目录或为符号链接"}, "missing")

    for w in wss:
        for f in (w.write_set or []):
            if str(f).strip():
                add(str(f), str(w.id))
    for extra in REPORT_FILES:
        if _norm_rel(extra) not in seen:
            # Quad 的根报告来自 phase3_aggregated/report.md，不要求
            # workspace 里再有一份 ASSEMBLY-REPORT.md；否则 manifest 会
            # 多出一条假的 missing。
            if str(getattr(t, "engine_version", "")) == "quad_step_v1":
                continue
            add(extra, "报告")

    # ── Quad 单元树：从每个 Unit 的 phase3_aggregated 收交付 ──────────
    # Quad Topic 没有 workstream，上面的 write_set 收集会得到空包。
    # 这里按 Unit 的聚合清单收：交付目录用 units/<unit_id>/<path> 分区，
    # 避免不同 Unit 同名文件互相覆盖；sha256 以实际副本重算为准。
    if str(getattr(t, "engine_version", "")) == "quad_step_v1" \
            and str(getattr(t, "root_topic_id", "") or "").strip():
        try:
            from agent_stack.store.quad import QuadStore
            q = QuadStore(store, topic)
            for unit in q.list():
                # 退役/被替代的 Unit 不进入最终交付：它们的产物是旧轮次，
                # 收进来会让交付包看起来有两个版本。
                if unit.control_state == "retired" or str(unit.superseded_by or "").strip():
                    continue
                quad_units.append({
                    "unit_id": unit.unit_id, "goal": str(unit.goal or "")[:240],
                    "phase": unit.phase,
                    "outcome": ("succeeded" if unit.phase == "COMPLETED"
                                else "failed" if unit.phase == "FAILED" else ""),
                    "children": list(unit.children_ids or []),
                    "depends_on": list(unit.depends_on or []),
                })
                agg = tdir / "nodes" / unit.unit_id / "phase3_aggregated"
                man_path = agg / "manifest.json"
                from agent_stack.flow import unit_aggregation as UA
                if not man_path.is_file():
                    if unit.phase == "COMPLETED" and not unit.superseded_by:
                        note_missing({"path": f"units/{unit.unit_id}/manifest.json",
                                      "why": "已完成 Unit 缺少聚合清单，无法证明交付完整"},
                                     "manifest_error")
                    continue
                try:
                    man_data = UA._read(agg, "manifest.json")
                    man = json.loads(man_data.decode("utf-8"))
                    if not isinstance(man, dict):
                        raise ValueError("manifest_not_object")
                except (OSError, ValueError):
                    note_missing({"path": f"units/{unit.unit_id}",
                                  "why": "聚合清单损坏或不是安全普通文件，无法核对产物"},
                                 "manifest_error")
                    continue
                raw_entries = man.get("files")
                if not isinstance(raw_entries, list):
                    note_missing({"path": f"units/{unit.unit_id}/manifest.json",
                                  "why": "聚合清单 files 不是列表"}, "manifest_error")
                    raw_entries = []
                generated: set[str] = set()
                for entry in raw_entries:
                    if not isinstance(entry, dict):
                        note_missing({"path": f"units/{unit.unit_id}/manifest.json",
                                      "why": "聚合清单条目不是 object"}, "unverified")
                        continue
                    rel = _norm_rel(str(entry.get("path") or ""))
                    if not rel:
                        note_missing({"path": f"units/{unit.unit_id}/manifest.json",
                                      "why": "聚合清单条目路径非法"}, "unverified")
                        continue
                    if _skipped(rel):
                        continue
                    generated.add(rel)
                    out_rel = f"units/{unit.unit_id}/{rel}"
                    if out_rel in seen:
                        continue
                    expected = entry.get("sha256")
                    size = entry.get("bytes")
                    try:
                        # 保留名同名交付物的快照在 _snapshot/（manifest.snapshot）。
                        data = UA._read(
                            agg, str(entry.get("snapshot") or rel))
                    except FileNotFoundError:
                        note_missing({"path": out_rel,
                                      "why": "聚合清单登记但文件不存在"}, "missing")
                        continue
                    except (OSError, ValueError) as exc:
                        note_missing({"path": out_rel,
                                      "why": f"聚合文件不是安全普通文件或读取失败：{exc}"},
                                     "copy_failed")
                        continue
                    if not isinstance(expected, str) \
                            or not re.fullmatch(r"[0-9a-fA-F]{64}", expected) \
                            or isinstance(size, bool) or not isinstance(size, int) \
                            or size < 0:
                        note_missing({"path": out_rel,
                                      "why": "聚合清单缺少有效 sha256 或 bytes 形状非法"},
                                     "unverified")
                        continue
                    actual = hashlib.sha256(data).hexdigest()
                    if actual.lower() != expected.lower():
                        note_missing({"path": out_rel,
                                      "why": "聚合清单哈希与实际文件不符"},
                                     "hash_mismatch")
                        continue
                    if len(data) != size:
                        note_missing({"path": out_rel,
                                      "why": "聚合清单 bytes 与实际内容不符"},
                                     "unverified")
                        continue
                    if len(data) > MAX_FILE_BYTES:
                        note_missing({
                            "path": out_rel,
                            "why": f"超过 {MAX_FILE_BYTES // 1048576}MB 上限，未复制"},
                            "too_large")
                        continue
                    try:
                        files.append(_file_entry(dest, out_rel, agg / rel,
                                                 f"unit:{unit.unit_id}", data=data))
                        seen[out_rel] = f"unit:{unit.unit_id}"
                    except (OSError, ValueError) as exc:
                        note_missing({"path": out_rel,
                                      "why": f"{type(exc).__name__}: {exc}"},
                                     "copy_failed")
                reported_missing: set[str] = set()
                raw_missing = man.get("missing") or []
                if not isinstance(raw_missing, list):
                    note_missing({"path": f"units/{unit.unit_id}/manifest.json",
                                  "why": "聚合清单 missing 不是列表"}, "manifest_error")
                    raw_missing = []
                for row in raw_missing:
                    if not isinstance(row, dict):
                        continue
                    rel = _norm_rel(str(row.get("path") or ""))
                    if not rel:
                        continue
                    reported_missing.add(rel)
                    note_missing({"path": f"units/{unit.unit_id}/{rel}",
                                  "why": str(row.get("why") or "C1 声明的产物未生成")},
                                 "missing")
                declared = man.get("declared") or []
                if not isinstance(declared, list):
                    note_missing({"path": f"units/{unit.unit_id}/manifest.json",
                                  "why": "聚合清单 declared 不是列表"}, "manifest_error")
                    declared = []
                for value in declared:
                    rel = _norm_rel(str(value or ""))
                    if not rel:
                        note_missing({"path": f"units/{unit.unit_id}/{value}",
                                      "why": "C1 声明路径非法，无法核对产物"}, "missing")
                        continue
                    if _skipped(rel):
                        # 跳过文件（progress.jsonl/.gitkeep/__pycache__ 等）
                        # 本就不进交付包；即便聚合器把它写进 declared 也不
                        # 该按缺件把完整交付标成 incomplete。
                        continue
                    covered = any(x == rel or x.startswith(rel + "/")
                                  for x in generated | reported_missing)
                    if not covered:
                        note_missing({"path": f"units/{unit.unit_id}/{rel}",
                                      "why": "C1 已声明，但聚合清单和工作区均无产物"},
                                     "missing")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（Quad 收集失败：交付照收，缺项如实记）
            note_missing({"path": "units", "why": f"{type(exc).__name__}: {exc}"},
                         "manifest_error")

    # 叶树成果回收（2026-11-21 第一性审计）：partial/failed 关单时聚合区
    # 可能没有叶子真做的活（交付包缺失/聚合被拒/装配空转），但叶子工作树
    # 里的产出是真实的——按 write_set 从行里盖戳的 worktree 收进
    # leaf_output/<ws_id>/，manifest 标 source=leaf_worktree、merged=false。
    # 只收 write_set 声明过的文件（不捞散件）；聚合区已收的同一 rel 不重收
    # （避免同内容双份）。SSO 实锤：四叶真代码在平铺工作树、交付包 0——
    # 不回收的话 partial 关单交出去的是空包。
    for w in wss:
        if str(w.state) not in ("succeeded", "blocked", "stalled"):
            continue
        wt_src = Path(str(w.worktree or "")).expanduser()
        if not wt_src.is_dir():
            continue
        for f in (w.write_set or []):
            rel = str(f).strip()
            if not rel or rel in seen or _norm_rel(rel) in seen:
                continue
            try:
                from agent_stack.flow import unit_aggregation as UA
                data = UA._read(wt_src, _norm_rel(rel))
                if len(data) > MAX_FILE_BYTES:
                    note_missing({"path": f"leaf_output/{w.id}/{rel}",
                                  "why": f"超过 {MAX_FILE_BYTES // 1048576}MB 上限，未复制"},
                                 "too_large")
                    continue
                leaf_rel = f"leaf_output/{w.id}/{_norm_rel(rel)}"
                entry = _file_entry(dest, leaf_rel, wt_src / rel, str(w.id), data=data)
                entry["source"] = "leaf_worktree"
                entry["merged"] = False
                files.append(entry)
                seen[_norm_rel(leaf_rel)] = str(w.id)
            except (OSError, ValueError) as exc:
                note_missing({"path": f"leaf_output/{w.id}/{rel}",
                              "why": f"安全读取失败：{type(exc).__name__}: {exc}"},
                             "copy_failed")

    # 汇总报告副本：workspace 里有 ASSEMBLY-REPORT.md，topic 根有 report.md。
    # 两者都在交付包里各放一份：report.md 是人打开就先看到的那一页。
    report_entry: dict | None = None
    report_body = ""
    report_src = tdir / "report.md"
    report_from_agg = False
    if not report_src.is_file() and quad_units:
        root_id = str(getattr(t, "root_topic_id", "") or getattr(t, "unit_id", ""))
        candidate = tdir / "nodes" / root_id / "phase3_aggregated" / "report.md"
        if candidate.is_file():
            report_src = candidate
            report_from_agg = True
    if report_src.is_file():
        try:
            if report_from_agg:
                from agent_stack.flow import unit_aggregation as UA
                body = UA._read(report_src.parent, REPORT_COPY).decode(
                    "utf-8", errors="replace")
            else:
                from agent_stack.flow import unit_aggregation as UA
                body = UA._read(report_src.parent, report_src.name).decode(
                    "utf-8", errors="replace")
            if not body.strip():
                note_missing({"path": REPORT_COPY, "why": "汇总报告为空"},
                             "report_failed")
            if body.strip():
                atomic_text(dest / REPORT_COPY, body)
                report_body = body
                report_entry = {"path": REPORT_COPY, "bytes": (dest / REPORT_COPY).stat().st_size,
                                "sha256": sha256_file(dest / REPORT_COPY)}
        except (OSError, ValueError) as exc:  # 链接/硬链接/读取变化也按报告不可信处理
            log(f"  ! report.md 副本失败：{exc}")
            note_missing({"path": REPORT_COPY,
                          "why": f"汇总报告副本失败：{type(exc).__name__}: {exc}"},
                         "report_failed")
    if report_entry is None:
        try:
            (dest / REPORT_COPY).unlink(missing_ok=True)
        except OSError:  # noqa: swallow（删不掉旧报告：manifest 已标明没有）
            pass

    if audit is None:
        audit = _audit_from_events(tdir)
    # 验证证据随交付走（2026-11-21 第一性审计）：unit-acceptance.json 是
    # 控制面三道闸的真实账本（record 时逐闸落盘）——成果必须自带"验没验过"
    # 的证据，而不是让用户自己翻事件流。只读真账，没有就是 null，不编造。
    verify: dict | None = None
    gates: list = []
    try:
        acc = json.loads((tdir / "unit-acceptance.json")
                         .read_text(encoding="utf-8"))
        gates = [{"gate": str(k),
                  "passed": bool((v or {}).get("passed")),
                  "pin": str((v or {}).get("pin") or "")[:16],
                  "failures": len((v or {}).get("failures") or [])}
                 for k, v in sorted(acc.items()) if isinstance(v, dict)] \
            if isinstance(acc, dict) else []
    except (OSError, ValueError):  # noqa: swallow（验收账读不到=闸证据留空，不编造）
        gates = []
    # Quad 没有 unit-acceptance.json：把根 Unit 的 C1/C2/E1/C3/C4/F1 checks
    # 作为验证证据。
    if not gates and quad_units:
        try:
            from agent_stack.store.quad import QuadStore
            root = QuadStore(store, topic).load(
                str(getattr(t, "root_topic_id", "") or getattr(t, "unit_id", "")))
            for key, verdict in sorted((root.checks or {}).items()):
                if not isinstance(verdict, dict):
                    continue
                value = str(verdict.get("verdict") or "").lower()
                # failures 只用于旧 unit-acceptance 闸账（失败缺陷清单）；
                # Quad checks 的 issues/reasons 是判定备注（accept 也可带
                # 非阻塞说明），单列 notes 不冒充"失败数"。
                gates.append({
                    "gate": str(key),
                    "passed": value in {"pass", "accept", "accepted", "ok"},
                    "pin": str(verdict.get("check_id") or verdict.get("pin") or "")[:16],
                    "notes": len(verdict.get("issues") or verdict.get("reasons") or []),
                })
        except Exception:  # noqa: BLE001  # noqa: swallow（根 checks 读不到：证据留空，不编造）
            gates = []
    # 验收强度随交付走（2026-11-21 第一性审计）：用户打开交付包要能一眼看到
    # "验没验过、验的是什么强度"——existence/none=能用未被执行级判据证明
    # （叶树回收件尤其如此）。独立于闸账：闸账缺失也照出强度。
    acc_map = {str(w.id or w.part or ""):
               acceptance_strength(w.verify_commands) for w in wss}
    if gates or acc_map:
        verify = {"gates": gates, "acceptance": acc_map}
    counts: dict[str, int] = {}
    for row in missing:
        kind = str(row.get("kind") or "missing")
        counts[kind] = counts.get(kind, 0) + 1
    quad_topic = str(getattr(t, "engine_version", "")) == "quad_step_v1"
    if not files and (not report_entry or quad_topic):
        # Quad 的 report.md 是控制面自动生成的汇总，不是登记交付物；旧
        # Topic 没有 write_set 时，真实 report/README 仍可作为报告交付。
        counts["empty"] = 1
    if counts.get("hash_mismatch"):
        completeness_status = "hash_failed"
    elif counts.get("unverified") and not missing:
        completeness_status = "unverified"
    elif missing:
        completeness_status = "incomplete"
    elif counts.get("empty"):
        completeness_status = "empty"
    else:
        completeness_status = "complete"
    completeness = {
        "status": completeness_status,
        "complete": completeness_status == "complete",
        "file_count": len(files),
        "issue_count": len(missing) + int(counts.get("empty", 0)),
        "missing_count": len(missing),
        "empty": bool(counts.get("empty")),
        "counts": counts,
        "examples": [{"path": str(x.get("path") or "")[:240],
                      "kind": str(x.get("kind") or "missing"),
                      "why": str(x.get("why") or "")[:300]}
                     for x in missing[:8]],
    }
    # 任务书 / 交付标准评分卡 / 结果卡：交付包要能直接回答"用户要什么、
    # 系统理解成什么、交付了什么、验没验过、还差什么"。没有的就不写、
    # 不编造（旧项目回填时这些字段可以是 None）。
    from agent_stack.contracts.brief import brief_summary, brief_to_markdown
    from agent_stack.flow import task_brief as TB
    from agent_stack.flow import delivery_standard as DS
    brief = TB.load_brief(store, topic)
    # 完整性必须带上 holdout 维度：只有 verify_commands 全绿、隔离判据
    # 根本没生成时，不能对外只给一个无保留的 complete。
    try:
        holdout = TB.load_holdout(store, topic)
    except Exception:  # noqa: BLE001  # noqa: swallow（holdout 读不到=按缺失披露，不编造）
        holdout = {}
    completeness["holdout"] = {
        "present": bool(holdout.get("commands")),
        "count": len(holdout.get("commands") or []),
        "degraded": bool(holdout.get("degraded")),
        "reason": str(holdout.get("reason") or ""),
    }
    card = DS.load_scorecard(store, topic) or DS.evaluate(store, topic)
    brief_entry = None
    if brief:
        try:
            atomic_text(dest / BRIEF_COPY, brief_to_markdown(brief))
            brief_entry = {"path": BRIEF_COPY,
                           "bytes": (dest / BRIEF_COPY).stat().st_size,
                           "sha256": sha256_file(dest / BRIEF_COPY)}
        except OSError as exc:
            log(f"  ! BRIEF.md 副本失败：{exc}")
    card_entry = None
    if isinstance(card, dict) and (card.get("applicable") or card.get("checks")):
        try:
            atomic_text(dest / SCORECARD_COPY,
                        json.dumps(card, ensure_ascii=False, indent=1) + "\n")
            card_entry = {"path": SCORECARD_COPY,
                          "bytes": (dest / SCORECARD_COPY).stat().st_size,
                          "sha256": sha256_file(dest / SCORECARD_COPY)}
        except OSError as exc:
            log(f"  ! scorecard.json 副本失败：{exc}")
    manifest = {
        "version": 2,
        "topic": topic,
        "goal": str(meta.get("goal") or t.goal or ""),
        "phase": str(meta.get("phase") or t.phase or ""),
        "origin": str((meta.get("tag") or {}).get("origin") or ""),
        "submitted_by": str((meta.get("tag") or {}).get("submitted_by") or ""),
        "source_epic": str(meta.get("delivery", {}).get("source_epic")
                           or "") if isinstance(meta.get("delivery"), dict) else "",
        "created_at": str(meta.get("created_at") or ""),
        "closed_at": str(meta.get("updated_at") or ""),
        "closed_reason": str(meta.get("closed_reason") or ""),
        "rounds": {k: int(v) for k, v in (meta.get("rounds") or {}).items()
                   if isinstance(v, (int, float)) and k != "infra_streak"},
        "audit": audit or None,
        "verify": verify,
        "workstreams": [{"id": w.id, "part": str(w.part or ""),
                         "agent": w.agent, "state": w.state,
                         "rounds": int(w.rounds or 0),
                         "model": str(w.model or ""),
                         "files": [str(x) for x in (w.write_set or [])],
                         "evidence": str(w.evidence or "")[:240]}
                        for w in wss],
        "files": files,
        "missing": missing,
        "completeness": completeness,
        "quad_units": quad_units,
        "report": report_entry or None,
        "brief": brief_summary(brief) if brief else None,
        "brief_file": brief_entry,
        "scorecard": ({**card, "file": card_entry}
                      if card_entry and isinstance(card, dict) else None),
        "result": None,
        "commit": _git_head(ws_dir),
        "dir": str(dest),
        "collected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    result_card = {
        "schema": DS.RESULT_SCHEMA, "ok": True, "topic": topic,
        "goal": manifest["goal"], "phase": manifest["phase"],
        "outcome": str(meta.get("terminal_outcome")
                       or getattr(t, "terminal_outcome", "") or ""),
        "closed_reason": manifest["closed_reason"],
        "brief": manifest.get("brief") or {},
        "scorecard": card if isinstance(card, dict) else {},
        "delivery": {
            "ready": True, "dir": str(dest), "files": len(files),
            "bytes": sum(int(f.get("bytes") or 0) for f in files),
            "completeness": completeness,
            "report": REPORT_COPY if report_entry else "",
            "collected_at": manifest["collected_at"],
        },
        "files": files,
        "verification": verify or {},
        "limitations": DS.limitations_from_report(report_body),
        "next_steps": [
            f"打开 {dest}/README.md 与 RESULT.md 查看交付说明",
            "按 manifest.json 校验每个文件的 sha256（命令见 README.md）",
        ],
        "generated_at": manifest["collected_at"],
    }
    try:
        atomic_text(dest / RESULT_COPY, DS.render_result_md(result_card))
        manifest["result"] = {
            "path": RESULT_COPY,
            "bytes": (dest / RESULT_COPY).stat().st_size,
            "sha256": sha256_file(dest / RESULT_COPY),
        }
    except OSError as exc:
        log(f"  ! RESULT.md 生成失败：{exc}")
    keep = {f["path"] for f in files} | ({REPORT_COPY} if report_entry else set())
    keep |= {README, MANIFEST, BRIEF_COPY, SCORECARD_COPY, RESULT_COPY}
    removed = _prune(dest, keep, _old_paths(old))

    atomic_text(dest / README, _render_readme(manifest))
    atomic_text(dest / MANIFEST,
                  json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")
    rebuild_index()
    log(f"  ⊙ 交付物已集中：deliverables/{topic}（{len(files)} 个文件"
        + (f"，缺 {len(missing)}" if missing else "")
        + (f"，清理旧副本 {removed}" if removed else "") + "）")
    return manifest


# ── 人读说明与索引 ──────────────────────────────────────────
def _cell(v, limit: int = 60) -> str:
    """Markdown 表格单元格：换行/竖线会打断表格，必须压平转义。"""
    s = str(v if v is not None else "").replace("\r", " ").replace("\n", " ")
    s = " ".join(s.split()).replace("|", "\\|")
    return s[:limit] + ("…" if len(s) > limit else "")


def _human_bytes(n: int | None) -> str:
    if not n:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _audit_line(audit: dict | None) -> str:
    if not audit:
        return "未记录（历史项目回填时账本里没有终审结论）"
    verdict = str(audit.get("verdict") or audit.get("outcome") or "?")
    who = str(audit.get("auditor_model") or "")
    cross = audit.get("cross_family")
    bits = [verdict]
    if who:
        bits.append(f"裁判 {who}")
    if cross is not None:
        bits.append("跨家族" if cross else "未跨家族")
    panel = (audit.get("panel") or {}) if isinstance(audit.get("panel"), dict) else {}
    if panel.get("second"):
        bits.append(f"双裁判（第二 {panel.get('second')}）")
    return " · ".join(bits)


def _render_readme(m: dict) -> str:
    lines = [
        f"# {m.get('topic', '')} · 交付包",
        "",
        f"> {str(m.get('goal') or '（无目标）').strip().replace(chr(10), chr(10) + '> ')}",
        "",
        "## 一眼看清",
        "",
        f"- 结局：{m.get('closed_reason') or '已结束'}",
        f"- 关闭时间：{m.get('closed_at') or '未知'}",
        f"- 终审：{_audit_line(m.get('audit'))}",
        f"- 产物：{len(m.get('files') or [])} 个文件 · "
        f"{_human_bytes(sum(int(f.get('bytes') or 0) for f in (m.get('files') or [])))}",
        f"- 来源：{m.get('origin') or '未知'}"
        + (f"（{m.get('submitted_by')}）" if m.get("submitted_by") else ""),
    ]
    if m.get("commit"):
        lines.append(f"- 产物真身：`{m.get('commit')[:12]}`"
                     f"（topics/{m.get('topic')}/workspace）")
    if m.get("source_epic"):
        lines.append(f"- Epic：{m.get('source_epic')}")
    _card = m.get("scorecard") or {}
    if _card:
        _status = str(_card.get("status") or "?")
        _score = _card.get("score")
        lines.append(f"- 交付标准：**{_status}**"
                     + (f"（{_score} 分）" if _score is not None else ""))
        if _card.get("failures"):
            lines.append("- 未达标项：" + "、".join(
                str(x) for x in (_card.get("failures") or [])[:6]))
    leaf_out = [f for f in (m.get("files") or [])
                if f.get("source") == "leaf_worktree"]
    if leaf_out:
        lines.append(f"- ⚠ 叶树回收：{len(leaf_out)} 个文件来自叶子工作树"
                     "（未经聚合验收，manifest 标 merged=false）")
    _acc = (m.get("verify") or {}).get("acceptance") or {}
    _weak = sorted(k for k, v in _acc.items()
                   if v in ("existence", "none", "mixed"))
    if _weak:
        lines.append("- ⚠ 验收强度（弱）："
                     + "，".join(f"{k}（{v}）" for k, v in sorted(_acc.items())
                                 if v in ("existence", "none", "mixed"))
                     + "——「能用」未被执行级验收证明")
    lines += [
        "",
        "## 从这里看",
        "",
        "- `README.md` —— 本说明（人读）",
        "- `RESULT.md` —— 结果卡：任务书、评分卡、产物、限制与下一步"
        if m.get("result") else "- `RESULT.md` —— 无（结果卡生成失败）",
        "- `report.md` —— 汇总报告"
        if m.get("report") else "- `report.md` —— 无（汇总阶段没有落盘报告）",
        "- `BRIEF.md` —— 任务书：系统如何理解目标与验收标准"
        if m.get("brief_file") else "- `BRIEF.md` —— 无（历史项目未生成任务书）",
        "- `scorecard.json` —— 交付标准评分卡（确定性检查）"
        if m.get("scorecard") else "- `scorecard.json` —— 无（未评估）",
        "- `files/` —— 最终产物副本，保留工作区相对路径",
        "- `manifest.json` —— 机器清单：每个文件的字节数、sha256、来源工作流",
        "",
    ]
    files = m.get("files") or []
    if files:
        lines += ["## 产物清单", "",
                  "| 文件 | 大小 | 来源 | 工作流 |",
                  "|---|---|---|---|"]
        for f in files:
            lines.append(
                f"| `{_cell(f.get('source') or f.get('path'), 80)}` "
                f"| {_human_bytes(int(f.get('bytes') or 0))} "
                f"| `{_cell(f.get('path'), 80)}` "
                f"| {_cell(f.get('workstream') or '—', 24)} |")
        lines.append("")
    missing = m.get("missing") or []
    if missing:
        lines += ["## 未收集", ""]
        for x in missing:
            if isinstance(x, dict):
                lines.append(f"- `{_cell(x.get('path'), 100)}` — {_cell(x.get('why'), 120)}")
            else:
                lines.append(f"- `{_cell(x, 100)}`")
        lines.append("")
    lines += [
        "## 校验",
        "",
        "```bash",
        f"cd {m.get('dir') or ''}",
        "python3 - <<'PY'",
        "import hashlib, json, pathlib",
        "m = json.load(open('manifest.json'))",
        "for f in m['files']:",
        "    p = pathlib.Path(f['path'])",
        "    assert hashlib.sha256(p.read_bytes()).hexdigest() == f['sha256'], p",
        "print('全部文件校验通过：', len(m['files']))",
        "PY",
        "```",
        "",
        f"_生成于 {m.get('collected_at') or ''}；产物真身在 "
        f"`topics/{m.get('topic')}/workspace`（git 历史可回滚）。_",
        "",
    ]
    return "\n".join(lines)


def rebuild_index() -> dict:
    """扫全部 manifest 重建 INDEX.md + index.json（幂等，几秒内）。"""
    r = root()
    items = load_all()
    r.mkdir(parents=True, exist_ok=True)
    index = {"updated": time.strftime("%Y-%m-%d %H:%M:%S"),
             "root": str(r), "count": len(items), "items": items}
    atomic_text(r / "index.json",
                  json.dumps(index, ensure_ascii=False, indent=1) + "\n")
    lines = ["# 交付物索引", "",
             f"更新于 {index['updated']} ｜ 共 {len(items)} 个交付 ｜ 根目录 `{r}`",
             "",
             "| 关闭时间 | 项目 | 结局 | 产物 | 目标 |",
             "|---|---|---|---|---|"]
    for m in items:
        topic = str(m.get("topic") or "?")
        n = len(m.get("files") or [])
        miss = len(m.get("missing") or [])
        lines.append(
            f"| {_cell(str(m.get('closed_at') or '?')[:16], 16)} "
            f"| [`{_cell(topic, 200)}`](./{topic}/README.md) "
            f"| {_cell(m.get('closed_reason') or '?', 28)} "
            f"| {n} 个" + (f"（缺 {miss}）" if miss else "") + " "
            f"| {_cell(m.get('goal') or '', 64)} |")
    lines += ["", "每个交付的说明在 `<项目>/README.md`，明细在 `manifest.json`，"
                  "产物在 `files/`。", "机器索引：`index.json`。"
                  "回填/重建：`agent-stack flow delivery --all`。", ""]
    atomic_text(r / "INDEX.md", "\n".join(lines))
    return index


def backfill(store: TopicStore, *, force: bool = False, topics: list[str] | None = None,
             log=None) -> int:
    """补齐已交付 topic 的交付包。`force=True` 时重收已有的（换清单格式）。

    默认只补缺 manifest 的 closed topic；`topics` 指定时只处理这些名字
    （不要求 closed——手工重收一个在飞项目快照时用）。
    """
    log = log or (lambda m: None)
    n = 0
    names = ([str(x) for x in topics if str(x).strip()]
             if topics else [t.name for t in store.list() if t.phase == "closed"])
    for name in names:
        if not force and (delivery_dir(name) / MANIFEST).exists():
            continue
        if collect(store, name, log=log) is not None:
            n += 1
    rebuild_index()
    return n


__all__ = ["collect", "backfill", "rebuild_index", "load_manifest", "load_all",
           "delivery_dir", "resolve_file", "root", "README", "MANIFEST",
           "REPORT_COPY", "FILES_DIR", "REPORT_FILES", "MAX_FILE_BYTES"]
