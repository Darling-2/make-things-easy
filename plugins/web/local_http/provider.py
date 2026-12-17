"""Local HTTP web extract provider — 免费、无第三方、无密钥。

为什么需要它：Hermes 自带的抓取后端（firecrawl / exa / parallel / perplexity /
tavily / keenable）**全部是付费服务**，走 Nous Portal 额度计费。
而免费的 ddgs / searxng / brave-free 只支持搜索，不支持抓取。

这个 provider 用 Python 标准库直接 HTTP GET 目标页面，剥掉标签取正文，
全程不产生任何第三方调用，因此不可能产生费用。

局限（诚实说明）：
  * 不做 JS 渲染 —— 需要 JS 的页面会拿不到正文。那种情况用 browser 工具
  * 不做 Readability 级别的正文识别 —— 会把导航/页脚一并带进来
  * 不绕反爬 —— 被 Cloudflare 拦的站会返回错误，此时应改用 browser
"""
from __future__ import annotations

import gzip
import html as html_mod
import logging
import re
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from plugins.web._common import BaseWebSearchProvider, document, run_extract

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

# 整块丢弃的标签（连同内容）
_DROP_BLOCKS = re.compile(
    r"<(script|style|noscript|svg|canvas|iframe|template)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
# 语义上属于框架的区块
_DROP_REGIONS = re.compile(
    r"<(nav|header|footer|aside)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\u00a0]+")
_BLANKS = re.compile(r"\n{3,}")
_MAX_BYTES = 4 * 1024 * 1024
# 正文上限：不截断的话，一个巨型页面（文档站、论坛列表）会把几 MB 文字
# 直接塞进模型上下文，一次抓取就把上下文窗口烧掉。
_MAX_TEXT = 200_000


def _decode(raw: bytes, headers: Any) -> str:
    """按 Content-Type / meta charset 解码，失败退回 utf-8 忽略错误。"""
    charset = ""
    try:
        ctype = (headers.get("Content-Type") or "") if headers else ""
        m = re.search(r"charset=([\w-]+)", ctype, re.IGNORECASE)
        if m:
            charset = m.group(1)
    except Exception:  # noqa: BLE001  # noqa: swallow（头对象不常规就拿不到 charset：当作没声明，走下面的探测顺序）
        pass
    if not charset:
        m = re.search(rb'charset=["\']?([\w-]+)', raw[:4096], re.IGNORECASE)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    for enc in (charset, "utf-8", "gb18030", "latin-1"):
        if not enc:
            continue
        try:
            return raw.decode(enc, "replace")
        except (LookupError, UnicodeDecodeError):  # noqa: swallow（这个编码解不动就换下一个候选，最后一律 utf-8+replace 兜底）
            continue
    return raw.decode("utf-8", "replace")


def _decompress(raw: bytes, headers: Any) -> bytes:
    enc = ""
    try:
        enc = ((headers.get("Content-Encoding") or "") if headers else "").lower()
    except Exception:  # noqa: BLE001  # noqa: swallow（头里取不到 Content-Encoding 就按未压缩处理）
        pass
    try:
        if "gzip" in enc:
            return gzip.decompress(raw)
        if "deflate" in enc:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:  # noqa: BLE001  # noqa: swallow（声明了 gzip/deflate 却解不开（服务端骗人/截断）就原样交出真字节）
        pass
    return raw


def _to_text(page: str) -> tuple[str, str]:
    """HTML → (title, 正文文本)。"""
    m = _TITLE.search(page)
    title = html_mod.unescape(_TAG.sub("", m.group(1))).strip() if m else ""

    body = _DROP_BLOCKS.sub(" ", page)
    body = _DROP_REGIONS.sub(" ", body)

    # 块级标签转换行，避免所有文字糊成一行
    body = re.sub(r"</(p|div|li|tr|h[1-6]|section|article|br)\s*>", "\n", body, flags=re.IGNORECASE)
    body = re.sub(r"<br\s*/?>", "\n", body, flags=re.IGNORECASE)

    text = _TAG.sub("", body)
    text = html_mod.unescape(text)
    text = _WS.sub(" ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    text = _BLANKS.sub("\n\n", text)
    return title, text.strip()


def _fetch_one(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        final_url = r.geturl() or url
        raw = r.read(_MAX_BYTES)
        headers = r.headers
        ctype = (headers.get("Content-Type") or "").lower()

    raw = _decompress(raw, headers)
    page = _decode(raw, headers)

    if "text/plain" in ctype or "application/json" in ctype:
        return document(final_url, "", page.strip()[:_MAX_TEXT], source_url=url)

    title, text = _to_text(page)
    return document(final_url, title, text[:_MAX_TEXT], source_url=url)


class LocalHttpExtractProvider(BaseWebSearchProvider):
    NAME = "local-http"
    DISPLAY_NAME = "Local HTTP（免费·无第三方）"
    KEY_ENV = ""
    EXTRACT = True
    KEYLESS = False

    def is_available(self) -> bool:
        # 不需要任何密钥，永远可用
        return True

    def is_keyless_available(self) -> bool:
        return False

    def supports_search(self) -> bool:
        return False

    def supports_extract(self) -> bool:
        return True

    def extract(self, urls: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        """并发抓取。旧版是串行 for 循环，每个 URL 30s 超时，
        5 个链接最坏要等 150s。现在最多 4 路并发，且结果顺序与入参一致。"""
        if not urls:
            return []

        def _one(u: str) -> dict[str, Any]:
            try:
                return _fetch_one(u)
            except urllib.error.HTTPError as e:
                return {"url": u, "title": "", "content": "", "raw_content": "",
                        "error": f"HTTP {e.code}"}
            except Exception as e:  # noqa: BLE001
                return {"url": u, "title": "", "content": "", "raw_content": "",
                        "error": f"{type(e).__name__}: {str(e)[:120]}"}

        def _body() -> list[dict[str, Any]]:
            workers = min(4, len(urls))
            if workers == 1:
                return [_one(urls[0])]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                return list(pool.map(_one, urls))

        return run_extract("Local HTTP", logger, urls, _body)

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": self.DISPLAY_NAME,
            "badge": "free",
            "tag": "直接 HTTP 抓取并用标准库剥离 HTML，不调用任何第三方服务，零费用。"
                   "不渲染 JS，需要 JS 的页面请改用 browser 工具。",
            "env_vars": [],
        }
