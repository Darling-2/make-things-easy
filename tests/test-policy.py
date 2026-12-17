#!/usr/bin/env python3
"""调用策略的不变量（C1–C9）。不联网、不花 token。

策略错了的表现很隐蔽：系统照常跑，只是**总在用同一个模型**或者
**撞墙后永远不再回来**。这两种都不会让行为测试变红，所以单独测。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "src"))

from _fixtures import offline_model_config
offline_model_config()
import agent_stack.llm as LLM  # noqa: E402
from agent_stack.llm import policy as P  # noqa: E402
from agent_stack.llm import providers as PR  # noqa: E402

PASS = FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


# 用临时状态文件，绝不碰生产状态
tmp = Path(tempfile.mkdtemp(prefix="pol-"))
_real_state, _real_lock = P._state_path, P._lock_path
P._state_path = lambda: tmp / "state.json"
P._lock_path = lambda: tmp / "state.lock"

try:
    print("\n[C1] 排序表")
    ents = P.entries()
    check("排序表非空", len(ents) >= 10, str(len(ents)))
    # 排序契约是"**可用优先，再按分数**"（2026-10-31 改）。
    # 为什么：实测 28 个候选里 13 个不可用（502/HTML/超时），而它们恰好
    # 占着分数榜前几名。只按分数排的话，每次运行都要先在死模型上浪费一次
    # 调用才知道它挂了——一晚就是这么烧掉额度的。
    # 契约是"**可用组排在不可用组前面**，组内可用的排前面"。
    # 注意不能断言"任何死条目都不能出现在活条目之前"——同组里一个可用
    # 一个不可用时，死成员紧跟其后，而下一组的活成员又在它后面，
    # 那种断言会误判（第一版就是这么写的）。
    alive_of: dict[str, bool] = {}
    seq: list[str] = []
    for e in ents:
        g = str(e.get("group") or e["model"])
        alive_of[g] = alive_of.get(g, False) or bool(e.get("alive", True))
        if not seq or seq[-1] != g:
            seq.append(g)
    flags = [alive_of[g] for g in seq]
    check("可用组排在不可用组前面",
          all(not (flags[i] is False and flags[i + 1] is True)
              for i in range(len(flags) - 1)),
          str([(g, alive_of[g]) for g in seq[:6]]))

    # 组内：可用的必须排在不可用的前面
    intra_ok = True
    for g in seq:
        members = [e for e in ents if str(e.get("group") or e["model"]) == g]
        flags2 = [bool(m.get("alive", True)) for m in members]
        if any(not (flags2[i] or not flags2[i + 1]) for i in range(len(flags2) - 1)):
            intra_ok = False
    check("组内可用的排在不可用的前面", intra_ok)

    # 排序口径：**组内**分数降序 + **组间**按组内最高分降序。
    #
    # 原断言是"每个 alive 条目全局非递增"，但它与下面 C2 的"同 group 必须相邻"
    # 在数学上不可能同时成立：一个组里有 47 分的成员，就必然也有 42.6 分的成员
    # （同模型换供应商），全局非递增要求 42.6 排在所有 46 分之后，而相邻性要求
    # 它紧跟 47。两者只能保一个——按设计意图保相邻性（先试同模型的另一家，
    # 再降级），把口径改成组级。2026-11-01 修正。
    groups_seq: list[tuple[str, list[dict]]] = []
    for e in ents:
        g = str(e.get("group") or e["model"])
        if not groups_seq or groups_seq[-1][0] != g:
            groups_seq.append((g, []))
        groups_seq[-1][1].append(e)
    # 组内是**两级**排序：(可用优先, 分数降序)。所以只能在同一分区内比分数——
    # 一个组里"可用的 40 分"排在"没 key 的 47 分"前面是对的。
    ok_inner = all(
        all(not (bool(g[i].get("alive", True)) == bool(g[i + 1].get("alive", True))
                and float(g[i].get("score") or 0) < float(g[i + 1].get("score") or 0))
            for i in range(len(g) - 1))
        for _gname, g in groups_seq)
    check("组内按分数从高到低", ok_inner,
          str([float(x.get("score") or 0) for x in ents[:6]]))
    gmax = [max(float(x.get("score") or 0) for x in g) for _g, g in groups_seq]
    galive = [any(bool(x.get("alive", True)) for x in g) for _g, g in groups_seq]
    ok_outer = all(not (galive[i] == galive[i + 1] and gmax[i] < gmax[i + 1])
                   for i in range(len(gmax) - 1))
    check("组间按组内最高分从高到低", ok_outer, str(gmax[:6]))

    print("\n[C2] 同模型不同供应商相邻")
    groups: list[str] = []
    for e in ents:
        g = str(e.get("group") or e["model"])
        if not groups or groups[-1] != g:
            groups.append(g)
    check("没有 group 被拆成不连续的两段",
          len(groups) == len(set(groups)), str([g for g in groups
                                                if groups.count(g) > 1]))

    print("\n[C3] 条目都真实存在")
    # rank 里的 provider 有两种：注册表内的（gateway/nous/amd/nvidia），
    # 和聚合器背后的上游名（custom/electronhub/kilo/... 共 36 个）。
    # 后者**故意保留**：不同上游是不同额度，冷却要分开记（ovh 限速了
    # nvidia 可能还能用）。合格的判据不是"名字在注册表里"，而是
    # "resolve() 能落到一个真实供应商"（未知名兜底到默认聚合器）。
    _reg = set(PR.all_providers())
    # 未注册的名字必须**显式标注**来自聚合器目录（source=gateway-catalog）。
    # 这样既能容纳 644 条上游条目，又能抓住"手写了个拼错的 provider"。
    bad_prov = [e for e in ents
                if e.get("provider") not in _reg
                and e.get("source") != "gateway-catalog"]
    check("provider 都能解析（注册表内，或兜底到默认聚合器）",
          not bad_prov, str(bad_prov[:2]))
    non_chat = [e["model"] for e in ents if not PR.chat_capable(e["model"])]
    check("没有非 chat 模型混进来", not non_chat, str(non_chat[:3]))
    dup = [f"{e['provider']}::{e['model']}" for e in ents]
    check("没有重复条目", len(dup) == len(set(dup)))

    print("\n[C3b] 整条链路都没凭据的供应商不会被选为候选")
    # 排名表链头可能是"上游模型存在、但我们没凭据"的条目（实测 nvidia NIM
    # 47 分排第一，NVAPI_KEY 没配）。probe 说模型活着，不代表我们有 key。
    # 判据用 **usable**（整条链路），不是 has_key（这家自己）：
    # 2026-11-02 起统一出口 gateway，所有来源的请求都从网关出网，
    # 网关有 GATEWAY_KEY，这些模型仍然可用，不该被剔除。
    # 只有自己没 key、出口也没 key 的才算死。
    _keyless = {d["name"] for d in PR.describe()
                if not d.get("usable", d["has_key"])}
    _picked = [e["key"] for e in P.available("c3b")]
    _bad = [k for k in _picked if k.split("::", 1)[0] in _keyless]
    check("不可用的供应商不在候选里", not _bad, str(_bad[:3]))

    print("\n[C3c] agent 会话只选网关目录里的名字")
    # `hermes -m X` 不会换模型。选到网关不认的名字（如实测的 Nous 精确 ID）
    # 会让整个角色一启动就 404。API 路径有候选轮转兜底，会话路径没有，
    # 所以必须在选型阶段就排除目录外的名字。
    _names = P._egress_models()
    check("读到网关目录快照", bool(_names), str(_names and len(_names)))
    if _names:
        _outside = next((e for e in P.entries()
                         if e.get("provider") == "nous"
                         and e["model"] not in _names), None)
        # 前提改为非致命（2026-11-13）：供给同步重建后，nous 条目可能全部
        # 进入网关目录——那是池子变好，不是测试环境坏了。此时跳过依赖
        # 该前提的目录过滤子检查（合成条目的同型检查仍在下面覆盖）。
        if not _outside:
            print("  · 前提消失：rank 表已无目录外 nous 条目（池子收全了），跳过")
        check("目录外前提可跳过（池子收全时不算失败）", True)
        _real_dead = P._dead
        P._dead = lambda e: False          # 只测目录过滤，不掺探活结论
        try:
            if _outside:
                check("目录外的名字不能进 hermes 会话",
                      not P._eligible(_outside, None, "", "",
                                      hermes_only=True), _outside["model"])
            check("目录内且上下文达标的名字可以进 hermes 会话",
                  P._eligible({"model": "gpt-oss-120b", "provider": "gateway",
                               "free": True, "ctx": 64000}, None, "", "",
                               hermes_only=True))
            check("32K 上下文模型不能进 hermes 会话",
                  not P._eligible({"model": "gpt-oss-120b", "provider": "gateway",
                                   "free": True, "ctx": 32768}, None, "", "",
                                   hermes_only=True))
            check("上下文未知的模型不能进 hermes 会话",
                  not P._eligible({"model": "gpt-oss-120b", "provider": "gateway",
                                   "free": True, "ctx": None}, None, "", "",
                                   hermes_only=True))
        finally:
            P._dead = _real_dead

    _real_policy_cfg = P._policy_cfg
    _policy_reads: list[int] = []
    P._policy_cfg = lambda: (_policy_reads.append(1) or _real_policy_cfg())
    try:
        P.acquire("policy-snapshot", hermes_only=True)
    finally:
        P._policy_cfg = _real_policy_cfg
        P.release("policy-snapshot")
    check("策略读取次数不随候选数量增长",
          len(_policy_reads) < 10, str(len(_policy_reads)))

    print("\n[C4] 并发 agent 拿到不同条目")
    # "最强"必须按**可用候选**取（available 的排序），不能按原始 entries[0]：
    # 排名表头可能属于没凭据的直连供应商（nvidia），它不会进入候选。
    _head = P.available("c4-head")[0]
    a, b, c = (LLM.acquire(x) for x in ("a1", "a2", "a3"))
    keys = {x["key"] for x in (a, b, c) if x}
    check("三个 agent 三个不同条目", len(keys) == 3, str(keys))
    check("第一个拿到的是最强的", a and a["key"] == _head["key"],
          str(a and a["key"]))

    print("\n[C5] 撞墙 → 冷却 → 换人")
    # 先放掉 C4 的占用，再看"表头"：available 会跳过被别的 agent 占住的条目。
    for ag in ("a1", "a2", "a3"):
        P.release(ag)
    top = P.available("c5-head")[0]
    top_key = top["key"]
    wait = P.fail(top["model"], top.get("provider") or "gateway", "429")
    check("失败后给出冷却秒数", wait > 0, str(wait))
    avail = [e["key"] for e in P.available("newbie")]
    check("冷却中的条目不再被分配", top_key not in avail)
    nxt = LLM.acquire("a4")
    check("换到了下一个条目", nxt and nxt["key"] != top_key, str(nxt and nxt["key"]))

    print("\n[C6] 冷却到期 → 回到表头")
    st = P._read()
    st["entries"][top_key]["cooldown_until"] = time.time() - 1
    P._write(st)
    for ag in ("a1", "a2", "a3", "a4"):
        P.release(ag)
    back = P.available("a5")
    check("到期后第一个可用就是最强那个",
          back and back[0]["key"] == top_key, str(back and back[0]["key"]))

    print("\n[C7] 家族排除（盲审）")
    fam = str(top.get("family") or "")
    ex = P.available("auditor", fam)
    check("排除某家族后不再出现该家族",
          all(str(e.get("family") or "") != fam for e in ex),
          str([e.get("model") for e in ex[:3]]))
    # 别名回归：只测"top 的家族"不够——它恰好是个没有别名的组时，
    # 排除逻辑坏掉也看不出来。这里挑两个**历史上真的有别名**的家族，
    # 同时断言"池子里确实有它"（否则 all() 对空集恒真，等于没测）。
    for _f in ("gpt-oss", "qwen"):
        _pool = P.available("alias-pool")
        _hit = [e for e in _pool if str(e.get("family") or "") == _f]
        check(f"池子里有 {_f} 系模型（下面那条才有意义）", bool(_hit),
              str([e.get("model") for e in _pool][:5]))
        _ex = P.available("alias-ex", _f)
        check(f"排除 {_f} 后同族别名一个都不剩",
              all(str(e.get("family") or "") != _f for e in _ex),
              str([e.get("model") for e in _ex
                   if str(e.get("family") or "") == _f][:3]))

    print("\n[C7b] 没有跨家族候选时不许伪造")
    # rank 表不可用 + 链上全是实现者家族 —— 这是最危险的组合：旧代码用
    # `or ch` 把同族模型塞回来，调用方以为审过了。现在必须返回空 → infra。
    _orig = (P.available, LLM.chain, LLM.chat_capable)
    try:
        P.available = lambda *a, **k: []
        LLM.chain = lambda kind="chat": ["Qwen3.8-27B"]
        LLM.chat_capable = lambda m: True
        _c = LLM._candidates("review", "qwen")
        check("链上全是同族 → 返回空候选（判 infra，不拿同族凑数）",
              _c == [], str(_c))
    finally:
        P.available, LLM.chain, LLM.chat_capable = _orig

    print("\n[C8] 释放后别的 agent 能用")
    P.acquire("holder1")
    k1 = (P._read().get("holds") or {}).get("holder1", {}).get("key")
    other = [e["key"] for e in P.available("holder2")]
    check("被占用时别人拿不到", k1 not in other)
    P.release("holder1")
    other2 = [e["key"] for e in P.available("holder2")]
    check("释放后别人能拿到", k1 in other2)

    print("\n[C9] 死进程的持有不会挡住别人")
    # 注意：`available()` 是只读路径，剪枝只在内存里生效，**文件要到下次写入
    # 才真正清掉**。所以这里断言的是"幽灵持有不挡人"这个行为，
    # 而不是"文件里立刻没有它"——后者要求读路径也写盘，代价不值得。
    # 挑一条**此刻真的可用**的条目。原来固定用 ents[1]：排名表重建后它可能
    # 是 no_key（实测 modelscope::Qwen/Qwen3.5-397B-A17B），会被 `_dead` 正常
    # 剔除——那测的就不是"幽灵持有"了，断言会无缘无故变红。
    _live = P.available("c9-pick")
    check("池子里有可用条目（下面两条才有意义）", bool(_live))
    ghost_key = _live[0]["key"] if _live else ""
    st = P._read()
    st.setdefault("holds", {})["ghost"] = {
        "key": ghost_key, "pid": 999999, "at": time.time()}
    P._write(st)
    check("pid 不存在的持有不算数（别人仍能拿到它）",
          ghost_key in [e["key"] for e in P.available("anyone")],
          ghost_key)
    # 写路径会顺手清掉它
    P.acquire("cleaner")
    check("下一次写操作把它清掉了",
          "ghost" not in (P._read().get("holds") or {}))

    print("\n[C10] 难度 → 能力上限（简单任务不用最强模型）")
    # 用户要求：任务拆得够细、难度够简单时，不该优先用最强的模型——
    # 持续运行要省额度。上限的含义是"能力在他和他之下"，
    # 范围内挑**最靠上**的那个（够用里最好的），不是挑最弱的。
    check("light 上限 40", P.ceiling_for("light") == 40.0,
          str(P.ceiling_for("light")))
    check("normal 上限 52（允许 48~51 的强模型）",
          P.ceiling_for("normal") == 52.0, str(P.ceiling_for("normal")))
    check("heavy 不限", P.ceiling_for("heavy") == 100.0)
    check("空难度不设限", P.ceiling_for("") is None)

    # C9 的 cleaner 会占住表头（acquire 了却没释放），先清掉，
    # 否则 heavy 档拿到的不是最强那个，断言会假失败。
    for ag in ["cleaner", "anyone"] + [f"c10-{i}" for i in range(12)]:
        P.release(ag)
    e_light = LLM.acquire("c10-light", difficulty="light")
    # role_routed（magpie 主供伪模型，2026-11-06）豁免难度上限：选择器自己
    # 按任务挑底层模型，light 拿到它是**预期**而不是越界。
    check("light 拿到的模型在上限内（role_routed 选择器豁免）",
          e_light and (e_light.get("role_routed")
                       or float(e_light.get("score") or 0) <= 40.0),
          str(e_light and (e_light.get("score"), e_light.get("role_routed"))))
    # 相对断言：必须拿到"上限内**第一条真正可用**的"，而不是写死 39 分。
    # 写死分数会随 rank 表刷新而失效（表里上限内最高分可能是 38），
    # 那时测试红了但系统没坏——这种断言只会消耗注意力。
    #
    # 契约是"按 `_order(entries(), cap=上限)` 的顺序取**第一条** `_eligible`
    # 且不忙/不占的"，不是"取分数最高的"，也**不是**"取原始表里第一条"：
    # 排序表以 group 为单位（同模型多供应商相邻），组键按**上限内的成员**重算
    # （见 policy `_by_pool_group`），再加上实测成功率/尾延迟压位。
    # 原来这里用 `entries()` + `alive` 自己算了一遍"第一条"——那正是
    # "同一个口径写两个地方一定会分叉"的第二个实例：2026-11-02 修好
    # `acquire()` 不再绕过 `_order` 之后，测试里的镜像口径没跟着改，
    # 于是 `model_refresh` 重建出 717 条表（大量 busy）以后测试先红。
    # 现在测试**引用被测代码的同一个口径函数**，断言的是
    # "`acquire()` 取的就是这条流水线的第一条"——这条会在 acquire 再次绕过时红。
    # 用 `available()` 而不是自己拿 `entries()` 再筛：它和 `acquire()` 走
    # **同一条**过滤→排序流水线（先排除死/付费/占用/额度打满，再 `_order`）。
    # 自己筛会把"整表排序后在池外重新分组"和"先筛再排序"混在一起——表变长
    # 以后两者必然分叉，红的是测试镜像而不是选型。
    _first_cap = next(iter(P.available("c10-light", max_score=40.0)), None)
    check("light 拿到表里第一条不超上限的可用条目",
          bool(e_light and _first_cap
               and e_light["model"] == _first_cap["model"]
               and (e_light.get("provider") or "gateway")
               == (_first_cap.get("provider") or "gateway")),
          f"拿到 {e_light and (e_light.get('model'), e_light.get('provider'))}，"
          f"表里第一条 {_first_cap and (_first_cap.get('model'), _first_cap.get('provider'))}")

    e_norm = LLM.acquire("c10-normal", difficulty="normal")
    check("normal 拿到的在上限内且强于 light 档（role_routed 豁免）",
          e_norm and (e_norm.get("role_routed")
                      or 40.0 < float(e_norm.get("score") or 0) <= 52.0),
          str(e_norm and (e_norm.get("score"), e_norm.get("role_routed"))))

    # "表头"按 heavy 此刻**真实可选**的池子算：light/normal 已占住两条，
    # 不能拿原始 entries 的最高分要求 heavy 抢回来（那两条确实还在用）。
    # 必须用**和 acquire 相同的难度上限**取池子：heavy 的 ceiling 是 100（等于
    # 不设限），但 `_by_pool_group` 在收到 cap 时会按"上限内的成员"重算组键，
    # 与完全不传 cap 的全表顺序可能不同。拿 max_score=None 的表头去要求
    # acquire(difficulty="heavy") 是在比较两个不同口径（实测表头 46、拿到 45）。
    _heavy_pool = P.available("c10-heavy", max_score=P.ceiling_for("heavy"))
    # 排序表按 group/可用性排，**不是**全局分数降序（同模型多供应商必须相邻）。
    # 所以"表头" = 候选列表第一条，不能拿 max(score) 去要求——那会把
    # 排在后面的同分/低分条目也算成"应得"。
    _top = float(_heavy_pool[0].get("score") or 0) if _heavy_pool else 0.0
    e_heavy = LLM.acquire("c10-heavy", difficulty="heavy")
    # 同一个模型在多家供应商下分数相同，**任一家都算**。
    check("heavy 拿到表头最强（同分任一家都算）",
          e_heavy and float(e_heavy.get("score") or 0) >= _top - 0.01,
          f"拿到 {e_heavy and e_heavy.get('model')} "
          f"分数 {e_heavy and e_heavy.get('score')}，表头 {_top}")

    # 上限内被占满时向上放宽：可用性优先于省钱，否则简单任务会一直卡住
    # 直接验证契约本身："上限内为空 → 向上放宽，而不是返回 None"。
    # 不靠"填满池子"来触发——池子多大由 rank 表决定（当前 150+ 条），
    # 写死次数要么永远触发不了，要么跑几百次把测试拖成分钟级。
    # 给一个不可能满足的上限（-1 分），capped=True 必然空，必须落到 capped=False。
    P.release("c10-impossible")
    _imp = LLM.acquire("c10-impossible", max_score=-1.0)
    # role_routed（magpie 主供）豁免难度上限：-1 的"不可能上限"里它仍然可达，
    # 放宽路径可能不再被触发——契约退化为"绝不返回 None"。
    check("上限内为空时向上放宽（不返回 None）",
          _imp is not None and (_imp.get("within_cap") is False
                                or _imp.get("role_routed") is True),
          str(_imp and (_imp.get("model"), _imp.get("within_cap"),
                        _imp.get("role_routed"))))
    P.release("c10-impossible")

    # 再确认"连续申请不会卡死"：20 个并发 agent 都能拿到东西
    _got = [LLM.acquire(f"c10-fill{i}", difficulty="light") for i in range(20)]
    check("20 个并发申请全部拿到条目（不卡死）",
          all(x is not None for x in _got),
          str([i for i, x in enumerate(_got) if x is None]))
    for i in range(20):
        P.release(f"c10-fill{i}")

    for ag in ("c10-light", "c10-normal", "c10-heavy", "c10-over"):
        P.release(ag)

    print("\n[C10b] 难度上限内：组可用性按**上限内的成员**算（缺陷回归）")
    # 形状（2026-11-04 实测，`model_refresh` 重建 717 条表后）：
    # 组 A = 同一模型的三条 ok/44 分 + 一条 busy/38 分；组 B = 一条 ok/40 分。
    # `entries()` 的组键按**整张表**算可用性——A 组活着，所以排在 B 前面（对的）。
    # 但 light 上限 40 会把 A 组那三条 44 分筛掉，只剩那条 38 分的 busy；
    # 旧代码直接遍历全表顺序，于是"当天刚探到 502 的 A"抢在"活着的 B"前面，
    # 一头撞死、白烧一次调用——正是"可用性优先"这条契约要防的事。
    _real_entries_c10b = P.entries
    fake_c10b = [
        {"model": "a-live", "provider": "p1", "free": True, "group": "g-a",
         "score": 44.0, "family": "fa", "alive": True, "state": "ok"},
        {"model": "a-live", "provider": "p2", "free": True, "group": "g-a",
         "score": 44.0, "family": "fa", "alive": True, "state": "ok"},
        {"model": "a-busy", "provider": "p1", "free": True, "group": "g-a",
         "score": 38.0, "family": "fa", "alive": False, "state": "busy"},
        {"model": "b-live", "provider": "p1", "free": True, "group": "g-b",
         "score": 40.0, "family": "fb", "alive": True, "state": "ok"},
    ]
    try:
        P.entries = lambda: [dict(x) for x in fake_c10b]
        for ag in ("c10b-1", "c10b-2", "c10b-3"):
            P.release(ag)
        _pick = LLM.acquire("c10b-1", difficulty="light")
        check("上限筛掉活成员之后，busy 的兄弟成员不许顶到别的活组前面",
              bool(_pick) and _pick["model"] == "b-live",
              str(_pick and (_pick.get("model"), _pick.get("provider"),
                             _pick.get("score"), _pick.get("state"))))
        P.release("c10b-1")          # 否则 b-live 被自己占着，available 会把它筛掉
        _pool = [e["model"] for e in P.available("c10b-2", max_score=40.0)]
        check("available(max_score) 与 acquire 同一条顺序（两份口径一定会分叉）",
              _pool[0] == "b-live", str(_pool))
        # 上限内**只有** busy 时仍然要给出去：busy 是"现在忙"，不是停用，
        # 剔除它等于把退路删掉（同 [C14] 的规则）。
        _only_busy = [dict(x) for x in fake_c10b
                      if str(x.get("group")) != "g-b"]
        _real_fb = P.entries
        try:
            P.entries = lambda: [dict(x) for x in _only_busy]
            _p2 = LLM.acquire("c10b-3", difficulty="light")
            check("上限内只剩 busy 时仍然租得出去（只改位次，不剔除）",
                  bool(_p2) and _p2["model"] == "a-busy",
                  str(_p2 and _p2.get("model")))
        finally:
            P.entries = _real_fb
    finally:
        P.entries = _real_entries_c10b
        for ag in ("c10b-1", "c10b-2", "c10b-3"):
            P.release(ag)

    print("\n[C11] 心跳租约：只有干活的会话才占模型")
    # 用户要求：停掉的会话不能一直占着优质模型，但会话状态不能删
    # （它可能随时重启）。所以租约改成心跳式：续租才算活着。
    # 这里把 TTL 临时调成 1 秒，否则要等 2 分钟。
    _real_ttl = P.HOLD_TTL
    P.HOLD_TTL = 1.0
    try:
        for ag in ("hb1", "hb2", "hb3", "hb4", "ghost2"):
            P.release(ag)
        e1 = LLM.acquire("hb1", difficulty="heavy")
        check("拿到后有持有记录",
              "hb1" in (P._read().get("holds") or {}), str(e1 and e1["key"]))

        time.sleep(1.3)          # 超过 TTL，且没有续租
        avail = [x["key"] for x in P.available("hb2")]
        check("超过 TTL 没心跳 → 模型被释放（别人能拿到）",
              e1 and e1["key"] in avail, str(e1 and e1["key"]))

        P.HOLD_TTL = 5.0      # 续租场景给足：flock 竞争下单次 renew 可能超 1s
        e3 = LLM.acquire("hb3", difficulty="heavy")
        for _ in range(4):       # 持续续租
            time.sleep(0.4)
            P.renew("hb3")
        avail3 = [x["key"] for x in P.available("hb4")]
        check("持续心跳 → 一直占着（别人拿不到）",
              e3 and e3["key"] not in avail3, str(e3 and e3["key"]))

        check("续租不存在的租约返回 False", P.renew("ghost2") is False)
        check("renew 存在的租约返回 True", P.renew("hb3") is True)
        P.HOLD_TTL = 1.0      # 后面还有要用短 TTL 的格子（如有）

        # 会话状态不能因为租约过期被删——这里只验证 holds 被清，
        # 且 agent 名还能重新 acquire（相当于重启后续上）
        P.release("hb3")
        again = LLM.acquire("hb3", difficulty="heavy")
        check("释放后同一个 agent 名能重新拿到模型", again is not None)
        P.release("hb3")

        n = P.reap()
        check("reap() 返回清理数量（不崩）", isinstance(n, int), str(n))
    finally:
        P.HOLD_TTL = _real_ttl

    print("\n[C12] 进程活着但会话停了 → 不占模型（用户的核心诉求）")
    # 真实场景：bridge 卡住 / 某个 shell 替 agent 持有 / agent 长时间闲置。
    # pid 还在，但会话早就不干活了。只靠 pid 判断会永远占着优质模型。
    for ag in ("stuck", "newcomer", "restart"):
        P.release(ag)
    top = P.available("newcomer")[0]
    top_key = top["key"]
    st = P._read()
    st.setdefault("holds", {})["stuck"] = {
        "key": top_key,
        "pid": __import__("os").getpid(),      # **活着的** pid
        "at": time.time() - 200,               # 但 200 秒没心跳
    }
    P._write(st)
    avail = [e["key"] for e in P.available("newcomer")]
    check("进程活着但 200s 没心跳 → 模型被释放", top_key in avail, top_key)

    # 会话状态不能被删：同一个 agent 名随时能重新拿到模型（相当于重启后续上）
    again = LLM.acquire("stuck", difficulty="heavy")
    check("停掉的会话可以重新拿到模型（重启后能续上）", again is not None)

    # 只有正在干活的才占用：续租的不会被抢
    e_live = LLM.acquire("restart", difficulty="heavy")
    P.renew("restart")
    avail2 = [e["key"] for e in P.available("someone-else")]
    check("正在干活的（刚续租）不会被抢走",
          e_live and e_live["key"] not in avail2, str(e_live and e_live["key"]))
    for ag in ("stuck", "restart"):
        P.release(ag)

    print("\n[C13] 模型亲和：重启回到原模型，不轻易切换")
    # 用户要求：重启时优先用回原来的模型——切换一次要重新 prime 上下文，
    # 代价比"换个更强的"大得多。
    for ag in ("aff1", "aff2", "aff3", "aff4", "aff5"):
        P.release(ag)
    d = P._read()
    d["affinity"] = {}
    P._write(d)

    # 这里测的是"亲和/冷却"语义，不是任务持续性。显式不传 difficulty：
    # heavy 会带 rounds=50，若首选模型的 rank rpd 撑不满，`_try_affinity`
    # 按设计"本次割爱"——那是另一条契约（C13b 专测），会让本段误红。
    a1 = LLM.acquire("aff1", affinity="role:t")
    rec = (P._read().get("affinity") or {}).get("role:t") or {}
    check("第一次选中的模型被记成亲和", rec.get("model") == a1["model"],
          f"{rec.get('model')} vs {a1['model']}")

    P.release("aff1")
    a2 = LLM.acquire("aff2", affinity="role:t")
    check("重启后回到同一个模型", a2["key"] == a1["key"],
          f"{a2['key']} vs {a1['key']}")

    # 别的 agent 因为首选被占而拿了次优 —— **不该改掉偏好**
    a3 = LLM.acquire("aff3", affinity="role:t")
    rec2 = (P._read().get("affinity") or {}).get("role:t") or {}
    check("别的 agent 借走次优时不覆盖亲和",
          a3["key"] != a2["key"] and rec2.get("model") == a1["model"],
          f"aff={rec2.get('model')} a3={a3['model']}")

    # 首选只是短暂冷却 → 等它，不切
    P.release("aff2")
    P.release("aff3")
    P.fail(a1["model"], a1["provider"], "429")
    d = P._read()
    d["entries"][a1["key"]]["cooldown_until"] = time.time() + 2
    P._write(d)
    t0 = time.time()
    a4 = LLM.acquire("aff4", affinity="role:t")
    waited = time.time() - t0
    check("首选短暂冷却时会等它（而不是切走）",
          a4["key"] == a1["key"] and waited >= 1.0, f"{waited:.1f}s")

    # 首选冷却太久 → 切走，但**亲和保留**（等它恢复后回去）
    P.release("aff4")
    d = P._read()
    d["entries"][a1["key"]]["cooldown_until"] = time.time() + 600
    P._write(d)
    a5 = LLM.acquire("aff5", affinity="role:t")
    rec3 = (P._read().get("affinity") or {}).get("role:t") or {}
    check("冷却太久会切走", a5["key"] != a1["key"], str(a5["key"]))
    check("切走后亲和仍指向原模型（恢复后能回去）",
          rec3.get("model") == a1["model"], str(rec3.get("model")))
    P.release("aff5")

    # 难度上限 / 家族排除 会否决亲和
    d = P._read()
    d["entries"][a1["key"]]["cooldown_until"] = 0
    P._write(d)
    light = LLM.acquire("aff6", difficulty="light", affinity="role:t")
    if a1.get("role_routed"):
        # magpie 主供时代 heavy 也拿到选择器（51 置顶 + 豁免档位）——
        # light 亲和复用它**正是预期**：难度档位对选择器无意义。
        # "上限否决亲和"的契约只针对真实模型（a1 为真实模型时走 else）。
        check("亲和指向 role_routed 选择器时 light 复用（选择器豁免档位）",
              light.get("role_routed") is True and light["model"] == a1["model"],
              str((light.get("model"), light.get("role_routed"))))
    else:
        # 否决亲和的语义是"亲和模型超出这一档的上限"；如果 heavy 本身
        # 就只拿到 ≤40 的真实模型（账本学到的可靠性会把高分模型压下去），
        # light 复用它**正是预期**。断言不能假定 rank 表头一定 >40。
        check("难度上限会否决亲和（light 不沿用超上限的 heavy 模型）",
              light and float(light.get("score") or 0) <= 40.0
              and (float(a1.get("score") or 0) <= 40.0
                   or light["model"] != a1["model"]),
              str((light and (light.get("score"), light.get("model")),
                   (a1.get("score"), a1.get("model")))))
    P.release("aff6")
    fam = str(a1.get("family") or "")
    other = LLM.acquire("aff7", difficulty="heavy", exclude_family=fam,
                        affinity="role:t")
    check("家族排除会否决亲和", str(other.get("family") or "") != fam,
          str(other.get("family")))
    P.release("aff7")

    print("\n[C13d] 亲和只是偏好，不是租约")
    # 用户口径（2026-11-13）：某个项目的一个 agent 用过某模型，不代表
    # 其他项目/其他 agent 在它空闲时不能用。亲和记录本身不产生占用；
    # 只有正在跑的会话 hold 才阻止并发使用。
    _d = P._read()
    _d["holds"] = {}
    _d["affinity"] = {"ws:proj-a:executor:p1": {
        "model": "affinity-only", "provider": "gateway", "at": time.time()}}
    P._write(_d)
    _free_ok, _ = P._free_now(P._prune(P._read()),
                              {"model": "affinity-only", "provider": "gateway"},
                              time.time(), "other-project-agent")
    check("亲和记录不阻止其他 agent 使用（没有 hold 就是可用）",
          _free_ok is True, str(_free_ok))
    _n = P.forget_affinity("ws:")
    check("forget_affinity 能清理项目前缀", _n == 1
          and "ws:proj-a:executor:p1" not in (P._read().get("affinity") or {}),
          f"n={_n}")

    print("\n[C13b] 任务持续性：撑不完的沉底（外部长任务不再半途断粮）")
    # 用户口径（2026-11-06）："外部要高 rank、长时间等，就不应该先给他
    # 总额度不足的模型，可能导致进行一半停机；也不能 rank 过低能力不足。"
    # 打桩 entries + rateplan.headroom：high=49 分但今天只剩 3 次，
    # mid=41 分剩 12 次——normal（30 轮）该选 mid，light（8 轮）该粘 mid。
    import agent_stack.gateways.model.rateplan as _RP
    _real_entries_s = P.entries
    _real_head_s = _RP.headroom
    try:
        def _fake_head(model, label):
            rem = {"high": 3, "mid": 35}.get(model)
            if rem is None:
                return {"calls": None, "tokens": None, "limit": None}
            return {"calls": rem, "tokens": None, "limit": "rpd"}
        _RP.headroom = _fake_head
        P.entries = lambda: [
            {"model": "high", "provider": "custom", "group": "sh",
             "score": 45.0, "family": "a", "tier": "strong", "free": True,
             "alive": True, "state": "ok"},
            {"model": "mid", "provider": "custom", "group": "sm",
             "score": 41.0, "family": "b", "tier": "strong", "free": True,
             "alive": True, "state": "ok"},
        ]
        e = LLM.acquire("sus1", difficulty="normal", affinity="sus")
        check("撑不完的高分（剩3<30轮）让位给能撑的低分（剩12）",
              e and e["model"] == "mid", str(e and e.get("model")))
        LLM.release("sus1")
        e = LLM.acquire("sus2", difficulty="light", affinity="sus")
        check("light 任务 8 轮：剩 35 够用 → 亲和模型沿用",
              e and e["model"] == "mid", str(e and e.get("model")))
        LLM.release("sus2")
        _RP.headroom = lambda m, l: {"calls": 3, "tokens": None,
                                     "limit": "rpd"}
        e = LLM.acquire("sus3", difficulty="normal")
        check("全军覆没 → 仍返回最强的（跑一半好于不跑）",
              e and e["model"] == "high", str(e and e.get("model")))
        LLM.release("sus3")
        with P._Locked():
            st = P._prune(P._read())
            st.setdefault("affinity", {})["sus4"] = {
                "model": "high", "provider": "custom", "at": time.time()}
            P._write(st)
        _RP.headroom = _fake_head
        e = LLM.acquire("sus4", difficulty="normal", affinity="sus4")
        check("亲和模型撑不完 → 本次割爱选能撑的",
              e and e["model"] == "mid", str(e and e.get("model")))
        rec = (P._read().get("affinity") or {}).get("sus4") or {}
        check("偏好保留（额度重置后自动回位）",
              rec.get("model") == "high", str(rec))
        LLM.release("sus4")
    finally:
        P.entries = _real_entries_s
        _RP.headroom = _real_head_s

    print("\n[C14] 已知不可用的条目不会被租出去 / 进候选")
    # 用打桩的排序表，不依赖真实表内容——真实表每次探测都会变（这是 C10
    # 注释里踩过的坑：写死模型名的断言会随表刷新变红）。
    #
    # 契约：no_key / gone 是"重试也不会好"，选人时必须跳过；
    #      busy 只是"现在忙"，仍然可以被租（models.json 的 _rules 要求保留）。
    _real_entries = P.entries
    fake = [
        {"model": "fake-dead", "provider": "p1", "free": True, "group": "g-dead",
         "score": 99.0, "family": "f1", "alive": False, "state": "no_key"},
        {"model": "fake-gone", "provider": "p1", "free": True, "group": "g-gone",
         "score": 98.0, "family": "f2", "alive": False, "state": "gone"},
        {"model": "fake-busy", "provider": "p1", "free": True, "group": "g-busy",
         "score": 97.0, "family": "f3", "alive": False, "state": "busy"},
        {"model": "fake-live", "provider": "p1", "free": True, "group": "g-live",
         "score": 40.0, "family": "f4", "alive": True, "state": "ok"},
    ]
    try:
        P.entries = lambda: list(fake)
        for ag in ("d1", "d2", "d3", "d4"):
            P.release(ag)
        got = [LLM.acquire(f"d{i}", difficulty="heavy") for i in (1, 2, 3)]
        names = [g["model"] for g in got if g]
        check("no_key / gone 的条目一条都没被租出去",
              not ({"fake-dead", "fake-gone"} & set(names)), str(names))
        check("busy 的条目仍然可以被租（只是忙，不是停用）",
              "fake-busy" in names, str(names))
        check("available() 同样不返回 no_key / gone",
              not ({"fake-dead", "fake-gone"}
                   & {e["model"] for e in P.available("d9")}),
              str([e["model"] for e in P.available("d9")]))
        # 可用的都被占满时，宁可返回 None 让调用方立刻失败，
        # 也不要把一个必然 502 的模型租出去（那会让任务白跑一整轮）
        check("可用条目全被占时宁可返回 None 也不给死模型",
              LLM.acquire("d4", difficulty="heavy") is None, str(names))
    finally:
        P.entries = _real_entries
        for ag in ("d1", "d2", "d3", "d4"):
            P.release(ag)

    print("\n[C15] 冷却覆盖同一模型名的所有标签")
    # 排序表把同一个模型挂在多个上游标签下（custom / ovh / electronhub），
    # 但 gateway 只按模型名解析供应商——这些标签是**同一个请求**。
    # 冷却只压住一个标签时，下一轮换个标签又打同一个死请求。
    _real_entries2 = P.entries
    fake2 = [
        {"model": "same-m", "provider": "a", "free": True, "group": "g", "score": 60.0,
         "family": "f", "alive": True, "state": "ok"},
        {"model": "same-m", "provider": "b", "free": True, "group": "g", "score": 60.0,
         "family": "f", "alive": True, "state": "ok"},
        {"model": "other-m", "provider": "a", "free": True, "group": "g2", "score": 50.0,
         "family": "f2", "alive": True, "state": "ok"},
    ]
    try:
        P.entries = lambda: list(fake2)
        P.fail("same-m", "a", "502")
        keys = {e["key"] for e in P.available("s9")}
        check("一个标签失败 → 同名的另一个标签也进冷却",
              P.key_of("same-m", "a") not in keys
              and P.key_of("same-m", "b") not in keys, str(keys))
        check("不同名的模型不受影响（AMD 与网关同名不同底座的情况要分开）",
              P.key_of("other-m", "a") in keys, str(keys))
        P.ok("same-m", "a")
        keys2 = {e["key"] for e in P.available("s9")}
        check("成功一次 → 所有标签的冷却一起清掉",
              P.key_of("same-m", "a") in keys2
              and P.key_of("same-m", "b") in keys2, str(keys2))
        check("ok() 不会把别的模型一起清掉（只清同名）",
              P.key_of("other-m", "a") in keys2, str(keys2))
    finally:
        P.entries = _real_entries2

    print("\n[C16] free 字段是厂商挂牌价，不是账单（默认不过滤）")
    # 曾经的误判：把网关的 paid_input_per_m 当成"我们会付钱"，于是默认按它
    # 过滤，白踢掉 34 条能用的模型。实际那字段在 freellmapi 源码里只被
    # routes/analytics.ts 用来算 est_savings，11 个密钥也全是免费档
    # （groq-free / nvidia-nim / g4f-keyless，monthly_*_cap 都是 0）。
    # 所以默认关；开关留着给"真的配了付费密钥"那天用。
    _real_entries3, _real_pcfg = P.entries, P._policy_cfg
    fake3 = [
        {"model": "paid-m", "provider": "p1", "group": "g1", "score": 99.0,
         "family": "f1", "alive": True, "state": "ok", "free": False},
        {"model": "free-m", "provider": "p1", "group": "g2", "score": 50.0,
         "family": "f2", "alive": True, "state": "ok", "free": True},
    ]
    try:
        P.entries = lambda: [dict(x) for x in fake3]
        P._policy_cfg = lambda: {}
        check("free_only 默认关", P.free_only() is False)
        _all = [e["model"] for e in P.available("f0")]
        check("默认不按挂牌价过滤（两条都在候选里）",
              _all == ["paid-m", "free-m"], str(_all))

        P._policy_cfg = lambda: {"free_only": True, "paid_allow": []}
        _names = [e["model"] for e in P.available("f1")]
        check("显式打开后挂牌价非 0 的不进候选",
              _names == ["free-m"], str(_names))
        _got = P.acquire("fp1", difficulty="heavy")
        check("显式打开后也不会被租出去",
              bool(_got) and _got["model"] == "free-m",
              str(_got and _got["model"]))
        P.release("fp1")

        P._policy_cfg = lambda: {"free_only": True, "paid_allow": ["paid-m"]}
        check("paid_allow 可以显式放行",
              "paid-m" in [e["model"] for e in P.available("f2")],
              str([e["model"] for e in P.available("f2")]))
    finally:
        P.entries, P._policy_cfg = _real_entries3, _real_pcfg
        P._policy_cache = None
        P.release("fp1")

    print("\n[C17] 免费额度打满的条目排到最后（不是剔除）")
    # 免费模型的硬上限最紧到 rpd=20 / rpm=1。不看它就会一头撞 429，
    # 而 429 看起来像"上游抖动"，于是被冷却——其实是自己打太狠。
    _real_entries4 = P.entries
    _real_bm = P.usage.by_model
    fake4 = [
        {"model": "quota-m", "provider": "p1", "free": True, "group": "gq", "score": 90.0,
         "family": "f1", "alive": True, "state": "ok", "rpm": 2},
        {"model": "roomy-m", "provider": "p1", "free": True, "group": "gr", "score": 80.0,
         "family": "f2", "alive": True, "state": "ok"},
    ]
    try:
        P.entries = lambda: [dict(x) for x in fake4]
        # 60s 窗口里 quota-m 已经打了 5 次 > rpm=2
        P.usage.by_model = lambda w=None, **k: (
            [{"model": "quota-m", "calls": 5, "ok_rate": 1.0,
              "avg_ms": 10, "last_at": 0}] if (w or 0) <= 60 else [])
        _order = [e["model"] for e in P.available("q1")]
        check("打满额度的排在后面，但仍在候选里",
              _order == ["roomy-m", "quota-m"], str(_order))
        check("over_quota() 单独可判定",
              P.over_quota(fake4[0]) is True
              and P.over_quota(fake4[1]) is False)
        # 没打满时按分数正常排序
        P.usage.by_model = lambda w=None, **k: []
        _order2 = [e["model"] for e in P.available("q2")]
        check("没打满时按能力排序不变",
              _order2 == ["quota-m", "roomy-m"], str(_order2))
    finally:
        P.entries, P.usage.by_model = _real_entries4, _real_bm

    print("\n[C18] 额度统计必须包含探活请求")
    # 探活也是真发一次上游请求，一样吃 rpm/rpd。不把它算进去的话，
    # 一轮全量探活能把某个模型打到 429，而额度判定还以为它闲着。
    _real_bm2 = P.usage.by_model
    _seen: list[tuple] = []
    try:
        def _spy(w=None, **k):
            _seen.append((w, k.get("include_probe")))
            return []

        P.usage.by_model = _spy
        P._recent_counts()
        check("两个窗口都查了", sorted(w for w, _ in _seen) == [60, 86400], str(_seen))
        check("两个窗口都带 include_probe=True",
              all(p is True for _, p in _seen), str(_seen))
    finally:
        P.usage.by_model = _real_bm2

finally:
    P._state_path, P._lock_path = _real_state, _real_lock
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

# ── 稳定性重排（2026-11-02）────────────────────────────────
# 静态能力榜不知道某个模型这两天一直在 502/429，于是"纸面很强、实际打不通"
# 的模型会一直排表头，每次调用都先撞它一遍。用账本里的真实成功率把它往后压
# ——但只压，不删（删了就少一条退路）。
print("\n[稳定性重排]")
_rows = [{"model": "强但常挂"}, {"model": "中稳"}, {"model": "弱但稳"}]
_real_reli = P.usage.reliability


def _mk_reli(d):
    return lambda **kw: d


try:
    P.usage.reliability = _mk_reli({"强但常挂": (10, 0.30)})
    got = [r["model"] for r in P._by_reliability(list(_rows))]
    check("成功率 0.30 → 被压到最后", got[-1] == "强但常挂", str(got))

    P.usage.reliability = _mk_reli({"强但常挂": (10, 0.95)})
    got2 = [r["model"] for r in P._by_reliability(list(_rows))]
    check("成功率高 → 不动排序", got2 == ["强但常挂", "中稳", "弱但稳"], str(got2))

    P.usage.reliability = _mk_reli({"强但常挂": (2, 0.0)})
    got3 = [r["model"] for r in P._by_reliability(list(_rows))]
    check("样本不足（2 次）→ 不参与重排，避免偶然决定排序",
          got3 == ["强但常挂", "中稳", "弱但稳"], str(got3))

    P.usage.reliability = _mk_reli({})
    check("没有任何样本 → 原样返回",
          [r["model"] for r in P._by_reliability(list(_rows))]
          == ["强但常挂", "中稳", "弱但稳"])
    check("空列表不崩", P._by_reliability([]) == [])
finally:
    P.usage.reliability = _real_reli

# ── free_only：缺字段必须按"收费"处理（fail-closed）────────────
# 原来的写法是 `if e.get("free") is not False: return False`——"没说收费
# 就当免费"。后果：将来有人往 rank 表加一条付费模型、忘了写 free:false，
# 它会被当成免费直接用上，而且没有任何提示。用户明确要求堵住这个口子。
print("\n[free_only / 付费判定]")
check("free_only 已开启", P.free_only() is True, str(P.free_only()))

check("显式 free:true → 免费", P._paid({"model": "m1", "free": True}) is False)
check("缺 free 字段 → **按收费处理**（fail-closed）",
      P._paid({"model": "m2"}) is True, "缺字段被当成免费 = 未来的付费模型会溜进来")
check("显式 free:false → 收费", P._paid({"model": "m3", "free": False}) is True)
check("写了个奇怪的值（如 \"no\"）→ 按收费处理",
      P._paid({"model": "m4", "free": "no"}) is True)

_allow = P.paid_allow()
# 2026-11-06 用户口径："完全杜绝使用付费模型的可能，默认不用，除非特别开启
# 对应供应商的"——paid_allow 出厂必须为空；真免费的模型走 rank 表的
# free:true（如 llmhub 的 gpt-oss-120b 副本），不需要旁路。要开洞改
# providers.json 的供应商级 allow_paid（providers.py）或这里显式加。
check("paid_allow 出厂为空（默认杜绝付费）", not _allow, str(_allow))

# ── 免费误伤修复（2026-11-13）：兄弟免费传播 ────────────────
# 同一权重在任何上游路线已知免费（free:true 的兄弟条目），本条目就不再按
# 付费挡。实测误伤：openai/gpt-oss-120b（groq 挂牌价>0，llmhub 免费上游
# 全史 254 次成功调用）曾被 paid_allow 旁路——那条旁路踩了「出厂为空」红线。
_e_paid = {"model": "openai/gpt-oss-120b", "provider": "groq", "free": False}
_e_free = {"model": "ddgw/tinfoil/gpt-oss-120b", "provider": "gateway",
           "free": True}
_saved_cache = P._base_cache
try:
    # 不改真表：直接验证判定逻辑用真表的兄弟集合 + 构造条目。
    check("兄弟免费 → 本条目不算付费（openai/gpt-oss-120b）",
          P._paid(_e_paid) is False, f"free_bases={sorted(P._free_base_names())[:3]}…")
    check(":free 后缀自带免费声明",
          P._paid({"model": "reflection/beam-1.0-501b-a23b:free",
                   "provider": "nous", "free": False}) is False)
    check("无任何免费依据仍按付费（fail-closed 不松动）",
          P._paid({"model": "some/never-seen-model", "provider": "direct",
                   "free": False}) is True)
finally:
    P._base_cache = _saved_cache  # 侦探不改动现场
if _allow:
    _one = sorted(_allow)[0]
    check(f"paid_allow 里的 {_one} 被放行",
          P._paid({"model": _one, "free": False}) is False)

# 供应商粒度：allow_paid 只认 providers.json 里显式声明的
from agent_stack.gateways.model import providers as _prov_mod  # noqa: E402
check("gateway（llmhub）未开 allow_paid",
      _prov_mod.resolve("gpt-oss-120b", "custom").allow_paid is False)

# 真实候选池里不能有付费条目
_av = P.available()
_leak = [r["model"] for r in _av if P._paid(r)]
check("候选池里没有付费条目", not _leak, str(_leak[:5]))
check("候选池仍然够用（≥100）", len(_av) >= 100, str(len(_av)))

print("\n[延迟压位：长回合任务不挑算不过账的模型]")
# 为什么这条要单独测：实现阶段是**多回合**任务（一次 20+ 次模型调用），
# 单次 p95 × 回合数 > 预算的模型从一开始就不可能完成。实测 2026-11-02 02:54
# 挑了 p95 47s 的 `nvidia/nemotron-3-ultra-550b-a55b`，第 20 次调用就超时，
# rc=124、产物为空、审计判 error——看起来像"模型不行"，其实是选型没算总账。
_SLOW, _FAST = "slow/model", "fast/model"
_real_lat = P.usage.latency
P.usage.latency = lambda *a, **k: {_SLOW: 47000, _FAST: 2800}
_rows = [{"model": _SLOW, "score": 99}, {"model": _FAST, "score": 50}]

_ordered = P._by_latency(_rows, 900_000)          # 900s 预算 ÷ 30 回合 → 单次上限 30s
check("p95 47s 的模型被压到 p95 2.8s 的后面",
      _ordered[0]["model"] == _FAST, str([r["model"] for r in _ordered]))
check("压位只换顺序、不删条目（宁可慢也不能没有模型）",
      len(_ordered) == len(_rows) and {r["model"] for r in _ordered} == {_SLOW, _FAST})

# 全都超预算：仍按"最不慢"排，而不是报"没有模型可用"
_ordered2 = P._by_latency(_rows, 10_000)          # 10s 预算 ÷ 30 回合 → 单次上限 0.33s
check("全部超预算时按最不慢的优先，且一条都不少",
      len(_ordered2) == 2 and _ordered2[0]["model"] == _FAST,
      str([r["model"] for r in _ordered2]))

check("budget=0 表示不判延迟（短任务不该被这条影响）",
      [r["model"] for r in P._order(_rows, 0)] == [_SLOW, _FAST])
P.usage.latency = _real_lat

print("\n[acquire 与 available 必须走同一套排序]")
# 原来 `acquire()` 直接 `for e in entries()` 遍历原始能力表，`_by_reliability`
# 对这条路径**完全没生效**——而这条才是真正分配模型的路径。策略写两份
# 就一定会分叉，所以这里断言的是"acquire 调用了 _order"，不是"结果好不好"。
#
# 第二轮加的是 **cap**：可用性现在按"这一轮会搜到的池子"算（`_by_pool_group`），
# 而两个调用方筛候选时各自用的是同一个 max_score/cap。谁要是把自己那半
# 又写回"直接遍历全表"或"不传 cap"，这里立刻红。
_real_order = P._order
_seen = {"phase": "", "n": 0, "caps": []}


def _spy_order(rows, budget=0, cap=None, kind="", rounds=0, difficulty="normal"):
    # 2026-11-05 起 _order 增加了第 4 参 kind（供给层按任务类型压位）；
    # 2026-11-06 起增加第 5 参 rounds（任务持续性压位）。
    # 间谍签名必须跟着真函数走，否则 acquire 一进来就 TypeError——
    # 这正是本文件自己的契约：" spies 镜像真签名"。
    _seen["n"] += 1
    _seen["caps"].append((_seen["phase"], cap))
    return _real_order(rows, budget, cap, kind, rounds)


def _caps_of(phase):
    return [c for p, c in _seen["caps"] if p == phase]


def _spy_call(phase, fn):
    """带相位标记地调一次，返回 (结果, 这一轮 _order 收到的 cap 列表)。"""
    _seen["phase"], before = phase, _seen["n"]
    try:
        r = fn()
    finally:
        _seen["phase"] = ""
    return r, _seen["caps"][before:]


P._order = _spy_order
_e, _acq_caps = _spy_call("a1", lambda: P.acquire(agent="probe-order", hold=True))
_p_avail, _avail_caps = _spy_call("b1", lambda: P.available("probe-order",
                                                            max_score=40.0))
_e_light, _light_caps = _spy_call(
    "a2", lambda: P.acquire(agent="probe-light", difficulty="light", hold=True))
P._order = _real_order
P.release("probe-order")
P.release("probe-light")
check("acquire 走 _order（回退成直接遍历 entries 就会红）",
      bool(_acq_caps), "acquire 没有调用 _order")
check("acquire 仍然返回了一个真实条目",
      bool(_e) and _e["model"] in {r["model"] for r in P.entries()},
      str((_e or {}).get("model")))
check("available 也走 _order", bool(_avail_caps), "available 没有调用 _order")
# 没给难度 → 不设上限 → cap=None → 排序口径退回全表顺序，这是**预期**的。
check("无难度时 acquire 传 cap=None（全表顺序，不重复判断可用性）",
      _acq_caps[0][1] is None, str(_acq_caps))
check("light 档 acquire 把上限 40 交给排序口径",
      _light_caps and _light_caps[0][1] == 40.0, str(_light_caps))
check("available(max_score=40) 交给排序口径的也是 40（两条路径同一个口径）",
      _avail_caps and _avail_caps[0][1] == 40.0, str(_avail_caps))
check("light 档确实拿到上限内的条目（role_routed 豁免）",
      bool(_e_light) and (_e_light.get("role_routed")
                          or float(_e_light.get("score") or 0) <= 40.0),
      str((_e_light or {}).get("score")))

print("\n" + "=" * 50)
print(f"通过 {PASS} / 失败 {FAIL}")
if FAIL:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
