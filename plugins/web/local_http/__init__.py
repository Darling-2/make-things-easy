"""Local HTTP web extract provider — 免费、无第三方。"""
from plugins.web.local_http.provider import LocalHttpExtractProvider


def register(ctx) -> None:
    ctx.register_web_search_provider(LocalHttpExtractProvider())
