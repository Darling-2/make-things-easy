"""能力宿主 —— 哪些能力交给外部软件、没有它时用什么保底。

为什么要有这个模块
------------------
2026-12-26 的结论：内核只留"算不算数"的权力（规则、闸门、账本），
"怎么做"尽量交给成熟软件——Magpie 供模型与测活，Orca 跑 worker 与实时
交互——但**没有它们时系统必须还能跑**。此前这些决定散在各处的 env 开关
与 `if provider == ...` 里，没人能一眼答出"现在 model.supply 走的是谁、
Magpie 挂了会怎样"。

本模块只回答三件事，不做任何业务调用：
  · 这个能力域现在绑给了谁（`load_bindings`）；
  · 外部软件此刻是否真的可用（`probe_binding`：HTTP 或 CLI 真实探测）；
  · 按模式解析出**生效的提供者**与**降级原因**（`resolve`）。

三种模式
--------
  builtin_only     只用内置保底；外部软件即使在场也不碰。
  prefer_external  探活通过且信任允许 → 外部；否则内置，fallback=True
                   并写明原因。**降级从来不是静默的**。
  external_only    探活不过 → 不假装有保底：provider=""、kind="unavailable"，
                   由调用方 fail-closed。用于"密钥不许落本机"这类场景。

设计约束
--------
零第三方依赖、只读（不写状态、不改配置）；探活带超时并缓存数秒，避免
热路径反复起子进程。配置缺失 = 所有域按内置保底，行为与今天完全一致。

HTTP 探活鉴权：绑定声明了 `key_env`（或 `probe.key_env`；external 为
magpie 且未声明时默认 `MAGPIE_KEY`，与 `magpie.credentials()` 同口径）
且该密钥已配置时，探活带 `Authorization: Bearer <key>`——密钥经
`config.secret()` 读（进程环境 → config/private/secrets.env →
config/stack.env），不新造密钥面、不进探活结果/日志。无密钥配置时
探活不带鉴权头，行为与此前一致。带密钥时不跟随重定向（3xx 判探活
失败），防 urllib 把 Authorization 转发到异 origin。

坏了怎么办
----------
配置写错（未知 mode、缺 external）直接抛 `CapabilityConfigError`，不猜；
探活失败只让该域降级（prefer_external）或不可用（external_only），
不会让整个进程起不来。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from agent_stack.runtime.paths import config_file as _config_file

BUILTIN_ONLY = "builtin_only"
PREFER_EXTERNAL = "prefer_external"
EXTERNAL_ONLY = "external_only"
MODES = frozenset({BUILTIN_ONLY, PREFER_EXTERNAL, EXTERNAL_ONLY})

ENV_FILE = "AGENT_STACK_CAPABILITIES_FILE"
#: 测试/隔离环境可显式重绑；非空优先于 ENV_FILE（dynamic 求值）。
CAPABILITIES_FILE = ""
CACHE_TTL_S = 10.0
DEFAULT_HTTP_TIMEOUT_S = 1.5
DEFAULT_CLI_TIMEOUT_S = 2.0
#: 探活冷却（对标 Envoy 驱逐 / Portkey 熔断）：首次失败就如实降级（不假装
#: 外部可用），但随后进入指数递增的冷却期，不再每 10s 反复打坏掉的探活面；
#: 冷却到期后的下一次真实探针即半开探测，成功才恢复外部、失败再加倍冷却。
#: 这样 Magpie/外部 agent 一抖时不会在「外部↔内置」之间来回摆（丢会话亲和）。
PROBE_COOLDOWN_BASE_S = 20.0
PROBE_COOLDOWN_MAX_S = 300.0

_VERSION_RE = re.compile(r"v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: external=magpie 且绑定未声明 key_env 时的默认密钥名，与
#: gateways/model/magpie.py::_KEY_ENV_DEFAULT 同一口径（实际发请求
#: 的 credentials() 就是这么取的；探活不带同一把钥匙，开鉴权的
#: 网关会恒 401、永远 fallback，等于外部供给被探活误杀）。
_MAGPIE_KEY_ENV_DEFAULT = "MAGPIE_KEY"


class CapabilityConfigError(ValueError):
    """能力绑定配置不合法（不静默猜默认值）。"""


def _path() -> Path:
    override = globals().get("CAPABILITIES_FILE")
    if override:
        return Path(override)
    env = os.environ.get(ENV_FILE, "").strip()
    if env:
        return Path(env)
    return _config_file("capabilities.json")


def _validate_binding(domain: str, raw) -> dict:
    if not isinstance(raw, dict):
        raise CapabilityConfigError(f"能力域 {domain!r} 的绑定不是对象")
    mode = str(raw.get("mode") or BUILTIN_ONLY).strip().lower()
    if mode not in MODES:
        raise CapabilityConfigError(
            f"能力域 {domain!r} 的 mode 非法：{mode!r}（可选 {sorted(MODES)}）")
    external = str(raw.get("external") or "").strip()
    if mode != BUILTIN_ONLY and not external:
        raise CapabilityConfigError(
            f"能力域 {domain!r} 在 {mode} 下必须声明 external")
    builtin = str(raw.get("builtin") or "builtin").strip() or "builtin"
    probe = raw.get("probe")
    if probe is not None and not isinstance(probe, dict):
        raise CapabilityConfigError(f"能力域 {domain!r} 的 probe 必须是对象")
    normalized = dict(raw)
    normalized.update({
        "mode": mode, "external": external, "builtin": builtin,
        "probe": dict(probe) if isinstance(probe, dict) else None,
        "pinned_version": str(raw.get("pinned_version") or "").strip(),
        "untrusted_allowed": bool(raw.get("untrusted_allowed", False)),
    })
    return normalized


def load_bindings(path: str | Path | None = None) -> dict[str, dict]:
    """读能力绑定文件；文件不存在 = 空表（全内置保底）。"""
    p = Path(path) if path is not None else _path()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise CapabilityConfigError(f"读不到能力绑定文件 {p}：{exc}") from exc
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise CapabilityConfigError(f"能力绑定文件不是合法 JSON：{p}（{exc}）") from exc
    if not isinstance(doc, dict):
        raise CapabilityConfigError(f"能力绑定文件顶层不是对象：{p}")
    raw = doc.get("bindings")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CapabilityConfigError(f"能力绑定文件的 bindings 不是对象：{p}")
    return {str(k): _validate_binding(str(k), v) for k, v in raw.items()}


# ── 探活缓存与冷却（动态稳定：失败不摆动）─────────────────────
_CACHE: dict[str, tuple[float, dict]] = {}
_PROBE_COOLDOWN: dict[str, dict] = {}


def clear_cache() -> None:
    """清空探活缓存与冷却状态（诊断/测试显式重置；生产路径不调用）。"""
    _CACHE.clear()
    _PROBE_COOLDOWN.clear()


def health_state() -> dict:
    """只读冷却快照，给 capabilities-status / doctor 观测用。"""
    now = time.monotonic()
    return {k: {"consecutive_fails": v["fails"],
                "cooldown_left_s": round(max(0.0, v["open_until"] - now), 1),
                "backoff_s": v["backoff"]}
            for k, v in _PROBE_COOLDOWN.items()
            if v["open_until"] > now}


def _cache_key(domain: str, binding: dict, *, resolved_cmd: str = "") -> str:
    # 探活密钥只进「变量名 + 是否已配置」：health_state() 会把缓存键
    # 原样暴露给 doctor，密钥值/哈希绝不能进键。配上密钥后 kset 翻转
    # → 缓存键变化 → 不被此前 401 的缓存/冷却继续误杀。
    key_env, key = _probe_key(binding)
    probe = binding.get("probe")
    if isinstance(probe, dict) and ("key_env" in probe
                                    or "api_key_env" in probe):
        # probe 原样进键：key_env 字段只保留合法变量名，防误把密钥
        # 值写进 key_env 时经缓存键/doctor 泄出。
        probe = {**probe, "key_env": key_env}
        probe.pop("api_key_env", None)
    return json.dumps(
        {"d": domain, "p": probe, "c": resolved_cmd,
         "kenv": key_env, "kset": bool(key),
         "pin": binding.get("pinned_version"),
         "pin_env": binding.get("pin_env"),
         "penv": (os.environ.get(str(binding.get("pin_env") or ""), "")
                  if binding.get("pin_env") else ""),
         "venv": (os.environ.get(str(binding.get("command_env") or ""), "")
                  if binding.get("command_env") else "")},
        sort_keys=True, ensure_ascii=False, default=str)


def _probe_key_env(binding: dict) -> str:
    """探活密钥的环境变量名（只认名字，值另读）。

    优先级：probe.key_env > probe.api_key_env > binding.key_env >
    binding.api_key_env；都没有且 external=magpie 时默认 MAGPIE_KEY
    （与 magpie.credentials() 同口径）。形状不是合法环境变量名
    （如误填密钥值本身）一律当未声明——不读、不发、不进缓存键。
    """
    probe = binding.get("probe")
    if not isinstance(probe, dict):
        probe = {}
    for raw in (probe.get("key_env"), probe.get("api_key_env"),
                binding.get("key_env"), binding.get("api_key_env")):
        name = str(raw or "").strip()
        if name:
            return name if _ENV_NAME_RE.match(name) else ""
    if str(binding.get("external") or "").strip().lower() == "magpie":
        return _MAGPIE_KEY_ENV_DEFAULT
    return ""


def _probe_key(binding: dict) -> tuple[str, str]:
    """(key_env 名, 密钥值)。值经 config.secret() 统一入口读：
    进程环境 → config/private/secrets.env → config/stack.env，
    与实际发请求（magpie.credentials / providers）同一密钥面。
    未声明/未配置/密钥源不可用 → 值为空串，探活不带鉴权头。
    """
    name = _probe_key_env(binding)
    if not name:
        return "", ""
    try:
        from .. import config as _config
        return name, str(_config.secret(name) or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（密钥源不可用 = 无鉴权探活，401 会如实降级）
        return name, ""


class _ProbeNoRedirect(urllib.request.HTTPRedirectHandler):
    """带密钥探活不跟随重定向：urllib 默认跟随且转发 Authorization，
    302 能把网关密钥搬到异 origin。3xx 按探活失败如实降级，
    由用户把 probe.url 改到最终地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_probe(binding: dict) -> dict:
    probe = binding.get("probe") or {}
    url = str(probe.get("url") or "").strip()
    timeout = float(probe.get("timeout_s") or DEFAULT_HTTP_TIMEOUT_S)
    if not url:
        return {"ok": False, "kind": "http", "state": "misconfigured",
                "error": "probe.url 为空"}
    t0 = time.monotonic()
    headers = {"User-Agent": "agent-stack-capability-probe/1"}
    _key_env, key = _probe_key(binding)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    # 无密钥保持原 urlopen 行为（含跟随重定向）；带密钥走不跟随
    # 重定向的 opener，3xx 由 HTTPError 分支判 http_error。
    open_fn = (urllib.request.build_opener(_ProbeNoRedirect).open
               if key else urllib.request.urlopen)
    try:
        with open_fn(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 0) or 0)
            ok = 200 <= code < 400
            return {"ok": ok, "kind": "http", "state": "ok" if ok else "http_error",
                    "status": code, "ms": int((time.monotonic() - t0) * 1000),
                    "detail": f"HTTP {code}", "error": "" if ok else f"HTTP {code}"}
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        return {"ok": False, "kind": "http", "state": "http_error",
                "status": code, "ms": int((time.monotonic() - t0) * 1000),
                "detail": f"HTTP {code}", "error": f"HTTP {code}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return {"ok": False, "kind": "http", "state": "unreachable",
                "status": 0, "ms": int((time.monotonic() - t0) * 1000),
                "detail": str(reason)[:200], "error": str(reason)[:200]}


def _norm_version(value: str) -> str:
    m = _VERSION_RE.search(str(value or ""))
    return m.group(1) if m else ""


def _resolve_cli_command(probe: dict):
    """解析 probe.command（支持 command_env 覆盖）并切分 argv。

    命令为空返回 None；否则返回 (raw_cmd, parts, cmd, args, argv, timeout)。
    """
    raw_cmd = str(probe.get("command") or "").strip()
    env_name = str(probe.get("command_env") or "").strip()
    if env_name and os.environ.get(env_name, "").strip():
        raw_cmd = os.environ[env_name].strip()
    if not raw_cmd:
        return None
    if os.path.isfile(raw_cmd):
        # 整个字符串就是一个可执行文件路径：允许带空格（macOS 上 Python 装在
        # "…/Application Support/…" 这类目录里，按空白切会把路径截断）。
        parts = [raw_cmd]
    else:
        try:
            parts = [p for p in shlex.split(raw_cmd) if p]
        except ValueError:  # noqa: swallow（引号不配对时退回按空白切分，保持旧行为）
            parts = [p for p in raw_cmd.split() if p]
    cmd = parts[0]
    args = [str(x) for x in (probe.get("version_args") or ["--version"])]
    argv = parts + args
    timeout = float(probe.get("timeout_s") or DEFAULT_CLI_TIMEOUT_S)
    return raw_cmd, parts, cmd, args, argv, timeout


def _run_cli_probe(path: str, cmd: str, parts: list[str], args: list[str],
                   argv: list[str], timeout: float) -> dict:
    """执行版本探测命令并归一化结果（成功/超时/执行异常三态）。"""
    t0 = time.monotonic()
    try:
        cp = subprocess.run(
            [path, *parts[1:], *args] if path != cmd else argv,
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL, check=False)
        out = ((cp.stdout or "") + "\n" + (cp.stderr or "")).strip()
        version = _norm_version(out)
        ok = cp.returncode == 0
        return {"ok": ok, "kind": "cli", "state": "ok" if ok else "cli_error",
                "command": cmd, "path": path, "returncode": cp.returncode,
                "version": version, "ms": int((time.monotonic() - t0) * 1000),
                "detail": (version or out[:120] or f"rc={cp.returncode}"),
                "error": "" if ok else f"rc={cp.returncode}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "kind": "cli", "state": "timeout", "command": cmd,
                "path": path, "ms": int((time.monotonic() - t0) * 1000),
                "detail": f"探活超时 {timeout}s", "error": "timeout"}
    except OSError as exc:
        return {"ok": False, "kind": "cli", "state": "exec_error",
                "command": cmd, "path": path, "error": str(exc)[:200],
                "detail": str(exc)[:200]}


def _apply_version_pin(res: dict, binding: dict) -> None:
    """声明了版本 pin 才比对；不一致只警告（不拦，契约测试才是证据）。"""
    pin = binding.get("pinned_version") or ""
    if binding.get("pin_env"):
        pin = os.environ.get(str(binding["pin_env"]), "").strip() or pin
    ver = str(res.get("version") or "")
    if not pin:
        res["pin_state"] = "unpinned"
    elif not ver:
        res["pin_state"] = "unknown"
    else:
        res["pin_state"] = "match" if _norm_version(pin) == ver else "drift"
    res["pinned"] = pin


def _cli_probe(domain: str, binding: dict) -> tuple[dict, str]:
    probe = binding.get("probe") or {}
    resolved = _resolve_cli_command(probe)
    if resolved is None:
        return {"ok": False, "kind": "cli", "state": "misconfigured",
                "error": "probe.command 为空", "detail": ""}, ""
    raw_cmd, parts, cmd, args, argv, timeout = resolved
    path = shutil.which(cmd) or (cmd if os.path.isfile(cmd) else "")
    if not path:
        return {"ok": False, "kind": "cli", "state": "unavailable",
                "command": cmd, "error": "command_not_found",
                "detail": f"未找到可执行文件：{cmd}"}, ""
    res = _run_cli_probe(path, cmd, parts, args, argv, timeout)
    _apply_version_pin(res, binding)
    return res, raw_cmd


def _probe_kind_and_cmd(binding: dict):
    """返回 (kind, resolved_cmd)；未配置探活时 kind 为空串。"""
    probe = binding.get("probe") or {}
    kind = str(probe.get("kind") or "").strip().lower()
    resolved_cmd = ""
    if kind == "cli":
        env_name = str(probe.get("command_env") or "").strip()
        resolved_cmd = os.environ.get(env_name, "") if env_name else ""
    return kind, resolved_cmd


def _no_probe_result(binding: dict, probe: dict) -> tuple[dict, dict]:
    """未配置探活：就地把 probe.kind 补成 none 并返回 no_probe 结果。"""
    binding = {**binding, "probe": {**probe, "kind": "none"}}
    return binding, {
        "ok": False, "kind": "none", "state": "no_probe",
        "error": "未配置探活", "detail": ""}


def _cooldown_suppressed(key: str, kind: str, now: float):
    """冷却窗口内复用上次失败证据；不在冷却期返回 None。"""
    cool = _PROBE_COOLDOWN.get(key)
    if not (cool and now < cool["open_until"]):
        return None
    # 冷却期内不做真实探针：复用上一次真实失败证据并标明 suppressed，
    # 不把"没探"伪装成"探过且健康"。到期后的下一次真实探针=半开探测。
    last = _CACHE.get(key)
    res = dict(last[1]) if last else {
        "ok": False, "kind": kind, "state": "cooldown",
        "error": str(cool.get("last_error") or "probe_cooldown"),
        "detail": "外部探活冷却中",
        "status": int(cool.get("last_status") or 0)}
    res["suppressed"] = True
    res["cooldown_left_s"] = round(cool["open_until"] - now, 1)
    res["consecutive_fails"] = cool["fails"]
    return res


def _run_kind_probe(domain: str, kind: str, binding: dict) -> dict:
    """按探活类型执行真实探测；未知类型给 unsupported。"""
    if kind == "http":
        return _http_probe(binding)
    if kind == "cli":
        res, _ = _cli_probe(domain, binding)
        return res
    return {"ok": False, "kind": kind, "state": "unsupported",
            "error": f"未知探活类型 {kind!r}", "detail": ""}


def _record_probe_cooldown(key: str, res: dict, cool: dict | None,
                           now: float) -> None:
    """成功清冷却；失败按指数退避写冷却表并在结果上标注剩余时间/连失败数。"""
    if res.get("ok"):
        _PROBE_COOLDOWN.pop(key, None)
        return
    fails = int((cool or {}).get("fails") or 0) + 1
    backoff = min(PROBE_COOLDOWN_MAX_S,
                  PROBE_COOLDOWN_BASE_S * (2 ** min(fails - 1, 5)))
    _PROBE_COOLDOWN[key] = {
        "fails": fails, "backoff": backoff,
        "open_until": now + backoff,
        "last_error": str(res.get("error") or res.get("state") or ""),
        "last_status": int(res.get("status") or 0),
    }
    res["cooldown_left_s"] = round(backoff, 1)
    res["consecutive_fails"] = fails


def probe_binding(domain: str, binding: dict, *, force: bool = False) -> dict:
    """探测一个绑定的外部提供者是否可用；结果缓存 CACHE_TTL_S 秒。"""
    probe = binding.get("probe") or {}
    kind, resolved_cmd = _probe_kind_and_cmd(binding)
    if not kind:
        binding, result = _no_probe_result(binding, probe)
        return result
    key = _cache_key(domain, binding, resolved_cmd=resolved_cmd)
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and not force and now - hit[0] < CACHE_TTL_S:
        return dict(hit[1])
    cool = _PROBE_COOLDOWN.get(key)
    if cool and not force:
        suppressed = _cooldown_suppressed(key, kind, now)
        if suppressed is not None:
            return suppressed
    res = _run_kind_probe(domain, kind, binding)
    _record_probe_cooldown(key, res, cool, now)
    _CACHE[key] = (now, dict(res))
    return res


def _unavailable(domain: str, mode: str, binding: dict, reason: str,
                 probe: dict | None) -> dict:
    return {"domain": domain, "mode": mode, "provider": "",
            "kind": "unavailable", "fallback": False, "reason": reason,
            "external": binding.get("external") or "",
            "builtin": binding.get("builtin") or "builtin",
            "probe": probe, "warning": ""}


def _builtin(domain: str, mode: str, binding: dict | None, reason: str,
             probe: dict | None, *, fallback: bool) -> dict:
    b = binding or {}
    return {"domain": domain, "mode": mode, "provider": b.get("builtin") or "builtin",
            "kind": "builtin", "fallback": bool(fallback), "reason": reason,
            "external": b.get("external") or "",
            "builtin": b.get("builtin") or "builtin",
            "probe": probe, "warning": ""}


def resolve(domain: str, *, trust: str = "", bindings: dict | None = None,
            force_probe: bool = False) -> dict:
    """解析能力域当前该用谁。返回值必带 `kind` 与 `reason`，可审计。"""
    table = load_bindings() if bindings is None else bindings
    binding = table.get(domain)
    if binding is None:
        return _builtin(domain, BUILTIN_ONLY, None, "unconfigured", None,
                        fallback=False)
    mode = binding["mode"]
    if mode == BUILTIN_ONLY:
        return _builtin(domain, mode, binding, "mode=builtin_only", None,
                        fallback=False)
    if trust == "untrusted" and not binding.get("untrusted_allowed", False):
        reason = "trust_refused"
        if mode == EXTERNAL_ONLY:
            return _unavailable(domain, mode, binding, reason, None)
        return _builtin(domain, mode, binding, reason, None, fallback=True)
    probe = probe_binding(domain, binding, force=force_probe)
    if probe.get("ok"):
        warning = ""
        if probe.get("pin_state") in ("drift", "unknown"):
            warning = f"pin_{probe.get('pin_state')}"
        return {"domain": domain, "mode": mode,
                "provider": binding["external"], "kind": "external",
                "fallback": False, "reason": "probe_ok",
                "external": binding["external"],
                "builtin": binding["builtin"], "probe": probe,
                "warning": warning}
    err = str(probe.get("error") or probe.get("state") or "probe_failed")
    reason = f"probe_failed: {err}"
    if mode == EXTERNAL_ONLY:
        return _unavailable(domain, mode, binding, reason, probe)
    return _builtin(domain, mode, binding, reason, probe, fallback=True)


def matrix(*, bindings: dict | None = None, probe_external: bool = True,
           force_probe: bool = False, trust: str = "") -> list[dict]:
    """所有已配置域的解析结果；builtin_only 也附带外部探活供诊断。"""
    table = load_bindings() if bindings is None else bindings
    out: list[dict] = []
    for domain in sorted(table):
        res = resolve(domain, trust=trust, bindings=table,
                      force_probe=force_probe)
        b = table[domain]
        if (probe_external and res.get("probe") is None
                and b.get("external") and b.get("probe")):
            res = {**res, "probe": probe_binding(domain, b, force=force_probe)}
        out.append(res)
    return out


def provenance(res: dict) -> dict:
    """可写进结果 meta / 账本的小字段（不含探活细节）。"""
    return {"domain": res.get("domain", ""), "provider": res.get("provider", ""),
            "kind": res.get("kind", ""), "fallback": bool(res.get("fallback")),
            "reason": res.get("reason", "")}


__all__ = [
    "BUILTIN_ONLY", "PREFER_EXTERNAL", "EXTERNAL_ONLY", "MODES",
    "CapabilityConfigError", "load_bindings", "probe_binding", "resolve",
    "matrix", "provenance", "clear_cache", "health_state",
    "PROBE_COOLDOWN_BASE_S", "PROBE_COOLDOWN_MAX_S", "CAPABILITIES_FILE",
]
