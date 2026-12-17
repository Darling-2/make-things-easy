#!/usr/bin/env python3
"""假旋钮探测：网页端上每一行都必须真的能改变行为。

这套系统的病根之一不是"限额设得太小"，而是**面板上有一行、代码里没人读**
（或读了但被模块常量绕过）。那种旋钮拖动时有反馈、下一轮什么都没变——
比没有旋钮更糟，因为它让人以为限制已经解除了。

两道检查：
  1. 静态：`RANGE`/`LISTS`/`BOOLS` 里每条路径，必须在 limits.py 里被某个
     `get("路径")` 读到（overlay_* 或直接读）。
  2. 动态：改面板值 → 消费者的 helper 必须跟着变，且面板不可用时退回旧常量。

测试把 `LIMITS_FILE` / `AUDIT_LOG` 指到临时目录，**不碰线上 config/limits.json**，
也不影响正在跑的 conductor。
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
# agent_bridge 要 import 真正的发信库（它在 hermes 那边，不在本仓库）
sys.path.insert(0, str(Path.home() / ".hermes" / "autonomous"))

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        FAILS.append(name)


def main() -> int:
    from agent_stack import limits as L

    tmp = Path(tempfile.mkdtemp(prefix="limits-fake-knob-"))
    fake = tmp / "limits.json"
    fake.write_text(json.dumps(json.loads(
        (ROOT / "config" / "limits.json").read_text(encoding="utf-8")),
        ensure_ascii=False), encoding="utf-8")
    for attr, val in (("LIMITS_FILE", fake), ("AUDIT_LOG", tmp / "audit.jsonl")):
        if hasattr(L, attr):
            setattr(L, attr, val)

    # ── 1. 面板元数据自洽 + 预设覆盖到最要紧的组 ──
    #
    # "每条路径都有消费者"这种**静态**判定在 tests/test-limits.py [B] 里
    # （那边用 AST 认 overlay_*/apply_turns 里的间接读法）。本文件只做
    # 静态做不到的事：**真的把面板值改掉，看消费者的行为跟着变**。
    paths = sorted(set(L.RANGE) | set(L.LISTS) | set(L.BOOLS))
    check("路径集合非空", len(paths) >= 40, f"{len(paths)} 条")
    unlabeled = [p for p in paths if p not in L.LABELS]
    check("每条路径都有中文标签", not unlabeled, ",".join(unlabeled[:8]))

    # 预设必须覆盖面板**每一行**：「一键不限量」是个全称承诺，漏一行就是假承诺。
    #
    # 2026-11-02 实测：三档都只写了 35/61 行，剩下的 26 行——包括
    # bridge.max_runs_per_hour（每小时起几个会话）、gating.mute_after_manual
    # （连判几次交人工就静音）、explorer.promote_per_round（每轮只转正 1 条）——
    # 在按下按钮后纹丝不动。当时唯一的检查是这里手点了 5 个键，所以没人发现。
    exempt = set(L.PRESET_EXEMPT)
    check("预设例外清单很小（≤3 行）", len(exempt) <= 3, ",".join(sorted(exempt)))
    check("预设例外只能是布尔开关（不许把额度藏进例外）",
          exempt <= set(L.BOOLS), ",".join(sorted(exempt - set(L.BOOLS))))
    for path in sorted(exempt):
        reason = L.PRESET_EXEMPT[path]
        check(f"{path} 的例外写了理由", len(reason) >= 8, reason)

    for name in sorted(L.PRESETS):
        pv = L.PRESETS[name]["values"]
        miss = [p for p in paths if p not in pv and p not in exempt]
        check(f"{name} 覆盖面板全部 {len(paths)} 行", not miss,
              f"缺 {len(miss)}: " + ",".join(miss[:8]))
        junk = [p for p in pv if p not in paths]
        check(f"{name} 没有面板上不存在的路径", not junk, ",".join(junk[:8]))
        # apply_preset 先逐项校验、任何一项非法就整体不动：
        # 预设里写一个越界值 = 这个按钮从此按下去毫无反应。
        rejected = []
        for k, v in pv.items():
            try:
                L._validate(k, v)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（这里要的就是异常本身）
                rejected.append(f"{k}={v} → {exc}")
        check(f"{name} 每一项都能通过校验（按钮不会整组失效）",
              not rejected, "; ".join(rejected[:3]))

    # 「不限量」档里，额度类必须真的是 0/关闭，不能只是"调大了一点"。
    unlimited_zero = [p for p, lab in L.LABELS.items()
                      if str(lab.get("help", "")).startswith("0 = 不限量")]
    for p in sorted(unlimited_zero):
        check(f"unrestricted 把 {p} 设成 0（真不限量）",
              L.PRESETS["unrestricted"]["values"].get(p) == 0,
              str(L.PRESETS["unrestricted"]["values"].get(p)))

    # ── 2. 动态：面板值 → 消费者 helper ──
    def put(path: str, value) -> None:
        node = json.loads(fake.read_text(encoding="utf-8"))
        cur = node
        for p in path.split(".")[:-1]:
            cur = cur.setdefault(p, {})
        cur[path.split(".")[-1]] = value
        fake.write_text(json.dumps(node, ensure_ascii=False), encoding="utf-8")
        L.__dict__.pop("_memo", None)

    import pipeline as PL
    import handoff as HD
    import due as DUE
    import supervisor as SUP
    from agent_stack.llm import policy as P

    # 每条面板路径一旦被探针摸过就登记在这里。最后的分组覆盖检查靠它判定
    # "有没有漏网的旋钮"——登记必须由探针本身完成，不能再由人抄一遍清单
    # （手抄清单正是两个坏旋钮溜过去的原因）。
    probed: set[str] = set()

    for path, name, probe in (
        ("pipeline.max_rework", "max_rework", lambda: PL._cap("max_rework")),
        ("pipeline.stall_rounds", "stall_rounds", lambda: PL._cap("stall_rounds")),
        ("pipeline.max_replan", "max_replan", lambda: PL._cap("max_replan")),
        ("pipeline.max_questions", "max_questions", lambda: PL._cap("max_questions")),
        ("pipeline.plan_cap_t0", "plan_cap_t0", lambda: PL._cap("plan_cap_t0")),
        ("pipeline.plan_cap_t1", "plan_cap_t1", lambda: PL._cap("plan_cap_t1")),
        ("pipeline.plan_cap_t2", "plan_cap_t2", lambda: PL._cap("plan_cap_t2")),
    ):
        put(path, 11)
        probed.add(path)
        check(f"{name} 跟着面板走", probe() == 11, str(probe()))

    put("pipeline.max_handoffs", 17)
    probed.add("pipeline.max_handoffs")
    check("max_handoffs 跟着面板走", HD._max_handoffs() == 17, str(HD._max_handoffs()))

    # life 自己的零产物抢救次数也归面板管（硬顶 2 次，见 _salvage_cap 的说明）
    import life as LF
    for _mr, _want in ((8, 2), (2, 1), (1, 0)):
        put("pipeline.max_rework", _mr)
        check(f"max_rework={_mr} → 零产物抢救 {_want} 次",
              LF._salvage_cap() == _want, str(LF._salvage_cap()))
    check("抢救循环确实接在 implement 里",
          "_salvage_cap" in LF.implement.__code__.co_names, "")
    put("models.affinity_max_wait_s", 240)
    probed.add("models.affinity_max_wait_s")
    check("affinity 等待跟着面板走", P._affinity_wait() == 240, str(P._affinity_wait()))
    put("models.cooldown_steps_s", [30, 90, 240])
    probed.add("models.cooldown_steps_s")
    check("冷却阶梯跟着面板走", P._cooldown_steps() == (30, 90, 240),
          str(P._cooldown_steps()))
    put("due.scale", 0.25)
    probed.add("due.scale")
    check("due 节律乘数跟着面板走", abs(DUE._scale() - 0.25) < 1e-9, str(DUE._scale()))
    put("restarts.per_hour", 42)
    probed.add("restarts.per_hour")
    check("自愈限速跟着面板走", SUP._panel_per_hour(3) == 42, str(SUP._panel_per_hour(3)))

    # ── 2b. 「每日额度」整组：面板 → 消费者读到的那条路 ──
    #
    # 上面那份清单是**手挑的**，而手挑正是漏网的原因：2026-11-02 发现
    # `bridge.max_runs_per_hour` 与 `models.hot_calls_per_window` 都不在其中，
    # 而这两个恰好都是坏的——一个把「0=不限量」实现成「一条都不跑」，
    # 一个写着「0=不判过热」却永远读回 models.json 的 30。
    # 所以这一组改成**由面板分组驱动**：group=每日额度 的每条都必须被探针摸到，
    # 漏一条就红，不靠人记得。
    # 文件名带连字符，不能 import，只能按路径加载（和 test-delivery-wiring 一样）
    import importlib.util
    _spec = importlib.util.spec_from_file_location("agent_bridge", ROOT / "scripts" / "agent-bridge.py")
    BR = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(BR)
    import explorer as EX
    from agent_stack.llm import usage as US
    from agent_stack.llm import rateplan as RP

    # (面板路径, 消费者里的读法, 写进去的值, 期望读到的值)
    quota = [
        ("attempt_budget.per_day", lambda: LF.cfg()["max_attempts_per_day"], 33, 33),
        ("attempt_budget.pacing", lambda: LF.cfg()["budget_pacing"], True, True),
        ("attempt_budget.min_burst", lambda: LF.cfg()["budget_min_burst"], 5, 5),
        ("integrations_per_day", lambda: LF.cfg()["max_integrations_per_day"], 7, 7),
        ("self_review_every", lambda: LF.cfg()["self_review_every"], 9, 9),
        ("defer_when_user_busy", lambda: LF.cfg()["defer_when_user_busy"], True, True),
        ("user_busy_grace_s", lambda: LF.cfg()["user_busy_grace_s"], 300, 300),
        ("explorer_backlog_per_day", lambda: EX.max_per_day(), 21, 21),
        ("explorer.promote_per_round", lambda: EX._caps()[0], 6, 6),
        ("explorer.collect_per_round", lambda: EX._caps()[1], 12, 12),
        ("bridge.max_runs_per_hour", lambda: BR._bridge_max_runs(), 19, 19),
        ("models.hot_calls_per_window", lambda: US.hot_cap(), 5, 5),
        # 限速计划闸的两个旋钮：总开关必须真能关掉闸（SAFE_FALLBACK 默认
        # True，翻成 False 还读到 True 就是假旋钮）；等待上限同理。
        ("models.rateplan", lambda: RP._enabled(), False, False),
        ("models.rateplan_max_wait_s", lambda: RP._max_wait_s(), 11, 11),
    ]
    probed |= {p for p, *_ in quota}
    for path, read, val, want in quota:
        put(path, val)
        got = read()
        check(f"额度旋钮 {path} 跟着面板走", got == want, f"写入 {val} 读到 {got}")

    # 0 的语义必须一路传到底（这正是上面两个坏旋钮的共同形态）
    put("bridge.max_runs_per_hour", 0)
    check("bridge.max_runs_per_hour=0 传到消费者（不限量，不是全停）",
          BR._bridge_max_runs() == 0, str(BR._bridge_max_runs()))
    put("models.hot_calls_per_window", 0)
    check("models.hot_calls_per_window=0 传到消费者（不判过热，不是读回 30）",
          US.hot_cap() == 0, str(US.hot_cap()))

    quota_keys = {k for k, m in L.LABELS.items() if m.get("group") == "每日额度"}
    # self_review_every 等键在 overlay 里换了名字，按"根名"对齐即可
    roots = {p.split(".")[0] for p in probed} | {p for p in probed}
    missed = sorted(k for k in quota_keys
                    if k not in probed and k.split(".")[0] not in roots)
    check("「每日额度」组没有没被探针摸过的旋钮", not missed, ",".join(missed))

    # ── 2c. 并发组：面板 → scheduler.cfg() ──
    #
    # 这一组的值本身不是"额度"（同模型并发=1 是免费上游的物理限制，
    # 见它自己的 help），但面板既然列了它们，就必须真的能拉动。
    import scheduler as SC
    conc = [("concurrency.ceiling", "max_concurrent_ceiling", 13),
            ("concurrency.per_model_concurrent", "per_model_concurrent", 2),
            ("concurrency.cooldown_s", "cooldown_s", 45),
            ("concurrency.admit_backoff_h", "admit_backoff_h", 5),
            ("concurrency.max_concurrent", "max_concurrent", 3)]
    for path, ck, val in conc:
        put(path, val)
        got = SC.cfg().get(ck)
        check(f"并发旋钮 {path} → scheduler.cfg()['{ck}']", got == val, f"写入 {val} 读到 {got}")
    probed |= {p for p, _, _ in conc}

    # 统一准入的两个旋钮：设计内存上限与单会话核算值。
    from agent_stack.runtime import capacity as CAPC
    for path, val, read in (
            ("concurrency.system_budget_mb", 2048, CAPC.design_budget_mb),
            ("concurrency.session_mb", 256, CAPC.session_mb)):
        put(path, val)
        probed.add(path)
        got = read()
        check(f"并发旋钮 {path} → capacity", got == val, f"写入 {val} 读到 {got}")

    # ── 2c2. 委派闸门：面板 → tell/插件/room/桥 共用的那一份判定 ──
    #
    # 这四处的历史问题不是"没有闸门"，而是**四份刻度**：插件层并发 2、
    # tell.py 并发 6、面板 8（还只写进 hermes 的 delegation.*，够不到这条路）、
    # 深度四处都硬编码 3。面板拖到 8，agent 派第三个同伴仍然被插件层拒掉。
    # 现在闸门只有 delegation.delegate_guard 一份实现，数字来自面板。
    import delegation as DL

    _real_mem = DL.memory_sessions
    try:
        DL.memory_sessions = lambda: 999  # 先把内存那一半放开，只验面板这一半
        for _d, _s in ((5, 8), (3, 4)):
            put("turns.recursion_max_depth", _d)
            put("turns.session_max_children", _s)
            check(f"委派闸门 深度={_d} 会话数={_s} 跟着面板走",
                  DL.max_depth() == _d and DL.max_sessions() == _s,
                  f"读到 {DL.max_depth()}/{DL.max_sessions()}")
            # 闸门真的按这个数放行/拒绝（不是只有 getter 跟着走）
            ok_deep = DL.delegate_guard("worker", "life", depth=_d - 1,
                                        count=lambda: 0)
            no_deep = DL.delegate_guard("worker", "life", depth=_d,
                                        count=lambda: 0)
            check(f"深度 {_d - 1} < 上限 {_d} 放行", ok_deep is None, str(ok_deep)[:60])
            check(f"深度 {_d} 到上限被拒", bool(no_deep), "放行了")
            ok_n = DL.delegate_guard("worker", "life", depth=0,
                                     count=lambda: _s - 1)
            no_n = DL.delegate_guard("worker", "life", depth=0,
                                     count=lambda: _s)
            check(f"{_s - 1} 个会话 < 上限 {_s} 放行", ok_n is None, str(ok_n)[:60])
            check(f"{_s} 个会话到上限被拒，且理由说清是哪条绑的",
                  bool(no_n) and "面板上限" in no_n, str(no_n)[:80])
        probed |= {"turns.recursion_max_depth", "turns.session_max_children"}

        # 自调用闸不在面板上：任何预设、任何档位都不该让它松（死循环最常见起点）
        put("turns.recursion_max_depth", 10)
        put("turns.session_max_children", 32)
        check("给自己发消息永远被拒",
              bool(DL.delegate_guard("life", "life", depth=0, count=lambda: 0)))
        check("广播 '*' 不算自调用",
              DL.delegate_guard("*", "life", depth=0, count=lambda: 0) is None)

        # 内存比面板更紧时，绑住的是内存，理由必须换成内存那一句
        DL.memory_sessions = lambda: 2
        put("turns.session_max_children", 32)
        n, why = DL.concurrency_bound()
        check("上限取 min(面板, 内存)", n == 2, f"{n} / {why}")
        check("绑住的是内存时理由写内存", "内存" in why, why)
        check("会话数已超内存上限时被拒",
              bool(DL.delegate_guard("worker", "life", depth=0, count=lambda: 3)))
        # 数不出会话（ps 缺失/超时）时闸门退化为不拦：读不到资源不该变成
        # "谁也别想协作"。session_count 自己就返回 0，这里直接验这条语义。
        DL.memory_sessions = _real_mem
        _real_sc, DL.session_count = DL.session_count, (lambda: 0)
        try:
            check("数不出会话时不锁死协作（放行）",
                  DL.delegate_guard("worker", "life", depth=0) is None)
        finally:
            DL.session_count = _real_sc
    finally:
        DL.memory_sessions = _real_mem

    # ── 2d. turns.*：面板 → 真的写进 Hermes 配置 ──
    #
    # apply_turns() 的 docstring 自己点出了这个失败模式：「网页上拖着滑块，
    # 实际什么都没用」。静态检查只能证明"有人读这个键"，证明不了写进去的是
    # 面板那个数。所以把四份 hermes 配置**复制**进临时目录再把模块变量指过去，
    # 写入只发生在副本上——线上 ~/.hermes 一个字节都不动。
    cfgs = {"HERMES_CFG": "config.yaml",
            "HERMES_LIFE": "profiles/life/config.yaml",
            "HERMES_WORKER": "profiles/worker/config.yaml",
            "HERMES_MANAGER": "profiles/manager/config.yaml"}
    real_home = Path(L.HERMES_CFG).parent
    for attr, rel in cfgs.items():
        src = real_home / rel
        dst = tmp / attr
        if src.is_file():
            dst.write_bytes(src.read_bytes())
        else:
            dst.write_text("agent:\n  max_turns: 40\n", encoding="utf-8")
        setattr(L, attr, dst)
    check("四份 hermes 配置都被临时副本顶替（写入不会落到线上）",
          all(Path(getattr(L, a)).is_relative_to(tmp) for a in cfgs),
          str(L.HERMES_LIFE))

    # (面板路径, 写到哪个文件, YAML 里的[段落, 键], 写进去的值)
    # 注意键名和面板路径**不同名**：`turns.agent_max_turns` 落的是
    # `agent: → max_turns:`。断言必须按"段落 + 键"找，只看全文里有没有
    # 这个数字会假通过（同名键在别的段落里含义不同，apply_turns 的注释专门说了）。
    turn_writes = [("turns.agent_max_turns", "HERMES_CFG", "agent", "max_turns", 137),
                   ("turns.life_profile_max_turns", "HERMES_LIFE", "agent", "max_turns", 91),
                   ("turns.worker_profile_max_turns", "HERMES_WORKER", "agent", "max_turns", 92),
                   ("turns.manager_profile_max_turns", "HERMES_MANAGER", "agent", "max_turns", 93),
                   ("turns.code_execution_max_tool_calls", "HERMES_CFG",
                    "code_execution", "max_tool_calls", 111),
                   ("turns.delegation_max_iterations", "HERMES_CFG",
                    "delegation", "max_iterations", 112),
                   ("turns.max_concurrent_children", "HERMES_CFG",
                    "delegation", "max_concurrent_children", 113)]

    def section_body(text: str, section: str) -> str:
        m = re.search(rf"^{section}:\s*$([\s\S]*?)(?=^[A-Za-z_][\w]*:|\Z)",
                      text, re.M)
        return m.group(1) if m else ""

    for path, attr, _sec, _key, val in turn_writes:
        put(path, val)
        probed.add(path)
    L.apply_turns()
    for path, attr, sec, key, val in turn_writes:
        text = getattr(L, attr).read_text(encoding="utf-8")
        body = section_body(text, sec)
        # 行尾可能带注释（`max_tool_calls: 100   # Max RPC …`），所以值后面
        # 允许一段 `# …`；但**不接受**别的数字，也接受不了被注释掉的整行
        # （`# max_concurrent_children: 10` 在 config.yaml 里真的存在）。
        hit = re.search(rf"^\s+{key}:\s*{val}(?:\s+#.*)?$", body, re.M)
        now = re.search(rf"^\s+{key}:\s*\S+(?:\s+#.*)?$", body, re.M)
        check(f"{path} 写进 {attr} 的 {sec}: → {key}: {val}", hit is not None,
              "" if hit else f"实际是 {now.group(0).strip() if now else '（该段落没有这个键）'}")

    # max_concurrent_children 在 delegation: 段下——不能因为键名唯一就全局替换
    deleg = section_body(L.HERMES_CFG.read_text(encoding="utf-8"), "delegation")
    check("max_concurrent_children 落在 delegation 段（不是全局替换）",
          "max_concurrent_children: 113" in deleg, "")

    # hermes 解析配置时 **profile 覆盖全局**。三个 profile 文件里本来就写着
    # `delegation: max_iterations`（life 300 / worker 250 / manager 250，实测
    # 2026-11-02），所以只写全局那一份 = 面板上「委派迭代上限」这一行对真正
    # 在跑的会话完全无效——滑块拖着有反馈，一轮 300 照样被掐。必须按 profile 验。
    for attr, prof in (("HERMES_LIFE", "life"), ("HERMES_WORKER", "worker"),
                       ("HERMES_MANAGER", "manager")):
        body = section_body(getattr(L, attr).read_text(encoding="utf-8"), "delegation")
        hit = re.search(r"^\s+max_iterations:\s*112(?:\s+#.*)?$", body, re.M)
        now = re.search(r"^\s+max_iterations:\s*\d+", body, re.M)
        check(f"委派迭代上限也落到 {prof} profile（profile 覆盖全局）",
              hit is not None,
              "" if hit else (now.group(0).strip() if now else "该 profile 没有这个键"))

    # ── 2e. v3 流程预算：面板 → flow.runner.Context ──
    #
    # `runner.DEFAULTS` 曾经是一份**面板完全看不见的平行账本**：状态机自己写着
    # 5 轮、80 步，网页端那一栏改了等于没改。这一类假旋钮比没有旋钮更糟——
    # 拖动时有反馈，下一轮 tick 照旧烧真会话（2026-11-03 审计确认的形状）。
    #
    # 清单**由消费者自己的键集驱动**（`RV.DEFAULTS`），不由人抄：抄一遍就会
    # 漏，而漏掉的正好是新加的那行。
    from agent_stack.flow import runner as RV
    from agent_stack.store.topic import TopicStore as _TS

    _flow_store = _TS(tmp / "flow-topics")
    flow_keys = [f"flow.{k}" for k in RV.DEFAULTS]
    for path in sorted(flow_keys):
        key = path.split(".", 1)[1]
        lo, hi = L.RANGE[path]
        # 取一个**必然不等于出厂值**的端点：读到默认值不能算探针成功，
        # 那正是"消费者绕过面板"最省事的伪装方式。
        val = hi if hi != RV.DEFAULTS[key] else lo
        put(path, val)
        ctx = RV.Context(store=_flow_store, log=lambda m: None)
        check(f"流程旋钮 {path} 跟着面板走",
              ctx.rounds(key) == int(val) and RV.panel_limits()[key] == int(val),
              f"写入 {val} 读到 {ctx.rounds(key)}")
    probed |= set(flow_keys)

    # 面板坏了退回 DEFAULTS，而不是退回 0 或让循环崩：
    # 0 轮 = 每个 topic 一进步就暂停，比读不到面板更糟。
    _real_overlay_flow = L.overlay_flow
    L.overlay_flow = lambda: (_ for _ in ()).throw(RuntimeError("面板坏了"))
    try:
        _fb = RV.Context(store=_flow_store, log=lambda m: None)
        bad = {k: _fb.rounds(k) for k, v in RV.DEFAULTS.items() if _fb.rounds(k) != v}
        check("flow 面板坏了退回 DEFAULTS（不是 0，也没抛异常）", not bad, str(bad))
    finally:
        L.overlay_flow = _real_overlay_flow

    # ── 2f. 自主探索：面板 → flow.autonomy._limits() ──
    #
    # 这六行是 v4 新加的，而"新加的旋钮没人探"正是这个测试存在的理由。
    # 探针读的是**消费者自己**的入口（`_limits()`），不是 `L.get()`——
    # 后者只能证明"面板里存了这个数"，证明不了 autonomy 真的去读了它。
    from agent_stack.flow import autonomy as AU
    for key, val in (("enabled", False), ("interval_s", 1800),
                     ("manager_every_s", 7200), ("max_per_day", 7),
                     ("idle_grace_s", 300), ("discovery_rounds", 4),
                     ("auto_retry", False), ("auto_retry_max", 3),
                     ("auto_retry_cooldown_s", 2400), ("lessons", False)):
        put(f"autonomy.{key}", val)
        got = AU._limits()[key]
        check(f"自主旋钮 autonomy.{key} 跟着面板走", got == val,
              f"写入 {val} 读到 {got}")
        probed.add(f"autonomy.{key}")

    conc_depth_keys = {k for k, m in L.LABELS.items() if m.get("group") == "并发与深度"}
    missed2 = sorted(k for k in conc_depth_keys if k not in probed)
    check("「并发与深度」组没有没被探针摸过的旋钮", not missed2, ",".join(missed2))

    # ── 2d2. 面板 → config/life.json 兜底副本 ──
    #
    # apply_life() 治的是另一种谎：面板说 0（不封顶），life.json 里还写着 12。
    # 面板可读时以面板为准，所以线上行为一直是对的——但自主循环自己读写的正是
    # 这个文件，它看见 12 就以为是自己设的 12，还在文件里写下「已恢复 12 次/天」。
    # 而一旦哪天面板读不到，那条被关掉的老限制会自己回来。
    # 只测"overlay 读得到"证明不了副本也跟着变，所以这里真的调一次写路径。
    _snap = fake.read_text(encoding="utf-8")
    life_copy = tmp / "life.json"
    life_copy.write_text((ROOT / "config" / "life.json").read_text(encoding="utf-8"),
                         encoding="utf-8")
    _real_life = L.LIFE_CFG
    L.LIFE_CFG = life_copy
    try:
        put("attempt_budget.per_day", 7)          # 先给副本一个"旧限制"当靶子
        lf = json.loads(life_copy.read_text(encoding="utf-8"))
        lf["max_attempts_per_day"] = 12
        lf.setdefault("idle", {})["project_cooldown_hours"] = 99
        life_copy.write_text(json.dumps(lf, ensure_ascii=False), encoding="utf-8")

        res = L.set_value("attempt_budget.per_day", 7, who="test")
        synced = json.loads(life_copy.read_text(encoding="utf-8"))
        check("写面板会连带下发兜底副本（结果里看得见改了几个键）",
              res.get("life", {}).get("ok") and res["life"]["keys"] >= 1, str(res.get("life")))
        check("life.json 的 max_attempts_per_day 真的变成面板那个数",
              synced.get("max_attempts_per_day") == 7, str(synced.get("max_attempts_per_day")))
        check("idle 段里的冷却键也跟着刷",
              abs(float(synced["idle"]["project_cooldown_hours"])
                  - float(L.get("cooldowns.project_h"))) < 1e-6,
              str(synced["idle"]["project_cooldown_hours"]))
        check("副本里留了一句说明，防止下一个读到它的人再信一遍",
              "_shadow_note" in synced, sorted(k for k in synced if k.startswith("_shadow"))[:1])
        check("改前留了备份（这是自主循环自己的配置，坏了停摆）",
              (tmp / "life.json.bak.limits").exists(), "")
        again = L.apply_life()
        check("同步是幂等的（没有漂移就不重写）", again.get("keys") == 0, str(again))

        # 兜底路径：面板整个读不到时（overlay 抛异常），life.py 退回这份副本。
        # 副本没跟着刷的话，被解除的限制就是从最里这一层自己长回来的。
        _real_overlay, _real_cfg = L.overlay_life, LF.CONFIG
        L.overlay_life = lambda: (_ for _ in ()).throw(RuntimeError("面板读不到"))
        LF.CONFIG = life_copy
        try:
            fb = LF.cfg()
            check("面板读不到时，兜底副本里也已经是面板最后写进去的那个数",
                  int(fb.get("max_attempts_per_day") or 0) == 7,
                  str(fb.get("max_attempts_per_day")))
        finally:
            L.overlay_life, LF.CONFIG = _real_overlay, _real_cfg
    finally:
        L.LIFE_CFG = _real_life
        fake.write_text(_snap, encoding="utf-8")
        L.__dict__.pop("_memo", None)

    # v3 常驻循环的空转间隔：**另一个引擎**也得被同一个面板管着。
    # 这个数原先写死在单元文件的 `--interval 60` 里，切到 v3 之后面板上那一格
    # 就成了装饰品——切档不动、改值不动。而"面板上有但拨了没反应"是这个文件
    # 存在的理由，所以它必须和 loop.* 一样被真探针摸到。
    from agent_stack.ops import loopd as LOOPD
    os.environ.pop("FLOW_TICK_S", None)
    put("flow.tick_s", 91)
    probed.add("flow.tick_s")
    check("旋钮 flow.tick_s → v3 循环的 tick_interval()",
          LOOPD.tick_interval() == 91, str(LOOPD.tick_interval()))
    # 与节律旋钮同一优先级口径：单元文件里显式写的 `Environment=` 赢面板。
    # 不验这一条的话，"我在单元里明明设了 30"会变成无法复现的问题。
    os.environ["FLOW_TICK_S"] = "13"
    check("单元显式 FLOW_TICK_S 赢过面板（和 loop.* 同一套优先级）",
          LOOPD.tick_interval() == 13, str(LOOPD.tick_interval()))
    os.environ["FLOW_TICK_S"] = "1"
    check("FLOW_TICK_S=1 也不会把循环变成忙等（下限兜住）",
          LOOPD.tick_interval() == LOOPD._MIN_TICK_S, str(LOOPD.tick_interval()))
    os.environ["FLOW_TICK_S"] = "不是数字"
    check("单元里写错数字 → 退回面板值，不崩（常驻进程不能因为一个 typo 退场）",
          LOOPD.tick_interval() == 91, str(LOOPD.tick_interval()))
    os.environ.pop("FLOW_TICK_S", None)

    import idle as IDLE
    # (面板路径, 读它的地方, 写入值, 期望读到)
    # 冷却在面板上按"小时"给，idle.py 的键却按天/小时各自不同——
    # 换算只发生在 overlay_idle 一处，所以这里必须按换算后的值断言。
    rest = [
        ("cooldowns.project_h", lambda: IDLE._cfg()["project_cooldown_hours"], 5.0, 5.0),
        ("cooldowns.capability_h", lambda: IDLE._cfg()["capability_cooldown_hours"], 4.0, 4.0),
        ("cooldowns.curiosity_h", lambda: IDLE._cfg()["curiosity_cooldown_hours"], 3.0, 3.0),
        ("cooldowns.meta_h", lambda: IDLE._cfg()["meta_cooldown_days"], 12.0, 0.5),
        ("cooldowns.curiosity_revisit_h", lambda: IDLE._cfg()["curiosity_revisit_days"], 48.0, 2.0),
        ("cooldowns.retry_after_h", lambda: LF.cfg()["retry_after_hours"], 2.0, 2.0),
        ("gating.mute_after_manual", lambda: LF.cfg()["mute_after_manual"], 4, 4),
        ("gating.muted_ttl_hours", lambda: LF.cfg()["muted_ttl_hours"], 30, 30),
        ("gating.starvation_after_rounds", lambda: IDLE._cfg()["starvation_after_rounds"], 9, 9),
        ("gating.starvation_after_hours", lambda: IDLE._cfg()["starvation_after_hours"], 8, 8),
        ("timeout_budget.implement_s", lambda: LF.cfg()["implement_timeout"], 1500, 1500),
        ("timeout_budget.propose_s", lambda: LF.cfg()["propose_timeout"], 610, 610),
        ("timeout_budget.audit_s", lambda: LF.cfg()["audit_timeout"], 301, 301),
        ("timeout_budget.explore_note_s", lambda: LF.cfg()["explore_note_timeout"], 901, 901),
        ("timeout_budget.explore_note_min_interval_s",
         lambda: LF.cfg()["explore_note_hours"], 3600, 1.0),
        ("models.window_s", lambda: US._window_default(), 1234.0, 1234.0),
        ("models.free_only", lambda: P.free_only(), True, True),
        ("models.paid_allow", lambda: P._limits_policy({})["paid_allow"],
         ["test/only"], ["test/only"]),
    ]
    for path, read, val, want in rest:
        put(path, val)
        probed.add(path)
        got = read()
        check(f"旋钮 {path} 跟着面板走", got == want, f"写入 {val} 读到 {got}")

    # 上游额度判定：开→按 rpm/rpd 挡，关→一律放行。它不是自设额度
    # （是上游 429 的现实），但这条开关必须真的能拨动。
    ent = {"model": "probe/rate-limited", "rpm": 1, "rpd": 1}
    put("models.respect_provider_quota", True)
    check("respect_provider_quota=True 时 over_quota 真的在判",
          P.over_quota(ent, recent={"probe/rate-limited": 1}, daily={}) is True, "")
    put("models.respect_provider_quota", False)
    check("respect_provider_quota=False 时 over_quota 一律放行（旋钮能拨动）",
          P.over_quota(ent, recent={"probe/rate-limited": 1}, daily={}) is False, "")
    probed.add("models.respect_provider_quota")

    # ── 2e. 面板 → 外部提交口（系统里唯一一个"外人能写"的入口）────────
    #
    # 这两行是 2026-11-04 才补上的：`gateways/external/api.py` 的注释从一开始
    # 就写着"受 `limits.external.submit_enabled` 与每日配额约束"，而面板上
    # 既没有这两行、也没有配额——开关只剩一枚环境变量。加旋钮不配探针，
    # 下一次还是同一句谎话换个位置说。
    from agent_stack.store.topic import TopicStore as _TS
    import agent_stack.gateways.external.api as XA

    os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)
    st_ext = _TS(root=tmp / "ext-topics")          # 不碰 ~/topics

    put("external.submit_enabled", False)
    r = XA.submit("外部探针目标一号", store=st_ext)
    check("external.submit_enabled=False 真的关得掉提交口", r.ok is False,
          str(r.to_dict()))
    check("关掉时一条 topic 都不落账本（不是先建再拒）",
          len(st_ext.list()) == 0, str(len(st_ext.list())))
    check("拒绝理由点出是面板那一行（外部知道该找谁开）",
          "限额面板" in r.error, r.error)

    put("external.submit_enabled", True)
    put("external.submit_per_day", 1)
    check("面板调回之后第一条放行（不用重启服务）",
          XA.submit("外部探针目标一号", store=st_ext).ok is True, "")
    check("per_day=1 时第二条被配额挡住",
          XA.submit("外部探针目标二号", store=st_ext).ok is False, "")
    check("配额算的是外部 origin 的当日新建数",
          XA.used_today(st_ext) == 1, str(XA.used_today(st_ext)))
    put("external.submit_per_day", 0)
    check("per_day=0 是不限量而不是全拒",
          XA.submit("外部探针目标二号", store=st_ext).ok is True, "")
    probed |= {"external.submit_enabled", "external.submit_per_day"}

    # 面板每一行都必须被摸过（按组清点，一组都不许留白）
    all_keys = {k for k in L.LABELS}
    missed_all = sorted(all_keys - probed)
    check("面板每一行都有动态探针（不存在只被静态检查过的旋钮）",
          not missed_all, ",".join(missed_all[:12]) + ("" if len(missed_all) <= 12 else "…"))

    # ── 3. 面板不可用 → 退回旧常量，不是退回 0/崩溃 ──
    real = L.overlay_pipeline
    L.overlay_pipeline = lambda: (_ for _ in ()).throw(RuntimeError("面板坏了"))
    check("pipeline 面板坏了仍有退路", PL._cap("max_rework") == PL.MAX_REWORK,
          str(PL._cap("max_rework")))
    L.overlay_pipeline = real
    L.overlay_due = lambda: (_ for _ in ()).throw(RuntimeError("面板坏了"))
    check("due 面板坏了退回 1.0", DUE._scale() == 1.0, str(DUE._scale()))

    print(f"\n假旋钮探测：{'全部通过' if not FAILS else str(len(FAILS)) + ' 项失败'}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
