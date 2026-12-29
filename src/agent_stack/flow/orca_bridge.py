"""Orca 编排桥（flow 层）—— 我方决策，Orca 当执行底座。

分工与边界（2026-12-26 用户口径）
--------------------------------
- **我方（Quad 调度器）决定**：派哪些 Unit、优先级、预算、依赖、正反向契约、
  C1–F1 检查闸、验收命令、验绿合并与复验。
- **Orca 负责**：worker 生命周期、worktree、消息/事件流、实时交互。
- 本桥只作为 **coordinator 客户端** 调 Orca CLI（`status` / `run-create` /
  `task-create` / `worker-start` / `check --peek` / `dispatch-show`），
  **绝不启用 Orca 的模型 coordinator 替我们拆分/做规则决策**。
- `worker_done` **只是证据，不是交付完成**：事件带 `counts_as_delivery=False`，
  仍必须跑我方 `verify_commands`、C/E 检查、合并与 `merged_verify`。
- 外部执行默认关闭：只有能力绑定 `agent.execution` 解析为 external（Orca
  探活通过）才允许派发；不可信任务默认拒绝（`trust_refused`），不绕 bwrap。
- Orca 状态只是**观测值**：与我方状态机不一致记 divergence 事件，不直接
  改写 Quad 状态；长静默 ≠ 退出（`alive / exited / unknown`，unknown 不释放
  槽位，只有 Orca 明确终态或 worker_done 证据才算 proven exit）。
- Orca worktree 只是执行副本：产物（files-modified / patch）带回我方项目
  工作区，验绿才合入主线；不在 Orca worktree 里直接关 Unit。

数据落在 `<life>/orca/bridge.json`（root 可注入，测试全用临时目录）：
  links   `(topic_id, unit_id, attempt_no, wave)` → run/task/dispatch 映射
  cursors `run_id` → 已处理的 check 消息 id（幂等游标，崩溃重读不重复入账）
"""
from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime import capability_host as _CH
from agent_stack.runtime import paths as _paths
from agent_stack.store import jsonio as _jsonio

DOMAIN = "agent.execution"
STATE_NAME = "bridge.json"
DEFAULT_STALE_S = 600

#: Orca 明确终态（proven exit：可以释放槽位）。
EXIT_STATUSES = frozenset({
    "completed", "failed", "cancelled", "canceled", "exited", "stopped",
    "aborted", "terminated", "done", "error",
})
#: Orca 明确在跑/排队（绝不释放槽位）。
ALIVE_STATUSES = frozenset({
    "starting", "running", "active", "busy", "dispatched", "pending",
    "queued", "ready", "in_progress",
})


def root_dir(root: str | Path | None = None) -> Path:
    return Path(root) if root is not None else (_paths.life_dir() / "orca")


def _state_path(root=None) -> Path:
    return root_dir(root) / STATE_NAME


def _lock_path(root=None) -> Path:
    return root_dir(root) / (STATE_NAME + ".lock")


@contextmanager
def _locked(root=None):
    """读-改-写整段加锁（跨进程文件锁；写走 jsonio 原子替换）。"""
    lp = _lock_path(root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lp, "w")
    try:
        FILELOCK.lock(fh)
        yield
    finally:
        try:
            FILELOCK.unlock(fh)
        finally:
            fh.close()


def load(root=None) -> dict:
    """读桥状态；缺失/坏文件按空表处理（不把半截文件当事实）。"""
    doc = _jsonio.read_json_object(_state_path(root))
    if not isinstance(doc.get("links"), dict):
        doc["links"] = {}
    if not isinstance(doc.get("cursors"), dict):
        doc["cursors"] = {}
    doc.setdefault("version", 1)
    return doc


def save(root=None, doc: dict | None = None) -> None:
    _jsonio.atomic_json(_state_path(root), doc or {"version": 1, "links": {},
                                                   "cursors": {}})


def idem_key(topic_id: str, unit_id: str, attempt_no: int = 1,
             wave: int = 0) -> str:
    """幂等键：`(topic_id, unit_id, attempt_no, wave)`。"""
    return "|".join([
        str(topic_id or "").strip() or "-",
        str(unit_id or "").strip() or "-",
        str(int(attempt_no or 1)),
        str(int(wave or 0)),
    ])


def link_for(root=None, *, topic_id: str, unit_id: str,
             attempt_no: int = 1, wave: int = 0) -> dict | None:
    key = idem_key(topic_id, unit_id, attempt_no, wave)
    link = (load(root).get("links") or {}).get(key)
    return dict(link) if isinstance(link, dict) else None


def register_dispatch(root=None, *, topic_id: str, unit_id: str,
                      attempt_no: int = 1, wave: int = 0,
                      run_id: str = "", task_id: str = "",
                      dispatch_id: str = "", status: str = "dispatched",
                      outcome: str = "", meta: dict | None = None) -> dict:
    """登记 Topic↔Run / Unit↔Task / attempt↔Dispatch 映射（幂等）。

    同一幂等键只认**第一次**登记的 run/task/dispatch id：重复调用返回已有
    映射（`created=False`）；若传入的 id 与已登记的不同，标 `conflict=True`
    并保留已有值——不静默覆盖（要重试请递增 attempt_no/wave）。
    """
    key = idem_key(topic_id, unit_id, attempt_no, wave)
    now = time.time()
    with _locked(root):
        doc = load(root)
        links = doc.setdefault("links", {})
        cur = links.get(key)
        created = cur is None
        if cur is None:
            cur = {"key": key, "topic_id": str(topic_id or ""),
                   "unit_id": str(unit_id or ""),
                   "attempt_no": int(attempt_no or 1),
                   "wave": int(wave or 0), "run_id": "", "task_id": "",
                   "dispatch_id": "", "status": "", "outcome": "",
                   "created_at": now}
            links[key] = cur
        conflict = False
        for field, value in (("run_id", run_id), ("task_id", task_id),
                             ("dispatch_id", dispatch_id)):
            value = str(value or "").strip()
            if not value:
                continue
            have = str(cur.get(field) or "")
            if not have:
                cur[field] = value
            elif have != value:
                conflict = True
        if status and cur.get("status") != "worker_done":
            cur["status"] = str(status)
        if outcome:
            cur["outcome"] = str(outcome)
        if isinstance(meta, dict) and meta:
            cur["meta"] = {**dict(cur.get("meta") or {}), **meta}
        cur["updated_at"] = now
        save(root, doc)
        return {"key": key, "created": created, "conflict": conflict,
                "link": dict(cur)}


def update_link(key: str, root=None, *, status: str = "",
                outcome: str = "", evidence: dict | None = None,
                meta: dict | None = None) -> dict | None:
    """更新一条映射的状态/证据（不存在返回 None，不凭空造映射）。"""
    now = time.time()
    with _locked(root):
        doc = load(root)
        links = doc.setdefault("links", {})
        cur = links.get(str(key))
        if not isinstance(cur, dict):
            return None
        if status:
            cur["status"] = str(status)
        if outcome:
            cur["outcome"] = str(outcome)
        if isinstance(evidence, dict) and evidence:
            cur["evidence"] = dict(evidence)
        if isinstance(meta, dict) and meta:
            cur["meta"] = {**dict(cur.get("meta") or {}), **meta}
        cur["updated_at"] = now
        save(root, doc)
        return dict(cur)


# ── 能力绑定：agent.execution ─────────────────────────────────
def execution_binding(*, trust: str = "", force_probe: bool = False) -> dict:
    """解析 `agent.execution` 当前该用谁（默认内置 shell）。"""
    try:
        res = dict(_CH.resolve(DOMAIN, trust=trust, force_probe=force_probe))
    except _CH.CapabilityConfigError as exc:
        return {"domain": DOMAIN, "kind": "unavailable", "provider": "",
                "fallback": False, "reason": f"config_error: {exc}",
                "error": str(exc)}
    res["provenance"] = _CH.provenance(res)
    return res


def _dispatch_title(role: str, prompt: str, title: str) -> str:
    return (title or f"{role or 'unit'}: "
            f"{(prompt or '').strip().splitlines()[0][:80] if prompt else ''}"
            ).strip()


def _run_create_id(orca, driver, cwd_s: str, timeout: float, title_s: str):
    rc, payload, err = driver._call(
        ["orchestration", "run-create", "--objective", title_s, "--json"],
        cwd_s, timeout)
    if rc != 0:
        return None, f"Orca run-create 失败：{err}"
    run_id = orca._find_id(payload, "runId", "run_id", "id")
    if not run_id:
        return None, "Orca run-create 未返回 run id（命令面可能已变动）"
    return run_id, None


def _create_task_id(orca, driver, cwd_s: str, timeout: float, prompt: str,
                    title_s: str, run_id: str):
    rc, payload, err = driver._call(
        ["orchestration", "task-create", "--spec", prompt or "",
         "--task-title", title_s, "--run", run_id, "--json"],
        cwd_s, timeout)
    if rc != 0:
        return None, f"Orca task-create 失败：{err}"
    task_id = orca._find_id(payload, "taskId", "task_id", "id")
    if not task_id:
        return None, "Orca task-create 未返回 task id（命令面可能已变动）"
    return task_id, None


def prepare_dispatch(driver, root=None, *, topic_id: str, unit_id: str,
                     attempt_no: int = 1, wave: int = 0, prompt: str,
                     cwd, role: str = "", trust: str = "",
                     title: str = "") -> dict:
    """只建 Run + Task 并登记映射（不派 worker，不触发任何模型调用）。

    真机 1.4.321 联调：`task-create` 带 `--run <run_id>` 显式归属；
    `status --json` 还要看 `runtime.reachable` 才判真可用。
    """
    from agent_stack.agents.drivers import orca as ORCA
    key = idem_key(topic_id, unit_id, attempt_no, wave)
    binding = execution_binding(trust=trust)
    if binding.get("kind") != "external":
        return {"ok": False, "refused": True, "key": key,
                "reason": binding.get("reason") or "not_external",
                "binding": binding, "error": "外部执行未启用或信任不允许"}
    existing = link_for(root, topic_id=topic_id, unit_id=unit_id,
                        attempt_no=attempt_no, wave=wave)
    if existing and existing.get("task_id"):
        return {"ok": True, "created": False, "duplicate": True, "key": key,
                "link": existing, "binding": binding,
                "run_id": existing.get("run_id", ""),
                "task_id": existing.get("task_id", ""), "error": ""}
    cwd_s = str(cwd or ".")
    timeout = float(getattr(driver, "command_timeout_s", 30) or 30)
    rc, status_payload, err = driver._call(["status", "--json"], cwd_s, timeout)
    if rc != 0:
        return {"ok": False, "created": False, "duplicate": False, "key": key,
                "binding": binding, "link": existing,
                "error": f"Orca 不可用，未派发任何工作：{err}"}
    why = ORCA._status_unavailable_reason(status_payload)
    if why:
        return {"ok": False, "created": False, "duplicate": False, "key": key,
                "binding": binding, "link": existing,
                "error": f"Orca 不可用，未派发任何工作：{why}"}
    run_id = str((existing or {}).get("run_id") or "")
    task_id = str((existing or {}).get("task_id") or "")
    title_s = _dispatch_title(role, prompt, title)
    if not run_id:
        run_id, run_err = _run_create_id(
            ORCA, driver, cwd_s, timeout, title_s)
        if run_err:
            return {"ok": False, "key": key, "binding": binding,
                    "error": run_err}
        register_dispatch(root, topic_id=topic_id, unit_id=unit_id,
                          attempt_no=attempt_no, wave=wave, run_id=run_id,
                          status="run_created")
    if not task_id:
        task_id, task_err = _create_task_id(
            ORCA, driver, cwd_s, timeout, prompt, title_s, run_id)
        if task_err:
            return {"ok": False, "key": key, "binding": binding,
                    "run_id": run_id, "error": task_err}
        reg = register_dispatch(root, topic_id=topic_id, unit_id=unit_id,
                                attempt_no=attempt_no, wave=wave,
                                run_id=run_id, task_id=task_id,
                                status="task_created",
                                meta={"role": role})
        return {"ok": True, "created": True, "duplicate": False, "key": key,
                "link": reg["link"], "binding": binding, "run_id": run_id,
                "task_id": task_id, "error": ""}
    link = link_for(root, topic_id=topic_id, unit_id=unit_id,
                    attempt_no=attempt_no, wave=wave) or existing or {}
    return {"ok": True, "created": False, "duplicate": True, "key": key,
            "link": link, "binding": binding, "run_id": run_id,
            "task_id": task_id, "error": ""}


def _dispatch_runtime_fields(driver, cwd, agent: str, worktree: str,
                             prep: dict, link: dict) -> dict:
    """从 prepare 结果/已有 link/驱动属性解析 worker-start 运行时字段。"""
    run_id = str(prep.get("run_id") or link.get("run_id") or "")
    task_id = str(prep.get("task_id") or link.get("task_id") or "")
    cwd_s = str(cwd or ".")
    timeout = float(getattr(driver, "command_timeout_s", 30) or 30)
    agent_s = str(agent or getattr(driver, "agent", "") or "").strip()
    terminal_s = str(getattr(driver, "terminal", "") or "").strip()
    wt = worktree or getattr(driver, "worktree", "current") or "current"
    return {"run_id": run_id, "task_id": task_id, "cwd_s": cwd_s,
            "timeout": timeout, "agent_s": agent_s,
            "terminal_s": terminal_s, "wt": wt}


def _worker_start_args(*, role: str, task_id: str, run_id: str, wt: str,
                       agent_s: str, terminal_s: str) -> list[str] | None:
    """拼 worker-start CLI 参数；agent/terminal 都缺时返回 None（调用方报错）。"""
    if not agent_s and not terminal_s:
        return None
    args = ["orchestration", "worker-start", "--task", task_id,
            "--worktree", wt, "--run", run_id]
    if wt != "current":
        args += ["--name", f"{role or 'unit'}-{task_id[-8:]}"]
    if agent_s:
        args += ["--agent", agent_s]
    else:
        args += ["--terminal", terminal_s]
    args.append("--json")
    return args


def create_dispatch(driver, root=None, *, topic_id: str, unit_id: str,
                    attempt_no: int = 1, wave: int = 0, prompt: str,
                    cwd, role: str = "", agent: str = "", trust: str = "",
                    worktree: str = "", title: str = "") -> dict:
    """按我方调度决定派一个 Orca worker（幂等，不替我方做拆分决策）。

    `driver` 是 `agents.drivers.orca.OrcaDriver` 实例（测试用假 CLI 构造）。
    返回 `{ok, key, link, binding, created, duplicate, refused, error}`；
    不可信任务 / 绑定未启用时 `ok=False, refused=True`，调用方回退内置。
    """
    from agent_stack.agents.drivers import orca as ORCA
    key = idem_key(topic_id, unit_id, attempt_no, wave)
    binding = execution_binding(trust=trust)
    if binding.get("kind") != "external":
        return {"ok": False, "refused": True, "key": key,
                "reason": binding.get("reason") or "not_external",
                "binding": binding, "error": "外部执行未启用或信任不允许"}
    existing = link_for(root, topic_id=topic_id, unit_id=unit_id,
                        attempt_no=attempt_no, wave=wave)
    if existing and existing.get("dispatch_id"):
        return {"ok": True, "created": False, "duplicate": True, "key": key,
                "link": existing, "binding": binding, "error": ""}
    prep = prepare_dispatch(driver, root, topic_id=topic_id, unit_id=unit_id,
                            attempt_no=attempt_no, wave=wave, prompt=prompt,
                            cwd=cwd, role=role, trust=trust, title=title)
    if not prep.get("ok"):
        return prep
    link = prep.get("link") or {}
    fields = _dispatch_runtime_fields(
        driver, cwd, agent, worktree, prep, link)
    run_id, task_id = fields["run_id"], fields["task_id"]
    args = _worker_start_args(
        role=role, task_id=task_id, run_id=run_id, wt=fields["wt"],
        agent_s=fields["agent_s"], terminal_s=fields["terminal_s"])
    if args is None:
        return {"ok": False, "key": key, "binding": binding, "link": link,
                "run_id": run_id, "task_id": task_id,
                "error": "Orca worker-start 需要 --agent 或 --terminal"
                         "（真机 1.4.321 要求二选一）"}
    rc, payload, err = driver._call(
        args, fields["cwd_s"], fields["timeout"])
    if rc != 0:
        return {"ok": False, "key": key, "binding": binding,
                "run_id": run_id, "task_id": task_id,
                "error": f"Orca worker-start 失败：{err}"}
    dispatch_id = ORCA._find_id(payload, "dispatchId", "dispatch_id", "id")
    reg = register_dispatch(root, topic_id=topic_id, unit_id=unit_id,
                            attempt_no=attempt_no, wave=wave,
                            run_id=run_id, task_id=task_id,
                            dispatch_id=dispatch_id, status="dispatched",
                            meta={"role": role, "agent": fields["agent_s"],
                                  "terminal": fields["terminal_s"],
                                  "worktree": fields["wt"]})
    return {"ok": True, "created": True, "duplicate": False, "key": key,
            "link": reg["link"], "conflict": reg["conflict"],
            "binding": binding, "error": ""}


def _resolve_wait_link(root, key: str, topic_id: str, unit_id: str,
                        attempt_no: int, wave: int):
    if not key and topic_id and unit_id:
        return link_for(root, topic_id=topic_id, unit_id=unit_id,
                        attempt_no=attempt_no, wave=wave)
    return (load(root).get("links") or {}).get(str(key or ""))


def _matches_done_event(ev: dict, task_id: str, dispatch_id: str) -> bool:
    if ev.get("kind") != "worker_done":
        return False
    if task_id and ev.get("task_id") and ev.get("task_id") != task_id:
        return False
    if dispatch_id and ev.get("dispatch_id") \
            and ev.get("dispatch_id") != dispatch_id:
        return False
    return True


def _record_worker_done(root, key: str, link: dict, ev: dict,
                        *, topic_id: str, unit_id: str,
                        attempt_no: int, wave: int) -> dict:
    target_key = str(key or link.get("key") or "")
    if target_key:
        # poll_events 按 task/dispatch 反查可能命中同 id 的旧映射；
        # 等待方明确知道自己在等哪条 key，直接落这一条的证据。
        update_link(
            target_key, root, status="worker_done",
            outcome=str(ev.get("outcome") or "unknown"),
            evidence={
                "subject": ev.get("subject") or "",
                "body": (ev.get("body") or "")[:500],
                "files": list(ev.get("files") or []),
                "message_id": ev.get("message_id") or ""})
    return link_for(root, topic_id=topic_id, unit_id=unit_id,
                    attempt_no=attempt_no, wave=wave) or link


def _wait_done_result(root, key: str, link: dict, ev: dict,
                      all_events: list, *, topic_id: str, unit_id: str,
                      attempt_no: int, wave: int) -> dict:
    output = "\n".join(
        x for x in (ev.get("subject") or "", ev.get("body") or "")
        if x).strip()
    current = _record_worker_done(
        root, key, link, ev, topic_id=topic_id, unit_id=unit_id,
        attempt_no=attempt_no, wave=wave)
    return {"ok": True, "done": True, "event": ev,
            "events": all_events, "link": current,
            "output": output, "error": ""}


def wait_for_done(driver, root=None, *, key: str = "", topic_id: str = "",
                  unit_id: str = "", attempt_no: int = 1, wave: int = 0,
                  run_id: str = "", cwd=None, timeout_s: float = 120.0,
                  poll_s: float = 0.5, life=None,
                  topics_root=None) -> dict:
    """轮询 Orca 收件箱直到匹配的 worker_done / 超时 / 停机。

    只把 worker_done 当**证据**返回（`event.evidence_only=True`），
    不在这里判交付/合并——调用方仍须跑 verify_commands 与检查闸。
    """
    from agent_stack.runtime import shutdown as _SHUTDOWN
    link = _resolve_wait_link(root, key, topic_id, unit_id, attempt_no, wave)
    if not isinstance(link, dict):
        return {"ok": False, "done": False, "events": [], "link": None,
                "output": "", "error": "Orca 映射不存在，无法等待 worker_done"}
    rid = str(run_id or link.get("run_id") or "")
    if not rid:
        return {"ok": False, "done": False, "events": [], "link": link,
                "output": "", "error": "Orca 映射缺 run_id"}
    task_id = str(link.get("task_id") or "")
    dispatch_id = str(link.get("dispatch_id") or "")
    deadline = time.time() + max(0.05, float(timeout_s or 0.05))
    all_events: list[dict] = []
    last_err = ""
    while True:
        if _SHUTDOWN.requested():
            return {"ok": False, "done": False, "stopped": True,
                    "events": all_events, "link": link, "output": "",
                    "error": f"停止中：{_SHUTDOWN.reason()}"}
        res = poll_events(driver, root, run_id=rid, cwd=cwd,
                          topic_id=topic_id, unit_id=unit_id, life=life,
                          topics_root=topics_root, peek=True)
        if not res.get("ok"):
            last_err = str(res.get("error") or "poll 失败")
        else:
            for ev in res.get("events") or []:
                all_events.append(ev)
                if not _matches_done_event(ev, task_id, dispatch_id):
                    continue
                return _wait_done_result(
                    root, key, link, ev, all_events, topic_id=topic_id,
                    unit_id=unit_id, attempt_no=attempt_no, wave=wave)
        if time.time() >= deadline:
            return {"ok": False, "done": False, "events": all_events,
                    "link": link, "output": "",
                    "error": (f"等待 Orca worker_done 超时（{timeout_s}s）："
                              f"{last_err or '无匹配事件'}")}
        time.sleep(max(0.01, float(poll_s or 0.01)))

# ── 事件消费与归一化 ─────────────────────────────────────────
def normalize_message(msg: dict) -> dict:
    """一条 Orca 收件箱消息 → 我方稳定事件（output/question/escalation/
    blocked/worker_done）。缺字段留空，不编造。"""
    from agent_stack.agents.drivers import orca as ORCA
    mtype = ORCA._msg_field(msg, "type").lower()
    task_id = ORCA._msg_field(msg, "taskId", "task_id", "task-id")
    dispatch_id = ORCA._msg_field(msg, "dispatchId", "dispatch_id")
    subject = ORCA._msg_field(msg, "subject")
    body = ORCA._msg_field(msg, "body")
    if mtype == "worker_done":
        kind = "worker_done"
    elif mtype == "escalation":
        kind = "escalation"
    elif mtype == "question":
        kind = "question"
    elif "block" in mtype:
        kind = "blocked"
    else:
        kind = "output"
    ev = {
        "kind": kind, "raw_type": mtype or "unknown",
        "task_id": task_id, "dispatch_id": dispatch_id,
        "subject": subject, "body": body[:2000],
        "message_id": ORCA._msg_field(msg, "messageId", "message_id", "id"),
        "thread_id": ORCA._msg_field(msg, "threadId", "thread_id"),
    }
    if kind == "worker_done":
        ev["outcome"] = ORCA._msg_field(msg, "outcome").lower() or "unknown"
        ev["files"] = ORCA._msg_files(msg)
        # **证据不是交付**：worker_done 不得直接让 Unit 完成/合并。
        ev["evidence_only"] = True
        ev["counts_as_delivery"] = False
    if kind in ("question", "escalation"):
        ev["approval_id"] = ORCA._find_id(msg, "approvalId", "approval_id")
        ev["allowed_actions"] = ORCA._allowed_actions(msg)
        ev["person_only"] = ORCA._person_only(msg)
    return ev


def _fingerprint(ev: dict) -> str:
    raw = "|".join(str(ev.get(k) or "") for k in (
        "raw_type", "task_id", "dispatch_id", "subject", "body", "outcome"))
    return "h-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _find_link_key(doc: dict, *, task_id: str = "",
                   dispatch_id: str = "") -> str:
    for key, link in (doc.get("links") or {}).items():
        if not isinstance(link, dict):
            continue
        if dispatch_id and str(link.get("dispatch_id") or "") == dispatch_id:
            return key
        if task_id and str(link.get("task_id") or "") == task_id:
            return key
    return ""


def _ingest_orca_messages(msgs: list, doc: dict, rid: str):
    cursors = doc.setdefault("cursors", {})
    cur = cursors.get(rid)
    if not isinstance(cur, dict):
        cur = {"seq": 0, "seen": []}
        cursors[rid] = cur
    seen = [str(x) for x in (cur.get("seen") or [])]
    seen_set = set(seen)
    events: list[dict] = []
    duplicates = 0
    for msg in msgs:
        ev = normalize_message(msg)
        mid = ev.get("message_id") or _fingerprint(ev)
        ev["message_id"] = mid
        if mid in seen_set:
            duplicates += 1
            continue
        seen_set.add(mid)
        seen.append(mid)
        events.append(ev)
        if ev["kind"] == "worker_done":
            lk = _find_link_key(doc, task_id=ev.get("task_id") or "",
                                dispatch_id=ev.get("dispatch_id") or "")
            link = (doc.get("links") or {}).get(lk) if lk else None
            if isinstance(link, dict):
                link["status"] = "worker_done"
                link["outcome"] = ev.get("outcome") or "unknown"
                link["evidence"] = {
                    "subject": ev.get("subject") or "",
                    "body": (ev.get("body") or "")[:500],
                    "files": list(ev.get("files") or []),
                    "message_id": mid,
                }
                link["updated_at"] = time.time()
                ev["link_key"] = lk
    cur["seq"] = int(cur.get("seq") or 0) + 1
    cur["seen"] = seen[-2000:]
    cur["updated_at"] = time.time()
    cursor_view = {"seq": cur["seq"], "seen": len(cur["seen"])}
    return events, duplicates, cursor_view


def _attach_orca_gate(ev: dict, topic_id: str, unit_id: str, life) -> None:
    try:
        from agent_stack.flow import decision_gate as _DG
        notice = {
            "type": ev["raw_type"], "subject": ev.get("subject") or "",
            "body": ev.get("body") or "",
            "task_id": ev.get("task_id") or "",
            "dispatch_id": ev.get("dispatch_id") or "",
            "approval_id": ev.get("approval_id") or "",
            "allowed_actions": list(ev.get("allowed_actions") or []),
            "person_only": bool(ev.get("person_only")),
            "message_id": ev.get("message_id") or "",
            "thread_id": ev.get("thread_id") or "",
        }
        gate = _DG.gate_from_orca_notice(
            notice, topic=topic_id, unit_id=unit_id, life=life)
        g = (gate or {}).get("gate")
        gid = (getattr(g, "gate_id", "")
               or (g.get("gate_id") if isinstance(g, dict) else ""))
        ev["gate_id"] = str(gid or "")
        ev["gate_result"] = str((gate or {}).get("result") or "")
        ev["gate_status"] = str(
            getattr(g, "status", "")
            or (g.get("status") if isinstance(g, dict) else "") or "")
        ev["awaiting_decision"] = True
    except Exception as exc:  # noqa: BLE001（建 gate 失败留痕，不吞事件）
        ev["gate_error"] = f"{type(exc).__name__}: {exc}"[:200]


def _record_orca_transcript(ev: dict, topics_root, topic_id: str,
                            unit_id: str, rid: str) -> None:
    from agent_stack.store import transcripts as _TR
    try:
        out_text = (ev.get("subject") or "") + "\n" + (ev.get("body") or "")
        _TR.record(
            Path(topics_root), topic_id or "_adhoc",
            unit_id or f"orca:{ev.get('task_id') or rid}",
            role="worker", driver="orca",
            prompt=f"Orca {ev['kind']} task={ev.get('task_id') or '?'}",
            output=out_text.strip(), rc=0,
            session_id=ev.get("dispatch_id") or "",
            note=f"orca:{ev['kind']}",
            meta={"orca_event": ev})
    except Exception as exc:  # noqa: BLE001（转录是旁路，失败留痕）
        ev["transcript_error"] = f"{type(exc).__name__}: {exc}"[:200]


def _enrich_orca_events(events: list, *, topic_id: str, unit_id: str,
                        life, topics_root, rid: str) -> None:
    for ev in events:
        if ev["kind"] in ("question", "escalation"):
            _attach_orca_gate(ev, topic_id, unit_id, life)
        if topics_root is not None:
            _record_orca_transcript(ev, topics_root, topic_id, unit_id, rid)


def poll_events(driver, root=None, *, run_id: str, cwd=None,
                topic_id: str = "", unit_id: str = "", life=None,
                topics_root=None, peek: bool = True) -> dict:
    """拉一轮 Orca 收件箱 → 归一化事件（幂等游标，重复投递只算 duplicate）。

    - `check --peek`（默认）不消费收件箱；崩溃重读由游标去重，不重复入账。
    - question/escalation 交 `flow.decision_gate.gate_from_orca_notice` 建
      阻塞裁决点（**绝不自动 approve**）；建 gate 失败留 `gate_error`。
    - worker_done 更新映射状态并标 `counts_as_delivery=False`。
    - 给了 `topics_root` 时把事件写进 `store.transcripts`（旁路，失败不炸）。
    """
    from agent_stack.agents.drivers import orca as ORCA
    rid = str(run_id or "").strip()
    if not rid:
        return {"ok": False, "events": [], "duplicates": 0,
                "error": "poll_events 缺 run_id"}
    args = ["orchestration", "check", "--run", rid]
    if peek:
        args.append("--peek")
    args.append("--json")
    rc, payload, err = driver._call(
        args, str(cwd or "."),
        float(getattr(driver, "command_timeout_s", 30) or 30))
    if rc != 0:
        return {"ok": False, "events": [], "duplicates": 0,
                "error": err or "Orca check 失败"}
    msgs = ORCA._messages(payload)
    with _locked(root):
        doc = load(root)
        events, duplicates, cursor_view = _ingest_orca_messages(msgs, doc, rid)
        save(root, doc)
    _enrich_orca_events(events, topic_id=topic_id, unit_id=unit_id,
                        life=life, topics_root=topics_root, rid=rid)
    return {"ok": True, "events": events, "duplicates": duplicates,
            "cursor": cursor_view, "error": ""}

# ── 存活语义与对账（只读观测，不改 Quad 状态）─────────────────
def classify_liveness(link: dict, dispatch: dict | None = None, *,
                      now: float | None = None,
                      stale_after_s: float = DEFAULT_STALE_S) -> dict:
    """Orca 观测 → `alive / exited / unknown`。

    只有 **proven exit**（Orca 明确终态，或 worker_done 证据）才
    `release_slot=True`；明确在跑/排队是 alive；读不到/状态不认识/长静默
    一律 unknown，**unknown 不释放槽位**（长静默 ≠ 退出）。
    """
    status = ""
    if isinstance(dispatch, dict):
        status = str(dispatch.get("status") or "").strip().lower()
    if not status:
        status = str((link or {}).get("orca_status") or "").strip().lower()
    if status in EXIT_STATUSES:
        return {"state": "exited", "release_slot": True, "status": status,
                "reason": "orca_terminal_status"}
    if status in ALIVE_STATUSES:
        return {"state": "alive", "release_slot": False, "status": status,
                "reason": "orca_active_status"}
    link_status = str((link or {}).get("status") or "").strip().lower()
    if link_status == "worker_done":
        return {"state": "exited", "release_slot": True, "status": status,
                "reason": "worker_done_evidence"}
    if not status and not link_status:
        return {"state": "unknown", "release_slot": False, "status": "",
                "reason": "no_status"}
    return {"state": "unknown", "release_slot": False, "status": status,
            "reason": f"unrecognized_status:{status or link_status}"}


def reconcile(link: dict, *, orca_task: dict | None = None,
              orca_dispatch: dict | None = None,
              ours_status: str = "") -> dict:
    """我方状态机 vs Orca 观测值对账：不一致只记 divergence，不改写状态。"""
    ours = str(ours_status or "").strip().upper()
    orca = ""
    if isinstance(orca_task, dict):
        orca = str(orca_task.get("status") or "").strip().lower()
    elif isinstance(orca_dispatch, dict):
        orca = str(orca_dispatch.get("status") or "").strip().lower()
    ours_terminal = ours in ("COMPLETED", "FAILED", "CLOSED", "CANCELLED")
    live = classify_liveness(link or {}, orca_dispatch)
    events: list[dict] = []
    if ours_terminal and live["state"] == "alive":
        events.append({"kind": "divergence", "code": "ours_terminal_orca_active",
                       "ours": ours, "orca": orca or live.get("status"),
                       "advice": "我方已终态但 Orca 仍显示在跑：以我方为准，"
                                 "不释放/不关闭 Orca 侧资源前先人工确认"})
    if not ours_terminal and live["state"] == "exited":
        events.append({"kind": "divergence", "code": "orca_exited_ours_running",
                       "ours": ours, "orca": orca or live.get("status"),
                       "advice": "Orca worker 已退出但我方未终态：worker_done "
                                 "只是证据，仍须跑 verify_commands/检查/验绿合并"})
    dispatch_status = ""
    if isinstance(orca_dispatch, dict):
        dispatch_status = str(orca_dispatch.get("status") or "").strip().lower()
    if (isinstance(orca_task, dict) and orca and dispatch_status
            and dispatch_status != orca):
        events.append({"kind": "divergence", "code": "orca_task_dispatch_mismatch",
                       "task": orca, "dispatch": dispatch_status,
                       "advice": "Orca task 与 dispatch 状态不一致：以观测为准"
                                 "记录，不改写 Quad 状态"})
    return {"divergence": bool(events), "events": events,
            "ours": ours, "orca": orca, "liveness": live}


__all__ = [
    "DOMAIN", "STATE_NAME", "DEFAULT_STALE_S", "EXIT_STATUSES",
    "ALIVE_STATUSES", "root_dir", "load", "save", "idem_key", "link_for",
    "register_dispatch", "update_link", "execution_binding",
    "prepare_dispatch", "create_dispatch", "wait_for_done",
    "normalize_message", "poll_events", "classify_liveness", "reconcile",
]
