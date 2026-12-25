#!/usr/bin/env python3
"""recall_fts.py — 用 Hermes 已经建好的 FTS5 索引检索历史会话。

为什么用它而不是自己分词
------------------------
`life.recall_similar()` 原来只读 `life/memory/procedural.jsonl`——那是
"成功过的方法"摘要，每条都是人写的一句话。它回答不了：
"这个问题上次是怎么失败的""当时报的什么错""执行者试过哪几条路"。

而 Hermes 把**所有会话消息**都存在 `state.db` 的 `messages` 表里，
并且已经建好两套索引：
  · `messages_fts`          unicode61（英文/代码/标识符）
  · `messages_fts_trigram`  trigram（中文，**要求查询串 ≥3 个字**）

所以这里不重新造分词器，只做三件事：
1. 跨 **所有 profile** 的库查（任务线执行者跑在 `worker` profile 下，
   主库 `state.db` 里根本没有那段对话——实测 check_drift 的 71 条命中全在
   `profiles/worker/state.db`）。
2. 中英文分别走对应的索引；中文按 3 字滑窗切。
3. 全失败就退回 LIKE（慢但一定有结果），再失败返回空——**永不抛异常**。

只读：以 `mode=ro` 打开，绝不动 Hermes 的库。
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
HERMES = HOME / ".hermes"

TIMEOUT = 4.0          # 秒。库被写锁时宁可放弃，不要拖住主循环
SNIPPET_CHARS = 160


def _dbs() -> list[Path]:
    """主库 + 每个 profile 的库。只取存在的。"""
    out = [HERMES / "state.db"]
    prof = HERMES / "profiles"
    if prof.is_dir():
        out += sorted(prof.glob("*/state.db"))
    return [p for p in out if p.exists()]


def _tokens(text: str) -> tuple[list[str], list[str]]:
    """英文标识符（≥3 字符）+ 中文 3 字滑窗。"""
    en = re.findall(r"[A-Za-z_][A-Za-z0-9_.\-]{2,}", text or "")
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{3,}", text or "")
    grams: list[str] = []
    for run in cjk_runs:
        grams.extend(run[i:i + 3] for i in range(len(run) - 2))
    # 去重保序
    seen: set[str] = set()
    uniq = []
    for t in en + grams:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return en[:8], uniq[:8]


def _match_query(tokens: list[str]) -> str:
    """FTS5 查询串：每个词加双引号（避免 - . : 被当成语法），用 OR 连。"""
    parts = ['"' + t.replace('"', '""') + '"' for t in tokens]
    return " OR ".join(parts)


def _query_db(db: Path, en: list[str], grams: list[str], k: int) -> list[dict]:
    hits: list[dict] = []
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=TIMEOUT)
    except sqlite3.Error:  # noqa: BLE001  # noqa: swallow（只读检索：库被锁/表缺失/关不掉 → 返回已有结果，不打断主流程）
        return hits
    try:
        for table, toks in (("messages_fts", en),
                            ("messages_fts_trigram", [g for g in grams if len(g) >= 3])):
            if not toks:
                continue
            q = _match_query(toks)
            try:
                rows = c.execute(
                    f"SELECT m.session_id, m.role, m.timestamp, "
                    f"snippet({table}, 0, '[', ']', '…', 10) "
                    f"FROM {table} JOIN messages m ON m.id = {table}.rowid "
                    f"WHERE {table} MATCH ? ORDER BY rank LIMIT ?",
                    (q, k)).fetchall()
            except sqlite3.Error:  # noqa: BLE001  # noqa: swallow（只读检索：库被锁/表缺失/关不掉 → 返回已有结果，不打断主流程）
                continue          # 索引坏了/语法不支持 → 换下一套
            for sid, role, ts, snip in rows:
                hits.append({"db": db.parent.name if db.parent != HERMES else "default",
                             "session": sid, "role": role, "ts": ts,
                             "snippet": snip, "via": table})
        if hits:
            return hits
        # 兜底：LIKE。中文 2 字查询在 trigram 上必然 0 命中，只能走这条路。
        needle = (grams[0] if grams else (en[0] if en else ""))
        if needle:
            rows = c.execute(
                "SELECT session_id, role, timestamp, "
                "substr(content, max(1, instr(content, ?) - 40), ?) "
                "FROM messages WHERE content LIKE ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (needle, SNIPPET_CHARS, f"%{needle}%", k)).fetchall()
            for sid, role, ts, snip in rows:
                hits.append({"db": db.parent.name if db.parent != HERMES else "default",
                             "session": sid, "role": role, "ts": ts,
                             "snippet": snip, "via": "like"})
    except sqlite3.Error:  # noqa: BLE001  # noqa: swallow（只读检索：库被锁/表缺失/关不掉 → 返回已有结果，不打断主流程）
        pass
    finally:
        try:
            c.close()
        except sqlite3.Error:  # noqa: BLE001  # noqa: swallow（只读检索：库被锁/表缺失/关不掉 → 返回已有结果，不打断主流程）
            pass
    return hits


def search(text: str, k: int = 3) -> list[dict]:
    """跨库检索。返回 [{db, session, role, ts, snippet, via}]，按相关度/新旧排。"""
    if not str(text or "").strip():
        return []
    en, grams = _tokens(text)
    if not en and not grams:
        return []
    # 相关性门槛：FTS 的 OR 查询会带回"只沾了一个常见词"的噪声。
    # 实测：查"完全无关的问题"时，任何含"问题"二字的会话都会命中——
    # 那等于给模型塞垃圾，比不给更糟（它会以为"以前处理过"）。
    # 规则：命中片段里至少出现 2 个查询词（单关键词查询放宽到 1 个）。
    all_tokens = en + grams
    # 阈值按查询词数比例算，而不是固定 2 个：
    # "完全无关的问题" 切出 5 个 3-gram（完全无/全无关/无关的/关的问/的问题），
    # 随便一段含"关的问题"的会话就能命中 2 个——固定阈值 2 拦不住。
    # 要求命中一半以上，才说明"讲的是同一件事"。
    _n = len(all_tokens)
    need = 1 if _n <= 1 else max(2, (_n + 1) // 2)

    def _overlap(text: str) -> int:
        t = str(text or "").lower()
        return sum(1 for tok in all_tokens if tok.lower() in t)

    out: list[dict] = []
    seen: set[str] = set()
    for db in _dbs():
        for h in _query_db(db, en, grams, k):
            key = str(h.get("snippet") or "")[:60]
            if not key or key in seen:
                continue
            score = _overlap(h.get("snippet"))
            if score < need:
                continue
            seen.add(key)
            out.append({**h, "_overlap": score})
    # 命中词多的优先，其次新的优先（timestamp 是字符串化的浮点，可比较）
    out.sort(key=lambda h: (-int(h.get("_overlap") or 0),
                            -float(h.get("ts") or 0)))
    return out[:k]


def as_context(text: str, k: int = 3) -> str:
    """拼成给模型看的一段话。空字符串 = 没找到。"""
    hits = search(text, k=k)
    if not hits:
        return ""
    lines = ["## 过去会话里出现过类似内容（来自 Hermes 会话库，仅供参考）"]
    for h in hits:
        snip = re.sub(r"\s+", " ", str(h.get("snippet") or ""))[:180]
        lines.append(f"- [{h.get('db')}/{str(h.get('session'))[:8]}] {snip}")
    return "\n".join(lines) + "\n"


def main() -> int:
    import sys
    q = " ".join(sys.argv[1:]) or "账本"
    hits = search(q, k=5)
    if not hits:
        print("（没有命中）")
        return 0
    for h in hits:
        print(f"[{h['db']}/{str(h['session'])[:8]}] {h['role']} {h['ts']}")
        print("   ", re.sub(r"\s+", " ", str(h["snippet"]))[:200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
