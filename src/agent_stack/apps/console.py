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

import ast
import json
import os
import re
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

from agent_stack import __version__ as _VERSION
from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.runtime.paths import hermes_dir, home, life_dir, stack_root
from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore
from agent_stack.apps.needs_human import needs_human as _needs_human

#: 控制台展示的层。顺序就是依赖方向（只许往下 import）。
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
    {"kind": "shell", "aliases": [],
     "label": "壳（agent 或 API）", "label_en": "Shell (agent or API)",
     "desc": "壳条目：agent 指向某个驱动/CLI 时壳里换成它；只有 api 时用默认 agent 包住该 API；既无 agent 也无 api 拒起会话，禁止壳嵌套壳。",
     "desc_en": "Shell entry: with agent it delegates to that driver/CLI; with only api the default agent wraps that API; with neither it refuses to start, and nested shells are forbidden.",
     "needs": "agent 或 api（二选一，禁止再指向 shell）",
     "needs_en": "agent or api (exactly one; may not point to another shell)"},
]
KIND_ALIAS = {"hermes": "cli", "command": "cli", "agents_sdk": "openai_agents"}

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
    except Exception:  # noqa: BLE001
        return -1, ""


# ── 服务 ────────────────────────────────────────────────────
def units(*, refresh: bool = False) -> list[dict]:
    """用户级服务一览。问不到 systemd 时返回空列表 + `available=False`。"""
    def _load():
        rc, out = _sh(["systemctl", "--user", "list-units", "--type=service",
                       "--all", "--no-legend", "--plain"])
        if rc != 0:
            return {"available": False, "items": []}
        items = []
        for ln in out.splitlines():
            parts = ln.split(None, 4)
            if len(parts) < 4 or not parts[0].endswith(".service"):
                continue
            # 只列**这套系统自己的**单元。用户级 systemd 里还有 dbus、gnome、
            # gcr-ssh-agent 等几十个桌面服务；把它们混进来，真正的
            # "agent-flow failed" 会被淹掉——控制台的第一屏不是进程清单。
            name = parts[0]
            if not (name.startswith("agent-") or name.startswith("hermes-")
                    or name.startswith("bot-")):
                continue
            items.append({
                "unit": name,
                "load": parts[1],
                "active": parts[2],
                "sub": parts[3],
                "desc": parts[4].strip() if len(parts) > 4 else "",
            })
        # 推进器的单元名**不在这里写死**：`ops/engine` 是唯一事实源。
        # 写死一份的后果是"换了引擎名字，控制台把两个都排到最后"，
        # 而界面上看不出排序错了。`tests/unit/test_engine.py` 用 AST 锁这条。
        try:
            from agent_stack.ops import engine as EN
            flow_u = EN.ENGINE_UNITS["flow"].removesuffix(".service")
            legacy_u = EN.ENGINE_UNITS["legacy"].removesuffix(".service")
        except Exception:  # noqa: BLE001
            flow_u = legacy_u = ""
        order = {flow_u: 0, legacy_u: 1, "agent-autonomy": 2,
                 "agent-supervisor": 3, "agent-dashboard": 4,
                 "agent-bridge": 5, "hermes-gateway": 6,
                 "hermes-dashboard": 7}
        items.sort(key=lambda x: (order.get(x["unit"].removesuffix(".service"), 99),
                                  x["unit"]))
        return {"available": True, "items": items}

    if refresh:
        _TTL.pop("units", None)
    return _cached("units", 8.0, _load)


# ── 总览 ────────────────────────────────────────────────────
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
            if r.get("probe") or r.get("local"):
                continue
            try:
                ts = float(r.get("ts") or 0)
            except (TypeError, ValueError):
                out["skipped"] += 1        # 读不懂 ≠ 没发生：单独报数，不静默丢
                continue
            back = int((edge - ts) // 60)
            if back < 0:
                back = 0
            if back >= minutes:
                continue
            bucket = buckets[minutes - 1 - back]
            bucket["ok" if r.get("ok") else "fail"] += 1
            if U.tokens_known(r):
                bucket["tokens"] += (int(r.get("in_tok") or 0)
                                     + int(r.get("out_tok") or 0))
            else:
                unknown += 1
            newest = max(newest, ts)
        out["buckets"] = buckets
        out["total"] = sum(b["ok"] for b in buckets)
        out["fail"] = sum(b["fail"] for b in buckets)
        out["peak"] = max((b["ok"] + b["fail"]) for b in buckets)
        out["tokens_total"] = sum(b["tokens"] for b in buckets)
        out["tokens_rows_unknown"] = unknown
        out["tokens_known"] = unknown == 0
        out["last_age_s"] = int(now - newest) if newest else None
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _selfheal_summary(*, limit: int = 4) -> dict:
    """供应链自愈的可见性：最近收据 + 盯梢中 + 失败连击。

    自愈是系统自己的事（全自愈口径），不进待人工卡——但"系统自己在
    修什么"应该在第一屏可读：透明，而不是静默。台账在
    `~/life/selfheal.jsonl` 与 `~/life/upstream-watch.jsonl`。
    """
    out = {"healed": [], "watching": [], "failed_streak": 0, "unreadable": ""}
    try:
        p = life_dir() / "selfheal.jsonl"
        rows = []
        if p.exists():
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
                try:
                    d = json.loads(ln)
                except ValueError:  # noqa: swallow（坏行跳过：少一条收据不影响其余）
                    continue
                if isinstance(d, dict):
                    rows.append(d)
        for r in [x for x in rows if x.get("outcome") == "healed"][-limit:]:
            out["healed"].append({"at": str(r.get("at") or "")[:16],
                                  "pkg": str(r.get("pkg") or "")[:60],
                                  "from": str(r.get("from") or "")[:24],
                                  "to": str(r.get("to") or "")[:24]})
        streak = 0
        for r in reversed(rows):
            if r.get("outcome") == "failed":
                streak += 1
            else:
                break
        out["failed_streak"] = streak
        wp = life_dir() / "upstream-watch.jsonl"
        if wp.exists():
            for ln in wp.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]:
                try:
                    d = json.loads(ln)
                except ValueError:  # noqa: swallow（丢这一条残缺的 metrics 账本行：统计按行聚合，坏行只少一个样本，不挡其余行的读取）
                    continue
                if isinstance(d, dict):
                    out["watching"].append({
                        "pkg": str(d.get("pkg") or "")[:60],
                        "want": str(d.get("want") or "")[:24],
                        "blocker": str(d.get("blocker") or "")[:120],
                        "attempts": int(d.get("attempts") or 0),
                        "since": str(d.get("since") or "")[:16]})
    except OSError as exc:
        out["unreadable"] = type(exc).__name__
    return out




def _outbox_items(*, limit: int = 12) -> dict:
    """待审批的外部联系动作（只读列表；批准/拒绝走 action）。"""
    from agent_stack.store.outbox import Outbox
    out: dict = {"count": 0, "items": [], "unreadable": ""}
    try:
        rows = [x for x in Outbox(TopicStore()).list()
                if str(x.get("state") or "") == "awaiting_approval"]
        rows.sort(key=lambda x: str(x.get("prepared_at") or ""), reverse=True)
        out["count"] = len(rows)
        for x in rows[:limit]:
            action = x.get("action") or {}
            recipients = action.get("recipients") or []
            names = [str(r.get("name") or r.get("address") or "")
                     for r in recipients if isinstance(r, dict)]
            out["items"].append({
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
            })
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

    return {"engine": _cached("pulse_engine", 2.0, _load_engine),
            "services": units()}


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

    return {
        "at": base.get("at"),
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


# ── 拓扑 ────────────────────────────────────────────────────
#: 拓扑页的流水线节点顺序（= `TopicPhase` 的主线生命周期）。
PIPELINE = ("received", "tagged", "discovering", "planning", "dispatched",
            "running", "assembling", "merging", "final_review", "closed")
PIPELINE_CN = {
    "received": "收到目标", "tagged": "打标签", "discovering": "探索⇄检查",
    "planning": "规划⇄检查", "dispatched": "派发", "running": "并行执行",
    "assembling": "汇总拼装", "merging": "合并", "final_review": "终审",
    "closed": "交付完成",
}
#: 异常态也给人话；项目树/阶段轨共用，避免前端各写一份。
#: B2 容器相位（contracts/enums.py TopicPhase 新增 7 值）在这里备好中文：
#: 现在没有任何 topic 会处于这些相位（unit_runner round2 才消费），
#: 备而不发 = 展示层零变化；B2 一接线，pill/树/详情自动出中文。
PHASE_LABEL = {**PIPELINE_CN,
               "skeleton_planning": "骨架规划", "expanding": "递归展开",
               "research_dispatching": "探索派发", "interface_refining": "接口精炼",
               "execution_dispatching": "执行派发", "merged_verify": "合并复验",
               "tail_planning": "收尾规划",
               "paused": "暂停", "failed": "判死",
               "quarantined": "隔离", "legacy": "v2 遗留"}
WS_LABEL = {"succeeded": "成功", "running": "在跑", "verifying": "验收中",
            "reviewing": "审查中", "revising": "返工中", "pending": "等待",
            "blocked": "阻塞", "stalled": "停滞", "cancelled": "取消",
            # B2 单元角色相位：explorer 两阶段派发的在飞态（非终态）。
            "exploring": "探索中", "explorer_check": "回执待检"}
#: 旁路节点：不在主线上，但拓扑页必须看见（卡住的东西要显眼）。
SIDES = ("paused", "failed", "legacy")
#: 容器相位（B2）：unit_runner 接管的主题走递归流水线，参考轨按
#: unit.phase 事件轨迹画，不走经典主线。
CONTAINER_PHASES = ("skeleton_planning", "expanding", "research_dispatching",
                    "interface_refining", "execution_dispatching",
                    "merged_verify", "tail_planning")
#: 工作流"真的在跑"的状态。只数 running 会把 verifying/reviewing/revising
#: 画成空闲——那几步恰恰是控制面验收与检查者在干活的时候。
#: B2 的 exploring/explorer_check 同理：explorer 在飞 ≠ 空闲，unit_runner
#: 派发回执期间节点必须亮着。默认值语义不变（今天没有工作流处于这两态）。
INFLIGHT_WS = ("running", "verifying", "reviewing", "revising",
               "exploring", "explorer_check")


def topology(store: TopicStore | None = None) -> dict:
    """运行拓扑：目标从哪来、现在停在哪、谁在干活、经过哪些闸。

    给控制台的拓扑页用。**每个数字都有出处**：phase 计数来自
    `meta.json`（store.list），工作流活动来自 `workstreams.json`，
    网关账来自 `gateways/model/usage`，消息积压来自 message 队列，
    自主状态来自 `flow/autonomy.status()`。读不到写 null 不写 0。
    这里只读不判——画图与告警是前端的事。
    """
    from agent_stack.flow import autonomy as AUTO
    from agent_stack.gateways.model import usage as U

    store = store or TopicStore()

    # ① 流水线节点：每个阶段的 topic 数与最新几条名字
    phases = []
    by_name: dict[str, list] = {}
    for t in store.list():
        by_name.setdefault(t.phase, []).append(t)
    for p in PIPELINE:
        rows = by_name.get(p, [])
        phases.append({
            "phase": p, "label": PIPELINE_CN.get(p, p), "count": len(rows),
            "topics": [{"name": t.name, "priority": t.priority,
                        "origin": t.tag.origin} for t in rows[:4]],
        })
    sides = []
    for p in SIDES:
        rows = by_name.get(p, [])
        sides.append({
            "phase": p, "count": len(rows),
            "topics": [{"name": t.name, "priority": t.priority,
                        "paused_by": t.paused_by,
                        "closed_reason": t.closed_reason,
                        "quarantine_reason": t.quarantine_reason}
                       for t in rows[:4]],
        })
    # 隔离不是"判死"：它保留失败史与产物、不占 open_topics，但必须出现在
    # 系统图上——不然一条被隔离的 topic 在控制台里等于消失。测试锁的是
    # `sides` 的三项旁路，所以单独给一格，不混进那条契约。
    _quar = by_name.get(TopicPhase.QUARANTINED.value, [])
    quarantine = {
        "phase": TopicPhase.QUARANTINED.value, "count": len(_quar),
        "topics": [{"name": t.name, "priority": t.priority,
                    "origin": t.tag.origin,
                    "closed_reason": t.closed_reason,
                    "quarantine_reason": t.quarantine_reason}
                   for t in _quar[:6]],
    }

    # ② 角色活动：谁有会话在账、哪个角色的工作流在跑
    roles = []
    for desc in ROLE_FILE:
        roles.append({"role": desc, "desc": ROLE_FILE[desc],
                      "running_ws": 0, "sessions": 0, "model": None})
    role_by_name = {r["role"]: r for r in roles}
    open_phases = set(PIPELINE) - {"closed"}
    for t in store.list():
        if t.phase not in open_phases:
            continue
        for w in store.load_workstreams(t.name):
            r = role_by_name.get(w.agent)
            if r is not None and w.state in INFLIGHT_WS:
                r["running_ws"] += 1
        for s in sessions(store, t.name):
            r = role_by_name.get(s["role"])
            if r is not None and s.get("count"):
                r["sessions"] += int(s["count"])
                r["model"] = r["model"] or (s.get("current") or {}).get("model")

    # ③ 网关：今天的调用账 + 消息积压 + 外部闸门
    calls = {"calls": None, "ok": None, "fail": None}
    try:
        calls = {k: U.today().get(k) for k in ("calls", "ok", "fail")}
    except Exception as exc:  # noqa: swallow（usage 账本读不到：拓扑少一格数字，不挡画图）
        calls["calls"] = None
        calls["fail"] = f"{type(exc).__name__}"
    back = {}
    try:
        from agent_stack.gateways.external import api as EXT
        back = EXT.queues()
    except Exception as exc:  # noqa: swallow（队列根读不到：同上，少一格）
        back = {"error": f"{type(exc).__name__}"}
    gate = {}
    try:
        from agent_stack.gateways.external import api as EXT
        gate = EXT.external_gate(store)
    except Exception as exc:  # noqa: swallow（外部闸读不到：同上）
        gate = {"error": f"{type(exc).__name__}"}

    # ④ 输入端：人 / 外部 / 自主
    auto = {}
    try:
        auto = AUTO.status()
    except Exception as exc:  # noqa: swallow（自主状态读不到：拓扑上自主节点显示为未知）
        auto = {"error": f"{type(exc).__name__}"}
    p0_waiting = sum(1 for t in store.list()
                     if t.priority == 0
                     and t.phase not in ("closed", "failed", "legacy",
                                         "quarantined"))

    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "phases": phases, "sides": sides, "quarantine": quarantine,
        "roles": roles,
        "services": [{"role": k, "desc": v} for k, v in SERVICE_FILE.items()],
        "gateways": {
            "model": {"today": calls},
            "message": {"queues": back},
            "external": gate,
        },
        "inputs": {
            "human": {"waiting": p0_waiting},
            "autonomy": auto,
            "external_enabled": gate.get("submit_enabled"),
        },
        "engine": overview(store).get("engine", {}),
    }


def _quad_runtime_summary(store: TopicStore, topic) -> dict | None:
    if topic.engine_version != "quad_step_v1" or not topic.unit_id:
        return None
    from agent_stack.store.quad import QuadStore

    try:
        tree = QuadStore(store, topic.name).tree_view(topic.unit_id)
    except Exception as exc:  # noqa: swallow（Unit 账本读不到：运行页显示未知，不编零）
        return {"error": f"{type(exc).__name__}: {exc}"}
    nodes = []

    def walk(node: dict) -> None:
        nodes.append(node)
        for child in node.get("children") or []:
            walk(child)

    walk(tree)
    by_phase: dict[str, int] = {}
    for node in nodes:
        phase = str(node.get("phase") or "UNKNOWN")
        by_phase[phase] = by_phase.get(phase, 0) + 1
    terminal = {"COMPLETED", "FAILED"}
    inactive = {"paused", "retired"}
    return {
        "unit_phase": tree.get("phase"),
        "control_state": tree.get("control_state"),
        "total": len(nodes),
        "completed": by_phase.get("COMPLETED", 0),
        "failed": by_phase.get("FAILED", 0),
        "active": sum(1 for n in nodes if n.get("phase") not in terminal
                      and n.get("control_state") not in inactive),
        "blocked": sum(1 for n in nodes if n.get("schedule_state") == "blocked"),
        "by_phase": by_phase,
    }


# ── 运行架构 / 运行逻辑 ─────────────────────────────────────
def _runtime_phases(rows):
    by_phase: dict[str, int] = {}
    for t in rows:
        by_phase[t.phase] = by_phase.get(t.phase, 0) + 1
    phases = []
    for p in PIPELINE:
        rows_p = [t for t in rows if t.phase == p]
        phases.append({
            "phase": p, "label": PIPELINE_CN.get(p, p), "count": len(rows_p),
            "topics": [{"name": t.name, "priority": t.priority,
                        "origin": t.tag.origin, "updated_at": t.updated_at}
                       for t in rows_p[:6]],
        })
    exceptions = []
    for p, label in (("paused", "暂停"), ("failed", "判死转人工"),
                     ("quarantined", "隔离"), ("legacy", "v2 遗留")):
        rows_p = [t for t in rows if t.phase == p]
        exceptions.append({
            "phase": p, "label": label, "count": len(rows_p),
            "topics": [{"name": t.name, "priority": t.priority,
                        "origin": t.tag.origin, "paused_by": t.paused_by,
                        "paused_at_phase": t.paused_at_phase,
                        "closed_reason": t.closed_reason,
                        "failed_at_phase": t.failed_at_phase,
                        "quarantine_reason": t.quarantine_reason}
                       for t in rows_p[:6]],
        })
    return by_phase, phases, exceptions


def _runtime_autonomy_engine():
    from agent_stack.flow import autonomy as AUTO
    from agent_stack.ops import engine as EN
    auto = {}
    try:
        auto = AUTO.status()
    except Exception as exc:  # noqa: swallow（自主状态读不到：节点显示未知，不挡架构图）
        auto = {"error": f"{type(exc).__name__}: {exc}"}
    engine = {"engine": None, "why": "", "lease": {}, "halted": None}
    try:
        r = EN.resolve()
        engine = {"engine": r.get("engine"), "why": r.get("why", ""),
                  "lease": EN.holder() or {}, "halted": EN.halted().exists()}
    except Exception as exc:  # noqa: swallow（引擎判定读不到：显示未知，不伪造运行中）
        engine["why"] = f"读不到：{type(exc).__name__}: {exc}"
    loop_state = read_json(life_dir() / "flow.json", {}) or {}
    heartbeat = read_json(life_dir() / "heartbeat.json", {}) or {}
    return auto, engine, loop_state, heartbeat


def _runtime_role_activity(open_ts, wss, store):
    role_sessions: dict[str, int] = {}
    role_models: dict[str, str] = {}
    for t in open_ts:
        for s in sessions(store, t.name):
            role = str(s.get("role") or "")
            if role not in ROLE_FILE:
                continue
            role_sessions[role] = role_sessions.get(role, 0) + int(s.get("count") or 0)
            model = (s.get("current") or {}).get("model")
            if model and role not in role_models:
                role_models[role] = str(model)
    running_by_role: dict[str, int] = {r: 0 for r in ROLE_FILE}
    role_active_topics: dict[str, set] = {r: set() for r in ROLE_FILE}
    for t in open_ts:
        for w in wss.get(t.name, []):
            if w.agent in running_by_role and w.state in INFLIGHT_WS:
                running_by_role[w.agent] += 1
                role_active_topics.setdefault(w.agent, set()).add(t.name)
    return role_sessions, role_models, running_by_role, role_active_topics


def _runtime_role_cards(open_ts, wss, rows, store, auto, auto_state,
                        loop_state):
    role_sessions, role_models, running_by_role, role_active_topics = \
        _runtime_role_activity(open_ts, wss, store)
    current_name = str(loop_state.get("topic") or "")
    current_phase = next((t.phase for t in rows if t.name == current_name), "")
    if not current_phase and open_ts:
        current_name, current_phase = open_ts[0].name, open_ts[0].phase
    hint = {"explorer": {"discovering"},
            "planner": {"planning", "dispatched", "running"},
            "executor": {"running"},
            "checker": {"discovering", "planning", "running", "assembling",
                        "merging", "final_review"},
            "assembler": {"running", "assembling", "merging"},
            "manager": set()}
    manager_recent = bool(
        auto.get("enabled") and auto_state.get("last_kind") == "manager"
        and str(auto_state.get("last_at") or "")
        >= time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(time.time() - 900)))
    roles = []
    for role, desc in ROLE_FILE.items():
        duty = bool(hint.get(role, set()) & {current_phase}) if current_phase else False
        active = running_by_role.get(role, 0) > 0
        if role in ("explorer", "planner", "assembler", "checker"):
            active = active or duty
        if role == "manager":
            active = manager_recent
        roles.append({
            "role": role, "desc": desc,
            "running_ws": running_by_role.get(role, 0),
            "sessions": role_sessions.get(role, 0),
            "model": role_models.get(role),
            "active": active, "duty": duty,
            "active_topics": sorted(role_active_topics.get(role, set()))[:6],
        })
    return roles, current_name, current_phase


def _runtime_gateways(store):
    from agent_stack.gateways.external import api as EXT
    from agent_stack.gateways.model import usage as U
    calls = {"calls": None, "ok": None, "fail": None, "tokens": None}
    try:
        u = U.today()
        calls = {"calls": u.get("calls"), "ok": u.get("ok"),
                 "fail": u.get("fail"), "tokens": u.get("tokens")}
    except Exception as exc:  # noqa: swallow（账本读不到：调用数写 null，不写 0）
        calls["error"] = f"{type(exc).__name__}"
    queues = {}
    try:
        queues = EXT.queues()
    except Exception as exc:  # noqa: swallow（消息队列读不到：积压显示未知）
        queues = {"error": f"{type(exc).__name__}"}
    gate = {}
    try:
        gate = EXT.external_gate(store)
    except Exception as exc:  # noqa: swallow（外部闸读不到：提交口显示未知）
        gate = {"error": f"{type(exc).__name__}: {exc}"}
    return calls, queues, gate


def _runtime_execution(open_ts, wss, store):
    worktrees = 0
    session_slots = 0
    handoffs = 0
    for t in open_ts:
        worktrees += sum(1 for w in wss.get(t.name, []) if w.worktree)
        d = read_json(store.dir(t.name) / "sessions.json", {}) or {}
        items = d.get("sessions") if isinstance(d.get("sessions"), dict) else {}
        for slots in items.values():
            slots = [x for x in (slots or []) if isinstance(x, dict)]
            session_slots += len(slots)
            handoffs += sum(1 for x in slots
                            if str(x.get("note") or "") == "handoff")
    reports = None
    try:
        reports = len(list((life_dir() / "reports").glob("*.md")))
    except OSError:  # noqa: swallow（报告目录不可读：数字写 null）
        pass
    return {"worktrees": worktrees, "sessions": session_slots,
            "handoffs": handoffs, "reports": reports}


def _runtime_budget(RUN):
    try:
        budget_raw = RUN.panel_limits()
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了退回出厂值：与 runner 的行为一致）
        budget_raw = dict(RUN.DEFAULTS)
    budget_keys = ("discovery_rounds", "plan_rounds", "review_rounds",
                   "running_rounds", "assembly_rounds", "final_rounds",
                   "assembly_rework", "wave_concurrency", "infra_rounds",
                   "resume_cooldown_s", "max_handoffs", "handoff_window",
                   "handoff_compress_limit")
    return {k: budget_raw.get(k, RUN.DEFAULTS.get(k)) for k in budget_keys}


def _runtime_quad_budget():
    quad_budget: dict = {}
    try:
        from agent_stack import limits as L
        for key, path in (
                ("wave_concurrency", "flow.wave_concurrency"),
                ("max_total_units", "unit.max_total_units"),
                ("max_depth", "unit.max_depth"),
                ("dynamic_budget", "unit.dynamic_budget"),
                ("topic_max_calls", "unit.topic_max_calls"),
                ("topic_max_tokens", "unit.topic_max_tokens"),
                ("max_repair", "unit.max_repair"),
                ("max_supplement", "unit.max_supplement"),
                ("contract_revision_cap", "unit.contract_revision_cap"),
                ("max_rework", "pipeline.max_rework"),
                ("max_replan", "pipeline.max_replan"),
                ("max_handoffs", "pipeline.max_handoffs"),
                ("max_concurrent", "concurrency.max_concurrent"),
                ("auto_retry_max", "autonomy.auto_retry_max")):
            quad_budget[key] = L.get(path)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（面板读不到：写 error，不编 0）
        quad_budget = {"error": f"{type(exc).__name__}: {exc}"}
    return quad_budget


def _runtime_queue(open_ts, wss, quad):
    return [{
        "name": t.name, "goal": t.goal[:160], "phase": t.phase,
        "engine_version": t.engine_version, "quad": quad.get(t.name),
        "priority": t.priority, "origin": t.tag.origin,
        "updated_at": t.updated_at, "queue_boost": t.queue_boost,
        "workstreams": {
            "total": len(wss.get(t.name, [])),
            "succeeded": sum(1 for w in wss.get(t.name, []) if w.ok),
            "inflight": sum(1 for w in wss.get(t.name, [])
                            if w.state in INFLIGHT_WS),
            "pending": sum(1 for w in wss.get(t.name, [])
                           if w.state == "pending"),
            "blocked": sum(1 for w in wss.get(t.name, [])
                           if w.state in ("blocked", "stalled")),
        },
    } for t in open_ts[:16]]


def _runtime_quarantined(rows):
    return [{"name": t.name, "goal": t.goal[:120],
             "priority": t.priority, "origin": t.tag.origin,
             "updated_at": t.updated_at,
             "closed_reason": t.closed_reason,
             "quarantine_reason": t.quarantine_reason,
             "failed_at_phase": t.failed_at_phase}
            for t in rows if t.phase == TopicPhase.QUARANTINED.value]


def runtime(store: TopicStore | None = None) -> dict:
    """系统架构与运行逻辑页的数据层：真实链路 + 活状态 + 预算。

    和 `topology()` 的分工：
      · `topology()` 回答"每个阶段停了几条、今天的调用账"；
      · 这一份回答"谁把材料交给谁、程序在哪一步落权、此刻卡在哪个循环"。
    两者都只读账本；读不到写 null，不写 0。
    """
    from agent_stack.flow import runner as RUN
    store = store or TopicStore()
    rows = store.list()
    quad = {t.name: _quad_runtime_summary(store, t) for t in rows}
    wss = {t.name: store.load_workstreams(t.name) for t in rows}
    open_ts = store.open_topics()
    by_phase, phases, exceptions = _runtime_phases(rows)
    auto, engine, loop_state, heartbeat = _runtime_autonomy_engine()
    auto_state = auto.get("state") if isinstance(auto.get("state"), dict) else {}
    auto_pending = auto.get("pending_proposals")
    auto_pending_n = len(auto_pending) if isinstance(auto_pending, list) else 0
    roles, current_name, current_phase = _runtime_role_cards(
        open_ts, wss, rows, store, auto, auto_state, loop_state)
    calls, queues, gate = _runtime_gateways(store)
    execution = _runtime_execution(open_ts, wss, store)
    budget = _runtime_budget(RUN)
    quad_budget = _runtime_quad_budget()
    by_quad_phase: dict[str, int] = {}
    for summary in quad.values():
        for phase, count in (summary or {}).get("by_phase", {}).items():
            by_quad_phase[phase] = by_quad_phase.get(phase, 0) + count
    current_topic = next((t for t in rows if t.name == current_name), None)
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "engine": engine,
        "loop": loop_state,
        "heartbeat": heartbeat,
        "current": {"name": current_name, "phase": current_phase,
                    "engine_version": current_topic.engine_version if current_topic else "",
                    "quad": quad.get(current_name)},
        "phases": phases,
        "exceptions": exceptions,
        "roles": roles,
        "inputs": {
            "human": {"waiting": sum(1 for t in open_ts if t.priority == 0)},
            "external": gate,
            "autonomy": {
                "enabled": auto.get("enabled"),
                "pending": auto_pending_n,
                "last_kind": auto_state.get("last_kind"),
                "last_at": auto_state.get("last_at"),
                "next_earliest": auto.get("next_earliest"),
                "landed": auto.get("landed"),
                "limits": auto.get("limits"),
                "error": auto.get("error"),
            },
        },
        "gateways": {
            "model": {"today": calls},
            "message": {"queues": queues},
            "external": gate,
        },
        "services": units(),
        "execution": execution,
        "budget": budget,
        "quad_budget": quad_budget,
        "queue": _runtime_queue(open_ts, wss, quad),
        "quarantined": _runtime_quarantined(rows),
        "store": {"topics": len(rows), "open": len(open_ts),
                  "by_phase": by_phase, "by_quad_phase": by_quad_phase},
    }


# ── 项目树 ──────────────────────────────────────────────────
def _tree_rev_sub(rv) -> str:
    if not rv:
        return "未发生"
    return f"{rv.get('count') or 0} 次 · {rv.get('last_outcome') or '?'}"


def _tree_rev_state(rv) -> str:
    out = str((rv or {}).get("last_outcome") or "")
    if out in ("pass", "accept"):
        return "done"
    if out in ("infra", "error"):
        return "warn"
    if out in ("stalled", "blocked", "exhausted"):
        return "bad"
    return "current"


class _ProjectTreeView:
    """project_tree 的只读视图助手：把节点/键/审查状态的闭包逻辑挪出主函数。"""

    def __init__(self, sess, reviews, t, seen, wss, *, exception, stop_phase):
        self.sess = sess
        self.reviews = reviews
        self.t = t
        self.seen = seen
        self.wss = wss
        self.exception = exception
        self.stop_phase = stop_phase

    def ph_state(self, p: str) -> str:
        if self.exception and p == self.stop_phase:
            return self.t.phase
        if self.t.phase == "closed":
            return "closed" if p == "closed" else (
                "done" if p in self.seen else "pending")
        if p == self.t.phase:
            return "current"
        return "done" if p in self.seen else "pending"

    def keys(self, scope=None, target=None, role=None) -> list[str]:
        out = []
        for s in self.sess:
            if scope is not None and s.get("scope") != scope:
                continue
            if target is not None and s.get("target") != target:
                continue
            if role is not None and s.get("role") != role:
                continue
            out.append(str(s.get("key") or ""))
        return [x for x in out if x]

    @staticmethod
    def node(nid, kind, title, sub, state, **kw) -> dict:
        d = {"id": nid, "kind": kind, "title": title, "sub": sub,
             "state": state, "children": [], "session_keys": [],
             "event_prefixes": []}
        d.update(kw)
        return d

    def review_node(self, nid, gate, title):
        rv = self.reviews.get(gate)
        if not rv:
            return None
        return self.node(nid, "review", title, _tree_rev_sub(rv),
                         _tree_rev_state(rv), gate=gate,
                         event_prefixes=[gate + "."],
                         session_keys=(self.keys(scope="final")
                                       if gate == "final" else []))

    def agent(self, nid, role, title, sub, state, **kw):
        return self.node(nid, "agent", title, sub, state, role=role, **kw)

    def model_of(self, ks) -> str:
        for s in self.sess:
            if s.get("key") in ks:
                m = (s.get("current") or {}).get("model")
                if m:
                    return str(m)
        return ""

    def ws_groups(self):
        try:
            from agent_stack.flow import plan_check
            waves = plan_check.schedule(
                [w.to_dict() for w in self.wss])
            wave_of = {w["id"]: i for i, wave in enumerate(waves) for w in wave}
            out: dict[int, list] = {}
            for w in self.wss:
                out.setdefault(wave_of.get(w.id, 0), []).append(w)
            return out
        except Exception:  # noqa: swallow（分波失败退回单波：少一层排序，不改账本）
            return {0: list(self.wss)}


def _pt_edge(src, dst, kind, label, **kw) -> dict:
    return {"id": f"{kind}:{src}:{dst}", "src": src, "dst": dst,
            "kind": kind, "label": label, **kw}


def _pt_seen_and_reviews(evs, rounds, t):
    rev_by_target: dict[str, dict] = {}
    for e in evs:
        ev = str(e.get("event") or "")
        if not ev.endswith(".review"):
            continue
        tgt = str(e.get("target") or "")
        if not tgt:
            continue
        r = rev_by_target.setdefault(tgt, {"count": 0, "last_outcome": ""})
        r["count"] += 1
        r["last_outcome"] = str(e.get("outcome") or "")
    seen: set[str] = set()
    for p in PIPELINE:
        try:
            n = int(rounds.get(p, 0) or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            seen.add(p)
    for e in evs:
        ev = str(e.get("event") or "")
        if ev.startswith("plan."):
            seen.add("planning")
        elif ev.startswith("execute."):
            seen.add("running")
        elif ev.startswith("assembly."):
            seen.add("assembling")
        elif ev.startswith("final."):
            seen.add("final_review")
        elif ev.startswith("discovery."):
            seen.add("discovering")
        elif ev == "topic.closed":
            seen.add("closed")
    if t.phase in PIPELINE:
        seen.add(t.phase)
    if t.failed_at_phase:
        seen.add(t.failed_at_phase)
    if t.paused_at_phase:
        seen.add(t.paused_at_phase)
    seen.add("received")
    return rev_by_target, seen


def _pt_manager_node(view):
    if view.t.tag.origin != "manager":
        return None
    return view.agent("agent:manager", "manager", "manager",
                      "自主线提议 · 无项目内会话槽", "done",
                      scope="topic", session_keys=[],
                      event_prefixes=["autonomy.", "topic."], via="自主发起")


def _pt_discovery_node(view, reviews):
    if "discovering" not in view.seen:
        return None
    eks = [s["key"] for s in view.sess
           if s.get("role") == "explorer" and s.get("scope") != "workstream"]
    discovery = view.agent(
        "agent:explorer:discover", "explorer", "explorer · 发现",
        (f"{view.model_of(eks)} · 发现" if eks else "无独立会话槽 · 发现"),
        view.ph_state("discovering"), scope="topic", session_keys=eks,
        event_prefixes=["discovery."], via="自主发现")
    rv = reviews.get("discovery")
    discovery["children"].append(view.agent(
        "agent:checker:discover", "checker", "checker · 发现",
        (_tree_rev_sub(rv) if rv else "发现已落库 · 判位未记录") + " · 薄调用",
        _tree_rev_state(rv) if rv else "done",
        gate="discovery", event_prefixes=["discovery."], session_keys=[],
        scope="topic", via="提交审查"))
    return discovery


def _pt_workstream_node(view, w, rev_by_target):
    sk = view.keys(scope="workstream", target=w.id)
    wnode = view.agent(
        f"agent:ws:{w.id}", w.agent, f"{w.id} · {w.agent}",
        f"{WS_LABEL.get(w.state, w.state)} · {w.rounds or 0} 轮",
        w.state, scope="workstream", target=w.id,
        phase="running", session_keys=sk,
        event_prefixes=["execute.", "workstream."],
        part=w.part, write_set=list(w.write_set or []),
        read_set=list(w.read_set or []),
        depends_on=list(w.depends_on or []),
        verify_commands=list(w.verify_commands or [])[:8],
        evidence=(w.evidence or "")[:400],
        model=w.model or "", worktree=w.worktree or "",
        last_defects=list(w.last_defects or [])[:6],
        # 递归三角单元（B0b 字段；explorer/active 是默认值，
        # 前端只对偏离值渲染徽章——零行为期视觉不变）。
        role_phase=w.role_phase or "",
        ws_control=w.control_state or "",
        ws_terminal=w.terminal_outcome or "",
        unit_id=w.unit_id or "",
        contract_pins=dict(w.contract_pins or {}),
        rework_round=int(w.rework_round or 0),
        supplement_rounds=int(w.supplement_rounds or 0),
        digest_ref=bool(w.digest_ref),
        dispatch_id=w.dispatch_id or "",
        via="派发")
    ck_state = ("done" if w.state == "succeeded"
                else "bad" if w.state in ("blocked", "cancelled")
                else "warn" if w.state == "stalled"
                else "current" if w.state in INFLIGHT_WS
                else "pending")
    ck_keys = view.keys(scope="workstream", target=w.id, role="checker")
    # 这条工作流自己的审查史（execute.review target=<id>）：判过
    # 几次、最近结局——sub 用真实判次，不再用"薄调用"猜。
    wrv = rev_by_target.get(w.id)
    ck_sub = ((f"{wrv['count']} 次 · {wrv['last_outcome']}" if wrv
               else ("执行判位" if ck_keys else "薄调用"))
              + f" · {w.rounds or 0} 轮")
    wnode["children"].append(view.agent(
        f"agent:checker:{w.id}", "checker", f"checker · {w.id}",
        ck_sub, ck_state,
        gate="execute", target=w.id,
        event_prefixes=["execute."],
        session_keys=ck_keys,
        scope="workstream", via="提交审查"))
    return wnode


def _pt_planner_node(view, groups, reviews, rev_by_target):
    t = view.t
    if not ("planning" in view.seen or "dispatched" in view.seen or view.wss):
        return None
    pks = view.keys(scope="plan")
    planner = view.agent(
        "agent:planner", "planner", "planner",
        f"{view.model_of(pks) or '会话槽已轮转'} · 规划 {int(t.rounds.get('planning', 0) or 0)} 轮",
        view.ph_state("planning"), scope="plan", session_keys=pks,
        event_prefixes=["plan."], via="派发")
    rv = reviews.get("plan")
    planner["children"].append(view.agent(
        "agent:checker:plan", "checker", "checker · 规划",
        (_tree_rev_sub(rv) if rv else "规划已落库 · 判位未记录") + " · 薄调用",
        _tree_rev_state(rv) if rv else "done",
        gate="plan", event_prefixes=["plan."], session_keys=[],
        scope="plan", via="提交审查"))
    for wi in sorted(groups):
        for w in groups[wi]:
            planner["children"].append(
                _pt_workstream_node(view, w, rev_by_target))
    return planner


def _pt_assembly_node(view, reviews):
    t = view.t
    if not ("assembling" in view.seen or "merging" in view.seen
            or "final_review" in view.seen):
        return None
    aks = view.keys(scope="assembly")
    asm_state = ("current" if t.phase in ("assembling", "merging")
                 else view.ph_state("assembling"))
    asm = view.agent(
        "agent:assembler", "assembler", "assembler",
        f"{view.model_of(aks) or '会话槽已轮转'} · 汇总 {int(t.rounds.get('assembling', 0) or 0)} 轮",
        asm_state, scope="assembly", session_keys=aks,
        event_prefixes=["assembly."], via="收口")
    rv = reviews.get("assembly")
    asm["children"].append(view.agent(
        "agent:checker:assembly", "checker", "checker · 汇总",
        (_tree_rev_sub(rv) if rv else "汇总已落库 · 判位未记录") + " · 薄调用",
        _tree_rev_state(rv) if rv else "done",
        gate="assembly", event_prefixes=["assembly."], session_keys=[],
        scope="assembly", via="提交审查"))
    if "final_review" in view.seen or reviews.get("final") or view.keys(scope="final"):
        fks = view.keys(scope="final")
        frv = reviews.get("final")
        fstate = ("done" if t.phase == "closed"
                  else "current" if t.phase == "final_review"
                  else _tree_rev_state(frv) if frv else "done")
        asm["children"].append(view.agent(
            "agent:checker:final", "checker", "checker · 终审",
            f"{view.model_of(fks) or '无独立会话槽'} · " + (_tree_rev_sub(frv) if frv else "终审已落库"),
            fstate, gate="final", scope="final", session_keys=fks,
            event_prefixes=["final."], via="提交终审"))
    return asm


def _pt_edges_top(view, reviews, manager, discovery, planner):
    edges = []
    if manager and discovery:
        edges.append(_pt_edge("agent:manager", "agent:explorer:discover", "flow", "提议"))
    elif manager and planner:
        edges.append(_pt_edge("agent:manager", "agent:planner", "flow", "立项"))
    if discovery and planner:
        edges.append(_pt_edge("agent:checker:discover", "agent:planner", "flow", "通过"))
    if planner:
        rv = reviews.get("plan")
        if rv and (int(rv.get("count") or 0) > 1
                   or str(rv.get("last_outcome") or "") not in ("pass", "accept")):
            edges.append(_pt_edge(
                "agent:checker:plan", "agent:planner", "rework", "返工",
                gate="plan", event_prefixes=["plan."],
                session_keys=view.keys(scope="plan")))
    return edges


def _pt_edges_workstreams(view, wss, asm):
    edges = []
    for w in wss:
        sk = view.keys(scope="workstream", target=w.id)
        for dep in (w.depends_on or []):
            if any(x.id == dep for x in wss):
                edges.append(_pt_edge(
                    f"agent:ws:{dep}", f"agent:ws:{w.id}", "dependency", "依赖",
                    session_keys=view.keys(scope="workstream", target=dep) + sk))
        if asm:
            edges.append(_pt_edge(
                f"agent:ws:{w.id}", "agent:assembler", "flow", "汇总",
                session_keys=sk + view.keys(scope="assembly")))
        if int(w.rounds or 0) > 1 or (w.last_defects or []):
            edges.append(_pt_edge(
                f"agent:checker:{w.id}", f"agent:ws:{w.id}", "rework", "返工",
                gate="execute", event_prefixes=["execute."], session_keys=sk))
    return edges


def _pt_edges_assembly(view, reviews, asm):
    if not asm:
        return []
    edges = []
    rv = reviews.get("assembly")
    if rv and (int(rv.get("count") or 0) > 1
               or str(rv.get("last_outcome") or "") not in ("pass", "accept")):
        edges.append(_pt_edge(
            "agent:checker:assembly", "agent:assembler", "rework", "返工",
            gate="assembly", event_prefixes=["assembly."],
            session_keys=view.keys(scope="assembly")))
    if (reviews.get("final") or view.keys(scope="final")) and view.t.phase != "closed":
        edges.append(_pt_edge(
            "agent:checker:final", "agent:assembler", "rework", "打回",
            gate="final", event_prefixes=["final.", "assembly."],
            session_keys=view.keys(scope="final") + view.keys(scope="assembly")))
    return edges


def _pt_reference(view, evs):
    t, rounds = view.t, dict(view.t.rounds or {})
    # 参考轨（2026-11-18）：容器主题（unit_runner 接管）走递归流水线，
    # 经典主线对它几乎全"未走"——照画就是误导。容器主题的相位轨迹来自
    # unit.phase 事件（CAS 推进的唯一审计源），按首次到达顺序铺开；
    # 经典主题照旧走经典轨。形状两轨一致，前端零改动。
    container_seq: list[str] = []
    container_counts: dict = {}
    for e in evs:
        if str(e.get("event") or "") != "unit.phase":
            continue
        to_p = str(e.get("to") or "")
        if not to_p:
            continue
        if to_p not in container_seq:
            container_seq.append(to_p)
        container_counts[to_p] = container_counts.get(to_p, 0) + 1
    if t.phase in CONTAINER_PHASES or container_seq:
        seq = ["received"] + [p for p in container_seq if p != "received"]
        if t.phase not in seq:
            seq.append(t.phase)
        if t.phase == "closed" and "closed" not in seq:
            seq.append("closed")
        return [{"phase": p, "label": PHASE_LABEL.get(p, p),
                 "rounds": int(container_counts.get(p, 0) or 0),
                 "seen": True, "current": p == t.phase,
                 "stopped": p == view.stop_phase}
                for p in seq if p]
    return [{"phase": p, "label": PHASE_LABEL.get(p, p),
             "rounds": int(rounds.get(p, 0) or 0),
             "seen": p in view.seen, "current": p == t.phase,
             "stopped": p == view.stop_phase}
            for p in PIPELINE]


def _pt_topic_payload(view, rounds):
    t = view.t
    return {
        "name": t.name, "goal": t.goal, "phase": t.phase,
        "priority": t.priority, "origin": t.tag.origin,
        # 队列控制（提前/复原）要的字段：主题详情收口到项目树后，队列
        # 控制落在这里（renderProjectHead），不再依赖旧主题表页。
        "queue_boost": t.queue_boost,
        "created_at": t.created_at, "updated_at": t.updated_at,
        "closed_reason": t.closed_reason,
        "failed_at_phase": t.failed_at_phase,
        "paused_by": t.paused_by, "paused_at_phase": t.paused_at_phase,
        "quarantine_reason": t.quarantine_reason,
        **_auto_retry_fields(t),
        "rounds": rounds,
        # 递归三角单元字段（B0b 起落库，B2 起才有非默认值）。默认值语义
        # = "本项目无单元行为"，前端对默认值一律不渲染——今天视觉零
        # 变化，递归引擎接线后控制台自动点亮，不用再改前端。
        "unit_id": t.unit_id, "depth": int(t.depth or 0),
        "unit_kind": t.unit_kind, "children": list(t.children or []),
        "control_state": t.control_state,
        "terminal_outcome": t.terminal_outcome,
        "planner_phase": t.planner_phase,
        "escalation_round": int(t.escalation_round or 0),
        "repair_round": int(t.repair_round or 0),
        "skeleton_version": int(t.skeleton_version or 0),
        "budget_state": t.budget_state,
        "budget": dict(t.budget or {}),
        "total_units": int(t.total_units or 0),
        "degraded": list(t.degraded or []),
        "roster_count": len(t.roster or []),
        # B3 budget_tick 起 suspend_ts 才有非零值：挂起起点的 72h 计时
        # 是"整树 quarantine 倒计时"的输入——先透出，前端按需渲染。
        "suspend_ts": float(t.suspend_ts or 0),
    }


def _pt_child_units(store, t):
    # 递归子树（B2 起 children 才非空）：每个子容器给一份轻量摘要，
    # 让项目树能把"根项目横跨多个 topic"画成一棵可点击跳转的树。
    # 摘要只来自已提交的 store API（load/load_workstreams），不耦合
    # unit_runner 的 WIP 视图。诚实纪律：children 声明了但账本读不到
    # 的子容器是**异常状态**，必须以 missing 标记原样出现——静默丢弃
    # 会把账本不一致藏进一个好看的空。
    return [
        {"name": str(cname), "missing": True}
        if not store.exists(str(cname))
        else {
            "name": ct.name, "phase": ct.phase,
            "depth": int(ct.depth or 0),
            "control_state": ct.control_state,
            "terminal_outcome": ct.terminal_outcome,
            "unit_id": ct.unit_id,
            "goal": str(ct.goal or "")[:100],
            "ws": {"total": len(cw), "succeeded": sum(1 for w in cw if w.ok)},
        }
        for cname in (t.children or [])
        for ct in [store.load(str(cname))]
        for cw in [store.load_workstreams(str(cname))]
    ]


def project_tree(store: TopicStore | None = None, name: str = "") -> dict:
    """一个项目的真实拓扑树：只画这个项目账本里真的走过的分支。

    阶段轨（PIPELINE）是参考；这棵树按 `rounds`、事件和 `workstreams.json`
    生长：人提交的项目没有 discovering 就不画探索；没有工作流就只有根和
    受理；异常态单独挂在最后。节点带 `session_keys`，边带 `session_keys`
    与 `gate`，前端点节点/边时据此取会话与审查事件。
    """
    from agent_stack.flow import intervention as IV

    store = store or TopicStore()
    t = store.load(name)
    wss = store.load_workstreams(name)
    sess = sessions(store, name)
    evs = events(store, name, limit=800)
    ivs = IV.summary(store, name)
    try:
        graph = topic_graph(store, name)
    except Exception:  # noqa: swallow（图数据坏了：树仍可用工作流与事件重建）
        graph = {}
    rounds = dict(t.rounds or {})
    reviews = {str(r.get("gate") or ""): r for r in (graph.get("reviews") or [])}
    rev_by_target, seen = _pt_seen_and_reviews(evs, rounds, t)
    stop_phase = t.paused_at_phase or t.failed_at_phase or ""
    exception = t.phase in ("paused", "failed", "quarantined")
    view = _ProjectTreeView(sess, reviews, t, seen, wss,
                            exception=exception, stop_phase=stop_phase)
    groups = view.ws_groups() if wss else {}
    manager = _pt_manager_node(view)
    discovery = _pt_discovery_node(view, reviews)
    planner = _pt_planner_node(view, groups, reviews, rev_by_target)
    asm = _pt_assembly_node(view, reviews)
    branches = [b for b in (manager, discovery, planner, asm) if b]
    if not branches:
        branches.append(view.node("agent:none", "empty", "无 agent 记录",
                                  "这条项目没有 agent 会话/工作流", "pending", via=""))
    root_state = ("closed" if t.phase == "closed"
                  else t.phase if (exception or t.phase == "legacy") else "current")
    root = view.node(
        "root", "topic", name,
        f"{PHASE_LABEL.get(t.phase, t.phase)} · P{t.priority} · {t.tag.origin}",
        root_state, phase=t.phase, goal=t.goal, priority=t.priority,
        origin=t.tag.origin, scope="topic", event_prefixes=["topic."],
        session_keys=view.keys(scope="topic"), children=branches,
        # 递归三角单元字段：抽屉详情直接读节点字段；默认值前端不渲染。
        unit_id=t.unit_id, depth=int(t.depth or 0),
        unit_kind=t.unit_kind, child_topics=list(t.children or []),
        control_state=t.control_state,
        terminal_outcome=t.terminal_outcome,
        escalation_round=int(t.escalation_round or 0),
        repair_round=int(t.repair_round or 0),
        skeleton_version=int(t.skeleton_version or 0),
        budget_state=t.budget_state, budget=dict(t.budget or {}),
        degraded=list(t.degraded or []),
        roster_count=len(t.roster or []),
        suspend_ts=float(t.suspend_ts or 0))
    edges = (_pt_edges_top(view, reviews, manager, discovery, planner)
             + _pt_edges_workstreams(view, wss, asm)
             + _pt_edges_assembly(view, reviews, asm))
    ref = _pt_reference(view, evs)
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "name": name,
        "topic": _pt_topic_payload(view, rounds),
        "child_units": _pt_child_units(store, t),
        "reference": ref,
        "actual": [p for p in PIPELINE if p in seen],
        "tree": root,
        "edges": edges,
        "reviews": list(reviews.values()),
        "sessions": sess,
        "interventions": ivs,
    }


# ── topic ───────────────────────────────────────────────────
def _last_event(store: TopicStore, name: str) -> dict:
    p = store.dir(name) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-1:]
    except OSError:
        return {}
    for ln in lines:
        try:
            return json.loads(ln)
        except ValueError:  # noqa: swallow（最后一行只可能是崩溃时写了一半，这一条读不到就退回"没有最近事件"）
            continue
    return {}


def topics(store: TopicStore | None = None, *, limit: int = 200) -> list[dict]:
    """主题总账。HTTP 轮询路径（不传 store）走 6s TTL 缓存——每轮询一次
    会对全部 topic 各读 meta/workstreams/interventions/事件尾，是树莓派
    SD 卡 IO 的大头；缓存命中期账本最多旧 6s，与 5s 轮询同量级，且任何
    写动作（action）都会立刻失效缓存。显式传 store 的调用方（测试、内部
    对账）拿实时账本，天然绕开缓存。"""
    if store is not None:
        return _topics_uncached(store, limit=limit)
    return _cached("topics", 6.0,
                   lambda: _topics_uncached(TopicStore(), limit=limit))


def _auto_retry_fields(t) -> dict:
    from agent_stack import limits as L

    retries = int(getattr(t, "auto_retries", 0) or 0)
    backoff = int(getattr(t, "auto_backoff_s", 0) or 0)
    retry_at = None
    if retries or backoff:
        cooldown = int(L.get("autonomy.auto_retry_cooldown_s", 1800) or 0)
        try:
            started = datetime.strptime(
                str(t.updated_at), "%Y-%m-%d %H:%M:%S").timestamp()
        except (TypeError, ValueError):
            started = None
        if started is not None:
            retry_at = started + max(cooldown, backoff)
    return {"auto_retries": retries, "auto_backoff_s": backoff,
            "auto_retry_at_ts": retry_at}


def _topics_uncached(store: TopicStore, *, limit: int = 200) -> list[dict]:
    from agent_stack.flow import intervention as IV

    store = store or TopicStore()
    out = []
    for t in store.list():
        wss = store.load_workstreams(t.name)
        ivs = IV.summary(store, t.name)
        out.append({
            "name": t.name,
            "goal": t.goal,
            "phase": t.phase,
            "origin": t.tag.origin,
            "priority": t.priority,
            "submitted_by": t.tag.submitted_by,
            "created_at": t.created_at,
            "updated_at": t.updated_at,
            "rounds": t.rounds,
            "paused_by": t.paused_by,
            "paused_at_phase": t.paused_at_phase,
            "closed_reason": t.closed_reason,
            "failed_at_phase": t.failed_at_phase,
            "quarantine_reason": t.quarantine_reason,
            **_auto_retry_fields(t),
            # 递归三角单元（B0b）：主题表只挑三个一目了然的字段；默认值
            # 前端不渲染（默认零渲染契约，与 project_tree 一致）。
            "depth": int(t.depth or 0),
            "control_state": t.control_state,
            "terminal_outcome": t.terminal_outcome,
            "workstreams": {
                "total": len(wss),
                "succeeded": sum(1 for w in wss if w.ok),
                "running": sum(1 for w in wss
                               if w.state == "running"),
                "pending": sum(1 for w in wss if w.state == "pending"),
                "blocked": sum(1 for w in wss
                               if w.state in ("blocked", "stalled")),
            },
            "interventions": {"pending": ivs["pending"],
                              "delivered": ivs["delivered"],
                              "rejected": ivs["rejected"]},
            "last_event": _last_event(store, t.name),
        })
    out.sort(key=lambda x: (x["priority"], x["created_at"] or ""), reverse=False)
    return out[:limit]


def sessions(store: TopicStore, name: str) -> list[dict]:
    """这个 topic 的会话账本，并把每条会话映射到"介入作用域"。

    映射规则是**控制台能提供"改这条会话"的前提**：人点的那条会话属于
    哪个部分，介入就该打回哪个部分。映射错了，人的意见会落到别的工作流上，
    而界面上看不出来。
    """
    d = read_json(store.dir(name) / "sessions.json", {}) or {}
    rows = d.get("sessions") if isinstance(d.get("sessions"), dict) else {}
    out = []
    for key, items in rows.items():
        role, _, rest = str(key).partition(":")
        if role == "planner":
            scope, target = "plan", ""
        elif role == "assembler":
            scope, target = "assembly", ""
        elif role == "checker" and rest == "final":
            scope, target = "final", ""
        elif role in ("explorer", "executor", "scribe") and rest:
            scope, target = "workstream", rest
        else:
            scope, target = "topic", ""
        items = [x for x in (items or []) if isinstance(x, dict)]
        out.append({
            "key": key, "role": role, "scope": scope, "target": target,
            "count": len(items),
            "current": (items[-1] if items else {}),
            "history": items[-8:],
        })
    out.sort(key=lambda x: (x["role"], x["key"]))
    return out


def _tail_lines(path: Path, limit: int, *, max_bytes: int = 4 * 1024 * 1024) -> list[str]:
    if limit <= 0:
        return []
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        start = max(0, size - max_bytes)
        boundary = start == 0
        if start:
            fh.seek(start - 1)
            boundary = fh.read(1) == b"\n"
        fh.seek(start)
        data = fh.read()
    lines = data.splitlines()
    if not boundary and lines:
        lines = lines[1:]
    return [line.decode("utf-8", "replace") for line in lines[-limit:]]

def events(store: TopicStore, name: str = "", *, limit: int = 120) -> list[dict]:
    """事件流。`name` 为空时合并全部 topic + 自主流水 + 限额审计。"""
    rows: list[dict] = []
    names = [name] if name else [t.name for t in store.list()]
    for n in names:
        p = store.dir(n) / "events.jsonl"
        try:
            lines = _tail_lines(p, limit)
        except OSError:  # noqa: swallow（这个 topic 还没有事件文件：刚建的、或还没轮到它跑）
            continue
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过——同一文件里其他事件照样读得到）
                continue
            rows.append({**e, "topic": n, "source": "topic"})
    for fn, src in (("autonomy.jsonl", "autonomy"),
                    ("limits-audit.jsonl", "limits")):
        p = life_dir() / fn
        try:
            lines = _tail_lines(p, limit)
        except OSError:  # noqa: swallow（~/life 里的自主/限额流水是后加的，没有就是没有）
            continue
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（自主流水写到一半的坏行跳过：面板事件列表少一条，不改判任何状态）
                continue
            rows.append({**e, "source": src, "topic": e.get("topic", "")})
    rows.sort(key=lambda x: str(x.get("ts") or ""))
    return rows[-limit:]


def _tree(root: Path, *, limit: int = 60) -> list[dict]:
    out = []
    if not root.is_dir():
        return out
    try:
        for p in sorted(root.rglob("*")):
            if p.is_dir() or ".git" in p.parts:
                continue
            rel = p.relative_to(root).as_posix()
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            out.append({"path": rel, "bytes": size})
            if len(out) >= limit:
                break
    except OSError as exc:
        # 走到一半目录被删/没权限：已列出的那部分照样有用，但必须让人看出
        # "这不是全部"——静默返回半截列表会被读成"workspace 里就这些文件"。
        out.append({"path": "（列表读取中断）", "bytes": 0,
                    "error": f"{type(exc).__name__}: {exc}"})
    return out


# ── 交付物（每个项目一个文件夹）──────────────────────────────
def _dlv():
    from agent_stack.flow import deliverables as DLV
    return DLV


def _dlv_files(manifest: dict) -> list[dict]:
    """manifest 的 files 归一成 [{path, bytes, sha256, source, workstream}]。

    兼容 v1（files 是字符串列表）——回填/升级中间态不该让面板整块读不出。
    """
    out = []
    for x in (manifest.get("files") or []):
        if isinstance(x, dict):
            out.append(x)
        elif str(x).strip():
            out.append({"path": f"files/{str(x).lstrip('/')}", "source": str(x),
                        "bytes": None})
    return out


def deliveries(store: TopicStore | None = None, *, limit: int = 400) -> dict:
    """全部交付包的一览（网页「交付物」页）。

    直接扫 manifest，不依赖 index.json 是否最新——索引是给人看的快照，
    面板要的是"此刻磁盘上真的有什么"。`store` 参数只为调用方形状统一，
    这里不需要账本：交付包本身已经是自足的。
    """
    dlv = _dlv()
    items = []
    for m in dlv.load_all():
        files = _dlv_files(m)
        wss = m.get("workstreams") or []
        verify = m.get("verify") or {}
        leaf_out = sum(1 for f in files
                       if f.get("source") == "leaf_worktree")
        weak = sorted(k for k, v in ((verify.get("acceptance") or {}).items()
                      if isinstance(verify.get("acceptance"), dict) else [])
                      if v in ("existence", "none", "mixed"))
        items.append({
            "topic": str(m.get("topic") or ""),
            "goal": str(m.get("goal") or "")[:400],
            "closed_at": str(m.get("closed_at") or ""),
            "closed_reason": str(m.get("closed_reason") or ""),
            "audit": m.get("audit"),
            "verify": verify,
            "completeness": m.get("completeness") or {"status": "unknown"},
            "missing": m.get("missing") or [],
            "weak_acceptance": weak,
            "leaf_output_files": leaf_out,
            "source_epic": str(m.get("source_epic") or ""),
            "origin": str(m.get("origin") or ""),
            "count": len(files),
            "bytes": sum(int(f.get("bytes") or 0) for f in files),
            "generated_at": str(m.get("collected_at") or ""),
            "dir": str(dlv.delivery_dir(str(m.get("topic") or ""))),
            "workstreams": {
                "total": len(wss),
                "succeeded": sum(1 for w in wss
                                 if str(w.get("state") or "") == "succeeded"),
            },
        })
    return {"ok": True, "root": str(dlv.root()), "count": len(items),
            "items": items[:max(1, limit)]}


def delivery(store: TopicStore, name: str, *, preview_limit: int = 12000) -> dict:
    """一个项目的交付包：说明/报告/文件清单。读不到就诚实报"没有"。"""
    t = store.load(name)
    dlv = _dlv()
    dest = dlv.delivery_dir(name)
    m = dlv.load_manifest(name)
    files = _dlv_files(m or {})
    total = sum(int(f.get("bytes") or 0) for f in files)
    readme = ""
    report = ""
    if m:
        readme = _read_text(dest / dlv.README, preview_limit)
        report = _read_text(dest / dlv.REPORT_COPY, preview_limit)
    return {
        "ok": True,
        "ready": bool(m),
        "phase": t.phase,
        "topic": name,
        "dir": str(dest),
        "generated_at": str((m or {}).get("collected_at") or ""),
        "closed_at": str((m or {}).get("closed_at") or t.updated_at or ""),
        "closed_reason": str((m or {}).get("closed_reason") or t.closed_reason or ""),
        "audit": (m or {}).get("audit"),
        "verify": (m or {}).get("verify"),
        "completeness": (m or {}).get("completeness") or {"status": "unknown"},
        "count": len(files),
        "bytes": total,
        "files": files,
        "missing": (m or {}).get("missing") or [],
        "source_epic": str((m or {}).get("source_epic") or ""),
        "result": (m or {}).get("result"),
        "brief": (m or {}).get("brief"),
        "brief_file": (m or {}).get("brief_file"),
        "scorecard": (m or {}).get("scorecard"),
        "readme": readme,
        "report": report,
        "why": "" if m else ("项目还没交付" if t.phase != "closed"
                             else "尚未收集（回填任务会在系统空闲时补）"),
    }


def _read_text(path: Path, limit: int = 0) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit) if limit > 0 else fh.read()
    except OSError:
        return ""


def _delivery_brief(store: TopicStore, name: str) -> dict:
    """topic_detail 里的紧凑交付摘要（不读 README/报告全文）。"""
    dlv = _dlv()
    m = dlv.load_manifest(name) or {}
    files = _dlv_files(m)
    verify = m.get("verify") or {}
    leaf_out = sum(1 for f in files if f.get("source") == "leaf_worktree")
    return {
        "ready": bool(m),
        "dir": str(dlv.delivery_dir(name)),
        "generated_at": str(m.get("collected_at") or ""),
        "count": len(files),
        "bytes": sum(int(f.get("bytes") or 0) for f in files),
        "audit": m.get("audit"),
        "verify": verify,
        "leaf_output_files": leaf_out,
        "result_ready": bool(m.get("result")),
        "brief_ready": bool(m.get("brief_file")),
        "scorecard_status": (m.get("scorecard") or {}).get("status") or "",
        "why": "" if m else "尚未收集",
    }


def delivery_file(store: TopicStore, name: str, rel: str) -> dict:
    """读交付包里的一个文件。越界/不存在返回 `{ok:False}`。

    **一律当纯文本/附件送前端**：交付物是模型生成的 HTML/SVG，按原
    content-type 内联会在看板同源里执行脚本（令牌 cookie 就在同源）。
    """
    if not store.exists(name):
        return {"ok": False, "why": "topic 不存在"}
    p = _dlv().resolve_file(name, rel)
    if p is None:
        return {"ok": False, "why": "文件不存在或路径越界"}
    suffix = p.suffix.lower()
    try:
        data = p.read_bytes()
    except OSError as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
    image = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp"}
    if suffix in image:
        return {"ok": True, "bytes": data, "ctype": image[suffix],
                "name": p.name}
    if suffix in (".md", ".txt", ".json", ".jsonl", ".py", ".sh", ".toml",
                  ".yaml", ".yml", ".csv", ".html", ".css", ".js", ".xml",
                  ".ini", ".cfg", ".log") or p.name == "README":
        return {"ok": True, "bytes": data,
                "ctype": "text/plain; charset=utf-8", "name": p.name}
    return {"ok": True, "bytes": data, "ctype": "application/octet-stream",
            "name": p.name}


def topic_detail(store: TopicStore, name: str) -> dict:
    from agent_stack.flow import delivery_standard as DS
    from agent_stack.flow import intervention as IV
    from agent_stack.flow import task_brief as TB

    t = store.load(name)
    brief_info = TB.summary(store, name)
    scorecard_info = DS.load_scorecard(store, name)
    wss = store.load_workstreams(name)
    ws_dir = store.dir(name) / "workspace"
    report = ""
    try:
        report = (store.dir(name) / "report.md").read_text(encoding="utf-8")[:12000]
    except OSError:  # noqa: swallow（report.md 只有汇总跑完才有，前几个阶段本来就没有）
        pass
    quad_tree = None
    if t.engine_version == "quad_step_v1":
        from agent_stack.store.quad import QuadStore

        try:
            quad_tree = QuadStore(store, name).tree_view(t.unit_id)
        except Exception as exc:  # noqa: swallow（Unit 账本读不到：详情页带错误继续出，不拖垮整页）
            quad_tree = {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "name": t.name,
        "goal": t.goal,
        "phase": t.phase,
        "engine_version": t.engine_version,
        "quad_tree": quad_tree,
        "origin": t.tag.origin,
        "priority": t.priority,
        "tag": t.tag.to_dict(),
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "rounds": t.rounds,
        "paused_by": t.paused_by,
        "paused_at_phase": t.paused_at_phase,
        "closed_reason": t.closed_reason,
        "failed_at_phase": t.failed_at_phase,
        "quarantine_reason": t.quarantine_reason,
        **_auto_retry_fields(t),
        "assembly_model": t.assembly_model,
        "human_feedback": t.human_feedback,
        # 递归三角单元字段（B0b）：默认值语义 = "无单元行为"，前端按需渲染。
        "unit_id": t.unit_id, "depth": int(t.depth or 0),
        "unit_kind": t.unit_kind, "children": list(t.children or []),
        "control_state": t.control_state,
        "terminal_outcome": t.terminal_outcome,
        "resume_phase": t.resume_phase,
        "planner_phase": t.planner_phase,
        "escalation_round": int(t.escalation_round or 0),
        "repair_round": int(t.repair_round or 0),
        "skeleton_version": int(t.skeleton_version or 0),
        "budget_state": t.budget_state, "budget": dict(t.budget or {}),
        "total_units": int(t.total_units or 0),
        "degraded": list(t.degraded or []),
        "roster": list(t.roster or []),
        "suspend_ts": float(t.suspend_ts or 0),
        "workstreams": [w.to_dict() for w in wss],
        "sessions": sessions(store, name),
        "interventions": IV.summary(store, name),
        "events": events(store, name, limit=60),
        "report": report,
        "files": _tree(ws_dir),
        "delivery": _delivery_brief(store, name),
        # 任务书（系统如何理解目标）与交付标准评分卡（确定性检查）。
        # 只读已落盘文件：不在详情页重算哈希，避免拖慢控制台。
        "brief": brief_info,
        "scorecard": scorecard_info,
    }


def _unit_session_info(key: str, unit_id: str) -> dict | None:
    """会话槽键 → `{role, task_id}`；只认当前 Unit 的槽。

    兼容两种键形状：
      · 新（跨 epoch 延续）：`<root>:<unit>:<role>[:task:<task_id>]`
      · 旧（历史账本）：    `<root>:<unit>:e<N>:<role>[:task:<task_id>]`
    旧键不能因为改了格式就从 Unit 详情里消失——历史会话仍要能点进去看。
    """
    parts = str(key or "").split(":")
    if len(parts) < 3 or parts[1] != str(unit_id):
        return None
    idx = 2
    if idx < len(parts) and parts[idx].startswith("e") \
            and parts[idx][1:].isdigit():
        idx += 1
    if idx >= len(parts) or not parts[idx]:
        return None
    role = parts[idx]
    rest = parts[idx + 1:]
    task_id = ""
    if len(rest) >= 2 and rest[0] == "task":
        task_id = ":".join(rest[1:])
    return {"role": role, "task_id": task_id}


def _unit_feedback_rows(root: Path, json_file, read_errors: list[str]
                        ) -> tuple[list[dict], bool]:
    feedback: list[dict] = []
    feedback_dir = root / "task_feedback"
    feedback_truncated = False
    try:
        feedback_files = sorted(feedback_dir.glob("*.json"))
        feedback_truncated = len(feedback_files) > 100
        for path in feedback_files[-100:]:
            if path.is_symlink() or not path.is_file():
                continue
            data = json_file(path.relative_to(root).as_posix(), limit=256 * 1024)
            if isinstance(data, dict):
                feedback.append({"file": path.name, **data})
    except OSError as exc:
        read_errors.append(f"task_feedback: {type(exc).__name__}")
    return feedback, feedback_truncated


def _unit_events(root: Path, unit_id: str, read_errors: list[str]
                 ) -> tuple[list[dict], bool]:
    events: list[dict] = []
    events_truncated = False
    event_path = root / "events.jsonl"
    try:
        raw_events = event_path.read_bytes()
        if len(raw_events) > 256 * 1024:
            raw_events = raw_events[-256 * 1024:]
            events_truncated = True
        for line in raw_events.decode("utf-8", "replace").splitlines()[-200:]:
            try:
                event = json.loads(line)
            except ValueError:  # noqa: swallow（损坏的单行事件跳过，其余事件仍可读）
                continue
            if isinstance(event, dict):
                events.append({"unit_id": unit_id, **event})
    except FileNotFoundError:  # noqa: swallow（刚创建的 Unit 尚无事件文件是合法空态）
        pass
    except OSError as exc:
        read_errors.append(f"events.jsonl: {type(exc).__name__}")
    return events, events_truncated


def _unit_interventions(root: Path, unit_id: str, read_errors: list[str]
                        ) -> tuple[list[dict], bool]:
    interventions: list[dict] = []
    iv_dir = root / "interventions"
    interventions_truncated = False
    try:
        intervention_files = sorted(iv_dir.glob("*/request.json"))
        interventions_truncated = len(intervention_files) > 100
        for path in intervention_files[-100:]:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                request = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # noqa: swallow（记录不可读路径后跳过该介入请求）
                read_errors.append(f"interventions/{path.parent.name}/request.json: unreadable")
                continue
            if (isinstance(request, dict)
                    and (request.get("unit_id") == unit_id
                         or unit_id in (request.get("affected_unit_ids") or []))):
                interventions.append(request)
    except OSError as exc:
        read_errors.append(f"interventions: {type(exc).__name__}")
    return interventions, interventions_truncated


def _unit_session_rows(session_file, unit_id: str, unit) -> list[dict]:
    unit_sessions: list[dict] = []
    usage = unit.session_usage or {}
    session_rows = session_file.get("sessions") if isinstance(session_file, dict) else {}
    for key, history in (session_rows or {}).items():
        key = str(key)
        info = _unit_session_info(key, unit_id)
        if info is None:
            continue
        history = [item for item in (history or []) if isinstance(item, dict)]
        unit_sessions.append({
            "key": key,
            "role": info["role"],
            "task_id": info["task_id"],
            "count": len(history),
            "current": history[-1] if history else {},
            "history": [{**h, "usage": usage.get(str(h.get("id") or ""), {})}
                        for h in history],
        })
    return unit_sessions


def quad_unit_detail(store: TopicStore | None = None, name: str = "",
                     unit_id: str = "") -> dict:
    """Read one Quad Unit's plan, task receipts, events, interventions and sessions."""
    from agent_stack.store.quad import QuadStore

    store = store or TopicStore()
    try:
        topic = store.load(name)
    except KeyError:
        return {"ok": False, "why": "topic not found"}
    if topic.engine_version != "quad_step_v1":
        return {"ok": False, "why": "topic is not a Quad workflow"}
    qs = QuadStore(store, name)
    try:
        unit = qs.load(unit_id)
    except (KeyError, ValueError):
        return {"ok": False, "why": "unit not found"}

    root = qs.root / unit_id
    read_errors: list[str] = []

    def json_file(filename: str, limit: int = 1024 * 1024):
        path = root / filename
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            read_errors.append(f"{filename}: {type(exc).__name__}")
            return None
        if len(raw) > limit:
            read_errors.append(f"{filename}: exceeds {limit} bytes")
            return None
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            read_errors.append(f"{filename}: invalid JSON")
            return None
        return value

    def text_file(path: Path, limit: int):
        try:
            with path.open("rb") as fh:
                raw = fh.read(limit + 1)
        except FileNotFoundError:
            return {"text": "", "truncated": False}
        except OSError as exc:
            read_errors.append(f"{path.name}: {type(exc).__name__}")
            return {"text": "", "truncated": False}
        truncated = len(raw) > limit
        return {"text": raw[:limit].decode("utf-8", "replace"),
                "truncated": truncated}

    plan = json_file("phase1_plan.json")
    subdivision = json_file("phase4_subdivision.json")
    runs = json_file("task_runs.json") or {"tasks": {}}
    if not isinstance(runs, dict) or not isinstance(runs.get("tasks"), dict):
        read_errors.append("task_runs.json: invalid task map")
        runs = {"tasks": {}}

    feedback, feedback_truncated = _unit_feedback_rows(root, json_file, read_errors)
    events, events_truncated = _unit_events(root, unit_id, read_errors)
    interventions, interventions_truncated = _unit_interventions(
        root, unit_id, read_errors)
    session_file = read_json(store.dir(name) / "sessions.json", {}) or {}
    unit_sessions = _unit_session_rows(session_file, unit_id, unit)

    phase_feedback_files = sorted(root.glob("*_feedback.txt"))
    return {
        "ok": True,
        "unit": unit.to_dict(),
        "plan": plan if isinstance(plan, dict) else None,
        # C4 项目结构树决策：children + aspects 覆盖矩阵，供控制台/外部投影审计。
        "subdivision": subdivision if isinstance(subdivision, dict) else None,
        "task_runs": runs.get("tasks", {}),
        "task_feedback": feedback,
        "task_feedback_truncated": feedback_truncated,
        "phase_feedback": {
            path.name: text_file(path, 12000)
            for path in phase_feedback_files[:20]
            if not path.is_symlink() and path.is_file()
        },
        "phase_feedback_truncated": len(phase_feedback_files) > 20,
        "knowledge": text_file(root / "phase1_knowledge.md", 12000),
        "deliverable": text_file(root / "phase2_deliverable.md", 24000),
        "events": events,
        "events_truncated": events_truncated,
        "interventions": interventions,
        "interventions_truncated": interventions_truncated,
        # 未决议升级（open）供控制台决议按钮：expected_rev/epoch 取
        # unit 本体（to_dict），这里只给决议所需的 id/cause/status。
        "escalations": qs.list_escalations(unit_id),
        "sessions": unit_sessions,
        "read_errors": read_errors,
    }


# ── 按主题的真实拓扑与会话记录 ──────────────────────────────
def topic_graph(store: TopicStore, name: str) -> dict:
    """一条 topic 的**真实运行拓扑**——它实际经过了什么、谁在干活。

    用户要求拓扑"是活的、真实的、按 topic 的"：搜索型任务可能根本没有
    执行者（workstream 全是 explorer），有的部分被打回过三次。这些只能
    从账本重建，不能画预设流程图：
      · 阶段路径 = rounds 里有计数的阶段（真的跑过）+ 当前阶段；
      · agent    = workstreams.json 里真实的角色与状态；
      · 审查环   = events 里真实发生的 {gate}.review（审了几轮、结局）；
      · 会话     = sessions.json 的真实会话槽。
    """
    from agent_stack.flow import intervention as IV

    t = store.load(name)
    wss = store.load_workstreams(name)
    order = {p: i for i, p in enumerate(
        ("received", "tagged", "discovering", "planning", "dispatched",
         "running", "assembling", "merging", "final_review", "closed"))}
    path = [p for p in sorted(order, key=order.get)
            if int((t.rounds or {}).get(p, 0)) > 0 or p == t.phase]
    if t.failed_at_phase and t.failed_at_phase not in path:
        path.append(t.failed_at_phase)

    # agent 归并：同一角色可能负责多个部分
    agents: dict[str, dict] = {}
    for w in wss:
        a = agents.setdefault(w.agent, {
            "agent": w.agent, "parts": [], "states": {}, "rounds": 0,
            "model": ""})
        a["parts"].append(w.id)
        a["states"][w.id] = w.state
        a["rounds"] += int(w.rounds or 0)
        a["model"] = a["model"] or (w.model or "")

    # 审查环：{gate}.review 事件（record() 写的）
    reviews: dict[str, dict] = {}
    p = store.dir(name) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:  # noqa: swallow（写了一半的坏行跳过：同文件其余事件照读；丢一条事件只影响拓扑页的一格显示，不判任何状态）
            continue
        ev = str(e.get("event") or "")
        if not ev.endswith(".review"):
            continue
        gate = ev[:-len(".review")]
        r = reviews.setdefault(gate, {"gate": gate, "count": 0,
                                      "last_outcome": "", "last_defects": []})
        r["count"] += 1
        r["last_outcome"] = str(e.get("outcome") or "")
        r["last_defects"] = [str(x)[:80]
                             for x in (e.get("defects") or [])[:2]]

    return {
        "name": name, "goal": t.goal, "phase": t.phase,
        "origin": t.tag.origin, "priority": t.priority,
        "queue_boost": t.queue_boost,
        "path": path, "agents": list(agents.values()),
        "workstreams": [w.to_dict() for w in wss],
        "reviews": list(reviews.values()),
        "sessions": sessions(store, name),
        "interventions": IV.summary(store, name),
    }


def _transcript_reply(store: TopicStore, name: str, key: str, *,
                      limit: int, offset: int,
                      session_id: str = "", seq: int = 0,
                      total: int = 0) -> dict | None:
    """Hermes 会话库读不到时的回退：系统自己的转录账本。

    HTTP / mailbox 驱动没有 Hermes state.db；CLI 换引擎后也可能没有。
    转录层与运行时无关，控制台必须能从这里读到同一段对话，而不是空白。
    `session_id` 非空时只取该会话的轮次（槽位里换过人就按选中那条会话过滤）。
    """
    from agent_stack.store import transcripts as TR
    rows = TR.messages(store.root, name, key,
                       session_id=session_id or None)
    if not rows:
        return None
    hard = max(1, min(int(limit or 80), 2000))
    offset = max(0, int(offset or 0))
    end = max(0, len(rows) - offset)
    start = max(0, end - hard)
    shown = rows[start:end]
    return {"ok": True, "source": "transcript", "key": key,
            "session_id": session_id, "seq": seq,
            "total": total or 1,
            "count": len(rows), "returned": len(shown),
            "truncated": start > 0, "has_more": start > 0,
            "next_offset": offset + len(shown), "offset": offset,
            "content_truncated": 0, "messages": shown}


def session_messages(store: TopicStore, name: str, key: str,
                     seq: int = -1, limit: int = 80,
                     full: bool = False, offset: int = 0) -> dict:
    """某条会话槽的**具体对话记录**（读 Hermes 会话库，只读）。

    "点进去能看到具体会话记录"落在这一格：sessions.json 只记 id 与条数，
    这里按槽位取会话 id，再从 messages 表把角色/工具/内容读成结构化行。
    seq=-1 取当前会话；库读不到返回 error，不编内容。

    `full=True` 供项目树的会话抽屉使用：不按默认 80 条截尾，正文上限放宽到
    16000 字符；SQL 只取当前分页窗口，避免把整个会话库先读进内存。返回里带
    `returned / count / truncated / content_truncated`，界面必须如实说出来。
    """
    import sqlite3

    from agent_stack.ports import session as PSESSION

    hist = PSESSION.as_session_store(store).history(name, key)
    if not hist:
        fallback = _transcript_reply(store, name, key, limit=limit,
                                     offset=offset)
        if fallback is not None:
            return fallback
        return {"ok": False, "why": "该槽位还没有会话"}
    idx = len(hist) - 1 if seq < 0 else max(0, min(int(seq), len(hist) - 1))
    entry = hist[idx]
    sid = str(entry.get("id") or "")
    if not sid:
        return {"ok": False, "why": "会话 id 缺失"}
    cap = 16000 if full else 4000
    hard = max(1, min(int(limit or 80), 2000))
    offset = max(0, int(offset or 0))
    rows: list[dict] = []
    total = 0
    content_truncated = 0
    found = False
    for db in PSESSION.default_dbs():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:  # noqa: swallow（这个库打不开换下一个）
            continue
        try:
            counted = con.execute(
                "select count(*), coalesce(sum(case when length(coalesce(content,'')) > ?"
                " then 1 else 0 end),0) from messages where session_id = ?",
                (cap, sid)).fetchone()
            total = int(counted[0] or 0)
            content_truncated = int(counted[1] or 0)
            if not total:
                continue
            found = True
            offset = min(offset, total)
            end = total - offset
            start = max(0, end - hard)
            got = con.execute(
                "select role, coalesce(tool_name,''), substr(coalesce(content,''),1,?),"
                " timestamp, case when length(coalesce(content,'')) > ? then 1 else 0 end"
                " from messages where session_id = ? order by timestamp"
                " limit ? offset ?", (cap, cap, sid, end - start, start)).fetchall()
            rows = [{"role": r[0], "tool": r[1], "content": str(r[2]),
                     "ts": r[3], **({"content_truncated": True} if r[4] else {})}
                    for r in got]
        except sqlite3.Error:  # noqa: swallow（schema 不合/被锁：换下一个库）
            found = False
            rows = []
        finally:
            con.close()
        if found:
            break
    if not found:
        fallback = _transcript_reply(store, name, key, limit=limit,
                                     offset=offset, session_id=sid, seq=idx,
                                     total=len(hist))
        if fallback is not None:
            return fallback
        return {"ok": False, "why": f"会话 {sid} 在会话库里读不到（可能被清理）"}
    shown = rows
    return {"ok": True, "key": key, "session_id": sid, "seq": idx,
            "total": len(hist), "count": total, "returned": len(shown),
            "truncated": offset + len(shown) < total, "has_more": offset + len(shown) < total,
            "next_offset": offset + len(shown), "offset": offset,
            "content_truncated": content_truncated,
            "messages": shown}


# ── 架构 ────────────────────────────────────────────────────
def architecture(*, refresh: bool = False) -> dict:
    def _load():
        src = _stack() / "src" / "agent_stack"
        layers = []
        edges: dict[str, int] = {}
        for d in LAYERS:
            p = src / d
            files = sorted(p.rglob("*.py")) if p.is_dir() else []
            loc = 0
            skipped = 0
            mods = []
            for f in files:
                try:
                    text = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    # 单个文件读不到就跳过它，但要把数量报出来：`files` 统计的
                    # 是存在的文件，`lines` 只算读到的部分，两者差多少这里看得见。
                    skipped += 1
                    continue
                loc += text.count("\n") + 1
                mods.append({"name": f.stem, "rel": f.relative_to(src).as_posix(),
                             "lines": text.count("\n") + 1})
            layers.append({
                "name": d, "desc": LAYER_DESC.get(d, ""),
                "files": len(files), "lines": loc, "skipped": skipped,
                "modules": sorted(mods, key=lambda x: -x["lines"])[:24],
            })
        # 层间依赖（真实 import，不是文档）
        parse_failed = 0
        for f in src.rglob("*.py"):
            try:
                tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
            except (OSError, SyntaxError):
                # 解析不了的文件跳过：架构边给人看全貌，不是编译器；
                # 但计数要留着——边少了一整层往往就是这个文件出问题了。
                parse_failed += 1
                continue
            me = f.relative_to(src).parts[0]
            for n in ast.walk(tree):
                mod = ""
                if isinstance(n, ast.ImportFrom) and n.module:
                    mod = n.module
                elif isinstance(n, ast.Import):
                    mod = n.names[0].name if n.names else ""
                if not mod.startswith("agent_stack."):
                    continue
                other = mod.split(".")[1]
                if other in LAYERS and other != me:
                    edges[f"{me}→{other}"] = edges.get(f"{me}→{other}", 0) + 1
        roles = []
        rdir = _stack() / "roles"
        if rdir.is_dir():
            for f in sorted(rdir.glob("*.md")):
                # 只列**真正的 agent**（ROLE_FILE 的键）。handoff / scribe
                # 仍是 roles/*.md 文件，但它们是程序机制/历史角色，不是
                # 可派 agent；放进架构角色区会让用户以为系统有 8 个 agent
                # 在项目里并行。
                if f.stem not in ROLE_FILE:
                    continue
                roles.append({"role": f.stem,
                              "desc": ROLE_FILE.get(f.stem, ""),
                              "lines": f.read_text(encoding="utf-8",
                                                   errors="replace").count("\n") + 1})
        return {"layers": layers, "edges": edges, "roles": roles,
                "services": [{"role": k, "desc": v}
                             for k, v in SERVICE_FILE.items()],
                "parse_failed": parse_failed,
                "entrypoints": [{"path": p, "desc": d} for p, d in ENTRYPOINTS],
                "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}

    if refresh:
        _TTL.pop("arch", None)
    return _cached("arch", 120.0, _load)


# ── 设置 ────────────────────────────────────────────────────
def settings() -> dict:
    from agent_stack import limits as L
    audit = []
    audit_error = ""
    try:
        for ln in L.AUDIT_LOG.read_text(encoding="utf-8").splitlines()[-12:]:
            try:
                audit.append(json.loads(ln))
            except ValueError:  # noqa: swallow（坏行跳过，其余审计照样列出来）
                continue
    except FileNotFoundError:  # noqa: swallow（从没改过限额：文件不存在 = 空审计，不是读失败）
        # 从没改过限额：确实没有这个文件 = 空审计，不是读失败（设置页显示
        # "还没有改动"，不该在全新机器上挂一条红字）。
        pass
    except OSError as exc:
        # 文件在但读不了（权限、盘坏、路径被目录占用）：空列表和读失败必须
        # 分得开——否则设置页会说"没有改动记录"，而真相是"打不开"。
        audit_error = f"{type(exc).__name__}: {exc}"
    return {
        "ok": True,
        "mode": L.load().get("mode", "?"),
        "saved_at": L.load().get("_saved_at", ""),
        "schema": L.schema_for_ui(),
        "presets": {k: v.get("desc", "") for k, v in L.PRESETS.items()},
        "audit": audit,
        "audit_error": audit_error,
    }


# ── 动作 ────────────────────────────────────────────────────
def _action_intervene(payload: dict, store, name: str, actor: str, who: str,
                      claimed_author: str, act: str) -> dict:
    from agent_stack.flow import intervention as IV
    iv = IV.submit(store, name,
                   scope=str(payload.get("scope") or "topic"),
                   target=str(payload.get("target") or ""),
                   prompt=str(payload.get("prompt") or ""),
                   mode=str(payload.get("mode") or "steer"),
                   author=actor)
    return {"ok": not iv.error, "id": iv.id, "why": iv.error,
            "intervention": iv.to_dict()}


def _action_quad_pause(payload: dict, store, name: str, actor: str, who: str,
                       claimed_author: str, act: str) -> dict:
    from agent_stack.flow import quad_intervention as QI
    unit_id = str(payload.get("unit_id") or payload.get("unit") or "").strip()
    return QI.request_pause(
        store, name, unit_id,
        instruction=str(payload.get("instruction") or ""),
        request_id=str(payload.get("request_id") or ""),
        who=actor)


def _action_quad_resume(payload: dict, store, name: str, actor: str,
                        who: str, claimed_author: str, act: str) -> dict:
    from agent_stack.flow import quad_intervention as QI
    unit_id = str(payload.get("unit_id") or payload.get("unit") or "").strip()
    return QI.resume(
        store, name, unit_id,
        request_id=str(payload.get("request_id") or ""),
        expected_epoch=int(payload.get("expected_epoch") or 0),
        steer=str(payload.get("steer") or ""),
        who=actor)


def _action_quad_escalation_resolve(payload: dict, store, name: str,
                                    actor: str, who: str,
                                    claimed_author: str, act: str) -> dict:
    from agent_stack.flow import quad_escalation as QE
    unit_id = str(payload.get("unit_id") or payload.get("unit") or "").strip()
    evidence = payload.get("evidence") or []
    if not isinstance(evidence, list):
        return {"ok": False, "why": "evidence 必须是列表"}
    return QE.resolve(
        store, name, unit_id,
        escalation_id=str(payload.get("escalation_id") or ""),
        decision=str(payload.get("decision") or ""),
        request_id=str(payload.get("request_id") or ""),
        expected_rev=int(payload.get("expected_rev") or 0),
        expected_epoch=int(payload.get("expected_epoch") or 0),
        reason=str(payload.get("reason") or ""), evidence=evidence,
        who=actor)


def _action_pause(payload: dict, store, name: str, actor: str, who: str,
                  claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.engine_version == "quad_step_v1":
        return {"ok": False, "why": "Quad Topic 请使用 quad_pause 指定 Unit"}
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                   TopicPhase.LEGACY.value):
        return {"ok": False, "why": f"{t.phase} 不能暂停"}
    store.set_phase(name, TopicPhase.PAUSED.value,
                    paused_by=PausedBy.MANUAL.value,
                    paused_at_phase=t.phase)
    store.append_event(name, {"event": "topic.paused",
                              "by": PausedBy.MANUAL.value,
                              "from": t.phase, "who": who})
    return {"ok": True, "phase": TopicPhase.PAUSED.value}


def _action_resume(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.engine_version == "quad_step_v1":
        return {"ok": False, "why": "Quad Topic 请使用 quad_resume 指定 Unit/request_id/epoch"}
    if t.phase != TopicPhase.PAUSED.value:
        return {"ok": False, "why": f"{name} 现在是 {t.phase}，不是 paused"}
    back = t.paused_at_phase or TopicPhase.TAGGED.value
    store.set_phase(name, back, paused_by="", paused_at_phase="")
    store.append_event(name, {"event": "topic.resumed", "to": back,
                              "who": who, "by": "human"})
    return {"ok": True, "phase": back}


def _action_close(payload: dict, store, name: str, actor: str, who: str,
                  claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.LEGACY.value):
        return {"ok": False, "why": f"{t.phase} 不能终止"}
    outcome = ((t.terminal_outcome or "failed")
               if t.phase == TopicPhase.FAILED.value else "cancelled")
    store.set_phase(name, TopicPhase.CLOSED.value,
                    terminal_outcome=outcome,
                    closed_reason=str(payload.get("reason")
                                      or "人工终止")[:200])
    store.append_event(name, {"event": "topic.closed", "by": who,
                              "reason": "human", "outcome": outcome})
    try:
        from agent_stack.flow import delivery_dispatch as DD
        DD.finalize_topic(store, name)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（收口失败留痕；finalize_topic 已落 pending 标记供对账重试）
        store.append_event(name, {
            "event": "delivery.finalize_failed",
            "why": f"{type(exc).__name__}: {exc}"[:240]})
    return {"ok": True, "phase": TopicPhase.CLOSED.value,
            "outcome": outcome}


def _action_nh_do(payload: dict, store, name: str, actor: str, who: str,
                  claimed_author: str, act: str) -> dict:
    from agent_stack.flow import human_actions as HA
    op = str(payload.get("op") or "").strip()
    iid = str(payload.get("id") or "").strip()
    if op == "resolve":
        return HA.resolve(iid, note=str(payload.get("note") or ""),
                          who=actor)
    if op == "snooze":
        try:
            hours = min(max(int(payload.get("hours") or 168), 1), 168)
        except (TypeError, ValueError):
            hours = 168
        return HA.snooze(iid, f"{hours}h", who=actor)
    if op == "retry":
        return HA.retry(iid, phase=str(payload.get("phase") or ""),
                        who=actor, store=store)
    if op == "recover":
        return HA.recover(iid, phase=str(payload.get("phase") or ""),
                          who=actor, store=store)
    return {"ok": False, "why": f"未知待人工动作：{op!r}"}


def _action_nh_sig(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    if not (act in ("nh_resolve", "nh_snooze")):
        return {"ok": False, "why": f"未知提醒动作：{act}"}
    sig = str(payload.get("sig") or "").strip()
    if not (8 <= len(sig) <= 40) or not all(
            c in "0123456789abcdef" for c in sig):
        return {"ok": False, "why": "sig 无效（8-40 位 hex）"}
    from agent_stack.flow import human_actions as HA
    if act == "nh_resolve":
        out = HA.resolve(sig, note=str(payload.get("note") or ""), who=actor)
        what = "resolved"
    else:
        try:
            hours = min(max(int(payload.get("hours") or 24), 1), 168)
        except (TypeError, ValueError):
            hours = 24
        out = HA.snooze(sig, f"{hours}h", who=actor)
        what = "snoozed"
    if not out.get("ok"):
        return {"ok": False, "sig": sig,
                "why": str(out.get("why") or "处置失败")}
    return {"ok": True, "sig": sig, "what": what,
            "result": out.get("result") or "ok"}


def _action_priority(payload: dict, store, name: str, actor: str, who: str,
                     claimed_author: str, act: str) -> dict:
    t = store.load(name)
    if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                   TopicPhase.LEGACY.value):
        return {"ok": False, "why": f"{t.phase} 不在队列里"}
    store.boost(name, on=(act == "prioritize"))
    store.append_event(name, {
        "event": "queue.boosted" if act == "prioritize"
                 else "queue.restored", "who": who})
    pos = next((i for i, x in enumerate(store.open_topics())
                if x.name == name), None)
    return {"ok": True, "queue_pos": pos}


def _action_submit(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    from agent_stack.flow import intake
    goal = str(payload.get("goal") or "").strip()
    if not goal:
        return {"ok": False, "why": "目标为空"}
    r = intake.submit(goal, origin="human",
                      submitted_by=actor,
                      channel="console", store=store,
                      note=(f"claimed_author:{claimed_author}"
                            if claimed_author else ""))
    return {"ok": True, "topic": r.topic.name, "phase": r.topic.phase,
            "priority": r.priority, "preempted": r.preempted}


def _action_set_limit(payload: dict, store, name: str, actor: str, who: str,
                      claimed_author: str, act: str) -> dict:
    from agent_stack import limits as L
    return L.set_value(str(payload.get("path") or ""),
                       payload.get("value"), who=who)


def _action_preset(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    from agent_stack import limits as L
    return L.apply_preset(str(payload.get("preset") or ""), who=who)


def _action_outbox(payload: dict, store, name: str, actor: str, who: str,
                   claimed_author: str, act: str) -> dict:
    from agent_stack.store.outbox import Outbox
    item = str(payload.get("item") or "").strip()
    if not name or not item:
        return {"ok": False, "why": "审批必须指定 topic 和 item"}
    data = Outbox(store).decide(
        name, item, approved=(act == "outbox_approve"), who=actor)
    return {"ok": True, "topic": name, "id": item,
            "state": data.get("state")}


def _action_strategy(payload: dict, store, name: str, actor: str, who: str,
                     claimed_author: str, act: str) -> dict:
    from agent_stack.flow import strategy as S
    item = str(payload.get("item") or "").strip()
    if not item:
        return {"ok": False, "why": "缺少提案 id"}
    if act == "strategy_dismiss":
        return S.dismiss(item, who=who)
    return S.accept(store, item, who=who)


_ACTION_HANDLERS = {
    "intervene": _action_intervene,
    "quad_pause": _action_quad_pause,
    "quad_resume": _action_quad_resume,
    "quad_escalation_resolve": _action_quad_escalation_resolve,
    "pause": _action_pause,
    "resume": _action_resume,
    "close": _action_close,
    "nh_do": _action_nh_do,
    "nh_resolve": _action_nh_sig,
    "nh_snooze": _action_nh_sig,
    "prioritize": _action_priority,
    "deprioritize": _action_priority,
    "submit": _action_submit,
    "set_limit": _action_set_limit,
    "preset": _action_preset,
    "outbox_approve": _action_outbox,
    "outbox_reject": _action_outbox,
    "strategy_accept": _action_strategy,
    "strategy_dismiss": _action_strategy,
}


def _action(payload: dict, *, who: str = "web") -> dict:
    """控制台写动作实现；公开入口负责失效缓存。"""
    store = TopicStore()
    act = str(payload.get("action") or "").strip()
    name = str(payload.get("topic") or "").strip()
    actor = "dashboard-token" if who in ("web", "") else who
    claimed_author = str(payload.get("author") or "").strip()
    try:
        handler = _ACTION_HANDLERS.get(act)
        if handler is None:
            return {"ok": False, "why": f"未知动作：{act}"}
        return handler(payload, store, name, actor, who, claimed_author, act)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}


def action(payload: dict, *, who: str = "web") -> dict:
    try:
        return _action(payload, who=who)
    finally:
        _invalidate_cache()


#: 事件人话标题（2026-11-22 网页端适配）：容器链新增机制的账本事件在
#: 时间线上出中文，不再让人读原始事件名。不在表里的事件按原名透出
#: （新机制上线即自动可见，映射是锦上添花不是门槛）。
EVENT_TITLES = {
    "unit.deliverable.collected": "交付包已收集",
    "unit.deliverable.collect_failed": "交付包收集失败",
    "unit.iteration.directed": "人工迭代指令（再调一轮）",
    "unit.iteration.read_failed": "迭代指令读取失败",
    "unit.rework.rebuttal": "申辩提交",
    "unit.rework.rebuttal.accepted": "申辩成立（缺陷撤回）",
    "unit.rework.forced": "僵局强制裁决",
    "unit.acceptance.strength": "验收强度分级",
    "unit.expand.depth_capped": "深度到顶，超深子容器被裁",
    "unit.route.conflict": "路由重入冲突",
    "unit.route.error": "容器路由异常",
    "research.worktree.infra": "探索工作树基建异常",
    "unit.quarantined": "容器隔离",
    "unit.supplement.dispatch": "补充研究派发",
    "unit.supplement.check.rejected": "补充研究被拒",
    "unit.supplement.re-explore": "补充研究重探",
    "unit.ws.rescued": "叶子抢救（重置为直接执行）",
    "unit.ws.blocked": "叶子阻塞",
    "unit.research.promoted": "探索结论晋升",
    "unit.explorer.rejected": "探索结论被拒",
    "unit.explorer.run_failed": "探索会话失败",
    "unit.explorer.cancelled": "探索明示取消",
    "acceptance.strength": "规划验收强度分级",
    "intervention.injected": "人工意见注入",
    "unit.intervention.requested": "Quad 人工暂停请求",
    "unit.intervention.paused": "Quad Unit 已到安全点暂停",
    "unit.intervention.resumed": "Quad Unit 已恢复",
    "unit.intervention.retired": "Quad 旧子树已退休",
    "unit.intervention.error": "Quad 人工干预失败",
    # Quad 主循环里每一轮都会写的事件（此前在追踪页只能看到原始事件名）。
    "unit.phase": "Unit 相位切换",
    "unit.step": "Unit 推进一轮",
    "unit.task.completed": "task 完成",
    "unit.task.failed": "task 失败",
    "unit.task.infra": "task 基建失败",
    "unit.children": "拆出子 Unit",
    "unit.children.integrated": "子交付已集成",
    "unit.completed": "Unit 完成",
    "unit.failed": "Unit 失败",
    "unit.wakeup": "Unit 被唤醒",
    "unit.handoff": "上下文交接",
    "unit.budget.reserve": "预算预留",
    "unit.budget.suspended": "预算暂停",
    "unit.infra": "基建连续失败",
    "unit.infra.suspended": "基建熔断暂停",
    "unit.error": "Unit 异常",
    "unit.dependency.failed": "依赖的 Unit 失败",
    "unit.child.failed": "子 Unit 失败",
    "unit.rework.scheduled": "安排返工",
    "unit.rework.targeted": "F1 定向重开子 Unit",
    "unit.rework.target_rejected": "F1 定向目标不安全，未自动重开",
    "unit.rework.target_conflict": "定向返工 CAS 冲突",
    "unit.rework.commit_conflict": "定向返工部分提交冲突，需人工核对",
    "unit.rework.abandoned": "定向返工计划作废（尚无 Unit 提交）",
    "unit.rework.recovery_error": "定向返工恢复异常",
    "unit.plan.corrupt": "计划损坏",
    "unit.capacity.probe_fallback": "准入探活回退",
    "unit.escalation.recovery_error": "升级恢复异常",
}


def _event_title(event: str) -> str:
    return EVENT_TITLES.get(str(event), str(event))


def _event_detail(e: dict) -> str:
    """事件 payload 的紧凑人话 detail（挑有信息量的键，不倒 JSON）。"""
    keys = ("why", "reason", "outcome", "note", "issue", "round", "files",
            "dir", "unit", "ws", "by", "count", "from", "to", "violations",
            "failed", "weak", "prompt", "scope", "target", "task_id",
            "phase", "gate", "status", "mode", "streak", "target_unit")
    parts = []
    for k in keys:
        v = e.get(k)
        if v in (None, "", [], {}):
            continue
        parts.append(f"{k}={str(v)[:80]}")
    return "；".join(parts)[:200]


def topic_timeline(store: TopicStore, name: str, *, limit: int = 400) -> dict:
    """这条 topic 从立项到此刻干过的每一件事（四路账本合并，只读）。

    事件账 events.jsonl（每一步）、会话账 sessions.json（谁跑了多久）、
    介入流水 interventions/*.json（人说过什么、送到没有）、交付报告
    ~/life/reports/<topic>-*.md；挂在 Epic 下的再把切片立项行并入。
    按 ts 升序，每条 {ts, kind, title, detail}——kind 决定前端图标。
    事件标题走 EVENT_TITLES 人话映射（2026-11-22 网页端适配）。
    """
    import time as _time
    rows: list[dict] = []
    for e in events(store, name, limit=600):
        ev = str(e.get("event") or e.get("kind") or "")
        rows.append({"ts": str(e.get("ts") or ""), "kind": "event",
                     "title": _event_title(ev),
                     "detail": _event_detail(e) or ev})
    for x in sessions(store, name):
        rows.append({"ts": str(x.get("started_at") or x.get("at") or ""),
                     "kind": "session",
                     "title": f"会话：{x.get('role', '?')}（{x.get('key') or ''}）",
                     "detail": f"model={x.get('model') or '?'} state={x.get('state') or '?'}"})
    iv = (topic_detail(store, name).get("interventions") or {}).get("items") or []
    for x in iv:
        rows.append({"ts": str(x.get("created_at") or ""), "kind": "intervene",
                     "title": f"人工介入（{x.get('scope', '?')}）",
                     "detail": str(x.get("prompt") or "")[:160]})
    rp = life_dir() / "reports"
    if rp.exists():
        for f in sorted(rp.glob(f"{name}-*.md")):
            rows.append({"ts": _time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime)),
                "kind": "report", "title": "交付报告", "detail": f.name})
    rows = [r for r in rows if r["ts"]]
    rows.sort(key=lambda x: x["ts"])
    return {"topic": name, "count": len(rows), "timeline": rows[-limit:]}


class _TraceCollector:
    """用于 topic_trace 的账本收集器，把各来源收集逻辑从主函数拆出。"""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.seen: set[tuple] = set()

    def add(self, ts, source: str, unit_id: str, kind: str, title: str,
            detail: str) -> None:
        stamp = str(ts or "")[:32]
        if not stamp:
            return
        row = {"ts": stamp, "source": source, "unit_id": str(unit_id or "")[:80],
               "kind": str(kind or "")[:80], "title": str(title or "")[:160],
               "detail": str(detail or "")[:320]}
        key = (row["ts"], row["source"], row["unit_id"], row["title"], row["detail"])
        if key in self.seen:
            return
        self.seen.add(key)
        self.rows.append(row)

    def add_topic_events(self, store: TopicStore, name: str) -> None:
        for e in events(store, name, limit=4000):
            ev = str(e.get("event") or e.get("kind") or "")
            self.add(e.get("ts"), "topic",
                     str(e.get("unit") or e.get("unit_id") or ""),
                     ev, _event_title(ev), _event_detail(e) or ev)

    def add_unit_events(self, unit_dirs: list) -> None:
        for d in unit_dirs:
            if d.name.startswith("."):
                continue
            try:
                lines = _tail_lines(d / "events.jsonl", 500)
            except OSError:  # noqa: swallow（该 Unit 还没事件文件：正常空态）
                continue
            for ln in lines:
                try:
                    e = json.loads(ln)
                except ValueError:  # noqa: swallow（坏行跳过：同文件其它事件照读）
                    continue
                if not isinstance(e, dict):
                    continue
                ev = str(e.get("event") or "")
                self.add(e.get("ts"), "unit", d.name, ev, _event_title(ev),
                         _event_detail(e) or ev)

    def add_sessions(self, store: TopicStore, name: str) -> None:
        sf = read_json(store.dir(name) / "sessions.json", {}) or {}
        slots = sf.get("sessions") if isinstance(sf.get("sessions"), dict) else {}
        for key, hist in slots.items():
            key = str(key)
            parts = key.split(":")
            unit_id = (parts[1] if len(parts) >= 3
                       and parts[0] not in ("planner", "checker", "assembler")
                       else "")
            for h in [x for x in (hist or []) if isinstance(x, dict)][-40:]:
                self.add(h.get("at"), "session", unit_id, "session",
                         f"会话：{parts[-1] or parts[0]}",
                         f"key={key} model={h.get('model') or '?'} "
                         f"note={h.get('note') or '?'}")

    def add_interventions(self, store: TopicStore, name: str,
                          nodes, unit_dirs: list) -> None:
        iv_dir = store.dir(name) / "interventions"
        try:
            iv_files = sorted(iv_dir.glob("*.json")) if iv_dir.is_dir() else []
        except OSError:  # noqa: swallow（介入目录读不到：追踪少一类来源）
            iv_files = []
        for p in iv_files:
            req = read_json(p, {}) or {}
            self.add(req.get("created_at") or req.get("at"), "human", "",
                     "intervention",
                     f"人工介入（{req.get('scope') or 'topic'}）",
                     str(req.get("prompt") or req.get("instruction") or "")[:200])
        if nodes.is_dir() and not nodes.is_symlink():
            for d in unit_dirs:
                try:
                    reqs = sorted((d / "interventions").glob("*/request.json"))
                except OSError:  # noqa: swallow（该 Unit 介入目录读不到，跳过）
                    continue
                for p in reqs:
                    req = read_json(p, {}) or {}
                    self.add(req.get("created_at"), "human", d.name,
                             "intervention",
                             f"Quad 介入：{req.get('status') or 'open'}",
                             str(req.get("instruction") or "")[:200])

    def add_transcripts(self, store: TopicStore, name: str) -> None:
        tr = store.dir(name) / "transcripts"
        try:
            tr_files = sorted(tr.glob("*.jsonl")) if tr.is_dir() else []
        except OSError:  # noqa: swallow（转录目录读不到：追踪少一类来源）
            tr_files = []
        for p in tr_files[:80]:
            try:
                tail = _tail_lines(p, 1)
            except OSError:  # noqa: swallow（转录文件刚被删/没权限：跳过这一个槽）
                continue
            if not tail:
                continue
            try:
                row = json.loads(tail[0])
            except ValueError:  # noqa: swallow（最后一行写了一半：这条转录不参与追踪）
                continue
            if not isinstance(row, dict):
                continue
            self.add(row.get("at"), "transcript", "", "transcript",
                     f"转录：{row.get('role') or p.stem}",
                     f"model={row.get('model') or '?'} rc={row.get('rc')} "
                     f"driver={row.get('driver') or '?'}")

    def add_delivery(self, name: str) -> None:
        try:
            from agent_stack.store import delivery_outbox as OUT
            for row in OUT.list(topic=name, limit=200):
                self.add(row.get("created_at"), "delivery", "", "outbox",
                         f"外部回执：{row.get('state') or '?'}",
                         f"outcome={row.get('outcome') or '?'} "
                         f"attempts={row.get('attempts')} "
                         f"{row.get('last_error') or ''}")
        except Exception:  # noqa: BLE001  # noqa: swallow（回执箱读不到：追踪少一类来源，不影响其它时间轴）
            pass
        try:
            man = _dlv().load_manifest(name)
        except Exception:  # noqa: BLE001  # noqa: swallow（交付清单读不到：跳过收口行）
            man = None
        if isinstance(man, dict):
            self.add(man.get("collected_at"), "delivery", "", "collected",
                     "交付包已收集",
                     f"{len(man.get('files') or [])} 个文件 → {man.get('dir') or ''}")


def topic_trace(store: TopicStore, name: str, *, limit: int = 1200) -> dict:
    """一条主题的深度追踪：把所有账本按时间合并成一条可排查时间轴。

    与 `topic_timeline` 的分工：timeline 是"做过什么"的摘要（事件 + 会话 +
    介入 + 报告）；trace 是排障用的全来源合并，额外并进 Quad Unit 自己的
    `nodes/*/events.jsonl`、每轮转录的最后一条、外部回执与交付收口。
    前端按 source 过滤，点一行就能看到具体账本；这里不推断、不补写，
    没有时间戳的行直接不要。
    """
    if not store.exists(name):
        return {"ok": False, "why": "topic not found"}
    t = store.load(name)
    collector = _TraceCollector()
    nodes = store.dir(name) / "nodes"
    unit_dirs: list = []
    if nodes.is_dir() and not nodes.is_symlink():
        try:
            unit_dirs = sorted(p for p in nodes.iterdir()
                               if p.is_dir() and not p.is_symlink())
        except OSError:  # noqa: swallow（nodes 目录读不到：追踪少 Unit 事件，主题事件照常）
            unit_dirs = []
    collector.add_topic_events(store, name)
    collector.add_unit_events(unit_dirs)
    collector.add_sessions(store, name)
    collector.add_interventions(store, name, nodes, unit_dirs)
    collector.add_transcripts(store, name)
    collector.add_delivery(name)
    rows = collector.rows
    rows.sort(key=lambda r: (r["ts"], r["source"], r["unit_id"]))
    total = len(rows)
    kept = rows[-max(1, int(limit)):]
    sources: dict[str, int] = {}
    for r in kept:
        sources[r["source"]] = sources.get(r["source"], 0) + 1
    return {"ok": True, "topic": name, "goal": t.goal, "phase": t.phase,
            "engine_version": t.engine_version, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total": total, "count": len(kept), "truncated": total > len(kept),
            "sources": sources, "rows": kept}


def topic_topology(store: TopicStore, name: str) -> dict:
    """工作流拓扑：阶段路径 + 依赖分波（节点=工作流，边=depends_on）+ Epic 切片链。

    分波复用 plan_check.schedule 的同一套判定（同波写集不相交、依赖严格早于
    本波）——页面画的就是引擎真用的排序，不是另编一份。
    """
    g = topic_graph(store, name)
    wss = store.load_workstreams(name)
    tasks = [w.to_dict() for w in wss]
    try:
        from agent_stack.flow import plan_check
        waves = plan_check.schedule([dict(t) for t in tasks])
        wave_of = {w["id"]: i for i, wave in enumerate(waves) for w in wave}
    except Exception:  # noqa: swallow（分波失败退回单波：拓扑少分层，不改任何状态）
        wave_of = {w["id"]: 0 for w in tasks}
    edges = [{"src": str(d), "dst": w["id"]}
             for w in tasks for d in (w.get("depends_on") or [])]
    epic = None  # epic 已退役（2026-11-19）：键位保留，恒空。
    # 统一任务图的根节点与祖先链（v6.2 口径：分解前后同图）。回放区与
    # 拓扑 tab 共用这一份形状——两处各算一遍迟早给出不一致的说法。
    anc: list[dict] = []
    # epic 已退役（2026-11-19）：祖先链恒空（anc 由容器链自己填）。
    # 每个工作流的检查者小循环（execute.review target=<id>）：判过几次、
    # 最近结局。节点上的徽标数据——"检查者通过后才交给下一棒"是引擎的
    # 依赖闸语义（passed，不是 done），图上把这个循环画出来。
    rev_of: dict[str, dict] = {}
    for e in events(store, name, limit=800):
        ev = str(e.get("event") or "")
        if not ev.endswith(".review"):
            continue
        tgt = str(e.get("target") or "")
        if not tgt:
            continue
        r = rev_of.setdefault(tgt, {"count": 0, "last": ""})
        r["count"] += 1
        r["last"] = str(e.get("outcome") or "")
    return {"name": name, "phase": g.get("phase"), "path": g.get("path"),
            "waves": wave_of, "edges": edges, "epic": epic,
            "root": _task_root(store, name), "ancestors": anc,
            "nodes": [{"id": w["id"], "label": w["part"], "agent": w["agent"],
                       "state": w["state"], "wave": wave_of.get(w["id"], 0),
                       "rounds": w.get("rounds", 0),
                       "depends_on": list(w.get("depends_on") or []),
                       "model": w.get("model") or "",
                       "rev": rev_of.get(w["id"])}
                      for w in tasks]}


def _bb_key_label(canon: str) -> str:
    label = canon
    try:
        parsed = json.loads(canon)
        if isinstance(parsed, dict):
            label = ":".join(str(parsed.get(k) or "?")
                             for k in ("provider_id", "consumer_id",
                                       "interface_name"))
    except ValueError:  # noqa: swallow（不是 JSON 就原样展示 canon）
        pass
    return label


def _bb_key_versions(kd_dir: Path) -> list[int]:
    return sorted(
        (int(m.group(1)) for f in kd_dir.glob("v*.json")
         for m in [re.match(r"v(\d+)\.json$", f.name)] if m),
        reverse=True)


def _bb_contract_keys(contract_dir: Path, idx_keys: dict, rj) -> list[dict]:
    # key 目录 = sha256(canon)[:12]，目录内 key.txt 存 canonical JSON。
    # 直接枚举目录读明文，再回索引查 current/rev_count——不自己算哈希，
    # 目录名规则若在 B1 内部演化，这里只是少显示几条，不会说错。
    keys: list[dict] = []
    if contract_dir.is_dir():
        for kd_dir in sorted(contract_dir.iterdir()):
            if not kd_dir.is_dir() or kd_dir.name in ("intents",):
                continue
            canon = ""
            try:
                canon = (kd_dir / "key.txt").read_text(encoding="utf-8").strip()
            except OSError:  # noqa: swallow（key.txt 缺失只影响这一条的展示）
                pass
            label = _bb_key_label(canon)
            e = idx_keys.get(canon) if canon else {}
            e = e if isinstance(e, dict) else {}
            versions = _bb_key_versions(kd_dir)
            keys.append({"label": label[:120], "kd": kd_dir.name,
                         "current": e.get("current"),
                         "rev_count": e.get("rev_count"),
                         "versions": versions[:6]})
        if not keys and idx_keys:
            # 有索引没目录：把索引原样列出来（B1 中间态也该看得见）
            keys = [{"label": str(c)[:120], "kd": "", "current":
                     (v.get("current") if isinstance(v, dict) else None),
                     "rev_count": (v.get("rev_count") if isinstance(v, dict) else None),
                     "versions": []} for c, v in sorted(idx_keys.items())]
    return keys


def _bb_intents(contract_dir: Path, rj) -> dict:
    # intents：prepared / committed 计数（WAL 观测，不判定有效性）
    intents = {"prepared": 0, "committed": 0, "other": 0, "files": 0}
    intents_dir = contract_dir / "intents"
    paths = sorted(intents_dir.glob("*.json")) if intents_dir.is_dir() else []
    for p in paths:
        intents["files"] += 1
        it = rj(p)
        st = str((it or {}).get("status") or "")
        if st in ("prepared", "committed"):
            intents[st] += 1
        elif st:
            intents["other"] += 1
    return intents


def _bb_count_dir(p: Path, pat: str = "*") -> int:
    try:
        return sum(1 for _ in p.glob(pat))
    except OSError:  # noqa: swallow（目录读不到按 0 计：观测层不猜测原因）
        return 0


def _bb_assets(root: Path, rj) -> tuple[dict, str]:
    """周边资产计数：proposals / digest / research / progress / manifest。"""
    assets = {
        "proposals": _bb_count_dir(root / "proposals", "*.json"),
        "digests": _bb_count_dir(root / "digest", "*.md"),
        "research_units": _bb_count_dir(root / "research"),
        "progress": _bb_count_dir(root / "progress", "*.json"),
        # B2 起容器路径接真活（D2 扳闸）：派工信封与交付包是单元 I/O 的
        # 账面——观测存在与数量，不判定内容（fail-closed 是 blackboard
        # 读侧自己的语义）。
        "dispatches": _bb_count_dir(root / "dispatches", "*.json"),
        "deliveries": _bb_count_dir(root / "deliveries", "*.json"),
    }
    man_p = root / "manifest.json"
    man = rj(man_p)
    err = ""
    if man_p.exists() and man is None:
        err = "manifest.json 读不到或损坏"
    if isinstance(man, dict):
        arts = man.get("artifacts") or man.get("items") or []
        assets["manifest_artifacts"] = len(arts) if isinstance(arts, list) else 0
    return assets, err


def blackboard_state(store: TopicStore, name: str) -> dict:
    """topic 黑板/契约库的**只读观测**快照（B1 落地后才有内容）。

    绝不实例化 flow.blackboard.Blackboard——它的构造器会建目录、持锁，
    看一眼不能留下副作用。这里只用自己的文件读取：缺什么就报什么未
    启用；某个文件结构看不懂就跳过那一项（观测层不裁决数据对错，
    fail-closed 是黑板读侧自己的语义，不该由控制台复制一份）。
    """
    root = store.dir(name) / "blackboard"
    # 形状恒定：enabled=false 时其余键也给出（None/0），前端不用试探键。
    out: dict = {"topic": name, "enabled": root.is_dir(),
                 "contract": None, "intents": {"prepared": 0, "committed": 0,
                                               "other": 0, "files": 0},
                 "assets": {}, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if not out["enabled"]:
        return out

    def rj(p: Path):
        try:
            return read_json(p)
        except Exception:  # noqa: swallow（单个文件坏了只少一项观测，快照其余部分照常）
            return None

    contract_dir = root / "contract"
    idx_p = contract_dir / "index.json"
    idx = rj(idx_p)
    # 损坏≠没有：index.json 存在但读不出来，必须如实报"读不到/损坏"，
    # 而不是让它伪装成"还没有契约 key"——那会把问题藏进一个好看的零。
    if idx_p.exists() and idx is None:
        out["contract_error"] = "contract/index.json 读不到或损坏"
    idx_keys = (idx.get("keys") or {}) if isinstance(idx, dict) else {}
    keys = _bb_contract_keys(contract_dir, idx_keys, rj)
    out["contract"] = {"epoch": idx.get("epoch") if isinstance(idx, dict) else None,
                       "key_count": len(idx_keys) or len(keys), "keys": keys[:60]}
    out["intents"] = _bb_intents(contract_dir, rj)
    assets, assets_err = _bb_assets(root, rj)
    if assets_err:
        out["assets_error"] = assets_err
    out["assets"] = assets
    return out


def _task_root(store: TopicStore, name: str) -> dict:
    """一张任务拓扑的根节点：目标、阶段、真实进度。全部来自账本。"""
    from agent_stack.flow import intervention as IV
    t = next((x for x in store.list() if x.name == name), None)
    wss = store.load_workstreams(name)
    ivs = IV.summary(store, name)
    return {
        "id": name,
        "goal": (t.goal if t else "")[:120],
        "phase": t.phase if t else None,
        "origin": t.tag.origin if t else None,
        "priority": t.priority if t else 0,
        "updated_at": t.updated_at if t else None,
        "rounds": t.rounds if t else {},
        "paused_by": t.paused_by if t else None,
        "failed_at_phase": t.failed_at_phase if t else None,
        "closed_reason": t.closed_reason if t else None,
        "progress": {
            "total": len(wss),
            "succeeded": sum(1 for w in wss if w.ok),
            "running": sum(1 for w in wss if w.state == "running"),
            "pending": sum(1 for w in wss if w.state == "pending"),
            "blocked": sum(1 for w in wss if w.state in ("blocked", "stalled")),
        },
        "interventions_pending": ivs.get("pending", 0),
    }


def tasks_topology(store: TopicStore | None = None, *, limit: int = 40) -> dict:
    """每个任务一张拓扑（拓扑 tab 的数据层，2026-11-07 口径）。

    为什么按任务出图而不是一张全系统大图：系统流水线回答的是"流程长什么样"，
    回答不了"**我的任务**现在到哪了"。任务拓扑是活的：
    立项未分解时只有根节点（带真实阶段与进度）；planner 切片后工作流长在
    **同一张图**里（依赖分波）；epic 认领的切片把 epic→里程碑链挂在祖先位。
    分解前后不换图——图是随任务长出来的，不是两个视图各画各的。

    顺序 = epic 优先，再按"值得看"排：在飞的相位在前（priority/更新时间），
    paused、failed 次之，closed 收尾；legacy 不进（那是历史账本不是任务）。
    """
    store = store or TopicStore()
    tasks: list[dict] = []

    # ② Topic 层：活着的在前，closed 收尾，legacy 不进
    def _rank(ph: str | None) -> int:
        if ph in ("running", "assembling", "merging", "final_review",
                  "dispatched", "planning", "discovering"):
            return 0
        if ph in ("received", "tagged"):
            return 1
        if ph == "paused":
            return 2
        if ph == "failed":
            return 3
        return 4

    try:
        rows = [t for t in topics(store, limit=200) if t["phase"] != "legacy"]
        rows.sort(key=lambda x: (_rank(x["phase"]), -int(x.get("priority") or 0),
                                 x.get("updated_at") or ""))
        for t in rows[:limit]:
            name = t["name"]
            tt = topic_topology(store, name)   # root/ancestors 已在单条里
            tt["kind"] = "topic"
            tasks.append(tt)
    except Exception as exc:  # noqa: swallow（topic 层读不到：epic 图照常出）
        tasks.append({"kind": "topic-error", "name": "", "root": {}, "nodes": [],
                      "edges": [], "waves": {}, "why": f"{type(exc).__name__}: {exc}"[:80]})

    return {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "tasks": tasks}


# ── 全系统诊断（只读）───────────────────────────────────────
def diagnostics(store: TopicStore | None = None) -> dict:
    """体检快照：检查项 + 证据 + 每主题审计行。

    逻辑住在 `apps/diagnostics.py`（独立可测），这里只做控制台入口的薄转发。
    这样 HTTP 处理器仍然只有"鉴权/解析/序列化"三件事。
    """
    from agent_stack.apps import diagnostics as DIAG
    return DIAG.snapshot(store)


# ── 指标导出 ────────────────────────────────────────────────
#: `_VERSION` 直接取自 `agent_stack.__version__`（与 pyproject.toml 单一事实源
#: 一致）；test_metrics 仍钉住它与 pyproject 不漂移。


def metrics() -> str:
    """Prometheus 文本格式指标 —— /api/metrics。

    为什么不是又一个 JSON 路由：Grafana / Uptime-Kuma / Prometheus 这些
    现成工具只说 Prometheus 这一种方言，私有 JSON 它们读不了。数据层
    原则不变——每个数字有来源；读不到的整节跳过，**不编 0**
    （"0 个失败"会被读成"一切正常"，缺失才是诚实的）。
    """
    out: list[str] = []

    def emit(name: str, help_text: str,
             rows: list[tuple[dict, object]], *, mtype: str = "gauge") -> None:
        if not rows:
            return
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {mtype}")
        for labels, val in rows:
            if val is None:
                continue
            lab = "".join(f',{k}="{v}"' for k, v in labels.items())
            out.append(f"{name}{{{lab[1:]}}} {val}" if lab else f"{name} {val}")

    # ① 服务存活（来源：systemctl --user，同 units()）
    try:
        emit("agent_stack_service_up", "systemd user unit active (1) or not (0)",
             [({"unit": u["unit"]}, 1 if u["active"] == "active" else 0)
              for u in (units().get("items") or [])])
    except Exception as exc:  # noqa: swallow（systemd 问不到就少一节，不编 0）
        out.append(f"# service_up unreadable: {type(exc).__name__}")

    # ② topic 阶段分布（来源：topics 账本，同控制台列表页）
    counts: dict[str, int] = {}
    try:
        for t in topics():
            p = t.get("phase") or "unknown"
            counts[p] = counts.get(p, 0) + 1
        emit("agent_stack_topics", "topics by phase",
             [({"phase": p}, n) for p, n in sorted(counts.items())])
    except Exception as exc:  # noqa: swallow（账本读不到就少一节）
        out.append(f"# topics unreadable: {type(exc).__name__}")

    # ③ 待人工（来源：~/life/needs-human.jsonl，同控制台第一屏）
    try:
        emit("agent_stack_needs_human", "entries waiting for a human",
             [({}, _needs_human(limit=1).get("count"))])
    except Exception as exc:  # noqa: swallow（同上）
        out.append(f"# needs_human unreadable: {type(exc).__name__}")

    # ④ 设备（来源：平台资源遥测、shutil.disk_usage）
    d = _device()
    if d.get("mem_avail_mb") is not None:
        emit("agent_stack_memory_available_kb", "memory available (KB)",
             [({}, d["mem_avail_mb"] * 1024)])
    try:
        import shutil
        du = shutil.disk_usage(_stack())
        emit("agent_stack_disk_free_bytes", "disk free on the stack filesystem",
             [({}, du.free)])
    except OSError:  # noqa: swallow（挂载点消失：少一节，不写 0 冒充可用）
        pass
    try:
        from agent_stack.ports import process as PPROC
        la = PPROC.loadavg()
        if la is not None:
            emit("agent_stack_load1", "1-minute load average", [({}, float(la[0]))])
    except Exception:  # noqa: BLE001  # noqa: swallow（无 loadavg 的平台/读不到：少一节）
        pass

    # ⑤ 备份新鲜度（来源：~/backups/auto/ 最新一份的目录时间戳，同 backup.py）
    try:
        root = home() / "backups" / "auto"
        subs = sorted((p for p in root.iterdir() if p.is_dir()), reverse=True) \
            if root.is_dir() else []
        if subs:
            age_h = (time.time() - subs[0].stat().st_mtime) / 3600.0
            emit("agent_stack_backup_age_hours",
                 "hours since the newest local backup", [({}, round(age_h, 2))])
        else:
            out.append("# backup none yet")
    except OSError as exc:  # noqa: swallow（备份目录读不到：少一节）
        out.append(f"# backup unreadable: {type(exc).__name__}: {exc}")

    # ⑥ 体检与准入（来源：apps/diagnostics，只读；30s 缓存避免采集器每次全盘扫）
    try:
        snap = _cached("diag_snapshot", 30.0, diagnostics)
        counts = snap.get("counts") or {}
        emit("agent_stack_diagnostic_checks", "diagnostic checks by level",
             [({"level": k}, v) for k, v in sorted(counts.items())])
        emit("agent_stack_diagnostic_verdict", "current overall verdict (1 = this one)",
             [({"verdict": snap.get("verdict")}, 1)])
        led = snap.get("ledger") or {}
        emit("agent_stack_data_bad_lines", "bad JSONL lines inside scan window",
             [({"kind": "event"}, led.get("event_bad")),
              ({"kind": "transcript"}, led.get("transcript_bad"))])
        sess = (snap.get("resources") or {}).get("sessions") or {}
        emit("agent_stack_capacity_sessions", "session slots and waiters",
             [({"kind": "active"}, sess.get("active")),
              ({"kind": "budget"}, sess.get("budget")),
              ({"kind": "waiters"}, sess.get("waiters"))])
    except Exception as exc:  # noqa: swallow（体检快照失败：指标少一节，不编 0）
        out.append(f"# diagnostics unreadable: {type(exc).__name__}")

    out.append("# TYPE agent_stack_build_info gauge")
    out.append(f'agent_stack_build_info{{version="{_VERSION}"}} 1')
    try:
        from agent_stack.ports import obslog
        snap = obslog.snapshot().strip()
        if snap:
            out.append(snap)
    except Exception as exc:  # noqa: swallow（进程内计数器读不到：少一节，不编 0）
        out.append(f"# obslog unreadable: {type(exc).__name__}")
    return "\n".join(out) + "\n"


# ── 执行者：本机可用 CLI agent / 路由 / 沙箱（只读）───────────────
def _ao_config(errors):
    from agent_stack.agents import drivers as DRIVERS
    from agent_stack.agents import shell as SHELL
    from agent_stack.runtime.paths import config_file

    agents_path = None
    try:
        agents_path = config_file("agents.json")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（路径解析失败：配置区显示空并明说）
        errors.append(f"agents.json 路径解析失败：{type(exc).__name__}: {exc}")
    cfg_exists = bool(agents_path is not None and agents_path.is_file())
    # DRIVERS.config 对坏 JSON 静默退回出厂默认（起会话热路径的容错），
    # 但视图上必须点名"文件在、解析失败"——否则会画成"配置为空"。
    if cfg_exists:
        try:
            _raw = json.loads(agents_path.read_text(encoding="utf-8"))
            if not isinstance(_raw, dict):
                errors.append("config/agents.json 必须是 JSON 对象")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（坏 JSON：明说后按默认展示）
            errors.append(
                f"config/agents.json 解析失败：{type(exc).__name__}: {exc}")
    raw_cfg: dict = {}
    try:
        raw_cfg = DRIVERS.config(reload=True)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到原始配置：下面 load 会报）
        errors.append(f"agents.json 读取失败：{type(exc).__name__}: {exc}")
    try:
        cfg = SHELL.load_agents_config(raw_cfg)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（坏/未来版本配置：明说后按可读部分展示）
        errors.append(f"agents.json 配置不可用：{exc}")
        cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    drivers_cfg = cfg.get("drivers") if isinstance(cfg.get("drivers"), dict) else {}
    schema_version = None
    sv = cfg.get("schema_version")
    if isinstance(sv, int) and not isinstance(sv, bool):
        schema_version = sv
    return agents_path, cfg_exists, cfg, drivers_cfg, schema_version, DRIVERS, SHELL


def _ao_safe_endpoint(raw: str, urlsplit) -> str:
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        host = sp.hostname or ""
        port = f":{sp.port}" if sp.port else ""
        return (f"{sp.scheme}://{host}{port}{sp.path}"
                if sp.scheme and host else raw.split("?")[0])
    except Exception:  # noqa: BLE001  # noqa: swallow（非法 URL：不显示，不猜）
        return ""


def _ao_agent_item(d, drivers_cfg, probe, errors, MANIFESTS, REGISTRY, urlsplit):
    name = str(d.get("name") or "")
    m = d.get("manifest")
    if not isinstance(m, dict) or not m:
        entry_opts = drivers_cfg.get(name)
        try:
            m = MANIFESTS.manifest_for(
                name, entry_opts if isinstance(entry_opts, dict)
                else None) or {}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（manifest 坏了：字段留空并明说）
            m = {}
            errors.append(f"{name} 的 manifest 解析失败：{exc}")
    item = {
        "name": name,
        "kind": str(d.get("kind") or "cli"),
        "available": bool(d.get("available")),
        "why": str(d.get("unavailable_why") or ""),
        "command": str(d.get("command") or ""),
        "configured": bool(d.get("configured")),
        "capabilities": [str(c) for c in (d.get("capabilities") or [])],
        "family": str(d.get("family") or ""),
        "protocols": [str(p) for p in (d.get("protocols") or [])],
        "native": bool(d.get("native") or m.get("native")),
        "template_source": str(
            d.get("template_source") or m.get("template_source") or ""),
        "argv_template": list(m.get("argv_template") or []),
        "resume": bool(m.get("resume")),
        "session_id_regex": bool(m.get("session_id_regex")),
    }
    if isinstance(d.get("probe"), dict):
        item["probe"] = d["probe"]
    # 端点只给脱敏后的 scheme://host:port/path（去掉 userinfo 与查询串，
    # 避免把带 token 的 URL 回显到页面）。
    opts_raw = drivers_cfg.get(name)
    opts = (opts_raw if isinstance(opts_raw, dict)
            else ({"type": opts_raw} if isinstance(opts_raw, str) else {}))
    item["endpoint"] = _ao_safe_endpoint(str(opts.get("endpoint") or ""), urlsplit)
    # probe=True 时：PATH 上发现的 CLI 已在 build_registry 里探过；
    # 配置声明的 CLI 若二进制存在也补一次有界 --version（同样只证版本）。
    if probe and "probe" not in item and item["kind"] in (
            "cli", "hermes", "command") and item["available"]:
        _cmd = str(d.get("command") or "")
        if _cmd:
            _vcmd = m.get("version_cmd") if isinstance(m, dict) else None
            if not (isinstance(_vcmd, list) and _vcmd):
                _vcmd = None
            try:
                item["probe"] = REGISTRY.probe_cli(_cmd, version_cmd=_vcmd)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测失败是结果不是异常）
                item["probe"] = {"ok": False, "version": "",
                                 "error": f"{type(exc).__name__}: {exc}",
                                 "proves": "binary+version only"}
    return item


def _ao_agents(reg, drivers_cfg, probe, errors, MANIFESTS, REGISTRY, urlsplit):
    agents: list[dict] = []
    by_name: dict[str, dict] = {}
    for d in sorted(reg, key=lambda x: str(x.get("name") or "")):
        item = _ao_agent_item(d, drivers_cfg, probe, errors,
                              MANIFESTS, REGISTRY, urlsplit)
        agents.append(item)
        by_name[str(d.get("name") or "")] = item
    return agents, by_name


def _ao_role_entries(cfg, drivers_cfg, by_name, DRIVERS):
    default = str(cfg.get("default") or "cli")
    fbs = cfg.get("fallbacks")
    fallbacks = [str(f) for f in fbs if str(f)] if isinstance(fbs, list) else []
    roles_cfg = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    roles: list[dict] = []
    for role in sorted(roles_cfg):
        raw = roles_cfg.get(role)
        if isinstance(raw, str):
            ent = {"type": raw}
        elif isinstance(raw, dict):
            ent = raw
        else:
            ent = {}
        driver_name = str(ent.get("driver") or default)
        opts_raw = drivers_cfg.get(driver_name)
        opts = opts_raw if isinstance(opts_raw, dict) else (
            {"type": opts_raw} if isinstance(opts_raw, str) else {})
        typ = str(ent.get("type") or opts.get("type")
                  or ("cli" if driver_name in DRIVERS.CLI_TYPES
                      else driver_name))
        r = by_name.get(driver_name)
        roles.append({
            "role": str(role), "driver": driver_name, "type": typ,
            "available": (bool(r.get("available")) if r else None),
            "why": (str(r.get("why") or "") if r
                    else "未声明且本机未发现（路由时 fail-closed）"),
        })
    return default, fallbacks, roles_cfg, roles


def _ao_route_state(reg, default, fallbacks, by_name, REGISTRY, DRIVERS):
    route = None
    if reg:
        try:
            # 默认执行者本身可用时直接命中默认；route() 的链路是
            # 「回退优先于默认」（为 Unit 显式指定设计），直接拿来做预览会
            # 把可用的默认说成被回退掉。
            avail_names = {d.get("name") for d in reg if d.get("available")}
            if default in avail_names:
                route = {"agent": default, "source": "default",
                         "degraded": False, "tried": [default]}
            else:
                route = REGISTRY.route(default_agent=default, registry=reg,
                                       fallbacks=fallbacks)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（预览算不出就留 null，不猜）
            route = {"error": f"{type(exc).__name__}: {exc}"}
    d_row = by_name.get(default)
    default_state = {
        "name": default,
        "known": (default in by_name or default in DRIVERS.CLI_TYPES),
        "available": (bool(d_row.get("available")) if d_row else None),
        "why": (str(d_row.get("why") or "") if d_row
                else ("内建 CLI 名称，由启动模板/二进制解析" if default in DRIVERS.CLI_TYPES
                      else "未在注册表：agents.json 未声明且本机未发现")),
    }
    return route, default_state


def _ao_sandbox(SPOLICY, platform):
    try:
        enabled, required, why = SPOLICY.decision()
        return {"mode": SPOLICY.mode(), "enabled": bool(enabled),
                "required": bool(required), "why": str(why),
                "platform": platform}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（策略读不到：enabled 写 null 不写关）
        return {"mode": "", "enabled": None, "required": None,
                "why": f"读不到沙箱策略：{type(exc).__name__}: {exc}",
                "platform": platform}


def _ao_engine(EXEC):
    try:
        from pathlib import Path as _Path
        ecfg = EXEC.config(reload=True)
        eng_name = str(ecfg.get("engine") or "hermes")
        engine: dict = {"engine": eng_name, "bin": "", "bin_exists": None,
                        "argv_template": [], "argv_template_ok": None}
        if eng_name == "command":
            tmpl = ecfg.get("argv_template")
            engine["argv_template"] = tmpl if isinstance(tmpl, list) else []
            engine["argv_template_ok"] = bool(engine["argv_template"])
        else:
            b = EXEC.engine_bin()
            engine["bin"] = b
            # engine_bin 只算路径（env > 配置 bin > ~/.local/bin），不验证存在；
            # 这里如实标出文件在不在，前端不把「默认路径」画成「已安装」。
            engine["bin_exists"] = bool(b and _Path(b).is_file())
        return engine
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（引擎配置读不到：写 null）
        return {"engine": None, "bin": "", "bin_exists": None,
                "argv_template": [], "argv_template_ok": None,
                "why": f"读不到执行引擎配置：{type(exc).__name__}: {exc}"}


def _ao_mcp_servers(cfg) -> list[dict]:
    mcp_servers: list[dict] = []
    mcp_cfg = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else {}
    for name in sorted(mcp_cfg):
        raw = mcp_cfg.get(name)
        ent = raw if isinstance(raw, dict) else {}
        url = str(ent.get("url") or "")
        cmd = str(ent.get("command") or "")
        mcp_servers.append({
            "name": str(name), "enabled": bool(ent.get("enabled")),
            "transport": "http" if url else ("stdio" if cmd else "unknown"),
            "target": url or cmd,
        })
    return mcp_servers


def _ao_role_prompts(errors):
    role_files: dict[str, dict] = {}
    skipped_prompts = 0
    rdir = _stack() / "roles"
    if rdir.is_dir():
        for f in sorted(rdir.glob("*.md")):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                skipped_prompts += 1
                continue
            m = re.search(r"模型任务类型：\*\*([A-Za-z_]+)\*\*", text)
            role_files[f.stem] = {
                "file": f"roles/{f.name}", "lines": text.count("\n") + 1,
                "task_type": (m.group(1) if m else ""),
            }
    if skipped_prompts:
        errors.append(f"{skipped_prompts} 个角色提示词文件读不到（roles/*.md）")
    return role_files


def _ao_rolebook(roles_cfg, role_files, DRIVERS, SHELL, errors):
    # ── 内建角色名册：agents/roles 的 6 个角色 + 配置里出现的额外角色 ──
    # 事实源：ROLE_FILE（职责）/ flow.roles.runnable_roles（能否被规划者派活）/
    # roles/<role>.md（提示词档案与模型任务类型）/ backend_status(role)
    # （这个角色现在派发一轮能不能跑、不能跑怎么修）。
    try:
        from agent_stack.flow import roles as FLOW_ROLES
        runnable_set = set(FLOW_ROLES.runnable_roles())
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到写 null 不写空集合）
        runnable_set = None
        errors.append(f"可派角色表读取失败：{type(exc).__name__}: {exc}")
    rolebook: list[dict] = []
    for role in sorted(set(ROLE_FILE) | set(roles_cfg)):
        raw_decl = roles_cfg.get(role)
        decl_driver = None
        if isinstance(raw_decl, str):
            decl_driver = raw_decl
        elif isinstance(raw_decl, dict):
            decl_driver = str(raw_decl.get("driver") or "") or None
        try:
            eff_name, eff_opts = DRIVERS.select(role)
            eff_type = str(eff_opts.get("type") or eff_name)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（解析不了明说）
            eff_name, eff_type = "", f"未解析：{type(exc).__name__}: {exc}"
        try:
            st = SHELL.backend_status(role)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（判定失败是结果不是异常）
            st = {"ok": None, "backend": "", "why": f"后端判定失败：{type(exc).__name__}: {exc}",
                  "hint": ""}
        pf = role_files.get(role)
        rolebook.append({
            "role": str(role),
            "desc": ROLE_FILE.get(role, ""),
            "builtin": role in ROLE_FILE,
            "runnable": (role in runnable_set) if runnable_set is not None else None,
            "prompt_file": (pf["file"] if pf else f"roles/{role}.md"),
            "prompt_exists": bool(pf),
            "prompt_lines": (pf["lines"] if pf else None),
            "task_type": (pf["task_type"] if pf else ""),
            "declared": role in roles_cfg,
            "declared_driver": decl_driver,
            "effective_agent": str(eff_name or ""),
            "effective_type": str(eff_type or ""),
            "can_dispatch": st.get("ok"),
            "backend": str(st.get("backend") or ""),
            "why": str(st.get("why") or ""),
            "hint": str(st.get("hint") or ""),
        })
    return rolebook


def _ao_kind_catalog(agents) -> list[dict]:
    # ── 驱动类型目录：当前代码真能构建的 kind，各被哪些已声明驱动使用 ──
    used_by: dict[str, list[str]] = {}
    for a in agents:
        k = KIND_ALIAS.get(str(a.get("kind") or "").lower(),
                           str(a.get("kind") or "").lower())
        if k:
            used_by.setdefault(k, []).append(str(a.get("name") or ""))
    catalog_kinds = {spec["kind"] for spec in DRIVER_KINDS}
    kinds: list[dict] = []
    for spec in DRIVER_KINDS:
        item = dict(spec)
        item["used_by"] = used_by.get(spec["kind"], [])
        kinds.append(item)
    for k in sorted(set(used_by) - catalog_kinds):
        kinds.append({
            "kind": k, "aliases": [], "unknown": True,
            "label": f"未知类型 {k}", "label_en": f"Unknown kind {k}",
            "desc": "配置里写了当前代码不认识的驱动类型：起会话会 fail-closed 点名，不会静默换人执行。",
            "desc_en": "A driver kind this code does not recognise: starting a session fails closed by name instead of silently switching executors.",
            "needs": "改成 cli / http / api / mailbox / orca / scripted / openai_agents / shell 之一",
            "needs_en": "use one of cli / http / api / mailbox / orca / scripted / openai_agents / shell",
            "used_by": used_by[k],
        })
    return kinds


def _ao_onboarding(backend):
    # ── 首次上手判定（只读）：现在能不能跑第一个任务、差了哪一步 ──
    try:
        from agent_stack.apps import onboarding as ONBOARD
        ob = ONBOARD.quick_check(backend=backend)
        return {
            "ready": bool(ob.get("ready")),
            "verdict": str(ob.get("verdict") or ""),
            "checks": [c for c in (ob.get("checks") or []) if isinstance(c, dict)],
            "next_step": ob.get("next_step") if isinstance(ob.get("next_step"), dict) else None,
            "example_task": str(ob.get("example_task") or ""),
        }
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（判定读不到就留 null 并明说）
        return {"ready": None, "verdict": f"上手判定不可用：{type(exc).__name__}: {exc}",
                "checks": [], "next_step": None, "example_task": ""}


def _ao_backend(SHELL):
    # ── 默认后端能不能跑：系统自己的「首次使用闭环」判定 ──────────
    # 与 scripts/flow.py 受理、manager 巡检、autonomy 立项用的是同一个
    # 函数（agents/shell.backend_status），不是本页另编一套口径。
    try:
        return SHELL.backend_status()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（判定失败是结果不是异常）
        return {"ok": None, "backend": "", "why": f"后端判定失败：{type(exc).__name__}: {exc}",
                "hint": ""}


def agents_overview(*, probe: bool = False) -> dict:
    """执行者视图：本机能干活的是谁、怎么路由、沙箱怎么管（只读）。

    数据源全是既有事实源，不另立口径：
      · `agents/registry.build_registry`：PATH 发现 + agents.json 合并，
        available 只表示"二进制在 / endpoint 配了"，不证明登录态与 flag 语义；
      · `agents/manifests`：启动模板与 template_source（builtin-unverified /
        user-manifest / configured）；
      · `agents/shell.load_agents_config`：default / roles / fallbacks / mcp_servers；
      · `core/sandbox_policy`：平台沙箱决策（auto/required/off）。
    `probe=True` 时才逐个跑 `--version`（有界 2s），默认不起子进程。
    坏配置/读不到明说进 `errors`，不伪造可用；密钥面只给名字与目标，不回显值。
    """
    import sys as _sys
    from urllib.parse import urlsplit as _urlsplit
    from agent_stack.agents import manifests as MANIFESTS
    from agent_stack.agents import registry as REGISTRY
    from agent_stack.core import execution as EXEC
    from agent_stack.core import sandbox_policy as SPOLICY

    errors: list[str] = []
    (agents_path, cfg_exists, cfg, drivers_cfg, schema_version,
     DRIVERS, SHELL) = _ao_config(errors)
    try:
        reg = REGISTRY.build_registry(drivers_cfg, probe=bool(probe))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（注册表构建失败：空表 + errors，不判整页死）
        reg = []
        errors.append(f"注册表构建失败：{type(exc).__name__}: {exc}")
    agents, by_name = _ao_agents(
        reg, drivers_cfg, probe, errors, MANIFESTS, REGISTRY, _urlsplit)
    default, fallbacks, roles_cfg, roles = _ao_role_entries(
        cfg, drivers_cfg, by_name, DRIVERS)
    route, default_state = _ao_route_state(
        reg, default, fallbacks, by_name, REGISTRY, DRIVERS)
    platform = _sys.platform
    sandbox = _ao_sandbox(SPOLICY, platform)
    engine = _ao_engine(EXEC)
    mcp_servers = _ao_mcp_servers(cfg)
    try:
        known_manifests = MANIFESTS.known_names()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（agents.d 坏文件：清单留空并明说）
        known_manifests = []
        errors.append(f"已知 CLI 清单读取失败：{type(exc).__name__}: {exc}")
    backend = _ao_backend(SHELL)
    role_files = _ao_role_prompts(errors)
    rolebook = _ao_rolebook(roles_cfg, role_files, DRIVERS, SHELL, errors)
    kinds = _ao_kind_catalog(agents)
    onboarding = _ao_onboarding(backend)
    mechanisms = [{"role": k, "desc": v} for k, v in SERVICE_FILE.items()]
    try:
        usage = _cached("agents", 30.0, agents_usage)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（画像读不到：留 null 不写零调用）
        usage = {"hermes": [], "gateway": None, "hermes_ok": False, "gateway_ok": False,
                 "why": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": not errors,
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": platform,
        "config": {
            "path": str(agents_path) if agents_path is not None else "",
            "exists": cfg_exists,
            "schema_version": schema_version,
            "probed": bool(probe),
        },
        "default": default,
        "default_state": default_state,
        "fallbacks": fallbacks,
        "roles": roles,
        "route": route,
        "agents": agents,
        "summary": {
            "total": len(agents),
            "available": sum(1 for a in agents if a.get("available")),
            "configured": sum(1 for a in agents if a.get("configured")),
            "builtin_known": len(MANIFESTS.BUILTIN),
        },
        "known_manifests": known_manifests,
        "sandbox": sandbox,
        "engine": engine,
        "mcp_servers": mcp_servers,
        "backend": backend,
        "rolebook": rolebook,
        "kinds": kinds,
        "onboarding": onboarding,
        "mechanisms": mechanisms,
        "usage": usage,
        "errors": errors,
    }


__all__ = ["overview", "topics", "topic_detail", "sessions", "events",
           "agents_overview",
           "architecture", "settings", "action", "units", "topology",
           "topic_graph", "session_messages", "topic_timeline", "topic_topology",
           "topic_trace", "diagnostics",
           "tasks_topology", "blackboard_state", "metrics", "LAYERS", "LAYER_DESC",
           "ROLE_FILE",
           "SERVICE_FILE",
           "ENTRYPOINTS", "PIPELINE", "PIPELINE_CN", "SIDES"]
