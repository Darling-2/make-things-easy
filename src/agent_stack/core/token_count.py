"""token_count —— 额度判定的统一计量口径（字符 / 可选真 tokenizer）。

三处额度判定共用本模块，保证口径一致：

* ``flow/context_budget`` 子上下文注入预算；
* ``agents/drivers/session_history`` 回放裁剪；
* ``agents/handoff_filter`` 交接上下文裁剪。

口径设计
--------
预算数字本身**始终是字符当量**（既有 env/配置/账本字段名都是
``*_chars``，不改名、不换算存量配置）。变的只是"量文本"的方式：

* 默认（未设 ``AGENT_STACK_TOKENIZER``）：字符口径，
  ``measure(text) == len(text)``，与接线前逐字节一致；
* 显式 ``AGENT_STACK_TOKENIZER=tiktoken`` 且装了 tiktoken
  （可选 extras ``tokenizer``）：真 token 数 × ``CHARS_PER_TOKEN``
  折算成字符当量再与预算比。中文/代码这类 token 密度高于
  1 token/4 字符的文本会量得更"重"、更早裁剪；稀疏英文量得
  更"轻"。这正是字符口径的系统性误差所在；
* 开了开关但缺包 / 编码名坏 / encode 抛错：**降级回字符口径**，
  不抛错、不阻塞额度判定，降级原因进 ``counting_mode()`` 标记，
  调用方把标记写进 meta/结果 dict 留痕——降级不许静默冒充真计数。

编码名默认 ``cl100k_base``，``AGENT_STACK_TOKENIZER_ENCODING``
可覆盖（不同模型家族分词不同；选错编码只是近似误差，不比字符
口径更差）。核心运行期仍零依赖：tiktoken 只在开关打开时惰性
import，默认路径连 import 都不发生。
"""
from __future__ import annotations

import os

__all__ = [
    "ENV_TOKENIZER", "ENV_ENCODING", "CHARS_PER_TOKEN",
    "measure", "counting_mode", "clip_units", "fits", "using_tokenizer",
]

ENV_TOKENIZER = "AGENT_STACK_TOKENIZER"
ENV_ENCODING = "AGENT_STACK_TOKENIZER_ENCODING"
#: 字符当量折算：1 token ≈ 4 字符（与 context_budget 既有口径一致，
#: 现在三处共用这一份，不再各写一份）。
CHARS_PER_TOKEN = 4
_DEFAULT_ENCODING = "cl100k_base"

#: 编码器缓存：encoding 名 → encoder 或降级原因字符串。
#: 失败也缓存，避免每次 measure 都重试 import 刷慢额度判定；
#: env 改编码名自然换键。测试用 _reset_cache 清。
_cache: dict[str, object] = {}


def _reset_cache() -> None:
    _cache.clear()


def _requested() -> str:
    return os.environ.get(ENV_TOKENIZER, "").strip().lower()


def _encoder():
    """开关开且 tiktoken 可用时返回 encoder，否则返回 None。

    降级原因记进缓存值（字符串），counting_mode 读它留痕。
    """
    if _requested() != "tiktoken":
        return None
    name = os.environ.get(ENV_ENCODING, "").strip() or _DEFAULT_ENCODING
    hit = _cache.get(name)
    if hit is not None:
        return hit if not isinstance(hit, str) else None
    try:
        import tiktoken
        enc = tiktoken.get_encoding(name)
    except Exception as exc:  # noqa: swallow（缺包/编码名坏降级字符口径，原因进 counting_mode 留痕）
        _cache[name] = f"{type(exc).__name__}: {exc}"
        return None
    _cache[name] = enc
    return enc


def counting_mode() -> str:
    """当前计量口径标记，调用方写进 meta/结果留痕。

    ``chars``（默认）/ ``tiktoken:<编码名>``（真计数）/
    ``chars(degraded: <原因>)``（开了开关但降级）/
    ``chars(unknown tokenizer: <值>)``（开关写错词，按默认走但明说）。
    """
    req = _requested()
    if req in ("", "chars", "off"):
        return "chars"
    if req != "tiktoken":
        return f"chars(unknown tokenizer: {req})"
    name = os.environ.get(ENV_ENCODING, "").strip() or _DEFAULT_ENCODING
    if _encoder() is not None:
        return f"tiktoken:{name}"
    return f"chars(degraded: {_cache.get(name, 'tiktoken 不可用')})"


def using_tokenizer() -> bool:
    """当前是否真在用 tiktoken 计数（开关开且包可用且未降级）。"""
    return _encoder() is not None


def measure(text: str) -> int:
    """量文本的额度占用（字符当量）。默认口径 = len(text)。

    tiktoken 口径 = token 数 × CHARS_PER_TOKEN；encode 中途抛错
    降级字符口径并把原因记进缓存（后续 counting_mode 带 degraded）。
    """
    text = str(text or "")
    enc = _encoder()
    if enc is None:
        return len(text)
    try:
        return len(enc.encode(text)) * CHARS_PER_TOKEN
    except Exception as exc:  # noqa: swallow（encode 失败降级字符口径，原因留痕不阻塞判定）
        name = os.environ.get(ENV_ENCODING, "").strip() or _DEFAULT_ENCODING
        _cache[name] = f"encode 失败 {type(exc).__name__}: {exc}"
        return len(text)


def fits(text: str, limit_units: int) -> bool:
    return measure(text) <= int(limit_units)


def clip_units(text: str, limit_units: int) -> str:
    """把文本压到 limit_units 字符当量内，截断加省略号。

    字符口径与既有 _clip 逐字节一致（text[:limit-1].rstrip()+"…"，
    调用方负责先 strip）；tiktoken 口径二分找最长前缀使
    measure(前缀+"…") ≤ limit。
    """
    text = str(text or "")
    limit = int(limit_units)
    if limit <= 0:
        return ""
    if measure(text) <= limit:
        return text
    if _encoder() is None:
        return text[:max(0, limit - 1)].rstrip() + "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(text[:mid].rstrip() + "…") <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"
