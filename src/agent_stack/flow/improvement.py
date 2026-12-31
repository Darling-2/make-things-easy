"""持续改进 / 自主 RSI 循环：带标签的项目在一版交付后继续迭代提升。

目标：从一版 demo 逐步迭代到更成熟交付（例如小游戏 → 成熟项目），
而不是一版 `closed` 就结束。机制保持通用（不认识任何具体领域）：

- 项目级配置 `<project>/project.json`：标签、提升目标 `target`、最大版本数
  `max_iterations`、迭代账本 `iterations[]`；项目文件夹仍是
  `<topics>/<project>/`（与 `project_layout.py` 的可读 Unit 视图共用）。
- 启用标签（大小写不敏感）：`rsi` / `improve` / `continuous` /
  `持续优化` / `持续提升`；可配合 `--target "从可玩 demo 到 AAA 成熟项目"`
  与 `--max-iterations N`（达到上限自动停，等用户调高/关标签）。
- 触发：Topic 成功关闭并完成交付收口后，`on_topic_finalized` 为下一版建立
  **新 Topic**（`<project>-vN`），把上一版 workspace 复制成当前工作区基线
  （并提交 baseline commit），在目标里给出上一版交付包/报告路径与提升目标；
  也可由 `tick()` 扫描项目账本兜底补派。
- 版本隔离：每版有自己的 Topic/工作区与交付包；上一版包不被覆盖，项目
  文件夹的 `PROJECT.md`/`versions/vN/`/`units/` 记录全部版本与 Unit。
- 边界：循环只在成功关闭（CLOSED）后继续；FAILED 不自动再开新版本（交给
  既有失败重试/人工）；同一项目同一时刻只允许一个在飞版本；幂等键
  `rsi:<project>:v<n>` 防重启重复派发。目标是否"达到 AAA"不由程序伪判，
  以用户关标签/达到 `max_iterations` 为停机条件（可调高上限继续）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from agent_stack.contracts import Origin, TERMINAL_PHASES, TopicPhase
from agent_stack.flow import project_layout as PL
from agent_stack.flow.delivery_manifest import delivery_dir
from agent_stack.store.jsonio import atomic_json, read_json_object
from agent_stack.store.topic import TopicStore, now

PROJECT_FILE = PL.PROJECT_FILE
LINK_FILE = PL.LINK_FILE
TAGS_ENABLE = {"rsi", "improve", "continuous", "持续优化", "持续提升"}
DEFAULT_MAX_ITERATIONS = 5
DEFAULT_VERIFICATION_PLATEAU = 2
#: 迭代工作区基线复制时跳过的依赖/缓存目录（代码与产物保留）
_COPY_SKIP = {".git", "__pycache__", ".pytest_cache", ".mypy_cache",
              ".ruff_cache", "node_modules", "vendor", ".venv", "venv",
              "site-packages", ".cache"}
_MAX_COPY_FILES = 5000
_MAX_COPY_BYTES = 512 * 1024 * 1024


def _enable_tag(tags: list[str]) -> bool:
    return any(str(t).strip().lower() in TAGS_ENABLE for t in tags)


def _clean_tags(tags) -> list[str]:
    out: list[str] = []
    for t in tags or []:
        s = str(t).strip()
        if s and s not in out:
            out.append(s[:80])
    return out


def load_project(store: TopicStore, topic_or_project: str) -> dict:
    """读项目配置；没有则返回空 dict。支持传迭代 topic 或项目名。"""
    base = PL.project_of(store, topic_or_project)
    p = store.dir(base) / PROJECT_FILE
    d = read_json_object(p) or {}
    return d if isinstance(d, dict) else {}


def _save(store: TopicStore, project: str, data: dict) -> dict:
    pdir = store.dir(project)
    pdir.mkdir(parents=True, exist_ok=True)
    data = dict(data)
    data["schema"] = "project.v1"
    data["name"] = project
    data["updated_at"] = now()
    atomic_json(pdir / PROJECT_FILE, data, indent=2, sort_keys=True,
                trailing_newline=True)
    return data


def _topic_brief(store: TopicStore, topic: str) -> dict:
    try:
        return {
            "goal": str(store.load(topic).goal or ""),
            "phase": str(store.load(topic).phase or ""),
        }
    except Exception:  # noqa: BLE001 # noqa: swallow（topic 不存在按空）
        return {"goal": "", "phase": ""}


def configure_project(store: TopicStore, topic: str, *,
                      tags: list[str] | None = None,
                      target: str | None = None,
                      max_iterations: int | None = None,
                      enabled: bool | None = None,
                      log=None) -> dict:
    """给项目设置/更新持续改进标签与目标。返回最新项目配置。"""
    log = log or (lambda m: None)
    if not store.exists(topic):
        raise KeyError(f"topic 不存在：{topic}")
    base = PL.project_of(store, topic)
    data = load_project(store, base)
    if not data:
        info = _topic_brief(store, base)
        data = {
            "schema": "project.v1", "name": base, "goal": info["goal"],
            "tags": [], "target": "", "max_iterations": DEFAULT_MAX_ITERATIONS,
            "enabled": False, "iterations": [], "active_topic": "",
        }
    merged = _clean_tags([*(data.get("tags") or []), *(tags or [])])
    data["tags"] = merged
    if target is not None:
        data["target"] = str(target).strip()[:2000]
    if max_iterations is not None:
        try:
            data["max_iterations"] = max(1, min(200, int(max_iterations)))
        except (TypeError, ValueError):  # noqa: swallow（非法值保持原上限）
            pass
    if enabled is None:
        if tags is not None:
            enabled = _enable_tag(merged)
        else:
            enabled = bool(data.get("enabled"))
    data["enabled"] = bool(enabled)
    # 登记当前 topic（含历史迭代，按 topic 去重）
    _ensure_iteration(store, data, topic)
    data = _save(store, base, data)
    store.append_event(base, {
        "event": "project.improvement.configured",
        "enabled": data["enabled"], "tags": data["tags"],
        "target": data.get("target") or "",
        "max_iterations": data.get("max_iterations")})
    log(f"  ⚙ 项目 {base} 持续改进：{'开' if data['enabled'] else '关'}"
        f"（标签 {data['tags']}，目标 {data.get('target') or '—'}）")
    try:
        PL.sync_topic_layout(store, topic, project=base, log=log)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（布局刷新失败不阻断配置）
        log(f"  ! 项目布局刷新失败：{type(exc).__name__}: {exc}")
    return data


def _ensure_iteration(store: TopicStore, data: dict, topic: str) -> dict:
    its = data.get("iterations")
    if not isinstance(its, list):
        its = []
    for row in its:
        if isinstance(row, dict) and str(row.get("topic") or "") == topic:
            return row
    link = read_json_object(store.dir(topic) / LINK_FILE) or {}
    idx = int(link.get("iteration") or 0)
    if idx <= 0:
        idx = 1 + max((int(r.get("index") or 0) for r in its
                       if isinstance(r, dict)), default=0)
    version = str(link.get("version") or f"v{idx}")
    info = _topic_brief(store, topic)
    row = {"index": idx, "version": version, "topic": topic,
           "status": info["phase"] or "pending",
           "delivery_dir": str(delivery_dir(topic)),
           "created_at": now()}
    its.append(row)
    data["iterations"] = its
    return row


def _iteration_topic(tags: list[str]) -> str:
    """取启用的标签名（或首个标签）作为版本后缀前缀，保持可读。"""
    for t in tags:
        if t.lower() in TAGS_ENABLE:
            return t.lower().replace("持续优化", "rsi").replace("持续提升", "rsi")
    return "rsi"


def _next_goal(data: dict, prev_topic: str, version: str,
               prev_delivery: Path, target: str) -> str:
    project = str(data.get("name") or "")
    tag = _iteration_topic(list(data.get("tags") or []))
    goal = str(data.get("goal") or "").strip()
    lines = [
        f"持续改进项目「{project}」到 {version}（标签：{tag}）。",
        f"项目目标：{goal}" if goal else "",
        f"提升目标：{target}" if target else "提升目标：在上一版基础上显著提升质量与完成度。",
        f"上一版 Topic：{prev_topic}",
        f"上一版交付包：{prev_delivery}/README.md、{prev_delivery}/RESULT.md、"
        f"{prev_delivery}/report.md；上一版工作区基线已复制到当前 workspace。",
        "先运行/核对项目验证技能（工作区 `.agent-stack/verify/` 或 Feature Map），"
        "确认上一版能力的回归验证通过，再开始本版改动。",
        "本版新增或改变的行为必须新增/更新 Feature Map 条目与可执行驱动证据；"
        "验证资产与证据覆盖只增不减；不写解释性注释，约束用命名/断言/测试表达。",
        "请基于上一版成果与报告中的限制/不足，对照提升目标完成下一版实质性改进"
        "与可验收交付；保留并验证已有能力不回归，交付物与验证证据记录在报告中。",
    ]
    return "\n".join(x for x in lines if x)


def _copy_baseline(prev_ws: Path, new_ws: Path, prev_delivery: Path) -> dict:
    """把上一版工作区复制为新版工作区基线并提交基线路标（不复制 .git/缓存）。"""
    stats = {"files": 0, "bytes": 0, "skipped": 0}
    if not prev_ws.is_dir() or not new_ws.is_dir():
        return stats
    for base, dirnames, filenames in os.walk(prev_ws, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _COPY_SKIP
                             and not (Path(base) / d).is_symlink())
        for name in sorted(filenames):
            src = Path(base) / name
            if src.is_symlink() or not src.is_file():
                stats["skipped"] += 1
                continue
            rel = src.relative_to(prev_ws)
            try:
                size = src.stat().st_size
            except OSError:  # noqa: swallow（读不到大小按跳过）
                stats["skipped"] += 1
                continue
            if (stats["files"] >= _MAX_COPY_FILES
                    or stats["bytes"] + size > _MAX_COPY_BYTES):
                stats["skipped"] += 1
                continue
            dst = new_ws / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dst)
                stats["files"] += 1
                stats["bytes"] += size
            except OSError:  # noqa: swallow（单文件复制失败跳过）
                stats["skipped"] += 1
    # 上一版报告摘要给新版当只读参考（不把整个交付包再拷一遍）
    ref = new_ws / "previous_delivery"
    ref.mkdir(parents=True, exist_ok=True)
    for name in ("README.md", "RESULT.md", "report.md", "scorecard.json"):
        src = prev_delivery / name
        if src.is_file():
            try:
                shutil.copy2(src, ref / name)
            except OSError:  # noqa: swallow（参考文档复制失败不影响基线）
                pass
    return stats


def _baseline_commit(ws: Path, *, prev_topic: str = "") -> None:
    try:
        subprocess.run(["git", "add", "-A"], cwd=ws, check=True,
                       capture_output=True, text=True, timeout=60)
        status = subprocess.run(["git", "status", "--porcelain"], cwd=ws,
                                check=True, capture_output=True, text=True,
                                timeout=30).stdout.strip()
        if not status:
            return
        subprocess.run(
            ["git", "-c", "user.name=agent-stack",
             "-c", "user.email=agent-stack@local", "commit", "-qm",
             "baseline from previous iteration" + (f" ({prev_topic})" if prev_topic else "")],
            cwd=ws, check=True, capture_output=True, text=True, timeout=60)
    except Exception:  # noqa: BLE001 # noqa: swallow（基线提交失败不阻断新版立项）
        pass


def _active_in_flight(store: TopicStore, active: str) -> bool:
    """在飞版本存在且未终态 → 暂不派新版；状态读不到按无在飞继续。"""
    if not active:
        return False
    try:
        if store.exists(active) and not _is_terminal(store.load(active).phase):
            return True
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到在飞版本状态时按无在飞继续，避免永久卡死迭代）
        pass
    return False


def _gate_candidates_note(log) -> None:
    """同错成闸：扫重复缺陷并把新闸门候选写档；失败不挡派发。"""
    try:
        from agent_stack.flow import gate_candidates as _GC
        scanned = _GC.scan_repeated_defects(min_count=2)
        made = sum(1 for row in scanned if row.get("created"))
        if made:
            log(f"  ⚙ 同错成闸：新增 {made} 条闸门候选（life/gate-candidates.jsonl）")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（缺陷扫描失败不挡 RSI 派下一版）
        log(f"  ! 重复缺陷扫描失败：{type(exc).__name__}: {exc}")


def _candidate_name(store: TopicStore, base: str, version: str,
                    next_idx: int) -> str:
    """确定性版本名；同名但不是本项目迭代时换时间戳后缀，不覆盖。"""
    candidate = f"{base}-{version}"
    if store.exists(candidate):
        link = read_json_object(store.dir(candidate) / LINK_FILE) or {}
        if str(link.get("project") or "") == base and \
                int(link.get("iteration") or 0) == next_idx:
            return candidate
        # 已有同名别的东西：换确定性后缀，不覆盖
        return f"{base}-{version}-{int(now_ts())}"
    return candidate


def _schedule_skip_reason(store: TopicStore, project: str,
                          prev_topic: str) -> tuple:
    """幂等前置闸：未配置/未启用/在飞。返回 (skip_reason, data, its, latest_idx)。"""
    data = load_project(store, project)
    if not data:
        return f"项目 {project} 未配置持续改进", data, [], 0
    if not data.get("enabled") or not _enable_tag(list(data.get("tags") or [])):
        return "持续改进未启用", data, [], 0
    its = [r for r in (data.get("iterations") or []) if isinstance(r, dict)]
    data["iterations"] = its
    latest_idx = max((int(r.get("index") or 0) for r in its), default=0)
    active = str(data.get("active_topic") or "").strip()
    if active and active != prev_topic and _active_in_flight(store, active):
        return f"已有在飞版本 {active}", data, its, latest_idx
    return None, data, its, latest_idx


def _max_iter_result(store: TopicStore, project: str, latest_idx: int,
                     max_iter: int) -> dict | None:
    """达版本上限：落事件并返回 complete 结果；未达上限返回 None。"""
    if latest_idx < max_iter:
        return None
    store.append_event(project, {
        "event": "project.improvement.complete",
        "versions": latest_idx, "max_iterations": max_iter,
        "note": "达到版本上限；调高 max_iterations 或关闭标签后停止"})
    return {"complete": True, "versions": latest_idx,
            "max_iterations": max_iter}


def _verification_regression_guard(store: TopicStore, project: str,
                                   its: list, prev_topic: str,
                                   data: dict) -> tuple:
    """验证覆盖只增不减：上一版有覆盖基线而当前下降时拒绝派新版。

    返回 (data, cur_cov, skip_reason)；reason 非 None 时事件已落、项目已存。"""
    cur_cov = _verification_coverage(store, prev_topic)
    prev_rows = sorted((r for r in its if isinstance(r, dict)),
                       key=lambda r: int(r.get("index") or 0))
    cur_row = next((r for r in prev_rows
                    if str(r.get("topic") or "") == prev_topic), None)
    before = [r for r in prev_rows
              if cur_row is None
              or int(r.get("index") or 0) < int(cur_row.get("index") or 0)]
    if cur_row is not None:
        cur_row["verification_coverage"] = cur_cov
    if not (before and before[-1].get("verification_coverage") is not None):
        return data, cur_cov, None
    try:
        prev_cov = int(before[-1].get("verification_coverage") or 0)
    except (TypeError, ValueError):  # noqa: swallow（旧版脏值按无基线处理，不误拦）
        prev_cov = None
    if prev_cov is not None and cur_cov < prev_cov:
        store.append_event(project, {
            "event": "project.improvement.verification_regressed",
            "from": prev_topic, "previous": prev_cov, "current": cur_cov,
            "note": "验证覆盖只增不减：Feature Map/验证技能回退，拒绝派下一版"})
        _save(store, project, data)
        return (data, cur_cov,
                f"验证覆盖下降：{prev_cov} → {cur_cov}"
                "（修复验证技能/Feature Map 后再推进）")
    return data, cur_cov, None


def _verification_plateau_stop(store: TopicStore, project: str,
                               its: list, prev_topic: str,
                               data: dict) -> dict | None:
    """连续 N 版验证覆盖不升 → 停止自动派下一版（可配 verification_plateau_limit=0 关闭）。"""
    raw = data.get("verification_plateau_limit")
    if raw is None:
        raw = DEFAULT_VERIFICATION_PLATEAU
    try:
        limit = int(raw)
    except (TypeError, ValueError):  # noqa: swallow（脏配置按默认阈值，不静默关闭）
        limit = DEFAULT_VERIFICATION_PLATEAU
    if limit <= 0:
        return None
    rows = sorted((r for r in its if isinstance(r, dict)),
                  key=lambda r: int(r.get("index") or 0))
    upto = []
    for r in rows:
        upto.append(r)
        if str(r.get("topic") or "") == prev_topic:
            break
    covs = []
    for r in upto:
        try:
            covs.append(int(r.get("verification_coverage") or 0))
        except (TypeError, ValueError):  # noqa: swallow（旧版脏值按 0 覆盖，保守判平台期）
            covs.append(0)
    if len(covs) < limit + 1:
        return None
    if any(covs[i] > covs[i - 1] for i in range(len(covs) - limit, len(covs))):
        return None
    store.append_event(project, {
        "event": "project.improvement.verification_plateau",
        "versions": len(covs), "coverage": covs, "limit": limit,
        "note": "连续验证覆盖未提升，停止自动派新版（补 Feature Map/验证证据后再开）"})
    _save(store, project, data)
    return {"complete": True, "stopped": True, "why": "verification_plateau",
            "coverage": covs, "limit": limit}


def _verification_mutation_pass(store: TopicStore, topic: str) -> int:
    try:
        from agent_stack.flow import verify_skill as VS
        return int(VS.proof_counts(Path(store.dir(topic)) / "workspace").get("mutation_pass") or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（回执读不到按 0，不阻断收口/调度）
        return 0


def _verification_proof_gate(store: TopicStore, project: str,
                             prev_topic: str) -> str | None:
    """派下一版前的反空洞自证门禁：验证技能必须过 prove_skill（含 mutation）。"""
    from agent_stack.flow import verify_skill as VS
    skills_root = Path(store.dir(prev_topic)) / "workspace" / VS.ROOT_DIR
    if not skills_root.is_dir():
        return None
    try:
        skills = [d for d in sorted(skills_root.iterdir())
                  if d.is_dir() and VS.validate_skill(d).get("ok")]
    except OSError:  # noqa: swallow（技能目录读不到按无技能处理，覆盖率棘轮仍在）
        return None
    if not skills:
        return None
    failures = []
    for d in skills:
        proof = VS.prove_skill(d, strict=True)
        VS.write_proof_receipt(d, proof)
        if not proof.get("ok"):
            failures.append({"skill": d.name,
                             "issues": list(proof.get("issues") or [])[:3]})
    if failures:
        store.append_event(project, {
            "event": "project.improvement.proof_failed",
            "topic": prev_topic, "failures": failures,
            "note": "验证技能自证未过（含反空洞 mutation）：拒绝派下一版"})
        return ("验证技能自证未过："
                + "；".join(f"{f['skill']}（{'; '.join(f['issues'])}）"
                            for f in failures)[:200]
                + "（修复技能或 Feature Map 后再推进）")
    return None


def schedule_next(store: TopicStore, project: str, prev_topic: str, *,
                  log=None) -> dict:
    """为项目创建下一个迭代 Topic（幂等）。"""
    log = log or (lambda m: None)
    skip, data, its, latest_idx = _schedule_skip_reason(
        store, project, prev_topic)
    if skip:
        return {"skipped": skip}
    max_iter = int(data.get("max_iterations") or DEFAULT_MAX_ITERATIONS)
    done = _max_iter_result(store, project, latest_idx, max_iter)
    if done:
        return done
    _gate_candidates_note(log)
    data, cur_cov, guard_skip = _verification_regression_guard(
        store, project, its, prev_topic, data)
    if guard_skip:
        return {"skipped": guard_skip}
    plateau = _verification_plateau_stop(store, project, its, prev_topic, data)
    if plateau:
        return plateau
    proof_skip = _verification_proof_gate(store, project, prev_topic)
    if proof_skip:
        return {"skipped": proof_skip}
    cur_mut = _verification_mutation_pass(store, prev_topic)
    next_idx = latest_idx + 1
    version = f"v{next_idx}"
    base = project
    candidate = _candidate_name(store, base, version, next_idx)
    if store.exists(candidate) and candidate == f"{base}-{version}":
        return {"skipped": f"版本 {candidate} 已存在", "topic": candidate}
    target = str(data.get("target") or "").strip()
    prev_delivery = delivery_dir(prev_topic)
    goal = _next_goal(data, prev_topic, version, prev_delivery, target)
    from agent_stack.flow import intake
    result = intake.submit(
        goal, origin=Origin.AUTONOMOUS.value, submitted_by="rsi-improvement",
        channel="rsi", name=candidate, store=store,
        skip_complexity_gate=True,
        idempotency_key=f"rsi:{base}:{version}", log=log)
    new_topic = result.topic.name
    new_dir = store.dir(new_topic)
    atomic_json(new_dir / LINK_FILE, {
        "schema": "project_link_v1", "project": base,
        "iteration": next_idx, "version": version,
        "previous_topic": prev_topic, "target": target,
        "tags": list(data.get("tags") or []),
        "created_at": now()}, indent=2, sort_keys=True, trailing_newline=True)
    # 基线复制（上一版 workspace -> 新版 workspace）
    stats = _copy_baseline(store.dir(prev_topic) / "workspace",
                           new_dir / "workspace", prev_delivery)
    _baseline_commit(new_dir / "workspace", prev_topic=prev_topic)
    its.append({
        "index": next_idx, "version": version, "topic": new_topic,
        "status": "pending", "previous_topic": prev_topic,
        "delivery_dir": str(delivery_dir(new_topic)),
        "baseline_files": stats["files"], "created_at": now(),
        "verification_coverage": cur_cov, "mutation_pass": cur_mut})
    data["iterations"] = its
    data["active_topic"] = new_topic
    data = _save(store, base, data)
    store.append_event(base, {
        "event": "project.improvement.scheduled", "from": prev_topic,
        "to": new_topic, "version": version,
        "baseline_files": stats["files"],
        "target": target})
    log(f"  ⚙ 持续改进：{prev_topic} → {new_topic}（{version}，标签 "
        f"{data.get('tags')}）")
    try:
        PL.sync_topic_layout(store, prev_topic, project=base, log=log)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（布局刷新失败不阻断派发）
        log(f"  ! 项目布局刷新失败：{type(exc).__name__}: {exc}")
    return {"scheduled": True, "topic": new_topic, "version": version,
            "index": next_idx, "baseline_files": stats["files"]}


def now_ts() -> float:
    import time
    return time.time()


def _is_terminal(phase: str) -> bool:
    return str(phase) in TERMINAL_PHASES


def _verification_coverage(store: TopicStore, topic: str) -> int:
    try:
        from agent_stack.flow import verify_skill as VS
        return VS.coverage_count(Path(store.dir(topic)) / "workspace")
    except Exception:  # noqa: BLE001  # noqa: swallow（验证覆盖读不到按 0，不阻断收口/调度）
        return 0


def on_topic_finalized(store: TopicStore, topic: str, *, log=None) -> dict:
    """Topic 收口后调用：记录版本；若项目启用持续改进则自动派下一版。"""
    log = log or (lambda m: None)
    link = read_json_object(store.dir(topic) / LINK_FILE) or {}
    base = str(link.get("project") or "").strip()
    if not base:
        # 普通项目根：只有自己配置了 project.json 才处理
        if not (store.dir(topic) / PROJECT_FILE).is_file():
            return {}
        base = topic
    data = load_project(store, base)
    if not data:
        return {}
    its = [r for r in (data.get("iterations") or []) if isinstance(r, dict)]
    data["iterations"] = its
    row = next((r for r in its if str(r.get("topic") or "") == topic), None)
    if row is None:
        row = _ensure_iteration(store, data, topic)
    row["verification_coverage"] = _verification_coverage(store, topic)
    row["mutation_pass"] = _verification_mutation_pass(store, topic)
    info = _topic_brief(store, topic)
    row["status"] = info["phase"] or row.get("status") or ""
    row["delivery_dir"] = str(delivery_dir(topic))
    row["delivered_at"] = now() if info["phase"] == TopicPhase.CLOSED.value else ""
    if str(data.get("active_topic") or "") == topic:
        data["active_topic"] = ""
    data = _save(store, base, data)
    store.append_event(base, {
        "event": "project.improvement.iteration_finalized",
        "topic": topic, "version": row.get("version"), "phase": info["phase"]})
    if info["phase"] != TopicPhase.CLOSED.value:
        return {"recorded": True, "continued": False,
                "why": f"phase={info['phase']}"}
    return {"recorded": True, **schedule_next(store, base, topic, log=log)}


def _tick_project(store: TopicStore, project: str, log) -> tuple | None:
    """单个项目的兜底补派判定；返回 (topic, schedule_next 结果) 或 None。"""
    data = load_project(store, project)
    if not data or not data.get("enabled") or \
            not _enable_tag(list(data.get("tags") or [])):
        return None
    its = [r for r in (data.get("iterations") or [])
           if isinstance(r, dict)]
    if not its:
        return None
    last = max(its, key=lambda r: int(r.get("index") or 0))
    topic = str(last.get("topic") or "")
    if not topic or not store.exists(topic):
        return None
    phase = str(store.load(topic).phase or "")
    if phase != TopicPhase.CLOSED.value:
        return None
    active = str(data.get("active_topic") or "")
    if active and active != topic:
        try:
            if store.exists(active) and not _is_terminal(
                    store.load(active).phase):
                return None
        except Exception:  # noqa: BLE001  # noqa: swallow（在飞状态读不到按已结束，由幂等键防重）
            pass
        data["active_topic"] = ""
        data = _save(store, project, data)
    if int(last.get("index") or 0) >= int(
            data.get("max_iterations") or DEFAULT_MAX_ITERATIONS):
        return None
    return topic, schedule_next(store, project, topic, log=log)


def tick(store: TopicStore | None = None, *, log=None) -> list[dict]:
    """兜底扫描：项目启用且在飞空、最新版已成功关闭时补派下一版。"""
    store = store or TopicStore()
    log = log or (lambda m: None)
    out: list[dict] = []
    try:
        paths = sorted(Path(store.root).glob(f"*/{PROJECT_FILE}"))
    except OSError:  # noqa: swallow（没有项目目录返回空）
        return out
    for path in paths:
        project = path.parent.name
        try:
            picked = _tick_project(store, project, log)
        except Exception as exc:  # noqa: BLE001 # noqa: swallow（单项目异常不挡其他）
            log(f"  ! 项目 {project} 持续改进检查失败：{type(exc).__name__}: {exc}")
            continue
        if picked is not None:
            topic, res = picked
            out.append({"project": project, "topic": topic, **res})
    return out


def status(store: TopicStore, topic: str) -> dict:
    base = PL.project_of(store, topic)
    data = load_project(store, base)
    return {
        "project": base, "configured": bool(data),
        "enabled": bool(data.get("enabled")),
        "tags": list(data.get("tags") or []),
        "target": str(data.get("target") or ""),
        "max_iterations": int(data.get("max_iterations") or DEFAULT_MAX_ITERATIONS),
        "active_topic": str(data.get("active_topic") or ""),
        "iterations": list(data.get("iterations") or []),
        "project_dir": str(store.dir(base)),
    }


__all__ = [
    "TAGS_ENABLE", "DEFAULT_MAX_ITERATIONS", "configure_project",
    "load_project", "on_topic_finalized", "schedule_next", "status", "tick",
]
