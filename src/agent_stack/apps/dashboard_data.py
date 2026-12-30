"""Dashboard read-only data collectors and request cache.

This module was extracted from ``scripts/agent-dashboard.py`` to reduce the
entry-point file's size.  The host script remains the compatibility surface:
all public names are re-exported there, and test patches applied to the loaded
dashboard module are observed through the delayed ``_G`` globals proxy.

The module intentionally has no ``agent_stack.apps.swarm`` dependency; swarm
projection stays in the dashboard entry point.
"""
from __future__ import annotations

import threading
from concurrent.futures import Future


class _DashboardGlobals:
    """Delayed lookup into the importlib-loaded dashboard script module."""

    __slots__ = ("_module",)

    def __init__(self) -> None:
        object.__setattr__(self, "_module", None)

    def bind(self, module) -> None:
        object.__setattr__(self, "_module", module)

    def __getattr__(self, name: str):
        if name == "_module":
            raise AttributeError(name)
        host = object.__getattribute__(self, "_module")
        if host is None:
            raise RuntimeError("dashboard_data globals are not bound")
        if isinstance(host, dict):
            try:
                return host[name]
            except KeyError as exc:
                raise AttributeError(name) from exc
        return getattr(host, name)

    def __setattr__(self, name: str, value) -> None:
        if name == "_module":
            object.__setattr__(self, name, value)
            return
        host = object.__getattribute__(self, "_module")
        if host is None:
            raise RuntimeError("dashboard_data globals are not bound")
        if isinstance(host, dict):
            host[name] = value
        else:
            setattr(host, name, value)


_G = _DashboardGlobals()


def bind_globals(module) -> None:
    """Bind the loaded dashboard script module for dynamic global lookup."""
    _G.bind(module)


def sh(cmd: list[str], timeout: int = 5) -> str:
    """走 ExecPort（唯一执行实现）：超时杀整组、编码容错只写一遍。"""
    return _G.PEXEC.run(cmd, timeout=timeout).out


# ── 带 TTL 的缓存 ─────────────────────────────────────────────
# 看板每 3 秒刷一次，但网关探测最坏要 4 秒/个、SQLite 也没必要每次都读。
# 缓存住这几项，既不拖慢刷新，也不会在网关挂掉时把请求堆起来。
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_INFLIGHT: dict[str, Future] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_GENERATION = 0


def cached(key: str, ttl: float, fn):
    now = _G.time.time()
    with _G._CACHE_LOCK:
        hit = _G._CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        future = _G._CACHE_INFLIGHT.get(key)
        owner = future is None
        if owner:
            future = _G.Future()
            _G._CACHE_INFLIGHT[key] = future
        generation = _G._CACHE_GENERATION
    if not owner:
        return future.result(timeout=60)
    try:
        val = fn()
    except BaseException as exc:
        with _G._CACHE_LOCK:
            if _G._CACHE_INFLIGHT.get(key) is future:
                _G._CACHE_INFLIGHT.pop(key, None)
        future.set_exception(exc)
        raise
    with _G._CACHE_LOCK:
        if generation == _G._CACHE_GENERATION:
            _G._CACHE[key] = (_G.time.time(), val)
        if _G._CACHE_INFLIGHT.get(key) is future:
            _G._CACHE_INFLIGHT.pop(key, None)
    future.set_result(val)
    return val


def invalidate_cached(prefix: str) -> None:
    with _G._CACHE_LOCK:
        _G._CACHE_GENERATION += 1
        for key in [k for k in _G._CACHE if k.startswith(prefix)]:
            _G._CACHE.pop(key, None)


def read_json(p: _G.Path) -> dict:
    try:
        return _G.json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（看板JSON读坏按空对象渲染，缺失字段在页面上显形）
        return {}


def _read_json_checked(p: _G.Path) -> tuple[dict, str]:
    try:
        data = _G.json.loads(p.read_text(encoding="utf-8"))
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
    raw = _G.sh(["ps", "-eo", "etimes=,args="])
    for line in raw.splitlines():
        line = line.strip()
        if "hermes" not in line or " -z " not in line:
            continue
        if "agent-dashboard" in line or "grep" in line:
            continue
        m = _G.RE_HERMES.search(line)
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
    if not _G.QUEUE.is_dir():
        return []
    return sorted(
        d.name for d in _G.QUEUE.iterdir()
        if d.is_dir() and not d.name.startswith("_")
    )


def _scan_messages(max_files: int = 800) -> list[dict]:
    """扫队列，按文件 mtime 倒序只解析最新的 max_files 个。

    旧版是"把所有 json 全解析一遍再排序截断"——队列攒到几千条时，
    每次刷新要解析上万次，而且是**一次快照解析两遍**（agent_summary
    和 messages 各扫一次）。现在先 stat 排序、只读需要的部分，并缓存。
    """
    items: list[tuple[float, _G.Path, str]] = []
    if not _G.QUEUE.is_dir():
        return []
    for agent_dir in _G.QUEUE.iterdir():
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
        d = _G.read_json(f)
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
    return _G.cached("msgs", 2, _G._scan_messages)[:limit]


def agent_summary() -> list[dict]:
    names = set(_G.agent_names())
    msgs = _G.messages(600)
    # ps 是这里最贵的一步（每 3 秒一次没必要），缓存 2 秒
    run = {r["profile"]: r for r in _G.cached("ps", 2, _G.running_agents)}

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
        d = _G.TASKS / st
        counts[st] = len(list(d.glob("*.json"))) if d.is_dir() else 0
    recent = []
    d = _G.TASKS / "completed"
    if d.is_dir():
        files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]
        for f in files:
            t = _G.read_json(f)
            recent.append({
                "id": t.get("task_id", f.stem),
                "name": t.get("name", "")[:80],
                "type": t.get("task_type", ""),
                "mtime": _G.datetime.fromtimestamp(f.stat().st_mtime).strftime("%H:%M:%S"),
            })
    return {"counts": counts, "recent": recent}


# ── 投递日志（最近若干行）────────────────────────────────────
def bridge_tail(n: int = 40) -> list[str]:
    if not _G.BRIDGE_LOG.exists():
        return []
    try:
        lines = _G.BRIDGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:]
    except Exception:  # noqa: BLE001  # noqa: swallow（桥日志尾部读不到返回空列表，看板其余区块照常）
        return []


# ── 服务与资源 ────────────────────────────────────────────────
def services() -> list[dict]:
    """服务状态。用户级和系统级分开查（xrdp 属于系统级）。

    S3b 迁移后查询统一走 obs_snapshot.query_states → agent_stack.ops.services；
    查不到（后端/总线不可用、系统级 scope 待 S3a 支持）返回 ``unknown``，
    不再把缺省态伪装成 ``inactive``。

    批量查询用 obs_snapshot.query_states（唯一出处，2026-11-15 收编——
    这里那份逐字重复的 `_query_states` 已删）。走 `OBS.` 属性查找而不是
    本地别名：test-obs 的桩打在 OBS 模块上，别把桩路断掉。
    """
    states = {
        **_G.OBS.query_states(_G.SERVICES, user_scope=True),
        **_G.OBS.query_states(_G.SYSTEM_SERVICES, user_scope=False),
    }
    return [
        {"name": n, "state": states.get(n, "unknown")}
        for n in [*_G.SERVICES, *_G.SYSTEM_SERVICES]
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
        temp = round(int(_G.Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000, 1)
    except Exception:  # noqa: BLE001  # noqa: swallow（无温度传感器时保留 unknown）
        temp = None
    la = _G.PPROC.loadavg()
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
    db = _G.HOME / "free-llm-stack" / "flm-data" / "freeapi.db"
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
    except Exception:  # noqa: BLE001  # noqa: swallow（api_keys表读不到返回空清单，看板不编造密钥状态）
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
                        parsed = _G.json.loads(body)
                        if not isinstance(parsed, (dict, list)):
                            raise ValueError("expected json object or array")
                    except Exception as exc:  # noqa: BLE001
                        return False, f"invalid-json: {type(exc).__name__}"
                return True, body
        except Exception as exc:  # noqa: BLE001
            return False, type(exc).__name__

    def count_models(body: str) -> int | None:
        try:
            d = _G.json.loads(body)
            if isinstance(d, list):
                return len(d)
            data = d.get("data") or d.get("models") or []
            return len(data) if isinstance(data, list) else None
        except Exception:  # noqa: BLE001  # noqa: swallow（模型列表响应解析不了记None，计数处显示未知而非0）
            return None

    out = []

    # magpie：模型管理层
    magpie_key = _G._magpie_key()
    ok, body = probe(
        "http://127.0.0.1:3425/v1/models",
        {"Authorization": "Bearer " + magpie_key} if magpie_key else {},
        expect_json=True,
    )
    n = count_models(body) if ok else None
    out.append({"name": "magpie", "port": 3425, "role": "模型管理 / 网关",
                "up": ok, "models": n})

    # FreeLLMAPI：路由与故障转移（/v1/models 需要鉴权）
    gateway_key = _G._stack_env("GATEWAY_KEY")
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
        return _G.STACKCONF.secret(key)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到密钥分区返回空串，调用方按"没配"处理）
        return ""


def _magpie_key() -> str:
    """magpie 网关密钥（未配置时返回空串，由部署环境自行提供）。"""
    return _G._stack_env("MAGPIE_KEY")


def rsi_state() -> dict:
    s, state_error = _G._read_json_checked(_G.RSI_STATE)
    c, counter_error = _G._read_json_checked(_G.RSI_COUNTER)
    now = _G.time.time()
    errors = [x for x in (state_error, counter_error) if x]
    return {
        "ticks": s.get("ticks") if not state_error else None,
        "goal_index": s.get("goal_index") if not state_error else None,
        "review_ago_min": int((now - s["last_review"]) / 60) if s.get("last_review") else None,
        "plan_ago_min": int((now - s["last_plan"]) / 60) if s.get("last_plan") else None,
        "counter": c.get("n") if not counter_error else None,
        # 与 agent-bridge.py 的默认值保持一致：触发在那边，这里只是显示。
        # 两边默认值不同会让看板显示 3、实际 10 才触发。
        "threshold": int(_G.os.environ.get("RSI_REVIEW_EVERY_N", "10")),
        "error": "; ".join(errors),
    }


def life_state() -> dict:
    """自主循环的状态：轮次、上次落地、最近一次审计结论。

    "数字生命"如果只能从日志里看出来，就等于看不见。放在看板上，
    每轮跑没跑、结论是 pass 还是 reject，一眼能看到。
    """
    st = _G.read_json(_G.HOME / "life" / "state.json")
    arch = sorted((_G.HOME / "life" / "archive").glob("*.jsonl"))
    last: dict = {}
    if arch:
        lines = arch[-1].read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if lines:
            try:
                last = _G.json.loads(lines[-1])
            except Exception:  # noqa: BLE001  # noqa: swallow（归档末行解析不了按无上一轮处理，周期计数仍展示）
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


def _profile_dbs() -> list[tuple[str, _G.Path]]:
    out = [("default", _G.HOME / ".hermes" / "state.db")]
    pdir = _G.HOME / ".hermes" / "profiles"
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
    for prof, db in _G._profile_dbs():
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
                     "elapsed": int(_G.time.time() - (row[6] or _G.time.time()))}
    return out


def _flow_normalize_messages() -> list[dict]:
    # 广播目录在队列里叫 _broadcast，直接当节点名会冒出一个"_broadcast"，
    # 既不是 agent 也不好读。统一映射成 broadcast 节点。
    msgs = []
    for m in _G.messages(200):
        m = dict(m)
        if str(m.get("to", "")).startswith("_"):
            m["to"] = "broadcast"
        if str(m.get("from", "")).startswith("_"):
            m["from"] = "broadcast"
        msgs.append(m)
    return msgs


def _flow_names(summ: dict, sess: dict, msgs: list[dict]) -> set[str]:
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
    for _u in _G.EN.LOOP_UNITS:
        # 走统一服务层；未知/不可用按"未确认运行"处理（与旧 is-active != active
        # 一致：不把查不到当成 active 画进流程图）。
        try:
            from agent_stack.ops import services
            is_up = services.is_active(_u)
        except Exception:  # noqa: BLE001  # noqa: swallow（服务层不可用：不进节点集合）
            is_up = False
        if is_up:
            names.add(_G.EN.persona_for(_u))
    names.discard("")
    return names


def _flow_edge_hot(ts: object, now: float) -> bool:
    try:
        age = now - _G.datetime.strptime(str(ts)[:19],
                                      "%Y-%m-%d %H:%M:%S").timestamp()
        return age < 120
    except Exception:  # noqa: BLE001  # noqa: swallow（时间戳格式坏就当不热；只是展示用的高亮，不值得中断整页）
        return False


def _flow_edges(msgs: list[dict], now: float) -> list[dict]:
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
            e["hot"] = _G._flow_edge_hot(m.get("ts"), now)
    return sorted(edges.values(), key=lambda x: -x["count"])


def flow_snapshot() -> dict:
    msgs = _G._flow_normalize_messages()
    summ = {a["name"]: a for a in _G.agent_summary() if not a["name"].startswith("_")}
    sess = _G.active_sessions()
    names = _G._flow_names(summ, sess, msgs)

    agents = []
    for n in sorted(names):
        sm = summ.get(n, {})
        ss = sess.get(n, {})
        # 进程活着才算 busy；session 未结束只说明"没记结束"，进程可能已被 kill
        busy = bool(sm.get("running"))
        agents.append({
            "name": n,
            "role": _G.ROLE.get(n, ""),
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

    now = _G.time.time()
    return {
        "now": _G.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "agents": agents,
        "edges": _G._flow_edges(msgs, now),
        "messages": msgs[:120],
        "demo": False,
    }

def snapshot() -> dict:
    return {
        "ts": _G.datetime.now().strftime("%H:%M:%S"),
        "agents": _G.agent_summary(),
        "messages": _G.messages(50),
        "tasks": _G.task_state(),
        "rsi": _G.rsi_state(),
        "life": _G.life_state(),
        "services": _G.cached("svc", 10, _G.services),
        "resources": _G.resources(),
        "upstreams": _G.cached("ups", 30, _G.upstreams),
        "gateways": _G.cached("gws", 15, _G.gateways),
        "log": _G.bridge_tail(30),
    }


# ── 限额面板数据组装（自 agent-dashboard.py 迁入，结构收敛）──────
def _ledger_counts() -> dict:
    """今天 / 最近一小时的模型调用数（读本地账本，不调上游）。"""
    p = _G.HOME / ".hermes" / "state" / "llm" / "calls.jsonl"
    today = _G.datetime.now().date()
    now = _G.time.time()
    out = {"today": 0, "last_hour": 0, "by_model_today": [], "errors_today": 0,
           "bad_rows": 0}
    try:
        rows = []
        for line in p.read_text(errors="replace").splitlines():
            try:
                r = _G.json.loads(line)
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
            if _G.datetime.fromtimestamp(ts).date() == today:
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
           "stage": "", "note": "", "halted": (_G.HOME / "life" / "HALTED").exists()}
    today = _G.datetime.now().date().isoformat()
    try:
        st = _G.read_json(_G.HOME / "life" / "state.json")
        out["cycles"] = int(st.get("cycles") or 0)
        out["attempts_today"] = sum(1 for x in (st.get("attempts") or [])
                                    if x.get("date") == today)
        out["integrations_today"] = sum(1 for x in (st.get("integrated") or [])
                                         if x.get("date") == today)
    except Exception:  # noqa: BLE001  # noqa: swallow（状态没落盘就显示 0）
        pass
    # 推进器"现在在干什么"：状态文件按**当前引擎**取（v2 写 conductor.json、
    # v3 写 flow.json，两份都读会拿上一任的 stage 冒充现任），心跳放最后覆盖。
    for _p in (_G.EN.state_file(), _G.HOME / "life" / "heartbeat.json"):
        try:
            d = _G.read_json(_p)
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
        "main": _G.HOME / ".hermes" / "config.yaml",
        "life": _G.HOME / ".hermes" / "profiles" / "life" / "config.yaml",
        "worker": _G.HOME / ".hermes" / "profiles" / "worker" / "config.yaml",
        "manager": _G.HOME / ".hermes" / "profiles" / "manager" / "config.yaml",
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
        except OSError:  # noqa: swallow（该 profile 配置读不到按空深度显示，面板一致性对比少一格）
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
        f = _G.HOME / "life" / "supervisor.json"
        st = _G.read_json(f)
        d = st.get("delivery") or {}
        age = int(_G.time.time() - f.stat().st_mtime) if f.is_file() else None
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
                    audit_tail.append(_G.json.loads(ln))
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
            "usage": _G._life_usage(),
            "ledger": _G._ledger_counts(),
            "audit": list(reversed(audit_tail)),
            "hermes_turns": _G._hermes_turns(),
            "delivery": _G._supervisor_delivery(),
            "safety_untouched": [
                "config/frozen.json（冻结区：审计标准、恢复路径、沙箱）",
                "risk_policy + allowed_paths（落地范围与回滚强度）",
                "跨家族双盲审计（proposer ≠ auditor）",
                "bwrap 沙箱 + priv-exec 特权白名单",
            ],
        }
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（面板坏了要能看见为什么）
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
