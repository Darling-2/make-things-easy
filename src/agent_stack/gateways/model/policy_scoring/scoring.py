"""候选排序与软压位的打分阶段实现（从 policy.py 抽出）。

实现住在 ``scoring.py`` 而不是包 ``__init__``（与 model 包同法消环）；
``policy_scoring`` 包门面再导出全部名字，既有 import 路径不变。

职责边界
--------
`policy._order` 是唯一排序编排入口（available/acquire 都走它），本模块只放
它调用的**纯打分/重排阶段**与配套常量：可靠性、尾延迟、任务持续性、经济
路由、中档偏好、per-kind 榜单、同模型组平台范围、组邻接等。

兼容性
------
* 常量与函数仍由 ``policy.py`` 显式 re-export，测试里的
  ``P._by_reliability`` / ``P._by_latency`` / ``P._by_tier_preference`` 等
  调用与 patch 不变。
* ``entries`` 与 ``KIND_RANK_FILE`` 这两个会被测试直接替换/读取的名字，
  通过延迟访问 policy 模块解析（见 ``_policy_entries`` /
  ``_kind_rank_file``），保证 ``monkeypatch`` 与显式赋值在搬迁后仍然生效。
* 本模块只依赖 gateways 层及以下（config / usage / rank_table 等），
  不反向 import policy 的顶层名字（函数内延迟 import 除外）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack import config
import agent_stack.gateways.model.usage as usage


_POLICY_MODULE = None


def _bind_policy_module(module) -> None:
    """由 ``policy.py`` 在导入时登记自身模块对象（不反向 import）。"""
    global _POLICY_MODULE
    _POLICY_MODULE = module


def _policy():
    """延迟取 policy 模块：避免 import 期循环，且始终拿到当前模块对象。"""
    if _POLICY_MODULE is None:
        raise RuntimeError("policy module is not bound")
    return _POLICY_MODULE


def _policy_entries():
    """走 policy.entries()，让测试对 P.entries 的替换生效。"""
    return _policy().entries()


# 判稳定性最少要几个样本。低于这个数不参与重排——用 2 次调用算出来的
# 50% 成功率去降权，等于让偶然决定排序，比不判更糟。
MIN_RELI_SAMPLES = 4
# 成功率低于这个值才开始惩罚；高于它认为"正常波动"。
RELI_OK_FLOOR = 0.8
# 每差 0.1 成功率往后压几个位次。0.4 的成功率 → 压 10 个位次。
RELI_PENALTY_PER_01 = 2.5

# 一次多回合 agentic 任务大约要连续调多少次模型。
#
# 实测（2026-11-02）：一次成功的实现用了 450s 墙钟，其中模型调用约 90s、
# 按 3s/次算是 **30 次左右**，剩下 360s 是工具执行。所以"单次调用允许多慢"
# 要按这个回合数来摊，不能拍一个百分比。
#
# 反过来推：预算 1800s ÷ 30 回合 = 单次 60s。一个 p95 81s 的模型
# （`nvidia/nemotron-3-ultra-550b-a55b:free`）× 30 回合 = 40 分钟，
# 从一开始就不可能在这个预算内做完——这正是要拦的形状。
EXPECTED_ROUNDS = 30

# 任务持续性（2026-11-06，用户口径："外部长任务不该给总额度不足的模型——
# 跑到一半停机；也不能 rank 过低能力不足"）。按难度档预估"这个任务大概率
# 要连续调多少次模型"，额度撑不完的候选在排序里整体压到能撑的之后
# （**不剔除**：池子里全都不够时，跑一半仍好于不跑）。normal 直接用
# EXPECTED_ROUNDS（实测口径），light 是小修小改，heavy 留足审查循环余量。
# 预测的额度侧输入在 rateplan.headroom；这里只做策略合成。
ROUNDS_BY_DIFFICULTY = {"light": 8, "normal": EXPECTED_ROUNDS, "heavy": 50}
SUSTAIN_PEN = 50.0             # 撑不完的条目压到所有能撑的之后（低于 OVER=100）
SUSTAIN_TOK_PER_ROUND = 6000   # 一轮的保守 token 估算（输入+输出）


def _by_pool_group(rows: list[dict], cap: float | None) -> list[dict]:
    """在**这一轮真正会搜的池子**里重算"可用性优先 + 同模型相邻"。

    为什么需要：`entries()` 的可用性按 group 算，而它看到的是**整张表**——
    一个组只要有一个成员活着，整组就占住"可用"那一档。难度上限（light=40）
    会把这组里活着的成员**筛掉**，于是那个 `state=busy` 的低分成员会顶着兄弟组
    的位次排到前面。实测 2026-11-04（`model_refresh` 重建出 717 条的新表）：
    `Qwen3.8-27B` 组里 amd/groq/ovh 三条都是 ok/44 分，`custom` 一条是 busy/38 分；
    light 档把 44 分筛掉之后，`qwen-3.8-27b@custom`（当天刚探到 502）就成了候选
    第一条，而真正活着且够用的 `dots-3-note-preview@kilo`（ok/40）被压在它后面。
    "可用性优先"这条契约恰恰在最省额度的那一档上失效——一头撞 502 白烧一次调用，
    正是 2026-10-31 定这条契约要防的事。

    口径：
      · **只改位次，不剔除**——组内没有活成员就整组退到活组之后，但它仍是退路
        （busy 是"现在忙"，不是停用，见 `tests/test-policy.py` 的 [C14]）；
      · 判定继续用 `alive` 快照，与 `entries()` 完全同口径。这里要修的是"按池子
        算范围"，不是引入第二套可用性定义——两套定义一定会分叉（见 `_order`）；
      · `cap=None` 原样返回：那是全表顺序，`entries()` 已经排好，不重复判断。
    """
    if cap is None or not rows:
        return rows
    # 2026-12-26：`role_routed` 伪模型不再豁免难度上限——选模权在我方，
    # 它们根本不该进入候选（`_eligible` 直接排除）。这里只按真实能力分档。
    inpool = [r for r in rows if float(r.get("score") or 0) <= cap]
    rest = [r for r in rows if float(r.get("score") or 0) > cap]
    if not inpool:
        return rows

    def _alive(x: dict) -> bool:
        return bool(x.get("alive", True))

    buckets: dict[str, list[tuple[int, dict]]] = {}
    first_at: dict[str, int] = {}
    for i, r in enumerate(inpool):
        g = str(r.get("group") or r["model"])
        buckets.setdefault(g, []).append((i, r))
        first_at.setdefault(g, i)

    def _key(g: str) -> tuple:
        members = [m for _, m in buckets[g]]
        return (0 if any(_alive(m) for m in members) else 1,
                -max(float(m.get("score") or 0) for m in members),
                first_at[g], g)

    out: list[dict] = []
    for g in sorted(buckets, key=_key):
        # 组内：可用的在前，再按分数——与 entries() 同一条规则
        out.extend(m for _, m in sorted(
            buckets[g], key=lambda t: (0 if _alive(t[1]) else 1,
                                       -float(t[1].get("score") or 0), t[0])))
    return out + rest


def _daily_calls() -> dict[str, int]:
    """每个模型今天的调用次数（含探活——同 over_quota 口径）。"""
    try:
        return {x["model"]: int(x.get("calls") or 0)
                for x in usage.by_model(86400, include_probe=True)}
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不出 = 不判持续性）
        return {}


def _insufficient(e: dict, rounds: int, daily: dict) -> bool:
    """这个条目的剩余免费额度撑不完 rounds 轮吗。未知 = 不拦（宁多试不误杀）。

    额度侧取两层的最紧：rateplan 的声明计划（headroom，供应商级/模型级），
    rank 表里手填的 per-model rpd（与 over_quota 同源）。token 侧按每轮
    SUSTAIN_TOK_PER_ROUND 的保守估算折算。
    """
    model = str(e.get("model") or "")
    label = str(e.get("provider") or "")
    try:
        import agent_stack.gateways.model.rateplan as rateplan
        h = rateplan.headroom(model, label)
    except Exception:  # noqa: BLE001  # noqa: swallow（预测不了就当充足，冷却/闸兜底）
        h = {}
    caps: list[int] = []
    if h.get("calls") is not None:
        caps.append(int(h["calls"]))
    rank_rpd = e.get("rpd")
    if rank_rpd:
        caps.append(max(0, int(rank_rpd) - daily.get(model, 0)))
    if caps and min(caps) < rounds:
        return True
    toks = h.get("tokens")
    if toks is not None and toks < rounds * SUSTAIN_TOK_PER_ROUND:
        return True
    return False


def _sustain_penalty(rows: list[dict], rounds: int) -> list[dict]:
    """额度撑不完本任务的条目 → 压到所有能撑的之后（稳定排序，不剔除）。

    为什么是压位不是剔除（SUSTAIN_PEN=50，介于软力与 OVER=100 之间）：
    池子里全都不够时，"跑一半"仍好于"不跑"；只要有一个能撑完的，它就
    排在所有撑不完的前面——外部长任务不会再被分给半途断粮的模型。
    """
    if not rows or rounds <= 0:
        return rows
    daily = _daily_calls()
    try:
        cache: dict[tuple, bool] = {}
        scored = []
        for i, row in enumerate(rows):
            model = str(row.get("model") or "")
            label = str(row.get("provider") or row.get("prov") or "")
            ck = (model, label)
            bad = cache.get(ck)
            if bad is None:
                bad = _insufficient(row, rounds, daily)
                cache[ck] = bad
            scored.append((i + (SUSTAIN_PEN if bad else 0.0), i, row))
        if not any(p > 0 for p, _, _ in scored):
            return rows
        scored.sort(key=lambda t: (t[0], t[1]))
        return [r for _, _, r in scored]
    except Exception:  # noqa: BLE001  # noqa: swallow（持续性任何意外都不许影响选型主路径）
        return rows


def _by_economy(rows: list[dict], kind: str, difficulty: str) -> list[dict]:
    """经济路由（2026-11-07 用户口径）：**默认不上高 rank，只有必要才用**。

    必要 = 审查/终审（kind=review，裁判质量直接决定交付可信度）或 heavy
    难度。其余（code/research/ops）把候选里分数处于**前 1/3 的高 rank 档**
    整体后移 5 个位次——低/中档先上，失败沿列表自然升级到高档（只压位
    不剔除，与其余软力同一纪律）。env AGENT_STACK_ECONOMY_ROUTING=0 关闭。
    """
    # 默认**关闭**经济路由：池子里现在有 500+ 个可用模型 + 逐模型限额，
    # 再用"高 rank 后移 5 位"省额度，只会让主力任务用中档模型交差。
    # 需要省额度的环境显式设 AGENT_STACK_ECONOMY_ROUTING=1。
    if os.environ.get("AGENT_STACK_ECONOMY_ROUTING", "0") != "1":
        return rows
    # 只对真实派发的工种生效；空 kind（自检/内部调用）保持能力序，
    # 否则并发占位测试与"表头即最强"的历史语义会被无声改变。
    if kind not in ("code", "research", "ops") or difficulty == "heavy" or not rows:
        return rows
    scores = [float(r.get("score") or 0) for r in rows]
    if len(scores) < 3 or max(scores) <= 0:
        return rows
    srt = sorted(scores, reverse=True)
    cut = srt[max(0, len(srt) // 3 - 1)]
    if srt[0] <= cut:
        return rows
    scored = []
    for i, r in enumerate(rows):
        pen = 5.0 if float(r.get("score") or 0) > cut else 0.0
        scored.append((i + pen, i, r))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in scored]


#: per-kind 排行表（config/model-rank-kind.json，多榜合成见该文件 _synthesis）
# 不在 import 时冻结 config.CONFIG：__getattr__ 调用时求值，
# 显式赋值优先。内部引用经 _kind_rank_file()。
def _kind_rank_file():
    # 显式赋值优先：测试/运行时给 policy.KIND_RANK_FILE 赋值时，
    # 仍以 policy 模块字典里的覆盖为准（搬迁前 globals() 同口径）。
    try:
        override = _policy().__dict__.get("KIND_RANK_FILE")
    except Exception:  # noqa: BLE001  # noqa: swallow（policy 不可用时走默认）
        override = None
    return override if override is not None else config.CONFIG / "model-rank-kind.json"


def __getattr__(name: str):
    if name == "KIND_RANK_FILE":
        return _kind_rank_file()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

#: 中档优先的分数带（2026-11-13 用户口径："不要任何 agent 都优先高 rank，
#: 应该先优先用中档位的，必要的用高 rank"）。
#: 2026-11-15 起对执行/研究/运维/聊天/规划/审查全部生效（只有终审不压，
#: 它的候选本来就被闸门钉在 44+）；空 kind（自检/测试）保持能力序。
MID_BAND = (36.0, 46.0)


def _by_tier_preference(rows: list[dict], kind: str,
                        difficulty: str) -> list[dict]:
    """稳定重排：中档 → 高档 → 低档。只在"够用优先"的 kind 上生效。

    高档不是被剔除，而是排在中档之后：中档全部失败/被占/额度打满时，
    候选环自然升级到高档。低档放最后，避免一开始就用弱模型。

    2026-11-15 用户口径：**只有终审强制高 rank**——kind 白名单扩到
    plan/review。审查调用都带闸门档位（中段 [36,43] 全落中带、终审
    [44,100] 全落高带），带内重排是稳定无操作，裁判顺序不变；无带的
    kind=review 调用（每日复盘等）从此中档优先。空 kind（自检/测试）
    保持能力序——并发占位测试与"表头即最强"的历史语义钉在这。
    """
    if not rows or kind not in ("code", "research", "ops", "chat",
                                "plan", "review"):
        return rows
    lo, hi = MID_BAND

    def _band(r: dict) -> int:
        try:
            s = float(r.get("score") or 0.0)
        except (TypeError, ValueError):
            s = 0.0
        if lo <= s <= hi:
            return 0
        return 1 if s > hi else 2

    return [r for _, _, r in sorted(
        ((_band(r), i, r) for i, r in enumerate(rows)),
        key=lambda t: (t[0], t[1]))]


def _group_positions(rows: list[dict], pos: dict) -> dict[str, int]:
    # 组邻接（rank 的 _group_note：同模型多供应商相邻，撞墙先换另一家比
    # 降级更划算）：表里没点名的兄弟变体（ddgw/tinfoil/gpt-oss-120b 这类
    # alive 动态起伏的条目）**跟随其组的位次**，不被甩到全表尾部——否则
    # groq 撞墙时，同模型的另一家供应商要排到几十个别的模型后面。
    gpos: dict[str, int] = {}
    for r in rows:
        m = str(r.get("model") or "")
        if m in pos:
            g = str(r.get("group") or "")
            if g:
                gpos[g] = min(gpos.get(g, 10_000), pos[m])
    # 组位次的第二来源：整张排名表的 model→group 映射——mapped 主条目
    # 不在本轮候选里（被冷却/筛掉）时，同组变体仍跟随组位次，不掉全表尾。
    if len(gpos) < len(pos):
        try:
            for e in _policy_entries():
                g = str(e.get("group") or "")
                m = str(e.get("model") or "")
                if g and m in pos:
                    gpos[g] = min(gpos.get(g, 10_000), pos[m])
        except Exception:  # noqa: BLE001  # noqa: swallow（表读不到：变体落尾）
            pass
    return gpos


def _rank_keyed(rows: list[dict], pos: dict,
                gpos: dict[str, int]) -> list[tuple[int, int, dict]]:
    keyed = []
    for i, r in enumerate(rows):
        m = str(r.get("model") or "")
        if m in pos:
            k = pos[m]
        else:
            g = str(r.get("group") or "")
            k = gpos[g] if g in gpos else 10_000 + i
        keyed.append((k, i, r))
    return keyed


def _by_kind_rank(rows: list[dict], kind: str) -> list[dict]:
    """per-kind 能力排行主序（2026-11-12）：不同任务类型的调用顺序应该不同。

    来源与合成口径见 model-rank-kind.json 的 _synthesis（多份公开榜 +
    池内实测）。表内条目按声明位置排；表外条目**稳定排尾**（保持原相对
    顺序）。kind 不在表里/文件读不到 = 原行为（全局能力序），零风险。
    硬健康闸（冷却/过热/租约/配额）在本函数之前的 acquire 路径已生效，
    软压位（supply 间距/rateplan/经济路由）在其后照常叠——排行定"谁优先"，
    压位定"此刻谁让路"。
    """
    if not kind or not rows:
        return rows
    try:
        path = Path(os.environ.get("AGENT_STACK_KIND_RANK_FILE")
                    or _kind_rank_file())
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（表读不到=原行为）
        return rows
    order = (data.get("kinds") or {}).get(kind) or []
    if not order:
        return rows
    pos = {str(m): i for i, m in enumerate(order)}
    # 组邻接（rank 的 _group_note）：表里没点名的兄弟变体跟随其组的位次，
    # 不被甩到全表尾部；组位次第二来源见 _group_positions。
    gpos = _group_positions(rows, pos)
    keyed = _rank_keyed(rows, pos, gpos)
    keyed.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in keyed]


def _platform_scope_penalty(rows: list[dict]) -> list[dict]:
    """同模型组内：限速型平台前置，共享池平台沉底（2026-11-12 用户口径
    「模型优先，其次是平台」）。

    只在**同一个模型组**（rank 条目的 group——同一底座模型的多供应商
    邻接块）内部重排：NIM/AMD 这类按模型独立计数的平台，429 后换同
    平台的兄弟条目就是新的一份独立额度；Mistral 组织级这种共享池，
    换同平台模型还在同一口池子里。跨模型的全局顺序不动（能力序优先）。
    稳定：组内相对顺序、无重排需求的组都原样保留。
    """
    if not rows:
        return rows
    import agent_stack.gateways.model.rateplan as _RP
    scope_cache: dict[str, bool] = {}

    def _shared(r: dict) -> bool:
        prov = str(r.get("provider") or r.get("prov") or "")
        if prov not in scope_cache:
            scope_cache[prov] = _RP.scope_of(prov) == "shared"
        return scope_cache[prov]

    groups: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        g = str(r.get("group") or "")
        if g:
            groups.setdefault(g, []).append(i)
    out = list(rows)
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        ordered = ([i for i in idxs if not _shared(rows[i])]
                   + [i for i in idxs if _shared(rows[i])])
        if ordered != idxs:
            for slot, i in zip(idxs, ordered):
                out[slot] = rows[i]
    return out

def _by_latency(rows: list[dict], budget_ms: int) -> list[dict]:
    """把"单次调用就吃掉大半个预算"的模型往后压。

    为什么需要：`model-rank.json` 是**能力榜**，而能力强的往往也是参数最大的
    ——实测 `nvidia/nemotron-3-ultra-550b-a55b` 平均 23s/次、p95 47s/次。
    实现阶段是**多回合**任务，900s 预算在第 20 次调用就到头，结果是 rc=124
    超时、产物为空、审计判 error。看起来像"模型不行"，其实是**选型时没算总账**：
    单次延迟 × 回合数 > 预算，这个模型从一开始就不可能完成。

    只压位次、不剔除：预算内一条都不剩时，仍然按"最不慢的优先"排，系统照样
    会挑一条去试——宁可慢，也不要"没有模型可用"。**没有任何条目会因此消失**，
    这一点由 `test-policy` 的 `[延迟压位]` 断言。
    """
    if not rows:
        return rows
    try:
        lat = usage.latency(min_calls=MIN_RELI_SAMPLES)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到账本就不判延迟）
        return rows
    if not lat:
        return rows
    limit = max(1.0, budget_ms / float(EXPECTED_ROUNDS))
    scored = []
    for i, row in enumerate(rows):
        p95 = int(lat.get(str(row.get("model") or "")) or 0)
        # **一旦超预算就是"装不下"，至少压 4 个位次**，超得越多压得越多
        # （每多超 1 倍再加 8 位）。
        #
        # 为什么不封顶：封顶（第一版用 min(40, …)）会让"超一点点"和"超 90 倍"
        # 拿到同一个惩罚，于是全都超预算时顺序又退回成能力榜——最慢的那个
        # 反而先被挑中。惩罚值只是个排序键，大没有副作用；
        # 而不封顶时，"超 1 倍"永远排在"超 90 倍"前面，这才是要的性质。
        penalty = 0.0
        if p95 > limit:
            penalty = 4.0 + (p95 / limit - 1.0) * 8.0
        scored.append((i + penalty, i, row))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in scored]


def _by_reliability(rows: list[dict]) -> list[dict]:
    """按**实测成功率**给能力排序做一次微调。

    为什么需要：`model-rank.json` 是**静态能力榜**，它不知道某个模型这两天
    一直在 502/429。于是一个"纸面很强、实际打不通"的模型会一直排在表头，
    每次调用都先撞它一遍再降级——撞一次就是几秒到几十秒。
    账本（`~/.hermes/state/llm/calls.jsonl`）里有真实结果，用它把明显不稳的
    往后压，而不是从候选里删掉（删掉就少一条退路）。

    只做**相邻范围内**的微调：惩罚是"位次"，不是"分数"，
    所以能力差距很大的模型之间不会互相越过——榜还是榜，只是把瘸腿的往后挪。
    """
    if not rows:
        return rows
    try:
        reli = usage.reliability(min_calls=MIN_RELI_SAMPLES)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到账本就按原序返回）
        return rows
    if not reli:
        return rows
    scored = []
    for i, row in enumerate(rows):
        n, okr = reli.get(str(row.get("model") or ""), (0, 1.0))
        penalty = 0.0
        if n >= MIN_RELI_SAMPLES and okr < RELI_OK_FLOOR:
            penalty = (RELI_OK_FLOOR - okr) * RELI_PENALTY_PER_01 * 10
        scored.append((i + penalty, i, row))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in scored]
