"""Import verified child deliveries through a durable parent-owned staging transaction."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path

from agent_stack.contracts import WorkstreamResult
from agent_stack.contracts.delivery import DeliveryEnvelope, validate_envelope
from agent_stack.flow import unit_acceptance as ACCEPTANCE
from agent_stack.flow import workspace as WS
from agent_stack.flow.blackboard import Blackboard
from agent_stack.ports import clock as CLOCK
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import exec as EXEC
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.ports.state import JsonState, fsync_dir
from agent_stack.runtime import sandbox as SANDBOX
from agent_stack.core import sandbox_policy as SPOLICY


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _relative(rel: str) -> str:
    if not isinstance(rel, str) or not rel or "\\" in rel or ":" in rel \
            or any(c in rel for c in "*?[]\x00\n\r") \
            or any(p in ("", ".", "..") or p.lower() == ".git"
                   for p in rel.split("/")):
        raise ValueError(f"unsafe_export_path:{rel!r}")
    return rel


def _path(root: Path, rel: str) -> Path:
    target = root / _relative(rel)
    # Reject links in every component, including the workspace mount point.
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        raise ValueError(f"export_symlink:{rel}")
    current = root
    for part in Path(rel).parts:
        current /= part
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            raise ValueError(f"export_symlink:{rel}")
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"export_path_escape:{rel}")
    return target


def _fd_real_path(fd: int) -> str:
    """返回已打开句柄的最终路径；不能用会随父目录替换而失效的路径字符串。"""
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFinalPathNameByHandleW.argtypes = [
            wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        buf = ctypes.create_unicode_buffer(32768)
        handle = msvcrt.get_osfhandle(fd)
        size = kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
        if not size or size >= len(buf):
            raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW failed")
        path = buf[:size]
        if path.startswith("\\\\?\\UNC\\"):
            path = "\\\\" + path[8:]
        elif path.startswith("\\\\?\\"):
            path = path[4:]
        return path
    if sys.platform == "darwin":
        # Python 3.12 的 fcntl.fcntl 接受 bytes（上限 1024 字节，macOS
        # PATH_MAX=1024）并返回内核填充后的缓冲区；bytearray 要到 3.14
        # 才支持，不能直接用。
        import fcntl
        buf = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return buf.split(b"\x00", 1)[0].decode("utf-8", "surrogateescape")
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError as exc:
        raise ValueError("export_fd_realpath_unavailable") from exc


def _same_real_path(actual: str, expected: Path) -> bool:
    # macOS/Windows 文件系统默认大小写不敏感，fd 返回的真实路径大小写
    # 可能与期望不同（REPORT.md 与 report.md 是同一个文件）；用 samefile
    # 按 inode 判定，父目录被替换成另一个文件时 inode 不同仍会判否。
    try:
        return os.path.samefile(actual, str(expected))
    except OSError:  # noqa: swallow（samefile 失败=退回下面的大小写口径字符串比较）
        pass
    if os.name == "nt":
        return os.path.normcase(os.path.normpath(actual)) \
            == os.path.normcase(os.path.normpath(str(expected)))
    return os.path.normpath(actual) == os.path.normpath(str(expected))


def _read(root: Path, rel: str) -> bytes:
    # 先固定受信根的真实位置，再做逐段检查；即使检查后某父目录被换成
    # junction，打开句柄的最终路径也必须仍位于这个根的相对位置。
    root_real = root.resolve(strict=True)
    target = _path(root, rel)
    expected = root_real / Path(rel)
    fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError(f"export_not_regular_or_hardlink:{rel}")
        actual = _fd_real_path(stream.fileno())
        if not _same_real_path(actual, expected):
            raise ValueError(f"export_parent_replaced:{rel}")
        data = stream.read()
        after = os.fstat(stream.fileno())
    # 末路径已由 _path 拒绝符号链接；这里用 follow_symlinks=False 再问一次。
    now = os.stat(target, follow_symlinks=False)

    def signature(s):
        base = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_nlink)
        # Windows 的 ctime 在杀毒/索引器读文件时会被刷新；Linux 保留 ctime
        # 作为“读的过程中被替换/改元数据”的额外证据。
        return base if os.name == "nt" else base + (s.st_ctime_ns,)

    if signature(before) != signature(after) or signature(after) != signature(now):
        raise ValueError(f"export_changed_while_reading:{rel}")
    return data


def _check_files(root: Path, files: list[dict]) -> None:
    for item in files:
        data = _read(root, item["path"])
        if hashlib.sha256(data).hexdigest() != item["sha256"] \
                or len(data) != item["bytes"]:
            raise ValueError(f"export_sha_mismatch:{item['path']}")


def _check_destinations(parent: Path, paths: list[str]) -> None:
    for rel in paths:
        if _path(parent, rel).exists():
            _read(parent, rel)


def _git(root: Path, *args: str) -> str:
    result = GITCMD.run(list(args), cwd=str(root), capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"aggregation_git_failed:{args}:{result.stderr}")
    return result.stdout.strip()


def _check_commit(stage: Path, files: list[dict], base: str) -> None:
    introduced = set(_git(stage, "diff", "--name-only", base, "HEAD").splitlines())
    if introduced - {f["path"] for f in files} or WS.changed_files(stage):
        raise ValueError("staging_commit_write_set_escape")
    for item in files:
        rel = item["path"]
        entry = _git(stage, "ls-tree", "HEAD", "--", rel).split()
        if not entry:
            raise ValueError(f"staging_commit_file_missing:{rel}")
        mode = entry[0]
        blob = _git(stage, "rev-parse", f"HEAD:{rel}")
        actual = _git(stage, "hash-object", "--no-filters", "--", rel)
        if mode not in ("100644", "100755") or blob != actual:
            raise ValueError(f"staging_commit_bytes_mismatch:{rel}")


def _save(state: JsonState, record: dict) -> None:
    if not state.write("transaction.json", record):
        raise OSError("aggregation_journal_not_durable")


def _find_declared_unit(plan: dict, uid: str) -> dict:
    """定位唯一且身份匹配的 topic 子 Unit 声明。"""
    units = plan.get("units", [])
    if not isinstance(units, list):
        raise ValueError("child_export_units_not_list")
    matches = [u for u in units
               if isinstance(u, dict) and u.get("unit_id") == uid]
    if len(matches) != 1 or not isinstance(matches[0], dict):
        raise ValueError("child_export_declaration_missing_or_ambiguous")
    spec = matches[0]
    if spec.get("unit_kind", "topic") != "topic" \
            or spec.get("unit_id", uid) != uid:
        raise ValueError("child_export_declaration_identity_mismatch")
    return spec


def _validated_write_paths(spec: dict) -> list[str]:
    """写集必须非空、可相对化且无重复。"""
    paths = spec.get("write_set")
    if not isinstance(paths, list) or not paths:
        raise ValueError("child_export_write_set_missing")
    paths = [_relative(p) for p in paths]
    if len(paths) != len(set(paths)):
        raise ValueError("child_export_duplicate_path")
    return paths


def _acceptance_commands(spec: dict) -> list[str]:
    """acceptance 归一为命令字符串列表；字符串会包成单元素列表。"""
    acceptance = spec.get("acceptance")
    if isinstance(acceptance, str):
        acceptance = [acceptance]
    if not isinstance(acceptance, list) or not acceptance:
        raise ValueError("child_export_acceptance_missing")
    commands = []
    for item in acceptance:
        cmd = item.get("cmd") if isinstance(item, dict) else item
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError("child_export_acceptance_invalid")
        commands.append(cmd.strip())
    return commands


def _spec(plan: dict, uid: str) -> tuple[dict, list[str], list[str]]:
    spec = _find_declared_unit(plan, uid)
    paths = _validated_write_paths(spec)
    commands = _acceptance_commands(spec)
    return spec, paths, commands


def _child_context(ctx, uid: str):
    matches = []
    for name in ctx.store.load(ctx.unit).children:
        if ctx.store.exists(name):
            child = ctx.store.load(name)
            if child.unit_id == uid:
                matches.append(child)
    if len(matches) != 1 or matches[0].parent != ctx.unit:
        raise ValueError("child_topic_missing_or_ambiguous")
    child = matches[0]
    if child.phase != "closed" or child.terminal_outcome != "succeeded":
        raise ValueError(f"child_not_closed_succeeded:{child.name}:{child.phase}"
                         f":{child.terminal_outcome}")
    return replace(ctx, unit=child.name, bb=Blackboard(ctx.store.dir(child.name)),
                   depth=int(child.depth or 0))


def _view(ctx) -> dict:
    runtime = ctx.store.load(ctx.unit).to_dict()
    snapshot, failures = ACCEPTANCE.problems(ctx)
    gates = JsonState(ctx.store.dir(ctx.unit)).read(ACCEPTANCE.RECORD, {})
    if failures or not isinstance(gates, dict) or any(not isinstance(gates.get(g), dict)
                       or gates[g].get("failures") for g in ACCEPTANCE.GATES):
        raise ValueError("child_acceptance_failed:" + json.dumps(failures, ensure_ascii=False))
    if runtime != ctx.store.load(ctx.unit).to_dict():
        raise ValueError("child_runtime_changed")
    return {"runtime": runtime, "snapshot": snapshot, "gates": gates}


def _exports(ctx, view: dict, paths: list[str]) -> tuple[list[dict], list[dict]]:
    manifests, exports = [], {}
    for uid in view["snapshot"]["accepted"]:
        env = ctx.bb.read_delivery(uid)
        bad = validate_envelope(env)
        if bad:
            raise ValueError("child_delivery_invalid:" + ";".join(bad))
        manifests.append(env)
        for item in env["files"]:
            rel = _relative(item["path"])
            if rel in exports and exports[rel]["sha256"] != item["sha256"]:
                raise ValueError(f"child_export_ambiguous:{rel}")
            exports[rel] = item
    files = []
    for rel in paths:
        if rel not in exports:
            raise ValueError(f"child_export_not_in_verified_manifest:{rel}")
        data = _read(WS.topic_workspace(ctx.unit), rel)
        item = exports[rel]
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(f"child_export_sha_mismatch:{rel}")
        files.append({"path": rel, "sha256": item["sha256"],
                      "bytes": len(data), "role": item["role"]})
    return files, manifests


def _unchanged(ctx, child_ctx, view: dict, roster: list, plan_pin: str) -> None:
    if _view(child_ctx) != view:
        raise ValueError("child_evidence_or_runtime_changed")
    if ctx.store.roster_join_set(ctx.unit) != roster:
        raise ValueError("parent_roster_changed")
    disk_plan = json.loads((ctx.store.dir(ctx.unit) / "unit_plan.json").read_text("utf-8"))
    if _hash(disk_plan) != plan_pin:
        raise ValueError("parent_plan_changed")


def _accept(ctx, stage: Path, commands: list[str], state: JsonState,
            record: dict, check) -> list[dict]:
    enabled, required, sandbox_reason = SPOLICY.decision()
    if required:
        if os.environ.get(SANDBOX.SANDBOXED_ENV):
            raise RuntimeError("parent_acceptance_requires_independent_sandbox")
        try:
            SANDBOX.require_quad_sandbox()
        except SANDBOX.SandboxUnavailable as exc:
            raise RuntimeError(
                "parent_acceptance_requires_independent_sandbox") from exc
    sandbox_note = (f"{SANDBOX.backend_name()} 已隔离" if enabled
                    else f"未隔离（{sandbox_reason}）")
    evidence = []
    for cmd in commands:
        check()
        why = SANDBOX.refuse_reason(cmd)
        if why:
            raise ValueError("parent_acceptance_refused:" + why)
        if enabled:
            argv, sandbox_note = SANDBOX.wrap(
                cmd, stage, read_only_paths=(stage / ".git",))
        # Persist intent first. A crash in the command/receipt gap cannot safely
        # be retried: arbitrary acceptance commands are not necessarily idempotent.
        record.update(phase="accepting", evidence=evidence, command=cmd,
                      sandbox=sandbox_note)
        _save(state, record)
        start = time.monotonic()
        if enabled:
            result = EXEC.run(argv, cwd=str(stage), capture_output=True, text=True,
                              timeout=WS.topic_verify_timeout(ctx.store, ctx.unit),
                              env=SANDBOX.verify_env(), exact_env=True)
        else:
            result = EXEC.run(cmd, cwd=str(stage), capture_output=True, text=True,
                              timeout=WS.topic_verify_timeout(ctx.store, ctx.unit),
                              shell=True, env=SANDBOX.verify_env(),
                              exact_env=True)
        duration = time.monotonic() - start
        output = result.stdout + result.stderr
        row = {"cmd": cmd, "rc": result.returncode, "duration_s": duration,
               "output_sha256": hashlib.sha256(output.encode()).hexdigest()}
        evidence.append(row)
        record.update(evidence=evidence, output=output, sandbox=sandbox_note)
        _save(state, record)
        check()
        if result.returncode != 0 or result.timed_out:
            raise ValueError(f"parent_acceptance_failed:rc={result.returncode}:{cmd}")
    return evidence


def _import_check(ctx, child_ctx, view, roster: list, plan_pin: str,
                  files: list, stage: Path) -> None:
    _unchanged(ctx, child_ctx, view, roster, plan_pin)
    _check_files(WS.topic_workspace(child_ctx.unit), files)
    _check_files(stage, files)


def _import_copy_file(child_wt: Path, stage: Path, item: dict) -> None:
    rel = item["path"]
    data = _read(child_wt, rel)
    if hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError(f"child_export_sha_mismatch:{rel}")
    dest = _path(stage, rel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        _read(stage, rel)  # reject pre-existing hardlinks/devices
        dest.unlink()
    with dest.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_dir(dest.parent)


def _import_new_record(ctx, child_ctx, view, files: list, manifests: list,
                       commands: list, plan_pin: str, roster: list,
                       uid: str, key: str, contract: str, task: dict,
                       transaction: Path, tid: str, state: JsonState,
                       stage: Path, parent: Path, paths: list, check,
                       spec: dict) -> dict:
    record = None
    try:
        if stage.exists():
            raise ValueError("orphan_staging_preserved")
        parent.mkdir(parents=True, exist_ok=True)
        if parent.is_symlink() or (parent / ".git").is_symlink():
            raise ValueError("parent_workspace_symlink")
        if not (parent / ".git").exists() and any(parent.iterdir()):
            raise ValueError("parent_non_git_workspace_not_empty")
        if (parent / ".git").exists() and WS.changed_files(parent):
            raise ValueError("parent_workspace_dirty")
        _check_destinations(parent, paths)
        WS.ensure_git(parent)
        record = {"phase": "building", "key": key, "contract": contract,
                  "parent_head": _git(parent, "rev-parse", "HEAD"),
                  "stage": str(stage)}
        _save(state, record)
        WS.make_worktree(parent, ctx.unit, tid, base=transaction)
        child_wt = WS.topic_workspace(child_ctx.unit)
        for item in files:
            _import_copy_file(child_wt, stage, item)
        evidence = _accept(ctx, stage, commands, state, record, check)
        check()
        models = sorted({m.get("model") for m in manifests if m.get("model")})
        summary = (f"## 结论\n导入已验收子容器 {child_ctx.unit}，证据 pin "
                   + view["snapshot"]["pin"] + "\n\n## 变更\n"
                   + "\n".join(paths) + "\n\n## 验证\n"
                   + "\n".join(commands) + "\n\n## 限制\n仅导出父计划声明的文件。\n"
                   + "\n\n".join(m["summary"] for m in manifests))
        env = DeliveryEnvelope(
            unit_id=uid, unit_kind="topic", summary=summary, files=files,
            evidence=evidence, tests=commands, produced_at=CLOCK.now().isoformat(),
            model=models[0] if len(models) == 1 else "",
            notes=[{"child_topic": child_ctx.unit, "evidence_pin": view["snapshot"]["pin"],
                    "import_key": key, "producer_models": models}]).to_dict()
        result = WorkstreamResult(
            id=uid, part=spec.get("name") or child_ctx.unit, agent="assembler",
            state="succeeded", duration=sum(e["duration_s"] for e in evidence),
            files=paths, model=env["model"], note=summary + "\n\n"
            + WS.collect_changes(stage, paths)).to_dict()
        record.update(phase="verified", envelope=env, result=result)
        _save(state, record)
        return record
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        if record is not None and not isinstance(exc, OSError):
            record.update(phase="failed", failure=str(exc))
            _save(state, record)
        raise


def _import_finish(ctx, child_ctx, view, roster: list, plan_pin: str,
                   uid: str, key: str, contract: str, task: dict, parent: Path,
                   paths: list, files: list, state: JsonState, stage: Path,
                   check, record: dict) -> WorkstreamResult:
    if record["contract"] != contract:
        raise ValueError("import_replay_contract_changed")
    if record["phase"] in ("building", "accepting", "failed"):
        raise ValueError("import_interrupted_or_failed_staging_preserved")
    env = record["envelope"]
    if record["phase"] == "complete":
        _check_files(parent, files)
        if ctx.bb.read_delivery(uid) != env:
            raise ValueError("import_replay_delivery_changed")
        _unchanged(ctx, child_ctx, view, roster, plan_pin)
        return WorkstreamResult.from_dict(record["result"])
    check()
    # No allowance for journal/pycache files here: only exact declared files
    # may enter this branch, including changes committed by a command/hook.
    changed = set(WS.changed_files(stage))
    introduced = set(_git(stage, "diff", "--name-only", record["parent_head"],
                          "HEAD").splitlines())
    if (changed | introduced) - set(paths):
        raise ValueError("staging_write_set_escape")
    if record["phase"] == "verified":
        ok, detail = WS.commit_worktree(stage, task)
        if not ok:
            raise ValueError("staging_commit_failed:" + detail)
        check()
        if WS.changed_files(stage):
            raise ValueError("staging_changed_after_commit")
        record.update(phase="committed", commit=_git(stage, "rev-parse", "HEAD"))
        record["result"]["commit"] = record["commit"]
        _save(state, record)
    if record["phase"] not in ("committed", "merging"):
        raise ValueError("unknown_import_phase")
    if _git(stage, "rev-parse", "HEAD") != record["commit"]:
        raise ValueError("staging_commit_changed")
    _check_commit(stage, files, record["parent_head"])
    landed = GITCMD.run(["merge-base", "--is-ancestor", record["commit"], "HEAD"],
                      cwd=str(parent), capture_output=True, text=True)
    if landed.returncode not in (0, 1):
        raise ValueError("cannot_determine_import_merge")
    if landed.returncode == 1:
        if WS.changed_files(parent) or _git(parent, "rev-parse", "HEAD") != record["parent_head"]:
            raise ValueError("parent_workspace_changed_before_merge")
        check()
        _check_destinations(parent, paths)
        record["phase"] = "merging"
        _save(state, record)
        ok, detail = WS.merge(ctx.unit, task, parent)
        if not ok:
            raise ValueError("child_merge_failed:" + detail)
    _check_files(parent, files)
    _unchanged(ctx, child_ctx, view, roster, plan_pin)
    delivery_path = ctx.bb.root / "deliveries" / f"{uid}.json"
    if not delivery_path.exists() or ctx.bb.read_delivery(uid) != env:
        ctx.bb.write_delivery(env, base_dir=parent)
    _check_files(parent, files)
    _unchanged(ctx, child_ctx, view, roster, plan_pin)
    record["phase"] = "complete"
    _save(state, record)
    return WorkstreamResult.from_dict(record["result"])


def _import_one(ctx, plan: dict, roster: list, uid: str) -> WorkstreamResult:
    spec, paths, commands = _spec(plan, uid)
    child_ctx = _child_context(ctx, uid)
    view = _view(child_ctx)
    files, manifests = _exports(child_ctx, view, paths)
    plan_pin = _hash(plan)
    _unchanged(ctx, child_ctx, view, roster, plan_pin)
    key = _hash({"unit_id": uid, "pin": view["snapshot"]["pin"]})
    tid = "import-" + key[:32]
    transaction = ctx.store.dir(ctx.unit) / "aggregation" / key
    state = JsonState(transaction)
    stage = transaction / tid
    parent = WS.topic_workspace(ctx.unit)
    record_path = transaction / "transaction.json"
    record = json.loads(record_path.read_text("utf-8")) if record_path.exists() else None
    contract = _hash({"plan": plan, "files": files, "view": view})
    task = {"id": tid, "goal": f"import child {uid}", "write_set": paths}

    def check():
        _import_check(ctx, child_ctx, view, roster, plan_pin, files, stage)

    try:
        if record is None:
            record = _import_new_record(
                ctx, child_ctx, view, files, manifests, commands, plan_pin,
                roster, uid, key, contract, task, transaction, tid, state,
                stage, parent, paths, check, spec)
        return _import_finish(
            ctx, child_ctx, view, roster, plan_pin, uid, key, contract, task,
            parent, paths, files, state, stage, check, record)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        # Preserve the last recoverable phase on IO failure (e.g. publication
        # after merge). Validation failures are terminal for this evidence pin.
        if record is not None and not isinstance(exc, OSError):
            record.update(phase="failed", failure=str(exc))
            _save(state, record)
        raise


def import_children(ctx, plan: dict) -> tuple[list[WorkstreamResult], list[dict]]:
    """Return real child results and explicit blockers, never mutate child state.

    Only required, non-retired topic roster members participate. The caller must
    block assembly if failures is nonempty. No failed/uncertain stage is reset.
    """
    results, failures = [], []
    try:
        lock = ctx.store.dir(ctx.unit) / ".unit-aggregation.lock"
        with lock.open("a+") as stream:
            FILELOCK.lock(stream)
            try:
                roster = ctx.store.roster_join_set(ctx.unit)
                for entry in roster:
                    if entry["unit_kind"] != "topic":
                        continue
                    uid = entry["unit_id"]
                    try:
                        results.append(_import_one(ctx, plan, roster, uid))
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                        failures.append({"id": uid, "note": str(exc),
                                         "stage_root": str(ctx.store.dir(ctx.unit) / "aggregation")})
            finally:
                FILELOCK.unlock(stream)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        failures.append({"id": ctx.unit, "note": str(exc)})
    return results, failures
