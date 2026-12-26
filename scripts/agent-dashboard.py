#!/usr/bin/env python3
"""agent-dashboard.py — 实时多智能体活动看板（纯标准库）

它回答一个问题：**每个 agent 现在在干什么？**

数据来源（全部本地读取，不调外部 API）
  message_queue/*/*.json   agent 之间的消息流
  logs/agent-bridge.log    投递日志（谁在什么时候收到/完成了什么）
  tasks/{queued,running,completed,failed}  任务状态
  rsi-state.json           RSI 状态
  ps -eo etimes=,args=     正在运行的 hermes 进程 → 解析出 profile 和 prompt
  systemctl --user        服务状态
  平台资源遥测, thermal  资源

用法
    python3 agent-dashboard.py --port 9200
    python3 agent-dashboard.py --once        # 打印一次 JSON 快照
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets as _secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import Future
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack import config as STACKCONF  # 密钥/敏感分区唯一入口
from agent_stack.ports import process as PPROC  # 跨平台负载读数
from agent_stack.apps import activity as ACTIVITY  # 活动流（谁做了什么）
from agent_stack.apps import console as CONSOLE  # 控制台数据层（v4）
from agent_stack.apps import swarm_views as SWARM  # swarm 面只读投影（第七批）
from agent_stack.ops import engine as EN  # 唯一"谁在开车"判定处
# 同目录的 obs_snapshot.py。**必须显式加 path**：本文件会被测试用
# importlib 按路径加载，那时 scripts/ 不在 sys.path 上。
sys.path.insert(0, str(Path(__file__).resolve().parent))
import obs_snapshot as OBS  # noqa: E402  Lancer 观测台的只读快照（v2 移植）
# 转出到本模块命名空间：`--once --obs`、测试、以及任何 `import agent-dashboard`
# 的地方都用 `dash.obs_snapshot()`，不必知道它其实住在 obs_snapshot.py。
obs_snapshot = OBS.obs_snapshot
obs_etag = OBS.obs_etag
OBS_SERVICES = OBS.OBS_SERVICES

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
AUTONOMOUS = HOME / ".hermes" / "autonomous"
QUEUE = AUTONOMOUS / "message_queue"
TASKS = AUTONOMOUS / "tasks"
BRIDGE_LOG = AUTONOMOUS / "logs" / "agent-bridge.log"
RSI_STATE = AUTONOMOUS / "rsi-state.json"
RSI_COUNTER = AUTONOMOUS / "rsi-event-counter.json"
DASH_DIR = Path(__file__).resolve().parent.parent / "dashboard"

# 页面路由的唯一事实源（dashboard 收敛）：**一个入口** /console（控制台，
# manifest / 登录跳转 / `agent-stack dash` 打印的地址都指它），/flow 与 /obs
# 是从控制台导航可达的命名子视图（功能与控制台不重叠：消息拓扑+活动流、
# 观测台+限额抽屉，且 dash-shot.py 依赖 obs.html 文件与 /flow 路由）。
# 旧路径一律 302 到规范路由并保留查询串；无任何引用的拼写别名 /consolea
# 已退役（404），不再当入口维护。
PAGE_ROUTES = {"/console": "console.html", "/flow": "flow.html",
               "/obs": "obs.html", "/cockpit": "cockpit.html"}
LEGACY_REDIRECTS = {"/": "/console", "/index.html": "/console",
                    "/console.html": "/console", "/flow.html": "/flow",
                    "/obs.html": "/obs", "/cockpit.html": "/cockpit"}
# 静态资产白名单（路由 → dashboard/ 下相对路径 + Content-Type）：控制台
# 样式/脚本已从 console.html 抽出为同源文件（页面只留标记与主题引导），
# 与 vendored UI、PWA 资产走同一条 _send_static（ETag/条件缓存/符号链接
# 拒绝）。只按表内精确路由取文件，不给目录遍历；新增资产先登记进本表。
STATIC_ROUTES = {
    "/console.css": ("console.css", "text/css; charset=utf-8"),
    "/console.js": ("console.js", "text/javascript; charset=utf-8"),
    "/vendor/light-ui/light-ui.js": (
        "vendor/light-ui/light-ui.js", "text/javascript; charset=utf-8"),
    "/vendor/light-ui/running-border.css": (
        "vendor/light-ui/running-border.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": (
        "manifest.webmanifest", "application/manifest+json; charset=utf-8"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}

SERVICES = [
    "hermes-gateway", "hermes-dashboard",
    "agent-bridge.path", "bot-desktop", "bot-novnc",
]
# xrdp 是系统级服务。之前和上面混在一起用 `systemctl --user` 查，
# 结果永远是 inactive（user scope 里根本没有这个单元）。
SYSTEM_SERVICES = ["xrdp"]

# hermes --profile <p> -z "<prompt>"  或  hermes -z "<prompt>"
RE_HERMES = re.compile(r"hermes\b.*?(?:--profile\s+(\S+))?.*?-z\s+(.*)", re.S)


def sh(cmd: list[str], timeout: int = 5) -> str:
    """走 ExecPort（唯一执行实现）：超时杀整组、编码容错只写一遍。"""
    return PEXEC.run(cmd, timeout=timeout).out


# ── 带 TTL 的缓存 ─────────────────────────────────────────────
# 看板每 3 秒刷一次，但网关探测最坏要 4 秒/个、SQLite 也没必要每次都读。
# 缓存住这几项，既不拖慢刷新，也不会在网关挂掉时把请求堆起来。
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_INFLIGHT: dict[str, Future] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_GENERATION = 0


def cached(key: str, ttl: float, fn):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        future = _CACHE_INFLIGHT.get(key)
        owner = future is None
        if owner:
            future = Future()
            _CACHE_INFLIGHT[key] = future
        generation = _CACHE_GENERATION
    if not owner:
        return future.result(timeout=60)
    try:
        val = fn()
    except BaseException as exc:
        with _CACHE_LOCK:
            if _CACHE_INFLIGHT.get(key) is future:
                _CACHE_INFLIGHT.pop(key, None)
        future.set_exception(exc)
        raise
    with _CACHE_LOCK:
        if generation == _CACHE_GENERATION:
            _CACHE[key] = (time.time(), val)
        if _CACHE_INFLIGHT.get(key) is future:
            _CACHE_INFLIGHT.pop(key, None)
    future.set_result(val)
    return val


def invalidate_cached(prefix: str) -> None:
    global _CACHE_GENERATION
    with _CACHE_LOCK:
        _CACHE_GENERATION += 1
        for key in [k for k in _CACHE if k.startswith(prefix)]:
            _CACHE.pop(key, None)


def read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _read_json_checked(p: Path) -> tuple[dict, str]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected json object")
        return data, ""
    except FileNotFoundError:
        return {}, "file not found"
    except Exception as exc:  # noqa: BLE001
        return {}, f"{type(exc).__name__}: {exc}"


# ── 正在运行的 agent：解析 ps ─────────────────────────────────
def running_agents() -> list[dict]:
    out = []
    raw = sh(["ps", "-eo", "etimes=,args="])
    for line in raw.splitlines():
        line = line.strip()
        if "hermes" not in line or " -z " not in line:
            continue
        if "agent-dashboard" in line or "grep" in line:
            continue
        m = RE_HERMES.search(line)
        if not m:
            continue
        parts = line.split(None, 1)
        try:
            elapsed = int(parts[0])
        except (ValueError, IndexError):
            elapsed = 0
        profile = m.group(1) or "default"
        prompt = (m.group(2) or "").strip().strip('"').strip("'")
        # 去掉我们自动加的说明性前缀，只留用户真正要它做的事
        if "---" in prompt:
            body = prompt.split("---")
            prompt = body[1].strip() if len(body) > 1 else prompt
        out.append({
            "profile": profile,
            "elapsed": elapsed,
            # 300 → 120：看板是**无鉴权**的局域网服务，ps 里那一行是模型的
            # 完整 prompt（可能含用户原话、文件内容）。够看清"在干什么"就行。
            "prompt": prompt[:120],
        })
    return out


# ── 消息流 ────────────────────────────────────────────────────
def agent_names() -> list[str]:
    if not QUEUE.is_dir():
        return []
    return sorted(
        d.name for d in QUEUE.iterdir()
        if d.is_dir() and not d.name.startswith("_")
    )


def _scan_messages(max_files: int = 800) -> list[dict]:
    """扫队列，按文件 mtime 倒序只解析最新的 max_files 个。

    旧版是"把所有 json 全解析一遍再排序截断"——队列攒到几千条时，
    每次刷新要解析上万次，而且是**一次快照解析两遍**（agent_summary
    和 messages 各扫一次）。现在先 stat 排序、只读需要的部分，并缓存。
    """
    items: list[tuple[float, Path, str]] = []
    if not QUEUE.is_dir():
        return []
    for agent_dir in QUEUE.iterdir():
        if not agent_dir.is_dir():
            continue
        for f in agent_dir.glob("*.json"):
            try:
                items.append((f.stat().st_mtime, f, agent_dir.name))
            except OSError:  # noqa: swallow（队列文件刚被搬走/没权限：跳过这一条，最近消息少列一条）
                continue
    items.sort(key=lambda x: x[0], reverse=True)

    out = []
    for _, f, to in items[:max_files]:
        d = read_json(f)
        if not d:
            continue
        out.append({
            "to": to,
            "from": d.get("sender", "?"),
            "type": d.get("type", "?"),
            "priority": d.get("priority", "normal"),
            "content": (d.get("content") or "")[:400],
            "ts": d.get("timestamp", ""),
            "read": bool(d.get("read")),
            "id": d.get("message_id", ""),
        })
    return out


def messages(limit: int = 60) -> list[dict]:
    """消息流（缓存 2 秒：一次快照里多处要用，不必重复扫）。"""
    return cached("msgs", 2, _scan_messages)[:limit]


def agent_summary() -> list[dict]:
    names = set(agent_names())
    msgs = messages(600)
    # ps 是这里最贵的一步（每 3 秒一次没必要），缓存 2 秒
    run = {r["profile"]: r for r in cached("ps", 2, running_agents)}

    out = []
    for n in sorted(names):
        mine = [m for m in msgs if m["to"] == n]
        unread = [m for m in mine if not m["read"]]
        last = mine[0] if mine else None
        out.append({
            "name": n,
            "pending": len(unread),
            "total": len(mine),
            "last_from": last["from"] if last else None,
            "last_content": (last["content"][:120] if last else None),
            "last_ts": last["ts"] if last else None,
            "running": n in run,
            "current": run.get(n, {}).get("prompt"),
            "elapsed": run.get(n, {}).get("elapsed"),
        })
    # 有进程但队列里没有的 agent 也补上
    for p, r in run.items():
        if p not in names:
            out.append({
                "name": p, "pending": 0, "total": 0,
                "last_from": None, "last_content": None, "last_ts": None,
                "running": True, "current": r["prompt"], "elapsed": r["elapsed"],
            })
    return out


# ── 任务 ──────────────────────────────────────────────────────
def task_state() -> dict:
    counts = {}
    for st in ("queued", "running", "completed", "failed", "claimed", "retry_wait", "cancelled"):
        d = TASKS / st
        counts[st] = len(list(d.glob("*.json"))) if d.is_dir() else 0
    recent = []
    d = TASKS / "completed"
    if d.is_dir():
        files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]
        for f in files:
            t = read_json(f)
            recent.append({
                "id": t.get("task_id", f.stem),
                "name": t.get("name", "")[:80],
                "type": t.get("task_type", ""),
                "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%H:%M:%S"),
            })
    return {"counts": counts, "recent": recent}


# ── 投递日志（最近若干行）────────────────────────────────────
def bridge_tail(n: int = 40) -> list[str]:
    if not BRIDGE_LOG.exists():
        return []
    try:
        lines = BRIDGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:]
    except Exception:  # noqa: BLE001
        return []


# ── 服务与资源 ────────────────────────────────────────────────
def services() -> list[dict]:
    """服务状态。一次 systemctl 查一批，而不是每个服务 fork 一次；
    用户级和系统级分开查（xrdp 属于系统级）。

    批量查询用 obs_snapshot.query_states（唯一出处，2026-11-15 收编——
    这里那份逐字重复的 `_query_states` 已删）。走 `OBS.` 属性查找而不是
    本地别名：test-obs 的桩打在 OBS 模块上，别把桩路断掉。
    """
    states = {
        **OBS.query_states(SERVICES, user_scope=True),
        **OBS.query_states(SYSTEM_SERVICES, user_scope=False),
    }
    return [
        {"name": n, "state": states.get(n, "inactive")}
        for n in [*SERVICES, *SYSTEM_SERVICES]
    ]


def resources() -> dict:
    total = avail = None
    error = ""
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            total = reading.total_mb
            avail = int(reading)
        else:
            error = reading.reason or "memory telemetry unknown"
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    temp = None
    try:
        temp = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000, 1)
    except Exception:  # noqa: BLE001  # noqa: swallow（无温度传感器时保留 unknown）
        temp = None
    la = PPROC.loadavg()
    load = list(la) if la else None
    return {
        "mem_total_mb": total, "mem_avail_mb": avail,
        "mem_used_pct": round((total - avail) / total * 100, 1)
        if total and avail is not None else None,
        "temp_c": temp,
        "load": [round(x, 2) for x in load] if load else None,
        "error": error,
    }


def upstreams() -> list[dict]:
    """从网关 SQLite 读上游健康（只读，不改）。"""
    db = HOME / "free-llm-stack" / "flm-data" / "freeapi.db"
    if not db.exists():
        return []
    try:
        import sqlite3
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = c.execute(
            "select platform, label, status, enabled from api_keys order by id"
        ).fetchall()
        c.close()
        return [{"platform": r[0], "label": r[1] or "-", "status": r[2], "enabled": bool(r[3])} for r in rows]
    except Exception:  # noqa: BLE001
        return []


def gateways() -> list[dict]:
    """三层网关栈的存活与规模。

    magpie(:3425) → FreeLLMAPI(:3001) → 上游 / OmniRoute(:20128) 备用池
    """
    import urllib.request

    def probe(url: str, headers: dict | None = None,
              expect_json: bool = False) -> tuple[bool, str]:
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=4) as r:
                body = r.read(262144).decode("utf-8", "replace")
                if expect_json:
                    try:
                        parsed = json.loads(body)
                        if not isinstance(parsed, (dict, list)):
                            raise ValueError("expected json object or array")
                    except Exception as exc:  # noqa: BLE001
                        return False, f"invalid-json: {type(exc).__name__}"
                return True, body
        except Exception as exc:  # noqa: BLE001
            return False, type(exc).__name__

    def count_models(body: str) -> int | None:
        try:
            d = json.loads(body)
            if isinstance(d, list):
                return len(d)
            data = d.get("data") or d.get("models") or []
            return len(data) if isinstance(data, list) else None
        except Exception:  # noqa: BLE001
            return None

    out = []

    # magpie：模型管理层
    magpie_key = _magpie_key()
    ok, body = probe(
        "http://127.0.0.1:3425/v1/models",
        {"Authorization": "Bearer " + magpie_key} if magpie_key else {},
        expect_json=True,
    )
    n = count_models(body) if ok else None
    out.append({"name": "magpie", "port": 3425, "role": "模型管理 / 网关",
                "up": ok, "models": n})

    # FreeLLMAPI：路由与故障转移（/v1/models 需要鉴权）
    gateway_key = _stack_env("GATEWAY_KEY")
    ok2, body2 = probe(
        "http://127.0.0.1:3001/v1/models",
        {"Authorization": "Bearer " + gateway_key} if gateway_key else {},
        expect_json=True,
    )
    n2 = count_models(body2) if ok2 else None
    out.append({"name": "FreeLLMAPI", "port": 3001, "role": "路由 / 故障转移",
                "up": ok2, "models": n2})

    # OmniRoute：备用免费池
    ok3, _ = probe("http://127.0.0.1:20128/api/health")
    if not ok3:
        ok3, _ = probe("http://127.0.0.1:20128/")
    out.append({"name": "OmniRoute", "port": 20128, "role": "备用免费池",
                "up": ok3, "models": None})
    return out


def _stack_env(key: str) -> str:
    """从敏感分区/密钥文件读一个值（private/secrets.env → stack.env → 环境变量）；读不到返回空串。"""
    try:
        return STACKCONF.secret(key)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到密钥分区返回空串，调用方按"没配"处理）
        return ""


def _magpie_key() -> str:
    """magpie 网关密钥（未配置时返回空串，由部署环境自行提供）。"""
    return _stack_env("MAGPIE_KEY")


def rsi_state() -> dict:
    s, state_error = _read_json_checked(RSI_STATE)
    c, counter_error = _read_json_checked(RSI_COUNTER)
    now = time.time()
    errors = [x for x in (state_error, counter_error) if x]
    return {
        "ticks": s.get("ticks") if not state_error else None,
        "goal_index": s.get("goal_index") if not state_error else None,
        "review_ago_min": int((now - s["last_review"]) / 60) if s.get("last_review") else None,
        "plan_ago_min": int((now - s["last_plan"]) / 60) if s.get("last_plan") else None,
        "counter": c.get("n") if not counter_error else None,
        # 与 agent-bridge.py 的默认值保持一致：触发在那边，这里只是显示。
        # 两边默认值不同会让看板显示 3、实际 10 才触发。
        "threshold": int(os.environ.get("RSI_REVIEW_EVERY_N", "10")),
        "error": "; ".join(errors),
    }


def life_state() -> dict:
    """自主循环的状态：轮次、上次落地、最近一次审计结论。

    "数字生命"如果只能从日志里看出来，就等于看不见。放在看板上，
    每轮跑没跑、结论是 pass 还是 reject，一眼能看到。
    """
    st = read_json(HOME / "life" / "state.json")
    arch = sorted((HOME / "life" / "archive").glob("*.jsonl"))
    last: dict = {}
    if arch:
        lines = arch[-1].read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if lines:
            try:
                last = json.loads(lines[-1])
            except Exception:  # noqa: BLE001
                last = {}
    return {
        "cycles": st.get("cycles", 0),
        "last_run": st.get("last_run"),
        "last_integrated_at": st.get("last_integrated_at"),
        "integrated": len(st.get("integrated") or []),
        "last_verdict": last.get("verdict"),
        "last_confidence": last.get("confidence"),
        "last_problem": (last.get("problem") or "")[:120],
        "last_integrated": last.get("integrated"),
    }


# ── 实时拓扑：谁在给谁发消息 ────────────────────────────────────
# 这份数据只服务一个目的：**完全可观测**。所以宁可多给（消息全文、每条边的
# 条数与最后一条内容、每个 agent 的模型/任务/工具调用），也不在这里做聚合
# 摘要——摘要由前端按需折叠，后端不做有损处理。
ROLE = {"human": "用户", "bridge": "消息总线", "conductor": "推进器",
        "flow": "推进器（v3）",
        "life": "自主线", "planner": "规划者", "executor": "执行者",
        "checker": "盲审", "worker": "执行者", "researcher": "研究",
        "tester": "测试", "default": "用户侧", "pipeline": "任务线",
        "daily-review": "每日审核", "curiosity": "好奇", "explorer": "体检",
        "broadcast": "广播"}


def _profile_dbs() -> list[tuple[str, Path]]:
    out = [("default", HOME / ".hermes" / "state.db")]
    pdir = HOME / ".hermes" / "profiles"
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            db = d / "state.db"
            if db.is_file():
                out.append((d.name, db))
    return out


def active_sessions() -> dict:
    """每个 profile 当前**未结束**的会话：判"在干什么"和 token 用量。

    只取 end_reason is null 的最后一条。SIGKILL 掉的会话会永远停在 null，
    所以只用它取 model/用量，不拿它当"还活着"的证据——那由 ps 判。
    """
    import sqlite3
    out: dict = {}
    for prof, db in _profile_dbs():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = c.execute(
                "select model, cwd, message_count, tool_call_count, "
                "input_tokens, output_tokens, started_at from sessions "
                "where end_reason is null order by rowid desc limit 1").fetchone()
            c.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（读不到就跳过这个 profile：库可能被锁/表还没建，看板不该因此整页失败）
            continue
        if not row:
            continue
        out[prof] = {"model": row[0] or "", "cwd": row[1] or "",
                     "msgs": row[2] or 0, "tools": row[3] or 0,
                     "in": row[4] or 0, "out": row[5] or 0,
                     "elapsed": int(time.time() - (row[6] or time.time()))}
    return out


def flow_snapshot() -> dict:
    # 广播目录在队列里叫 _broadcast，直接当节点名会冒出一个"_broadcast"，
    # 既不是 agent 也不好读。统一映射成 broadcast 节点。
    msgs = []
    for m in messages(200):
        m = dict(m)
        if str(m.get("to", "")).startswith("_"):
            m["to"] = "broadcast"
        if str(m.get("from", "")).startswith("_"):
            m["from"] = "broadcast"
        msgs.append(m)
    summ = {a["name"]: a for a in agent_summary() if not a["name"].startswith("_")}
    sess = active_sessions()

    # 节点集合 = 队列里的 agent ∪ 消息里出现过的收发双方 ∪ 活跃会话的 profile
    # ∪ 固定入口。**消息里的发送方必须收进来**：daily-review 这类只在发、
    # 没有收件箱目录的角色，否则会变成一条"来源不明"的边。
    names = set(summ) | set(sess) | {"human", "bridge"}
    names.update(m["from"] for m in msgs)
    names.update(m["to"] for m in msgs)
    # sh() 的返回值带换行，直接比 "active" 永远不成立（实测踩过）。
    # 推进器节点按**当前启用的引擎**收：原先这里写死 conductor / agent-arch /
    # agent-selfdev，后两个 2026-11-01 就退役卸载了（永远 inactive，纯摆设），
    # 而第一个在切到 v3 之后会把一个没在跑的 conductor 画进图里。
    for _u in EN.LOOP_UNITS:
        if sh(["systemctl", "--user", "is-active", _u]).strip() == "active":
            names.add(EN.persona_for(_u))
    names.discard("")

    agents = []
    for n in sorted(names):
        sm = summ.get(n, {})
        ss = sess.get(n, {})
        # 进程活着才算 busy；session 未结束只说明"没记结束"，进程可能已被 kill
        busy = bool(sm.get("running"))
        agents.append({
            "name": n,
            "role": ROLE.get(n, ""),
            "state": "busy" if busy else "idle",
            "model": ss.get("model") or "",
            "task": (sm.get("current") or "").strip()[:200],
            "in": len([m for m in msgs if m["to"] == n]),
            "out": len([m for m in msgs if m["from"] == n]),
            "tools": ss.get("tools", 0),
            "tokens_in": ss.get("in", 0),
            "elapsed": sm.get("elapsed") or 0,
            "cwd": ss.get("cwd", ""),
        })

    now = time.time()
    edges: dict = {}
    for m in msgs:
        k = (m["from"], m["to"])
        e = edges.setdefault(k, {"from": m["from"], "to": m["to"], "count": 0,
                                 "last": "", "last_ts": "", "hot": False})
        e["count"] += 1
        if not e["last"]:                      # msgs 已按时间倒序
            e["last"] = (m.get("content") or "")[:200]
            e["last_ts"] = m.get("ts") or ""
        if not e["hot"]:
            try:
                age = now - datetime.strptime(str(m.get("ts"))[:19],
                                              "%Y-%m-%d %H:%M:%S").timestamp()
                e["hot"] = age < 120
            except Exception:  # noqa: BLE001  # noqa: swallow（时间戳格式坏就当不热；只是展示用的高亮，不值得中断整页）
                pass

    return {
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "agents": agents,
        "edges": sorted(edges.values(), key=lambda x: -x["count"]),
        "messages": msgs[:120],
        "demo": False,
    }


def snapshot() -> dict:
    return {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "agents": agent_summary(),
        "messages": messages(50),
        "tasks": task_state(),
        "rsi": rsi_state(),
        "life": life_state(),
        "services": cached("svc", 10, services),
        "resources": resources(),
        "upstreams": cached("ups", 30, upstreams),
        "gateways": cached("gws", 15, gateways),
        "log": bridge_tail(30),
    }


def _dash_token() -> str:
    """看板访问令牌。空 = 不启用鉴权（仅私有网段可访问）。

    这个看板会把 agent 之间的消息内容、模型 prompt、投递日志原样吐出来。
    只靠"私有网段白名单"挡不住同一 Wi-Fi 下的其它设备——实测从另一台机器
    直接 GET /api/state 就能读到全部对话。所以加一层令牌：
    首次访问 `/?t=<token>` 后写 cookie，之后正常浏览。
    """
    tok = os.environ.get("AGENT_DASH_TOKEN", "").strip()
    if tok:
        return tok
    try:
        return STACKCONF.secret("DASH_TOKEN")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 DASH_TOKEN 返回空串，鉴权走调用方对空值的口径）
        return ""


DASH_TOKEN = _dash_token()

# ── 角色化凭据（read < operate < approve）────────────────────────
# 配置口径：AGENT_DASH_TOKEN_READ/_OPERATE/_APPROVE（或密钥分区
# DASH_TOKEN_READ/_OPERATE/_APPROVE）分级发令牌；旧单令牌
# AGENT_DASH_TOKEN / DASH_TOKEN 兼容 = approve 全权（明示：想降权
# 必须改发分级令牌并撤旧令牌）。read 只能看；operate 可执行普通
# 动作/改限额；approve 才能 outbox decide / strategy accept。
ROLE_RANK = {"read": 1, "operate": 2, "approve": 3}
APPROVE_ACTIONS = {"outbox_approve", "outbox_reject", "strategy_accept"}


def _role_token(role: str) -> str:
    tok = os.environ.get(f"AGENT_DASH_TOKEN_{role.upper()}", "").strip()
    if tok:
        return tok
    try:
        return STACKCONF.secret(f"DASH_TOKEN_{role.upper()}")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到分级令牌按未配置，旧单令牌口径兜底）
        return ""


DASH_ROLE_TOKENS = {r: _role_token(r) for r in ROLE_RANK}


def _configured_role_tokens() -> dict:
    """当前生效的 {role: token}（每次现读模块全局，测试可 patch）。

    旧单令牌 DASH_TOKEN 映射 approve；与分级令牌同值时取高角色。
    """
    out = {r: t for r, t in (DASH_ROLE_TOKENS or {}).items() if t}
    if DASH_TOKEN:
        out["approve"] = DASH_TOKEN
    return out


def _any_token_configured() -> bool:
    return bool(_configured_role_tokens())


# 服务端会话表：cookie 只带随机 session id，不再是 token 本体；
# 登出/过期即失效，cookie 泄露也不能反推令牌。重启即全失效（重登）。
_SESSIONS: dict = {}
_SESSIONS_LOCK = threading.Lock()
_SESSION_TTL_S = 30 * 24 * 3600


def _new_session(role: str) -> str:
    sid = _secrets.token_urlsafe(32)
    now = time.time()
    with _SESSIONS_LOCK:
        for k in [k for k, v in _SESSIONS.items() if v[1] <= now]:
            _SESSIONS.pop(k, None)
        _SESSIONS[sid] = (role, now + _SESSION_TTL_S)
    return sid


def _session_role(sid: str) -> str | None:
    if not sid:
        return None
    with _SESSIONS_LOCK:
        item = _SESSIONS.get(sid)
        if item is None:
            return None
        if item[1] <= time.time():
            _SESSIONS.pop(sid, None)
            return None
        return item[0]


def _drop_session(sid: str) -> None:
    with _SESSIONS_LOCK:
        _SESSIONS.pop(sid, None)

MAX_BODY_BYTES = 64 * 1024
# 超限响应前只做有界排空：Windows 上直接 RST 会让客户端收不到 413，但
# 完整读取大/慢请求体又会耗尽线程。超过任一边界就响应并关闭连接。
MAX_BODY_DRAIN_BYTES = 256 * 1024
MAX_BODY_DRAIN_SECONDS = 1.0
HTML_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'")
HTML_CACHE = "private,no-cache"
ASSET_CACHE = "private,max-age=0,must-revalidate"


def _ledger_counts() -> dict:
    """今天 / 最近一小时的模型调用数（读本地账本，不调上游）。"""
    p = HOME / ".hermes" / "state" / "llm" / "calls.jsonl"
    today = datetime.now().date()
    now = time.time()
    out = {"today": 0, "last_hour": 0, "by_model_today": [], "errors_today": 0,
           "bad_rows": 0}
    try:
        rows = []
        for line in p.read_text(errors="replace").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（日志正被写入时读到截断的半行，这条不计入当日 token；其余行照常统计）
                continue
            rows.append(r)
        per = {}
        for r in rows:
            try:
                ts = float(r.get("ts") or 0)
            except (TypeError, ValueError):
                # 这条记录读不懂 ≠ 这次调用没发生。原来这里直接 continue，
                # 于是"今天调了几次"可以在账本格式变了之后安静偏小——
                # 看板上少一个数没人会怀疑，偏偏它是判断额度用没用完的依据。
                out["bad_rows"] += 1
                continue
            m = str(r.get("model") or "?")
            if datetime.fromtimestamp(ts).date() == today:
                out["today"] += 1
                per[m] = per.get(m, 0) + 1
                if r.get("ok") is False or r.get("error"):
                    out["errors_today"] += 1
            if ts >= now - 3600:
                out["last_hour"] += 1
        out["by_model_today"] = sorted(per.items(), key=lambda x: -x[1])[:10]
    except FileNotFoundError:  # noqa: swallow（账本还没写过 = 今天确实一次没调，不是读失败）
        pass
    except Exception:  # noqa: BLE001  # noqa: swallow（账本坏了看板要照开）
        out["error"] = "ledger unreadable"
    return out


def _life_usage() -> dict:
    """今天用掉多少尝试/落地，以及推进器当前卡在哪个阶段。"""
    out = {"attempts_today": 0, "integrations_today": 0, "cycles": 0,
           "stage": "", "note": "", "halted": (HOME / "life" / "HALTED").exists()}
    today = datetime.now().date().isoformat()
    try:
        st = read_json(HOME / "life" / "state.json")
        out["cycles"] = int(st.get("cycles") or 0)
        out["attempts_today"] = sum(1 for x in (st.get("attempts") or [])
                                    if x.get("date") == today)
        out["integrations_today"] = sum(1 for x in (st.get("integrated") or [])
                                         if x.get("date") == today)
    except Exception:  # noqa: BLE001  # noqa: swallow（状态没落盘就显示 0）
        pass
    # 推进器"现在在干什么"：状态文件按**当前引擎**取（v2 写 conductor.json、
    # v3 写 flow.json，两份都读会拿上一任的 stage 冒充现任），心跳放最后覆盖。
    for _p in (EN.state_file(), HOME / "life" / "heartbeat.json"):
        try:
            d = read_json(_p)
            if "stage" in d:
                out["stage"] = str(d.get("stage") or "")
                out["note"] = str(d.get("note") or d.get("topic") or "")
        except Exception:  # noqa: BLE001  # noqa: swallow（状态文件还没落盘/读不动：stage 留空，交给下一个候选文件覆盖）
            pass
    return out


def _hermes_turns() -> dict:
    """Hermes 自己配置里的深度值。网页用它显示"面板 ↔ Hermes 是否一致"。"""
    out = {}
    import re as _re
    files = {
        "main": HOME / ".hermes" / "config.yaml",
        "life": HOME / ".hermes" / "profiles" / "life" / "config.yaml",
        "worker": HOME / ".hermes" / "profiles" / "worker" / "config.yaml",
        "manager": HOME / ".hermes" / "profiles" / "manager" / "config.yaml",
    }
    for name, p in files.items():
        try:
            section, vals = "", {}
            for line in p.read_text(encoding="utf-8").splitlines():
                m0 = _re.match(r"^([A-Za-z_]\w*):", line)
                if m0:
                    section = m0.group(1)
                    continue
                m = _re.match(r"^\s+(max_turns|max_tool_calls|max_iterations|"
                              r"max_concurrent_children):\s*(\d+)", line)
                if m:
                    vals[f"{section}.{m.group(1)}"] = int(m.group(2))
            out[name] = vals
        except OSError:
            out[name] = {}
    return out


def _supervisor_delivery() -> dict:
    """投递链路的最近一次守门判定——**看板只转述，不另算一遍**。

    判据（`.wake` 的 mtime 对比 agent-bridge.service 的启动时刻）只在
    supervisor 里实现一份。两处实现迟早给出不一致的结论，那比没结论更糟。
    `age_s` 用状态文件的 mtime：数字太小说明 supervisor 自己没在跑，
    这时候"投递正常"这句话就不该被相信。
    """
    try:
        f = HOME / "life" / "supervisor.json"
        st = read_json(f)
        d = st.get("delivery") or {}
        age = int(time.time() - f.stat().st_mtime) if f.is_file() else None
        return {"measured": bool(d), "age_s": age,
                "broken": bool(d.get("broken")),
                "never_invoked": bool(d.get("never_invoked")),
                "wake_age_s": d.get("wake_age_s"),
                "last_run_age_s": d.get("last_run_age_s")}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到就明说读不到）
        return {"measured": False, "error": f"{type(exc).__name__}: {exc}"}


def _limits_payload() -> dict:
    """限额面板的数据：旋钮定义 + 当前值 + 真实用量 + 最近改动记录。"""
    try:
        from agent_stack import limits as L
        audit_tail = []
        audit_bad = 0
        try:
            lines = L.AUDIT_LOG.read_text(encoding="utf-8").splitlines()[-12:]
            for ln in lines:
                try:
                    audit_tail.append(json.loads(ln))
                except Exception:  # noqa: BLE001  # noqa: swallow（坏行计数，见 audit_bad_lines）
                    audit_bad += 1
                    continue
        except FileNotFoundError:  # noqa: swallow（还没人改过限额 = 没有改动记录）
            pass
        return {
            "ok": True,
            "audit_bad_lines": audit_bad,
            "mode": L.load().get("mode", "?"),
            "saved_at": L.load().get("_saved_at", ""),
            "schema": L.schema_for_ui(),
            "presets": {k: v["desc"] for k, v in L.PRESETS.items()},
            # 「一键不限量」到底动了多少行、故意不动哪几行：直接发给前端，
            # 这样承诺是**数出来的**，不是靠一句文案让人信。
            "preset_rows": len(set(L.RANGE) | set(L.LISTS) | set(L.BOOLS)),
            "preset_coverage": {k: len(v["values"]) for k, v in L.PRESETS.items()},
            "preset_exempt": [{"path": p,
                               "label": (L.LABELS.get(p) or {}).get("label", p),
                               "why": why}
                              for p, why in sorted(L.PRESET_EXEMPT.items())],
            "usage": _life_usage(),
            "ledger": _ledger_counts(),
            "audit": list(reversed(audit_tail)),
            "hermes_turns": _hermes_turns(),
            "delivery": _supervisor_delivery(),
            "safety_untouched": [
                "config/frozen.json（冻结区：审计标准、恢复路径、沙箱）",
                "risk_policy + allowed_paths（落地范围与回滚强度）",
                "跨家族双盲审计（proposer ≠ auditor）",
                "bwrap 沙箱 + priv-exec 特权白名单",
            ],
        }
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（面板坏了要能看见为什么）
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}



# 动作限速窗口（每 IP 30 次/5 分钟；进程内存态，重启清零可接受）
_ACTION_HITS: dict = {}

# v6.5.4 登录页（自包含：无令牌时它就是唯一能返回的 HTML，不引任何子资源）
LOGIN_PAGE_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · agent-stack 控制台</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
 background:#141310;color:#f7f1e6;font:15px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.box{width:min(420px,92vw);border:1px solid rgba(247,241,230,.16);border-radius:14px;
 padding:34px 30px;background:rgba(255,255,255,.03)}
h1{margin:0 0 6px;font-size:21px;font-weight:600;letter-spacing:.02em}
p.k{margin:0 0 22px;color:rgba(247,241,230,.55);font-size:12.5px}
label{display:block;font-size:11.5px;letter-spacing:.14em;text-transform:uppercase;
 color:rgba(247,241,230,.5);margin-bottom:8px}
input{width:100%;padding:12px 14px;border-radius:10px;border:1px solid rgba(247,241,230,.22);
 background:rgba(0,0,0,.35);color:#f7f1e6;font:inherit;outline:none}
input:focus{border-color:#e8825c}
button{width:100%;margin-top:16px;padding:12px;border-radius:10px;border:0;cursor:pointer;
 background:#a8432a;color:#f7f1e6;font:inherit;font-weight:600}
button:disabled{opacity:.6}
.msg{margin-top:14px;font-size:12.5px;min-height:18px;color:#e8825c}
.hint{margin-top:20px;font-size:11.5px;color:rgba(247,241,230,.4);line-height:1.7}
.hint code{color:rgba(247,241,230,.65)}
</style></head><body><div class="box">
<h1>agent-stack 控制台</h1>
<p class="k">局域网私有面板 —— 输入口令进入，本设备将记住 30 天</p>
<form id="f">
<label>口令 / DASH_TOKEN</label>
<input id="t" type="password" autocomplete="current-password" autofocus>
<button id="b" type="submit">进入</button>
<div class="msg" id="m"></div>
</form>
<div class="hint">口令在树莓派上：<code>agent-stack dash</code> 会打印带令牌的地址；<br>
或看 <code>~/agent-stack/config/private/secrets.env</code>（旧版 <code>config/stack.env</code>）的 DASH_TOKEN。</div>
</div><script>
var f=document.getElementById("f"),t=document.getElementById("t"),
m=document.getElementById("m"),b=document.getElementById("b");
f.addEventListener("submit",function(e){e.preventDefault();
 b.disabled=true;m.textContent="";t.value=t.value.trim();
 fetch("/api/console/login",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({token:t.value})})
 .then(function(r){return r.json().then(function(j){return{code:r.status,j:j}})})
 .then(function(o){if(o.j&&o.j.ok){location.replace(o.j.redirect||"/console");return}
  b.disabled=false;m.textContent=(o.j&&o.j.why)||(o.code===429?"尝试过于频繁，稍后再试":"登录失败");})
 .catch(function(){b.disabled=false;m.textContent="网络错误";});});
</script></body></html>
"""

# 登录尝试限速（每 IP 10 次/5 分钟；与动作限速同款滑窗，防口令爆破）
_LOGIN_HITS: dict = {}


def _take_rate_limit(hits: dict, ip: str, limit: int) -> bool:
    from collections import deque
    import time

    now = time.time()
    window = hits.setdefault(ip, deque())
    while window and now - window[0] > 300:
        window.popleft()
    if len(window) >= limit:
        return True
    window.append(now)
    return False


def _cockpit_action(payload: dict) -> dict:
    """驾驶舱动作白名单：pause/resume/accept/nh_do/nh_recover。

    全部走既有受控机制（quad_intervention / human_actions /
    acceptance），页面不发明第二条控制路径；未知动作明确拒绝。
    """
    try:
        from agent_stack.store.topic import TopicStore
        act = str(payload.get("action") or "")
        task = str(payload.get("task") or "")
        store = TopicStore()
        if act == "pause":
            from agent_stack.apps import cockpit as CK
            return CK.pause_task(store, task, who="web")
        if act == "resume":
            from agent_stack.apps import cockpit as CK
            return CK.resume_task(store, task, who="web")
        if act == "accept":
            from agent_stack.apps import acceptance as AC
            return AC.accept(store, task, who="web")
        if act == "nh_do":
            from agent_stack.flow import human_actions as HA
            op = str(payload.get("op") or "")
            iid = str(payload.get("id") or "")
            if op == "resolve":
                return HA.resolve(iid, who="web")
            if op == "snooze":
                return HA.snooze(iid, "168h", who="web")
            if op == "retry":
                return HA.retry(iid, who="web")
            return {"ok": False, "why": f"未知待人工动作：{op!r}"}
        if act == "nh_recover":
            from agent_stack.flow import human_actions as HA
            return HA.recover(str(payload.get("id") or ""), who="web")
        return {"ok": False, "why": f"未知驾驶舱动作：{act!r}"}
    except Exception as exc:  # noqa: BLE001  # 用户面边界，why 给人看
        from agent_stack.apps.user_error import UserError
        if isinstance(exc, UserError):
            return {"ok": False, "why": f"{exc.what}；下一步：{exc.next_cmd}"}
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}


class Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_a):  # 静音访问日志
        pass

    def _network_ok(self) -> bool:
        """门一：只服务回环与私有网段（挡公网）。"""
        host = self.client_address[0]
        if host in ("127.0.0.1", "::1", "localhost"):
            return True
        if host.startswith("192.168.") or host.startswith("10."):
            return True
        if host.startswith("172."):
            try:
                second = int(host.split(".")[1])
                return 16 <= second <= 31
            except (ValueError, IndexError):
                return False
        if host.lower().startswith(("fe80:", "fc", "fd")):
            return True
        return False

    def _host_ok(self) -> bool:
        """Host 必须是 localhost 或 IP 字面量（防 DNS rebinding）。

        与 agent-gateway.py 的 _request_guard_ok 同口径、各自独立实现
        （两脚本独立运行，不共享模块）：只看 client IP 挡不住恶意域名
        二次解析到 127.0.0.1——那时 Origin 与 Host 同为攻击者域名，
        _origin_ok 的同源比较会一并通过。无 DASH_TOKEN 时本门是唯一
        防线，所以 GET/POST/登录都必须先过它。解析 Host 头去端口后
        精确判断，不做前缀匹配（127.0.0.1.evil.com 不是 IP）。
        """
        host = (self.headers.get("Host") or "").strip()
        if not host or any(c in host for c in " \t/@\\"):
            return False
        try:
            target = urllib.parse.urlparse("//" + host)
            name = (target.hostname or "").lower()
            _ = target.port  # 端口非法（非数字/越界）在此抛 ValueError
        except ValueError:
            return False
        if name == "localhost":
            return True
        try:
            ipaddress.ip_address(name)
        except ValueError:
            return False
        return True

    def _origin_ok(self) -> bool:
        if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() in (
                "cross-site", "same-site"):
            return False
        origin = (self.headers.get("Origin") or self.headers.get("Referer") or "").strip()
        host = (self.headers.get("Host") or "").strip()
        if not origin:
            return True
        if not host:
            # 带 Origin 却没有 Host：无法核验同源，fail-closed。
            return False
        try:
            source = urllib.parse.urlparse(origin)
            target = urllib.parse.urlparse("//" + host)
            if source.scheme not in ("http", "https") or not source.hostname or not target.hostname:
                return False
            source_port = source.port or (443 if source.scheme == "https" else 80)
            target_port = target.port or (443 if source.scheme == "https" else 80)
            return source.hostname.lower() == target.hostname.lower() and source_port == target_port
        except ValueError:
            return False

    def _cookie(self, name: str) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def _auth_role(self) -> str | None:
        """当前请求角色：会话 cookie（dash_session）或 ?t= 分级令牌。

        未配任何令牌时返回 "approve"（旧口径：私有网段内全权，
        写入口另有 DASH_TOKEN 必配门）。旧 dash_token cookie（值=
        token 本体）不再接受——升级后须重新登录换会话。
        """
        tokens = _configured_role_tokens()
        if not tokens:
            return "approve"
        role = _session_role(self._cookie("dash_session"))
        if role:
            return role
        import hmac
        from urllib.parse import parse_qs, urlparse

        given = (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
        if not given:
            return None
        matched = None
        for cand_role, cand in tokens.items():
            if hmac.compare_digest(given, cand):
                if matched is None or ROLE_RANK[cand_role] > ROLE_RANK[matched]:
                    matched = cand_role
        return matched

    def _token_ok(self) -> bool:
        """门二：配了令牌时必须带对令牌/会话（角色另在写入口判）。"""
        return self._auth_role() is not None

    def _role_at_least(self, need: str) -> bool:
        role = self._auth_role()
        return role is not None and ROLE_RANK[role] >= ROLE_RANK[need]

    def _drain_request_body(self, length: int) -> bool:
        """在总时限内排空至多 MAX_BODY_DRAIN_BYTES；返回是否完整读完。"""
        size = max(0, int(length))
        fully_drainable = size <= MAX_BODY_DRAIN_BYTES
        remaining = min(size, MAX_BODY_DRAIN_BYTES)
        deadline = time.monotonic() + MAX_BODY_DRAIN_SECONDS
        complete = size == 0
        conn = self.connection
        sock = conn if hasattr(conn, "recv") and hasattr(conn, "settimeout") \
            else getattr(conn, "sock", None)
        get_timeout = getattr(sock, "gettimeout", None)
        original_timeout = get_timeout() if callable(get_timeout) else None

        def _read_chunk(limit: int) -> bytes:
            # Socket 的 15s timeout 是单次操作超时，不是 drain 总时限。
            # 真实 BaseHTTPRequestHandler.connection 就是 socket；测试/包装
            # 对象才可能放在 .sock。select 等待可读，读取 timeout 也不得
            # 超过剩余 deadline，避免一次 read 又等满 15 秒。
            left = deadline - time.monotonic()
            if left <= 0:
                return b""
            if sock is not None:
                import select
                readable, _, _ = select.select([sock], [], [], min(0.1, left))
                if not readable:
                    return b""
                try:
                    sock.settimeout(max(0.01, left))
                except OSError:  # noqa: swallow（无法改 timeout 时仍尝试有界 select，读完即关闭）
                    pass
            return self.rfile.read1(limit) if hasattr(self.rfile, "read1") \
                else self.rfile.read(limit)

        try:
            while remaining > 0 and time.monotonic() < deadline:
                chunk = _read_chunk(min(16 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            complete = remaining == 0
        except (OSError, ValueError):  # noqa: swallow（客户端已断开，调用方仍尽力返回拒绝响应）
            complete = False
        finally:
            if original_timeout is not None:
                try:
                    sock.settimeout(original_timeout)
                except OSError:  # noqa: swallow（连接已失效时无需恢复超时；本次拒绝后会关闭或由 handler 回收）
                    pass
        return fully_drainable and complete and remaining == 0

    def _reject_body(self, code: int, body: bytes, length: int,
                     *, force_close: bool = False) -> bool:
        """拒绝 POST 前先有界排空；未读完整则 close，避免 RST 冲掉响应。"""
        complete = self._drain_request_body(length)
        if not complete or force_close:
            self.close_connection = True
        extra = [("Connection", "close")] if not complete or force_close else []
        try:
            self._send(code, body, "text/plain; charset=utf-8", extra)
        except (ConnectionResetError, BrokenPipeError):  # noqa: swallow（客户端已断开，拒绝正文无法送达；连接将关闭，不影响其他请求）
            self.close_connection = True
        return complete

    def _reject_body_too_large(self, length: int) -> None:
        """有界排空后回 413；超大请求即使读完也不复用请求体连接。"""
        self._reject_body(413, b"request body too large", length,
                          force_close=True)

    def _handle_login(self) -> None:
        """v6.5.4 登录入口：私有网段内、无需已有令牌。

        限速 10 次/5 分钟/IP（防口令爆破）；hmac 常数时间比较；成功种与
        服务端会话 cookie dash_session（随机 id 非 token 本体，30 天）。
        """
        import hmac

        ip = self.client_address[0]
        if _take_rate_limit(_LOGIN_HITS, ip, 10):
            self._send(429, json.dumps({"ok": False, "why": "尝试过于频繁，5 分钟后重试"},
                                       ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", [("Retry-After", "300")])
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if not self._origin_ok():
            self._reject_body(403, b"forbidden: cross-origin", n)
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":
            self._reject_body(415, b"expected application/json", n)
            return
        if n <= 0:
            self._send(400, b"bad content length", "text/plain")
            return
        if n > MAX_BODY_BYTES:
            self._reject_body_too_large(n)
            return
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（半截 JSON 就当坏请求）
            self._send(400, b"malformed json", "text/plain")
            return
        if not isinstance(payload, dict):
            self._send(400, b"expected json object", "text/plain")
            return
        given = str(payload.get("token") or "")
        if not _any_token_configured():
            self._send(403, b"forbidden: login requires DASH_TOKEN", "text/plain")
            return
        role = None
        for cand_role, cand in _configured_role_tokens().items():
            if given and hmac.compare_digest(given, cand):
                if role is None or ROLE_RANK[cand_role] > ROLE_RANK[role]:
                    role = cand_role
        if role is None:
            self._send(422, json.dumps({"ok": False, "why": "口令不对"},
                                       ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        self._send(200, json.dumps({"ok": True, "redirect": "/console"},
                                   ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8",
                   [("Set-Cookie", f"dash_session={_new_session(role)}; Path=/; HttpOnly; "
                                   f"SameSite=Strict; Max-Age=2592000")])

    def _client_ok(self) -> bool:
        """谁能看这个看板：Host 白名单 + 私有网段 + 令牌三道门。"""
        return self._host_ok() and self._network_ok() and self._token_ok()

    def _send(self, code: int, body: bytes, ctype: str, extra: list[tuple[str, str]] | None = None) -> None:
        headers = list(extra or [])
        if ctype.startswith("text/html"):
            headers.extend([
                ("Content-Security-Policy", HTML_CSP),
                ("X-Content-Type-Options", "nosniff"),
                ("X-Frame-Options", "DENY"),
                ("Referrer-Policy", "no-referrer"),
            ])
        conditional = (code == 200 and self.command == "GET"
                       and (ctype.startswith("application/json")
                            or ctype.startswith("text/plain; version=0.0.4"))
                       and not any(k.lower() == "etag" for k, _ in headers))
        if conditional:
            etag = '"' + hashlib.sha1(body).hexdigest() + '"'
            headers.extend([("ETag", etag), ("Cache-Control", "no-cache")])
            inm = [x.strip() for x in (self.headers.get("If-None-Match") or "").split(",")
                   if x.strip()]
            if "*" in inm or etag in inm or f"W/{etag}" in inm:
                code, body = 304, b""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if code != 304:
            self.send_header("Content-Length", str(len(body)))
        if not any(k.lower() == "cache-control" for k, _ in headers):
            headers.append(("Cache-Control", "no-store"))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if code != 304:
            self.wfile.write(body)

    def _send_static(self, path: Path, ctype: str, cache: str) -> None:
        if path.is_symlink() or not path.is_file():
            self._send(404, b"asset not found", "text/plain")
            return
        try:
            body = path.read_bytes()
        except OSError:
            self._send(404, b"asset not found", "text/plain")
            return
        etag = '"' + hashlib.sha1(body).hexdigest() + '"'
        headers = [("ETag", etag), ("Cache-Control", cache)]
        inm = [x.strip() for x in (self.headers.get("If-None-Match") or "").split(",") if x.strip()]
        if "*" in inm or etag in inm or f"W/{etag}" in inm:
            self._send(304, b"", ctype, headers)
        else:
            self._send(200, body, ctype, headers)

    def _api_key(self, page: str) -> str:
        query = sorted((k, v) for k, v in urllib.parse.parse_qsl(
            urllib.parse.urlparse(self.path).query, keep_blank_values=True) if k != "t")
        return page + ("?" + urllib.parse.urlencode(query) if query else "")

    def _api_body(self, page: str, producer) -> bytes:
        return cached("api:" + self._api_key(page), 2.0, producer)

    def _server_error(self, exc: Exception) -> None:
        print(f"dashboard request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        body = json.dumps({"ok": False, "why": "internal server error"},
                          ensure_ascii=False).encode("utf-8")
        try:
            self._send(500, body, "application/json; charset=utf-8")
        except (ConnectionResetError, BrokenPipeError):  # noqa: swallow（客户端已断连，无法再发送 500）
            pass

    def do_GET(self) -> None:  # noqa: N802
        # 客户端断连不是错误；其余异常转 500，避免直接断连或无限占线程。
        try:
            self._get()
        except (ConnectionResetError, BrokenPipeError):  # noqa: swallow（浏览器换页或截图进程断开：这页 HTML 没人要了，不是渲染逻辑坏了）
            pass
        except Exception as exc:  # noqa: BLE001
            self._server_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        # 动作与限额共用 LAN、令牌、同源、JSON 与限速门。
        try:
            self._post()
        except (ConnectionResetError, BrokenPipeError):  # noqa: swallow（回执写不到已断开的客户端；限额改动在断开前已落盘，不需要重做）
            pass
        except Exception as exc:  # noqa: BLE001
            self._server_error(exc)

    def _post(self) -> None:
        if not self._host_ok():
            self._send(403, b"forbidden: Host must be localhost or an IP literal",
                       "text/plain")
            return
        if not self._network_ok():
            self._send(403, b"forbidden: LAN only", "text/plain")
            return
        if self.path.split("?")[0] == "/api/console/login":
            self._handle_login()
            return
        if self.path.split("?")[0] == "/api/console/logout":
            _drop_session(self._cookie("dash_session"))
            self._send(200, b'{"ok": true}', "application/json",
                       [("Set-Cookie", "dash_session=; Path=/; HttpOnly; "
                         "SameSite=Strict; Max-Age=0")])
            return
        if not self._client_ok():
            self._send(403, b"forbidden: LAN only + token required", "text/plain")
            return
        if not _any_token_configured():
            self._send(403, b"forbidden: writing requires a dashboard token", "text/plain")
            return
        if not self._role_at_least("operate"):
            self._send(403, b"forbidden: read role cannot write", "text/plain")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if not self._origin_ok():
            # 已通过令牌校验的浏览器跨域 POST：请求体通常已经发出。先排空
            # 再回 403，否则 Windows 可能因未读数据 RST，客户端只看到断连。
            self._reject_body(403, b"forbidden: cross-origin write", n)
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":
            self._reject_body(415, b"expected application/json", n)
            return
        if n <= 0:
            self._send(400, b"bad content length", "text/plain")
            return
        if n > MAX_BODY_BYTES:
            self._reject_body_too_large(n)
            return
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（半截 JSON 就当坏请求）
            self._send(400, b"malformed json", "text/plain")
            return
        if not isinstance(payload, dict):
            self._send(400, b"expected json object", "text/plain")
            return
        # 控制台的写入口和限额面板共用同一套门与限速。
        if _take_rate_limit(_ACTION_HITS, self.client_address[0], 30):
            self._send(429, json.dumps(
                {"ok": False, "why": "操作过于频繁，5 分钟后重试"},
                ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8", [("Retry-After", "300")])
            return
        if self.path.split("?")[0] == "/api/console/cockpit_action":
            # 驾驶舱写入口：与 CLI 人话动词同源（apps.cockpit/acceptance），
            # 同一套 LAN/令牌/同源/限速门，只收白名单动作。
            res = _cockpit_action(payload)
            body = json.dumps(res, ensure_ascii=False).encode()
            invalidate_cached("api:")
            self._send(200 if res.get("ok") else 422, body,
                       "application/json; charset=utf-8")
            return
        if self.path.split("?")[0] == "/api/console/action":
            if str(payload.get("action") or "") in APPROVE_ACTIONS \
                    and not self._role_at_least("approve"):
                self._send(403, b"forbidden: approve role required",
                           "text/plain")
                return
            try:
                res = CONSOLE.action(payload, who="web")
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
            body = json.dumps(res, ensure_ascii=False).encode()
            invalidate_cached("api:")
            self._send(200 if res.get("ok") else 422, body,
                       "application/json; charset=utf-8")
            return
        try:
            from agent_stack import limits as L
            if payload.get("preset"):
                res = L.apply_preset(str(payload["preset"]), who="web")
            elif "value" in payload and payload.get("path"):
                res = L.set_value(str(payload["path"]), payload["value"], who="web")
            else:
                self._send(400, b'need {"path":..,"value":..} or {"preset":".."}',
                           "text/plain")
                return
            # 深度类旋钮（max_turns 等）光写 limits.json 没用——真正跑会话的是
            # Hermes，它读自己的 config.yaml。不这一步，网页上的滑块就是装饰品。
            if res.get("ok") and (payload.get("preset")
                                  or str(payload.get("path", "")).startswith("turns.")):
                res["hermes"] = L.apply_turns()
            body = json.dumps(res, ensure_ascii=False).encode()
            invalidate_cached("api:")
            self._send(200, body, "application/json; charset=utf-8")
        except (ValueError, KeyError) as exc:
            self._send(422, json.dumps({"ok": False,
                                        "error": str(exc)}, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        except Exception as exc:  # noqa: BLE001
            self._send(500, json.dumps({"ok": False,
                                        "error": f"{type(exc).__name__}: {exc}"},
                                       ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")

    def _redirect_page(self, dest: str, query: list, *,
                       set_cookie: bool) -> None:
        """302 到规范页面路由：保留深链查询键；种 cookie 时摘掉 t。"""
        q = [(k, v) for k, v in query if k != "t"] if set_cookie else query
        if q:
            dest += "?" + urllib.parse.urlencode(q)
        extra = [("Location", dest)]
        if set_cookie:
            extra.append(("Set-Cookie",
                          f"dash_session={_new_session(self._auth_role() or 'read')}; "
                          "Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"))
        self._send(302, b"", "text/plain", extra)

    def _get(self) -> None:
        if not self._host_ok():
            self._send(403, b"forbidden: Host must be localhost or an IP literal",
                       "text/plain")
            return
        if not self._network_ok():
            self._send(403, b"forbidden: only loopback / private networks", "text/plain")
            return
        page = self.path.split("?")[0]
        query = urllib.parse.parse_qsl(
            urllib.parse.urlparse(self.path).query, keep_blank_values=True)
        # 不能拿 `"t=" in self.path` 当判断：`project=` 的末尾正好是 `t=`，
        # 带 project 的深链会被误判成令牌请求。按查询键名精确判断。
        has_token_param = any(k == "t" for k, _ in query)
        # 旧路径 → 规范路由（LEGACY_REDIRECTS）：重定向本身不吐数据，
        # 鉴权在落点页面再判；带对令牌时顺手种 cookie 并摘掉 t，
        # 否则查询串原样保留（含 demo/tab/topic 等深链键）。
        if page in LEGACY_REDIRECTS:
            self._redirect_page(LEGACY_REDIRECTS[page], query,
                                set_cookie=_any_token_configured()
                                and self._token_ok())
            return
        if _any_token_configured() and not self._token_ok():
            # v6.5.4：HTML 页面给出**可用的入口**而不是光秃秃的 401——
            # 其他设备打开网址直接输口令即可进入（登录页自校验+种 cookie，
            # 限速 10 次/5 分钟/IP，常数时间比较）。API 路径保持 401 明文，
            # 采集器/脚本按协议拿令牌。
            if page in PAGE_ROUTES:
                self._send(200, LOGIN_PAGE_HTML.encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            self._send(401, "unauthorized：需要令牌"
                           "（POST /api/console/login 或 ?t=）".encode(),
                       "text/plain; charset=utf-8")
            return
        # 首次用 ?t= 打开规范页面：种 cookie 并跳回同一页（摘 t、留深链键），
        # 之后 URL 里不用带令牌。只对 HTML 页面做——API 带 ?t= 直接返回数据，
        # 否则 `curl /api/state?t=xxx` 会拿到 302 而不是 JSON。
        if _any_token_configured() and has_token_param and page in PAGE_ROUTES:
            self._redirect_page(page, query, set_cookie=True)
            return
        if page == "/api/limits":
            body = json.dumps(_limits_payload(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/obs":
            # Lancer 风格观测台（v2 分支移植）。ETag 让 3 秒一次轮询在没变化时
            # 只回 304、不带 body——不这么做，一页几十个 job 的 JSON 每 3 秒重传一遍。
            etag = OBS.obs_etag()
            inm = (self.headers.get("If-None-Match") or "").strip()
            if etag and inm and (inm == etag or inm == f"W/{etag}"):
                self._send(304, b"", "application/json; charset=utf-8",
                           [("ETag", etag)])
                return
            body = json.dumps(OBS.obs_snapshot(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8",
                       [("ETag", etag)] if etag else None)
        elif page in PAGE_ROUTES:
            # 唯一入口 /console + 子视图 /flow、/obs（见 PAGE_ROUTES）。
            # 用 page（已剥查询串）判断：?tab=/?demo= 深链也必须命中。
            self._send_static(DASH_DIR / PAGE_ROUTES[page],
                              "text/html; charset=utf-8", HTML_CACHE)
        elif page in STATIC_ROUTES:
            # 控制台 css/js、vendored UI、PWA 资产：白名单精确路由
            # （见 STATIC_ROUTES），鉴权与页面/API 同一道门。
            rel, ctype = STATIC_ROUTES[page]
            self._send_static(DASH_DIR / rel, ctype, ASSET_CACHE)
        elif page == "/api/console/pulse":
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.pulse(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/overview":
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.overview(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/agents":
            # 执行者视图：本机 CLI agent 注册表 + 路由 + 沙箱策略（只读）。
            # ?probe=1 才逐个跑 --version（每个有界 2s）；默认不起子进程。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            probe = str((q.get("probe") or [""])[0]).strip().lower() in (
                "1", "true", "yes", "on")
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.agents_overview(probe=probe),
                ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/cockpit":
            # 任务驾驶舱：与 CLI `flow.py cockpit` 同一份人读投影
            # （apps/cockpit TaskCockpit v1），前端只渲染不算状态。
            from agent_stack.apps import cockpit as _CK
            body = self._api_body(page, lambda: json.dumps(
                _CK.snapshot(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/tasks_topology":
            # 每个 任务（epic/topic）一张拓扑：立项→分解→工作流全长在同一张图里，
            # 状态全部来自账本。拓扑 tab 每 5s 拉一次；读不到保持上一帧。
            from agent_stack.store.topic import TopicStore as _TS
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.tasks_topology(_TS()), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/metrics":
            # Prometheus 文本指标（v6.2 企业级）。跟其他 /api 一样走
            # _client_ok（LAN + 令牌）——不为采集器另开一条更宽松的路。
            # 采集端：`curl 'http://<host>:9200/api/metrics?t=<DASH_TOKEN>'`，
            # 或先 GET /?t= 种下的 cookie。
            self._send(200, self._api_body(page, lambda: CONSOLE.metrics().encode()),
                       "text/plain; version=0.0.4; charset=utf-8")
        elif page == "/api/console/topics":
            body = self._api_body(page, lambda: json.dumps(
                {"topics": CONSOLE.topics()}, ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/topic":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.topic_detail(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/deliveries":
            # 交付物页：全部已交付项目的一览（扫 manifest，不依赖索引新不新）。
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.deliveries(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/delivery":
            # 一个项目的交付包：说明/报告/文件清单（~/deliverables/<topic>/）。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.delivery(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/delivery_file":
            # 交付包内的文件：文本/图片内联，其余一律附件。路径越界由
            # 数据层（deliverables.resolve_file）拦，不在这里另写一套。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            rel = (q.get("path") or [""])[0]
            download = (q.get("download") or ["0"])[0].lower() in ("1", "true", "yes", "on")
            from agent_stack.store.topic import TopicStore
            res = CONSOLE.delivery_file(TopicStore(), name, rel)
            if not res.get("ok"):
                self._send(404, str(res.get("why") or "not found").encode(),
                           "text/plain; charset=utf-8")
            else:
                extra = [("X-Content-Type-Options", "nosniff"),
                         ("Content-Security-Policy", "sandbox")]
                if download or str(res.get("ctype", "")).startswith(
                        "application/octet-stream"):
                    fn = urllib.parse.quote(str(res.get("name") or "download"))
                    extra.append(("Content-Disposition",
                                  f"attachment; filename*=UTF-8''{fn}"))
                self._send(200, res["bytes"], res["ctype"], extra)
        elif page == "/api/console/events":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            topic = (q.get("topic") or [""])[0]
            try:
                lim = max(1, min(500, int((q.get("limit") or ["120"])[0])))
            except ValueError:
                lim = 120
            from agent_stack.store.topic import TopicStore
            body = self._api_body(page, lambda: json.dumps(
                {"events": CONSOLE.events(TopicStore(), topic, limit=lim)},
                ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/architecture":
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.architecture(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/graph":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.topic_graph(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/topology":
            # 同一路由两种口径：带 name = 单个 topic 的回放拓扑；不带 = 系统图（全局流水线）。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.topology(), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
            elif not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.topic_topology(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/diagnostics":
            # 全系统体检：检查项 + 证据 + 每主题审计。比普通 api 贵（要扫
            # 账本/转录/交付包），单独给 6 秒缓存；动作后 invalidate("api:")
            # 会连它一起清掉。
            body = cached("api:" + page, 6.0, lambda: json.dumps(
                CONSOLE.diagnostics(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/trace":
            # 深度追踪：一条主题的全部账本按时间合并（topic/unit/session/
            # intervention/transcript/delivery）。用于"最后一个事件是什么、
            # 谁写的、后面为什么没动"的定点排查。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            try:
                lim = max(1, min(4000, int((q.get("limit") or ["1200"])[0])))
            except ValueError:
                lim = 1200
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.topic_trace(TopicStore(), name, limit=lim),
                    ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/swarm":
            # swarm 面只读投影：拓扑/gate/tool-approval/面板分歧/
            # 触发源/A2A 委派/guardrail 命中（数据层在
            # apps/swarm_views.py，HTML 在 console.html #p-swarm、
            # 渲染在 console.js renderSwarm，只读）。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            body = self._api_body(page, lambda: json.dumps(
                SWARM.swarm_overview(TopicStore(), name),
                ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/runtime":
            # 系统架构 / 运行逻辑页：真实链路、活状态、预算与队列。
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.runtime(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/project_tree":
            # 项目树：一个 topic 的真实树 + 可点击节点/边上的会话键。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.project_tree(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/quad_unit":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            unit_id = (q.get("unit_id") or [""])[0]
            from agent_stack.store.topic import TopicStore
            store = TopicStore()
            if not name or not unit_id or not store.exists(name):
                self._send(404, b'{"ok":false,"why":"topic or unit not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.quad_unit_detail(store, name, unit_id), ensure_ascii=False).encode())
                self._send(200 if json.loads(body).get("ok") else 404, body,
                           "application/json; charset=utf-8")
        elif page == "/api/console/blackboard":
            # 黑板/契约库只读观测（B1 起才有内容；未启用也返回 200，
            # 前端按 enabled=false 收起卡片——看一眼不是错误）。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.blackboard_state(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/timeline":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            from agent_stack.store.topic import TopicStore
            if not name or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(
                    CONSOLE.topic_timeline(TopicStore(), name), ensure_ascii=False).encode())
                self._send(200, body, "application/json; charset=utf-8")
        elif page == "/api/console/session":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("topic") or [""])[0]
            key = (q.get("key") or [""])[0]
            try:
                seq = int((q.get("seq") or ["-1"])[0])
            except ValueError:
                seq = -1
            try:
                lim = max(1, min(2000, int((q.get("limit") or ["80"])[0])))
            except ValueError:
                lim = 80
            try:
                offset = max(0, min(200000, int((q.get("offset") or ["0"])[0])))
            except ValueError:
                offset = 0
            full = (q.get("full") or ["0"])[0].lower() in ("1", "true", "yes", "on")
            from agent_stack.store.topic import TopicStore
            if not name or not key or not TopicStore().exists(name):
                self._send(404, b'{"ok":false,"why":"topic not found"}',
                           "application/json; charset=utf-8")
            else:
                body = self._api_body(page, lambda: json.dumps(CONSOLE.session_messages(
                    TopicStore(), name, key, seq=seq, limit=lim, full=full,
                    offset=offset), ensure_ascii=False).encode())
                self._send(200 if body and json.loads(body).get("ok") else 404,
                           body, "application/json; charset=utf-8")
        elif page == "/api/console/settings":
            body = self._api_body(page, lambda: json.dumps(
                CONSOLE.settings(), ensure_ascii=False).encode())
            self._send(200, body, "application/json; charset=utf-8")
        elif self.path.startswith("/api/activity"):
            # "哪个 agent 干了什么、内容是什么"——会话库 messages 表里的原始动作。
            # 逻辑在 agent_stack.apps.activity（同一份数据也给 CLI 和 Telegram 用）。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                lim = max(1, min(400, int((q.get("limit") or ["60"])[0])))
                mins = max(1, min(7 * 24 * 60, int((q.get("minutes") or ["180"])[0])))
            except (TypeError, ValueError):  # noqa: swallow（参数坏了就用默认值）
                lim, mins = 60, 180
            body = json.dumps({"now": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "current": ACTIVITY.current(),
                               "events": ACTIVITY.feed(limit=lim, minutes=mins)},
                              ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif self.path.startswith("/api/flow"):
            body = json.dumps(flow_snapshot(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif self.path.startswith("/api/state"):
            body = json.dumps(snapshot(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            body = b"dashboard busy; retry shortly\n"
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode()
                    + b"Retry-After: 1\r\nConnection: close\r\n\r\n" + body)
            except OSError:  # noqa: swallow（客户端已断连，503 重试提示无法送达）
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _is_loopback_bind(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # 无法确认只解析到回环的主机名按非回环处理，避免无意中暴露面板。
        return False


def _register_otel_export_hook() -> bool:
    """OTel 可选导出：仅 endpoint 显式配置时注册关闭 hook（与
    scripts/flow.py 同口径，默认零变化）。console 关单走
    delivery_dispatch.finalize_topic，hook 注册在本进程才会在
    dashboard 关单时导出。注册失败只警告，不挡看板启动。"""
    if not os.environ.get("AGENT_STACK_OTEL_ENDPOINT", "").strip() \
            and not os.environ.get(
                "AGENT_STACK_OTEL_METRICS_ENDPOINT", "").strip():
        return False
    try:
        from agent_stack.apps import otel_pipeline as _OTEL
        return bool(_OTEL.register_export_hook())
    except Exception as exc:  # noqa: BLE001（观测接线失败不挡主流程）
        print(f"! OTel 导出 hook 注册失败：{exc}", file=sys.stderr)
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9200)
    # None 用于区分“未显式传参”和显式 --bind；环境变量也只在此时生效。
    ap.add_argument("--bind", default=None,
                    help="监听地址；优先于 AGENT_DASHBOARD_BIND，默认 127.0.0.1")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--obs", action="store_true",
                    help="配合 --once：打印观测台快照（调试 /api/obs 用）")
    args = ap.parse_args()

    if args.once:
        data = obs_snapshot() if args.obs else snapshot()
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    bind = args.bind
    if bind is None:
        bind = os.environ.get("AGENT_DASHBOARD_BIND", "").strip() or "127.0.0.1"

    if not _is_loopback_bind(bind) and not _any_token_configured():
        print(
            "agent-dashboard: 拒绝在未设置 DASH_TOKEN 时监听非回环地址 "
            f"{bind!r}；请在 config/private/secrets.env（或 config/stack.env）或 AGENT_DASH_TOKEN 中设置令牌，"
            "或使用 --bind 127.0.0.1。",
            file=sys.stderr,
        )
        return 2

    _register_otel_export_hook()
    srv = DashboardHTTPServer((bind, args.port), Handler)
    print(f"agent dashboard → http://{bind}:{args.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:  # noqa: swallow（Ctrl-C 收尾：HTTP 服务正常退出，不该甩 traceback）
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
