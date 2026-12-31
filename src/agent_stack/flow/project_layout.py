"""项目与 Unit 的统一文件夹布局（可读视图，不改控制面内部存储）。

一个项目 = 一个项目文件夹（`<topics>/<project>/`）。项目文件夹下：

```
<project>/
  PROJECT.md             项目总览：目标/标签/版本表/Unit 树
  project.json           持续改进配置与迭代账本（启用后）
  units/<unit_id>/       每个 Unit 自己的文件夹（并行兄弟，不嵌套）
    README.md            本单元目标/父子/交付/验收/所属版本
    manifest.json        本单元交付物清单（路径/大小/sha256）
    files/...            本单元交付物快照（硬链接优先，跨设备回退复制）
  versions/vN/           各迭代交付包摘要（README/RESULT/report/scorecard）
  nodes/<unit_id>/       控制面内部状态（既有；不搬动，避免破坏审计/锁/测试）
  workspace/             项目共享工作区（既有）
```

**子 Unit 文件夹并行放在 `units/`（不按父 Unit 嵌套）的原因**：
1. Unit 身份是稳定 id；父级可能 retired/superseded/替换（replaces_unit_id）、
   子节点可能重挂/补丁，嵌套路径会随树变化搬家，破坏引用、写集锁、索引与审计；
2. 并行同级路径深度固定，避免多层嵌套在 Windows 上的长路径问题；
3. 控制面（QuadStore/artifacts/locks）与交付包都按 unit_id 平铺查找，保持同一口径；
4. 层级关系是数据（parent_id/children_ids），不靠目录嵌套表达，`PROJECT.md` 与
   `units/tree.json` 按树缩进展示，人读清晰。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from agent_stack.store.jsonio import atomic_json, atomic_text, read_json_object
from agent_stack.store.topic import now
from agent_stack.flow.delivery_manifest import delivery_dir, load_manifest

LAYOUT_SCHEMA = "project_layout_v1"
LINK_FILE = "project-link.json"
PROJECT_FILE = "project.json"
PROJECT_MD = "PROJECT.md"
UNITS_DIR = "units"


def project_of(store, topic: str) -> str:
    """迭代 Topic 通过 project-link 指回所属项目；普通 Topic 即自己。"""
    link = read_json_object(store.dir(topic) / LINK_FILE)
    project = str((link or {}).get("project") or "").strip()
    return project or topic


def project_dir(store, topic: str) -> Path:
    return store.dir(project_of(store, topic))


def units_root(project_path: Path) -> Path:
    return project_path / UNITS_DIR


def _cell(v, limit: int = 120) -> str:
    s = str(v if v is not None else "").replace("\r", " ").replace("\n", " ")
    return " ".join(s.split())[:limit]


def _link_or_copy(src: Path, dst: Path) -> bool:
    """把交付文件放进 unit 文件夹：同盘硬链接零额外占用，失败回退复制。"""
    try:
        if src.is_symlink() or not src.is_file():
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            try:
                if os.path.samefile(src, dst):
                    return True
            except OSError:  # noqa: swallow（samefile 不可用则走重建）
                pass
            dst.unlink()
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
        return True
    except OSError:  # noqa: swallow（单个文件复制失败不阻断整个布局同步）
        return False


def _prune_tree(root: Path, keep: set[str]) -> None:
    if not root.is_dir():
        return
    for p in sorted(root.rglob("*"), reverse=True):
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:  # noqa: swallow（路径算不出相对位置时跳过不删，避免误伤其他文件）
            continue
        if p.is_file() or p.is_symlink():
            if rel not in keep:
                try:
                    p.unlink()
                except OSError:  # noqa: BLE001  # noqa: swallow（清理旧快照失败保留旧文件即可，不阻断本次布局同步）
                    pass
        elif p.is_dir():
            try:
                p.rmdir()
            except OSError:  # noqa: BLE001  # noqa: swallow（非空目录留给文件清理，不阻断布局同步）
                pass


def _unit_readme(unit, *, project: str, version: str, files_count: int) -> str:
    spec = dict(unit.spec or {})
    lines = [
        f"# Unit {unit.unit_id}",
        "",
        f"- 项目：`{project}`",
        f"- 版本：`{version}`",
        f"- 名称：{_cell(spec.get('name') or '—', 80)}",
        f"- 类型：`{_cell(spec.get('kind') or '—', 24)}` ｜ 阶段：`{unit.phase}`",
        f"- 父 Unit：`{unit.parent_id or '（根）'}`",
        "- 子 Unit：" + (
            "、".join(f"`{x}`" for x in (unit.children_ids or [])) or "（无）"),
        f"- 目标：{_cell(unit.goal, 400)}",
        f"- 交付物：{_cell(spec.get('deliverable') or '—', 300)}",
        f"- 验收：{_cell(spec.get('acceptance') or '—', 300)}",
        "",
        "## 文件夹",
        "",
        "- 本目录就是该 Unit 在项目文件夹里的独立目录，与同项目其他 Unit 为"
        "**并行兄弟**（不嵌套在父 Unit 下；父子关系以 `parent_id/children_ids`"
        " 与 `PROJECT.md`/`tree.json` 为准）。",
        f"- `manifest.json`：本 Unit 交付物清单；`files/`：{files_count} 个交付文件快照。",
        "- 控制面内部状态/审计仍在本项目 `nodes/<unit_id>/`（既有格式，不混入交付视图）。",
        "",
    ]
    return "\n".join(lines)


def _collect_versions(store, project_path: Path) -> list[dict]:
    data = read_json_object(project_path / PROJECT_FILE) or {}
    rows = data.get("iterations") if isinstance(data.get("iterations"), list) else []
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(dict(row))
    if out:
        return out
    # 未启用 RSI 的普通项目没有 project.json：按已物化的 versions/vN 补版本表。
    vroot = project_path / "versions"
    if not vroot.is_dir():
        return out
    try:
        status = store.load(project_path.name).phase
    except Exception:  # noqa: swallow（项目元数据读不到时状态留空，不阻断总览）
        status = ""
    for d in sorted((p for p in vroot.iterdir() if p.is_dir()),
                    key=lambda p: p.name):
        out.append({"version": d.name, "topic": project_path.name,
                    "status": status, "delivery_dir": f"versions/{d.name}/"})
    return out


def _manifest_by_unit(manifest: dict) -> dict[str, list[dict]]:
    """按 unit_id 归组交付清单里的文件条目。"""
    by_unit: dict[str, list[dict]] = {}
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "")
        parts = path.split("/")
        if len(parts) >= 3 and parts[0] == "files" and parts[1] == "units":
            by_unit.setdefault(parts[2], []).append({
                "rel": "/".join(parts[3:]),
                "path": path,
                "bytes": int(entry.get("bytes") or 0),
                "sha256": str(entry.get("sha256") or ""),
            })
    return by_unit


def _live_units(store, topic: str, log) -> list:
    """当前树上的 Unit（排除 retired 与被替代的）。"""
    from agent_stack.store.quad import QuadStore
    try:
        units = QuadStore(store, topic).list()
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（读不到单位不阻断项目总览）
        log(f"  ! 项目布局读取 Unit 失败：{type(exc).__name__}: {exc}")
        return []
    return [u for u in units
            if u.control_state != "retired"
            and not str(u.superseded_by or "").strip()]


def _sync_unit_folder(store, topic: str, unit, rows: list[dict], *,
                      uroot: Path, project: str, version: str) -> dict:
    """把一个 Unit 的交付物快照与清单同步到 `units/<unit_id>/`。"""
    spec = dict(unit.spec or {})
    folder = uroot / unit.unit_id
    folder.mkdir(parents=True, exist_ok=True)
    fdir = folder / "files"
    keep = set()
    src_base = delivery_dir(topic) / "files" / "units" / unit.unit_id
    for row in rows:
        rel = row["rel"]
        if not rel or ".." in Path(rel).parts:
            continue
        if _link_or_copy(src_base / rel, fdir / rel):
            keep.add(rel)
    _prune_tree(fdir, keep)
    meta = {
        "schema": LAYOUT_SCHEMA,
        "project": project,
        "version": version,
        "unit_id": unit.unit_id,
        "parent_id": unit.parent_id or "",
        "children": list(unit.children_ids or []),
        "kind": str(spec.get("kind") or ""),
        "name": str(spec.get("name") or ""),
        "goal": str(unit.goal or ""),
        "phase": unit.phase,
        "deliverable": str(spec.get("deliverable") or ""),
        "acceptance": str(spec.get("acceptance") or ""),
        "files": [{"path": r["rel"], "bytes": r["bytes"],
                   "sha256": r["sha256"]} for r in rows if r["rel"] in keep],
        "layout": "parallel",
    }
    atomic_json(folder / "manifest.json", meta, indent=2, sort_keys=True,
                trailing_newline=True)
    atomic_text(folder / "README.md",
                _unit_readme(unit, project=project, version=version,
                             files_count=len(keep)))
    return {
        "unit_id": unit.unit_id, "parent_id": unit.parent_id or "",
        "children": list(unit.children_ids or []),
        "kind": str(spec.get("kind") or ""), "phase": unit.phase,
        "goal": str(unit.goal or ""), "version": version,
        "folder": f"{UNITS_DIR}/{unit.unit_id}",
        "files": len(keep)}


def _write_version_docs(ddir: Path, vdir: Path) -> None:
    """版本摘要只放小文档；大文件在 units/ 与交付包。"""
    for name in ("README.md", "RESULT.md", "report.md", "scorecard.json",
                 "BRIEF.md"):
        src = ddir / name
        if src.is_file():
            _link_or_copy(src, vdir / name)


def _merge_tree(uroot: Path, out_units: list[dict], project: str) -> Path:
    """整棵树：合并同项目其他版本的旧节点，按 unit_id 去重。"""
    tree_path = uroot / "tree.json"
    old = read_json_object(tree_path) or {}
    nodes: dict[str, dict] = {}
    for row in old.get("units") or []:
        if isinstance(row, dict) and row.get("unit_id"):
            nodes[str(row["unit_id"])] = dict(row)
    for row in out_units:
        nodes[row["unit_id"]] = row
    tree = {
        "schema": LAYOUT_SCHEMA, "project": project,
        "layout": "parallel",
        "note": "Unit 文件夹并行同级放在 units/；父子关系由 parent_id/children 表达",
        "updated_at": now(), "units": sorted(
            nodes.values(), key=lambda x: (str(x.get("version")), str(x.get("unit_id")))),
    }
    atomic_json(tree_path, tree, indent=2, sort_keys=True, trailing_newline=True)
    return tree_path


def sync_topic_layout(store, topic: str, *, project: str = "",
                      version: str = "", log=None) -> dict:
    """把 topic 的 Unit 交付物同步到项目文件夹 `units/<unit_id>/`。

    同一项目多个迭代共享一个 `units/`（unit_id 唯一）；并生成
    `PROJECT.md`、`units/tree.json` 与 `versions/vN/` 摘要。
    """
    log = log or (lambda m: None)
    project = project or project_of(store, topic)
    pdir = store.dir(project)
    pdir.mkdir(parents=True, exist_ok=True)
    uroot = units_root(pdir)
    uroot.mkdir(parents=True, exist_ok=True)
    by_unit = _manifest_by_unit(load_manifest(topic) or {})
    version = version or "v1"
    out_units = [
        _sync_unit_folder(store, topic, unit, by_unit.get(unit.unit_id, []),
                          uroot=uroot, project=project, version=version)
        for unit in _live_units(store, topic, log)]
    vdir = pdir / "versions" / version
    vdir.mkdir(parents=True, exist_ok=True)
    _write_version_docs(delivery_dir(topic), vdir)
    tree_path = _merge_tree(uroot, out_units, project)
    _write_project_md(store, project)
    return {"project": project, "version": version, "units": len(out_units),
            "unit_root": str(uroot), "tree": tree_path.as_posix()}


def _tree_lines(nodes: list[dict], project: str) -> list[str]:
    by_parent: dict[str, list[dict]] = {}
    by_id = {n["unit_id"]: n for n in nodes}
    for n in nodes:
        by_parent.setdefault(str(n.get("parent_id") or ""), []).append(n)
    roots = [n for n in nodes if not n.get("parent_id")
             or n.get("parent_id") not in by_id]
    lines: list[str] = []

    def walk(n: dict, depth: int, seen: set[str]) -> None:
        uid = str(n.get("unit_id") or "")
        if uid in seen:
            return
        seen.add(uid)
        lines.append(
            "  " * depth + f"- {n.get('version') or 'v1'} · `{uid}` · "
            f"{n.get('kind') or '—'} · {n.get('phase') or '—'} · "
            f"`units/{uid}/` · {_cell(n.get('goal'), 80)}")
        for child in sorted(by_parent.get(uid, []),
                            key=lambda x: str(x.get("unit_id"))):
            walk(child, depth + 1, seen)

    seen: set[str] = set()
    for root in sorted(roots, key=lambda x: (str(x.get("version")),
                                             str(x.get("unit_id")))):
        walk(root, 0, seen)
    for n in sorted(nodes, key=lambda x: str(x.get("unit_id"))):
        if n["unit_id"] not in seen:
            walk(n, 1, seen)
    return lines


def _write_project_md(store, project: str) -> None:
    pdir = store.dir(project)
    pdata = read_json_object(pdir / PROJECT_FILE) or {}
    tree = read_json_object(units_root(pdir) / "tree.json") or {}
    topic = None
    try:
        topic = store.load(project)
    except Exception:  # noqa: swallow（项目元数据缺时不阻断总览）
        topic = None
    goal = str(pdata.get("goal") or (getattr(topic, "goal", "") if topic else ""))
    lines = [
        f"# 项目 {project}",
        "",
        f"- 目标：{_cell(goal, 400) or '—'}",
        f"- 标签：{'、'.join(pdata.get('tags') or []) or '（无）'}",
        f"- 持续改进：{'开' if pdata.get('enabled') else '关'}"
        + (f" ｜ 目标：{_cell(pdata.get('target'), 200)}"
           if pdata.get("target") else "")
        + (f" ｜ 上限：{pdata.get('max_iterations')} 版"
           if pdata.get("max_iterations") else ""),
        f"- 项目文件夹：`{pdir}`",
        "- 布局：**并行** Unit 文件夹（`units/<unit_id>/`，不嵌套在父 Unit 下；"
        "层级以 parent/children 为准，理由见 `flow/project_layout.py`）",
        "",
        "## 版本",
        "",
        "| 版本 | Topic | 状态 | 交付包 |",
        "|---|---|---|---|",
    ]
    for it in _collect_versions(store, pdir):
        lines.append(
            f"| {_cell(it.get('version') or '-' , 12)} "
            f"| `{_cell(it.get('topic') or '-', 80)}` "
            f"| {_cell(it.get('status') or '-', 24)} "
            f"| `{_cell(it.get('delivery_dir') or '—', 200)}` |")
    lines += ["", "## Unit 树（文件夹路径）", ""]
    tree_lines = _tree_lines(tree.get("units") or [], project)
    lines += tree_lines or ["- （尚无 Unit）"]
    lines += [
        "",
        "## 目录约定",
        "",
        "- `units/<unit_id>/README.md` + `manifest.json` + `files/`：每个 Unit 自己的交付视图；",
        "- `versions/vN/`：各迭代交付摘要（README/RESULT/report/scorecard/BRIEF）；",
        "- `nodes/<unit_id>/`：控制面内部状态与审计（保留既有格式）；",
        "- `workspace/`：项目共享 git 工作区；",
        "- 外部交付镜像：`~/deliverables/<topic>/`（本文件夹内已同步 Unit 与版本摘要）。",
        "",
        f"_更新于 {now()}_",
        "",
    ]
    atomic_text(pdir / PROJECT_MD, "\n".join(lines))
