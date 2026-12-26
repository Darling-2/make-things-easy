#!/usr/bin/env python3
"""「0 = 不限量」这个语义在**消费端**是否真的成立。

为什么单独一个测试文件：面板 help 里写着「0 = 不限量」，而消费端每个人
自己写了一遍比较。同一个错误在两个地方独立出现过：
  1. life.py 的 integrate()——原来是 `used >= cap`，cap=0 时恒真，
     把"关掉上限"实现成了"一条都落不了地"（注释里记着，已修）。
  2. agent-bridge.py 的 _runs_budget_ok()——原来是 `n < MAX_RUNS_PER_HOUR`，
     cap=0 时恒假。2026-11-02 面板已是 0，于是**刚接通的投递链路会拒绝
     起任何会话**，而消息只留下「hourly session budget exhausted」，
     看起来像额度问题，实际是常量语义反了。

所以「help 里写了 0 = 不限量」不等于「它真的不限量」。这个文件把这句话
变成可执行的断言：能纯函数化的直接跑，带副作用的用静态断言盯住写法。
"""
import re
import sys
import time
import json
import tempfile
import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
STACK = HERE.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(Path.home() / ".hermes" / "autonomous"))

FAILED = []


def check(name, cond, why=""):
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  {why}" if why else ""))
    if not cond:
        FAILED.append(name)


def _load_bridge():
    spec = importlib.util.spec_from_file_location("agent_bridge", STACK / "scripts" / "agent-bridge.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _bridge_counter(m, n: int) -> None:
    """把"本小时已跑几个"写成 n（用真的计数器文件，不 mock 函数）。"""
    m.RUNS_COUNTER.parent.mkdir(parents=True, exist_ok=True)
    m.RUNS_COUNTER.write_text(json.dumps({"window_start": time.time(), "n": n}),
                             encoding="utf-8")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="zero-unlimited-"))
    home0 = Path.home()
    # 计数器/队列都落在临时 HOME 里，不碰真机的 state
    import os
    os.environ["HOME"] = str(tmp)

    print("桥：每小时会话数熔断")
    m = _load_bridge()
    try:
        _bridge_counter(m, 500)
        m.MAX_RUNS_PER_HOUR = 0
        ok0, n0 = m._runs_budget_ok()
        check("A1 cap=0 且已跑 500 个 → 仍放行（0 真的是不限量）", ok0, f"返回 {ok0}, n={n0}")

        m.MAX_RUNS_PER_HOUR = 3
        ok3, n3 = m._runs_budget_ok()
        check("A2 cap=3 且已跑 500 个 → 必须挡住（不限量≠把闸门拆了）", not ok3, f"返回 {ok3}")

        m.MAX_RUNS_PER_HOUR = -1
        check("A3 cap=-1（非法负数）→ 当不限量，而不是禁止一切", m._runs_budget_ok()[0])
    finally:
        os.environ["HOME"] = str(home0)

    print("限额面板：语义声明与消费端写法")
    from agent_stack import limits as L
    # 面板里凡是 help 以「0 =」开头的键，都显式声明了 0 的含义。
    # 「0」不是一个统一值（unlimited / off 都有），所以每个都必须登记。
    declared = {k: (meta.get("help") or "").strip()
                for k, meta in L.LABELS.items()
                if re.match(r"^0\s*=", (meta.get("help") or "").strip())}
    check("B1 面板里声明了「0 = …」语义的键能被枚举出来",
          bool(declared), f"共 {len(declared)} 个：{sorted(declared)}")

    # 每个键登记：0 到底是"不限量"还是"关闭"，以及消费端在哪个文件、
    # 靠什么写法成立。用静态断言而不是真调用：integrate()/write_backlog()
    # 会落盘、会跑子进程，测一次的成本比这个 bug 的代价还高。
    zero_semantics = {
        "bridge.max_runs_per_hour": ("不限量", "scripts/agent-bridge.py",
                                     r"MAX_RUNS_PER_HOUR\s*<=\s*0"),
        "integrations_per_day": ("不限量", "scripts/life.py",
                                 r"if\s+cap\s+and\s+used\s*>=\s*cap"),
        "attempt_budget.per_day": ("不限量", "scripts/life.py",
                                   r"if\s+cap\s*>\s*0\s+and\s+used\s*>=\s*allowed"),
        "explorer_backlog_per_day": ("不限量", "scripts/explorer.py",
                                     r"if\s+cap\s+and\s+n\s*\+\s*written\s*>=\s*cap"),
        "self_review_every": ("关闭", "scripts/life.py",
                              r"if\s+every\s*>\s*0\s+and"),
        "models.hot_calls_per_window": ("不判过热", "src/agent_stack/gateways/model/usage.py",
                                        r"if\s+v\s+is\s+not\s+None"),
        # 外部提交口：0 是「不限量」而不是「一门都不收」。这里的 `fresh and`
        # 也是语义的一部分——落在已有 topic 上的幂等重提交不该占额。
        "external.submit_per_day": ("不限量", "src/agent_stack/gateways/external/api.py",
                                    r"if\s+fresh\s+and\s+per_day\s*>\s*0\s+and\s+used\s*>=\s*per_day"),
        # 自主探索每天立项数：0 = 不限量（仍受间隔与空闲判据约束）。
        # 消费端在 flow/autonomy.py::_daily_ok。
        "autonomy.max_per_day": ("不限量", "src/agent_stack/flow/autonomy.py",
                                 r"if\s+cap\s+and\s+int\(st\.get\(\"count_today\"\)\s+or\s+0\)\s*>=\s*cap"),
        # 自主探索/管理者每日上限（拆成两个键后各自 0 = 不限量）：消费端
        # 统一走 flow/autonomy.py::_quota，`not cap` 时直接放行。
        "autonomy.explorer_max_per_day": (
            "不限量", "src/agent_stack/flow/autonomy.py",
            r"return\s+not\s+cap\s+or\s+int\(st\.get\(count_key\)\s+or\s+0\)\s*<\s*cap"),
        "autonomy.manager_max_per_day": (
            "不限量", "src/agent_stack/flow/autonomy.py",
            r"return\s+not\s+cap\s+or\s+int\(st\.get\(count_key\)\s+or\s+0\)\s*<\s*cap"),
        # 会话峰值 MB：0 不是"关闭"，而是"按实测 EMA 自动推导"（capacity.session_mb）。
        "concurrency.session_mb": ("自动", "src/agent_stack/runtime/capacity.py",
                                   r"if\s+override\s*>\s*0:"),
    }

    for key, spec in zero_semantics.items():
        meaning, rel, pat = spec
        if key in declared:
            # help 的措辞必须和登记的语义一致：把"关闭"写成"不限量"，
            # 下一个人就会照着注释把消费端改坏（这次的真死锁来源）。
            h = declared[key]
            want = {"不限量": ("不限量", "产出候选"),
                    "关闭": ("关闭",),
                    "不判过热": ("不判过热",),
                    "自动": ("自动", "实测")}[meaning]
            check(f"B2 {key} 的 help 与登记语义一致（{meaning}）",
                  any(w in h for w in want), h)
        src = (STACK / rel).read_text(encoding="utf-8")
        check(f"B3 {key} 的消费端（{rel}）守卫了 0 → {meaning}",
              re.search(pat, src) is not None,
              "" if re.search(pat, src) else f"找不到守卫写法 {pat}")

    # 反向：新加的「0 =」键如果没登记，就会是下一个静默死锁。
    orphan = [k for k in declared if k not in zero_semantics]
    check("B4 所有声明了「0 =」的键都已登记（新增旋钮不会漏）",
          not orphan, f"漏网：{orphan}" if orphan else "")

    print("过热阈值：面板 0 必须真的传到底")
    # 这条是刚修的那个：`if v and int(v) > 0` 会让面板的 0 掉进 models.json
    # 拿到 30——旋钮写着「0 = 不判过热」却从未生效。只断言静态写法不够，
    # 得让 0 真的走一遍：hot_cap() 返回 0，且没有任何模型被判过热。
    from agent_stack.llm import usage as U
    real_get = L.get
    try:
        L.get = lambda k, d=None: (0 if k == "models.hot_calls_per_window"
                                   else real_get(k, d))
        check("C1 面板=0 时 hot_cap() 返回 0（不判过热）", U.hot_cap() == 0,
              f"实际 {U.hot_cap()}")
        check("C2 消费端把 0 当'不判'，不是'全判'", U.hot(cap=0) == [],
              f"实际 {U.hot(cap=0)}")
        # 反向：阈值给回 1 时必须立刻能判出东西，证明 0 不是"永远返回空"的假通过
        L.get = lambda k, d=None: (1 if k == "models.hot_calls_per_window"
                                   else real_get(k, d))
        check("C3 阈值=1 时 hot_cap() 生效（旋钮是活的，不是写死 0）", U.hot_cap() == 1,
              f"实际 {U.hot_cap()}")
        busy = U.by_model(3600)
        if busy:
            check("C4 阈值=1 时窗口内真有调用的模型被判过热",
                  len(U.hot(3600)) > 0, f"被判过热 {len(U.hot(3600))} 个")
        else:
            print("  · C4 跳过：统计窗口内没有任何调用记录（不虚构断言）")
    finally:
        L.get = real_get

    print("结果：", "通过" if not FAILED else f"失败 {FAILED}")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
