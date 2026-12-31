"""控制台的数据层 —— 网页只负责画，所有判断都在这里。

为什么不让 HTTP 处理器直接拼 JSON
--------------------------------
`scripts/agent-dashboard.py` 是一个 `ThreadingHTTPServer`，它的处理器里每多
一行业务逻辑，就多一行**无法单独测试**的代码。控制台要回答的问题不少
（推进器是谁、租约在谁手里、这条 topic 卡在哪、哪个会话可以介入、设置项
当前值是多少），把它们放在这里，测试可以 `import` 后直接断言。

三条输出纪律
------------
1. **读不到就写 null，不写 0。** `0` 会被读成"很好"（0 个失败、0 个卡住），
   而 `null` 才诚实地说"没读到"。这条沿用 `gateways/external/api.health`。
2. **每个数字都带来源。** 阶段来自 `meta.json`，服务来自 `systemctl`，
   设置来自 `config/limits.json`，自主来自 `~/life/autonomy.json`。
   控制台不自己算"大概"。
3. **动作必须留痕。** 任何写操作都追加一条事件或审计；网页端不是后门。
"""


from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from agent_stack import __version__ as _VERSION
from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.runtime.paths import hermes_dir, life_dir, stack_root
from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore
from agent_stack.apps.needs_human import needs_human as _needs_human
from agent_stack.apps.console_blackboard import blackboard_state


LAYERS = ("contracts", "ports", "runtime", "gateways", "agents", "flow",
          "apps")
LAYER_DESC = {
    "contracts": "数据形状。零依赖，只有标准库。",
    "ports": "IO 边界：exec / state / clock / event / session。唯一副作用收口。",
    "runtime": "沙箱、特权、容量、会话存活。",
    "gateways": "系统模块的对外通道：模型供应商网关 / agent 间通信网关 / 外部 Hermes 接入。",
    "agents": "角色实现。一个角色一个文件，不知道流程。",
    "flow": "编排。Quad 唯一引擎：Unit 递归拆解、C1/C2/E1/C3/C4/F1 闸门与交付收口；角色以数据字段描述，不写 if role 分支。",
    "apps": "看板与活动流水（只读）。",
}
#: **真正的项目 agent**（可被规划者派成一个部分、有独立会话/写集/审查环）。
#: handoff 是程序机制，scribe 已并入 assembler 的汇编/交付报告职责，
#: manager 是系统体检/提议角色——三者都不在这个名册里。
ROLE_FILE = {
    "explorer": "带着未知点探索，产出证据与 unknowns",
    "planner": "按可独立交付的子目标拆解（C1 微观 / C4 宏规划），指定执行者与验收",
    "executor": "在项目级隔离工作区改文件并跑验收命令，交出可验证产物",
    "checker": "批判性审查：C1/C2/E1/C3/C4 各阶段检查 + 根节点 F1 终审，缺陷必须带位置与最小修复",
    "assembler": "收拢子 Unit 交付、拼接产物、跑集成测试、写交付报告",
    "manager": "管流程/设备/架构，只提议不立项",
}
#: 系统机制（不是 agent）：控制台单独展示，不画进项目拓扑。
SERVICE_FILE = {
    "handoff": "上下文超限时总结并派生接手的会话（程序机制）",
    "scribe": "历史记录者职责，已并入 assembler（保留档案，不再派活）",
}
#: 壳/驱动支持的后端类型目录（`agents/drivers/__init__.py::build_named` +
#: `agents/shell.py::resolve` 接受的 kind）。执行者页用它回答
#: "除了 CLI，还能接什么 agent"——不是宣传，是当前代码真能构建的种类。
#: `console` 单测会逐项调 `DRIVERS.build_named` 锁死"目录 == 代码支持"，
#: 两边漂移（加了驱动没进目录 / 目录里写了不支持的 kind）都会炸。
DRIVER_KINDS = [
    {"kind": "cli", "aliases": ["hermes", "command"],
     "label": "本机 CLI agent", "label_en": "Local CLI agent",
     "desc": "壳内本机 CLI：按 manifest 的 argv 模板启动（claude / codex / …），默认 agent 由 config/agents.json 决定；模型、账号、MCP、工具权限都归该 CLI 自己管。",
     "desc_en": "Local CLI inside the shell: launched via the manifest argv template (claude / codex / …), with the default agent declared in config/agents.json; model, account, MCP and tool permissions stay with that CLI.",
     "needs": "command 或 config/agents.d manifest（内置清单见 agents/manifests.py）",
     "needs_en": "command, or a config/agents.d manifest (built-in list in agents/manifests.py)"},
    {"kind": "http", "aliases": [],
     "label": "HTTP agent", "label_en": "HTTP agent",
     "desc": "任意 HTTP agent 端点：envelope（本系统信封）或 openai 兼容协议；请求/响应写进转录与产物。",
     "desc_en": "Any HTTP agent endpoint: envelope protocol or OpenAI-compatible; requests and responses go into transcripts and artifacts.",
     "needs": "endpoint（mode=envelope|openai）",
     "needs_en": "endpoint (mode=envelope|openai)"},
    {"kind": "api", "aliases": [],
     "label": "默认 agent · 模型 API", "label_en": "Default agent · model API",
     "desc": "只有模型 API 时的默认 agent：系统把角色提示词交给它调 OpenAI 兼容端点；工具能力是显式开关（tools=none|files|full，默认 none），run_command 经沙箱包装。",
     "desc_en": "Default agent when only a model API exists: the system hands it the role prompt and calls an OpenAI-compatible endpoint; tooling is an explicit switch (tools=none|files|full, default none) and run_command is sandbox-wrapped.",
     "needs": "endpoint + api_key_env（要点：密钥只在环境变量，配置里只写变量名）",
     "needs_en": "endpoint + api_key_env (the key lives in the env; config names the variable only)"},
    {"kind": "mailbox", "aliases": [],
     "label": "文件信箱（外部 worker）", "label_en": "File mailbox (external worker)",
     "desc": "系统外 agent 来取任务、写结果的目录协议：任务写成文件，外部 worker 写回结果；是否有人在听无法廉价验证，页面上如实标「未验证」。",
     "desc_en": "Directory protocol for out-of-system agents: tasks are written as files and an external worker writes results back; whether anyone listens cannot be cheaply verified and is marked unverified.",
     "needs": "root / channel（默认 ~/agent-stack-mailbox）",
     "needs_en": "root / channel (default ~/agent-stack-mailbox)"},
    {"kind": "orca", "aliases": [],
     "label": "Orca 编排 CLI", "label_en": "Orca orchestration CLI",
     "desc": "把 stablyai/orca 当可选外部执行后端：本系统只把一轮交给 Orca worker 并回收 worker_done，拆分/预算/验证/合并/交付权威仍在本系统；Orca 隔离强度弱于 bwrap，只适合可信任务。",
     "desc_en": "Uses stablyai/orca as an optional external execution backend: this system hands one turn to an Orca worker and collects worker_done; decomposition, budget, verification, merge and delivery authority stay here. Orca isolation is weaker than bwrap; trusted tasks only.",
     "needs": "orca / orca-ide 在 PATH，或 opts.command / ORCA_CLI_COMMAND 指定",
     "needs_en": "orca / orca-ide on PATH, or opts.command / ORCA_CLI_COMMAND"},
    {"kind": "scripted", "aliases": [],
     "label": "确定性脚本 agent", "label_en": "Scripted deterministic agent",
     "desc": "按预置脚本逐轮回复的假 agent：不调模型、无网络、可复现，用于对照/回归/故障注入；脚本耗尽即明确失败，不循环复用。",
     "desc_en": "A scripted fake agent that replies turn by turn: no model, no network, reproducible; used for control arms, regression and fault injection. An exhausted script fails explicitly rather than looping.",
     "needs": "script（条目列表）或 script_file（JSON 文件）",
     "needs_en": "script (list of entries) or script_file (JSON file)"},
    {"kind": "openai_agents", "aliases": ["agents_sdk"],
     "label": "OpenAI Agents SDK", "label_en": "OpenAI Agents SDK",
     "desc": "以 OpenAI Agents SDK 作可选执行后端（惰性 import、可选依赖）：SDK 的 handoff 只在「这一轮谁在说话」内生效，不等于 Unit 完成，结果仍要过验证与独立检查者。",
     "desc_en": "OpenAI Agents SDK as an optional execution backend (lazy import, optional dependency): SDK handoffs only change who speaks within one turn, never mark a Unit done; results still pass verification and an independent checker.",
     "needs": "model（并已安装 openai-agents 可选依赖）",
     "needs_en": "model (and the optional openai-agents package installed)"},
    {"kind": "acp", "aliases": [],
     "label": "ACP 结构化 agent", "label_en": "ACP structured agent",
     "desc": "Agent Client Protocol 会话：initialize/session/prompt 事件流、tool_call 与 permission 结构化回收，permission 进 mte 工具审批；拆分/预算/验证/交付权威仍在本系统。",
     "desc_en": "Agent Client Protocol session: structured initialize/session/prompt events, tool calls and permission requests routed into mte tool approval; decomposition, budget, verification and delivery authority stay here.",
     "needs": "已装 ACP adapter/agent（claude/codex/gemini/opencode/… 预设或 command/args 指定）",
     "needs_en": "an installed ACP adapter/agent (claude/codex/gemini/opencode/… preset or command/args)"},
    {"kind": "desktop", "aliases": ["gui", "computer_use"],
     "probe_opts": {"app": "Probe"},
     "label": "桌面 GUI agent", "label_en": "Desktop GUI agent",
     "desc": "像人一样操作桌面 App 的壳（macOS AX/CGEvent）：打开 App、输入、读回复、文件改动快照；完成判定靠快照与验证，不靠 App 自报。",
     "desc_en": "Desktop app shell driven like a human (macOS AX/CGEvent): open the app, type, read the reply, snapshot file changes; completion rests on snapshots and verification, not the app's own claim.",
     "needs": "macOS + app 名（config/agents.json 的 desktop 条目）",
     "needs_en": "macOS + app name (desktop entry in config/agents.json)"},
    {"kind": "shell", "aliases": [],
     "label": "壳（agent 或 API）", "label_en": "Shell (agent or API)",
     "desc": "壳条目：agent 指向某个驱动/CLI 时壳里换成它；只有 api 时用默认 agent 包住该 API；既无 agent 也无 api 拒起会话，禁止壳嵌套壳。",
     "desc_en": "Shell entry: with agent it delegates to that driver/CLI; with only api the default agent wraps that API; with neither it refuses to start, and nested shells are forbidden.",
     "needs": "agent 或 api（二选一，禁止再指向 shell）",
     "needs_en": "agent or api (exactly one; may not point to another shell)"},
]
KIND_ALIAS = {"hermes": "cli", "command": "cli",
              "agents_sdk": "openai_agents", "gui": "desktop",
              "computer_use": "desktop"}

ENTRYPOINTS = [
    ("scripts/flow.py", "Quad 引擎推进器 + 提交 / Brief / Result CLI"),
    ("scripts/autonomy.py", "自主探索驱动器：体检 → 调研 → 审查 → 立项"),
    ("scripts/agent-dashboard.py", "控制台 HTTP 服务（本页）"),
    ("scripts/agent-gateway.py", "Agent 接口：任何系统/agent 的 HTTP 提交与取回"),
    ("scripts/agent-inbox.py", "文件信箱助手：系统外 agent 取任务、写结果"),
    ("scripts/agent-bridge.py", "agent 间消息投递（文件队列 → 会话）"),
    ("scripts/supervisor.py", "进程看门狗：退出/心跳/磁盘/网关"),
]

_TTL: dict[str, tuple[float, object]] = {}
_INFLIGHT: dict[str, Future] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_GENERATION = 0


def _cached(key: str, ttl: float, fn):
    now = time.time()
    with _CACHE_LOCK:
        hit = _TTL.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        future = _INFLIGHT.get(key)
        owner = future is None
        if owner:
            future = Future()
            _INFLIGHT[key] = future
        generation = _CACHE_GENERATION
    if not owner:
        return future.result(timeout=60)
    try:
        val = fn()
    except BaseException as exc:
        with _CACHE_LOCK:
            if _INFLIGHT.get(key) is future:
                _INFLIGHT.pop(key, None)
        future.set_exception(exc)
        raise
    with _CACHE_LOCK:
        if generation == _CACHE_GENERATION:
            _TTL[key] = (time.time(), val)
        if _INFLIGHT.get(key) is future:
            _INFLIGHT.pop(key, None)
    future.set_result(val)
    return val


def _invalidate_cache() -> None:
    global _CACHE_GENERATION
    with _CACHE_LOCK:
        _CACHE_GENERATION += 1
        _TTL.clear()


_stack = stack_root  # 单一事实源：ROOT > 源码树 > <home>/agent-stack


def _sh(argv: list[str], timeout: float = 6.0) -> tuple[int, str]:
    try:
        from agent_stack.ports import exec as PEXEC
        r = PEXEC.run(argv, timeout=timeout)
        return int(r.rc), str(r.out or "")
    except Exception:  # noqa: BLE001  # noqa: swallow（控制台探活命令跑不起来记rc=-1，页面按不可用显示）
        return -1, ""


# ── 服务 ────────────────────────────────────────────────────
def _strip_unit_prefix(raw: str) -> str:
    """launchd/任务计划前缀与 .service 后缀剥掉，拿单元短名。"""
    b = str(raw or "")
    for pre in ("com.agent-stack.", "AgentStack\\"):
        if b.startswith(pre):
            b = b[len(pre):]
    return b.removesuffix(".service")


def _service_row(services, raw: str, backend: str,
                 failed: set) -> dict | None:
    """单个用户服务单元的状态行；不属本系统/探针异常/未安装无证据 → None。"""
    from agent_stack.ops.loopd import service_state_text
    # 旧表只列 service 单元（--type=service）；path/timer 等不进这张表。
    if str(raw).endswith((".path", ".timer", ".socket", ".target")):
        return None
    try:
        st = services.status(raw)
    except Exception:  # noqa: BLE001  # noqa: swallow（单个单元状态探针异常时跳过该行，不拖垮整个服务表；该单元下次刷新再试）
        return None
    base = str(getattr(st, "unit", "") or _strip_unit_prefix(raw))
    # 只列**这套系统自己的**单元。用户级服务里还有 dbus、gnome 等
    # 几十个桌面服务；混进来会把真正的 "agent-flow failed" 淹掉。
    if not (base.startswith("agent-") or base.startswith("hermes-")
            or base.startswith("bot-")):
        return None
    text = service_state_text(st)
    if text in ("inactive", "unknown") and any(
            base == f.removesuffix(".service") for f in failed):
        text = "failed"
    installed = getattr(st, "installed", None)
    # 未安装且没有运行/失败证据的不展示（等价旧 --all 只列 loaded）。
    if installed is False and text not in (
            "active", "activating", "reloading", "failed"):
        return None
    return {
        "unit": services.label(raw),
        "load": "loaded" if installed is not False else "not-found",
        "active": text,
        "sub": "running" if text == "active" else text,
        "desc": str(getattr(st, "detail", "") or "")[:160],
        "enabled": getattr(st, "enabled", None),
        "pid": getattr(st, "main_pid", None),
        "backend": backend,
    }


def _service_items(services, names: list, backend: str,
                   failed: set) -> list[dict]:
    """去重后逐单元构建状态行；探针异常的单元被跳过。"""
    items: list[dict] = []
    seen: set[str] = set()
    for raw in names:
        if raw in seen:
            continue
        seen.add(raw)
        row = _service_row(services, raw, backend, failed)
        if row is not None:
            items.append(row)
    return items


def _services_context(services) -> tuple[str, list, set, str, str]:
    """服务层探测上下文：(backend, names, failed, flow_u, legacy_u)；
    各子探针失败按空值降级，不炸控制台。"""
    backend = services.backend_name()
    try:
        names = list(services.list_installed() or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（枚举失败按空处理）
        names = []

    # status 的 active=False 不区分 failed/inactive；用 failed_units()
    # 补回 failed 子态（Linux 等价旧 list-units --state=failed）。
    failed: set[str] = set()
    try:
        failed = set(services.failed_units() or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（failed_units 查询失败只少一项「失败单元」增强提示，不阻断服务状态总览）
        failed = set()

    # 推进器的单元名**不在这里写死**：`ops/engine` 是唯一事实源。
    # 写死一份的后果是"换了引擎名字，控制台把两个都排到最后"，
    # 而界面上看不出排序错了。`tests/unit/test_engine.py` 用 AST 锁这条。
    try:
        from agent_stack.ops import engine as EN
        flow_u = EN.ENGINE_UNITS["flow"].removesuffix(".service")
        legacy_u = EN.ENGINE_UNITS["legacy"].removesuffix(".service")
    except Exception:  # noqa: BLE001  # noqa: swallow（引擎单元名读不到时排序键留空，控制台列表仍可打开）
        flow_u = legacy_u = ""
    return backend, names, failed, flow_u, legacy_u


def units(*, refresh: bool = False) -> dict:
    """用户级服务一览。

    S3b 迁移：枚举与状态统一走 `agent_stack.ops.services`（Linux systemd
    --user / macOS launchd / Windows Task Scheduler），不再直调 systemctl。
    后端/总线不可达时 `available=False` 并带 `reason`；单个单元查不到时
    `active="unknown"`，不默认 inactive。行形状保留 unit/load/active/sub/desc，
    另追加 enabled/pid/backend。
    """
    def _load():
        try:
            from agent_stack.ops import services
            # 先在这里守卫一次 loopd 导入（_service_row 内引用）：
            # loopd 坏掉时同 services 一样返回 unavailable 占位。
            from agent_stack.ops import loopd as _loopd  # noqa: F401
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（服务层导入失败时返回 unavailable 占位，控制台按无服务状态展示，不阻断总览）
            return {"available": False, "backend": "unknown",
                    "reason": f"服务层不可用: {type(exc).__name__}: {exc}",
                    "items": []}

        backend = services.backend_name()
        try:
            ok, reason = services.available()
            if not ok or not services.has_bus():
                return {"available": False, "backend": backend,
                        "reason": reason or "用户服务总线不可达",
                        "items": []}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测异常不炸控制台）
            return {"available": False, "backend": backend,
                    "reason": f"{type(exc).__name__}: {exc}", "items": []}

        backend, names, failed, flow_u, legacy_u = _services_context(services)
        items = _service_items(services, names, backend, failed)

        order = {flow_u: 0, legacy_u: 1, "agent-autonomy": 2,
                 "agent-supervisor": 3, "agent-dashboard": 4,
                 "agent-bridge": 5, "hermes-gateway": 6,
                 "hermes-dashboard": 7}
        items.sort(key=lambda x: (
            order.get(_strip_unit_prefix(x["unit"]), 99), x["unit"]))
        return {
            "available": True,
            "backend": backend,
            "reason": "",
            "unknown": sum(i["active"] == "unknown" for i in items),
            "items": items,
        }

    if refresh:
        _TTL.pop("units", None)
    return _cached("units", 8.0, _load)


# ── 总览 ────────────────────────────────────────────────────
def _series_row_bucket(r: dict, edge: float, minutes: int):
    """判定一条模型调用行的去向。

    返回 (kind, index, ts)："bad"=时间戳不可解析（计 skipped）；
    "skip"=探活/本机拦截/超出窗口（不进桶）；"ok"=index 为桶下标、ts 已解析。
    """
    if r.get("probe") or r.get("local"):
        return "skip", None, 0.0
    try:
        ts = float(r.get("ts") or 0)
    except (TypeError, ValueError):
        return "bad", None, 0.0
    back = int((edge - ts) // 60)
    if back < 0:
        back = 0
    if back >= minutes:
        return "skip", None, ts
    return "ok", minutes - 1 - back, ts


def _series_totals(buckets: list, unknown: int, newest: float,
                   now: float) -> dict:
    """从分钟桶汇总总量、峰值、token 下界与最后调用年龄。"""
    return {
        "buckets": buckets,
        "total": sum(b["ok"] for b in buckets),
        "fail": sum(b["fail"] for b in buckets),
        "peak": max((b["ok"] + b["fail"]) for b in buckets),
        "tokens_total": sum(b["tokens"] for b in buckets),
        "tokens_rows_unknown": unknown,
        "tokens_known": unknown == 0,
        "last_age_s": int(now - newest) if newest else None,
    }


def _call_series(*, minutes: int = 60) -> dict:
    """近 N 分钟、按分钟分桶的模型调用——控制台顶部「生命带」的数据。

    口径与 `usage.today()` 严格一致：排除探活（probe）与 rateplan 本机拦截
    （local=1）两类行。它们没发上游，画进"这一小时系统在不在花额度"的带子里
    是假信号。

    `buckets[0]` 是最早的一分钟，`buckets[-1]` 是**当下这一分钟**（还没走完，
    偏短是正常的，前端不许据此判"停了"）。

    读不到账本时 `ok=False` 且 `buckets` 为空：生命带画"读不到"，不画全零——
    全零会被读成"这一小时一次都没调用"，那是相反的结论。

    tokens 口径：每桶 `tokens` 只累加 `token_usage_known` 为真的行；
    `tokens_total` 因此可能是**下界**——有未知 usage 行时 `tokens_known=False`
    且 `tokens_rows_unknown` 报出未记录行数，前端标 `≥` 而不是冒充完整用量。
    """
    out: dict = {"ok": False, "minutes": minutes, "buckets": [], "peak": 0,
                 "total": 0, "fail": 0, "skipped": 0, "last_age_s": None,
                 "tokens_total": 0, "tokens_known": False,
                 "tokens_rows_unknown": 0}
    try:
        from agent_stack.gateways.model import usage as U
        now = time.time()
        edge = now - (now % 60.0)          # 当下这一分钟的起点
        buckets = [{"ok": 0, "fail": 0, "tokens": 0}
                   for _ in range(minutes)]
        newest = 0.0
        unknown = 0
        for r in U.rows(minutes * 60):
            kind, idx, ts = _series_row_bucket(r, edge, minutes)
            if kind == "bad":
                out["skipped"] += 1        # 读不懂 ≠ 没发生：单独报数，不静默丢
                continue
            if kind == "skip":
                continue
            bucket = buckets[idx]
            bucket["ok" if r.get("ok") else "fail"] += 1
            if U.tokens_known(r):
                bucket["tokens"] += (int(r.get("in_tok") or 0)
                                     + int(r.get("out_tok") or 0))
            else:
                unknown += 1
            newest = max(newest, ts)
        out.update(_series_totals(buckets, unknown, newest, now))
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _load_jsonl_tail(path, limit: int) -> list[dict]:
    rows: list[dict] = []
    if not path.exists():
        return rows
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
        try:
            d = json.loads(ln)
        except ValueError:  # noqa: swallow（坏行跳过：少一条收据不影响其余）
            continue
        if isinstance(d, dict):
            rows.append(d)
    return rows


def _healed_rows(rows: list[dict], limit: int) -> list[dict]:
    out = []
    for r in [x for x in rows if x.get("outcome") == "healed"][-limit:]:
        out.append({"at": str(r.get("at") or "")[:16],
                    "pkg": str(r.get("pkg") or "")[:60],
                    "from": str(r.get("from") or "")[:24],
                    "to": str(r.get("to") or "")[:24]})
    return out


def _failed_streak(rows: list[dict]) -> int:
    streak = 0
    for r in reversed(rows):
        if r.get("outcome") == "failed":
            streak += 1
        else:
            break
    return streak


def _watch_rows(wp) -> list[dict]:
    out = []
    for d in _load_jsonl_tail(wp, 20):
        out.append({
            "pkg": str(d.get("pkg") or "")[:60],
            "want": str(d.get("want") or "")[:24],
            "blocker": str(d.get("blocker") or "")[:120],
            "attempts": int(d.get("attempts") or 0),
            "since": str(d.get("since") or "")[:16]})
    return out


def _selfheal_summary(*, limit: int = 4) -> dict:
    """供应链自愈的可见性：最近收据 + 盯梢中 + 失败连击。

    自愈是系统自己的事（全自愈口径），不进待人工卡——但"系统自己在
    修什么"应该在第一屏可读：透明，而不是静默。台账在
    `~/life/selfheal.jsonl` 与 `~/life/upstream-watch.jsonl`。
    """
    out = {"healed": [], "watching": [], "failed_streak": 0, "unreadable": ""}
    try:
        rows = _load_jsonl_tail(life_dir() / "selfheal.jsonl", 40)
        out["healed"] = _healed_rows(rows, limit)
        out["failed_streak"] = _failed_streak(rows)
        out["watching"] = _watch_rows(life_dir() / "upstream-watch.jsonl")
    except OSError as exc:
        out["unreadable"] = type(exc).__name__
    return out


def _outbox_recipient_names(action: dict) -> list:
    """从动作的 recipients 抽名称/地址（非字典条目忽略）。"""
    recipients = action.get("recipients") or []
    return [str(r.get("name") or r.get("address") or "")
            for r in recipients if isinstance(r, dict)]


def _outbox_item(x: dict) -> dict:
    """单条待审批外部动作的看板行（摘要与收件人截断）。"""
    action = x.get("action") or {}
    recipients = action.get("recipients") or []
    names = _outbox_recipient_names(action)
    return {
        "topic": x.get("topic") or "",
        "id": x.get("id") or "",
        "reason": str(x.get("reason") or "")[:160],
        "prepared_at": str(x.get("prepared_at") or ""),
        "summary": (f"{len(recipients)} 位收件人 · "
                    f"{action.get('channel') or '?'} · "
                    f"{(action.get('subject') or '')[:60]}"),
        "recipients": names[:12],
        "body": str(action.get("body") or "")[:400],
        "min_records": action.get("min_records") or 0,
    }


def _outbox_items(*, limit: int = 12) -> dict:
    """待审批的外部联系动作（只读列表；批准/拒绝走 action）。"""
    from agent_stack.store.outbox import Outbox
    out: dict = {"count": 0, "items": [], "unreadable": ""}
    try:
        rows = [x for x in Outbox(TopicStore()).list()
                if str(x.get("state") or "") == "awaiting_approval"]
        rows.sort(key=lambda x: str(x.get("prepared_at") or ""), reverse=True)
        out["count"] = len(rows)
        out["items"] = [_outbox_item(x) for x in rows[:limit]]
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到审批包：看板显示未知，不影响 CLI）
        out["unreadable"] = f"{type(exc).__name__}: {exc}"
    return out


def _strategy_items() -> dict:
    """战略提案（只读；立项/忽略走 action）。"""
    try:
        from agent_stack.flow import strategy as S
        return S.status()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到就显示未知，不影响主面板）
        return {"count": 0, "items": [], "unreadable": f"{type(exc).__name__}: {exc}"}


def agents_usage() -> dict:
    """24h 的模型调用画像与 token 消耗（两个数据源，各自容错）。

    · calls.jsonl 尾部（hermes 侧：planner/checker/lessons/handoff 的
      内联判定与探活——按 agent/kind 聚合次数与失败率）；
    · llmhub 的 request_hourly（executor 等经网关的流量主体——24h 汇总
      请求/成功率/token）。读不到的源跳过、不编 0。
    """
    import sqlite3
    import time as _t
    out: dict = {"hermes": [], "gateway": None}
    cutoff = _t.time() - 86400
    # 源 1：calls.jsonl 尾部 512KB（账本 2MB 轮转，尾部即最近的）
    try:
        p = hermes_dir() / "state" / "llm" / "calls.jsonl"
        with p.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            start = max(0, size - 524288)
            boundary = start == 0
            if start:
                f.seek(start - 1)
                boundary = f.read(1) == b"\n"
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
            if not boundary:
                lines = lines[1:]
        agg: dict = {}
        tok_in = tok_out = 0
        for ln in lines:
            try:
                r = json.loads(ln)
                if int(r.get("ts") or 0) < cutoff:
                    continue
            except (ValueError, TypeError):  # noqa: swallow（坏行/缺 ts 跳过：少一条画像，不拖垮整份）
                continue
            key = f"{r.get('agent') or '?'}/{r.get('kind') or '?'}"
            g = agg.setdefault(key, {"n": 0, "fail": 0})
            g["n"] += 1
            g["fail"] += 0 if str(r.get("ok")) == "1" else 1
            try:
                tok_in += int(r.get("in_tok") or 0)
                tok_out += int(r.get("out_tok") or 0)
            except ValueError:  # noqa: swallow（token 字段异常跳过：该条不计 token）
                pass
        out["hermes"] = sorted(
            ({"agent": k, **v} for k, v in agg.items()),
            key=lambda x: -x["n"])[:8]
        out["tokens"] = {"in": tok_in, "out": tok_out}
        out["hermes_ok"] = True
    except FileNotFoundError:  # noqa: swallow（账本未生成=还没调用过：真零，不是故障）
        out["hermes_ok"] = True
    except OSError:  # noqa: swallow（账本读不到：留痕而非冒充空——前端必须能说"读不到"）
        out["hermes_ok"] = False
    # 源 2：llmhub request_hourly（只读，24h 汇总）
    try:
        # 保留裸 Path.home()：free-llm-stack 是宿主上独立部署的外部网关，
        # 不随 AGENT_STACK_HOME 隔离搬家；跟随会去临时家读空库冒充无流量。
        db = Path.home() / "free-llm-stack" / "flm-data" / "freeapi.db"
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "SELECT COALESCE(SUM(total_requests),0),"
                "COALESCE(SUM(success_count),0),"
                "COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0)"
                " FROM request_hourly WHERE hour >= "
                "datetime('now','-24 hours','localtime')").fetchone()
            out["gateway"] = {"requests": row[0], "success": row[1],
                              "tok_in": row[2], "tok_out": row[3]}
            out["gateway_ok"] = True
        finally:
            con.close()
    except Exception:  # noqa: swallow（网关库锁/路径变化：留痕而非冒充零——None+ok=False 让前端说"读不到"）
        out["gateway_ok"] = False
    return out


def eval_quality() -> dict:
    """交付质量基线（eval_baseline.py 的落盘）——总览的「质量趋势」。

    一次通过率是北极星指标：上游稳定性与流程正确性的合成读数。
    历史取 baseline-<日期>.json 全部（每天至多一份），按日期升序——
    前端画趋势、看方向。没跑过基线 = latest 为 None，不编 0。
    """
    out: dict = {"latest": None, "history": []}
    try:
        files = sorted(life_dir().glob("eval/baseline-*.json"))
    except OSError:  # noqa: swallow（life 目录读不到：没跑过基线，不是故障）
        return out
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏文件跳过：少一天历史，不拖垮整份趋势）
            continue
        day = str(d.get("at") or p.stem.replace("baseline-", ""))[:10]
        row = {"day": day,
               "first_pass_rate": d.get("first_pass_rate"),
               "skip_continue_rate": d.get("skip_continue_rate"),
               # 近 7 天流量口径（2026-11-13）：库存口径被旧政策时代的跳过
               # 压住，修复后的行为变化要等稀释；前端双卡并列才不误导。
               "skip_continue_recent": d.get("skip_continue_recent"),
               "closed_recent": d.get("closed_recent"),
               "median_hours": d.get("median_hours"),
               "median_rounds": d.get("median_rounds"),
               "closed_total": d.get("closed_total")}
        out["history"].append(row)
    out["latest"] = out["history"][-1] if out["history"] else None
    return out


def _device() -> dict:
    """设备容量——仪表条的分母。

    为什么单独算：`health` 只给"还剩多少"，画进度条要有总数。把 4096 写死
    在前端等于换台机器就开始说谎，所以分母也从机器上读，读不到就留 None
    （前端遇到 None 只写数、不画条）。
    """
    out: dict = {"mem_total_mb": None, "mem_avail_mb": None, "cores": None,
                 "disk_total_gb": None, "disk_free_gb": None,
                 "platform": None, "machine": None}
    try:
        import platform as _plat
        out["platform"] = _plat.system().lower() or None
        out["machine"] = _plat.machine() or None
    except Exception:  # noqa: swallow（平台名读不到：留 None，前端回退「本机」）
        pass
    try:
        from agent_stack.runtime import platform_resources as PR
        mem = PR.memory_status()
        if mem.known:
            out["mem_total_mb"] = mem.total_mb
            out["mem_avail_mb"] = mem.avail_mb
            out["mem_source"] = mem.source
        else:
            out["mem_source"] = mem.source
            out["mem_unknown_reason"] = mem.reason
    except Exception as exc:  # noqa: BLE001（设备读数失败：留 None，不编造 0）
        out["mem_unknown_reason"] = f"{type(exc).__name__}: {exc}"
    try:
        out["cores"] = os.cpu_count() or None
    except Exception:  # noqa: swallow（os.cpu_count 不该抛但容错：失败时 cores=None 拓扑页显示 '–' 而非假数字）
        pass
    try:
        import shutil
        u = shutil.disk_usage(_stack())
        out["disk_total_gb"] = round(u.total / 1024 ** 3, 1)
        out["disk_free_gb"] = round(u.free / 1024 ** 3, 1)
    except OSError:  # noqa: swallow（磁盘满/挂载点消失：disk_free_gb=None 拓扑页显示 '–'，不写 0 冒充可用）
        pass
    return out


def pulse() -> dict:
    """非总览页的轻量心跳：只回答引擎与服务是否正常。"""
    from agent_stack.ops import engine as EN

    def _load_engine():
        try:
            resolved = EN.resolve()
            return {"engine": resolved.get("engine"), "why": resolved.get("why", ""),
                    "lease": EN.holder() or {}, "halted": EN.halted().exists()}
        except Exception as exc:  # noqa: BLE001
            return {"engine": None, "why": f"读不到：{type(exc).__name__}: {exc}",
                    "lease": {}, "halted": None}

    # labels 随心跳下发：非总览页深链进来时 phase 标签也要有
    # 单一事实源（批4 前 console.js 自带 PHASE_CN 表）。
    from agent_stack.apps import cockpit as _CK
    return {"engine": _cached("pulse_engine", 2.0, _load_engine),
            "services": units(), "labels": _CK.labels()}


def _labels() -> dict:
    from agent_stack.apps import cockpit as _CK
    return _CK.labels()


def overview(store: TopicStore | None = None) -> dict:
    from agent_stack.gateways import external as EXT
    from agent_stack.ops import engine as EN

    store = store or TopicStore()
    base = EXT.status(store=store)

    eng = {"engine": None, "why": "", "lease": {}, "halted": None}
    try:
        r = EN.resolve()
        eng = {"engine": r.get("engine"), "why": r.get("why", ""),
               "lease": EN.holder() or {}, "halted": EN.halted().exists()}
    except Exception as exc:  # noqa: BLE001
        eng["why"] = f"读不到：{type(exc).__name__}: {exc}"

    states = {}
    for name in ("flow", "conductor"):
        p = life_dir() / f"{name}.json"
        states[name] = read_json(p, None)

    auto = {}
    try:
        from agent_stack.flow import autonomy as A
        auto = A.status()
    except Exception as exc:  # noqa: BLE001
        auto = {"error": f"{type(exc).__name__}: {exc}"}

    # 今日调用：模型网关账本里今天（本地日）的调用数与成败。
    # 账本不记 token，所以 tokens 恒为 None——那是"账本没记"，
    # 不是"今天没花"；控制台头部展示的是 calls。
    tokens = {"calls": None, "ok": None, "fail": None, "tokens": None}
    try:
        from agent_stack.gateways.model import usage as U
        u = U.today()
        if isinstance(u, dict):
            tokens = {"calls": u.get("calls"), "ok": u.get("ok"),
                      "fail": u.get("fail"), "tokens": u.get("tokens")}
    except Exception as exc:  # noqa: BLE001
        # 读不到就必须写成"读不到"——留成 0 会被读成"今天没调用"，
        # 那是相反的结论。面板要能区分"零"和"不知道"。
        tokens = {"calls": None, "ok": None, "fail": None, "tokens": None,
                  "error": f"{type(exc).__name__}: {exc}"}

    # 驾驶舱摘要内嵌（批4 同源收敛）：hero 主结论与待办卡改渲染
    # 这一份，与 /cockpit 同 verdict/attention 口径，不再前端现算。
    # 读不到写 null + 原因，前端明说未知，不拿机器健康冒充任务结论。
    cockpit_summary = None
    cockpit_error = ""
    try:
        from agent_stack.apps import cockpit as _CK
        cockpit_summary = _cached(
            "cockpit_summary", 5.0, lambda: _CK.summary(store))
    except Exception as exc:  # noqa: BLE001  # 摘要读不到是结果不是整页失败
        cockpit_error = f"{type(exc).__name__}: {exc}"

    return {
        "at": base.get("at"),
        "cockpit": cockpit_summary,
        "cockpit_error": cockpit_error,
        # 标签表与摘要成败无关，独立下发（前端删自有表后靠它）。
        "labels": _labels(),
        "engine": eng,
        "states": states,
        "health": base.get("health"),
        "topics": base.get("topics"),
        "inflight": base.get("inflight"),
        "queues": base.get("queues"),
        "external": base.get("external"),
        "autonomy": auto,
        "services": units(),
        "tokens": tokens,
        "series": _cached("series", 10.0, _call_series),
        "eval": _cached("eval", 60.0, eval_quality),
        "agents": _cached("agents", 30.0, agents_usage),
        "needs_human": _cached("needs_human", 10.0, _needs_human),
        "selfheal": _cached("selfheal", 30.0, _selfheal_summary),
        "outbox": _cached("outbox", 5.0, _outbox_items),
        "strategy": _cached("strategy", 10.0, _strategy_items),
        "device": _cached("device", 20.0, _device),
    }
