"""transport —— 驱动层唯一的 HTTP JSON 出口。

为什么单独一层
--------------
`http`（外部 agent 端点）与 `api_agent`（默认 agent 包住模型 API）都要
POST JSON、都要处理超时/非 2xx/坏 JSON/响应体上限。两份实现迟早会在
"错误响应读不读、body 上限多大"上分叉。收口到这里之后，两份驱动只关心
自己的协议形状。

不拼 URL，端点由调用方完整给出。密钥查找与模型主路同源
（``config.secret``：进程环境 → private/secrets.env → stack.env），
此前只读 os.environ，用户把 key 放 secrets.env 时 api/http 驱动
读不到、主路却读得到——双口径在这里收口。config 是 0 层，
drivers 向下依赖不违规（test-architecture A4）。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

MAX_BODY = 4 * 1024 * 1024


def auth_headers(headers: dict | None = None,
                 api_key_env: str = "") -> dict:
    """JSON 请求头 + 可选 Bearer。

    密钥按主路口径取：os.environ → config/private/secrets.env →
    config/stack.env（config.secret 单一入口）。查不到不加头——
    本地无鉴权网关照常工作。密钥只进请求头，不落日志/转录。
    """
    out = {"Content-Type": "application/json",
           "Accept": "application/json", **(headers or {})}
    name = str(api_key_env or "").strip()
    key = (os.environ.get(name) or "").strip() if name else ""
    if name and not key:
        try:
            from agent_stack import config as _cfg
            key = _cfg.secret(name).strip()
        except Exception:  # noqa: swallow（密钥源不可用=未配置，不加头照常发）
            key = ""
    if key:
        out.setdefault("Authorization", f"Bearer {key}")
    return out


def post_json(endpoint: str, payload: dict, *, headers: dict | None = None,
              timeout: float = 600.0) -> tuple[int, dict | None, str]:
    """POST 一个 JSON 对象。返回 `(http_status, data, error)`。

    - 网络错误 / 超时：`status=0`，`data=None`，`error` 是原因；
    - 非 2xx：`status=code`，`data=None`，`error` 带响应体前 1200 字；
    - 2xx 但响应不是 JSON 对象：`status=code`，`data=None`，`error` 说明；
    - 成功：`status=code`，`data=dict`，`error=""`。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read(MAX_BODY + 1)
            status = int(getattr(resp, "status", 0) or 0)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(2000).decode("utf-8", "replace")
        except OSError:  # noqa: swallow（错误响应体读不到：状态码本身已足够定位）
            detail = ""
        return int(exc.code or 0), None, f"HTTP {exc.code}：{detail[:1200]}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, None, f"HTTP 请求失败：{type(exc).__name__}: {exc}"
    except ValueError as exc:  # 非法 URL 等配置错误
        return 0, None, f"HTTP 请求配置错误：{exc}"
    if len(raw) > MAX_BODY:
        return status, None, f"响应超过 {MAX_BODY} 字节上限"
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        return status, None, f"响应不是合法 JSON：{exc}"
    if not isinstance(data, dict):
        return status, None, "响应不是 JSON 对象"
    return status, data, ""


__all__ = ["MAX_BODY", "auth_headers", "post_json"]
