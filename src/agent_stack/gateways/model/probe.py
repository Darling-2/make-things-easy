"""存活探测：定期问一遍"你还能用吗"，并把结论落到两个地方。

为什么要单独一层
----------------
`config/model-rank.json` 里的 `alive`/`state` 是**上次探测的快照**，由
`scripts/probe-top.py` / `probe-all.py` / `build-model-catalog.py` 手工跑出来的。
没人跑它就一直是旧的：实测 `main @ 3f6750c` 时表停在 2026-10-31 16:39，
而 717 条里只有 185 条（26%）真的可用——另外 532 条还排在候选链里。

所以需要：
  1. **能定期跑**（`--watch` 循环，或 cron 每 N 分钟一次）；
  2. **结论要能被运行时立刻看到**（写快照，`policy` 直接读，不用等表刷新）；
  3. **结论也要能写回列表**（`apply_to_rank()`，让表和现实一致）。

四档状态，口径与 `model-rank.json` 的 `_state_legend` 一致
--------------------------------------------------------
    ok      能用
    busy    429 / 5xx / 超时 / 空返回 / HTML 垃圾 —— **只是忙**，过一阵会回来
    no_key  401/403 —— 这家没配密钥或密钥失效，重试不会好
    gone    404 —— 平台没这个模型了，重试不会好

只有 `no_key` / `gone` 会被 `policy._dead()` 当成"重试也不会好"跳过。
`busy` 只是排序靠后——`models.json` 的 `_rules` 明确要求保留 busy 的强模型。

探测请求本身不花额度吗？
------------------------
花，但很便宜：`max_tokens=4`、提示词两个字。而且探活请求会记进账本并标
`probe=1`，统计用量时被排除——否则"定时探活"会把"使用频次"整个污染掉。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from ... import config
from ...ports import JsonState
from ...core import token_budget as _TB
from ...ports import filelock as FILELOCK

# STORE 不在 import 时冻结（config.HERMES 旧版 import 定死，隔离
# 环境账本会写进真 ~/.hermes）：ports.store_resolver 调用时按当前
# HERMES 解析，同路径同一实例，显式赋值 STORE 优先。
from ...ports.state import store_resolver as _store_resolver

_store = _store_resolver(lambda: config.HERMES / "state" / "llm", globals())


def __getattr__(name: str):
    if name == "STORE":
        return _store()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
SNAPSHOT = "health.json"
LOCK = "health.lock"

OK = "ok"
BUSY = "busy"
NO_KEY = "no_key"
GONE = "gone"
STATES = (OK, BUSY, NO_KEY, GONE)

# 默认多久算"过期"。和 models.json 的 refresh.max_age_days 是两回事：
# 那是"目录要不要重抓"，这是"存活结论还准不准"。存活变化快得多。
DEFAULT_TTL = 1800
#: `busy`（429/5xx/超时）是"现在忙"，不是"死了"：它的快照最多信 5 分钟。
#: 30 分钟前的一个 429 会让模型中在该 TTL 内一直排在后面（2026-12-26 排查：
#: "临时 429 就像被关掉"的一条来源）。ok/no_key/gone 仍按 DEFAULT_TTL。
BUSY_TTL = 300
PROBE_PROMPT = "只回复两个字：正常"

_CACHE: tuple[float, dict] | None = None
_CACHE_TTL = 5.0


def classify(err: str) -> str:
    """把一次探测的错误串归到四档。

    **口径从 gateway.DOWN_CODES 继承**：只有 429/5xx 才算"这个模型现在不能用"，
    其它 4xx 多半是参数问题。这里只多认两个明确的语义：
    401/403 = 密钥问题，404 = 模型没了。
    """
    s = (err or "").strip()
    if not s:
        return OK
    if s.startswith("__ERROR__"):
        s = s[len("__ERROR__"):].strip()
    if s.startswith("HTTP "):
        try:
            code = int(s[5:8])
        except ValueError:
            return BUSY
        if code in (401, 403):
            return NO_KEY
        if code == 404:
            return GONE
        return BUSY
    # 非状态码类：EMPTY / BAD_BODY / TimeoutError / URLError / 其它异常
    # 都按"现在给不出东西，可能会恢复"处理。
    return BUSY


def _path() -> str:
    return SNAPSHOT


def load(force: bool = False) -> dict:
    """读快照（进程内缓存 5 秒——`policy` 会在热路径上反复问）。"""
    global _CACHE
    now = time.time()
    if not force and _CACHE and now - _CACHE[0] < _CACHE_TTL:
        return _CACHE[1]
    d = _store().read(SNAPSHOT, {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("results", {})
    _CACHE = (now, d)
    return d


def key_of(model: str, provider: str = "") -> str:
    """快照里的键 = `provider::model`。

    为什么不能只用模型名：`gpt-4o` 在网关（:3001）和 g4f 反代（:8080）里
    都有，但它们是**两个不同的接入点**，一个通了不代表另一个通。
    用模型名做键会让后探的覆盖先探的。
    """
    return f"{provider or ''}::{model}"


def _lookup(model: str, provider: str = "") -> dict:
    res = load().get("results") or {}
    if provider:
        return res.get(key_of(model, provider)) or {}
    # 没给 provider：找同名的那一条。同名多条时取最近探测的。
    best: dict = {}
    for k, v in res.items():
        if k.endswith("::" + model) and float((v or {}).get("at") or 0) > float(best.get("at") or 0):
            best = v or {}
    return best


def state_of(model: str, provider: str = "", ttl: float | None = None) -> str:
    """这个模型**现在**是什么状态。没有快照/已过期返回 ""（未知）。

    `policy._dead()` / `catalog.rows()` 用它：有新鲜的探测结论就以探测为准，
    没有就退回表里的 `alive`/`state`（乐观，由冷却兜底）。这样探活一跑，
    运行时立刻跟着变，不用等 `model-rank.json` 重写。
    """
    rec = _lookup(model, provider)
    if not rec:
        return ""
    at = float(rec.get("at") or 0)
    state = str(rec.get("state") or "")
    if ttl is None:
        # 忙是暂态：短 TTL。否则一个 429 快照会压这个模型半小时。
        ttl = BUSY_TTL if state == BUSY else DEFAULT_TTL
    if ttl and time.time() - at > float(ttl):
        return ""
    return state


def info(model: str, provider: str = "") -> dict:
    """给查询接口用：这个模型最近一次探测的完整结论。"""
    return dict(_lookup(model, provider))


def probe_one(model: str, timeout: int = 25, provider: str = "") -> dict:
    """探一个模型。返回 {state, ok, ms, err, at}。不抛。

    `provider` 必须传：反代类来源（g4f :8080 / magpie :3425）的模型名
    在默认网关上也可能存在，不指定就会探到别家去，结论是假的。
    """
    from .gateway import gateway           # 延迟导入，避免模块级循环

    t0 = time.monotonic()
    try:
        out = gateway().chat(model, PROBE_PROMPT, max_tokens=_TB.PROBE_TOKENS,
                             timeout=timeout,
                             allow_empty=True, agent="health", kind="probe",
                             probe=True, provider=provider)
    except Exception as exc:  # noqa: BLE001  # 一个模型探挂不能带走整批
        out = f"__ERROR__ {type(exc).__name__}: {exc}"
    ok = not out.startswith("__ERROR__")
    st = classify("" if ok else out)
    return {"state": st, "ok": ok,
            "ms": int((time.monotonic() - t0) * 1000),
            "err": "" if ok else str(out)[:160],
            "at": int(time.time())}


def _norm(items) -> list[tuple[str, str]]:
    """把 str / (model, provider) 混着的列表统一成 (model, provider)。

    只给了模型名时，供应商从排序表里查——快照的键是 `provider::model`，
    不补全就会写成 `::X`，运行时按 `gateway::X` 查不到，探了等于没探。
    """
    out = []
    for it in items or []:
        if isinstance(it, str):
            out.append((it, ""))
        elif isinstance(it, (tuple, list)) and it:
            out.append((str(it[0]), str(it[1]) if len(it) > 1 else ""))
    if any(not p for _, p in out):
        pmap = _provider_map()
        out = [(m, p or pmap.get(m, "gateway")) for m, p in out]
    return out


def _provider_map() -> dict[str, str]:
    """模型名 → 排序表里的供应商（第一个出现的算）。"""
    from . import policy
    out: dict[str, str] = {}
    for e in policy.entries():
        m = str(e.get("model") or "")
        if m and m not in out:
            out[m] = str(e.get("provider") or "gateway")
    return out


def probe(items, *, timeout: int = 25, workers: int = 6) -> dict:
    """并发探一批。`items` 是 `[model, ...]` 或 `[(model, provider), ...]`。

    返回的键是 `provider::model`（见 `key_of`）。`workers` 压着点——
    这是 4GB 内存的树莓派，别开太大。
    """
    pairs = _norm(items)
    if not pairs:
        return {}
    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futs = [pool.submit(probe_one, m, timeout, p) for m, p in pairs]
        for (m, p), f in zip(pairs, futs):
            out[key_of(m, p)] = f.result()
    return out


def _merge(results: dict) -> dict:
    d = load(force=True)
    cur = d.setdefault("results", {})
    cur.update(results)
    d["updated"] = int(time.time())
    d["probed"] = len(cur)
    counts: dict[str, int] = {}
    for r in cur.values():
        k = str(r.get("state") or BUSY)
        counts[k] = counts.get(k, 0) + 1
    d["counts"] = counts
    _store().write(SNAPSHOT, d)
    global _CACHE
    _CACHE = None
    return d


def stale(max_age_s: float = DEFAULT_TTL,
          models: list[str] | None = None) -> list[tuple[str, str]]:
    """哪些 (模型, 供应商) 需要重探。没探过的也算 stale。"""
    d = load()
    res = d.get("results") or {}
    now = time.time()
    pool = models if models is not None else None
    pairs = _norm(pool) if pool is not None else _known_pairs()
    out = []
    for m, p in pairs:
        rec = res.get(key_of(m, p)) or {}
        if not rec or now - float(rec.get("at") or 0) > float(max_age_s):
            out.append((m, p))
    return out


def _known_pairs() -> list[tuple[str, str]]:
    """当前排序表里的全部 (模型, 供应商) 组合。探测对象就是这个集合。

    必须带供应商：同一个模型名可能同时挂在网关和反代上，
    它们是两个接入点，要分别探。
    """
    from . import policy
    seen: list[tuple[str, str]] = []
    for e in policy.entries():
        m = str(e.get("model") or "")
        p = str(e.get("provider") or "gateway")
        if m and (m, p) not in seen:
            seen.append((m, p))
    return seen


def refresh(max_age_s: float = DEFAULT_TTL, *, limit: int = 0,
            timeout: int = 25, workers: int = 6,
            models: list[str] | None = None) -> dict:
    """把过期/没探过的模型探一遍，写快照。

    `limit` 限制这一轮最多探几个——一轮探 700 个会跑很久，也容易把上游打急。
    分多轮跑完即可：每轮探最旧的那几个（按 at 升序），不会饿死谁。
    """
    todo = stale(max_age_s, models)
    if limit and len(todo) > limit:
        res = load().get("results") or {}
        todo.sort(key=lambda mp: float((res.get(key_of(*mp)) or {}).get("at") or 0))
        todo = todo[:limit]
    if not todo:
        return {"probed": 0, "results": {}, "counts": (load().get("counts") or {})}
    results = probe(todo, timeout=timeout, workers=workers)
    d = _merge(results)
    return {"probed": len(results), "results": results,
            "counts": d.get("counts") or {}}


def _acquire() -> "object | None":
    """单飞：同一时刻只让一个进程探。

    两个进程同时探同一批模型不会写坏文件（快照是原子写），但会**互相覆盖**
    结果，等于同一批额度烧两遍。拿不到锁就直接跳过——反正下一轮还会来。

    锁走 `ports.filelock`（POSIX flock / Windows msvcrt）：这里原来直接
    `import fcntl`，在 Windows 上会 ModuleNotFoundError 而不是"拿不到锁"，
    把按需探活整个打断。
    """
    try:
        f = open(_store().path(LOCK), "w")
    except OSError:
        return None
    try:
        FILELOCK.lock(f, blocking=False)
        return f
    except OSError:
        f.close()
        return None


def _release(f) -> None:
    try:
        FILELOCK.unlock(f)
    except OSError:  # noqa: swallow（没锁上就没有可解的锁）
        pass
    finally:
        try:
            f.close()
        except OSError:  # noqa: swallow（关不掉不影响这次探测的结论）
            pass


def ensure(max_age_s: float = DEFAULT_TTL, *, limit: int = 12,
           timeout: int = 12, workers: int = 4) -> dict:
    """按需补探一小批（**有界 + 单飞**），给诊断入口用。

    和 `refresh()` 的区别：这个函数**故意很小**——一次最多探 `limit` 个、
    每个最多等 `timeout` 秒，拿不到锁立刻返回。因为它可能被 `catalog.status()`
    这种"人正在等结果"的路径调用，不能让它卡住。

    真正的"定期全量"靠本模块 `--watch` 常驻或 cron（入口见 main）。
    """
    todo = stale(max_age_s)
    if not todo:
        return {"probed": 0, "skipped": "fresh", "counts": load().get("counts") or {}}
    f = _acquire()
    if f is None:
        return {"probed": 0, "skipped": "busy", "counts": load().get("counts") or {}}
    try:
        return refresh(max_age_s, limit=limit, timeout=timeout, workers=workers)
    finally:
        _release(f)


def apply_to_rank(results: dict | None = None) -> dict:
    """把探测结论写回 `config/model-rank.json`。

    只改 `alive` / `state` / `probed_at` / `latency_s` 四个字段，其它一律原样
    保留——这张表还有 `score` / `group` / `family` / `source` 等字段，
    是 `build-model-catalog.py` 的产物，不能被这里覆盖掉。

    为什么必须做这一步：运行时虽然读快照，但**人**和其它工具（doctor、
    `policy.entries()` 的排序、`build-model-catalog.py` 的增量）看的是这张表。
    表不更新，排序就还是按旧结论排。
    """
    results = results if results is not None else (load().get("results") or {})
    if not results:
        return {"updated": 0}
    from . import policy as _pol
    rp = _pol._rank_path()      # 与 policy 读的必须是同一个文件，见 catalog.register
    store = JsonState(rp.parent)
    doc = store.read(rp.name, {}) or {}
    entries = doc.get("entries") or []
    n = 0
    for e in entries:
        r = results.get(key_of(str(e.get("model") or ""),
                               str(e.get("provider") or "gateway")))
        if not r:
            continue
        st = str(r.get("state") or "")
        if st not in STATES:
            continue
        e["state"] = st
        e["alive"] = st in (OK, "unlisted")
        e["probed_at"] = time.strftime("%Y-%m-%d", time.localtime(float(r.get("at") or 0)))
        if r.get("ms"):
            e["latency_s"] = round(float(r["ms"]) / 1000.0, 1)
        if st == GONE:
            e["gone"] = True
        else:
            e.pop("gone", None)
        if st == BUSY:
            e["busy"] = True
        else:
            e.pop("busy", None)
        n += 1
    if not n:
        return {"updated": 0}
    doc["updated"] = time.strftime("%Y-%m-%d")
    counts: dict[str, int] = {}
    for e in entries:
        k = str(e.get("state") or BUSY)
        counts[k] = counts.get(k, 0) + 1
    stats = doc.get("_stats") or {}
    stats.update({"rank_entries": len(entries),
                  "rank_alive": sum(1 for e in entries if e.get("alive")),
                  "states": counts})
    doc["_stats"] = stats
    store.write(rp.name, doc)
    # 排序表按 mtime 失效，所以下一次 entries() 就会重新读
    from . import policy
    policy._rank_cache = None
    return {"updated": n, "states": counts}


# ── CLI ──────────────────────────────────────────────────────
def _main(argv: list[str] | None = None) -> int:
    """`python3 -m agent_stack.gateways.model.probe [--once|--watch N] [--apply] ...`

    为什么要有 `--watch`：`systemd/**` 和 crontab 都不是本模块能改的，
    但"定期检查"必须真的发生。这个循环可以挂在任何已有的 supervisor 下，
    也可以手工 `nohup` 起来；没有它的时候，`catalog.select()` 也会在
    结论过期时顺手补探（见 catalog.py）。
    """
    import argparse

    ap = argparse.ArgumentParser(prog="agent_stack.gateways.model.probe")
    ap.add_argument("--once", action="store_true", help="探一轮就退出")
    ap.add_argument("--watch", type=int, metavar="SEC", default=0,
                    help="常驻：每 SEC 秒探一轮")
    ap.add_argument("--apply", action="store_true", help="把结论写回 model-rank.json")
    ap.add_argument("--ttl", type=int, default=DEFAULT_TTL, help="多久算过期")
    ap.add_argument("--limit", type=int, default=0, help="单轮最多探几个（0=不限）")
    ap.add_argument("--timeout", type=int, default=25, help="单个探测的超时秒数")
    ap.add_argument("--workers", type=int, default=6, help="并发数")
    ap.add_argument("--model", action="append", default=[],
                    help="只探这些模型（可重复）")
    a = ap.parse_args(argv)

    def round_() -> None:
        f = _acquire()
        if f is None:
            print("[probe] 另一个进程在探，跳过本轮", flush=True)
            return
        try:
            r = refresh(a.ttl, limit=a.limit, timeout=a.timeout,
                        workers=a.workers, models=(a.model or None))
        finally:
            _release(f)
        print(f"[probe] 探了 {r['probed']} 个，状态分布 {r['counts']}", flush=True)
        if a.apply and r["probed"]:
            print(f"[probe] 写回 model-rank.json：{apply_to_rank()}", flush=True)

    if not a.watch:
        round_()
        return 0
    print(f"[probe] 常驻，每 {a.watch}s 一轮", flush=True)
    while True:
        try:
            round_()
        except KeyboardInterrupt:
            return 0
        except Exception as exc:  # noqa: BLE001  # 常驻进程不能因为一轮失败就退出
            print(f"[probe] 本轮失败：{type(exc).__name__}: {exc}", flush=True)
        time.sleep(max(30, int(a.watch)))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
