#!/usr/bin/env python3
"""intake.py — 分诊：这条请求该不该进系统、属于哪个项目、会碰哪些文件。

为什么需要它
------------
Telegram 那边是一个**系统外**的 Hermes 会话。它收到"帮我给那个项目加个
README"时，没有任何依据判断"那个项目"是哪个 topic——它只能猜。
猜错的代价很实在：任务落到错误的 workspace，改完的东西跟目标项目无关。

这个脚本给的是**证据，不是裁决**：
  · 现有 topic 各自的声明目标、最近任务、工作区文件
  · 请求与每个 topic 的关键词重合度
  · 请求里点名了哪些文件、哪些是仓库里已经存在的
最终"归到哪个 topic"由调用它的 agent 决定——它比规则更懂上下文，
但它不该凭空猜，得有依据。

设计取舍
--------
- **规则在前，不调模型**：一条 Telegram 消息就要等一次模型调用太重。
  关键词重合 + 项目名直呼已经能覆盖大部分情况。
- **宁新勿错**：重合度不够就建议"新建 topic"，而不是硬塞进某个现有项目。
  塞错的代价（改错地方）远大于新建的代价（多一个目录）。
- **只读**：不改任何 topic，只报告。

用法
----
    intake.py "帮我给 real 项目加个 README"
    intake.py --json "把 greet.py 的换行符改成 LF"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import state as PSTATE  # noqa: E402  唯一状态实现

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
TOPICS = HOME / "topics"
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)

# 动作词：出现这些基本可以判定"这是一件要做的事"，不是提问
TASK_VERBS = (
    "帮我", "给我", "创建", "新建", "加个", "加一个", "添加", "增加",
    "修改", "改成", "改为", "修复", "修好", "重构", "删除", "删掉",
    "写一个", "写个", "生成", "部署", "上线", "迁移", "升级",
    "实现", "补上", "补一个", "整理", "拆分", "合并", "替换", "优化",
    "chmod", "install", "create", "add ", "fix ", "refactor", "rename",
)
# 提问词：出现这些且没有动作词 → 更可能是查询
ASK_WORDS = ("什么", "为什么", "怎么", "是否", "吗？", "吗?", "多少",
             "哪个", "哪几", "有没有", "能不能", "是不是", "如何")
# 停用词：不参与关键词重合
STOP = set("""
的 了 和 与 或 在 是 我 你 他 它 这 那 个 们 就 都 也 很 要 会 能 可以
把 被 给 让 对 从 到 用 做 一个 一些 什么 怎么 如何 现在 然后 但是 因为
the a an and or of to in on for with is are be this that it we you they
""".split())


def _words(text: str) -> set[str]:
    """粗分词：中文按字切 2-gram，英文按词切。够用且不引依赖。"""
    s = str(text or "").lower()
    out: set[str] = set()
    for w in re.findall(r"[a-z0-9_][a-z0-9_.-]{1,30}", s):
        if w not in STOP and len(w) >= 2:
            out.add(w)
    zh = re.sub(r"[^\u4e00-\u9fa5]+", " ", s)
    for seg in zh.split():
        if len(seg) == 1:
            continue
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg not in STOP:
                out.add(bg)
    return out


def topic_profile(d: Path) -> dict:
    """一个 topic 的画像：声明目标 + 最近任务 + 工作区文件。"""
    meta = PSTATE.JsonState(d).read("meta.json", {}) or {}
    led = PSTATE.JsonState(d).read("ledger.json", {}) or {}
    goals = [str(t.get("goal") or "") for t in (led.get("tasks") or {}).values()
             if isinstance(t, dict)]
    ws = d / "workspace"
    files: list[str] = []
    if ws.is_dir():
        try:
            files = sorted(p.name for p in ws.iterdir()
                           if p.is_file() and not p.name.startswith("."))[:20]
        except OSError:  # noqa: swallow（工作区读不到就当没文件）
            files = []
    return {
        "name": d.name,
        "paused": bool(meta.get("paused")),
        "goal": str(meta.get("goal") or "")[:200],
        "recent_goals": goals[-5:],
        "files": files,
        "_words": _words(" ".join([d.name, str(meta.get("goal") or "")]
                                  + goals[-5:] + files)),
    }


def topics() -> list[dict]:
    if not TOPICS.is_dir():
        return []
    out = []
    for d in sorted(TOPICS.iterdir()):
        if d.is_dir() and not d.is_symlink():
            out.append(topic_profile(d))
    return out


def _files_in(text: str) -> list[str]:
    """请求里点名的文件（带扩展名的那种）。"""
    return sorted({m for m in re.findall(
        r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:py|sh|md|json|ya?ml|txt|toml|html|js|ts|cfg|ini)",
        str(text or ""))})


def _score_topic(p: dict, words: set, low: str,
                 named: list[str]) -> tuple[float, list, list[str]]:
    inter = words & p["_words"]
    # 分母用请求自己的词数：**请求里有多少能被这个 topic 解释**
    score = len(inter) / max(1, len(words))
    # 直接喊出项目名 → 强命中，不受分词影响
    if p["name"] and p["name"] in low:
        score = max(score, 0.9)
    # 请求点名的文件正好在该 topic 工作区里 → 也算证据
    hit_files = [f for f in named
                 if any(f == x or f.endswith("/" + x) for x in p["files"])]
    if hit_files:
        score = max(score, 0.6)
    return score, sorted(inter)[:8], hit_files


def _classify_reason(kind: str, best: dict | None) -> tuple[str, str]:
    # 归入阈值：0.34 大致相当于"请求里三分之一的词能被这个项目解释"。
    # 低于它就建议新建——**塞错项目的代价远大于多建一个目录**。
    if kind != "task":
        return "", f"不是任务（kind={kind}），不需要建 topic"
    if best and best["score"] >= 0.34:
        return (best["name"],
                f"和 {best['name']} 的重合度 {best['score']}"
                f"（共同词：{'、'.join(best['shared'][:5]) or '项目名'}）")
    return "", ("没有足够重合的现有项目"
                + (f"（最高 {best['name']} {best['score']}）"
                   if best else "（当前没有 topic）"))


def classify(text: str) -> dict:
    """给出证据 + 一个建议。**不调模型。**"""
    t = str(text or "").strip()
    low = t.lower()
    has_task = any(v in low for v in TASK_VERBS)
    has_ask = any(v in t for v in ASK_WORDS)
    if has_task:
        kind = "task"
    elif has_ask:
        kind = "query"
    else:
        kind = "chat"

    words = _words(t)
    named = _files_in(t)
    scored = []
    for p in topics():
        score, shared, hit_files = _score_topic(p, words, low, named)
        scored.append({**{k: v for k, v in p.items() if not k.startswith("_")},
                       "score": round(score, 3),
                       "shared": shared,
                       "shared_files": hit_files})
    scored.sort(key=lambda x: -x["score"])
    best = scored[0] if scored else None

    topic, reason = _classify_reason(kind, best)

    return {
        "kind": kind,
        "goal": t,
        "topic": topic,
        "new_topic": kind == "task" and not topic,
        "reason": reason,
        "files_named": named,
        "candidates": scored[:4],
        "suggest": (f'agent-stack submit "{t}" --name {topic or "<新项目名>"}'
                    if kind == "task" else ""),
    }


def render(r: dict) -> str:
    out = [f"判定：{r['kind']}"
           + ("（建议进系统）" if r["kind"] == "task" else "（不必进系统）")]
    if r["kind"] == "task":
        out.append(f"项目：{r['topic'] or '新建'}　{r['reason']}")
        if r["files_named"]:
            out.append(f"点名文件：{', '.join(r['files_named'])}")
        if r["candidates"]:
            out.append("候选（重合度）：")
            for c in r["candidates"]:
                mark = "（已暂停）" if c["paused"] else ""
                out.append(f"  {c['name']:<12} {c['score']:.2f}{mark}"
                           f"  目标：{(c['goal'] or '（未声明）')[:40]}")
                if c["files"]:
                    out.append(f"      文件：{', '.join(c['files'][:6])}")
        if r["suggest"]:
            out.append(f"建议命令：{r['suggest']}")
    else:
        out.append(f"理由：{r['reason']}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("text", nargs="*")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    text = " ".join(a.text).strip()
    if not text:
        ap.print_help()
        return 2
    r = classify(text)
    print(json.dumps(r, ensure_ascii=False, indent=1) if a.json else render(r))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
