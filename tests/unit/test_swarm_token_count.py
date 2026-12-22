#!/usr/bin/env python3
"""tokenizer 可选适配测试（第十一批）：core/token_count 统一计量口径。

钉住的语义：
  · 默认字符口径 measure==len，clip 与旧 _clip 一致，不 import tiktoken；
  · AGENT_STACK_TOKENIZER=tiktoken + 假 tiktoken：真 token 数×4 折算
    字符当量，中文密文本量得更重；
  · 开开关但缺包/编码名坏/encode 抛错：降级字符口径且
    counting_mode 带 degraded 标记，不静默冒充真计数；
  · 三处额度判定（context_budget / session 回放裁剪 / handoff 裁剪）
    同口径，且各自留 counting_mode 标记。
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}".strip())
        print(f"  ✗ {name} {detail}")
    return bool(cond)


class _FakeEncoder:
    """假分词：非 ASCII 每字 1 token，ASCII 每 4 字符 1 token。"""

    def encode(self, text: str) -> list[int]:
        tokens, ascii_run = 0, 0
        for ch in text:
            if ord(ch) < 128:
                ascii_run += 1
                if ascii_run == 4:
                    tokens += 1
                    ascii_run = 0
            else:
                if ascii_run:
                    tokens += 1
                    ascii_run = 0
                tokens += 1
        if ascii_run:
            tokens += 1
        return list(range(tokens))


def _fake_tiktoken(bad_encoding: bool = False, bad_encode: bool = False):
    mod = types.ModuleType("tiktoken")

    def get_encoding(name):
        if bad_encoding:
            raise ValueError(f"unknown encoding {name}")
        enc = _FakeEncoder()
        if bad_encode:
            def boom(text):
                raise RuntimeError("encode exploded")
            enc.encode = boom
        return enc

    mod.get_encoding = get_encoding
    return mod


def main() -> int:
    from agent_stack.core import token_count as TC

    env_keys = [TC.ENV_TOKENIZER, TC.ENV_ENCODING]
    saved = {k: os.environ.get(k) for k in env_keys}
    saved_mod = sys.modules.get("tiktoken", "<absent>")
    try:
        print("[A] 默认字符口径")
        for k in env_keys:
            os.environ.pop(k, None)
        sys.modules.pop("tiktoken", None)
        TC._reset_cache()
        check("measure==len", TC.measure("中文abc") == 5)
        check("mode=chars", TC.counting_mode() == "chars")
        check("未 import tiktoken", "tiktoken" not in sys.modules)
        check("clip 旧口径", TC.clip_units("abcdef", 4) == "abc…")
        check("clip 不超不截", TC.clip_units("abc", 4) == "abc")
        os.environ[TC.ENV_TOKENIZER] = "bogus"
        check("开关写错词明说", "unknown tokenizer: bogus"
              in TC.counting_mode() and TC.measure("中文") == 2)

        print("[B] 开开关但缺包/坏编码/encode 抛错 → 降级留痕")
        os.environ[TC.ENV_TOKENIZER] = "tiktoken"
        sys.modules["tiktoken"] = None  # import 即 ImportError
        TC._reset_cache()
        check("缺包降级字符", TC.measure("中文中文") == 4)
        check("缺包 mode 带 degraded",
              TC.counting_mode().startswith("chars(degraded:"),
              TC.counting_mode())
        sys.modules["tiktoken"] = _fake_tiktoken(bad_encoding=True)
        TC._reset_cache()
        check("坏编码降级", TC.measure("中文") == 2
              and "degraded" in TC.counting_mode())
        sys.modules["tiktoken"] = _fake_tiktoken(bad_encode=True)
        TC._reset_cache()
        check("encode 抛错降级", TC.measure("中文") == 2
              and "degraded" in TC.counting_mode(),
              TC.counting_mode())

        print("[C] 假 tiktoken 真计数")
        sys.modules["tiktoken"] = _fake_tiktoken()
        TC._reset_cache()
        check("mode=tiktoken:cl100k_base",
              TC.counting_mode() == "tiktoken:cl100k_base",
              TC.counting_mode())
        check("中文密文本量更重（4 字=4 token×4=16 当量）",
              TC.measure("中文中文") == 16)
        check("ASCII 稀疏文本当量≈字符", TC.measure("abcdefgh") == 8)
        check("clip 按当量压回额度",
              TC.measure(TC.clip_units("中文" * 50, 40)) <= 40,
              TC.clip_units("中文" * 50, 40))
        os.environ[TC.ENV_ENCODING] = "o200k_base"
        TC._reset_cache()
        check("编码名 env 进标记",
              TC.counting_mode() == "tiktoken:o200k_base")
        os.environ.pop(TC.ENV_ENCODING)
        TC._reset_cache()

        print("[D] context_budget 同口径")
        from agent_stack.flow import context_budget as CB
        rows = [{"unit_id": "a", "goal": "g", "summary": "中文" * 200}]
        out_tok = CB.bounded_child_results(rows, max_chars=600)
        os.environ.pop(TC.ENV_TOKENIZER)
        TC._reset_cache()
        out_chars = CB.bounded_child_results(rows, max_chars=600)
        check("真计数下中文摘要裁得更短",
              len(out_tok[0]["summary"]) < len(out_chars[0]["summary"]),
              f"tok={len(out_tok[0]['summary'])} "
              f"chars={len(out_chars[0]['summary'])}")
        with tempfile.TemporaryDirectory(prefix="tok-vis-") as tmp:
            topic = Path(tmp)
            path = topic / "nodes" / "root" / "forward_out" / "summary.md"
            path.parent.mkdir(parents=True)
            path.write_text("根摘要" * 100, encoding="utf-8")
            os.environ[TC.ENV_TOKENIZER] = "tiktoken"
            TC._reset_cache()
            view = CB.assemble_visibility(
                topic, unit_id="leaf", ancestors=["root"],
                parent_id="", max_chars=4000)
            check("assemble 留 counting_mode 标记",
                  view["counting_mode"] == "tiktoken:cl100k_base",
                  str(view.get("counting_mode")))
            check("tier1 当量不超硬预算",
                  view["tier1_chars"] <= CB.TIER1_MAX_CHARS,
                  str(view["tier1_chars"]))
            check("render 头注明口径",
                  "计量口径 tiktoken" in CB.render_visibility(view))
            os.environ.pop(TC.ENV_TOKENIZER)
            TC._reset_cache()
            view2 = CB.assemble_visibility(
                topic, unit_id="leaf", ancestors=["root"],
                parent_id="", max_chars=4000)
            check("字符口径标记 chars 且 render 不加注",
                  view2["counting_mode"] == "chars"
                  and "计量口径" not in CB.render_visibility(view2))

        print("[E] session 回放裁剪同口径")
        from agent_stack.agents.drivers.session_history import (
            render_history, trim_items)
        items = [{"role": "system", "content": "规则"},
                 {"role": "user", "content": "中文问题" * 60},
                 {"role": "assistant", "content": "中文回答" * 60}]
        os.environ[TC.ENV_TOKENIZER] = "tiktoken"
        TC._reset_cache()
        kept, trimmed = trim_items(items, 700)
        rendered = render_history(kept, trimmed=trimmed)
        check("真计数下渲染当量不超额度", TC.measure(rendered) <= 700,
              f"units={TC.measure(rendered)} kept={len(kept)}")
        os.environ.pop(TC.ENV_TOKENIZER)
        TC._reset_cache()
        kept_c, _ = trim_items(items, 700)
        check("字符口径保留更多（口径差异真实存在）",
              len(kept_c) >= len(kept))

        print("[F] handoff 裁剪同口径")
        from agent_stack.agents import handoff_filter as H
        payload = H.HandoffPayload(
            from_unit="a", to_unit="b", outcome="succeeded",
            summary="中文摘要" * 200, decisions=("保留决策",))
        os.environ[TC.ENV_TOKENIZER] = "tiktoken"
        TC._reset_cache()
        cut = H.filter_handoff(payload, H.FilterPolicy(budget_chars=800))
        check("真计数裁后当量在预算内或显式 over",
              TC.measure(cut.context) <= 800 or cut.over_budget,
              f"units={TC.measure(cut.context)}")
        check("handoff 留 counting_mode 标记",
              cut.counting_mode == "tiktoken:cl100k_base")
        check("必留决策不裁", "保留决策" in cut.context)
        os.environ.pop(TC.ENV_TOKENIZER)
        TC._reset_cache()
        cut_c = H.filter_handoff(
            payload, H.FilterPolicy(budget_chars=100000,
                                    summary_max_chars=50))
        check("字符口径 summary 上限旧路径（标记后缀）",
              "[summary 截断" in cut_c.context
              and cut_c.counting_mode == "chars")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if saved_mod == "<absent>":
            sys.modules.pop("tiktoken", None)
        else:
            sys.modules["tiktoken"] = saved_mod
        TC._reset_cache()

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    return 1 if _bad else 0


if __name__ == "__main__":
    sys.exit(main())
