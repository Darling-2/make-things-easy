"""Magpie 供给适配 —— 把模型请求与判活证据接到外部模型网关。

分工（2026-12-26 用户口径）
--------------------------
- **Magpie 负责**：账号/key 池、429 休息与退避、上游真实状态探测、同模型
  不同供应商/账号之间的切换、会话亲和（key+模型）。
- **我方负责**：选哪个**逻辑模型**、预算配额、验收与闸门。请求体里的
  `model` 永远是我方选定的明确 id，**绝不**传 `auto:*` 这类让 Magpie 跨模型
  替我们选的路由伪模型。
- 只有能力绑定 `model.supply` 解析为 `external` 时才走本模块；默认
  `config/capabilities.json` 不存在 → 全内置直连（行为与今天一致）。
  Magpie 探活不过 → `capability_host` 返回 `fallback=True` + 原因，调用方
  落回 `providers.json` 直连并把 provenance 写进账本，**不静默降级**。

本模块只做四件事，不做选模、不改配置、不写状态：
  1. `resolve()` / `active()`：当前该不该走 Magpie（委托 capability_host）；
  2. `credentials()`：Magpie 的 base_url 与密钥（来自能力绑定或 providers）；
  3. `session_id()`：稳定、可复现的会话标识（写进 `X-Magpie-Session`）；
  4. `rests()` / `route()`：读 `/api/providers` 与 `/v1/magpie/route` 的
     **真实证据**（休息原因、截止时间、本次路由与尝试记录）。

默认端口与路径已对照 Magpie 源码（commit 24418192）与真机 0.1.7433 核实：
gateway 监听 `:3425`，OpenAI 兼容前缀 `/v1`，`/v1/magpie/route?session=` 在
gateway 上可用；`/api/providers` **只在 `magpie serve --web` / `magpie web`
的页面端口上**（且要 `MAGPIE_WEB_KEY` 换 Cookie），所以 `rests()` 支持
`admin_url` / `admin_key_env` 单独配置，未配置时如实报错不冒充读到。
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from urllib.parse import quote as _quote

from agent_stack.runtime import capability_host as _CH

DOMAIN = "model.supply"
SESSION_HEADER = "X-Magpie-Session"
DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_TIMEOUT_S = 1.5
PROVIDERS_PATH = "/api/providers"
ROUTE_PATH = "/v1/magpie/route"
_KEY_ENV_DEFAULT = "MAGPIE_KEY"
#: 真机核实（Magpie 0.1.7433）：`/api/providers` 不在 gateway 端口上（gateway
#: 只服务 `/v1/...` 与 `/` 信息页），它由 `magpie serve --web=host:port` /
#: `magpie web` 的页面 API 提供，且要先用 `/?k=<MAGPIE_WEB_KEY>` 换 Cookie。
#: 因此 rests() 允许单独配置 admin_url / admin_key_env；不配则诚实返回
#: ok=False（调用方回退 route(session) 证据或本地保底）。
ADMIN_URL_ENV = "AGENT_STACK_MAGPIE_ADMIN_URL"
ADMIN_KEY_ENV_DEFAULT = "MAGPIE_WEB_KEY"


def _binding() -> dict:
    """读 `model.supply` 绑定；配置坏了由调用方决定（`resolve` 会抛出）。"""
    return dict(_CH.load_bindings().get(DOMAIN) or {})


def _provider_base_url() -> str:
    """providers.json 里 magpie 条目的 base_url（单一事实源，回退默认值）。"""
    try:
        import agent_stack.gateways.model.providers as _providers
        p = _providers.get("magpie")
        if p is not None and p.base_url:
            return p.base_url.rstrip("/")
    except Exception:  # noqa: BLE001  # noqa: swallow（注册表读不到 → 用默认端口）
        pass
    return DEFAULT_BASE_URL


def base_url(binding: dict | None = None) -> str:
    b = _binding() if binding is None else binding
    raw = str(b.get("base_url") or b.get("endpoint") or "").strip()
    return (raw or _provider_base_url()).rstrip("/") or DEFAULT_BASE_URL


def api_root(url: str = "") -> str:
    """`http://host:port/v1` → `http://host:port`（观测面在根路径）。"""
    b = (url or base_url()).rstrip("/")
    if b.endswith("/v1"):
        b = b[:-3]
    return b


def admin_url(binding: dict | None = None) -> str:
    """`/api/providers` 的管理面根地址：绑定 `admin_url`/`web_url` > env > gateway 根。

    真 Magpie 的 `/api/providers` 在 `magpie web`（`serve --web`）端口上；
    与 gateway 同端口时（旧版/桌面内嵌）保持原行为，由调用方配置覆盖。
    """
    b = _binding() if binding is None else binding
    raw = str(b.get("admin_url") or b.get("web_url")
              or b.get("admin_base_url") or "").strip()
    if not raw:
        raw = os.environ.get(ADMIN_URL_ENV, "").strip()
    return (raw.rstrip("/") if raw else api_root(base_url(b))) or api_root(
        base_url(b))


def _admin_key(binding: dict | None = None) -> str:
    b = _binding() if binding is None else binding
    env_name = str(b.get("admin_key_env") or ADMIN_KEY_ENV_DEFAULT).strip()
    if not env_name:
        return ""
    try:
        from ... import config as _config
        return str(_config.secret(env_name) or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（密钥源不可用 = 无鉴权）
        return ""


def _get_providers_payload(timeout: float = DEFAULT_TIMEOUT_S
                           ) -> tuple[object | None, str]:
    """读 `/api/providers`：有 web 密钥时先换 Cookie（真 Magpie webGuard）。"""
    b = _binding()
    root = admin_url(b)
    key = _admin_key(b)
    url = root + PROVIDERS_PATH
    if not key:
        return _get_json(url, timeout, key="")
    import http.cookiejar
    import urllib.parse
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))
    try:
        sign_in = root + "/?k=" + urllib.parse.quote(key, safe="")
        with opener.open(sign_in, timeout=timeout):
            pass
        with opener.open(url, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw), ""
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def credentials() -> tuple[str, str]:
    """(base_url, key)。密钥口径与 providers 一致：进程环境 → secrets.env。"""
    b = _binding()
    base = base_url(b)
    key_env = str(b.get("key_env") or _KEY_ENV_DEFAULT).strip()
    key = ""
    if key_env:
        try:
            from ... import config as _config
            key = str(_config.secret(key_env) or "").strip()
        except Exception:  # noqa: BLE001  # noqa: swallow（密钥源不可用 = 无鉴权）
            key = ""
    return base, key


def resolve(*, trust: str = "", force_probe: bool = False) -> dict:
    """解析 `model.supply`；external 时补上 base_url 与会话头名。"""
    res = dict(_CH.resolve(DOMAIN, trust=trust, force_probe=force_probe))
    b = _binding()
    res["base_url"] = base_url(b)
    res["session_header"] = str(b.get("session_header") or SESSION_HEADER)
    res["trust"] = trust
    return res


def active(*, trust: str = "") -> bool:
    """当前是否由 Magpie 供给。配置写坏 = 不激活（实际发请求会显式报错）。"""
    try:
        return resolve(trust=trust).get("kind") == "external"
    except _CH.CapabilityConfigError:
        return False


def provenance(res: dict | None = None) -> dict:
    """可写进结果 meta / 账本的供给来源（不静默降级）。"""
    r = resolve() if res is None else res
    out = _CH.provenance(r)
    out["provider"] = out.get("provider") or ("magpie" if r.get("kind") == "external" else "")
    return out


def session_id(*parts) -> str:
    """稳定会话标识：同输入跨轮不变，子会话（不同输入）不同。

    输入建议 `(topic_id, workstream/role, session_id)`。不要用 pid 或时间，
    否则 Magpie 的会话亲和（key+模型）每轮都失效、上下文缓存被重放。
    """
    raw = "|".join(str(p) for p in parts if p not in (None, ""))
    if not raw:
        raw = "default"
    return "as-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# ── 观测面（只读证据）─────────────────────────────────────────
def _get_json(url: str, timeout: float = DEFAULT_TIMEOUT_S,
              key: str = "") -> tuple[object | None, str]:
    headers = {"Accept": "application/json",
               "User-Agent": "agent-stack-magpie/1"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
        return json.loads(raw.decode("utf-8", "replace")), ""
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _first_value(*values, default=""):
    """返回第一个真值；全假时返回 default（等价于 ``a or b or ...``）。"""
    for value in values:
        if value:
            return value
    return default


def _norm_rest(raw: dict, *, provider: str = "", key: str = "") -> dict:
    """一条 KeyRest / RouteRest → 稳定小字典（缺字段留空，不编造）。"""
    if not isinstance(raw, dict):
        return {}
    return {
        "provider": str(_first_value(provider, raw.get("provider"))),
        "key": str(_first_value(key, raw.get("key"), raw.get("Key"))),
        "why": str(_first_value(raw.get("why"), raw.get("Why"))),
        "status": int(_first_value(raw.get("status"), raw.get("Status"),
                                  default=0)),
        "until": str(_first_value(raw.get("until"), raw.get("Until"))),
        "by": str(_first_value(raw.get("by"), raw.get("By"))),
        "model": str(_first_value(raw.get("model"), raw.get("Model"))),
        "rate": str(_first_value(raw.get("rate"), raw.get("Rate"))),
        "error": str(_first_value(raw.get("error"), raw.get("Error")))[:200],
        "probed": bool(_first_value(raw.get("probed"), raw.get("Probed"),
                                    default=False)),
    }


def _provider_rows(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("providers"), list):
            return payload["providers"]
        if isinstance(payload.get("data"), list):
            return payload["data"]
    return []


def _key_rests(ki, pid: str) -> list[dict]:
    out: list[dict] = []
    if not isinstance(ki, dict):
        return out
    rest = ki.get("rest") or ki.get("Rest")
    if isinstance(rest, dict):
        out.append(_norm_rest(rest, provider=pid,
                              key=str(ki.get("key") or rest.get("key") or "")))
    for r in ki.get("rests") or ki.get("Rests") or []:
        if isinstance(r, dict):
            out.append(_norm_rest(r, provider=pid,
                                  key=str(ki.get("key") or "")))
    return out


def _account_rests(acc, pid: str) -> list[dict]:
    out: list[dict] = []
    if not isinstance(acc, dict):
        return out
    for account, items in acc.items():
        for r in items if isinstance(items, list) else []:
            if isinstance(r, dict):
                out.append(_norm_rest(r, provider=pid, key=str(account)))
    return out


def _rests_from_providers(payload) -> list[dict]:
    """从 `/api/providers` 响应里抽所有 KeyRest（对形状宽容，缺字段忽略）。"""
    out: list[dict] = []
    for row in _provider_rows(payload):
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or row.get("name") or "")
        for ki in row.get("keyList") or row.get("key_list") or []:
            out.extend(_key_rests(ki, pid))
        acc = row.get("accountRests") or row.get("account_rests") or {}
        out.extend(_account_rests(acc, pid))
    return out


def rests(timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """当前在休息的账号/key/模型（Magpie 的真实判活证据）。

    返回 `{ok, count, rests:[...], error}`；Magpie 不可达时 ok=False 且带
    error——调用方据此回退本地保底，不把"读不到"当成"全活"。
    真机 0.1.7433：gateway 端口不服务 `/api/providers`，需要把 `admin_url`
    指向 `magpie serve --web=host:port` 并给 `MAGPIE_WEB_KEY`；否则这里会
    如实报 HTTP 404，由调用方走 route(session) 或本地保底。
    """
    payload, err = _get_providers_payload(timeout)
    if err:
        return {"ok": False, "count": 0, "rests": [], "error": err}
    items = _rests_from_providers(payload)
    return {"ok": True, "count": len(items), "rests": items, "error": ""}


def route(session: str = "", timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """`GET /v1/magpie/route?session=<id>`：该会话最近一轮的路由与尝试。

    返回 `{ok, session, seq, route:{...}|None, error}`；没有记录时 route=None。
    """
    base, key = credentials()
    url = f"{api_root(base)}{ROUTE_PATH}?session={_quote(session)}"
    payload, err = _get_json(url, timeout, key=key)
    if err:
        return {"ok": False, "session": session, "seq": 0, "route": None,
                "error": err}
    if not isinstance(payload, dict):
        return {"ok": False, "session": session, "seq": 0, "route": None,
                "error": "响应不是 JSON 对象"}
    r = payload.get("route")
    return {"ok": True, "session": str(payload.get("session") or session),
            "seq": int(payload.get("seq") or 0),
            "route": r if isinstance(r, dict) else None, "error": ""}


def _route_evidence(rt: dict) -> dict:
    tries = rt.get("tries") if isinstance(rt.get("tries"), list) else []
    return {
        "status": rt.get("status"),
        "error": str(rt.get("error") or "")[:200],
        "tries": [{"model": t.get("model"), "status": t.get("status"),
                   "fail": t.get("fail")} for t in tries
                  if isinstance(t, dict)][:8],
    }


def _route_verdict(tries: list) -> str:
    fails = [str(t.get("fail") or "").lower() for t in tries
             if isinstance(t, dict)]
    statuses = [int(t.get("status") or 0) for t in tries
                if isinstance(t, dict)]
    if any(s in (401, 402, 403, 404) for s in statuses):
        return "gone"
    if fails and all(f for f in fails):
        return "busy"
    return "unknown"


def failure_verdict(out: str, session: str = "",
                    timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Magpie 供给下，判断一次失败是"全员忙/等超时"还是"真下线"。

    只用真实证据：`/v1/magpie/route` 的 tries（每条失败原因/状态/休息）
    与失败文本分类。读不到 route 时退回文本分类（unknown）。
    返回 `{verdict: busy|gone|unknown, evidence: {...}}`。
    """
    import agent_stack.gateways.model.failure as _failure
    ev = _failure.classify(out or "")
    evidence: dict = {"kind": ev.kind, "route": None}
    verdict = "unknown"
    if ev.kind in (_failure.RATE_LIMITED, _failure.OVERLOADED,
                   _failure.UNRESPONSIVE, _failure.TRANSPORT):
        verdict = "busy"
    elif ev.kind in (_failure.GONE, _failure.AUTH, _failure.QUOTA):
        verdict = "gone"
    if session:
        r = route(session, timeout=timeout)
        if r.get("ok"):
            rt = r.get("route") or {}
            tries = rt.get("tries") if isinstance(rt.get("tries"), list) else []
            evidence["route"] = _route_evidence(rt)
            if verdict == "unknown" and tries:
                # 所有尝试都是忙/休息类失败 → busy；有 404/不存在 → gone。
                verdict = _route_verdict(tries)
    evidence["verdict"] = verdict
    return evidence


__all__ = [
    "DOMAIN", "SESSION_HEADER", "DEFAULT_BASE_URL", "PROVIDERS_PATH",
    "ROUTE_PATH", "ADMIN_URL_ENV", "ADMIN_KEY_ENV_DEFAULT", "base_url",
    "api_root", "admin_url", "credentials", "resolve", "active",
    "provenance", "session_id", "rests", "route", "failure_verdict",
]
