"""checker —— 判定"算不算数"的公共层：选裁判、分级证据、归类裁决。

为什么要有这一层
----------------
"检查者"这件事原来散在三处，各写各的：

| 位置 | 谁在判 | 怎么选裁判 | 失败怎么归类 |
|---|---|---|---|
| `life.audit()` | 自改线 | `review_model(exclude=<模型名>)` | 一半打 `infra`、一半不打 |
| `pipeline.audit()` | topic 线 | `LLM.review(exclude_family=...)` | `classify_audit()` 三分 |
| `daily_review.judge()` | 每日复盘 | `complete_json(kind="review")`（不排除任何人） | 无 |

三处的**家族口径曾经不一样**：`providers.family()` 以前只认 `providers.json`
里显式声明的模型，其余退化成"名字切分"，而 `config/model-rank.json` 每条都带
显式 `family`。两者对同一批模型给出不同答案（实测：`gpt-oss-120b` →
`gpt-oss-120b`、`openai/gpt-oss-120b` → `openai`，而 rank 表里两个都是
`gpt-oss`），于是"跨家族盲审"可以被一个别名绕过，且没有任何断言会变红。

2026-11-02 起 `providers.family()` 也改为 **rank 表优先**，且
`policy.entries()` 读表时按归一化 group 做别名归一（`GPT OSS 120B` /
`openai/gpt-oss-120b` / `gpt-oss-120b` 全部收敛到 `gpt-oss`）。本模块的
`model_family()` 与它同口径，不再存在两套答案。

本模块把三件事收成一处：
  1. **家族的唯一解析口径**（rank 表优先）——`model_family()`
  2. **选裁判**（rank 档位 + 跨家族 + 跨厂商 + 不抢别人的额度）——`choose_auditor()`
  3. **裁决的归类**（`infra` 是"没跑成"，不是"判不过"）——`normalize()` / `classify()`

以及新加的一道闸门：agent 交接前的**方向审查**（`judge()` + `decide()`），
和最终合并前的**双裁判复核**（`judge_pair()` + `reconcile()`）。

本模块不写文件、不起进程、不读运行态。唯一的副作用是模型调用，
且只在 `judge()` / `judge_pair()` 里发生。
"""

from __future__ import annotations

import re

from agent_stack.contracts import VERDICTS, DefectCategory, DefectSeverity
from agent_stack.core import token_budget as _TB
from agent_stack.core.workspace_paths import (  # noqa: F401  re-export for callers
    is_judgment_path,
    verify_edits_own_tests,
)

from .checker_gate_prompts import (
    GATE_SYS,
    _GATE_HELP,
    _GATE_ASK,
)
from functools import wraps


def _bounded(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        from agent_stack.gateways.model.attempts import bounded
        return bounded(fn)(*args, **kwargs)
    return run

_SEVERITIES = {x.value for x in DefectSeverity}
_CATEGORIES = {x.value for x in DefectCategory}
_ROUTES = frozenset({"explorer", "executor", "planner", "assembler"})
class _ModelModule:
    """纯裁决逻辑不加载含 fcntl 的网关；模型选择时才加载依赖。"""

    def __init__(self, name: str):
        self.name = name

    def __getattr__(self, name: str):
        import importlib
        return getattr(importlib.import_module(f"agent_stack.llm.{self.name}"), name)


_policy = _ModelModule("policy")
_providers = _ModelModule("providers")

# ── 闸门档位 ─────────────────────────────────────────────────
# rank 分数来自 `config/model-rank.json`（717 条，实测 ok 状态 185 条：
# min 26 / p50 38 / p75 40 / p90 42 / max 47）。
#
# 为什么中间闸门**不取最高分**：47 分那批（nemotron / gpt-oss 顶级）是
# 执行者和规划者要用的。交接审查每轮都要跑，用掉最强的模型等于和干活的
# agent 抢额度——实测里 429 正是这套系统最常见的故障。
#
#   handoff  [40, 43]  ≈ p75~p90，够判"方向对不对"，把 44+ 留给别人
#   final    [44, ∞)   ≈ top 5%，只有"能不能合并"这一件事用它
#   life     [44, ∞)   自改线直接进主线，同 final
#
# `rounds` 是**返工预算**，不是"放行倒计时"。它的唯一作用是防止裁判反复挑刺
# （同一个产物改三遍还在挑"还能更好"），**不是**到点就让它过。
# 预算用完仍然不合格 → `blocked`：不合并、不交给下一步，转人工。
# 这一条是这套系统最容易写错的地方，写成"到点放行"等于闸门没设。
GATE_POLICY: dict[str, dict] = {
    # 2026-11-15 用户口径：**只有终审强制高 rank**。中段闸门与 life 的
    # 档位下限 40→36——池里 36-39.9 有 19 个模型/2 个额外家族被旧下限
    # 挡在门外，审查流量此前挤在同一撮 40+ 头部模型上：48h 267 次调用
    # 失败里 63% 是 502/503，全集中在 review/assembly 反复命中的高档
    # 模型，汇总者起不来 → topic 自暂停 → 抢占链上的任务跟着堆。
    # 上限 43 不动：中段审查不吃终审的 44+ 池子。
    "discovery": {"min": 36.0, "max": 43.0, "rounds": 2},
    "plan":      {"min": 36.0, "max": 43.0, "rounds": 2},
    "execute":   {"min": 36.0, "max": 43.0, "rounds": 2},
    "assembly":  {"min": 36.0, "max": 43.0, "rounds": 2},
    #: 非根 Unit 的宏观决策检查：判拆分/收尾是否合理，不是终审。
    #: 与 plan 同档；终审仍走 final。
    "macro":     {"min": 36.0, "max": 43.0, "rounds": 2},
    "final":     {"min": 44.0, "max": 100.0, "rounds": 1},
    "life":      {"min": 36.0, "max": 43.0, "rounds": 1},
}
# 闸门名只有一份真名：`contracts.ReviewGate` 的五个值 + v2 自改线的 `life`。
# 键集与它是否一致由 `tests/test-checker.py` 锁住。原来这里写的是 `"explore"`，
# 而 v3 的探索闸门叫 `ReviewGate.DISCOVERY = "discovery"`——两个名字都对不上，
# 后果是**静默落进 execute 档**（连报错都没有）：`GATE_POLICY.get(gate) or execute`，
# 40–43 恰好相同所以连档位都看不出差别，提示词却换成了"判产物对不对"。
# `explore` 仍在 `GATE_ALIAS` 里，因为 v2 的调用方还在用这个名字。
GATE_ALIAS: dict[str, str] = {"explore": "discovery"}

# 注意：这里**没有** difficulty 字段。rank 区间本身就是"难度"的表达——
# 判"方向对不对"不需要最强的模型，判"能不能进主线"需要。
# 多留一个没人读的 difficulty 字段只会让人以为它生效了（原来就有这么一个，
# 从没被读过，属于"配置说谎"）。


def canon_gate(gate: str) -> str:
    """闸门名的规范形。别名只在这一处解析，别各自 `or` 一遍。"""
    g = str(gate or "")
    return GATE_ALIAS.get(g, g)


def unknown_gate(gate: str) -> bool:
    """这个名字在登记表里吗。在 = 有档位、有专属问法；不在 = 两者都是借的。"""
    return canon_gate(gate) not in GATE_POLICY


# 恒真命令：写这些等于没验证。**不阻断**，只降级证据强度并告知裁判。
_TRIVIAL_CMD = {
    "true", ":", "exit 0", "exit 0;", "echo ok", "echo 'ok'", 'echo "ok"',
    "echo 1", "echo done", "/bin/true", "true && echo ok",
}

# 探测快照里"重试也不会好"的状态。`busy` 刻意不在里面——那是临时限速。
_DEAD_STATES = frozenset({"no_key", "gone", "unlisted", "dead"})
# "只在数东西"的命令：能证明文件在，但证明不了行为对。
# 先剥掉 `bash -c '...'` 这层壳再匹配——实测提案里大量这么写，
# 不剥的话 `bash -c "test -f a.md"` 会被判成"有可执行验证"，是假强证据。
_WEAK_ONLY = re.compile(r"^\s*(test\s+-[efd]|ls\b|stat\b|cat\b|head\b|wc\b)")
_WRAPPED = re.compile(r"^\s*(?:bash|sh|zsh)\s+-[lc]\s+(['\"])(.*)\1\s*$", re.S)


# ── 1. 家族与档位 ────────────────────────────────────────────
def _rank_rows() -> list[dict]:
    """rank 表原始条目（含 state / score / provider / family）。

    `policy.entries()` 已经做了 mtime 缓存与"可用优先"排序，直接复用，
    不再自己读一遍文件——两份读取逻辑迟早会漂移。
    """
    try:
        return list(_policy.entries())
    except Exception:  # noqa: BLE001  # 读不到就当空，调用方会降级  # noqa: swallow（检查者条目读不到按空清单降级，调用方走无检查者分支）
        return []


def model_family(model: str) -> str:
    """模型家族。**rank 表优先**，providers 兜底，最后才按名字猜。

    为什么 rank 表优先：它逐条带 `family`（717/717 都有），且
    `policy.entries()` 已在读表时按归一化 group 把别名收敛成同一个字符串。
    `providers.family()` 现在走同一套口径（rank → meta → 名字），这里保留
    一次精确查表是为了不依赖它的延迟导入，也更快。

    历史问题（已修）：providers 以前只认 `providers.json`，于是
    `openai/gpt-oss-120b` 被判成 `openai`、`gpt-oss-120b` 被判成它自己，
    同一个底座裂成三个家族，`exclude_family` 一个都排不掉。
    """
    m = str(model or "").strip()
    if not m:
        return ""
    for e in _rank_rows():
        if e.get("model") == m and e.get("family"):
            return str(e["family"])
    try:
        return _providers.family(m)
    except Exception:  # noqa: BLE001
        return m.split("/")[0] if "/" in m else m


def model_provider(model: str) -> str:
    """模型走哪家供应商（rank 表口径；查不到返回空）。"""
    m = str(model or "").strip()
    for e in _rank_rows():
        if e.get("model") == m:
            return str(e.get("provider") or "")
    return ""


def model_score(model: str) -> float:
    m = str(model or "").strip()
    for e in _rank_rows():
        if e.get("model") == m:
            return float(e.get("score") or 0)
    return 0.0


# ── 2. 选裁判 ────────────────────────────────────────────────
def _usable(rows: list[dict], lo: float) -> list[dict]:
    """排除**确定不能用**的条目，并优先 `state == "ok"`。

    `state` 是探测快照：`ok` 可用 / `busy` 当前 429 或超时 / `no_key` 平台
    没配密钥 / `gone` 已下架。实测 717 条里 no_key 323、busy 164、gone 41。

    · `no_key` / `gone` **永远排除**——选了也一定失败，白烧一次往返；
    · `busy` **降级保留**：它可能只是此刻在限速，整池都 busy 时（实测有过）
      直接判定"无候选"会让闸门停摆，比换一个次优的裁判更糟。
      A 的 `policy._dead()` 已经排掉了永久死条目，这里再排一次是防御
      （C 的代码不依赖 A 的分支是否已合并）。
    """
    alive = [r for r in rows
             if str(r.get("state") or "ok") not in _DEAD_STATES
             and float(r.get("score") or 0) >= lo]
    ok = [r for r in alive if str(r.get("state") or "ok") == "ok"]
    return ok or alive


def _order(rows: list[dict], producer_provider: str) -> list[dict]:
    """跨厂商优先，再按分数从高到低。

    跨厂商不是洁癖：同一家的模型共享限速与上游，同厂商的"另一个模型"
    在 429 时往往一起挂；而盲审要的是**独立的第二个判断**。
    """
    return sorted(
        rows,
        key=lambda r: (0 if str(r.get("provider") or "") != producer_provider else 1,
                       -float(r.get("score") or 0),
                       str(r.get("model") or "")),
    )


def _auditor_attempts(lo: float, hi: float, avoid_family: bool,
                      require_independent: bool) -> list[tuple]:
    """降级尝试序列：(lo, hi, excl_fam, cross_prov, why)。

    独立仲裁在跨家族序列前两项之后追加一条"保持档位下限"的尝试；
    显式关闭家族隔离时只有一条不排除生产者家族的尝试。
    """
    if not avoid_family:
        return [(lo, hi, False, True, "按配置不排除生产者家族")]
    attempts = [
        (lo, hi, True, True, "档位内跨家族跨厂商"),
        (lo, hi, True, False, "档位内跨家族（放弃跨厂商）"),
        (0.0, 100.0, True, True, "跨家族但不限档位（档位内全在冷却）"),
        (lo, 100.0, False, False, "只保档位下限（没有别的家族可用）"),
    ]
    if require_independent:
        # 仲裁可用更高档裁判，但不降 rank 下限，也不退回生产者/原裁判家族。
        attempts = attempts[:2] + [
            (lo, 100.0, True, True, "独立仲裁（保持档位下限）")]
    return attempts


def _auditor_degraded(*, unknown: bool, unregistered: bool,
                      cross_family: bool, why: str, baseline_why: str,
                      avoid_family: bool) -> bool:
    """降级标记：未知生产者/未登记闸门/未跨家族/偏离首选尝试/显式不隔离。"""
    return bool(unknown or unregistered or not cross_family
                or why != baseline_why or not avoid_family)


def _auditor_why(*, gate: str, unregistered: bool, unknown: bool,
                 avoid_family: bool, why: str) -> str:
    """把闸门未登记、生产者未知、未隔离三条前缀拼到本次尝试说明前。"""
    return ((("闸门 %r 未登记，按 execute 档跑；" % gate)
             if unregistered else "")
            + ("实现者模型未知，无法验证跨家族；" if unknown else "")
            + ("按配置未启用跨家族隔离；" if not avoid_family else "")
            + why)


def _auditor_candidate_summaries(rows: list[dict]) -> list[dict]:
    return [{"model": str(r.get("model") or ""),
             "provider": str(r.get("provider") or ""),
             "family": str(r.get("family") or ""),
             "score": float(r.get("score") or 0)}
            for r in rows[:3]]


def _auditor_result(top: dict, rows: list[dict], *, gate: str,
                    unregistered: bool, unknown: bool, avoid_family: bool,
                    baseline_why: str, why: str, p_fam: str,
                    p_prov: str) -> dict:
    """选中首个可用候选后组装 choose_auditor 的返回 dict。"""
    fam = str(top.get("family") or model_family(top.get("model") or ""))
    prov = str(top.get("provider") or "")
    cross_family = bool(p_fam and fam != p_fam)
    return {
        "model": str(top.get("model") or ""),
        "provider": prov,
        "family": fam,
        "score": float(top.get("score") or 0),
        "cross_family": cross_family,
        "cross_provider": bool(p_prov and prov != p_prov),
        "degraded": _auditor_degraded(
            unknown=unknown, unregistered=unregistered,
            cross_family=cross_family, why=why,
            baseline_why=baseline_why, avoid_family=avoid_family),
        "why": _auditor_why(gate=gate, unregistered=unregistered,
                            unknown=unknown, avoid_family=avoid_family,
                            why=why),
        "candidates": _auditor_candidate_summaries(rows),
    }


def _candidate_passes_score_family(r: dict, hi_: float,
                                     excluded: set,
                                     require_independent: bool) -> bool:
    """候选硬过滤：分数上限、排除家族、独立审查必须有可识别家族。"""
    family = model_family(r.get("model") or "")
    return (float(r.get("score") or 0) <= hi_
            and family not in excluded
            and (not require_independent or bool(family)))


def choose_auditor(producer_model: str = "", gate: str = "execute",
                   need_cross_family: bool = True,
                   exclude_family_extra: str = "",
                   require_independent: bool = False,
                   avoid_family: bool = True) -> dict:
    """给某道闸门挑一个裁判。**永不抛异常**，最坏返回空模型让调用方判 infra。

    返回：
        {"model", "provider", "family", "score",
         "cross_family", "cross_provider", "degraded", "why",
         "candidates": [{model, provider, family, score}, ...]}

    `exclude_family_extra`：额外排除的家族（逗号分隔）。双重盲审用它保证
    "第二个裁判不是第一个"。

    降级顺序（每一级都记在 `why` 里，事后能看出这次审查打了折）：
        ① 档位内 + 跨家族 + 跨厂商
        ② 档位内 + 跨家族（放弃跨厂商）
        ③ 跨家族 + 不限档位（档位内全在冷却）
        ④ 只保证档位下限（连跨家族都做不到——这时只能标记 degraded）
    """
    g = canon_gate(gate)
    # 独立仲裁必须排除生产者家族；反过来，显式关闭家族隔离时不能一边
    # 说“不换家族”一边又偷偷排除。这条归一放在入口，下面的分支只认一个值。
    if require_independent:
        avoid_family = True
    # 没登记的名字**照旧跑**（这一层永不抛异常是硬的），但档位是借来的：
    # 借来的档位 + 借来的问法 = 这道闸门事实上没设过。必须写进 `why`，
    # 否则一次拼错的 gate 名能安静地运行几个月。
    _unregistered = g not in GATE_POLICY
    pol = GATE_POLICY.get(g) or GATE_POLICY["execute"]
    lo, hi = float(pol["min"]), float(pol["max"])
    p_fam = model_family(producer_model) if producer_model else ""
    p_prov = model_provider(producer_model) if producer_model else ""
    # 生产者未知 ≠ 已跨家族。没有 p_fam 时 `available()` 根本没收到排除项，
    # 同一个底座完全可能被选中；这种审查必须标 degraded，不能对外写成
    # "跨家族通过"。（`model.txt` 缺失、旧 attempt、上游没回报模型都会走到这。）
    _unknown = not p_fam

    # 额外要排除的家族（逗号分隔）。双重盲审用：第二个裁判既不能是实现者的
    # 家族，也不能是第一个裁判的家族——否则等于同一个模型判了两遍，
    # 看起来"双重"，实际是"同一双眼睛"。
    _extra = str(exclude_family_extra or "").strip()
    extra_families = {x.strip() for x in _extra.split(",") if x.strip()}
    if require_independent and not p_fam:
        return {"model": "", "provider": "", "family": "", "score": 0.0,
                "cross_family": False, "cross_provider": False, "degraded": True,
                "why": "生产者未知，不能选独立仲裁者", "candidates": []}

    def _collect(lo_: float, hi_: float, excl_fam: bool,
                 cross_prov: bool) -> list[dict]:
        _ex = []
        if excl_fam and p_fam:
            _ex.append(p_fam)
        if _extra:
            _ex.append(_extra)
        try:
            rows = _policy.available(agent="checker",
                                     exclude_family=",".join(_ex),
                                     max_score=hi_,
                                     kind="review")
        except Exception:  # noqa: BLE001
            rows = _rank_rows()
        rows = _usable(rows, lo_)
        # available 抛错后的 rank 兜底也必须执行排除，不能靠上游过滤。
        excluded = extra_families | ({p_fam} if excl_fam and p_fam else set())
        rows = [r for r in rows
                if _candidate_passes_score_family(
                    r, hi_, excluded, require_independent)]
        if cross_prov and p_prov:
            rows = [r for r in rows if str(r.get("provider") or "") != p_prov] or rows
        return _order(rows, p_prov)

    # 用户明确要求“暂不换模型家族”：保留档位与跨厂商偏好，但不排除
    # 生产者家族。此时 cross_family 必然为 False，审计里要能看见。
    attempts = _auditor_attempts(lo, hi, avoid_family, require_independent)
    baseline_why = attempts[0][4]
    for lo_, hi_, excl_fam, cross_prov, why in attempts:
        rows = _collect(lo_, hi_, excl_fam, cross_prov)
        if not rows:
            continue
        return _auditor_result(
            rows[0], rows, gate=gate, unregistered=_unregistered,
            unknown=_unknown, avoid_family=avoid_family,
            baseline_why=baseline_why, why=why, p_fam=p_fam, p_prov=p_prov)

    return {"model": "", "provider": "", "family": "", "score": 0.0,
            "cross_family": False, "cross_provider": False, "degraded": True,
            "why": "没有任何可用候选", "candidates": []}


# ── 3. 证据强度 ──────────────────────────────────────────────
def _bare(cmd: str) -> str:
    """剥掉 `bash -c '...'` 这层壳。判证据强度要看真正跑了什么。"""
    m = _WRAPPED.match(str(cmd or ""))
    return m.group(2) if m else str(cmd or "")


def evidence_strength(cmds: list[str] | None) -> str:
    """`verify_commands` 到底证明了什么：`none` / `weak` / `ok`。

    实测（27 份提案）：恒真命令 0 例，但**空声明 11 例（41%）**，
    而 `run_checks([])` 直接返回 True。文档担心的 `["true"]` 从没发生，
    真正的洞是"什么都不声明，静默通过"。

    这里**不阻断**（加硬门禁只会把 41% 的提案变成误 reject），
    只把事实写进裁决，让裁判自己权衡、让人事后能统计。
    """
    cmds = [str(c).strip() for c in (cmds or []) if str(c).strip()]
    if not cmds:
        return "none"
    real = [c for c in cmds if c not in _TRIVIAL_CMD]
    if not real:
        return "weak"
    if all(_WEAK_ONLY.match(_bare(c)) for c in real):
        return "weak"
    return "ok"


def describe_evidence(cmds: list[str] | None, *,
                      changed_files=None) -> str:
    """给裁判看的一句话。空声明必须说出来——不说等于默许。"""
    cmds = [str(c).strip() for c in (cmds or []) if str(c).strip()]
    s = evidence_strength(cmds)
    if s == "none":
        return "**未声明任何验证命令**（这次改动没有任何外部证据）"
    head = "；".join(cmds[:4])
    tag = {"weak": "证据偏弱（只证明文件存在，不证明行为对）", "ok": "有可执行验证"}[s]
    text = f"{tag}：{head}"
    touched = verify_edits_own_tests(cmds, changed_files or [])
    if touched:
        text += ("；**注意：判据/测试文件被本任务修改："
                 + "、".join(touched[:4])
                 + "**（判据独立性存疑，请结合独立 holdout/复验判断）")
    return text


# ── 4. 裁决归类 ──────────────────────────────────────────────
def _normalize_defect_item(item) -> dict | None:
    """单条缺陷规整：dict 补全字段与枚举；纯字符串按 blocker 兼容。"""
    if isinstance(item, dict):
        d = dict(item)
        severity = str(d.get("severity") or "").strip().lower()
        category = str(d.get("category") or "").strip().lower()
        d["severity"] = severity if severity in _SEVERITIES else "blocker"
        d["category"] = category if category in _CATEGORIES else "correctness"
        for key in ("where", "what", "fix"):
            d[key] = str(d.get(key) or "").strip()
        d["repro"] = d.get("repro") if isinstance(d.get("repro"), dict) else {}
        return d
    if not str(item or "").strip():
        return None
    return {"where": "", "what": str(item).strip(), "fix": "",
            "severity": "blocker", "category": "correctness", "repro": {}}


def _normalize_defects(out: dict) -> None:
    """defects/issues 归一化；minor 缺陷额外生成 suggestion 并镜像双写。"""
    # 序列化 Verdict 的 issues 是结构化真源，defects 可能只是兼容日志字符串。
    source = out.get("issues") or out["defects"]
    defects = []
    for item in source:
        d = _normalize_defect_item(item)
        if d is None:
            continue
        defects.append(d)
        if d["severity"] == "minor":
            suggestion = "：".join(x for x in (d["where"], d["what"], d["fix"]) if x)
            if suggestion and suggestion not in out["suggestions"]:
                out["suggestions"].append(suggestion)
    out["defects"] = defects
    # issues 与 defects 是同一份结构化缺陷表的两个名字。LLM 按闸门 schema
    # 往往只回 defects；下游（quad_runner._review_targets / _schedule_task_rework
    # / quad_rework.target_from_verdict）读 issues。原来只在输入带 issues 时
    # 才镜像 → defects-only 裁决到了下游变成"没有缺陷"，定向返工退化成
    # 整段重跑、缺陷账本为空。无条件双写，两个名字永远一致。
    out["issues"] = defects


def _downgrade_inconsistent_pass(out: dict, verdict: str) -> None:
    """自称 pass 但带 blocker/major 或 complete=false → 降为 revise。"""
    # 两套 pass 词汇共用门槛；minor 只是建议。明确 reject 永不自动翻成 pass。
    if verdict not in ("pass", "accept"):
        return
    bad = [d for d in out["defects"] if d["severity"] in ("blocker", "major")]
    why = (f"{verdict} 但自称不完整（complete=false）"
           if out.get("complete") is False else
           f"{verdict} 但列了 {len(bad)} 条 blocker/major" if bad else "")
    if why:
        out["verdict"] = "revise"
        out["downgraded"] = why
        note = f"自相矛盾：{why}，按 revise 处理"
        if note not in out["reasons"]:
            out["reasons"] = [note] + list(out["reasons"])


def _normalize_identity(out: dict, auditor: str, producer_model: str) -> None:
    """审计者/生产者身份与跨家族标记（没有生产者名字时 cross_family=False）。"""
    if auditor:
        out["auditor_model"] = auditor
    out.setdefault("auditor_model", "")
    out["auditor_family"] = model_family(out["auditor_model"]) if out["auditor_model"] else ""
    # `producer_model` 也要写出来：`agents.checker.to_verdict` 读的就是这一格，
    # 原来这里只写 `producer_family`，于是 `Verdict.producer_model` 永远是空串——
    # 一个看着有、实际拿不到字段的契约。事后查"这次审查到底排除了谁"就查不了。
    # 参数没给时保留裁决自带的 producer_model：重归一化一遍不能把
    # 生产者身份抹掉（evidence/gate/now 都是这个口径，这里曾不一致）。
    producer_model = producer_model or str(out.get("producer_model") or "")
    out["producer_model"] = producer_model
    out["producer_family"] = model_family(producer_model) if producer_model else ""
    # 没有生产者名字时 `cross_family` 必须是 False（"没验证"），不能缺席——
    # 缺席会被下游按"默认通过"读，那正是"跨家族"变成一句空话的路。
    out["cross_family"] = bool(out["auditor_family"]
                               and out["producer_family"]
                               and out["auditor_family"] != out["producer_family"])


def _normalize_meta(out: dict, evidence: str, evidence_level: str,
                    gate: str, now: str) -> None:
    """调用方显式传入的元信息优先写入（空串不覆盖）。"""
    if evidence:
        out["evidence"] = evidence
    if evidence_level:
        out["evidence_strength"] = evidence_level
    if gate:
        out["gate"] = gate
    if now:
        out["audited_at"] = now


def _normalize_scores(out: dict) -> None:
    """route_to 合法值、confidence/evidence_coverage 夹到 [0,1]、uncertainties 截断。"""
    route = str(out.get("route_to") or "").strip().lower()
    out["route_to"] = route if route in _ROUTES else ""
    for key in ("confidence", "evidence_coverage"):
        try:
            value = float(out.get(key))
        except (TypeError, ValueError):
            value = None
        if value is not None and value != value:  # NaN 不是置信度
            value = None
        out[key] = max(0.0, min(1.0, value)) if value is not None else None
    uncertainties = out.get("uncertainties")
    out["uncertainties"] = ([str(x)[:300] for x in uncertainties[:12]]
                            if isinstance(uncertainties, list) else [])


def normalize(v: dict, *, producer_model: str = "", auditor: str = "",
              evidence: str = "", evidence_level: str = "",
              gate: str = "", now: str = "") -> dict:
    """把一份裁决补齐成**下游可以直接信**的形状。

    核心一条：**`error` 一律等于 `infra`**。
    `error` 的语义是"裁判没给出判断"（上游 429、超时、两次都不是 JSON），
    不是"判了不合格"。两者混同的后果实测过：14 次审计故障全部被记成
    "审计未通过：error"，进三振计数、进 12 小时冷却、还长出一颗
    "审计未通过"的假教训种子。`outcome.py` 里 `infra` 这个 stage 的注释
    早就写清了，只是有一半入口没接上。
    """
    out = dict(v or {})
    verdict = str(out.get("verdict") or "").strip().lower()
    # 两套词汇都要认：盲审用 pass/reject/manual，闸门用 accept/revise/abandon。
    # 只认前一套的后果实测过：闸门返回 accept，normalize 把它改成 error，
    # 于是一次"通过"变成了"没跑成"。
    if verdict not in VERDICTS:
        verdict = "error"
    out["verdict"] = verdict

    # 明确 infra 的 pass 也不能放行，不能删掉模型/调用方已有的故障标记。
    out["infra"] = bool(out.get("infra")) or verdict == "error"

    # unresolved/uncertainties 与 reasons/suggestions 同属"人读列表"：
    # 模型给字符串时原样透传，会被 to_verdict 按字符拆开
    # （"上游接口未确认" → ["上","游","接","口",…]），反馈里就成了乱码。
    for key in ("reasons", "defects", "fact_conflicts", "suggestions", "questions",
                "unresolved", "uncertainties"):
        if not isinstance(out.get(key), list):
            value = out.get(key)
            out[key] = [] if not value else [value]
        else:
            out[key] = list(out[key])

    _normalize_defects(out)
    _downgrade_inconsistent_pass(out, verdict)
    _normalize_identity(out, auditor, producer_model)
    _normalize_meta(out, evidence, evidence_level, gate, now)
    _normalize_scores(out)
    return out


# 两套裁决词汇：盲审（life/pipeline 的 audit）与交接闸门。
# 集合本身住在 `contracts.review.VERDICTS`——因为 `agents/checker.to_verdict()`
# 是 dict → `Verdict` 的**另一个**入口（走会话的终审用它，不经过 `normalize`）。
# 词汇表写两份必然分叉，而分叉的表现是"同一份裁决，直连 HTTP 判 infra、
# 会话判 reject"。这里只是沿用那个名字。
_PASS = frozenset({"pass", "accept"})
_NEGATIVE = frozenset({"reject", "revise", "abandon"})


def classify(v: dict) -> str:
    """裁决 → `pass` / `reject` / `manual` / `infra`。

    比原经典 pipeline 的三分法多一个 `manual`：`outcome.py` 里
    `manual` 是 `NOT_FAILURE`（"这事该人来"），而三分法会把它兜底成
    `reject`，于是"需要人"被当成"产物不合格"要求返工。
    `life` 的归档里有 9 条 `manual`，说明这个判定真实存在。

    闸门的 `accept/revise/abandon` 也在这里归一：`accept` → `pass`，
    `revise/abandon` → `reject`（对"能不能放行"而言它们是同一件事）。
    """
    v = normalize(v, producer_model=str((v or {}).get("producer_model") or ""))
    if v.get("infra"):
        return "infra"
    verdict = str(v.get("verdict") or "").strip().lower()
    if verdict in _PASS:
        return "pass"
    if verdict == "manual":
        return "manual"
    if verdict in ("", "error"):
        return "infra"
    return "reject"


# 2026-11-13 死字段清理：裁决 dict 经 enforce_verdict → Verdict 收缩，
# Verdict 没有的键全部被丢——GATE_SCHEMA 此前教的 score/duplicate/
# duplicate_of/valuable/recommend/questions/next_step/feedback 九个字段
# 没有任何消费者（roles/checker.md 也不记载，normalize 不读，flow 不取），
# 每次闸门评审都在为丢弃的输出付 token（全史 plan/assembly/execute/
# discovery 评审 ≈300+ 次）。保留的六键各有真实消费：verdict（classify）、
# route_to（workstream 换人）、reasons（GATE_SYS 判重指向 + review_loop
# infra 日志）、defects（返工清单）、suggestions（feedback_text）、
# complete=false（normalize 的"自称不完整却 accept"降级闸）。
# **给 schema 加字段的唯一合法理由是同时给它接上消费者**——
# test_explorer_recall [R4] 钉住这张白名单。
GATE_SCHEMA = """只输出 JSON：
{"verdict":"accept|revise|abandon",
 "route_to":"（可选）revise 时若缺陷的根因是'缺调研/缺别的工种'，指名下一棒：explorer|executor|planner|assembler，留空=原生产者返工",
 "confidence":0.0,
 "evidence_coverage":0.0,
 "uncertainties":["材料未覆盖或无法确认的点"],
 "reasons":["为什么这样判；方向与既有工作重复时，指明和哪一条重复"],
 "complete":true|false,
 "defects":[{"where":"具体位置","what":"具体问题","fix":"怎么改",
             "severity":"blocker|major|minor","category":"correctness|security|coupling|testability|scope|performance|docs|conflict|duplication|reuse",
             "target_task":"（可选）缺陷归属的 task id，材料 Task Specs 里有则填",
             "repro":{"cmd":"复现命令","steps":[],"expected":"期望","actual":"实际"}}],
 "suggestions":["能直接执行的优化建议：改哪个文件、补哪条命令、怎么验；第一条写下一回合最划算的那件事"],
 "rebuttal_rulings":[{"defect_id":"材料申辩段给的 id","ruling":"withdrawn|upheld","reason":"裁决理由"}],
 "prior_defect_status":[{"defect_id":"上一轮缺陷 id","status":"fixed|persistent|withdrawn","note":"核对依据"}]}
条件字段：材料含「生产者申辩复核」段时必须给 rebuttal_rulings 逐条裁决；
材料含「上一轮缺陷原始记录」时必须给 prior_defect_status 逐条标注
fixed/persistent/withdrawn（已修不要再列入 defects，仍在的列入 defects 并标
persistent；认为上轮缺陷不成立的标 withdrawn 并在 note 写理由）。
口径（程序会按这个核对，不是装饰）：
- `confidence` / `evidence_coverage` 取 0.0-1.0。程序阈值：常态 0.5，单家族降级审查 0.75。
  低于阈值 → 本轮 pass 被降级返工；单家族降级时**不给分数**等于不合格。
- `where` 必须是材料里真实存在的文件:行号或段落标识。材料里没有那个文件时，
  写段落标题或原文片段，**不要编造行号**。
- `complete:false` 表示材料不足以判定，程序会直接按 revise 处理。
- `severity` 只能取 blocker|major|minor，缺省按 blocker；minor 只是建议，不阻塞放行。
- `route_to` 只能取 explorer|executor|planner|assembler（scribe 已并入 assembler）。"""



#: checker 材料总预算（字符）。合同类章节优先装配，证据/报告类随后；
#: 超预算按章节截断并显式列省略清单，永不头部硬截断把队尾合同切掉。
#: 真实任务试跑里 C1 的 6 个 task 验收 + 任务书事实 + 计划在 12K 内装不下，
#: 后几个 task/verify 被二次截断导致 C1 按可见部分误判；各调用方已做
#: 结构化优先压缩（不重复 task、合法 JSON），预算略抬到 14K 避免二次腰斩。
MATERIAL_BUDGET = 14000
EVIDENCE_BUDGET = 12000

#: 装配期稳定机器标记。`_checker_contract_text` 产出的整段合同节由装配器
#: 依据其稳定子标题识别并在标题后插入该标记；排序只认标记，不再依赖调用方
#: 把外层标题写成“合同/任务书/目标”中的哪个词。
CONTRACT_SECTION_MARKER = "<!-- agent-stack:checker-contract:v1 -->"
CONTRACT_HEADING = "Checker Contract"
CONTRACT_BODY_SIGNATURES = (
    "### Task Specs",
    "### child_contract",
    "### Unit Spec",
    "### Human Directives",
    "### Governance",
    "### Sibling Contracts",
)


def _is_generated_contract(title: str, body: str) -> bool:
    """识别 `_checker_contract_text` 产出的合同节。

    优先认显式标记；兼容尚未带标记的旧生产者输出时，只认稳定子标题/固定
    外层标题，不再用“目标/复验”等宽泛关键词猜测任意调用方章节。
    """
    if CONTRACT_SECTION_MARKER in body:
        return True
    low_title = str(title or "").lower()
    if CONTRACT_HEADING.lower() in low_title:
        return True
    return any(sig in body for sig in CONTRACT_BODY_SIGNATURES)


def _mark_contract_sections(
        sections: list[tuple[str, str]]) -> list[tuple[str, str]]:
    marked: list[tuple[str, str]] = []
    for title, body in sections:
        if not _is_generated_contract(title, body):
            marked.append((title, body))
            continue
        lines = str(body).splitlines()
        insert_at = 1 if lines and lines[0].lstrip().startswith("#") else 0
        lines.insert(insert_at, CONTRACT_SECTION_MARKER)
        marked.append((title, "\n".join(lines).strip()))
    return marked


def _section_rank(title: str, body: str = "") -> int:
    return 0 if _is_generated_contract(title, body) else 1


def _split_sections(text: str) -> list[tuple[str, str]]:
    """按 ## 标题切章节；无标题前言为第一段。"""
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in str(text or "").splitlines():
        if line.startswith("## ") or line.startswith("# "):
            sections.append((line.lstrip("# ").strip(), [line]))
        else:
            sections[-1][1].append(line)
    return [(t, "\n".join(lines).strip()) for t, lines in sections
            if "\n".join(lines).strip()]


def _dedup_verbatim_evidence(text: str, ev: str, deduped: list[str]) -> str:
    """正文与 evidence 逐字重复的第一处替换为去重占位，并记录。"""
    if ev and ev in text:
        text = text.replace(ev, "（与「验证证据」节相同，已去重）", 1)
        deduped.append("evidence-duplicate")
    return text


def _drop_evidence_title_sections(sections, ev: str,
                                  deduped: list[str]) -> list:
    """标题与 evidence 章节相同的整节剔除（标题去重）。"""
    if not ev:
        return sections
    ev_titles = {t for t, _ in _split_sections(ev) if t}
    kept = []
    for title, body in sections:
        if title and title in ev_titles:
            deduped.append(title)
            continue
        kept.append((title, body))
    return kept


def _fit_sections(ordered, room: int):
    """按预算顺序装配章节：装不下的短节进省略清单，长节截断留痕。

    返回 (正文块列表, 省略标签列表, 截断标签列表)。
    """
    out: list[str] = []
    omitted: list[str] = []
    truncated: list[str] = []
    used = 0
    for _idx, (title, body) in ordered:
        label = title or "（前言）"
        if used >= room:
            omitted.append(f"{label}({len(body)}字)")
            continue
        avail = room - used
        if len(body) > avail:
            if avail < 240:
                omitted.append(f"{label}({len(body)}字)")
                continue
            marker = f"\n…[本节截断：原{len(body)}字，仅展示前部；完整值见节点文件]"
            body = body[:avail - len(marker)] + marker
            truncated.append(label)
        out.append(body)
        used += len(body) + 2
    return out, omitted, truncated


def _assembly_notes(deduped: list[str], truncated: list[str],
                    omitted: list[str]) -> str:
    """汇总去重/截断/省略说明；无任何处理时返回空串。"""
    notes = []
    if deduped:
        notes.append("已去重章节：" + "、".join(deduped[:8]))
    if truncated:
        notes.append("已截断章节：" + "、".join(truncated[:8]))
    if omitted:
        notes.append("省略章节（预算不足，未展示）：" + "、".join(omitted[:12]))
    if not notes:
        return ""
    return ("## 材料装配说明\n" + "\n".join(f"- {n}" for n in notes)
            + "\n- 省略/截断的部分仍然存在；判据不足时写进 uncertainties，"
              "不要把没看到当成没做。")


def assemble_material(material: str, *, evidence: str = "",
                      budget: int = MATERIAL_BUDGET) -> str:
    """章节预算装配：合同前置、与 evidence 去重、截断/省略留痕。

    旧实现 ``material[:12000]``：重复 evidence/diff 占满头部，排在
    队尾的 Task Specs/合同被静默切掉，checker 无法核对交付对齐。
    这里先去掉与 evidence 逐字重复的章节，再按合同优先装配；
    每节有界截断带标记，装不下的章节进省略清单（标题+原长）。
    """
    text = str(material or "")
    ev = str(evidence or "").strip()
    deduped: list[str] = []
    text = _dedup_verbatim_evidence(text, ev, deduped)
    sections = _split_sections(text)
    sections = _drop_evidence_title_sections(sections, ev, deduped)
    sections = _mark_contract_sections(sections)
    ordered = sorted(enumerate(sections),
                     key=lambda p: (_section_rank(p[1][0], p[1][1]), p[0]))
    reserve = 320  # 省略清单空间
    room = max(0, int(budget) - reserve)
    out, omitted, truncated = _fit_sections(ordered, room)
    note = _assembly_notes(deduped, truncated, omitted)
    if note:
        out.append(note)
    return "\n\n".join(out)


def _bounded_evidence(evidence: str) -> str:
    text = str(evidence or "")
    if len(text) <= EVIDENCE_BUDGET:
        return text
    marker = f"\n…[验证证据截断：原{len(text)}字，完整值见节点文件]"
    return text[:EVIDENCE_BUDGET - len(marker)] + marker


def gate_prompt(material: str, *, gate: str = "execute", goal: str = "",
                evidence: str = "", history: list[str] | None = None,
                memory: list[str] | None = None,
                arbitration: dict | None = None) -> str:
    """组装闸门材料。**材料由调用方给**，这里只负责统一问法与边界。

    两个列表不是一回事，别混：
      · `history` 是**既有工作**（整个系统做过什么）——用来判"方向是否重复"；
      · `memory`  是**同一个会话的记忆**（我跟这个人上次说到哪儿）——用来连续。
    把别人的会话记忆塞进 `memory`，等于让裁判拿别人的结论去判这个人。
    """
    ask = _GATE_ASK.get(canon_gate(gate)) or _GATE_ASK["execute"]
    parts = [f"## 你的判断对象\n{ask}"]
    if goal:
        parts.append(f"## 目标\n{goal}")
    if evidence:
        parts.append(f"## 验证证据\n{_bounded_evidence(evidence)}")
    if history:
        h = "\n".join(f"- {str(x)[:160]}" for x in history[:12])
        parts.append("## 既有工作（查重参考，不是要求你照做）：发现方向重复"
                     "就判 revise，并在 `reasons` 里指明和哪一条重复\n" + h)
    if memory:
        m = "\n".join(f"- {str(x)[:180]}" for x in memory[:10])
        parts.append("## 你上次跟**这个人**说到哪儿了（同一会话的连续记录，"
                     "接着上次判，不要重复问已经答过的问题）\n" + m)
    # 仲裁不能截掉末尾真实 verify 输出；上下文装不下应报 infra，不盲放行。
    # 非仲裁走章节预算装配：合同前置、evidence 去重、省略留痕。
    parts.append("## 材料\n" + (
        material if arbitration is not None
        else assemble_material(material, evidence=evidence)))
    if arbitration is not None:
        import json
        parts.append("## 独立仲裁：原裁决与历轮指纹\n"
                     + json.dumps(arbitration, ensure_ascii=False)
                     + "\n逐条核对原 issue 与生产者反驳/真实 verify 输出。"
                     "保持本 gate 原验收标准，不因停滞、预算或多数意见放行。"
                     "真实 blocker/major 必须 revise，不能仅降为 minor 后 accept。"
                     "撤销误报必须在 reasons 中逐条给出对应材料证据；"
                     "证据不足或原问题未解决就 revise。")
    parts.append(_GATE_HELP)
    parts.append("## 输出\n" + GATE_SCHEMA)
    return "\n\n".join(parts)


def _judge_candidates(pick: dict, tried: list[str], eligible) -> list[dict]:
    """本轮可选候选：有模型名、未尝试过、且通过独立仲裁资格过滤。"""
    return [c for c in (pick["candidates"] or [{"model": pick["model"]}])
            if str(c.get("model") or "") and str(c.get("model")) not in tried
            and eligible(str(c.get("model") or ""))]


def _judge_one_candidate(c: dict, pick: dict, llm, *, prompt: str,
                         gate: str, producer_model: str, evidence: str,
                         max_tokens: int, timeout: int,
                         require_independent: bool, eligible,
                         tried: list[str], state: dict):
    """尝试一个候选模型并按结果返回 ``(action, out)``。

    action：
      - ``"return"``：``out`` 是可直接返回的裁决（成功或独立仲裁不符）；
      - ``"break"``：终止当前候选内层循环（预算/截止，或已试满 3 个）；
      - ``"continue"``：该候选 infra 失败，继续下一个。
    ``tried`` 就地追加；``state`` 就地更新 ``last`` / ``local_stop``。
    """
    name = str(c.get("model") or "")
    v = llm.complete_json(prompt, kind="review", agent="checker",
                          model=name,
                          system=GATE_SYS, max_tokens=max_tokens,
                          timeout=timeout)
    reason = str((v.get("reasons") or [""])[0])
    if reason.startswith(("__ERROR__ ATTEMPT_BUDGET",
                          "__ERROR__ ATTEMPT_DEADLINE")):
        state["last"] = state["local_stop"] = reason
        if v.get("attempt_admitted") is True:
            tried.append(name)
        return "break", None
    tried.append(name)
    claimed = str(v.get("auditor_model") or name)
    if require_independent and (claimed != name or not eligible(claimed)):
        return "return", normalize(
            {"verdict": "error",
             "reasons": ["仲裁模型回报与独立候选不符"]},
            producer_model=producer_model, auditor=claimed, gate=gate)
    if classify(v) != "infra":
        # model=name 已钉死 HTTP 模型；不要让 JSON 自报身份覆盖运行时身份。
        out = normalize(v, producer_model=producer_model,
                        auditor=name,
                        evidence=evidence, gate=gate)
        out["auditor_provider"] = str(c.get("provider") or pick["provider"])
        out["auditor_rank"] = float(c.get("score") or pick["score"])
        out["degraded"] = pick["degraded"]
        out["pick_why"] = pick["why"]
        return "return", out
    state["last"] = reason
    # 把这次失败**按真实 provider 记进冷却**。
    # 为什么必须自己记：`complete_json(model=...)` 钉死模型时用的
    # provider 是空串，`policy.fail` 会把冷却写到 `(model, "gateway")`；
    # 而 `available()` 查的是 `(model, "custom"/"ovh"/…)`——
    # **两把钥匙不一样，冷却写进去也没人读**，于是同一个死模型被反复选中。
    # 实测（22:05）：rank 说 gemini-3.6-flash 可用，网关却回
    # `HTTP 503 No candidate model has a configured, usable provider key`，
    # 重选还是它，一次闸门白等 180 秒。
    try:
        llm.report_failure(name, str(c.get("provider") or ""),
                           state["last"])
    except Exception:  # noqa: BLE001  # 记不上冷却不影响判定  # noqa: swallow（记不上冷却不影响判定）
        pass
    if len(tried) >= 3:
        return "break", None
    return "continue", None


@_bounded
def judge(material: str, *, gate: str = "execute", producer_model: str = "",
          exclude_family_extra: str = "", require_independent: bool = False,
          avoid_family: bool = True,
          arbitration: dict | None = None,
          goal: str = "", evidence: str = "", history: list[str] | None = None,
          memory: list[str] | None = None,
          timeout: int = 150, max_tokens: int = _TB.JUDGE_TOKENS) -> dict:
    """跑一次闸门判定。**跨家族、按档位选裁判，失败即 infra。**

    `max_tokens` 默认 JUDGE_TOKENS（8192）：推理模型的 reasoning tokens
    也计入该上限，1200/4096 在真实闸门材料（约 6-10KB）下会被推理耗尽
    而返回空内容/截断 JSON。discuss/judge_pair 必须同档，不许降档覆盖。**

    只在候选里换人（最多 2 个），不做全局轮转——闸门的裁判必须是
    "档位内、跨家族"的那几个，换成别的就等于这道闸门没设。

    `exclude_family_extra`：除生产者家族外**还要排除**的家族（逗号分隔）。
    主题级终审要用它一次排掉"这一批所有生产者"的家族——只排除一个代表
    模型，等于其余家族仍可能给自己打分。
    """
    from agent_stack.runtime import shutdown as SHUTDOWN

    # **停止中不跑闸门**。一次闸门最坏要连着试 3 个候选模型、每个 150 秒，
    # 而 systemd 只给 90 秒——它注定跑不完，还会把退出时间拖满。
    # 归类仍然走 `error → infra`：没审过的东西不能当成"没问题"。
    if SHUTDOWN.requested():
        return normalize({"verdict": "error",
                          "reasons": [f"停止中，不跑闸门（{SHUTDOWN.reason()}）"]},
                         producer_model=producer_model, gate=gate)

    pick_kw = {"gate": gate, "exclude_family_extra": exclude_family_extra,
               "avoid_family": avoid_family}
    if require_independent:
        pick_kw["require_independent"] = True
    excluded = {x.strip() for x in exclude_family_extra.split(",") if x.strip()}
    producer_family = model_family(producer_model)
    if producer_family:
        excluded.add(producer_family)

    def eligible(model: str) -> bool:
        family = model_family(model)
        return bool(not require_independent or
                    (producer_family and family and family not in excluded))

    pick = choose_auditor(producer_model, **pick_kw)
    if not pick["model"]:
        return normalize({"verdict": "error", "reasons": [pick["why"]]},
                         producer_model=producer_model, gate=gate)

    from agent_stack import llm as LLM  # 有候选、未停止时才加载模型网关
    prompt = gate_prompt(material, gate=gate, goal=goal,
                         evidence=evidence, history=history, memory=memory,
                         arbitration=arbitration)
    # 失败后**重新选一次人**，不局限于第一轮的两个候选。
    # 为什么：`model-rank.json` 的 `state` 是探测快照，可能已经过期——
    # 实测（22:05）rank 说 gemini-3.6-flash 可用，网关却回
    # `HTTP 503 No candidate model has a configured, usable provider key`。
    # 而 `complete_json` 失败时会给该模型设冷却，所以**重选**就能自动换到下一个；
    # 死守第一轮的两个候选，会在明明还有 600 多个可用模型时判 infra。
    tried: list[str] = []
    state = {"last": "", "local_stop": ""}
    for _round in range(2):
        if SHUTDOWN.requested():
            break
        pick = choose_auditor(producer_model, **pick_kw)
        cands = _judge_candidates(pick, tried, eligible)
        if not cands:
            break
        for c in cands[:2]:
            if SHUTDOWN.requested():
                break
            action, out = _judge_one_candidate(
                c, pick, LLM, prompt=prompt, gate=gate,
                producer_model=producer_model, evidence=evidence,
                max_tokens=max_tokens, timeout=timeout,
                require_independent=require_independent, eligible=eligible,
                tried=tried, state=state)
            if action == "return":
                return out
            if action == "break":
                break
        if len(tried) >= 3:
            break

    if state["local_stop"]:
        return normalize({"verdict": "error",
                          "reasons": [f"闸门裁判请求未获准（实际尝试 {len(tried)} 个）："
                                      f"{state['local_stop'][:120]}"]},
                         producer_model=producer_model, gate=gate)
    return normalize({"verdict": "error",
                      "reasons": [f"闸门裁判都不可用（试过 {len(tried)} 个）："
                                  f"{state['last'][:120]}"]},
                     producer_model=producer_model, gate=gate)


def blocks(v: dict, *, on_infra: str = "block") -> bool:
    """这道闸门该不该**拦住**（不交给下一步 / 不合并）。**纯函数**。

    判据只有一条：**不是明确的通过，就拦**。
    `accept/pass` → 放行；其余（revise / reject / abandon / manual / blocked）→ 拦。

    `infra`（裁判没跑成）默认**也拦**：没审过的东西不能当成"没问题"。
    但它不是失败——调用方要按"让路、稍后重试"处理（`infra` 在 `outcome` 里是
    `NOT_FAILURE`，不计三振），不按"返工"处理。
    只有"宁可放过也不能卡住"的场景（比如事后复核、文件已经合进去了）才传
    `on_infra="pass"`。

    **不要用 `decide()` 代替它**：`decide()` 回答"下一步怎么走"，
    它返回 `blocked` 的意思是"别再自动返工了"，**不是"可以过"**。
    这两个语义混用过一次，结果判了 revise 的产物照样合并。
    """
    kind = classify(v)
    if kind == "infra":
        return str(on_infra).lower() != "pass"
    return kind != "pass"


def decide(v: dict, round_no: int = 0, gate: str = "execute") -> str:
    """裁决 → 下一步动作。**纯函数**，回合策略写在一处。

    - `accept`   → 通过。**只有"基本完全正确、没有已知缺陷"才配得上这个结论**；
    - `revise`   → 还不合格，但返工预算还在 → 带着 feedback 回去重做；
    - `blocked`  → 还不合格，且返工预算用完 → **不通过、不放行**，转人工；
    - `abandon`  → 方向错了，立刻终止（再讨论也只是多烧一轮）；
    - `infra`    → 裁判没跑成（不计失败、稍后重试）。

    `blocked` 是这里最容易被写歪的一个。返工预算（`rounds`）的唯一作用是
    **防止裁判反复挑刺**——同一个产物改三遍还在说"还能更好"，那是裁判的问题。
    但预算用完**仍按不合格处理**：它只意味着"自动返工到此为止"，
    结论仍然是"不合格"，所以**不能放行**，只能交给人类（`manual`，不计三振）。

    写成"到点放行"就等于闸门没设——这条规则宁可让一件任务停下等人，
    也不让一个已知有问题的产物进主线。
    """
    v = normalize(v, producer_model=str((v or {}).get("producer_model") or ""))
    kind = classify(v)
    if kind == "infra":
        return "infra"
    if kind == "manual":
        return "blocked"
    pol = GATE_POLICY.get(canon_gate(gate)) or GATE_POLICY["execute"]
    verdict = str((v or {}).get("verdict") or "").lower()
    if kind == "pass":
        return "accept"
    if verdict == "abandon":
        return "abandon"
    if round_no + 1 >= int(pol["rounds"]):
        return "blocked"
    return "revise"


def feedback(v: dict) -> str:
    """把裁决变成给生产者的一段**可执行**的话（下一回合的输入）。

    顺序是有讲究的：先说"下一步先做哪一件事"，再说缺陷，最后才提问。
    只给缺陷清单的话，对方容易一条条去改、反而漏掉最关键的那一步。
    """
    v = v or {}
    lines: list[str] = []
    nxt = str(v.get("next_step") or "").strip()
    if nxt:
        lines.append(f"下一回合先做这一件事：{nxt}")
    for d in (v.get("defects") or [])[:5]:
        if isinstance(d, dict):
            where = str(d.get("where") or "").strip()
            what = str(d.get("what") or "").strip()
            fix = str(d.get("fix") or "").strip()
            lines.append(f"- {where}：{what}" + (f" → {fix}" if fix else ""))
        else:
            lines.append(f"- {d}")
    for s in (v.get("suggestions") or [])[:4]:
        lines.append(f"- 建议：{s}")
    for q in (v.get("questions") or [])[:4]:
        lines.append(f"- 需要你回答：{q}")
    head = str(v.get("feedback") or "").strip()
    return "\n".join(([head] if head else []) + lines)


def discuss(material: str, *, gate: str = "execute", producer_model: str = "",
            goal: str = "", evidence: str = "", history: list[str] | None = None,
            session: str = "", log=None, respond=None, rounds: int | None = None,
            timeout: int = 150, max_tokens: int = _TB.JUDGE_TOKENS) -> dict:
    """跟**这一个对象**讨论 N 回合：判定 → 追问 → 它回答 → 复判。

    和 `judge()` 有三处具体区别：

    1. **连续**：把 `log` 里**这个 session** 的历史塞进材料。上次说过什么、
       它当时怎么答的，这一轮接着判，不重复问已经答过的。
    2. **对话**：`respond` 是调用方给的"怎么问到它"——通常是拿 `feedback()`
       重新拉起那个 agent 的会话。它答完再判一次。没有 `respond` 就只判一次
       （纯判定，和 `judge()` 等价）。
    3. **留痕**：每一回合都写进 `log`，下一轮同一个 session 能接上；
       别的 session 读不到（隔离由 `reviewlog` 保证）。

    `session` 用 `reviewlog.key(topic, role, instance)` 生成：
    探索者 #1 和 #2 是两个键，执行者 t1 和 t2 也是——**不同对象不同记忆**。

    返回最后一次裁决，额外带 `dialogue`（每回合问了什么、它怎么答的）
    和 `rounds_used`。
    """
    rounds = int(rounds if rounds is not None else
                 (GATE_POLICY.get(canon_gate(gate))
                  or GATE_POLICY["execute"])["rounds"])
    mem = log.brief(session, limit=6) if (log and session) else []
    v = judge(material, gate=gate, producer_model=producer_model, goal=goal,
              evidence=evidence, history=history, memory=mem,
              timeout=timeout, max_tokens=max_tokens)
    dialogue: list[dict] = []
    body = material

    for i in range(max(1, rounds)):
        if decide(v, i, gate) != "revise" or respond is None:
            break
        asked = feedback(v)
        try:
            answer = str(respond(asked) or "")
        except Exception as exc:  # noqa: BLE001  对方会话挂了不该让闸门崩
            answer = f"（对方没有回应：{type(exc).__name__}: {exc}）"
        dialogue.append({"round": i, "verdict": v.get("verdict"),
                         "asked": asked[:1500], "answer": answer[:1500]})
        if log and session:
            log.append(session, {"kind": "round", "round": i,
                                 "verdict": v.get("verdict"),
                                 "score": v.get("score"),
                                 "feedback": asked[:800],
                                 "answer": answer[:800],
                                 "auditor_model": v.get("auditor_model") or ""})
        # 把这一问一答并进材料再判：**不重发整份历史**，只加上这一回合。
        body = (material + "\n\n## 上一回合：我问了什么、它怎么答的\n"
                + f"问：{asked[:1200]}\n答：{answer[:1200]}")
        v = judge(body, gate=gate, producer_model=producer_model, goal=goal,
                  evidence=evidence, history=history, memory=mem,
                  timeout=timeout, max_tokens=max_tokens)

    v["dialogue"] = dialogue
    v["rounds_used"] = len(dialogue)
    # 明确告诉调用方"下一步怎么走"。`blocked` 的语义是**不通过、不放行、转人工**，
    # 不是"回合用完就让它过"——这一步写歪，整道闸门就白设了。
    act = decide(v, len(dialogue), gate)
    v["action"] = act
    v["blocked"] = act == "blocked"
    # **infra 不写记忆**：那不是"对这个人的判断"，是"这次没判成"。
    # 写进去的话，下一轮读到"上次 error"会以为它被判过，连续记录就脏了。
    if log and session and classify(v) != "infra":
        log.append(session, {"kind": "verdict", "round": len(dialogue),
                             "verdict": v.get("verdict"), "score": v.get("score"),
                             "action": act,
                             "defects": [str(d)[:200] for d in (v.get("defects") or [])][:5],
                             "feedback": feedback(v)[:800],
                             "auditor_model": v.get("auditor_model") or ""})
    return v


# ── 6. 双裁判复核（最终合并前）───────────────────────────────
def judge_pair(material: str, *, gate: str = "final", producer_model: str = "",
               exclude_family_extra: str = "",
               goal: str = "", evidence: str = "") -> dict:
    """两个**互相不同家族**的裁判各判一次，再 `reconcile()`。

    为什么最终这一道要两次：这是唯一"错了就进主线"的判定。
    一次判定的方差有多大，本仓库没有标注集可以量化，但**分歧本身就是信号**——
    两个不同家族的裁判都说 accept，比一个说 accept 可信得多；
    只要有一个说 revise，就不该合并。
    """
    _p_fam = model_family(producer_model) if producer_model else ""
    _extra = ",".join(x for x in (_p_fam, str(exclude_family_extra or "").strip()) if x)
    first = judge(material, gate=gate, producer_model=producer_model,
                  exclude_family_extra=exclude_family_extra,
                  goal=goal, evidence=evidence)
    if classify(first) == "infra":
        return first
    # 第二个裁判：排除生产者家族，也排除第一个裁判的家族。
    # **两边的排除要并起来传**：原来第二轮只把 `producer_model` 换成第一个
    # 裁判，于是生产者的家族从排除名单里掉了出去——"双盲"的第二双眼睛
    # 可以正好是生产者自己的家族，自审只是换了个位置。
    _second_excl = ",".join(x for x in
                            (str(first.get("auditor_family") or ""), _extra) if x)
    second = judge(material, gate=gate,
                   producer_model=first.get("auditor_model") or producer_model,
                   exclude_family_extra=_second_excl,
                   goal=goal, evidence=evidence)
    return reconcile(first, second)


def _reconcile_auditor_entries(a: dict, b: dict) -> list[dict]:
    return [
        {"model": a.get("auditor_model") or "", "family": a.get("auditor_family") or "",
         "verdict": a.get("verdict"), "score": a.get("score")},
        {"model": b.get("auditor_model") or "", "family": b.get("auditor_family") or "",
         "verdict": b.get("verdict"), "score": b.get("score")},
    ]


def _reconcile_infra(a: dict, b: dict, ka: str, kb: str) -> dict:
    """任一裁决为 infra：取 infra 那一份作为基底，强制 error/infra。"""
    bad = a if ka == "infra" else b
    out = dict(bad)
    out["infra"] = True
    out["verdict"] = "error"
    out["disagreement"] = ka != kb
    return out


def _reconcile_disagreement_fields(a: dict, b: dict, ka: str,
                                   kb: str) -> dict:
    """分歧时的 verdict/reasons/defects/feedback 合并字段。

    一 accept 一否决 → revise；两个都否决时，任一 abandon 取更重的 abandon，
    否则 revise。理由按双方家族前缀拼接（各取前两条）。
    """
    if "accept" in (ka, kb):
        verdict = "revise"
    else:
        verdict = ("abandon" if "abandon" in (
            str(a.get("verdict") or ""), str(b.get("verdict") or ""))
            else "revise")
    reasons = [f"[{a.get('auditor_family') or '?'}] "
               + "; ".join(str(x) for x in (a.get("reasons") or [])[:2]),
               f"[{b.get('auditor_family') or '?'}] "
               + "; ".join(str(x) for x in (b.get("reasons") or [])[:2])]
    defects = list(a.get("defects") or []) + list(b.get("defects") or [])
    feedback = "\n".join(
        x for x in (str(a.get("feedback") or ""), str(b.get("feedback") or "")) if x)
    return {"verdict": verdict, "reasons": reasons, "defects": defects,
            "feedback": feedback}


def reconcile(a: dict, b: dict) -> dict:
    """合并两份裁决。**分歧不平均、不静默取一**。

    规则（从严，但只严到"不合并"为止，不升级成失败）：
      · 任一 infra      → infra（这次没判成，不能据此合并）
      · 两个都 accept   → accept，记录双方
      · 一个 accept 一个 reject/revise → revise，标 `disagreement=True`，
        把两边的理由都留着——这是最有信息量的结果，不该被抹平
      · 两个都 abandon  → abandon
    """
    a = normalize(a, producer_model=str((a or {}).get("producer_model") or ""))
    b = normalize(b, producer_model=str((b or {}).get("producer_model") or ""))
    ka, kb = classify(a), classify(b)
    if "infra" in (ka, kb):
        return _reconcile_infra(a, b, ka, kb)

    out = dict(a)
    out["auditors"] = _reconcile_auditor_entries(a, b)
    if ka == kb:
        out["disagreement"] = False
        out["verdict"] = a.get("verdict")
        return out

    out["disagreement"] = True
    # 一 accept 一否决 → revise；两个都否决 → 取更重的那个
    out.update(_reconcile_disagreement_fields(a, b, ka, kb))
    return out


# ── 7. 重复方向预筛（确定性，不花模型）──────────────────────
def _grams(text: str) -> set[str]:
    t = str(text or "").lower()
    words = set(re.findall(r"[a-z][a-z0-9_-]{2,}", t))
    zh = re.sub(r"[^\u4e00-\u9fff]", "", t)
    return words | {zh[i:i + 2] for i in range(max(0, len(zh) - 1))}


def looks_duplicate(text: str, history: list[str], threshold: float = 0.5) -> str:
    """这条方向是不是已经在既有工作里出现过？返回最像的那条（空 = 不重复）。

    先用**确定性**的 2-gram 重合度筛一遍：能挡住"换个说法重述同一个方向"
    这种最廉价的重复，省掉一次模型调用。筛不出来再交给 `judge()`，
    它能看到完整历史。
    """
    want = _grams(text)
    if not want:
        return ""
    best, best_ratio = "", 0.0
    for h in history or []:
        have = _grams(h)
        if not have:
            continue
        ratio = len(want & have) / max(1, min(len(want), len(have)))
        if ratio > best_ratio:
            best, best_ratio = str(h), ratio
    return best if best_ratio >= threshold else ""


# ── 8. 缺陷引用可定位性 ─────────────────────────────────────
_ANCHOR_PATH = re.compile(r"^(?P<path>.+?)(?::\d+(?:[-:]\d+)?|#L\d+)$")
_FILE_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z][A-Za-z0-9]{0,9}\b")


def _anchor_path(where: str) -> str:
    """从 `where` 取文件路径；取不到（段落标题/原文片段）返回空串。"""
    text = str(where or "").strip().strip("`\"'")
    if not text:
        return ""
    text = text.split("（")[0].split("(")[0].strip()
    m = _ANCHOR_PATH.match(text)
    if m:
        return m.group("path").strip()
    if "/" in text:
        return text
    m = _FILE_REF.search(text)
    return m.group(0) if m else ""


def defect_anchors(material: str, verdict: dict) -> list[dict]:
    """缺陷的 `where` 能不能在材料里定位。返回定位不到的条目。

    为什么要有这个函数：`where` 是生产者唯一能照着改的位置，而程序此前只
    检查它**非空**（feedback_render.is_actionable），不检查它指向的地方存不存在。
    于是一条编出来的 `src/x.py:123` 会被当成"可执行缺陷"发给生产者，
    生产者去改一个不存在的地方——这轮返工白烧，缺陷账本也被污染。

    口径（能判的与不能判的必须分开写）：
      · **能判**：能取到文件路径时（`path:line` / `path`），该路径必须在
        裁判看到的文本里出现过。
      · **不能判**：行号本身是否属实，离线拿不到快照正文，判断不了就不判。
        本函数只报路径级问题，猜测不写入结果。

    `material` 传裁判看到的**全部**文本（材料 + 验证证据）：真实 diff 与
    verify 输出是单独一节送进去的，只比对材料会把"引用了证据里的文件"
    误判成伪造。

    返回 `[{"where":…, "path":…, "reason":"file_not_in_material"}]`；
    空列表表示全部可定位（或没有带路径的缺陷）。
    """
    hay = str(material or "")
    out: list[dict] = []
    for item in (verdict or {}).get("defects") or []:
        if not isinstance(item, dict):
            continue
        where = str(item.get("where") or "").strip()
        path = _anchor_path(where)
        if path and path not in hay:
            out.append({"where": where, "path": path,
                        "reason": "file_not_in_material"})
    return out


__all__ = [
    "GATE_POLICY", "GATE_ALIAS", "GATE_SYS", "GATE_SCHEMA",
    "defect_anchors",
    "canon_gate", "unknown_gate",
    "model_family", "model_provider", "model_score",
    "choose_auditor", "evidence_strength", "describe_evidence",
    "normalize", "classify", "blocks", "gate_prompt", "judge", "decide", "feedback",
    "discuss", "judge_pair", "reconcile", "looks_duplicate",
]
