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
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime

MAX_BODY = 4 * 1024 * 1024
#: 上游重试等待头的最大采信秒数（与 resilience.RETRY_AFTER_CAP_S 一致）。
RETRY_AFTER_CAP_S = 60


def _retry_after_s(headers) -> int:
    """从 HTTPError 头里解析 Retry-After / Retry-After-ms；无则 0。

    三种真实形态：秒数、`Retry-After-ms`（毫秒）、HTTP-date。与
    `gateways/model/gateway.py::_retry_after_s` 同一口径，只把"厂商真的
    说了"变成 `cool=N` 写进错误串，让重试等待遵守上游，避免盲等。
    """
    if headers is None:
        return 0
    try:
        for name in ("Retry-After-ms", "x-ms-retry-after-ms"):
            raw = headers.get(name)
            if raw is not None and str(raw).strip().isdigit():
                return min(RETRY_AFTER_CAP_S,
                           max(1, int(str(raw).strip()) // 1000 or 1))
        raw = str(headers.get("Retry-After") or "").strip()
        if not raw:
            return 0
        if raw.isdigit():
            v = int(raw)
        else:
            v = int(parsedate_to_datetime(raw).timestamp() - time.time())
        return min(RETRY_AFTER_CAP_S, max(1, v))
    except Exception:  # noqa: BLE001  # noqa: swallow（头怪异=没给，按退避走）
        return 0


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


def _resolve_stall_s(stall_s: float | None) -> float:
    """未显式给 stall 时读环境变量；非法值退回 120s。"""
    if stall_s is not None:
        return stall_s
    try:
        return float(os.environ.get(
            "AGENT_STACK_API_STREAM_STALL_S", "120") or 0)
    except ValueError:
        return 120.0


def _maybe_read_sse(resp, *, status: int, ctype: str, want_stream: bool,
                    stall_s: float, ttft_timeout_s: float, deadline: float,
                    on_meta: dict | None):
    """命中 SSE 响应时读取并聚合；未命中（返回 None）则走普通整段读取。

    命中时的返回形状与 post_json 一致（含错误三元组）。
    """
    if not (status == 200 and (want_stream or "text/event-stream" in ctype)
            and "text/event-stream" in ctype):
        return None
    from agent_stack.ports import sse as _SSE
    data, err, meta = _SSE.read_sse(
        resp, stall_s=float(stall_s or 0),
        ttft_timeout_s=float(ttft_timeout_s or 0),
        deadline=deadline)
    if on_meta is not None:
        on_meta.update(meta)
    if err:
        return status, None, err
    return status, data, ""


def _http_error_result(exc: urllib.error.HTTPError) -> tuple[int, dict | None, str]:
    """把 HTTPError 转成带响应体摘要和 Retry-After 冷却的错误三元组。"""
    detail = ""
    try:
        detail = exc.read(2000).decode("utf-8", "replace")
    except OSError:  # noqa: swallow（错误响应体读不到：状态码本身已足够定位）
        detail = ""
    ra = _retry_after_s(getattr(exc, "headers", None))
    cool = f" cool={ra}" if ra else ""
    return int(exc.code or 0), None, f"HTTP {exc.code}{cool}：{detail[:1200]}"


def _parse_json_body(status: int, raw: bytes) -> tuple[int, dict | None, str]:
    """响应体大小上限检查 + JSON 解析 + 对象类型检查。"""
    if len(raw) > MAX_BODY:
        return status, None, f"响应超过 {MAX_BODY} 字节上限"
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        return status, None, f"响应不是合法 JSON：{exc}"
    if not isinstance(data, dict):
        return status, None, "响应不是 JSON 对象"
    return status, data, ""


def post_json(endpoint: str, payload: dict, *, headers: dict | None = None,
              timeout: float = 600.0, stall_s: float | None = None,
              ttft_timeout_s: float = 0.0,
              on_meta: dict | None = None) -> tuple[int, dict | None, str]:
    """POST 一个 JSON 对象。返回 `(http_status, data, error)`。

    - 网络错误 / 超时：`status=0`，`data=None`，`error` 是原因；
    - 非 2xx：`status=code`，`data=None`，`error` 带响应体前 1200 字；
    - 2xx 但响应不是 JSON 对象：`status=code`，`data=None`，`error` 说明；
    - 成功：`status=code`，`data=dict`，`error=""`。

    `payload["stream"]=True` 时按 SSE 读取并聚合回同形 `data`：
    事件级空闲看门狗（`stall_s`，默认取 env 或 120s；见到推理信号放宽到
    240s）超时即断开并返回 `no response / stalled`（UNRESPONSIVE），
    不再干等总超时；活跃度证据写进 `on_meta`（若提供）。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": ("text/event-stream" if payload.get("stream")
                            else "application/json"), **(headers or {})})
    want_stream = bool(payload.get("stream"))
    stall_s = _resolve_stall_s(stall_s)
    started = time.monotonic()
    try:
        from agent_stack.ports.httpguard import urlopen_no_redirect
        with urlopen_no_redirect(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            ctype = ""
            try:
                hdrs = getattr(resp, "headers", None) or {}
                ctype = str(hdrs.get("Content-Type") or "").lower()
            except Exception:  # noqa: swallow（读不到 Content-Type 时按 payload 意图判断）
                ctype = ""
            sse_result = _maybe_read_sse(
                resp, status=status, ctype=ctype, want_stream=want_stream,
                stall_s=stall_s, ttft_timeout_s=ttft_timeout_s,
                deadline=started + float(timeout or 600), on_meta=on_meta)
            if sse_result is not None:
                return sse_result
            raw = resp.read(MAX_BODY + 1)
            if want_stream and status == 200:
                # 网关忽略了 stream 仍回整段 JSON：按非流式正常处理，不报错
                if on_meta is not None:
                    on_meta["stream"] = False
    except urllib.error.HTTPError as exc:
        return _http_error_result(exc)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, None, f"HTTP 请求失败：{type(exc).__name__}: {exc}"
    except ValueError as exc:  # 非法 URL 等配置错误
        return 0, None, f"HTTP 请求配置错误：{exc}"
    return _parse_json_body(status, raw)


def openai_content(data: dict) -> tuple[str, str]:
    """OpenAI 兼容响应 → `(正文, 错误)`。错误为空串才算拿到正文。

    两个驱动（api_agent / http openai 模式）共用这一道守卫，口径与
    网关一致（gateways/model/gateway.py 的 EMPTY/TRUNCATED）：
      · finish_reason=length → `TRUNCATED: ...`（半截正文不放行，
        截断的工具 JSON 被当最终答复是最危险的伪装）；
      · content 缺失/None/空串/纯空白/只有 reasoning → `EMPTY: ...`
        （空串原来在 api_agent 里是 rc=0 成功、None 在 http 里被
        str() 成 "None" 当正文，都是失败伪装）；
      · content 是多模态分片列表 → 只拼 text 分片。
    """
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices \
            or not isinstance(choices[0], dict):
        return "", "EMPTY: 响应缺少 choices[0].message.content"
    choice = choices[0]
    message = choice.get("message") if isinstance(
        choice.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text"))
    text = content if isinstance(content, str) else ""
    finish = str(choice.get("finish_reason") or "").strip().lower()
    if finish == "length":
        return "", (f"TRUNCATED: 输出被 max_tokens 截断"
                    f"（finish_reason=length，正文 {len(text)} 字）")
    if not text.strip():
        return "", (f"EMPTY: 上游返回空内容"
                    f"（finish_reason={finish or '无'}）")
    return text, ""


#: 瞬态 HTTP 状态：模型调用无副作用，有界重试安全。4xx（429 除外）
#: 是参数/鉴权问题，重试只会再错一次。
TRANSIENT_STATUS = frozenset({0, 429, 500, 502, 503, 504})


__all__ = ["MAX_BODY", "RETRY_AFTER_CAP_S", "auth_headers", "post_json",
           "openai_content", "TRANSIENT_STATUS"]
