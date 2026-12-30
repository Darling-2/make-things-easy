"""curiosity.py — 好奇：找可能性，而不是找缺陷。

和 explorer.py 的分工
---------------------
`explorer.py` 的规则（untested / swallowed / duplicate / docs_drift）是**体检**：
在**已知的问题类型**里找"坏了的地方"。它的天花板是"我们想过的问题类型"，
永远发现不了"我们根本没想过的事"。

好奇是另一件事：**外部有什么新做法 / 自己有什么没试过的**。
产出不是代码改动，而是**知识与可验证假设**：

    ~/life/knowledge/<date>-<slug>.md     调研（人可读，带来源）
    ~/life/hypotheses.jsonl               一条假设（怎么测、预期什么）

为什么产出不是改动：好奇的命中率天然低于修 bug。如果每次好奇都必须落地一次
改动，它就会为了"有产出"而编造改动——那比不探索更糟。先记录认识，
让后续的 capability / meta 决定要不要真做。

成本闸门（4GB + 免费上游，必须抠）
--------------------------------
一次好奇 = 1 次搜索（3 条结果）+ 1 次模型调用。
12h 冷却；最近 7 天有相似标题就跳过；搜索失败不重试，退化为"仅自身知识"
并在产物里标注「未联网」——**不假装查过**。

种子从真实信号来，不随机
------------------------
| 类型 | 来源 | 问什么 |
|---|---|---|
| `domain` | topic 的声明目标 | 这个领域现在有没有更好的做法（联网） |
| `skill_gap` | 现有 skills 清单 | 这个能力够用吗、缺什么（自身） |
| `orphan` | 从未被测试/文档引用的脚本 | 它还有价值吗、还是该被更强的方案取代（自身） |
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现

from agent_stack.core.jsonx import extract_json  # core 层纯函数，不回指 life
from agent_stack.core import token_budget as _TB

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
TOPICS = HOME / "topics"
LIFE = HOME / "life"
KNOWLEDGE = LIFE / "knowledge"
HYPOTHESES = LIFE / "hypotheses.jsonl"
STATE = LIFE / "curiosity_state.json"

# hermes 自带的 python 里有 ddgs（系统 python 没有）
_HERMES_PY = sorted((HOME / ".hermes" / "tools").glob("python-*/bin/python3"))

_SEARCH_PY = r'''
import json, sys
q, n = sys.argv[1], int(sys.argv[2])
try:
    from ddgs import DDGS
    with DDGS() as d:
        rows = list(d.text(q, max_results=n))
    print(json.dumps([{"title": r.get("title") or "",
                       "url": r.get("href") or "",
                       "body": (r.get("body") or "")[:320]} for r in rows],
                     ensure_ascii=False))
except Exception as e:
    print(json.dumps({"error": type(e).__name__ + ": " + str(e)[:200]}))
'''


# ── 搜索（失败就退化，不重试）─────────────────────────────────
def _run_json(argv: list[str], timeout: float,
              pick: str = "") -> list[dict]:
    """跑一个子进程，把 stdout 当 JSON 读回来；失败一律当作"没查到"。

    抽出来是为了让 `web_search` 和 `github_search` 共用**一份**解析：
    两处各写一遍 `json.loads` 会让"外部结果怎么读"有两个会漂移的副本，
    `tests/test-layering.py` 对直接 JSON 读写也有只降不升的上限。

    `pick`：GitHub 的搜索接口返回的是 `{"items": [...]}` 而不是裸数组，
    所以由调用方指名取哪个键。**不在子进程里解析**——子进程只负责产出原始文本，
    解析集中在这一处。
    """
    try:
        r = PEXEC.run(argv, capture_output=True, text=True, timeout=timeout)
        d = json.loads((r.stdout or "").strip() or "[]")
    except Exception:  # noqa: BLE001  # noqa: swallow（超时/非 JSON/空都算没查到）
        return []
    if isinstance(d, dict):
        got = d.get(pick) if pick else None
        return got if isinstance(got, list) else []
    return d if isinstance(d, list) else []


def web_search(query: str, n: int = 3, timeout: int = 40) -> list[dict]:
    if not _HERMES_PY:
        return []
    return _run_json([str(_HERMES_PY[-1]), "-c", _SEARCH_PY, query, str(n)],
                     timeout)


def github_search(query: str, n: int = 3, timeout: int = 25) -> list[dict]:
    """在 GitHub 上按 star 找同类项目。返回与 `web_search` 同形的列表。

    为什么要有这一路：现有 `web_search` 只查 ddgs 网页。实测 2026-11-01 的
    调研里，最有价值的三条（Voyager 的 `propose_next_task`、BabyAGI 的
    任务列表反模式、AFL 的 power schedule）**全部来自 GitHub/一手仓库**，
    没有一条来自网页搜索——网页结果是二手总结，而"这块有没有更好的做法"
    这类问题，答案往往在一个 README 里。

    无 token 时 GitHub 限 10 次/分；好奇有 6h 冷却，完全够用。
    失败（限流/断网）就返回空，不重试——**不假装查过**。
    """
    if not (query or "").strip():
        return []
    url = ("https://api.github.com/search/repositories"
           "?sort=stars&order=desc&per_page=%d&q=%s"
           % (max(1, min(n, 5)), urllib.parse.quote_plus(query.strip())))
    items = _run_json(["curl", "-s", "-m", "15",
                       "-H", "Accept: application/vnd.github+json",
                       "-H", "User-Agent: agent-stack-curiosity", url],
                      timeout, pick="items")
    out = []
    for i in items:
        if not isinstance(i, dict) or not i.get("full_name"):
            continue
        out.append({
            "title": "GitHub: " + str(i["full_name"]),
            "url": str(i.get("html_url") or ""),
            "body": "%s ★%s %s" % (
                str(i.get("description") or "")[:180],
                i.get("stargazers_count") or 0,
                i.get("language") or ""),
        })
    return out


# ── 种子：从真实信号里挑"该好奇什么" ───────────────────────────
def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（好奇种子状态首次运行不存在或读坏都按空状态起步）
        return {}


def _save_state(d: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def _revisit_days() -> float:
    """同一颗种子隔多久可以再问一遍（天）。

    真值是限额面板的 `cooldowns.curiosity_revisit_h`。
    **原来这里读的是 life.json 的顶层键** `curiosity_revisit_days`——而那个键
    在 `idle` 段下面，顶层从来没有过它，所以 `d.get(..., 7)` 永远返回默认 7：
    面板把它调到 24 小时，这里照旧 168 小时。一个看着能动、实际不动的滑块。

    2026-11-01：这里原来调 `idle._cfg()`，于是 `curiosity → idle`；
    而 `idle.explore_report()` 又要 `import curiosity`——两边构成导入环
    （`tests/test-architecture.py` 的「导入图无环」当场变红）。
    配置只有一份，但**读它的代码可以各有一份**：环是更贵的问题。
    """
    try:
        from agent_stack import limits as _L
        h = float(_L.get("cooldowns.curiosity_revisit_h") or 0)
        if h > 0:
            return h / 24.0
    except Exception:  # noqa: BLE001  # noqa: swallow（面板读不到退回配置文件）
        pass
    try:
        d = json.loads((STACK / "config" / "life.json").read_text(encoding="utf-8"))
        return float((d.get("idle") or {}).get("curiosity_revisit_days", 7))
    except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到用默认）
        return 7.0


def _corpus_h6() -> str:
    """`docs/` 语料指纹（文件名 + 大小）。

    为什么 `domain-*` 种子需要它：`skill-*` / `orphan-*` 的 id 里已经有
    `_h6(body)`——文件一改 id 就变，池子能自我更新。`domain-*` 漏了这一步，
    id 只由查询串哈希，**永远不变**，于是查过一次就永久死亡。

    这正是 `_h6` 注释里描述过的坑（"不带指纹的池子是一次性的"），
    只是当时只补了 skill/orphan 两类。这里把同一个正确模式补到漏掉的那一类上：
    文档一变，领域问题就是新问题。
    """
    docs = STACK / "docs"
    sig = []
    if docs.is_dir():
        for p in sorted(docs.glob("*.md")):
            try:
                sig.append(f"{p.name}:{p.stat().st_size}")
            except OSError:  # noqa: swallow（文件刚被删/权限变，跳过这一个）
                continue
    return hashlib.sha1("\n".join(sig).encode()).hexdigest()[:6]


def _head_of(path: Path, n: int = 1200) -> str:
    """取文件开头。种子必须带真实内容，否则模型只能从名字猜。"""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:n]
    except Exception:  # noqa: BLE001  # noqa: swallow（种子文件开头读不出给占位文本，模型知道材料缺失而非被喂空）
        return "（读不出来）"


def _skills() -> list[str]:
    d = STACK / "skills"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir())[:20]


def _slug(s: str) -> str:
    """种子 id → 文件名片段。两处必须用同一套规则，否则闸门对不上。"""
    return re.sub(r"[^A-Za-z0-9\u4e00-\u9fa5]+", "-", s)[:40]


def _h6(text: str) -> str:
    """内容指纹前 6 位。

    种子 id 里带它，是为了让种子池**能自我更新**：文件一改，id 就变，
    好奇会把它当成新问题重新问一遍。不带指纹的池子是一次性的——
    查过就永久作废，池子耗尽后好奇心永久停摆。
    实测（2026-10-31 01:56）：3 个种子全查过之后，`pick_seed()` 永远返回
    被闸门挡住的 `domain-f70bc3cf`，`has_new_seed()` 恒 False，
    于是好奇一次都没再跑过。
    """
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:6]


def _orphans(limit: int = 6) -> list[str]:
    """从未在 tests/ 或 docs/ 里出现过的脚本名。"""
    corpus = ""
    for d in (STACK / "tests", STACK / "docs"):
        if d.is_dir():
            for p in d.rglob("*"):
                if p.is_file() and p.suffix in (".py", ".md", ".sh"):
                    try:
                        corpus += p.read_text(encoding="utf-8", errors="replace")
                    except Exception:  # noqa: BLE001  # noqa: swallow（这份 tests/docs 文件读不出（二进制或权限），它不算进「已被覆盖」语料，最坏是多报一个未覆盖脚本）
                        pass
    out = []
    for p in sorted((STACK / "scripts").glob("*.py")):
        if p.stem in ("priv", "sandbox", "msgtypes", "curiosity"):
            continue
        if p.stem not in corpus:
            out.append(p.name)
        if len(out) >= limit:
            break
    return out


def seeds() -> list[dict]:
    """生成候选种子。每个种子带 id / kind / 问题 / 可选查询词。"""
    out: list[dict] = []

    # 领域词从 docs/ 的主题来，不从任务目标来。
    # 任务目标是**指令**（"在根目录创建 README.md"），拿它搜"最佳实践"
    # 只会得到无关结果。docs 的文件名才代表"这套系统在做什么"。
    GENERIC = {"README", "HANDOFF", "PROGRESS", "ACCEPTANCE", "BREAK", "GLASS",
               "DECISIONS", "USER", "GUIDE", "INDEX", "NOTES", "TODO"}
    FILLER = {"current", "latest", "new", "v2", "old", "draft", "notes"}
    domains = []
    docs = STACK / "docs"
    if docs.is_dir():
        for p in docs.glob("*.md"):
            stem = p.stem.replace("_", " ").replace("-", " ").strip().lower()
            if not stem or any(g in p.stem.upper() for g in GENERIC):
                continue
            words = [w for w in stem.split() if w not in FILLER]
            stem = " ".join(words)
            if len(stem) >= 8:
                domains.append(stem)
    # 按词数排：主题名通常 2-3 个词（"multi agent design"），
    # 单词名（"architecture"）太泛，搜"best practices"只会得到宽泛结果。
    domains.sort(key=lambda s: (-len(s.split()), -len(s)))
    # 一次给 2 个主题：只给 1 个的话，那个查完就没得问了，而池子一旦
    # 见底，好奇就整个停摆（见 _h6 的注释）。
    for topic_word in domains[:2]:
        q = f"{topic_word} best practices 2026"
        out.append({
            "id": f"domain-{hashlib.sha1(q.encode()).hexdigest()[:8]}-{_corpus_h6()}",
            "kind": "domain",
            "question": f"「{topic_word}」这块现在有没有更好的做法？",
            "query": q,
            # GitHub 用**纯主题词**搜：带上 "best practices 2026" 会命中一堆
            # awesome-list 和 2026 年的文章仓库，而不是真正在做这件事的项目。
            "gh_query": topic_word,
            "context": "本项目文档主题：" + ", ".join(domains[:5]),
        })

    sk = _skills()
    for name in sk[:3]:
        # 带上 SKILL.md 的真实内容。只给名字的话，模型会**从名字猜**这个
        # skill 干什么——实测就出现过"它应该能同步状态"这种凭名字编出的结论。
        body = _head_of(STACK / "skills" / name / "SKILL.md", 1200)
        out.append({
            "id": f"skill-{name}-{_h6(body)}",
            "kind": "skill_gap",
            "question": f"skill「{name}」够用吗？缺什么能力、边界在哪？",
            "query": "",
            "context": f"现有 skills：{', '.join(sk)}\n\n"
                       f"### {name}/SKILL.md 开头\n{body}",
        })

    orp = _orphans()
    for name in orp[:3]:
        # 同上：必须给真实代码，否则"它还有什么价值"只能靠文件名猜。
        body = _head_of(STACK / "scripts" / name, 1600)
        out.append({
            "id": f"orphan-{name}-{_h6(body)}",
            "kind": "orphan",
            "question": f"脚本 {name} 没被测试或文档引用过——它还有价值吗？"
                        f"还是该被更强的方案取代？",
            "query": "",
            "context": f"未被引用的脚本：{', '.join(orp)}\n\n"
                       f"### {name} 开头\n{body}",
        })

    out.extend(_failure_seeds())
    out.extend(_frontier_seeds())
    return out


def _frontier_seeds(limit: int = 2) -> list[dict]:
    """从**上游模型清单**长种子：这套系统之外现在有什么能力。

    为什么必须有这一类：domain 种子来自 docs 的文件名，skill/orphan 来自
    skills/ 与 scripts/，失败种子来自自己的 attempt 记录——四种全是**自我描述**。
    好奇心被"我们已经写下来的东西"圈住，就永远问不出"我们没想到的问题"，
    这正是"高自主"最容易被忽略的那一半：自主不等于只优化自己已有的部分。

    `config/model-rank.json` 是网关实探测出来的现实（几百个条目、上下文长度、
    rpm、延迟、存活、是否免费）。它每 36 小时随 due 的 model_refresh 刷新一次，
    所以种子 id 里的 `_h6(证据)` 也会随现实变动——清单变了就问出新问题，
    不需要有人记得去改提示词。
    """
    out: list[dict] = []
    try:
        raw = json.loads((STACK / "config" / "model-rank.json")
                         .read_text(encoding="utf-8"))
        entries = raw.get("entries") or []
    except Exception:  # noqa: BLE001  清单没探测出来就不问这一类，不拖累别的种子
        return out
    live = [e for e in entries if e.get("alive") and e.get("free")]
    if len(live) < 8:
        return out

    def _line(e: dict) -> str:
        return (f"{e.get('model')}（{e.get('provider')}，tier={e.get('tier')}，"
                f"score={e.get('score')}，ctx={int(e.get('ctx') or 0):,}，"
                f"rpm={e.get('rpm')}，{e.get('latency_s')}s）")

    # ① 上下文窗口：能一次读完多少真实代码，直接决定"判断"是看过全部还是看过摘要
    by_ctx = sorted(live, key=lambda e: -int(e.get("ctx") or 0))[:5]
    ev1 = "\n".join(_line(e) for e in by_ctx)
    q1 = (f"免费上游已经有 {int(by_ctx[0].get('ctx') or 0):,} token 的上下文，"
          f"而本系统的规划/复盘还是把工作区压成前 40 个文件的摘要——"
          f"用长上下文一次读完，判断质量会不会真的更好？代价是什么？")
    out.append({
        "id": f"frontier-ctx-{_h6(ev1)}",
        "kind": "frontier",
        "question": q1,
        "query": "long context LLM agent codebase review tradeoffs 2026",
        "gh_query": "long-context agent codebase",
        "context": f"上游实况（按上下文长度排序，只列免费且存活）：\n{ev1}",
    })

    # ② 最强一档到底用上了没有：角色→模型的分配是策略，不是天定
    by_score = sorted(live, key=lambda e: -float(e.get("score") or 0))[:5]
    ev2 = "\n".join(_line(e) for e in by_score)
    q2 = (f"清单里分数最高的这 {len(by_score)} 个免费模型，是不是每个角色都真的用上了？"
          f"尤其 checker/审计——用弱一档的模型做**判断**，是不是在用便宜换错误的确信？")
    out.append({
        "id": f"frontier-assign-{_h6(ev2)}",
        "kind": "frontier",
        "question": q2,
        "query": "LLM as judge model selection quality cost 2026",
        "gh_query": "llm-as-judge",
        "context": f"上游实况（按分数排序，只列免费且存活）：\n{ev2}",
    })
    return out[:limit]


def _failure_seeds(limit: int = 2) -> list[dict]:
    """从"最近**真正**没通过的落地"里长种子。

    为什么要这一类：其它三类种子都是**静态**的（主题、skill、脚本），
    查完一轮就没了——实测 2026-10-31 02:18 种子池 4 个全被闸门挡住，
    `pick_seed()` 返回 None，好奇心彻底安静。一个"问完就停"的好奇心
    算不上好奇心。

    **排除 manual**：`manual` 的语义是"这件事该人来"（需要特权、碰到
    冻结区、需要决策），不是"这次改动没通过"。混为一谈的后果实测于
    2026-11-01：每轮都长出一颗"这次改动没通过（需要 docker-resize 级
    权限）"的种子，模型被要求反思一个无解的权限问题，返回非 JSON，
    于是每 5 分钟空转一次。判断"做不了"不该被当成"做错了"。
    """
    arch = LIFE / "archive"
    if not arch.is_dir():
        return []
    recs: list[dict] = []
    for f in sorted(arch.glob("*.jsonl"))[-2:]:
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                # `infra` 的失败不是"这次改动没通过"，是"审查根本没跑成"。
                # 拿它长种子会得到一句假教训："审计未通过：error——是做法不对，
                # 还是方向本身错了？" 模型会认真地回答一个不存在的问题。
                #
                # verdict=="error" 同理：那是审计调用失败（上游 429/超时/
                # 返回不可解析），不是产物有问题。老归档里没有 `infra` 字段，
                # 只查 infra 会漏掉它们——实测 2026-11-01 剩下的两颗种子
                # 全是这种假教训，问题描述一模一样、只有 attempt 不同。
                if (r.get("integrated") is False and r.get("attempt")
                        and not r.get("infra")
                        and r.get("verdict") not in ("error", "infra")
                        and not r.get("needs_human")
                        and r.get("verdict") != "manual"
                        and r.get("kind") != "manual"):
                    recs.append(r)
        except Exception:  # noqa: BLE001  # noqa: swallow（这一行经验记录解析不出就少一条教训：宁可漏一条，也不把半行当结论喂给下一次提案）
            continue
    out: list[dict] = []
    seen_ids: set[str] = set()
    for r in recs[-limit:]:
        why = str(r.get("why_not") or "")[:200]
        problem = str(r.get("problem") or "（未记录）")
        # id 必须由**问题内容**决定，不能用 attempt 时间戳。
        #
        # 原来用 f"fail-{attempt}"：每次尝试都是新 id，而 pick_seed() 按
        # `seen.get(id) or 0` 升序排——新 id 查不到，值恒为 0，永远排第一。
        # 结果同一个坑被无限追问，后面的种子永远轮不到（活锁）。
        # 换成内容哈希后，同一个问题第二次出现时 seen 里有记录，会退到后面。
        sid = f"fail-{_h6(problem)}"
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        out.append({
            "id": sid,
            "kind": "failure",
            "question": f"这次改动没通过验证（{why[:80]}）——"
                        f"是做法不对，还是这个方向本身就错了？",
            "query": "",
            "context": (f"问题：{problem}\n"
                        f"审查结论：{r.get('verdict') or '（无）'}"
                        f"（置信度 {r.get('confidence')}）\n"
                        f"落地失败原因：{why}\n"
                        f"审查提出的缺陷：{'; '.join(r.get('defects') or [])[:300]}"),
        })
    return out


def _blocked(seed: dict) -> bool:
    """最近查过同类 → 挡住（新颖性闸门），但**有期限**。

    2026-11-01 修正：原来只问"slug 有没有出现在某个知识文件名里"，**不问多久以前**。
    知识文件是永久的，闸门也就永久——实测 6/6 种子全被挡住、`pick_seed()` 恒 None、
    `has_new_seed()` 恒 False，好奇心结构性死亡。

    现在加 TTL：超过 `curiosity_revisit_days`（默认 7 天）就允许重新问。
    这不是"放宽判据"，是把**永久**改成**有期限**——和 `config/life.json` 里
    `muted_findings` + `muted_ttl_hours` 是同一个设计：抑制可以，但要会过期。
    永久抑制等于删除，而删除是没人记得撤销的操作。
    """
    cut = time.time() - _revisit_days() * 86400
    s = _slug(seed["id"])
    return any(s in stem and at >= cut for stem, at in _recent_titles().items())


def pick_seed() -> dict | None:
    """挑一个**还能问**的种子——最久没碰过的优先。

    闸门必须在这里判，不能只在 explore() 里判。pick_seed 是唯一入口，
    在外面判等于让"被挡住的那个"永远排在第一位（它的 last 一直是 0），
    其余种子永远轮不到——这正是好奇停摆的直接原因。
    """
    st = _load_state()
    seen = st.get("last") or {}
    tries = st.get("attempts") or {}
    cands = [s for s in seeds() if not _blocked(s)]
    if not cands:
        return None

    def _energy(s: dict) -> float:
        """排序键：越小越先被选中 = "越该问"。

        `last` 是基础（最久没碰的优先）。2026-11-01 追加第二项：
        被选过 n 次却还没产出知识文件的种子，额外退避 `min(2^(n-1), 24)` 小时。

        为什么需要：实测同一颗种子 `skill-daily-refresh` 被连续试了 **4 次**。
        它当时是**唯一**没被闸门挡住的种子，而"按 last 升序"在只有一个候选时
        没有意义——失败一次只是把它推到 0.5 秒后，下一轮还是它。

        退避是**有期限**的，不是排除：退避期满它会重新回到候选里。
        永久排除等于把池子做小，那是另一个方向的错。
        """
        n = int(tries.get(s["id"]) or 0)
        back = min(2 ** max(0, n - 1), 24) * 3600 if n else 0
        return float(seen.get(s["id"]) or 0) + back

    cands.sort(key=_energy)
    return cands[0]


# ── 一次好奇 ──────────────────────────────────────────────────
CURIOUS_SCHEMA = """只输出 JSON：{"insight":"一句话新认识",
"gap":"我们原来差在哪","hypothesis":"一句可验证的假设",
"test":"怎么测（分步骤写清楚）",
"test_cmd":"一条 bash 命令：在这台机器上 ≤60 秒跑完、只读、输出一个数字或 PASS/FAIL；写不出就填空字符串",
"expected":"预期看到什么",
"local_feasible":true,"why_not":"不可行时说明原因（可行就写空字符串）",
"worth_trying":true,"sources":["用到的外部来源标题"]}"""


def _recent_titles() -> dict[str, float]:
    """最近 20 篇知识：{文件名: 产出时间}。

    原来返回 `set`，只有"有没有"、没有"多久以前"——于是闸门是**永久**的。
    知识文件是永久的，闸门也就永久。
    """
    out: dict[str, float] = {}
    if KNOWLEDGE.is_dir():
        for p in sorted(KNOWLEDGE.glob("*.md"))[-20:]:
            try:
                out[p.stem] = p.stat().st_mtime
            except OSError:  # noqa: swallow（单个知识文件 stat 失败只是它不进时间闸门：其余知识文件仍按 mtime 判新旧）
                continue
    return out


def _note_tried(seed: dict) -> None:
    """把"刚看过这个种子"记下来，**成功失败都记**。

    为什么失败也要记：`pick_seed()` 按 `last` 升序挑最久没碰的。只在成功时
    更新 `last`，失败的种子就永远是 0，永远排第一，每轮重试它、其余种子
    永远轮不到。

    实测（2026-10-31 02:02）：`domain-d0117d07` 连续两轮"没有产出"，
    每轮都占着好奇的位置烧一次模型调用；同一类活锁在 `pick_seed` 的闸门
    位置上已经踩过一次（见 `_h6` 注释）——**"只在前进一步时才更新状态"
    是这里反复出现的 bug 模式**。
    """
    try:
        st = _load_state()
        st.setdefault("last", {})[seed["id"]] = time.time()
        # 尝试计数：`pick_seed()` 用它算指数退避。没有这一项，"被选过几次"就无从得知，
        # 而实测同一颗种子被连试了 4 次（见 pick_seed 的 _energy）。
        att = st.setdefault("attempts", {})
        att[seed["id"]] = int(att.get(seed["id"]) or 0) + 1
        _save_state(st)
    except Exception:  # noqa: BLE001  # noqa: swallow（记不下不影响返回）
        pass


def seed_report() -> dict:
    """种子池的健康状况：总数、被挡多少、下一颗能问的是什么。

    为什么要这个：`has_new_seed()` 只回 True/False。`idle.explore()` 拿到 False
    时只能写「没有新种子」——而真实原因可能是「6 颗全被永久闸门挡住」。
    这两种情况对排查的含义完全不同，日志里必须能分开。
    """
    ss = seeds()
    blocked = [s["id"] for s in ss if _blocked(s)]
    return {"total": len(ss), "blocked": len(blocked),
            "free": len(ss) - len(blocked), "blocked_ids": blocked[:6]}


def next_unblock_in() -> float | None:
    """最近一颗被挡住的种子还要多久才解封（秒）；None 表示没有会解封的。

    TTL 到期是一个**可算的状态转移点**。知道它，调用方就不用靠固定间隔去碰运气——
    实测原来 conductor 每 1800s 醒一次，169/189 轮都是同一句"没有新的"，
    因为那会儿什么都还没到期。

    按**每一颗种子**算而不是全局取最小：一颗种子要等它**所有**匹配的知识文件
    都老过 TTL 才解封，所以取 `max(hits) + TTL`。
    """
    days = _revisit_days()
    cut = time.time() - days * 86400
    titles = _recent_titles()
    waits: list[float] = []
    for s in seeds():
        slug = _slug(s["id"])
        hits = [at for stem, at in titles.items() if slug in stem and at >= cut]
        if not hits:
            continue                        # 这颗没被挡，不需要等
        waits.append(max(hits) + days * 86400 - time.time())
    return max(0.0, min(waits)) if waits else None


_LAST = ""


def last_reason() -> str:
    """上一次 explore() 为什么没产出。

    为什么要单列：`explore()` 返回 None 有四种完全不同的原因——
    没有种子、闸门挡住、上游报错、模型返回的不是 JSON。
    合成一句「无种子 / 模型不可用 / 最近查过同类」等于**什么都没说**，
    排查时只能靠猜。实测（2026-10-31 02:03）连看两轮日志都不知道
    到底是 429 还是 JSON 解析失败。
    """
    return _LAST


def _fail(why: str) -> None:
    global _LAST
    _LAST = why


def _explore_sources(seed: dict, use_web: bool) -> tuple[list[dict], str]:
    external, note = [], ""
    if seed.get("query") and use_web:
        hits = web_search(seed["query"], 3)
        # GitHub 用纯主题词搜（见 seeds() 的 gh_query）。两路合并去重：
        # 网页给"别人怎么总结的"，GitHub 给"别人真的怎么写"。
        gh = github_search(seed.get("gh_query") or seed["query"], 3)
        seen_urls = {h.get("url") for h in hits if h.get("url")}
        external = hits + [g for g in gh if g.get("url") not in seen_urls]
        if not external:
            note = "（本次未联网：网页与 GitHub 都没有结果，或都不可用）"
        elif not gh:
            note = "（网页有结果；GitHub 未返回项目——限流或查询词太窄）"
    elif not seed.get("query"):
        note = "（自身探索，不需要联网）"
    return external, note


def _explore_prompt(seed: dict, note: str, ext_txt: str) -> str:
    return (
        "## 你的角色\n"
        "你在**好奇**，不是在找 bug。问题只有一个：这件事**还能不能更好**？\n"
        "你要给出的不是改动，而是一个**新认识 + 一条可验证的假设**。\n\n"
        f"## 本次好奇\n{seed['question']}\n\n"
        f"## 背景\n{seed.get('context') or '（无）'}\n\n"
        f"## 外部资料{note}\n{ext_txt}\n\n"
        "## 这台机器的硬约束（**先看这段再看资料**）\n"
        "- 树莓派 5：4GB 内存、4 核、无 GPU；单用户，**没有外部流量**，\n"
        "  所以不存在\"高并发\"\"1000 QPS\"这类场景；\n"
        "- 模型走免费上游：单次调用 10–60 秒，失败率约 30%；\n"
        "- 只有 3 个 profile（default/worker/life），任务串行执行；\n"
        "- **不要提**：集群、压测、GPU、多租户、K8s、以及 LangGraph/CrewAI/\n"
        "  AutoGen 这类框架级重写——这台机器跑不动，也不是它的目标；\n"
        "- 目标形态是\"单机个人助手\"，不是\"服务端多代理平台\"。\n\n"
        "## 要求\n"
        "- 假设必须能在**这台机器上**用 ≤2 次实验验证，单次实验成本 < 5 分钟；\n"
        "- 如果外部资料讲的是大规模服务端场景，**不要硬套**：把它降级成\n"
        "  这台机器上能做的最小版本，或者直接判 local_feasible=false；\n"
        "- insight 必须是**你自己原来没想到的**，不要复述背景；\n"
        "- hypothesis 必须能被一条命令或一组指标验证，不能是\"可能更好\"；\n"
        "- test_cmd 是**真会拿去执行**的那条命令，所以：只读、≤60 秒、\n"
        "  用相对路径（cwd 是仓库根）、不装包、不联网、不改系统。\n"
        "  跑不通的命令比空字符串更糟——它会被记成一次失败的验证，\n"
        "  白白浪费一轮。写不出就老老实实填空字符串；\n"
        "- 如果外部资料和你的假设无关，就诚实说\"资料不相关\"，"
        "**不要硬套来源**；\n"
        "- worth_trying=false 是允许的：想清楚后认为不值得做，本身就是结论。\n\n"
        + CURIOUS_SCHEMA)


def _explore_write_knowledge(seed: dict, d: dict, feasible: bool, note: str,
                             external: list[dict], slug: str, stamp: str) -> Path:
    KNOWLEDGE.mkdir(parents=True, exist_ok=True)
    path = KNOWLEDGE / f"{stamp}-{slug}.md"
    try:
        lines = [f"# 好奇：{seed['question']}", "",
                 f"- 时间：{datetime.now():%Y-%m-%d %H:%M}",
                 f"- 种子类型：{seed['kind']}", f"- 背景：{seed.get('context') or '（无）'}",
                 f"- 外部资料：{note or '有'}", "",
                 "## 新认识", str(d.get("insight") or ""), "",
                 "## 差在哪", str(d.get("gap") or ""), "",
                 "## 假设", str(d.get("hypothesis") or ""), "",
                 f"- 怎么测：{d.get('test') or ''}",
                 f"- 验证命令：`{d.get('test_cmd') or '（无）'}`",
                 f"- 预期：{d.get('expected') or ''}",
                 f"- 本机可行：{feasible}"
                 + (f"（{d.get('why_not')}）" if not feasible else ""),
                 f"- 值得试：{d.get('worth_trying')}", "",
                 "## 外部来源"]
        lines += [f"- {h.get('title')} — {h.get('url')}" for h in external] or ["（无）"]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响返回）
        pass
    return path


def _explore_append_hypothesis(seed: dict, d: dict, feasible: bool,
                               stamp: str, slug: str, path: Path) -> None:
    try:
        with HYPOTHESES.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "id": f"{stamp}-{slug}", "at": datetime.now().isoformat(timespec="seconds"),
                "seed": seed["id"], "kind": seed["kind"],
                "question": seed["question"],
                "hypothesis": d.get("hypothesis") or "",
                "test": d.get("test") or "",
                "test_cmd": str(d.get("test_cmd") or "").strip(),
                "expected": d.get("expected") or "",
                "local_feasible": feasible,
                "why_not": d.get("why_not") or "",
                "worth_trying": bool(d.get("worth_trying")),
                "status": "proposed",
                "knowledge": path.name,
            }, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响返回）
        pass


def _explore_record_success(seed: dict) -> None:
    st = _load_state()
    st.setdefault("last", {})[seed["id"]] = time.time()
    st["count"] = int(st.get("count") or 0) + 1
    _save_state(st)
    _fail("")


def explore(chat, seed: dict | None = None, use_web: bool = True) -> dict | None:
    """跑一次好奇。

    `chat(prompt, timeout, max_tokens)` 由调用方注入（life.chat），
    避免本模块依赖 life 造成循环导入，也让测试能塞假模型。
    """
    seed = seed or pick_seed()
    if not seed:
        _fail("没有可问的种子（池子空了，或全部被新颖性闸门挡住）")
        return None

    slug = _slug(seed["id"])
    if _blocked(seed):
        _fail(f"闸门：最近查过同类（{seed['id']}）")
        return None          # 最近查过同类，跳过（新颖性闸门）

    external, note = _explore_sources(seed, use_web)
    ext_txt = "\n".join(
        f"- {h.get('title')} — {h.get('url')}\n  {h.get('body')}" for h in external
    ) or "（没有外部资料）"
    raw = chat(_explore_prompt(seed, note, ext_txt), 180, _TB.JSON_TOKENS)
    if not raw or str(raw).startswith("__ERROR__"):
        _note_tried(seed)          # 模型没给出东西也算"看过"，否则它会一直排第一
        _fail(f"上游没给结果：{str(raw)[:160]}")
        return None
    d = extract_json(raw)
    if not d:
        _note_tried(seed)
        _fail(f"模型返回的不是 JSON：{str(raw)[:160]}")
        return None

    # 本机做不到的假设，worth_trying 一律置 false。
    # 实测：不加这道闸，模型会给出"用 locust 压测 1000 并发"这类
    # 听起来很专业、在这台 4GB 单机树莓派上完全做不到的方案。
    # 那种产物比不探索更糟——它浪费的是人的注意力。
    feasible = bool(d.get("local_feasible", True))
    if not feasible:
        d["worth_trying"] = False

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    path = _explore_write_knowledge(seed, d, feasible, note, external, slug, stamp)
    _explore_append_hypothesis(seed, d, feasible, stamp, slug, path)
    _explore_record_success(seed)

    return {"seed": seed, "insight": d.get("insight") or "",
            "gap": d.get("gap") or "", "hypothesis": d.get("hypothesis") or "",
            "test": d.get("test") or "", "test_cmd": str(d.get("test_cmd") or "").strip(),
            "worth_trying": bool(d.get("worth_trying")),
            "local_feasible": feasible,
            "sources": [h.get("title") for h in external],
            "knowledge": path.name, "web": bool(external)}


def has_new_seed() -> bool:
    """有没有**没被新颖性闸门挡住**的种子。

    为什么要这个：`explore()` 里闸门是在真正跑的时候才判的（返回 None），
    而 idle.explore() 只看"有没有种子"就把它排进候选。结果好奇明明没东西
    可查，却一直占着第一顺位，后面的 capability 永远轮不到——
    实测（2026-10-31 01:41）推进器就这么空转了一轮。

    现在闸门收进了 pick_seed()，这里就是一句话：能挑出来 = 有新东西。
    """
    return pick_seed() is not None


def stats() -> dict:
    """好奇的"转化率"：提了多少假设、有几条被真的试过。

    为什么关心这个：如果假设长期 0 条被采纳，说明好奇在产出噪音，
    应该降权而不是加大力度。

    真正的数字在 hypotheses.py（它才是跑 test_cmd 的那一方）。
    这里只做转发，避免两处各算一套、算出两个互相矛盾的转化率。
    """
    try:
        import hypotheses as HYP
        return HYP.stats(HYPOTHESES)
    except Exception:  # noqa: BLE001  # noqa: swallow（转发失败退回本地估算）
        pass
    total = tested = 0
    if HYPOTHESES.exists():
        for line in HYPOTHESES.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（假设台账坏掉的那行不计入 tested/total，本地通过率略偏，不影响派发决定）
                continue
            total += 1
            if d.get("status") in ("tested", "adopted", "rejected"):
                tested += 1
    return {"hypotheses": total, "tested": tested,
            "rate": round(tested / total, 2) if total else 0.0}
