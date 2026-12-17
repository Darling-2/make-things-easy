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
from agent_stack.agents.drivers.transport import auth_headers, post_json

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

    # ── 请求体 ──────────────────────────────────────────────
    def _body(self, req: RunRequest, model: str) -> dict:
        if self.mode == "openai":
            messages = []
            if self.system_prompt:
                messages.append({"role": "system",
                                 "content": self.system_prompt})
            messages.append({"role": "user", "content": req.prompt})
            return {"model": model or self.default_model,
                    "messages": messages, "stream": False}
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
            try:
                choices = data.get("choices") or []
                content = str(choices[0]["message"]["content"])
            except (IndexError, KeyError, TypeError):
                return RunResult(rc=1, error="响应缺少 choices[0].message.content",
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

    # ── 主入口 ──────────────────────────────────────────────
    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        if not self.endpoint:
            return RunResult(rc=1, error="HTTP 驱动缺少 endpoint 配置",
                             meta={"protocol": PROTOCOL})
        status, data, error = post_json(
            self.endpoint, self._body(req, req.model),
            headers=auth_headers(self.headers, self.api_key_env),
            timeout=int(req.timeout or self.timeout_s))
        if data is None:
            return RunResult(
                rc=1, elapsed=round(time.time() - started, 1), error=error,
                meta={"protocol": PROTOCOL, "endpoint": self.endpoint,
                      "http_status": status})
        result = self._parse(data, req.model or self.default_model)
        result.elapsed = round(time.time() - started, 1)
        result.meta.setdefault("http_status", status)
        return result


__all__ = ["HttpDriver", "PROTOCOL"]
