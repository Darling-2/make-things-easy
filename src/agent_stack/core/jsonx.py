"""从模型回复里抠出 JSON 对象。

**为什么这个函数要单独成模块**：它原来住在 `scripts/life.py` 里，于是
`curiosity` / `idle` / `hypotheses` 想解析一次 JSON 就得 `import life`。
而 life 反过来又要 import 这三个模块来做阶段调度——形成 6 个导入环：

    life → curiosity → hypotheses → life
    life → curiosity → life
    life → idle → life
    hypotheses → life → idle → hypotheses
    ...

环是靠「函数内延迟 import」遮住的：运行时不出错，但结构上已经耦合了。
代价是真实的——`life.py` 动一下，三个阶段模块的导入时机都可能变；
而且没人能靠读 import 头看懂依赖方向。

`extract_json` 是**纯函数**（只依赖 re/json，不碰文件、不碰网络、不碰配置），
所以它本来就该在 core 层，不该在 2828 行的 god module 里。搬出来之后
依赖图变成单向：`life → {curiosity, idle, hypotheses} → core.jsonx`。

行为与 life.extract_json **逐字节一致**（含解析失败返回 `{}` 而不是抛异常）。
"""
from __future__ import annotations

import json
import re

__all__ = ["extract_json", "find_json_object"]

_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def find_json_object(text: str) -> str:
    """返回文本里第一个**括号配平**的 `{...}` 子串；找不到返回空串。

    为什么不用正则：`re` 数不了嵌套深度。模型给的 JSON 里常带嵌套对象
    （`{"a":{"b":1}}`），非贪婪正则在第一个 `}` 处截断，得到半个对象，
    再 `json.loads` 就是 `{}`——静默失败，调用方以为"模型没给 JSON"。

    为什么还要跳过字符串字面量：JSON 的字符串里可以有 `}`。这个系统里
    最常见的就是 shell 命令——`{"cmd":"echo ${HOME}"}`、`{"cmd":"awk '{print $1}'"}`。
    只数括号的实现会在字符串里的 `}` 处以为对象结束，截出
    `{"cmd":"echo ${HOME}` 这种非法 JSON，于是报"模型返回的不是 JSON"，
    而模型其实给得好好的。实测 2026-10-31 02:17 那条 `压缩命令失败：
    模型返回的不是 JSON` 很可能就是这个。
    """
    text = text or ""
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def extract_json(text: str) -> dict:
    """模型常把 JSON 包在 ```json 里，或者前后带解释。抓第一个完整对象。

    解析不出来一律返回 `{}`，**不抛异常**：调用方拿到空字典就能走
    "没结果"分支，比让一个解析错误冒泡到阶段调度里安全得多。
    """
    text = (text or "").strip()
    fence = _FENCE.search(text)
    if fence:
        text = fence.group(1)
    raw = find_json_object(text)
    if not raw:
        return {}
    try:
        out = json.loads(raw)
    except Exception:  # noqa: BLE001  # 坏 JSON 等同于"没给 JSON"  # noqa: swallow（坏JSON等同于没给JSON，调用方按空对象走缺失分支）
        return {}
    return out if isinstance(out, dict) else {}
