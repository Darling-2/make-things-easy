#!/usr/bin/env python3
"""付费硬闸（gateway.paid_block_reason）——"完全杜绝付费"必须是物理的。

用户口径（2026-11-06）："完全杜绝使用付费模型的可能，默认不用，除非特别
开启对应供应商的。" 选型层的 free_only 只拦**经过候选链**的调用；显式指定
model= 的调用（脚本兜底、人工调试）不经过 acquire——所以出口处必须有第二道。
本文件钉七件事：
  [A] 面板总开关 models.free_only 关掉 → 闸让路（开关归面板管）；
  [B] 供应商声明 allow_paid: true → 放行（供应商粒度开洞）；
  [C] keyless 供应商（g4f）→ 永不拦（没有凭据就没有账单）；
  [D] 需要凭据但 key 没配 → 不拦（同样产生不了账单，拦了只会挡住免费兜底）；
  [E] 有 key + 模型无免费依据 → 拦（PAID_BLOCKED）；
  [F] rank 表里同一供应商的 free:true 条目 → 放行；跨供应商的 free:true 不背书；
  [G] 注册表 meta 声明 free: true → 放行（另一来源）；
  [H] _is_down 认 PAID_BLOCKED 为"换人"。
全程打桩，不联网、不调模型。
"""

from __future__ import annotations

import os
import sys
import tempfile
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


tmp = tempfile.mkdtemp(prefix="paid-guard-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_ROOT"] = str(Path(tmp) / "agent-stack")

from agent_stack.gateways import model as llm_mod                # noqa: E402
from agent_stack.gateways.model import gateway as gw             # noqa: E402


class FakeP:
    """假供应商：只实现闸读的字段（allow_paid/metered/needs_key/key/meta）。"""

    def __init__(self, *, allow_paid=False, metered=True, needs_key=True,
                 key="sk-live", meta=None, name="fake", spec=None):
        self.allow_paid = allow_paid
        self.metered = metered
        self.needs_key = needs_key
        self.key = key
        self.name = name
        self.spec = dict(spec or {})
        self._meta = dict(meta or {})

    def meta(self, model):
        return self._meta.get(model, {})   # 与真 Provider.meta 同语义：返回该模型自己的 dict


_free_only_real = gw._free_only
_entries_real = None
_resolve_real = gw.providers.resolve

try:
    import importlib
    _policy_mod = importlib.import_module("agent_stack.gateways.model.policy")

    def _install(*, free_only=True, provider=None, entries=()):
        gw._free_only = lambda: free_only
        gw.providers.resolve = lambda m, p="": provider
        global _entries_real
        _entries_real = _policy_mod.entries
        _policy_mod.entries = lambda: list(entries)

    def _restore():
        gw._free_only = _free_only_real
        gw.providers.resolve = _resolve_real
        if _entries_real is not None:
            _policy_mod.entries = _entries_real

    # ── [A] 总开关 ──────────────────────────────────────────
    print("\n[A] models.free_only=false → 闸让路")
    _install(free_only=False, provider=FakeP())
    check("开关关掉 → 不拦（付费与否归面板管）",
          gw.paid_block_reason("any-model", "") is None)
    _restore()

    # ── [B] 供应商粒度开洞 ──────────────────────────────────
    print("\n[B] allow_paid: true → 放行")
    _install(provider=FakeP(allow_paid=True, metered=True), entries=[])
    check("显式开启的供应商不拦",
          gw.paid_block_reason("paid-model", "x") is None)
    _restore()

    # ── [C] keyless 永不拦 ──────────────────────────────────
    print("\n[C] keyless（g4f）→ 永不拦")
    _install(provider=FakeP(needs_key=False, metered=False), entries=[])
    check("没有凭据就没有账单，拦它只会挡住免费兜底",
          gw.paid_block_reason("g4f-anything", "g4f") is None)
    _restore()

    # ── [C2] 非按量计费的聚合出口（llmhub 语义）→ 不拦 ──────
    print("\n[C2] metered=false（免费聚合器）→ 不拦未知模型")
    _install(provider=FakeP(metered=False, key="sk-live"), entries=[])
    check("统一 key 无按次计费，挂牌收费条目实际走免费上游",
          gw.paid_block_reason("@cf/some-listed-paid", "gateway") is None)
    _restore()

    # ── [D] 按量计费但 key 没配 → 不拦 ──────────────────────
    print("\n[D] 需要 key 但还没配 → 不拦")
    _install(provider=FakeP(metered=True, key=""), entries=[])
    check("空 key 产生不了账单",
          gw.paid_block_reason("groq-model", "groq") is None)
    _restore()

    # ── [E] 按量计费 + 有 key + 无免费依据 → 拦 ─────────────
    print("\n[E] metered + 有 key + 无免费依据 → PAID_BLOCKED")
    _install(provider=FakeP(metered=True), entries=[])
    why = gw.paid_block_reason("some/paid-model", "groq")
    check("拦下且原因可读", why is not None and "PAID_BLOCKED" in why,
          str(why))
    _restore()

    # ── [F] rank 表 known-free ──────────────────────────────
    print("\n[F] rank 表同供应商 free:true → 放行；跨供应商不背书")
    _install(provider=FakeP(metered=True),
             entries=[{"model": "free-model", "provider": "fake",
                       "free": True},
                      {"model": "free-sibling", "provider": "custom",
                       "free": True}])
    check("排序表里同一供应商 free:true 即已知免费",
          gw.paid_block_reason("free-model", "fake") is None)
    check("别的供应商 free:true 不给按量计费路线背书（跨 provider 拦）",
          gw.paid_block_reason("free-sibling", "fake") is not None,
          str(gw.paid_block_reason("free-sibling", "fake")))
    check("另一模型仍拦", gw.paid_block_reason("other-model", "fake")
          is not None)
    _restore()

    # ── [G] 注册表 meta known-free ──────────────────────────
    print("\n[G] 注册表 meta free:true → 放行")
    _install(provider=FakeP(metered=True,
                            meta={"meta-model": {"free": True}}), entries=[])
    check("供应商自己声明免费即可",
          gw.paid_block_reason("meta-model", "groq") is None)
    _restore()

    # ── [G2] 严格收费默认不能被 rank 旧快照覆盖 ─────────────
    print("\n[G2] free_default=false 覆盖 rank 中过期的 free:true")
    _install(provider=FakeP(
        name="llm7", spec={"free_default": False},
        meta={"explicit-free": {"free": True}}),
        entries=[{"model": "stale-paid", "provider": "llm7", "free": True}])
    why = gw.paid_block_reason("stale-paid", "llm7")
    check("供应商收费默认优先于 rank 的过期免费标记",
          why is not None and "PAID_BLOCKED" in why, str(why))
    check("模型级明确 free:true 仍可证明免费",
          gw.paid_block_reason("explicit-free", "llm7") is None)
    _restore()

    from agent_stack.gateways.model import providers as providers_mod
    with patch.object(providers_mod, "all_providers", return_value={
            "llm7": FakeP(name="llm7", spec={"free_default": False})}):
        check("策略层也拒绝 strict provider 的旧 free:true rank 标记",
              _policy_mod._paid({"model": "stale-paid", "provider": "llm7",
                                 "free": True}) is True)

    # ── [H] _is_down 认 PAID_BLOCKED ────────────────────────
    print("\n[H] _is_down：PAID_BLOCKED = 该换人")
    check("判 True（换一个免费模型就能发）",
          llm_mod._is_down(gw.PAID_MARK + " fake/reason"), "")
    check("STOPPED 仍判 False（回归）",
          not llm_mod._is_down(gw.STOPPED_MARK + " 停止中"), "")

    # ── [I] 默认开关：面板缺失时 free_only=True ─────────────
    print("\n[I] 面板不可用时默认开（花钱的事宁可保守）")
    _install(provider=FakeP(), entries=[])
    gw._free_only = _free_only_real                   # 还原真函数（读 SAFE_FALLBACK）
    check("真函数在干净环境下返回 True", gw._free_only() is True,
          str(gw._free_only()))
    _restore()

    print("\n[J] paid errors fail-closed，包括 probe 和直接 Client")
    _install(provider=FakeP(), entries=[])
    with patch.object(gw.providers, "resolve", side_effect=RuntimeError("broken")):
        check("解析异常拒绝请求", gw.paid_block_reason("paid", "fake").startswith("PAID_BLOCKED"))
        c = gw._Client("http://127.0.0.1:9", "k", "fake")
        with patch.object(c, "_post") as http:
            for probe in (False, True):
                out = c.post("paid", [], 4, 5, 0.2, probe=probe)
                check(f"Client paid error probe={probe} 不发 HTTP", out.startswith(gw.PAID_MARK))
            check("解析异常 HTTP 次数为零", http.call_count == 0)
    with patch.object(gw, "_free_only", side_effect=RuntimeError("knob")):
        check("总开关异常拒绝请求", gw.paid_block_reason("paid", "fake") is not None)
    with patch.object(gw.providers, "resolve", return_value=object()):
        check("供应商字段错误拒绝请求", gw.paid_block_reason("paid", "fake") is not None)
    with patch.object(_policy_mod, "entries", side_effect=RuntimeError("rank")), \
            patch.object(FakeP, "meta", side_effect=RuntimeError("meta")):
        check("免费依据读取错误拒绝请求", gw.paid_block_reason("paid", "fake") is not None)
    with patch.object(gw, "_stop_reason", return_value=""), patch.object(gw, "client_for") as client:
        for probe in (False, True):
            out = gw.Gateway().chat("paid", "ping", provider="fake", probe=probe)
            check(f"Gateway paid probe={probe} 被硬闸拦截", out.startswith(gw.PAID_MARK))
        check("被拦不会创建 HTTP 客户端", client.call_count == 0)
    _restore()

    from agent_stack.gateways.model import rateplan
    _install(provider=FakeP(metered=False), entries=[])
    with patch.object(rateplan, "gate", return_value=None) as gate, \
            patch.object(rateplan, "release") as release, \
            patch.object(gw, "_stop_reason", return_value=""):
        c = gw._Client("http://127.0.0.1:9", "k", "fake")
        with patch.object(c, "_post", return_value=("pong", 0, 0)) as http, \
                patch.object(gw, "client_for", return_value=c):
            for probe in (False, True):
                out = gw.Gateway().chat("free", "ping", provider="fake", probe=probe)
                check(f"免费 probe={probe} 正常放行", out == "pong")
            check("免费请求均经额度闸和释放", gate.call_count == release.call_count == http.call_count == 2)
            ids = [call.kwargs["attempt_id"] for call in gate.call_args_list]
            check("每次本地请求唯一 attempt_id", len(set(ids)) == 2 and all(ids))
    _restore()

finally:
    gw._free_only = _free_only_real
    gw.providers.resolve = _resolve_real
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
print("全部通过")
