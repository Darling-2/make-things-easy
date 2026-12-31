"""F1 干净快照复验：最终树形态整体重跑验收命令 + holdout 隔离判据。

为什么需要它
------------
任务期 verify 在共享工作区跑、合并后复验只覆盖被合并分支；最后一次
合并之后，最终交付形态从未整体复验过。F1 此前是单裁判看截断摘要，
scorecard 的 verification 项只查"验收材料存在"。于是"通过"在交付点
仍有一段是模型自述。

本模块在 F1 前由控制面确定性执行：
1. 收集全树 executor task 的 verify_commands（去重、带归属 unit/task）
   + 任务书 holdout_commands（topic 私有区，executor 不可见）。
2. 在干净快照里跑：git worktree detach HEAD 得到隔离快照，再把当前
   工作区形态整体叠加进去（未提交交付产物也纳入，已删除的跟踪文件
   同步删除；.git/__pycache__/*.pyc 不入快照），最后叠加各 Unit 聚合
   manifest 的交付产物（交付形态 = HEAD + 工作区当前形态 + 聚合产物，
   与 deliverables 收口口径一致）。verify 写回只落在快照，不污染共享
   工作区。非 git / worktree 失败回落当前工作区并标 degraded。
3. 执行复用 workspace.verify（沙箱 wrap、rc=127 环境分类、
   ||VERIFY_ENV 防伪造）；逐条调用以保留每条的 rc/归属。
4. 总超时封顶（topic_verify_timeout × 命令数）；超限标 censored，
   不标 pass。环境失败（env_failure）与产物失败分开记：前者走
   infra 不烧 F1 轮次，后者是确定性 reject 并带归属喂定向返工。
5. 结果落 topic 私有区 final_verify.json，scorecard 读它出检查项；
   holdout 命令原文不进 F1 材料与返工 issues（只报计数/sha/成败），
   防判据经返工反馈泄漏给 executor。
"""

from __future__ import annotations

from agent_stack.flow.holdout_digest import holdout_sha256  # noqa: F401  (兼容重导出)

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from agent_stack.store.jsonio import atomic_json, read_json

FINAL_VERIFY_JSON = "final_verify.json"
FINAL_VERIFY_SCHEMA = "final_verify_v1"

#: 任务书类型中"必须有可执行判据"的构建类；零判据时 pass 通道堵死。
BUILD_TASK_TYPES = {"code_change", "build_tool", "automation", "ops"}
_BUILD_SPEC_KINDS = {"build", "code", "implement", "fix", "tool"}

_RC_RE = re.compile(r"rc=(-?\d+)")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _active_units(topics, topic: str) -> list:
    try:
        from agent_stack.store.quad import QuadStore
        units = QuadStore(topics, topic).list()
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不出=收集不到判据，按零判据 fail-closed 上报）
        return []
    return [u for u in units
            if u.control_state != "retired" and not str(u.superseded_by or "")]


def _task_changed_files(tdir: Path, unit_id: str, task_id: str) -> list[str]:
    """从 task_runs.json 取某任务真实改动清单（读不到返回空）。"""
    data = read_json(tdir / "nodes" / unit_id / "task_runs.json", {})
    tasks = data.get("tasks") if isinstance(data, dict) else None
    row = tasks.get(task_id) if isinstance(tasks, dict) else None
    if not isinstance(row, dict):
        return []
    return [str(x) for x in (row.get("changed_files") or []) if str(x).strip()]


def collect_verify_commands(topics, topic: str) -> list[dict]:
    """全树 executor verify_commands + holdout，去重带归属。

    返回 [{command, unit, task, source}]，source=plan|holdout；
    同命令多处声明只跑一次，归属取首个（units 列全）。
    holdout 行额外带 ``holdout_index``（原始 holdout 命令序号）：holdout
    与 plan 命令重复时该命令保留 plan 归属（可见判据不由 holdout 仲裁，
    也不因失败误删）；其余 holdout 行的序号必须按原始列表对齐，不能按
    去重后的行序重编号，否则仲裁会删错命令。
    plan 行若引用了被同任务修改的测试/判据文件，带 ``judgment_edited``
    路径（供 F1 复验摘要提示判据独立性存疑；不自动判失败）。
    """
    from agent_stack.core.workspace_paths import verify_edits_own_tests
    tdir = topics.dir(topic)
    out: list[dict] = []
    by_command: dict[str, dict] = {}

    def add(command: str, unit: str, task: str, source: str,
            holdout_index: int | None = None) -> None:
        cmd = str(command or "").strip()
        if not cmd:
            return
        row = by_command.get(cmd)
        if row is not None:
            if unit and unit not in row["units"]:
                row["units"].append(unit)
            return
        row = {"command": cmd, "unit": unit, "task": task,
               "source": source, "units": [unit] if unit else []}
        if holdout_index is not None:
            row["holdout_index"] = int(holdout_index)
        by_command[cmd] = row
        out.append(row)

    for unit in _active_units(topics, topic):
        if str(unit.phase or "") == "FAILED":
            continue  # 失败分支判据已记 partial 未满足清单，不重复否决降级交付
        plan_path = tdir / "nodes" / unit.unit_id / "phase1_plan.json"
        if not plan_path.is_file():
            continue
        plan = read_json(plan_path, {}, errors="replace")
        if not isinstance(plan, dict):
            continue
        tasks = plan.get("tasks")
        if not isinstance(tasks, list):
            continue
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if str(task.get("kind") or "") != "executor":
                continue
            tid = str(task.get("id") or "")
            changed = _task_changed_files(tdir, unit.unit_id, tid)
            for cmd in task.get("verify_commands") or []:
                add(cmd, unit.unit_id, tid, "plan")
                row = by_command.get(str(cmd or "").strip())
                if row is not None and changed:
                    hits = verify_edits_own_tests([cmd], changed)
                    if hits:
                        row["judgment_edited"] = sorted(set(
                            (row.get("judgment_edited") or []) + hits))

    from agent_stack.flow import task_brief as TB
    holdout = TB.load_holdout(topics, topic)
    for idx, cmd in enumerate(holdout.get("commands") or []):
        add(cmd, "", "holdout", "holdout", holdout_index=idx)
    return out


def build_like(topics, topic: str, brief: dict | None = None) -> bool:
    """构建类树判定：任务书类型或任一 Unit spec.kind 表明在造东西。

    构建类零判据 = 没有任何可执行验收，F1 pass 必须堵死；
    调研/文档类靠 rubric，不在此列。
    """
    if brief is None:
        from agent_stack.flow import task_brief as TB
        brief = TB.load_brief(topics, topic)
    if str((brief or {}).get("task_type") or "") in BUILD_TASK_TYPES:
        return True
    for unit in _active_units(topics, topic):
        kind = str((unit.spec or {}).get("kind") or "").strip().lower()
        if kind in _BUILD_SPEC_KINDS:
            return True
    return False


def _safe_rel(rel: str) -> str | None:
    raw = str(rel or "").strip()
    if not raw or "\\" in raw or "\x00" in raw or raw.startswith("/"):
        return None
    if re.match(r"^[A-Za-z]:", raw):
        return None
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return raw


def _load_unit_manifest(agg: Path):
    """优先读 evidence.json 的 manifest，缺失/非列表时回退 manifest.json.files。"""
    evidence = read_json(agg / "evidence.json", {}, errors="replace")
    manifest = evidence.get("manifest") if isinstance(evidence, dict) else None
    if isinstance(manifest, list):
        return manifest
    man = read_json(agg / "manifest.json", {}, errors="replace")
    files = man.get("files") if isinstance(man, dict) else None
    return files if isinstance(files, list) else None


def _overlay_one_row(row, agg: Path, snapshot: Path) -> bool:
    """叠加单个 manifest 行；非法路径/越界/链接/IO 失败一律跳过（返回 False）。"""
    if not isinstance(row, dict):
        return False
    rel = _safe_rel(str(row.get("path") or ""))
    src_rel = _safe_rel(str(row.get("snapshot") or row.get("path") or ""))
    if not rel or not src_rel:
        return False
    src = agg / src_rel
    try:
        src_root = agg.resolve()
        snap_root = snapshot.resolve()
        if src.is_symlink() or not src.is_file():
            return False
        if not src.resolve().is_relative_to(src_root):
            return False
        dst = snapshot / rel
        if dst.is_symlink() or not snap_root.is_dir():
            return False
        # 逐段拒绝符号链接父目录：否则快照里既有链接会被 copyfile
        # 跟随写到快照外；Windows 反斜杠路径也已在 _safe_rel 拒绝。
        cur = snapshot
        for part in Path(rel).parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise OSError(f"父目录是链接：{part}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.parent.resolve().is_relative_to(snap_root):
            return False
        if dst.is_symlink():
            return False
        shutil.copyfile(src, dst)
        return True
    except OSError:  # noqa: swallow（单个产物叠加失败不阻断复验，manifest sha 检查另行把关）
        return False


def _overlay_artifacts(topics, topic: str, snapshot: Path) -> int:
    """把各 Unit 聚合 manifest 的交付产物叠加进快照（交付形态）。

    只叠加 manifest 声明且 sha 形状合法的相对路径；越界/符号链接跳过。
    返回叠加文件数。
    """
    tdir = topics.dir(topic)
    copied = 0
    for unit in _active_units(topics, topic):
        agg = tdir / "nodes" / unit.unit_id / "phase3_aggregated"
        manifest = _load_unit_manifest(agg)
        if manifest is None:
            continue
        for row in manifest[:200]:
            if _overlay_one_row(row, agg, snapshot):
                copied += 1
    return copied


def _copy_snapshot(topics, ws: Path, why: str) -> tuple[Path | None, bool, str, bool]:
    """降级快照：复制工作区（除 .git）到 topic 私有临时目录。

    不直接在共享工作区跑：verify 命令可能写文件，污染主线；
    复制后叠加聚合产物，口径与干净快照一致，只是含未提交残留，
    故 degraded=True 如实标注。
    """
    if not ws.is_dir():
        return None, True, why + "；工作区不存在", False
    snap = Path(tempfile.mkdtemp(prefix=".final-verify-",
                                  dir=str(ws.parent)))
    try:
        # symlinks=True：不 dereference 链接。否则工作区里的 symlink（venv/
        # node_modules/系统字体等）会被跟随复制目标内容，既可能触发 SIP 等
        # 读取 EPERM 让整份快照失败，也会把链接目标悄悄复制进快照。
        shutil.copytree(ws, snap, dirs_exist_ok=True, symlinks=True,
                        ignore=shutil.ignore_patterns(
                            ".git", "__pycache__", "*.pyc"))
    except OSError as exc:
        shutil.rmtree(snap, ignore_errors=True)
        return None, True, f"{why}；复制快照失败：{type(exc).__name__}", False
    return snap, True, why + "，复制工作区快照（降级）", True


def _overlay_tree(src: Path, dst: Path) -> None:
    """把工作区形态叠加到已存在的快照目录（保留 symlink 形态）。

    不能直接用 ``shutil.copytree(dirs_exist_ok=True, symlinks=True)``：
    目标 worktree 已 checkout 了同名 symlink/文件时，copytree 对已存在的
    链接执行 os.symlink 会抛 FileExistsError（shutil.Error），整次干净快照
    叠加失败降级。这里逐项先移除目标再以 symlink/copy 写入，覆盖已存在条目。
    """
    dst.mkdir(parents=True, exist_ok=True)
    with os.scandir(src) as it:
        entries = list(it)
    for entry in entries:
        if entry.name in {".git", "__pycache__"}:
            continue
        target = dst / entry.name
        if entry.is_symlink():
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            os.symlink(os.readlink(entry.path), target)
        elif entry.is_dir(follow_symlinks=False):
            if target.is_symlink():
                target.unlink()
            elif target.exists() and not target.is_dir():
                target.unlink()
            _overlay_tree(Path(entry.path), target)
        elif entry.is_file(follow_symlinks=False):
            if entry.name.endswith(".pyc"):
                continue
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            shutil.copy2(entry.path, target)


def _make_snapshot(topics, topic: str) -> tuple[Path | None, bool, str, bool]:
    """干净快照目录；返回 (path, degraded, detail, owned)。

    优先 git worktree detach HEAD；失败/非 git 回落复制快照
    （degraded=True，如实标注，不冒充干净快照）。
    owned=True 的目录由调用方经 _drop_snapshot 清理。
    """
    from agent_stack.flow import workspace as WS
    ws = WS.topic_workspace(topic)
    if not (ws / ".git").exists():
        return _copy_snapshot(topics, ws, "工作区非 git")
    from agent_stack.ports import exec as PEXEC
    head = PEXEC.run(["git", "rev-parse", "-q", "--verify", "HEAD"],
                     cwd=str(ws), capture_output=True, text=True)
    if head.returncode != 0 or not (head.stdout or "").strip():
        return _copy_snapshot(topics, ws, "工作区 HEAD 未出生")
    base = topics.dir(topic)
    base.mkdir(parents=True, exist_ok=True)
    snap = Path(tempfile.mkdtemp(prefix=".final-verify-", dir=str(base)))
    snap.rmdir()  # git worktree add 要求目标不存在
    r = PEXEC.run(["git", "worktree", "add", "-q", "--detach", str(snap), "HEAD"],
                  cwd=str(ws), capture_output=True, text=True)
    if r.returncode != 0 or not snap.is_dir():
        shutil.rmtree(snap, ignore_errors=True)
        detail = ((r.stderr or "") + (r.stdout or "")).strip()[:160]
        return _copy_snapshot(topics, ws, f"worktree 快照失败：{detail}")
    # 叠加工作区当前形态（未提交交付产物）：交付形态 = HEAD + 工作区
    # 变更，只跑 HEAD 会让 verify 找不到 executor 刚交付未提交的文件，
    # 把快照口径错误误判为产物失败。快照仍隔离：verify 的写入不污染
    # 共享工作区；已删除的跟踪文件同步删除。
    try:
        _overlay_tree(ws, snap)
        deleted = PEXEC.run(["git", "ls-files", "--deleted", "-z"],
                            cwd=str(ws), capture_output=True, text=True)
        for rel in (deleted.stdout or "").split("\0"):
            rel = _safe_rel(rel)
            if rel:
                (snap / rel).unlink(missing_ok=True)
    except OSError as exc:  # noqa: swallow（叠加失败回落复制快照并标 degraded）
        PEXEC.run(["git", "worktree", "remove", "--force", str(snap)],
                  cwd=str(ws), capture_output=True)
        shutil.rmtree(snap, ignore_errors=True)
        return _copy_snapshot(topics, ws, f"工作区叠加失败：{type(exc).__name__}")
    return snap, False, f"git worktree detach {(head.stdout or '').strip()[:12]} + 工作区形态", True


def _drop_snapshot(topics, topic: str, snap: Path | None,
                   degraded: bool, owned: bool) -> None:
    if snap is None or not owned:
        return
    if not degraded:
        from agent_stack.flow import workspace as WS
        from agent_stack.ports import exec as PEXEC
        ws = WS.topic_workspace(topic)
        PEXEC.run(["git", "worktree", "remove", "--force", str(snap)],
                  cwd=str(ws), capture_output=True)
        PEXEC.run(["git", "worktree", "prune"], cwd=str(ws),
                  capture_output=True)
    shutil.rmtree(snap, ignore_errors=True)


def _final_verify_base(topic: str, root_id: str, is_build: bool,
                       holdout: dict, commands: list) -> dict:
    return {
        "schema": FINAL_VERIFY_SCHEMA,
        "topic": topic,
        "root_id": root_id,
        "generated_at": _now(),
        "build_like": is_build,
        "holdout_count": len(holdout.get("commands") or []),
        "holdout_sha256": str(holdout.get("sha256") or ""),
        "holdout_source": str(holdout.get("source") or ""),
        "holdout_degraded": bool(holdout.get("degraded")),
        "holdout_reason": str(holdout.get("reason") or ""),
        "holdout_quality": holdout.get("quality") or {},
        "holdout_quality_degraded": bool(
            holdout.get("quality_degraded")),
        "commands": [],
        "evaluated": False,
        "ok": False,
        "degraded": False,
        "censored": False,
        "env_failure": False,
        "detail": "",
    }


def _run_verify_command(cmd: dict, snap, WS, timeout: int) -> dict:
    row = {**_public_row(cmd), "rc": None, "ok": False,
           "env_failure": False, "censored": False,
           "duration_s": 0.0, "detail": ""}
    t0 = time.monotonic()
    ok, detail = WS.verify({"verify_commands": [cmd["command"]]},
                           snap, timeout=timeout)
    row["duration_s"] = round(time.monotonic() - t0, 3)
    env = str(detail).endswith("||VERIFY_ENV")
    body = str(detail)[:-len("||VERIFY_ENV")] if env else str(detail)
    m = _RC_RE.search(body)
    row["rc"] = int(m.group(1)) if m else (0 if ok else None)
    row["env_failure"] = env
    row["censored"] = (not ok and not env
                       and "TimeoutExpired" in body)
    row["ok"] = bool(ok) and not env
    # holdout 原文不进落盘 detail（detail 含命令前 60 字）。
    row["detail"] = ("" if cmd["source"] == "holdout"
                     else body[:240])
    return row


def _final_verify_detail(result: dict, rows: list, degraded: bool) -> None:
    failed = [r for r in rows if not r["ok"] and not r["env_failure"]
              and not r["censored"]]
    env_rows = [r for r in rows if r["env_failure"]]
    if result["ok"]:
        result["detail"] = f"{len(rows)} 条判据干净快照复验全过"
    elif failed:
        result["detail"] = f"{len(failed)}/{len(rows)} 条判据复验未过"
    elif env_rows:
        result["detail"] = f"{len(env_rows)} 条判据环境不可执行（infra）"
    elif result["censored"]:
        result["detail"] = "复验超时被截断（censored，不标 pass）"
    if degraded:
        result["detail"] += "；快照降级（非干净 worktree）"
    if result.get("holdout_quality_degraded"):
        reasons = ",".join((result.get("holdout_quality") or {}).get(
            "weak_reasons") or [])
        result["detail"] += f"；holdout 判据弱（{reasons}，质量降级标注）"


def run_final_verify(topics, topic: str, *, root_id: str = "",
                     per_command_timeout_s: int | None = None,
                     total_timeout_s: float | None = None) -> dict:
    """跑 F1 干净快照复验并落 final_verify.json。控制面确定性执行。"""
    from agent_stack.flow import task_brief as TB
    from agent_stack.flow import workspace as WS

    commands = collect_verify_commands(topics, topic)
    holdout = TB.load_holdout(topics, topic)
    brief = TB.load_brief(topics, topic)
    is_build = build_like(topics, topic, brief)
    per_timeout = int(per_command_timeout_s
                      or WS.topic_verify_timeout(topics, topic))
    per_timeout = max(1, per_timeout)
    total_budget = float(total_timeout_s
                         if total_timeout_s is not None
                         else per_timeout * max(1, len(commands)))
    result = _final_verify_base(topic, root_id, is_build, holdout, commands)
    if not commands:
        result["detail"] = ("构建类树零 verify/holdout 判据（判不了，不放行）"
                            if is_build else "无 verify/holdout 判据（rubric 类）")
        _save(topics, topic, result)
        return result

    snap, degraded, snap_detail, snap_owned = _make_snapshot(topics, topic)
    result["degraded"] = degraded
    result["snapshot"] = snap_detail
    rows: list[dict] = []
    started = time.monotonic()
    try:
        if snap is None:
            result["env_failure"] = True
            result["detail"] = "工作区不存在，无法复验（环境问题）"
            result["commands"] = [
                {**_public_row(c), "rc": None, "ok": False,
                 "env_failure": True, "censored": False, "duration_s": 0.0,
                 "detail": "workspace missing"} for c in commands]
            _save(topics, topic, result)
            return result
        overlaid = _overlay_artifacts(topics, topic, snap)
        result["overlaid_artifacts"] = overlaid
        for cmd in commands:
            elapsed = time.monotonic() - started
            remaining = total_budget - elapsed
            if remaining <= 0:
                rows.append({
                    **_public_row(cmd), "rc": None, "ok": False,
                    "env_failure": False, "censored": True,
                    "duration_s": 0.0,
                    "detail": "总超时预算耗尽，未执行（censored，不标 pass）"})
                continue
            timeout = max(1, int(min(per_timeout, remaining)))
            rows.append(_run_verify_command(cmd, snap, WS, timeout))
    finally:
        _drop_snapshot(topics, topic, snap, degraded, snap_owned)

    result["commands"] = rows
    result["evaluated"] = any(not r["censored"] for r in rows)
    result["censored"] = any(r["censored"] for r in rows)
    result["env_failure"] = any(r["env_failure"] for r in rows)
    result["ok"] = bool(rows) and all(r["ok"] for r in rows)
    _final_verify_detail(result, rows, degraded)
    _save(topics, topic, result)
    return result

def _public_row(cmd: dict) -> dict:
    """落盘行：holdout 只留来源/归属/原始序号，不留命令原文。"""
    row = {
        "command": "" if cmd.get("source") == "holdout" else cmd.get("command", ""),
        "unit": cmd.get("unit", ""),
        "units": list(cmd.get("units") or []),
        "task": cmd.get("task", ""),
        "source": cmd.get("source", "plan"),
    }
    idx = cmd.get("holdout_index")
    if isinstance(idx, int) and not isinstance(idx, bool):
        row["holdout_index"] = idx
    edited = sorted({str(x) for x in (cmd.get("judgment_edited") or [])
                     if str(x).strip()})
    if edited:
        row["judgment_edited"] = edited
    return row


def _save(topics, topic: str, result: dict) -> None:
    target = topics.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / FINAL_VERIFY_JSON, result, indent=2, sort_keys=True,
                trailing_newline=True)


def record_env_failure(topics, topic: str, *, root_id: str = "",
                       detail: str = "") -> dict:
    """复验执行本身异常时落盘显式 env_failure 记录。

    必须覆盖旧 final_verify.json：否则评分卡/RESULT/manifest 会继续沿用
    上一次成功或失败的复验结果，与本次 F1 看到的 infra 结论矛盾。
    """
    from agent_stack.flow import task_brief as TB
    holdout = TB.load_holdout(topics, topic)
    brief = TB.load_brief(topics, topic)
    result: dict = {
        "schema": FINAL_VERIFY_SCHEMA,
        "topic": topic,
        "root_id": root_id,
        "generated_at": _now(),
        "build_like": build_like(topics, topic, brief),
        "holdout_count": len(holdout.get("commands") or []),
        "holdout_sha256": str(holdout.get("sha256") or ""),
        "holdout_source": str(holdout.get("source") or ""),
        "holdout_degraded": bool(holdout.get("degraded")),
        "holdout_reason": str(holdout.get("reason") or ""),
        "holdout_quality": holdout.get("quality") or {},
        "holdout_quality_degraded": bool(holdout.get("quality_degraded")),
        "commands": [],
        "evaluated": False,
        "ok": False,
        "degraded": False,
        "censored": False,
        "env_failure": True,
        "detail": str(detail or "复验执行异常")[:240],
    }
    _save(topics, topic, result)
    return result


def load_final_verify(topics, topic: str) -> dict:
    path = topics.dir(topic) / FINAL_VERIFY_JSON
    if not path.is_file():
        return {}
    try:
        data = read_json(path, None, errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（复验记录读不出=没有有效记录）
        return {}
    if not isinstance(data, dict) or data.get("schema") != FINAL_VERIFY_SCHEMA:
        return {}
    return data


def failures(result: dict) -> list[dict]:
    """产物失败行（非 env、非 censored），供定向返工 issues。"""
    return [r for r in (result.get("commands") or [])
            if isinstance(r, dict) and not r.get("ok")
            and not r.get("env_failure") and not r.get("censored")]


def _passed_count(rows) -> int:
    """统计显式通过的命令行数。"""
    return sum(1 for r in rows if r.get("ok"))


def _summary_suffix(result: dict) -> str:
    """头部括号内的附加披露：holdout 摘要/快照降级/holdout 生成降级。"""
    suffix = ""
    if result.get("holdout_sha256"):
        suffix += f" sha256={str(result.get('holdout_sha256'))[:12]}…"
    if result.get("degraded"):
        suffix += "，快照降级"
    if result.get("holdout_degraded"):
        suffix += "，holdout 生成降级（无隐藏判据）"
    return suffix


def _command_mark(r: dict) -> str:
    """单行状态标记：通过/环境失败/截断/普通失败。"""
    if r.get("ok"):
        return "✓"
    if r.get("env_failure"):
        return "环境"
    if r.get("censored"):
        return "截断"
    return "✗"


def _command_label(r: dict) -> str:
    """命令展示标签：holdout 只给隔离说明，其余截断命令原文。"""
    if r.get("source") == "holdout":
        return "holdout 判据（原文隔离）"
    return str(r.get("command") or "")[:80]


def _format_command_row(r) -> str | None:
    """格式化一条命令行；非 dict 行返回 None 跳过。"""
    if not isinstance(r, dict):
        return None
    line = (f"- [{_command_mark(r)}] unit={r.get('unit') or '-'} "
            f"{_command_label(r)}")
    if r.get("rc") is not None:
        line += f" rc={r.get('rc')}"
    edited = [str(x) for x in (r.get("judgment_edited") or []) if str(x).strip()]
    if edited:
        line += ("；注意：判据/测试文件被同任务修改（"
                 + "、".join(edited[:3]) + "），独立性存疑")
    return line


def prompt_text(result: dict) -> str:
    """给 F1 材料的复验摘要（holdout 不露原文）。"""
    if not isinstance(result, dict) or not result:
        return "干净快照复验：未执行"
    rows = result.get("commands") or []
    edited_rows = sum(
        1 for r in rows if isinstance(r, dict) and r.get("judgment_edited"))
    lines = [
        f"干净快照复验：{'全过' if result.get('ok') else '未全过'}"
        f"（{_passed_count(rows)}/{len(rows)} 条，"
        f"holdout {result.get('holdout_count') or 0} 条"
        + _summary_suffix(result)
        + (f"，判据被同任务修改 {edited_rows} 条" if edited_rows else "")
        + "）——控制面确定性重跑，任一产物失败不得 accept。"
    ]
    for r in rows[:12]:
        line = _format_command_row(r)
        if line is not None:
            lines.append(line)
    return "\n".join(lines)




__all__ = [
    "FINAL_VERIFY_JSON", "FINAL_VERIFY_SCHEMA", "BUILD_TASK_TYPES",
    "collect_verify_commands", "build_like", "run_final_verify",
    "load_final_verify", "failures", "prompt_text", "holdout_sha256",
]
