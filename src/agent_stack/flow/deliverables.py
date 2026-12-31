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
· **收集失败不影响交付关闭**（fail-open）：调用方 try/except + 留痕，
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
from agent_stack.flow.delivery_manifest import MANIFEST, delivery_dir, load_manifest, root
from agent_stack.flow.unit_acceptance import (acceptance_strength,
                                              node_plan_acceptance)

#: 除 write_set 外必收的报告类文件
REPORT_FILES = ("ASSEMBLY-REPORT.md",)
#: 报告副本在交付包里的文件名
REPORT_COPY = "report.md"
BRIEF_COPY = "BRIEF.md"
SCORECARD_COPY = "scorecard.json"
RESULT_COPY = "RESULT.md"
README = "README.md"
FILES_DIR = "files"
#: 单文件副本上限（防呆：账本/日志误入 write_set 时别把 1GB 拷进来）
MAX_FILE_BYTES = 10 * 1024 * 1024
#: 这些名字不是交付物：执行者的流水、git 元数据、python 字节码、
#: 可复现依赖目录（vendored 依赖/虚拟环境留在工作区不带进交付包）与缓存。
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache",
             ".ruff_cache", ".cache", "node_modules", "vendor",
             ".venv", "venv", "site-packages"}
SKIP_FILES = {".gitkeep", "progress.jsonl", ".DS_Store", "Thumbs.db"}

_TEXT_SUFFIX = {
    ".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".py", ".sh", ".toml",
    ".csv", ".html", ".htm", ".css", ".js", ".ts", ".ini", ".cfg", ".xml",
}


# ── 清单读取（路径与 load_manifest 已下沉到 delivery_manifest）────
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
    parts = [p for p in str(rel or "").split("/") if p]
    if not parts:
        return True
    # 任一路径分量命中依赖/缓存/临时目录（含目录声明本身如 .../vendor）都跳过。
    if any(p in SKIP_DIRS or p.startswith(".tmp") for p in parts):
        return True
    name = parts[-1]
    return name in SKIP_FILES or name.endswith(".pyc") or name.endswith(".tmp")


def _iter_walk_entry(ws_dir: Path, base: str, name: str, UA):
    """os.walk 中单个条目：安全校验后产出 ``(rel, path, error)``。

    目录（含符号链接/junction）跳过且不产出；读取或越界异常产出 error
    三元组。``relative_to`` 在校验 try 之外，其 ValueError 由外层统一兜底。
    """
    p = Path(base) / name
    sub = p.relative_to(ws_dir).as_posix()
    try:
        UA._path(ws_dir, sub)
        if p.is_dir() and not p.is_symlink() \
                and not getattr(p, "is_junction", lambda: False)():
            return
        if not p.is_file():
            return
        if not _skipped(sub):
            yield sub, p, ""
    except (OSError, ValueError) as exc:
        yield sub, None, f"{type(exc).__name__}: {exc}"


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
                    yield from _iter_walk_entry(ws_dir, base, name, UA)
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


_SECRET_NAMES = {".env", "id_rsa", "id_ed25519", "credentials",
                 ".netrc", ".npmrc", ".pypirc", "secrets.env",
                 "stack.env", "auth.json"}
_SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}
_SECRET_PARTS = {".ssh", ".aws", ".gnupg", ".kube"}


def _secret_refused(rel: str, data: bytes) -> bool:
    """交付包密钥闸：敏感名/路径或内容命中密钥形状即拒绝复制。

    旧版收集只查大小/哈希，agent 把 .env 或 env dump 写进
    workspace 并声明 write_set 即进交付包，控制台局域网可读、
    outbox 回执再往外发。整份拒绝并记 missing，不打码复制（哈希对不上声明）。
    内容判定用 ``secret_material_hit``（只认凭据形状，不把家目录用户名等
    PII 或 `key=lambda` / `Basic attributes` 这类代码散文误当密钥拒收）。
    """
    parts = [p.lower() for p in str(rel).split("/")]
    name = parts[-1] if parts else ""
    if name in _SECRET_NAMES or name.startswith(".env.") \
            or Path(name).suffix in _SECRET_SUFFIXES \
            or set(parts) & _SECRET_PARTS \
            or any(a == "config" and b == "private"
                   for a, b in zip(parts, parts[1:])):
        return True
    from agent_stack.ports.obslog import secret_material_hit
    text = data.decode("utf-8", "ignore")
    return secret_material_hit(text)


def _file_entry(dest: Path, rel: str, src: Path, workstream: str,
                data: bytes | None = None) -> dict:
    if data is None:
        # 兼容旧调用：没有预读快照时也必须经过同一安全读取，不得 copy2
        # 跟随源路径上的 symlink。
        from agent_stack.flow import unit_aggregation as UA
        data = UA._read(src.parent, src.name)
    if _secret_refused(rel, data):
        raise ValueError(f"含密钥形状或敏感文件名，拒绝复制进交付包：{rel}")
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


def _meta_str(meta: dict, key: str) -> str:
    return str(meta.get(key) or "")


def _meta_goal(meta: dict, t) -> str:
    return str(meta.get("goal") or t.goal or "")


def _meta_phase(meta: dict, t) -> str:
    return str(meta.get("phase") or t.phase or "")


def _meta_tag_str(meta: dict, key: str) -> str:
    tag = meta.get("tag")
    return str((tag or {}).get(key) or "")


def _meta_source_epic(meta: dict) -> str:
    delivery = meta.get("delivery")
    if not isinstance(delivery, dict):
        return ""
    return str(delivery.get("source_epic") or "")


def _meta_rounds(meta: dict) -> dict:
    return {k: int(v) for k, v in (meta.get("rounds") or {}).items()
            if isinstance(v, (int, float)) and k != "infra_streak"}


def _workstream_entries(wss: list) -> list[dict]:
    return [{"id": w.id, "part": str(w.part or ""),
             "agent": w.agent, "state": w.state,
             "rounds": int(w.rounds or 0),
             "model": str(w.model or ""),
             "files": [str(x) for x in (w.write_set or [])],
             "evidence": str(w.evidence or "")[:240]}
            for w in wss]


def _scorecard_manifest_field(card, card_entry):
    if card_entry and isinstance(card, dict):
        return {**card, "file": card_entry}
    return None


class _DeliveryCollector:
    """一次交付收集的状态与步骤；各阶段共享 files/missing/seen 账本。"""

    def __init__(self, *, store: TopicStore, topic: str, t, tdir: Path,
                 ws_dir: Path, meta: dict, wss: list, log) -> None:
        self.store = store
        self.topic = topic
        self.t = t
        self.tdir = tdir
        self.ws_dir = ws_dir
        self.meta = meta
        self.wss = wss
        self.log = log
        self.dest = delivery_dir(topic)
        self.old = load_manifest(topic)
        self.files: list[dict] = []
        self.missing: list[dict] = []
        self.skipped: list[dict] = []
        self.seen: dict[str, str] = {}
        self.quad_units: list[dict] = []
        self.report_entry: dict | None = None
        self.report_body = ""
        self.verify: dict | None = None

    def note_missing(self, row: dict, kind: str = "") -> None:
        """记录交付缺口；kind 供回执/控制台汇总，不靠前端解析中文原因。"""
        why = str(row.get("why") or "")
        if kind == "copy_failed" and "密钥" in why:
            kind = "secret_refused"
        if not kind:
            if "密钥" in why:
                kind = "secret_refused"
            elif "哈希" in why:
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
        self.missing.append(row)

    def note_skipped(self, row: dict, kind: str) -> None:
        """按交付策略跳过的文件（oversize/历史声明残留）：披露但不判缺件。"""
        row = dict(row)
        row["kind"] = kind
        self.skipped.append(row)

    def add_source(self, src_rel: str, workstream: str,
                   root: Path | None = None) -> None:
        hit = False
        base = root or self.ws_dir
        for rel, src, error in _iter_files(base, src_rel):
            hit = True
            if error:
                self.note_missing({"path": rel, "why": error}, "copy_failed")
                continue
            if rel in self.seen:
                continue
            try:
                from agent_stack.flow import unit_aggregation as UA
                data = UA._read(base, rel)
                if len(data) > MAX_FILE_BYTES:
                    self.note_skipped(
                        {"path": rel,
                         "why": f"超过 {MAX_FILE_BYTES // 1048576}MB 上限，未复制"},
                        "too_large")
                    continue
                self.files.append(
                    _file_entry(self.dest, rel, src, workstream, data=data))
                self.seen[rel] = workstream
            except (OSError, ValueError) as exc:
                self.log(f"  ! {rel} 安全读取或拷贝失败：{exc}")
                self.note_missing(
                    {"path": rel, "why": f"{type(exc).__name__}: {exc}"},
                    "copy_failed")
        if not hit:
            self.note_missing(
                {"path": src_rel,
                 "why": "源文件不存在、为空目录或为符号链接"}, "missing")

    def collect_workstreams(self) -> None:
        for w in self.wss:
            for f in (w.write_set or []):
                if str(f).strip():
                    self.add_source(str(f), str(w.id))
        for extra in REPORT_FILES:
            if _norm_rel(extra) not in self.seen:
                if str(getattr(self.t, "engine_version", "")) == "quad_step_v1":
                    continue
                self.add_source(extra, "报告")

    # ── Quad 单元树 ───────────────────────────────────────────
    def collect_quad_units(self) -> None:
        if not (str(getattr(self.t, "engine_version", "")) == "quad_step_v1"
                and str(getattr(self.t, "root_topic_id", "") or "").strip()):
            return
        try:
            from agent_stack.store.quad import QuadStore
            q = QuadStore(self.store, self.topic)
            for unit in q.list():
                if unit.control_state == "retired" or str(unit.superseded_by or "").strip():
                    continue
                entry = {
                    "unit_id": unit.unit_id, "goal": str(unit.goal or "")[:240],
                    "phase": unit.phase,
                    "outcome": ("succeeded" if unit.phase == "COMPLETED"
                                else "failed" if unit.phase == "FAILED" else ""),
                    "children": list(unit.children_ids or []),
                    "depends_on": list(unit.depends_on or []),
                }
                strength = node_plan_acceptance(
                    self.tdir / "nodes" / unit.unit_id)
                if strength:
                    entry["acceptance"] = strength
                self.quad_units.append(entry)
                agg = self.tdir / "nodes" / unit.unit_id / "phase3_aggregated"
                self._collect_unit_manifest(unit, agg)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（Quad 收集失败：交付照收，缺项如实记）
            self.note_missing(
                {"path": "units", "why": f"{type(exc).__name__}: {exc}"},
                "manifest_error")

    def _collect_unit_manifest(self, unit, agg: Path) -> None:
        man_path = agg / "manifest.json"
        from agent_stack.flow import unit_aggregation as UA
        if not man_path.is_file():
            if unit.phase == "COMPLETED" and not unit.superseded_by:
                self.note_missing(
                    {"path": f"units/{unit.unit_id}/manifest.json",
                     "why": "已完成 Unit 缺少聚合清单，无法证明交付完整"},
                    "manifest_error")
            return
        try:
            man_data = UA._read(agg, "manifest.json")
            man = json.loads(man_data.decode("utf-8"))
            if not isinstance(man, dict):
                raise ValueError("manifest_not_object")
        except (OSError, ValueError):
            self.note_missing(
                {"path": f"units/{unit.unit_id}",
                 "why": "聚合清单损坏或不是安全普通文件，无法核对产物"},
                "manifest_error")
            return
        raw_entries = man.get("files")
        if not isinstance(raw_entries, list):
            self.note_missing(
                {"path": f"units/{unit.unit_id}/manifest.json",
                 "why": "聚合清单 files 不是列表"}, "manifest_error")
            raw_entries = []
        generated: set[str] = set()
        for entry in raw_entries:
            self._collect_unit_entry(unit, agg, entry, generated)
        reported_missing = self._note_unit_missing(unit, man)
        self._note_unit_declared(unit, man, generated, reported_missing)

    def _collect_unit_entry(self, unit, agg: Path, entry, generated: set[str]) -> None:
        if not isinstance(entry, dict):
            self.note_missing(
                {"path": f"units/{unit.unit_id}/manifest.json",
                 "why": "聚合清单条目不是 object"}, "unverified")
            return
        rel = _norm_rel(str(entry.get("path") or ""))
        if not rel:
            self.note_missing(
                {"path": f"units/{unit.unit_id}/manifest.json",
                 "why": "聚合清单条目路径非法"}, "unverified")
            return
        if _skipped(rel):
            return
        generated.add(rel)
        out_rel = f"units/{unit.unit_id}/{rel}"
        if out_rel in self.seen:
            return
        try:
            from agent_stack.flow import unit_aggregation as UA
            data = UA._read(agg, str(entry.get("snapshot") or rel))
        except FileNotFoundError:
            self.note_missing(
                {"path": out_rel, "why": "聚合清单登记但文件不存在"}, "missing")
            return
        except (OSError, ValueError) as exc:
            self.note_missing(
                {"path": out_rel,
                 "why": f"聚合文件不是安全普通文件或读取失败：{exc}"},
                "copy_failed")
            return
        expected = entry.get("sha256")
        size = entry.get("bytes")
        if (not isinstance(expected, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", expected)
                or isinstance(size, bool) or not isinstance(size, int)
                or size < 0):
            self.note_missing(
                {"path": out_rel,
                 "why": "聚合清单缺少有效 sha256 或 bytes 形状非法"},
                "unverified")
            return
        actual = hashlib.sha256(data).hexdigest()
        if actual.lower() != expected.lower():
            self.note_missing(
                {"path": out_rel, "why": "聚合清单哈希与实际文件不符"},
                "hash_mismatch")
            return
        if len(data) != size:
            self.note_missing(
                {"path": out_rel, "why": "聚合清单 bytes 与实际内容不符"},
                "unverified")
            return
        if len(data) > MAX_FILE_BYTES:
            self.note_skipped(
                {"path": out_rel,
                 "why": f"超过 {MAX_FILE_BYTES // 1048576}MB 上限，未复制"},
                "too_large")
            return
        try:
            self.files.append(_file_entry(
                self.dest, out_rel, agg / rel, f"unit:{unit.unit_id}", data=data))
            self.seen[out_rel] = f"unit:{unit.unit_id}"
        except (OSError, ValueError) as exc:
            self.note_missing(
                {"path": out_rel, "why": f"{type(exc).__name__}: {exc}"},
                "copy_failed")

    def _note_unit_missing(self, unit, man: dict) -> set[str]:
        reported_missing: set[str] = set()
        raw_missing = man.get("missing") or []
        if not isinstance(raw_missing, list):
            self.note_missing(
                {"path": f"units/{unit.unit_id}/manifest.json",
                 "why": "聚合清单 missing 不是列表"}, "manifest_error")
            raw_missing = []
        for row in raw_missing:
            if not isinstance(row, dict):
                continue
            rel = _norm_rel(str(row.get("path") or ""))
            if not rel:
                continue
            reported_missing.add(rel)
            self.note_missing(
                {"path": f"units/{unit.unit_id}/{rel}",
                 "why": str(row.get("why") or "C1 声明的产物未生成")},
                "missing")
        return reported_missing

    def _note_unit_declared(self, unit, man: dict, generated: set[str],
                            reported_missing: set[str]) -> None:
        declared = man.get("declared") or []
        if not isinstance(declared, list):
            self.note_missing(
                {"path": f"units/{unit.unit_id}/manifest.json",
                 "why": "聚合清单 declared 不是列表"}, "manifest_error")
            declared = []
        has_missing_list = isinstance(man.get("missing"), list)
        for value in declared:
            rel = _norm_rel(str(value or ""))
            if not rel:
                self.note_missing(
                    {"path": f"units/{unit.unit_id}/{value}",
                     "why": "C1 声明路径非法，无法核对产物"}, "missing")
                continue
            if _skipped(rel):
                continue
            covered = any(x == rel or x.startswith(rel + "/")
                          for x in generated | reported_missing)
            if covered:
                continue
            if has_missing_list:
                # 聚合器已显式给出 missing 列表（[] 表示汇总时确认无缺件）；
                # declared 里未被覆盖的条目来自历史/真实改动记录（曾经存在、
                # 后来被清理的临时文件/符号链接），不是缺交付，记入 skipped。
                self.note_skipped(
                    {"path": f"units/{unit.unit_id}/{rel}",
                     "why": "历史声明残留（聚合清单已确认无缺件；曾存在后清理）"},
                    "stale_declared")
                continue
            self.note_missing(
                {"path": f"units/{unit.unit_id}/{rel}",
                 "why": "C1 已声明，但聚合清单和工作区均无产物"},
                "missing")

    # ── 叶树成果回收 ─────────────────────────────────────────
    def collect_leaf_worktrees(self) -> None:
        for w in self.wss:
            if str(w.state) not in ("succeeded", "blocked", "stalled"):
                continue
            wt_src = Path(str(w.worktree or "")).expanduser()
            if not wt_src.is_dir():
                continue
            for f in (w.write_set or []):
                self._collect_leaf_file(w, wt_src, str(f).strip())

    def _collect_leaf_file(self, w, wt_src: Path, rel: str) -> None:
        if not rel or rel in self.seen or _norm_rel(rel) in self.seen:
            return
        try:
            from agent_stack.flow import unit_aggregation as UA
            data = UA._read(wt_src, _norm_rel(rel))
            if len(data) > MAX_FILE_BYTES:
                self.note_skipped(
                    {"path": f"leaf_output/{w.id}/{rel}",
                     "why": f"超过 {MAX_FILE_BYTES // 1048576}MB 上限，未复制"},
                    "too_large")
                return
            leaf_rel = f"leaf_output/{w.id}/{_norm_rel(rel)}"
            entry = _file_entry(self.dest, leaf_rel, wt_src / rel,
                                str(w.id), data=data)
            entry["source"] = "leaf_worktree"
            entry["merged"] = False
            self.files.append(entry)
            self.seen[_norm_rel(leaf_rel)] = str(w.id)
        except (OSError, ValueError) as exc:
            self.note_missing(
                {"path": f"leaf_output/{w.id}/{rel}",
                 "why": f"安全读取失败：{type(exc).__name__}: {exc}"},
                "copy_failed")

    # ── 报告与验证证据 ───────────────────────────────────────
    def collect_report(self) -> None:
        report_src = self.tdir / "report.md"
        report_from_agg = False
        if not report_src.is_file() and self.quad_units:
            root_id = str(getattr(self.t, "root_topic_id", "")
                          or getattr(self.t, "unit_id", ""))
            candidate = self.tdir / "nodes" / root_id / "phase3_aggregated" / "report.md"
            if candidate.is_file():
                report_src = candidate
                report_from_agg = True
        if report_src.is_file():
            try:
                from agent_stack.flow import unit_aggregation as UA
                if report_from_agg:
                    body = UA._read(report_src.parent, REPORT_COPY).decode(
                        "utf-8", errors="replace")
                else:
                    body = UA._read(report_src.parent, report_src.name).decode(
                        "utf-8", errors="replace")
                if not body.strip():
                    self.note_missing({"path": REPORT_COPY, "why": "汇总报告为空"},
                                      "report_failed")
                if body.strip():
                    # 报告是叙事文本：落盘前脱敏（密钥形状/home 用户名），
                    # 不原样复制进局域网可读的交付包。
                    from agent_stack.ports.obslog import redact
                    body = redact(body)
                    atomic_text(self.dest / REPORT_COPY, body)
                    self.report_body = body
                    self.report_entry = {
                        "path": REPORT_COPY,
                        "bytes": (self.dest / REPORT_COPY).stat().st_size,
                        "sha256": sha256_file(self.dest / REPORT_COPY)}
            except (OSError, ValueError) as exc:
                self.log(f"  ! report.md 副本失败：{exc}")
                self.note_missing(
                    {"path": REPORT_COPY,
                     "why": f"汇总报告副本失败：{type(exc).__name__}: {exc}"},
                    "report_failed")
        if self.report_entry is None:
            try:
                (self.dest / REPORT_COPY).unlink(missing_ok=True)
            except OSError:  # noqa: swallow（删不掉旧报告：manifest 已标明没有）
                pass

    def collect_verification(self) -> None:
        gates: list = []
        try:
            acc = json.loads((self.tdir / "unit-acceptance.json")
                             .read_text(encoding="utf-8"))
            gates = [{"gate": str(k),
                      "passed": bool((v or {}).get("passed")),
                      "pin": str((v or {}).get("pin") or "")[:16],
                      "failures": len((v or {}).get("failures") or [])}
                     for k, v in sorted(acc.items()) if isinstance(v, dict)] \
                if isinstance(acc, dict) else []
        except (OSError, ValueError):  # noqa: swallow（验收账读不到=闸证据留空，不编造）
            gates = []
        if not gates and self.quad_units:
            gates = self._quad_gates()
        acc_map = {str(w.id or w.part or ""):
                   acceptance_strength(w.verify_commands) for w in self.wss}
        # Quad（唯一现役引擎）没有 workstream 行：强度从各 Unit 的 plan 读，
        # 否则 manifest/README/控制台的弱验收披露在 Quad 交付里恒为空。
        for row in self.quad_units:
            uid = str(row.get("unit_id") or "")
            strength = str(row.get("acceptance") or "")
            if uid and strength:
                acc_map.setdefault(uid, strength)
        if gates or acc_map:
            self.verify = {"gates": gates, "acceptance": acc_map}

    def _quad_gates(self) -> list:
        gates: list = []
        try:
            from agent_stack.store.quad import QuadStore
            root = QuadStore(self.store, self.topic).load(
                str(getattr(self.t, "root_topic_id", "")
                    or getattr(self.t, "unit_id", "")))
            for key, verdict in sorted((root.checks or {}).items()):
                if not isinstance(verdict, dict):
                    continue
                value = str(verdict.get("verdict") or "").lower()
                gates.append({
                    "gate": str(key),
                    "passed": value in {"pass", "accept", "accepted", "ok"},
                    "pin": str(verdict.get("check_id") or verdict.get("pin") or "")[:16],
                    "notes": len(verdict.get("issues") or verdict.get("reasons") or []),
                })
        except Exception:  # noqa: BLE001  # noqa: swallow（根 checks 读不到：证据留空，不编造）
            return []
        return gates

    def finalize(self, audit: dict | None) -> dict:
        completeness = self._completeness()
        from agent_stack.contracts.brief import brief_summary, brief_to_markdown
        from agent_stack.flow import task_brief as TB
        from agent_stack.flow import delivery_standard as DS
        brief = TB.load_brief(self.store, self.topic)
        try:
            holdout = TB.load_holdout(self.store, self.topic)
        except Exception:  # noqa: BLE001  # noqa: swallow（holdout 读不到=按缺失披露，不编造）
            holdout = {}
        completeness["holdout"] = {
            "present": bool(holdout.get("commands")),
            "count": len(holdout.get("commands") or []),
            "degraded": bool(holdout.get("degraded")),
            "reason": str(holdout.get("reason") or ""),
        }
        card = DS.load_scorecard(self.store, self.topic) or DS.evaluate(self.store, self.topic)
        brief_entry = self._copy_brief(brief, brief_to_markdown)
        card_entry = self._copy_scorecard(card)
        manifest = self._manifest(audit=audit, brief=brief, card=card,
                                  completeness=completeness,
                                  brief_entry=brief_entry,
                                  card_entry=card_entry)
        result_card = self._result_card(manifest, meta=self.meta, card=card,
                                        completeness=completeness)
        try:
            atomic_text(self.dest / RESULT_COPY, DS.render_result_md(result_card))
            manifest["result"] = {
                "path": RESULT_COPY,
                "bytes": (self.dest / RESULT_COPY).stat().st_size,
                "sha256": sha256_file(self.dest / RESULT_COPY),
            }
        except OSError as exc:
            self.log(f"  ! RESULT.md 生成失败：{exc}")
        try:
            from agent_stack.flow import decision_journal as DJ
            DJ.write_journal(self.tdir, topic=self.topic, out_dir=self.dest)
            manifest["decisions"] = {}
            for label, fname in (("md", DJ.DECISIONS_MD), ("tsv", DJ.DECISIONS_TSV)):
                p = self.dest / fname
                manifest["decisions"][label] = {
                    "path": fname, "bytes": p.stat().st_size,
                    "sha256": sha256_file(p),
                }
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（决策账本派生失败不阻断交付，RESULT 与产物照旧）
            self.log(f"  ! DECISIONS 生成失败：{type(exc).__name__}: {exc}")
        keep = {f["path"] for f in self.files} | (
            {REPORT_COPY} if self.report_entry else set())
        keep |= {README, MANIFEST, BRIEF_COPY, SCORECARD_COPY, RESULT_COPY,
                 "DECISIONS.md", "decisions.tsv"}
        # 落盘顺序：先在 manifest 里登记新版本，再清理旧副本。旧顺序先 prune
        # 后写 manifest，若在两者之间崩溃，旧 manifest 会指向已被删掉的文件；
        # 新顺序崩溃只会多留旧副本（下一次 collect 再清理），不会出现断链。
        atomic_text(self.dest / README, _render_readme(manifest))
        atomic_text(self.dest / MANIFEST,
                    json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")
        removed = _prune(self.dest, keep, _old_paths(self.old))
        rebuild_index()
        self.log(f"  ⊙ 交付物已集中：deliverables/{self.topic}（{len(self.files)} 个文件"
                 + (f"，缺 {len(self.missing)}" if self.missing else "")
                 + (f"，清理旧副本 {removed}" if removed else "") + "）")
        return manifest

    def _completeness(self) -> dict:
        counts: dict[str, int] = {}
        for row in [*self.missing, *self.skipped]:
            kind = str(row.get("kind") or "missing")
            counts[kind] = counts.get(kind, 0) + 1
        quad_topic = str(getattr(self.t, "engine_version", "")) == "quad_step_v1"
        if not self.files and (not self.report_entry or quad_topic):
            counts["empty"] = 1
        if counts.get("hash_mismatch"):
            completeness_status = "hash_failed"
        elif counts.get("unverified") and not self.missing:
            completeness_status = "unverified"
        elif self.missing:
            completeness_status = "incomplete"
        elif counts.get("empty"):
            completeness_status = "empty"
        else:
            completeness_status = "complete"
        return {
            "status": completeness_status,
            "complete": completeness_status == "complete",
            "file_count": len(self.files),
            "issue_count": len(self.missing) + int(counts.get("empty", 0)),
            "missing_count": len(self.missing),
            "skipped_count": len(self.skipped),
            "empty": bool(counts.get("empty")),
            "counts": counts,
            "examples": [{"path": str(x.get("path") or "")[:240],
                          "kind": str(x.get("kind") or "missing"),
                          "why": str(x.get("why") or "")[:300]}
                         for x in self.missing[:8]],
            "skipped_examples": [{"path": str(x.get("path") or "")[:240],
                                  "kind": str(x.get("kind") or "skipped"),
                                  "why": str(x.get("why") or "")[:300]}
                                 for x in self.skipped[:6]],
        }

    def _copy_brief(self, brief, brief_to_markdown):
        if not brief:
            return None
        try:
            from agent_stack.ports.obslog import redact
            atomic_text(self.dest / BRIEF_COPY,
                        redact(brief_to_markdown(brief)))
            return {"path": BRIEF_COPY,
                    "bytes": (self.dest / BRIEF_COPY).stat().st_size,
                    "sha256": sha256_file(self.dest / BRIEF_COPY)}
        except OSError as exc:
            self.log(f"  ! BRIEF.md 副本失败：{exc}")
            return None

    def _copy_scorecard(self, card):
        if not (isinstance(card, dict) and (card.get("applicable") or card.get("checks"))):
            return None
        try:
            atomic_text(self.dest / SCORECARD_COPY,
                        json.dumps(card, ensure_ascii=False, indent=1) + "\n")
            return {"path": SCORECARD_COPY,
                    "bytes": (self.dest / SCORECARD_COPY).stat().st_size,
                    "sha256": sha256_file(self.dest / SCORECARD_COPY)}
        except OSError as exc:
            self.log(f"  ! scorecard.json 副本失败：{exc}")
            return None

    def _manifest(self, *, audit: dict | None, brief, card,
                  completeness: dict, brief_entry, card_entry) -> dict:
        from agent_stack.contracts.brief import brief_summary
        meta = self.meta
        return {
            "version": 2,
            "topic": self.topic,
            "goal": _meta_goal(meta, self.t),
            "phase": _meta_phase(meta, self.t),
            "origin": _meta_tag_str(meta, "origin"),
            "submitted_by": _meta_tag_str(meta, "submitted_by"),
            "source_epic": _meta_source_epic(meta),
            "created_at": _meta_str(meta, "created_at"),
            "closed_at": _meta_str(meta, "updated_at"),
            "closed_reason": _meta_str(meta, "closed_reason"),
            "rounds": _meta_rounds(meta),
            "audit": audit or None,
            "verify": self.verify,
            "workstreams": _workstream_entries(self.wss),
            "files": self.files,
            "missing": self.missing,
            "skipped": self.skipped,
            "completeness": completeness,
            "quad_units": self.quad_units,
            "report": self.report_entry or None,
            "brief": brief_summary(brief) if brief else None,
            "brief_file": brief_entry,
            "scorecard": _scorecard_manifest_field(card, card_entry),
            "result": None,
            "commit": _git_head(self.ws_dir),
            "dir": str(self.dest),
            "collected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _result_card(self, manifest: dict, *, meta: dict, card,
                     completeness: dict) -> dict:
        from agent_stack.flow import delivery_standard as DS
        return {
            "schema": DS.RESULT_SCHEMA, "ok": True, "topic": self.topic,
            "goal": manifest["goal"], "phase": manifest["phase"],
            "outcome": str(meta.get("terminal_outcome")
                           or getattr(self.t, "terminal_outcome", "") or ""),
            "closed_reason": manifest["closed_reason"],
            "brief": manifest.get("brief") or {},
            "scorecard": card if isinstance(card, dict) else {},
            "delivery": {
                "ready": True, "dir": str(self.dest),
                "files": len(self.files),
                "bytes": sum(int(f.get("bytes") or 0) for f in self.files),
                "completeness": completeness,
                "report": REPORT_COPY if self.report_entry else "",
                "collected_at": manifest["collected_at"],
            },
            "files": self.files,
            "verification": self.verify or {},
            "limitations": DS.limitations_from_report(self.report_body),
            "next_steps": [
                f"打开 {self.dest}/README.md 与 RESULT.md 查看交付说明",
                "按 manifest.json 校验每个文件的 sha256（命令见 README.md）",
            ],
            "generated_at": manifest["collected_at"],
        }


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
    c = _DeliveryCollector(store=store, topic=topic, t=t, tdir=tdir,
                           ws_dir=ws_dir, meta=meta, wss=wss, log=log)
    c.collect_workstreams()
    c.collect_quad_units()
    c.collect_leaf_worktrees()
    c.collect_report()
    if audit is None:
        audit = _audit_from_events(tdir)
    c.collect_verification()
    manifest = c.finalize(audit)
    # 同步项目文件夹可读视图（units/<uid>/ 并行兄弟 + PROJECT.md/versions）；
    # 视图失败只留痕，不影响已校验的交付包。
    try:
        from agent_stack.flow import project_layout as PL
        link = read_json_object(tdir / PL.LINK_FILE)
        PL.sync_topic_layout(
            store, topic,
            project=str((link or {}).get("project") or ""),
            version=str((link or {}).get("version") or ""), log=log)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（布局视图失败不阻断交付）
        log(f"  ! 项目 Unit 文件夹同步失败：{type(exc).__name__}: {exc}")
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


def _readme_base_lines(m: dict) -> list[str]:
    comp = m.get("completeness") or {}
    comp_bits = []
    if comp.get("status"):
        comp_bits.append(f"完整性 `{comp.get('status')}`")
    if comp.get("missing_count"):
        comp_bits.append(f"缺件 {comp.get('missing_count')}")
    if comp.get("skipped_count"):
        comp_bits.append(f"按策略跳过 {comp.get('skipped_count')}（见下）")
    return [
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
        f"{_human_bytes(sum(int(f.get('bytes') or 0) for f in (m.get('files') or [])))}"
        + (f" · {'；'.join(comp_bits)}" if comp_bits else ""),
        f"- 来源：{m.get('origin') or '未知'}"
        + (f"（{m.get('submitted_by')}）" if m.get("submitted_by") else ""),
    ]


def _readme_commit_lines(m: dict) -> list[str]:
    if not m.get("commit"):
        return []
    return [f"- 产物真身：`{m.get('commit')[:12]}`"
            f"（topics/{m.get('topic')}/workspace）"]


def _readme_epic_lines(m: dict) -> list[str]:
    if not m.get("source_epic"):
        return []
    return [f"- Epic：{m.get('source_epic')}"]


def _readme_scorecard_lines(m: dict) -> list[str]:
    card = m.get("scorecard") or {}
    if not card:
        return []
    lines = [f"- 交付标准：**{str(card.get('status') or '?')}**"
             + (f"（{card.get('score')} 分）"
                if card.get("score") is not None else "")]
    if card.get("failures"):
        lines.append("- 未达标项：" + "、".join(
            str(x) for x in (card.get("failures") or [])[:6]))
    return lines


def _readme_leaf_lines(m: dict) -> list[str]:
    leaf_out = [f for f in (m.get("files") or [])
                if f.get("source") == "leaf_worktree"]
    if not leaf_out:
        return []
    return [f"- ⚠ 叶树回收：{len(leaf_out)} 个文件来自叶子工作树"
            "（未经聚合验收，manifest 标 merged=false）"]


def _readme_weak_acceptance_lines(m: dict) -> list[str]:
    acc = (m.get("verify") or {}).get("acceptance") or {}
    weak = sorted(k for k, v in acc.items()
                  if v in ("existence", "none", "mixed"))
    if not weak:
        return []
    return ["- ⚠ 验收强度（弱）："
            + "，".join(f"{k}（{v}）" for k, v in sorted(acc.items())
                        if v in ("existence", "none", "mixed"))
            + "——「能用」未被执行级验收证明"]


def _readme_overview_lines(m: dict) -> list[str]:
    lines = _readme_base_lines(m)
    lines += _readme_commit_lines(m)
    lines += _readme_epic_lines(m)
    lines += _readme_scorecard_lines(m)
    lines += _readme_leaf_lines(m)
    lines += _readme_weak_acceptance_lines(m)
    return lines


def _readme_nav_lines(m: dict) -> list[str]:
    return [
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


def _readme_group_key(f: dict) -> str:
    """交付包文件的分组键：units/<短 id> 或顶层目录（用于总览）。"""
    path = str(f.get("path") or "")
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == FILES_DIR:
        parts = parts[1:]
    if len(parts) >= 2 and parts[0] == "units":
        return f"{parts[0]}/{parts[1][:8]}"
    if len(parts) >= 2:
        return parts[0] + "/"
    return parts[0] if parts else "（根目录）"


def _readme_group_lines(files: list) -> list[str]:
    from collections import Counter, defaultdict
    if not files:
        return []
    cnt: Counter = Counter()
    size: defaultdict[str, int] = defaultdict(int)
    for f in files:
        key = _readme_group_key(f)
        cnt[key] += 1
        size[key] += int(f.get("bytes") or 0)
    lines = ["## 产物总览", "", "| 分组 | 文件数 | 大小 |", "|---|---:|---:|"]
    items = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))
    for key, n in items[:24]:
        lines.append(f"| `{_cell(key, 60)}` | {n} | {_human_bytes(size[key])} |")
    if len(items) > 24:
        lines.append(f"| …另有 {len(items) - 24} 个分组 | | |")
    lines.append("")
    return lines


def _readme_primary_depth(f: dict) -> int:
    """主产物排序：包内相对路径越浅越靠前（顶层成片/报告优先）。"""
    path = str(f.get("path") or "")
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == FILES_DIR:
        parts = parts[1:]
    if len(parts) >= 3 and parts[0] == "units":
        parts = parts[3:]
    return len(parts)


def _readme_file_table_lines(files: list, limit: int = 40) -> list[str]:
    if not files:
        return []
    ordered = sorted(files, key=lambda f: (
        _readme_primary_depth(f), -int(f.get("bytes") or 0),
        str(f.get("path") or "")))
    shown = ordered[:limit]
    lines = ["## 主要产物（按路径层级/大小取前 %d 个；完整 %d 个见 manifest.json）"
             % (min(limit, len(files)), len(files)), "",
             "| 文件 | 大小 | 来源 | 工作流 |",
             "|---|---|---|---|"]
    for f in shown:
        lines.append(
            f"| `{_cell(f.get('source') or f.get('path'), 100)}` "
            f"| {_human_bytes(int(f.get('bytes') or 0))} "
            f"| `{_cell(f.get('path'), 100)}` "
            f"| {_cell(f.get('workstream') or '—', 24)} |")
    if len(files) > len(shown):
        lines.append(f"| …另有 {len(files) - len(shown)} 个文件 | | | |")
    lines.append("")
    return lines


def _readme_skipped_lines(skipped: list) -> list[str]:
    if not skipped:
        return []
    from collections import Counter
    kinds = Counter(str(x.get("kind") or "skipped") for x in skipped
                    if isinstance(x, dict))
    summary = "、".join(f"{k}×{v}" for k, v in sorted(kinds.items()))
    lines = ["## 按策略未收集（不计入缺件）", "",
             f"- 共 {len(skipped)} 项：{summary}（超大文件/依赖缓存/历史声明残留；"
             "完整清单见 manifest.json 的 skipped 节）"]
    for x in skipped[:5]:
        if isinstance(x, dict):
            lines.append(f"- `{_cell(x.get('path'), 100)}` — "
                         f"{_cell(x.get('why'), 120)}")
    if len(skipped) > 5:
        lines.append(f"- …另有 {len(skipped) - 5} 项")
    lines.append("")
    return lines


def _readme_missing_lines(missing: list) -> list[str]:
    if not missing:
        return []
    lines = ["## 未收集", ""]
    for x in missing:
        if isinstance(x, dict):
            lines.append(f"- `{_cell(x.get('path'), 100)}` — {_cell(x.get('why'), 120)}")
        else:
            lines.append(f"- `{_cell(x, 100)}`")
    lines.append("")
    return lines


def _readme_verify_lines(m: dict) -> list[str]:
    return [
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


def _render_readme(m: dict) -> str:
    lines = _readme_overview_lines(m)
    lines += _readme_nav_lines(m)
    lines += _readme_group_lines(m.get("files") or [])
    lines += _readme_file_table_lines(m.get("files") or [])
    lines += _readme_skipped_lines(m.get("skipped") or [])
    lines += _readme_missing_lines(m.get("missing") or [])
    lines += _readme_verify_lines(m)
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
