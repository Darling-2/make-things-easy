"""模型探活快照的只读视图与常量（低层，不依赖 gateway/policy/probe 动作）。

从 `gateways/model/probe.py` 抽出：`policy._dead()` / `_dead_view()` 只需要读
`health.json` 快照与 TTL 常量，不必因此导入整个探测执行模块。`probe.py` 复用
这些函数并保留原有名字（`probe.load`/`state_of`/`SNAPSHOT`/`STORE` 等）。
"""
from __future__ import annotations

import time

from ... import config
from ...ports.state import store_resolver as _store_resolver

# STORE 不在 import 时冻结（config.HERMES 旧版 import 定死，隔离
# 环境账本会写进真 ~/.hermes）：ports.store_resolver 调用时按当前
# HERMES 解析，同路径同一实例，显式赋值 STORE 优先。
_store = _store_resolver(lambda: config.HERMES / "state" / "llm", globals())
_STORE_PROVIDER = None


def set_store_provider(fn) -> None:
    """允许探测执行层（`probe.py`）挂接自己的 store 入口（测试会替换 `probe._store`）。"""
    global _STORE_PROVIDER
    _STORE_PROVIDER = fn


def _current_store():
    if _STORE_PROVIDER is not None:
        return _STORE_PROVIDER()()
    return _store()


def __getattr__(name: str):
    if name == "STORE":
        return _current_store()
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
_CACHE_SIG: tuple | None = None
_CACHE_TTL = 5.0


def _store_sig():
    try:
        p = _current_store().path(SNAPSHOT)
        st = p.stat()
        return (str(p), st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001  # noqa: swallow（快照不存在时走文件读取兜底）
        return None


def load(force: bool = False) -> dict:
    """读快照（进程内缓存 5 秒——`policy` 会在热路径上反复问）。"""
    global _CACHE, _CACHE_SIG
    now = time.time()
    sig = _store_sig()
    if (not force and _CACHE and _CACHE_SIG == sig
            and now - _CACHE[0] < _CACHE_TTL):
        return _CACHE[1]
    d = _current_store().read(SNAPSHOT, {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("results", {})
    _CACHE = (now, d)
    _CACHE_SIG = sig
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

