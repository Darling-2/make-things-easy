"""检查者审查事实读取（低层，不依赖 autonomy/lessons）。"""
from __future__ import annotations

import json


def _review_defects(store, name: str) -> list[str]:
    """这个 topic 一路上被检查者挑过的缺陷（去重，来自 {gate}.review 事件）。"""
    out: list[str] = []
    seen: set[str] = set()
    p = store.dir(name) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:  # noqa: swallow（半截 JSON 行跳过：同文件其余审查事件照读，缺陷清单少一条不致错）
            continue
        if not str(e.get("event") or "").endswith(".review"):
            continue
        for d in (e.get("defects") or [])[:3]:
            d = str(d)[:160].strip()
            if d and d not in seen:
                seen.add(d)
                out.append(d)
    return out

