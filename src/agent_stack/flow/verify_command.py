"""验证命令归一化与超时解析（从 workspace.py 拆出的纯逻辑）。"""
from __future__ import annotations

import os
import re


def topic_verify_timeout(store, topic: str, default: int = 120) -> int:
    """本 topic 生效的验证超时（工作流画像层 verify_timeout_s）。

    planner 声明重验证（全量回归 12-18 分钟）的合法通道：画像层归一
    （60..1200s，见 core/workflow_profile.VERIFY_TIMEOUT_RANGE），没声明
    =全局默认 120s。切片验证/返工重验/汇总验证的调用点统一走这里；
    verify() 本身的签名与默认行为不变。
    """
    from agent_stack.core import workflow_profile as WP
    try:
        return WP.verify_timeout(store, topic, default=default)
    except Exception:  # noqa: BLE001  # noqa: swallow（画像读不到=全局默认）
        return int(default)


def _verify_neutralize(text: str) -> str:
    """把材料里出现的 `||VERIFY_ENV` 标记拆开：这个标记只能由控制面在
    rc=127（命令不可执行的环境问题）时发出，不能被验证命令/输出伪造。"""
    return str(text or "").replace("||VERIFY_ENV", "|| VERIFY_ENV")


def _verify_heredoc_step(s: str, i: int,
                         heredoc: str) -> tuple[str, int, bool]:
    n = len(s)
    j = s.find("\n", i)
    line = s[i:] if j == -1 else s[i:j + 1]
    ended = line.strip().rstrip("\r") == heredoc
    return line, (n if j == -1 else j + 1), ended


def _verify_quote_step(s: str, i: int,
                       quote: str) -> tuple[str, int, str | None]:
    ch = s[i]
    if ch == "\\" and quote == '"' and i + 1 < len(s):
        return s[i:i + 2], i + 2, quote
    if ch == quote:
        return ch, i + 1, None
    return ch, i + 1, quote


def _verify_heredoc_open(s: str, i: int) -> tuple[str, str] | None:
    if not (s.startswith("<<", i) and not s.startswith("<<<", i)):
        return None
    m = re.match(
        r"<<-?\s*(?:(['\"])([A-Za-z_][A-Za-z0-9_]*)\1|([A-Za-z_][A-Za-z0-9_]*))",
        s[i:])
    if not m:
        return None
    return m.group(0), m.group(2) or m.group(3)


def _verify_word_step(s: str, i: int,
                      n: int) -> tuple[str, int, str]:
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", s[i:])
    if not m:
        return "none", i + 1, s[i]
    word = m.group(0)
    end = i + len(word)
    if end < n and s[end] == "=":
        j = end + 1
        while j < n and s[j] not in " \t\r\n;|&()":
            j += 1
        return "assign", j, s[i:j]
    if word == "python" and (end == n or s[end] in " \t\r\n;|&()<>"):
        return "replace", end, "python3"
    if word == "pytest" and (end == n or s[end] in " \t\r\n;|&()<>"):
        return "replace", end, "python3 -m pytest"
    return "word", end, word


def _normalize_verify_command(c: str) -> str:
    """把模型判据里作为命令调用的 ``python`` / ``pytest`` 归一为本机可用形式。

    只改 shell 命令位上的可执行词：绝不改引号字符串、参数或 heredoc 正文。
    旧版对整个命令串做 `re.sub(r"\\bpython\\b(?!3)", "python3", c)`，会把
    内联验收脚本里的字面量 `'python'` 改成 `'python3'`，导致判据自伤、任务
    被误判失败并空转返工（真实 e2e-multi 已踩中）。Windows 不归一。
    """
    if os.name == "nt":
        return str(c)
    s = str(c)
    out: list[str] = []
    i, n = 0, len(s)
    cmd_pos = True
    quote: str | None = None
    heredoc: str | None = None
    while i < n:
        ch = s[i]
        if heredoc is not None:
            line, i, ended = _verify_heredoc_step(s, i, heredoc)
            out.append(line)
            if ended:
                heredoc = None
                cmd_pos = True
            continue
        if quote is not None:
            chunk, i, quote = _verify_quote_step(s, i, quote)
            out.append(chunk)
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            cmd_pos = False
            continue
        if ch == "\\" and i + 1 < n:
            out.append(s[i:i + 2])
            i += 2
            continue
        opened = _verify_heredoc_open(s, i)
        if opened is not None:
            out.append(opened[0])
            i += len(opened[0])
            heredoc = opened[1]
            continue
        if ch == "\n":
            out.append(ch)
            i += 1
            cmd_pos = True
            continue
        if ch in " \t\r":
            out.append(ch)
            i += 1
            continue
        if s.startswith("&&", i) or s.startswith("||", i):
            out.append(s[i:i + 2])
            i += 2
            cmd_pos = True
            continue
        if ch in ";|&()":
            out.append(ch)
            i += 1
            cmd_pos = True
            continue
        if cmd_pos:
            kind, i, chunk = _verify_word_step(s, i, n)
            out.append(chunk)
            cmd_pos = kind == "assign"
            continue
        out.append(ch)
        i += 1
    return "".join(out)
