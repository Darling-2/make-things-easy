"""出站 HTTP 守卫 —— 不跟随重定向、不吃环境代理。

urllib 默认跟随 302 且保留 Authorization 头：对端被攻陷或开放
重定向即可把带凭据请求搬到异地 origin、https 降级 http。
HTTP_PROXY 环境变量同理能把请求整体搬给代理。所有带凭据的
出站请求（模型网关、MCP HTTP、A2A）共用这一个 opener：
重定向以 3xx 响应原样返回调用方定性，不自动跟随。
"""
from __future__ import annotations

import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def no_redirect_opener() -> urllib.request.OpenerDirector:
    """禁重定向 + 禁环境代理的 opener（每次新建，线程安全）。"""
    return urllib.request.build_opener(
        _NoRedirect, urllib.request.ProxyHandler({}))


def urlopen_no_redirect(req, timeout: float):
    return no_redirect_opener().open(req, timeout=timeout)
