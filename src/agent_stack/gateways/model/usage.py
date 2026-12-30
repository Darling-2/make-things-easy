"""计量：token 水位 + **调用账本**。

两件事，粒度不同，不要混
------------------------
1. **token 水位**（`token_mark` / `tokens_since_mark` / `tokens_since`）——
   读 hermes 的会话库，按 `max(rowid)` 记水位。粒度是"一个 hermes 会话"，
   回答"这一轮花了多少 token"。跨进程、粗粒度，但语义清楚。
   踩过三次坑（见下），所以口径固定成"每库分别记水位"。

2. **调用账本**（`record` / `by_model` / `by_agent` / `hot`）——
   每次真的发一次 HTTP 就追加一行。粒度是"一次调用"，回答
   "谁在用哪个模型、用了多少次、成功没有、多快"。
   水位那套答不了这个：会话库里有 token 数，**没有模型名、没有单次延迟、
   没有失败原因**。

为什么账本是 append-only 文件而不是聚合计数
------------------------------------------
bridge 是**非常驻**的（收到消息才起、处理完就退），进程内累加会随进程消失；
而"谁用了多少次"正是跨进程的问题。所以每次调用写一行，查询时再聚合。
`JsonState.append()` 保证单行单写（`open("a")` 一次写完），两个进程不会写坏行。

代价：每调用一次多一次 append。相对一次模型调用（几百毫秒到几十秒）可以忽略，
但不能让它无限长——所以按大小轮转，只留一代历史。
"""

from __future__ import annotations

import sqlite3
import time
import uuid

from ... import config
from ...ports.state import fsync_dir


# ── 1. token 水位（原样保留）──────────────────────────────────
def token_mark() -> dict:
    """记每个库当前的最大 rowid。"""
    out: dict[str, int] = {}
    for db in config.state_dbs():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute("select coalesce(max(rowid),0) from sessions").fetchone()
            c.close()
            out[str(db)] = int(r[0])
        except Exception:  # noqa: BLE001  # noqa: swallow（读不到就记 0，下次从 0 起算）
            out[str(db)] = 0
    return out


def tokens_since_mark(mark: dict) -> dict:
    """水位之后新增会话的 token 用量。"""
    agg = {"input": 0, "output": 0, "calls": 0}
    if not isinstance(mark, dict):
        return agg
    for db in config.state_dbs():
        base = int(mark.get(str(db), 0))
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute(
                "select coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0), "
                "coalesce(sum(api_call_count),0) from sessions where rowid > ?",
                (base,)).fetchone()
            c.close()
            agg["input"] += int(r[0])
            agg["output"] += int(r[1])
            agg["calls"] += int(r[2])
        except Exception:  # noqa: BLE001  # noqa: swallow（单库失败不影响其他库）
            continue
    return agg


def tokens_since(ts: float) -> dict:
    """从 ts 之后**开始**的会话的用量（粗粒度，用于"最近一小时花了多少"）。"""
    agg = {"input": 0, "output": 0, "calls": 0}
    for db in config.state_dbs():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute(
                "select coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0), "
                "coalesce(sum(api_call_count),0) from sessions where started_at >= ?",
                (int(ts),)).fetchone()
            c.close()
            agg["input"] += int(r[0])
            agg["output"] += int(r[1])
            agg["calls"] += int(r[2])
        except Exception:  # noqa: BLE001  # noqa: swallow（这个库的 sessions 表读不出：当天 token 汇总少加一项，返回已累到的部分）
            continue
    return agg


# ── 2. 调用账本 ──────────────────────────────────────────────
# 目录与 policy 的 model-policy.json 同一个 runtime state 根，但单独一个子目录：
# 不跟别人的文件名抢，也让"模型层的运行态"能被一眼认出来。
# 用 JsonState 而不是自己 open()：分层护栏（test-layering.py）要求新代码
# 走 ports，不要直接 write_text；而且它已经保证了单行单写。
# STORE 不在 import 时冻结（config.HERMES 旧版 import 定死，隔离
# 环境账本会写进真 ~/.hermes）：ports.store_resolver 调用时按当前
# HERMES 解析，同路径同一实例，显式赋值 STORE 优先。
from ...ports.state import store_resolver as _store_resolver

_store = _store_resolver(lambda: config.HERMES / "state" / "llm", globals())


def __getattr__(name: str):
    if name == "STORE":
        return _store()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
LEDGER = "calls.jsonl"
ROTATED = "calls.1.jsonl"
MAX_BYTES = 2 * 1024 * 1024      # 约 1.5 万行；超过就轮转，只留一代

# 聚合结果的进程内缓存。账本是"跨进程追加"的，但同一进程里短时间内反复
# 查询（select → 判热度 → 再 select）会把整个文件读好几遍，没必要。
_CACHE: dict | None = None      # {(window, include_probe): (ts, agg)}
CACHE_TTL = 3.0

# **行缓存**。`record()` 每写一行就把聚合缓存作废，而 `policy.available()`
# 要同时算 60s 和 24h 两个窗口——不缓存的话每写一次就要把整个账本
# （轮转前可达 2MB / 1.5 万行）解析两遍。用 (mtime, size) 做键：
# 追加必然改变 size，所以不需要靠时间判断。
_ROWS: tuple[tuple[str, float, int], list[dict]] | None = None

# 配置缺失时的默认值。**必须有默认值**：`config` 指向的是部署仓库的
# config/，在 worktree 里跑测试时那份配置可能还是旧的——没有默认值的话
# "过热判定"会静默失效（阈值读到 0，永远不触发），而且不会有任何报错。
DEFAULT_WINDOW_S = 3600.0
DEFAULT_HOT_CALLS = 30


def _err_class(err: str) -> str:
    """把错误串压成一个可聚合的类别。

    账本要能回答"这个模型失败的原因分布"，所以不能存整段原文（一行会很长，
    而且每次都不同）。取 `__ERROR__` 之后的第一个标记：
    `HTTP 429` / `EMPTY` / `BAD_BODY` / `TimeoutError` / `URLError`。
    """
    s = (err or "").strip()
    if not s:
        return ""
    if s.startswith("__ERROR__"):
        s = s[len("__ERROR__"):].strip()
    if s.startswith("HTTP "):
        return s[:8].strip()          # "HTTP 429"
    return s.split(":", 1)[0].split()[0][:24] if s else ""


def _rotate_if_big() -> None:
    """超过阈值就轮转。只看大小，不做时间判断——查询侧按 ts 过滤。"""
    p = _store().path(LEDGER)
    try:
        if p.stat().st_size < MAX_BYTES:
            return
    except OSError:  # noqa: swallow（stat 读不到就当作不用轮转（宁可晚一轮））
        return
    try:
        p.replace(_store().path(ROTATED))
        fsync_dir(p.parent)
    except OSError:  # noqa: BLE001  # noqa: swallow（轮转失败不影响记账，只是文件继续变长）
        return


def tokens_known(row: dict) -> bool:
    try:
        values = [row[k] for k in ("in_tok", "out_tok")]
        valid = all(v is not None and not isinstance(v, bool)
                    and int(v) >= 0 and float(v) == int(v) for v in values)
        if not valid:
            return False
        marker = row.get("token_usage_known")
        return marker is True if marker is not None else any(int(v) > 0 for v in values)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def record(model: str, *, provider: str = "", agent: str = "", kind: str = "chat",
           ok: bool = True, ms: int = 0, err: str = "", probe: bool = False,
           in_tok: int | None = 0, out_tok: int | None = 0, local: bool = False,
           attempt_id: str = "", token_usage_known: bool | None = None,
           attempted_at: float | None = None, operation_id: str = "",
           operation_attempt: int = 0, supply: str = "",
           served_model: str = "") -> None:
    """记一次调用。**失败不影响主流程**（记账不能把模型调用搞挂）。

    `in_tok` / `out_tok`：上游 `usage` 字段里的 prompt/completion tokens
    （2026-11-06 起记录）。token_usage_known 区分真实零用量与缺失 usage；
    attempt_id 只标识本地 HTTP 尝试，不代表聚合器内部重试或真实上游调用。

    `local=True`：这条"调用"**没发上游**——是 rateplan 出口闸在本机拦下的
    （见 rateplan.gate）。它不占上游额度、不进可靠性/学习统计，只作为
    "闸拦过多少次、替上游省了多少调用"的出账。聚合侧见到 local=1 跳过。

    `supply` / `served_model`（2026-12-26）：走外部供给（如 Magpie）时记
    来源与响应 `model` 字段。响应模型与请求模型不一致时写 `model_mismatch=1`
    ——串模型不得算作满足跨模型家族独立审查（不变量 1）。只在非空时落键，
    旧账本行形状不变。
    """
    known = tokens_known({"in_tok": in_tok, "out_tok": out_tok,
                          "token_usage_known": token_usage_known}) and not local
    row = {
        "ts": time.time() if attempted_at is None else float(attempted_at),
        "attempt_id": attempt_id or uuid.uuid4().hex,
        "operation_id": operation_id,
        "operation_attempt": operation_attempt,
        "token_usage_known": known,
        "model": model,
        "prov": provider or "",
        "agent": agent or "",
        "kind": kind or "chat",
        "ok": 1 if ok else 0,
        "ms": int(ms or 0),
        "err": "" if ok else _err_class(err),
        "probe": 1 if probe else 0,
        "in_tok": int(in_tok or 0),
        "out_tok": int(out_tok or 0),
        "local": 1 if local else 0,
    }
    if supply:
        row["supply"] = str(supply)
    if served_model:
        row["served_model"] = str(served_model)
        if model and str(served_model) != str(model):
            row["model_mismatch"] = 1
    _rotate_if_big()
    _store().append(LEDGER, row)
    # **不在这里清聚合缓存**。清了的话，每调一次模型，下一次选型就要把
    # 整个账本重解析一遍（实测 1.5 万行 = 126ms）。让 TTL 自然过期即可：
    # 额度判定最多滞后 CACHE_TTL 秒，对"这一分钟打了多少次"毫无影响。
    # 代价是刚记的一笔要等最多 3 秒才出现在统计里——统计不是实时仪表盘，
    # 而选型是热路径。


def today() -> dict:
    """今天的调用账（本地日历日，不含探活）。控制台总览要用。

    `tokens` 诚实给 None：这本账的 token 字段是 2026-11-06 才开始记的，
    只有新行有——写 0 会被读成"今天没花 token"，写半截数更糟；真要完整
    token 得读 hermes 的会话库，那是会话层的事，不混进这本账的语义。
    （rateplan 的 TPM/TPD 判定用账本里的部分数据，那边自己声明口径。）

    `local=1` 的行不计：那是 rateplan 闸拦下的，没发上游，不是"今天的调用"。
    """
    try:
        cut = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
    except ValueError:
        return {"calls": None, "ok": None, "fail": None, "tokens": None}
    rows_now = [r for r in rows(None)
                if float(r.get("ts") or 0) >= cut and not r.get("probe")
                and not r.get("local")]
    ok = sum(1 for r in rows_now if r.get("ok"))
    return {"calls": len(rows_now), "ok": ok, "fail": len(rows_now) - ok,
            "tokens": None}


def _all_rows() -> list[dict]:
    """账本全部行（含轮转出去的那一代）。

    为什么要把 `calls.1.jsonl` 也读进来：24h 额度判定要跨过轮转点，
    只读当前文件的话，刚轮转过就只剩几百行，"今天用了多少次"会严重低估。
    """
    global _ROWS
    p = _store().path(LEDGER)
    try:
        st = p.stat()
        key = (str(p), float(st.st_mtime), int(st.st_size))
    except OSError:
        return []
    if _ROWS and _ROWS[0] == key:
        return _ROWS[1]
    out = _store().read_lines(ROTATED) + _store().read_lines(LEDGER)
    _ROWS = (key, out)
    return out


def rows(window_s: float | None = None) -> list[dict]:
    """账本行。`window_s` 只保留最近这么多秒。"""
    out = list(_all_rows())
    if window_s is not None and window_s > 0:
        cut = time.time() - float(window_s)
        out = [r for r in out if float(r.get("ts") or 0) >= cut]
    return out


def _pct(sorted_vals: list[int], q: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _accumulate_row(per_model: dict, per_agent: dict, r: dict,
                   include_probe: bool) -> None:
    if r.get("probe") and not include_probe:
        return
    if r.get("local"):
        # rateplan 闸拦下的：没发上游，不算一次调用（成败/延迟/额度
        # 统计都不掺它）。拦了多少次去 rateplan.status() / problems 看。
        return
    m = str(r.get("model") or "")
    if not m:
        return
    ok = bool(r.get("ok"))
    ms = int(r.get("ms") or 0)
    ts = float(r.get("ts") or 0)
    a = str(r.get("agent") or "")

    e = per_model.setdefault(m, {
        "model": m, "provider": str(r.get("prov") or ""),
        "calls": 0, "ok": 0, "fail": 0, "_ms": [], "last_at": 0.0,
        "agents": {}, "errors": {},
    })
    e["calls"] += 1
    e["ok" if ok else "fail"] += 1
    if ms:
        e["_ms"].append(ms)
    e["last_at"] = max(e["last_at"], ts)
    if a:
        e["agents"][a] = e["agents"].get(a, 0) + 1
    if not ok:
        k = str(r.get("err") or "?")
        e["errors"][k] = e["errors"].get(k, 0) + 1

    if a:
        g = per_agent.setdefault(a, {
            "agent": a, "calls": 0, "ok": 0, "fail": 0,
            "models": {}, "last_at": 0.0,
        })
        g["calls"] += 1
        g["ok" if ok else "fail"] += 1
        g["models"][m] = g["models"].get(m, 0) + 1
        g["last_at"] = max(g["last_at"], ts)


def _finalize_model_entry(e: dict) -> None:
    vals = sorted(e.pop("_ms"))
    e["ok_rate"] = round(e["ok"] / e["calls"], 3) if e["calls"] else 0.0
    e["avg_ms"] = int(sum(vals) / len(vals)) if vals else 0
    e["p95_ms"] = _pct(vals, 0.95)
    e["last_at"] = int(e["last_at"])


def _finalize_agent_entry(g: dict) -> None:
    g["ok_rate"] = round(g["ok"] / g["calls"], 3) if g["calls"] else 0.0
    g["last_at"] = int(g["last_at"])


def _agg(window_s: float, include_probe: bool = False) -> dict:
    """聚合一次，`by_model` / `by_agent` / `summary` 共用。

    缓存按 `(窗口, 是否含探活)` 分桶：额度判定同时要 60s 和 24h 两个窗口，
    单槽缓存会让它们每轮互相踢一次，等于每次都要重新聚合。
    """
    global _CACHE
    now = time.time()
    key = (float(window_s), bool(include_probe))
    hit = (_CACHE or {}).get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]

    per_model: dict[str, dict] = {}
    per_agent: dict[str, dict] = {}
    for r in rows(window_s):
        _accumulate_row(per_model, per_agent, r, include_probe)

    for e in per_model.values():
        _finalize_model_entry(e)
    for g in per_agent.values():
        _finalize_agent_entry(g)

    res = {
        "window_s": float(window_s),
        "calls": sum(e["calls"] for e in per_model.values()),
        "models": per_model,
        "agents": per_agent,
        "_probe": include_probe,
    }
    if _CACHE is None:
        _CACHE = {}
    _CACHE[key] = (now, res)
    return res


# 判稳定性的默认窗口：**7 天**。
#
# 不能复用 `_window_default()`——那是 3600 秒（额度判定要的是"最近一小时
# 用了几次"）。用它判稳定性，等于只看最近一小时：实测 194 行账本里
# 只有 2 个模型能凑够样本，重排形同虚设。
# 稳定性是**累积属性**，窗口必须够长才能把"偶尔挂"和"一直挂"分开。
RELI_WINDOW_S = 7 * 86400.0


def reliability(window_s: float | None = None,
                min_calls: int = 6) -> dict[str, tuple[int, float]]:
    """{模型: (样本数, 成功率)}，**只返回样本足够的**。

    为什么单独一个函数：`by_model()` 是给人看的（带延迟、错误分布），
    而调用策略要的是一个能直接参与排序的**小字典**。
    样本不足的模型不返回——用 2 次调用算出来的 50% 成功率去降权，
    等于让偶然决定排序，比不判更糟。
    """
    win = RELI_WINDOW_S if window_s is None else float(window_s)
    # **探活也算。** `by_model()` 默认剔除 probe（那是"谁在用"的统计，
    # 探活不是使用）。但判稳定性时探活恰恰是最有价值的样本：
    # 它是**主动**打一次真请求，覆盖面比被动流量宽得多——实测账本 194 行里
    # 非探活只有 40 行，只够 2 个模型达到最小样本量，等于没数据可选。
    per: dict[str, list[int]] = {}
    for r in rows(win):
        m = str(r.get("model") or "")
        if not m:
            continue
        c = per.setdefault(m, [0, 0])
        c[0] += 1
        if r.get("ok"):
            c[1] += 1
    out: dict[str, tuple[int, float]] = {}
    for m, (n, ok) in per.items():
        if n < max(1, int(min_calls)):
            continue
        out[m] = (n, round(ok / n, 3))
    return out


def latency(window_s: float | None = None,
            min_calls: int = 6) -> dict[str, int]:
    """{模型: p95 毫秒}，**只返回样本足够的**。

    为什么要 p95 而不是均值：一次实现任务要连续调 20 多次模型，
    **尾延迟**决定总时长，均值会被大量快速调用拉平。
    实测 `nvidia/nemotron-3-ultra-550b-a55b`：均值 23s、p95 47s——
    均值看着"还能忍"，p95 才是 900s 预算被吃光的直接原因。

    为什么要单独一个函数（而不是读 `by_model()`）：`by_model()` 每次都要
    把整本账解析成带错误分布的大字典，而选型只要一个能参与排序的小字典。
    口径与 `reliability()` 一致：同一窗口、同一样本门槛、探活也算。
    """
    win = RELI_WINDOW_S if window_s is None else float(window_s)
    per: dict[str, list[int]] = {}
    for r in rows(win):
        m = str(r.get("model") or "")
        ms = int(r.get("ms") or 0)
        if not m or ms <= 0:
            continue                      # 没有耗时记录的样本不参与
        per.setdefault(m, []).append(ms)
    out: dict[str, int] = {}
    for m, vals in per.items():
        if len(vals) < max(1, int(min_calls)):
            continue                      # 样本太少：宁可判"未知"，不要判"慢"
        vals.sort()
        out[m] = int(_pct(vals, 0.95))
    return out



def _window_default() -> float:
    try:
        from agent_stack import limits as _L
        v = _L.get("models.window_s")
        if v:
            return float(v)
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时读 models.json）
        pass
    try:
        u = (config.models_cfg().get("usage") or {})
        return float(u.get("window_s") or DEFAULT_WINDOW_S)
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏了就用默认窗口）
        return DEFAULT_WINDOW_S


def hot_cap() -> int:
    """「用得过频」的阈值。返回 0 = **不判过热**。

    面板里的 0 表示"别把这条当判据"，所以必须**原样返回 0**。
    原来这里写的是 `if v and int(v) > 0`：面板调成 0 时它掉进 models.json
    拿到 30——于是那个旋钮写着「0 = 不判过热」却**从来没有生效过**，
    面板上的值和实际行为是两回事。
    返回 0 是安全的：两个消费端都用 `cap and calls >= cap` 守卫
    （catalog.py 的 `hot` 标记、本文件 `hot()`），0 → 一律不算过热。
    这条不变式由 tests/test-zero-means-unlimited.py 钉住，改写法会被测到。
    """
    try:
        from agent_stack import limits as _L
        v = _L.get("models.hot_calls_per_window")
        if v is not None:
            return max(0, int(v))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板读不到时才退回 models.json）
        pass
    try:
        v = (config.models_cfg().get("usage") or {}).get("hot_calls")
        return int(v) if v is not None else DEFAULT_HOT_CALLS
    except Exception:  # noqa: BLE001  # noqa: swallow（hot_calls配置读不到退回缺省阈值，热点判定不失效）
        return DEFAULT_HOT_CALLS


def by_model(window_s: float | None = None, *, sort: str = "calls",
             include_probe: bool = False) -> list[dict]:
    """按模型的用量：调用数、成功率、延迟、谁在用、失败原因分布。

    `include_probe=True` 把探活请求也算进来。默认不算（那是我们自己发的，
    不代表"谁在用"），但**额度判定必须算**——探活一样消耗上游的 rpm/rpd。
    """
    agg = _agg(_window_default() if window_s is None else float(window_s),
               include_probe=include_probe)
    out = list(agg["models"].values())
    out.sort(key=lambda e: (-e.get(sort, 0) if sort != "model" else 0, e["model"]))
    return out


def by_agent(window_s: float | None = None) -> list[dict]:
    """按 agent 的用量：谁在用、用了多少、用了哪些模型。"""
    agg = _agg(_window_default() if window_s is None else float(window_s))
    out = list(agg["agents"].values())
    out.sort(key=lambda g: -g["calls"])
    return out


def hot(window_s: float | None = None, *, cap: int | None = None) -> list[dict]:
    """"用得太频繁"的模型。`cap` 不给就用 models.json 的 `usage.hot_calls`。

    为什么需要：免费上游是按**模型**限速的，而且额度是共享的。
    一个模型被反复打，后面所有调用都变成 429——但它成功率可能还挺高
    （撞上之前都是成功的），所以光看成功率发现不了。
    """
    w = _window_default() if window_s is None else float(window_s)
    if cap is None:
        cap = hot_cap()
    out = [e for e in by_model(w) if cap and e["calls"] >= cap]
    out.sort(key=lambda e: -e["calls"])
    return out


def summary(window_s: float | None = None) -> dict:
    """给 status/doctor 用的一页纸。"""
    w = _window_default() if window_s is None else float(window_s)
    agg = _agg(w)
    models = list(agg["models"].values())
    agents = list(agg["agents"].values())
    errs: dict[str, int] = {}
    for e in models:
        for k, v in (e.get("errors") or {}).items():
            errs[k] = errs.get(k, 0) + v
    return {
        "window_s": w,
        "calls": agg["calls"],
        "models_used": len(models),
        "agents": len(agents),
        "ok_rate": round(sum(e["ok"] for e in models) / agg["calls"], 3)
        if agg["calls"] else 0.0,
        "top_models": [{"model": e["model"], "calls": e["calls"],
                        "ok_rate": e["ok_rate"]} for e in by_model(w)[:5]],
        "top_agents": [{"agent": g["agent"], "calls": g["calls"]}
                       for g in agents[:5]],
        "errors": dict(sorted(errs.items(), key=lambda kv: -kv[1])[:6]),
    }
