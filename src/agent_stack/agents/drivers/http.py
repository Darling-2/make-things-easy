"""http —— 把任意 HTTP agent 端点当成一个角色会话。

两种协议，都只用标准库：
  · `envelope`（默认）：发 `{protocol, role, prompt, cwd, session_id, model}`，
    期望回 `{output, session_id?, usage?, files?, meta?}`；
  · `openai`：发 OpenAI 兼容的 messages 体（端点由配置**完整给出**，
    本模块不拼接任何供应商路径），期望 `choices[0].message.content`。

为什么端点必须显式配置
----------------------
模型 HTTP 请求在本项目里只有中间件一条合法出口（见
`tests/test-architecture.py` A1）。驱动层的职责是"把活交给哪个 agent"，
不是"替调用方猜供应商"。所以这里不内置任何 URL，只认配置；
文档 `docs/AGENT-ADAPTER.md` 给示例。

失败语义：HTTP 非 2xx / 网络错误 / JSON 坏 → rc=1 并带状态码；
停止信号 → stopped，不伪装成 agent 失败。
"""
from __future__ import annotations

import time

from agent_stack.agents.drivers.base import RunRequest, RunResult, usage_tokens
from agent_stack.agents.drivers.transport import (
    TRANSIENT_STATUS, auth_headers, openai_content, post_json)
from agent_stack.core import token_budget as _TB

PROTOCOL = "agent-stack/http@1"


class HttpDriver:
    """HTTP 驱动。构造参数来自 `config/agents.json` 的驱动条目。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.endpoint = str(opts.get("endpoint") or "").strip()
        self.mode = str(opts.get("mode") or "envelope").strip().lower()
        self.headers = dict(opts.get("headers") or {})
        self.api_key_env = str(opts.get("api_key_env") or "").strip()
        self.system_prompt = str(opts.get("system_prompt") or "")
        self.timeout_s = max(1, int(opts.get("timeout_s") or 600))
        self.default_model = str(opts.get("model") or "")
        # openai 模式的输出预算：原来根本不发 max_tokens，吃供应商默认，
        # 推理模型 reasoning 烧完就空/截断且被当成功。统一档见
        # core.token_budget；显式配置优先，超限降档、空/截断升档重试。
        self.max_tokens = int(opts.get("max_tokens") or _TB.API_AGENT_TOKENS)

    # ── 请求体 ──────────────────────────────────────────────
    def _body(self, req: RunRequest, model: str,
              max_tokens: int | None = None) -> dict:
        if self.mode == "openai":
            messages = []
            if self.system_prompt:
                messages.append({"role": "system",
                                 "content": self.system_prompt})
            messages.append({"role": "user", "content": req.prompt})
            tokens = self.max_tokens if max_tokens is None else max_tokens
            body = {"model": model or self.default_model,
                    "messages": messages, "stream": False}
            if tokens > 0:
                body["max_tokens"] = tokens
            return body
        return {
            "protocol": PROTOCOL,
            "role": req.role,
            "prompt": req.prompt,
            "cwd": str(req.cwd),
            "session_id": req.resume,
            "model": model or self.default_model,
            "topic": req.topic,
            "key": req.key,
            "difficulty": req.difficulty,
        }

    def _parse(self, data: dict, model: str) -> RunResult:
        if self.mode == "openai":
            # 与 api_agent/网关同口径：content=None 原来被 str() 成
            # "None" 当正文 rc=0，空串/截断也伪装成功。现在 EMPTY/
            # TRUNCATED 明确 rc=1，run() 据此有界升档重试。
            content, error = openai_content(data)
            if error:
                return RunResult(rc=1, error=error,
                                 meta={"protocol": PROTOCOL,
                                       "endpoint": self.endpoint})
            tin, tout = usage_tokens(data)
            return RunResult(
                rc=0, out=content, model=str(data.get("model") or model),
                session_id=str(data.get("id") or data.get("session_id") or ""),
                input_tokens=tin, output_tokens=tout,
                meta={"protocol": PROTOCOL, "endpoint": self.endpoint,
                      "mode": self.mode})
        output = data.get("output", data.get("stdout", data.get("text", "")))
        if not isinstance(output, str):
            return RunResult(rc=1, error="响应字段 output 必须是字符串",
                             meta={"protocol": PROTOCOL,
                                   "endpoint": self.endpoint})
        rc = data.get("rc", 0)
        try:
            rc = int(rc)
        except (TypeError, ValueError):
            return RunResult(rc=1, error="响应字段 rc 不是整数",
                             meta={"protocol": PROTOCOL,
                                   "endpoint": self.endpoint})
        files = data.get("files") or []
        if not isinstance(files, list):
            files = []
        conversation = data.get("conversation") or []
        if not isinstance(conversation, list):
            conversation = []
        tin, tout = usage_tokens(data)
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        return RunResult(
            rc=rc, out=output, model=str(data.get("model") or model),
            session_id=str(data.get("session_id") or ""),
            input_tokens=tin, output_tokens=tout,
            files=[str(x) for x in files if str(x).strip()],
            conversation=[x for x in conversation if isinstance(x, dict)],
            meta={**meta, "protocol": PROTOCOL,
                  "endpoint": self.endpoint, "mode": self.mode})

    def _shrink_for_token_limit(self, status: int, error: str,
                                attempt: int, remaining: float,
                                cur_tokens: int):
        """命中可降档的 token 超限且确实缩小了预算时返回新 token 数。

        条件不满足或缩不动（返回值未变小）都返回 None——调用方据此按失败回报，
        不再空转重试。
        """
        if not (self.mode == "openai" and attempt < 2 and remaining > 3
                and _TB.is_token_limit_error(f"HTTP {status}: {error}")):
            return None
        nxt = _TB.shrink(cur_tokens)
        return nxt if nxt < cur_tokens else None

    def _backoff_transient(self, status: int, attempt: int,
                           deadline: float) -> bool:
        """瞬态 HTTP 状态且仍有预算时指数退避；返回是否已 sleep 并应重试。"""
        if not (self.mode == "openai" and attempt < 2
                and status in TRANSIENT_STATUS
                and deadline - time.time() > 3):
            return False
        time.sleep(min(1.5 * (attempt + 1),
                       (deadline - time.time()) / 4))
        return True

    def _should_escalate(self, result: RunResult, attempt: int,
                         deadline: float) -> bool:
        """EMPTY/TRUNCATED 且仍有预算时允许升档重试。"""
        return (attempt < 2 and deadline - time.time() > 3
                and str(result.error or "").startswith(
                    ("EMPTY:", "TRUNCATED:")))

    def _http_error_result(self, started: float, status: int,
                           error: str) -> RunResult:
        """构造一次 HTTP 失败的统一 RunResult。"""
        return RunResult(
            rc=1, elapsed=round(time.time() - started, 1),
            error=error,
            meta={"protocol": PROTOCOL, "endpoint": self.endpoint,
                  "http_status": status})

    # ── 主入口 ──────────────────────────────────────────────
    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        if not self.endpoint:
            return RunResult(rc=1, error="HTTP 驱动缺少 endpoint 配置",
                             meta={"protocol": PROTOCOL})
        # openai 模式是纯模型调用：空/截断升档、瞬态与超限降档都有界
        # 重试（至多 3 次，总时长不超 timeout 预算）。envelope 模式对面
        # 是可能有副作用的外部 agent，不自动重试，只如实回报。
        budget_s = int(req.timeout or self.timeout_s)
        deadline = started + budget_s
        cur_tokens = self.max_tokens
        status, data, error, result = 0, None, "", None
        for _try in range(3 if self.mode == "openai" else 1):
            left = deadline - time.time()
            if left <= 0:
                return RunResult(
                    rc=124, elapsed=round(time.time() - started, 1),
                    error="HTTP 驱动超出时间预算",
                    meta={"protocol": PROTOCOL, "endpoint": self.endpoint,
                          "http_status": status})
            status, data, error = post_json(
                self.endpoint, self._body(req, req.model, cur_tokens),
                headers=auth_headers(self.headers, self.api_key_env),
                timeout=max(1, int(left)))
            if data is None:
                remaining = deadline - time.time()
                nxt = self._shrink_for_token_limit(
                    status, error, _try, remaining, cur_tokens)
                if nxt is not None:
                    cur_tokens = nxt
                    continue
                if self._backoff_transient(status, _try, deadline):
                    continue
                return self._http_error_result(started, status, error)
            result = self._parse(data, req.model or self.default_model)
            if self._should_escalate(result, _try, deadline):
                cur_tokens = _TB.escalate(cur_tokens)
                time.sleep(1.5)
                continue
            break
        result.elapsed = round(time.time() - started, 1)
        result.meta.setdefault("http_status", status)
        return result


__all__ = ["HttpDriver", "PROTOCOL"]
