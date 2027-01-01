"""HTTP 客户端：唯一直接发请求给模型的地方。

2026-10-30 起支持**多供应商**：按模型名解析出 provider，再发到对应的
base_url、用对应的密钥。上层完全不用知道模型是哪家的。

之前这里是"一个 base_url 写死"，加第二家供应商（AMD Radeon）时才发现
没有地方能表达"这个名字属于另一家、要发到别处、用另一个密钥"。
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from email.utils import parsedate_to_datetime

import agent_stack.gateways.model.providers as providers
import agent_stack.gateways.model.usage as usage
from ...core import token_budget as _TB

# 错误用前缀标记而不是抛异常：调用方遍布各执行入口，
# 每一处都要 try/except 会把主干逻辑埋掉。约定：返回以 __ERROR__ 开头的
# 字符串就是失败，调用方据此降级。
ERR = "__ERROR__"

#: 停止闸门的标记。**前缀**而不是子串：上游正文里出现 "STOPPED"
#: （"instance has been STOPPED" 之类）是真故障，不是我们拦的，
#: 必须照旧换人并设冷却。见 `__init__._is_down`。
STOPPED_MARK = f"{ERR} STOPPED"

#: 本地限速计划闸的标记（rateplan.gate 拦下的）。与 STOPPED 同类：不是
#: 上游坏了——但与 STOPPED 不同：**换人有意义**（换一家没打满的就能发），
#: 所以 `_is_down` 对它判 True（设精确冷却、换下一个候选）。
RATEPLAN_MARK = f"{ERR} RATEPLAN"

#: 付费硬闸的标记（paid_block_reason 拦下的）。用户口径（2026-11-06）：
#: "完全杜绝使用付费模型的可能，默认不用，除非特别开启对应供应商的。"
#: 换人有意义（换一个免费的就能发）→ `_is_down` 判 True。
PAID_MARK = f"{ERR} PAID_BLOCKED"

#: 空内容标记：HTTP 200 但正文为空（reasoning 烧完 / choices 为空）。
#: 与 TRUNCATED 分开：空可能是预算被 reasoning 吃光，也可能是模型真给不出。
EMPTY_MARK = f"{ERR} EMPTY"

#: 截断标记：finish_reason=length，输出被 max_tokens 切断（可能带半截正文）。
#: 这是**预算问题不是模型故障**：上层先有界升档重试（core.token_budget
#: .escalate），升无可升才换候选，且不给模型设冷却——把预算不足记成
#: 模型能力不行，会把一圈健康模型逐个打进冷却。半截正文不放行：
#: 截断的 JSON/裁决被当完整结果往下传，比报错危险得多。
TRUNCATED_MARK = f"{ERR} TRUNCATED"

# 429/5xx 才判"这个模型现在不能用"；其它 4xx 多半是参数问题。
# 这条口径从 model-allocator 继承，**不要改**——误杀一个可用模型，
# 代价是任务白跑一轮。
DOWN_CODES = (429, 500, 502, 503, 504)


# 上游坏了会返回 HTML 而不是模型输出。**HTTP 200 + HTML 比 502 更危险**：502 会被当成"上游挂了"处理，HTML
# 却会被当成正常回复继续往下传——审计会把 <audio controls> 当产物内容读，然后给出莫名其妙的判定。
# 三个模型都返回 `<audio controls src="http://...">`。
GARBAGE_MARKS = ("<audio controls", "<!DOCTYPE", "<html", "<?xml", "<head>")


def _looks_like_garbage(text: str) -> bool:
    head = (text or "").lstrip()[:400].lower()
    return any(m.lower() in head for m in GARBAGE_MARKS)


def _strip_think(text: str) -> str:
    """去掉推理模型的思考段。

    实测（AMD MiniCPM5-2B）：返回 `用户要求只回答两个字"收到"。\\n</think>\\n\\n收到`
    ——思考过程在 `</think>` 之前，答案在之后。如果不清掉，`parse_json` 会先撞上
    思考里的花括号，把 JSON 解析搞坏。

    只在标签存在时处理，且取**最后一个** `</think>` 之后的部分（有的模型会
    分段思考，多次输出这个标签）。
    """
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    return text


def _retry_after_s(value) -> int:
    """Retry-After 头 → 秒数。解析不出 = 0（调用方回退到冷却阶梯）。

    两种合法形态（RFC 7231）：`120`（秒）或 HTTP-date。只有**真的给了**
    才返回——429 带着明确的"几秒后再来"时，用它当冷却比任何猜测都准。
    夹取 [1, 3600]：负数/0 没意义，超一小时的"冷却"不该由一个头决定。
    """
    try:
        s = str(value or "").strip()
        if not s:
            return 0
        if s.isdigit():
            v = int(s)
        else:
            dt = parsedate_to_datetime(s)
            v = int(dt.timestamp() - time.time())
        return min(3600, max(1, v))
    except Exception:  # noqa: BLE001  # noqa: swallow（头格式怪异 = 没给，按 0 走阶梯）
        return 0


def _free_only() -> bool:
    """面板总开关 models.free_only。读不到按默认开（花钱的事宁可保守）。"""
    try:
        from agent_stack import limits as _L
        return bool(_L.get("models.free_only"))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时按默认开）
        return True


def _free_known(model: str, p) -> bool:
    """这个模型名在这条路上**已知免费**吗。

    默认接受排序表里**同一供应商**的 `free: true` 条目或注册表的模型 meta。
    但 `free_default: false` 的供应商必须有逐模型 `free: true` 才能放行，
    避免旧 rank 快照把未知模型误报成免费。别的 provider 的 free:true
    不能给这条按量计费路线背书——同名模型在 custom 免费、在 groq 收费是常态。
    查不到 = 不已知 = 按付费处理（fail-closed，同 policy._paid 口径）。
    """
    try:
        meta = p.meta(model)
    except Exception:  # noqa: BLE001  # noqa: swallow（provider元数据读失败按未知处理，付费判定fail-closed不误报免费）
        meta = {}
    spec = getattr(p, "spec", {})
    if isinstance(spec, dict) and spec.get("free_default") is False:
        return meta.get("free") is True
    prov = str(getattr(p, "name", "") or "")
    try:
        import agent_stack.gateways.model.policy as _policy
        if prov:
            for e in _policy.entries():
                if (str(e.get("model") or "") == model
                        and str(e.get("provider") or "") == prov
                        and e.get("free") is True):
                    return True
    except Exception:  # noqa: BLE001  # noqa: swallow（表读不出 → 不已知，按付费）
        pass
    # 名字自带免费声明（上游目录的命名约定，如 ...:free）。
    if str(model or "").endswith(":free"):
        return True
    return meta.get("free") is True


def paid_block_reason(model: str, provider: str) -> str | None:
    """付费硬闸。可发 → None；拦下 → 原因串（gateway.chat 在出口处调用）。

    判定顺序（用户口径 2026-11-06：完全杜绝付费，默认不用，除非特别
    开启对应供应商）：
      1. 面板 `models.free_only` 关了 → 不拦（全局开关仍归面板管）。
      2. 解析出的供应商声明了 `allow_paid: true` → 不拦（供应商粒度开洞）。
      3. 这家**不按量计费**（metered=False）→ 不拦——llmhub 这类聚合器的
         统一 key 没有按次计费，挂牌收费条目实际走免费上游；keyless 层
         （g4f）同理。真实账单风险只存在于"direct + 有自己凭据"的
         供应商（groq/mistral/…），闸只设防这一层。
      4. 按量计费但凭据还没配 → 不拦（产生不了账单）。
      5. 模型名"已知免费"（rank 表或注册表有 `free: true`）→ 放行。
      6. 其余一律拦：查不到免费依据的模型 = 按付费处理（fail-closed）。
    无法确认付费安全时 fail-closed，包括探活请求。
    """
    try:
        if not _free_only():
            return None
        p = providers.resolve(model, provider)
        if p.allow_paid:
            return None
        if not p.metered:
            return None                 # 非按量计费：没有真实账单风险
        if p.needs_key and not p.key:
            return None                 # 凭据都没配：产生不了账单
        if _free_known(model, p):
            return None
        return (f"PAID_BLOCKED {p.name}/{model} 无免费依据且该供应商未开启 "
                f"allow_paid（用户口径：默认杜绝付费；要开就改 providers.json）")
    except Exception as exc:
        return f"PAID_BLOCKED {provider}/{model} 无法确认付费安全：{type(exc).__name__}"


def _accepts_kw(fn, name: str) -> bool:
    """可调用对象是否显式接受该关键字参数或 **kwargs（兼容旧签名桩）。"""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):  # noqa: swallow（签名不可读时按不接受新参数处理，走旧调用形状）
        return False
    for param in params:
        if param.kind is param.VAR_KEYWORD:
            return True
        if (param.name == name
                and param.kind in (param.POSITIONAL_OR_KEYWORD,
                                   param.KEYWORD_ONLY)):
            return True
    return False


def _post_variants(model: str, messages: list[dict], max_tokens: int,
                   temperature: float, stream_on: bool,
                   response_format: dict | None = None) -> list[dict]:
    """请求体变体：SSE+usage → SSE → 非流式（网关不支持时逐级降级重试）。"""
    variants: list[dict] = []
    base = {"model": model, "messages": messages,
            "temperature": temperature, "max_tokens": max_tokens}
    if response_format is not None:
        base["response_format"] = dict(response_format)
    if stream_on:
        variants.append({**base, "stream": True,
                         "stream_options": {"include_usage": True}})
        variants.append({**base, "stream": True})
    variants.append(base)
    return variants


def _read_post_response(r, timeout: int, meta: dict | None
                        ) -> tuple[dict | None, str]:
    """读一次响应：SSE 流或普通 JSON。返回 (响应体, 流式错误文本)。"""
    hdrs = getattr(r, "headers", None) or {}
    ctype = str(hdrs.get("Content-Type") or "").lower()
    if "text/event-stream" in ctype:
        from agent_stack.ports import sse as _SSE
        try:
            stall = float(os.environ.get(
                "AGENT_STACK_API_STREAM_STALL_S", "120") or 0)
        except ValueError:
            stall = 120.0
        d, serr, smeta = _SSE.read_sse(
            r, stall_s=stall, deadline=time.monotonic() + timeout)
        if meta is not None:
            meta.update(smeta)
        if serr or d is None:
            return None, serr or "EMPTY: 流式无输出"
        return d, ""
    return json.loads(r.read().decode()), ""


_RESPONSE_FORMAT_400_MARKS = (
    "response_format", "unsupported parameter", "unknown field",
    "unknown parameter", "unrecognized parameter",
    "unrecognized request argument", "extra_fields", "extra fields",
)


def _http_detail(e) -> str:
    """读一次 HTTP 错误体（≤300 字符），读不出只保留状态码。"""
    try:
        return e.read().decode(errors="replace")[:300]
    except Exception:  # noqa: BLE001  # noqa: swallow（HTTP错误体读不出只保留状态码，降级判定仍按码走）
        return ""


def _is_response_format_400(detail: str) -> bool:
    """这个 400 是否因上游不认识 response_format 参数。"""
    low = str(detail or "").lower()
    return any(mark in low for mark in _RESPONSE_FORMAT_400_MARKS)


def _http_error_message(e, vi: int, variants: list[dict],
                        detail: str | None = None) -> str | None:
    """HTTP 错误的处置：流式选项不兼容返回 None 让调用方降级重试，否则给错误文本。"""
    if detail is None:
        detail = _http_detail(e)
    low = detail.lower()
    if (e.code == 400 and vi < len(variants) - 1
            and ("stream" in low or "stream_options" in low)):
        return None
    ra = _retry_after_s((e.headers or {}).get("Retry-After")
                        if e.headers else None)
    cool = f" cool={ra}" if ra else ""
    return f"{ERR} HTTP {e.code}{cool}: {detail}"


def _record_served_model(d, model: str, meta: dict | None) -> None:
    """把响应体里的 served_model / requested_model 写进调用方 meta。"""
    if meta is not None and isinstance(d, dict):
        meta["served_model"] = str(d.get("model") or "")
        meta["requested_model"] = str(model)
        if meta["served_model"] and meta["served_model"] != str(model):
            meta["model_mismatch"] = True
            print(f"model mismatch: requested {model!r}, "
                  f"served {meta['served_model']!r}", file=sys.stderr)


def _parse_usage(d) -> tuple[int | None, int | None]:
    """解析 usage：只接受非负整数；缺 usage 记一句并保持未知（None）。"""
    u = d.get("usage") or {}
    in_tok = out_tok = None
    try:
        values = [u[k] for k in ("prompt_tokens", "completion_tokens")]
        if all(v is not None and not isinstance(v, bool) and int(v) >= 0
               and float(v) == int(v) for v in values):
            in_tok, out_tok = map(int, values)
    except (KeyError, TypeError, ValueError, OverflowError):
        print("model response usage unavailable; token quota remains unknown", file=sys.stderr)
    return in_tok, out_tok


def _choice_text(choice: dict) -> str:
    """从 choice.message.content 提正文（多模态分片只拼 text，去 think 标签）。"""
    message = choice.get("message") if isinstance(
        choice.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list):
        # 多模态分片形状：只拼 text 分片，其余分片不是正文。
        content = "".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict)
            and part.get("type") in (None, "text"))
    return _strip_think(content if isinstance(content, str) else "")


def _finish_post_response(d, model: str, max_tokens: int, allow_empty: bool,
                          meta: dict | None) -> tuple[str, int | None, int | None]:
    """把响应体收尾成 (正文, prompt_tokens, completion_tokens)。"""
    _record_served_model(d, model, meta)
    in_tok, out_tok = _parse_usage(d)
    choices = d.get("choices") if isinstance(d, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices \
        and isinstance(choices[0], dict) else {}
    text = _choice_text(choice)
    finish = str(choice.get("finish_reason") or "").strip().lower()
    if finish == "length" and not allow_empty:
        return (f"{TRUNCATED_MARK} 输出被 max_tokens={max_tokens} "
                f"截断（finish_reason=length，正文 {len(text)} 字）",
                in_tok, out_tok)
    if _looks_like_garbage(text):
        return f"{ERR} BAD_BODY 上游返回了 HTML/垃圾内容：{text[:80]}", in_tok, out_tok
    # 空回复**不是成功**。推理模型会把 token 全花在思考上，正文为空；`{"choices":[]}` / `content: null`
    # 也走这条。tests/test-chat.py 记着，02:03/02:05 空转两轮。
    #
    # `allow_empty` 只给 `health()` 用：max_tokens=4 的 ping 对推理模型
    # 天然是空的，那不是"不能用"——把可用模型误杀的代价是任务白跑一轮。
    if not text.strip() and not allow_empty:
        return (f"{EMPTY_MARK} 上游返回空内容"
                f"（finish_reason={finish or '无'}，"
                f"max_tokens={max_tokens}）", in_tok, out_tok)
    return text, in_tok, out_tok


class _Client:
    """单个供应商的 HTTP 客户端。"""

    def __init__(self, base_url: str, key: str, name: str = "") -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.key = key
        self.name = name or ""

    def _finish_attempt(self, *, out: str, t0: float, attempted_at: float,
                        model: str, agent: str, kind: str, probe: bool,
                        in_tok, out_tok, attempt_id: str, budget,
                        via_magpie: bool, meta) -> None:
        """请求收尾：记用量账本、累计派发 Meter、释放 rateplan 租约。

        任何记账/计量/释放失败都只打 stderr，不影响已得到的请求结果。
        """
        served = str((meta or {}).get("served_model") or "")
        try:
            usage.record(model, provider=self.name, agent=agent, kind=kind,
                         ok=not out.startswith(ERR),
                         ms=int((time.monotonic() - t0) * 1000),
                         err=out, probe=probe, in_tok=in_tok, out_tok=out_tok,
                         attempt_id=attempt_id, attempted_at=attempted_at,
                         operation_id=budget.operation if budget else "",
                         operation_attempt=budget.used if budget else 1,
                         token_usage_known=in_tok is not None and out_tok is not None,
                         supply="magpie" if via_magpie else "",
                         served_model=served)
        except Exception as exc:
            print(f"model ledger write failed: {type(exc).__name__}", file=sys.stderr)
        try:
            from .attempts import current_meter
            meter = current_meter.get()
            if meter is not None and not probe:
                meter.record(in_tok, out_tok)
        except Exception:  # noqa: BLE001  # noqa: swallow（计量失败不拖垮模型调用，账本行仍在）
            pass
        try:
            import agent_stack.gateways.model.rateplan as rateplan
            rateplan.release(attempt_id, in_tok=in_tok, out_tok=out_tok)
        except Exception as exc:
            print(f"model reservation release failed: {type(exc).__name__}", file=sys.stderr)

    def post(self, model: str, messages: list[dict], max_tokens: int,
             timeout: int, temperature: float, allow_empty: bool = False,
             agent: str = "", kind: str = "chat", probe: bool = False,
             session_id: str = "", meta: dict | None = None,
             via_magpie: bool = False,
             response_format: dict | None = None) -> str:
        """每次本地 HTTP 尝试均过付费和限额闸，持租约至记账完成，探活不例外。

        `via_magpie=True`：请求由外部 Magpie 供给发出——本地 rateplan 闸
        不再重复限流（Magpie 自己按真实响应做 429 休息/退避），账本记
        `supply=magpie` 与响应 `served_model`（串模型标 `model_mismatch`）。
        """
        why_paid = paid_block_reason(model, self.name)
        if why_paid:
            return f"{ERR} {why_paid}"
        from .attempts import current
        budget = current.get()
        if budget is not None and not budget.take():
            return f"{ERR} {budget.deny_message()}"
        attempt_id = uuid.uuid4().hex
        if not via_magpie:
            try:
                import agent_stack.gateways.model.rateplan as rateplan
                timeout = max(1, min(timeout, rateplan.MAX_REQUEST_TIMEOUT_S))
                why = rateplan.gate(model, self.name, agent=agent, kind=kind,
                                    attempt_id=attempt_id, timeout=timeout, probe=probe)
            except Exception as exc:
                return f"{RATEPLAN_MARK} reservation unavailable: {type(exc).__name__}"
            if why:
                return f"{ERR} {why}"
        t0 = time.monotonic()
        attempted_at = time.time()
        if budget is not None:
            timeout = max(1, min(timeout, int(budget.remaining_s())))
        in_tok = out_tok = None
        out = f"{ERR} REQUEST_ABORTED"
        rf_kw = ({"response_format": response_format}
                 if response_format is not None
                 and _accepts_kw(self._post, "response_format") else {})
        try:
            if via_magpie:
                out, in_tok, out_tok = self._post(
                    model, messages, max_tokens, timeout, temperature,
                    allow_empty, session_id=session_id, meta=meta, **rf_kw)
            else:
                # 直连路径保持原调用形状（位置参数），测试/适配层对
                # `_post` 的旧签名打桩不会被关键字参数打坏。
                out, in_tok, out_tok = self._post(
                    model, messages, max_tokens, timeout, temperature,
                    allow_empty, **rf_kw)
        except Exception as exc:
            out = f"{ERR} {type(exc).__name__}: {exc}"
        finally:
            self._finish_attempt(
                out=out, t0=t0, attempted_at=attempted_at, model=model,
                agent=agent, kind=kind, probe=probe, in_tok=in_tok,
                out_tok=out_tok, attempt_id=attempt_id, budget=budget,
                via_magpie=via_magpie, meta=meta)
        return out

    def _post(self, model: str, messages: list[dict], max_tokens: int,
              timeout: int, temperature: float,
              allow_empty: bool, *, session_id: str = "",
              meta: dict | None = None,
              response_format: dict | None = None) -> tuple[str, int | None, int | None]:
        """发请求。返回 (正文, prompt_tokens, completion_tokens)，缺 usage 为 None。

        `meta`（可选）由调用方传入以带出响应元数据：`served_model` 是响应体
        的 `model` 字段（Magpie 实际服务的模型），用于串模型检测。

        默认走 SSE 流式（`AGENT_STACK_MODEL_STREAM=0` 可关）：事件级活跃度
        看门狗能在上游静默挂死时提前断开（不再干等总超时），推理/心跳增量
        不被误判；网关不支持 stream / stream_options 时自动降级重试。
        """
        stream_on = os.environ.get("AGENT_STACK_MODEL_STREAM", "1") != "0"
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self.key}"}
        if session_id:
            headers["X-Magpie-Session"] = str(session_id)
        d = None
        phases = ([response_format, None] if response_format is not None
                  else [None])
        try:
            for phase_rf in phases:
                variants = _post_variants(
                    model, messages, max_tokens, temperature, stream_on,
                    response_format=phase_rf)
                done = False
                for vi, payload in enumerate(variants):
                    req = urllib.request.Request(
                        f"{self.base_url}/chat/completions",
                        data=json.dumps(payload).encode(),
                        headers=headers, method="POST")
                    try:
                        with urllib.request.urlopen(req, timeout=timeout) as r:
                            d, stream_err = _read_post_response(r, timeout, meta)
                            if stream_err:
                                return f"{ERR} {stream_err}", None, None
                        done = True
                        break
                    except urllib.error.HTTPError as e:
                        detail = _http_detail(e)
                        if (phase_rf is not None and e.code == 400
                                and _is_response_format_400(detail)):
                            break
                        msg = _http_error_message(e, vi, variants, detail)
                        if msg is None:
                            continue
                        return msg, None, None
                if done:
                    break
            return _finish_post_response(d, model, max_tokens, allow_empty, meta)
        except Exception as exc:  # noqa: BLE001
            return f"{ERR} {type(exc).__name__}: {exc}", None, None

    def list_models(self, timeout: int = 20) -> list[str]:
        """GET /models：这家现在提供哪些模型名。

        `catalog.discover()` 用它找"网关列了但排序表里没有"的模型。
        放在这里而不是 catalog 里，是为了守住"HTTP 只从 gateway 出"这条线
        ——`tests/test-architecture.py` 的 A1 就是查这个。
        """
        req = urllib.request.Request(
            f"{self.base_url}/models",
            headers={"Authorization": f"Bearer {self.key}"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode())
        except Exception:  # noqa: BLE001  # noqa: swallow（列不出来就当没有）
            return []
        return [str(m.get("id") or "") for m in (d.get("data") or [])
                if isinstance(m, dict) and m.get("id")]


_clients: dict[str, _Client] = {}


def client_for(model: str, provider: str = "") -> _Client:
    """按模型解析供应商，取（并缓存）对应客户端。

    `provider` 是排序表里的标签，可能是**真供应商**（amd/nvidia/g4f/magpie），
    也可能只是聚合器背后的**上游标签**（custom/ovh/kilo）。`providers.resolve()`
    只认前者，后者继续按名字兜底到默认网关——行为与改动前一致。

    连接参数取 `p.endpoint`：2026-11-02 起注册表声明 `egress: gateway`，
    所有来源（含 nvidia/nous/amd/g4f）的请求都改发本地网关，直连方式
    不再出网。客户端仍按**原标签**缓存和记账，所以冷却键、用量统计、
    家族判断不会被出口重定向搅在一起。
    """
    p = providers.resolve(model, provider)
    ep = p.endpoint
    if p.name not in _clients:
        _clients[p.name] = _Client(ep.base_url, ep.key, p.name)
    return _clients[p.name]


def _stop_reason() -> str:
    """正在收工 → 返回原因；不在收工 / 读不到旗 → 空串（**不拦**）。

    与 `runtime/liveness._blocked_by_stop` 同一条口径，理由也一样：
      · **读不到旗不拦**：本模块被 v2 脚本和 v3 包两边 import，那条路上
        `agent_stack` 未必就绪。漏拦的代价是多花一次调用，抛异常的代价是
        **整个模型层不可用**——两边不在一个量级。
      · **认死 `is True`**：测试把 `runtime.shutdown` 换成假模块时，`requested()`
        返回的 Mock **恒为真**，于是所有模型调用都发不出去，报错看起来像
        "网关坏了"。宁可漏一格，不误杀整条链。
    """
    try:
        from agent_stack.runtime import shutdown as SHUTDOWN
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到旗 = 不拦，见上）
        return ""
    if SHUTDOWN.requested() is not True:
        return ""
    return str(SHUTDOWN.reason() or "停止")


#: Magpie 供给失败后允许直连重试一次的 HTTP 码：鉴权被拒（key 轮换/
#: 网关开鉴权而本地 key 不对）与网关侧 5xx。429 不在此列——Magpie
#: 的职责就是 429 休息/退避，错误串带 cool= 交上层候选链换人，
#: 直连重试会绕开休息语义（既有钉住行为）。400/404 等参数/模型类
#: 错误直连同模型大概率同错，不重试。EMPTY/TRUNCATED/BAD_BODY 是
#: 已产生 usage 的响应，重试等于重复花额度，不重试。
_MAGPIE_FAILOVER_HTTP = frozenset({401, 403, 500, 502, 503, 504})
#: 连接类失败（请求根本没到网关，无 usage）：URLError/连接被拒/DNS。
#: TimeoutError 不在此列——超时可能上游已处理并计费，重试有重复
#: 消费风险，交上层候选链处置。
_MAGPIE_FAILOVER_EXC = ("URLError", "ConnectionError",
                        "ConnectionRefusedError", "ConnectionResetError",
                        "gaierror")


def _magpie_failover_worthy(out: str) -> bool:
    """Magpie 这次失败是否值得直连重试一次（白名单，其余一律不）。"""
    if not isinstance(out, str) or not out.startswith(ERR + " "):
        return False
    rest = out[len(ERR) + 1:]
    m = re.match(r"HTTP (\d{3})\b", rest)
    if m:
        return int(m.group(1)) in _MAGPIE_FAILOVER_HTTP
    return any(rest.startswith(name + ":") or rest.startswith(name + " ")
               for name in _MAGPIE_FAILOVER_EXC)


class Gateway:
    """门面。上层只调 `chat()` / `health()`，不关心供应商是谁。"""

    def __init__(self, default_timeout: int = 180) -> None:
        self.default_timeout = default_timeout

    def chat(self, model: str, prompt: str, system: str = "",
             max_tokens: int = _TB.TEXT_TOKENS, timeout: int | None = None,
             temperature: float = 0.2, allow_empty: bool = False,
             agent: str = "", kind: str = "chat", probe: bool = False,
             provider: str = "", session_id: str = "",
             response_format: dict | None = None) -> str:
        """一次补全。失败返回 `__ERROR__ ...`，不抛。

        `provider` 显式指定接入点（排序表里的标签）。只有**真供应商**才生效，
        `custom`/`ovh` 这类上游标签会被忽略并退回按名字解析——见 `client_for`。
        `agent` / `kind` 只用于记账，不影响请求内容。
        `probe=True` 是探活请求，查询用量时会被排除——否则定时探活会把
        "使用频次"整个污染掉。

        `session_id`（2026-12-26）：外部供给（Magpie）的会话亲和标识，写进
        `X-Magpie-Session`。调用方不给时按 `(agent, kind)` 派生一个稳定的
        默认值——跨轮不变，不同角色/任务类型不同。**模型名永远是我方选定
        的明确 id**；路由伪模型（`auto:*` / `role_routed`）在出口直接拒绝。
        """
        why = _stop_reason()
        if why:
            # **这里是全系统唯一直接发模型请求的地方**，所以闸门装在这里，
            # 而不是装在四个"发活通路"上逐个追。上层 `complete()` /
            # `chat_as()` / `complete_json()` / `review()` 都从这一行走，
            # 而调用点远比四条通路多：`scripts/daily_review.py:314`、
            # `scripts/dispatch.py:149` 等旧入口的兜底都不在"发活通路"那几道闸门里。
            # 一次 `systemctl stop` 期间只要有人走到这儿，就是最坏 180 秒的
            # 等待——那正是把优雅停止拖过 `TimeoutStopSec` 的东西。
            #
            # 返回带 `STOPPED` 前缀的 ERR：`__init__._is_down()` 对它判 False，
            # 于是候选链**立刻 break**、`policy.fail()` 一次都不写。
            # 收工是我们自己的事，不该把健康的模型打进冷却。
            return f"{STOPPED_MARK} 停止中：不发模型调用（{why}）"
        import agent_stack.gateways.model.policy as _policy
        if _policy.is_role_routed(model):
            # 选模权在我方：Magpie 的跨模型路由伪模型（auto:executor 等）
            # 不许进入任何请求——传明确模型 id 才能保证盲审家族与预算可控。
            return (f"{ERR} ROLE_ROUTED_BLOCKED: {model} 是外部网关路由伪模型，"
                    f"本系统只发明确模型 id")
        why_paid = paid_block_reason(model, provider)
        if why_paid:
            return f"{ERR} {why_paid}"
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        masker = None
        try:
            from ...ports import masking as _MASKING
            if _MASKING.enabled():
                # 出站脱敏：敏感值换成稳定占位符再发上游（默认关）。
                # 脱敏失败 fail-closed：宁可不发，也不把原文发出去。
                masker = _MASKING.Masker()
                msgs = masker.mask_obj(msgs)
        except Exception as exc:  # noqa: BLE001（脱敏失败直接拦请求）
            return f"{ERR} OUTBOUND_MASK_FAILED: {type(exc).__name__}: {exc}"
        via_magpie = False
        sid = ""
        client = None
        try:
            import agent_stack.gateways.model.magpie as _MAGPIE
            supply = _MAGPIE.resolve()
        except Exception as exc:  # noqa: BLE001（能力配置写坏 = fail-closed，不猜）
            return f"{ERR} CAPABILITY_CONFIG: {type(exc).__name__}: {exc}"
        if supply.get("kind") == "external":
            # 上层选模，Magpie 只供同一模型的多个供给条目/账号。
            base, key = _MAGPIE.credentials()
            label = provider or providers.resolve(model, provider).name
            client = _Client(base, key, label)
            via_magpie = True
            sid = session_id or _MAGPIE.session_id(agent or "chat", kind)
        else:
            client = client_for(model, provider)
        meta: dict | None = {} if via_magpie else None
        rf_kw = ({"response_format": response_format}
                 if response_format is not None
                 and _accepts_kw(client.post, "response_format") else {})
        out = client.post(
            model, msgs, max_tokens,
            timeout or self.default_timeout, temperature, allow_empty,
            agent, kind, probe, session_id=sid, meta=meta,
            via_magpie=via_magpie, **rf_kw)
        if (via_magpie and not probe
                and supply.get("mode") == "prefer_external"
                and _magpie_failover_worthy(out)):
            # 供给 failover 第二档：探活时选了 external、请求时网关
            # 鉴权被拒/5xx/连不上 → 直连重试一次（prefer_external 的
            # builtin 本就是保底；external_only 不回退——那正是
            # 「密钥不许落本机」的语义）。结算口径：重试是**新的一次
            # attempt**，走 direct post 的全部闸（付费/rateplan/
            # attempt 预算 take()），账本两行（magpie 失败行 +
            # direct 行）各自结算一次，不重复结算同一次尝试；预算
            # 已耗尽/到时限则不重试、原样返回 Magpie 错误，不拿
            # ATTEMPT_BUDGET 盖掉真实故障。直连端点与 Magpie 同
            # base_url（provider 本身就是 magpie）时不重试同一个
            # 死端点。429/超时/已产生 usage 的失败不在白名单。
            out = self._magpie_failover_direct(
                out, model=model, provider=provider, msgs=msgs,
                max_tokens=max_tokens,
                timeout=timeout or self.default_timeout,
                temperature=temperature, allow_empty=allow_empty,
                agent=agent, kind=kind, magpie_base=client.base_url)
        if masker is not None and isinstance(out, str):
            # 回包里的占位符还原成原值（tool call 参数/正文都在这里回流）。
            out = masker.unmask_text(out)
        return out

    def _magpie_failover_direct(self, first_out: str, *, model: str,
                                provider: str, msgs: list[dict],
                                max_tokens: int, timeout: int,
                                temperature: float, allow_empty: bool,
                                agent: str, kind: str,
                                magpie_base: str) -> str:
        """Magpie 供给失败 → 直连重试一次；不满足任一条件原样返回首错。"""
        if _stop_reason():
            return first_out
        try:
            from .attempts import current as _attempt_current
            budget = _attempt_current.get()
        except Exception:  # noqa: BLE001  # noqa: swallow（读不到预算面不拦，direct post 内仍有 take 闸）
            budget = None
        if budget is not None and budget.deny_message():
            return first_out
        try:
            direct = client_for(model, provider)
        except Exception:  # noqa: BLE001  # noqa: swallow（直连解析失败 = 无保底，原样返回首错）
            return first_out
        if (str(getattr(direct, "base_url", "") or "").rstrip("/")
                == str(magpie_base or "").rstrip("/")):
            return first_out
        print("magpie supply failed "
              f"({first_out.splitlines()[0][:120]}); "
              f"failover direct via {getattr(direct, 'name', '') or 'direct'}",
              file=sys.stderr)
        out = direct.post(
            model, msgs, max_tokens, timeout, temperature, allow_empty,
            agent, kind, False, session_id="", meta=None,
            via_magpie=False)
        if isinstance(out, str) and out.startswith(ERR):
            # 直连也失败：直连错误在前（上层 _is_down/cool 解析认
            # 第一个 HTTP 码），Magpie 首错附后留痕，不静默吞。
            return (f"{out}（magpie 先行失败："
                    f"{first_out.splitlines()[0][:160]}）")
        return out

    def models(self, provider: str = "", timeout: int = 20) -> list[str]:
        """列某家供应商的模型名。`provider` 空则用默认供应商（本地聚合网关）。

        **目录查询默认也不直连。** 2026-11-02 起注册表声明 `egress: gateway`：
        除路由器与显式 `direct: true` 的供应商（magpie 主供、它自己的伪模型
        目录只在 :3425）外，所有来源的 `/v1/models` 都问网关。否则 `status`
        / `discover` 会去直连 nvidia/nous/amd，破坏"所有请求只从网关出"的
        唯一口径。单出口下"某家的目录"就是网关的目录，上游标签已经写在
        模型条目里。

        没有全局出口时保留原行为：按**原始 base_url** 现建一个客户端。
        不能复用 `_clients`——那份缓存按调用方标签存，可能已经指向
        fallback / 出口网关，拿它列目录会把网关的模型误当成这家的。
        """
        name = provider or providers.default_name()
        p = providers.all_providers().get(name)
        eg = providers.egress()
        target = eg if (eg is not None
                        and (p is None or (not p.router and not p.direct))) else p
        if target is None:
            return []
        return _Client(target.base_url, target.key,
                       target.name).list_models(timeout)

    def health(self, model: str, timeout: int = 25) -> bool:
        """能不能用。一次极短的补全——比查健康文件可靠（文件会过期）。

        口径（从 model-allocator 原样继承，不要改）：只有 429/5xx 才判
        不可用。其它 4xx 多半是"参数不对"（比如 max_tokens 太小），
        不代表模型挂了——误杀一个可用模型，代价是任务白跑。
        """
        out = self.chat(model, "ping", max_tokens=_TB.PROBE_TOKENS, timeout=timeout,
                        allow_empty=True, agent="health", kind="probe",
                        probe=True)
        if not out.startswith(ERR):
            return True
        m = re.search(r"HTTP (\d{3})", out)
        if m:
            return int(m.group(1)) not in DOWN_CODES
        return False


_gw: Gateway | None = None


def gateway() -> Gateway:
    """进程内单例。"""
    global _gw
    if _gw is None:
        _gw = Gateway()
    return _gw
