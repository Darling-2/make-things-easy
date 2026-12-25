"""scripted —— 确定性脚本驱动：按预置脚本逐轮回复的假 agent。

设计借 OpenAI Agents SDK 的 `agents.testing.ScriptedModel`（MIT，设计
移植非代码复制）：给模型一个脚本化的回复序列并记录每次调用，让编排逻辑
可以在没有真模型、没有网络、没有随机性的条件下被完整回归。

用途：
  · equal-budget pilot 的对照臂/冒烟：同一脚本喂给不同编排形态，
    差异只来自编排本身，不来自模型采样；
  · 回归测试：钉住"第 N 轮收到什么提示词、系统如何处置回复"；
  · 故障注入：脚本条目带 rc!=0 模拟 agent 失败，验证失败局部化。

脚本来源（opts，二选一，script 优先）：
  script       条目列表。条目是字符串 = 该轮 out（rc=0）；
               条目是 dict = {out|output|text, rc, files, model,
               session_id, input_tokens, output_tokens, error, meta}。
  script_file  JSON 文件，内容同上（列表，或 {"script": [...]}）。

语义纪律（失败不是成功）：
  · 脚本耗尽后继续调用 = 明确失败（rc=1，error 写明第几轮耗尽），
    绝不循环复用最后一条、绝不编造回复——pilot 里脚本不够长是
    实验设计错误，必须显形，不能被假成功掩盖。
  · 脚本文件缺失/坏 JSON/条目形状非法 = 明确失败，不回退空脚本。
  · 每次调用都记录（role/prompt/model/topic/key/cwd）到 self.calls，
    opts.calls_file 给了就逐行追加 JSONL，供跨进程的 pilot 收集。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from agent_stack.agents.drivers.base import RunRequest, RunResult

PROTOCOL = "agent-stack/scripted@1"


def _load_script(opts: dict) -> tuple[list, str]:
    """返回 (脚本条目列表, 错误说明)。错误非空时列表为空。"""
    raw = opts.get("script")
    if raw is None and opts.get("script_file"):
        path = Path(str(opts["script_file"])).expanduser()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            return [], f"script_file 读不到：{path}（{type(exc).__name__}: {exc}）"
        except ValueError as exc:
            return [], f"script_file 不是合法 JSON：{path}（{exc}）"
        raw = data.get("script") if isinstance(data, dict) else data
    if raw is None:
        return [], "scripted 驱动没有脚本：opts 需要 script 列表或 script_file"
    if not isinstance(raw, list):
        return [], f"脚本必须是列表，收到 {type(raw).__name__}"
    return list(raw), ""


class ScriptedDriver:
    """按脚本逐轮回复。线程安全：并行 Unit 共用一个实例时按调用序发牌。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self._script, self._load_error = _load_script(opts)
        self._index = 0
        self._lock = threading.Lock()
        self.calls: list[dict] = []
        self.calls_file = str(opts.get("calls_file") or "").strip()
        self.default_model = str(opts.get("model") or "scripted")

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, len(self._script) - self._index)

    def _record(self, req: RunRequest, turn: int) -> dict:
        call = {"turn": turn, "role": req.role, "prompt": req.prompt,
                "model": req.model, "topic": req.topic, "key": req.key,
                "cwd": str(req.cwd), "difficulty": req.difficulty}
        self.calls.append(call)
        if self.calls_file:
            path = Path(self.calls_file).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(call, ensure_ascii=False) + "\n")
        return call

    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        with self._lock:
            turn = self._index
            self._index += 1
            entry = (self._script[turn]
                     if turn < len(self._script) else None)
            try:
                self._record(req, turn)
            except OSError as exc:
                return RunResult(
                    rc=1, elapsed=round(time.time() - started, 3),
                    error=f"calls_file 写入失败：{type(exc).__name__}: {exc}",
                    meta={"protocol": PROTOCOL, "turn": turn})
        if self._load_error:
            return RunResult(rc=1, error=self._load_error,
                             elapsed=round(time.time() - started, 3),
                             meta={"protocol": PROTOCOL, "turn": turn})
        if entry is None:
            return RunResult(
                rc=1,
                error=(f"脚本耗尽：第 {turn + 1} 次调用没有预置回复"
                       f"（脚本共 {len(self._script)} 条）；"
                       "不复用旧回复、不编造成功"),
                elapsed=round(time.time() - started, 3),
                meta={"protocol": PROTOCOL, "turn": turn,
                      "script_len": len(self._script)})
        if isinstance(entry, str):
            return RunResult(rc=0, out=entry, model=self.default_model,
                             elapsed=round(time.time() - started, 3),
                             meta={"protocol": PROTOCOL, "turn": turn})
        if not isinstance(entry, dict):
            return RunResult(
                rc=1,
                error=(f"脚本第 {turn + 1} 条形状非法："
                       f"{type(entry).__name__}（应为字符串或对象）"),
                elapsed=round(time.time() - started, 3),
                meta={"protocol": PROTOCOL, "turn": turn})
        out = entry.get("out", entry.get("output", entry.get("text", "")))
        if not isinstance(out, str):
            return RunResult(
                rc=1, error=f"脚本第 {turn + 1} 条的 out 必须是字符串",
                elapsed=round(time.time() - started, 3),
                meta={"protocol": PROTOCOL, "turn": turn})
        try:
            rc = int(entry.get("rc", 0))
            tin = int(entry.get("input_tokens", 0) or 0)
            tout = int(entry.get("output_tokens", 0) or 0)
        except (TypeError, ValueError):
            return RunResult(
                rc=1, error=f"脚本第 {turn + 1} 条的 rc/tokens 不是整数",
                elapsed=round(time.time() - started, 3),
                meta={"protocol": PROTOCOL, "turn": turn})
        files = entry.get("files") or []
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        return RunResult(
            rc=rc, out=out,
            model=str(entry.get("model") or self.default_model),
            session_id=str(entry.get("session_id") or ""),
            input_tokens=max(0, tin), output_tokens=max(0, tout),
            error=str(entry.get("error") or ""),
            files=[str(x) for x in files if str(x).strip()]
            if isinstance(files, list) else [],
            elapsed=round(time.time() - started, 3),
            meta={**meta, "protocol": PROTOCOL, "turn": turn})


__all__ = ["PROTOCOL", "ScriptedDriver"]
