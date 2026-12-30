"""自主探索知识检索 —— 探索者不该每次都从零开始。

2026-12-30 结构收敛自 ``flow/autonomy.py`` 迁出（棘轮豁免拆分计划）：
``~/life/knowledge/*.md`` 的覆盖度评分、片段拼装、命中记账与
status 用的健康投影。``autonomy.py`` 再导出全部名字，调用面与
测试 patch 面不变。
"""
from __future__ import annotations

import re
from pathlib import Path

from agent_stack.flow.autonomy_state import _save, load_state
from agent_stack.runtime.paths import life_dir
from agent_stack.store.topic import now


def _knowledge_health(st: dict) -> dict:
    kdir = life_dir() / "knowledge"
    try:
        files = sorted(kdir.glob("*.md"))
    except OSError:  # noqa: swallow（知识目录读不到按空库投影：健康面少一条参考，不是失败）
        files = []
    hits = st.get("knowledge_hits") or {}
    never = [f.stem for f in files if f.stem not in hits]
    top = sorted(hits.items(), key=lambda kv: -int(kv[1].get("n") or 0))[:5]
    return {"files": len(files),
            "hit_top": [{"stem": k, "n": v.get("n")} for k, v in top],
            "never_hit": len(never), "never_examples": never[:6]}



def _score_knowledge_file(f: Path, words: list[str]):
    """读单个知识文件并算覆盖度；读失败或零命中返回 None（跳过）。

    文件名命中加倍（命名是最强的自我标注），正文命中计 1.0。
    """
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（单个文件读不到就跳过：少一条参考，不是失败）
        return None
    head = text[:600].lower()
    stem_l = f.stem.lower()
    hit = 0.0
    for w in words:
        if w in stem_l:
            hit += 2.0
        elif w in head:
            hit += 1.0
    score = hit / len(words)      # 覆盖度：命中比例，不是命中次数
    if score <= 0:
        return None
    return score, f.stem, text.strip()


def _format_knowledge_pieces(scored: list, limit: int,
                            max_chars: int) -> list[str]:
    """按相关度顺序拼知识片段，总字符超预算即停止。"""
    out: list[str] = []
    used = 0
    for _, stem, text in scored[:limit]:
        if used >= max_chars:
            break
        piece = f"- {stem}：{text[:280]}"
        out.append(piece)
        used += len(piece)
    return out


def _record_knowledge_hits(scored: list, limit: int) -> None:
    """把本次命中写进 state.knowledge_hits（失败不阻断检索）。

    记忆生命周期：长期没人命中的条目在 status 里可见。只保留最近 80 条。
    """
    try:
        st = load_state()
        hits = st.get("knowledge_hits") or {}
        for _, stem, _ in scored[:limit]:
            e = hits.get(stem) or {"n": 0}
            e["n"] = int(e.get("n") or 0) + 1
            e["last"] = now()
            hits[stem] = e
        st["knowledge_hits"] = dict(list(hits.items())[-80:])
        _save(st)
    except (OSError, ValueError, TypeError):  # noqa: swallow（命中计数写失败不能阻断规划检索）
        pass


def knowledge_context(seed: str, *, limit: int = 3,
                      max_chars: int = 900) -> str:
    """从 `~/life/knowledge/*.md` 里挑与种子相关的沉淀，喂给探索者当起点。

    这是"自进化"最便宜的一格：v2 的好奇心线往知识库里写了几十条
    （skill-reuse / domain-* / fail-* / landing / lesson），v4 的探索线
    **曾经从来没读过它们**——同一类问题每次重新查网页，查到的结论第二次
    就被丢掉。

    检索（2026-11-05 升级）：**中英混合分词 + 覆盖度评分**。原来的正则词分词
    对中文几乎失效（整句中文被当成一个"词"，"限速节奏"匹配不上写着"限流"
    的条目）——现在英文按词、中文按 2-gram 滑窗，评分算**查询词的覆盖
    比例**（一条知识命中查询的一半词，比另一条只命中十分之一的更相关），
    文件名命中加倍。仍然无依赖、无索引：几十个文件全扫是毫秒级。命中同时
    记进 state（knowledge_hits）：长期没人命中的条目在 status() 里可见，
    它们要么过时要么没人再遇到，是下一条 lesson 的候选。
    """
    kdir = life_dir() / "knowledge"
    try:
        files = sorted(p for p in kdir.glob("*.md") if p.name != "INDEX.md")
    except OSError:  # noqa: swallow（知识目录读不到返回空上下文：探索照常，只是没有既有沉淀垫底）
        return ""
    if not files:
        return ""
    words = _tokenize(seed)
    if not words:
        return ""
    limit_n = max(0, int(limit))
    scored: list[tuple[float, str, str]] = []
    for f in files:
        item = _score_knowledge_file(f, words)
        if item is not None:
            scored.append(item)
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = _format_knowledge_pieces(scored, limit_n, max_chars)
    if out:
        _record_knowledge_hits(scored, limit_n)
    if not out:
        return ""
    header = "知识库里与此相关的既有沉淀（先读它们，别重复查已经查过的结论）："
    return header + "\n" + "\n".join(out)


def _tokenize(text: str) -> list[str]:
    """中英混合分词：英文/数字按词（≥2 字符），中文按 2-gram 滑窗。

    为什么不用正则词一刀切：反斜杠w这个字符类在中文上把整句当成一个"词"，"限速节奏"
    永远匹配不上写着"限流"的条目——中文必须滑窗。2-gram 而不是整词分词
    是刻意的：不引依赖（jieba 太重），滑窗是子串匹配的超集，多出的碎片
    只影响排序不影响正确性。
    """
    text = (text or "").lower()
    out: list[str] = []
    for w in re.split(r"[^\w]+", text, flags=re.UNICODE):
        if not w:
            continue
        if re.search(r"[\u4e00-\u9fff]", w):
            if len(w) == 1:
                out.append(w)
            else:
                out += [w[i:i + 2] for i in range(len(w) - 1)]
        elif len(w) >= 2:
            out.append(w)
    return list(dict.fromkeys(out))   # 去重保序




# ── 空闲判据 ────────────────────────────────────────────────
