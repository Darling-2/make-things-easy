"""idle.py — 闲置时间该做什么。

为什么需要这个模块
------------------
2026-10-30 实测：`~/life/backlog.jsonl` 5 条**全部**是代码规则命中的系统问题
（untested 3 / swallowed 1 / duplicate 1），`topic` 字段全是 `none`。
也就是说闲置时间 100% 花在"自己体检自己"上，从来没有去看
"用户交的项目还有没有更好的方案"。

更糟的是 `life.run_once()` 里有一句：

    findings = derive_findings(facts)
    if not findings:
        return {"stage": "idle"}     # ← 没有系统问题就空转

**项目再烂也不会有人去看一眼。** 这跟"自主进化"是相反的：
自检的边际收益递减最快（查过的问题再查一遍几乎总是同样的结论），
而项目改进与能力扩展的收益是开放的。

五类闲置任务，按权重轮转
------------------------
| kind | 做什么 | 走哪条路 |
|---|---|---|
| `project` | 复盘用户项目：目标达成到哪、有没有更好的方案 | **Quad intake**（隔离工作区/验证/盲审/合并），改的是项目文件 |
| `curiosity` | 好奇：外部有没有更好的做法、自己有什么没试过 | **只出知识与假设**，不改代码 |
| `hypothesis` | 把好奇提过、还没跑过的假设真的跑一遍 | 一条命令 + 一次判读 |
| `capability` | 给自己加能力：写 skill、改角色提示词 | life 自改路径（检查点→执行→验证→回滚） |
| `meta` | 架构自省：profile/角色数量是否合理 | **只出报告**，基于硬数据，不改架构 |

比例默认 **6:4:3:1:1**（project / curiosity / capability / meta / system），
以 `config/life.json` 的 `idle.weights` 为准，本文件的 `DEFAULT_WEIGHTS` 只是
配置读不到时的兜底。
`project` 权重最高是刻意的：这是用户明确要的方向。

> 2026-11-01 修正：这里原来写「四类、比例默认 5:2:1:2」，漏了 `curiosity` 一整类，
> 数字也和 `DEFAULT_WEIGHTS`（5/3/2/1/2）对不上。以代码为准改的是文档，不是配置。
>
> **想知道"现在是多少"就读 `config/life.json` 的 `idle.weights`，别读这段**——
> 上面那组数字是**兜底默认值**，运营值随时在网页端的额度面板上被改（实测已偏离默认：
> `capability`/`curiosity` 互换、`system` 抬高）。写死比例到文档里，是假信息的生产线。

**本模块只决定"选什么、怎么问"，不决定"改什么"。**
真正的改动仍然走各自已验证的执行路径。

冷却以**产物**为证据
--------------------
`record()` 只有 `project_review()` 一个调用点，`capability`/`curiosity`/`meta`
的冷却键从来不存在，`_age()` 于是返回 `time.time()-0` ≈ 57 年——冷却形同虚设。
实测（2026-11-01）：24h 里 189 轮 `explore()`，**189 轮都产出同一条 `capability` 常量**，
而它没有任何本次证据。

"只在前进一步时才更新状态"是这个仓库里反复出现的 bug 模式（见
`curiosity._note_tried` 的注释）。所以冷却改成看**产物 mtime**（`_evidence_age`），
与 `record()` 记账取更近的那个（`_cool_age`）——忘了记账也不会复发。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.core.jsonx import extract_json  # core 层纯函数，不回指 life
from agent_stack.core import token_budget as _TB
from agent_stack.ports import state as PSTATE    # 唯一状态实现（原子写/容错读）

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
TOPICS = HOME / "topics"
LIFE = HOME / "life"
ROTATION = LIFE / "idle_rotation.json"
STATS = LIFE / "profile-stats.json"
HERMES = HOME / ".hermes"
# 产物证据的三个来源。测试会把它们和 ROTATION 一起重定向到临时目录。
SKILLS = STACK / "skills"
KNOWLEDGE = LIFE / "knowledge"
ARCHIVE = LIFE / "archive"

DEFAULT_WEIGHTS = {"project": 6, "curiosity": 4, "capability": 3,
                   "meta": 1, "system": 1}


def _cfg() -> dict:
    try:
        d = json.loads((STACK / "config" / "life.json").read_text(encoding="utf-8"))
        out = dict(d.get("idle") or {})
    except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到就用默认）
        out = {}
    # 冷却值来自统一的限额面板（config/limits.json）。原来它们散在 life.json 的
    # idle 段里，和 attempt 额度、循环节律各调各的，没人知道合起来是什么节奏。
    try:
        from agent_stack import limits as _LIMITS
        out.update(_LIMITS.overlay_idle())
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时保持旧行为）
        pass
    return out


def weights() -> dict:
    w = dict(DEFAULT_WEIGHTS)
    w.update({k: int(v) for k, v in (_cfg().get("weights") or {}).items()
              if k in w})
    return w


def _load_rot() -> dict:
    try:
        return json.loads(ROTATION.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（首次运行没有这个文件）
        return {}


def _save_rot(d: dict) -> None:
    ROTATION.parent.mkdir(parents=True, exist_ok=True)
    ROTATION.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def _hist_path() -> Path:
    """轮转历史与 ROTATION 同目录，方便测试整体重定向。"""
    return ROTATION.parent / "rotation-history.jsonl"


def record(kind: str, target: str = "") -> None:
    """记一笔"某类闲置任务刚跑过"，供冷却与轮转用。"""
    d = _load_rot()
    now = time.time()
    d[kind] = now
    if target:
        d[f"{kind}:{target}"] = now
    _save_rot(d)
    # 追加历史：只记"最近跑了哪些类"，用来算配额缺口。
    # 原来只有"每类最后一次时间"，无法回答"最近 10 次里 project 占了几次"，
    # 于是 config 里的 weights（6/4/3/1/1）算出来就被丢掉了（`_ = w`）。
    try:
        hp = _hist_path()
        hp.parent.mkdir(parents=True, exist_ok=True)
        with hp.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, "at": now}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（历史写不下不影响本轮）
        pass


def _read_jsonl(path: Path) -> list[dict]:
    """读 JSONL，坏行跳过。

    抽出来是为了让 `_history()` 和 `_manual_themes()` 共用**一份**解析：
    `tests/test-layering.py` 对"直接 JSON 读写"的处数有只降不升的上限，
    每个调用点各写一遍 `json.loads` 会把这个数顶上去。
    """
    out: list[dict] = []
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（空闲台账坏行跳过：那天少一条空闲记录，不改判项目是否空闲）
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _history(n: int = 12) -> list[str]:
    """最近 n 次跑过的类别。"""
    hp = _hist_path()
    if not hp.exists():
        return []
    kinds = [str(r.get("kind") or "") for r in _read_jsonl(hp)]
    return [k for k in kinds if k][-n:]


def _deficit(kind: str, w: dict, hist: list[str], n: int = 12) -> float:
    """配额缺口 = 目标占比 - 最近实际占比。正数=欠着，负数=超额。"""
    total = sum(max(1, int(v)) for v in w.values()) or 1
    target = max(1, int(w.get(kind, 1))) / total
    if not hist:
        return target
    recent = hist[-n:]
    actual = sum(1 for k in recent if k == kind) / max(1, len(recent))
    return round(target - actual, 4)


def _age(key: str) -> float:
    """距上次执行多少秒；没跑过返回一个很大的数。"""
    return time.time() - float(_load_rot().get(key) or 0)


def _mtime(p: Path) -> float:
    """文件/目录的最后修改时间（epoch 秒）；不存在返回 0。

    mtime 在未来会被 clamp 成"现在"：否则 `touch -d tomorrow` 一次就能让某一类
    冷却永远不过，等于把这条路径静音掉。宁可当成"刚产出"（保守，不会误放行）。
    """
    try:
        t = p.stat().st_mtime
    except OSError:
        return 0.0
    return min(t, time.time())


def _newest(paths) -> float:
    return max((_mtime(p) for p in paths), default=0.0)


def _evidence_age(kind: str) -> float:
    """这一类"上次真的产出过东西"距今多少秒。

    为什么不能只靠 `record()`：全仓只有 `project_review()` 一处调用它
    （`idle.py:296`），`capability`/`curiosity`/`meta` 的冷却键根本不存在，
    `_age()` 于是返回 `time.time()-0` ≈ 57 年。实测 2026-11-01：24 小时 189 轮，
    `capability` 在 **189/189** 轮里都出现——冷却从来没生效过。

    所以冷却改看**产物**：
      curiosity  → `~/life/knowledge/*.md` 最新的一个
      capability → `skills/*/SKILL.md` 最新的一个
      project    → 仍用 record()（它本来就工作）
      meta       → 没有产物，只能靠 record()，返回 inf 表示"不提供证据"

    "只在前进一步时才更新状态"是这个仓库反复出现的 bug 模式
    （见 `curiosity._note_tried` 的注释）。看产物就不依赖"有没有人记得记账"。
    """
    now = time.time()
    if kind == "curiosity":
        return now - _newest(KNOWLEDGE.glob("*.md"))
    if kind == "capability":
        return now - _newest(SKILLS.glob("*/SKILL.md"))
    if kind == "project":
        return _age("project")
    return float("inf")


def _cool_age(kind: str) -> float:
    """冷却判断用的"距上次动过多久"：记账与产物证据取**更近**的那个。

    取 min 而不是 max：任意一条证据说"刚动过"，就该按刚动过算。
    这样既兼容 `record()`（测试 `test-idle [4][5]` 依赖它），
    又能在忘记记账时靠产物兜住。
    """
    a = _age(kind)
    e = _evidence_age(kind)
    return a if e == float("inf") else min(a, e)


# ── 项目：选出"该复盘哪个" ─────────────────────────────────────
def _project_workspace_files(d: Path) -> list[Path]:
    """收集 workspace 下的实体文件（排除 .git 目录）；无 workspace 则空列表。"""
    ws = d / "workspace"
    if not ws.is_dir():
        return []
    return [p for p in ws.rglob("*") if p.is_file() and ".git" not in p.parts]


def _count_succeeded_tasks(d: Path) -> int:
    """读账本统计 succeeded 任务数；账本缺失/损坏按 0。"""
    try:
        led = json.loads((d / "ledger.json").read_text(encoding="utf-8"))
        return sum(1 for t in (led.get("tasks") or {}).values()
                   if t.get("state") == "succeeded")
    except Exception:  # noqa: BLE001  # noqa: swallow（账本没有就是 0）
        return 0


def _load_ledger(d: Path) -> dict:
    """读账本；账本还没建或正被写时返回空 dict（展示口径，不是判定依据）。"""
    try:
        return json.loads((d / "ledger.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（账本还没建或正被写：这一路项目按零任务呈现，是展示口径不是判定依据）
        return {}


def _task_updated_epoch(t: dict) -> float:
    """单个任务的更新时间；非数字时间戳按 0 处理（与原内联表达式一致）。"""
    raw = str(t.get("updated_at") or "")
    if raw.replace(".", "").isdigit():
        return float(t.get("updated_at") or 0)
    return 0


def _active_project_entry(d: Path) -> dict | None:
    """评估单个 topic 目录是否可复盘；不可选时返回 None。"""
    if not d.is_dir():
        return None
    try:
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（不是 topic 目录）
        return None
    if meta.get("paused"):
        return None
    files = _project_workspace_files(d)
    if not files:
        return None          # 空项目没什么可复盘
    # 既没有声明目标、又没有完成过任务 → 没什么可复盘的。
    # 实测：不过滤会把 forkdemo（0 任务、1 个文件、无目标）这种
    # 测试残留当成"用户开启闲置优化的项目"选中，白烧一次复盘调用。
    done_probe = _count_succeeded_tasks(d)
    if not (str(meta.get("goal") or "").strip() or done_probe > 0):
        return None
    led = _load_ledger(d)
    tasks = led.get("tasks") or {}
    done = sum(1 for t in tasks.values() if t.get("state") == "succeeded")
    last = max([_task_updated_epoch(t) for t in tasks.values()] or [0])
    return {"topic": d.name, "goal": str(meta.get("goal") or ""),
            "idle_opt": bool(meta.get("idle_optimize")),
            "files": len(files), "done": done,
            "tasks": len(tasks), "last": last}


def active_projects(limit: int = 6) -> list[dict]:
    """按"用户明确要求 > 近期活跃"排序，返回可复盘的 topic。

    `idle_optimize=true` 是用户的显式开关（`agent-stack topic idle-opt <t> on`），
    排最前——用户说"我设置了闲置优化"就该优先看这个项目。
    """
    out = []
    if not TOPICS.is_dir():
        return out
    for d in sorted(TOPICS.iterdir()):
        entry = _active_project_entry(d)
        if entry is not None:
            out.append(entry)
    out.sort(key=lambda x: (0 if x["idle_opt"] else 1, -x["last"]))
    return out[:limit]


def _read_key_files(topic: str, budget: int = 4000) -> str:
    """取项目里最可能说明"目标与现状"的文本：优先 README / report / md。"""
    ws = TOPICS / topic / "workspace"
    if not ws.is_dir():
        return "（没有 workspace）"
    files = [p for p in ws.rglob("*") if p.is_file() and ".git" not in p.parts]
    files.sort(key=lambda p: (0 if p.suffix.lower() in (".md", ".txt") else 1,
                              0 if p.name.lower().startswith(("readme", "report",
                                                              "报告", "说明")) else 1,
                              len(str(p))))
    parts, used = [], 0
    for p in files[:6]:
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  # noqa: swallow（工作区这份文档读不出（软链断了或权限不够）就不塞进上下文包，其余文件照常带上）
            continue
        chunk = body[:1200]
        parts.append(f"### {p.relative_to(ws)}\n{chunk}")
        used += len(chunk)
        if used >= budget:
            break
    tree = "\n".join(f"- {p.relative_to(ws)}" for p in files[:30])
    return f"文件清单：\n{tree}\n\n" + "\n\n".join(parts)


PROJECT_SCHEMA = """只输出 JSON：{"summary":"一句话说清项目现状与最大短板",
"ideas":[{"title":"具体改进点","why":"为什么值得做","goal":"交给执行者的目标句",
"verify":"能证明做成了的命令","value":"high|medium|low"}]}"""


def goal_key(text: str) -> str:
    """目标文本的比较键：数字归一 + 取前 24 字。

    和 `life.recently_attempted()` 同一套口径：标题里的数字会变
    （"失败率 43%" → "56%"），逐字比对会把同一个问题当成新问题。
    """
    return re.sub(r"\d+(\.\d+)?", "#", str(text or ""))[:24]


def recent_failed_goals(topic: str, limit: int = 6) -> list[str]:
    """这个项目**最近试过但没成**的目标（stalled / failed）。

    为什么复盘必须知道它：实测 2026-11-02 00:20，一个"写 .git/hooks/pre-commit"
    的任务连撞三轮 stalled（worktree 里 .git 是文件不是目录，建不出来），
    紧接着下一轮复盘**又提出同一个目标**——因为复盘只看现有产物，不看
    刚失败过什么。于是它在一个做不到的事情上无限循环，每圈 20 分钟。

    数据源是 topic 账本：state 是 stalled / failed / failed_retryable 的都算。
    """
    # 走 StatePort：读不到/坏 JSON 一律返回默认值，不抛。
    # （顺带满足 tests/test-layering.py 的"直接 JSON 读写只许降不许升"。）
    led = PSTATE.JsonState(TOPICS / topic).read("ledger.json", {}) or {}
    bad = {"stalled", "failed", "failed_retryable", "blocked"}
    rows = [(str(t.get("updated_at") or ""), str(t.get("goal") or ""))
            for t in (led.get("tasks") or {}).values()
            if str(t.get("state") or "") in bad]
    rows.sort(reverse=True)
    return [g for _, g in rows if g][:limit]


def _failed_goals_block(failed: list) -> str:
    """把近期失败目标拼成"不要再提"的提示段；没有则空串。"""
    if not failed:
        return ""
    return ("## 已经试过、没成的（**不要再提同一个**）\n"
            + "\n".join(f"- {g[:120]}" for g in failed) + "\n\n"
            "这些目标已经跑过一轮并且失败/卡住了。同一个目标再提一遍，"
            "结果不会变，只是再烧 20 分钟。要么换一个角度（比如先让"
            "前置条件成立），要么直接说这条做不到。\n\n")


def _review_prompt(topic: str, info: dict, files: str,
                   failed_block: str) -> str:
    """组装项目复盘的模型提示词。"""
    return (
        "## 你的角色\n"
        "你在做**项目复盘**，不是系统自检。目标只有一个：这个项目还有没有"
        "**更好的方案**、下一步最值得做什么。\n\n"
        f"## 项目\n名称：{topic}\n声明目标：{info['goal'] or '（未声明）'}\n"
        f"已完成任务：{info['done']} / {info['tasks']}\n文件数：{info['files']}\n\n"
        f"## 现有产物\n{files}\n\n"
        + failed_block +
        "## 要求\n"
        "- ideas 给 1–3 条，每条都要**具体到能交给执行者动手**，不要写"
        "\"可以更完善\"这类空话；\n"
        "- 每条必须给 `verify`：一条能证明做成了的命令（**失败时必须非 0**，"
        "不要用 `|| echo` 之类兜住）；\n"
        "- 优先挑**对目标影响最大**的，而不是最好做的；\n"
        "- 如果这个项目确实已经做到位、没有值得做的改进，ideas 返回空数组，"
        "并在 summary 里说明理由——**不要为了交差硬凑**。\n\n"
        "## 运行环境（提建议前必须考虑）\n"
        "- 这是**本地**树莓派 5（4GB），项目是本地 git 仓库，**没有 GitHub 远端**；\n"
        "- 所以不要提 CI/CD、PR、issue 模板这类依赖托管平台的方案；\n"
        "- 不要提需要大内存/GPU 的方案；\n"
        "- 每条建议都必须能在本机用命令行验证（verify 是一条能跑的命令）。\n\n"
        + PROJECT_SCHEMA)


def _persist_review(topic: str, info: dict, parsed: dict, ideas: list,
                    stamp: str) -> None:
    """把复盘 markdown 与 ideas.jsonl 落盘；写失败不影响返回（吞异常）。"""
    d = TOPICS / topic
    try:
        lines = [f"# 项目复盘：{topic}", "",
                 f"- 时间：{datetime.now():%Y-%m-%d %H:%M}",
                 f"- 声明目标：{info['goal'] or '（未声明）'}",
                 f"- 已完成任务：{info['done']} / {info['tasks']}",
                 f"- 文件数：{info['files']}", "",
                 "## 现状", str(parsed.get("summary") or ""), "", "## 候选改进"]
        if not ideas:
            lines.append("（无——模型判断已做到位）")
        for i, idea in enumerate(ideas, 1):
            lines += [f"### {i}. {idea.get('title')}",
                      f"- 价值：{idea.get('value')}",
                      f"- 为什么：{idea.get('why')}",
                      f"- 目标句：{idea.get('goal')}",
                      f"- 验证：`{idea.get('verify')}`", ""]
        (d / f"review-{stamp}.md").write_text("\n".join(lines), encoding="utf-8")
        with (d / "ideas.jsonl").open("a", encoding="utf-8") as f:
            for idea in ideas:
                f.write(json.dumps({**idea, "at": datetime.now().isoformat(
                    timespec="seconds"), "review": f"review-{stamp}.md"},
                    ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响返回）
        pass


def project_review(topic: str, chat) -> dict | None:
    """复盘一个项目：目标达成到哪、有没有更好的方案。

    `chat` 是调用方传进来的模型函数（`life.chat`），避免本模块依赖 life
    造成循环导入，也让测试能塞假模型。

    产出写两处，都可审计：
      topics/<t>/review-<日期>.md   人能读的复盘
      topics/<t>/ideas.jsonl        机器能取的候选改进（带 verify）
    """
    info = next((p for p in active_projects(limit=50) if p["topic"] == topic), None)
    if not info:
        return None
    files = _read_key_files(topic)
    failed = recent_failed_goals(topic)
    failed_block = _failed_goals_block(failed)
    prompt = _review_prompt(topic, info, files, failed_block)
    raw = chat(prompt, max_tokens=_TB.JSON_TOKENS)
    if not raw or str(raw).startswith("__ERROR__"):
        return None
    parsed = extract_json(raw)
    if not parsed:
        return None

    ideas = [i for i in (parsed.get("ideas") or []) if i.get("goal")]
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    _persist_review(topic, info, parsed, ideas, stamp)
    record("project", topic)
    return {"summary": parsed.get("summary") or "", "ideas": ideas,
            "review": f"review-{stamp}.md", "failed": failed}


# ── 架构自省：用硬数据回答"几个 profile 才合理" ─────────────────
def profile_stats() -> list[dict]:
    """每个 profile 的真实使用数据。

    为什么不用模型判断"4 个 profile 是否最优"：这是**可算的**。
    一个 profile 如果 7 天零会话，或者每次会话平均 token 远高于别人，
    那就是证据；让模型凭印象说"3 个更好"只是猜。
    """
    dbs = [("default", HERMES / "state.db")]
    for p in sorted((HERMES / "profiles").glob("*/state.db")):
        dbs.append((p.parent.name, p))
    out = []
    for name, db in dbs:
        if not db.exists():
            continue
        row = {"profile": name, "sessions": 0, "in": 0, "out": 0,
               "tools": 0, "api": 0, "sessions_7d": 0, "avg_tok": 0}
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=4)
            r = c.execute(
                "select count(*), coalesce(sum(input_tokens),0), "
                "coalesce(sum(output_tokens),0), coalesce(sum(tool_call_count),0), "
                "coalesce(sum(api_call_count),0) from sessions").fetchone()
            row.update({"sessions": r[0], "in": r[1], "out": r[2],
                        "tools": r[3], "api": r[4]})
            r7 = c.execute(
                "select count(*) from sessions where started_at > strftime('%s','now')-7*86400"
            ).fetchone()
            row["sessions_7d"] = r7[0] if r7 else 0
            c.close()
        except Exception as exc:  # noqa: BLE001
            row["error"] = f"{type(exc).__name__}"
        row["avg_tok"] = round((row["in"] + row["out"]) / row["sessions"]) \
            if row["sessions"] else 0
        out.append(row)
    try:
        STATS.parent.mkdir(parents=True, exist_ok=True)
        STATS.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响返回）
        pass
    return out


def meta_finding() -> dict | None:
    """只在**数据支持**时才提"架构该不该合并/拆分"。"""
    stats = profile_stats()
    if len(stats) < 2:
        return None
    idle = [s for s in stats if s["sessions_7d"] == 0]
    heavy = [s for s in stats if s["avg_tok"] > 0]
    if not idle:
        return None
    names = "、".join(s["profile"] for s in idle)
    ev = "；".join(f"{s['profile']}: 7天 {s['sessions_7d']} 会话 / 累计 "
                   f"{s['sessions']} 会话 / 平均 {s['avg_tok']} tok" for s in stats)
    return {
        "id": f"meta-profiles-{datetime.now():%Y%m%d}",
        "severity": "low",
        "kind": "meta",
        "title": f"架构自省：{names} 近 7 天零使用，角色/profile 划分可能过细",
        "evidence": ev,
        "measurable": "输出一份对比报告：哪些 profile 有独立不可替代的职责、"
                      "哪些可以合并、合并后预计省多少 token",
        "actionable": True,
    }


# ── 能力扩展：把"该沉淀成 skill 的东西"变成提案 ─────────────────
def _manual_themes(days: int = 7, min_count: int = 2) -> list[dict]:
    """最近 N 天里**反复出现**的"需要人做 / 没通过"的问题主题。

    为什么要这个：`capability_finding()` 原来是无参常量——固定 id、固定标题、
    evidence 写的是「见 propose() 注入的清单」。**它不需要证据，所以永远可产出。**
    实测 2026-11-01：24h 里 189/189 轮都出现它，候选池看起来永远非空，
    于是 `run()` 永远走不到"我真的没事可做"那条诚实路径。

    现在改成：只有 archive 里确实有 ≥2 条同主题记录，才认为"这件事反复需要人做、
    值得沉淀成 skill"，并把那几条的真实标题当证据。
    """
    if not ARCHIVE.is_dir():
        return []
    cut = time.time() - days * 86400
    rows: list[str] = []
    for p in sorted(ARCHIVE.glob("*.jsonl")):
        if _mtime(p) < cut:
            continue
        for r in _read_jsonl(p):
            if (r.get("kind") == "manual" or r.get("verdict") == "manual"
                    or r.get("needs_human")):
                prob = str(r.get("problem") or "").strip()
                if prob:
                    rows.append(prob)
    groups: dict[str, list[str]] = {}
    for prob in rows:
        # 主题键：前 20 字 + 数字归一化（"2 个单元"/"3 个单元"算同一类）
        key = re.sub(r"\d+", "#", prob[:20])
        groups.setdefault(key, []).append(prob)
    out = [{"key": k, "problems": v} for k, v in groups.items()
           if len(v) >= min_count]
    out.sort(key=lambda g: -len(g["problems"]))
    return out


def capability_finding() -> dict | None:
    """有证据才产出：archive 里 ≥2 条同主题的 manual/未通过记录。

    没证据就返回 None——**宁可候选池为空，也不要一条没有本次证据的常量**。
    为空时 `starvation_finding()` 会说话，那比一条假候选诚实。
    """
    themes = _manual_themes()
    if not themes:
        return None
    top = themes[0]
    sample = "；".join(f"「{p[:56]}」" for p in top["problems"][:4])
    slug = re.sub(r"[^A-Za-z0-9]+", "-", top["key"]).strip("-")[:24] or "theme"
    return {
        "id": f"cap-{slug}",
        "severity": "low",
        "kind": "capability",
        "title": f"把反复需要人做的事沉淀成 skill：{top['problems'][0][:40]}",
        "evidence": f"最近 7 天 archive 里有 {len(top['problems'])} 条同主题记录：{sample}",
        "measurable": "skills/<新名字>/SKILL.md 存在且带 frontmatter；"
                      "若含脚本，脚本 --help 退出码 0",
        "actionable": True,
    }


# ── 枯竭自证：把"没事可做"变成一个带原因的结论 ───────────────────
def _archive_recent(days: int = 14) -> list[dict]:
    """最近 N 天真正跑过的尝试（archive 摘要）。

    排除三类**不是"这个做法失败了"**的记录，否则会把噪音当成教训：
      - `verdict in ("error","infra")`：审计/上游没跑成，产物本身没问题
      - `needs_human` / `kind == "manual"`：这件事本来就该人做，不是做错了
    （同一套判据见 `curiosity._failure_seeds` 的注释。）
    """
    if not ARCHIVE.is_dir():
        return []
    cut = time.time() - days * 86400
    out: list[dict] = []
    for p in sorted(ARCHIVE.glob("*.jsonl")):
        if _mtime(p) < cut:
            continue
        for r in _read_jsonl(p):
            if (r.get("verdict") in ("error", "infra") or r.get("needs_human")
                    or r.get("kind") == "manual" or r.get("verdict") == "manual"):
                continue
            out.append(r)
    return out


def _similar(a: str, b: str) -> float:
    """两段中文的相似度：字符二元组 Jaccard。

    不用 difflib：它对长文本的复杂度是 O(n²)，而这里每轮要跟几十条比。
    中文没有空格，按词切分要分词器；二元组足够区分"同一件事换个说法"
    和"完全不同的两件事"，且零依赖。
    """
    def grams(s: str) -> set[str]:
        s = re.sub(r"\s+", "", s or "")
        return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}

    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _history_penalty(finding: dict, recs: list[dict]) -> tuple[float, str]:
    """这个候选以前试过几次、成了几次。返回 (降权量, 说明)。

    为什么需要：`run()` 的 ⑥ 只有一个 **6h 的标题退避**，它防的是"同一小时里
    反复试"，防不住"同一个坑每周踩一次"。实测 24h 日志里
    「好奇：这次改动没通过验证（需要 docker-resize 级权限…）」被试了 2 次、
    「skill「daily-refresh」够用吗」被连试 4 次——每次都是从头再想一遍。

    `recall_similar()` 本来能提供这个信息，但它只在 `propose()` 里注入提示词，
    **不参与候选选择**（全仓两处引用，一处在 life.py:764 的提示词组装）。

    **阈值是在真实 archive 上标定的**（17 条记录 × 6 个候选标题的相似度矩阵）：
      - 完全无关的两件事        ≤ 0.03
      - 同一件事换个说法        0.09 ~ 0.16
      - 几乎同一句话            0.52 ~ 0.66
    所以用两档：≥0.45 记 1 个失败，0.12~0.45 记 0.4 个。单一阈值 0.34 会把
    "同主题换个说法"整段漏掉——那恰好是最常见的重复。

    降权封顶 0.5：高于任何一类的基础缺口（最大 6/15=0.4），但**不永久排除**。
    永久排除等于把池子做小，那是另一个方向的错——它会退化成"再也想不起这个问题"。
    """
    title = str(finding.get("title") or "")
    weighted = 0.0
    tried = ok = 0
    for r in recs:
        prob = str(r.get("problem") or "")
        if not prob:
            continue
        sim = _similar(title, prob)
        if sim < 0.12:
            continue
        tried += 1
        if r.get("integrated"):
            ok += 1
            continue
        weighted += 1.0 if sim >= 0.45 else 0.4
    if not tried:
        return 0.0, ""
    return (min(0.5, round(0.15 * weighted, 4)),
            f"历史：同类试过 {tried} 次、落地 {ok} 次")


def _starvation_note(empty: bool) -> tuple[int, float]:
    """记一笔本轮候选池是否见底。返回 (连续见底轮数, 距上次有产出的秒数)。

    放在 `idle_rotation.json` 里而不是新开一个文件：`~/life/*.json` 是运行态，
    能少一个文件就少一个；这个文件本来就是本模块自己的状态（`record()` 已经在写）。

    **为什么要同时返回"秒数"**：`conductor` 的睡眠现在由状态转移决定
    （`_next_eligible`），两轮之间可能是 2 小时。此时按"轮数"判枯竭会失真——
    6 轮可能横跨 12 小时。所以门槛要能按**时间**判。
    """
    d = _load_rot()
    st = d.get("_starvation") or {}
    now = time.time()
    streak = (int(st.get("streak") or 0) + 1) if empty else 0
    last_ok = float(st.get("last_productive") or 0)
    if not last_ok:
        # 首次运行没有基准。用"现在"当基准，而不是 0——否则 elapsed 会是 57 年，
        # 第一轮空池就直接报枯竭。
        last_ok = now
    if not empty:
        last_ok = now
    d["_starvation"] = {"streak": streak, "last_productive": last_ok}
    try:
        _save_rot(d)
    except OSError:  # noqa: swallow（枯竭计数写不下，不该让本轮判断失败）
        pass
    return streak, now - last_ok


def starvation_finding(streak: int, elapsed: float, blocked: dict) -> dict | None:
    """候选池持续见底 → 把"枯竭"本身变成一条候选。

    这是 Hypothesis 的 `Unsatisfiable`：枯竭必须是一个**有类型、带原因**的结论，
    而不是静默返回空列表。

    实测背景（2026-11-01）：24h 里 169/189 轮日志打的是「没有新的、值得动手的问题」。
    那句话同时覆盖了两种完全不同的状态——①「查过了，真没有」②「根本没在查」。
    这条候选存在的意义是把②显式说出来。

    门槛是**两个条件取"或"**：连续 N 轮，**或**距上次有产出超过 H 小时。
    只按轮数会失真——睡眠改成由状态转移决定之后，6 轮可能横跨 12 小时，
    枯竭告警会迟到；只按时间则会漏掉"每轮都很快空手而归"的密集失败。

    **标题必须稳定**（不带轮数/时长）：`run()` 的 ⑥ 按标题前 20 字做 6h 退避，
    标题里带变化量就会每轮都变，退避永远不生效——那正是 `curiosity._failure_seeds`
    踩过的活锁（id 用时间戳 → 永远排第一）。
    """
    need = int(_cfg().get("starvation_after_rounds", 6))
    hours = float(_cfg().get("starvation_after_hours", 6))
    by_rounds = streak >= need
    by_time = elapsed >= hours * 3600
    if not (by_rounds or by_time):
        return None
    parts = [f"{k}={v['state']}（{v['why']}）"
             for k, v in blocked.items() if v.get("state") != "produced"]
    why = []
    if by_rounds:
        why.append(f"连续 {streak} 轮（门槛 {need}）")
    if by_time:
        why.append(f"距上次有产出 {elapsed / 3600:.1f}h（门槛 {hours:g}h）")
    return {
        "id": "starvation",
        "severity": "medium",
        "kind": "starvation",
        "title": "候选池见底：所有类别都产不出可行动的任务",
        "evidence": "；".join(why) + "。" + "；".join(parts)[:560],
        "measurable": "让至少 2 个类别重新产出可行动候选；"
                      "或把其中一类显式标为 deprecated 并在 config/life.json 写明理由",
        "actionable": True,
    }


def _input_fingerprint() -> str:
    """候选池全部输入的指纹。

    候选池只可能在**这些输入变化**时才变：docs、skills、archive、knowledge、
    hypotheses、life.json、rotation 记账。不变就必然还是同一批候选。

    人类 2026-11-01 的要求是「不要以时间驱动，要事件驱动——做完一个再想新的」。
    conductor 的 1800s 定时器在冻结区（`scripts/conductor.py`），改不了；
    但至少可以回答「这一轮有没有新事件」：指纹没变 = 没有新东西可看。

    注意：**不**把 `idle_rotation.json` 的 mtime 算进去——它每轮都被写
    （`_starvation_note`），算进去指纹就永远在变，等于没有指纹。
    只取它里面非 `_` 开头的键（即真正的记账）。
    """
    import hashlib
    h = hashlib.sha1()

    def feed(paths) -> None:
        for p in sorted(paths):
            try:
                st = p.stat()
            except OSError:  # noqa: swallow（指纹按存在的文件算，少一个不影响变化检测）
                continue
            h.update(f"{p.name}|{st.st_size}|{int(st.st_mtime)}".encode())

    feed((STACK / "docs").glob("*.md"))
    feed(SKILLS.glob("*/SKILL.md"))
    feed(KNOWLEDGE.glob("*.md"))
    feed(ARCHIVE.glob("*.jsonl"))
    for p in (STACK / "config" / "life.json", LIFE / "hypotheses.jsonl",
              LIFE / "hypothesis-results.jsonl"):
        if p.exists():
            h.update(f"{p.name}|{int(_mtime(p))}".encode())
    rot = {k: v for k, v in _load_rot().items() if not k.startswith("_")}
    h.update(json.dumps(rot, sort_keys=True).encode())
    return h.hexdigest()[:12]


def _next_eligible(c: dict, blocked: dict) -> float | None:
    """最近一个**状态转移**还要多少秒；None 表示没有已知的转移点。

    候选池只会在两种情况下变：
      ① 某个类别的冷却到期 —— 时间戳可算，就是这里算的东西
      ② 输入变化（docs / skills / archive / knowledge 变了，见 `_input_fingerprint`）

    ①能精确算出来，所以不必用固定间隔去"碰运气"。`conductor` 原来固定睡 1800s，
    实测 24h 里 **169/189** 轮醒来打的都是同一句「没有新的、值得动手的问题」——
    因为那一刻什么都还没到期。按这个值睡，醒来的那一刻才真的可能有事可做。

    覆盖：project（per-topic，取最早到期的）、curiosity/capability/meta 的冷却，
    以及 curiosity 种子 TTL 的解封时刻（`next_unblock_in`）。
    """
    waits: list[float] = []

    # **只算被挡住的那一类**。
    # 原来无条件遍历 active_projects()：只要有一个项目已经过冷却（可以做了），
    # 它的 wait 就是 0，`min(waits)` 于是恒为 0 → conductor 把睡眠钳到
    # MIN_WAIT=60s → 变成每分钟醒一次问「有活吗」。这是"按状态睡"的反面：
    # 状态里明明写着"现在就能做"，却被当成"60 秒后可能有事"。
    if blocked.get("project", {}).get("state") == "cooldown":
        cool_h = float(c.get("project_cooldown_hours", 24))
        for p in active_projects():
            left = cool_h * 3600 - _cool_age(f"project:{p['topic']}")
            if left > 0:
                waits.append(left)

    for kind, key, unit in (("curiosity", "curiosity_cooldown_hours", 3600),
                            ("capability", "capability_cooldown_hours", 3600),
                            ("meta", "meta_cooldown_days", 86400)):
        if blocked.get(kind, {}).get("state") == "cooldown":
            left = float(c.get(key, 0)) * unit - _cool_age(kind)
            # 同上：已经到期的不产生"等待点"。写 max(0.0, left) 会让
            # 一个刚到期还没被消费的类别把整轮睡眠压到 MIN_WAIT。
            if left > 0:
                waits.append(left)

    # 好奇种子全被挡住时，TTL 解封是唯一的转移点。不算它，就会退化成
    # "睡满 1800s 再问一遍"，而答案在几个小时内不会变。
    if blocked.get("curiosity", {}).get("state") == "exhausted":
        try:
            import curiosity as CUR
            left = CUR.next_unblock_in()
            if left is not None:
                waits.append(max(0.0, left))
        except Exception:  # noqa: BLE001  # noqa: swallow（算不出来就不提供这个点）
            pass

    return min(waits) if waits else None


# ── 汇总：这一轮该做什么 ───────────────────────────────────────
def _note_blocked(blocked: dict[str, dict], kind: str, state: str, why: str) -> None:
    blocked[kind] = {"state": state, "why": why}


def _explore_projects(c: dict, out: list[dict], blocked: dict[str, dict]) -> None:
    # 1) 项目复盘：有活跃项目且过冷却期
    cool_h = float(c.get("project_cooldown_hours", 24))
    projs = active_projects()
    if not projs:
        _note_blocked(blocked, "project", "exhausted",
             "active_projects() 返回 0：没有既声明目标、又有产出的 topic")
    else:
        for p in projs:
            a = _cool_age(f"project:{p['topic']}")
            if a < cool_h * 3600:
                continue
            out.append({
                "id": f"proj-{p['topic']}",
                "severity": "medium" if p["idle_opt"] else "low",
                "kind": "project",
                "topic": p["topic"],
                "title": f"复盘项目 {p['topic']}：还有没有更好的方案"
                         + ("（用户已开启闲置优化）" if p["idle_opt"] else ""),
                "evidence": f"已完成 {p['done']}/{p['tasks']} 个任务，"
                            f"{p['files']} 个文件，声明目标：{p['goal'] or '（未声明）'}",
                "measurable": "产出 review-*.md 且至少 1 条 idea 带可执行的 verify 命令",
                "actionable": True,
            })
            _note_blocked(blocked, "project", "produced", f"{p['topic']} 已过 {cool_h:g}h 冷却")
            break        # 一轮只复盘一个项目
        else:
            # 报"最早到期"的那个，不是"最近复盘"的那个。
            #
            # 读者（人 / conductor / `_next_eligible`）要回答的是"下一次什么
            # 时候可能有事可做"，而那个时刻由**年龄最大**的项目决定
            # （年龄最接近冷却上限 = 最先放行）。原来用 min() 取的是年龄最小的，
            # 即"最近刚复盘过"的那个——它恰恰是**最晚**才会放行的。
            soon = max(projs, key=lambda p: _cool_age(f"project:{p['topic']}"))
            a = _cool_age(f"project:{soon['topic']}")
            _note_blocked(blocked, "project", "cooldown",
                 f"{len(projs)} 个项目全在 {cool_h:g}h 冷却内；最早到期的是 "
                 f"{soon['topic']}（{a / 3600:.1f}h 前复盘，还要 "
                 f"{max(0.0, cool_h - a / 3600):.1f}h）")


def _explore_curiosity(c: dict, out: list[dict], blocked: dict[str, dict]) -> None:
    # 2) 好奇：外部新做法 / 自己没试过的
    #
    # 为什么要单列一类：explorer 的规则是"在已知问题类型里找坏了的地方"，
    # 天花板就是"我们想过的问题类型"。好奇找的是"根本没想过的事"。
    # 它的产出是知识与假设，不是改动——强制每次落地就会为了有产出编造改动。
    cur_h = float(c.get("curiosity_cooldown_hours", 12))
    ca = _cool_age("curiosity")
    if ca <= cur_h * 3600:
        _note_blocked(blocked, "curiosity", "cooldown", f"距上次好奇 {ca / 3600:.1f}h（冷却 {cur_h:g}h）")
    else:
        seed = None
        try:
            import curiosity as CUR
            rep = CUR.seed_report()
            # 只在**确实有新东西可查**时才排进候选。否则它会占着第一顺位
            # 却什么都不做，把 capability 挤掉。
            if rep["free"]:
                seed = CUR.pick_seed()
            else:
                # 这一句是本次改动的重点：以前这里什么都不说，
                # 外面只能看到「好奇没产出」。实测 6/6 种子全被永久闸门挡住。
                _note_blocked(blocked, "curiosity", "exhausted",
                     f"{rep['total']} 颗种子全部被新颖性闸门挡住"
                     f"（{', '.join(rep['blocked_ids'][:3])}…）")
        except Exception as exc:  # noqa: BLE001
            _note_blocked(blocked, "curiosity", "error", f"种子生成失败：{type(exc).__name__}")
            print(f"[warn] 好奇种子生成失败：{type(exc).__name__}")
        if seed:
            out.append({
                "id": f"cur-{seed['id']}",
                "severity": "low",
                "kind": "curiosity",
                "seed": seed["id"],
                "title": f"好奇：{seed['question']}",
                "evidence": seed.get("context") or "",
                "measurable": "产出 knowledge/*.md 一份 + hypotheses.jsonl 一条可验证假设",
                "actionable": True,
            })
            _note_blocked(blocked, "curiosity", "produced", f"种子 {seed['id']}")


def _explore_hypotheses(out: list[dict], blocked: dict[str, dict]) -> None:
    # 2.5) 验证假设：好奇提过、但还没跑过的
    #
    # 为什么单列：之前好奇只写不验，hypotheses.jsonl 躺了 5 条、tested 恒 0。
    # 假设不验证就只是散文——比不探索更糟，因为它让人以为"已经想过了"。
    # 这一步把"想"变成"测"，成本只有一条命令 + 一次判读调用。
    try:
        import hypotheses as HYP
        pend = HYP.pending(limit=1)
        if pend:
            h = pend[0]
            out.append({
                "id": f"hyp-{h['id']}",
                "severity": "low",
                "kind": "hypothesis",
                "hypo": h["id"],
                "title": f"验证假设：{(h.get('hypothesis') or '')[:60]}",
                "evidence": f"命令：{h.get('test_cmd') or '（无）'}"
                            f"｜预期：{h.get('expected') or '（无）'}",
                "measurable": "hypothesis-results.jsonl 新增一条，verdict 落在 "
                              "confirm/refute/inconclusive/no-cmd",
                "actionable": True,
            })
            _note_blocked(blocked, "hypothesis", "produced", f"待验证 {h['id']}")
        else:
            _note_blocked(blocked, "hypothesis", "empty",
                 "hypotheses.jsonl 里没有待验证的假设（好奇没提，或提了都测完了）")
    except Exception as exc:  # noqa: BLE001
        _note_blocked(blocked, "hypothesis", "error", f"读取失败：{type(exc).__name__}")
        print(f"[warn] 待验证假设读取失败：{type(exc).__name__}")


def _explore_capability(c: dict, out: list[dict], blocked: dict[str, dict]) -> None:
    # 3) 能力扩展：按权重折算成间隔
    cap_h = float(c.get("capability_cooldown_hours", 48))
    ca = _cool_age("capability")
    if ca <= cap_h * 3600:
        _note_blocked(blocked, "capability", "cooldown",
             f"距上次产出 skill {ca / 3600:.1f}h（冷却 {cap_h:g}h）")
    else:
        f = capability_finding()
        if f:
            out.append(f)
            _note_blocked(blocked, "capability", "produced", str(f.get("evidence") or "")[:100])
        else:
            _note_blocked(blocked, "capability", "no-signal",
                 "archive 最近 7 天没有 ≥2 条同主题的 manual/未通过记录，"
                 "拿不出本次证据（旧版本在这里返回一条常量占位，所以每轮都有候选）")


def _explore_meta(c: dict, out: list[dict], blocked: dict[str, dict]) -> None:
    # 3) 架构自省：有数据信号且 7 天没做过
    ca = _cool_age("meta")
    meta_days = float(c.get("meta_cooldown_days", 7))
    if ca <= meta_days * 86400:
        _note_blocked(blocked, "meta", "cooldown", f"距上次架构自省 {ca / 3600:.1f}h（冷却 {meta_days:g} 天）")
    else:
        f = meta_finding()
        if f:
            out.append(f)
            _note_blocked(blocked, "meta", "produced", str(f.get("title") or "")[:100])
        else:
            _note_blocked(blocked, "meta", "no-signal",
                 "所有 profile 近 7 天都有使用，没有可合并的证据")


def _explore_system(out: list[dict], blocked: dict[str, dict]) -> None:
    # 4) 代码体检（explorer 的 6 条规则）：**只在别的都没得做时**才跑。
    #
    # 为什么要接这一路：`explorer.py` 的规则从 2026-10-30 写好后一直**没有消费者**
    # ——没有任何 service/timer 跑它，`explore()` 也不 import 它，
    # `~/life/backlog.jsonl` 里 5 条候选躺了 48 小时零推进。
    # 这就是"想了一堆然后堆积不动"的字面形态。
    # 现在改成**当轮消费**：规则结果直接进候选（内存），不再落盘排队。
    #
    # 为什么放在最后而不是最前：跑一遍是 ~1.5s（AST 扫全仓），是其它类合计
    # （~52ms）的近 30 倍。所以它排在 `RANK["system"]=5` 的最后，不是主线。
    #
    # **但不能再"只在 out 为空时才跑"。** 原来这里是 `if not out:`，而
    # 好奇 / 能力 / 自省 几乎每轮都会产出 1-2 条——它们一旦全在 2 小时退避里，
    # `out` 就只剩这 1-2 条，非空，于是**代码体检这一路永远轮不到**。
    # 实测 2026-11-02 06:23：日志写「2 个候选都在 2h 退避内（最早 30 分钟后
    # 解封）」，而 `rule_untested` 手里有 **115 条**从没被看过的候选。
    # 一轮 6-30 分钟，为这 1.5s 省下来的代价是整条链路空转。
    #
    # 只收 `actionable`（有可执行 verify）的条目：没有判据的发现进了落地路径
    # 就是一次无法判定的改动，那比不接更糟。
    if True:
        try:
            import explorer as EX
            # `limit` 是**取数窗口**，不是"这轮要做几条"。6 → 40 的理由：
            # 6 的时候，前 6 条（永远来自 action-exec.py / agent-bridge.py
            # 的开头几个函数，因为规则是按文件名顺序扫的）试过一轮之后，
            # 2 小时退避把它们全挡住，日志就开始报「候选池见底」——
            # 而 `rule_untested` 单独跑有 115 条。退避过滤在 `life.run()` 里，
            # 这里窗口太小的话，它根本没有"下一条"可挑。
            # 代价实测：40 条约 470ms（全量 AST 扫一遍），而且只在
            # 「别的候选都没得做」时才会跑到这里。
            # 40 → 150（2026-11-02 06:22）：40 条被 2 小时退避吃完之后，
            # 日志变成「2 个候选都在 2h 退避内（最早 32 分钟后解封）」——
            # 而 `rule_untested` 实际有 115 条没被看过。窗口还是太小。
            # 代价：全量 AST 扫一遍约 0.8s，且只在「别的候选都没得做」时跑。
            hits = [it for it in EX.collect(limit=150, with_reuse=False)
                    if it.get("actionable")]
            for it in hits:
                out.append({
                    "id": it["id"],
                    "severity": "low",
                    "kind": "system",
                    "title": f"代码体检：{it['problem'][:60]}",
                    "evidence": f"规则 {it['rule']}｜{it.get('evidence') or it['problem']}",
                    "measurable": "验证命令：" + "; ".join(EX.verify_for(it)),
                    "actionable": True,
                })
            _note_blocked(blocked, "system", "produced" if hits else "exhausted",
                 f"explorer 6 条规则命中 {len(hits)} 条可落地" if hits
                 else "explorer 6 条规则没有可落地的命中（其余条目缺可执行判据）")
        except Exception as exc:  # noqa: BLE001
            _note_blocked(blocked, "system", "error", f"代码体检失败：{type(exc).__name__}")


def _score_and_sort_candidates(out: list[dict], w: dict) -> None:
    # 排序：项目（用户方向）> 好奇 > 验证假设 > 能力 > 架构自省
    #
    # 验证排在好奇后面：先有新认识，再去测它。但排在能力前面——
    # 一条已经想清楚、只差一条命令就能确认的假设，边际收益高于
    # 再开一个新能力（新能力要写代码、要审查，成本高一个量级）。
    RANK = {"project": 0, "curiosity": 1, "hypothesis": 2,
            "capability": 3, "meta": 4, "system": 5, "starvation": 9}
    # 按"配额缺口"排，而不是只看 RANK。
    #
    # 原来这里是一句 `_ = w  # 权重留给后续按比例摊平`——weights 算出来直接
    # 丢掉，config 里的 6/4/3/1/1 从来没生效过，实际只由冷却窗口决定。
    # 现在：缺口 = 目标占比 − 最近 12 次的实际占比。欠得最多的先做。
    #
    # 缺口值同时写进每条候选的 `priority`：`run()` 的 ⑥ 原来会按 severity
    # 重排一遍，把这里的顺序压掉；带上 priority 之后那边才能按同一个口径排。
    hist = _history()
    recs = _archive_recent()
    for f in out:
        base = _deficit(f["kind"], w, hist)
        pen, why = _history_penalty(f, recs)
        f["priority"] = round(base - pen, 4)
        f["penalty"] = pen
        if pen:
            f["penalty_reason"] = why
    out.sort(key=lambda f: (-f["priority"],
                            RANK.get(f["kind"], 9),
                            {"medium": 0, "low": 1}.get(f["severity"], 2)))


def _append_starvation_candidate(out: list[dict], blocked: dict[str, dict]) -> tuple[float, float]:
    # ── 枯竭自证 ──────────────────────────────────────────────
    # "没有候选"本身是一条**信息**，不是"无事发生"。持续见底（按轮数或按时长）
    # 就把它升级成一条候选，让系统去查"为什么产不出来"，而不是继续打印同一句话。
    streak, elapsed = _starvation_note(not out)
    if not out:
        f = starvation_finding(streak, elapsed, blocked)
        if f:
            f["priority"] = 0.0
            out.append(f)
    return streak, elapsed


def explore_report() -> dict:
    """本轮该做什么 + **为什么别的不做**。

    为什么要把"为什么不做"一起返回：`explore()` 只返回候选列表时，
    「没有候选」和「候选全被挡」在调用方看来都是空列表/被跳过，
    `run()` 于是只能打印「没有新的、值得动手的问题」——一句话盖住了
    ①「查过了，真没有」和 ②「根本没在查」两种完全不同的状态。

    不调模型：只做确定性选择。真正的内容生成交给各自的执行路径。
    """
    c = _cfg()
    out: list[dict] = []
    blocked: dict[str, dict] = {}

    _explore_projects(c, out, blocked)
    _explore_curiosity(c, out, blocked)
    _explore_hypotheses(out, blocked)

    w = weights()
    _explore_capability(c, out, blocked)
    _explore_meta(c, out, blocked)
    _explore_system(out, blocked)

    _score_and_sort_candidates(out, w)

    streak, elapsed = _append_starvation_candidate(out, blocked)

    return {
        "candidates": out,
        "blocked": blocked,
        "streak": streak,
        "fingerprint": _input_fingerprint(),
        "next_eligible": _next_eligible(c, blocked),
    }


def explore() -> list[dict]:
    """返回本轮候选的探索性任务（按权重与冷却排序）。

    薄包装：真正的内容在 `explore_report()` 里，那里同时给出"为什么别的没做"。
    保留这个签名是为了不打断现有调用方和 `tests/test-idle.py`。
    """
    return explore_report()["candidates"]
