"""驱动层的数据形状 —— 一次"把活交给一个 agent 运行时"的请求与结论。

边界
----
`agents/drivers` 只回答一个问题：**这一轮提示词交给谁、拿回什么**。
它不做流程判断（什么时候跑、跑几轮、失败怎么办在 `flow/`），也不读
topic/unit 状态。这样同一套编排可以跑在 Hermes、任意 CLI、HTTP agent
或"系统外的人工/重型 agent"上，而流程层零改动。

与 Hermes 会话的差别被收进 `RunResult`：
  · `session_id`：对方运行时给的续跑锚点，没有就空串（下一轮新开）；
  · `files`：对方声明的产物路径，由 `store/transcripts` 复制进系统；
  · `stopped`：是我们自己叫停的（不是 agent 失败）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class RunRequest:
    """交给一个 agent 运行时的一轮工作。"""

    role: str
    prompt: str
    cwd: Path
    timeout: int = 0
    model: str = ""
    #: 续跑锚点（上一轮这个槽位的 session id）。空串 = 新开。
    resume: str = ""
    topic: str = ""
    key: str = ""
    difficulty: str = "normal"
    toolsets: str = ""
    #: 显式会话历史桶键（session 层按“槽位 + 化身句柄”给出）。
    #: 非空时 session_history 包装层用它定位历史，避免 `req.resume` 在
    #: 空串/本地句柄/远端原生 id 之间切换时把同一任对话拆进不同桶；
    #: 空串保持旧 session_key 规则（兼容直接用包装层的调用方）。
    history_key: str = ""


@dataclass
class RunResult:
    """一轮的结论。字段语义与会话层 `SessionResult` 对齐。"""

    rc: int = 1
    out: str = ""
    model: str = ""
    session_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    elapsed: float = 0.0
    error: str = ""
    #: 我们自己叫停（进程停止 / 急停），调用方不记缺陷、不重试。
    stopped: bool = False
    #: 对方声明的产物路径（绝对路径或相对 cwd）。由系统负责复制与哈希。
    files: list[str] = field(default_factory=list)
    #: 对方愿意交回的对话（`[{role, content, ts?}]`）。外部 agent 可以只交
    #: 最终输出，也可以把完整对话一并纳入系统；空列表 = 只有轮级转录。
    conversation: list[dict] = field(default_factory=list)
    #: 驱动自己的观测信息（agent 名称、task_id、HTTP 状态码…），进转录。
    meta: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.stopped


#: session_history 包装层给内层驱动打的标记属性名。驱动若自带
#: 会话历史存储（如 openai_agents 的 SDK Session），run 前查此标记：
#: 包装层与驱动内存储同时开会重复入账，必须程序拦截、二选一，
#: 不能只靠文档提醒。常量放这里是因为包装层与驱动都 import base，
#: 避免两边各写一份字符串漂移。
SESSION_HISTORY_MARKER = "session_history_wrapped"


class Driver(Protocol):
    """一个驱动的最小面。构造参数是 `config/agents.json` 里的驱动选项。"""

    name: str

    def run(self, req: RunRequest) -> RunResult: ...


def usage_tokens(data: dict) -> tuple[int, int]:
    """从结果信封里读用量。兼容 `{input,output}` 与 OpenAI 的
    `{prompt_tokens,completion_tokens}`；坏值当 0，不编数。"""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return 0, 0
    try:
        tin = int(usage.get("input", usage.get("prompt_tokens", 0)) or 0)
        tout = int(usage.get("output", usage.get("completion_tokens", 0)) or 0)
    except (TypeError, ValueError):  # noqa: swallow（坏用量当 0，不编数）
        return 0, 0
    return max(0, tin), max(0, tout)


__all__ = ["Driver", "RunRequest", "RunResult", "usage_tokens",
           "SESSION_HISTORY_MARKER"]
