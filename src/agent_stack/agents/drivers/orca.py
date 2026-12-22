"""orca —— 把 stablyai/orca 当可选外部执行后端（设计适配，非代码复制）。

来源与边界
----------
Orca（https://github.com/stablyai/orca，MIT）是桌面 Agent Development
Environment：每任务一个 git worktree + 任意 CLI agent（Claude Code / Codex /
Hermes 等）+ coordinator-worker 编排层（Run / Task / Dispatch / typed inbox /
decision gate）。本驱动只借它的**编排 CLI 契约**，不复制其 TypeScript 代码，
也不把本项目的控制面搬过去：拆分、预算、验证、合并、交付权威仍在本系统，
Orca 在这里只是一个"把这一轮交给外部 worker 并回收 worker_done"的驱动，
与 http / mailbox / api 驱动同级。

已核实的 CLI 语义（Orca 官方文档 docs/cli/orchestration 与 skills/orchestration）：
  · 命令解析：`ORCA_CLI_COMMAND` 环境变量优先；Linux 且不在 Orca 终端内用
    `orca-ide`（裸 `orca` 在 Linux 上通常是 GNOME 屏幕阅读器，绝不能误启）；
    其他平台用 `orca`。opts.command 可显式覆盖（字符串或 argv 列表）。
  · `status --json` 探活；编排层是**实验性**功能，需在 Orca 设置里启用，
    命令面快速变动——生产使用请 pin Orca 版本并跑本驱动的契约测试。
  · `orchestration run-create --objective ...` 建 Run（命名空间 + coordinator
    收件箱）；`task-create --spec ... --task-title ...` 建 Task；
    `worker-start --task <id> --worktree current|new-child --agent <id>` 派
    worker，返回 Dispatch（一次尝试，是 worker_done 的生命周期权威）。
  · `orchestration check --run <id> --json` 取收件箱：默认消费、FIFO，
    `--json` 输出一行 `{"ok":true,"result":{...}}`；失败/未确认退出非零，
    stderr 写 `error: <code>: <message>`。
  · worker 完成发恰好一次 `worker_done`，带 taskId + dispatchId +
    outcome(succeeded|failed) + files-modified；`failed` 只表示 worker 没能
    做完，活做完但结果差仍是 succeeded（问题写在 body 里）。
  · escalation / question 是阻塞类消息：权限提示只有人能批。本驱动只记录进
    meta 并继续等，**绝不擅自 approve**。第十批核源码确认回推命令面存在
    （`orchestration approve|deny --dispatch --prompt <approvalId>
    --reason`，approve 须用户在 Orca 设置开启 coordinator 批准；
    question 回复走 `send --for <messageId>`）：notice 捕获
    approvalId/allowedActions/personOnly/messageId 供 decision gate
    裁决后可选回推（flow 侧开关默认关），驱动本身仍不批准。

与本项目取向的冲突（适配层显式处理，不照搬）：
  · Orca worktree 是文件隔离、不是安全沙箱，worker 仍有进程权限内的文件/
    网络访问；且 Orca 默认给 CLI agent 加跳过确认类参数。本驱动不传任何
    跳权限参数，但也无法替 Orca 内部的 worker 套上本项目的 bwrap
    default-deny 沙箱——因此 orca 驱动只适合可信任务，启用即视为接受
    Orca 的隔离强度，验证与合并仍由本系统在回收后执行。
  · 超时不等于失败：req.timeout 到期只说明本驱动不等了，worker 可能仍在
    Orca 里跑。超时结果带 dispatchId / taskId / runId 供人工恢复，
    不伪装成 worker 失败，更不伪装成功。

失败一律如实返回：Orca 缺失/未运行/编排未启用 rc=1 并写明原因，
绝不静默回退到别的 agent 执行。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from agent_stack.agents.drivers.base import RunRequest, RunResult
from agent_stack.agents.handoff_filter import (
    HandoffPayload, HandoffValidationError, WorkerDoneLedger)
from agent_stack.runtime import shutdown as SHUTDOWN

PROTOCOL = "agent-stack/orca@1"

# flow 层注入的 decision gate 回调（agents 不 import flow，注入反转
# 依赖，同 session.USAGE_SINK 先例）：开关开时 escalation/question
# 经此回调建 gate 阻塞对应 unit 等裁决；None = 未安装，notice 里
# 如实记 gate_error，不假装已建。安装方：decision_gate.
# install_orca_gate_sink（quad_runner 安全点在开关开时调用）。
GATE_SINK = None
TIMEOUT_RC = 124
_WORKTREE_MODES = ("current", "new-child", "new-top-level")
# worker_done 之外的阻塞/通知类消息：记录后继续等，不误判完成。
_NOTICE_TYPES = ("escalation", "question", "heartbeat", "status",
                 "decision_gate", "gate", "ask")


def resolve_command(opts: dict | None = None) -> list[str]:
    """Orca 可执行命令的 argv 前缀。opts.command > env > 平台默认。

    opts.command 可以是字符串（单个可执行名/路径）或 argv 列表
    （如 `[python, fake_orca.py]`，契约测试用）。不做 shell 拆分：
    路径里有空格时请用列表形式，避免误拆。
    """
    opts = dict(opts or {})
    raw = opts.get("command")
    if isinstance(raw, (list, tuple)) and raw:
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    env = str(os.environ.get("ORCA_CLI_COMMAND") or "").strip()
    if env:
        return [env]
    # Linux 裸 `orca` 通常是 GNOME 屏幕阅读器（官方 skill 明示），用 orca-ide。
    return ["orca-ide"] if sys.platform.startswith("linux") else ["orca"]


def _find_id(payload, *keys: str) -> str:
    """在嵌套 dict/list 里按 key 名找第一个非空字符串 id（容忍形状漂移）。

    Orca 编排层是实验性的，`--json` 的 result 形状在快速变动；驱动只认
    id 类字段名，不假设嵌套层级。找不到返回空串，由调用方如实失败。
    """
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in payload.values():
            found = _find_id(value, *keys)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_id(item, *keys)
            if found:
                return found
    return ""


def _messages(payload) -> list[dict]:
    """从 check 的 result 里抠消息列表（messages / delivery.messages / 裸 list）。"""
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    if isinstance(payload, dict):
        for key in ("messages", "mail", "inbox"):
            value = payload.get(key)
            if isinstance(value, list):
                return [m for m in value if isinstance(m, dict)]
        delivery = payload.get("delivery")
        if isinstance(delivery, dict):
            return _messages(delivery)
        if payload.get("type"):
            return [payload]
    return []


def _msg_field(msg: dict, *keys: str) -> str:
    for key in keys:
        value = msg.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _approval_payload(msg: dict) -> dict:
    """escalation 的 approval payload（可能在 payload/approval 嵌套里）。"""
    for key in ("payload", "approval", "approvalPayload"):
        value = msg.get(key)
        if isinstance(value, dict) and (
                value.get("approvalId") or value.get("allowedActions")):
            return value
    return msg


def _allowed_actions(msg: dict) -> list[str]:
    value = _approval_payload(msg).get("allowedActions")
    if isinstance(value, list):
        return [str(a) for a in value if str(a) in ("allow", "deny")]
    return []


def _person_only(msg: dict) -> bool:
    return _approval_payload(msg).get("personOnly") is True


def _msg_files(msg: dict) -> list[str]:
    """worker_done 的 files-modified：可能是列表，也可能是逗号/换行分隔串。"""
    for key in ("filesModified", "files-modified", "files_modified", "files"):
        value = msg.get(key)
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        if isinstance(value, str) and value.strip():
            parts = value.replace("\n", ",").split(",")
            return [p.strip() for p in parts if p.strip()]
    return []


class OrcaDriver:
    """Orca 编排驱动。`run()` 同步派 worker 并轮询收件箱直到 worker_done。

    opts:
      command         Orca 命令（字符串或 argv 列表）；缺省按 resolve_command
      agent           Orca agent id（claude/codex/...）；缺省用 req.model，
                      再缺省不传 --agent（用 Orca 自己的默认）
      worktree        current（默认）/ new-child / new-top-level
      model           透传 --model（仅部分 agent 支持，Orca 自己校验）
      poll_s          check 轮询间隔秒（默认 2）
      command_timeout_s  单条 Orca 命令超时秒（默认 30）
      timeout_s       req.timeout 为 0 时的整体等待上限（默认 3600）
      decision_gate   escalation/question 自动建 decision gate；
                      缺省读环境变量 AGENT_STACK_DECISION_GATE，
                      默认关。建 gate 只阻塞后续派发等裁决，
                      本驱动仍不擅自 approve Orca 侧权限提示。
    """

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.command = resolve_command(opts)
        self.agent = str(opts.get("agent") or "").strip()
        worktree = str(opts.get("worktree") or "current").strip()
        self.worktree = worktree if worktree in _WORKTREE_MODES else "current"
        self.model = str(opts.get("model") or "").strip()
        self.poll_s = max(0.05, float(opts.get("poll_s") or 2.0))
        self.command_timeout_s = max(1, int(opts.get("command_timeout_s") or 30))
        self.timeout_s = max(1, int(opts.get("timeout_s") or 3600))
        if "decision_gate" in opts:
            self.decision_gate = bool(opts.get("decision_gate"))
        else:
            self.decision_gate = os.environ.get(
                "AGENT_STACK_DECISION_GATE", "").strip().lower() \
                in ("1", "on", "true", "yes")
        # 本实例已建 gate 的 notice 指纹：同一 escalation 在一轮
        # run 内被重复投递只调一次 sink（sink 侧另有 dedupe_key
        # 跨实例防重复，两层都防）。
        self._gate_seen: set[str] = set()
        # worker_done 恰好一次账本（协议层 WorkerDoneLedger）：同一
        # task_id+dispatch_id 重复投递只认第一次，重复的记进 meta
        # 不重复映射结果。账本随驱动实例存活，跨 run() 也去重。
        self._done_ledger = WorkerDoneLedger()

    # ── 子进程原语 ────────────────────────────────────────────────
    def _call(self, args: list[str], cwd, timeout_s: float) -> tuple[int, dict, str]:
        """跑一条 Orca 命令，返回 (rc, 解析后的 JSON dict, 错误说明)。

        argv 列表不用 shell；每条命令都带超时。stdout 不是 JSON 时
        如实报错并带回原文片段，不猜形状。
        """
        argv = [*self.command, *args]
        try:
            proc = subprocess.run(
                argv, cwd=str(cwd), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=max(1.0, timeout_s))
        except FileNotFoundError:
            return 1, {}, (f"Orca 命令不存在：{self.command[0]!r}"
                           "（未安装 Orca，或 Linux 上命令应为 orca-ide；"
                           "可用驱动 opts.command 显式指定）")
        except subprocess.TimeoutExpired:
            return 1, {}, (f"Orca 命令超时（{timeout_s:.0f}s）："
                           f"{' '.join(args[:3])}")
        except OSError as exc:
            return 1, {}, f"Orca 命令启动失败：{type(exc).__name__}: {exc}"
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr or (proc.stdout or "").strip()
            return proc.returncode, {}, (
                f"Orca 命令失败（rc={proc.returncode}）："
                f"{' '.join(args[:3])} → {detail[:500] or '无输出'}")
        text = (proc.stdout or "").strip()
        if not text:
            return 0, {}, ""
        # --json 是一行 JSON；容忍前面混入的提示行，取最后一行可解析的。
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except ValueError:  # noqa: swallow（提示行不是 JSON 就跳过；全行都解析不了时下面如实报错）
                continue
            if isinstance(data, dict):
                if data.get("ok") is False:
                    err = data.get("error")
                    detail = (err if isinstance(err, str)
                              else json.dumps(err, ensure_ascii=False))
                    return 1, data, f"Orca 返回 ok=false：{detail[:500]}"
                result = data.get("result")
                return 0, result if isinstance(result, dict) else data, ""
        return 1, {}, f"Orca 输出不是 JSON（命令面可能已变动）：{text[:300]}"

    def _maybe_gate(self, notice: dict, req: RunRequest) -> None:
        """escalation/question → decision gate（开关开时）。

        结果写回 notice（gate_id/gate_result 或 gate_error），
        建 gate 失败不判 worker 失败：它仍在等，失败原因留痕
        供上层发现，而不是把阻塞信号吞掉或误判完成。
        """
        if not self.decision_gate \
                or notice.get("type") not in ("escalation", "question"):
            return
        fingerprint = "|".join(str(notice.get(k) or "") for k in
                               ("task_id", "dispatch_id", "type",
                                "subject", "body"))
        if fingerprint in self._gate_seen:
            notice["gate_result"] = "duplicate_notice"
            return
        self._gate_seen.add(fingerprint)
        if GATE_SINK is None:
            notice["gate_error"] = (
                "decision gate 开关已开但 GATE_SINK 未安装"
                "（flow 层 install_orca_gate_sink 未调用），未建 gate")
            return
        try:
            out = GATE_SINK(dict(notice),
                            {"topic": req.topic, "key": req.key,
                             "role": req.role}) or {}
        except Exception as exc:  # noqa: BLE001（建 gate 失败留痕，不判 worker 失败）
            notice["gate_error"] = f"{type(exc).__name__}: {exc}"[:300]
            return
        gate = out.get("gate") or {}
        if out.get("ok") and gate.get("gate_id"):
            notice["gate_id"] = gate["gate_id"]
            notice["gate_result"] = str(out.get("result") or "ok")
        else:
            notice["gate_error"] = str(
                out.get("why") or "建 gate 失败（无原因）")[:300]

    def _fail(self, started: float, error: str, meta: dict,
              rc: int = 1) -> RunResult:
        return RunResult(rc=rc, error=error,
                         elapsed=round(time.time() - started, 1),
                         meta={"protocol": PROTOCOL, **meta})

    # ── 主流程 ────────────────────────────────────────────────────
    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        timeout = int(req.timeout or self.timeout_s)
        deadline = started + timeout
        meta: dict = {"command": self.command[0], "agent": self.agent,
                      "worktree": self.worktree}

        def budget() -> float:
            return min(self.command_timeout_s, max(1.0, deadline - time.time()))

        # 1) 探活：Orca 没跑/编排未启用在这里就如实失败，不派活。
        rc, _status, err = self._call(["status", "--json"], req.cwd, budget())
        if rc != 0:
            return self._fail(
                started,
                f"Orca 不可用，未派发任何工作：{err}"
                "（确认 Orca 桌面端在运行且实验性编排已启用）", meta)

        # 2) 建 Run + Task。objective/spec 带角色与提示词全文：
        #    worker 的 spec 就是这一轮的任务书，不截断。
        title = f"{req.role}: {req.prompt.strip().splitlines()[0][:80]}" \
            if req.prompt.strip() else req.role
        rc, run_payload, err = self._call(
            ["orchestration", "run-create", "--objective", title, "--json"],
            req.cwd, budget())
        if rc != 0:
            return self._fail(started, f"Orca run-create 失败：{err}", meta)
        run_id = _find_id(run_payload, "runId", "run_id", "id")
        if not run_id:
            return self._fail(
                started, "Orca run-create 未返回 run id（命令面可能已变动）",
                meta)
        meta["run_id"] = run_id

        rc, task_payload, err = self._call(
            ["orchestration", "task-create", "--spec", req.prompt,
             "--task-title", title, "--json"], req.cwd, budget())
        if rc != 0:
            return self._fail(started, f"Orca task-create 失败：{err}", meta)
        task_id = _find_id(task_payload, "taskId", "task_id", "id")
        if not task_id:
            return self._fail(
                started, "Orca task-create 未返回 task id（命令面可能已变动）",
                meta)
        meta["task_id"] = task_id

        # 3) 派 worker。不传任何跳权限参数（见模块 docstring 的冲突说明）。
        agent = self.agent or str(req.model or "").strip()
        start_args = ["orchestration", "worker-start", "--task", task_id,
                      "--worktree", self.worktree]
        if self.worktree != "current":
            start_args += ["--name", f"{req.role}-{task_id[-8:]}"]
        if agent:
            start_args += ["--agent", agent]
            meta["agent"] = agent
        if self.model:
            start_args += ["--model", self.model]
        start_args.append("--json")
        rc, start_payload, err = self._call(start_args, req.cwd, budget())
        if rc != 0:
            return self._fail(started, f"Orca worker-start 失败：{err}", meta)
        dispatch_id = _find_id(start_payload, "dispatchId", "dispatch_id", "id")
        if dispatch_id:
            meta["dispatch_id"] = dispatch_id

        # 4) 轮询收件箱直到匹配 taskId 的 worker_done / 超时 / 停机。
        notices: list[dict] = []
        duplicates: list[dict] = []
        while True:
            if SHUTDOWN.requested():
                return RunResult(
                    rc=SHUTDOWN.STOPPED_RC, stopped=True,
                    error=(f"停止中：Orca worker 可能仍在跑"
                           f"（task={task_id} dispatch={dispatch_id or '?'}），"
                           "等待方退出"),
                    elapsed=round(time.time() - started, 1),
                    meta={"protocol": PROTOCOL, **meta, "notices": notices})
            rc, payload, err = self._call(
                ["orchestration", "check", "--run", run_id, "--json"],
                req.cwd, budget())
            if rc == 0:
                accepted: dict | None = None
                fallback: dict | None = None
                for msg in _messages(payload):
                    mtype = _msg_field(msg, "type")
                    mtid = _msg_field(msg, "taskId", "task_id", "task-id")
                    if mtype == "worker_done" and mtid in ("", task_id):
                        # 恰好一次：同批/跨批重复投递只认第一次认领，
                        # 重复的记进 meta，不重复映射结果（哪怕重复
                        # 那条 outcome 不同也不翻案）。无 dispatch id
                        # 时无法组幂等键，保持旧口径直接认（_done 仍
                        # 校验 outcome，不伪造成功）。
                        mdid = _msg_field(msg, "dispatchId", "dispatch_id") \
                            or dispatch_id
                        claimed = True
                        if mdid:
                            try:
                                claimed = self._done_ledger.claim(
                                    HandoffPayload(
                                        task_id=mtid or task_id,
                                        dispatch_id=mdid,
                                        outcome=_msg_field(
                                            msg, "outcome").lower()
                                        or "succeeded"))
                            except HandoffValidationError:
                                # outcome 非二值等非法完成信号：不占
                                # 幂等键、也不挡后续合法信号；整批
                                # 没有合法认领时才交给 _done 判失败。
                                if fallback is None:
                                    fallback = msg
                                continue
                        if claimed and accepted is None:
                            accepted = msg
                        else:
                            duplicates.append({
                                "task_id": mtid or task_id,
                                "dispatch_id": mdid,
                                "outcome": _msg_field(msg, "outcome"),
                                "subject": _msg_field(msg, "subject")})
                        continue
                    if mtype in _NOTICE_TYPES or mtype:
                        # escalation/question 等：记录后继续等，绝不擅自批准，
                        # 也绝不把通知误判成完成。
                        notice = {
                            "type": mtype or "unknown",
                            "subject": _msg_field(msg, "subject"),
                            "body": _msg_field(msg, "body")[:500],
                            "task_id": mtid,
                            "dispatch_id": _msg_field(
                                msg, "dispatchId", "dispatch_id"),
                            # 回推定位字段（第十批）：escalation 的
                            # approval payload 可能嵌在 payload 里，
                            # _find_id 容忍形状漂移；缺失留空，
                            # gate 回推时记 unsupported 不猜。
                            "approval_id": _find_id(
                                msg, "approvalId", "approval_id"),
                            "allowed_actions": _allowed_actions(msg),
                            "person_only": _person_only(msg),
                            "message_id": _msg_field(
                                msg, "messageId", "message_id", "id"),
                            "thread_id": _msg_field(
                                msg, "threadId", "thread_id")}
                        self._maybe_gate(notice, req)
                        notices.append(notice)
                chosen = accepted if accepted is not None else fallback
                if chosen is not None:
                    return self._done(
                        started, req, chosen,
                        {**meta, "duplicate_worker_done": duplicates},
                        notices, dispatch_id)
            # check 失败（runtime 重启等瞬时故障）不立即判死：等到整体超时
            # 再如实报最后一次错误；worker 可能已经干完了。
            if time.time() >= deadline:
                detail = f"；最后一次 check 错误：{err}" if rc != 0 else ""
                return self._fail(
                    started,
                    f"等待 Orca worker_done 超时（{timeout}s）："
                    f"task={task_id} dispatch={dispatch_id or '?'} run={run_id}；"
                    "超时不等于 worker 失败，它可能仍在 Orca 里跑，"
                    f"可用 dispatch id 在 Orca 里恢复查看{detail}",
                    {**meta, "notices": notices}, rc=TIMEOUT_RC)
            time.sleep(min(self.poll_s, max(0.05, deadline - time.time())))

    def _done(self, started: float, req: RunRequest, msg: dict, meta: dict,
              notices: list[dict], dispatch_id: str) -> RunResult:
        outcome = _msg_field(msg, "outcome").lower()
        body = _msg_field(msg, "body")
        subject = _msg_field(msg, "subject")
        out = "\n".join(x for x in (subject, body) if x)
        done_meta = {"protocol": PROTOCOL, **meta, "notices": notices,
                     "outcome": outcome or "unknown",
                     "dispatch_id": _msg_field(msg, "dispatchId",
                                               "dispatch_id") or dispatch_id}
        if outcome == "failed":
            return RunResult(
                rc=1, out=out,
                error=f"Orca worker 报告 failed：{body[:500] or subject}",
                elapsed=round(time.time() - started, 1), meta=done_meta)
        if outcome != "succeeded":
            # outcome 缺失/未知不算成功：失败不是成功，读不到的数不编。
            return RunResult(
                rc=1, out=out,
                error=f"Orca worker_done 的 outcome 不是 succeeded：{outcome!r}",
                elapsed=round(time.time() - started, 1), meta=done_meta)
        return RunResult(
            rc=0, out=out, model=self.model or str(req.model or ""),
            files=_msg_files(msg),
            elapsed=round(time.time() - started, 1), meta=done_meta)


__all__ = ["OrcaDriver", "PROTOCOL", "TIMEOUT_RC", "resolve_command"]
