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

只读查询面（第二十三批，按 2026-12-22 版官方编排文档核实）：
  · 有：`orchestration task-list`、`dispatch-show --task <id>`、
    `worker-show --dispatch <id>`、`worker-read --dispatch <id>
    --limit N`、`check --run <id> --peek`（不消费收件箱）。
  · **没有** `task-get`：get_task 用 task-list 过滤 + dispatch-show 组合，
    workers(task_ids) 逐 task 聚合 dispatch-show，明示是派生不是 Orca
    原生列表（1.4.321 已新增 `worker-list`，本驱动保留派生面兼容旧版）。
  · Task 状态词表（文档）：pending/ready/dispatched/completed/
    failed/blocked。查询形状从严：缺 id、状态不在词表、列表元素
    非 dict 一律抛 OrcaQueryError，不猜不补默认值冒充读到了。

版本 pin 与契约漂移（第四十七批 + 2026-12-26 真机联调）：
  · 本驱动核实的是 2026-12-22 版官方编排文档的命令面；2026-12-26 在
    macOS /Applications/Orca.app **1.4.321** 上做了隔离 headless serve
    联调，实测通过：`status --json`（多行 pretty JSON，`result.runtime.
    reachable` 判活）、`orchestration run-create`、`task-create --run`、
    `task-list --run`、`dispatch-show`（未派发时 `result.dispatch=null`）、
    `check --run --peek`。真机差异已修：编排写命令必须有调用方终端身份
    （`ORCA_TERMINAL_HANDLE` 或 `--from <handle>`；驱动用 opts.
    terminal_handle 或同名 env 给每个子进程注入）；`worker-start` 必须
    `--agent <id>` 或 `--terminal <handle>` 二选一；`task-create` 传
    `--run`。`worker-start` 真派真实 agent 未做真机联调（避免真模型调用），
    仍以假 CLI 契约测试 + 命令面 schema 为准。
  · 仍不编造默认 pin：部署方把实测通过契约测试的版本写进
    opts.pinned_version 或环境变量
    AGENT_STACK_ORCA_PINNED_VERSION，驱动/doctor 探测
    `orca --version` 与 pin 比对：一致 match、不一致 drift、
    未 pin unpinned、探不到/解析不出 unknown、命令缺失
    unavailable——除 match 外一律明说警告进 meta/doctor
    warnings，不静默当没事。漂移只警告不拦派发（pin 是
    契约证据标记，不是兼容性证明；真不兼容会在命令面
    如实失败），opts.version_check=false 可关探测（状态
    明示 disabled）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

from agent_stack.agents.drivers.base import RunRequest, RunResult
from agent_stack.agents.handoff_filter import (
    HandoffPayload, HandoffValidationError, WorkerDoneLedger)
from agent_stack.runtime import shutdown as SHUTDOWN

PROTOCOL = "agent-stack/orca@1"
# 命令面核实依据：2026-12-22 版官方编排文档。不是发布版本号，
# 不冒充 pin；pin 由部署方实测后经 opts/env 声明（见模块头）。
VERIFIED_COMMAND_SURFACE = "2026-12-22"
#: 2026-12-26 真机联调核实版本（macOS /Applications/Orca.app 1.4.321）：
#: status --json（多行 pretty JSON，result.runtime.reachable 判活）、
#: run-create / task-create --run / task-list --run / dispatch-show（未派发
#: 时 result.dispatch=null）/ check --run --peek 均实测通过；编排写命令需要
#: 调用方终端身份（ORCA_TERMINAL_HANDLE 或 --from <handle>，见下）。
VERIFIED_REAL_VERSION = "1.4.321"
#: 调用方终端身份环境变量（真机 1.4.321 编排写命令必需）：外部 coordinator
#: 用 `orca terminal create --worktree <wt> --command "sleep ..."` 拿到 handle
#: 后写进 opts.terminal_handle 或该 env；驱动每个子进程都会带上它。
TERMINAL_HANDLE_ENV = "ORCA_TERMINAL_HANDLE"
PINNED_VERSION_ENV = "AGENT_STACK_ORCA_PINNED_VERSION"
_VERSION_RE = re.compile(
    r"v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")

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


def parse_orca_version(text: str) -> str:
    """从 --version 输出抠版本号：JSON {"version":...} 或裸 semver。

    解析不出返回空串——调用方报 unknown，不猜版本。
    """
    text = str(text or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:  # noqa: swallow（非 JSON 行走裸 semver 路径）
                data = None
            if isinstance(data, dict):
                for key in ("version", "orcaVersion", "appVersion"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        m = _VERSION_RE.search(value)
                        return m.group(1) if m else value.strip()
    m = _VERSION_RE.search(text)
    return m.group(1) if m else ""


def _norm_version(value: str) -> str:
    return str(value or "").strip().lstrip("vV")


def probe_orca_version(command, pinned: str = "",
                       timeout_s: float = 10.0, cwd=None) -> dict:
    """探测 `orca --version` 并与 pin 比对（只读、带超时）。

    status: match / drift / unpinned / unknown / unavailable。
    除 match 外 warning 明说原因；detected_version 探不到写
    None 不写空串冒充。命令缺失 unavailable（可选依赖缺失
    本身由调用方决定是否警告）。
    """
    argv = [str(x) for x in (command or []) if str(x).strip()]
    pinned = _norm_version(pinned)
    state = {"command": argv[0] if argv else "",
             "pinned_version": pinned or None,
             "detected_version": None, "status": "unknown",
             "warning": "",
             "verified_command_surface": VERIFIED_COMMAND_SURFACE,
             "raw": ""}
    if not argv:
        state["status"] = "unavailable"
        state["warning"] = "Orca 命令未解析出可执行名，版本未知"
        return state
    try:
        run_argv = [*argv, "--version"]
        if os.name == "nt" and argv[0].lower().endswith(
                (".bat", ".cmd")):
            run_argv = [os.environ.get("COMSPEC", "cmd.exe"),
                        "/c", *run_argv]
        proc = subprocess.run(
            run_argv, cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=max(1.0, timeout_s))
    except FileNotFoundError:
        state["status"] = "unavailable"
        state["warning"] = f"Orca 命令不存在：{argv[0]!r}，版本未知"
        return state
    except subprocess.TimeoutExpired:
        state["warning"] = "Orca --version 探测超时，版本未知"
        return state
    except OSError as exc:
        state["warning"] = (f"Orca --version 启动失败："
                            f"{type(exc).__name__}: {exc}")
        return state
    raw = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    state["raw"] = raw[:200]
    detected = parse_orca_version(raw)
    if not detected:
        state["warning"] = (
            f"Orca --version 输出解析不出版本号（rc={proc.returncode}）："
            f"{raw[:120] or '无输出'}；命令面按 "
            f"{VERIFIED_COMMAND_SURFACE} 版文档核实，漂移无从比对")
        return state
    state["detected_version"] = _norm_version(detected)
    if not pinned:
        state["status"] = "unpinned"
        state["warning"] = (
            f"Orca 版本未 pin（探测到 {state['detected_version']}）："
            f"命令面按 {VERIFIED_COMMAND_SURFACE} 版文档核实、"
            "真桌面端未联调；实测通过契约测试后把版本写进 "
            f"{PINNED_VERSION_ENV} 或驱动 opts.pinned_version")
    elif _norm_version(detected) == pinned:
        state["status"] = "match"
    else:
        state["status"] = "drift"
        state["warning"] = (
            f"Orca 版本漂移：pin {pinned}、探测到 "
            f"{state['detected_version']}；编排命令面实验性快速"
            "变动，升级/降级后先跑本驱动契约测试再更新 pin")
    return state


def _parse_json_payload(text: str) -> tuple[dict | None, str]:
    """解析 Orca `--json` 输出：整段 loads → 扫描 `{` raw_decode（兼容多行/提示行）。"""
    raw = str(text or "").strip()
    if not raw:
        return None, ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data, ""
    except ValueError:  # noqa: swallow（非单一 JSON：下面逐对象扫描）
        pass
    decoder = json.JSONDecoder()
    found: dict | None = None
    idx = 0
    while True:
        pos = raw.find("{", idx)
        if pos < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw[pos:])
            if isinstance(obj, dict):
                found = obj
            idx = pos + max(1, int(end))
        except ValueError:  # noqa: swallow（这个 `{` 不是 JSON 起点：后移继续找）
            idx = pos + 1
    return (found, "") if found is not None else (None, raw)


def _status_unavailable_reason(payload) -> str:
    """从 `status --json` 结果判 Orca runtime 是否真的可达（真机 1.4.321 形状）。

    老版本/假 CLI 没有 `runtime` 字段时返回空串（不误判不可用）。
    """
    if not isinstance(payload, dict):
        return ""
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict):
        return ""
    if runtime.get("reachable") is False:
        state = str(runtime.get("state") or "unknown")
        return f"runtime unreachable（state={state}）"
    state = str(runtime.get("state") or "").strip().lower()
    if state in ("not_running", "unavailable", "error", "stopped"):
        return f"runtime state={state}"
    return ""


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
      agent           Orca agent id（claude/codex/...）；缺省用 req.model；
                      真机 1.4.321 要求与 terminal 二选一，都没有时 fail-fast
      terminal        已有终端 handle（worker-start --terminal；与 agent 二选一）
      terminal_handle coordinator 调用方身份（ORCA_TERMINAL_HANDLE；真机编排
                      写命令必需；可用 `orca terminal create` 获取）
      worktree        current（默认）/ new-child / new-top-level
      model           透传 --model（仅部分 agent 支持，Orca 自己校验）
      poll_s          check 轮询间隔秒（默认 2）
      command_timeout_s  单条 Orca 命令超时秒（默认 30）
      timeout_s       req.timeout 为 0 时的整体等待上限（默认 3600）
      pinned_version  实测通过的 Orca 版本 pin；缺省读环境变量
                      AGENT_STACK_ORCA_PINNED_VERSION，再缺省未 pin
                      （明说警告，不编造默认版本）
      version_check   是否探测 --version 比对 pin（默认开；
                      false 时状态明示 disabled）
      decision_gate   escalation/question 自动建 decision gate；
                      缺省读环境变量 AGENT_STACK_DECISION_GATE，
                      默认开（显式 off 才关，与 decision_gate 一致）。
                      建 gate 只阻塞后续派发等裁决，
                      本驱动仍不擅自 approve Orca 侧权限提示。
    """

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.command = resolve_command(opts)
        self.agent = str(opts.get("agent") or "").strip()
        # 已有终端 handle（--terminal）；与 agent 二选一，真机 1.4.321 要求
        # worker-start 必须给其一。
        self.terminal = str(opts.get("terminal") or "").strip()
        # coordinator 调用方身份（env ORCA_TERMINAL_HANDLE / opts.terminal_handle）。
        self.terminal_handle = str(
            opts.get("terminal_handle") or opts.get("from_handle")
            or os.environ.get(TERMINAL_HANDLE_ENV) or "").strip()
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
                not in ("0", "off", "false", "no")
        # 本实例已建 gate 的 notice 指纹：同一 escalation 在一轮
        # run 内被重复投递只调一次 sink（sink 侧另有 dedupe_key
        # 跨实例防重复，两层都防）。
        self._gate_seen: set[str] = set()
        # worker_done 恰好一次账本（协议层 WorkerDoneLedger）：同一
        # task_id+dispatch_id 重复投递只认第一次，重复的记进 meta
        # 不重复映射结果。账本随驱动实例存活，跨 run() 也去重。
        self._done_ledger = WorkerDoneLedger()
        self.pinned_version = _norm_version(
            opts.get("pinned_version")
            or os.environ.get(PINNED_VERSION_ENV) or "")
        self.version_check = opts.get("version_check", True) is not False
        self._version_state: dict | None = None

    def version_state(self, cwd=None) -> dict:
        """版本 pin 状态（实例内缓存，只探一次）。"""
        if self._version_state is None:
            if not self.version_check:
                self._version_state = {
                    "command": self.command[0],
                    "pinned_version": self.pinned_version or None,
                    "detected_version": None, "status": "disabled",
                    "warning": "版本探测已被 opts.version_check=false 关闭",
                    "verified_command_surface":
                        VERIFIED_COMMAND_SURFACE, "raw": ""}
            else:
                self._version_state = probe_orca_version(
                    self.command, self.pinned_version,
                    timeout_s=self.command_timeout_s, cwd=cwd)
        return dict(self._version_state)

    # ── 子进程原语 ────────────────────────────────────────────────
    def _call(self, args: list[str], cwd, timeout_s: float) -> tuple[int, dict, str]:
        """跑一条 Orca 命令，返回 (rc, 解析后的 JSON dict, 错误说明)。

        argv 列表不用 shell；每条命令都带超时。stdout 不是 JSON 时
        如实报错并带回原文片段，不猜形状。
        真机 1.4.321 的 `--json` 多为多行 pretty JSON（status/task-list 等），
        解析先整体 loads，再退回扫描 `{` 用 raw_decode（兼容前缀提示行）。
        配置了 coordinator 终端身份时每个子进程带 ORCA_TERMINAL_HANDLE。
        """
        argv = [*self.command, *args]
        env = None
        if self.terminal_handle:
            env = dict(os.environ)
            env[TERMINAL_HANDLE_ENV] = self.terminal_handle
        try:
            proc = subprocess.run(
                argv, cwd=str(cwd), capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env,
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
        data, bad = _parse_json_payload(text)
        if data is not None:
            if data.get("ok") is False:
                err = data.get("error")
                detail = (err if isinstance(err, str)
                          else json.dumps(err, ensure_ascii=False))
                return 1, data, f"Orca 返回 ok=false：{detail[:500]}"
            result = data.get("result")
            return 0, result if isinstance(result, dict) else data, ""
        return 1, {}, f"Orca 输出不是 JSON（命令面可能已变动）：{(bad or text)[:300]}"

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
    def _start_run_task(self, started: float, req: RunRequest, title: str,
                        meta: dict, budget):
        """建 Run + Task；成功返回 (run_id, task_id)，失败返回 RunResult。"""
        # 2) 建 Run + Task。objective/spec 带角色与提示词全文：
        #    worker 的 spec 就是这一轮的任务书，不截断。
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
             "--task-title", title, "--run", run_id, "--json"],
            req.cwd, budget())
        if rc != 0:
            return self._fail(started, f"Orca task-create 失败：{err}", meta)
        task_id = _find_id(task_payload, "taskId", "task_id", "id")
        if not task_id:
            return self._fail(
                started, "Orca task-create 未返回 task id（命令面可能已变动）",
                meta)
        meta["task_id"] = task_id
        return run_id, task_id

    def _dispatch_worker(self, started: float, req: RunRequest, task_id: str,
                         run_id: str, meta: dict, agent: str, budget):
        """派 worker；成功返回 dispatch_id（可能为空串），失败返回 RunResult。"""
        # 3) 派 worker。不传任何跳权限参数（见模块 docstring 的冲突说明）。
        start_args = ["orchestration", "worker-start", "--task", task_id,
                      "--worktree", self.worktree, "--run", run_id]
        if self.worktree != "current":
            start_args += ["--name", f"{req.role}-{task_id[-8:]}"]
        if agent:
            start_args += ["--agent", agent]
            meta["agent"] = agent
        else:
            start_args += ["--terminal", self.terminal]
            meta["terminal"] = self.terminal
        if self.model:
            start_args += ["--model", self.model]
        start_args.append("--json")
        rc, start_payload, err = self._call(start_args, req.cwd, budget())
        if rc != 0:
            return self._fail(started, f"Orca worker-start 失败：{err}", meta)
        dispatch_id = _find_id(start_payload, "dispatchId", "dispatch_id", "id")
        if dispatch_id:
            meta["dispatch_id"] = dispatch_id
        return dispatch_id

    def _claim_done(self, msg: dict, task_id: str, dispatch_id: str,
                    fallback: dict | None):
        """认领一条 worker_done；返回 (可接受消息|None, fallback, 重复记录|None)。"""
        mtid = _msg_field(msg, "taskId", "task_id", "task-id")
        # 恰好一次：同批/跨批重复投递只认第一次认领，
        # 重复的记进 meta，不重复映射结果（哪怕重复
        # 那条 outcome 不同也不翻案）。无 dispatch id
        # 时无法组幂等键，保持旧口径直接认（_done 仍
        # 校验 outcome，不伪造成功）。
        mdid = _msg_field(msg, "dispatchId", "dispatch_id") or dispatch_id
        claimed = True
        if mdid:
            try:
                claimed = self._done_ledger.claim(
                    HandoffPayload(
                        task_id=mtid or task_id,
                        dispatch_id=mdid,
                        outcome=_msg_field(msg, "outcome").lower()
                        or "succeeded"))
            except HandoffValidationError:
                # outcome 非二值等非法完成信号：不占
                # 幂等键、也不挡后续合法信号；整批
                # 没有合法认领时才交给 _done 判失败。
                if fallback is None:
                    fallback = msg
                return None, fallback, None
        dup = {"task_id": mtid or task_id, "dispatch_id": mdid,
               "outcome": _msg_field(msg, "outcome"),
               "subject": _msg_field(msg, "subject")}
        if claimed:
            return msg, fallback, dup
        return None, fallback, dup

    def _notice_record(self, msg: dict, mtype: str, mtid: str) -> dict:
        return {
            "type": mtype or "unknown",
            "subject": _msg_field(msg, "subject"),
            "body": _msg_field(msg, "body")[:500],
            "task_id": mtid,
            "dispatch_id": _msg_field(msg, "dispatchId", "dispatch_id"),
            # 回推定位字段（第十批）：escalation 的
            # approval payload 可能嵌在 payload 里，
            # _find_id 容忍形状漂移；缺失留空，
            # gate 回推时记 unsupported 不猜。
            "approval_id": _find_id(msg, "approvalId", "approval_id"),
            "allowed_actions": _allowed_actions(msg),
            "person_only": _person_only(msg),
            "message_id": _msg_field(msg, "messageId", "message_id", "id"),
            "thread_id": _msg_field(msg, "threadId", "thread_id")}

    def _poll_inbox(self, started: float, req: RunRequest, run_id: str,
                    task_id: str, dispatch_id: str, meta: dict,
                    deadline: float, timeout: int, budget) -> RunResult:
        """轮询收件箱直到匹配 taskId 的 worker_done / 超时 / 停机。"""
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
                        candidate, fallback, dup = self._claim_done(
                            msg, task_id, dispatch_id, fallback)
                        if candidate is not None and accepted is None:
                            accepted = candidate
                        elif dup is not None:
                            duplicates.append(dup)
                        continue
                    if mtype in _NOTICE_TYPES or mtype:
                        # escalation/question 等：记录后继续等，绝不擅自批准，
                        # 也绝不把通知误判成完成。
                        notice = self._notice_record(msg, mtype, mtid)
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

    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        timeout = int(req.timeout or self.timeout_s)
        deadline = started + timeout
        meta: dict = {"command": self.command[0], "agent": self.agent,
                      "worktree": self.worktree}
        # 版本 pin 探测：漂移/未 pin/未知明说进 meta，不静默；
        # 只警告不拦派发（命令面真不兼容会在下面如实失败）。
        vstate = self.version_state(req.cwd)
        meta["orca_version"] = vstate
        if vstate["warning"]:
            meta["orca_version_warning"] = vstate["warning"]

        def budget() -> float:
            return min(self.command_timeout_s, max(1.0, deadline - time.time()))

        agent = self.agent or str(req.model or "").strip()
        if not agent and not self.terminal:
            # 真机 1.4.321 的 worker-start 要求 --agent 或 --terminal 二选一。
            return self._fail(
                started,
                "Orca worker-start 需要 --agent 或 --terminal（真机 1.4.321 "
                "要求二选一）：在驱动 opts.agent 或 req.model 指定 Orca "
                "agent id（如 codex/claude），或 opts.terminal 指定已有终端 handle",
                meta)

        # 1) 探活：Orca 没跑/编排未启用在这里就如实失败，不派活。
        rc, status_payload, err = self._call(
            ["status", "--json"], req.cwd, budget())
        if rc != 0:
            return self._fail(
                started,
                f"Orca 不可用，未派发任何工作：{err}"
                "（确认 Orca 桌面端/headless serve 在运行且实验性编排已启用）",
                meta)
        why = _status_unavailable_reason(status_payload)
        if why:
            return self._fail(
                started,
                f"Orca 不可用，未派发任何工作：{why}"
                "（确认 Orca 桌面端/headless serve 在运行且实验性编排已启用）",
                meta)

        title = f"{req.role}: {req.prompt.strip().splitlines()[0][:80]}" \
            if req.prompt.strip() else req.role
        started_ids = self._start_run_task(started, req, title, meta, budget)
        if isinstance(started_ids, RunResult):
            return started_ids
        run_id, task_id = started_ids
        dispatched = self._dispatch_worker(
            started, req, task_id, run_id, meta, agent, budget)
        if isinstance(dispatched, RunResult):
            return dispatched
        dispatch_id = dispatched
        return self._poll_inbox(started, req, run_id, task_id, dispatch_id,
                                meta, deadline, timeout, budget)

    # ── 只读查询（第二十三批，命令面核实见模块 docstring）──────
    def list_tasks(self, cwd=None, run_id: str = "") -> list[dict]:
        return _list_tasks(self, cwd, run_id)

    def get_task(self, task_id: str, cwd=None) -> dict:
        return _get_task(self, task_id, cwd)

    def get_dispatch(self, task_id: str, cwd=None) -> dict:
        return _get_dispatch(self, task_id, cwd)

    def get_worker(self, dispatch_id: str, cwd=None) -> dict:
        return _get_worker(self, dispatch_id, cwd)

    def read_worker(self, dispatch_id: str, limit: int = 50,
                    cwd=None) -> dict:
        return _read_worker(self, dispatch_id, limit, cwd)

    def workers(self, task_ids, cwd=None) -> list[dict]:
        return _workers(self, task_ids, cwd)

    def peek_inbox(self, run_id: str, cwd=None) -> list[dict]:
        return _peek_inbox(self, run_id, cwd)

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


class OrcaQueryError(RuntimeError):
    """只读查询失败：命令失败/目标不存在/返回形状不合契约。

    与 run() 的 RunResult 口径不同：查询没有"部分成功"，读不到
    就抛，调用方不许拿空表冒充"没有任务"。
    """


_TASK_STATUSES = ("pending", "ready", "dispatched", "completed",
                  "failed", "blocked")
# 公开别名：控制台投影按词表补零计数用，词表只有一个事实源。
TASK_STATUSES = _TASK_STATUSES


def _unwrap(payload: dict, *keys: str) -> dict:
    """result 里单实体可能包一层 {task:{...}}/{dispatch:{...}}，只拆已知键。"""
    for key in keys:
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return payload


def _entity_list(payload: dict, *keys: str) -> list:
    """从 result 抠实体列表：已知键的 list，或 result 本身是 list 的信封。"""
    inner = payload.get("result")
    if isinstance(inner, list):
        return inner
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value
    raise OrcaQueryError(
        f"Orca 返回里没有列表字段 {keys}（命令面可能已变动）："
        f"{sorted(payload)[:8]}")


def _norm_task(raw) -> dict:
    if not isinstance(raw, dict):
        raise OrcaQueryError(f"task-list 元素不是对象：{type(raw).__name__}")
    task_id = _msg_field(raw, "taskId", "task_id", "id")
    if not task_id:
        raise OrcaQueryError(f"task-list 元素缺 task id：{sorted(raw)[:8]}")
    status = _msg_field(raw, "status", "state").lower()
    if status not in _TASK_STATUSES:
        raise OrcaQueryError(
            f"task {task_id} 状态不在文档词表 {_TASK_STATUSES}：{status!r}")
    deps = raw.get("dependsOn", raw.get("depends_on", []))
    if not isinstance(deps, list) or not all(
            isinstance(d, str) for d in deps):
        raise OrcaQueryError(f"task {task_id} dependsOn 不是字符串列表")
    return {"task_id": task_id, "status": status,
            "title": _msg_field(raw, "taskTitle", "title", "task-title"),
            "run_id": _msg_field(raw, "runId", "run_id"),
            "note": _msg_field(raw, "note"),
            "depends_on": list(deps), "raw": raw}


def _norm_dispatch(raw, *, task_id: str = "") -> dict:
    if not isinstance(raw, dict):
        raise OrcaQueryError(
            f"dispatch 形状不是对象：{type(raw).__name__}")
    if "dispatch" in raw and raw.get("dispatch") is None:
        # 真机 1.4.321：task 存在但还没派 worker 时 dispatch-show 返回
        # {"dispatch": null}；明确报"未派发"，不拿空对象冒充读到了。
        raise OrcaQueryError(
            f"Orca task {task_id or '?'} 尚未派发 dispatch（dispatch=null）")
    body = _unwrap(raw, "dispatch", "worker")
    dispatch_id = _msg_field(body, "dispatchId", "dispatch_id", "id")
    if not dispatch_id:
        raise OrcaQueryError(
            f"dispatch 缺 dispatch id：{sorted(body)[:8]}")
    return {"dispatch_id": dispatch_id,
            "task_id": _msg_field(body, "taskId", "task_id") or task_id,
            "status": _msg_field(body, "status", "state"),
            "stop_reason": _msg_field(body, "stopReason", "stop_reason"),
            "agent": _msg_field(body, "agent", "agentId"),
            "terminal": _msg_field(body, "terminal", "terminalHandle",
                                   "handle"),
            "raw": raw}


# 只读查询方法挂到 OrcaDriver（与 run 同命令解析/超时口径）。
def _query(self, args: list[str], cwd) -> dict:
    rc, payload, err = self._call(args, cwd or os.getcwd(),
                                  self.command_timeout_s)
    if rc != 0:
        raise OrcaQueryError(err or f"Orca 查询失败：{' '.join(args[:3])}")
    return payload


def _list_tasks(self, cwd=None, run_id: str = "") -> list[dict]:
    """`orchestration task-list [--run <id>] --json` → 归一化 task 列表（从严）。"""
    args = ["orchestration", "task-list"]
    if str(run_id or "").strip():
        args += ["--run", str(run_id).strip()]
    args.append("--json")
    payload = _query(self, args, cwd)
    return [_norm_task(t) for t in
            _entity_list(payload, "tasks", "items", "taskList")]


def _get_dispatch(self, task_id: str, cwd=None) -> dict:
    """`dispatch-show --task <id>` → 该 task 当前 dispatch。"""
    if not str(task_id or "").strip():
        raise OrcaQueryError("get_dispatch 缺 task_id")
    payload = _query(self, ["orchestration", "dispatch-show",
                            "--task", str(task_id).strip(), "--json"], cwd)
    return _norm_dispatch(payload, task_id=str(task_id).strip())


def _get_task(self, task_id: str, cwd=None) -> dict:
    """单 task 详情。无 task-get 命令：task-list 过滤 + dispatch-show。

    task 不在列表里明确抛错；dispatch 读不到时 dispatch=None 并带
    dispatch_error（task 存在但还没派 worker 是合法状态，不冒充
    有 dispatch，也不把整个查询判死）。
    """
    tid = str(task_id or "").strip()
    if not tid:
        raise OrcaQueryError("get_task 缺 task_id")
    match = [t for t in _list_tasks(self, cwd) if t["task_id"] == tid]
    if not match:
        raise OrcaQueryError(f"Orca task-list 里没有 task {tid!r}")
    out = dict(match[0])
    try:
        out["dispatch"] = _get_dispatch(self, tid, cwd)
    except OrcaQueryError as exc:
        out["dispatch"] = None
        out["dispatch_error"] = str(exc)[:300]
    return out


def _get_worker(self, dispatch_id: str, cwd=None) -> dict:
    """`worker-show --dispatch <id>` → worker/dispatch 状态。"""
    did = str(dispatch_id or "").strip()
    if not did:
        raise OrcaQueryError("get_worker 缺 dispatch_id")
    payload = _query(self, ["orchestration", "worker-show",
                            "--dispatch", did, "--json"], cwd)
    return _norm_dispatch(payload)


def _read_worker(self, dispatch_id: str, limit: int = 50,
                 cwd=None) -> dict:
    """`worker-read --dispatch <id> --limit N` → 已归档输出行。"""
    did = str(dispatch_id or "").strip()
    if not did:
        raise OrcaQueryError("read_worker 缺 dispatch_id")
    limit = max(1, min(1000, int(limit or 50)))
    payload = _query(self, ["orchestration", "worker-read",
                            "--dispatch", did, "--limit", str(limit),
                            "--json"], cwd)
    lines = payload.get("lines", payload.get("output",
                                               payload.get("result")))
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not isinstance(lines, list) or not all(
            isinstance(x, str) for x in lines):
        raise OrcaQueryError(
            f"worker-read 返回没有字符串行列表：{sorted(payload)[:8]}")
    return {"dispatch_id": did, "lines": lines[:limit], "raw": payload}


def _workers(self, task_ids, cwd=None) -> list[dict]:
    """按 task 聚合当前 dispatch（派生面：Orca 无 worker-list 命令）。

    任一 task 的 dispatch 读不到整批抛错并点名——半份 worker
    列表冒充全量比报错更危险；要容忍缺失请逐个调 get_dispatch。
    """
    ids = [str(t).strip() for t in (task_ids or []) if str(t).strip()]
    if not ids:
        raise OrcaQueryError("workers 缺 task_ids（无原生 worker-list，"
                             "须给出要查的 task）")
    return [_get_dispatch(self, tid, cwd) for tid in ids]


def _peek_inbox(self, run_id: str, cwd=None) -> list[dict]:
    """`check --run <id> --peek --json`：看收件箱不消费（≤100 行）。"""
    rid = str(run_id or "").strip()
    if not rid:
        raise OrcaQueryError("peek_inbox 缺 run_id")
    payload = _query(self, ["orchestration", "check", "--run", rid,
                            "--peek", "--json"], cwd)
    return _messages(payload)



__all__ = ["OrcaDriver", "OrcaQueryError", "PROTOCOL", "TASK_STATUSES",
           "TIMEOUT_RC", "VERIFIED_COMMAND_SURFACE", "VERIFIED_REAL_VERSION",
           "TERMINAL_HANDLE_ENV", "PINNED_VERSION_ENV",
           "parse_orca_version", "probe_orca_version", "resolve_command"]
