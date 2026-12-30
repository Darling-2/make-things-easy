#!/usr/bin/env python3
"""build-model-catalog.py — 把「所有免费模型」拉成一份完整目录，并重排 rank 表。

为什么要有这个脚本
------------------
以前 model-rank.json 是手工挑的 30 来条。问题是：免费模型池实际有 600+ 个，
手工挑必然漏；而漏掉的那些**不是因为不能用才被漏掉**，只是没人抄进去。
用户的要求很明确：**所有免费的都列进去，当前不可用不等于停用**——
429/502 多半是用的人多，过一阵会恢复，把它删掉等于永久放弃一份额度。

两种"不可用"必须分开
--------------------
| 状态 | 含义 | 处置 |
|---|---|---|
| busy  | 上次探测 429/502/超时 | **留在链里**，排到可用条目之后，冷却到期自然回归 |
| no_key| 平台没配密钥 | 留在目录里、标 locked，排最后（试一次就失败，代价极低） |
| down  | 明确下线（模型被平台删除） | 才允许移出链 |

数据来源（三个，互不替代）
--------------------------
1. FreeLLMAPI 的 /v1/models —— 网关**真的会路由**的名字 + available 标记
2. 网关 SQLite 的 models 表   —— 平台、上下文、是否收费、supports_tools
3. 现有 rank 里的 NVIDIA 名单 —— 2026-11-02 起**不再直连 NIM**：所有模型
                                 （含 nvidia）都经网关转发，这里只继承
                                 名单，不向 integrate.api.nvidia.com 发请求

用法（在树莓派上）
------------------
    python3 scripts/build-model-catalog.py            # 写 config/model-catalog.json + model-rank.json
    python3 scripts/build-model-catalog.py --dry-run   # 只打印统计
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
CONFIG = STACK / "config"
ENV = CONFIG / "stack.env"
PRIVATE_ENV = CONFIG / "private" / "secrets.env"  # 敏感密钥分区：优先于旧版 stack.env
DB = HOME / "free-llm-stack" / "flm-data" / "freeapi.db"
TODAY = date.today().isoformat()
IGNORE_HISTORY = False

# 有密钥的平台 = 网关真的能路由。其余平台在目录里标 locked。
KEYED_PLATFORMS = {"custom", "nvidia", "groq", "kilo", "ovh", "aihorde",
                   "keenable", "aisense", "halx", "parallel", "radeon"}


# ── 环境 ─────────────────────────────────────────────────────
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
        except FileNotFoundError:  # noqa: swallow（两个文件都可缺：缺省按未配置处理）
            continue
        except Exception as exc:  # noqa: BLE001
            # 静默返回空 dict 会让后面的请求全部"没密钥"，排查时看不出根因。
            print(f"  ! 读 {env_file} 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
    return out


E = env()


def http_json(url: str, key: str = "", timeout: int = 25) -> dict:
    hdr = {"Authorization": f"Bearer {key}"} if key else {}
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ── 分类：哪些能 chat，哪些只是 embedding/解析/守卫 ──────────
EMBED_MARKS = ("embed", "nvclip", "nemoretriever", "arctic-embed", "bge-", "e5-")
PARSE_MARKS = ("nemotron-parse", "deplot", "kosmos-2", "synthetic-video-detector",
               "nemotron-4-340b-reward", "ising-calibration")
GUARD_MARKS = ("guard", "content-safety", "topic-control", "prompt-guard", "sea-guard",
               "shieldgemma", "safety")
VISION_ONLY = ("vila", "neva-22b", "fuyu-8b", "phi-3-vision", "llama-3.2-11b-vision",
               "llama-3.2-90b-vision", "minicpm-v")


def kind_of(model_id: str) -> str:
    m = model_id.lower()
    if any(x in m for x in EMBED_MARKS):
        return "embedding"
    if any(x in m for x in PARSE_MARKS):
        return "parse"
    if any(x in m for x in GUARD_MARKS):
        return "guard"
    if any(x in m for x in VISION_ONLY):
        return "vision"
    return "chat"


# ── 打分：没有榜单分时的代理分（透明、可复算）────────────────
# 逻辑：参数量是能力的第一近似（对数），家族口碑给 ±4 的修正。
# 分数区间刻意压在 20~50，**不让代理分盖过榜单分**（榜单条目 46~51）。
FAMILY_BONUS = {
    "claude": 4.0, "gpt-5": 4.0, "gpt-4": 3.0, "o3": 4.0, "o4": 4.0,
    "gemini-3": 3.5, "gemini-2": 2.0, "gemini": 1.5,
    "deepseek-v4": 3.0, "deepseek-r": 2.5, "deepseek": 1.0,
    "kimi": 4.0, "qwen3-max": 4.0, "qwen-max": 4.0, "qwen3": 1.5, "qwen": 1.0,
    "glm-5": 3.5, "glm": 1.5, "nemotron-3-ultra": 4.0, "nemotron-3": 2.5,
    "nemotron": 1.0, "llama-4": 3.0, "llama-3.3": 2.0, "llama-3.1": 1.0,
    "llama": 0.0, "mistral-large": 2.5, "mixtral": 1.0, "mistral": 0.5,
    "command": 2.0, "grok": 3.5, "minimax-m": 2.0, "step": 1.5,
    "poolside": 2.0, "dots": 1.5, "ling": 1.5, "gemma": 1.0, "phi": 0.5,
    "granite": 0.0, "yi": 0.0, "starcoder": -1.0, "codellama": -2.0,
    "codestral": 0.0, "jamba": 0.0, "dbrx": 0.0, "zamba": 0.0,
    "palmyra": 0.5, "sea-lion": 0.0, "solar": 1.0, "jais": 0.0,
}

SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b(?![a-z0-9])")

# 名字里没有参数量的模型（claude-opus / gpt-5.6-luna / kimi-k3…）光靠参数量估分
# 会全部掉到 35 分，把真正强的模型排到二线去。所以先按系列给基准分，
# 只有系列没命中才退回参数量估算。数值口径对齐榜单条目的 20~51 区间。
SERIES_SCORE = [
    ("claude-opus", 50.0), ("claude-sonnet", 48.0), ("claude-haiku", 44.0),
    ("claude", 44.0),
    ("gpt-5.6", 48.0), ("gpt-5.4", 46.0), ("gpt-5", 46.0),
    ("gpt-4.1", 43.0), ("gpt-4o", 42.0), ("gpt-oss-120b", 46.0), ("gpt-oss-20b", 34.0),
    ("o4", 46.0), ("o3", 45.0),
    ("gemini-3.8-pro", 49.0), ("gemini-3.8-flash", 45.0), ("gemini-3.7", 44.0),
    ("gemini-3.6", 43.0), ("gemini-3.5-flash", 42.0), ("gemini-flash-lite", 34.0),
    ("gemini", 42.0),
    ("kimi-k3", 48.0), ("kimi-k2", 44.0), ("kimi", 43.0),
    ("qwen3.8-max", 48.0), ("qwen3-max", 47.0), ("qwen-max", 46.0),
    ("qwen3.8-27b", 44.0), ("qwen3.5-397b", 47.0), ("qwen3-235b", 46.0),
    ("qwen-plus", 41.0), ("qwen", 38.0),
    ("glm-5.3", 46.0), ("glm-5", 44.0), ("glm", 38.0),
    ("deepseek-v4-pro", 47.0), ("deepseek-v4.1", 45.0), ("deepseek-v4", 44.0),
    ("deepseek-r", 43.0), ("deepseek", 40.0),
    ("grok-4", 46.0), ("grok", 42.0),
    ("minimax-m3", 43.0), ("minimax", 40.0),
    ("llama-4", 43.0), ("llama-3.3-70b", 43.0), ("llama-3.1-405b", 42.0),
    ("nemotron-3-ultra", 47.0), ("nemotron-3-super", 44.0),
    ("nemotron-3.5-lightning", 40.0), ("nemotron", 37.0),
    ("mistral-large", 43.0), ("mistral-medium", 39.0), ("mistral-small", 37.0),
    ("mixtral", 36.0), ("mistral", 34.0),
    ("command-a", 42.0), ("command", 38.0),
    ("step-3", 40.0), ("poolside", 41.0), ("dots", 40.0), ("ling-3", 40.0),
    ("mimo", 38.0), ("hermes", 40.0), ("gemma-4-31b", 42.0), ("gemma", 34.0),
    ("phi-4", 36.0), ("phi", 32.0), ("granite", 33.0), ("yi-large", 36.0),
    ("codestral", 36.0), ("starcoder", 28.0), ("codellama", 26.0),
    ("jamba", 32.0), ("dbrx", 34.0), ("zamba", 26.0), ("palmyra", 33.0),
    ("solar", 34.0), ("sea-lion", 26.0), ("muse-glimmer", 38.0),
]


def params_b(model_id: str) -> float | None:
    """从名字里估参数量（B）。`550b-a55b` 取 550（总参数），不是 55。"""
    m = model_id.lower()
    cands = [float(x) for x in SIZE_RE.findall(m)]
    cands = [c for c in cands if 0.3 <= c <= 2000]
    if not cands:
        return None
    # 取最大那个：MoE 名字里同时有总参和激活参，总参才是能力上限
    return max(cands)


def proxy_score(model_id: str) -> float:
    """没有榜单分时的代理分。先按系列，再按参数量，两者取**较高**的那个。

    取较高而不是覆盖：`qwen3.8-27b` 系列分 44，参数量分只有 34——按系列更准；
    而 `llama-3.1-nemotron-51b` 系列没命中，参数量给 36 也合理。
    """
    import math
    low = model_id.lower()
    series = None
    for key, val in SERIES_SCORE:
        if key in low:
            series = val
            break
    p = params_b(model_id) or 7.0
    size_based = 26.0 + 6.0 * math.log10(max(p, 0.5))
    bonus = 0.0
    for fam, b in FAMILY_BONUS.items():
        if fam in low:
            bonus = max(bonus, b)
            break
    size_based += bonus
    base = max(series or 0.0, size_based) if series else size_based
    return round(min(50.0, max(20.0, base)), 1)


# ── 数据源 ───────────────────────────────────────────────────
def gateway_models() -> dict:
    """网关 /v1/models：id → {available, reason}。"""
    try:
        d = http_json(E.get("GATEWAY_URL", "http://127.0.0.1:3001/v1").rstrip("/") + "/models",
                      E.get("GATEWAY_KEY", ""))
        return {m["id"]: m for m in d.get("data", []) if m.get("id")}
    except Exception as exc:  # noqa: BLE001
        print(f"! 网关取不到模型列表：{exc}", file=sys.stderr)
        return {}


def db_models() -> list[dict]:
    """网关 SQLite：平台/上下文/是否收费/tools。"""
    if not DB.exists():
        print(f"! 没有 {DB}", file=sys.stderr)
        return []
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "select platform, model_id, display_name, intelligence_rank, context_window,"
        " enabled, paid_input_per_m, paid_output_per_m, supports_tools, source"
        " from models")]
    con.close()
    return rows


def read_rank() -> tuple[dict, str]:
    """读一次现有 rank 表，供 nim_models() / load_curated() 共用。

    同一份文件读两遍既慢，也可能出现"第一次成功第二次失败"的假象。
    错误文本不在这里打印：两个调用方的提示语不同，由各自决定怎么报。
    """
    try:
        return json.loads((CONFIG / "model-rank.json").read_text(encoding="utf-8")), ""
    except Exception as exc:  # noqa: BLE001
        return {}, f"{type(exc).__name__}: {exc}"


def nim_models(d: dict, err: str = "") -> list[dict]:
    """NVIDIA 模型名单，**不再直连 NIM**。

    2026-11-02 起注册表声明 `egress: gateway`：nvidia 的模型名也经网关
    转发，直连 NIM 已删除。这里从现有 rank 表读 nvidia 条目作为名单种子
    （保留已经实测可用的模型），不发任何外部请求。新模型从网关 SQLite
    目录进来；网关没列但能路由的名字由运行时探活兜底。
    """
    if err:
        print(f"! 读取现有 rank 的 nvidia 名单失败：{err}", file=sys.stderr)
        return []
    return [{"model_id": str(e["model"]), "display_name": str(e["model"]),
             "owned_by": "nvidia"}
            for e in (d.get("entries") or [])
            if str(e.get("provider") or "") == "nvidia" and e.get("model")]


# ── 组装 ─────────────────────────────────────────────────────
def load_curated(d: dict, err: str = "") -> tuple[dict, dict, dict]:
    """现有 rank 表里**人工/榜单**给过的分。

    只认两类，其余一律重算：
    - 带 `source` 字段的是本脚本上次生成的条目 → 不算 curated（否则代理分会自我固化，
      第一次算错就永远错）
    - 没有 `source` 的老条目 → 人工/榜单分，保留

    返回 (按 (provider,model) 索引, 按模型名索引, 探测历史)。
    第三个是**本脚本自己生成过的条目**（有 `source` 字段）里带 `probed_at` 的，
    用来在重建时把实测结果搬过去——否则每天重建一次就把昨晚探活的结论全冲掉，
    表永远停在"目录标记"的水平上。
    """
    exact: dict = {}
    byname: dict = {}
    history: dict = {}
    if err:
        # 读不到旧表就退化成"没有榜单分"，全是 proxy 分——不说出来的话，
        # 重建出来的表看起来正常，实际把实测结果全丢了。
        print(f"  ! 读 {CONFIG / 'model-rank.json'} 失败，本次按空表重建：{err}",
              file=sys.stderr)
        return exact, byname, history
    for e in d.get("entries") or []:
        if not e.get("model") or e.get("score") is None:
            continue
        key = (str(e.get("provider")), str(e["model"]))
        if e.get("source"):
            if e.get("probed_at"):
                history[key] = e
            continue
        exact[key] = e
        byname[str(e["model"]).lower()] = e
    return exact, byname, history


def declared_free(m) -> bool:
    """providers.json 声明里该模型是否免费：未写默认 True，显式 false 保留。"""
    return bool((m or {}).get("free", True))


def _gateway_catalog(rows: list[dict], gw: dict,
                     seen: set[tuple[str, str]]) -> list[dict]:
    out: list[dict] = []
    # 1) 网关目录（含付费的也记，但标 paid，方便以后要不要接）
    for r in rows:
        mid, plat = str(r["model_id"]), str(r["platform"])
        if (plat, mid) in seen:
            continue
        seen.add((plat, mid))
        g = gw.get(mid) or {}
        free = not (r.get("paid_input_per_m") or 0) and not (
            r.get("paid_output_per_m") or 0)
        keyed = plat in KEYED_PLATFORMS
        if not keyed:
            state = "no_key"
        elif g and g.get("available"):
            state = "ok"
        elif g:
            state = "busy"
        else:
            # 网关 /v1/models 是**去重后的规范名列表**，不是全部可路由名。
            # 实测：`nvidia/nemotron-3-ultra-550b-a55b` 不在列表里，但调用成功；
            # 平台有 key 就说明这条路可能通，按乐观处理，让运行时冷却兜底。
            state = "unlisted"
        out.append({
            "model": mid, "provider": plat, "kind": kind_of(mid),
            "free": free, "state": state, "locked": not keyed,
            # 免费额度的硬上限。最紧的有 rpd=20（一天 20 次）、rpm=1（一分钟 1 次），
            # 不看这两个就会一头撞 429。带上它们，选型时才能避开已经打满的。
            "rpm": r.get("rpm_limit"), "rpd": r.get("rpd_limit"),
            "ctx": r.get("context_window"), "tools": bool(r.get("supports_tools")),
            "catalog_rank": r.get("intelligence_rank"),
            "display": r.get("display_name"), "src": "gateway-catalog",
            "note": (g.get("unavailable_reason") or "") if g
            else "网关只列规范名，这个名字没列出来",
        })
    return out


def _nim_catalog(nim: list[dict],
                 seen: set[tuple[str, str]]) -> list[dict]:
    out: list[dict] = []
    # 2) NVIDIA 名单（从现有 rank 继承；请求仍经网关，不再直连 NIM）
    for m in nim:
        mid = m["model_id"]
        if ("nvidia", mid) in seen:
            continue
        seen.add(("nvidia", mid))
        out.append({
            "model": mid, "provider": "nvidia", "kind": kind_of(mid),
            "free": True, "state": "ok", "locked": False, "ctx": None,
            "tools": False, "catalog_rank": None, "display": m["display_name"],
            "src": "nvidia-seed",
            "note": "NVIDIA 模型名经本地网关转发（直连已停用）",
        })
    return out


def _provider_catalog(reg: dict,
                      seen: set[tuple[str, str]]) -> list[dict]:
    out: list[dict] = []
    # 3) AMD / Nous 来自 providers.json 的显式声明
    for pname, spec in (reg.get("providers") or {}).items():
        if pname in ("gateway", "nvidia"):
            continue
        for m in spec.get("models") or []:
            mid = str(m.get("id") or "")
            if not mid or (pname, mid) in seen:
                continue
            seen.add((pname, mid))
            out.append({
                "model": mid, "provider": pname,
                "kind": "chat" if m.get("chat", True) else "other",
                # providers.json 声明可显式标 free:false（占位/收费示例）；
                # 未写默认 True，保持已声明免费名单的旧口径。
                "free": declared_free(m),
                "state": "busy" if m.get("busy") else "ok",
                "locked": False, "ctx": None, "tools": False,
                "catalog_rank": None,
                # role_routed：路由型选择器（magpie 主供伪模型）的声明位。
                # 它的 score 是置顶分不是能力分，难度上限对它不适用——
                # 不传下去的话，每次重建都会把豁免冲掉（policy._eligible 静默收紧）。
                "role_routed": bool(m.get("role_routed")),
                "display": mid, "src": "providers.json", "note": m.get("note", ""),
            })
    return out


def _rank_entry_base(c: dict, curated: dict, curated_byname: dict):
    mid, plat = c["model"], c["provider"]
    cur = curated.get((plat, mid)) or curated_byname.get(mid.lower())
    if cur:
        score = float(cur["score"])
        src = cur.get("score_src", "leaderboard")
        family = cur.get("family") or mid.split("/")[0]
        tier = cur.get("tier") or ""
    else:
        score = proxy_score(mid)
        src = "proxy"
        family = guess_family(mid)
        tier = "strong" if score >= 43 else "fast" if score <= 36 else ""
    e = {
        "model": mid, "provider": plat, "group": group_of(mid),
        "score": score, "score_src": src, "family": family,
        "tier": tier,
        # `free` = **厂商挂牌价是否为 0**，不是我们的账单。
        # 网关的 paid_input_per_m/paid_output_per_m 只被 analytics 用来算
        # est_savings（"按挂牌价买要花多少"）。实测 11 个密钥全是免费档，
        # 走网关不产生费用。这个字段留给 `policy.free_only` 这个**默认关**
        # 的开关用，平时只作展示。
        "free": bool(c.get("free", True)),
        "alive": c["state"] in ("ok", "unlisted"),
        "state": c["state"],
        "probed_at": (cur or {}).get("probed_at", TODAY if c["state"] == "ok" else ""),
        "source": c["src"],
    }
    if cur and cur.get("last_probe"):
        e["last_probe"] = cur["last_probe"]
    if c["locked"]:
        e["locked"] = True
        e["note"] = "平台没配密钥：留档，不删（配了 key 立刻可用）"
    elif c["state"] == "busy":
        e["busy"] = True
        e["note"] = "当前不可用（429/502/超时）——不是停用，冷却后自动回归"
    return e


def _apply_rank_history(e: dict, h: dict) -> None:
    # 实测历史优先于目录标记：探测过的条目，state/alive 以探测为准。
    e["alive"] = bool(h.get("alive"))
    e["state"] = str(h.get("state") or e["state"])
    e["probed_at"] = h.get("probed_at") or e["probed_at"]
    for k in ("last_probe", "latency_s", "busy", "gone", "locked"):
        if h.get(k) is not None:
            e[k] = h[k]
    if h.get("note"):
        e["note"] = h["note"]
    if e["state"] in ("busy", "gone"):
        e["alive"] = False


def _rank_entry(c: dict, curated: dict, curated_byname: dict,
                history: dict) -> dict:
    e = _rank_entry_base(c, curated, curated_byname)
    h = history.get((c["provider"], c["model"]))
    if h:
        _apply_rank_history(e, h)
    if c.get("ctx"):
        e["ctx"] = c["ctx"]
    if c.get("role_routed"):
        e["role_routed"] = True
    # 额度上限只在真有值时才写，避免给 600 多条加上一堆 null
    if c.get("rpm"):
        e["rpm"] = c["rpm"]
    if c.get("rpd"):
        e["rpd"] = c["rpd"]
    return e


def _group_and_sort_entries(entries: list[dict]) -> list[dict]:
    # 同模型的多个供应商要相邻（policy 以 group 为排序单位，这里先按 group 聚一下）
    order: list[str] = []
    buckets: dict[str, list[dict]] = {}
    for e in entries:
        g = e["group"]
        if g not in buckets:
            buckets[g] = []
            order.append(g)
        buckets[g].append(e)
    flat: list[dict] = []
    # 文件里的顺序与 policy.entries() 的排序契约保持一致：**可用优先，再按分数**。
    # 不然人打开 json 看到的第一条是个 busy 的 502 模型，会以为表坏了。
    for g in sorted(order, key=lambda g: (
            not any(x["alive"] for x in buckets[g]),
            -max(x["score"] for x in buckets[g]), g)):
        flat.extend(sorted(buckets[g],
                           key=lambda x: (not x["alive"], -x["score"])))
    return flat


def build() -> tuple[dict, dict]:
    gw = gateway_models()
    rows = db_models()
    old_rank, old_err = read_rank()
    nim = nim_models(old_rank, old_err)
    curated, curated_byname, history = load_curated(old_rank, old_err)
    if IGNORE_HISTORY:
        history = {}

    seen: set[tuple[str, str]] = set()
    catalog = _gateway_catalog(rows, gw, seen)
    catalog.extend(_nim_catalog(nim, seen))
    # 3) AMD / Nous 来自 providers.json 的显式声明
    try:
        reg = json.loads((CONFIG / "providers.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（providers.json读坏按空注册表，目录只含网关与NIM来源）
        reg = {}
    catalog.extend(_provider_catalog(reg, seen))

    # ── rank 表：所有 kind=chat 的条目都进链（含 busy / no_key）──
    entries: list[dict] = []
    for c in catalog:
        if c["kind"] != "chat":
            continue
        entries.append(_rank_entry(c, curated, curated_byname, history))
    entries.sort(key=lambda x: (-x["score"], x["provider"], x["model"]))
    flat = _group_and_sort_entries(entries)
    stats = summarize(catalog, flat)
    rank = {
        "_comment": "模型能力排序表（能力优先调用策略的输入）。顺序 = 调用顺序。",
        "_why": "用户要求'功能最强优先'：先调最强，连续撞墙且冷却后仍不行就换同模型的另一供应商，没有就下一个模型。",
        "_group_note": "同一个模型在不同供应商下算两个条目（模型+供应商=1个），但它们相邻——能力相同，先试另一家比降级更划算。",
        "_src_note": "score_src=leaderboard 是公开榜单分；proxy 是按参数量+家族估的代理分（见 scripts/build-model-catalog.py 的 proxy_score）。",
        "_coverage": "本表由 scripts/build-model-catalog.py 从网关目录 + 现有 NVIDIA 名单 + providers.json 生成，覆盖全部免费 chat 模型；所有请求经网关。",
        "_state_note": "alive=false 有两种含义，看 state 字段：busy=当前 429/502（**不是停用**，冷却后自动回归）；no_key=平台没配密钥（留档，配了就能用）。只有模型被平台真正下线才该删除。",
        "updated": TODAY,
        "entries": flat,
        "difficulty": {"light": 40, "normal": 52, "heavy": 100},
        "_difficulty_note": "难度→分数上限。light 只在 ≤40 的模型里挑最靠上的，normal ≤52（允许 48~51 的强模型），heavy 不设限。",
        "_stats": stats,
    }
    catalog_doc = {
        "_comment": "全部免费模型目录（含不能 chat 的 embedding/parse/guard）。rank 表只收 kind=chat 的部分。",
        "_sources": ["FreeLLMAPI /v1/models", "freeapi.db models 表", "现有 rank 的 NVIDIA 名单（经网关转发）", "providers.json"],
        "updated": TODAY,
        "_state_legend": {
            "ok": "网关标记可用",
            "busy": "平台有 key，但当前 429/502/超时——过一阵会恢复",
            "no_key": "平台没配密钥，留档",
            "unlisted": "平台有 key，但网关 /v1/models 没列这个名（去重后的规范名列表，不代表不能调）",
        },
        "stats": stats,
        "models": catalog,
    }
    return rank, catalog_doc

def guess_family(mid: str) -> str:
    low = mid.lower()
    for fam in ("claude", "gpt-5", "gpt-4", "gpt-oss", "gemini", "deepseek", "kimi",
                "qwen", "glm", "nemotron", "llama", "mistral", "mixtral", "gemma",
                "phi", "granite", "yi", "grok", "minimax", "step", "poolside",
                "dots", "ling", "mimo", "solar", "command", "codestral", "starcoder",
                "jamba", "dbrx", "zamba", "palmyra", "sea-lion", "nemoguard"):
        if fam in low:
            return fam
    return low.split("/")[0] if "/" in low else low


def group_of(mid: str) -> str:
    """同 group = 同一个底座模型（不同供应商）。去掉供应商前缀后归一。"""
    low = mid.lower().strip()
    # openrouter/：magpie 暴露的模型 id 带 provider 前缀（openrouter/<vendor id>），
    # 剥掉才能与 llmhub 同底座模型同组（同模型不同供应商必须相邻）。
    for p in ("ddgw/", "tinfoil/", "openai/", "openrouter/", "meta-llama/", "nvidia/", "meta/",
              "google/", "mistralai/", "qwen/", "deepseek-ai/", "moonshotai/",
              "z-ai/", "minimaxai/", "stepfun-ai/", "ibm/", "microsoft/", "cohere/",
              "cloudflare/@cf/", "@cf/"):
        if low.startswith(p):
            low = low[len(p):]
    low = low.replace("_", "-").replace(":", "-")
    low = re.sub(r"-(instruct|it|chat|preview|latest)$", "", low)
    low = re.sub(r"-v\d+(\.\d+)*$", "", low)
    # 归一掉 - 和 .：`qwen-3.5-397b-a17b` 与 `qwen3.5-397b-a17b` 是同一个模型，
    # 不归一就会被拆成两个 group，同模型的另一家供应商就不再相邻了。
    return re.sub(r"[-.]", "", low)


def summarize(catalog: list[dict], entries: list[dict]) -> dict:
    from collections import Counter
    kinds = Counter(c["kind"] for c in catalog)
    states = Counter(c["state"] for c in catalog)
    per_plat = Counter(c["provider"] for c in catalog)
    return {
        "catalog_total": len(catalog),
        "kinds": dict(kinds),
        "states": dict(states),
        "rank_entries": len(entries),
        "rank_alive": sum(1 for e in entries if e["alive"]),
        "rank_busy": sum(1 for e in entries if e.get("busy")),
        "rank_locked": sum(1 for e in entries if e.get("locked")),
        "platforms": dict(per_plat.most_common()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ignore-history", action="store_true",
                    help="丢掉上次的实测结果，纯按目录标记重建（排障用）")
    a = ap.parse_args()
    global IGNORE_HISTORY
    IGNORE_HISTORY = a.ignore_history
    rank, cat = build()
    s = rank["_stats"]
    print(f"目录 {s['catalog_total']} 条 / 平台 {len(s['platforms'])} 个")
    print(f"  kind: {s['kinds']}")
    print(f"  state: {s['states']}")
    print(f"rank 条目 {s['rank_entries']}（alive {s['rank_alive']} / busy {s['rank_busy']} / locked {s['rank_locked']}）")
    if a.dry_run:
        print("(dry-run，未写文件)")
        return 0
    for name, doc in (("model-catalog.json", cat), ("model-rank.json", rank)):
        p = CONFIG / name
        if p.exists():
            bak = p.with_name(p.name + f".bak-{TODAY}")
            if not bak.exists():
                bak.write_bytes(p.read_bytes())
        p.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"✓ 写入 {p} ({p.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
