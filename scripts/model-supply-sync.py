#!/usr/bin/env python3
"""model-supply-sync.py — 从网关上游 DB 重建「全量模型供给」。

它解决三个已经实测到的问题：

1. **模型池被静态表锁死**：`config/model-rank.json` 里的 `alive/no_key`
   是上一次探测的快照，而探测脚本只认 11 个硬编码平台。网关 DB 里 728 个
   启用的模型，实际只有 67 个被当成"活着"，其余全被 `policy._dead()` 跳过。
2. **限额只看供应商级**：上游（Google/Groq/NVIDIA/Cohere/ModelScope…）
   多数按**模型**限速，rateplan 的手写供应商条目表达不了 700 多个模型的
   RPM/RPD/TPM/TPD。这里从 `freeapi.db.models` 生成逐模型限额。
3. **按任务类型的排行是手写的**：不同 agent 需要不同的模型池（code /
   review / research / plan / ops / chat）。这里用多份信号合成：
   - 网关 DB 的 intelligence_rank / speed_rank / context / tools；
   - 现有 rank 表的榜单/人工分；
   - 本机 `model-supply.json` 的实测成功率；
   - 公开榜单的家族先验（LMSys Coding Arena / SWE-bench / BenchLM 等，
     见 `_synthesis`）。
   输出 `config/model-rank-kind.json`，policy 直接消费。

用法（树莓派）：
    python3 scripts/model-supply-sync.py            # 写三个文件
    python3 scripts/model-supply-sync.py --dry-run  # 只打印统计

写出的文件：
    config/model-rank.json         全量能力序（保留人工/榜单分与 group）
    config/model-limits.json       逐模型 RPM/RPD/TPM/TPD（rateplan 消费）
    config/model-rank-kind.json    按 kind 的调用顺序（policy 消费）
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sqlite3
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
CONFIG = STACK / "config"
ENV = CONFIG / "stack.env"
PRIVATE_ENV = CONFIG / "private" / "secrets.env"  # 敏感密钥分区：优先于旧版 stack.env
DB = HOME / "free-llm-stack" / "flm-data" / "freeapi.db"
TODAY = date.today().isoformat()

#: 官方/社区已核实的限额覆盖。DB 里已有数的地方取更紧的那个；这里是"DB
#: 没写、但官方文档明确"的补充。来源见每条的 source。
OFFICIAL_LIMITS = {
    # Groq 免费层（官方控制台按模型；2026-10 起 gpt-oss-safeguard 降到 3 RPM）
    ("groq", "openai/gpt-oss-20b"): {
        "rpm": 30, "rpd": 1000, "tpm": 8000, "tpd": 200000,
        "daily_reset": "utc", "source": "https://console.groq.com/docs/rate-limits"},
    ("groq", "openai/gpt-oss-safeguard-20b"): {
        "rpm": 3, "rpd": 1000, "tpm": 2000, "tpd": 200000,
        "daily_reset": "utc", "source": "https://console.groq.com/docs/rate-limits"},
    # OpenRouter 免费模型：20 RPM / 50 RPD（充值 $10 后 1000 RPD）
    ("openrouter", "*:free"): {
        "rpm": 20, "rpd": 50, "daily_reset": "utc",
        "source": "https://openrouter.ai/docs/api_reference/limits"},
    # NVIDIA NIM 免费档：40 RPM（按模型独立）
    ("nvidia", "*"): {
        "rpm": 40, "daily_reset": "utc",
        "source": "https://build.nvidia.com/"},
    # Google AI Studio 免费档（2026-11 实测：3.8/3.7/3.6 flash 5 RPM / 20 RPD / 250K TPM）
    ("google", "gemini-3.8-flash"): {
        "rpm": 5, "rpd": 20, "tpm": 250000, "daily_reset": "utc",
        "source": "https://ai.google.dev/gemini-api/docs/rate-limits"},
    ("google", "gemini-3.7-flash"): {
        "rpm": 5, "rpd": 20, "tpm": 250000, "daily_reset": "utc",
        "source": "https://ai.google.dev/gemini-api/docs/rate-limits"},
    ("google", "gemini-3.6-flash"): {
        "rpm": 5, "rpd": 20, "tpm": 250000, "daily_reset": "utc",
        "source": "https://ai.google.dev/gemini-api/docs/rate-limits"},
    ("google", "gemini-3.5-flash"): {
        "rpm": 5, "rpd": 20, "tpm": 250000, "daily_reset": "utc",
        "source": "https://ai.google.dev/gemini-api/docs/rate-limits"},
    # Cohere trial key：20 RPM（chat）/ 1000 次/月 ≈ 33/天 / 100K TPM
    ("cohere", "*"): {
        "rpm": 20, "rpd": 33, "tpm": 100000, "daily_reset": "utc",
        "source": "https://docs.cohere.com/docs/rate-limits"},
}

#: 已知有凭据的平台（DB key_id 为空时仍可作为乐观兜底）。
_KEYED_PLATFORMS = {
    "custom", "nvidia", "groq", "kilo", "ovh", "aihorde", "keenable",
    "aisense", "halx", "parallel", "radeon", "openrouter", "google",
    "cohere", "mistral", "modelscope", "zhipu", "llm7", "siliconflow",
}


def env() -> dict:
    out = {}
    for env_file in (ENV, PRIVATE_ENV):  # 旧版先读，私有分区覆盖
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                val = v.strip()
                if val or k.strip() not in out:
                    out[k.strip()] = val
        except OSError:  # noqa: swallow（env 文件读不到=按未配置处理：同步链把缺配置当默认值兜底，不猜内容）
            continue
    return out


E = env()


def _http_models() -> dict[str, dict]:
    url = E.get("GATEWAY_URL", "http://127.0.0.1:3001/v1").rstrip("/")
    key = E.get("GATEWAY_KEY", "")
    req = urllib.request.Request(f"{url}/models",
                                 headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode())
    except Exception as exc:  # noqa: BLE001
        print(f"! 网关 /models 取不到：{type(exc).__name__}: {exc}",
              file=sys.stderr)
        return {}
    return {str(m.get("id") or ""): m for m in (d.get("data") or [])
            if isinstance(m, dict) and m.get("id")}


def _db_rows() -> list[dict]:
    if not DB.exists():
        raise SystemExit(f"没有上游 DB：{DB}")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "select platform, model_id, display_name, intelligence_rank, "
        "speed_rank, context_window, enabled, supports_tools, key_id, "
        "rpm_limit, rpd_limit, tpm_limit, tpd_limit, monthly_token_budget, "
        "paid_input_per_m, paid_output_per_m, source "
        "from models where enabled=1")]
    con.close()
    return rows


def _recent_stats() -> dict[tuple[str, str], dict]:
    """最近 7 天每个 (平台, 模型) 的请求结果。"""
    if not DB.exists():
        return {}
    since = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    out: dict[tuple[str, str], dict] = {}
    for r in con.execute(
            "select platform, model_id, status, error, latency_ms, created_at "
            "from requests where created_at >= ?", (since,)):
        k = (str(r["platform"]), str(r["model_id"]))
        e = out.setdefault(k, {"ok": 0, "fail": 0, "last": "", "last_ok": "",
                               "last_err": "", "lat": [],
                               "last_age_s": None, "last_ok_age_s": None})
        ts = str(r["created_at"] or "")
        try:
            # FreeLLMAPI 的 created_at 是 **UTC**；用本地 now() 会凭空多出
            # 8 小时时差，把刚刚的失败误判成"6 小时前的旧失败"。
            _now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            age = (_now_utc
                   - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except ValueError:
            age = None
        if str(r["status"]) == "success":
            e["ok"] += 1
            if ts > e["last_ok"]:
                e["last_ok"] = ts
                e["last_ok_age_s"] = age
        else:
            e["fail"] += 1
            if ts > e["last"]:
                e["last"] = ts
                e["last_err"] = str(r["error"] or "")[:240]
                e["last_age_s"] = age
        if r["latency_ms"]:
            e["lat"].append(int(r["latency_ms"]))
    con.close()
    return out


def declared_free(m, provider_spec=None) -> bool:
    """优先遵守模型/供应商的明确收费策略；未知模型可按供应商设为收费。"""
    if isinstance(m, dict) and "free" in m:
        return m.get("free") is True
    strict_default = (isinstance(provider_spec, dict)
                      and provider_spec.get("free_default") is False)
    return not strict_default


def free_for_row(row: dict, model_meta=None, provider_spec=None) -> bool:
    """数据库标价或明确收费策略不能被旧的零价/免费快照覆盖。"""
    for field in ("paid_input_per_m", "paid_output_per_m"):
        value = row.get(field)
        if value in (None, ""):
            continue
        try:
            price = float(value)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(price) or price != 0:
            return False
    return declared_free(model_meta, provider_spec)


def _provider_registry() -> dict:
    try:
        return json.loads((CONFIG / "providers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _load_bmc():
    """复用 build-model-catalog 的 group/proxy 逻辑，避免两套分数漂移。"""
    p = STACK / "scripts" / "build-model-catalog.py"
    spec = importlib.util.spec_from_file_location("_bmc", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rank_maps(rank: dict) -> tuple[dict, dict]:
    exact, byname = {}, {}
    for e in rank.get("entries") or []:
        if not e.get("model"):
            continue
        m = str(e["model"])
        exact[(str(e.get("provider") or ""), m)] = e
        byname.setdefault(m.lower(), e)
    return exact, byname


def _fail_is_newer(recent_fail: bool, recent_ok: bool,
                   age, ok_age) -> bool:
    # 关键：**比较最近一次失败和最近一次成功谁更新**。只看"7 天内有过成功"
    # 会让一个昨天成功、今天全部 5xx 的模型继续标 ok，然后被排到表头——
    # 实测 gemini-3.8-pro 就是这样被反复选中又失败的。
    return bool(recent_fail and (
        not recent_ok
        or (age is not None and ok_age is not None
            and float(age) < float(ok_age))))


def _auth_error_note(last_err: str, *, gateway: bool) -> tuple[str, str] | None:
    """401/403/404 归类；非这类错误返回 None。文案随网关/直连口径不同。"""
    prefix = "网关最近一次" if gateway else "最近一次"
    if "401" in last_err or "403" in last_err:
        return "no_key", f"{prefix} 401/403（密钥/权限）"
    if "404" in last_err:
        return "gone", f"{prefix} 404（模型名不存在）"
    return None


def _new_failure_state(last_err: str, stale_busy: bool,
                       gateway: bool) -> tuple[str, str]:
    """最近一次失败的归因：鉴权错误优先；超时过久按可恢复；否则忙/失败。"""
    auth = _auth_error_note(last_err, gateway=gateway)
    if auth is not None:
        return auth
    if stale_busy:
        return "unlisted", "最近一次失败已超过 6 小时，按可恢复处理"
    if gateway:
        return "busy", "网关最近一次 429/5xx/超时（忙，不是停用）"
    return "busy", "最近一次调用失败（429/5xx/超时）"


def _state_of(row: dict, gw: dict, st: dict) -> tuple[str, str]:
    """返回 (state, note)。state 词表与 model-rank.json 一致。"""
    mid, plat = str(row["model_id"]), str(row["platform"])
    g = gw.get(mid) or {}
    avail = g.get("available")
    last_err = str(st.get("last_err") or "")
    recent_fail = bool(st.get("fail"))
    recent_ok = bool(st.get("ok"))
    # busy 是有保鲜期的：一次 429/超时是"当时忙"，7 天窗口里一直记着
    # 会让模型永久沉底。超过 6 小时没有新失败且没有新成功，按可恢复处理
    # （乐观 alive，运行时冷却仍然会挡住真坏的模型）。
    _age = st.get("last_age_s")
    _ok_age = st.get("last_ok_age_s")
    stale_busy = _age is not None and float(_age) > 6 * 3600
    fail_newer = _fail_is_newer(recent_fail, recent_ok, _age, _ok_age)
    if g and avail is not False:
        if fail_newer:
            # 网关列了它但最近一次是失败：按错误类型判
            return _new_failure_state(last_err, stale_busy, gateway=True)
        return "ok", "网关目录可用"
    if recent_ok and not fail_newer:
        return "unlisted", "网关规范名没列出，但最近一次调用成功"
    # 网关外的鉴权错误优先于"是否新失败"判定。
    auth = _auth_error_note(last_err, gateway=False)
    if auth is not None:
        return auth
    if fail_newer:
        return _new_failure_state(last_err, stale_busy, gateway=False)
    if row.get("key_id") or plat in _KEYED_PLATFORMS or g:
        # 有 key / 网关认识这个平台：乐观（运行时冷却兜底）
        return "unlisted", "有凭据/网关认识，但暂未观测到调用"
    return "no_key", "平台没配密钥（留档）"


def _db_limits(row: dict) -> dict:
    """freeapi.db 里的逐模型限速字段（非法值跳过该字段）。"""
    out: dict = {}
    for k in ("rpm", "rpd", "tpm", "tpd"):
        v = row.get(f"{k}_limit")
        if v is None:
            continue
        try:
            v = int(v)
        except (TypeError, ValueError):  # noqa: swallow（丢这一个限速字段的本地覆盖：该模型其余字段照常入库，上游声明值仍在，冷却逻辑用默认值兜底）
            continue
        if v > 0:
            out[k] = v
    return out


def _official_limits(mid: str, plat: str, out: dict) -> None:
    """官方覆盖：按 (平台, 模型) 精确 → (平台, 通配) 匹配，取更紧的限额。"""
    for (p, pattern), spec in OFFICIAL_LIMITS.items():
        if p != plat:
            continue
        if pattern != "*" and not (pattern == mid or
                                  (pattern.endswith(":free") and mid.endswith(":free"))):
            continue
        for k in ("rpm", "rpd", "tpm", "tpd"):
            if spec.get(k) is None:
                continue
            cur = out.get(k)
            out[k] = min(int(spec[k]), cur) if cur else int(spec[k])
        out.setdefault("daily_reset", spec.get("daily_reset") or "utc")
        out["source"] = spec.get("source") or "freeapi.db"


def _limits_of(row: dict) -> dict:
    """DB + 官方覆盖 → 逐模型限额。返回空 dict = 不限。"""
    mid, plat = str(row["model_id"]), str(row["platform"])
    out = _db_limits(row)
    _official_limits(mid, plat, out)
    if out:
        out.setdefault("daily_reset", "utc")
        out.setdefault("source", "freeapi.db")
        out["scope"] = "model"
        out["as_of"] = TODAY
    return out


# ── 按 kind 的本地排行 ───────────────────────────────────────
_KIND_WEIGHTS = {
    "code":     {"q": .55, "ok": .18, "spd": .10, "tools": .08, "ctx": .04, "quota": .05},
    "review":   {"q": .65, "ok": .15, "ctx": .10, "spd": .03, "quota": .07},
    "research": {"q": .45, "ctx": .20, "ok": .12, "spd": .08, "tools": .10, "quota": .05},
    "plan":     {"q": .60, "ok": .15, "ctx": .12, "spd": .03, "quota": .10},
    "ops":      {"q": .35, "spd": .25, "ok": .22, "quota": .18},
    "chat":     {"q": .40, "spd": .30, "ok": .18, "quota": .12},
}
_FAMILY_BONUS = {
    "code": (("claude", .08), ("gpt-5", .06), ("deepseek", .06),
             ("qwen3.8-max", .06), ("glm-5.3", .05), ("o3", .05), ("o4", .05)),
    "review": (("claude", .08), ("gemini-3.8", .06), ("gpt-5.6", .06),
               ("deepseek-r", .05), ("thinking", .05)),
    "research": (("nemotron", .06), ("dots", .06), ("gemini-3.8", .05),
                 ("sonar", .05)),
    "plan": (("claude", .08), ("gemini-3.8", .06), ("gpt-5.6", .06),
             ("nemotron", .04)),
    "ops": (("flash-lite", .08), ("small", .05), ("lightning", .05)),
    "chat": (("flash-lite", .08), ("haiku", .05), ("small", .05)),
}


def _norm_model(m: str) -> str:
    low = str(m or "").lower().strip()
    for p in ("ddgw/", "tinfoil/", "openai/", "openrouter/", "meta-llama/",
              "nvidia/", "meta/", "google/", "mistralai/", "qwen/",
              "deepseek-ai/", "moonshotai/", "z-ai/", "minimaxai/",
              "stepfun-ai/", "ibm/", "microsoft/", "cohere/", "cloudflare/@cf/",
              "@cf/"):
        if low.startswith(p):
            low = low[len(p):]
    low = low.replace(":free", "")
    low = re.sub(r"[-_.]", "", low)
    return low


def _supply_stats() -> dict:
    try:
        d = json.loads((CONFIG / "model-supply.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for m, e in (d.get("models") or {}).items():
        n = _norm_model(m)
        if not n:
            continue
        cur = out.setdefault(n, {"ok": 0, "calls": 0, "kinds": {}})
        cur["ok"] = max(cur["ok"], float(e.get("ok_rate") or 0))
        cur["calls"] += int(e.get("calls") or 0)
        for k, v in (e.get("kinds") or {}).items():
            kk = cur["kinds"].setdefault(k, {"ok": 0, "calls": 0})
            kk["ok"] = max(kk["ok"], float(v.get("ok_rate") or 0))
            kk["calls"] += int(v.get("calls") or 0)
    return out


def _quality_components(r: dict, n: str, max_rank: int,
                        quality: dict | None) -> tuple[float, float, float, float]:
    """质量/速度/上下文/工具四个归一化分量。

    FLM 的 intelligence_rank 是跨模型综合名次，但对代码/审查会把小模型排高，
    所以用本机 rank 榜单/人工分做第二信号：0.6 本机分 + 0.4 DB 名次分。
    """
    intel = r.get("intelligence_rank")
    iq = (1.0 - (float(intel) - 1.0) / max(1.0, max_rank - 1.0)) if intel else 0.5
    rq = float((quality or {}).get(n) or iq)
    q = 0.6 * rq + 0.4 * iq
    sr = r.get("speed_rank")
    spd = (1.0 - (float(sr) - 1.0) / 9.0) if sr else 0.5
    ctx = min(1.0, max(0.0, (math.log10(max(1, int(r.get("context_window") or 8000)
                                       )) - 3.0) / 3.0))
    tools = 1.0 if r.get("supports_tools") else 0.0
    return q, spd, ctx, tools


def _quota_score(r: dict, lim: dict) -> float:
    """按 rpd/rpm 限额对数折算的配额分；无限额给 1.0。"""
    rpd = lim.get("rpd")
    rpm = lim.get("rpm")
    quota = 1.0
    if rpd is not None:
        quota = min(1.0, math.log10(max(1, int(rpd))) / 3.0)
    elif rpm is not None:
        quota = min(1.0, math.log10(max(1, int(rpm))) / 2.0)
    return quota


def _kind_base_score(kind: str, w: dict, q: float, spd: float, ctx: float,
                     tools: float, quota: float, ok: float, low: str,
                     st: str) -> float:
    """单个 kind 的加权基础分（含家族加成与 busy 折减）。"""
    base = (w.get("q", 0) * q + w.get("spd", 0) * spd
            + w.get("ctx", 0) * ctx + w.get("tools", 0) * tools
            + w.get("quota", 0) * quota + w.get("ok", 0) * ok)
    for fam, bonus in _FAMILY_BONUS.get(kind, ()):
        if fam in low:
            base += bonus
            break
    if st == "busy":
        base *= 0.90    # 当前忙：仍然可用，但不该压过平静的强模型
    return base


def _append_kind_scores(scored: dict, *, r: dict, mid: str, n: str, st: str,
                       max_rank: int, quality: dict | None, supply: dict) -> None:
    """单行模型的质量/配额分，并按各 kind 权重追加进 scored。"""
    q, spd, ctx, tools = _quality_components(r, n, max_rank, quality)
    sup = supply.get(n) or {}
    quota = _quota_score(r, _limits_of(r))
    row = {"model": mid, "provider": str(r["platform"]),
           "state": st,
           "q": round(q, 4), "spd": round(spd, 4),
           "ctx": round(ctx, 4), "tools": tools,
           "quota": round(quota, 4),
           "ok": float(sup.get("ok") or 0.5)}
    low = mid.lower()
    for kind, w in _KIND_WEIGHTS.items():
        ok = float((sup.get("kinds") or {}).get(kind, {}).get("ok")
                   or sup.get("ok") or 0.5)
        base = _kind_base_score(
            kind, w, q, spd, ctx, tools, quota, ok, low, st)
        scored.setdefault(kind, []).append((round(base, 4), row))


def _kind_scores(rows: list[dict], supply: dict,
                 states: dict[tuple[str, str], str] | None = None,
                 quality: dict[str, float] | None = None) -> dict:
    max_rank = max([int(r.get("intelligence_rank") or 0) for r in rows] + [100])
    scored: dict[str, list[tuple[float, dict]]] = {}
    seen: set[str] = set()
    for r in rows:
        mid = str(r["model_id"])
        n = _norm_model(mid)
        if n in seen:      # 同名模型只进一次（供应商兄弟由 policy 组邻接处理）
            continue
        st = (states or {}).get((str(r["platform"]), mid), "")
        if st in ("no_key", "gone"):
            continue       # 这个供应商不可用；同名模型可能还有另一家可用
        seen.add(n)
        _append_kind_scores(
            scored, r=r, mid=mid, n=n, st=st, max_rank=max_rank,
            quality=quality, supply=supply)
    out = {}
    for kind, items in scored.items():
        items.sort(key=lambda t: (-t[0], t[1]["model"]))
        out[kind] = items
    return out


def _catalog_entry(r: dict, old: dict, bmc, gw, stat: dict,
                   provider_models: dict, provider_specs: dict):
    mid, plat = str(r["model_id"]), str(r["platform"])
    score = float(old.get("score") or bmc.proxy_score(mid))
    src = str(old.get("score_src") or "proxy")
    # 家族必须按**名字**归一，不能沿用旧条目的写法：旧表里同一个 qwen
    # 底座出现过 `Qwen3.5-397B-A17B` / `qwen` 两种 family，组内投票
    # 一旦选中长名，`providers.family()` 就会把跨家族盲审拆成两家。
    family = bmc.guess_family(mid)
    group = str(old.get("group") or bmc.group_of(mid))
    state, note = _state_of(r, gw, stat)
    lim = _limits_of(r)
    e = {
        "model": mid, "provider": plat, "group": group,
        "score": round(score, 1), "score_src": src, "family": family,
        "tier": str(old.get("tier") or
                    ("strong" if score >= 43 else "fast" if score <= 36 else "")),
        "free": free_for_row(
            r, provider_models.get((plat, mid)), provider_specs.get(plat)),
        # busy 仍可被选中（_dead 只杀 no_key/gone），但 alive=false 让
        # `_by_pool_group` 把它排到真正平静的模型之后——第一次调用
        # 不该先去撞一个刚 429/超时的模型。
        "alive": state in ("ok", "unlisted"),
        "state": state,
        "probed_at": TODAY,
        # 与 build-model-catalog 的历史口径一致：聚合器目录里的上游标签
        # （custom/electronhub/kilo…）不是 providers.json 注册名，但
        # resolve() 会兜底到网关；source 明确标注它们是目录条目。
        "source": "gateway-catalog",
        "catalog_rank": r.get("intelligence_rank"),
        "speed_rank": r.get("speed_rank"),
        "ctx": r.get("context_window"),
        "tools": bool(r.get("supports_tools")),
        "note": note,
    }
    for k in ("rpm", "rpd", "tpm", "tpd"):
        if lim.get(k):
            e[k] = lim[k]
    if old.get("role_routed"):
        e["role_routed"] = True
    if state == "busy":
        e["busy"] = True
    if state == "no_key":
        e["locked"] = True
    if old.get("last_probe") and state in ("no_key", "gone"):
        e["last_probe"] = old["last_probe"]
    return e, state, lim


def _declared_entry(pname: str, m: dict, old: dict, bmc,
                    spec: dict) -> dict:
    mid = str((m or {}).get("id") or "")
    score = float(old.get("score") or bmc.proxy_score(mid))
    state = "gone" if pname == "magpie" else "unlisted"
    e = {
        "model": mid, "provider": pname,
        "group": str(old.get("group") or bmc.group_of(mid)),
        "score": round(score, 1),
        "score_src": str(old.get("score_src") or "proxy"),
        "family": bmc.guess_family(mid),
        "tier": str(old.get("tier") or ""),
        # 尊重逐模型 free 标记与 provider 的 free_default；正面收费
        # 策略不能被 rank 快照重建为免费。
        "free": declared_free(m, spec),
        "alive": state in ("ok", "unlisted"),
        "state": state,
        "probed_at": TODAY,
        "source": "providers.json",
        "note": ("网关不认这个名字（route_miss）" if pname == "magpie"
                 else "providers.json 声明的模型名，未在网关 DB 目录"),
    }
    if m.get("role_routed"):
        e["role_routed"] = True
    return e


def _build_rank_doc(entries: list[dict], rows: list[dict], gw: dict,
                    limits: dict) -> tuple[dict, list[dict]]:
    # 与 policy.entries() 的排序契约一致：可用优先，再按分数；同 group 相邻。
    buckets: dict[str, list[dict]] = {}
    order: list[str] = []
    for e in entries:
        g = e["group"]
        if g not in buckets:
            buckets[g] = []
            order.append(g)
        buckets[g].append(e)
    flat: list[dict] = []
    for g in sorted(order, key=lambda g: (not any(x["alive"] for x in buckets[g]),
                                          -max(x["score"] for x in buckets[g]), g)):
        flat.extend(sorted(buckets[g], key=lambda x: (not x["alive"], -x["score"])))
    states = {}
    for e in flat:
        states[e["state"]] = states.get(e["state"], 0) + 1
    rank = {
        "_comment": "模型能力排序表（能力优先调用策略的输入）。顺序 = 调用顺序。",
        "_why": "先把真正可路由的模型全部纳入；再按能力/实测稳定性/限额余量排序。",
        "_group_note": "同一个模型在不同供应商下算两个条目，但它们相邻——先换另一家比降级更划算。",
        "_src_note": "score_src=leaderboard/manual 来自公开榜单或人工；proxy 按系列+参数量估。",
        "_coverage": "由 scripts/model-supply-sync.py 从网关目录 + freeapi.db + 本地实测重建。",
        "_state_note": "alive=false 可能是 busy/no_key/gone；busy 仍可被选中（运行时冷却兜底），只是排到平静模型之后；no_key/gone 才会被跳过。",
        "updated": TODAY,
        "entries": flat,
        "difficulty": {"light": 40, "normal": 52, "heavy": 100},
        "_difficulty_note": "难度→分数上限。light 只在 ≤40 的模型里挑最靠上的，normal ≤52（允许 48~51 的强模型），heavy 不设限。",
        "_stats": {
            "db_models": len(rows),
            "rank_entries": len(flat),
            "rank_alive": sum(1 for e in flat if e["alive"]),
            "states": states,
            "gateway_listed": len(gw),
            "limit_models": len(limits),
            "platforms": len({e["provider"] for e in flat}),
        },
    }
    return rank, flat


def _build_kind_doc(rows: list[dict], flat: list[dict], bmc,
                    supply: dict, state_map: dict) -> dict:
    quality: dict[str, float] = {}
    for e in flat:
        n = _norm_model(str(e["model"]))
        quality[n] = max(quality.get(n, 0.0), float(e.get("score") or 0) / 51.0)
    chat_rows = [r for r in rows if bmc.kind_of(str(r["model_id"])) == "chat"]
    kind_raw = _kind_scores(chat_rows, supply, state_map, quality)
    kinds: dict[str, list[str]] = {}
    scores: dict[str, dict] = {}
    for kind, items in kind_raw.items():
        names = [r["model"] for _, r in items][:160]
        kinds[kind] = names
        scores[kind] = {r["model"]: s for s, r in items[:160]}
    return {
        "_comment": "per-kind 模型排行——不同任务类型的调用顺序应该不同。",
        "_synthesis": (
            "多份信号合成：网关 DB intelligence_rank/speed_rank/context/tools；"
            "现有 rank 的榜单/人工分；model-supply.json 的本机实测成功率；"
            "公开榜单家族先验（LMSys Coding Arena 2026 / SWE-bench Verified / "
            "BenchLM coding / Artificial Analysis）。纯 GPU 榜单分不等于本机可用性，"
            "所以实测 ok_rate 与逐模型限额也进权重。"),
        "_weights": _KIND_WEIGHTS,
        "_convention": "kinds.<kind> = 该任务类型的调用顺序（模型名，按 rank 条目名精确匹配；"
                       "同名模型多供应商相邻保持）。表内没有的条目稳定排尾。",
        "as_of": TODAY,
        "kinds": kinds,
        "scores": scores,
    }


def _build_limits_doc(limits: dict) -> dict:
    return {
        "_comment": "逐模型限额（RPM/RPD/TPM/TPD），rateplan 在发请求前消费。",
        "_sources": ["freeapi.db models 表的 rpm/rpd/tpm/tpd",
                     "官方文档覆盖（Groq/OpenRouter/NVIDIA/Google/Cohere）"],
        "_note": "上游多数按模型限速；供应商级 rateplan 只作为摘要，真正的窗口在这里。",
        "updated": TODAY,
        "models": limits,
    }


def _collect_catalog_entries(rows: list[dict], *, bmc, gw: dict,
                             stats: dict, exact: dict, byname: dict,
                             provider_models: dict, provider_specs: dict,
                             limits: dict, state_map: dict,
                             entries: list[dict]) -> set[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    for r in rows:
        mid, plat = str(r["model_id"]), str(r["platform"])
        if (plat, mid) in seen:
            continue
        seen.add((plat, mid))
        if bmc.kind_of(mid) != "chat":
            continue        # embedding / parse / guard 不进 chat 调用链
        old = exact.get((plat, mid)) or byname.get(mid.lower()) or {}
        e, state, lim = _catalog_entry(
            r, old, bmc, gw, stats.get((plat, mid), {}),
            provider_models, provider_specs)
        state_map[(plat, mid)] = state
        if lim:
            limits[f"{plat}::{mid}"] = lim
        entries.append(e)
    return seen


def _collect_declared_entries(provider_specs: dict, *, bmc,
                              exact: dict, byname: dict,
                              state_map: dict,
                              entries: list[dict],
                              seen: set[tuple[str, str]]) -> None:
    for pname, spec in provider_specs.items():
        if pname == "gateway" or not isinstance(spec, dict):
            continue
        for m in spec.get("models") or []:
            mid = str((m or {}).get("id") or "")
            if not mid or (pname, mid) in seen:
                continue
            if bmc.kind_of(mid) != "chat" or m.get("chat") is False:
                continue        # embedding / reward / parse / 显式非 chat 不进调用链
            seen.add((pname, mid))
            old = exact.get((pname, mid)) or byname.get(mid.lower()) or {}
            e = _declared_entry(pname, m, old, bmc, spec)
            state_map[(pname, mid)] = e["state"]
            entries.append(e)


def build() -> tuple[dict, dict, dict]:
    bmc = _load_bmc()
    gw = _http_models()
    rows = _db_rows()
    stats = _recent_stats()
    reg = _provider_registry()
    provider_specs = reg.get("providers") or {}
    provider_models = {
        (pname, str(m.get("id") or "")): m
        for pname, spec in provider_specs.items()
        if isinstance(spec, dict)
        for m in (spec.get("models") or [])
        if isinstance(m, dict) and m.get("id")
    }
    try:
        old_rank = json.loads((CONFIG / "model-rank.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old_rank = {}
    exact, byname = _rank_maps(old_rank)
    supply = _supply_stats()

    entries: list[dict] = []
    limits: dict[str, dict] = {}
    state_map: dict[tuple[str, str], str] = {}
    seen = _collect_catalog_entries(
        rows, bmc=bmc, gw=gw, stats=stats, exact=exact, byname=byname,
        provider_models=provider_models, provider_specs=provider_specs,
        limits=limits, state_map=state_map, entries=entries)
    # providers.json 里显式声明、但网关 DB 目录没有的模型（nous / amd /
    # openrouter 的 :free 名单、magpie 角色路由）。它们不读 DB，但仍是
    # 合法的路由名；漏掉会让 `providers.resolve()` 能解析、rank 表却找不到，
    # 等于把已声明的额度白扔。magpie 的伪模型保留但标 gone：网关不认它，
    # 放成 alive 会让它顶到候选表头（2026-11-12 实测 route_miss）。
    _collect_declared_entries(
        provider_specs, bmc=bmc, exact=exact, byname=byname,
        state_map=state_map, entries=entries, seen=seen)

    rank, flat = _build_rank_doc(entries, rows, gw, limits)
    kind_doc = _build_kind_doc(rows, flat, bmc, supply, state_map)
    limits_doc = _build_limits_doc(limits)
    return rank, limits_doc, kind_doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    rank, limits, kind = build()
    s = rank["_stats"]
    print(f"DB 模型 {s['db_models']} / 网关列出 {s['gateway_listed']} / "
          f"rank {s['rank_entries']}（alive {s['rank_alive']}）")
    print(f"  状态：{s['states']}")
    print(f"  逐模型限额 {s['limit_models']} 条 / 平台 {s['platforms']} 个")
    print(f"  kind：{ {k: len(v) for k, v in kind['kinds'].items()} }")
    if a.dry_run:
        print("(dry-run，未写文件)")
        return 0
    CONFIG.mkdir(parents=True, exist_ok=True)
    for name, doc in (("model-rank.json", rank),
                      ("model-limits.json", limits),
                      ("model-rank-kind.json", kind)):
        p = CONFIG / name
        if p.exists():
            bak = p.with_name(p.name + f".bak-{TODAY}")
            if not bak.exists():
                bak.write_bytes(p.read_bytes())
        p.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n",
                     encoding="utf-8")
        print(f"✓ 写入 {p} ({p.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
