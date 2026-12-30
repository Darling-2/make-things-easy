#!/usr/bin/env python3
"""每家上游的显式限速计划（rateplan）——声明了就必须真的拦得住，且绝不误伤主路径。

这个文件钉八件事：
  [A] plan_for/resolve_key：label 层计划直接命中；per-model 覆盖生效且
      **不与供应商级叠加**；没计划的键兜底到 gateway；
  [B] rpm 60s 滑窗：打满判定 + wait_s 从最老一行滑出窗口的时点算出来；
  [C] rpd 的重置语义：rolling24 只数 24h 内的行，utc 按当日窗口；
  [D] tpm：tokens 从账本 in_tok/out_tok 求和；
  [E] 出口硬闸：拦下要返回 `__ERROR__ RATEPLAN cool=N…`、要在账本记
      local=1 的一笔（不占上游额度但可审计）；
  [F] probe 与普通请求同样经过付费和额度硬闸；
  [G] Retry-After 头解析（秒/HTTP-date/垃圾）；
  [H] policy.fail 的 cool=N 精确冷却（上游给了就不再跳猜测阶梯）；
  [I] _is_down 认 RATEPLAN 为"该换人"；
  [J] supply.learn 跳过 local 行（没发上游的"调用"学不出节奏）；
  [K] order_penalty 把打满的压到最后、不打满的零扰动；
  [L] 诚实口径：账本空 = None（不是 0）；有账本但这个键没用过 = 0。
全程临时文件，不调模型、不碰真实账本。
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import queue
import threading
import uuid
import sys
import tempfile
import time
from email.utils import formatdate

# 冷却阶梯带 ±20% jitter（policy.fail 的防惊群设计）。单独跑这个文件时
# 必须关掉，否则"5xx → 第 1 档 45s"这类**精确值**断言会随机落在 36-54。
# run-local.py 已经统一设了 0；这里补上是为了 `python3 tests/test-rateplan.py`
# 也能稳定复现——测试不该依赖"恰好抽中 45"。
os.environ.setdefault("AGENT_STACK_SUPPLY_JITTER", "0")
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = tempfile.mkdtemp(prefix="rateplan-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_ROOT"] = str(Path(tmp) / "agent-stack")
os.environ["AGENT_STACK_SUPPLY_FILE"] = str(Path(tmp) / "model-supply.json")
PLAN_FILE = Path(tmp) / "rateplan.json"
os.environ["AGENT_STACK_RATEPLAN_FILE"] = str(PLAN_FILE)

PLAN = {"providers": {
    "nvidia": {"rpm": 2, "rpd": None, "daily_reset": "utc"},
    "groq": {"rpm": 5, "daily_reset": "utc"},
    "openrouter": {"rpm": None, "rpd": 3, "daily_reset": "rolling24"},
    "kilo": {"rpm": 10, "models": {"special-model": {"rpm": 1}}},
    "tok": {"tpm": 100},
    "strainp": {"rpm": 100},
    "calmp": {"rpm": 100},
    "pacep": {"rpm": None, "rpd": 50, "daily_reset": "utc"},
    "pacep24": {"rpm": None, "rpd": 50, "daily_reset": "rolling24"},
}}
PLAN_FILE.write_text(json.dumps(PLAN), encoding="utf-8")

from agent_stack.gateways import model as llm_mod         # noqa: E402
from agent_stack.gateways.model import gateway as gw      # noqa: E402
from agent_stack.gateways.model import attempts as attempts_mod  # noqa: E402
from agent_stack.gateways.model import policy             # noqa: E402
from agent_stack.gateways.model import rateplan           # noqa: E402
from agent_stack.gateways.model import supply             # noqa: E402
from agent_stack.gateways.model import usage              # noqa: E402

LEDGER = usage.LEDGER
NOW = time.time()


def row(ts: float, model: str, prov: str, *, ok: int = 1, err: str = "",
        in_tok: int = 0, out_tok: int = 0, local: int = 0) -> None:
    usage.STORE.append(LEDGER, {
        "ts": int(ts), "model": model, "prov": prov, "agent": "t",
        "kind": "chat", "ok": ok, "ms": 900, "err": err,
        "probe": 0, "in_tok": in_tok, "out_tok": out_tok, "local": local,
        "token_usage_known": True,
    })


try:
    # ── [L] 诚实口径（先做：账本还空着）──────────────────────
    print("\n[L] 诚实口径：读不到写 null，不是 0")
    s = rateplan.snapshot("nvidia")
    check("账本为空 → 用量全 None（不是 0）",
          s["r60"] is None and s["r_day"] is None, str(s))
    row(NOW - 30, "别的模型", "别的家")
    s = rateplan.snapshot("nvidia")
    check("有账本但这个键没用过 → 0（事实）",
          s["r60"] == 0 and s["r_day"] == 0, str(s))
    row(NOW - 30, "m-loc", "nvidia", local=1, err="__ERROR__ RATEPLAN cool=30s x")
    s = rateplan.snapshot("nvidia")
    check("local=1 的行不占额度（没发上游）", s["r60"] == 0, str(s))

    # ── [A] plan_for / resolve_key ──────────────────────────
    print("\n[A] 计划解析：label 命中 / per-model 覆盖 / 兜底")
    p, key = rateplan.plan_for("x", "groq")
    check("label 层计划直接命中（groq）", key == "groq" and p.get("rpm") == 5,
          f"{key} {p}")
    p, key = rateplan.plan_for("special-model", "kilo")
    check("per-model 覆盖生效（rpm=1 且标记 model_scope）",
          key == "kilo" and p.get("rpm") == 1 and p.get("_model_scope"),
          f"{key} {p}")
    p, key = rateplan.plan_for("special-model", "kilo")
    check("覆盖不带上层的 rpm（不叠加）", "rpm" in p and p["rpm"] == 1, str(p))
    p, key = rateplan.plan_for("whatever-model", "kilo")
    check("同键无覆盖的模型用供应商级计划（rpm=10）",
          key == "kilo" and p.get("rpm") == 10, f"{key} {p}")
    check("标签没计划 → 解析真实供应商（兜底 gateway）",
          rateplan.resolve_key("m", "nowhere-label") == "gateway",
          rateplan.resolve_key("m", "nowhere-label"))
    p, key = rateplan.plan_for("m", "nowhere-label")
    check("gateway 没计划 → 不拦（空计划、空键）", p == {} and key == "",
          f"{p} {key}")

    # ── [B] rpm 滑窗 ────────────────────────────────────────
    print("\n[B] rpm：60s 滑窗打满判定 + wait 从最老一行算")
    row(NOW - 90, "mn1", "nvidia")            # 窗口外：不该计数
    row(NOW - 40, "mn2", "nvidia")
    row(NOW - 39, "mn3", "nvidia")            # 窗口内第 2 行 → rpm=2 打满
    v = rateplan.check("mn9", "nvidia", now=NOW)
    check("打满 → 1 条违规", len(v) == 1, str(v))
    check("违规字段齐全（limit/cap/used）",
          v and v[0]["limit"] == "rpm" and v[0]["cap"] == 2
          and v[0]["used"] == 2, str(v))
    check("wait_s = 最老一行滑出窗口的时点（≈20s）",
          v and abs(v[0]["wait_s"] - 20.0) <= 3.0, str(v))
    row(NOW - 38, "mn4", "nowhere-x")         # 干扰行：别家不计数
    v = rateplan.check("mn9", "nvidia", now=NOW)
    check("别家的行不进本家窗口", len(v) == 1, str(v))
    v = rateplan.check("groq-m", "groq", now=NOW)
    check("没打满 → 空违规", v == [], str(v))

    # ── [C] rpd 重置语义 ────────────────────────────────────
    print("\n[C] rpd：rolling24 只数窗内；utc 按当日")
    for i in range(3):
        row(NOW - 100 - i, f"or{i}", "openrouter")
    v = rateplan.check("orm", "openrouter", now=NOW)
    check("rolling24：3 条都在 24h 内 → rpd=3 打满",
          len(v) == 1 and v[0]["limit"] == "rpd" and v[0]["used"] == 3, str(v))
    check("rolling24 的 wait ≈ 最老一行滑出的 24h 点",
          v and v[0]["wait_s"] > 86000, str(v))
    row(NOW - 90000, "or-old", "openrouter")  # 25h 前：滑窗外
    v = rateplan.check("orm", "openrouter", now=NOW)
    check("25h 前的行不进 rolling24 窗口（仍是 3 条在窗内 → 打满不变）",
          len(v) == 1 and v[0]["used"] == 3, str(v))

    # ── [D] tpm tokens 求和 ─────────────────────────────────
    print("\n[D] tpm：tokens 从 in_tok/out_tok 求和")
    row(NOW - 30, "tm1", "tok", in_tok=40, out_tok=20)
    row(NOW - 20, "tm2", "tok", in_tok=40, out_tok=20)   # 60×2 = 120 ≥ 100
    v = rateplan.check("tmx", "tok", now=NOW)
    check("tpm 120/100 打满", len(v) == 1 and v[0]["limit"] == "tpm"
          and v[0]["used"] == 120 and v[0]["cap"] == 100, str(v))

    # ── [E] 出口硬闸 ────────────────────────────────────────
    print("\n[E] gate：拦下要出账（local=1），错误串带 cool=")
    before = len(usage.rows(None))
    why = rateplan.gate("mn9", "nvidia", agent="t", kind="chat")
    check("窗口满且等待超上限 → 拦下", why is not None and "RATEPLAN" in why,
          str(why))
    check("错误串带精确冷却 cool=", "cool=" in str(why), str(why))
    rows_now = usage.rows(None)
    check("账本多了一笔", len(rows_now) == before + 1, str(len(rows_now)))
    last = rows_now[-1] if rows_now else {}
    check("那一笔 local=1、err 类别 RATEPLAN、ok=0",
          last.get("local") == 1 and last.get("err") == "RATEPLAN"
          and not last.get("ok"), str(last))
    check("记账键是解析后的供应商（nvidia）", last.get("prov") == "nvidia",
          str(last))
    why2 = rateplan.gate("groq-m", "groq", agent="t", kind="chat")
    check("窗口没满 → 放行（None）", why2 is None, str(why2))

    print("\n[F] probe 请求同样过闸")
    c = gw._Client("http://127.0.0.1:9", "k", "nvidia")
    c._post = lambda *a, **k: ("pong", 1, 1)   # 假 HTTP：只验闸这层
    out = c.post("mn9", [], 4, 5, 0.2, probe=False, agent="t")
    check("普通请求被闸拦（RATEPLAN 前缀）", out.startswith(gw.RATEPLAN_MARK),
          out[:60])
    out = c.post("mn9", [], 4, 5, 0.2, probe=True, agent="health")
    check("探活请求同样被限额闸拦截", out.startswith(gw.RATEPLAN_MARK), out[:60])

    # ── [G] Retry-After 解析 ────────────────────────────────
    print("\n[G] Retry-After：秒 / HTTP-date / 垃圾")
    check("纯秒数", gw._retry_after_s("17") == 17, str(gw._retry_after_s("17")))
    check("垃圾 = 0（回退阶梯）", gw._retry_after_s("soon") == 0)
    check("空 = 0", gw._retry_after_s("") == 0)
    check("None = 0", gw._retry_after_s(None) == 0)
    d = formatdate(time.time() + 30, usegmt=True)
    got = gw._retry_after_s(d)
    check("HTTP-date ≈ 30s", 20 <= got <= 45, f"{d} → {got}")
    check("负数不是合法头 → 0（回退阶梯）", gw._retry_after_s("-5") == 0)

    # ── [H] policy.fail 的 cool= 精确冷却 ───────────────────
    print("\n[H] fail：cool=N 精确冷却，不再跳猜测阶梯")
    w = policy.fail("coolm", "nvidia", "__ERROR__ HTTP 429 cool=17: x")
    check("429 带 cool → 恰好 17s（不是阶梯 180）", w == 17, str(w))
    w = policy.fail("coolm", "nvidia", "__ERROR__ RATEPLAN cool=50s nvidia rpm")
    check("RATEPLAN 带 cool → 恰好 50s", w == 50, str(w))
    w = policy.fail("coolm", "nvidia", "__ERROR__ HTTP 429: 纯 429")
    check("429 无 cool → 自适应间距（学习不到退 45s，clamp 15-120）",
          15 <= w <= 120, str(w))
    w = policy.fail("coolm2", "nvidia", "__ERROR__ HTTP 502: x")
    check("5xx → 普通阶梯第 1 档（45s）", w == 45, str(w))
    # llmhub 的限流回执：("usage limit resets in ~6 min")。必须按上游说的
    # 精确冷却，而不是 45 秒后又把同一个模型选回来、再撞一次。
    w = policy.fail("coolm4", "nvidia",
                    "__ERROR__ llmhub rate-limited every one of 3 attempts — "
                    "its usage limit resets in ~6 min.")
    check("上游说 resets in ~6 min → 精确冷却 360s", w == 360, str(w))

    # ── [I] _is_down 认 RATEPLAN ────────────────────────────
    print("\n[I] _is_down：RATEPLAN = 该换人")
    check("RATEPLAN → True（换一家没打满的有意义）",
          llm_mod._is_down("__ERROR__ RATEPLAN cool=20s nvidia rpm 2/2 已满"),
          "")
    check("STOPPED → False（自家闸门，不怪模型）",
          not llm_mod._is_down(gw.STOPPED_MARK + " 停止中"), "")
    check("HTTP 429 → True（回归）", llm_mod._is_down("__ERROR__ HTTP 429: x"),
          "")
    check("参数错误 → False（回归）",
          not llm_mod._is_down("__ERROR__ ValueError: bad"), "")

    # ── [J] supply.learn 跳过 local 行 ──────────────────────
    print("\n[J] learn：local 行不进学习集")
    row(NOW - 50, "lm", "nvidia", ok=1)                      # 真实 1 次
    row(NOW - 45, "lm", "nvidia", ok=0, local=1,
        err="__ERROR__ RATEPLAN cool=40s x")                 # 闸拦的，不算
    r = supply.learn(window_h=1)
    e = (supply.state().get("models") or {}).get("lm") or {}
    check("learn 成功且只学到 1 次真实调用",
          r.get("ok") and e.get("calls") == 1 and e.get("ok") == 1,
          f"{r} {e}")

    # ── [K] order_penalty ───────────────────────────────────
    print("\n[K] order_penalty：打满的压最后，其余零扰动")
    rws = [{"model": "b-model", "provider": "groq"},
           {"model": "c-model", "provider": "nowhere"},
           {"model": "a-model", "provider": "nvidia"}]
    out = rateplan.order_penalty(rws)
    check("打满的 nvidia 条目沉底",
          out[-1].get("model") == "a-model", str([x.get("model") for x in out]))
    check("其余保持原序", [x.get("model") for x in out[:2]] ==
          ["b-model", "c-model"], str([x.get("model") for x in out]))
    out2 = rateplan.order_penalty([{"model": "b-model", "provider": "groq"},
                                   {"model": "c-model", "provider": "nowhere"}])
    check("没人打满 → 原序返回（零扰动）",
          [x.get("model") for x in out2] == ["b-model", "c-model"],
          str([x.get("model") for x in out2]))

    # ── [M] status / CLI ────────────────────────────────────
    print("\n[M] status：计划 vs 实际一页")
    st = rateplan.status()
    keys = {p.get("key") for p in st.get("providers") or []}
    check("status 列出计划里的每家", {"nvidia", "groq", "kilo"} <= keys, str(keys))
    nv = next(p for p in st["providers"] if p["key"] == "nvidia")
    check("nvidia 的用量是数字不是 None（账本有它）",
          isinstance(nv.get("usage", {}).get("r60"), int), str(nv.get("usage")))
    check("正在打满的限额出现在 state",
          isinstance(nv.get("state"), dict) and nv["state"].get("limit") == "rpm",
          str(nv.get("state")))
    check("面板旋钮读到（enabled 非 None）",
          st.get("knob", {}).get("enabled") is not None, str(st.get("knob")))
    rc = rateplan.main(["status"])
    check("CLI status 返回 0", rc == 0, str(rc))

    # ── [N] 上游过载软退避（strain）─────────────────────────
    print("\n[N] strain：上游正在挨打 → 整体压后（无声明限额的上游唯一信号）")
    row(NOW - 30, "s1", "strainp", ok=0, err="HTTP 429")
    row(NOW - 29, "s2", "strainp", ok=0, err="HTTP 429")
    row(NOW - 28, "s3", "strainp", ok=0, err="HTTP 429")
    st, n429, nbusy = rateplan.provider_strain("strainp")
    check("3×429/5min → strain 饱和（1.0）", st >= 1.0 and n429 == 3,
          f"{st} {n429}")
    check("平静上游 strain=0", rateplan.provider_strain("calmp")[0] == 0.0)
    rws = [{"model": "sa", "provider": "strainp"},
           {"model": "sb", "provider": "calmp"}]
    out = rateplan.order_penalty(rws)
    check("挨打的家沉到平静的家后面",
          [x["model"] for x in out] == ["sb", "sa"],
          str([x["model"] for x in out]))
    row(NOW - 27, "s4", "calmp", ok=0, err="HTTP 502")
    row(NOW - 26, "s5", "calmp", ok=0, err="HTTP 502")
    check("2×502 也贡献 strain（繁忙信号，权重低）",
          0 < rateplan.provider_strain("calmp")[0] < 1.0,
          str(rateplan.provider_strain("calmp")))
    check("local 行不计入 strain（没打上游）",
          rateplan.provider_strain("nvidia")[1] == 0,
          str(rateplan.provider_strain("nvidia")))

    # ── [P] 稀缺日额度配速（pacing）─────────────────────────
    print("\n[P] pacing：超前于当日进度 → 轻推向后（别上午烧完）")
    day0, _ = rateplan._day_cut("utc", NOW)
    morning = day0 + 86400 * 0.1                    # 当日进度 10%
    for i in range(20):
        row(day0 + 60 + i, f"pc{i}", "pacep")       # 今日已用 20
    pen = rateplan._pace_penalty("px", "pacep", morning)
    check("进度 10% 用掉 20/50 → 顶格压位", pen >= 2.0, str(pen))
    pen0 = rateplan._pace_penalty("px", "pacep", day0 + 86400 * 0.9)
    check("进度 90% 用 20 → 不压（落后于进度）", pen0 == 0.0, str(pen0))
    check("rolling24 不配速（滑窗没有当日进度）",
          rateplan._pace_penalty("px", "pacep24", morning) == 0.0)
    check("小额度不配速（cap<20 每发都紧张）",
          rateplan._pace_penalty("orm", "openrouter", morning) == 0.0)

    # ── [Q] 观测间距在出口落实 ───────────────────────────────
    print("\n[Q] spacing：刚调完'隔 X 秒才安全'的模型 → 出口等一下")
    sleeps = []
    _sleep = rateplan.time.sleep
    rateplan.time.sleep = lambda s: sleeps.append(s)
    _sp, _lu = supply.spacing_s, supply.last_use_s
    supply.spacing_s = lambda m: 3.0
    supply.last_use_s = lambda m: 1.0
    try:
        why = rateplan.gate("groq-m", "groq", agent="t", kind="chat")
        check("等待 ~2s 后放行", why is None
              and any(1.9 <= s <= 3.3 for s in sleeps), f"{why} {sleeps}")
        supply.last_use_s = lambda m: 30.0
        sleeps.clear()
        why = rateplan.gate("groq-m", "groq", agent="t", kind="chat")
        check("间距已过 → 不等", why is None and not sleeps,
              f"{why} {sleeps}")
    finally:
        rateplan.time.sleep = _sleep
        supply.spacing_s, supply.last_use_s = _sp, _lu

    print("\n[R] windows/headroom 的单位、coverage、未知 token")
    observed = [{"ts": NOW - 10, "prov": "units", "model": "m",
                 "in_tok": 10, "out_tok": 10, "token_usage_known": True},
                {"ts": NOW - 5, "prov": "units", "model": "m",
                 "in_tok": 10, "out_tok": 10, "token_usage_known": True}]
    plans = {"providers": {"units": {"rpm": 10, "rpd": 5, "tpm": 100, "tpd": 50}}}
    with patch.object(rateplan, "load", return_value=plans), \
            patch.object(usage, "rows", return_value=observed), \
            patch.object(usage.STORE, "read_lines", return_value=[]):
        h = rateplan.headroom("m", "units")
        check("calls=3 与 tokens=10 不混用", h["calls"] == 3 and h["tokens"] == 10, str(h))
        w = h["windows"]
        check("四窗口都有完整字段", all(set(v) == {"cap", "used", "remaining", "reset_in_s", "observed_fraction"}
                                              for v in w.values()), str(w))
        check("rpm 本地 observed_fraction=0.2", w["rpm"]["used"] == 2 and w["rpm"]["remaining"] == 8
              and w["rpm"]["observed_fraction"] == 0.2, str(w))
        check("coverage 不声称真实上游或内部重试", h["coverage"]["scope"] == "local_http_attempts_only"
              and h["coverage"]["true_upstream_usage"] is None
              and h["coverage"]["aggregator_internal_retries"] is None, str(h["coverage"]))
        plans["providers"]["units"] = {"tpd": 50}
        h = rateplan.headroom("m", "units")
        check("只有 tpd 不伪造 calls", h["calls"] is None and h["tokens"] == 10, str(h))
        check("未知 rpm cap/remaining/fraction 为 None", all(h["windows"]["rpm"][k] is None
              for k in ("cap", "remaining", "observed_fraction")), str(h))
        observed[0]["token_usage_known"] = False
        w = rateplan.windows("m", "units")
        check("缺 token coverage 的 tpd used/remaining/fraction 为 None",
              all(w["tpd"][k] is None for k in ("used", "remaining", "observed_fraction")), str(w))
        check("缺 token 不影响调用数", w["rpd"]["used"] == 2, str(w))
        observed[0].update({"token_usage_known": True, "in_tok": 0, "out_tok": 0})
        check("真实零 token 被计为已知", rateplan.snapshot("units")["t_day"] == 20)
        observed[0].pop("token_usage_known")
        check("旧行零 token 无 coverage 为未知", rateplan.snapshot("units")["t_day"] is None)
        observed[0]["ts"] = NOW - 70
        check("未知 token 滑出分钟窗后只影响日窗", rateplan.snapshot("units")["t60"] == 20
              and rateplan.snapshot("units")["t_day"] is None)
        observed[0]["prov"] = "another"
        check("模型同名但不同记账键不能合并", rateplan.snapshot("units", True, "m")["r_day"] == 1)
        plans["providers"]["units"] = {"rpm": 0, "tpd": 0}
        check("cap=0 的 fraction 不伪造除法", rateplan.windows("m", "units")["rpm"]["observed_fraction"] is None)
    check("非法/无限 cap 是未知", all(rateplan._num(v) is None for v in ("nan", "inf", -1, "bad")))
    with patch.object(usage, "rows", return_value=[{"ts": NOW - 59, "prov": "cache", "model": "m"}]):
        check("时间推进使静止账本快照过期", rateplan._snap("cache", False, "", now=NOW)["r60"] == 1
              and rateplan._snap("cache", False, "", now=NOW + 2)["r60"] == 0)

    print("\n[S] HTTP usage 缺失与真实零、失败保留 usage")
    class Response:
        def __init__(self, data):
            self.data = data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps(self.data).encode()
    c = gw._Client("http://127.0.0.1:9", "k", "units")
    data = {"choices": [{"message": {"content": "pong"}}]}
    with patch.object(gw.urllib.request, "urlopen", return_value=Response(data)):
        check("缺 usage 返回 None 而非零", c._post("m", [], 4, 5, 0.2, False)[1:] == (None, None))
        data["usage"] = {"prompt_tokens": 0, "completion_tokens": 0}
        check("真实零 usage 保留", c._post("m", [], 4, 5, 0.2, False)[1:] == (0, 0))
        data["usage"] = {"prompt_tokens": 3}
        check("部分 usage 不伪造另一分量", c._post("m", [], 4, 5, 0.2, False)[1:] == (None, None))
        data["usage"] = {"prompt_tokens": 3, "completion_tokens": -1}
        check("非法 token 为未知", c._post("m", [], 4, 5, 0.2, False)[1:] == (None, None))
        data["usage"] = {"prompt_tokens": 3, "completion_tokens": 2}
        data["choices"][0]["message"]["content"] = "<html>oops"
        check("BAD_BODY 仍保留真实 usage", c._post("m", [], 4, 5, 0.2, False)[1:] == (3, 2))
    with patch.object(gw.urllib.request, "urlopen", side_effect=TimeoutError("timeout")):
        check("HTTP 超时 token 为未知", c._post("m", [], 4, 5, 0.2, False)[1:] == (None, None))
    with patch.object(gw, "paid_block_reason", return_value=None), \
            patch.object(rateplan, "gate", side_effect=OSError("broken")), patch.object(c, "_post") as http:
        check("reservation 异常 fail-closed", c.post("m", [], 4, 5, 0.2, probe=True).startswith(gw.RATEPLAN_MARK)
              and http.call_count == 0)

    # 预约锁拿不到时必须 fail-closed：不发真实 HTTP。
    # 这里**不按平台**判断（原写法是"没有 fcntl 就拒绝真实请求"），
    # 因为跨进程锁已收口到 `ports.filelock`（POSIX flock / Windows msvcrt）：
    # "这台机器没有 fcntl"不等于"没有锁"，拿平台当条件会把 Windows 上的
    # 正常模型调用全部误判成必须拒绝。要测的是"锁不可用时是否仍拦得住"。
    from agent_stack.ports import filelock as _filelock
    with patch.object(rateplan, "load", return_value={}), \
            patch.object(gw, "paid_block_reason", return_value=None), \
            patch.object(_filelock, "lock", side_effect=OSError("no lock")), \
            patch.object(c, "_post") as http:
        check("拿不到预约锁不允许真实 HTTP",
              c.post("m", [], 4, 5, 0.2).startswith(gw.RATEPLAN_MARK)
              and http.call_count == 0)

    print("\n[T] reservation 原子占位、释放、过期、写失败")
    isolated = type(usage.STORE)(Path(tmp) / "reservations")
    p = {"providers": {"res": {"rpm": 1}}}
    with patch.object(usage, "STORE", isolated), patch.object(rateplan, "load", return_value=p), \
            patch.object(rateplan, "_max_wait_s", return_value=0), \
            patch.object(rateplan, "_enabled", return_value=True), \
            patch.object(rateplan, "_spacing_wait"), patch.object(gw, "paid_block_reason", return_value=None):
        aid = uuid.uuid4().hex
        check("第一请求建立占位", rateplan.gate("m", "res", attempt_id=aid, timeout=1) is None)
        before = isolated.read_lines(rateplan.RESERVATIONS)
        h = rateplan.headroom("m", "res")
        check("只读 windows 计入占位且不改状态", h["windows"]["rpm"]["remaining"] == 0
              and isolated.read_lines(rateplan.RESERVATIONS) == before)
        check("check 保持纯账本语义", rateplan.check("m", "res") == [])
        check("第二请求不越过 rpm=1", rateplan.gate("m", "res", attempt_id=uuid.uuid4().hex) is not None)
        check("重复 attempt_id 不发第二请求", rateplan.gate("m", "res", attempt_id=aid) is not None)
        expires = before[0]["expires_at"]
        with patch.object(rateplan.time, "time", return_value=expires + 1):
            fresh = uuid.uuid4().hex
            check("死进程有界过期，但窗内尝试仍占 quota", rateplan.gate("m", "res", attempt_id=fresh) is not None)
        with patch.object(rateplan.time, "time", return_value=before[0]["ts"] + 61):
            check("滑窗结束后过期占位释放", rateplan.gate("m", "res", attempt_id=uuid.uuid4().hex) is None)
        isolated.write_lines(rateplan.RESERVATIONS, [])
        isolated.write_lines(usage.LEDGER, [])
        with patch.object(isolated, "update_lines", return_value=False):
            check("事务写失败不发请求", rateplan.gate("m", "res", attempt_id=uuid.uuid4().hex) is not None)
        isolated.write_lines(usage.LEDGER, [])
        c = gw._Client("http://127.0.0.1:9", "k", "res")
        with patch.object(c, "_post", return_value=("pong", 0, 0)):
            check("probe 额度够时真实放行", c.post("m", [], 4, 5, 0.2, probe=True) == "pong")
        real = [r for r in usage.rows(None) if not r.get("local")]
        check("完成后释放 reservation 且只计一次", not isolated.read_lines(rateplan.RESERVATIONS)
              and rateplan.windows("m", "res")["rpm"]["used"] == 1 and len(real) == 1)
        check("真实零 token coverage 和 attempt_id 入账", real[0]["token_usage_known"] is True
              and bool(real[0]["attempt_id"]) and real[0]["probe"] == 1)
        p["providers"]["res"] = {"tpm": 100}
        aid = uuid.uuid4().hex
        check("token 计划第一请求占位", rateplan.gate("m", "res", attempt_id=aid) is None)
        check("未知在途 token 不推测可并发", rateplan.gate("m", "res", attempt_id=uuid.uuid4().hex) is not None)
        rateplan.release(aid, in_tok=3, out_tok=2)
        check("缺账本记录仍保留已消费 token", rateplan.windows("m", "res")["tpm"]["used"] == 5)
        with patch.object(c, "_post", side_effect=TimeoutError("timeout")):
            out = c.post("m", [], 4, 5, 0.2)
            check("HTTP 异常释放活跃占位", out.startswith(gw.ERR)
                  and not any(r.get("active") for r in isolated.read_lines(rateplan.RESERVATIONS)))
        check("超时后 token 余量未知", rateplan.windows("m", "res")["tpm"]["remaining"] is None)
        with patch.object(c, "_post", return_value=("pong", 1, 1)), \
                patch.object(usage, "record", side_effect=OSError("ledger")):
            check("记账失败不改变 HTTP 结果", c.post("m", [], 4, 5, 0.2) == "pong")
        check("记账失败释放 active 但保留完成收据", any(not r.get("active") and r.get("in_tok") == 1
              for r in isolated.read_lines(rateplan.RESERVATIONS)))
        p["providers"]["res"] = {}
        with patch.object(c, "_post", return_value=("pong", None, None)) as http:
            check("未知 cap 不制造硬余量或硬拦截", c.post("m", [], 4, 5, 0.2) == "pong"
                  and rateplan.windows("m", "res")["rpm"]["remaining"] is None and http.call_count == 1)
        during = []
        def observe_http(*args):
            during.extend(r for r in isolated.read_lines(rateplan.RESERVATIONS) if r.get("active"))
            return "pong", None, None
        with patch.object(rateplan, "_enabled", return_value=False), \
                patch.object(c, "_post", side_effect=observe_http):
            out = c.post("m", [], 4, 5, 0.2)
            check("限额开关关闭也为真实请求建占位", out == "pong" and len(during) == 1
                  and during[0]["attempt_id"] == usage.rows(None)[-1]["attempt_id"])
            check("占位寿命有界且不伪造 token", during[0]["expires_at"] - during[0]["ts"]
                  <= rateplan.MAX_REQUEST_TIMEOUT_S + rateplan.RESERVATION_GRACE_S
                  and during[0]["token_usage_known"] is False)
        with patch.object(c, "_post", side_effect=KeyboardInterrupt):
            try:
                c.post("m", [], 4, 5, 0.2)
            except KeyboardInterrupt:
                pass
            check("请求中断也释放 active", not any(r.get("active") for r in isolated.read_lines(rateplan.RESERVATIONS)))

    print("\n[U0] rateplan.gate 对存储瞬态 OSError 短退避重试，真限速不重试")
    with patch.object(rateplan, "_enabled", return_value=True), \
            patch.object(rateplan, "check", return_value=[]), \
            patch.object(rateplan, "plan_for", return_value=({"rpm": 8}, "race")), \
            patch.object(rateplan, "_spacing_wait"), \
            patch.object(rateplan, "_reserve") as _mock_res:
        _mock_res.side_effect = [OSError("sharing violation"),
                                 PermissionError(13, "locked"), []]
        _r0 = rateplan.gate("m", "race", attempt_id="retry-ok")
        check("瞬态 OSError 重试后放行且不抛异常", _r0 is None and _mock_res.call_count == 3,
              str((_r0, _mock_res.call_count)))
        _mock_res.reset_mock()
        _mock_res.side_effect = [[{"limit": "rpm", "cap": 8, "used": 8, "wait_s": 60}]]
        _r1 = rateplan.gate("m", "race", attempt_id="limit-hit")
        check("真限速违规不重试、直接返回限速原因",
              bool(_r1) and "RATEPLAN cool=" in _r1 and _mock_res.call_count == 1,
              str((_r1, _mock_res.call_count)))
        # 上次其实已落盘但收尾抛 OSError → 重试撞同 attempt_id 占位视为已获租约
        _mock_res.reset_mock()
        _mock_res.side_effect = [OSError("unlock failed"),
                                 ValueError("duplicate attempt_id")]
        _r2 = rateplan.gate("m", "race", attempt_id="committed-once")
        check("重试撞自身已提交占位不误判重复拦截",
              _r2 is None and _mock_res.call_count == 2, str((_r2, _mock_res.call_count)))

    print("\n[U] 线程与跨进程并发：有额度放行、满额不发 HTTP")
    def concurrent_batch(processes, cap):
        store = type(usage.STORE)(Path(tmp) / f"concurrent-{processes}-{cap}")
        plans = {"providers": {"race": {"rpm": cap}}}
        ctx = multiprocessing.get_context("fork") if processes else None
        barrier = ctx.Barrier(8) if processes else threading.Barrier(8)
        events = ctx.Queue() if processes else queue.Queue()
        done = ctx.Event() if processes else threading.Event()
        rejects: list[str] = []
        def worker():
            client = gw._Client("http://127.0.0.1:9", "k", "race")
            def http(*args):
                events.put("http")
                if not done.wait(60):
                    raise TimeoutError("test release")
                return "pong", 1, 1
            client._post = http
            barrier.wait(timeout=60)
            out = client.post("m", [], 4, 5, 0.2, probe=True)
            if out != "pong":
                rejects.append(str(out)[:160])
            events.put("ok" if out == "pong" else "blocked")
        with patch.object(usage, "STORE", store), patch.object(rateplan, "load", return_value=plans), \
                patch.object(rateplan, "_enabled", return_value=True), \
                patch.object(rateplan, "_max_wait_s", return_value=0), \
                patch.object(rateplan, "_spacing_wait"), patch.object(gw, "paid_block_reason", return_value=None):
            if processes:
                workers = [ctx.Process(target=worker) for _ in range(8)]
                for proc in workers:
                    proc.start()
            else:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
                workers = [pool.submit(worker) for _ in range(8)]
            try:
                admission = [events.get(timeout=60) for _ in range(8)]
                allowed = admission.count("http")
                detail_bad = (f"{admission} reject_reasons={rejects[:4]} "
                              f"last_trace={rateplan.LAST_ERRORS[-2:]}")
                check(f"并发 processes={processes} cap={cap} HTTP 不超发", allowed == cap
                      and admission.count("blocked") == 8 - cap, detail_bad)
                done.set()
                # 前置放行数不匹配时不再盲等 cap 个完成事件 60s 后抛
                # queue.Empty 把真正的拒绝原因/traceback 淹没；直接把
                # 失败记到 check 并让 finally 收尾。放行数匹配时严格等待
                # 全部 cap 个完成事件并断言都是 ok。
                if allowed != cap:
                    check(f"并发 processes={processes} cap={cap} 允许请求完成",
                          False, f"allowed={allowed}/{cap} {detail_bad}")
                else:
                    try:
                        final = [events.get(timeout=60) for _ in range(cap)]
                    except queue.Empty:
                        check(f"并发 processes={processes} cap={cap} 允许请求完成",
                              False, f"等待完成事件超时 {detail_bad}")
                    else:
                        check(f"并发 processes={processes} cap={cap} 允许请求完成",
                              final == ["ok"] * cap, str(final))
            finally:
                done.set()
                if processes:
                    for proc in workers:
                        proc.join(timeout=15)
                        if proc.is_alive():
                            proc.terminate()
                            proc.join()
                        check("并发子进程正常退出", proc.exitcode == 0, str(proc.exitcode))
                else:
                    pool.shutdown(wait=True)
                    for future in workers:
                        future.result()
            rows = [r for r in usage.rows(None) if not r.get("local")]
            receipts = store.read_lines(rateplan.RESERVATIONS)
            observed = rows + receipts
            check(f"并发 processes={processes} cap={cap} 唯一观测、无活跃占位", len(observed) == cap
                  and len({r["attempt_id"] for r in observed}) == cap
                  and not any(r.get("active") for r in receipts)
                  and rateplan.windows("m", "race")["rpm"]["used"] == cap, str(observed))
    process_modes = (False, True) if "fork" in multiprocessing.get_all_start_methods() else (False,)
    if len(process_modes) == 1:
        print("SKIP: 跨进程并发测试需 POSIX fork")
    for processes in process_modes:
        for cap in (0, 2, 8):
            concurrent_batch(processes, cap)

        print("\n[V] 共享尝试预算：次数/时限分开，本地拒绝不发 HTTP")
        c = gw._Client("http://127.0.0.1:9", "k", "budget")
    with (
    patch.object(gw, "paid_block_reason", return_value=None),
    patch.object(rateplan, "gate", return_value=None),
    patch.object(c, "_post", return_value=("pong", 1, 1)) as http,
    ):
        budget = attempts_mod.Budget(limit=1, deadline=time.monotonic() + 60)
        token = attempts_mod.current.set(budget)
        try:
            first = c.post("m", [], 4, 5, 0.2)
            counted = c.post("m", [], 4, 5, 0.2)
            budget.deadline = time.monotonic() - 1
            expired = c.post("m", [], 4, 5, 0.2)
        finally:
            attempts_mod.current.reset(token)
        check("首个 HTTP 尝试放行", first == "pong")
        check("次数耗尽带 used/limit", counted.startswith(gw.ERR + " ATTEMPT_BUDGET")
          and "1/1" in counted, counted)
        check("时限耗尽使用 ATTEMPT_DEADLINE", expired.startswith(gw.ERR + " ATTEMPT_DEADLINE"),
          expired)
        check("本地拒绝没有新增 HTTP", http.call_count == 1, str(http.call_count))
        check("两种本地停止都不是 provider 故障",
          not llm_mod._is_down(counted) and not llm_mod._is_down(expired))

    with (
    patch.object(gw, "paid_block_reason", return_value=None),
    patch.object(gw, "client_for", return_value=c),
    patch.object(rateplan, "gate", return_value=None),
    patch.object(c, "_post", return_value=("not json", 1, 1)) as retry_http,
    patch.object(llm_mod.policy, "fail", return_value=0) as cooldown,
    ):
        budget = attempts_mod.Budget(limit=1, deadline=time.monotonic() + 60)
        token = attempts_mod.current.set(budget)
        try:
            malformed = llm_mod.complete_json("只输出 JSON", model="budget-model")
        finally:
            attempts_mod.current.reset(token)
        retry_reason = str((malformed.get("reasons") or [""])[0])
        check("JSON 重试被共享预算拒绝时保留预算诊断",
          "ATTEMPT_BUDGET" in retry_reason and "1/1" in retry_reason, retry_reason)
        check("JSON 重试只发出一个 HTTP", retry_http.call_count == 1,
          str(retry_http.call_count))
        check("错误响应保留首次尝试已获准的事实",
          malformed.get("attempt_admitted") is True, str(malformed))
        check("本地预算拒绝不写模型冷却", cooldown.call_count == 0,
          str(cooldown.call_count))

finally:
    # 不在 finally 里 sys.exit：否则会把 try 体里尚未处理的异常（如 queue.Empty
    # 超时）静默吞掉，只留下第一条 check 失败，排障时完全看不到真栈。
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
if _bad:
    sys.exit(1)
print("全部通过")
