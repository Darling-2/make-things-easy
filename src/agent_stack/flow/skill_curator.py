"""技能生命周期（Hermes Curator + OpenClaw Undo 语义）——只提议、审查、可回滚。

为什么需要它
------------
`skills/` 原来是一组静态 `SKILL.md`，`flow/evolution.py` 是提案账本，
`skill-capture` 只是写给模型的规范文档：没有"自动沉淀 → 独立检查 → 版本
发布 → 回滚 → 归档"的确定性链路，也没有 pinned 保护与版本留存。

这里的边界（守住三条不变量）
----------------------------
1. **生产与判断分离**：草稿作者（author）不能给自己审查——`review` 程序
   拒绝 `checker == author`；发布要求"通过审查 + 指纹与当前草稿一致"
   （审查后草稿被改过 → 拒绝，必须重新审查）。策展归档提案同样必须由
   非提议者的检查者放行。
2. **程序负责落权**：版本号、归档、回滚由本模块写盘并落事件账；不是模型
   自报"已发布"。**不自动删**：所有旧版与归档都进 `.archive/`，任何
   归档/回滚前先把当前版本再存一份，所以回滚本身也可撤销。
3. **失败不是成功 / 不绕开 F1**：坏技能文件在扫描时隔离进 `errors`，不砖
   库；发布只写技能目录（名称白名单正则 + 目标非符号链接 + 必须在技能根
   内），不触碰 Topic 账本/交付状态，不能把"发了个技能"当成交付通过 F1。

落盘位置
--------
技能根：显式参数 > `AGENT_STACK_SKILLS_DIR` > `<life>/skills`
（内置 `skills/` 只读兜底，用于 `get`/`list` 展示，不写）。
  · 草稿：`<root>/.curator/drafts/<name>.md`
  · 事件账：`<root>/.curator/ledger.jsonl`（只追加、带锁、fsync）
  · 归档：`<root>/.archive/<name>/<version>-<sha8>.md`（+ `.meta.json`）
  · 已发布：`<root>/<name>/SKILL.md` + `PROVENANCE.json`

pinned 保护：事件账里的 pin 或 SKILL.md frontmatter `pinned: true`
任一生效，就拒绝发布/回滚/归档，直到显式 `unpin`。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.clock import now_ts as _ts
from agent_stack.ports.state import fsync_dir
from agent_stack.runtime.paths import life_dir, stack_root
from agent_stack.store.jsonio import atomic_json, read_json_object

SKILLS_DIR_ENV = "AGENT_STACK_SKILLS_DIR"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
VERDICTS = ("pass", "reject")
MAX_DRAFT_BYTES = 64 * 1024
_CURATOR_DIR = ".curator"
_ARCHIVE_DIR = ".archive"
_DRAFTS_DIR = "drafts"
_LEDGER = "ledger.jsonl"
TRACK_DOM = "DOM"
TRACK_INV = "INV"
H0_SEED = ("H0 干净种子：从零基线出发，只遵守角色提示词与当前 TaskBrief 合同，"
           "不预置历史领域补丁。")
DEFAULT_DOM_TOPK = 2


class CuratorError(ValueError):
    """带稳定错误码的生命周期拒绝（CLI 输出 `error: <code>: <message>`）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = str(code)
        self.message = str(message)


def skills_root(skills_dir: Path | str | None = None) -> Path:
    if skills_dir is not None:
        return Path(skills_dir).expanduser()
    raw = os.environ.get(SKILLS_DIR_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return life_dir() / "skills"


def builtin_root() -> Path:
    return stack_root() / "skills"


def _curator_dir(root: Path) -> Path:
    return root / _CURATOR_DIR


def ledger_path(root: Path) -> Path:
    return _curator_dir(root) / _LEDGER


def draft_path(root: Path, name: str) -> Path:
    return _curator_dir(root) / _DRAFTS_DIR / f"{name}.md"


def archive_dir(root: Path, name: str) -> Path:
    return root / _ARCHIVE_DIR / name


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


def _sha256(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _check_name(name: str) -> str:
    raw = str(name or "").strip()
    if not NAME_RE.fullmatch(raw):
        raise CuratorError("invalid_name",
                           f"技能名不合法：{name!r}（要求小写字母数字开头，"
                           "允许连字符/下划线，长度 2–64）")
    return raw


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)


def _safe_inside(root: Path, target: Path) -> Path:
    """目标必须落在技能根内且每一段都不是符号链接（防越界/换位）。"""
    base = root.resolve()
    cur = root
    for part in target.relative_to(root).parts:
        cur = cur / part
        if cur.is_symlink() or getattr(cur, "is_junction", lambda: False)():
            raise CuratorError("unsafe_target", f"目标路径含符号链接：{cur}")
    resolved = target.resolve()
    if resolved != base and base not in resolved.parents:
        raise CuratorError("unsafe_target", f"目标越出技能根：{target}")
    return resolved


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """解析 `---\\n...\\n---` 简单键值（name/description/version/pinned）。"""
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", str(text or ""), re.S)
    if not m:
        return {}, str(text or "")
    fm: dict = {}
    for line in m.group(1).splitlines():
        if ":" not in line or line.startswith((" ", "\t", "-")):
            continue
        key, _, value = line.partition(":")
        val = value.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        fm[key.strip()] = val
    return fm, str(text or "")[m.end():]


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _with_version(text: str, version: str) -> str:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", str(text or ""), re.S)
    if not m:
        raise CuratorError("frontmatter_required",
                           "草稿必须有 --- 包围的 frontmatter（含 name/description）")
    fm = m.group(1)
    rest = str(text)[m.end():]
    if re.search(r"^version\s*:", fm, re.M):
        fm = re.sub(r"^version\s*:.*$", f'version: "{version}"',
                    fm, count=1, flags=re.M)
    else:
        fm = fm.rstrip("\n") + f'\nversion: "{version}"'
    return f"---\n{fm}\n---\n{rest}"


def _validate_content(name: str, content: str) -> dict:
    if not isinstance(content, str) or not content.strip():
        raise CuratorError("empty_content", "草稿内容为空")
    raw = content.encode("utf-8")
    if len(raw) > MAX_DRAFT_BYTES:
        raise CuratorError("content_too_large",
                           f"草稿 {len(raw)} 字节超过上限 {MAX_DRAFT_BYTES}")
    if "\x00" in content:
        raise CuratorError("binary_content", "草稿不能包含 NUL 字节")
    fm, _body = parse_frontmatter(content)
    if not fm:
        raise CuratorError("frontmatter_required",
                           "草稿必须有 --- 包围的 frontmatter（含 name/description）")
    if str(fm.get("name") or "") != name:
        raise CuratorError("frontmatter_name_mismatch",
                           f"frontmatter name={fm.get('name')!r} 与技能名 {name!r} 不一致")
    if not str(fm.get("description") or "").strip():
        raise CuratorError("description_required",
                           "frontmatter 缺少 description")
    from agent_stack.flow.evolution import leakage_critic
    ok, why = leakage_critic(content, [])
    if not ok:
        raise CuratorError("leakage_blocked", f"技能内容触发评测集泄漏拦截：{why}")
    return fm


def _read_events(root: Path) -> list[dict]:
    path = ledger_path(root)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（账本不存在=尚无生命周期记录，返回空不是失败）
        return []
    out: list[dict] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:  # noqa: swallow（半截坏行跳过：其余事件照读，一行坏账不废整本）
            continue
        if isinstance(event, dict) and event.get("event") and event.get("name"):
            out.append(event)
    return out


def _append_events(root: Path, events: list[dict]) -> bool:
    if not events:
        return True
    path = ledger_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as lock_fh:
            FILELOCK.lock(lock_fh)
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    for event in events:
                        fh.write(json.dumps(event, ensure_ascii=False,
                                            sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                FILELOCK.unlock(lock_fh)
        return True
    except OSError:  # noqa: swallow（账本写失败返回 False，调用方报错不静默）
        return False


def _fold_draft(st: dict, event: dict, name: str, proposals: dict) -> None:
    st["draft"] = {
        "sha256": event.get("sha256", ""),
        "author": event.get("author", ""),
        "provenance": dict(event.get("provenance") or {}),
        "topic": event.get("topic", ""),
        "ts": event.get("ts", 0), "status": "open",
    }
    st["review"] = None


def _fold_review(st: dict, event: dict, name: str, proposals: dict) -> None:
    draft = st.get("draft") or {}
    if draft.get("sha256") == event.get("sha256"):
        st["review"] = {
            "sha256": event.get("sha256", ""),
            "checker": event.get("checker", ""),
            "verdict": event.get("verdict", ""),
            "note": event.get("note", ""),
            "ts": event.get("ts", 0),
        }
        if event.get("verdict") == "reject":
            draft["status"] = "rejected"


def _fold_published(st: dict, event: dict, name: str, proposals: dict) -> None:
    archive = event.get("archive")
    if isinstance(archive, dict) and archive.get("sha256"):
        st["archives"].append(archive)
    st["published"] = {
        "version": event.get("version", ""),
        "sha256": event.get("sha256", ""),
        "draft_sha256": event.get("draft_sha256", ""),
        "author": event.get("author", ""),
        "checker": event.get("checker", ""),
        "ts": event.get("ts", 0),
    }
    if st.get("draft"):
        st["draft"]["status"] = "published"
    st["archived"] = None


def _fold_rolled_back(st: dict, event: dict, name: str, proposals: dict) -> None:
    archive = event.get("archive")
    if isinstance(archive, dict) and archive.get("sha256"):
        st["archives"].append(archive)
    st["published"] = {
        "version": event.get("to_version", ""),
        "sha256": event.get("sha256", ""),
        "author": event.get("actor", ""),
        "checker": "",
        "ts": event.get("ts", 0),
        "rolled_back": True,
    }
    st["archived"] = None


def _fold_archived(st: dict, event: dict, name: str, proposals: dict) -> None:
    archive = event.get("archive")
    if isinstance(archive, dict) and archive.get("sha256"):
        st["archives"].append(archive)
    st["archived"] = {
        "sha256": event.get("sha256", ""),
        "version": event.get("version", ""),
        "archived_path": event.get("archived_path", ""),
        "reason": event.get("reason", ""),
        "ts": event.get("ts", 0),
    }
    st["published"] = None


def _fold_pin(st: dict, event: dict, name: str, proposals: dict) -> None:
    st["pinned"] = True
    st["pin_reason"] = event.get("reason", "")


def _fold_unpin(st: dict, event: dict, name: str, proposals: dict) -> None:
    st["pinned"] = False
    st["pin_reason"] = ""


def _fold_archive_proposed(st: dict, event: dict, name: str,
                           proposals: dict) -> None:
    pid = str(event.get("id") or "")
    if pid:
        proposals[pid] = {
            "id": pid, "name": name,
            "sha256": event.get("sha256", ""),
            "reason": event.get("reason", ""),
            "proposer": event.get("proposer", ""),
            "status": "proposed", "review": None,
            "ts": event.get("ts", 0),
        }


def _fold_archive_reviewed(st: dict, event: dict, name: str,
                           proposals: dict) -> None:
    pr = proposals.get(str(event.get("id") or ""))
    if pr is not None:
        pr["review"] = {
            "checker": event.get("checker", ""),
            "verdict": event.get("verdict", ""),
            "sha256": event.get("sha256", ""),
            "note": event.get("note", ""),
        }
        pr["status"] = ("approved" if event.get("verdict") == "pass"
                        else "rejected")


def _fold_archive_applied(st: dict, event: dict, name: str,
                          proposals: dict) -> None:
    pr = proposals.get(str(event.get("id") or ""))
    if pr is not None:
        pr["status"] = "applied"


_FOLD_HANDLERS = {
    "draft": _fold_draft,
    "review": _fold_review,
    "published": _fold_published,
    "rolled_back": _fold_rolled_back,
    "archived": _fold_archived,
    "pin": _fold_pin,
    "unpin": _fold_unpin,
    "archive_proposed": _fold_archive_proposed,
    "archive_reviewed": _fold_archive_reviewed,
    "archive_applied": _fold_archive_applied,
}


def _fold(events: list[dict]) -> dict:
    """事件 → 每个技能的状态 + 全局提案表。非法/坏事件忽略（第二道防线）。"""
    skills: dict[str, dict] = {}
    proposals: dict[str, dict] = {}
    for event in events:
        kind = str(event.get("event") or "")
        name = str(event.get("name") or "")
        if not name:
            continue
        st = skills.setdefault(name, {
            "name": name, "draft": None, "review": None,
            "published": None, "archives": [], "pinned": False,
            "pin_reason": "", "archived": None,
        })
        handler = _FOLD_HANDLERS.get(kind)
        if handler is not None:
            handler(st, event, name, proposals)
    return {"skills": skills, "proposals": proposals}


def _state(root: Path) -> dict:
    return _fold(_read_events(root))


def _skill_file(root: Path, name: str) -> Path:
    return root / name / "SKILL.md"


def _read_skill_file(path: Path) -> tuple[bytes | None, str]:
    try:
        if path.is_symlink() or not path.is_file():
            return None, "missing"
        data = path.read_bytes()
        return data, ""
    except OSError as exc:  # noqa: swallow（单个技能文件读不到：扫描隔离为 error，不砖库）
        return None, f"{type(exc).__name__}: {exc}"


def _file_pinned(data: bytes | None) -> bool:
    if not data:
        return False
    try:
        text = data.decode("utf-8", errors="replace")
    except (UnicodeDecodeError, ValueError):  # noqa: swallow（坏编码当未 pin：发布/归档仍按文件内容校验）
        return False
    fm, _ = parse_frontmatter(text)
    return _truthy(fm.get("pinned"))


def _pinned(st: dict | None, root: Path, name: str) -> bool:
    if st and st.get("pinned"):
        return True
    data, _ = _read_skill_file(_skill_file(root, name))
    return _file_pinned(data)


def _require_unpinned(root: Path, name: str, st: dict | None, action: str) -> None:
    if _pinned(st, root, name):
        reason = (st or {}).get("pin_reason") or "pinned 保护"
        raise CuratorError(
            "pinned",
            f"技能 {name} 已 pin（{reason}），拒绝{action}；先显式 unpin")


def draft(name: str, content: str, *, author: str, provenance: dict | None = None,
          topic: str = "", skills_dir: Path | str | None = None,
          now: float | None = None) -> dict:
    """写一份技能草稿（尚未进入技能目录，必须审查通过才能发布）。"""
    root = skills_root(skills_dir)
    nm = _check_name(name)
    who = str(author or "").strip()
    if not who:
        raise CuratorError("author_required", "草稿必须写明 author")
    prov = provenance if isinstance(provenance, dict) else {}
    prov = {k: v for k, v in prov.items() if v not in (None, "")}
    if not prov and not str(topic or "").strip():
        raise CuratorError(
            "provenance_required",
            "草稿必须带 provenance（来源主题/证据/线索），不能凭空生成技能")
    _validate_content(nm, content)
    state = _state(root)
    st = state["skills"].get(nm)
    if st and st.get("draft") and st["draft"].get("status") == "open":
        raise CuratorError("draft_pending",
                           f"技能 {nm} 已有未发布的草稿；先审查或发布")
    data = content.encode("utf-8")
    path = _safe_inside(root, draft_path(root, nm))
    _atomic_bytes(path, data)
    ts = _ts(now)
    event = {"event": "draft", "name": nm, "sha256": _sha256(data),
             "author": who, "provenance": prov,
             "topic": str(topic or ""), "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "草稿事件账写入失败")
    return {"name": nm, "sha256": event["sha256"], "author": who,
            "status": "open", "path": str(path)}


def review(name: str, *, checker: str, verdict: str,
           note: str = "", skills_dir: Path | str | None = None,
           now: float | None = None) -> dict:
    """独立检查：checker 不能是草稿作者；结论绑定当前草稿指纹。"""
    root = skills_root(skills_dir)
    nm = _check_name(name)
    who = str(checker or "").strip()
    if not who:
        raise CuratorError("checker_required", "审查必须写明 checker")
    verdict = str(verdict or "").strip().lower()
    if verdict not in VERDICTS:
        raise CuratorError("invalid_verdict", f"verdict 只能是 {VERDICTS}")
    state = _state(root)
    st = state["skills"].get(nm)
    draft_info = (st or {}).get("draft")
    if not draft_info:
        raise CuratorError("no_draft", f"技能 {nm} 没有待审草稿")
    if draft_info.get("status") != "open":
        raise CuratorError("draft_closed",
                           f"技能 {nm} 草稿状态为 {draft_info.get('status')}，不可再审")
    author = str(draft_info.get("author") or "").strip().lower()
    if who.lower() == author or who.lower() in ("author", "self"):
        raise CuratorError("self_review",
                           f"审查者 {who!r} 与草稿作者相同：生产与判断必须分离")
    path = draft_path(root, nm)
    data, err = _read_skill_file(path)
    if data is None:
        raise CuratorError("draft_missing", f"草稿文件不可读：{err or path}")
    sha = _sha256(data)
    if sha != draft_info.get("sha256"):
        raise CuratorError("draft_changed",
                           "草稿在入账后被改动：请重新 draft 再审查")
    ts = _ts(now)
    event = {"event": "review", "name": nm, "sha256": sha, "checker": who,
             "verdict": verdict, "note": str(note or "")[:500],
             "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "审查事件账写入失败")
    return {"name": nm, "sha256": sha, "checker": who,
            "verdict": verdict, "independent": True}


def _archive_entry(root: Path, name: str, data: bytes, *,
                   version: str, reason: str, meta: dict | None = None,
                   now: float | None = None) -> dict:
    """把一份技能内容存入 `.archive/<name>/`（已存在同内容则复用）。"""
    sha = _sha256(data)
    ver = str(version or "unknown").strip() or "unknown"
    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "_", ver)[:40]
    base = archive_dir(root, name)
    path = base / f"{safe_ver}-{sha[:8]}.md"
    if not path.is_file():
        _atomic_bytes(_safe_inside(root, path), data)
    meta_path = path.with_suffix(".meta.json")
    if not meta_path.is_file():
        payload = {"name": name, "version": ver, "sha256": sha,
                   "archived_at": _stamp(_ts(now)), "reason": reason,
                   "provenance": meta or {}}
        atomic_json(_safe_inside(root, meta_path), payload)
    return {"version": ver, "sha256": sha, "path": str(path),
            "meta_path": str(meta_path)}


def _check_publish_version(version: str) -> str:
    """校验并规范化发布版本号。"""
    ver = str(version or "").strip()
    if not VERSION_RE.fullmatch(ver):
        raise CuratorError("invalid_version",
                           f"版本号不合法：{version!r}（字母数字开头，可含 . _ -）")
    return ver


def _require_open_approved(nm: str, st: dict | None):
    """草稿必须存在、处于 open 且审查 pass；返回 (draft_info, review)。"""
    draft_info = (st or {}).get("draft")
    if not draft_info:
        raise CuratorError("no_draft", f"技能 {nm} 没有可发布草稿")
    if draft_info.get("status") != "open":
        raise CuratorError("draft_closed",
                           f"技能 {nm} 草稿状态为 {draft_info.get('status')}，不可发布")
    rev = (st or {}).get("review")
    if not rev or rev.get("verdict") != "pass":
        raise CuratorError("not_approved",
                           f"技能 {nm} 草稿未通过独立审查，不能发布")
    return draft_info, rev


def _read_verified_draft(root, nm: str, draft_info: dict,
                         rev: dict) -> tuple[bytes, str]:
    """读草稿并校验文件可读、内容指纹与入账/审查绑定一致。"""
    draft_bytes, err = _read_skill_file(draft_path(root, nm))
    if draft_bytes is None:
        raise CuratorError("draft_missing", f"草稿文件不可读：{err}")
    draft_sha = _sha256(draft_bytes)
    if draft_sha != draft_info.get("sha256"):
        raise CuratorError("fingerprint_mismatch",
                           "草稿内容与入账指纹不一致（审查后被改过），请重新 draft/审查")
    if rev.get("sha256") != draft_sha:
        raise CuratorError("fingerprint_mismatch",
                           "审查绑定的指纹与当前草稿不一致，请重新审查")
    return draft_bytes, draft_sha


def _archive_previous_version(root, nm: str, st: dict | None, target: Path,
                              final_bytes: bytes, draft_info: dict,
                              ver: str, now) -> dict | None:
    """旧正式版存在且内容不同则归档；否则返回 None。"""
    old_bytes, _ = _read_skill_file(target)
    if old_bytes is None or old_bytes == final_bytes:
        return None
    old_fm, _ = parse_frontmatter(old_bytes.decode("utf-8", errors="replace"))
    old_ver = (str(old_fm.get("version") or "")
               or str(((st or {}).get("published") or {}).get("version")
                      or "unknown"))
    return _archive_entry(
        root, nm, old_bytes, version=old_ver, reason=f"publish {ver}",
        meta=draft_info.get("provenance"), now=now)


def publish(name: str, *, version: str, actor: str = "",
            skills_dir: Path | str | None = None,
            now: float | None = None) -> dict:
    """发布草稿：必须已通过独立审查且草稿指纹未变；旧版先归档。"""
    root = skills_root(skills_dir)
    nm = _check_name(name)
    ver = _check_publish_version(version)
    state = _state(root)
    st = state["skills"].get(nm)
    draft_info, rev = _require_open_approved(nm, st)
    draft_bytes, draft_sha = _read_verified_draft(root, nm, draft_info, rev)
    _require_unpinned(root, nm, st, "发布")
    content = draft_bytes.decode("utf-8")
    final_text = _with_version(content, ver)
    final_bytes = final_text.encode("utf-8")
    final_sha = _sha256(final_bytes)
    target = _safe_inside(root, _skill_file(root, nm))
    archive_info = _archive_previous_version(
        root, nm, st, target, final_bytes, draft_info, ver, now)
    _atomic_bytes(target, final_bytes)
    prov_payload = {
        "name": nm, "version": ver, "sha256": final_sha,
        "draft_sha256": draft_sha,
        "author": draft_info.get("author", ""),
        "checker": rev.get("checker", ""),
        "topic": draft_info.get("topic", ""),
        "provenance": draft_info.get("provenance") or {},
        "published_at": _stamp(_ts(now)),
        "published_by": str(actor or ""),
    }
    prov_path = _safe_inside(root, root / nm / "PROVENANCE.json")
    atomic_json(prov_path, prov_payload)
    ts = _ts(now)
    event = {"event": "published", "name": nm, "version": ver,
             "sha256": final_sha, "draft_sha256": draft_sha,
             "author": draft_info.get("author", ""),
             "checker": rev.get("checker", ""),
             "archive": archive_info, "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "发布事件账写入失败")
    return {"name": nm, "version": ver, "sha256": final_sha,
            "path": str(target), "archived_previous": archive_info,
            "provenance_path": str(prov_path)}


def _rollback_candidates(st: dict, want: str) -> list[dict]:
    """可回滚归档：文件存在，且指定版本时版本匹配。"""
    return [a for a in st.get("archives") or []
            if isinstance(a, dict) and a.get("path")
            and Path(str(a["path"])).is_file()
            and (not want or str(a.get("version")) == want)]


def _load_verified_archive(chosen: dict) -> bytes:
    """读归档字节并校验 sha256；不可读或不一致直接抛 archive_corrupt。"""
    data, err = _read_skill_file(Path(str(chosen["path"])))
    if data is None:
        raise CuratorError("archive_corrupt", f"归档不可读：{err}")
    if _sha256(data) != str(chosen.get("sha256")):
        raise CuratorError("archive_corrupt",
                           f"归档 {chosen['path']} 内容与记录 sha256 不一致")
    return data


def _archive_current_before_rollback(root: Path, nm: str, st: dict,
                                     cur_bytes, data: bytes, chosen: dict,
                                     now) -> dict | None:
    """当前字节与归档不同时，先把当前版本归档（回滚也可撤销）。"""
    if cur_bytes is None or cur_bytes == data:
        return None
    cur_fm, _ = parse_frontmatter(cur_bytes.decode("utf-8", errors="replace"))
    cur_ver = (str(cur_fm.get("version") or "")
               or str((st.get("published") or {}).get("version") or "unknown"))
    return _archive_entry(
        root, nm, cur_bytes, version=cur_ver,
        reason=f"rollback to {chosen.get('version')}", now=now)


def _write_restored_provenance(root: Path, nm: str, chosen: dict,
                               data: bytes, actor: str, now) -> None:
    """归档带 provenance 时，回写还原后的 PROVENANCE.json。"""
    meta = read_json_object(Path(str(chosen.get("meta_path") or "")))
    if isinstance(meta.get("provenance"), dict) and meta["provenance"]:
        atomic_json(_safe_inside(root, root / nm / "PROVENANCE.json"), {
            "name": nm, "version": str(chosen.get("version") or ""),
            "sha256": _sha256(data),
            "provenance": meta["provenance"],
            "restored_at": _stamp(_ts(now)),
            "restored_by": str(actor or ""),
        })


def rollback(name: str, *, to_version: str = "", actor: str = "",
             skills_dir: Path | str | None = None,
             now: float | None = None) -> dict:
    """回滚到已归档版本：逐字节还原；当前版本先归档（回滚也可撤销）。"""
    root = skills_root(skills_dir)
    nm = _check_name(name)
    state = _state(root)
    st = state["skills"].get(nm)
    if not st:
        raise CuratorError("not_found", f"技能 {nm} 没有生命周期记录")
    _require_unpinned(root, nm, st, "回滚")
    want = str(to_version or "").strip()
    candidates = _rollback_candidates(st, want)
    if not candidates:
        raise CuratorError(
            "archive_not_found",
            f"技能 {nm} 没有可回滚的归档版本"
            + (f"（version={want}）" if want else ""))
    chosen = candidates[-1]
    data = _load_verified_archive(chosen)
    target = _safe_inside(root, _skill_file(root, nm))
    cur_bytes, _ = _read_skill_file(target)
    from_sha = _sha256(cur_bytes) if cur_bytes is not None else ""
    archive_info = _archive_current_before_rollback(
        root, nm, st, cur_bytes, data, chosen, now)
    _atomic_bytes(target, data)
    _write_restored_provenance(root, nm, chosen, data, actor, now)
    ts = _ts(now)
    event = {"event": "rolled_back", "name": nm,
             "to_version": str(chosen.get("version") or ""),
             "sha256": _sha256(data), "from_sha256": from_sha,
             "actor": str(actor or ""), "archive": archive_info,
             "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "回滚事件账写入失败")
    return {"name": nm, "to_version": event["to_version"],
            "sha256": event["sha256"], "from_sha256": from_sha,
            "path": str(target), "archived_previous": archive_info,
            "byte_identical": True}


def pin(name: str, *, actor: str = "", reason: str = "",
        skills_dir: Path | str | None = None,
        now: float | None = None) -> dict:
    root = skills_root(skills_dir)
    nm = _check_name(name)
    ts = _ts(now)
    event = {"event": "pin", "name": nm, "actor": str(actor or ""),
             "reason": str(reason or "")[:200], "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "pin 事件账写入失败")
    return {"name": nm, "pinned": True, "reason": event["reason"]}


def unpin(name: str, *, actor: str = "",
          skills_dir: Path | str | None = None,
          now: float | None = None) -> dict:
    root = skills_root(skills_dir)
    nm = _check_name(name)
    ts = _ts(now)
    event = {"event": "unpin", "name": nm, "actor": str(actor or ""),
             "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "unpin 事件账写入失败")
    return {"name": nm, "pinned": False}


def _do_archive(root: Path, name: str, st: dict | None, *,
                actor: str, reason: str, proposal_id: str = "",
                now: float | None = None) -> dict:
    _require_unpinned(root, name, st, "归档")
    target = _skill_file(root, name)
    data, err = _read_skill_file(target)
    if data is None:
        raise CuratorError("not_found", f"技能 {name} 没有可归档的 SKILL.md（{err}）")
    fm, _ = parse_frontmatter(data.decode("utf-8", errors="replace"))
    version = (str(fm.get("version") or "")
               or str(((st or {}).get("published") or {}).get("version") or "unknown"))
    archive_info = _archive_entry(root, name, data, version=version,
                                  reason=reason or "archive", now=now)
    target.unlink()
    prov = root / name / "PROVENANCE.json"
    if prov.is_file() and not prov.is_symlink():
        prov.unlink()
    try:
        (root / name).rmdir()
    except OSError:  # noqa: swallow（目录里还有别的东西就留着；归档只移走 SKILL.md，不删用户文件）
        pass
    ts = _ts(now)
    events = [{"event": "archived", "name": name, "sha256": _sha256(data),
               "version": version, "archived_path": archive_info["path"],
               "archive": archive_info, "actor": str(actor or ""),
               "reason": str(reason or "")[:200], "ts": ts, "at": _stamp(ts)}]
    if proposal_id:
        events.append({"event": "archive_applied", "name": name,
                       "id": proposal_id, "sha256": _sha256(data),
                       "actor": str(actor or ""), "ts": ts, "at": _stamp(ts)})
    if not _append_events(root, events):
        raise CuratorError("ledger_write_failed", "归档事件账写入失败")
    return {"name": name, "archived": True, "version": version,
            "sha256": _sha256(data), "archive_path": archive_info["path"],
            "proposal_id": proposal_id}


def archive(name: str, *, actor: str, reason: str = "",
            skills_dir: Path | str | None = None,
            now: float | None = None) -> dict:
    """人工归档（移入 `.archive/`，不删除）。自动策展走提案 + 审查。"""
    root = skills_root(skills_dir)
    nm = _check_name(name)
    who = str(actor or "").strip()
    if not who:
        raise CuratorError("actor_required", "归档必须写明 actor")
    if who.lower() in ("curator", "auto", "system", "automatic"):
        raise CuratorError("proposal_required",
                           "自动策展归档必须先提 archive 提案并通过独立审查")
    state = _state(root)
    return _do_archive(root, nm, state["skills"].get(nm), actor=who,
                       reason=reason, now=now)


def curate(*, skills_dir: Path | str | None = None, now: float | None = None,
           stale_days: float = 30.0, proposer: str = "curator",
           zero_hit_names: set[str] | None = None) -> list[dict]:
    """扫出 stale 或滑窗零命中技能并生成归档提案（**只提议，不自动归档/删除**）。"""
    root = skills_root(skills_dir)
    ts = _ts(now)
    state = _state(root)
    out: list[dict] = []
    zero_hits = {str(x) for x in (zero_hit_names or []) if str(x)}
    seen = scan(skills_dir=root, now=ts)
    for skill in seen["skills"]:
        if skill["source"] != "user":
            continue
        nm = skill["name"]
        zero_hit = nm in zero_hits
        if skill["age_days"] < float(stale_days) and not zero_hit:
            continue
        st = state["skills"].get(nm)
        if _pinned(st, root, nm):
            continue
        active = [p for p in state["proposals"].values()
                  if p["name"] == nm and p["sha256"] == skill["sha256"]
                  and p["status"] in ("proposed", "approved")]
        if active:
            continue
        pid = f"prop-{nm}-{skill['sha256'][:8]}"
        reason = (f"zero-hit window: {skill['age_days']}d"
                  if zero_hit else f"stale {skill['age_days']}d ≥ {stale_days}d")
        if zero_hit and skill["age_days"] >= float(stale_days):
            reason = f"{reason}; stale {skill['age_days']}d ≥ {stale_days}d"
        event = {"event": "archive_proposed", "id": pid, "name": nm,
                 "sha256": skill["sha256"], "proposer": str(proposer or "curator"),
                 "reason": reason, "zero_hit": zero_hit,
                 "ts": ts, "at": _stamp(ts)}
        if _append_events(root, [event]):
            out.append({"id": pid, "name": nm, "sha256": skill["sha256"],
                        "reason": event["reason"], "status": "proposed"})
    return out


def review_archive(proposal_id: str, *, checker: str, verdict: str,
                   note: str = "", skills_dir: Path | str | None = None,
                   now: float | None = None) -> dict:
    """审查归档提案：检查者不能是提议者；结论绑定提案指纹。"""
    root = skills_root(skills_dir)
    pid = str(proposal_id or "").strip()
    state = _state(root)
    proposal = state["proposals"].get(pid)
    if not proposal:
        raise CuratorError("proposal_not_found", f"归档提案不存在：{pid!r}")
    if proposal["status"] != "proposed":
        raise CuratorError("proposal_closed",
                           f"提案 {pid} 状态为 {proposal['status']}，不可再审")
    who = str(checker or "").strip()
    if not who:
        raise CuratorError("checker_required", "审查必须写明 checker")
    if who.lower() == str(proposal.get("proposer") or "").lower():
        raise CuratorError("self_review",
                           f"审查者 {who!r} 与提案者相同：必须独立审查")
    verdict = str(verdict or "").strip().lower()
    if verdict not in VERDICTS:
        raise CuratorError("invalid_verdict", f"verdict 只能是 {VERDICTS}")
    ts = _ts(now)
    event = {"event": "archive_reviewed", "id": pid, "name": proposal["name"],
             "sha256": proposal["sha256"], "checker": who,
             "verdict": verdict, "note": str(note or "")[:500],
             "ts": ts, "at": _stamp(ts)}
    if not _append_events(root, [event]):
        raise CuratorError("ledger_write_failed", "提案审查事件账写入失败")
    return {"id": pid, "name": proposal["name"], "verdict": verdict,
            "checker": who, "independent": True}


def apply_archive(proposal_id: str, *, actor: str = "curator",
                  skills_dir: Path | str | None = None,
                  now: float | None = None) -> dict:
    """执行已批准的归档提案（指纹变了/未批准/pinned 一律拒绝）。"""
    root = skills_root(skills_dir)
    pid = str(proposal_id or "").strip()
    state = _state(root)
    proposal = state["proposals"].get(pid)
    if not proposal:
        raise CuratorError("proposal_not_found", f"归档提案不存在：{pid!r}")
    if proposal["status"] == "applied":
        raise CuratorError("already_applied", f"提案 {pid} 已执行")
    if proposal["status"] != "approved":
        raise CuratorError("not_approved",
                           f"提案 {pid} 未通过独立审查（状态 {proposal['status']}）")
    review = proposal.get("review") or {}
    if review.get("verdict") != "pass" \
            or review.get("sha256") != proposal["sha256"]:
        raise CuratorError("not_approved", f"提案 {pid} 审查记录无效")
    name = proposal["name"]
    data, err = _read_skill_file(_skill_file(root, name))
    if data is None:
        raise CuratorError("not_found", f"技能 {name} 已不存在（{err}）")
    if _sha256(data) != proposal["sha256"]:
        raise CuratorError("fingerprint_mismatch",
                           f"技能 {name} 自提案后已变化：请重新 curate")
    return _do_archive(root, name, state["skills"].get(name), actor=actor,
                       reason=proposal.get("reason") or "curated",
                       proposal_id=pid, now=now)


def _scan_dir(base: Path, source: str, now: float,
              errors: list[dict]) -> list[dict]:
    out: list[dict] = []
    if not base.is_dir():
        return out
    for directory in sorted(base.iterdir()):
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        skill_md = directory / "SKILL.md"
        if skill_md.is_symlink():
            errors.append({"path": str(skill_md), "reason": "符号链接拒绝"})
            continue
        try:
            raw = skill_md.read_bytes()
        except OSError as exc:
            errors.append({"path": str(skill_md),
                           "reason": f"不可读：{type(exc).__name__}: {exc}"})
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            errors.append({"path": str(skill_md), "reason": "非 UTF-8 文本"})
            continue
        fm, body = parse_frontmatter(text)
        if not fm:
            errors.append({"path": str(skill_md), "reason": "缺 frontmatter"})
            continue
        nm = str(fm.get("name") or "")
        desc = str(fm.get("description") or "").strip()
        if not nm or not desc:
            errors.append({"path": str(skill_md),
                           "reason": "frontmatter 缺 name/description"})
            continue
        if nm != directory.name:
            errors.append({"path": str(skill_md),
                           "reason": f"name={nm!r} 与目录名不一致"})
            continue
        guide = directory / "guide.md"
        mtime = skill_md.stat().st_mtime
        out.append({
            "name": nm, "source": source,
            "version": str(fm.get("version") or "unknown"),
            "description": desc,
            "pinned": _truthy(fm.get("pinned")),
            "stub": bool(guide.is_file()),
            "guide": str(guide) if guide.is_file() else "",
            "sha256": _sha256(raw),
            "path": str(skill_md),
            "mtime": int(mtime),
            "age_days": round(max(0.0, (now - mtime) / 86400.0), 1),
        })
    return out


def scan(*, skills_dir: Path | str | None = None,
         now: float | None = None) -> dict:
    """只读扫描用户技能根 + 内置技能（用户同名覆盖内置）；坏文件进 errors。"""
    root = skills_root(skills_dir)
    ts = _ts(now)
    errors: list[dict] = []
    user = _scan_dir(root, "user", ts, errors)
    builtin = _scan_dir(builtin_root(), "builtin", ts, errors)
    merged: dict[str, dict] = {s["name"]: s for s in builtin}
    for s in user:
        merged[s["name"]] = s
    state = _state(root)
    rows = []
    for name in sorted(merged):
        row = dict(merged[name])
        st = state["skills"].get(name)
        row["ledger_pinned"] = bool(st and st.get("pinned"))
        row["pinned"] = bool(row["pinned"] or row["ledger_pinned"])
        rows.append(row)
    return {"skills": rows, "errors": errors,
            "root": str(root), "builtin": str(builtin_root())}


def get(name: str, *, version: str = "",
        skills_dir: Path | str | None = None) -> dict:
    """取权威技能正文：`guide.md` 优先（混合存根），否则 `SKILL.md`。"""
    root = skills_root(skills_dir)
    nm = _check_name(name)
    want = str(version or "").strip()
    if want:
        st = _state(root)["skills"].get(nm) or {}
        for entry in reversed(st.get("archives") or []):
            if str(entry.get("version")) != want:
                continue
            data, err = _read_skill_file(Path(str(entry.get("path") or "")))
            if data is None:
                raise CuratorError("archive_corrupt", f"归档不可读：{err}")
            if _sha256(data) != str(entry.get("sha256")):
                raise CuratorError("archive_corrupt", "归档 sha256 不一致")
            text = data.decode("utf-8", errors="replace")
            fm, _ = parse_frontmatter(text)
            return {"name": nm, "version": want, "source": "archive",
                    "content": text, "sha256": _sha256(data),
                    "path": str(entry.get("path") or ""), "stub": False}
        raise CuratorError("version_not_found",
                           f"技能 {nm} 没有归档版本 {want!r}")
    for base, source in ((root, "user"), (builtin_root(), "builtin")):
        directory = base / nm
        if directory.is_symlink():
            continue
        guide = directory / "guide.md"
        skill_md = directory / "SKILL.md"
        for path, stub in ((guide, True), (skill_md, False)):
            if path.is_symlink():
                continue
            data, _err = _read_skill_file(path)
            if data is None:
                continue
            text = data.decode("utf-8", errors="replace")
            fm, _ = parse_frontmatter(text)
            return {"name": nm,
                    "version": str(fm.get("version") or "unknown"),
                    "source": source, "content": text,
                    "sha256": _sha256(data), "path": str(path),
                    "stub": bool(guide.is_file()) and path == guide}
    raise CuratorError("not_found", f"技能不存在：{nm}")


def status(name: str, *, skills_dir: Path | str | None = None) -> dict:
    root = skills_root(skills_dir)
    nm = _check_name(name)
    state = _state(root)
    st = state["skills"].get(nm) or {}
    data, _ = _read_skill_file(_skill_file(root, nm))
    proposals = [p for p in state["proposals"].values() if p["name"] == nm]
    return {
        "name": nm, "pinned": _pinned(st or None, root, nm),
        "pin_reason": st.get("pin_reason", ""),
        "draft": st.get("draft"),
        "review": st.get("review"),
        "published": st.get("published"),
        "archived": st.get("archived"),
        "archives": list(st.get("archives") or []),
        "proposals": proposals,
        "active_sha256": _sha256(data) if data is not None else "",
        "active": data is not None,
    }


def _capsule_tokens(text: str) -> set[str]:
    low = str(text or "").lower()
    out = {w for w in re.findall(r"[a-z0-9_]{3,}", low)}
    for run in re.findall(r"[\u4e00-\u9fff]+", low):
        out.update(run[i:i + 2] for i in range(max(0, len(run) - 1)))
    return out


def dom_capsules(*, skills_dir: Path | str | None = None) -> list[dict]:
    """List published DOM-track capsules (verified domain snippets) from the skill root."""
    root = skills_root(skills_dir)
    rows: list[dict] = []
    try:
        seen = scan(skills_dir=root)
    except Exception:  # noqa: BLE001  # noqa: swallow（技能扫描失败=无 DOM 胶囊）
        return rows
    for row in seen.get("skills") or []:
        nm = str(row.get("name") or "")
        if not nm:
            continue
        try:
            info = get(nm, skills_dir=root)
        except Exception:  # noqa: BLE001  # noqa: swallow（单个胶囊读取失败跳过）
            continue
        fm, _body = parse_frontmatter(str(info.get("content") or ""))
        track = str(fm.get("track") or "").strip().upper()
        if track != TRACK_DOM and not nm.startswith("dom-"):
            continue
        rows.append({"name": nm, "description": str(fm.get("description") or ""),
                     "domain": str(fm.get("domain") or ""),
                     "tags": str(fm.get("tags") or ""),
                     "version": str(info.get("version") or ""),
                     "source": str(row.get("source") or ""),
                     "content": str(info.get("content") or ""),
                     "sha256": str(info.get("sha256") or "")})
    return rows


def mount_dom_capsules(brief: dict | None, *, k: int = DEFAULT_DOM_TOPK,
                       skills_dir: Path | str | None = None) -> list[dict]:
    """Match top-K DOM capsules against the TaskBrief domain; no global stacking."""
    data = brief if isinstance(brief, dict) else {}
    if not data:
        return []
    parts = [str(data.get("title") or ""), str(data.get("objective") or "")[:1200],
             str(data.get("task_type") or ""), str(data.get("domain") or "")]
    for item in data.get("deliverables") or []:
        if isinstance(item, dict):
            parts.extend([str(item.get("name") or ""),
                          str(item.get("description") or "")[:300]])
    tokens = _capsule_tokens(" ".join(parts))
    if not tokens:
        return []
    scored: list[tuple[int, str, dict]] = []
    for cap in dom_capsules(skills_dir=skills_dir):
        cap_tokens = _capsule_tokens(" ".join([
            cap.get("name", ""), cap.get("description", ""),
            cap.get("domain", ""), cap.get("tags", ""),
            str(cap.get("content") or "")[:2400]]))
        score = len(tokens & cap_tokens)
        if score <= 0:
            continue
        item = dict(cap)
        item["score"] = score
        item["content_excerpt"] = str(cap.get("content") or "")[:800]
        item.pop("content", None)
        scored.append((score, cap["name"], item))
    scored.sort(key=lambda row: (-row[0], row[1]))
    limit = max(1, min(5, int(k or DEFAULT_DOM_TOPK)))
    return [row[2] for row in scored[:limit]]


def h0_prompt_seed(brief: dict | None = None, *,
                   k: int = DEFAULT_DOM_TOPK,
                   skills_dir: Path | str | None = None) -> str:
    """Build the clean H0 seed block plus Top-K TaskBrief-matched DOM capsules."""
    lines = [f"【{H0_SEED}】"]
    caps = mount_dom_capsules(brief, k=k, skills_dir=skills_dir)
    if not caps:
        lines.append("【按 TaskBrief 领域挂载的 DOM 胶囊】无匹配胶囊（保持干净 H0）")
        return "\n".join(lines)
    lines.append(f"【按 TaskBrief 领域挂载的 DOM 胶囊（Top-{len(caps)}，非全局堆叠）】")
    for cap in caps:
        lines.append(f"- {cap['name']}：{cap.get('description', '')}")
        excerpt = " ".join(str(cap.get("content_excerpt") or "").split())[:500]
        if excerpt:
            lines.append(f"  {excerpt}")
    return "\n".join(lines)


def draft_dom_capsule(prop: dict, *, skills_dir: Path | str | None = None,
                      author: str = "explorer", now: float | None = None) -> dict:
    """Draft an external Explorer finding as a DOM-track skill capsule."""
    data = prop if isinstance(prop, dict) else {}
    problem = str(data.get("problem") or "").strip()
    proposal = str(data.get("proposal") or "").strip()
    if not problem or not proposal:
        raise CuratorError("proposal_required", "DOM 胶囊需要 problem 与 proposal")
    seed = str(data.get("id") or problem)
    slug = re.sub(r"[^a-z0-9]+", "-", seed.lower()).strip("-") or "capsule"
    digest = hashlib.sha256(f"{problem}:{proposal}".encode("utf-8")).hexdigest()[:6]
    name = f"dom-{slug[:44]}-{digest}"
    desc = problem[:160].replace('"', "'")
    lines = ["---", f"name: {name}", f'description: "{desc}"',
             'version: "0.1.0"', f"track: {TRACK_DOM}", "---", "",
             f"# {problem[:120]}", "", proposal,
             "", "- 证据：" + "；".join(str(x) for x in (data.get("evidence") or [])[:4])]
    prov = {"track": TRACK_DOM, "source": str(data.get("source") or "explorer"),
            "evidence": list(data.get("evidence") or [])[:4],
            "sources": list(data.get("sources") or [])[:4]}
    return draft(name, "\n".join(lines) + "\n", author=author,
                 provenance=prov, topic=str(data.get("theme") or "explorer"),
                 skills_dir=skills_dir, now=now)


__all__ = [
    "SKILLS_DIR_ENV", "CuratorError", "skills_root", "builtin_root",
    "ledger_path", "draft_path", "archive_dir", "parse_frontmatter",
    "draft", "review", "publish", "rollback", "pin", "unpin", "archive",
    "curate", "review_archive", "apply_archive", "scan", "get", "status",
    "TRACK_DOM", "TRACK_INV", "H0_SEED", "dom_capsules",
    "mount_dom_capsules", "h0_prompt_seed", "draft_dom_capsule",
]

