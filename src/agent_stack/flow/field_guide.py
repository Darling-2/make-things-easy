"""Topic 级 Field Guide：把已完成探索产出确定性转成下游共享的事实/约束摘要。

探索者（explorer）的产出通常是自由文本文档（research.md / INVESTIGATION.md /
design.md ...）。如果没有确定的交接，环境实测结论、工具路径、许可/约束、
推荐方案与对标基准只能靠 FTS 碰运气或靠下游再查一遍：真实试跑已出现过
“探索实测 verify 沙箱看不到 /opt/homebrew，后续 verify 仍按裸命令规划”的断点。

本模块只做确定性、只读扫描 + 原子写视图，不预置任何领域事实或质量要求：
1. 从所有 ``nodes/*/phase1_plan.json`` 找 ``kind=explorer`` 任务，并用
   ``task_runs.json`` 确认已完成（失败/未完成的不进入指南）；
2. 从共享项目工作区读取该任务的文本交付物（路径限制在工作区内、限制大小/类型）；
3. 按通用章节信号（结论/环境/工具/约束/风险/推荐/对标...）抽取有界摘要，
   保留来源文件，结果稳定排序；
4. 写 ``<topic>/FIELD_GUIDE.md``，并提供 ``for_unit()`` 供规划/执行/审查上下文注入。

没有已完成探索产出时返回空串，对既有流程零影响。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from agent_stack.store.jsonio import atomic_text

GUIDE_FILE = "FIELD_GUIDE.md"
DEFAULT_MAX_CHARS = 2400
_INLINE_LIMIT = 1200

_TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".rst", ".json", ".yaml", ".yml"}
_MAX_READ_CHARS = 160_000
_MAX_BULLETS_PER_SECTION = 5
_MAX_SECTIONS = 6
_MAX_LINE_CHARS = 220

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")
_PATH_RE = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)*[\w.-]+\.(?:md|markdown|txt|rst|json|ya?ml))",
    re.IGNORECASE)

_TERM_SCORES = (
    ("硬结论", 100), ("tl;dr", 100), ("tldr", 100), ("结论", 90),
    ("摘要", 80), ("关键发现", 85), ("关键", 65),
    ("推荐", 80), ("建议", 70), ("路线", 75), ("方案", 65), ("选型", 70),
    ("对标", 80), ("案例", 70), ("基准", 70), ("标准", 60),
    ("环境", 85), ("工具", 80), ("约束", 80), ("限制", 70), ("风险", 75),
    ("注意", 60), ("要求", 70), ("验收", 65),
    ("summary", 80), ("conclusion", 85), ("finding", 75), ("recommend", 75),
    ("approach", 65), ("environment", 80), ("toolchain", 80), ("tool", 70),
    ("constraint", 80), ("limit", 65), ("risk", 70), ("warning", 60),
    ("requirement", 65), ("benchmark", 70), ("setup", 65), ("reference", 60),
)


def _load_json(path: Path):
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏 JSON/读不到按无数据处理）
        return None


def _rel_candidates(rel: str) -> str:
    raw = str(rel or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _safe_rel(rel: str) -> str:
    raw = _rel_candidates(rel)
    if not raw or raw.startswith("/") or ":" in raw:
        return ""
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return ""
    return "/".join(parts)


def _under(base: Path, rel: str) -> Path | None:
    rel_safe = _safe_rel(rel)
    if not rel_safe:
        return None
    try:
        base_r = base.resolve()
        p = (base_r / rel_safe).resolve()
    except (OSError, ValueError):  # noqa: swallow（路径解析失败按缺失处理）
        return None
    if p != base_r and base_r not in p.parents:
        return None
    try:
        if not p.is_file() or p.is_symlink():
            return None
    except OSError:  # noqa: swallow（stat 失败按缺失处理）
        return None
    if p.suffix.lower() not in _TEXT_SUFFIXES:
        return None
    return p


def _task_files(task: dict) -> list[str]:
    """从 explorer 任务的 outputs/write_set/deliverable 提取文本交付路径。"""
    out: list[str] = []
    for key in ("outputs", "write_set"):
        val = task.get(key)
        if isinstance(val, str):
            val = [val]
        if isinstance(val, (list, tuple)):
            for item in val:
                text = str(item or "").strip()
                if text:
                    out.append(text)
    deliv = str(task.get("deliverable") or "")
    if deliv:
        out.extend(_PATH_RE.findall(deliv))
        head = deliv.strip().split()[0] if deliv.strip() else ""
        if head and _PATH_RE.fullmatch(head):
            out.append(head)
    seen: set[str] = set()
    result: list[str] = []
    for raw in out:
        if not raw:
            continue
        rel = _safe_rel(raw)
        if not rel or rel in seen:
            continue
        if Path(rel).suffix.lower() not in _TEXT_SUFFIXES:
            continue
        seen.add(rel)
        result.append(rel)
    return result


def _run_completed(row: dict) -> bool:
    if not isinstance(row, dict):
        return False
    if row.get("verify_ok") is False:
        return False
    status = str(row.get("status") or "").strip().lower()
    return (status in {"completed", "done", "ok", "passed", "success"}
            or row.get("verify_ok") is True or row.get("committed") is True)


def _unit_inactive(node: Path) -> bool:
    info = _load_json(node / "unit.json")
    if not isinstance(info, dict):
        return False
    return (str(info.get("control_state") or "").strip().lower() == "retired"
            or bool(str(info.get("superseded_by") or "").strip()))


def _explorer_task_files(task: dict, workspace: Path,
                         seen_paths: set) -> list[tuple[str, Path]]:
    """收集一个 explorer 任务在 workspace 内、未收录且不过大的文件。"""
    files: list[tuple[str, Path]] = []
    for rel in _task_files(task):
        p = _under(workspace, rel)
        if p is None:
            continue
        key = str(p)
        if key in seen_paths:
            continue
        try:
            if p.stat().st_size > _MAX_READ_CHARS * 4:
                continue
        except OSError:  # noqa: swallow（读不到大小按缺失处理）
            continue
        seen_paths.add(key)
        files.append((rel, p))
    return files


def _explorer_sources(topic: Path, workspace: Path) -> list[dict]:
    nodes = topic / "nodes"
    if not nodes.is_dir():
        return []
    sources: list[dict] = []
    seen_paths: set[str] = set()
    try:
        node_dirs = sorted(p for p in nodes.iterdir() if p.is_dir())
    except OSError:  # noqa: swallow（nodes 目录读不到按无探索处理）
        return []
    for node in node_dirs:
        if _unit_inactive(node):
            continue
        plan = _load_json(node / "phase1_plan.json")
        if not isinstance(plan, dict):
            continue
        tasks = plan.get("tasks") if isinstance(plan.get("tasks"), list) else []
        runs = _load_json(node / "task_runs.json")
        rows = {}
        if isinstance(runs, dict):
            raw_rows = runs.get("tasks")
            rows = raw_rows if isinstance(raw_rows, dict) else runs
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if str(task.get("kind") or "").strip().lower() != "explorer":
                continue
            tid = str(task.get("id") or "").strip()
            if not tid or not _run_completed(rows.get(tid) if isinstance(rows, dict) else None):
                continue
            files = _explorer_task_files(task, workspace, seen_paths)
            if files:
                sources.append({
                    "unit_id": node.name, "task_id": tid,
                    "goal": str(task.get("goal") or ""), "files": files})
    return sources


def _read_text(path: Path) -> str:
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（单文件读失败跳过）
        return ""
    return body[:_MAX_READ_CHARS]


def _split_sections(text: str) -> list[tuple[str, list[str], int]]:
    """按 markdown 标题切段；返回 [(title, lines, order)]。"""
    sections: list[tuple[str, list[str], int]] = []
    title = ""
    lines: list[str] = []
    in_fence = False
    order = 0

    def flush() -> None:
        nonlocal order
        if title or any(x.strip() for x in lines):
            sections.append((title, [x for x in lines if x.strip()], order))
            order += 1

    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            if stripped and len(stripped) <= 180 and len(lines) < 24:
                lines.append(stripped)
            continue
        m = _HEADING_RE.match(line)
        if m:
            flush()
            title = m.group(2).strip()
            lines = []
            continue
        lines.append(line)
    flush()
    return sections


def _section_score(title: str, order: int) -> int:
    low = title.lower()
    best = 0
    for term, weight in _TERM_SCORES:
        if term in low and weight > best:
            best = weight
    if best == 0 and not title:
        best = 55  # 无标题前言：可能是摘要
    return best * 1000 - order


def _clip_line(line: str) -> str:
    text = " ".join(str(line or "").split())
    if not text or _TABLE_SEP_RE.match(text):
        return ""
    if len(text) > _MAX_LINE_CHARS:
        text = text[: _MAX_LINE_CHARS - 1].rstrip() + "…"
    return text


def _section_bullets(lines: list[str]) -> list[str]:
    bullets: list[str] = []
    fallback: list[str] = []
    for raw in lines:
        clean = _clip_line(raw)
        if not clean:
            continue
        if clean.startswith(">") or re.fullmatch(r"[-*_]{3,}", clean):
            continue
        if _BULLET_RE.match(clean):
            item = _BULLET_RE.sub("", clean).strip()
            if item:
                bullets.append(item)
        elif clean.startswith("|"):
            continue
        elif len(clean) <= _MAX_LINE_CHARS:
            fallback.append(clean)
    chosen = bullets or fallback
    out: list[str] = []
    seen: set[str] = set()
    for item in chosen:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
        if len(out) >= _MAX_BULLETS_PER_SECTION:
            break
    return out


def _digest(rel: str, path: Path, *, max_chars: int) -> str:
    text = _read_text(path)
    if not text.strip():
        return ""
    if path.suffix.lower() == ".json":
        try:
            compact = json.dumps(json.loads(text), ensure_ascii=False,
                                 sort_keys=True)
        except ValueError:  # noqa: swallow（坏 JSON 当纯文本处理）
            compact = text
        text = compact
    sections = _split_sections(text)
    scored = sorted(
        ((_section_score(title, order), title, lines)
         for title, lines, order in sections),
        key=lambda x: -x[0])
    header = f"### [{rel}]"
    out_lines: list[str] = [header]
    used = len(header)
    chosen = 0
    for _score, title, lines in scored:
        if chosen >= _MAX_SECTIONS:
            break
        bullets = _section_bullets(lines)
        if not bullets:
            continue
        sec_head = _clip_line(title) if title else "摘要"
        block_lines = [f"#### {sec_head[:120]}"]
        block_len = len(block_lines[0]) + 1
        for item in bullets:
            entry = f"- {item[:240]}"
            add = len(entry) + 1
            if max_chars > 0 and used + block_len + add > max_chars:
                break
            block_lines.append(entry)
            block_len += add
        if len(block_lines) == 1:
            continue
        out_lines.extend(block_lines)
        used += block_len
        chosen += 1
    if len(out_lines) == 1:
        return ""
    return "\n".join(out_lines)


def build_guide(topic_dir: Path | str, workspace: Path | str | None = None, *,
                max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """扫描已完成 explorer 交付并写 `<topic>/FIELD_GUIDE.md`；无产出返回空。"""
    topic = Path(topic_dir)
    ws = Path(workspace) if workspace else topic / "workspace"
    sources = _explorer_sources(topic, ws)
    if not sources:
        return {"text": "", "sources": [], "guide_file": str(topic / GUIDE_FILE)}
    src_labels = []
    for src in sources:
        for rel, _p in src["files"]:
            label = f"`{rel}`（unit {src['unit_id'][:12]} / {src['task_id']}）"
            if label not in src_labels:
                src_labels.append(label)
    head = [
        "## Field Guide（动态摘录：已完成探索产出中的事实与约束）",
        "> 来源：" + "；".join(src_labels[:6])
        + (f" 等 {len(src_labels)} 份" if len(src_labels) > 6 else ""),
        "> 自动摘录的高信号片段；引用前按需读原文件核对，不替代原始证据。",
    ]
    head_text = "\n".join(head)
    budget = max(400, int(max_chars))
    pairs = [(rel, path) for src in sources for rel, path in src["files"]]
    available = max(200, budget - len(head_text) - 4 * max(1, len(pairs)))
    share = max(260, available // max(1, len(pairs)))
    blocks: list[str] = []
    for rel, path in pairs:
        block = _digest(rel, path, max_chars=share)
        if block:
            blocks.append(block)
    if not blocks:
        return {"text": "", "sources": [s["unit_id"] for s in sources],
                "guide_file": str(topic / GUIDE_FILE)}
    lines = [head_text]
    used = len(head_text)
    for block in blocks:
        if used + len(block) + 2 > budget:
            continue
        lines.append(block)
        used += len(block) + 2
    if len(lines) == 1:
        return {"text": "", "sources": [s["unit_id"] for s in sources],
                "guide_file": str(topic / GUIDE_FILE)}
    text = "\n\n".join(lines)
    dest = topic / GUIDE_FILE
    try:
        current = dest.read_text(encoding="utf-8", errors="replace") \
            if dest.is_file() else ""
    except OSError:  # noqa: swallow（旧视图读不到按需重写）
        current = ""
    if current != text:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            atomic_text(dest, text)
        except OSError:  # noqa: swallow（视图落盘失败不影响内存注入）
            pass
    return {"text": text, "sources": [s["unit_id"] for s in sources],
            "guide_file": str(dest)}


def _clip_lines(text: str, limit: int) -> str:
    if limit <= 0:
        return text
    out: list[str] = []
    used = 0
    for line in text.splitlines():
        add = len(line) + (1 if out else 0)
        if used + add > limit:
            break
        out.append(line)
        used += add
    while out and out[-1].lstrip().startswith("#"):
        out.pop()
    return "\n".join(out).rstrip()


def for_unit(topic_dir: Path | str, workspace: Path | str | None = None,
             *, limit: int = _INLINE_LIMIT) -> str:
    """给下游上下文/提示词用的有界 Field Guide 片段；无则空串。"""
    try:
        info = build_guide(topic_dir, workspace)
    except Exception:  # noqa: BLE001  # noqa: swallow（指南构建失败不阻断规划/执行）
        return ""
    text = str(info.get("text") or "")
    if not text:
        return ""
    return _clip_lines(text, int(limit)) if limit and limit > 0 else text


def without_heading(text: str) -> str:
    """去掉首行 `# ...` 标题，供调用方嵌入自己的标题下避免双标题。"""
    lines = str(text or "").splitlines()
    if lines and lines[0].lstrip().startswith("#"):
        return "\n".join(lines[1:]).lstrip()
    return str(text or "")


def for_workspace(workspace: Path | str | None, *,
                  limit: int = _INLINE_LIMIT) -> str:
    """从项目工作区路径反推 topic 目录；不在标准项目布局下返回空串。"""
    raw = str(workspace or "").strip()
    if not raw:
        return ""
    try:
        ws = Path(raw)
        topic = ws.parent
    except (OSError, ValueError):  # noqa: swallow（路径异常按无指南处理）
        return ""
    if not (topic / "nodes").is_dir():
        return ""
    return for_unit(topic, ws, limit=limit)


__all__ = ["GUIDE_FILE", "build_guide", "for_unit", "for_workspace",
           "without_heading"]
